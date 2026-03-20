#!/usr/bin/env python3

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
from typing import List, Optional
import openai
from openai import OpenAI
import assemblyai as aai
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.mime.application import MIMEApplication
from email.mime.image import MIMEImage
import tempfile
from dotenv import load_dotenv
load_dotenv()
import requests
import re
import json
from anthropic import Anthropic, InternalServerError, RateLimitError
from anthropic._exceptions import OverloadedError
from logging_config import setup_service_logging
from gemini_whiteboard import generate_whiteboard_image, generate_corporate_slide
from transcribeslide import generate_slide_pptx, convert_pptx_to_image
from concurrent.futures import ThreadPoolExecutor
from transcription_callback import send_transcription_event, extract_summary_bullets, infer_source_type

# Initialize OpenAI client
oai_client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])

# Initialize Anthropic client
anthropic_client = Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])

# Retry settings for transient Claude API errors (520s, overloaded, rate limits)
SUMMARY_MAX_RETRIES = 3
SUMMARY_RETRY_DELAYS = [10, 30, 60]

# Add these Pydantic models
class SpeakerIdentity(BaseModel):
    speakerId: str
    name: str

class SpeakerList(BaseModel):
    speakers: List[SpeakerIdentity]

# Use centralized logging configuration
logger = setup_service_logging('transcribedeep')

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
        'reportlab',
        'anthropic'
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
    temp_base = tempfile.mkdtemp(prefix='transcribedeep_')
    temp_dirs = {
        'audio': os.path.join(temp_base, 'audio'),
        'transcripts': os.path.join(temp_base, 'transcripts'),
        'named': os.path.join(temp_base, 'named'),
        'summaries': os.path.join(temp_base, 'summaries'),
        'slides': os.path.join(temp_base, 'slides')
    }
    for dir_path in temp_dirs.values():
        os.makedirs(dir_path, exist_ok=True)
        logger.info(f"Created temporary directory: {dir_path}")
    return temp_dirs, temp_base

# Set up API keys
aai.settings.api_key = os.environ["ASSEMBLYAI_API_KEY"]
openai.api_key = os.environ["OPENAI_API_KEY"]

# -------------------------------------------------------------------------
# 2. Email functionality
# -------------------------------------------------------------------------
def send_email_with_transcript_and_summary(pdf_path, html_path, summary_path, summary_html, recipient_email, video_title, video_url, sender_message=None, whiteboard_image: Optional[bytes] = None, slide_image: Optional[bytes] = None, pptx_bytes: Optional[bytes] = None):
    """Send email with PDF, HTML transcript, and summary attachments.
    summary_html: HTML string to embed in email body.
    video_url: Source URL to include as a link in the email.
    recipient_email: Can be a string (single email) or list of emails
    sender_message: Optional message from the sender to display at top of email
    whiteboard_image: Optional PNG bytes for whiteboard illustration to embed
    slide_image: Optional PNG bytes for slide screenshot to embed
    pptx_bytes: Optional raw PPTX bytes to attach as file
    """
    # Use multipart/alternative for plain + HTML body
    msg = MIMEMultipart('mixed')
    msg['From'] = os.environ["GMAIL_ADDRESS"]

    # Handle both single recipient and multiple recipients
    if isinstance(recipient_email, list):
        msg['To'] = ', '.join(recipient_email)
    else:
        msg['To'] = recipient_email

    msg['Subject'] = video_title

    # Create the alternative part (plain + HTML)
    alt_part = MIMEMultipart('alternative')

    plain_body = (
        f"Hello,\n\nYour video transcript and deep summary are ready for: {video_title}.\n"
        f"Source video: {video_url}\n\n"
        "Please see the comprehensive deep summary below and the full transcript attached.\n\n"
        "Best regards,\nTranscription Service"
    )
    alt_part.attach(MIMEText(plain_body, 'plain'))

    # Ensure summary_html is wrapped in basic HTML if not already
    if not summary_html.lower().strip().startswith('<html'):
        summary_html = f"<html><body>{summary_html}</body></html>"

    # Make the title clickable by wrapping it in a link
    import re
    from html import escape

    # Look for the h1 title and wrap its content in a link
    title_pattern = r'(<h1[^>]*>)(.*?)(</h1>)'

    if re.search(title_pattern, summary_html, re.IGNORECASE | re.DOTALL):
        # Wrap the title content in an <a> tag styled as a typical link
        replacement = r'\1<a href="' + escape(video_url) + r'" style="color:#0066cc; text-decoration:underline;">\2</a>\3'
        summary_html = re.sub(title_pattern, replacement, summary_html, flags=re.IGNORECASE | re.DOTALL)

    # Insert sender message if provided (at the very top, before the title header row)
    if sender_message:
        # Create a styled box for the sender message (table-based for Outlook compatibility)
        sender_message_html = f'''
<!-- Sender Message -->
<tr>
<td style="padding:15px 20px; background-color:#f0f8ff; border-bottom:1px solid #4a90e2;">
<table width="100%" cellpadding="0" cellspacing="0" border="0">
<tr>
<td style="padding:8px 12px; border-left:3px solid #4a90e2;">
<div style="font-size:14px; font-style:italic; line-height:1.5; color:#1a1a1a;">
{escape(sender_message)}
</div>
</td>
</tr>
</table>
</td>
</tr>
'''
        # Find the header row (with the h1 title) and insert the sender message BEFORE it
        # Try <!-- Header --> comment first, fall back to first <tr> with <h1>
        header_pattern = r'(<!-- Header -->)'
        if re.search(header_pattern, summary_html, flags=re.IGNORECASE):
            summary_html = re.sub(header_pattern, sender_message_html + r'\1', summary_html, count=1, flags=re.IGNORECASE)
        else:
            h1_row_pattern = r'(<tr>\s*<td[^>]*>.*?<h1[^>]*>)'
            summary_html = re.sub(h1_row_pattern, sender_message_html + r'\1', summary_html, count=1, flags=re.IGNORECASE | re.DOTALL)

    # Helper: find the end of the header row (title <h1> row's closing </tr>)
    def _find_header_row_end(html):
        """Find end position of the header <tr> containing <h1>. Returns (start, end) of match or None."""
        # Try <!-- Header --> comment first
        m = re.search(r'<!-- Header -->.*?</tr>', html, flags=re.IGNORECASE | re.DOTALL)
        if m:
            return m
        # Fallback: first <tr> containing <h1>
        m = re.search(r'<tr>\s*<td[^>]*>.*?<h1[^>]*>.*?</tr>', html, flags=re.IGNORECASE | re.DOTALL)
        return m

    # Insert whiteboard image if provided (after the header/title, before content)
    whiteboard_cid = None
    if whiteboard_image:
        whiteboard_cid = "whiteboard_illustration"
        whiteboard_html = '''
<!-- Whiteboard Illustration -->
<tr>
<td style="padding:15px 20px; text-align:center; background-color:#fafafa;">
<img src="cid:''' + whiteboard_cid + '''" alt="Whiteboard Summary Illustration"
     style="max-width:100%; height:auto; border:1px solid #e0e0e0; border-radius:4px;" />
<div style="font-size:11px; color:#888; margin-top:6px; font-style:italic;">
AI-generated whiteboard illustration
</div>
</td>
</tr>
'''
        header_match = _find_header_row_end(summary_html)
        if header_match:
            insert_pos = header_match.end()
            summary_html = summary_html[:insert_pos] + whiteboard_html + summary_html[insert_pos:]
        else:
            logger.warning("Could not find header row in summary HTML for whiteboard insertion")

    # Insert corporate briefing slide if provided (after whiteboard, before content)
    slide_cid = None
    if slide_image:
        slide_cid = "corporate_slide"
        slide_html = '''
<!-- Corporate Briefing Slide -->
<tr>
<td style="padding:15px 20px; text-align:center; background-color:#fafafa;">
<img src="cid:''' + slide_cid + '''" alt="Corporate Briefing Slide"
     style="max-width:100%; height:auto; border:1px solid #e0e0e0; border-radius:4px;" />
<div style="font-size:11px; color:#888; margin-top:6px; font-style:italic;">
AI-generated corporate briefing slide
</div>
</td>
</tr>
'''
        # Insert after whiteboard (or after header if no whiteboard)
        if whiteboard_image:
            wb_close_pattern = r'<!-- Whiteboard Illustration -->.*?</tr>'
            match = re.search(wb_close_pattern, summary_html, flags=re.IGNORECASE | re.DOTALL)
            if match:
                insert_pos = match.end()
                summary_html = summary_html[:insert_pos] + slide_html + summary_html[insert_pos:]
            else:
                # Fallback: insert after header
                header_match = _find_header_row_end(summary_html)
                if header_match:
                    insert_pos = header_match.end()
                    summary_html = summary_html[:insert_pos] + slide_html + summary_html[insert_pos:]
        else:
            header_match = _find_header_row_end(summary_html)
            if header_match:
                insert_pos = header_match.end()
                summary_html = summary_html[:insert_pos] + slide_html + summary_html[insert_pos:]

    alt_part.attach(MIMEText(summary_html, 'html'))
    msg.attach(alt_part)

    # Attach PDF
    with open(pdf_path, 'rb') as f:
        pdf_attachment = MIMEApplication(f.read(), _subtype='pdf')
        pdf_attachment.add_header('Content-Disposition', 'attachment',
                                filename=os.path.basename(pdf_path))
        msg.attach(pdf_attachment)

    # Attach HTML transcript
    with open(html_path, 'rb') as f:
        html_attachment = MIMEApplication(f.read(), _subtype='html')
        html_attachment.add_header('Content-Disposition', 'attachment',
                                filename=os.path.basename(html_path))
        msg.attach(html_attachment)

    # Attach HTML summary as file too (optional)
    with open(summary_path, 'rb') as f:
        summary_attachment = MIMEApplication(f.read(), _subtype='html')
        summary_attachment.add_header('Content-Disposition', 'attachment',
                                      filename=os.path.basename(summary_path))
        msg.attach(summary_attachment)

    # Attach whiteboard image inline (for CID reference in HTML)
    if whiteboard_image and whiteboard_cid:
        try:
            image_part = MIMEImage(whiteboard_image, _subtype='png')
            image_part.add_header('Content-ID', f'<{whiteboard_cid}>')
            image_part.add_header('Content-Disposition', 'inline', filename='whiteboard.png')
            msg.attach(image_part)
            logger.info("Whiteboard image attached to email")
        except Exception as e:
            logger.warning(f"Failed to attach whiteboard image: {e}")

    # Attach corporate briefing slide inline (for CID reference in HTML)
    if slide_image and slide_cid:
        try:
            slide_img_part = MIMEImage(slide_image, _subtype='png')
            slide_img_part.add_header('Content-ID', f'<{slide_cid}>')
            slide_img_part.add_header('Content-Disposition', 'inline', filename='corporate_slide.png')
            msg.attach(slide_img_part)
            logger.info("Corporate briefing slide attached to email")
        except Exception as e:
            logger.warning(f"Failed to attach corporate briefing slide: {e}")

    # Attach PPTX file
    if pptx_bytes:
        try:
            safe_title = re.sub(r'[^\w\s-]', '', video_title or 'summary')[:80].strip()
            pptx_filename = f"{safe_title}_summary.pptx"
            pptx_attachment = MIMEApplication(pptx_bytes, _subtype='vnd.openxmlformats-officedocument.presentationml.presentation')
            pptx_attachment.add_header('Content-Disposition', 'attachment', filename=pptx_filename)
            msg.attach(pptx_attachment)
            logger.info(f"PPTX file attached: {pptx_filename}")
        except Exception as e:
            logger.warning(f"Failed to attach PPTX file: {e}")

    try:
        with smtplib.SMTP('smtp.gmail.com', 587) as server:
            server.starttls()
            server.login(os.environ["GMAIL_ADDRESS"], os.environ["GMAIL_APP_PASSWORD"])
            server.send_message(msg)

        # Log appropriately for single or multiple recipients
        if isinstance(recipient_email, list):
            logger.info(f"✓ Transcript and summary sent successfully to {', '.join(recipient_email)}")
        else:
            logger.info(f"✓ Transcript and summary sent successfully to {recipient_email}")
        return True
    except Exception as e:
        logger.error(f"✗ Error sending email: {str(e)}")
        return False

