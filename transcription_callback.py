#!/usr/bin/env python3
"""Shared callback helper for posting transcription completion events to X Feed Intel."""

from __future__ import annotations

import html
import os
import re
import secrets
import time
from datetime import datetime
from typing import Optional

import requests

# Simple env var access
TRANSCRIPTION_INTEGRATION_TOKEN = os.environ.get("TRANSCRIPTION_INTEGRATION_TOKEN", "")
TRANSCRIPTION_CALLBACK_URL = os.environ.get("TRANSCRIPTION_CALLBACK_URL", "")


def infer_source_type(url: Optional[str]) -> Optional[str]:
    raw = str(url or "").strip().lower()
    if not raw:
        return None
    if "youtube.com/" in raw or "youtu.be/" in raw:
        return "youtube"
    if "x.com/" in raw or "twitter.com/" in raw:
        return "x_video"
    return "external"


def _strip_html(value: str) -> str:
    text = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", value, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def extract_summary_bullets(summary_html: Optional[str], max_bullets: int = 8) -> list[str]:
    """Best-effort extraction of bullet points from summary HTML."""
    raw = str(summary_html or "").strip()
    if not raw:
        return []

    bullets: list[str] = []

    # Prefer explicit list items.
    for li in re.findall(r"<li[^>]*>(.*?)</li>", raw, flags=re.IGNORECASE | re.DOTALL):
        t = _strip_html(li)
        if t and t not in bullets:
            bullets.append(t)
        if len(bullets) >= max_bullets:
            return bullets

    if bullets:
        return bullets

    # Fallback: numbered headings / lines.
    text = _strip_html(raw)
    if not text:
        return []
    parts = re.split(r"(?:(?<=\.)\s+|\n+)", text)
    for part in parts:
        line = part.strip(" -\t")
        if not line:
            continue
        if re.match(r"^\d+[\.\)]\s*", line):
            line = re.sub(r"^\d+[\.\)]\s*", "", line).strip()
        if len(line) < 6:
            continue
        if line not in bullets:
            bullets.append(line)
        if len(bullets) >= max_bullets:
            break
    return bullets


def _build_event_id(workflow: str, source_url: str, topic_id_hint: Optional[int] = None) -> str:
    stamp = int(time.time())
    suffix = secrets.token_hex(4)
    hint = f"-t{int(topic_id_hint)}" if topic_id_hint is not None else ""
    wf = re.sub(r"[^a-z0-9_-]+", "-", (workflow or "workflow").strip().lower())
    return f"{wf}{hint}-{stamp}-{suffix}"


def send_transcription_event(
    *,
    workflow: str,
    source_url: str,
    video_title: str,
    summary_html: Optional[str] = None,
    summary_bullets: Optional[list[str]] = None,
    sender_email: Optional[str] = None,
    source_type: Optional[str] = None,
    topic_id_hint: Optional[int] = None,
    event_id: Optional[str] = None,
    completed_at: Optional[str] = None,
    callback_url: Optional[str] = None,
    token: Optional[str] = None,
) -> bool:
    """
    Post a transcription completion event.
    Returns True when callback is accepted (2xx), else False.
    """
    enabled = os.environ.get("TRANSCRIPTION_INTEGRATION_ENABLED", "1").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if not enabled:
        return False

    target_url = (
        callback_url
        or os.environ.get("TRANSCRIPTION_CALLBACK_URL", "")
    ).strip()
    auth_token = (
        token
        or os.environ.get("TRANSCRIPTION_INTEGRATION_TOKEN", "")
    ).strip()
    if not target_url or not auth_token:
        return False

    bullets = [str(b).strip() for b in (summary_bullets or []) if str(b).strip()]
    if not bullets and summary_html:
        bullets = extract_summary_bullets(summary_html)

    payload = {
        "event_id": event_id or _build_event_id(workflow, source_url, topic_id_hint=topic_id_hint),
        "workflow": workflow,
        "source_url": source_url,
        "source_type": source_type or infer_source_type(source_url),
        "video_title": video_title,
        "summary_bullets": bullets,
        "summary_html": summary_html,
        "sender_email": sender_email,
        "completed_at": completed_at or datetime.utcnow().isoformat(),
    }
    if topic_id_hint is not None:
        payload["topic_id_hint"] = int(topic_id_hint)

    timeout = float(os.environ.get("TRANSCRIPTION_CALLBACK_TIMEOUT_SEC", "10") or 10)
    headers = {
        "Authorization": f"Bearer {auth_token}",
        "Content-Type": "application/json",
    }
    try:
        resp = requests.post(target_url, json=payload, headers=headers, timeout=timeout)
        return 200 <= resp.status_code < 300
    except Exception:
        return False
