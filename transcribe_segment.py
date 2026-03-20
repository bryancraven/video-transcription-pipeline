#!/usr/bin/env python3
"""
Custom one-off script to transcribe a specific segment of a YouTube video.
Uses yt-dlp's download_sections feature to extract only the specified time range.

Usage: python3 transcribe_segment.py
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
import re
from anthropic import Anthropic
from logging_config import setup_service_logging

# Import components from transcribedeep
from transcribedeep import (
    process_names,
    generate_summary,
    create_html_transcript,
    create_pdf_transcript,
    send_email_with_transcript_and_summary,
    setup_temp_dirs
)
from gemini_whiteboard import generate_whiteboard_image, generate_corporate_slide
from concurrent.futures import ThreadPoolExecutor

# Initialize API clients
oai_client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])
anthropic_client = Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
aai.settings.api_key = os.environ["ASSEMBLYAI_API_KEY"]

# Setup logging
logger = setup_service_logging('transcribe_segment')

# ============================================================================
# CONFIGURATION - Edit these for your specific segment
# ============================================================================
VIDEO_URL = ""  # Set your video URL
START_TIME = ""  # e.g., "1:06:47"
END_TIME = ""  # e.g., "1:26:52"
CUSTOM_TITLE = ""  # e.g., "Speaker Name - Event Title"
SENDER_EMAIL = os.environ.get("GMAIL_ADDRESS", "")
RECIPIENT_EMAILS = [e.strip() for e in os.environ.get("TEAM_EMAILS", os.environ.get("GMAIL_ADDRESS", "")).split(",") if e.strip()]
# ============================================================================


def download_segment(url, start_time, end_time, output_dir, custom_title=None):
    """
    Download a specific segment of a video by downloading full audio then extracting with ffmpeg.

    This two-step approach works better with live streams and DASH manifests than
    yt-dlp's download_ranges option.

    Args:
        url: YouTube URL
        start_time: Start time in HH:MM:SS or seconds
        end_time: End time in HH:MM:SS or seconds
        output_dir: Directory to save the audio
        custom_title: Optional custom title for the file

    Returns:
        Tuple of (audio_path, title, upload_date)
    """
    try:
        # Use custom title or generate a default one
        safe_title = custom_title if custom_title else f"segment_{start_time}_{end_time}"
        safe_title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', safe_title)
        safe_title = safe_title[:100].strip()

        logger.info(f"Will extract segment from {start_time} to {end_time}")
        logger.info(f"Output title: {safe_title}")

        # Convert times to seconds
        start_seconds = parse_time_to_seconds(start_time)
        end_seconds = parse_time_to_seconds(end_time)
        duration = end_seconds - start_seconds
        logger.info(f"Segment duration: {duration:.0f} seconds ({duration/60:.1f} minutes)")

        # Step 1: Download full audio
        full_mp3 = os.path.join(output_dir, 'full_video.mp3')
        segment_mp3 = os.path.join(output_dir, f'{safe_title}.mp3')

        ydl_opts = {
            'format': 'bestaudio/best',
            'postprocessors': [{
                'key': 'FFmpegExtractAudio',
                'preferredcodec': 'mp3',
                'preferredquality': '192',
            }],
            'outtmpl': os.path.join(output_dir, 'full_video.%(ext)s'),
            'quiet': False,
            'no_warnings': False,
        }

        with YoutubeDL(ydl_opts) as ydl:
            # Extract info to get metadata
            info = ydl.extract_info(url, download=False)
            original_title = info.get('title', 'Unknown Title')

            # Get upload date
            upload_date = None
            if 'upload_date' in info and info['upload_date']:
                date_str = info['upload_date']
                try:
                    upload_date = datetime.strptime(date_str, '%Y%m%d').strftime('%B %d, %Y')
                except ValueError:
                    upload_date = info.get('upload_date', '')

            logger.info(f"Original video title: {original_title}")
            logger.info(f"Upload date: {upload_date}")

            # Download the full audio
            logger.info("Downloading full audio (this may take a few minutes)...")
            ydl.download([url])

        if not os.path.exists(full_mp3):
            logger.error("Full MP3 file not found after download")
            return None, None, None

        full_size = os.path.getsize(full_mp3)
        logger.info(f"Full audio downloaded: {full_size / (1024*1024):.2f} MB")

        # Step 2: Extract segment with ffmpeg
        logger.info(f"Extracting segment with ffmpeg ({start_seconds}s to {end_seconds}s)...")
        cmd = [
            'ffmpeg', '-y', '-i', full_mp3,
            '-ss', str(start_seconds),
            '-t', str(duration),
            '-c', 'copy',  # Fast copy without re-encoding
            segment_mp3
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            logger.error(f"ffmpeg error: {result.stderr}")
            return None, None, None

        if os.path.exists(segment_mp3):
            segment_size = os.path.getsize(segment_mp3)
            logger.info(f"Segment extracted: {segment_mp3}")
            logger.info(f"Segment size: {segment_size / (1024*1024):.2f} MB")

            # Clean up full video to save space
            os.remove(full_mp3)
            logger.info("Cleaned up full audio file")

            return segment_mp3, custom_title or original_title, upload_date
        else:
            logger.error("Segment MP3 file not found after extraction")
            return None, None, None

    except Exception as e:
        logger.error(f"Error downloading segment: {str(e)}")
        logger.error(traceback.format_exc())
        return None, None, None


def parse_time_to_seconds(time_str):
    """Convert time string (HH:MM:SS or MM:SS or seconds) to seconds."""
    if isinstance(time_str, (int, float)):
        return float(time_str)

    parts = str(time_str).split(':')
    if len(parts) == 3:  # HH:MM:SS
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    elif len(parts) == 2:  # MM:SS
        return int(parts[0]) * 60 + float(parts[1])
    else:  # seconds
        return float(time_str)


def process_segment():
    """Main function to process the video segment."""
    logger.info("=" * 60)
    logger.info("STARTING SEGMENT TRANSCRIPTION")
    logger.info(f"Video: {VIDEO_URL}")
    logger.info(f"Segment: {START_TIME} to {END_TIME}")
    logger.info(f"Custom title: {CUSTOM_TITLE}")
    logger.info("=" * 60)

    try:
        # Set up temporary directories
        logger.info("Setting up temporary directories...")
        temp_dirs, temp_base = setup_temp_dirs()
        logger.info(f"Temporary directories created at: {temp_base}")

        # Download the segment
        logger.info("Downloading video segment...")
        audio_path, video_title, upload_date = download_segment(
            VIDEO_URL,
            START_TIME,
            END_TIME,
            temp_dirs['audio'],
            CUSTOM_TITLE
        )

        if not audio_path:
            raise Exception("Failed to download audio segment")

        logger.info(f"Downloaded audio to: {audio_path}")
        logger.info(f"Video title: {video_title}")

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

        # Perform transcription using AssemblyAI
        logger.info("Starting AssemblyAI transcription with speaker diarization...")
        config = aai.TranscriptionConfig(speaker_labels=True)
        transcript = aai.Transcriber().transcribe(audio_path, config)
        logger.info("AssemblyAI transcription completed")

        # Write diarized transcript
        logger.info("Writing diarized transcript...")
        with open(diarized_path, 'w', encoding='utf-8') as f:
            for utterance in transcript.utterances:
                f.write(f"Speaker {utterance.speaker}: {utterance.text}\n")
        logger.info("Diarized transcript created")

        # Process speaker names with OpenAI
        logger.info("Processing speaker identification with OpenAI...")
        named_transcript = process_names(diarized_path, base_name)
        logger.info("Speaker identification completed")

        # Create formatted outputs
        logger.info("Creating formatted outputs...")
        with open(named_path, 'w', encoding='utf-8') as f:
            f.write(named_transcript)

        html_content = create_html_transcript(named_transcript)
        with open(html_path, 'w', encoding='utf-8') as f:
            f.write(html_content)

        create_pdf_transcript(named_transcript, pdf_path)
        logger.info("Created all transcript formats")

        # Generate DEEP summary with Claude Opus 4.5
        logger.info("Generating DEEP summary with Claude Opus 4.5...")
        with open(named_path, 'r', encoding='utf-8') as f:
            transcript_text = f.read()

        summary = generate_summary(transcript_text, video_title or base_name)
        with open(summary_path, 'w', encoding='utf-8') as f:
            f.write(summary)
        logger.info("Generated DEEP summary")

        # Read summary HTML for embedding
        with open(summary_path, 'r', encoding='utf-8') as sf:
            summary_html_content = sf.read()

        # Generate whiteboard + corporate slide in parallel
        logger.info("Starting parallel generation of whiteboard and corporate slide...")
        whiteboard_image = None
        slide_image = None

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

        # Include the original video URL with timestamp for reference
        video_url_with_timestamp = f"{VIDEO_URL}?t={int(parse_time_to_seconds(START_TIME))}"

        # Send email
        logger.info(f"Sending email to {len(RECIPIENT_EMAILS)} recipient(s)...")
        sender_message = f"Segment from {START_TIME} to {END_TIME} of the original video"

        if len(RECIPIENT_EMAILS) == 1:
            recipients = RECIPIENT_EMAILS[0]
        else:
            recipients = RECIPIENT_EMAILS

        if send_email_with_transcript_and_summary(
            pdf_path,
            html_path,
            summary_path,
            summary_html_content,
            recipients,
            video_title or base_name,
            video_url_with_timestamp,
            sender_message,
            whiteboard_image,
            slide_image
        ):
            logger.info(f"Process completed successfully - email sent!")
        else:
            logger.error("Failed to send email")

    except Exception as e:
        logger.error(f"Error processing segment: {str(e)}")
        logger.error(traceback.format_exc())
        raise

    finally:
        # Clean up temporary files
        try:
            logger.info("Cleaning up temporary files...")
            shutil.rmtree(temp_base)
            logger.info("Cleaned up temporary files")
        except Exception as e:
            logger.warning(f"Failed to clean up temporary files: {str(e)}")


if __name__ == "__main__":
    process_segment()
