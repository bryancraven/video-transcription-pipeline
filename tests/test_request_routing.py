import sys
from pathlib import Path


REPO_PARENT = Path(__file__).resolve().parents[1]
if str(REPO_PARENT) not in sys.path:
    sys.path.insert(0, str(REPO_PARENT))

from request_routing import (  # noqa: E402
    fallback_digest_subjects,
    has_authorization_config,
    is_authorized_sender,
    is_digest_subject,
    parse_authorized_senders,
    should_trigger_digest_safe_mode,
    subjects_to_search,
    workflow_from_subject,
)


def test_parse_authorized_senders_normalizes_and_filters_empty_values():
    senders = parse_authorized_senders(" Alice@Example.com, bob@example.com, , ")

    assert senders == {"alice@example.com", "bob@example.com"}


def test_authorized_sender_accepts_explicit_and_domain_matches():
    senders = {"alice@example.com"}

    assert is_authorized_sender("alice@example.com", senders, "")
    assert is_authorized_sender("bob@corp.example", senders, "corp.example")
    assert not is_authorized_sender("mallory@other.example", senders, "corp.example")


def test_authorization_config_requires_sender_or_domain():
    assert not has_authorization_config(set(), "")
    assert has_authorization_config({"alice@example.com"}, "")
    assert has_authorization_config(set(), "corp.example")


def test_workflow_and_digest_detection_cover_all_supported_subjects():
    assert is_digest_subject("transcribe123-digest")
    assert workflow_from_subject("please run transcribeslide-digest now") == "transcribeslide"
    assert workflow_from_subject("RE: transcribeteam") == "transcribeteam"
    assert workflow_from_subject("china888 for this link") == "china888"
    assert workflow_from_subject("unrelated subject") is None


def test_subject_search_lists_include_all_digest_workflows():
    search_terms = subjects_to_search()
    fallback_terms = fallback_digest_subjects()

    assert "transcribeslide-digest" in search_terms
    assert "china888-digest" in search_terms
    assert "transcribeslide-digest" in fallback_terms
    assert "china888-digest" in fallback_terms


def test_digest_safe_mode_threshold_defaults_to_fifty():
    assert not should_trigger_digest_safe_mode(50)
    assert should_trigger_digest_safe_mode(51)
