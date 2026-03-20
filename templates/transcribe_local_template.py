#!/usr/bin/env python3
"""
Ad-hoc template for transcribing local MP4/audio files.
Copy this file, fill in the CONFIGURE section, run it, then delete the copy.

Usage:
    source venv/bin/activate
    cp templates/transcribe_local_template.py transcribe_local.py
    # Edit CONFIGURE section in transcribe_local.py
    python3 transcribe_local.py
    rm transcribe_local.py

Key learning: AssemblyAI speaker diarization works best when:
  - Audio is converted to WAV format (16kHz, mono, PCM)
  - speakers_expected parameter is set (overestimate if unsure)
  - Without these, diarization may return everything as a single utterance

Speaker count guidelines:
  - Fireside chat/interview: 2
  - Panel discussion: 3-5
  - Q&A session: 10-15 (presenter + analysts)
  - If unsure, slightly overestimate
"""
import os, shutil, tempfile, subprocess, traceback
from pydantic import BaseModel
from typing import List
from openai import OpenAI
import assemblyai as aai
from dotenv import load_dotenv
load_dotenv()
from logging_config import setup_service_logging
from transcribe123 import (generate_summary, create_html_transcript,
    create_pdf_transcript, send_email_with_transcript_and_summary)
from gemini_whiteboard import generate_whiteboard_image, generate_corporate_slide
from concurrent.futures import ThreadPoolExecutor

logger = setup_service_logging('transcribe_local')
aai.settings.api_key = os.environ["ASSEMBLYAI_API_KEY"]
oai_client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])

class SpeakerIdentity(BaseModel):
    speakerId: str
    name: str
class SpeakerList(BaseModel):
    speakers: List[SpeakerIdentity]

# === CONFIGURE THESE ===
AUDIO_FILE = '/path/to/recording.mp4'
RECIPIENT_EMAIL = os.environ.get("GMAIL_ADDRESS", "your-email@example.com")
VIDEO_TITLE = 'Speaker Name - Event Title'
EXPECTED_SPEAKERS = 2  # Adjust based on content
CONTEXT_HINT = """Describe who the speakers are and the context.
E.g., 'This is a fireside chat with [Name], [Title] at [Company].
The host is [Host Name] from [Organization].'"""
# === END CONFIG ===

def convert_audio(input_path, output_dir):
    output = os.path.join(output_dir, "audio.wav")
    subprocess.run(['ffmpeg', '-y', '-i', input_path, '-vn', '-acodec',
        'pcm_s16le', '-ar', '16000', '-ac', '1', output], check=True)
    return output

def identify_speakers(transcript_path, title, context):
    with open(transcript_path) as f:
        lines = []
        for line in f:
            if line.startswith('Speaker '):
                parts = line.split(':')
                if len(parts) >= 2:
                    label = parts[0].replace('Speaker ', '').strip()
                    idx = ord(label.upper()) - ord('A') if label.isalpha() else int(label)
                    lines.append(f"SPEAKER_{idx:02d}: {':'.join(parts[1:]).strip()}")
    transcript_text = '\n'.join(lines)

    completion = oai_client.beta.chat.completions.parse(
        model="gpt-4o-mini", temperature=0, response_format=SpeakerList,
        messages=[{"role": "user", "content": f"Identify speakers.\nTitle: {title}\nContext: {context}\n\n{transcript_text}"}])

    for s in completion.choices[0].message.parsed.speakers:
        transcript_text = transcript_text.replace(f"{s.speakerId}:", f"{s.name}:")
    return transcript_text

def main():
    temp_base = tempfile.mkdtemp(prefix='transcribe_local_')
    try:
        audio_dir = os.path.join(temp_base, 'audio')
        os.makedirs(audio_dir)
        wav_path = convert_audio(AUDIO_FILE, audio_dir)

        config = aai.TranscriptionConfig(speaker_labels=True,
            speakers_expected=EXPECTED_SPEAKERS, punctuate=True, format_text=True)
        transcript = aai.Transcriber().transcribe(wav_path, config)

        diarized_path = os.path.join(temp_base, 'diarized.txt')
        with open(diarized_path, 'w') as f:
            for u in transcript.utterances:
                f.write(f"Speaker {u.speaker}: {u.text}\n")

        named = identify_speakers(diarized_path, VIDEO_TITLE, CONTEXT_HINT)
        named_path = os.path.join(temp_base, 'named.txt')
        with open(named_path, 'w') as f:
            f.write(named)

        html_path = os.path.join(temp_base, 'transcript.html')
        pdf_path = os.path.join(temp_base, 'transcript.pdf')
        summary_path = os.path.join(temp_base, 'summary.html')

        with open(html_path, 'w') as f:
            f.write(create_html_transcript(named))
        create_pdf_transcript(named, pdf_path)

        summary = generate_summary(named, VIDEO_TITLE)
        with open(summary_path, 'w') as f:
            f.write(summary)

        whiteboard = None
        slide_image = None
        with ThreadPoolExecutor(max_workers=2) as executor:
            wb_future = executor.submit(generate_whiteboard_image, summary, named)
            cs_future = executor.submit(generate_corporate_slide, summary, named)
            try:
                whiteboard = wb_future.result(timeout=180)
            except Exception as e:
                logger.warning(f"Whiteboard generation failed: {e}")
            try:
                slide_image = cs_future.result(timeout=180)
            except Exception as e:
                logger.warning(f"Corporate slide generation failed: {e}")
        send_email_with_transcript_and_summary(pdf_path, html_path, summary_path,
            summary, RECIPIENT_EMAIL, VIDEO_TITLE, f"file://{AUDIO_FILE}", None, whiteboard, slide_image)
        logger.info(f"✓ Email sent to {RECIPIENT_EMAIL}")
    finally:
        shutil.rmtree(temp_base)

if __name__ == "__main__":
    main()
