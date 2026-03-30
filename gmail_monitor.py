#!/usr/bin/env python3

import imaplib
import email
import re
import time
import logging
import traceback
import smtplib
import uuid
import json
import os
import tempfile
from concurrent.futures import ThreadPoolExecutor
from email.header import decode_header
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime, timedelta
import threading
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError

import subprocess
import signal
import glob as glob_module

from dotenv import load_dotenv
load_dotenv()
from transcribe_video import process_video_url
from transcribe123 import process_video_url as process_video_url_with_summary
from transcribe123 import process_video_url_team
from transcribedeep import process_video_url as process_video_url_deep
from transcribe_chinese import process_video_url as process_video_url_chinese
from transcribeslide import process_video_url as process_video_url_slide
from transcribe_digest import process_digest

# Use centralized logging configuration
from logging_config import setup_service_logging

# Set up logging with centralized configuration
logger = setup_service_logging('gmail_monitor')

# Persistent executor for transcription tasks (fire-and-forget)
transcription_executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix='transcribe')

# WHITELIST of authorized senders for transcription requests
# Only these email addresses are allowed to trigger transcription processing
_raw_senders = os.environ.get("AUTHORIZED_SENDERS", "")
AUTHORIZED_SENDERS = {s.strip().lower() for s in _raw_senders.split(",") if s.strip()}

# Live stream monitoring constants
LIVE_POLL_INTERVAL_SECONDS = 180   # 3 minutes between live status checks
LIVE_BUFFER_MINUTES = 15           # Wait after stream ends for VOD processing
MAX_MONITORING_HOURS = 12          # Safety cutoff - stop monitoring after this
PENDING_LIVE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'pending_live.json')

# Live stream recording constants
LIVE_RECORDING_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'live_recordings')
RECORDING_STALE_MINUTES = 2        # Kill recording if no file writes for this long

def validate_required_env_vars():
    """Check all required environment variables are set. Logs errors and returns False if any are missing."""
    required = {
        "OPENAI_API_KEY": "OpenAI API — used for speaker identification",
        "ANTHROPIC_API_KEY": "Anthropic API — used for summary generation",
        "ASSEMBLYAI_API_KEY": "AssemblyAI — used for audio transcription",
        "GMAIL_ADDRESS": "Gmail address to monitor for transcription requests",
        "GMAIL_APP_PASSWORD": "Gmail App Password for IMAP/SMTP auth",
    }
    missing = [f"  {k} ({desc})" for k, desc in required.items() if not os.environ.get(k)]
    if missing:
        logger.error("Missing required environment variables — set these in .env before starting:")
        for line in missing:
            logger.error(line)
        return False
    return True


def is_authorized_sender(email_address: str) -> bool:
    """Check if email is from an authorized sender."""
    if not email_address:
        return False
    email_lower = email_address.lower()
    if email_lower in AUTHORIZED_SENDERS:
        return True
    authorized_domain = os.environ.get("AUTHORIZED_DOMAIN", "")
    if authorized_domain and email_lower.endswith(f"@{authorized_domain}"):
        return True
    return False


def is_youtube_url(url):
    """Check if a URL is a YouTube URL."""
    if not url:
        return False
    return any(domain in url.lower() for domain in ['youtube.com', 'youtu.be'])


def _extract_title_from_url(url):
    """Try to get a video title via flat extraction, falling back to video ID."""
    try:
        with YoutubeDL({'quiet': True, 'no_warnings': True, 'extract_flat': True}) as ydl:
            info = ydl.extract_info(url, download=False)
            title = info.get('title')
            if title:
                return title
    except Exception:
        pass
    # Fallback: extract video ID from URL
    match = re.search(r'(?:v=|youtu\.be/)([a-zA-Z0-9_-]{11})', url)
    return f'Video {match.group(1)}' if match else 'Unknown Title'


def check_live_status(url):
    """Check if a YouTube video is currently live or upcoming.

    Returns (live_status, video_title) where live_status is one of:
    'is_live', 'is_upcoming', 'was_live', 'post_live', 'not_live', 'unknown'
    """
    try:
        ydl_opts = {
            'quiet': True,
            'no_warnings': True,
            'skip_download': True,
            'socket_timeout': 30,
            'ignore_no_formats_error': True,
        }
        with YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            live_status = info.get('live_status', 'unknown')
            video_title = info.get('title', 'Unknown Title')
            is_live = info.get('is_live', False)

            # Normalize: yt-dlp uses 'is_live' bool and 'live_status' string
            if live_status in ('is_live', 'is_upcoming', 'was_live', 'post_live', 'not_live'):
                return live_status, video_title
            elif is_live:
                return 'is_live', video_title
            elif live_status is None:
                return 'not_live', video_title
            else:
                return 'unknown', video_title
    except DownloadError as e:
        error_msg = str(e).lower()
        upcoming_patterns = [
            'this live event will begin in',
            'premieres in',
            'live event will begin shortly',
        ]
        if any(pattern in error_msg for pattern in upcoming_patterns):
            title = _extract_title_from_url(url)
            logger.info(f"Detected upcoming live stream from error message for {url}: {title}")
            return 'is_upcoming', title
        logger.warning(f"DownloadError checking live status for {url}: {e}")
        return 'unknown', 'Unknown Title'
    except Exception as e:
        logger.warning(f"Failed to check live status for {url}: {e}")
        return 'unknown', 'Unknown Title'


def load_pending_live_streams():
    """Load pending live streams from disk. Returns list of stream dicts."""
    if not os.path.exists(PENDING_LIVE_FILE):
        return []
    try:
        with open(PENDING_LIVE_FILE, 'r') as f:
            data = json.load(f)
        return data.get('streams', [])
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        logger.error(f"Corrupted pending_live.json: {e} - backing up and resetting")
        try:
            bak_path = PENDING_LIVE_FILE + '.bak'
            os.rename(PENDING_LIVE_FILE, bak_path)
            logger.info(f"Backed up corrupted file to {bak_path}")
        except OSError:
            pass
        return []


