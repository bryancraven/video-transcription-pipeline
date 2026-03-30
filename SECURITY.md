# Security

## Sender Authorization Model

This pipeline processes emails and downloads/transcribes video content. To prevent unauthorized use:

### Sender Whitelist
- Configure `AUTHORIZED_SENDERS` in `.env` with comma-separated email addresses
- Configure `AUTHORIZED_DOMAIN` to auto-authorize all senders from a domain
- Both checks happen BEFORE any processing

### Volume Safety Bounds
- If >50 emails are found in a single check, the system aborts (likely a search error)
- All rejections are logged with sender information

### Secrets And Callback Tokens
- Store API keys and Gmail credentials outside version control
- Use a dedicated shared token for `TRANSCRIPTION_INTEGRATION_TOKEN`
- Rotate the callback token if it is ever exposed in logs, screenshots, or copied config files

### Media Retention
- Downloaded audio/video and generated slide assets may contain sensitive content
- Keep retention short and restrict filesystem access for `live_recordings/`, logs, and temporary output
- Do not commit downloaded media, transcripts, or generated presentations

### IMAP Search Specificity
- Subject-based routing uses specific prefix matching
- Digest variants are searched before base variants to prevent false matches

## Reporting Security Issues

- Do not post working exploits, real customer media, or live credentials in a public issue.
- If private GitHub reporting is unavailable, open a minimal issue requesting a secure contact path.
