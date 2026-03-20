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

### IMAP Search Specificity
- Subject-based routing uses specific prefix matching
- Digest variants are searched before base variants to prevent false matches

## Reporting Security Issues

If you discover a security vulnerability, please report it by opening an issue.