def save_pending_live_streams(streams):
    """Atomically write pending live streams to disk."""
    data = {'version': 1, 'streams': streams}
    dir_path = os.path.dirname(PENDING_LIVE_FILE)
    try:
        fd, tmp_path = tempfile.mkstemp(dir=dir_path, suffix='.tmp')
        try:
            with os.fdopen(fd, 'w') as f:
                json.dump(data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.rename(tmp_path, PENDING_LIVE_FILE)
        except:
            # Clean up temp file on failure
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
    except Exception as e:
        logger.error(f"Failed to save pending_live.json: {e}")


def send_live_stream_detected_email(sender_email, url, video_title, live_status):
    """Send notification that a live/upcoming stream was detected and will be monitored."""
    status_text = "currently live" if live_status == 'is_live' else "scheduled (upcoming)"

    html_body = f"""<!DOCTYPE html>
<html>
<head>
    <style>
        body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; }}
        .container {{ max-width: 600px; margin: 0 auto; padding: 20px; }}
        .header {{ background-color: #0066cc; color: white; padding: 15px; border-radius: 5px 5px 0 0; }}
        .content {{ background-color: #f8f9fa; padding: 20px; border: 1px solid #ddd; }}
        .info-box {{ background-color: #d4edda; border: 1px solid #28a745; padding: 15px; margin: 15px 0; border-radius: 5px; }}
        .url {{ word-break: break-all; color: #0066cc; }}
        .footer {{ font-size: 12px; color: #666; margin-top: 20px; padding-top: 15px; border-top: 1px solid #ddd; }}
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <h2 style="margin: 0;">Live Stream Detected</h2>
        </div>
        <div class="content">
            <p><strong>Title:</strong> {video_title}</p>
            <p><strong>URL:</strong> <a href="{url}" class="url">{url}</a></p>
            <p><strong>Status:</strong> {status_text}</p>

            <div class="info-box">
                <strong>What happens next:</strong><br>
                We'll record this stream live and automatically transcribe it as soon as it ends.
                You'll receive the transcription email once complete.
            </div>

            <p>Monitoring will continue for up to {MAX_MONITORING_HOURS} hours. If the stream
            hasn't ended by then, you'll receive a timeout notification.</p>

            <div class="footer">
                <p>Monitoring started: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}</p>
            </div>
        </div>
    </div>
</body>
</html>"""

    try:
        msg = MIMEMultipart('alternative')
        msg['Subject'] = f"Live Stream Detected: {video_title[:60]}"
        msg['From'] = os.environ["GMAIL_ADDRESS"]
        msg['To'] = sender_email

        plain_text = (
            f"Live Stream Detected\n\n"
            f"Title: {video_title}\n"
            f"URL: {url}\n"
            f"Status: {status_text}\n\n"
            f"We'll record this stream live and automatically transcribe it as soon as it ends. "
            f"You'll receive the transcription once complete.\n\n"
            f"Monitoring will continue for up to {MAX_MONITORING_HOURS} hours."
        )

        msg.attach(MIMEText(plain_text, 'plain'))
        msg.attach(MIMEText(html_body, 'html'))

        with smtplib.SMTP_SSL('smtp.gmail.com', 465) as server:
            server.login(os.environ["GMAIL_ADDRESS"], os.environ["GMAIL_APP_PASSWORD"])
            server.sendmail(os.environ["GMAIL_ADDRESS"], [sender_email], msg.as_string())

        logger.info(f"Live stream detected email sent to {sender_email}")
        return True
    except Exception as e:
        logger.error(f"Failed to send live stream detected email: {e}")
        return False


def send_live_stream_timeout_email(sender_email, url, video_title):
    """Send notification that monitoring timed out after MAX_MONITORING_HOURS."""
    html_body = f"""<!DOCTYPE html>
<html>
<head>
    <style>
        body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; }}
        .container {{ max-width: 600px; margin: 0 auto; padding: 20px; }}
        .header {{ background-color: #ffc107; color: #333; padding: 15px; border-radius: 5px 5px 0 0; }}
        .content {{ background-color: #f8f9fa; padding: 20px; border: 1px solid #ddd; }}
        .warning-box {{ background-color: #fff3cd; border: 1px solid #ffc107; padding: 15px; margin: 15px 0; border-radius: 5px; }}
        .url {{ word-break: break-all; color: #0066cc; }}
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <h2 style="margin: 0;">Live Stream Monitoring Timed Out</h2>
        </div>
        <div class="content">
            <p><strong>Title:</strong> {video_title}</p>
            <p><strong>URL:</strong> <a href="{url}" class="url">{url}</a></p>

            <div class="warning-box">
                Monitoring has been active for over {MAX_MONITORING_HOURS} hours without the stream ending.
                Monitoring has been stopped as a safety measure.<br><br>
                <strong>To transcribe:</strong> Once the stream has ended and the VOD is available,
                please re-send your transcription request.
            </div>
        </div>
    </div>
</body>
</html>"""

    try:
        msg = MIMEMultipart('alternative')
        msg['Subject'] = f"Monitoring Timed Out: {video_title[:60]}"
        msg['From'] = os.environ["GMAIL_ADDRESS"]
        msg['To'] = sender_email

        plain_text = (
            f"Live Stream Monitoring Timed Out\n\n"
            f"Title: {video_title}\n"
            f"URL: {url}\n\n"
            f"Monitoring has been active for over {MAX_MONITORING_HOURS} hours without the stream ending. "
            f"Monitoring has been stopped.\n\n"
            f"To transcribe: Once the stream has ended and the VOD is available, "
            f"please re-send your transcription request."
        )

        msg.attach(MIMEText(plain_text, 'plain'))
        msg.attach(MIMEText(html_body, 'html'))

        with smtplib.SMTP_SSL('smtp.gmail.com', 465) as server:
            server.login(os.environ["GMAIL_ADDRESS"], os.environ["GMAIL_APP_PASSWORD"])
            server.sendmail(os.environ["GMAIL_ADDRESS"], [sender_email], msg.as_string())

        logger.info(f"Live stream timeout email sent to {sender_email}")
        return True
    except Exception as e:
        logger.error(f"Failed to send live stream timeout email: {e}")
        return False


def send_live_stream_failed_email(sender_email, url, video_title):
    """Send notification that live stream monitoring failed (could not determine status)."""
    html_body = f"""<!DOCTYPE html>
<html>
<head>
    <style>
        body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; }}
        .container {{ max-width: 600px; margin: 0 auto; padding: 20px; }}
        .header {{ background-color: #dc3545; color: white; padding: 15px; border-radius: 5px 5px 0 0; }}
        .content {{ background-color: #f8f9fa; padding: 20px; border: 1px solid #ddd; }}
        .error-box {{ background-color: #f8d7da; border: 1px solid #dc3545; padding: 15px; margin: 15px 0; border-radius: 5px; }}
        .url {{ word-break: break-all; color: #0066cc; }}
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <h2 style="margin: 0;">Live Stream Monitoring Failed</h2>
        </div>
        <div class="content">
            <p><strong>Title:</strong> {video_title}</p>
            <p><strong>URL:</strong> <a href="{url}" class="url">{url}</a></p>

            <div class="error-box">
                We were unable to determine the stream status after multiple attempts.
                The video may have been deleted, made private, or the URL may be invalid.<br><br>
                <strong>To transcribe:</strong> Please verify the URL is correct and re-send
                your transcription request.
            </div>
        </div>
    </div>
</body>
</html>"""

    try:
        msg = MIMEMultipart('alternative')
        msg['Subject'] = f"Monitoring Failed: {video_title[:60]}"
        msg['From'] = os.environ["GMAIL_ADDRESS"]
        msg['To'] = sender_email

        plain_text = (
            f"Live Stream Monitoring Failed\n\n"
            f"Title: {video_title}\n"
            f"URL: {url}\n\n"
            f"We were unable to determine the stream status after multiple attempts. "
            f"The video may have been deleted, made private, or the URL may be invalid.\n\n"
            f"To transcribe: Please verify the URL is correct and re-send your request."
        )

        msg.attach(MIMEText(plain_text, 'plain'))
        msg.attach(MIMEText(html_body, 'html'))

        with smtplib.SMTP_SSL('smtp.gmail.com', 465) as server:
            server.login(os.environ["GMAIL_ADDRESS"], os.environ["GMAIL_APP_PASSWORD"])
            server.sendmail(os.environ["GMAIL_ADDRESS"], [sender_email], msg.as_string())

        logger.info(f"Live stream failed email sent to {sender_email}")
        return True
    except Exception as e:
        logger.error(f"Failed to send live stream failed email: {e}")
        return False


def start_live_recording(stream):
    """Spawn yt-dlp --live-from-start as a subprocess to record a live stream.

    Updates the stream dict in-place with recording_pid, recording_file, recording_dir, status.
    Returns True if recording started successfully, False otherwise.
    """
    url = stream['url']
    stream_id = stream['id']

    # Create a dedicated directory for this recording
    recording_dir = os.path.join(LIVE_RECORDING_DIR, stream_id)
    os.makedirs(recording_dir, exist_ok=True)

    output_template = os.path.join(recording_dir, 'stream_audio.%(ext)s')

    cmd = [
        'yt-dlp',
        '--live-from-start',
        '--wait-for-video', '60',
        '-f', 'bestaudio/best',
        '--no-part',
        '-o', output_template,
        url,
    ]

    try:
        logger.info(f"Starting live recording for {url}: {' '.join(cmd)}")
        stderr_log_path = os.path.join(recording_dir, 'yt-dlp.log')
        stderr_log = open(stderr_log_path, 'w')
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=stderr_log,
            start_new_session=True,  # Detach from parent process group
        )

        stream['recording_pid'] = proc.pid
        stream['recording_dir'] = recording_dir
        stream['recording_file'] = None  # Will be populated when file appears
        stream['status'] = 'recording'
        logger.info(f"Live recording started (PID={proc.pid}) for {url}")
        return True

    except Exception as e:
        logger.error(f"Failed to start live recording for {url}: {e}")
        return False


