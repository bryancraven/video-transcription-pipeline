#!/usr/bin/env python3
"""
Chinese Language Transcription Service (china888)

This module handles transcription of Chinese language video/audio content.
Triggered by email subject containing "china888".

Output is entirely in Chinese - no translation to English.
"""

import subprocess
import sys
import os
import shutil
import time
import traceback
import logging
from yt_dlp import YoutubeDL
from pathlib import Path
from datetime import datetime
from pydantic import BaseModel
from typing import List
import openai
import assemblyai as aai
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.mime.application import MIMEApplication
import tempfile
from dotenv import load_dotenv
load_dotenv()
import requests
import re

# Use centralized logging configuration
from logging_config import setup_service_logging

# Set up logging with centralized configuration
logger = setup_service_logging('transcribe_chinese')

# -------------------------------------------------------------------------
# Pydantic models for structured OpenAI output
# -------------------------------------------------------------------------
class SpeakerIdentity(BaseModel):
    speakerId: str
    name: str

class SpeakerList(BaseModel):
    speakers: List[SpeakerIdentity]

# -------------------------------------------------------------------------
# 0. Install required Python packages if not present
# -------------------------------------------------------------------------
def install_requirements():
    # Map package names to their actual Python module names
    PACKAGE_TO_MODULE = {'yt-dlp': 'yt_dlp'}

    packages = [
        'yt-dlp',
        'openai',
        'assemblyai',
        'pydantic',
        'reportlab'
    ]
    for package in packages:
        try:
            __import__(PACKAGE_TO_MODULE.get(package, package))
            logger.info(f"✓ {package} already installed")
        except ImportError:
            logger.info(f"Installing {package}...")
            subprocess.check_call([sys.executable, "-m", "pip", "install", package])
            logger.info(f"✓ {package} installed successfully")

# Install required packages
install_requirements()

# -------------------------------------------------------------------------
# 1. Set up temporary directories and API keys
# -------------------------------------------------------------------------
def setup_temp_dirs():
    """Create temporary directories for processing"""
    temp_base = tempfile.mkdtemp(prefix='transcribe_chinese_')
    temp_dirs = {
        'audio': os.path.join(temp_base, 'audio'),
        'transcripts': os.path.join(temp_base, 'transcripts'),
        'named': os.path.join(temp_base, 'named')
    }
    for dir_path in temp_dirs.values():
        os.makedirs(dir_path, exist_ok=True)
        logger.info(f"Created temporary directory: {dir_path}")
    return temp_dirs, temp_base

# Set up API keys
aai.settings.api_key = os.environ["ASSEMBLYAI_API_KEY"]
openai.api_key = os.environ["OPENAI_API_KEY"]

# -------------------------------------------------------------------------
# 2. Email functionality (Chinese)
# -------------------------------------------------------------------------
def send_email_with_transcript(pdf_path, html_path, recipient_email, video_title):
    """Send email with PDF and HTML transcript attachments (Chinese content)"""
    msg = MIMEMultipart()
    msg['From'] = os.environ["GMAIL_ADDRESS"]
    msg['To'] = recipient_email
    msg['Subject'] = video_title

    body = f"""您好，

您的视频转录已完成: {video_title}

附件包含:
1. PDF转录文件（带说话人识别）
2. HTML转录文件（网页浏览）

此致，
转录服务"""

    msg.attach(MIMEText(body, 'plain', 'utf-8'))

    # Attach PDF
    with open(pdf_path, 'rb') as f:
        pdf_attachment = MIMEApplication(f.read(), _subtype='pdf')
        pdf_attachment.add_header('Content-Disposition', 'attachment',
                                filename=os.path.basename(pdf_path))
        msg.attach(pdf_attachment)

    # Attach HTML
    with open(html_path, 'rb') as f:
        html_attachment = MIMEApplication(f.read(), _subtype='html')
        html_attachment.add_header('Content-Disposition', 'attachment',
                                filename=os.path.basename(html_path))
        msg.attach(html_attachment)

    try:
        with smtplib.SMTP('smtp.gmail.com', 587) as server:
            server.starttls()
            server.login(os.environ["GMAIL_ADDRESS"], os.environ["GMAIL_APP_PASSWORD"])
            server.send_message(msg)
        logger.info(f"✓ Transcript sent successfully to {recipient_email}")
        return True
    except Exception as e:
        logger.error(f"✗ Error sending email: {str(e)}")
        return False

