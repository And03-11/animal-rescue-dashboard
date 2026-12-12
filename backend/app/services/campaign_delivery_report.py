"""Build a delivery report from the campaign ledger and the legacy CSVs."""

import csv
import logging
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.app.services.campaign_storage import CampaignFileStorage


logger = logging.getLogger(__name__)


def read_sender_mailboxes(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
            return dict(db.execute("SELECT credential, mailbox FROM sender"))
    except sqlite3.Error as error:
        logger.warning("Campaign report sender labels unavailable (%s)", type(error).__name__)
        return {}


def _emails_from_csv(path: Path) -> dict[str, str]:
    emails = {}
    try:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                email = (row.get("Email") or "").strip()
                if email:
                    emails.setdefault(email.casefold(), email)
    except FileNotFoundError:
        pass
    except (OSError, UnicodeError, csv.Error):
        logger.warning("Unable to read a campaign delivery CSV: %s", path.name)
    return emails


def _as_utc(value: datetime | str | None) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    # Legacy campaign JSON dates were written in the backend container's UTC time.
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def build_campaign_delivery_report(
    storage: CampaignFileStorage,
    campaign_id: str,
    details: dict[str, Any],
    ledger: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    mailboxes = read_sender_mailboxes(storage.campaign_data_dir / ".gmail-pacing.sqlite3")
    audience = _emails_from_csv(storage.target_path(campaign_id))
    sent_log = _emails_from_csv(storage.sent_log_path(campaign_id))
    outcomes = {
        row["recipient_email"].strip().casefold(): row
        for row in ledger or []
        if row.get("recipient_email")
    }
    recipients = {**sent_log, **audience}
    for key, row in outcomes.items():
        recipients.setdefault(key, row["recipient_email"])

    status = details.get("status") or ""
    finished = status.startswith(("Completed", "Error")) or status == "Cancelled"
    counts: Counter[str] = Counter()
    sender_counts: Counter[str] = Counter()
    sent_times = []
    contacts = []
    for key, email in recipients.items():
        delivery = outcomes.get(key, {})
        outcome = delivery.get("status")
        accounted_sender = None
        sent_at = None
        if outcome == "sent" or key in sent_log:
            if outcome == "sent":
                credential = delivery.get("sender_account")
                if credential:
                    sender_key = credential.removesuffix(".json")
                    accounted_sender = mailboxes.get(f"{sender_key}.json", sender_key)
                    sender_counts[accounted_sender] += 1
                sent_at = _as_utc(delivery.get("sent_at"))
                if sent_at:
                    sent_times.append(sent_at)
            outcome = "sent"
        elif outcome not in {"failed", "suppressed"}:
            outcome = "unconfirmed" if finished else "pending"

        counts[outcome] += 1
        delivery_id = delivery.get("delivery_id")
        contacts.append({
            "delivery_id": str(delivery_id) if delivery_id else None,
            "email": email,
            "outcome": outcome,
            "sender": accounted_sender,
            "sent_at": sent_at,
        })

    first_sent_at = min(sent_times, default=None)
    last_sent_at = max(sent_times, default=None)
    completed_at = None
    if finished:
        dates = (
            _as_utc(details.get("completedAt")),
            _as_utc(ledger[0].get("completed_at")) if ledger else None,
        )
        completed_at = max((date for date in dates if date), default=None)
        if completed_at and last_sent_at and completed_at < last_sent_at:
            completed_at = None

    sent = max(counts["sent"], (details.get("sent_count_final") or 0) if finished else 0)
    recorded_skips = details.get("suppressed_count_final") if finished else None
    return {
        "audience": details.get("target_count") if details.get("target_count") is not None else len(audience),
        "sent": sent,
        "failed": counts["failed"] if ledger is not None else None,
        "suppressed": max(recorded_skips or 0, counts["suppressed"])
        if recorded_skips is not None or counts["suppressed"] else None,
        "scheduled_at": _as_utc(details.get("scheduled_at")),
        "first_sent_at": first_sent_at,
        "last_sent_at": last_sent_at,
        "completed_at": completed_at,
        "ledger_available": ledger is not None,
        "unattributed": sent - sum(sender_counts.values()),
        "senders": [
            {"sender": sender, "sent": total}
            for sender, total in sorted(sender_counts.items(), key=lambda item: (-item[1], item[0]))
        ],
        "contacts": sorted(contacts, key=lambda contact: contact["email"].casefold()),
    }
