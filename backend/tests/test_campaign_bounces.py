import base64
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from backend.app.api.v1.endpoints import email_sender
from backend.app.core.security import get_current_user
from backend.app.scripts import authorize_bounce_reader
from backend.app.services import bounce_classification, campaign_bounces


def notice(message_id, *, action="failed", recipient="recipient@example.org",
           status="5.1.1", diagnostic=None, extra_recipient=""):
    diagnostic_field = f"\nDiagnostic-Code: smtp; {diagnostic}" if diagnostic else ""
    return f"""From: Mail Delivery Subsystem <mailer-daemon@example.org>
Content-Type: multipart/report; report-type=delivery-status; boundary=dsn

--dsn
Content-Type: text/plain

Mail delivery report
--dsn
Content-Type: message/delivery-status

Reporting-MTA: dns; mx.example.org

Final-Recipient: rfc822; {recipient}
Action: {action}
Status: {status}{diagnostic_field}{extra_recipient}

--dsn
Content-Type: text/rfc822-headers

Message-ID: <{message_id}>
Subject: A subject shared by two campaigns

--dsn--
""".encode()


def test_only_final_failures_with_the_original_message_id_are_parsed():
    assert campaign_bounces.parse_failed_notice(notice("one@example.org")) == (
        "<one@example.org>", {"recipient@example.org": {"status_code": "5.1.1", "diagnostic": None}},
    )
    assert campaign_bounces.parse_failed_notice(notice("one@example.org", action="delayed")) is None
    assert campaign_bounces.parse_failed_notice(b"Subject: Undelivered\n\nrecipient@example.org") is None


def test_parses_recipient_specific_status_and_folded_diagnostic():
    raw = notice("one@example.org", diagnostic="550 5.1.1 Address\n not found", extra_recipient=(
        "\n\nOriginal-Recipient: rfc822; second@example.org"
        "\nFinal-Recipient: rfc822; forwarded@example.org"
        "\nAction: failed\nStatus: 4.2.2\nDiagnostic-Code: smtp; 452 Mailbox full"
    ))
    assert campaign_bounces.parse_failed_notice(raw) == ("<one@example.org>", {
        "recipient@example.org": {"status_code": "5.1.1", "diagnostic": "550 5.1.1 Address not found"},
        "second@example.org": {"status_code": "4.2.2", "diagnostic": "452 Mailbox full", "forwarded": True},
    })


def test_limits_diagnostic_and_ignores_unusable_status():
    result = campaign_bounces.parse_failed_notice(notice(
        "one@example.org", status="unspecified", diagnostic="550 " + "x" * 550,
    ))
    assert result is not None
    reason = result[1]["recipient@example.org"]
    assert reason["status_code"] is None
    assert reason["diagnostic"] == "550 " + "x" * 507 + "…"


def test_duplicate_notices_count_once_and_other_campaign_ids_do_not_count(monkeypatch):
    wrong, matched = "earlier@example.org", "matching@example.org"
    class Request:
        def __init__(self, result):
            self.result = result

        def execute(self):
            return self.result

    class Mailbox:
        def users(self):
            return self

        def messages(self):
            return self

        def close(self):
            pass

        def list(self, q, **_kwargs):
            if q.startswith("rfc822msgid:"):
                return Request({"messages": [{"id": "accepted-id" if matched in q else "old-send"}]})
            return Request({"messages": [{"id": key} for key in ("one", "duplicate", "old")]})

        def get(self, id, **_kwargs):
            diagnostic = {"old": "550 Old reason", "duplicate": "550 Current reason"}.get(id)
            return Request({
                "raw": base64.urlsafe_b64encode(notice(
                    wrong if id == "old" else matched, diagnostic=diagnostic, recipient="recipient@gmial.com",
                )).decode(),
                "internalDate": "2000000000000",
            })

    monkeypatch.setattr(campaign_bounces, "_gmail_reader", lambda _path: Mailbox())
    accepted = datetime(2026, 12, 11, 18, 0, tzinfo=timezone.utc)
    bounced_id = uuid4()
    rows = [
        {"delivery_id": bounced_id, "status": "sent", "recipient_email": " Recipient@Gmial.com ", "sender_account": "a.json",
         "gmail_message_id": "accepted-id", "sent_at": accepted},
        {"delivery_id": uuid4(), "status": "sent", "recipient_email": "unknown@example.org", "sender_account": "b.json",
         "gmail_message_id": "other-id", "sent_at": accepted},
    ]
    result = campaign_bounces.scan_campaign_bounces(rows, 3, {"a": "fake-path"}, {})
    assert (result["confirmed"], result["covered"], result["accepted"], result["unavailable_accounts"]) == (1, 1, 3, 1)
    assert result["bounced_delivery_ids"] == [str(bounced_id)]
    assert result["bounce_reasons_by_delivery_id"] == {
        str(bounced_id): {"status_code": "5.1.1", "diagnostic": "550 Current reason",
                          "bounce_type": "hard", "suggested_email": "Recipient@gmail.com"},
    }