# -------------------------------------------------------------------------
# 3. Video download functionality
# -------------------------------------------------------------------------
def download_audio(url, output_path):
    """
    Downloads audio from a URL (supports YouTube, X/Twitter broadcasts, and Apple Podcasts).
    First extracts video/audio info, then downloads if needed.
    Returns tuple of (local path to the final .mp3 file or None if not downloaded, video/episode title, upload date or None).
    """
    logger.info(f"Getting info for: {url}")

    # Normalize Apple Podcast URL if needed
    if 'podcasts.apple.com' in url:
        # Ensure we have a clean URL by removing any trailing characters
        url = re.sub(r'([?&]i=\d+)[^\s&?]*', r'\1', url)
        logger.info(f"Normalized Apple Podcast URL: {url}")
        try:
            ydl_opts = {
                'quiet': False,
                'no_warnings': False,
                'extract_flat': False,
                'ignore_no_formats_error': True,
                'extract_audio': True,
                'format': 'bestaudio/best',
                'postprocessors': [{
                    'key': 'FFmpegExtractAudio',
                    'preferredcodec': 'mp3',
                    'preferredquality': '192',
                }],
                'user_agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
                'cookies-from-browser': 'chrome',
                'add_headers': {
                    'Accept': '*/*',
                    'Accept-Language': 'en-US,en;q=0.9',
                    'Origin': 'https://podcasts.apple.com',
                    'Referer': 'https://podcasts.apple.com/'
                }
            }

            with YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
                episode_title = info.get('title', '').replace('/', '_').replace('\\', '_')
                upload_date = None

                if 'release_date' in info:
                    upload_date = info['release_date']
                elif 'upload_date' in info:
                    date_str = info['upload_date']
                    try:
                        upload_date = datetime.strptime(date_str, '%Y%m%d').strftime('%B %d, %Y')
                    except ValueError:
                        upload_date = None

                return None, episode_title, upload_date

        except Exception as e:
            logger.error(f"Warning: Could not retrieve Apple Podcast info: {str(e)}")
            logger.error(traceback.format_exc())
            return None, None, None

    # Original YouTube/Twitter handling
    ydl_opts = {
        'quiet': False,
        'no_warnings': False,
        'extract_flat': True,
        'ignore_no_formats_error': True,
    }

    try:
        # First just get the video info
        with YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            video_title = info.get('title', '').replace('/', '_').replace('\\', '_')

            # Try to get upload date
            upload_date = None
            if 'upload_date' in info:
                # YouTube format: YYYYMMDD
                date_str = info['upload_date']
                try:
                    upload_date = datetime.strptime(date_str, '%Y%m%d').strftime('%B %d, %Y')
                except ValueError:
                    upload_date = None
            elif 'release_date' in info:
                upload_date = info['release_date']

            return None, video_title, upload_date

    except Exception as e:
        logger.error(f"Warning: Could not retrieve video info: {str(e)}")
        logger.error(traceback.format_exc())
        # If we can't get info, return None for all
        return None, None, None

