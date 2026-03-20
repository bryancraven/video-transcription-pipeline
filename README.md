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

```bash
# Ubuntu/Debian
sudo apt-get install ffmpeg libreoffice-impress poppler-utils

# macOS
brew install ffmpeg libreoffice poppler
```

### 3. Configure environment

```bash
cp .env.example .env
# Edit .env with your API keys and Gmail credentials
```

Required API keys:
- **OpenAI** (`OPENAI_API_KEY`): Speaker identification with GPT-4o-mini
- **Anthropic** (`ANTHROPIC_API_KEY`): Summary generation with Claude Opus
- **AssemblyAI** (`ASSEMBLYAI_API_KEY`): Audio transcription with speaker diarization
- **Gmail** (`GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD`): Email monitoring and delivery
- **Gemini** (`GEMINI_API_KEY`, optional): Whiteboard illustration generation

### 4. Run

```bash
python gmail_monitor.py
```

## Workflows

Send an email to the configured Gmail address with the workflow name as the subject and a video URL in the body.

| Email Subject | Script | Output |
|---|---|---|
| `transcribe881` | `transcribe_video.py` | Basic transcription with speaker identification |
| `transcribe123` | `transcribe123.py` | Transcription + executive summary |
| `transcribeteam` | `transcribe123.py` | Summary sent to team distribution list |
| `transcribedeep` | `transcribedeep.py` | Deep analysis with 4-8 comprehensive insights |
| `transcribeslide` | `transcribeslide.py` | Summary + PowerPoint slide via Anthropic Skills API |
| `china888` | `transcribe_chinese.py` | Chinese language transcription |

Add `-digest` to any subject (e.g., `transcribe123-digest`) to process multiple URLs in one email, separated by semicolons.

## Architecture

```
Email arrives
    |
gmail_monitor.py (IMAP polling)
    |
    +-- Sender authorization check
    +-- Subject-based routing
    +-- Live stream detection (YouTube)
    |
    v
Workflow module (transcribe123.py, etc.)
    |
    +-- yt-dlp: Download audio
    +-- AssemblyAI: Transcribe with diarization
    +-- GPT-4o-mini: Identify speakers
    +-- Claude Opus: Generate summary (two-pass)
    +-- Gemini: Generate illustrations (parallel)
    |
    v
Email results back to sender
```

## Security

- **Sender whitelist**: Only authorized email addresses can trigger transcription
- **Domain authorization**: Auto-authorize all senders from a configured domain
- **Volume bounds**: Aborts if >50 emails found (prevents search errors from mass-processing)
- **Email validation**: Format checks, control character removal, length limits

See [SECURITY.md](SECURITY.md) for details.

## Docker

```bash
# Build and run
docker-compose up -d

# View logs
docker-compose logs -f gmail-monitor
```

## Systemd Service

```bash
# Copy and configure service file
sudo cp systemd/gmail_monitor.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now gmail_monitor.service
```

## Configuration

All configuration is via environment variables (see `.env.example`):

| Variable | Required | Description |
|---|---|---|
| `OPENAI_API_KEY` | Yes | OpenAI API key for speaker identification |
| `ANTHROPIC_API_KEY` | Yes | Anthropic API key for summary generation |
| `ASSEMBLYAI_API_KEY` | Yes | AssemblyAI API key for transcription |
| `GMAIL_ADDRESS` | Yes | Gmail address for IMAP monitoring and SMTP sending |
| `GMAIL_APP_PASSWORD` | Yes | Gmail App Password (not your regular password) |
| `AUTHORIZED_SENDERS` | Yes | Comma-separated list of authorized email addresses |
| `AUTHORIZED_DOMAIN` | No | Domain to auto-authorize (e.g., `company.com`) |
| `TEAM_EMAILS` | No | Comma-separated team distribution list |
| `GEMINI_API_KEY` | No | Google Gemini API key for whiteboard illustrations |
| `ADMIN_EMAIL` | No | Admin email for error notifications |

## Ad-Hoc Local Transcription

For transcribing local audio/video files without email:

```bash
cp templates/transcribe_local_template.py transcribe_local.py
# Edit the CONFIGURE section
python3 transcribe_local.py
rm transcribe_local.py
```

## Segment Transcription

For transcribing a specific time segment of a video:

```bash
# Edit transcribe_segment.py with your VIDEO_URL, START_TIME, END_TIME
python3 transcribe_segment.py
```

## License

MIT
