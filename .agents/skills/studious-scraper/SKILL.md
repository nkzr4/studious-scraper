---
name: studious-scraper
description: >-
  Inspect authorized educational portals, configure TOML source profiles, and extract
  structured Markdown lessons, video transcripts, and attachment text using the
  studious-scraper CLI. Use when a user asks to inspect, configure, scrape, or
  check the status of a course or documentation portal.
---

# Studious Scraper — Agent Workflow

This skill guides AI coding agents through using `studious-scraper` safely and pragmatically to build a local Markdown knowledge base from any authorized content portal.

## Core Principles

1. **Authorized access only**: Only extract content from accounts and portals the user owns or has explicit permission to access.
2. **Respect boundaries & assessments**: Never attempt to bypass MFA, CAPTCHAs, DRM encryption, or automate graded quizzes/exams. Assessment items configured in `skip_types` are skipped automatically.
3. **Inspection before guessing**: Whenever targeting a new portal without an existing TOML profile, always run `studious-scraper inspect` first rather than guessing endpoints or CSS selectors.
4. **Visible browser alerts**: Running in headless mode is the default. Whenever `login`, `login-youtube`, or manual video intervention opens a visible Chromium window, immediately notify the user in chat that the browser is waiting for their interaction.

## Execution Steps

### 1. Inspect an unfamiliar portal (if no profile exists yet)
```bash
uv run studious-scraper inspect "<entry-url>" --headed
```
Review `debug/inspect_report.json` and `debug/api_samples/` (secrets and tokens are automatically redacted). Use the reported `recommended_adapter` (`rest-api`, `spa-hls`, or `generic-dom`) to generate a starter profile:
```bash
uv run studious-scraper init-profile <rest-lms|spa-hls|generic-dom> -o source.toml
```
Adjust endpoints, CSS selectors, or `[discovery.json_fields]` in `source.toml` based on the inspection report.

### 2. Authenticate & verify structure
If the portal requires authentication:
```bash
uv run studious-scraper login -p source.toml
```
List available courses (or modules/lessons for single-course sources):
```bash
uv run studious-scraper list -p source.toml
```

### 3. Extract content
For multi-course sources, pass `--target <id|number|name>`; for single-course sources, omit `--target`:
```bash
uv run studious-scraper scrape -p source.toml
```
Useful flags:
- `--module <N>`: scrape only the 1-based module index `N`.
- `--keep-videos`: retain downloaded `.mp4` files in `modules/*/videos/` (omitted by default).
- `--prefer-whisper`: force local Whisper transcription even when native subtitles exist.
- `--whisper-language <lang>`: override language (e.g., `en`, `pt`, `es`, `auto`).
- `--retry-skipped`: retry items previously marked `skipped_by_user`.
- `--force`: re-process items already marked `completed` in `manifest.json`.

### 4. Validate completeness
```bash
uv run studious-scraper status
```
Check `output/<course-slug>/manifest.json` and `output/<course-slug>/index.md`:
- Verify there are no items with `"status": "error"` or `"status": "needs_intervention"`.
- Report the output directory path, completed item counts, transcript sources (`hls_subtitles`, `youtube_transcript`, `player_download`, `local_*`), and extracted attachments clearly to the user.
