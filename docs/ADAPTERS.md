# Adapter & Profile Guide

Studious Scraper decouples **protocol mechanics** (authentication, discovery, streaming, attachment extraction) from **site-specific structure**. Most portals work without writing Python code by creating a declarative TOML profile informed by `studious-scraper inspect`.

---

## 1. Workflow: From Unknown Portal to Working Profile

1. **Inspect the target URL** (with secret redaction enabled by default):
   ```bash
   uv run studious-scraper inspect "https://portal.example.com/course/123" --headed
   ```
   - If the portal requires authentication, complete login in the browser window.
   - Review `debug/inspect_report.json` and sanitized payloads in `debug/api_samples/`.
   - Note the CLI's **Recommended adapter** (`rest-api`, `spa-hls`, or `generic-dom`).

2. **Generate a starter TOML profile**:
   ```bash
   uv run studious-scraper init-profile spa-hls -o my-source.toml
   ```
   Template choices: `rest-lms`, `spa-hls`, `generic-dom`.

3. **Map endpoints, selectors, and JSON fields** in `my-source.toml` using the inspected report.

4. **Validate structure before scraping**:
   ```bash
   uv run studious-scraper list -p my-source.toml
   ```

5. **Run extraction**:
   ```bash
   uv run studious-scraper scrape -p my-source.toml
   ```

---

## 2. Built-in Protocol Adapters

| Adapter | Best Suited For | Auth Modes | Media Strategy | Attachment Strategy |
| --- | --- | --- | --- | --- |
| `rest-api` | Cookie/SSO REST portals with RFC 5988 `Link: rel="next"` pagination + optional DOM fallback | `probe`, `dom`, `none` | Embedded players, YouTube transcript panel, direct MP4 + Whisper | HTTP authenticated download + text extraction |
| `spa-hls` | Bearer-authenticated SPAs with XHR JSON APIs and `.m3u8` HLS streams | `dom`, `probe`, `none` | HLS WebVTT subtitles primary + `ffmpeg` AES-128 remux + Whisper fallback | UI tab/button downloads or direct HTTP URLs |
| `generic-dom` | Static/SSR course sites, wikis, documentation hubs with zero JSON APIs | `none`, `dom` | Embedded `<video>` / iframes / YouTube + Whisper | Direct document links (`.pdf`, `.pptx`, `.docx`, etc.) |

---

## 3. TOML Profile Schema Summary

- `[source]`: `name`, `adapter`, `base_url`, `entry_url`.
- `[auth]`: `mode` (`probe` | `dom` | `none`), `login_url`, `probe_endpoint`, `xssi_prefix`, `authenticated_host_patterns`, `authenticated_path_patterns`, `shell_selectors`, `capture_headers_url_pattern`, `capture_header_names`, `static_headers`.
- `[discovery]`: `multi_course`, `courses_endpoint`, `modules_endpoint`, `page_endpoint`, `product_endpoint`, `navigation_endpoint`, `lesson_endpoint`, `complementary_endpoint`, `lesson_url_template`, CSS selectors (`modules_dom_selector`, `item_selector`, `body_selector`), `skip_types`, and `[discovery.json_fields]` dot-path overrides.
- `[media]`: `strategy` (`auto` | `hls` | `embed` | `none`), `keep_videos` (default `false`), `prefer_whisper`, `local_transcribe`, `language` (`auto` or ISO code), `[media.player_headers]`, `extra_video_frame_hosts`, `transcript_menu_button_selectors`, `manual_intervention`.
- `[attachments]`: `strategy` (`auto` | `http` | `ui-click` | `none`), HTTP endpoints/regexes, UI tab/panel selectors, `extract_text`.
- `[output]`: `output_dir`, `course_dir_template`, `generate_index`, `create_notes_dir`.

---

## 4. Writing a Custom Python `SourceAdapter`

For portals with non-standard GraphQL queries, multi-step RPC tokens, or custom pagination, subclass `SourceAdapter` and register it:

```python
from pathlib import Path
from studious_scraper import SourceAdapter, register_adapter
from studious_scraper.models import (
    AttachmentResult,
    CourseSummary,
    LessonContent,
    LessonItem,
    ModuleInfo,
    VideoOutcome,
)

class GraphQLPortalAdapter(SourceAdapter):
    def list_courses(self, context, page) -> list[CourseSummary]:
        ...

    def fetch_modules(self, context, page, course: CourseSummary) -> list[ModuleInfo]:
        ...

    def fetch_lesson_content(self, context, page, course, module, item: LessonItem) -> LessonContent:
        ...

    def download_item_attachments(self, context, page, course, lesson_content, dest_dir: Path) -> list[AttachmentResult]:
        ...

    def extract_item_media(self, context, page, course, module, item, lesson_content, mod_dir, base_stem, **opts) -> VideoOutcome:
        ...

register_adapter("graphql-portal", GraphQLPortalAdapter)
```

Once registered, set `adapter = "graphql-portal"` in your TOML profile and call `scrape_source(load_profile(Path("profile.toml")))` from Python.
