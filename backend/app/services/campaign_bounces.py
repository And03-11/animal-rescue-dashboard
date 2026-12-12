"""Count confirmed Gmail delivery failures without changing messages or send state."""

import base64
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from email import policy
from email.message import Message
from email.parser import BytesHeaderParser, BytesParser
from functools import partial
import json
import logging
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Iterable, NotRequired, TypedDict

import httplib2
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build

from backend.app.services.bounce_classification import classify_bounce, suggest_email_domain_correction
from backend.app.services.gmail_service import resolve_gmail_token_path


logger = logging.getLogger(__name__)
GMAIL_BOUNCE_READ_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
_MESSAGE_ID = re.compile(r"<[A-Za-z0-9.!#$%&'*+/=?^_`{|}~@-]+>")
_FAILURE_STATUS = re.compile(r"[45]\.[0-9]{1,3}\.[0-9]{1,3}")
_MAX_DIAGNOSTIC_LENGTH = 512
_LEASE_SECONDS = 25 * 60
_MAX_NOTICES = 250
_MAX_MAILBOX_SECONDS = 150


class BounceReason(TypedDict):
    status_code: str | None
    diagnostic: str | None
    forwarded: NotRequired[bool]


def _bounce_reason(block: Message) -> BounceReason:
    status = str(block.get("Status", "")).strip()
    diagnostic = str(block.get("Diagnostic-Code", ""))
    _, separator, response = diagnostic.partition(";")
    if separator:
        diagnostic = response
    diagnostic = " ".join("".join(c for c in diagnostic if c.isprintable() or c.isspace()).split())
    if len(diagnostic) > _MAX_DIAGNOSTIC_LENGTH:
        diagnostic = diagnostic[:_MAX_DIAGNOSTIC_LENGTH - 1].rstrip() + "…"
    return {
        "status_code": status if _FAILURE_STATUS.fullmatch(status) else None,
        "diagnostic": diagnostic or None,
    }


def _record_bounce(reasons: dict[str, BounceReason], email: str, reason: BounceReason) -> None:
    previous = reasons.get(email)
    if previous is None or (bool(reason["diagnostic"]), bool(reason["status_code"])) > (
        bool(previous["diagnostic"]), bool(previous["status_code"]),
    ):
        reasons[email] = reason
    if reason.get("forwarded") or (previous and previous.get("forwarded")):
        reasons[email] = {**reasons[email], "forwarded": True}


def _recipient_address(field: str) -> str | None:
    kind, _, address = field.partition(";")
    if kind.strip().casefold() in {"rfc822", "utf-8"}:
        return address.strip().strip("<>").casefold() or None
    return None


def parse_failed_notice(raw: bytes) -> tuple[str, dict[str, BounceReason]] | None:
    message = BytesParser(policy=policy.default).parsebytes(raw)
    if message.get_content_type() != "multipart/report" or message.get_param("report-type") != "delivery-status":
        return None
    parts = message.get_payload()
    if not isinstance(parts, list):
        return None

    original_ids = set()
    recipients: dict[str, BounceReason] = {}
    for part in parts:
        mime_type = part.get_content_type()
        payload = part.get_payload()
        if mime_type in {"message/rfc822", "message/global", "message/global-headers"} and isinstance(payload, list):
            original_ids.update(str(item.get("Message-ID", "")).strip() for item in payload)
        elif mime_type in {"text/rfc822-headers", "message/global-headers"}:
            headers = BytesHeaderParser(policy=policy.default).parsebytes(part.get_payload(decode=True) or b"")
            original_ids.add(str(headers.get("Message-ID", "")).strip())
        elif mime_type in {"message/delivery-status", "message/global-delivery-status"} and isinstance(payload, list):
            for block in payload:
                if str(block.get("Action", "")).strip().casefold() != "failed":
                    continue
                # The final address can be a forward. Prefer the original recipient when present.
                original_field = block.get("Original-Recipient")
                final = _recipient_address(str(block.get("Final-Recipient", "")))
                email = _recipient_address(str(original_field)) if original_field else final
                if email:
                    reason = _bounce_reason(block)
                    if original_field and final and email != final:
                        reason["forwarded"] = True
                    _record_bounce(recipients, email, reason)
    if len(original_ids) != 1 or not recipients:
        return None
    message_id = next(iter(original_ids))
    return (message_id, recipients) if _MESSAGE_ID.fullmatch(message_id) else None