@pytest.mark.parametrize(("status", "diagnostic", "expected"), [
    ("5.1.1", None, "hard"),
    ("5.1.2", "521 5.1.2 Domain does not exist", "hard"),
    ("5.2.2", None, "soft"),
    ("4.7.0", "421 Sending rate limited", "soft"),
    ("5.7.0", "550 rout-501: block by override", "policy"),
    ("5.1.1", "554 Message not allowed", "policy"),
    ("5.0.0", "550 Requested action not taken", "unknown"),
    (None, "550 Sender address not found", "unknown"),
])
def test_classifies_using_the_diagnostic_and_enhanced_status(status, diagnostic, expected):
    assert bounce_classification.classify_bounce(status, diagnostic) == expected


@pytest.mark.parametrize("address", ["person@gmail.com", "person@gmial.example", "user@@gmial.com", "a..b@gmial.com"])
def test_typo_suggestions_leave_other_addresses_for_review(address):
    assert bounce_classification.suggest_email_domain_correction(address) is None


def test_no_typo_suggestion_for_a_forward_or_policy_failure(monkeypatch):
    cases = {
        "forward@gmial.com": {"status_code": "5.1.1", "diagnostic": None, "forwarded": True},
        "policy@gmial.com": {"status_code": "5.7.0", "diagnostic": "550 Message blocked"},
    }
    monkeypatch.setattr(campaign_bounces, "_scan_mailbox", lambda *_: (cases, 2, True))
    rows = [
        {"delivery_id": uuid4(), "status": "sent", "recipient_email": address, "sender_account": "a.json",
         "gmail_message_id": str(index), "sent_at": datetime(2026, 12, 11, tzinfo=timezone.utc)}
        for index, address in enumerate(cases)
    ]
    result = campaign_bounces.scan_campaign_bounces(rows, 2, {}, {})
    assert result["confirmed"] == 2
    assert all(reason["suggested_email"] is None for reason in result["bounce_reasons_by_delivery_id"].values())


def test_shared_scan_keeps_last_result_and_prevents_a_second_concurrent_scan(tmp_path):
    reports = campaign_bounces.CampaignBounceReports(tmp_path)
    assert reports.read("campaign") == {"running": False, "snapshot": None, "failed": False}
    first = reports.claim("campaign")
    assert first is not None
    assert reports.claim("campaign") is None
    assert reports.read("campaign")["running"]
    reports.finish("campaign", first, {"confirmed": 2})
    second = reports.claim("campaign")
    assert second is not None
    reports.finish("campaign", second, None)
    assert reports.read("campaign") == {"running": False, "snapshot": {"confirmed": 2}, "failed": True}