def find_recording_file(recording_dir):
    """Find the recording output file in the recording directory.

    Returns the path to the file or None if not found.
    """
    if not recording_dir or not os.path.isdir(recording_dir):
        return None

    # yt-dlp will create stream_audio.<ext> (webm, m4a, mp4, etc.)
    for pattern in ['stream_audio.*']:
        matches = glob_module.glob(os.path.join(recording_dir, pattern))
        # Filter out .part files (incomplete downloads)
        matches = [m for m in matches if not m.endswith('.part')]
        if matches:
            # Return the largest file (in case of multiple)
            return max(matches, key=os.path.getsize)

    return None


def check_recording_finished(stream):
    """Check if a recording subprocess has finished or is stale.

    Returns one of: 'still_recording', 'finished', 'stale', 'failed'
    """
    pid = stream.get('recording_pid')
    recording_dir = stream.get('recording_dir')

    if not pid:
        # No PID (e.g., after service restart) - check if we have a usable file
        recording_file = stream.get('recording_file') or find_recording_file(recording_dir)
        if recording_file and os.path.exists(recording_file) and os.path.getsize(recording_file) > 0:
            stream['recording_file'] = recording_file
            return 'finished'
        return 'failed'

    # Check if process is still alive
    try:
        os.kill(pid, 0)  # Signal 0 = just check existence
        process_alive = True
    except (OSError, ProcessLookupError):
        process_alive = False

    # Find recording file
    recording_file = find_recording_file(recording_dir)

    if not process_alive:
        if recording_file and os.path.getsize(recording_file) > 0:
            stream['recording_file'] = recording_file
            return 'finished'
        else:
            return 'failed'

    # Process is still alive - check for staleness
    if recording_file:
        stream['recording_file'] = recording_file
        try:
            mtime = os.path.getmtime(recording_file)
            age_minutes = (time.time() - mtime) / 60
            if age_minutes > RECORDING_STALE_MINUTES:
                logger.warning(f"Recording file stale ({age_minutes:.0f}min since last write): {recording_file}")
                return 'stale'
        except OSError:
            pass
        return 'still_recording'
    else:
        # Process alive but no file yet - could be waiting for stream to start
        return 'still_recording'


def convert_recording_to_mp3(raw_file, output_dir):
    """Convert a raw recording file (webm/m4a/mp4/etc.) to MP3 using ffmpeg.

    Returns the MP3 path or None on failure.
    """
    if not raw_file or not os.path.exists(raw_file):
        logger.error(f"Recording file not found: {raw_file}")
        return None

    base_name = os.path.splitext(os.path.basename(raw_file))[0]
    mp3_path = os.path.join(output_dir, f"{base_name}.mp3")

    cmd = [
        'ffmpeg', '-y',
        '-i', raw_file,
        '-vn',
        '-acodec', 'libmp3lame',
        '-q:a', '2',
        mp3_path,
    ]

    try:
        logger.info(f"Converting recording to MP3: {raw_file} -> {mp3_path}")
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if result.returncode != 0:
            logger.error(f"ffmpeg conversion failed (rc={result.returncode}): {result.stderr[:500]}")
            return None

        if os.path.exists(mp3_path) and os.path.getsize(mp3_path) > 0:
            logger.info(f"Successfully converted to MP3: {mp3_path} ({os.path.getsize(mp3_path)} bytes)")
            return mp3_path
        else:
            logger.error("MP3 file not found or empty after conversion")
            return None

    except subprocess.TimeoutExpired:
        logger.error("ffmpeg conversion timed out (600s)")
        return None
    except Exception as e:
        logger.error(f"ffmpeg conversion error: {e}")
        return None


def is_ytdlp_process(pid):
    """Check if a PID belongs to a yt-dlp process by reading /proc/<pid>/cmdline."""
    try:
        with open(f'/proc/{pid}/cmdline', 'rb') as f:
            cmdline = f.read().decode('utf-8', errors='replace')
        return 'yt-dlp' in cmdline or 'yt_dlp' in cmdline
    except (OSError, IOError):
        return False


def kill_recording_process(pid):
    """Kill a recording subprocess by PID. Returns True if killed or already dead."""
    if not pid:
        return True
    if not is_ytdlp_process(pid):
        logger.warning(f"PID={pid} is not a yt-dlp process, skipping kill")
        return True
    try:
        os.kill(pid, signal.SIGTERM)
        # Give it a moment to exit gracefully
        time.sleep(2)
        try:
            os.kill(pid, signal.SIGKILL)
        except (OSError, ProcessLookupError):
            pass  # Already dead
        logger.info(f"Killed recording process PID={pid}")
        return True
    except (OSError, ProcessLookupError):
        logger.info(f"Recording process PID={pid} already dead")
        return True


def add_pending_live_stream(url, sender_email, workflow_type, video_title, sender_message=None):
    """Add a live stream to the pending monitoring list.

    Returns True if added as new, 'merged' if sender was added to existing stream, False if duplicate.
    """
    streams = load_pending_live_streams()

    # Dedup: check if URL already being monitored
    for s in streams:
        if s['url'] == url:
            # Backward compat: migrate old sender_email to sender_emails
            sender_emails = s.get('sender_emails', [s.get('sender_email', '')])
            if sender_email in sender_emails:
                logger.info(f"Live stream already being monitored for {sender_email}: {url}")
                return False
            # New sender for same URL — merge
            sender_emails.append(sender_email)
            s['sender_emails'] = sender_emails
            save_pending_live_streams(streams)
            logger.info(f"Merged sender {sender_email} into existing live stream monitoring: {url}")
            return 'merged'

    entry = {
        'id': str(uuid.uuid4()),
        'url': url,
        'sender_emails': [sender_email],
        'workflow_type': workflow_type,
        'sender_message': sender_message,
        'video_title': video_title,
        'detected_at': datetime.now().isoformat(),
        'last_checked_at': datetime.now().isoformat(),
        'stream_ended_at': None,
        'buffer_until': None,
        'check_count': 0,
        'unknown_count': 0,
        'status': 'monitoring',
        'recording_pid': None,
        'recording_file': None,
        'recording_dir': None,
    }
    streams.append(entry)
    save_pending_live_streams(streams)
    logger.info(f"Added live stream to monitoring: {url} (workflow={workflow_type}, sender={sender_email})")
    return True


