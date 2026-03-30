"""Helpers for request authorization and workflow routing."""

from __future__ import annotations


WORKFLOW_SUBJECT_MAP = {
    "china888": "china888",
    "transcribedeep": "transcribedeep",
    "transcribeslide": "transcribeslide",
    "transcribeteam": "transcribeteam",
    "transcribe123": "transcribe123",
    "transcribe881": "transcribe881",
}


def parse_authorized_senders(raw: str | None) -> set[str]:
    """Parse AUTHORIZED_SENDERS into a normalized set."""
    return {s.strip().lower() for s in str(raw or "").split(",") if s.strip()}


def has_authorization_config(authorized_senders: set[str], authorized_domain: str | None) -> bool:
    """Require at least one authorization control before startup."""
    return bool(authorized_senders or str(authorized_domain or "").strip())


def is_authorized_sender(
    email_address: str | None,
    authorized_senders: set[str],
    authorized_domain: str | None = None,
) -> bool:
    """Check if email is explicitly authorized or falls under an allowed domain."""
    email_lower = str(email_address or "").strip().lower()
    if not email_lower:
        return False
    if email_lower in authorized_senders:
        return True
    domain = str(authorized_domain or "").strip().lower()
    if domain and email_lower.endswith(f"@{domain}"):
        return True
    return False


def is_digest_subject(subject: str | None) -> bool:
    """Return True when the workflow subject is in digest mode."""
    return "-digest" in str(subject or "").strip().lower()


def workflow_from_subject(subject: str | None) -> str | None:
    """Return the workflow type for a subject line, if any."""
    subject_lower = str(subject or "").strip().lower()
    for key, workflow in WORKFLOW_SUBJECT_MAP.items():
        if f"{key}-digest" in subject_lower:
            return workflow
    for key, workflow in WORKFLOW_SUBJECT_MAP.items():
        if key in subject_lower:
            return workflow
    return None


def subjects_to_search() -> list[str]:
    """Return the IMAP subject filters used for normal polling."""
    ordered = list(WORKFLOW_SUBJECT_MAP)
    return [f"{name}-digest" for name in ordered] + ordered


def fallback_digest_subjects() -> list[str]:
    """Return the safer digest-only search filters used on high-volume fallback."""
    return [f"{name}-digest" for name in WORKFLOW_SUBJECT_MAP]


def should_trigger_digest_safe_mode(message_count: int, *, threshold: int = 50) -> bool:
    """Use digest-only fallback when IMAP search returns suspiciously many matches."""
    return int(message_count) > int(threshold)
