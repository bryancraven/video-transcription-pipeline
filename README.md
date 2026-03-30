# Video Transcription Pipeline

An email-triggered video transcription pipeline. Monitors a Gmail inbox for transcription requests, downloads videos from YouTube and other platforms, transcribes audio with AssemblyAI, identifies speakers with GPT-4o-mini, generates executive summaries with Claude Opus, and emails formatted results back to the requester.

## Features

- **6 transcription workflows**: basic, executive summary, team distribution, deep analysis, slide generation, and Chinese language
- **Batch digest mode**: process multiple videos in a single email with combined results
- **20+ supported platforms**: YouTube, Vimeo, Spotify, Apple Podcasts, X/Twitter, Twitch, and more
- **Live stream detection**: automatically detects live/upcoming YouTube streams, records them, and transcribes when complete
- **AI-powered summaries**: two-pass Claude Opus refinement with adaptive thinking for high-quality executive summaries
- **Speaker identification**: GPT-4o-mini identifies speakers from transcript context
- **Visual assets**: Gemini-generated whiteboard illustrations and corporate briefing slides
- **PowerPoint generation**: Anthropic Skills API creates professional PPTX slides (transcribeslide workflow)
- **Sender authorization**: whitelist-based access control prevents unauthorized use
- **Failure notifications**: email alerts with actionable diagnostics when transcription fails

## Supported Platforms

YouTube, Vimeo, Spotify, Apple Podcasts, SoundCloud, Twitch, X/Twitter, Facebook Watch, Dailymotion, Rumble, Odysee, Bitchute, Brighteon, Bandcamp, Mixcloud, Streamable, Wistia, Vidyard, Loom

## Architecture

```
Email arrives
    |
gmail_monitor.py (IMAP polling, every 60 seconds)
    |
    +-- Sender authorization check (whitelist + domain)
    +-- Subject-based routing (workflow selection)
    +-- Live stream detection (YouTube only)
    |
    v
Workflow module (transcribe123.py, transcribedeep.py, etc.)
    |
    +-- yt-dlp: Download audio (or record live stream)
    +-- AssemblyAI: Transcribe with speaker diarization
    +-- GPT-4o-mini: Identify speaker names from context
    +-- Claude Opus 4.6: Generate summary (two-pass with adaptive thinking)
    +-- Gemini Flash: Generate whiteboard illustration (parallel)
    |
    v
Email results back to sender (HTML + attachments)
```

Up to 3 transcription jobs run concurrently (ThreadPoolExecutor). Live stream recording uses a separate 2-worker pool.

## Quick Start

### 1. Clone and set up environment

```bash
git clone https://github.com/your-username/video-transcription-pipeline.git
cd video-transcription-pipeline
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### 2. Install system dependencies

These are required for audio extraction and slide generation:

```bash
# Ubuntu/Debian
sudo apt-get install ffmpeg libreoffice-impress poppler-utils

