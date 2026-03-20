#!/usr/bin/env python3
"""
Transcribeslide workflow: transcription + summary + AI-generated PowerPoint slide.

This module extends transcribe123 by adding PPTX generation using Anthropic's Skills API.
The slide is converted to PNG for embedding in the email, with the PPTX attached.
"""

import subprocess
import sys
import os
import shutil
import time
import traceback
import logging
import tempfile
import re
import json
from concurrent.futures import ThreadPoolExecutor
from yt_dlp import YoutubeDL
from pathlib import Path
from datetime import datetime
from pydantic import BaseModel
from typing import List, Optional, Tuple
import openai
from openai import OpenAI
import assemblyai as aai
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.mime.application import MIMEApplication
from email.mime.image import MIMEImage
from dotenv import load_dotenv
load_dotenv()
import requests
from anthropic import Anthropic, InternalServerError, RateLimitError
from anthropic._exceptions import OverloadedError
from logging_config import setup_service_logging
from transcription_callback import send_transcription_event, extract_summary_bullets, infer_source_type
from gemini_whiteboard import generate_whiteboard_image, generate_corporate_slide

# Initialize OpenAI client
oai_client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])

# Initialize Anthropic client
anthropic_client = Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])

# Pydantic models for speaker identification
class SpeakerIdentity(BaseModel):
    speakerId: str
    name: str

class SpeakerList(BaseModel):
    speakers: List[SpeakerIdentity]

# Use centralized logging configuration
logger = setup_service_logging('transcribeslide')

# Token limits for Skills API calls
SKILLS_API_TOKEN_LIMIT = 200000
SKILLS_API_SAFETY_MARGIN = 10000  # 10k buffer for response overhead
CHARS_PER_TOKEN_ESTIMATE = 4  # Conservative estimate for English text

# -------------------------------------------------------------------------
# Check for required system dependencies
# -------------------------------------------------------------------------
def check_system_dependencies():
    """Check if required system tools are available."""
    missing = []

    # Check for LibreOffice
    try:
        result = subprocess.run(['which', 'soffice'], capture_output=True, text=True)
        if result.returncode != 0:
            missing.append('libreoffice-impress')
    except Exception:
        missing.append('libreoffice-impress')

    # Check for pdftoppm
    try:
        result = subprocess.run(['which', 'pdftoppm'], capture_output=True, text=True)
        if result.returncode != 0:
            missing.append('poppler-utils')
    except Exception:
        missing.append('poppler-utils')

    if missing:
        logger.warning(f"Missing system dependencies: {', '.join(missing)}")
        logger.warning("PPTX to image conversion will be disabled")
        return False
    return True

SYSTEM_DEPS_AVAILABLE = check_system_dependencies()

# -------------------------------------------------------------------------
# 0. Install required Python packages if not present
# -------------------------------------------------------------------------
def install_requirements():
    PACKAGE_TO_MODULE = {'yt-dlp': 'yt_dlp'}
    packages = ['yt-dlp', 'openai', 'assemblyai', 'pydantic', 'reportlab', 'anthropic']
    for package in packages:
        try:
            __import__(PACKAGE_TO_MODULE.get(package, package))
            logger.info(f"✓ {package} already installed")
        except ImportError:
            logger.info(f"Installing {package}...")
            subprocess.check_call([sys.executable, "-m", "pip", "install", package])
            logger.info(f"✓ {package} installed successfully")

install_requirements()

# -------------------------------------------------------------------------
# 1. Set up temporary directories and API keys
# -------------------------------------------------------------------------
def setup_temp_dirs():
    """Create temporary directories for processing"""
    temp_base = tempfile.mkdtemp(prefix='transcribeslide_')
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
# 2. PPTX Generation using Anthropic Skills API
# -------------------------------------------------------------------------
# Retry configuration for transient API errors
PPTX_MAX_RETRIES = 3
PPTX_RETRY_DELAYS = [10, 30, 60]  # Backoff in seconds (covers 529/429 transient errors)

def _strip_html_for_prompt(html_text: str) -> str:
    """Remove HTML tags from text for cleaner API input."""
    clean = re.sub(r'<[^>]+>', ' ', html_text)
    clean = re.sub(r'\s+', ' ', clean)
    clean = clean.replace('&nbsp;', ' ')
    clean = clean.replace('&amp;', '&')
    clean = clean.replace('&lt;', '<')
    clean = clean.replace('&gt;', '>')
    clean = clean.replace('&quot;', '"')
    clean = clean.replace('&#39;', "'")
    clean = clean.replace('&apos;', "'")
    return clean.strip()


def _estimate_tokens(text: str) -> int:
    """Estimate token count using character-based heuristic (4 chars ~ 1 token)."""
    return len(text) // CHARS_PER_TOKEN_ESTIMATE


