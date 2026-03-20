#!/usr/bin/env python3
"""
Transcription Digest Processor
Handles parallel processing of multiple video URLs and combines results into a single digest email.
Supports transcribe123-digest, transcribeteam-digest, and transcribedeep-digest workflows.
"""

import os
import sys
import tempfile
import shutil
import traceback
import re
import html
from concurrent.futures import ThreadPoolExecutor, as_completed
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.application import MIMEApplication
from typing import List, Tuple, Dict, Optional
import smtplib

# Import existing transcription modules
import transcribe123
import transcribedeep
import transcribe_video
import transcribe_chinese
import transcribeslide
from dotenv import load_dotenv
load_dotenv()
from logging_config import setup_service_logging
from anthropic import Anthropic
from transcription_callback import send_transcription_event, extract_summary_bullets, infer_source_type

logger = setup_service_logging('transcribe_digest')

# Initialize Anthropic client for AI-generated summaries
anthropic_client = Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])

# Constants
MAX_ATTACHMENT_SIZE = 24 * 1024 * 1024  # 24MB to be safe (Gmail limit is 25MB)
MAX_PARALLEL_VIDEOS = int(os.environ.get('DIGEST_MAX_WORKERS', '3'))
VALID_WORKFLOWS = {'transcribe123', 'transcribeteam', 'transcribedeep', 'transcribeslide', 'transcribe881', 'china888'}


def sanitize_filename(title: str, max_len: int = 50) -> str:
    """
    Safely sanitize a string for use in filenames.
    Removes dangerous characters, path traversal attempts, and ensures length limits.
    """
    # Remove/replace dangerous characters
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', title)
    # Remove path traversal attempts
    safe = safe.replace('..', '_')
    # Truncate and ensure not empty
    safe = safe[:max_len].strip()
    return safe if safe else 'untitled'


def display_title(title: str, max_len: int = 200) -> str:
    """Truncate and escape title for safe HTML display."""
    if len(title) <= max_len:
        return html.escape(title)
    return html.escape(title[:max_len-3]) + "..."


class VideoProcessingResult:
    """Stores the result of processing a single video."""
    def __init__(self, success: bool, index: int, url: str):
        self.success = success
        self.index = index
        self.url = url
        self.title = None
        self.one_liner = None
        self.summary_html = None
        self.pdf_path = None
        self.html_transcript_path = None
        self.html_summary_path = None
        self.error_message = None
        self.temp_dir = None


def extract_one_liner_from_summary(summary_html: str, video_title: str) -> str:
    """
    Generates an AI-powered one-liner summary from the full summary HTML.
    Uses Claude to create a crisp, informative one-liner for the table of contents.
    """
    try:
        # Remove HTML tags to get plain text
        text = re.sub(r'<[^>]+>', ' ', summary_html)
        text = re.sub(r'\s+', ' ', text).strip()

        # If summary is too short, just return it
        if len(text) < 100:
            return text[:150]

        # Use Claude to generate a one-liner
        prompt = f"""Create a single-sentence summary (max 150 characters) of this video analysis.

VIDEO TITLE: {video_title}

FULL SUMMARY:
{text[:2000]}

Requirements:
- One sentence only (max 150 chars)
- Capture the most important insight or theme
- Be specific and informative
- No fluff words like "this video discusses" - just the key point

Output only the one-liner, nothing else."""

        response = anthropic_client.messages.create(
            model="claude-sonnet-4-5-20250929",
            max_tokens=100,
            messages=[{"role": "user", "content": prompt}]
        )

        one_liner = response.content[0].text.strip()

        # Ensure it's not too long
        if len(one_liner) > 150:
            one_liner = one_liner[:147] + "..."

        logger.info(f"Generated one-liner: {one_liner}")
        return one_liner

    except Exception as e:
        logger.error(f"Error generating AI one-liner: {e}")
        logger.error(traceback.format_exc())
        # Fallback: extract first substantial sentence
        try:
            text = re.sub(r'<[^>]+>', ' ', summary_html)
            text = re.sub(r'\s+', ' ', text).strip()
            sentences = re.split(r'[.!?]+', text)
            for sentence in sentences:
                sentence = sentence.strip()
                if len(sentence) > 50 and not sentence.isupper():
                    if len(sentence) > 150:
                        sentence = sentence[:147] + "..."
                    return sentence
            if len(text) > 150:
                return text[:147] + "..."
            return text
        except:
            return "Summary available below"


