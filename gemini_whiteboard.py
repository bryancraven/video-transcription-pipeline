"""
Gemini-powered whiteboard image generation for transcription summaries.

This module generates educational whiteboard illustrations from summary text
using Google's Gemini image generation API.
"""

import logging
import os
import re
import time
from typing import Optional

try:
    from google import genai
    from google.genai import types
    GENAI_AVAILABLE = True
except ImportError:
    GENAI_AVAILABLE = False

from dotenv import load_dotenv
load_dotenv()

logger = logging.getLogger(__name__)

# Configuration constants
GEMINI_MODEL = "gemini-3.1-flash-image-preview"
MAX_RETRIES = 3
RETRY_BASE_DELAY_SECONDS = 30
STAGGER_DELAY_SECONDS = 10  # Delay before second parallel Gemini call to avoid rate limits

# Preamble explaining the payload structure to the model
PAYLOAD_PREAMBLE = """I'm going to give you:
1. An AI-generated executive summary of a video transcript (as a reference)
2. The full transcript text (the primary source material)
3. Instructions for creating a whiteboard illustration

IMPORTANT - USE THESE AS GUIDES, NOT TEMPLATES:
- The summary provides a quick orientation to the key themes - but don't feel bound by its numbered structure
- The full transcript is your richest source - mine it for concepts, relationships, quotes, and details the summary may have condensed or missed
- You have FULL CREATIVE FREEDOM to organize, group, and visualize concepts in whatever way best communicates the material

Your job is to create the most effective visual explanation possible, not to replicate the summary's format.

--- BEGIN SUMMARY (for orientation) ---"""

TRANSCRIPT_SEPARATOR = """--- END SUMMARY ---

--- BEGIN FULL TRANSCRIPT (for context) ---"""

TRANSCRIPT_END = """--- END FULL TRANSCRIPT ---"""

WHITEBOARD_PROMPT = """
ILLUSTRATION INSTRUCTIONS:

Create a detailed whiteboard illustration that comprehensively explains the content above, as if drawn by an expert college professor during an engaging lecture.

CREATIVE FREEDOM - You are explicitly encouraged to:
- Organize concepts YOUR way - don't mirror the summary's numbered list structure
- Group related ideas that the summary may have separated across different points
- Surface important concepts, quotes, or relationships from the transcript that the summary condensed or omitted
- Use whatever visual framework (flowchart, mind map, matrix, timeline, etc.) best fits THIS particular content
- Let the material's natural structure guide your organization, not the summary's format

Visual Elements to Include:
- Color-coding: Use different colored markers (blue, red, green, orange, purple) to distinguish between concepts, categories, or levels of importance
- Diagrams & frameworks: Choose from flowcharts, mind maps, cycle diagrams, Venn diagrams, matrices, pyramids, timelines, or other visual frameworks - pick what works best for this content
- Arrows & connectors: Show relationships, cause-and-effect, progressions, or flows between concepts
- Boxes & sections: Organize related ideas into clearly bounded areas
- Emphasis techniques: Underline key terms, use clouds/circles for important concepts, add stars or checkmarks for critical points
- Visual metaphors: Include simple sketches or icons that represent abstract concepts

Content Requirements:
- Capture ALL core concepts, key dynamics, and important details - drawing from both summary AND transcript
- Break down complex ideas into digestible components
- Show hierarchies, relationships, and dependencies between concepts
- Include relevant examples, data points, quotes, or case specifics mentioned
- Add clarifying labels and brief annotations
- Feel free to include valuable details from the transcript that didn't make it into the summary

Layout & Style:
- Organize information in whatever way maximizes clarity and understanding
- Use headings/subheadings to structure different sections
- Balance text with visual elements (don't just write paragraphs)
- Make it feel authentic - slightly imperfect handwriting, natural spacing
- Ensure it's comprehensive enough that someone could understand the topic from the whiteboard alone"""