def _truncate_transcript_for_token_limit(
    transcript_text: str,
    base_prompt_tokens: int,
    max_tokens: int = SKILLS_API_TOKEN_LIMIT,
    safety_margin: int = SKILLS_API_SAFETY_MARGIN
) -> str:
    """
    Truncate transcript from the end to fit within token budget.

    Args:
        transcript_text: Full transcript text
        base_prompt_tokens: Estimated tokens for prompt WITHOUT transcript
        max_tokens: Maximum allowed tokens (default 200k)
        safety_margin: Buffer for response overhead (default 10k)

    Returns:
        Truncated transcript that fits within budget
    """
    available_tokens = max_tokens - base_prompt_tokens - safety_margin

    if available_tokens <= 0:
        logger.warning(f"Base prompt ({base_prompt_tokens} tokens) nearly exceeds limit, minimal transcript included")
        available_tokens = 5000  # Minimum transcript allocation

    # Convert available tokens to approximate character limit
    max_chars = available_tokens * CHARS_PER_TOKEN_ESTIMATE

    if len(transcript_text) <= max_chars:
        logger.info(f"Transcript fits within budget ({len(transcript_text)} chars, ~{_estimate_tokens(transcript_text)} tokens)")
        return transcript_text

    # Truncate from end, keeping beginning (more relevant context)
    truncated = transcript_text[:max_chars]

    # Try to break at sentence boundary for cleaner truncation
    last_period = truncated.rfind('. ')
    if last_period > max_chars * 0.8:  # Only if we don't lose too much
        truncated = truncated[:last_period + 1]

    logger.info(f"Transcript truncated: {len(transcript_text)} -> {len(truncated)} chars (~{_estimate_tokens(truncated)} tokens)")
    return truncated + "\n\n[... transcript truncated to fit token limit ...]"

def generate_slide_pptx(summary_html: str, transcript_text: str, video_title: str) -> Tuple[Optional[bytes], Optional[str]]:
    """
    Generate a 1-slide PPTX summary using Anthropic Skills API.
    Includes retry logic with exponential backoff for transient 500 errors.

    Args:
        summary_html: The HTML summary content
        transcript_text: The full transcript text for context
        video_title: The video title

    Returns:
        Tuple of (pptx_bytes, error_message)
        - pptx_bytes: The PPTX file bytes if successful, None otherwise
        - error_message: Error description if failed, None if successful
    """
    for attempt in range(PPTX_MAX_RETRIES):
        try:
            return _generate_slide_pptx_attempt(summary_html, transcript_text, video_title)
        except (InternalServerError, OverloadedError, RateLimitError) as e:
            if attempt < PPTX_MAX_RETRIES - 1:
                delay = PPTX_RETRY_DELAYS[attempt]
                logger.warning(f"Skills API transient error (attempt {attempt + 1}/{PPTX_MAX_RETRIES}), retrying in {delay}s: {str(e)}")
                time.sleep(delay)
            else:
                error_msg = f"Skills API failed after {PPTX_MAX_RETRIES} attempts: {str(e)}"
                logger.error(error_msg)
                return None, error_msg
        except Exception as e:
            # Non-retryable error
            error_msg = f"PPTX generation failed: {str(e)}"
            logger.error(error_msg)
            logger.error(traceback.format_exc())
            return None, error_msg

    # Should not reach here, but just in case
    return None, "PPTX generation failed after all retries"