def extract_insight_titles(summary_html: str, max_insights: int = 3) -> List[str]:
    """
    Extract the first N numbered insight titles from AI-generated summary HTML.

    Args:
        summary_html: The HTML content from the AI summary
        max_insights: Maximum number of insight titles to extract (default 3)

    Returns:
        List of insight title strings (without the leading numbers)
    """
    try:
        # Pattern matches the structure: <div ... font-weight:bold ...><span>1.</span>[Title Here]</div>
        # The insight number is in a separate span, so we capture everything after it
        pattern = r'<div[^>]*font-weight:(?:bold|600)[^>]*>.*?<span[^>]*>\d+\.</span>\s*([^<]+)'
        matches = re.findall(pattern, summary_html, re.IGNORECASE | re.DOTALL)

        # Clean up and return first N matches
        titles = [m.strip() for m in matches[:max_insights]]
        logger.debug(f"Extracted {len(titles)} insight titles from summary")
        return titles
    except Exception as e:
        logger.warning(f"Failed to extract insight titles: {e}")
        return []


def generate_digest_subject(results: List[VideoProcessingResult]) -> str:
    """
    Generates an AI-powered subject line for the digest email.
    Analyzes all video titles and summaries to create a crisp, informative subject.

    Returns a subject like: "Video Digest: AI Infrastructure, Geopolitics & Computing Economics"
    """
    try:
        # Collect titles and key insights from successful videos
        video_info = []
        for r in results:
            if r.success and r.title:
                # Get text summary if available
                summary_text = ""
                if r.summary_html:
                    summary_text = re.sub(r'<[^>]+>', ' ', r.summary_html)
                    summary_text = re.sub(r'\s+', ' ', summary_text).strip()[:500]

                video_info.append({
                    'title': r.title,
                    'summary': summary_text
                })

        if not video_info:
            return "Video Digest"

        # Build prompt for Claude
        videos_text = ""
        for i, info in enumerate(video_info, 1):
            videos_text += f"\n{i}. TITLE: {info['title']}\n"
            if info['summary']:
                videos_text += f"   KEY POINTS: {info['summary'][:300]}\n"

        prompt = f"""Create a crisp email subject line for a video digest containing these videos:
{videos_text}

Requirements:
- Format: "Video Digest: [your summary here]"
- The summary should be 3-6 keywords or short phrases capturing key themes
- Max 80 characters total (including "Video Digest: ")
- Be specific - use key terms from the titles and content
- Use proper nouns, company names, or technical terms when relevant
- When listing topics from different videos, separate with SEMICOLONS (;) not commas
- Use ampersands (&) only within a single video's theme
- Examples:
  * "Video Digest: AI Infrastructure & Geopolitics; Computing Economics"
  * "Video Digest: Andrew Ng on AI Compute; Satya Nadella on AGI"
  * "Video Digest: Cloud GPU Pricing; Open-Source Model Trends"

Output ONLY the subject line, nothing else."""

        response = anthropic_client.messages.create(
            model="claude-sonnet-4-5-20250929",
            max_tokens=100,
            messages=[{"role": "user", "content": prompt}]
        )

        subject = response.content[0].text.strip()

        # Ensure it starts with "Video Digest:"
        if not subject.startswith("Video Digest:"):
            subject = f"Video Digest: {subject}"

        # Truncate if too long (email subject should be < 78 chars ideally)
        if len(subject) > 78:
            subject = subject[:75] + "..."

        logger.info(f"Generated digest subject: {subject}")
        return subject

    except Exception as e:
        logger.error(f"Error generating digest subject: {e}")
        logger.error(traceback.format_exc())
        # Fallback to simple subject
        success_count = sum(1 for r in results if r.success)
        return f"Video Digest: {success_count} Video{'s' if success_count != 1 else ''}"