def poll_pending_live_streams(executor):
    """Poll all pending live streams and dispatch completed ones for transcription.

    Called from the main loop every LIVE_POLL_INTERVAL_SECONDS.
    """
    streams = load_pending_live_streams()
    if not streams:
        return

    now = datetime.now()
    modified = False
    to_remove = []

    for stream in streams:
        stream_id = stream['id']
        url = stream['url']
        detected_at = datetime.fromisoformat(stream['detected_at'])
        hours_elapsed = (now - detected_at).total_seconds() / 3600

        # Safety timeout
        if hours_elapsed > MAX_MONITORING_HOURS:
            logger.warning(f"Live stream monitoring timed out after {hours_elapsed:.1f}h: {url}")
            # Kill recording process if active
            if stream.get('recording_pid'):
                kill_recording_process(stream['recording_pid'])
            sender_emails = stream.get('sender_emails', [stream.get('sender_email', '')])
            for addr in sender_emails:
                send_live_stream_timeout_email(addr, url, stream['video_title'])
            to_remove.append(stream_id)
            modified = True
            continue

        if stream['status'] == 'recording':
            # Check if yt-dlp recording subprocess has finished
            rec_status = check_recording_finished(stream)
            modified = True

            if rec_status == 'still_recording':
                rec_file = stream.get('recording_file')
                if rec_file:
                    try:
                        size_mb = os.path.getsize(rec_file) / (1024 * 1024)
                        logger.info(f"Recording in progress ({size_mb:.1f}MB): {url}")
                    except OSError:
                        logger.info(f"Recording in progress: {url}")
                else:
                    logger.info(f"Recording subprocess alive, waiting for file: {url}")
                continue

            elif rec_status in ('finished', 'stale'):
                if rec_status == 'stale':
                    logger.warning(f"Recording stale, killing process and using partial file: {url}")
                    kill_recording_process(stream.get('recording_pid'))

                recording_file = stream.get('recording_file')
                if recording_file and os.path.exists(recording_file) and os.path.getsize(recording_file) > 0:
                    # Convert to MP3 and dispatch transcription
                    recording_dir = stream.get('recording_dir', os.path.dirname(recording_file))
                    mp3_path = convert_recording_to_mp3(recording_file, recording_dir)
                    if mp3_path:
                        logger.info(f"Recording complete, dispatching transcription (no buffer needed): {url}")
                        sender_emails = stream.get('sender_emails', [stream.get('sender_email', '')])
                        for addr in sender_emails:
                            executor.submit(
                                process_task,
                                stream['url'],
                                addr,
                                stream['workflow_type'],
                                stream.get('sender_message'),
                                audio_file=mp3_path,
                                video_title=stream.get('video_title'),
                            )
                        to_remove.append(stream_id)
                        continue
                    else:
                        logger.warning(f"MP3 conversion failed, falling back to VOD polling: {url}")

                # Fall back to monitoring/VOD if conversion failed or no file
                logger.info(f"Recording fallback to VOD polling: {url}")
                stream['status'] = 'monitoring'
                stream['recording_pid'] = None
                stream['recording_file'] = None
                continue

            else:  # 'failed'
                logger.warning(f"Recording failed, falling back to VOD polling: {url}")
                stream['status'] = 'monitoring'
                stream['recording_pid'] = None
                stream['recording_file'] = None
                # Fall through to monitoring check below

        if stream['status'] == 'buffering':
            buffer_until = datetime.fromisoformat(stream['buffer_until'])
            if now >= buffer_until:
                # Buffer period elapsed - dispatch transcription
                logger.info(f"Buffer elapsed for live stream, dispatching transcription: {url}")
                sender_emails = stream.get('sender_emails', [stream.get('sender_email', '')])
                for addr in sender_emails:
                    executor.submit(
                        process_task,
                        stream['url'],
                        addr,
                        stream['workflow_type'],
                        stream.get('sender_message'),
                    )
                to_remove.append(stream_id)
                modified = True
            else:
                remaining = (buffer_until - now).total_seconds() / 60
                logger.info(f"Live stream buffering, {remaining:.0f}min remaining: {url}")
            continue

        # status == 'monitoring': check live status
        live_status, video_title = check_live_status(url)
        stream['last_checked_at'] = now.isoformat()
        stream['check_count'] = stream.get('check_count', 0) + 1
        modified = True

        # Update title if we got a better one
        if video_title and video_title != 'Unknown Title':
            stream['video_title'] = video_title

        logger.info(f"Live stream poll #{stream['check_count']}: {url} -> {live_status}")

        if live_status in ('is_live', 'is_upcoming'):
            # Stream is live/upcoming - try to start recording if not already
            if not stream.get('recording_pid'):
                if start_live_recording(stream):
                    modified = True
                    logger.info(f"Started recording for live stream: {url}")
                else:
                    logger.info(f"Could not start recording, will keep polling: {url}")
            continue
        elif live_status in ('was_live', 'post_live', 'not_live'):
            # Stream ended - start buffer period
            stream['stream_ended_at'] = now.isoformat()
            buffer_until = now + timedelta(minutes=LIVE_BUFFER_MINUTES)
            stream['buffer_until'] = buffer_until.isoformat()
            stream['status'] = 'buffering'
            logger.info(f"Live stream ended, buffering until {buffer_until.isoformat()}: {url}")
        elif live_status == 'unknown':
            # Could not determine status
            stream['unknown_count'] = stream.get('unknown_count', 0) + 1
            if stream['unknown_count'] >= 10:
                # Too many consecutive failures
                logger.error(f"Live stream status unknown after {stream['unknown_count']} attempts: {url}")
                sender_emails = stream.get('sender_emails', [stream.get('sender_email', '')])
                for addr in sender_emails:
                    send_live_stream_failed_email(addr, url, stream['video_title'])
                to_remove.append(stream_id)

    # Remove completed/failed streams
    if to_remove:
        streams = [s for s in streams if s['id'] not in to_remove]
        modified = True

    if modified:
        save_pending_live_streams(streams)


def send_failure_notification(url, error_message, workflow_type, sender_email,
                              admin_email=os.environ.get("ADMIN_EMAIL", "")):
    """Send failure notification to requestor AND admin when transcription fails.

    This helps users understand that their request was received but failed,
    and provides actionable information about common causes.
    """
    # Build recipient list (sender + admin if different)
    recipients = [sender_email]
    if admin_email and admin_email.lower() != sender_email.lower():
        recipients.append(admin_email)

    # Determine if this looks like a yt-dlp issue
    is_ytdlp_issue = any(err in error_message.lower() for err in
                         ['403', 'forbidden', 'sign in', 'bot', 'http error',
                          'unable to extract', 'video unavailable'])

    # Build HTML email body
    html_body = f"""<!DOCTYPE html>
<html>
<head>
    <style>
        body {{ font-family: Arial, sans-serif; line-height: 1.6; color: #333; }}
        .container {{ max-width: 600px; margin: 0 auto; padding: 20px; }}
        .header {{ background-color: #dc3545; color: white; padding: 15px; border-radius: 5px 5px 0 0; }}
        .content {{ background-color: #f8f9fa; padding: 20px; border: 1px solid #ddd; }}
        .error-box {{ background-color: #fff3cd; border: 1px solid #ffc107; padding: 15px; margin: 15px 0; border-radius: 5px; }}
        .url {{ word-break: break-all; color: #0066cc; }}
        .footer {{ font-size: 12px; color: #666; margin-top: 20px; padding-top: 15px; border-top: 1px solid #ddd; }}
        code {{ background-color: #e9ecef; padding: 2px 6px; border-radius: 3px; font-family: monospace; }}
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <h2 style="margin: 0;">⚠️ Transcription Failed</h2>
        </div>
        <div class="content">
            <p><strong>Workflow:</strong> {workflow_type}</p>
            <p><strong>URL:</strong> <a href="{url}" class="url">{url}</a></p>

            <div class="error-box">
                <strong>Error:</strong><br>
                <code>{error_message[:500]}{'...' if len(error_message) > 500 else ''}</code>
            </div>
"""

    if is_ytdlp_issue:
        html_body += """
            <h3>🔧 Likely Cause: yt-dlp needs updating</h3>
            <p>YouTube frequently changes their API, which breaks older versions of yt-dlp.
            The admin has been notified and yt-dlp will be updated automatically.</p>
            <p><strong>What to do:</strong> Please try again in 1-2 hours after the automatic update runs.</p>
"""
    else:
        html_body += """
            <h3>Common Causes</h3>
            <ul>
                <li><strong>Private/unlisted video:</strong> The video may require authentication</li>
                <li><strong>Geo-restricted content:</strong> The video may not be available in all regions</li>
                <li><strong>Invalid URL:</strong> Double-check that the URL is correct and complete</li>
                <li><strong>Platform not supported:</strong> Some platforms may not be supported</li>
            </ul>
"""

    html_body += f"""
            <div class="footer">
                <p>This notification was sent to: {', '.join(recipients)}</p>
                <p>Original request from: {sender_email}</p>
            </div>
        </div>
    </div>
</body>
</html>
"""

    try:
        msg = MIMEMultipart('alternative')
        msg['Subject'] = f"❌ Transcription Failed: {workflow_type}"
        msg['From'] = os.environ["GMAIL_ADDRESS"]
        msg['To'] = ', '.join(recipients)

        # Plain text fallback
        plain_text = f"""Transcription Failed

Workflow: {workflow_type}
URL: {url}

Error: {error_message[:500]}

Please check the URL and try again. If this is a YouTube 403 error,
yt-dlp may need to be updated - try again in 1-2 hours.

This notification was sent to: {', '.join(recipients)}
"""

        msg.attach(MIMEText(plain_text, 'plain'))
        msg.attach(MIMEText(html_body, 'html'))

        with smtplib.SMTP_SSL('smtp.gmail.com', 465) as server:
            server.login(os.environ["GMAIL_ADDRESS"], os.environ["GMAIL_APP_PASSWORD"])
            server.sendmail(os.environ["GMAIL_ADDRESS"], recipients, msg.as_string())

        logger.info(f"✓ Failure notification sent to: {', '.join(recipients)}")
        return True
    except Exception as e:
        logger.error(f"✗ Failed to send failure notification: {str(e)}")
        return False