# -------------------------------------------------------------------------
# 3. Video and audio processing
# -------------------------------------------------------------------------
def download_audio(url, output_dir):
    """Download audio from video URL (supports YouTube, X/Twitter, Apple Podcasts, and other platforms)"""

    # Handle Apple Podcasts specially
    if 'podcasts.apple.com' in url:
        # Clean the URL to ensure it's properly formatted
        url = re.sub(r'([?&]i=\d+)[^\s&?]*', r'\1', url)
        logger.info(f"Processing Apple Podcast URL: {url}")

        try:
            # Try to get episode info first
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
                'outtmpl': os.path.join(output_dir, '%(title)s.%(ext)s'),
                'user_agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            }

            with YoutubeDL(ydl_opts) as ydl:
                try:
                    # First try direct download with yt-dlp
                    logger.info("Attempting direct Apple Podcast download with yt-dlp")
                    info = ydl.extract_info(url, download=True)
                    filename = ydl.prepare_filename(info)
                    base, _ = os.path.splitext(filename)
                    mp3_file = f"{base}.mp3"

                    # Get metadata
                    title = info.get('title', 'Unknown Title')
                    upload_date = None
                    if 'release_date' in info:
                        upload_date = info['release_date']
                    elif 'upload_date' in info:
                        date_str = info['upload_date']
                        try:
                            upload_date = datetime.strptime(date_str, '%Y%m%d').strftime('%B %d, %Y')
                        except ValueError:
                            upload_date = None

                    if os.path.exists(mp3_file):
                        logger.info(f"Successfully downloaded Apple Podcast with yt-dlp: {mp3_file}")
                        return mp3_file, title, upload_date

                except Exception as e:
                    logger.warning(f"Direct yt-dlp download failed: {str(e)}. Trying alternate method...")

                # If direct download failed, try alternate method
                info = ydl.extract_info(url, download=False)
                title = info.get('title', 'podcast').replace('/', '_').replace('\\', '_')
                mp3_file = os.path.join(output_dir, f"{title}.mp3")

                # Try to extract audio URL from webpage
                headers = {
                    'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
                    'Accept': '*/*',
                    'Accept-Language': 'en-US,en;q=0.9',
                    'Origin': 'https://podcasts.apple.com',
                    'Referer': 'https://podcasts.apple.com/'
                }

                logger.info("Fetching Apple Podcast page to extract audio URL")
                response = requests.get(url, headers=headers)
                if response.status_code != 200:
                    logger.error(f"Failed to retrieve Apple Podcast page, status code: {response.status_code}")
                    return None, None, None

                html = response.text

                # Try multiple patterns to find audio URL
                patterns = [
                    r'(https://audio-ssl\.itunes\.apple\.com/[^"\s<>]+\.(?:mp3|m4a))',
                    r'(https://[^"\s<>]+\.cdn\.apple-podcasts\.com/[^"\s<>]+\.(?:mp3|m4a))',
                    r'"assetUrl"\s*:\s*"([^"]+)"',
                    r'"previewUrl"\s*:\s*"([^"]+)"',
                    r'(https://[^"\s<>]+\.buzzsprout\.com/[^"\s<>]+\.(?:mp3|m4a))',
                    r'(https://[^"\s<>]+\.megaphone\.fm/[^"\s<>]+\.(?:mp3|m4a))',
                    r'(https://[^"\s<>]+\.libsyn\.com/[^"\s<>]+\.(?:mp3|m4a))',
                    r'(https://[^"\s<>]+\.podbean\.com/[^"\s<>]+\.(?:mp3|m4a))',
                    r'(https://[^"\s<>]+\.simplecast\.com/[^"\s<>]+\.(?:mp3|m4a))',
                    r'(https://[^"\s<>]+\.art19\.com/[^"\s<>]+\.(?:mp3|m4a))',
                    r'(https://[^"\s<>]+\.omny\.fm/[^"\s<>]+\.(?:mp3|m4a))',
                    r'(https://dts\.podtrac\.com/[^"\s<>]+\.(?:mp3|m4a))',
                    r'(https://[^"\s<>]+\.(?:mp3|m4a))'  # Generic fallback
                ]

                audio_url = None
                for pattern in patterns:
                    match = re.search(pattern, html)
                    if match:
                        audio_url = match.group(1).replace('\\/', '/')
                        logger.info(f"Found audio URL with pattern: {pattern[:50]}...")
                        break

                if not audio_url:
                    logger.error("No downloadable audio URL found on the Apple Podcast page")
                    return None, None, None

                logger.info(f"Downloading from URL: {audio_url[:100]}...")

                # Download the audio file
                with requests.get(audio_url, headers=headers, stream=True) as r:
                    r.raise_for_status()
                    with open(mp3_file, 'wb') as f:
                        for chunk in r.iter_content(chunk_size=8192):
                            if chunk:
                                f.write(chunk)

                if os.path.exists(mp3_file):
                    logger.info(f"Successfully downloaded Apple Podcast audio: {mp3_file}")
                    # Try to get upload date from info if available
                    upload_date = None
                    if 'release_date' in info:
                        upload_date = info['release_date']
                    elif 'upload_date' in info:
                        try:
                            upload_date = datetime.strptime(info['upload_date'], '%Y%m%d').strftime('%B %d, %Y')
                        except:
                            upload_date = None
                    return mp3_file, title, upload_date
                else:
                    logger.error("Apple Podcast audio file not found after download")
                    return None, None, None

        except Exception as e:
            logger.error(f"Error downloading Apple Podcast: {str(e)}")
            logger.error(traceback.format_exc())
            return None, None, None

    # Original handling for YouTube, X/Twitter, and other platforms
    try:
        # STEP 1: First extract info without downloading to get and sanitize the title
        ydl_info_opts = {
            'quiet': True,
            'no_warnings': True,
            'extract_flat': False,
        }

        with YoutubeDL(ydl_info_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            raw_title = info.get('title', 'Unknown Title')

            # CRITICAL: Sanitize title to prevent "filename too long" errors
            # Remove dangerous characters and truncate to safe length
            safe_title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', raw_title)
            safe_title = safe_title[:100].strip()  # Max 100 chars for filename safety
            if not safe_title:
                safe_title = 'audio_download'

            logger.info(f"Sanitized title: '{safe_title}' (original: '{raw_title[:100]}...')")

        # STEP 2: Download with sanitized filename
        ydl_opts = {
            'format': 'bestaudio/best',
            'postprocessors': [{
                'key': 'FFmpegExtractAudio',
                'preferredcodec': 'mp3',
                'preferredquality': '192',
            }],
            'outtmpl': os.path.join(output_dir, f'{safe_title}.%(ext)s'),  # Use sanitized title
            'quiet': False,
            'no_warnings': False,
            'extract_flat': False,  # Ensure we extract the actual video
            'ignore_no_formats_error': True,  # Don't fail if format selection fails
        }

        with YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            # Use our sanitized filename instead of ydl.prepare_filename
            base = os.path.join(output_dir, safe_title)
            mp3_file = f"{base}.mp3"

            # Try to get upload date in proper format
            upload_date = None
            if 'upload_date' in info and info['upload_date']:
                # YouTube format: YYYYMMDD
                date_str = info['upload_date']
                try:
                    upload_date = datetime.strptime(date_str, '%Y%m%d').strftime('%B %d, %Y')
                except ValueError:
                    upload_date = info.get('upload_date', '')
            elif 'release_date' in info:
                upload_date = info.get('release_date', '')

            if os.path.exists(mp3_file):
                logger.info(f"Successfully downloaded audio: {mp3_file}")
                # Return the ORIGINAL raw_title for display, not the sanitized filename
                return mp3_file, raw_title, upload_date
            else:
                logger.error("MP3 file not found after download")
                return None, None, None
    except Exception as e:
        logger.error(f"Error downloading audio: {str(e)}")
        logger.error(traceback.format_exc())
        return None, None, None

# -------------------------------------------------------------------------
# 4. Transcription and speaker identification
# -------------------------------------------------------------------------
def process_names(transcript_path, base_filename):
    """
    Use OpenAI to identify speaker names from a diarized transcript.
    The transcript is expected to have lines in the format: Speaker 0: ... or Speaker A: ...
    """
    # Initialize OpenAI client with API key
    client = oai_client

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

    # Use the base filename in the prompt
    user_prompt = f"""
    You will be given a diarized transcript of a conversation or audio recording from the video titled: "{base_filename}".
    Your task is to analyze this transcript and identify the speakers based on the content of their speech.
    Create a list of identities for the speaker IDs provided.
    In some cases the video title may help you identify the speakers, but not always.
    <diarized_transcript>
    {transcript_for_prompt}
    </diarized_transcript>

    ONLY RETURN FUNCTIONAL JSON- NO OTHER OUTPUT
    """

    try:
        messages = [
            {"role": "system", "content": "You are a helpful assistant"},
            {"role": "user", "content": user_prompt},
        ]

        completion = client.beta.chat.completions.parse(
            model="gpt-4o-mini",  # or your available model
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

# -------------------------------------------------------------------------
# 5. DEEP Summary generation with Claude Sonnet 4.6
# -------------------------------------------------------------------------
def _strip_code_fences(text: str) -> str:
    """Remove markdown-style triple backtick code fences (e.g. ```html ... ```)
    and extract only HTML content, filtering out any review commentary.

    This ensures we only get the actual HTML and not Claude's internal review process."""
    import re

    # First, try to extract from code fences
    fence_pattern = re.compile(r"```[\w]*\n([\s\S]*?)```", re.MULTILINE)
    matches = fence_pattern.findall(text)
    if matches:
        text = "\n".join([m.strip() for m in matches]).strip()
    else:
        text = text.strip()

    # Now extract only the HTML portion (from <!DOCTYPE or <html to closing </html>)
    # This filters out any markdown commentary that appears before/after the HTML
    html_pattern = re.compile(
        r'(<!DOCTYPE[^>]*>.*?<html>.*?</html>|<html>.*?</html>)',
        re.IGNORECASE | re.DOTALL
    )
    html_match = html_pattern.search(text)
    if html_match:
        return html_match.group(1).strip()

    # If no HTML found, return original text (fallback)
    return text

def generate_summary(transcript_text, video_title):
    """Generate a comprehensive DEEP summary using Claude Sonnet 4.6 with adaptive thinking and two-pass refinement.

    This is the DEEP SUMMARY variant with:
    - More insights (4-8 instead of 3-6)
    - More bullets per insight (0-4 instead of 0-2)
    - Encouragement for nested sub-insights
    - Adaptive thinking with high effort
    - Focus on comprehensiveness over brevity

    The returned HTML will contain:
    1. Executive summary with key insights
    2. Detailed analysis with evidence
    3. Quick reference section for at-a-glance understanding

    Process:
    1. First pass: Deep analysis with adaptive thinking (high effort)
    2. Second pass: Refinement and enhancement (high effort)
    """

    # FIRST PASS: Initial summary generation with extended thinking
    first_pass_prompt = f"""Create a comprehensive deep analysis summary for this transcript.

VIDEO: "{video_title}"

YOUR TASK - FIRST PASS (AGGRESSIVE TOPIC COVERAGE):
Be AGGRESSIVE in finding ALL topics, themes, and insights. Extract 4-8 insights - cast a wide net. For each insight: name it clearly, back it up with specifics from the transcript (numbers, quotes, examples). Don't worry about perfect polish in this first pass - focus on COMPREHENSIVE COVERAGE of all important content.

FIRST PASS MINDSET:
- Better to capture too much than miss important themes
- Don't self-censor - if it seems relevant, include it
- Use nested sub-insights liberally to organize complex topics
- Bullets can be a bit rough/working draft - the second pass will tidy up
- Your job: find EVERYTHING important in the transcript

SYSTEMATIC COVERAGE CHECKLIST - scan for:
- Data/statistics/numbers mentioned
- Direct quotes from speakers
- Concrete examples or case studies
- Predictions or future outlook
- Contrarian or surprising points
- Technical details that matter
- Business/practical implications
- Context or background information
Go through this checklist to ensure nothing important is missed.

CRITICAL FORMATTING RULE FOR KEY INSIGHTS:
- Insight title can stand alone if it's a clear, self-contained claim
- If explanation is needed: use 0-4 BULLET POINTS (you can use more bullets than the standard summary)
- Each bullet should capture a key point with evidence
- Use bullets liberally to capture nuanced points
- Use nested sub-insights to organize complex topics

STRUCTURAL FLEXIBILITY (use your judgment):
- SIMPLE: Insight title stands alone (if sufficient)
- DEFAULT: Insight title + 0-4 bullets (when explanation helps)
- COMPLEX: Use nested sub-insights
  - Main insight title + optional brief intro
  - Sub-insight A title (can stand alone OR + 0-4 indented bullets with • symbol)
  - Sub-insight B title (can stand alone OR + 0-4 indented bullets with • symbol)
  - All bullets use • symbol, up to 4 per insight/sub-insight, indented from parent with proper text wrapping
  - Rules apply recursively to all nested levels
- USE SUB-INSIGHTS LIBERALLY when content warrants deeper organization
- This is YOUR decision - exercise agency based on content needs

WRITING RULES:
✓ DO: Write like you're explaining to a smart colleague. Use simple words. Be specific with numbers and names. Let titles stand alone when sufficient, add BULLETS (0-4) when context helps. Be thorough and comprehensive. Add structure (sub-insights) when it helps organize complex information. Look for subtle themes, secondary arguments, and nuanced points. CAST A WIDE NET - find all important content.
✗ DON'T: Use jargon ("leverage," "synergies," "paradigm shift"). Make vague claims without evidence. Write "utilize" when you mean "use." Write paragraphs under insight titles. Use em dashes (—) - use regular punctuation instead.

QUALITY BAR FOR FIRST PASS:
- Every insight must come directly from the transcript - do not add external information or assumptions
- EVIDENCE REQUIRED: Every bullet must have AT LEAST ONE of: (1) specific number/percentage, (2) direct quote, (3) concrete example. No abstract claims without evidence.
- Every insight must pass the "so what?" test - why should anyone care?
- Look for: main themes, subtle themes, contextual details, secondary arguments, implications, nuanced points
- Assume readers will skim titles and the TL;DR but want comprehensive coverage
- 4-8 great insights with depth - err on the side of MORE coverage
- Title can stand alone OR use 0-4 BULLETS
- All bullets use • symbol for consistency
- If using nested sub-insights (encouraged for complex topics), apply same approach recursively to each level
- Prioritize COMPREHENSIVE COVERAGE - second pass will polish and tidy up
- Order insights by importance - most impactful first

HTML TEMPLATE (use this exact structure - Outlook-compatible):

The template uses table-based layout with minimal styling. Key structure:
1. Title header (17px, normal weight, {video_title}) - styled as blue underlined link by system
2. TL;DR content (NO label, just one powerful sentence 17px in gray box - the single most important thing)
3. Key insights (4-8 numbered insights 17px with titles that can stand alone or have 0-4 bullet explanations) - PRIMARY FOCUS
4. Footer (simple service label, 12px smaller text)

UNIFORM FONT SIZING & COLOR: All text is 17px except footer (12px). ALL text uses color:#1a1a1a (same dark color throughout)
THAT'S IT - No additional sections after key insights

CRITICAL FORMATTING:
- Numbers inline with titles: "1. Title Here" not separate badge
- Clean, minimal design: light borders (#e0e0e0)
- UNIFORM FONT SIZE: All text is 17px (title, headers, body text) except footer (12px)
- UNIFORM COLOR: ALL text is #1a1a1a - numbers, titles, bullets, body text (consistency matters)
- NO "key insights" section header - go straight from TL;DR to first numbered insight
- Title is styled as typical link (blue #0066cc, underlined) - system adds this automatically
- TL;DR has NO label, just the content sentence in gray box
- All text is normal weight (not bold) except insight titles
- Any insight title (main or sub) can stand alone if it's a clear, complete claim
- If explanation needed: use 0-4 BULLETS (you have more room for detail in deep summary)
- ALL bullets use • symbol (main insights and sub-insights)
- Each bullet: meaningful detail with evidence (more detailed than standard summary)
- Bullets must be indented from their parent title (margin-left:20px on bullet container)
- Bullets use display:table layout so wrapped text aligns perfectly with first line
- Sub-insight titles follow same rules: can stand alone or have 0-4 indented bullets with •
- Sub-bullets must be visibly indented from their parent insight (margin-left:30px on bullet container)
- Exercise judgment: standalone or bullets based on clarity needs, nested sub-insights when complexity demands it
- Compact spacing: insights have margin-bottom:8px, TL;DR margin-bottom:10px
- NO optional sections after key insights - just footer

<!DOCTYPE html>
<html>
<head>
<meta http-equiv="Content-Type" content="text/html; charset=utf-8">
</head>
<body style="margin:0; padding:0; font-family:Arial,sans-serif; font-size:15px; line-height:1.5; color:#1a1a1a; background-color:#f5f5f5;">
<table width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color:#f5f5f5;">
<tr>
<td align="center" style="padding:15px 10px;">
<table width="650" cellpadding="0" cellspacing="0" border="0" style="background-color:#ffffff; border:1px solid #e0e0e0;">

<!-- Header -->
<tr>
<td style="padding:20px 20px; border-bottom:3px solid #e0e0e0;">
<h1 style="margin:0; padding:0; font-size:17px; font-weight:normal; line-height:1.3; color:#1a1a1a;">{video_title}</h1>
</td>
</tr>

<tr>
<td style="padding:20px;">

<!-- TL;DR (no label, just content) -->
<table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-bottom:10px;">
<tr>
<td style="padding:10px; border-left:3px solid #e0e0e0;">
<div style="font-size:17px; line-height:1.5; color:#1a1a1a; font-weight:normal;">
[One sentence: the single most important thing to know]
</div>
</td>
</tr>
</table>

<!-- Insight 1 (Simple format with more bullets) -->
<table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-bottom:8px;">
<tr>
<td style="padding:10px 10px 10px 10px; border-left:2px solid #e0e0e0;">
<div style="font-size:17px; font-weight:bold; color:#1a1a1a; margin:0 0 6px 0; line-height:1.3;">
<span style="display:inline-block; color:#1a1a1a; margin-right:8px;">1.</span>[Compelling Title]
</div>
<div style="font-size:17px; line-height:1.5; color:#1a1a1a; margin-left:20px;">
<div style="display:table; margin-bottom:4px;"><div style="display:table-cell; padding-right:8px;">•</div><div style="display:table-cell;">[Optional bullet 1: Key point with specific evidence and detail]</div></div>
<div style="display:table; margin-bottom:4px;"><div style="display:table-cell; padding-right:8px;">•</div><div style="display:table-cell;">[Optional bullet 2: Supporting detail with context]</div></div>
<div style="display:table; margin-bottom:4px;"><div style="display:table-cell; padding-right:8px;">•</div><div style="display:table-cell;">[Optional bullet 3: Additional nuance or implication]</div></div>
<div style="display:table; margin-bottom:4px;"><div style="display:table-cell; padding-right:8px;">•</div><div style="display:table-cell;">[Optional bullet 4: Further evidence or context]</div></div>
</div>
</td>
</tr>
</table>

<!-- Insight 2 (With sub-insights - use liberally when complexity warrants structure) -->
<table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-bottom:8px;">
<tr>
<td style="padding:10px 10px 10px 10px; border-left:2px solid #e0e0e0;">
<div style="font-size:17px; font-weight:bold; color:#1a1a1a; margin:0 0 6px 0; line-height:1.3;">
<span style="display:inline-block; color:#1a1a1a; margin-right:8px;">2.</span>[Main Insight Title for Complex Topic]
</div>
<div style="font-size:17px; line-height:1.5; color:#1a1a1a; margin-bottom:8px;">
[Optional 1-2 sentence intro if needed to frame the complexity]
</div>
<!-- Sub-insight A (indented from parent, 0-4 bullets) -->
<div style="margin-left:20px; margin-bottom:6px;">
<div style="font-size:17px; font-weight:600; color:#1a1a1a; margin-bottom:4px;">
• [Sub-insight A title - can stand alone]
</div>
<div style="font-size:17px; line-height:1.5; color:#1a1a1a; margin-left:30px;">
<div style="display:table; margin-bottom:4px;"><div style="display:table-cell; padding-right:8px;">•</div><div style="display:table-cell;">[Optional bullet 1 with detail]</div></div>
<div style="display:table; margin-bottom:4px;"><div style="display:table-cell; padding-right:8px;">•</div><div style="display:table-cell;">[Optional bullet 2 with detail]</div></div>
<div style="display:table; margin-bottom:4px;"><div style="display:table-cell; padding-right:8px;">•</div><div style="display:table-cell;">[Optional bullet 3 with detail]</div></div>
<div style="display:table; margin-bottom:4px;"><div style="display:table-cell; padding-right:8px;">•</div><div style="display:table-cell;">[Optional bullet 4 with detail]</div></div>
</div>
</div>
<!-- Sub-insight B (indented from parent, 0-4 bullets) -->
<div style="margin-left:20px; margin-bottom:6px;">
<div style="font-size:17px; font-weight:600; color:#1a1a1a; margin-bottom:4px;">
• [Sub-insight B title - can stand alone]
</div>
<div style="font-size:17px; line-height:1.5; color:#1a1a1a; margin-left:30px;">
<div style="display:table; margin-bottom:4px;"><div style="display:table-cell; padding-right:8px;">•</div><div style="display:table-cell;">[Optional bullet 1 with detail]</div></div>
<div style="display:table; margin-bottom:4px;"><div style="display:table-cell; padding-right:8px;">•</div><div style="display:table-cell;">[Optional bullet 2 with detail]</div></div>
<div style="display:table; margin-bottom:4px;"><div style="display:table-cell; padding-right:8px;">•</div><div style="display:table-cell;">[Optional bullet 3 with detail]</div></div>
<div style="display:table; margin-bottom:4px;"><div style="display:table-cell; padding-right:8px;">•</div><div style="display:table-cell;">[Optional bullet 4 with detail]</div></div>
</div>
</div>
</td>
</tr>
</table>

<!-- Repeat for remaining insights (4-8 total) - choose simple or structured format based on content complexity -->

<!-- Footer -->
<table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top:30px;">
<tr>
<td style="text-align:center; padding:20px 0;">
<div style="font-size:12px; color:#999999; margin:0;">Transcription and Deep Summary Service</div>
<div style="font-size:10px; color:#bbbbbb; margin-top:8px;">AI: AssemblyAI (transcription) · OpenAI GPT-4o-mini (speaker ID) · Claude Sonnet 4.6 (summary) · Gemini (illustration)</div>
</td>
</tr>
</table>

</td></tr></table>
</td></tr></table>
</body>
</html>

ADAPT THE STRUCTURE - EXERCISE AGENCY:
You are empowered to make intelligent structural decisions based on the content:
- KEY INSIGHTS is the primary focus - make these excellent and comprehensive
- Use 4-8 insights (more than standard summary)
- Use 0-4 bullets per insight (more than standard summary)
- Use sub-insights liberally when complexity genuinely warrants structure
- Look for subtle themes, secondary arguments, contextual details, implications
- NO optional sections after key insights - keep it clean and focused
- Structure is: title → tl;dr → key insights → footer
- Template is a guide, not gospel - prioritize clarity and comprehensiveness over rigid structure
- This is a DEEP SUMMARY - be thorough and detailed

TRANSCRIPT:
{transcript_text}"""

    try:
        # FIRST PASS: Generate initial summary with extended thinking
        logger.info("Starting first pass DEEP summary generation with Claude Sonnet 4.6 (adaptive thinking)...")

        # Split first_pass_prompt into instructions and transcript for caching
        # The transcript part is the last line starting with "TRANSCRIPT:"
        first_pass_instructions = first_pass_prompt.rsplit('\nTRANSCRIPT:', 1)[0]

        for attempt in range(SUMMARY_MAX_RETRIES):
            try:
                with anthropic_client.messages.stream(
                    model="claude-opus-4-6",
                    max_tokens=64000,
                    thinking={
                        "type": "adaptive"
                    },
                    output_config={"effort": "high"},
                    messages=[
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "text",
                                    "text": first_pass_instructions
                                },
                                {
                                    "type": "text",
                                    "text": f"TRANSCRIPT:\n{transcript_text}"
                                }
                            ]
                        }
                    ]
                ) as stream:
                    first_response = stream.get_final_message()
                break
            except (InternalServerError, OverloadedError, RateLimitError) as e:
                if attempt < SUMMARY_MAX_RETRIES - 1:
                    delay = SUMMARY_RETRY_DELAYS[attempt]
                    logger.warning(f"Claude API transient error on DEEP pass 1 (attempt {attempt + 1}/{SUMMARY_MAX_RETRIES}), retrying in {delay}s: {type(e).__name__}")
                    time.sleep(delay)
                else:
                    raise

        # Extract first pass result (skip thinking blocks, get text content)
        first_pass_summary = None
        if first_response.content and len(first_response.content) > 0:
            # Extract text content blocks (skip thinking blocks)
            text_blocks = [block.text for block in first_response.content if hasattr(block, 'text') and block.type == 'text']
            if text_blocks:
                first_pass_summary = _strip_code_fences('\n'.join(text_blocks))
                logger.info(f"✓ First pass DEEP summary generated successfully (stop_reason: {first_response.stop_reason})")

        if not first_pass_summary:
            logger.error("No content from first pass")
            return "<p><strong>Error: First pass summary generation failed.</strong></p>"

        # SECOND PASS: Review and enhance the summary
        logger.info("Starting second pass DEEP summary refinement with Claude Sonnet 4.6 (adaptive thinking)...")

        # Build second pass prompt with multiple content blocks for optimal caching
        second_pass_intro = f"""Review this DEEP summary against the original transcript. Make targeted improvements where they add real value. This is a DEEP SUMMARY workflow - prioritize comprehensiveness and depth.

VIDEO: "{video_title}"

ORIGINAL FIRST PASS INSTRUCTIONS:
The first pass was given these instructions:
---"""

        second_pass_task = """---

FIRST PASS OUTPUT:
{first_pass_summary}

FULL TRANSCRIPT (for cross-checking):
{transcript_text}

YOUR TASK - SECOND PASS REFINEMENT & POLISH:
You are now reviewing the first pass output for the DEEP SUMMARY workflow. The first pass was aggressive about coverage - your job is to TIDY UP and REFINE. Evaluate both:
1. Whether it followed the original instructions appropriately
2. Whether the content quality and comprehensiveness meet the bar for a deep summary

SECOND PASS MINDSET - TIDY UP & MAKE CRISP:
- Make bullets CRISP and CONCISE - trim any verbosity
- Each bullet should be punchy and to-the-point
- Remove redundant points, consolidate where appropriate
- Polish and refine - this is the final output
- Keep comprehensive topic coverage but make the writing sharp
- Every word should earn its place
- FINAL OUTPUT MUST HAVE: Comprehensive theme coverage + CRISP, PUNCHY bullets under each theme

EXPLICIT EDITING RULES FOR CRISP BULLETS:
1. Cut unnecessary adverbs (very, really, quite, somewhat)
2. Remove hedging language (seems, appears, might, possibly)
3. Use active voice, not passive
4. Lead with the key point - put the punch first
5. One idea per bullet - if it has "and" consider splitting
6. Ask: "Can this bullet stand alone and be understood?"
7. Maximum impact, minimum words
8. Each bullet must have evidence (number/quote/example)

WHAT TO CHECK:
1. Coverage - Did we miss any major themes, subtle themes, or data points from the transcript? Review the full transcript carefully for significant insights, secondary arguments, contextual details, or key nuances not captured in the first pass.
2. Evidence - Does EVERY bullet have specific evidence (number/quote/example)? Strengthen weak bullets.
3. "So what?" - Does each insight explain why it matters?
4. TL;DR - Does it capture the single most important thing?
5. Accuracy - Is everything grounded in the actual transcript (no hallucinations or external knowledge)?
6. CONSOLIDATION SCAN - Before finalizing, scan for redundancy: if 2+ bullets make similar points, merge into one stronger, crisper bullet.
7. Bullet Crispness - Apply ALL 8 editing rules above. Are bullets CRISP and CONCISE? Trim verbose bullets. Each should be punchy and to-the-point. No fluff, no hedging, no unnecessary words.
8. Bullet Format - Are Key Insights using 0-4 BULLETS under each title? All using • symbol?
9. Sub-bullet Format - If sub-insights were used, are sub-bullets 0-4 per sub-insight? Are they using • symbol? Are they properly indented with hanging indent? Are they CRISP?
10. Nested Structure - Were sub-insights used appropriately? Are rules applied recursively?
11. Structure - Was appropriate judgment used (simple bullet format for straightforward topics, nested sub-insights when complexity demands it)
12. Salience Ordering - Are insights ordered by importance (most impactful first)? Within each insight, are bullets ordered by importance?
13. Clean Structure - Is it just title → tl;dr → insights → footer with NO "key insights" section header?
14. Formatting - NO "tl;dr" label (just content)? NO "key insights" header (go straight to numbered insights)? Title will be blue/underlined link? Bullets use display:table for perfect alignment? Uniform font sizing (17px all text except 12px footer)? Uniform color (#1a1a1a for ALL text)?
15. Compact Spacing - insights margin-bottom:8px, TL;DR margin-bottom:10px, padding:10px?
16. Missed Content - Are there any critical insights, subtle themes, secondary arguments, important context, or key nuances from the transcript that were overlooked in the first pass?

ADDING NEW INSIGHTS (0-3 if warranted for deep summary):
You have FULL AUTHORITY to add 0-3 entirely new insights if the first pass missed important content from the transcript. This includes:
- Adding a completely new numbered insight if a major theme, subtle theme, or secondary argument was overlooked
- Adding nested sub-insights under existing insights to capture nuances that were missed
- Elevating content that was mentioned but not given sufficient prominence
- Adding bullets to existing insights if additional detail from the transcript would strengthen them
ONLY add new insights if they truly meet the quality bar (specific evidence, passes "so what?" test, directly from transcript). Don't add filler.

IMPROVEMENT PRINCIPLES - TIDY & REFINE:
- CRISP BULLETS MANDATE: Every single bullet must be CRISP and PUNCHY. Apply all 8 editing rules. Trim verbose bullets ruthlessly. Maximum impact, minimum words.
- CONSOLIDATE RUTHLESSLY: Scan for redundancy - if 2+ bullets make similar points, merge into one stronger, crisper bullet
- EVIDENCE CHECK: Every bullet must have specific evidence (number/quote/example) - strengthen or cut weak bullets
- Strengthen weak areas: vague → specific, generic → distinctive, verbose → concise, passive → active
- Add missing insights: Review the full transcript carefully - if important content was overlooked, ADD IT (0-3 new insights maximum for deep summary)
- For missed content: Add as new numbered insight, or nest as sub-insight under existing insight, whichever makes more structural sense
- SALIENCE ORDER: Reorder insights and bullets by importance - most impactful first
- Already strong? Preserve it as-is, but still check for any gaps in coverage and opportunities to tighten the writing
- Exercise structural judgment: keep simple insights simple, add sub-insight structure when complexity genuinely warrants it
- Keep exact HTML structure and styling (uniform font: 17px all text except footer 12px; uniform color: #1a1a1a for ALL text)
- Maintain jargon-free language and don't use em dashes (—) - use regular punctuation instead
- Only use information from the transcript
- ONE IDEA PER BULLET: If a bullet has multiple ideas connected by "and", consider splitting or choosing the stronger one
- Limit insights and sub-insights to 0-4 bullets each (never 5+)
- ALL bullets use • symbol consistently
- Verify bullets use display:table layout so wrapped text aligns perfectly with first line
- Verify main bullets have margin-left:20px and sub-bullets have margin-left:30px for proper indentation
- Ensure NO "key insights" section header - go straight from TL;DR to first numbered insight
- Ensure NO "tl;dr" label appears - just the TL;DR content in gray box
- Title will be styled as link (blue, underlined) by system automatically
- Compact spacing: insights margin-bottom:8px, TL;DR margin-bottom:10px, padding:10px
- Ensure NO optional sections after insights - just clean structure ending with footer
- REMEMBER: Comprehensive theme/topic coverage + CRISP, PUNCHY bullets under each theme = perfect deep summary

FINAL REMINDER BEFORE OUTPUT:
Your final output should have:
✓ All important themes/topics covered (comprehensive)
✓ Organized with clear structure (nested where helpful)
✓ Every bullet CRISP and PUNCHY (apply all 8 editing rules)
✓ Every bullet has evidence (number/quote/example)
✓ No verbose bullets - maximum impact, minimum words
✓ No redundant bullets - consolidate similar points
✓ Ordered by importance - most impactful first

OUTPUT: The polished HTML deep summary (comprehensive theme coverage with CRISP, PUNCHY bullets under each theme)."""

        for attempt in range(SUMMARY_MAX_RETRIES):
            try:
                with anthropic_client.messages.stream(
                    model="claude-opus-4-6",
                    max_tokens=64000,
                    thinking={
                        "type": "adaptive"
                    },
                    output_config={"effort": "high"},
                    messages=[
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "text",
                                    "text": second_pass_intro
                                },
                                {
                                    "type": "text",
                                    "text": first_pass_prompt
                                },
                                {
                                    "type": "text",
                                    "text": f"---\n\nFIRST PASS OUTPUT:\n{first_pass_summary}"
                                },
                                {
                                    "type": "text",
                                    "text": f"FULL TRANSCRIPT (for cross-checking):\n{transcript_text}"
                                },
                                {
                                    "type": "text",
                                    "text": second_pass_task
                                }
                            ]
                        }
                    ]
                ) as stream:
                    second_response = stream.get_final_message()
                break
            except (InternalServerError, OverloadedError, RateLimitError) as e:
                if attempt < SUMMARY_MAX_RETRIES - 1:
                    delay = SUMMARY_RETRY_DELAYS[attempt]
                    logger.warning(f"Claude API transient error on DEEP pass 2 (attempt {attempt + 1}/{SUMMARY_MAX_RETRIES}), retrying in {delay}s: {type(e).__name__}")
                    time.sleep(delay)
                else:
                    logger.warning(f"Claude API DEEP pass 2 failed after {SUMMARY_MAX_RETRIES} attempts ({type(e).__name__}), falling back to first pass summary")
                    return first_pass_summary

        # Handle second pass response (extract text blocks, skip thinking)
        if second_response.content and len(second_response.content) > 0:
            text_blocks = [block.text for block in second_response.content if hasattr(block, 'text') and block.type == 'text']
            if text_blocks:
                final_summary = _strip_code_fences('\n'.join(text_blocks))
                logger.info(f"✓ Second pass DEEP refinement completed successfully (stop_reason: {second_response.stop_reason})")
                return final_summary

        # If second pass fails, return first pass result
        logger.warning("Second pass produced no content, returning first pass summary")
        return first_pass_summary

    except Exception as e:
        logger.error(f"✗ Error generating DEEP summary with Claude: {str(e)}")
        logger.error(traceback.format_exc())
        return "<p><strong>Error generating deep summary.</strong></p>"