def resolve_bounce_reader_token_path(credential: str) -> Path:
    credential_path = Path(credential)
    return credential_path.with_name(f"token_bounce_{credential_path.name}")


def _gmail_reader(credential: str):
    dedicated_token = resolve_bounce_reader_token_path(credential)
    token_path = dedicated_token if dedicated_token.is_file() else resolve_gmail_token_path(credential)
    creds = Credentials.from_authorized_user_file(token_path, [GMAIL_BOUNCE_READ_SCOPE])
    # The sender might have cached a send-only access token. Refresh for read-only
    # access in memory and never write back to the sender's token file.
    creds.refresh(partial(Request(), timeout=10))
    return build(
        "gmail", "v1", cache_discovery=False,
        http=AuthorizedHttp(creds, http=httplib2.Http(timeout=10)),
    )


def _scan_mailbox(
    account: str, path: str | None, expected_mailbox: str | None,
    deliveries: dict[str, tuple[str, datetime]],
) -> tuple[dict[str, BounceReason], int, bool]:
    failures: dict[str, BounceReason] = {}
    if not path:
        return failures, 0, False

    try:
        with closing(_gmail_reader(path)) as gmail:
            if expected_mailbox:
                profile = gmail.users().getProfile(userId="me", fields="emailAddress").execute()
                if profile.get("emailAddress", "").casefold() != expected_mailbox.casefold():
                    return failures, 0, False
            messages = gmail.users().messages()
            deadline = time.monotonic() + _MAX_MAILBOX_SECONDS
            after = int(min(sent_at.timestamp() for _, sent_at in deliveries.values())) - 1
            query = f"{{from:mailer-daemon from:postmaster}} after:{after}"
            page = None
            notices = 0
            matched_ids: dict[str, tuple[str, ...]] = {}
            while True:
                response = messages.list(
                    userId="me", q=query, includeSpamTrash=True, maxResults=50,
                    fields="messages(id),nextPageToken", pageToken=page,
                ).execute()
                for notice in response.get("messages", []):
                    if notices >= _MAX_NOTICES or time.monotonic() >= deadline:
                        return failures, 0, False
                    notices += 1
                    item = messages.get(
                        userId="me", id=notice["id"], format="raw", fields="raw,internalDate",
                    ).execute()
                    raw = item["raw"]
                    parsed = parse_failed_notice(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
                    if not parsed:
                        continue
                    original_id, recipients = parsed
                    if original_id not in matched_ids:
                        original = messages.list(
                            userId="me", q=f"rfc822msgid:{original_id}", labelIds=["SENT"],
                            includeSpamTrash=True, fields="messages(id),nextPageToken",
                        ).execute()
                        if original.get("nextPageToken"):
                            # A reused Message-ID makes this notice ambiguous.
                            matched_ids[original_id] = ()
                        else:
                            matched_ids[original_id] = tuple(result["id"] for result in original.get("messages", []))
                    ids = matched_ids[original_id]
                    if len(ids) != 1 or ids[0] not in deliveries:
                        continue
                    email, sent_at = deliveries[ids[0]]
                    if email in recipients and int(item["internalDate"]) >= int(sent_at.timestamp() * 1000):
                        _record_bounce(failures, email, recipients[email])
                page = response.get("nextPageToken")
                if not page:
                    return failures, len(deliveries), True
                if notices >= _MAX_NOTICES or time.monotonic() >= deadline:
                    return failures, 0, False
    except Exception as error:
        # A single unavailable mailbox must not discard evidence from the others.
        logger.info("Bounce scan incomplete for sender %s (%s)", account, type(error).__name__)
        return failures, 0, False


def scan_campaign_bounces(
    rows: Iterable[dict[str, Any]],
    accepted: int,
    credential_paths: dict[str, str],
    mailboxes: dict[str, str],
) -> dict[str, Any]:
    by_account: dict[str, dict[str, tuple[str, datetime]]] = defaultdict(dict)
    recipients: dict[str, tuple[str, str]] = {}
    for row in rows:
        if row["status"] != "sent" or not all(row.get(key) for key in (
            "recipient_email", "sender_account", "gmail_message_id", "sent_at",
        )):
            continue
        account = row["sender_account"].removesuffix(".json")
        original_email = row["recipient_email"].strip()
        email = original_email.casefold()
        by_account[account][row["gmail_message_id"]] = (email, row["sent_at"])
        delivery_id = row.get("delivery_id")
        if delivery_id:
            recipients[email] = (str(delivery_id), original_email)

    with ThreadPoolExecutor(max_workers=4) as pool:
        scans = [
            pool.submit(_scan_mailbox, account, credential_paths.get(account),
                        mailboxes.get(f"{account}.json"), deliveries)
            for account, deliveries in by_account.items()
        ]
        results = [scan.result() for scan in scans]
    failures: dict[str, BounceReason] = {}
    for matched, _, _ in results:
        for email, reason in matched.items():
            _record_bounce(failures, email, reason)
    reasons_by_delivery_id = {}
    for email, reason in failures.items():
        if email not in recipients:
            continue
        delivery_id, original_email = recipients[email]
        bounce_type = classify_bounce(reason["status_code"], reason["diagnostic"])
        suggested_email = None
        if bounce_type == "hard" and not reason.get("forwarded"):
            suggested_email = suggest_email_domain_correction(original_email)
        reasons_by_delivery_id[delivery_id] = {
            **reason, "bounce_type": bounce_type, "suggested_email": suggested_email,
        }
    covered = sum(checked for _, checked, _ in results)
    return {
        "confirmed": len(failures) if failures or covered or accepted == 0 else None,
        "bounced_delivery_ids": sorted(reasons_by_delivery_id),
        "bounce_reasons_by_delivery_id": reasons_by_delivery_id,
        "covered": covered,
        "accepted": accepted,
        "unavailable_accounts": sum(not checked for _, _, checked in results),
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


class CampaignBounceReports:
    """Shared scan state and results on the campaign data volume."""

    def __init__(self, directory: Path):
        self.path = directory / ".campaign-bounces.sqlite3"

    @contextmanager
    def _db(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=3)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS campaign_bounce_reports (
                    campaign_id TEXT PRIMARY KEY,
                    started REAL,
                    snapshot TEXT,
                    failed INTEGER NOT NULL DEFAULT 0
                )
            """)
            yield db

    def read(self, campaign_id: str) -> dict[str, Any]:
        empty = {"running": False, "snapshot": None, "failed": False}
        if not self.path.is_file():
            return empty
        with self._db() as db:
            row = db.execute(
                "SELECT started, snapshot, failed FROM campaign_bounce_reports WHERE campaign_id = ?",
                (campaign_id,),
            ).fetchone()
        if not row:
            return empty
        started, snapshot, failed = row
        return {
            "running": started is not None and started > time.time() - _LEASE_SECONDS,
            "snapshot": json.loads(snapshot) if snapshot else None,
            "failed": bool(failed),
        }

    def claim(self, campaign_id: str) -> float | None:
        started = time.time()
        with self._db() as db:
            claimed = db.execute("""
                INSERT INTO campaign_bounce_reports (campaign_id, started) VALUES (?, ?)
                ON CONFLICT (campaign_id) DO UPDATE SET started = excluded.started, failed = 0
                WHERE campaign_bounce_reports.started IS NULL OR campaign_bounce_reports.started <= ?
            """, (campaign_id, started, started - _LEASE_SECONDS)).rowcount
        return started if claimed else None

    def finish(self, campaign_id: str, started: float, snapshot: dict[str, Any] | None) -> None:
        with self._db() as db:
            db.execute("""
                UPDATE campaign_bounce_reports
                SET snapshot = COALESCE(?, snapshot), started = NULL, failed = ?
                WHERE campaign_id = ? AND started = ?
            """, (json.dumps(snapshot) if snapshot is not None else None, snapshot is None, campaign_id, started))