def _generate_slide_pptx_attempt(summary_html: str, transcript_text: str, video_title: str) -> Tuple[Optional[bytes], Optional[str]]:
    """
    Single attempt to generate PPTX. Called by generate_slide_pptx with retry logic.
    Raises InternalServerError on 500 errors to trigger retry.
    """
    logger.info("Starting PPTX generation with Anthropic Skills API...")

    # Clean the summary for the prompt
    clean_summary = _strip_html_for_prompt(summary_html)

    # Build prompt template WITHOUT transcript to estimate base tokens
    prompt_template = f"""Create a single professional PowerPoint slide based on the AI-generated summary below.

VIDEO TITLE: {video_title}

SUMMARY (this is your primary content source):
{clean_summary}

CONTENT ALIGNMENT RULES (critical):
1. The slide MUST follow the themes and direction from the SUMMARY above - this is your north star.
2. Use the TL;DR sentence (if present) as your main takeaway or subtitle.
3. Condense the numbered insights from the summary into slide-appropriate bullet points or layout elements.
4. Shorten and distill - the slide should be a visual condensation of the summary, not a reinterpretation.
5. You MAY pull supporting details or context from the transcript to strengthen the summary's points, but the overall structure and themes must align with the summary.

SLIDE COHERENCE (think like a consultant):
Build a slide that tells one coherent story. A well-crafted slide has:
- A TITLE that captures the core message or theme
- A SUBTITLE or tagline that provides context or the "so what"
- CONTENT (bullets, stats, visuals) that supports the title's claim
- An implicit or explicit TAKEAWAY that a reader walks away with
These elements should flow together naturally - the title sets up the content, the content delivers evidence, and the takeaway reinforces the title. Avoid slides where the title says one thing but the bullets wander into unrelated points. When in doubt, ask: "Does every element on this slide serve the same core message?"

DESIGN GUIDELINES (adapt these flexibly for the best result):
1. Create exactly ONE slide. Slide size: 16:9 widescreen (13.333 x 7.5 inches).
2. **BLACK BACKGROUND** — Mandatory. Solid black (#000000) background fill.
3. Use WHITE (#FFFFFF) text. Optional: one accent color (e.g., #4A90D9 or #2DD4BF) for emphasis or dividers.
4. Title: bold, 24-28pt, max ~80 characters (truncate with "..." if needed). Place near the top.
5. **FILL THE SLIDE** — distribute content across the full slide canvas. Do NOT leave the bottom half empty. Use the available space.
6. **CHOOSE THE BEST LAYOUT for the content** — you are NOT limited to a simple bullet list. Adapt the layout to whatever best communicates the key takeaways. Examples:
   - Bullet list: for a series of parallel insights (use 18-22pt, 3-5 bullets)
   - Two-column layout: for comparisons, many short points, or before/after
   - Key-stat callout boxes: when there are standout numbers or metrics worth highlighting
   - Mixed: title + subtitle + bullets + a stat callout, or any combination
   - Something else entirely — use your judgment. The goal is a single slide that someone can glance at and immediately grasp the main points.
7. Content guidelines (treat as defaults — override if it makes the slide better):
   - Each text element should be a complete thought — prioritize numbers, names, and concrete claims
   - 18-22pt for body text, 14-16pt for secondary/caption text
   - Set word_wrap=True and auto_size=None on every text frame
   - Line spacing: 1.2-1.4x
8. Safe-zone margins: keep all content within 0.7" of left/right edges and 0.5" of top/bottom edges.
9. These are guidelines, not rigid rules. If breaking a guideline (e.g., using a different font size, different spacing, or a creative layout) produces a better slide, do it. The only hard rules are: one slide, black background, white text, and content within safe margins.

QUALITY CHECK — PROGRAMMATIC VERIFICATION (you MUST run this as Python code):
After generating the .pptx file, write and execute a Python verification script:
- Reopen the generated .pptx with python-pptx.
- Assert there is exactly 1 slide.
- Check that the slide background fill color is RGBColor(0, 0, 0).
- For every shape that has a text_frame, verify:
  (a) Left edge >= Inches(0.4) and right edge <= slide_width - Inches(0.4).
  (b) Top edge >= Inches(0.3) and bottom edge <= slide_height - Inches(0.3).
  (c) word_wrap is True.
  (d) Every run's font size is between Pt(12) and Pt(32).
  (e) No single paragraph text exceeds 100 characters.
- Check that no two text-frame bounding boxes overlap (AABB intersection test).
- Check that the bottom-most shape extends past the vertical midpoint of the slide (content should fill the slide, not cluster at the top).
- Print all failures. If ANY failure exists, fix and regenerate until all checks pass.
- Only return the .pptx file once every check passes.

VISUAL RENDERING CHECK (run this AFTER all programmatic checks pass):
1. Render the slide to an image using the skill's native tools:
   - Convert to PDF: soffice --headless --convert-to pdf output.pptx
   - Convert PDF to image: pdftoppm -jpeg -r 150 output.pdf slide
   - Alternatively: python scripts/thumbnail.py output.pptx
2. Display the rendered image and visually inspect it. Check for:
   - Text cut off by shape edges or slide boundaries
   - Text overlapping with other elements
   - Positioning issues near boundaries
   - Insufficient contrast between text and background
   - Large empty gaps with content cramped elsewhere
   - Overall: would a human presenter be satisfied with this slide?
3. If ANY visual issue is found:
   - Describe the specific problem (e.g., "Title overlaps first bullet point by ~20px")
   - Fix the layout (adjust positions, reduce font sizes, reflow content)
   - Re-run BOTH the programmatic checks AND this visual check on the fixed version
4. Only return the .pptx file once it passes both programmatic AND visual checks.

FULL TRANSCRIPT (reference only - not a content source):
{{TRANSCRIPT_PLACEHOLDER}}

Output the .pptx file."""

    # Estimate base prompt tokens (without transcript)
    base_tokens = _estimate_tokens(prompt_template.replace("{{TRANSCRIPT_PLACEHOLDER}}", ""))
    logger.info(f"Base prompt estimated at ~{base_tokens} tokens")

    # Dynamically truncate transcript to fit within token budget
    transcript_context = _truncate_transcript_for_token_limit(transcript_text, base_tokens)

    # Build final prompt with transcript
    prompt = prompt_template.replace("{{TRANSCRIPT_PLACEHOLDER}}", transcript_context)

    # Beta headers for Skills API
    BETAS = ["code-execution-2025-08-25", "skills-2025-10-02", "files-api-2025-04-14"]

    # Initial API call with Skills container
    messages = [{"role": "user", "content": prompt}]

    logger.info("Calling Anthropic Skills API for PPTX generation...")
    response = anthropic_client.beta.messages.create(
        model="claude-opus-4-6",  # Per docs: Skills API model
        max_tokens=4096,
        betas=BETAS,
        container={
            "skills": [{"type": "anthropic", "skill_id": "pptx", "version": "latest"}]
        },
        messages=messages,
        tools=[{"type": "code_execution_20250825", "name": "code_execution"}]
    )

    logger.info(f"Initial response stop_reason: {response.stop_reason}")

    # Handle pause_turn for multi-turn quality checking
    turn_count = 1
    max_turns = 10
    container_id = getattr(response, 'container', {})
    if hasattr(container_id, 'id'):
        container_id = container_id.id

    while response.stop_reason == "pause_turn" and turn_count < max_turns:
        turn_count += 1
        logger.info(f"PPTX generation turn {turn_count} (pause_turn)...")

        # Continue the conversation
        messages.append({"role": "assistant", "content": response.content})

        response = anthropic_client.beta.messages.create(
            model="claude-opus-4-6",
            max_tokens=4096,
            betas=BETAS,
            container={
                "id": container_id,
                "skills": [{"type": "anthropic", "skill_id": "pptx", "version": "latest"}]
            },
            messages=messages,
            tools=[{"type": "code_execution_20250825", "name": "code_execution"}]
        )

        logger.info(f"Turn {turn_count} stop_reason: {response.stop_reason}")

    # Extract file IDs from the response
    # Handle both object-based and dict-based response structures
    file_ids = []
    for block in response.content:
        block_type = getattr(block, 'type', None)

        # Direct file block
        if block_type == 'file':
            file_ids.append(block.file_id)
            logger.info(f"Found file ID (file block): {block.file_id}")

        # Text block - log for debugging
        elif block_type == 'text':
            if hasattr(block, 'text'):
                logger.debug(f"Text response: {block.text[:200]}...")

        # bash_code_execution_tool_result block
        elif block_type == 'bash_code_execution_tool_result':
            content = getattr(block, 'content', None)
            if content:
                # Handle dict-based structure (actual API response format)
                if isinstance(content, dict):
                    inner_content = content.get('content', [])
                    if isinstance(inner_content, list):
                        for item in inner_content:
                            if isinstance(item, dict) and 'file_id' in item:
                                file_ids.append(item['file_id'])
                                logger.info(f"Found file ID (dict): {item['file_id']}")
                            elif hasattr(item, 'file_id'):
                                file_ids.append(item.file_id)
                                logger.info(f"Found file ID (obj): {item.file_id}")
                # Handle object-based structure (legacy/fallback)
                elif hasattr(content, 'content'):
                    for file_item in content.content:
                        if isinstance(file_item, dict) and 'file_id' in file_item:
                            file_ids.append(file_item['file_id'])
                            logger.info(f"Found file ID (dict in obj): {file_item['file_id']}")
                        elif hasattr(file_item, 'file_id'):
                            file_ids.append(file_item.file_id)
                            logger.info(f"Found file ID (obj in obj): {file_item.file_id}")

    if not file_ids:
        logger.warning("No file IDs found in response")
        # Log full response structure so we can diagnose why no file was produced
        logger.warning(f"Response stop_reason: {response.stop_reason}")
        logger.warning(f"Response content block types: {[getattr(b, 'type', 'unknown') for b in response.content]}")
        for i, block in enumerate(response.content):
            block_type = getattr(block, 'type', 'unknown')
            if block_type == 'text' and hasattr(block, 'text'):
                logger.warning(f"  Block {i} (text): {block.text[:500]}")
            elif block_type == 'bash_code_execution_tool_result':
                content = getattr(block, 'content', None)
                logger.warning(f"  Block {i} (tool_result): content type={type(content).__name__}, repr={repr(content)[:500]}")
            else:
                logger.warning(f"  Block {i} ({block_type}): {repr(block)[:500]}")
        return None, "No PPTX file was generated by the Skills API"

    # Download the file using Files API
    file_id = file_ids[0]
    logger.info(f"Downloading PPTX file (ID: {file_id})...")

    file_response = anthropic_client.beta.files.download(
        file_id=file_id,
        betas=BETAS
    )

    pptx_bytes = file_response.read()
    logger.info(f"✓ PPTX downloaded successfully ({len(pptx_bytes)} bytes)")

    return pptx_bytes, None