# -------------------------------------------------------------------------
# 6. Main processing function
# -------------------------------------------------------------------------
def process_video_url(url, sender_email, sender_message=None, audio_file=None, video_title=None, upload_date=None, integration_context=None):
    """Main function to process a video URL and email results - DEEP SUMMARY version
    Sends to team members (same list as transcribeteam)"""
    team_emails = [e.strip() for e in os.environ.get("TEAM_EMAILS", "").split(",") if e.strip()]
    logger.info(f"Starting DEEP SUMMARY processing for URL: {url}")
    logger.info(f"Original sender: {sender_email}")
    logger.info(f"Will send results to team: {', '.join(team_emails)}")
    if sender_message:
        logger.info(f"Sender message included: {sender_message[:100]}...")

    # Process the video and send to team
    _process_video_with_recipients(
        url,
        team_emails,
        sender_email,
        sender_message,
        audio_file=audio_file,
        video_title=video_title,
        upload_date=upload_date,
        workflow_name="transcribedeep",
        integration_context=integration_context,
    )

def _process_video_with_recipients(url, recipient_emails, original_sender, sender_message=None, audio_file=None, video_title=None, upload_date=None, workflow_name="transcribedeep", integration_context=None):
    """Core processing function that handles multiple recipients"""
    logger.info(f"Processing URL: {url}")
    logger.info(f"Recipients: {', '.join(recipient_emails)}")
    if sender_message:
        logger.info(f"Will include sender message in email output")

    try:
        # Set up temporary directories
        logger.info("Setting up temporary directories...")
        temp_dirs, temp_base = setup_temp_dirs()
        logger.info(f"Temporary directories created at: {temp_base}")

        if audio_file:
            # Use pre-recorded audio file (from live stream recording)
            audio_path = audio_file
            logger.info(f"Using pre-recorded audio file: {audio_path}")
            logger.info(f"Video title: {video_title}")
            logger.info(f"Upload date: {upload_date}")
        else:
            # Download audio
            logger.info(f"Downloading audio from URL...")
            audio_path, video_title, upload_date = download_audio(url, temp_dirs['audio'])
            logger.info(f"Downloaded audio to: {audio_path}")
            logger.info(f"Video title: {video_title}")
            logger.info(f"Upload date: {upload_date}")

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
        summary_path = os.path.join(temp_dirs['summaries'], f"summary_{base_name}.html")
        logger.info(f"Output paths defined:\n- Diarized: {diarized_path}\n- Named: {named_path}\n- HTML: {html_path}\n- PDF: {pdf_path}\n- Summary: {summary_path}")

        # Perform transcription using AssemblyAI
        logger.info("Starting AssemblyAI transcription...")
        config = aai.TranscriptionConfig(speaker_labels=True)
        transcript = aai.Transcriber().transcribe(audio_path, config)
        logger.info("✓ AssemblyAI transcription completed")

        # Write diarized transcript
        logger.info("Writing diarized transcript...")
        with open(diarized_path, 'w', encoding='utf-8') as f:
            for utterance in transcript.utterances:
                f.write(f"Speaker {utterance.speaker}: {utterance.text}\n")
        logger.info("✓ Diarized transcript created")

        # Process speaker names with OpenAI
        logger.info("Processing speaker identification with OpenAI...")
        named_transcript = process_names(diarized_path, base_name)
        logger.info("✓ Speaker identification completed")

        # Create formatted outputs
        logger.info("Creating formatted outputs...")
        with open(named_path, 'w', encoding='utf-8') as f:
            f.write(named_transcript)

        html_content = create_html_transcript(named_transcript)
        with open(html_path, 'w', encoding='utf-8') as f:
            f.write(html_content)

        create_pdf_transcript(named_transcript, pdf_path)
        logger.info("✓ Created all transcript formats")

        # Generate DEEP summary with Claude Sonnet 4.6 (two-pass process)
        logger.info("Generating DEEP summary with Claude Sonnet 4.6 (two-pass refinement with adaptive thinking)...")
        with open(named_path, 'r', encoding='utf-8') as f:
            transcript_text = f.read()

        summary = generate_summary(transcript_text, video_title or base_name)
        with open(summary_path, 'w', encoding='utf-8') as f:
            f.write(summary)
        logger.info("✓ Generated enhanced DEEP summary with two-pass refinement")

        # Read summary HTML for embedding
        with open(summary_path, 'r', encoding='utf-8') as sf:
            summary_html_content = sf.read()

        # Post completion callback for downstream integrations.
        try:
            ctx = integration_context or {}
            sent = send_transcription_event(
                workflow=workflow_name,
                source_url=url,
                source_type=ctx.get("source_type") or infer_source_type(url),
                video_title=video_title or base_name,
                summary_html=summary_html_content,
                summary_bullets=extract_summary_bullets(summary_html_content),
                sender_email=original_sender,
                topic_id_hint=ctx.get("topic_id_hint"),
                event_id=ctx.get("event_id"),
            )
            if sent:
                logger.info("✓ Posted transcription callback to integration endpoint")
            else:
                logger.warning("Transcription callback not delivered (integration may be disabled)")
        except Exception as e:
            logger.warning(f"Transcription callback failed: {e}")

        # Generate whiteboard + corporate slide in parallel
        logger.info("Starting parallel generation of whiteboard and corporate slide...")
        whiteboard_image = None
        slide_image = None
        pptx_bytes = None

        with ThreadPoolExecutor(max_workers=2) as executor:
            whiteboard_future = executor.submit(generate_whiteboard_image, summary, transcript_text)
            corporate_future = executor.submit(generate_corporate_slide, summary, transcript_text)

            try:
                whiteboard_image = whiteboard_future.result(timeout=180)
                if whiteboard_image:
                    logger.info(f"✓ Whiteboard image ready ({len(whiteboard_image)} bytes)")
                else:
                    logger.info("Proceeding without whiteboard image")
            except Exception as e:
                logger.warning(f"Whiteboard generation failed: {e}")

            try:
                slide_image = corporate_future.result(timeout=180)
                if slide_image:
                    logger.info(f"✓ Corporate slide ready ({len(slide_image)} bytes)")
                else:
                    logger.info("Proceeding without corporate slide")
            except Exception as e:
                logger.warning(f"Corporate slide generation failed: {e}")

        # Send email with transcripts and summary to all recipients (single email if multiple)
        logger.info(f"Sending email with results to {len(recipient_emails)} recipient(s)...")

        # If single recipient, pass as string; if multiple, pass as list for single email
        if len(recipient_emails) == 1:
            recipients = recipient_emails[0]
        else:
            recipients = recipient_emails

        if send_email_with_transcript_and_summary(pdf_path, html_path, summary_path, summary_html_content, recipients, video_title or base_name, url, sender_message, whiteboard_image, slide_image, pptx_bytes):
            if isinstance(recipients, list):
                logger.info(f"✓ Process completed successfully - email with transcript and DEEP summary sent to {', '.join(recipients)}")
            else:
                logger.info(f"✓ Process completed successfully - email with transcript and DEEP summary sent to {recipients}")
        else:
            if isinstance(recipients, list):
                logger.error(f"✗ Failed to send email to {', '.join(recipients)}")
            else:
                logger.error(f"✗ Failed to send email to {recipients}")

    except Exception as e:
        logger.error(f"✗ Error processing video: {str(e)}")
        logger.error(traceback.format_exc())

    finally:
        # Clean up temporary files
        try:
            logger.info("Cleaning up temporary files...")
            shutil.rmtree(temp_base)
            logger.info("✓ Cleaned up temporary files")
        except Exception as e:
            logger.warning(f"Failed to clean up temporary files: {str(e)}")

