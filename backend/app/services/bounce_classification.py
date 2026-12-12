"""Classify delivery failures and suggest conservative domain typo corrections."""

import re
from typing import Literal


BounceType = Literal["hard", "soft", "policy", "unknown"]

_SMTP_PREFIX = re.compile(r"^(?:[45]\d{2}(?:\s+|-))?([45]\.\d{1,3}\.\d{1,3})(?:\s+|$)")
_BASIC_SMTP_PREFIX = re.compile(r"^[45]\d{2}(?:\s+|-)")
_ADDRESS_FAILURES = {"5.1.1", "5.1.2", "5.1.3", "5.1.6", "5.1.10"}
_POLICY = re.compile(
    r"^(?:message (?:not allowed|blocked|rejected)|delivery not authori[sz]ed)\b"
    r"|(?:^|:\s*)block(?:ed)? by override\b"
    r"|\b(?:authentication failed|failed (?:SPF|DKIM|DMARC)|detected as spam)\b",
    re.IGNORECASE,
)
_TEMPORARY = re.compile(
    r"\b(?:mailbox (?:is )?full|rate[ -]limit(?:ed| exceeded)|temporarily unavailable)\b", re.IGNORECASE,
)
_INVALID_ADDRESS = re.compile(
    r"^(?:address not found|user unknown|unknown user|no such (?:user|mailbox)"
    r"|recipient address rejected: user unknown|(?:recipient(?:'s)? )?domain does not exist)\b",
    re.IGNORECASE,
)

# Explicit, familiar misspellings only. Never infer the mailbox name or choose a similar private domain.
_PROVIDER_TYPOS = {
    "gamil.com": "gmail.com",
    "gmial.com": "gmail.com",
    "gmail.con": "gmail.com",
    "hotmial.com": "hotmail.com",
    "hotmail.con": "hotmail.com",
    "outlok.com": "outlook.com",
    "outlook.con": "outlook.com",
    "yaho.com": "yahoo.com",
    "yahoo.con": "yahoo.com",
    "icoud.com": "icloud.com",
    "icloud.con": "icloud.com",
}
_LOCAL_PART = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*")


def classify_bounce(status_code: str | None, diagnostic: str | None) -> BounceType:
    reply = (diagnostic or "").strip()
    enhanced_reply = _SMTP_PREFIX.match(reply)
    if enhanced_reply:
        status_code = enhanced_reply[1]
        message = reply[enhanced_reply.end():]
    else:
        message = _BASIC_SMTP_PREFIX.sub("", reply)

    if _TEMPORARY.search(message) or status_code in {"4.2.2", "5.2.2"}:
        return "soft"
    if _POLICY.search(message) or (status_code or "").startswith(("4.7.", "5.7.")):
        return "policy"
    if status_code in _ADDRESS_FAILURES or _INVALID_ADDRESS.match(message):
        return "hard"
    if (status_code or "").startswith("4."):
        return "soft"
    return "unknown"


def suggest_email_domain_correction(email: str) -> str | None:
    local, _, domain = email.strip().rpartition("@")
    corrected_domain = _PROVIDER_TYPOS.get(domain.lower())
    if corrected_domain and len(local) <= 64 and _LOCAL_PART.fullmatch(local):
        return f"{local}@{corrected_domain}"
    return None