def get_decoded_header(header):
    """Decode email header"""
    decoded_parts = decode_header(header)
    header_parts = []
    for part, encoding in decoded_parts:
        if isinstance(part, bytes):
            encoding = encoding if encoding else 'utf-8'
            header_parts.append(part.decode(encoding, errors='ignore'))
        else:
            header_parts.append(part)
    return ' '.join(header_parts)

def extract_multiple_urls(body):
    """Extract multiple URLs separated by semicolons from email body.
    Also extracts sender message if present.
    Returns tuple: (urls_list, sender_message)

    Filters URLs to only include known video/media platforms and exclude
    common non-video URLs (social media profiles, company pages, etc.)
    """
    # Import html for unescaping
    import html as html_module

    # Pre-process HTML: Remove wbr tags and clean
    cleaned_body = re.sub(r'<wbr\s*/?>', '', body)

    # Normalize semicolon separators (handle '; ' and ' ; ' variants)
    cleaned_body = re.sub(r'\s*;\s*', ';', cleaned_body)

    # First, look for sender message using delimiter
    sender_message = None
    text_clean = re.sub(r'<br\s*/?>', '\n', cleaned_body, flags=re.IGNORECASE)
    text_clean = re.sub(r'</p>', '\n\n', text_clean, flags=re.IGNORECASE)
    text_clean = re.sub(r'<div[^>]*>', '\n', text_clean, flags=re.IGNORECASE)
    text_clean = re.sub(r'</div>', '\n', text_clean, flags=re.IGNORECASE)
    text_clean = re.sub(r'<[^>]+>', '', text_clean)
    text_clean = html_module.unescape(text_clean)

    delimiter_match = re.search(r'<<<(.+?)>>>', text_clean, re.DOTALL)
    if delimiter_match:
        sender_message = delimiter_match.group(1).strip()
        sender_message = re.sub(r'\s+', ' ', sender_message).strip()
        logger.info(f"Found explicit delimited message: {sender_message[:100]}...")

    # Extract all URLs (exclude semicolons so URL1;URL2 splits correctly)
    all_urls = re.findall(r'(https?://[^\s<>"\';\n]+)', cleaned_body)

    # Known video/media platforms (add more as needed)
    VALID_VIDEO_DOMAINS = [
        'youtube.com', 'youtu.be', 'vimeo.com', 'spotify.com', 'soundcloud.com',
        'podcasts.apple.com', 'open.spotify.com', 'twitch.tv', 'dailymotion.com',
        'rumble.com', 'odysee.com', 'bitchute.com', 'brighteon.com',
        'bandcamp.com', 'mixcloud.com', 'streamable.com', 'wistia.com',
        'vidyard.com', 'loom.com', 'facebook.com/watch', 'fb.watch',
        'x.com', 'twitter.com',  # X/Twitter video URLs
    ]

    # Common non-video URLs to exclude (profile pages, company sites, etc.)
    EXCLUDE_PATTERNS = [
        r'facebook\.com/[^/]+/?$',  # Profile pages like facebook.com/AMD
        r'twitter\.com/[^/]+/?$',    # Profile pages like twitter.com/AMD
        r'x\.com/[^/]+/?$',          # X/Twitter profile pages
        r'linkedin\.com/company/',   # Company pages
        r'linkedin\.com/in/',        # Personal profiles
        r'instagram\.com/[^/]+/?$',  # Profile pages
        r'unsubscribe',              # Unsubscribe links
        r'preferences',              # Email preference links
        r'manage.*subscription',     # Subscription management
    ]

    # Clean and filter URLs
    cleaned_urls = []
    for url in all_urls:
        url = url.rstrip('.,;:!?)\'"<>[]{}')
        url = re.sub(r'[<>"\'].*$', '', url)

        if not url or url in cleaned_urls:
            continue

        # Skip if it matches exclude patterns
        if any(re.search(pattern, url, re.IGNORECASE) for pattern in EXCLUDE_PATTERNS):
            logger.debug(f"Excluding non-video URL: {url}")
            continue

        # Check if it's from a known video platform
        is_video_url = any(domain in url.lower() for domain in VALID_VIDEO_DOMAINS)

        if is_video_url:
            cleaned_urls.append(url)
        else:
            logger.debug(f"Skipping unknown domain URL: {url}")

    logger.info(f"Extracted {len(cleaned_urls)} video URLs from email body (filtered from {len(all_urls)} total URLs)")
    return cleaned_urls, sender_message

def extract_url_and_message(body):
    """Extract the most relevant media URL from email body and any sender message (text before URL).
    Returns tuple: (url, sender_message)
    """
    # Pre-process HTML: Remove wbr tags that might break URLs
    cleaned_body = re.sub(r'<wbr\s*/?>', '', body)

    # Extract all URLs from the body - stop at common HTML delimiters
    all_urls = re.findall(r'(https?://[^\s<>"\']+)', cleaned_body)
    # Clean up URLs - remove trailing punctuation and HTML artifacts
    cleaned_urls = []
    for url in all_urls:
        # Strip common trailing characters
        url = url.rstrip('.,;:!?)\'"<>[]{}')
        # Remove any remaining HTML entity or tag fragments
        url = re.sub(r'[<>"\'].*$', '', url)
        if url and url not in cleaned_urls:  # Deduplicate
            cleaned_urls.append(url)
    all_urls = cleaned_urls

    # Define patterns for preferred media links
    # NOTE: x.com and twitter.com added for X/Twitter video support
    # NOTE: facebook.com narrowed to /watch and fb.watch to avoid matching profile pages (e.g., facebook.com/AMD)
    media_patterns = [
        r'youtube\.com', r'youtu\.be', r'vimeo\.com', r'spotify\.com', r'soundcloud\.com',
        r'podcasts\.apple\.com', r'open\.spotify\.com', r'facebook\.com/watch', r'fb\.watch', r'twitch\.tv',
        r'x\.com', r'twitter\.com',  # X/Twitter video URLs
        r'video', r'audio', r'mp3', r'mp4', r'webm', r'm4a', r'ogg', r'wav', r'flac', r'bandcamp\.com',
    ]
    # Prefer media links
    selected_url = None
    for url in all_urls:
        if any(re.search(pat, url, re.IGNORECASE) for pat in media_patterns):
            selected_url = url
            break

    # Fallback: try to find any generic URL (previous logic)
    if not selected_url and all_urls:
        selected_url = all_urls[0]

    # Lastly, check for an href attribute in HTML
    if not selected_url:
        href_match = re.search(r'href=[\"\'](https?://[^\"\'>]+)', cleaned_body, re.IGNORECASE)
        if href_match:
            selected_url = href_match.group(1).strip()

    # Extract sender message (text before the URL)
    sender_message = None
    if selected_url:
        # Import html for unescaping
        import html as html_module

        # Get text before the URL - check if URL exists in body first
        url_position = body.find(selected_url)
        if url_position > 0:  # URL found and has text before it
            text_before = body[:url_position]

            # FIRST: Clean ALL HTML to get plain text (Outlook encodes <<< as &lt;&lt;&lt;)
            # Preserve paragraph structure
            text_before_clean = re.sub(r'<br\s*/?>', '\n', text_before, flags=re.IGNORECASE)
            text_before_clean = re.sub(r'</p>', '\n\n', text_before_clean, flags=re.IGNORECASE)
            text_before_clean = re.sub(r'<div[^>]*>', '\n', text_before_clean, flags=re.IGNORECASE)
            text_before_clean = re.sub(r'</div>', '\n', text_before_clean, flags=re.IGNORECASE)
            # Strip all remaining HTML tags
            text_before_clean = re.sub(r'<[^>]+>', '', text_before_clean)
            # Decode HTML entities (&lt; -> <, &nbsp; -> space, etc.)
            text_before_clean = html_module.unescape(text_before_clean)

            # ONLY check for explicit delimiter <<<message>>> in the CLEAN text
            # Do NOT fall back to auto-detection - user must provide explicit delimiters
            delimiter_match = re.search(r'<<<(.+?)>>>', text_before_clean, re.DOTALL)
            if delimiter_match:
                sender_message = delimiter_match.group(1).strip()
                # Clean up whitespace
                sender_message = re.sub(r'\s+', ' ', sender_message).strip()
                logger.info(f"Found explicit delimited message: {sender_message[:100]}...")
            else:
                # No delimiter found - do not extract any message
                # This prevents unwanted content (CSS, article summaries, etc.) from being picked up
                logger.debug("No <<<>>> delimiter found - sender message will be None")
        else:
            # URL not found in body (likely extracted from href) - skip message extraction
            logger.debug(f"URL not found in body text, skipping sender message extraction")

    return selected_url, sender_message