def convert_pptx_to_image(pptx_bytes: bytes, temp_dir: str) -> Optional[bytes]:
    """
    Convert PPTX to PNG using LibreOffice headless and pdftoppm.

    Args:
        pptx_bytes: The PPTX file bytes
        temp_dir: Temporary directory for intermediate files

    Returns:
        PNG bytes if successful, None otherwise
    """
    if not SYSTEM_DEPS_AVAILABLE:
        logger.warning("System dependencies not available, skipping PPTX to image conversion")
        return None

    logger.info("Converting PPTX to PNG...")

    try:
        # Write PPTX to temp file
        pptx_path = os.path.join(temp_dir, 'slide.pptx')
        with open(pptx_path, 'wb') as f:
            f.write(pptx_bytes)
        logger.info(f"Wrote PPTX to: {pptx_path}")

        # Convert PPTX to PDF using LibreOffice headless
        logger.info("Converting PPTX to PDF with LibreOffice...")
        result = subprocess.run([
            'soffice',
            '--headless',
            '--convert-to', 'pdf',
            '--outdir', temp_dir,
            pptx_path
        ], capture_output=True, text=True, timeout=120)

        if result.returncode != 0:
            logger.error(f"LibreOffice conversion failed: {result.stderr}")
            return None

        pdf_path = os.path.join(temp_dir, 'slide.pdf')
        if not os.path.exists(pdf_path):
            logger.error("PDF file not created by LibreOffice")
            return None

        logger.info(f"PDF created: {pdf_path}")

        # Convert PDF to PNG using pdftoppm
        logger.info("Converting PDF to PNG with pdftoppm...")
        png_prefix = os.path.join(temp_dir, 'slide')
        result = subprocess.run([
            'pdftoppm',
            '-png',
            '-r', '150',  # 150 DPI for good quality
            '-singlefile',
            pdf_path,
            png_prefix
        ], capture_output=True, text=True, timeout=60)

        if result.returncode != 0:
            logger.error(f"pdftoppm conversion failed: {result.stderr}")
            return None

        png_path = f"{png_prefix}.png"
        if not os.path.exists(png_path):
            logger.error("PNG file not created by pdftoppm")
            return None

        # Read PNG bytes
        with open(png_path, 'rb') as f:
            png_bytes = f.read()

        logger.info(f"✓ PNG created successfully ({len(png_bytes)} bytes)")
        return png_bytes

    except subprocess.TimeoutExpired:
        logger.error("PPTX to image conversion timed out")
        return None
    except Exception as e:
        logger.error(f"PPTX to image conversion failed: {str(e)}")
        logger.error(traceback.format_exc())
        return None