# macOS
brew install ffmpeg libreoffice poppler
```

### 3. Configure environment

```bash
cp .env.example .env
# Edit .env — see Configuration table below
```

### 4. Run

```bash
python gmail_monitor.py
```

On startup, the service validates all required env vars and logs a clear error if any are missing.

### 5. Verify setup

Send a test email from an authorized sender to the monitored Gmail address with subject `transcribe123` and a YouTube URL in the body. You should receive a transcription result email within a few minutes.

To verify the environment before running the full service:

```bash
python -c "
from dotenv import load_dotenv; load_dotenv()
import os
required = ['OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'ASSEMBLYAI_API_KEY', 'GMAIL_ADDRESS', 'GMAIL_APP_PASSWORD']
missing = [k for k in required if not os.environ.get(k)]
if missing:
    print('Missing:', ', '.join(missing))
else:
    print('All required env vars set')
"
```

## Workflows

Send an email to the configured Gmail address with the workflow name as the subject and a video URL in the body.

| Email Subject | Script | Output |
|---|---|---|
| `transcribe881` | `transcribe_video.py` | Basic transcription with speaker identification |
| `transcribe123` | `transcribe123.py` | Transcription + executive summary |
| `transcribeteam` | `transcribe123.py` | Summary sent to team distribution list (TEAM_EMAILS) |
| `transcribedeep` | `transcribedeep.py` | Deep analysis with 4-8 comprehensive insights |
| `transcribeslide` | `transcribeslide.py` | Summary + PowerPoint slide via Anthropic Skills API |
| `china888` | `transcribe_chinese.py` | Chinese language transcription |

Add `-digest` to any subject (e.g., `transcribe123-digest`) to process multiple URLs in one email, separated by semicolons.

## Security

- **Sender whitelist**: Only authorized email addresses can trigger transcription
- **Domain authorization**: Auto-authorize all senders from a configured domain
- **Volume bounds**: Aborts if >50 emails found (prevents search errors from mass-processing)
- **Email validation**: Format checks, control character removal, length limits

See [SECURITY.md](SECURITY.md) for details.

## Configuration

All configuration is via environment variables (see `.env.example`):

| Variable | Required | Description |
|---|---|---|
| `OPENAI_API_KEY` | Yes | OpenAI API key for GPT-4o-mini speaker identification |
| `ANTHROPIC_API_KEY` | Yes | Anthropic API key for Claude Opus summary generation |
| `ASSEMBLYAI_API_KEY` | Yes | AssemblyAI API key for audio transcription with diarization |
| `GMAIL_ADDRESS` | Yes | Gmail address to monitor (IMAP) and send from (SMTP) |
| `GMAIL_APP_PASSWORD` | Yes | Gmail App Password — not your regular Gmail password |
| `AUTHORIZED_SENDERS` | Yes | Comma-separated list of email addresses allowed to trigger transcription |
| `AUTHORIZED_DOMAIN` | No | Domain to auto-authorize (e.g., `company.com`) |
| `TEAM_EMAILS` | No | Comma-separated team distribution list for `transcribeteam` workflow |
| `GEMINI_API_KEY` | No | Google Gemini API key for whiteboard illustration generation |
| `ADMIN_EMAIL` | No | Admin email for error notifications |
| `TEST_EMAIL` | No | Override recipient when `TEST_MODE=1` |
| `TEST_MODE` | No | Set to `1` to limit email to `TEST_EMAIL` only |
| `LOG_DIR` | No | Directory for log files (default: `./logs`) |
| `TRANSCRIPTION_INTEGRATION_ENABLED` | No | Set to `1` to enable webhook callbacks (see Webhook Integration below) |
| `TRANSCRIPTION_CALLBACK_URL` | No | URL to post completion callbacks to |
| `TRANSCRIPTION_INTEGRATION_TOKEN` | No | Shared auth token for callback authentication |

### Gmail App Password

You cannot use your regular Gmail password. Create an App Password:
1. Enable 2-Step Verification on your Google account
2. Go to [myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords)
3. Generate a password for "Mail" — use this as `GMAIL_APP_PASSWORD`

## Webhook Integration

When `TRANSCRIPTION_INTEGRATION_ENABLED=1`, the pipeline posts a structured JSON payload to `TRANSCRIPTION_CALLBACK_URL` after each completed transcription. This is used to integrate with the X Feed Intel dashboard (x-feed-intel repo) for topic signal enrichment.

The callback includes: workflow name, source URL, video title, summary bullets, and optional HTML summary. Authentication uses the `TRANSCRIPTION_INTEGRATION_TOKEN` as a bearer token.

If you are not running x-feed-intel, leave `TRANSCRIPTION_INTEGRATION_ENABLED=0` (default).

## Deployment (Systemd)

The service file at `systemd/gmail_monitor.service` uses hardcoded paths. Before installing, update the `WorkingDirectory` and `ExecStart` paths to match your install location:

```bash
# Edit paths:
nano systemd/gmail_monitor.service
# WorkingDirectory=/path/to/video-transcription-pipeline
# ExecStart=/path/to/video-transcription-pipeline/venv/bin/python gmail_monitor.py

# Copy env file to system location and secure it:
sudo cp .env /etc/video-transcription-pipeline.env
sudo chmod 600 /etc/video-transcription-pipeline.env
# Add to [Service]: EnvironmentFile=/etc/video-transcription-pipeline.env

# Install:
sudo cp systemd/gmail_monitor.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now gmail_monitor.service

# Verify:
sudo systemctl status gmail_monitor.service
journalctl -u gmail_monitor.service -f
```

## Docker

```bash
# Build and run
docker-compose up -d

# View logs
docker-compose logs -f gmail-monitor
```

## Ad-Hoc Local Transcription

For transcribing local audio/video files without email:

```bash
cp templates/transcribe_local_template.py transcribe_local.py
# Edit the CONFIGURE section at the top
python3 transcribe_local.py
rm transcribe_local.py  # clean up; don't commit copies with credentials
```

## Segment Transcription

For transcribing a specific time segment of a video:

```bash
# Edit transcribe_segment.py with your VIDEO_URL, START_TIME, END_TIME
python3 transcribe_segment.py
```

## Troubleshooting

**`KeyError: 'OPENAI_API_KEY'` or similar on startup**
The service now validates all required env vars at startup and logs a clear list of what is missing. Make sure `.env` is in the repo root and all required variables are set. See the Configuration table above.

**`ffmpeg not found` or `yt-dlp` audio extraction fails**
Install system dependency: `sudo apt-get install ffmpeg` (Linux) or `brew install ffmpeg` (macOS). yt-dlp requires ffmpeg for audio conversion.

**`libreoffice` not found (transcribeslide workflow)**
Install: `sudo apt-get install libreoffice-impress`. Required for PPTX-to-image conversion in the slide workflow. The workflow degrades gracefully if libreoffice is absent (generates PPTX but cannot embed a slide screenshot in the email).

**Systemd service crashes with `EnvironmentFile not found`**
The service file references `/etc/video-transcription-pipeline.env`. Either create this file (`sudo cp .env /etc/video-transcription-pipeline.env`) or update the `EnvironmentFile=` line in the service file to point to your `.env` location.

**Gmail connection test fails on startup**
Verify `GMAIL_ADDRESS` and `GMAIL_APP_PASSWORD` are set correctly. Confirm IMAP is enabled in Gmail settings (Settings → See all settings → Forwarding and POP/IMAP → Enable IMAP). The service will start and retry even if the initial connection test fails.

**Live stream transcription never completes**
Check `pending_live.json` in the repo root — it persists across restarts. If a stream is stuck, delete the entry from `pending_live.json` and restart the service. Recordings are stored in `live_recordings/` and cleaned up after 24 hours.

## License

MIT