@pytest.mark.parametrize("history_available", [True, False])
def test_report_refresh_shares_results_even_when_history_is_unavailable(tmp_path, monkeypatch, history_available):
    storage = email_sender.CampaignFileStorage(tmp_path / "campaigns", tmp_path / "sent", tmp_path / "targets")
    campaign_id = "Campaign_bounces"
    storage.save_campaign(campaign_id, {"id": campaign_id, "status": "Completed", "sent_count_final": 3})
    recorded = []
    def record_history(*args):
        recorded.append(args)
        if not history_available:
            raise RuntimeError("History is temporarily unavailable")

    service = SimpleNamespace(get_campaign_delivery_rows=lambda _campaign: [],
                              record_campaign_bounces=record_history)
    manager = SimpleNamespace(list_accounts=lambda: [])
    monkeypatch.setattr(email_sender, "_get_campaign_storage", lambda: storage)
    monkeypatch.setattr(email_sender, "get_email_sender_service", lambda: service)
    monkeypatch.setattr(email_sender, "get_credentials_manager", lambda: manager)
    checked_at = "2026-12-12T18:00:00+00:00"
    reasons = {"bounced-id": {"status_code": None, "diagnostic": "550 Mailbox unavailable",
                              "bounce_type": "unknown", "suggested_email": None}}
    monkeypatch.setattr(email_sender, "scan_campaign_bounces", lambda _rows, sent, *_args: {
        "confirmed": 1, "accepted": sent, "covered": 1, "unavailable_accounts": 1,
        "bounced_delivery_ids": ["bounced-id"],
        "bounce_reasons_by_delivery_id": reasons,
        "checked_at": checked_at,
    })
    app = FastAPI()
    app.dependency_overrides[get_current_user] = lambda: "admin@example.org"
    app.include_router(email_sender.router)
    client = TestClient(app)
    path = f"/sender/campaigns/{campaign_id}/bounce-report"

    assert client.get(path).json()["snapshot"] is None
    response = client.post(path)
    assert response.status_code == 202, response.text
    assert response.json()["running"]
    report = client.get(path).json()
    assert not report["running"] and not report["failed"]
    expected = {
        "confirmed": 1, "accepted": 3, "covered": 1, "unavailable_accounts": 1,
        "bounced_delivery_ids": ["bounced-id"],
        "bounce_reasons_by_delivery_id": reasons,
        "checked_at": checked_at,
    }
    if not history_available:
        expected["history_saved"] = False
    assert report["snapshot"] == expected
    assert recorded == [(campaign_id, reasons, checked_at)]


def test_bounce_reader_uses_its_dedicated_token_when_present(tmp_path, monkeypatch):
    credential = tmp_path / "credentials_account10.json"
    send_token = tmp_path / "token_credentials_account10.json"
    read_token = campaign_bounces.resolve_bounce_reader_token_path(str(credential))
    send_token.write_text("sender credential fixture")
    monkeypatch.setattr(campaign_bounces, "resolve_gmail_token_path", lambda _credential: send_token)

    seen = []
    class Credentials:
        @staticmethod
        def from_authorized_user_file(path, scopes):
            seen.append((path, scopes))
            return SimpleNamespace(refresh=lambda _request: None)

    monkeypatch.setattr(campaign_bounces, "Credentials", Credentials)
    monkeypatch.setattr(campaign_bounces, "AuthorizedHttp", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(campaign_bounces, "build", lambda *_args, **_kwargs: None)

    campaign_bounces._gmail_reader(str(credential))
    read_token.touch()
    campaign_bounces._gmail_reader(str(credential))
    assert seen == [
        (send_token, [campaign_bounces.GMAIL_BOUNCE_READ_SCOPE]),
        (read_token, [campaign_bounces.GMAIL_BOUNCE_READ_SCOPE]),
    ]
    assert send_token.read_text() == "sender credential fixture"


def test_reader_authorization_refuses_to_replace_an_existing_token(tmp_path):
    destination = tmp_path / "token_bounce_credentials_account10.json"
    destination.write_text("existing credential fixture")
    with pytest.raises(authorize_bounce_reader.BounceAuthorizationError, match="ya existe"):
        authorize_bounce_reader.authorize_sender(tmp_path / "unused.json", "a@example.org", destination)
    assert destination.read_text() == "existing credential fixture"