# -------------------------------------------------------------------------
# 3. Email functionality with slide support
# -------------------------------------------------------------------------
def send_email_with_transcript_and_summary(
    pdf_path, html_path, summary_path, summary_html, recipient_email,
    video_title, video_url, sender_message=None, whiteboard_image=None,
    slide_image=None, pptx_bytes=None, corporate_slide_image=None
):
    """Send email with PDF, HTML transcript, summary, whiteboard, and slide attachments.

    Args:
        slide_image: Optional PNG bytes for PPTX slide screenshot to embed
        pptx_bytes: Optional PPTX bytes to attach
        corporate_slide_image: Optional PNG bytes for corporate briefing slide to embed
    """
    msg = MIMEMultipart('mixed')
    msg['From'] = os.environ["GMAIL_ADDRESS"]

    if isinstance(recipient_email, list):
        msg['To'] = ', '.join(recipient_email)
    else:
        msg['To'] = recipient_email

    msg['Subject'] = video_title

    alt_part = MIMEMultipart('alternative')

    plain_body = (
        f"Hello,\n\nYour video transcript and summary are ready for: {video_title}.\n"
        f"Source video: {video_url}\n\n"
        "Please see the executive summary below and the full transcript attached.\n\n"
        "Best regards,\nTranscription Service"
    )
    alt_part.attach(MIMEText(plain_body, 'plain'))

    if not summary_html.lower().strip().startswith('<html'):
        summary_html = f"<html><body>{summary_html}</body></html>"

    from html import escape

    # Make the title clickable
    title_pattern = r'(<h1[^>]*>)(.*?)(</h1>)'
    if re.search(title_pattern, summary_html, re.IGNORECASE | re.DOTALL):
        replacement = r'\1<a href="' + escape(video_url) + r'" style="color:#0066cc; text-decoration:underline;">\2</a>\3'
        summary_html = re.sub(title_pattern, replacement, summary_html, flags=re.IGNORECASE | re.DOTALL)

    # Insert sender message if provided
    if sender_message:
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
        header_pattern = r'(<!-- Header -->)'
        summary_html = re.sub(header_pattern, sender_message_html + r'\1', summary_html, count=1, flags=re.IGNORECASE)

    # Insert whiteboard image if provided
    whiteboard_cid = None
    if whiteboard_image:
        whiteboard_cid = "whiteboard_illustration"
        whiteboard_html = f'''
<!-- Whiteboard Illustration -->
<tr>
<td style="padding:15px 20px; text-align:center; background-color:#fafafa;">
<img src="cid:{whiteboard_cid}" alt="Whiteboard Summary Illustration"
     style="max-width:100%; height:auto; border:1px solid #e0e0e0; border-radius:4px;" />
<div style="font-size:11px; color:#888; margin-top:6px; font-style:italic;">
AI-generated whiteboard illustration
</div>
</td>
</tr>
'''
        header_close_pattern = r'(<!-- Header -->.*?</tr>)'
        summary_html = re.sub(header_close_pattern, r'\1' + whiteboard_html, summary_html, count=1, flags=re.IGNORECASE | re.DOTALL)

    # Insert corporate briefing slide if provided (after whiteboard, before PPTX screenshot)
    corp_slide_cid = None
    if corporate_slide_image:
        corp_slide_cid = "corporate_slide"
        corp_slide_html = f'''
<!-- Corporate Briefing Slide -->
<tr>
<td style="padding:15px 20px; text-align:center; background-color:#fafafa;">
<img src="cid:{corp_slide_cid}" alt="Corporate Briefing Slide"
     style="max-width:100%; height:auto; border:1px solid #e0e0e0; border-radius:4px;" />
<div style="font-size:11px; color:#888; margin-top:6px; font-style:italic;">
AI-generated corporate briefing slide
</div>
</td>
</tr>
'''
        # Insert after whiteboard if present, otherwise after header
        if whiteboard_image:
            whiteboard_pattern = r'(<!-- Whiteboard Illustration -->.*?</tr>)'
            summary_html = re.sub(whiteboard_pattern, r'\1' + corp_slide_html, summary_html, count=1, flags=re.IGNORECASE | re.DOTALL)
        else:
            header_close_pattern = r'(<!-- Header -->.*?</tr>)'
            summary_html = re.sub(header_close_pattern, r'\1' + corp_slide_html, summary_html, count=1, flags=re.IGNORECASE | re.DOTALL)

    # Insert PPTX slide screenshot if provided (after corporate slide / whiteboard)
    slide_cid = None
    if slide_image:
        slide_cid = "slide_screenshot"
        slide_html = f'''
<!-- Slide Screenshot -->
<tr>
<td style="padding:15px 20px; text-align:center; background-color:#f5f5f5;">
<img src="cid:{slide_cid}" alt="PowerPoint Slide Summary"
     style="max-width:100%; height:auto; border:1px solid #e0e0e0; border-radius:4px; box-shadow:0 2px 4px rgba(0,0,0,0.1);" />
<div style="font-size:11px; color:#888; margin-top:6px; font-style:italic;">
AI-generated PowerPoint slide (PPTX attached)
</div>
</td>
</tr>
'''
        # Insert after corporate slide, or whiteboard, or header
        if corporate_slide_image:
            corp_pattern = r'(<!-- Corporate Briefing Slide -->.*?</tr>)'
            summary_html = re.sub(corp_pattern, r'\1' + slide_html, summary_html, count=1, flags=re.IGNORECASE | re.DOTALL)
        elif whiteboard_image:
            whiteboard_pattern = r'(<!-- Whiteboard Illustration -->.*?</tr>)'
            summary_html = re.sub(whiteboard_pattern, r'\1' + slide_html, summary_html, count=1, flags=re.IGNORECASE | re.DOTALL)
        else:
            header_close_pattern = r'(<!-- Header -->.*?</tr>)'
            summary_html = re.sub(header_close_pattern, r'\1' + slide_html, summary_html, count=1, flags=re.IGNORECASE | re.DOTALL)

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

    # Attach HTML summary
    with open(summary_path, 'rb') as f:
        summary_attachment = MIMEApplication(f.read(), _subtype='html')
        summary_attachment.add_header('Content-Disposition', 'attachment',
                                      filename=os.path.basename(summary_path))
        msg.attach(summary_attachment)

    # Attach whiteboard image inline
    if whiteboard_image and whiteboard_cid:
        try:
            image_part = MIMEImage(whiteboard_image, _subtype='png')
            image_part.add_header('Content-ID', f'<{whiteboard_cid}>')
            image_part.add_header('Content-Disposition', 'inline', filename='whiteboard.png')
            msg.attach(image_part)
            logger.info("Whiteboard image attached to email")
        except Exception as e:
            logger.warning(f"Failed to attach whiteboard image: {e}")

    # Attach corporate briefing slide inline
    if corporate_slide_image and corp_slide_cid:
        try:
            corp_img_part = MIMEImage(corporate_slide_image, _subtype='png')
            corp_img_part.add_header('Content-ID', f'<{corp_slide_cid}>')
            corp_img_part.add_header('Content-Disposition', 'inline', filename='corporate_slide.png')
            msg.attach(corp_img_part)
            logger.info("Corporate briefing slide attached to email")
        except Exception as e:
            logger.warning(f"Failed to attach corporate briefing slide: {e}")

    # Attach PPTX slide image inline
    if slide_image and slide_cid:
        try:
            image_part = MIMEImage(slide_image, _subtype='png')
            image_part.add_header('Content-ID', f'<{slide_cid}>')
            image_part.add_header('Content-Disposition', 'inline', filename='slide_summary.png')
            msg.attach(image_part)
            logger.info("Slide image attached to email")
        except Exception as e:
            logger.warning(f"Failed to attach slide image: {e}")

    # Attach PPTX file
    if pptx_bytes:
        try:
            # Create a safe filename from the video title
            safe_title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', video_title)[:50]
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

        if isinstance(recipient_email, list):
            logger.info(f"✓ Transcript and summary sent successfully to {', '.join(recipient_email)}")
        else:
            logger.info(f"✓ Transcript and summary sent successfully to {recipient_email}")
        return True
    except Exception as e:
        logger.error(f"✗ Error sending email: {str(e)}")
        return False

