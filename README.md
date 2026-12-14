# Studious Scraper

[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Playwright](https://img.shields.io/badge/browser-Playwright-2EAD33)](https://playwright.dev/python/)
[![Whisper](https://img.shields.io/badge/transcription-Whisper%20GPU%2FCPU-orange)](https://github.com/ggerganov/whisper.cpp)

> **🇧🇷 [Leia em Português (PT-BR)](README.pt-BR.md)**

**Studious Scraper** is a protocol-driven CLI and extensible adapter framework that converts authorized online courses, learning portals, and documentation hubs into a clean, structured, resumable **local Markdown knowledge base** — complete with lesson notes, video transcripts (native subtitles, embed panels, or local Whisper GPU/CPU transcription), and extracted text from PDF/PPTX/DOCX attachments.

---

## Architecture

Instead of hardcoding brittle scripts per website, Studious Scraper separates **protocol adapters** from **shared extraction, media, and persistence pipelines**, configured via declarative TOML profiles (or custom Python `SourceAdapter` subclasses):

```mermaid
flowchart LR
    P["TOML Profile / CLI"] --> A["Auth & Persistent Chromium"]
    A --> D["SourceAdapter<br/>(rest-api | spa-hls | generic-dom)"]
    D --> C["Lesson HTML -> Markdown"]
    D --> M["Media Pipeline<br/>(HLS WebVTT / Embed / ffmpeg / Whisper)"]
    D --> F["Attachment Pipeline<br/>(HTTP / UI Click -> PDF, PPTX, DOCX)"]
    C --> O["Atomic manifest.json + index.md + modules/"]
    M --> O
    F --> O
```

---

## Supported Technical Specs & Use Cases

| Source Archetype / Technical Spec | Readiness | Adapter | Key Mechanisms Used |
| --- | --- | --- | --- |
| **Cookie / SSO Paginated REST LMS** (multi-course portals with RFC 5988 `Link: rel="next"` pagination & optional XSSI JSON prefixes) | **Immediate** (TOML profile) | `rest-api` | API probe auth, paginated JSON discovery with DOM fallback, inline file extraction, embedded player & YouTube transcripts |
| **Bearer-Authenticated SPA + HLS Streams** (modern single-page member portals with dynamic JWT/Bearer headers & `.m3u8` playback) | **Immediate** (TOML profile) | `spa-hls` | Automatic XHR Bearer header sniffer + `401` refresh, parallel HLS WebVTT subtitle parser, `ffmpeg` AES-128 remux + `ffprobe` validation |
| **Static / SSR Curriculum & Documentation Hubs** (HTML wikis, course syllabi, or tutorial portals with zero JSON APIs) | **Immediate** (TOML profile) | `generic-dom` | CSS-selector module/lesson discovery, HTML cleanup, document link harvesting, embedded video detection |
| **Embedded Video & YouTube Lessons** (multi-video pages, lazy-loaded iframes, or standalone `.mp4` streams) | **Immediate** | `rest-api` / `generic-dom` | Multi-frame readiness polling, YouTube transcript panel scraper, direct `<video>` sniffer + local Whisper fallback, optional manual intervention |
| **Standalone Local Video / Audio Files** (recorded lectures, talks, podcasts) | **Immediate** | `transcribe` CLI | `ffmpeg` 16 kHz mono WAV extraction + `whisper.cpp` (GPU Vulkan/HIP/CUDA) with `faster-whisper` CPU `int8` fallback |
| **GraphQL / Custom RPC / Non-Standard Portals** | **Easily Adaptable** (~50–100 LOC) | Custom `SourceAdapter` | Subclass `SourceAdapter` in Python and register via `register_adapter()` — reuse auth, Whisper, WebVTT, attachment extractors, and atomic manifest |

---

## Key Features

- **Universal Diagnostic Inspector (`inspect`)**: Point at any URL to capture DOM snapshots, embedded state (`__NEXT_DATA__`, `__NUXT__`), JSON API shapes, `.m3u8`/`.mpd`/`.vtt` streams, DRM flags, and player controls — with **automatic redaction** of JWTs, Bearer tokens, cookies, and signed URL query parameters before saving reports.
- **Cascading Transcript Acquisition**:
  1. Native HLS WebVTT subtitles (parallel segment download + cross-boundary cue deduplication) or player transcript downloads.
  2. Native YouTube transcript panel extraction (with optional isolated Google/YouTube cookie session via `login-youtube`).
  3. Automatic local **Whisper** transcription (`whisper.cpp` GPU acceleration when `whisper-cli` is on `PATH`, falling back seamlessly to `faster-whisper` CPU `int8` + VAD).
  4. Assisted manual intervention queue (opens visible Chromium only for items where automated extraction fails).
- **Attachment Text Extraction**: Automatically converts downloaded `.pdf`, `.pptx` (including tables and presenter notes), `.docx`, `.txt`, `.csv`, and `.md` files into companion `<name>.extracted.md` files for easy search and LLM/RAG synthesis.
- **Resumable & Atomic Persistence**: Tracks every item in `manifest.json` using atomic temp-file writes and verifies disk artifacts before skipping already completed lessons.
- **Markdown-First Defaults**: Keeps output lightweight by discarding temporary `.mp4` files after transcription unless `--keep-videos` (or `keep_videos = true`) is enabled.

---

## Requirements & Installation

- **Python** `3.12` or `3.13` (managed cleanly with [`uv`](https://docs.astral.sh/uv/))
- **`ffmpeg`** and **`ffprobe`** on `PATH` (for HLS remuxing and audio extraction)
- **Optional GPU acceleration**: [`whisper.cpp`](https://github.com/ggerganov/whisper.cpp) (`whisper-cli` compiled with Vulkan, HIP/ROCm, or CUDA) for fast local transcription; otherwise `faster-whisper` runs automatically on CPU.

```bash
git clone https://github.com/nkzr4/studious-scraper.git
cd studious-scraper

uv sync
uv run playwright install chromium
```

---

## Quickstart

### 1. Inspect a target portal & create a profile
```bash
# Inspect any authorized portal URL (saves redacted report to debug/inspect_report.json)
uv run studious-scraper inspect "https://portal.example.com/course" --headed

# Generate a starter TOML profile based on the recommended adapter
uv run studious-scraper init-profile spa-hls -o my-course.toml
```
See [`examples/profiles/`](examples/profiles/) and [`docs/ADAPTERS.md`](docs/ADAPTERS.md) for complete profile examples and field mappings.

### 2. Authenticate & list structure
```bash
# Open visible Chromium for interactive login (supports SSO, MFA, and CAPTCHA)
uv run studious-scraper login -p my-course.toml

# Optional: connect a YouTube session for restricted embedded videos
uv run studious-scraper login-youtube

# List available courses (multi-course) or modules & lessons
uv run studious-scraper list -p my-course.toml
```

### 3. Extract content
```bash
# Scrape an entire source (Markdown + transcripts + extracted attachments)
uv run studious-scraper scrape -p my-course.toml

# Multi-course target + retain MP4 videos + specific module
uv run studious-scraper scrape -p my-course.toml --target 01 --module 2 --keep-videos

# Force local Whisper transcription in a specific language
uv run studious-scraper scrape -p my-course.toml --prefer-whisper --whisper-language en
```

### 4. Standalone transcription & status
```bash
# Transcribe any local video or audio file directly to Markdown
uv run studious-scraper transcribe lecture.mp4 --language en

# Check completeness across extracted courses
uv run studious-scraper status
```

---

## Output Directory Layout

```text
output/
└── <course-slug>/
    ├── index.md                              # Navigable syllabus table with asset links
    ├── manifest.json                         # Atomic resumable extraction state
    ├── modules/
    │   └── 01-module-slug/
    │       ├── 01-lesson-slug.md             # Cleaned lesson content + YAML frontmatter
    │       ├── 01-lesson-slug.transcript.md  # Subtitle or Whisper transcript
    │       ├── videos/                       # Present only when --keep-videos is enabled
    │       │   └── 01-lesson-slug.mp4
    │       └── attachments/
    │           ├── slides.pdf
    │           └── slides.extracted.md       # Extracted text for search & synthesis
    └── notes/
        └── .gitkeep                          # Workspace for personal study summaries
```

---

## AI Agent Integration

This repository includes a platform-agnostic agent skill at [`.agents/skills/studious-scraper/SKILL.md`](.agents/skills/studious-scraper/SKILL.md) so AI coding assistants can inspect portals, scaffold TOML profiles, run extractions, and verify `manifest.json` completeness autonomously.

---

## Ethical & Legal Usage Disclaimer

Studious Scraper is intended strictly for **personal study, accessibility, and offline archival of content you are legally authorized to access**.

- It does **not** bypass DRM (such as Widevine/PlayReady), authentication gates, MFA, or CAPTCHAs — logins and CAPTCHAs are always handled interactively by the user in a standard browser window.
- Graded quizzes and assessments are skipped by default.
- Users are responsible for complying with the Terms of Service and copyright rules of any source they extract content from.

---

## License

Released under the [MIT License](LICENSE).