def extract_sender_email(sender):
    """Extract and validate email address from sender string.

    Prevents email header injection by:
    - Removing newlines and control characters
    - Basic email format validation
    """
    email_match = re.search(r'<(.+?)>', sender)
    addr = email_match.group(1) if email_match else sender.strip()

    # Remove any newlines, carriage returns, or control characters that could be used for header injection
    clean_email = re.sub(r'[\r\n\x00-\x1f]', '', addr)

    # Basic email format validation (not perfect but prevents obvious attacks)
    if '@' in clean_email and len(clean_email) < 254:  # RFC 5321 limit
        return clean_email

    logger.warning(f"Invalid email format after extraction: {clean_email}")
    return None

def process_task(url, sender_email, workflow_type, sender_message=None, audio_file=None, video_title=None):
    """Wrapper for process_video_url to handle exceptions.

    Args:
        audio_file: Optional pre-recorded MP3 path (from live stream recording).
                    When provided, transcription functions skip their own download step.
        video_title: Optional video title (from live stream metadata).
    """
    try:
        # Validate sender email BEFORE processing
        if not sender_email or not isinstance(sender_email, str):
            logger.error(f"✗ Invalid sender_email (None or non-string): {sender_email}")
            return False

        if '@' not in sender_email or len(sender_email) > 254:
            logger.error(f"✗ Invalid sender_email format (no @ or too long): {sender_email}")
            return False

        logger.info(f"Starting task processing - URL: {url}, Sender: {sender_email}, Workflow: {workflow_type}")
        if sender_message:
            logger.info(f"Sender message detected: {sender_message[:100]}...")
        if audio_file:
            logger.info(f"Using pre-recorded audio file: {audio_file}")

        if workflow_type == 'china888':
            logger.info("Using china888 workflow - Chinese language transcription")
            process_video_url_chinese(url, sender_email, audio_file=audio_file, video_title=video_title)
            logger.info(f"✓ COMPLETED: china888 workflow finished - Chinese transcript sent to {sender_email}")
        elif workflow_type == 'transcribe881':
            logger.info("Using transcribe881 workflow")
            process_video_url(url, sender_email, audio_file=audio_file, video_title=video_title)
            logger.info(f"✓ COMPLETED: transcribe881 workflow finished - email sent to {sender_email}")
        elif workflow_type == 'transcribedeep':
            logger.info("Using transcribedeep workflow - deep summary with extended analysis")
            process_video_url_deep(url, sender_email, sender_message=sender_message, audio_file=audio_file, video_title=video_title)
            logger.info(f"✓ COMPLETED: transcribedeep workflow finished - email sent to team members")
        elif workflow_type == 'transcribeteam':
            logger.info("Using transcribeteam workflow - sending to team members")
            process_video_url_team(url, sender_email, sender_message=sender_message, audio_file=audio_file, video_title=video_title)
            logger.info(f"✓ COMPLETED: transcribeteam workflow finished - email sent to team members")
        elif workflow_type == 'transcribeslide':
            logger.info("Using transcribeslide workflow - summary with PowerPoint slide")
            process_video_url_slide(url, sender_email, sender_message=sender_message, audio_file=audio_file, video_title=video_title)
            logger.info(f"✓ COMPLETED: transcribeslide workflow finished - email sent to {sender_email}")
        else:  # transcribe123
            logger.info("Using transcribe123 workflow")
            process_video_url_with_summary(url, sender_email, audio_file=audio_file, video_title=video_title)
            logger.info(f"✓ COMPLETED: transcribe123 workflow finished - email sent to {sender_email}")
        return True
    except Exception as e:
        error_msg = str(e)
        logger.error(f"✗ FAILED: {workflow_type} workflow failed for {url}: {error_msg}")
        logger.error(traceback.format_exc())
        # Send failure notification to requestor and admin
        send_failure_notification(url, error_msg, workflow_type, sender_email)
        return False

def process_email_content(msg):
    """Process email message and extract URL and sender"""
    subject = get_decoded_header(msg.get('Subject', ''))
    sender = get_decoded_header(msg.get('From', ''))
    sender_email = extract_sender_email(sender)
    logger.info(f"Processing email - Subject: {subject} | From: {sender}")
    logger.info(f"Extracted sender email: {sender_email}")
    
    # First try to get HTML content as it often contains better structured links
    body_html = ""
    body_text = ""
    
    if msg.is_multipart():
        logger.info("Email is multipart, searching for HTML and text parts")
        # First try to extract HTML content
        for part in msg.walk():
            content_type = part.get_content_type()
            content_disposition = str(part.get('Content-Disposition'))
            
            if 'attachment' in content_disposition:
                logger.info(f"Skipping attachment with content type: {content_type}")
                continue
                
            if content_type == 'text/html':
                try:
                    body_html = part.get_payload(decode=True).decode(errors='replace')
                    logger.info("Successfully extracted HTML content")
                except Exception as e:
                    logger.error(f"Failed to decode HTML part: {e}")
            
            elif content_type == 'text/plain' and not body_text:
                try:
                    body_text = part.get_payload(decode=True).decode(errors='replace')
                    logger.info("Successfully extracted plain text content")
                except Exception as e:
                    logger.error(f"Failed to decode plain text part: {e}")
    else:
        content_type = msg.get_content_type()
        try:
            if content_type == 'text/html':
                body_html = msg.get_payload(decode=True).decode(errors='replace')
                logger.info("Successfully extracted HTML content from non-multipart email")
            else:
                body_text = msg.get_payload(decode=True).decode(errors='replace')
                logger.info("Successfully extracted plain text content from non-multipart email")
        except Exception as e:
            logger.error(f"Failed to decode message: {e}")
    
    # First try to extract URL and sender message from HTML content
    url = None
    sender_message = None
    if body_html:
        logger.info("Attempting to extract URL and message from HTML content")
        url, sender_message = extract_url_and_message(body_html)
        if url:
            logger.info(f"Found URL in HTML content: {url}")
            if sender_message:
                logger.info(f"Found sender message in HTML: {sender_message[:100]}...")

    # If no URL found in HTML, try plain text
    if not url and body_text:
        logger.info("Attempting to extract URL and message from plain text content")
        url, sender_message = extract_url_and_message(body_text)
        if url:
            logger.info(f"Found URL in plain text content: {url}")
            if sender_message:
                logger.info(f"Found sender message in text: {sender_message[:100]}...")

    # If still no URL, try the entire message as a last resort
    if not url:
        logger.info("Attempting to extract URL and message from full message")
        try:
            full_content = str(msg)
            url, sender_message = extract_url_and_message(full_content)
            if url:
                logger.info(f"Found URL in full message content: {url}")
                if sender_message:
                    logger.info(f"Found sender message in full message: {sender_message[:100]}...")
        except Exception as e:
            logger.error(f"Failed to extract URL from full message: {e}")

    if url:
        logger.info(f"Successfully extracted URL: {url}")
        return url, sender_email, sender_message
    else:
        logger.warning('No URL found in the email body.')
        return None, None, None