# -------------------------------------------------------------------------
# 7. HTML and PDF formatting
# -------------------------------------------------------------------------
def create_html_transcript(transcript_text):
    """Create HTML version of the transcript"""

    # Process the transcript text into HTML
    lines = transcript_text.split('\n')
    html_lines = []

    for line in lines:
        if ':' in line:
            speaker, text = line.split(':', 1)
            # Basic escaping for HTML safety
            speaker_safe = speaker.replace('<', '&lt;').replace('>', '&gt;')
            text_safe = text.strip().replace('<', '&lt;').replace('>', '&gt;')
            html_lines.append(f'<div class="speaker">{speaker_safe}</div>')
            html_lines.append(f'<div class="text">{text_safe}</div>')

    content = '\n'.join(html_lines)

    # Use f-string to avoid issues with CSS braces
    html_output = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="UTF-8">
        <title>Transcript</title>
        <style>
            body {{
                font-family: Arial, sans-serif;
                line-height: 1.6;
                max-width: 800px;
                margin: 0 auto;
                padding: 20px;
            }}
            .speaker {{
                font-weight: bold;
                color: #2c3e50;
                margin-top: 15px;
            }}
            .text {{
                margin-left: 20px;
                margin-bottom: 10px;
            }}
        </style>
    </head>
    <body>
        {content}
    </body>
    </html>
    """

    return html_output

def create_pdf_transcript(transcript_text, output_path):
    """Create PDF version of the transcript"""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import inch

    # Create PDF document
    doc = SimpleDocTemplate(output_path, pagesize=letter)
    styles = getSampleStyleSheet()

    # Custom style for speaker
    speaker_style = ParagraphStyle(
        'Speaker',
        parent=styles['Normal'],
        fontSize=12,
        textColor=colors.darkblue,
        spaceAfter=6,
        spaceBefore=12
    )

    # Custom style for text
    text_style = ParagraphStyle(
        'Text',
        parent=styles['Normal'],
        fontSize=11,
        leftIndent=20,
        spaceAfter=12
    )

    # Build the story
    story = []
    lines = transcript_text.split('\n')

    for line in lines:
        if ':' in line:
            speaker, text = line.split(':', 1)
            story.append(Paragraph(speaker, speaker_style))
            story.append(Paragraph(text.strip(), text_style))

    # Build the PDF
    doc.build(story)

if __name__ == "__main__":
    if len(sys.argv) > 2:
        process_video_url(sys.argv[1], sys.argv[2])
    else:
        print("Usage: python transcribedeep.py <video_url> <sender_email>")