def download_audio_if_needed(url, output_path):
    """
    Actually downloads the audio if needed.
    Returns the path to the downloaded file.
    """
    if 'podcasts.apple.com' in url:
        # Handle Apple Podcasts links by downloading the audio manually
        headers = {
            'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
                          'AppleWebKit/537.36 (KHTML, like Gecko) '
                          'Chrome/120.0.0.0 Safari/537.36',
            'Accept': '*/*',
            'Accept-Language': 'en-US,en;q=0.9',
            'Origin': 'https://podcasts.apple.com',
            'Referer': 'https://podcasts.apple.com/'
        }

        # Clean the URL first to ensure it's properly formatted
        url = re.sub(r'([?&]i=\d+)[^\s&?]*', r'\1', url)
        logger.info(f"Using cleaned Apple Podcast URL: {url}")

        # Extract title using yt-dlp to form a base filename
        try:
            # STEP 1: First extract info to get and sanitize the title
            ydl_info_opts = {
                'quiet': True,
                'no_warnings': True,
                'extract_flat': False,
            }

            with YoutubeDL(ydl_info_opts) as ydl:
                info = ydl.extract_info(url, download=False)
                raw_title = info.get('title', 'podcast')

                # CRITICAL: Sanitize title to prevent "filename too long" errors
                safe_title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', raw_title)
                safe_title = safe_title[:100].strip()  # Max 100 chars for filename safety
                if not safe_title:
                    safe_title = 'podcast_download'

                logger.info(f"Sanitized podcast title: '{safe_title}' (original: '{raw_title[:100]}...')")

            # STEP 2: Download with sanitized filename
            ydl_opts = {
                'quiet': True,
                'no_warnings': True,
                'extract_flat': False,
                'format': 'bestaudio/best',
                'postprocessors': [{
                    'key': 'FFmpegExtractAudio',
                    'preferredcodec': 'mp3',
                    'preferredquality': '192',
                }],
                'outtmpl': os.path.join(output_path, f'{safe_title}.%(ext)s'),
                'user_agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
                'add_headers': headers,
            }

            with YoutubeDL(ydl_opts) as ydl:
                try:
                    # First try direct download with yt-dlp
                    logger.info("Attempting direct download with yt-dlp")
                    info = ydl.extract_info(url, download=True)
                    # Use our sanitized filename
                    mp3_file = os.path.join(output_path, f"{safe_title}.mp3")

                    if os.path.exists(mp3_file):
                        logger.info(f"Successfully downloaded Apple Podcast audio with yt-dlp: {mp3_file}")
                        return mp3_file
                except Exception as e:
                    logger.warning(f"Direct yt-dlp download failed: {str(e)}. Trying alternate method...")

                # Use sanitized filename for alternate method
                local_filename = os.path.join(output_path, f"{safe_title}.mp3")

                # Try to find audio URL in webpage content
                logger.info("Fetching Apple Podcast page to extract audio URL")
                response = requests.get(url, headers=headers)
                if response.status_code != 200:
                    logger.error(f"Failed to retrieve Apple Podcast page, status code: {response.status_code}")
                    return None

                html = response.text
                # Try multiple patterns to find audio URL
                patterns = [
                    r'(https://audio-ssl\.itunes\.apple\.com/[^"\s<>]+\.(?:mp3|m4a))',
                    r'(https://[^"\s<>]+\.cdn\.apple-podcasts\.com/[^"\s<>]+\.(?:mp3|m4a))',
                    r'(https://[^"\s<>]+\.buzzsprout\.com/[^"\s<>]+\.(?:mp3|m4a))',
                    r'(https://[^"\s<>]+\.megaphone\.fm/[^"\s<>]+\.(?:mp3|m4a))',
                    r'(https://[^"\s<>]+\.libsyn\.com/[^"\s<>]+\.(?:mp3|m4a))',
                    r'(https://[^"\s<>]+\.podbean\.com/[^"\s<>]+\.(?:mp3|m4a))',
                    r'(https://[^"\s<>]+\.simplecast\.com/[^"\s<>]+\.(?:mp3|m4a))',
                    r'(https://[^"\s<>]+\.art19\.com/[^"\s<>]+\.(?:mp3|m4a))',
                    r'(https://[^"\s<>]+\.omny\.fm/[^"\s<>]+\.(?:mp3|m4a))',
                    r'(https://dts\.podtrac\.com/[^"\s<>]+\.(?:mp3|m4a))'
                ]

                audio_url = None
                for pattern in patterns:
                    match = re.search(pattern, html)
                    if match:
                        audio_url = match.group(1)
                        logger.info(f"Found audio URL with pattern: {pattern}")
                        break

                if not audio_url:
                    # Try to find any URL ending in .mp3 or .m4a
                    match = re.search(r'(https://[^"\s<>]+\.(?:mp3|m4a))', html)
                    if match:
                        audio_url = match.group(1)
                        logger.info("Found audio URL with generic pattern search")

                if not audio_url:
                    # Try to extract from the assetURL or previewURL fields in the JSON data
                    logger.info("Searching for assetURL in JSON data")
                    json_match = re.search(r'"assetUrl"\s*:\s*"([^"]+)"', html)
                    if json_match:
                        audio_url = json_match.group(1).replace('\\/', '/')
                    else:
                        json_match = re.search(r'"previewUrl"\s*:\s*"([^"]+)"', html)
                        if json_match:
                            audio_url = json_match.group(1).replace('\\/', '/')

                if not audio_url:
                    logger.error("No downloadable audio URL found on the Apple Podcast page")
                    return None

                logger.info(f"Found audio URL: {audio_url}")

                with requests.get(audio_url, headers=headers, stream=True) as r:
                    r.raise_for_status()
                    with open(local_filename, 'wb') as f:
                        for chunk in r.iter_content(chunk_size=8192):
                            if chunk:
                                f.write(chunk)

                if os.path.exists(local_filename):
                    logger.info(f"Successfully downloaded Apple Podcast audio: {local_filename}")
                    return local_filename
                else:
                    logger.error("Apple Podcast audio file not found after download")
                    return None

        except Exception as e:
            logger.error(f"Error downloading Apple Podcast audio: {str(e)}")
            logger.error(traceback.format_exc())
            return None
    else:
        # Original branch for YouTube and other links
        ydl_opts = {
            'format': 'bestaudio/best',
            'postprocessors': [{
                'key': 'FFmpegExtractAudio',
                'preferredcodec': 'mp3',
                'preferredquality': '192',
            }],
            'outtmpl': os.path.join(output_path, '%(title)s.%(ext)s'),
            'quiet': False,
            'no_warnings': False,
        }

        try:
            with YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                filename = ydl.prepare_filename(info)
                base, _ = os.path.splitext(filename)
                mp3_file = f"{base}.mp3"

                if os.path.exists(mp3_file):
                    logger.info(f"Successfully downloaded audio: {mp3_file}")
                    return mp3_file
                else:
                    logger.error("MP3 file not found after download")
                    return None

        except Exception as e:
            logger.error(f"Error downloading audio: {str(e)}")
            logger.error(traceback.format_exc())
            return None