def _on_task_done(future, mail_id):
    """Log result of a completed transcription task (runs in executor thread)."""
    try:
        success = future.result()
        if success:
            logger.info(f"Successfully processed task for email {mail_id}")
        else:
            logger.warning(f"Task for email {mail_id} returned failure")
    except Exception as e:
        logger.error(f"Task for email {mail_id} failed: {e}")
        logger.error(traceback.format_exc())

def check_mail():
    """Check Gmail for transcription requests"""
    mail = None
    try:
        # Connect to Gmail
        logger.info("Connecting to Gmail...")
        mail = imaplib.IMAP4_SSL('imap.gmail.com')
        
        try:
            mail.login(os.environ["GMAIL_ADDRESS"], os.environ["GMAIL_APP_PASSWORD"])
            logger.info("Successfully logged into Gmail")
        except imaplib.IMAP4.error as e:
            logger.error(f"Gmail login failed: {str(e)}")
            return
            
        mail.select('inbox')
        logger.info("Selected inbox")

        # Search for emails with specific transcription subjects
        # NOTE: Gmail IMAP SUBJECT uses substring matching, so we search for full keywords
        # To avoid matching unrelated emails, search for the -digest variants specifically
        # (original subjects without -digest may match hundreds of unrelated emails)
        logger.info("Searching for transcription emails (including digest variants)...")

        all_mail_ids = set()
        # Search for BOTH original workflow names AND digest variants
        # Digest variants are prioritized as they're less likely to have false positives
        subjects_to_search = [
            'transcribe881-digest',
            'transcribe123-digest',
            'transcribeteam-digest',
            'transcribedeep-digest',
            'transcribeslide-digest',
            'china888-digest',
            # Also search for originals, but expect high volume
            'transcribe881',
            'transcribe123',
            'transcribeteam',
            'transcribedeep',
            'transcribeslide',
            'china888',
        ]

        search_had_failures = False
        for subject_str in subjects_to_search:
            try:
                status, messages = mail.search(None, f'(SUBJECT {subject_str} UNSEEN)')
                if status == 'OK':
                    mail_ids = messages[0].split()
                    if mail_ids:
                        all_mail_ids.update(mail_ids)
                        logger.info(f"Found {len(mail_ids)} UNSEEN emails with subject containing '{subject_str}'")
                else:
                    search_had_failures = True
            except Exception as e:
                search_had_failures = True
                logger.warning(f"Search for subject '{subject_str}' failed: {e}")

        mail_ids = sorted(list(all_mail_ids))

        if mail_ids:
            logger.warning(f"⚠️  FOUND {len(mail_ids)} TOTAL UNSEEN TRANSCRIPTION EMAILS - THIS IS VERY HIGH")
            if len(mail_ids) > 50:
                logger.error(f"⚠️  DANGER: Too many emails found ({len(mail_ids)}) - possible search error")
                logger.error(f"⚠️  Processing ONLY digest emails to be safe")
                # Re-search for ONLY digest emails
                all_mail_ids = set()
                fallback_had_failures = False
                for subject_str in ['transcribe881-digest', 'transcribe123-digest', 'transcribeteam-digest', 'transcribedeep-digest']:
                    try:
                        fb_status, messages = mail.search(None, f'(SUBJECT {subject_str} UNSEEN)')
                        if fb_status == 'OK':
                            mail_ids = messages[0].split()
                            if mail_ids:
                                all_mail_ids.update(mail_ids)
                                logger.info(f"Safe mode: Found {len(mail_ids)} UNSEEN '{subject_str}' emails")
                        else:
                            fallback_had_failures = True
                    except Exception as e:
                        fallback_had_failures = True
                mail_ids = sorted(list(all_mail_ids))
                if not mail_ids and fallback_had_failures:
                    logger.warning('Fallback digest search failed with no results')
                    return

        if not mail_ids and search_had_failures:
            logger.warning('Search failed with no results')
            return

        if mail_ids:
            logger.info(f"Found {len(mail_ids)} new transcription request emails.")
        else:
            logger.info("No new transcription requests found")
        
        # Submit tasks to persistent executor (fire-and-forget)
        for mail_id in mail_ids:
            try:
                status, msg_data = mail.fetch(mail_id, '(RFC822)')
                if status != 'OK':
                    logger.error(f"Failed to fetch email id {mail_id.decode()}.")
                    continue

                msg = email.message_from_bytes(msg_data[0][1])
                subject = get_decoded_header(msg.get('Subject', ''))
                subject_lower = subject.lower()

                # Check if this is a digest request
                is_digest = '-digest' in subject_lower

                if is_digest:
                    # Extract multiple URLs for digest processing
                    logger.info(f"Detected digest request: {subject}")
                    sender = get_decoded_header(msg.get('From', ''))
                    sender_email = extract_sender_email(sender)

                    if not sender_email:
                        logger.error("Invalid sender email - skipping digest request")
                        mail.store(mail_id, '+FLAGS', '\\Seen')
                        continue

                    # CRITICAL: Whitelist check - only authorized senders can request transcriptions
                    if not is_authorized_sender(sender_email):
                        logger.warning(f"⚠️  UNAUTHORIZED: Digest request from {sender_email} - REJECTED (not in whitelist)")
                        mail.store(mail_id, '+FLAGS', '\\Seen')
                        continue

                    # Get email body for multiple URL extraction
                    body_html = ""
                    body_text = ""

                    if msg.is_multipart():
                        for part in msg.walk():
                            content_type = part.get_content_type()
                            content_disposition = str(part.get('Content-Disposition'))

                            if 'attachment' in content_disposition:
                                continue

                            if content_type == 'text/html':
                                try:
                                    body_html = part.get_payload(decode=True).decode(errors='replace')
                                except Exception as e:
                                    logger.error(f"Failed to decode HTML part: {e}")

                            elif content_type == 'text/plain' and not body_text:
                                try:
                                    body_text = part.get_payload(decode=True).decode(errors='replace')
                                except Exception as e:
                                    logger.error(f"Failed to decode plain text part: {e}")
                    else:
                        content_type = msg.get_content_type()
                        try:
                            if content_type == 'text/html':
                                body_html = msg.get_payload(decode=True).decode(errors='replace')
                            else:
                                body_text = msg.get_payload(decode=True).decode(errors='replace')
                        except Exception as e:
                            logger.error(f"Failed to decode message: {e}")

                    # Extract URLs and sender message
                    urls = []
                    sender_message = None

                    if body_html:
                        urls, sender_message = extract_multiple_urls(body_html)
                    if not urls and body_text:
                        urls, sender_message = extract_multiple_urls(body_text)
                    if not urls:
                        full_content = str(msg)
                        urls, sender_message = extract_multiple_urls(full_content)

                    # Determine base workflow type (remove -digest suffix)
                    if 'china888-digest' in subject_lower:
                        workflow_type = 'china888'
                    elif 'transcribedeep-digest' in subject_lower:
                        workflow_type = 'transcribedeep'
                    elif 'transcribeslide-digest' in subject_lower:
                        workflow_type = 'transcribeslide'
                    elif 'transcribeteam-digest' in subject_lower:
                        workflow_type = 'transcribeteam'
                    elif 'transcribe123-digest' in subject_lower:
                        workflow_type = 'transcribe123'
                    else:
                        workflow_type = 'transcribe881'

                    if urls and sender_email:
                        # Filter out live YouTube URLs from digest
                        non_live_urls = []
                        for digest_url in urls:
                            if is_youtube_url(digest_url):
                                live_status, video_title = check_live_status(digest_url)
                                if live_status in ('is_live', 'is_upcoming'):
                                    logger.info(f"Live stream in digest ({live_status}): {digest_url}")
                                    added = add_pending_live_stream(digest_url, sender_email, workflow_type, video_title, sender_message)
                                    if added:
                                        send_live_stream_detected_email(sender_email, digest_url, video_title, live_status)
                                        if added is True:
                                            # New stream — try to start recording immediately
                                            streams = load_pending_live_streams()
                                            for s in streams:
                                                if s['url'] == digest_url and s['status'] == 'monitoring':
                                                    if start_live_recording(s):
                                                        save_pending_live_streams(streams)
                                                    break
                                    continue
                            non_live_urls.append(digest_url)

                        if non_live_urls:
                            logger.info(f"Processing digest with {len(non_live_urls)} non-live URLs using workflow {workflow_type}")
                            future = transcription_executor.submit(process_digest, non_live_urls, workflow_type, sender_email, sender_message)
                            future.add_done_callback(lambda f, mid=mail_id: _on_task_done(f, mid))
                        elif not non_live_urls and urls:
                            # All URLs were live - nothing to process now
                            logger.info(f"All {len(urls)} digest URLs are live streams - monitoring all")
                        else:
                            logger.warning("No URLs found in digest request email")
                    else:
                        logger.warning("No URLs found in digest request email")

                else:
                    # Single URL workflow (existing logic)
                    url, sender_email, sender_message = process_email_content(msg)

                    # Validate sender email
                    if sender_email:
                        sender_email = extract_sender_email(f"<{sender_email}>")

                    # CRITICAL: Whitelist check - only authorized senders can request transcriptions
                    if not sender_email or not is_authorized_sender(sender_email):
                        logger.warning(f"⚠️  UNAUTHORIZED: Transcription request from {sender_email} - REJECTED (not in whitelist)")
                        mail.store(mail_id, '+FLAGS', '\\Seen')
                        continue

                    # Determine workflow type based on subject
                    if 'china888' in subject_lower:
                        workflow_type = 'china888'
                    elif 'transcribedeep' in subject_lower:
                        workflow_type = 'transcribedeep'
                    elif 'transcribeslide' in subject_lower:
                        workflow_type = 'transcribeslide'
                    elif 'transcribeteam' in subject_lower:
                        workflow_type = 'transcribeteam'
                    elif 'transcribe123' in subject_lower:
                        workflow_type = 'transcribe123'
                    else:
                        workflow_type = 'transcribe881'

                    if url and sender_email:
                        # Check if YouTube URL is live/upcoming before submitting
                        if is_youtube_url(url):
                            live_status, video_title = check_live_status(url)
                            if live_status in ('is_live', 'is_upcoming'):
                                logger.info(f"Live stream detected ({live_status}): {url}")
                                added = add_pending_live_stream(url, sender_email, workflow_type, video_title, sender_message)
                                if added:
                                    send_live_stream_detected_email(sender_email, url, video_title, live_status)
                                    if added is True:
                                        # New stream — try to start recording immediately
                                        streams = load_pending_live_streams()
                                        for s in streams:
                                            if s['url'] == url and s['status'] == 'monitoring':
                                                if start_live_recording(s):
                                                    save_pending_live_streams(streams)
                                                break
                                # Mark as seen and skip normal processing
                                mail.store(mail_id, '+FLAGS', '\\Seen')
                                logger.info(f"Marked live stream email {mail_id} as processed (monitoring)")
                                continue

                        # Submit task to thread pool
                        future = transcription_executor.submit(process_task, url, sender_email, workflow_type, sender_message)
                        future.add_done_callback(lambda f, mid=mail_id: _on_task_done(f, mid))

                # Mark email as seen immediately after processing starts
                mail.store(mail_id, '+FLAGS', '\\Seen')
                logger.info(f"Marked email {mail_id} as processed")

            except Exception as e:
                logger.error(f"Error processing mail_id {mail_id}: {str(e)}")
                logger.error(traceback.format_exc())

    except Exception as e:
        logger.error(f"Error in check_mail: {str(e)}")
        logger.error(traceback.format_exc())
    finally:
        if mail:
            try:
                mail.logout()
            except:
                pass