# -------------------------------------------------------------------------
# 4. Video and audio processing (from transcribe123)
# -------------------------------------------------------------------------
def download_audio(url, output_dir):
    """Download audio from video URL (supports YouTube, X/Twitter, Apple Podcasts, and other platforms)"""

    # Handle Apple Podcasts specially
    if 'podcasts.apple.com' in url:
        url = re.sub(r'([?&]i=\d+)[^\s&?]*', r'\1', url)
        logger.info(f"Processing Apple Podcast URL: {url}")

        try:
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
                    logger.info("Attempting direct Apple Podcast download with yt-dlp")
                    info = ydl.extract_info(url, download=True)
                    filename = ydl.prepare_filename(info)
                    base, _ = os.path.splitext(filename)
                    mp3_file = f"{base}.mp3"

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

                info = ydl.extract_info(url, download=False)
                title = info.get('title', 'podcast').replace('/', '_').replace('\\', '_')
                mp3_file = os.path.join(output_dir, f"{title}.mp3")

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
                    r'(https://[^"\s<>]+\.(?:mp3|m4a))'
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

                with requests.get(audio_url, headers=headers, stream=True) as r:
                    r.raise_for_status()
                    with open(mp3_file, 'wb') as f:
                        for chunk in r.iter_content(chunk_size=8192):
                            if chunk:
                                f.write(chunk)

                if os.path.exists(mp3_file):
                    logger.info(f"Successfully downloaded Apple Podcast audio: {mp3_file}")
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
        ydl_info_opts = {
            'quiet': True,
            'no_warnings': True,
            'extract_flat': False,
        }

        with YoutubeDL(ydl_info_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            raw_title = info.get('title', 'Unknown Title')

            safe_title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', raw_title)
            safe_title = safe_title[:100].strip()
            if not safe_title:
                safe_title = 'audio_download'

            logger.info(f"Sanitized title: '{safe_title}' (original: '{raw_title[:100]}...')")

        ydl_opts = {
            'format': 'bestaudio/best',
            'postprocessors': [{
                'key': 'FFmpegExtractAudio',
                'preferredcodec': 'mp3',
                'preferredquality': '192',
            }],
            'outtmpl': os.path.join(output_dir, f'{safe_title}.%(ext)s'),
            'quiet': False,
            'no_warnings': False,
            'extract_flat': False,
            'ignore_no_formats_error': True,
        }

        with YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            base = os.path.join(output_dir, safe_title)
            mp3_file = f"{base}.mp3"

            upload_date = None
            if 'upload_date' in info and info['upload_date']:
                date_str = info['upload_date']
                try:
                    upload_date = datetime.strptime(date_str, '%Y%m%d').strftime('%B %d, %Y')
                except ValueError:
                    upload_date = info.get('upload_date', '')
            elif 'release_date' in info:
                upload_date = info.get('release_date', '')

            if os.path.exists(mp3_file):
                logger.info(f"Successfully downloaded audio: {mp3_file}")
                return mp3_file, raw_title, upload_date
            else:
                logger.error("MP3 file not found after download")
                return None, None, None
    except Exception as e:
        logger.error(f"Error downloading audio: {str(e)}")
        logger.error(traceback.format_exc())
        return None, None, None

# -------------------------------------------------------------------------
# 5. Transcription and speaker identification
# -------------------------------------------------------------------------
def process_names(transcript_path, base_filename):
    """Use OpenAI to identify speaker names from a diarized transcript."""
    client = oai_client

    with open(transcript_path, 'r', encoding='utf-8') as file:
        lines = []
        for line in file:
            if not line.strip():
                continue
            if line.startswith('Speaker '):
                parts = line.split(':')
                if len(parts) >= 2:
                    speaker_label = parts[0].replace('Speaker ', '').strip()

                    if speaker_label.isalpha():
                        speaker_index = ord(speaker_label.upper()) - ord('A')
                    else:
                        speaker_index = int(speaker_label)

                    speaker_id = f"SPEAKER_{speaker_index:02d}"
                    text = ':'.join(parts[1:]).strip()
                    lines.append(f"{speaker_id}: {text}")

        transcript_for_prompt = '\n'.join(lines)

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
            model="gpt-4o-mini",
            messages=messages,
            temperature=0,
            response_format=SpeakerList,
        )

        response = completion.choices[0].message.parsed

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
# 6. Summary generation with Claude Opus 4.6
# -------------------------------------------------------------------------
def _strip_code_fences(text: str) -> str:
    """Remove markdown-style triple backtick code fences and extract only HTML content."""
    fence_pattern = re.compile(r"```[\w]*\n([\s\S]*?)```", re.MULTILINE)
    matches = fence_pattern.findall(text)
    if matches:
        text = "\n".join([m.strip() for m in matches]).strip()
    else:
        text = text.strip()

    html_pattern = re.compile(
        r'(<!DOCTYPE[^>]*>.*?<html>.*?</html>|<html>.*?</html>)',
        re.IGNORECASE | re.DOTALL
    )
    html_match = html_pattern.search(text)
    if html_match:
        return html_match.group(1).strip()

    return text