CORPORATE_SLIDE_PROMPT = """
ILLUSTRATION INSTRUCTIONS:

Create a single high-impact, data-dense analytical briefing slide that explains the content above.
This is an internal analytical briefing for a GPU market intelligence team — not a keynote or marketing deck.

MANDATORY VISUAL FOUNDATION — READ FIRST:
The slide MUST use a SOLID BLACK background (#000000). This is non-negotiable.
All text is white or light-colored on black. There is NO white background, NO light background,
NO gray background. The entire canvas is black. Think: a dark-themed analytical dashboard,
not a PowerPoint default template.

CREATIVE FREEDOM - You are explicitly encouraged to:
- Organize concepts YOUR way - don't mirror the summary's numbered list structure
- Group related ideas that the summary may have separated across different points
- Surface important concepts, quotes, or relationships from the transcript that the summary condensed or omitted
- Choose whatever visual framework best fits THIS content: comparison table, two-column analysis (text/analysis left + data table right), three-column quote grid, timeline, matrix, or any combination
- Let the material's natural structure guide your layout — there is no fixed template

COLOR PALETTE (strict — use ONLY these colors, no substitutes):
- Background: Solid black (#000000)
- Primary text: White (#FFFFFF)
- Teal accent (#00C2DE): Sub-headers, emphasis labels, highlighted phrases within body text, key data points, critical numbers. This is the primary accent color
- Gold (#C1A968): Use this COLOR (not the word "gold") for table column headers and category labels. The text should simply be rendered in this color — do NOT prefix labels with the word "Gold:" or "GOLD:"
- Orange (#F26522): Sparingly, only for high-priority warnings or critical alerts. NOT for callout boxes
- Red (#ED1C24): Sparingly, only for negative indicators or risk callouts
- Dark Gray 1 (#262626): Table header row fills, table row shading
- Dark Gray 2 (#404040): Table borders, divider lines
- Medium Gray (#595959): Secondary borders, subtle separators
- Light Gray (#A6A6A6): Source/footer text, slide number
- Muted text (#D9D9D9): Secondary or supporting descriptions

SLIDE STRUCTURE (top to bottom):

1. TITLE (top of slide):
   - Left-aligned, bold, 24-28pt equivalent
   - Can be fully white (#FFFFFF) OR use a mixed-color pattern:
     Topic portion in white + finding/insight portion in teal (#00C2DE)
     Example: "ASIC Update:" (white) + "Humufish TPU pulled forward at TSMC" (teal)
   - NEVER centered

2. KEY TAKEAWAY BULLETS (immediately below title):
   - 1-3 bold white bullets summarizing the "so what" — the reader sees the conclusion FIRST
   - These are headlines, not paragraphs. Keep each to 1 line when possible
   - Bold white text is the default. Teal or gold can be used for emphasis within a bullet sparingly
   - This section puts the most important insights front and center before any supporting data

3. BODY CONTENT (below takeaway bullets):
   - Two-column layout is the default: text/analysis left (55%), table/data right (45%)
   - Three-column layout for multi-source comparisons, survey data, or vendor benchmarking
   - Tables are the primary data visualization — not charts
   - Bullet points are expected for analysis sections. Keep bullets to 1-2 lines each

4. SOURCE/FOOTER (very bottom):
   - Small gray text (#A6A6A6) with source attribution, left-aligned
   - Slide number in small gray text at the far left

TYPOGRAPHY:
- Arial only — one font throughout, no pairing
- All text left-aligned — NEVER center anything
- Normal character spacing (no expanded/condensed tracking)
- No italics except for direct quotes or publication names
- Title: 24-28pt bold
- Key takeaway bullets: 14-16pt bold
- Teal sub-headers: 18-20pt bold
- Body text: 14-16pt regular
- Table cells: 12-14pt
- Source/footer: 10-11pt

CONTENT DENSITY:
- This is a data-dense analytical briefing. Fill the slide with data — white space is wasted space
- Pack in the highest-signal insights, data points, and evidence
- Tables should have tight column widths — no excessive padding
- Use the full width and height of the slide
- Still ensure text is legible — don't go below ~10pt font equivalent

SUB-HEADERS MUST BE CLAIMS, NOT TOPICS:
When a teal sub-header introduces a group of bullets, it must state the key assertion or finding.
A reader who only scans the sub-headers should get the analytical story.
  ✅ GOOD: "Memory supply remains constrained through 2028"
  ✅ GOOD: "Enterprise adoption outpacing IT budget cycles"
  ❌ BAD: "Memory Supply"
  ❌ BAD: "Enterprise Adoption"

VISUAL ELEMENTS (use as appropriate for the content):
- Data tables with minimal thin borders (#404040, 0.5pt), dark header row (#262626 fill) with header text rendered in the gold color (#C1A968), white cell values. Do NOT write the word "gold" or any color name as part of the header label itself — just render the header text in that color
- Teal (#00C2DE) sub-headers to separate content areas — phrased as claims
- Teal highlighting on key phrases within body text, quotes, or standout data points
- Source/footer in small gray (#A6A6A6) text at the very bottom

CONTENT:
- Capture the most important concepts, dynamics, and insights from both summary and transcript
- Use crisp, scannable language — no paragraphs, no walls of text
- Show relationships and hierarchies between ideas
- Include standout data points, quotes, or specifics as evidence
- When quoting speakers: "Name (Company):" in bold white, quote in white, key phrases in teal (#00C2DE)
- Include valuable details from the transcript that didn't make it into the summary

DO NOT INCLUDE:
- Any white, light, or gray background — BLACK ONLY
- Centered text of any kind
- Decorative elements, gradients, drop shadows, accent lines
- Rounded rectangles
- Emoji or icons in body text
- Logos or branding
- Any font other than Arial
- The word "gold" or any color name as a visible label — colors are for rendering, not for labeling
- Orange callout boxes at the bottom — takeaways go at the TOP as bullets
- Any colors outside this palette — no ad-hoc blues (#00B0F0), greens (#20C4A0), or off-palette shades
- Large empty whitespace — fill the slide with data
- Slide transition effects or animations

The final result should look like a clean, dark-themed, data-dense analytical briefing slide — insightful, precise in its use of color, and immediately scannable by a busy executive."""