def check_gmail_connection():
    """Test Gmail connection and credentials"""
    try:
        mail = imaplib.IMAP4_SSL('imap.gmail.com')
        mail.login(os.environ["GMAIL_ADDRESS"], os.environ["GMAIL_APP_PASSWORD"])
        mail.select('inbox')
        logger.info("Gmail connection test successful")
        mail.logout()
        return True
    except Exception as e:
        logger.error(f"Gmail connection test failed: {str(e)}")
        return False

if __name__ == '__main__':
    if not validate_required_env_vars():
        raise SystemExit("Aborting: required environment variables are not set. See errors above.")

    logger.info("Starting Gmail monitor service...")

    # Initial connection test
    if not check_gmail_connection():
        logger.error("Failed initial Gmail connection test - check credentials and internet connection")
        # Continue anyway as the connection might work later

    # Ensure live recordings directory exists
    os.makedirs(LIVE_RECORDING_DIR, exist_ok=True)

    # Check for pending live streams from previous run
    pending = load_pending_live_streams()
    if pending:
        logger.info(f"Recovered {len(pending)} pending live stream(s) from state file")
        modified = False
        for s in pending:
            logger.info(f"  - {s['url']} (status={s['status']}, workflow={s['workflow_type']})")

            # Handle streams that were recording when service was restarted
            if s.get('status') == 'recording':
                pid = s.get('recording_pid')
                recording_dir = s.get('recording_dir')

                # Check if orphan process is still alive and kill it
                if pid:
                    if is_ytdlp_process(pid):
                        logger.warning(f"Killing orphan recording process PID={pid} for {s['url']}")
                        kill_recording_process(pid)
                    else:
                        logger.info(f"PID={pid} is not a yt-dlp process (dead or reused), skipping kill")

                # Check if there's a usable recording file
                recording_file = find_recording_file(recording_dir) if recording_dir else None
                if recording_file and os.path.getsize(recording_file) > 0:
                    logger.info(f"Found usable recording file from previous run: {recording_file} ({os.path.getsize(recording_file)} bytes)")
                    s['recording_file'] = recording_file
                    s['recording_pid'] = None
                    # Leave status as 'recording' - poll_pending_live_streams will handle conversion
                else:
                    # No usable file - fall back to monitoring
                    logger.info(f"No usable recording file, resetting to monitoring: {s['url']}")
                    s['status'] = 'monitoring'
                    s['recording_pid'] = None
                    s['recording_file'] = None
                modified = True

        if modified:
            save_pending_live_streams(pending)

    # Persistent executor for live stream transcription dispatches
    live_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix='live')
    last_live_poll = 0.0

    while True:
        try:
            check_mail()

            # Poll pending live streams every LIVE_POLL_INTERVAL_SECONDS
            now = time.time()
            if now - last_live_poll >= LIVE_POLL_INTERVAL_SECONDS:
                try:
                    poll_pending_live_streams(live_executor)
                except Exception as e:
                    logger.error(f"Error polling live streams: {e}")
                    logger.error(traceback.format_exc())
                last_live_poll = now

            logger.info("Waiting 60 seconds before next check...")
            time.sleep(60)
        except KeyboardInterrupt:
            logger.info("Service stopped by user")
            transcription_executor.shutdown(wait=False)
            live_executor.shutdown(wait=False)
            break
        except Exception as e:
            logger.error(f"Unexpected error in main loop: {str(e)}")
            logger.error(traceback.format_exc())
            logger.info("Waiting 60 seconds before retry...")
            time.sleep(60)