def create_html_transcript(transcript_text):
    """Convert transcript to formatted HTML with Chinese font support."""
    html_parts = [
        '<!DOCTYPE html>\n<html>\n<head>\n',
        '<meta charset="UTF-8">\n',
        '<style>\n',
        'body { font-family: "Microsoft YaHei", "SimHei", "Noto Sans SC", Arial, sans-serif; margin: 40px; }\n',
        '.speaker { font-weight: bold; }\n',
        '.utterance { margin-bottom: 20px; }\n',
        '</style>\n</head>\n<body>\n'
    ]

    for line in transcript_text.split('\n'):
        if line.strip():
            parts = line.split(':', 1)
            if len(parts) == 2:
                speaker, text = parts
                html_parts.append('<div class="utterance">\n')
                html_parts.append(f'<span class="speaker">{speaker.strip()}:</span>\n')
                html_parts.append(f'{text.strip()}\n')
                html_parts.append('</div>\n')

    html_parts.append('</body>\n</html>')
    return ''.join(html_parts)

def create_pdf_transcript(transcript_text, output_path):
    """Convert transcript to PDF format using reportlab with Chinese font support."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
    from reportlab.lib.units import inch
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    # Try to register a Chinese font if available
    chinese_font = 'Helvetica'  # Fallback
    chinese_font_bold = 'Helvetica-Bold'  # Fallback

    # Try common Chinese font paths (in order of preference)
    chinese_font_paths = [
        '/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf',  # Available on this system
        '/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc',
        '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc',
        '/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc',
        '/usr/share/fonts/truetype/arphic/uming.ttc',
    ]

    for font_path in chinese_font_paths:
        if os.path.exists(font_path):
            try:
                pdfmetrics.registerFont(TTFont('ChineseFont', font_path))
                chinese_font = 'ChineseFont'
                chinese_font_bold = 'ChineseFont'
                logger.info(f"Registered Chinese font from: {font_path}")
                break
            except Exception as e:
                logger.warning(f"Failed to register font {font_path}: {e}")

    # Create custom styles
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(
        name='ChineseSpeaker',
        parent=styles['Normal'],
        fontName=chinese_font_bold,
        fontSize=12,
        spaceAfter=5
    ))
    styles.add(ParagraphStyle(
        name='ChineseText',
        parent=styles['Normal'],
        fontName=chinese_font,
        fontSize=11,
        leftIndent=20,
        spaceAfter=15
    ))

    # Create document
    doc = SimpleDocTemplate(
        output_path,
        pagesize=letter,
        rightMargin=72,
        leftMargin=72,
        topMargin=72,
        bottomMargin=72
    )

    # Build content
    content = []
    for line in transcript_text.split('\n'):
        if line.strip():
            parts = line.split(':', 1)
            if len(parts) == 2:
                speaker, text = parts
                content.append(Paragraph(speaker.strip() + ":", styles['ChineseSpeaker']))
                content.append(Paragraph(text.strip(), styles['ChineseText']))

    # Build PDF
    doc.build(content)

def process_names(transcript_path, base_filename):
    """
    Use OpenAI to identify speaker names from a diarized Chinese transcript.
    The transcript is expected to have lines in the format: Speaker 0: ... or Speaker A: ...
    """
    # Initialize OpenAI client with API key
    client = openai.OpenAI(api_key=os.environ["OPENAI_API_KEY"])

    with open(transcript_path, 'r', encoding='utf-8') as file:
        lines = []
        for line in file:
            if not line.strip():
                continue
            if line.startswith('Speaker '):
                parts = line.split(':')
                if len(parts) >= 2:
                    # Get the speaker identifier (could be number or letter)
                    speaker_label = parts[0].replace('Speaker ', '').strip()

                    # Convert to a numeric index (A->0, B->1, etc. or keep numeric as is)
                    if speaker_label.isalpha():
                        speaker_index = ord(speaker_label.upper()) - ord('A')
                    else:
                        speaker_index = int(speaker_label)

                    speaker_id = f"SPEAKER_{speaker_index:02d}"
                    text = ':'.join(parts[1:]).strip()
                    lines.append(f"{speaker_id}: {text}")

        transcript_for_prompt = '\n'.join(lines)

    # Use the base filename in the prompt - Chinese-specific prompt
    user_prompt = f"""
    你将收到一份来自视频"{base_filename}"的中文对话或音频记录的分段转录。
    你的任务是分析这份转录稿，根据说话内容识别说话人。
    为提供的说话人ID创建身份列表。
    视频标题可能有助于识别说话人，但不一定。

    You will be given a diarized transcript of a Chinese language conversation or audio recording from the video titled: "{base_filename}".
    Your task is to analyze this transcript and identify the speakers based on the content of their speech.
    The transcript is in Chinese - analyze it accordingly and return Chinese names where appropriate.
    Create a list of identities for the speaker IDs provided.
    In some cases the video title may help you identify the speakers, but not always.

    <diarized_transcript>
    {transcript_for_prompt}
    </diarized_transcript>

    ONLY RETURN FUNCTIONAL JSON- NO OTHER OUTPUT
    """

    try:
        messages = [
            {"role": "system", "content": "You are a helpful assistant that analyzes Chinese language transcripts."},
            {"role": "user", "content": user_prompt},
        ]

        completion = client.beta.chat.completions.parse(
            model="gpt-4o-mini",
            messages=messages,
            temperature=0,
            response_format=SpeakerList,
        )

        # Extract the parsed response
        response = completion.choices[0].message.parsed

        # Replace "SPEAKER_XX" with actual speaker names
        updated_transcript = transcript_for_prompt
        for speaker in response.speakers:
            pattern = f"{speaker.speakerId}:"
            updated_transcript = updated_transcript.replace(pattern, f"{speaker.name}:")
        return updated_transcript

    except Exception as e:
        logger.error("✗ Error calling OpenAI for speaker identification: %s", str(e))
        logger.error(traceback.format_exc())
        return transcript_for_prompt

def process_video_url(url, sender_email, audio_file=None, video_title=None, upload_date=None):
    """Main function to process a Chinese language video URL and email results"""
    logger.info(f"Starting Chinese transcription processing for URL: {url}")
    logger.info(f"Sender email: {sender_email}")

    try:
        # Set up temporary directories
        temp_dirs, temp_base = setup_temp_dirs()

        if audio_file:
            # Use pre-recorded audio file (from live stream recording)
            audio_path = audio_file
            logger.info(f"Using pre-recorded audio file: {audio_path}")
            logger.info(f"Video title: {video_title}")
            logger.info(f"Upload date: {upload_date}")
        else:
            # Download audio
            logger.info(f"Downloading audio from URL...")
            _, video_title, upload_date = download_audio(url, temp_dirs['audio'])
            audio_path = download_audio_if_needed(url, temp_dirs['audio'])

        if not audio_path:
            raise Exception("Failed to download audio")

        # Process the audio file
        filename = os.path.basename(audio_path)
        base_name = os.path.splitext(filename)[0]
        logger.info(f"Processing audio file: {filename}")

        # Define output paths
        diarized_path = os.path.join(temp_dirs['transcripts'], f"diarized_{base_name}.txt")
        named_path = os.path.join(temp_dirs['named'], f"named_{base_name}.txt")
        html_path = os.path.join(temp_dirs['named'], f"transcript_{base_name}.html")
        pdf_path = os.path.join(temp_dirs['named'], f"transcript_{base_name}.pdf")

        # Perform transcription using AssemblyAI with Chinese language
        logger.info("Starting AssemblyAI transcription with Chinese language (zh)...")
        config = aai.TranscriptionConfig(
            speaker_labels=True,
            language_code="zh"  # Mandarin Chinese
        )
        transcript = aai.Transcriber().transcribe(audio_path, config)

        # Write diarized transcript
        with open(diarized_path, 'w', encoding='utf-8') as f:
            for utterance in transcript.utterances:
                f.write(f"Speaker {utterance.speaker}: {utterance.text}\n")
        logger.info("✓ Diarized Chinese transcript created")

        # Process speaker names with OpenAI
        logger.info("Processing speaker identification with OpenAI (Chinese content)...")
        named_transcript = process_names(diarized_path, base_name)

        # Create formatted outputs
        with open(named_path, 'w', encoding='utf-8') as f:
            f.write(named_transcript)

        html_content = create_html_transcript(named_transcript)
        with open(html_path, 'w', encoding='utf-8') as f:
            f.write(html_content)

        create_pdf_transcript(named_transcript, pdf_path)
        logger.info("✓ Created all Chinese transcript formats")

        # Send email with transcripts
        if send_email_with_transcript(pdf_path, html_path, sender_email, video_title or base_name):
            logger.info(f"✓ Process completed successfully - Chinese transcript email sent to {sender_email}")
        else:
            logger.error(f"✗ Failed to send email with Chinese transcript to {sender_email}")

    except Exception as e:
        logger.error(f"✗ Error processing Chinese video: {str(e)}")
        logger.error(traceback.format_exc())

    finally:
        # Clean up temporary files
        try:
            shutil.rmtree(temp_base)
            logger.info("✓ Cleaned up temporary files")
        except Exception as e:
            logger.warning(f"Failed to clean up temporary files: {str(e)}")

if __name__ == "__main__":
    if len(sys.argv) > 2:
        process_video_url(sys.argv[1], sys.argv[2])
    else:
        print("Usage: python transcribe_chinese.py <video_url> <sender_email>")