def generate_whiteboard_image(summary_text: str, transcript_text: str = None) -> Optional[bytes]:
    """
    Generate a whiteboard illustration from summary and transcript using Gemini.

    Args:
        summary_text: The AI-generated summary text (can be HTML or plain text)
        transcript_text: The full transcript text for additional context (optional)

    Returns:
        Image bytes if successful, None if generation fails after retries
    """
    if not GENAI_AVAILABLE:
        logger.warning("google-genai package not installed, skipping whiteboard generation")
        return None

    if not os.environ.get("GEMINI_API_KEY", ""):
        logger.warning("GEMINI_API_KEY not configured, skipping whiteboard generation")
        return None

    # Strip HTML tags for cleaner input to image generation
    clean_summary = _strip_html_tags(summary_text)

    # Construct the full prompt: preamble -> summary -> transcript -> instructions
    if transcript_text:
        full_prompt = (
            f"{PAYLOAD_PREAMBLE}\n\n{clean_summary}\n\n"
            f"{TRANSCRIPT_SEPARATOR}\n\n{transcript_text}\n\n"
            f"{TRANSCRIPT_END}\n{WHITEBOARD_PROMPT}"
        )
    else:
        # Fallback if no transcript provided
        full_prompt = f"{PAYLOAD_PREAMBLE}\n\n{clean_summary}\n\n--- END SUMMARY ---\n{WHITEBOARD_PROMPT}"

    # Attempt generation with retry logic
    for attempt in range(MAX_RETRIES + 1):
        try:
            image_bytes = _call_gemini_api(full_prompt)
            if image_bytes:
                logger.info(f"Whiteboard image generated successfully ({len(image_bytes)} bytes)")
                return image_bytes
            else:
                logger.warning(f"Whiteboard generation attempt {attempt + 1} returned no image")
        except Exception as e:
            logger.warning(f"Whiteboard generation attempt {attempt + 1} failed: {e}")

        if attempt < MAX_RETRIES:
            delay = RETRY_BASE_DELAY_SECONDS * (2 ** attempt)
            logger.info(f"Retrying whiteboard generation in {delay} seconds...")
            time.sleep(delay)

    logger.error("Whiteboard generation failed after all retries")
    return None