def generate_summary(transcript_text, video_title):
    """Generate a professional summary using Claude Opus 4.6 with adaptive thinking and two-pass refinement."""
    # Import the generate_summary function from transcribe123 to avoid code duplication
    from transcribe123 import generate_summary as generate_summary_base
    return generate_summary_base(transcript_text, video_title)

# -------------------------------------------------------------------------
# 7. HTML and PDF formatting
# -------------------------------------------------------------------------
def create_html_transcript(transcript_text):
    """Create HTML version of the transcript"""
    lines = transcript_text.split('\n')
    html_lines = []

    for line in lines:
        if ':' in line:
            speaker, text = line.split(':', 1)
            speaker_safe = speaker.replace('<', '&lt;').replace('>', '&gt;')
            text_safe = text.strip().replace('<', '&lt;').replace('>', '&gt;')
            html_lines.append(f'<div class="speaker">{speaker_safe}</div>')
            html_lines.append(f'<div class="text">{text_safe}</div>')

    content = '\n'.join(html_lines)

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

    doc = SimpleDocTemplate(output_path, pagesize=letter)
    styles = getSampleStyleSheet()

    speaker_style = ParagraphStyle(
        'Speaker',
        parent=styles['Normal'],
        fontSize=12,
        textColor=colors.darkblue,
        spaceAfter=6,
        spaceBefore=12
    )

    text_style = ParagraphStyle(
        'Text',
        parent=styles['Normal'],
        fontSize=11,
        leftIndent=20,
        spaceAfter=12
    )

    story = []
    lines = transcript_text.split('\n')

    for line in lines:
        if ':' in line:
            speaker, text = line.split(':', 1)
            story.append(Paragraph(speaker, speaker_style))
            story.append(Paragraph(text.strip(), text_style))

    doc.build(story)