def process_single_video_for_digest(
    url: str,
    workflow_type: str,
    index: int,
    sender_message: Optional[str] = None,
    sender_email: Optional[str] = None,
) -> VideoProcessingResult:
    """
    Processes a single video for digest inclusion.
    Returns VideoProcessingResult with files and metadata.

    Args:
        url: Video URL to process
        workflow_type: One of 'transcribe123', 'transcribeteam', 'transcribedeep', 'transcribe881'
        index: Video index (1-based) for naming files
        sender_message: Optional message from sender (passed to transcription)
    """
    result = VideoProcessingResult(success=False, index=index, url=url)
    temp_base = None

    # Validate workflow type
    if workflow_type not in VALID_WORKFLOWS:
        result.error_message = f"Invalid workflow_type: {workflow_type}"
        logger.error(f"[Video {index}] {result.error_message}")
        return result

    try:
        logger.info(f"[Video {index}] Processing {url} with workflow {workflow_type}")
        if sender_message:
            logger.info(f"[Video {index}] Sender message: {sender_message[:100]}...")

        # Create temporary directory for this video
        temp_base = tempfile.mkdtemp(prefix=f'digest_video{index}_')
        result.temp_dir = temp_base

        temp_dirs = {
            'audio': os.path.join(temp_base, 'audio'),
            'transcripts': os.path.join(temp_base, 'transcripts'),
            'named': os.path.join(temp_base, 'named'),
            'summaries': os.path.join(temp_base, 'summaries')
        }
        for dir_path in temp_dirs.values():
            os.makedirs(dir_path, exist_ok=True)

        # Determine which workflow to use
        if workflow_type in ['transcribe123', 'transcribeteam']:
            module = transcribe123
        elif workflow_type == 'transcribedeep':
            module = transcribedeep
        elif workflow_type == 'transcribeslide':
            module = transcribeslide
        elif workflow_type == 'china888':
            module = transcribe_chinese
        else:  # transcribe881
            module = transcribe_video

        # Download audio and get metadata
        logger.info(f"[Video {index}] Downloading audio...")
        result_tuple = module.download_audio(url, temp_dirs['audio'])

        # download_audio returns tuple: (audio_file_path, title, upload_date)
        if not result_tuple or len(result_tuple) < 2:
            raise Exception("Failed to extract video metadata")

        audio_path, title, upload_date = result_tuple

        # Validate title - if it's absurdly long (>500 chars), it's likely not a real title
        # and might be transcript/caption content. Use a fallback.
        if not title or len(title) > 500:
            logger.warning(f"[Video {index}] ⚠️ Title unusually long or missing ({len(title) if title else 0} chars), using fallback")
            title = f"Video {index}"

        # Sanitize title for safe display and filename use
        title = title.strip()
        result.title = title
        logger.info(f"[Video {index}] ✓ Downloaded: {result.title}")

        # Transcribe with AssemblyAI
        logger.info(f"[Video {index}] Transcribing...")
        import assemblyai as aai
        aai.settings.api_key = os.environ["ASSEMBLYAI_API_KEY"]
        # Use Chinese language for china888 workflow
        if workflow_type == 'china888':
            config = aai.TranscriptionConfig(speaker_labels=True, language_code="zh")
            logger.info(f"[Video {index}] Using Chinese language transcription")
        else:
            config = aai.TranscriptionConfig(speaker_labels=True)
        transcript = aai.Transcriber().transcribe(audio_path, config)

        if transcript.status == aai.TranscriptStatus.error:
            raise Exception(f"AssemblyAI transcription failed: {transcript.error}")

        logger.info(f"[Video {index}] ✓ Transcription completed")

        # Save raw transcript
        transcript_path = os.path.join(temp_dirs['transcripts'], 'transcript.txt')
        with open(transcript_path, 'w', encoding='utf-8') as f:
            for utterance in transcript.utterances:
                f.write(f"Speaker {utterance.speaker}: {utterance.text}\n")

        # Process speaker names with OpenAI
        logger.info(f"[Video {index}] Identifying speakers...")
        safe_filename = sanitize_filename(result.title)
        # Note: process_names() returns the processed transcript TEXT, not a file path
        transcript_text = module.process_names(transcript_path, safe_filename)
        logger.info(f"[Video {index}] ✓ Speaker identification completed")

        # Generate summary if workflow requires it
        if workflow_type in ['transcribe123', 'transcribeteam', 'transcribedeep', 'transcribeslide']:
            logger.info(f"[Video {index}] Generating summary...")
            summary_html = module.generate_summary(transcript_text, result.title)

            if summary_html:
                result.summary_html = summary_html
                result.one_liner = extract_one_liner_from_summary(summary_html, result.title)

                # Save summary HTML file (with sanitized filename)
                safe_filename = sanitize_filename(result.title)
                summary_path = os.path.join(temp_dirs['summaries'], f"{safe_filename}_summary.html")
                with open(summary_path, 'w', encoding='utf-8') as f:
                    f.write(summary_html)
                result.html_summary_path = summary_path

                logger.info(f"[Video {index}] ✓ Summary generated")

                # Callback for weekly candidate ingestion (digest variants included).
                try:
                    cb_workflow = f"{workflow_type}-digest"
                    cb_ok = send_transcription_event(
                        workflow=cb_workflow,
                        source_url=url,
                        source_type=infer_source_type(url),
                        video_title=result.title or f"Video {index}",
                        summary_html=summary_html,
                        summary_bullets=extract_summary_bullets(summary_html),
                        sender_email=sender_email,
                    )
                    if cb_ok:
                        logger.info(f"[Video {index}] ✓ Posted digest callback")
                    else:
                        logger.warning(f"[Video {index}] Digest callback not delivered")
                except Exception as cb_err:
                    logger.warning(f"[Video {index}] Digest callback failed: {cb_err}")
            else:
                logger.warning(f"[Video {index}] Summary generation returned empty result")
                result.one_liner = "Summary generation failed"
        else:
            result.one_liner = "Transcript only (no summary)"

        # Generate PDF transcript
        logger.info(f"[Video {index}] Creating PDF...")
        try:
            from reportlab.lib.pagesizes import letter
            from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer
            from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
            from reportlab.lib.units import inch

            safe_filename = sanitize_filename(result.title)
            pdf_path = os.path.join(temp_dirs['transcripts'], f"{safe_filename}_transcript.pdf")
            doc = SimpleDocTemplate(pdf_path, pagesize=letter)
            styles = getSampleStyleSheet()
            story = []

            # Title (escape for safety)
            title_style = ParagraphStyle(
                'CustomTitle',
                parent=styles['Heading1'],
                fontSize=16,
                spaceAfter=30
            )
            story.append(Paragraph(html.escape(result.title), title_style))
            story.append(Spacer(1, 0.2 * inch))

            # Transcript content
            for line in transcript_text.split('\n'):
                if line.strip():
                    story.append(Paragraph(html.escape(line), styles['Normal']))
                    story.append(Spacer(1, 0.1 * inch))

            doc.build(story)
            result.pdf_path = pdf_path
            logger.info(f"[Video {index}] ✓ PDF created")
        except Exception as e:
            logger.warning(f"[Video {index}] PDF generation failed: {e}")
            result.pdf_path = None
            # Continue without PDF - HTML transcript is still available

        # Generate HTML transcript (with proper escaping)
        transcript_paragraphs = ''.join(f'<p>{html.escape(line)}</p>' for line in transcript_text.split('\n') if line.strip())
        html_transcript = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <title>{html.escape(result.title)}</title>
    <style>
        body {{ font-family: Arial, sans-serif; margin: 40px; line-height: 1.6; }}
        h1 {{ color: #333; }}
        p {{ margin: 10px 0; }}
    </style>
</head>
<body>
    <h1>{html.escape(result.title)}</h1>
    {transcript_paragraphs}
</body>
</html>"""

        safe_filename = sanitize_filename(result.title)
        html_transcript_path = os.path.join(temp_dirs['transcripts'], f"{safe_filename}_transcript.html")
        with open(html_transcript_path, 'w', encoding='utf-8') as f:
            f.write(html_transcript)
        result.html_transcript_path = html_transcript_path

        logger.info(f"[Video {index}] ✓ Processing completed successfully")
        result.success = True

    except Exception as e:
        result.success = False
        result.error_message = str(e)
        result.title = result.title or f"Video {index} (failed to extract title)"
        logger.error(f"[Video {index}] ✗ Error processing video: {e}")
        logger.error(traceback.format_exc())

    return result


def generate_digest_html(results: List[VideoProcessingResult], workflow_type: str, digest_subject: str, sender_message: Optional[str] = None) -> str:
    """
    Generates the digest HTML email combining all video summaries.

    Args:
        results: List of VideoProcessingResult objects
        workflow_type: The workflow type being used
        digest_subject: The email subject line to use as the header
        sender_message: Optional message from sender to include at top
    """
    success_count = sum(1 for r in results if r.success)
    failure_count = len(results) - success_count

    # Build header
    header_text = f"{len(results)} video{'s' if len(results) != 1 else ''} processed"
    if failure_count > 0:
        header_text += f" ({success_count} successful, {failure_count} failed)"

    # Build table of contents (with HTML escaping)
    toc_items = []
    for r in results:
        if r.success:
            safe_title = html.escape(r.title)
            safe_url = html.escape(r.url, quote=True)

            # Build video name as clickable link to video URL
            toc_item = f'<div style="margin-bottom:15px;">'
            toc_item += f'<a href="{safe_url}" style="color:#0066cc; text-decoration:none; font-size:15px; font-weight:bold;">'
            toc_item += f'{r.index}. {safe_title}</a>'

            # Extract and add insight sub-bullets if summary is available
            if r.summary_html:
                insight_titles = extract_insight_titles(r.summary_html, max_insights=3)
                if insight_titles:
                    toc_item += '<div style="margin:5px 0 0 20px;">'
                    for insight in insight_titles:
                        safe_insight = html.escape(insight)
                        toc_item += f'<div style="font-size:15px; color:#1a1a1a; margin:2px 0;">&bull; {safe_insight}</div>'
                    toc_item += '</div>'

            toc_item += '</div>'
            toc_items.append(toc_item)
        else:
            safe_title = html.escape(r.title)
            toc_items.append(f'<div style="margin-bottom:15px;"><span style="color:#cc0000; font-size:15px;">{r.index}. [ERROR] {safe_title}</span></div>')

    toc_html = ''.join(toc_items)  # No separator needed, each item has margin

    # Build full summaries section
    summaries_html = []
    for r in results:
        if r.success and r.summary_html:
            # Extract the summary content (remove outer HTML structure if present)
            summary_content = r.summary_html

            # Add anchor and title (with HTML escaping)
            safe_url = html.escape(r.url, quote=True)
            safe_title = display_title(r.title)
            summary_section = f'''
            <tr id="video{r.index}">
                <td style="padding:20px 20px 10px 20px; border-bottom:3px solid #e0e0e0;">
                    <h2 style="font-size:19px; color:#1a1a1a; margin:0;">
                        <a href="{safe_url}" style="color:#0066cc; text-decoration:underline;">{r.index}. {safe_title}</a>
                    </h2>
                </td>
            </tr>
            <tr>
                <td style="padding:10px 20px 20px 20px;">
                    {summary_content}
                </td>
            </tr>
            '''
            summaries_html.append(summary_section)
        elif r.success and not r.summary_html:
            # Transcript only (transcribe881) - with HTML escaping
            safe_url = html.escape(r.url, quote=True)
            safe_title = display_title(r.title)
            summary_section = f'''
            <tr id="video{r.index}">
                <td style="padding:20px 20px 10px 20px; border-bottom:3px solid #e0e0e0;">
                    <h2 style="font-size:19px; color:#1a1a1a; margin:0;">
                        <a href="{safe_url}" style="color:#0066cc; text-decoration:underline;">{r.index}. {safe_title}</a>
                    </h2>
                </td>
            </tr>
            <tr>
                <td style="padding:10px 20px 20px 20px;">
                    <div style="font-size:17px; color:#1a1a1a;">
                        Transcript available in attached PDF and HTML files.
                    </div>
                </td>
            </tr>
            '''
            summaries_html.append(summary_section)
        else:
            # Error case - with HTML escaping
            safe_url = html.escape(r.url)
            safe_title = display_title(r.title)
            safe_error = html.escape(r.error_message) if r.error_message else "Unknown error"
            error_section = f'''
            <tr id="video{r.index}">
                <td style="padding:20px 20px 10px 20px; border-bottom:3px solid #cc0000;">
                    <h2 style="font-size:19px; color:#cc0000; margin:0;">
                        {r.index}. [ERROR] {safe_title}
                    </h2>
                </td>
            </tr>
            <tr>
                <td style="padding:10px 20px 20px 20px; background-color:#fff0f0;">
                    <div style="font-size:15px; color:#cc0000; font-weight:bold; margin-bottom:10px;">
                        Processing Failed
                    </div>
                    <div style="font-size:14px; color:#666;">
                        <strong>URL:</strong> {safe_url}<br/>
                        <strong>Error:</strong> {safe_error}
                    </div>
                </td>
            </tr>
            '''
            summaries_html.append(error_section)

    # Optional sender message section (with HTML escaping)
    sender_message_html = ''
    if sender_message:
        safe_message = html.escape(sender_message)
        sender_message_html = f'''
        <tr>
            <td style="padding:15px 20px; background-color:#f0f8ff; border-left:3px solid #4a90e2; margin-bottom:20px;">
                <div style="font-size:15px; font-style:italic; color:#1a1a1a;">
                    {safe_message}
                </div>
            </td>
        </tr>
        '''

    # Combine everything
    # Escape digest_subject for HTML
    safe_digest_subject = html.escape(digest_subject)

    digest_html = f'''<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8">
    <title>{safe_digest_subject}</title>
</head>
<body style="background-color:#f5f5f5; margin:0; padding:20px;">
    <table width="650" cellpadding="0" cellspacing="0" border="0" style="margin:0 auto; background-color:#ffffff;">
        {sender_message_html}

        <!-- Digest Header -->
        <tr>
            <td style="padding:20px 20px 15px 20px; border-bottom:4px solid #4a90e2;">
                <h1 style="font-size:21px; color:#1a1a1a; margin:0;">
                    {safe_digest_subject}
                </h1>
                <div style="font-size:15px; color:#666; margin-top:5px;">
                    {header_text}
                </div>
            </td>
        </tr>

        <!-- Table of Contents -->
        <tr>
            <td style="padding:20px; background-color:#f9f9f9; border-left:3px solid #4a90e2;">
                <div style="font-size:15px; font-weight:bold; color:#1a1a1a; margin-bottom:10px;">
                    Contents
                </div>
                <div style="font-size:15px; color:#1a1a1a; line-height:1.8;">
                    {toc_html}
                </div>
            </td>
        </tr>

        <!-- Full Summaries -->
        {''.join(summaries_html)}

        <!-- Footer -->
        <tr>
            <td style="padding:20px; text-align:center; border-top:2px solid #e0e0e0;">
                <div style="font-size:12px; color:#999999;">
                    Transcription and Summary Service - Digest Mode
                </div>
            </td>
        </tr>
    </table>
</body>
</html>'''

    return digest_html


def send_digest_email(digest_html: str, results: List[VideoProcessingResult], recipients, workflow_type: str, digest_subject: str) -> bool:
    """
    Sends the digest email with all attachments.

    Args:
        digest_html: The HTML content for the email body
        results: List of VideoProcessingResult objects
        recipients: Email recipient(s) - string for single, list for multiple
        workflow_type: The workflow type being used
        digest_subject: The email subject line to use
    """
    try:
        logger.info(f"Preparing digest email for {len(results)} videos...")

        # Create message
        msg = MIMEMultipart('mixed')
        msg['From'] = os.environ["GMAIL_ADDRESS"]
        msg['Subject'] = digest_subject

        if isinstance(recipients, list):
            msg['To'] = ', '.join(recipients)
        else:
            msg['To'] = recipients

        # Create alternative part for plain text + HTML
        alt_part = MIMEMultipart('alternative')

        # Plain text version (use ASCII-safe characters)
        success_count = sum(1 for r in results if r.success)
        plain_text = f"Transcription Digest - {len(results)} videos processed ({success_count} successful)\n\n"
        plain_text += "Please view this email in HTML mode for the full digest.\n\n"
        plain_text += "Videos:\n"
        for r in results:
            status = "[OK]" if r.success else "[FAIL]"
            plain_text += f"{status} {r.index}. {r.title}\n"

        alt_part.attach(MIMEText(plain_text, 'plain'))
        alt_part.attach(MIMEText(digest_html, 'html'))
        msg.attach(alt_part)

        # Read all attachments first (prevents resource leak and allows size checking)
        attachments_data = []
        total_size = 0

        for r in results:
            if r.success:
                # Read PDF transcript
                if r.pdf_path and os.path.exists(r.pdf_path):
                    file_size = os.path.getsize(r.pdf_path)
                    if total_size + file_size > MAX_ATTACHMENT_SIZE:
                        logger.warning(f"Skipping video{r.index} PDF - would exceed {MAX_ATTACHMENT_SIZE / 1024 / 1024}MB limit")
                    else:
                        with open(r.pdf_path, 'rb') as f:
                            # Use sanitized video title for filename (max 50 chars)
                            safe_filename = sanitize_filename(r.title, 50)
                            attachments_data.append(('pdf', f.read(), f'{safe_filename}_transcript.pdf'))
                        total_size += file_size

        # Now attach all files
        for subtype, data, filename in attachments_data:
            attach = MIMEApplication(data, _subtype=subtype)
            attach.add_header('Content-Disposition', 'attachment', filename=filename)
            msg.attach(attach)

        logger.info(f"Attached {len(attachments_data)} files ({total_size / 1024 / 1024:.2f}MB) to digest email")

        # Send email
        with smtplib.SMTP_SSL('smtp.gmail.com', 465) as smtp:
            smtp.login(os.environ["GMAIL_ADDRESS"], os.environ["GMAIL_APP_PASSWORD"])
            smtp.send_message(msg)

        logger.info(f"✓ Digest email sent successfully to {recipients}")
        return True

    except Exception as e:
        logger.error(f"✗ Failed to send digest email: {e}")
        logger.error(traceback.format_exc())
        return False


def send_error_summary_email(urls: List[str], errors: List[str], recipients, workflow_type: str) -> bool:
    """
    Sends an error summary email when all videos fail to process.

    Args:
        urls: List of URLs that failed
        errors: List of error messages corresponding to each URL
        recipients: Email recipient(s)
        workflow_type: The workflow type being used
    """
    try:
        logger.info("Sending error summary email (all videos failed)")

        msg = MIMEMultipart('alternative')
        msg['From'] = os.environ["GMAIL_ADDRESS"]
        msg['Subject'] = f"Transcription Digest - All Videos Failed"

        if isinstance(recipients, list):
            msg['To'] = ', '.join(recipients)
        else:
            msg['To'] = recipients

        # Plain text version
        plain_text = f"Transcription Digest Error Summary\n\n"
        plain_text += f"All {len(urls)} video(s) failed to process.\n\n"
        for i, (url, error) in enumerate(zip(urls, errors), 1):
            plain_text += f"{i}. {url}\n   Error: {error}\n\n"

        # HTML version
        error_rows = []
        for i, (url, error) in enumerate(zip(urls, errors), 1):
            error_rows.append(f'''
            <tr>
                <td style="padding:15px; border-bottom:1px solid #e0e0e0;">
                    <div style="font-size:16px; color:#cc0000; font-weight:bold; margin-bottom:5px;">
                        {i}. Failed
                    </div>
                    <div style="font-size:14px; color:#666; margin-bottom:5px;">
                        <strong>URL:</strong> {url}
                    </div>
                    <div style="font-size:14px; color:#666;">
                        <strong>Error:</strong> {error}
                    </div>
                </td>
            </tr>
            ''')

        html_text = f'''<!DOCTYPE html>
<html>
<body style="background-color:#f5f5f5; margin:0; padding:20px;">
    <table width="650" cellpadding="0" cellspacing="0" border="0" style="margin:0 auto; background-color:#ffffff;">
        <tr>
            <td style="padding:20px; border-bottom:3px solid #cc0000;">
                <h1 style="font-size:21px; color:#cc0000; margin:0;">
                    Transcription Digest - All Videos Failed
                </h1>
                <div style="font-size:15px; color:#666; margin-top:5px;">
                    {len(urls)} video(s) could not be processed
                </div>
            </td>
        </tr>
        {''.join(error_rows)}
        <tr>
            <td style="padding:20px; text-align:center;">
                <div style="font-size:12px; color:#999999;">
                    Transcription and Summary Service
                </div>
            </td>
        </tr>
    </table>
</body>
</html>'''

        msg.attach(MIMEText(plain_text, 'plain'))
        msg.attach(MIMEText(html_text, 'html'))

        # Send email
        with smtplib.SMTP_SSL('smtp.gmail.com', 465) as smtp:
            smtp.login(os.environ["GMAIL_ADDRESS"], os.environ["GMAIL_APP_PASSWORD"])
            smtp.send_message(msg)

        logger.info(f"✓ Error summary email sent to {recipients}")
        return True

    except Exception as e:
        logger.error(f"✗ Failed to send error summary email: {e}")
        logger.error(traceback.format_exc())
        return False


def process_digest(urls: List[str], workflow_type: str, sender_email: str, sender_message: Optional[str] = None) -> bool:
    """
    Main entry point for digest processing.
    Processes multiple URLs in parallel and sends a combined digest email.

    Args:
        urls: List of video URLs to process
        workflow_type: One of 'transcribe123', 'transcribeteam', 'transcribedeep', 'transcribe881'
        sender_email: Email address of the requester
        sender_message: Optional message from sender

    Returns:
        bool: True if digest was sent successfully, False otherwise
    """
    # Input validation
    if not urls:
        logger.error("No URLs provided for digest processing")
        return False

    if len(urls) > 20:
        logger.error(f"Too many URLs ({len(urls)}) - maximum is 20 to prevent resource exhaustion")
        return False

    if workflow_type not in VALID_WORKFLOWS:
        logger.error(f"Invalid workflow_type: {workflow_type}")
        return False

    logger.info(f"=" * 80)
    logger.info(f"Starting digest processing: {len(urls)} URLs with workflow {workflow_type}")
    logger.info(f"=" * 80)

    # Determine recipients based on workflow type
    if workflow_type == 'transcribeteam' or workflow_type == 'transcribedeep':
        recipients = [e.strip() for e in os.environ.get("TEAM_EMAILS", "").split(",") if e.strip()]
        logger.info(f"Team workflow - sending to {len(recipients)} recipients")
    else:
        recipients = sender_email
        logger.info(f"Individual workflow - sending to {sender_email}")

    results = []

    # Process videos in parallel (use configured max workers, respecting URL count)
    with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL_VIDEOS, len(urls))) as executor:
        future_to_index = {
            executor.submit(
                process_single_video_for_digest,
                url,
                workflow_type,
                i + 1,
                sender_message,
                sender_email,
            ): i
            for i, url in enumerate(urls)
        }

        for future in as_completed(future_to_index):
            try:
                result = future.result()
                results.append(result)
            except Exception as e:
                index = future_to_index[future]
                logger.error(f"Unexpected error in video {index + 1}: {e}")
                # Create failed result
                failed_result = VideoProcessingResult(success=False, index=index + 1, url=urls[index])
                failed_result.error_message = str(e)
                failed_result.title = f"Video {index + 1}"
                results.append(failed_result)

    # Sort results by index
    results.sort(key=lambda r: r.index)

    try:
        # Check if all failed
        success_count = sum(1 for r in results if r.success)
        if success_count == 0:
            logger.warning("All videos failed to process - sending error summary")
            urls_list = [r.url for r in results]
            errors_list = [r.error_message for r in results]
            return send_error_summary_email(urls_list, errors_list, recipients, workflow_type)

        # Generate AI-powered digest subject
        logger.info(f"Generating AI-powered digest subject...")
        digest_subject = generate_digest_subject(results)

        # Generate and send digest
        logger.info(f"Generating digest HTML ({success_count}/{len(results)} successful)")
        digest_html = generate_digest_html(results, workflow_type, digest_subject, sender_message)

        success = send_digest_email(digest_html, results, recipients, workflow_type, digest_subject)

        logger.info(f"=" * 80)
        logger.info(f"Digest processing completed - Success: {success}")
        logger.info(f"=" * 80)

        return success

    finally:
        # Cleanup temporary directories (always runs, even on error)
        logger.info("Cleaning up temporary files...")
        for result in results:
            if result.temp_dir and os.path.exists(result.temp_dir):
                try:
                    shutil.rmtree(result.temp_dir)
                except Exception as e:
                    logger.warning(f"Failed to cleanup {result.temp_dir}: {e}")


if __name__ == '__main__':
    # Test mode
    if len(sys.argv) < 3:
        print("Usage: python transcribe_digest.py <workflow_type> <url1> [url2] [url3] ...")
        print("Example: python transcribe_digest.py transcribe123 https://youtube.com/watch?v=... https://youtube.com/watch?v=...")
        sys.exit(1)

    workflow = sys.argv[1]
    test_urls = sys.argv[2:]
    test_email = os.environ.get("TEST_EMAIL", "")

    print(f"Testing digest with {len(test_urls)} URLs...")
    process_digest(test_urls, workflow, test_email, sender_message="Test digest processing")