def _call_gemini_api(prompt: str) -> Optional[bytes]:
    """
    Make the actual API call to Gemini for image generation.

    Args:
        prompt: The complete prompt including summary and instructions

    Returns:
        Image bytes if successful, None otherwise
    """
    client = genai.Client(api_key=os.environ.get("GEMINI_API_KEY", ""))

    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_modalities=['TEXT', 'IMAGE'],
        ),
    )

    # Extract image from response candidates
    if not response.candidates:
        logger.warning("Gemini response has no candidates")
        return None

    for candidate in response.candidates:
        if not hasattr(candidate, 'content') or not candidate.content:
            continue
        if not hasattr(candidate.content, 'parts') or not candidate.content.parts:
            continue

        for part in candidate.content.parts:
            # Check for inline_data (image)
            if hasattr(part, 'inline_data') and part.inline_data:
                inline = part.inline_data
                if inline.data and inline.mime_type and inline.mime_type.startswith('image/'):
                    return inline.data
            # Log any text response
            elif hasattr(part, 'text') and part.text:
                logger.debug(f"Gemini text response: {part.text[:200]}...")

    logger.warning("Gemini response did not contain an image")
    return None


def generate_corporate_slide(summary_text: str, transcript_text: str = None) -> Optional[bytes]:
    """
    Generate a corporate briefing slide from summary and transcript using Gemini.

    Args:
        summary_text: The AI-generated summary text (can be HTML or plain text)
        transcript_text: The full transcript text for additional context (optional)

    Returns:
        Image bytes if successful, None if generation fails after retries
    """
    if not GENAI_AVAILABLE:
        logger.warning("google-genai package not installed, skipping corporate slide generation")
        return None

    if not os.environ.get("GEMINI_API_KEY", ""):
        logger.warning("GEMINI_API_KEY not configured, skipping corporate slide generation")
        return None

    # Stagger to avoid hitting Gemini rate limits when running parallel with whiteboard
    logger.info(f"Staggering corporate slide generation by {STAGGER_DELAY_SECONDS}s to avoid rate limits...")
    time.sleep(STAGGER_DELAY_SECONDS)

    # Strip HTML tags for cleaner input to image generation
    clean_summary = _strip_html_tags(summary_text)

    # Construct the full prompt: preamble -> summary -> transcript -> instructions
    if transcript_text:
        full_prompt = (
            f"{PAYLOAD_PREAMBLE}\n\n{clean_summary}\n\n"
            f"{TRANSCRIPT_SEPARATOR}\n\n{transcript_text}\n\n"
            f"{TRANSCRIPT_END}\n{CORPORATE_SLIDE_PROMPT}"
        )
    else:
        # Fallback if no transcript provided
        full_prompt = f"{PAYLOAD_PREAMBLE}\n\n{clean_summary}\n\n--- END SUMMARY ---\n{CORPORATE_SLIDE_PROMPT}"

    # Attempt generation with retry logic
    for attempt in range(MAX_RETRIES + 1):
        try:
            image_bytes = _call_gemini_api(full_prompt)
            if image_bytes:
                logger.info(f"Corporate slide generated successfully ({len(image_bytes)} bytes)")
                return image_bytes
            else:
                logger.warning(f"Corporate slide generation attempt {attempt + 1} returned no image")
        except Exception as e:
            logger.warning(f"Corporate slide generation attempt {attempt + 1} failed: {e}")

        if attempt < MAX_RETRIES:
            delay = RETRY_BASE_DELAY_SECONDS * (2 ** attempt)
            logger.info(f"Retrying corporate slide generation in {delay} seconds...")
            time.sleep(delay)

    logger.error("Corporate slide generation failed after all retries")
    return None


def _strip_html_tags(html_text: str) -> str:
    """
    Remove HTML tags from text for cleaner API input.

    Args:
        html_text: Text that may contain HTML tags

    Returns:
        Plain text with HTML tags removed
    """
    # Remove HTML tags
    clean = re.sub(r'<[^>]+>', ' ', html_text)
    # Normalize whitespace
    clean = re.sub(r'\s+', ' ', clean)
    # Decode common HTML entities
    clean = clean.replace('&nbsp;', ' ')
    clean = clean.replace('&amp;', '&')
    clean = clean.replace('&lt;', '<')
    clean = clean.replace('&gt;', '>')
    clean = clean.replace('&quot;', '"')
    clean = clean.replace('&#39;', "'")
    clean = clean.replace('&apos;', "'")
    return clean.strip()