# -------------------------------------------------------------------------
# 8. Main processing function
# -------------------------------------------------------------------------
def process_video_url_team(url, sender_email, sender_message=None, audio_file=None, video_title=None, upload_date=None, integration_context=None):
    """Process a video URL and send results to team members"""
    team_emails = [e.strip() for e in os.environ.get("TEAM_EMAILS", "").split(",") if e.strip()]
    logger.info(f"Starting team processing for URL: {url}")
    logger.info(f"Original sender: {sender_email}")
    logger.info(f"Will send results to team: {', '.join(team_emails)}")
    if sender_message:
        logger.info(f"Sender message included: {sender_message[:100]}...")

    _process_video_with_recipients(
        url,
        team_emails,
        sender_email,
        sender_message,
        audio_file=audio_file,
        video_title=video_title,
        upload_date=upload_date,
        workflow_name="transcribeslide",
        integration_context=integration_context,
    )

def process_video_url(url, sender_email, sender_message=None, audio_file=None, video_title=None, upload_date=None, integration_context=None):
    """Main function to process a video URL and email results"""
    logger.info(f"Starting processing for URL: {url}")
    logger.info(f"Sender email: {sender_email}")

    _process_video_with_recipients(
        url,
        [sender_email],
        sender_email,
        sender_message,
        audio_file=audio_file,
        video_title=video_title,
        upload_date=upload_date,
        workflow_name="transcribeslide",
        integration_context=integration_context,
    )

def _process_video_with_recipients(url, recipient_emails, original_sender, sender_message=None, audio_file=None, video_title=None, upload_date=None, workflow_name="transcribeslide", integration_context=None):
    """Core processing function that handles multiple recipients with parallel PPTX generation"""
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
        logger.info(f"Output paths defined")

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

        # Generate summary with Claude Opus 4.6 (two-pass process)
        logger.info("Generating summary with Claude Opus 4.6 (two-pass refinement)...")
        with open(named_path, 'r', encoding='utf-8') as f:
            transcript_text = f.read()

        summary = generate_summary(transcript_text, video_title or base_name)
        with open(summary_path, 'w', encoding='utf-8') as f:
            f.write(summary)
        logger.info("✓ Generated enhanced summary with two-pass refinement")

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

        # Generate whiteboard, corporate slide, and PPTX slide in parallel
        logger.info("Starting parallel generation of whiteboard, corporate slide, and PPTX slide...")
        whiteboard_image = None
        corporate_slide_image = None
        slide_image = None
        pptx_bytes = None

        with ThreadPoolExecutor(max_workers=3) as executor:
            # Submit all three tasks
            whiteboard_future = executor.submit(generate_whiteboard_image, summary, transcript_text)
            corporate_future = executor.submit(generate_corporate_slide, summary, transcript_text)
            pptx_future = executor.submit(generate_slide_pptx, summary_html_content, transcript_text, video_title or base_name)

            # Collect whiteboard result
            try:
                whiteboard_image = whiteboard_future.result(timeout=180)
                if whiteboard_image:
                    logger.info(f"✓ Whiteboard image ready ({len(whiteboard_image)} bytes)")
                else:
                    logger.info("Proceeding without whiteboard image")
            except Exception as e:
                logger.warning(f"Whiteboard generation failed: {e}")

            # Collect corporate slide result
            try:
                corporate_slide_image = corporate_future.result(timeout=180)
                if corporate_slide_image:
                    logger.info(f"✓ Corporate slide ready ({len(corporate_slide_image)} bytes)")
                else:
                    logger.info("Proceeding without corporate slide")
            except Exception as e:
                logger.warning(f"Corporate slide generation failed: {e}")

            # Collect PPTX result
            try:
                pptx_bytes, pptx_error = pptx_future.result(timeout=420)
                if pptx_bytes:
                    logger.info(f"✓ PPTX generated ({len(pptx_bytes)} bytes)")
                    # Convert PPTX to image
                    slide_image = convert_pptx_to_image(pptx_bytes, temp_dirs['slides'])
                    if slide_image:
                        logger.info(f"✓ Slide image ready ({len(slide_image)} bytes)")
                    else:
                        logger.info("PPTX to image conversion failed, will attach PPTX without preview")
                else:
                    logger.warning(f"PPTX generation failed: {pptx_error}")
            except Exception as e:
                logger.warning(f"PPTX generation failed: {e}")

        # Send email with transcripts, summary, whiteboard, corporate slide, and PPTX slide
        logger.info(f"Sending email with results to {len(recipient_emails)} recipient(s)...")

        if len(recipient_emails) == 1:
            recipients = recipient_emails[0]
        else:
            recipients = recipient_emails

        if send_email_with_transcript_and_summary(
            pdf_path, html_path, summary_path, summary_html_content,
            recipients, video_title or base_name, url, sender_message,
            whiteboard_image, slide_image, pptx_bytes, corporate_slide_image
        ):
            if isinstance(recipients, list):
                logger.info(f"✓ Process completed successfully - email sent to {', '.join(recipients)}")
            else:
                logger.info(f"✓ Process completed successfully - email sent to {recipients}")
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

if __name__ == "__main__":
    if len(sys.argv) > 2:
        process_video_url(sys.argv[1], sys.argv[2])
    else:
        print("Usage: python transcribeslide.py <video_url> <sender_email>")
