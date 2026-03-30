import sys
from pathlib import Path


REPO_PARENT = Path(__file__).resolve().parents[1]
if str(REPO_PARENT) not in sys.path:
    sys.path.insert(0, str(REPO_PARENT))

import transcription_callback as callback  # noqa: E402


def test_extract_summary_bullets_prefers_html_list_items():
    html = """
    <ul>
      <li>First point</li>
      <li>Second point</li>
    </ul>
    """

    assert callback.extract_summary_bullets(html) == ["First point", "Second point"]


def test_send_transcription_event_uses_bearer_token(monkeypatch):
    recorded = {}

    class DummyResponse:
        status_code = 202

    def fake_post(url, json, headers, timeout):
        recorded["url"] = url
        recorded["json"] = json
        recorded["headers"] = headers
        recorded["timeout"] = timeout
        return DummyResponse()

    monkeypatch.setattr(callback.requests, "post", fake_post)
    monkeypatch.setenv("TRANSCRIPTION_INTEGRATION_ENABLED", "1")

    ok = callback.send_transcription_event(
        workflow="transcribedeep",
        source_url="https://youtu.be/demo",
        video_title="Demo",
        summary_bullets=["One", "Two"],
        callback_url="https://xfi.example/api/integrations/transcription-events",
        token="shared-secret",
    )

    assert ok is True
    assert recorded["url"] == "https://xfi.example/api/integrations/transcription-events"
    assert recorded["headers"]["Authorization"] == "Bearer shared-secret"
    assert recorded["json"]["workflow"] == "transcribedeep"
    assert recorded["json"]["summary_bullets"] == ["One", "Two"]
