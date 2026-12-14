"""Typer CLI entry point for Studious Scraper."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer
from rich.console import Console

from .browser import run_interactive_login, run_youtube_login
from .config import DEFAULT_WHISPER_BACKEND, DEFAULT_WHISPER_LANGUAGE, DEFAULT_WHISPER_MODEL
from .extractors import format_whisper_transcript
from .inspect_cmd import inspect_url
from .pipeline import list_source, scrape_source, show_status
from .profile import load_profile
from .transcribe import transcribe_video

app = typer.Typer(
    name="studious-scraper",
    help="Protocol-driven CLI to extract structured educational content, transcripts, and attachments into Markdown.",
    no_args_is_help=True,
)
console = Console()

PROFILE_TEMPLATES: dict[str, str] = {
    "rest-lms": """# Example profile for a cookie/SSO paginated REST LMS (multi-course)

[source]
name = "Example REST LMS"
adapter = "rest-api"
base_url = "https://lms.example.edu"
entry_url = "https://lms.example.edu/courses"

[auth]
mode = "probe"
login_url = "https://lms.example.edu/courses"
probe_endpoint = "/api/v1/users/self"
xssi_prefix = "while(1);"
shell_selectors = ["#dashboard", "#my_courses_table", "a[href*='/courses/']"]

[discovery]
multi_course = true
courses_endpoint = "/api/v1/courses?per_page=100&include[]=term"
courses_dom_link_selector = "a[href*='/courses/']"
courses_id_regex = "/courses/(\\\\d+)(?:$|[?#/])"
modules_endpoint = "/api/v1/courses/{course_id}/modules?include[]=items&include[]=content_details&per_page=100"
modules_dom_selector = ".context_module"
module_name_selector = ".name"
item_selector = ".context_module_item"
item_link_selector = "a.title, a[href]"
page_endpoint = "/api/v1/courses/{course_id}/pages/{page_slug}"
body_selector = "#wiki_page_show .user_content, #content, main"
skip_types = ["Quiz", "SubHeader"]

[media]
strategy = "embed"
keep_videos = false
local_transcribe = true
language = "auto"
manual_intervention = true

[attachments]
strategy = "http"
file_metadata_endpoint = "/api/v1/courses/{course_id}/files/{file_id}"
file_fallback_endpoint = "/api/v1/files/{file_id}"
inline_file_href_regex = "(?:/courses/{course_id})?/files/(\\\\d+)"
extract_text = true

[output]
generate_index = true
create_notes_dir = true
""",
    "spa-hls": """# Example profile for a Bearer-authenticated SPA with HLS video + WebVTT subtitles

[source]
name = "Example SPA Course"
adapter = "spa-hls"
base_url = "https://portal.example.com"
entry_url = "https://portal.example.com/courses/my-course"

[auth]
mode = "dom"
login_url = "https://portal.example.com/courses/my-course"
capture_headers_url_pattern = "/api/consumption/"
capture_header_names = ["authorization"]
min_body_text_length = 150

[discovery]
multi_course = false
product_endpoint = "/api/consumption/v2/product/basic"
navigation_endpoint = "/api/consumption/v1/navigation"
lesson_endpoint = "/api/consumption/v2/lessons/{lesson_hash}"
complementary_endpoint = "/api/consumption/v1/pages/{lesson_hash}/complementary-content"
lesson_url_template = "https://portal.example.com/courses/my-course/content/{lesson_hash}"
skip_types = ["Quiz", "SubHeader"]

[discovery.json_fields]
modules = "modules"
items = "pages"
item_id = "hash"
item_title = "name"
lesson_body = "content"

[media]
strategy = "hls"
keep_videos = false
prefer_whisper = false
local_transcribe = true
language = "auto"

[media.player_headers]
Referer = "https://player.example.com/"
Origin = "https://player.example.com"

[attachments]
strategy = "ui-click"
ui_tab_regex = "materials|attachments|files"
ui_item_selector = "li"
ui_download_button_selector = "button, a"
extract_text = true

[output]
generate_index = true
create_notes_dir = true
""",
    "generic-dom": """# Example profile for a DOM-only educational portal, wiki, or documentation hub

[source]
name = "Example DOM Portal"
adapter = "generic-dom"
base_url = "https://academy.example.org"
entry_url = "https://academy.example.org/curriculum"

[auth]
mode = "none"
min_body_text_length = 100

[discovery]
multi_course = false
modules_dom_selector = "section.module, .syllabus-section"
module_name_selector = "h2, h3, summary"
item_selector = "li"
item_link_selector = "a[href]"
body_selector = "main, article, .lesson-content"
skip_types = ["Quiz"]

[media]
strategy = "embed"
keep_videos = false
local_transcribe = true
language = "auto"
manual_intervention = false

[attachments]
strategy = "http"
extract_text = true

[output]
generate_index = true
create_notes_dir = true
""",
}


@app.command()
def login(
    profile: Path = typer.Option(..., "--profile", "-p", exists=True, dir_okay=False, help="Path to source TOML profile."),
    timeout: int = typer.Option(300, "--timeout", help="Maximum wait time in seconds for manual login."),
) -> None:
    """Open visible Chromium at the profile's login URL and persist the authenticated session."""
    cfg = load_profile(profile)
    ok = run_interactive_login(cfg, timeout_s=timeout)
    if not ok:
        raise typer.Exit(code=1)


@app.command(name="login-youtube")
def login_youtube(
    timeout: int = typer.Option(300, "--timeout", help="Maximum wait time in seconds for YouTube login."),
) -> None:
    """Open visible Chromium on YouTube to store cookies for restricted embedded videos."""
    ok = run_youtube_login(timeout_s=timeout)
    if not ok:
        raise typer.Exit(code=1)


@app.command()
def inspect(
    url: Optional[str] = typer.Argument(None, help="Target URL to inspect (optional if --profile is given)."),
    profile: Optional[Path] = typer.Option(None, "--profile", "-p", exists=True, dir_okay=False, help="Optional TOML profile for auth settings."),
    headed: bool = typer.Option(False, "--headed", help="Keep Chromium window visible during inspection."),
    max_lessons: int = typer.Option(6, "--max-lessons", help="Maximum candidate lessons/pages to sample."),
) -> None:
    """Inspect any portal's JSON APIs, DOM structure, video players, and attachments with secret redaction."""
    cfg = load_profile(profile) if profile else None
    target = url or (cfg.entry_url if cfg else "")
    if not target:
        console.print("[red]Provide either a URL argument or --profile.[/red]")
        raise typer.Exit(code=1)
    inspect_url(target, profile=cfg, headed=headed, max_lessons=max_lessons)


@app.command(name="init-profile")
def init_profile(
    template: str = typer.Argument("generic-dom", help="Template archetype: rest-lms, spa-hls, or generic-dom."),
    output: Path = typer.Option(Path("profile.toml"), "--output", "-o", help="Destination path for the generated TOML profile."),
    force: bool = typer.Option(False, "--force", help="Overwrite destination file if it already exists."),
) -> None:
    """Generate a starter TOML profile for one of the supported technical archetypes."""
    key = template.strip().lower()
    if key not in PROFILE_TEMPLATES:
        valid = ", ".join(sorted(PROFILE_TEMPLATES))
        console.print(f"[red]Unknown template '{template}'. Choose one of: {valid}[/red]")
        raise typer.Exit(code=1)
    if output.exists() and not force:
        console.print(f"[red]File already exists: {output} (use --force to overwrite).[/red]")
        raise typer.Exit(code=1)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(PROFILE_TEMPLATES[key], encoding="utf-8")
    console.print(f"[bold green]Created profile template ({key}) at:[/bold green] {output}")


@app.command(name="list")
def list_cmd(
    profile: Path = typer.Option(..., "--profile", "-p", exists=True, dir_okay=False, help="Path to source TOML profile."),
    target: Optional[str] = typer.Option(None, "--target", "-t", help="Optional course ID, index, or substring (for multi-course sources)."),
    headed: bool = typer.Option(False, "--headed", help="Run Chromium with a visible window."),
) -> None:
    """List available courses or inspect the module/lesson tree for a configured profile."""
    cfg = load_profile(profile)
    list_source(cfg, target=target, headed=headed)


@app.command()
def scrape(
    profile: Path = typer.Option(..., "--profile", "-p", exists=True, dir_okay=False, help="Path to source TOML profile."),
    target: Optional[str] = typer.Option(None, "--target", "-t", help="Course ID, number, or name substring (multi-course sources)."),
    module: Optional[int] = typer.Option(None, "--module", help="Extract only the 1-based module index N."),
    force: bool = typer.Option(False, "--force", help="Re-process items already marked completed in manifest.json."),
    retry_skipped: bool = typer.Option(False, "--retry-skipped", help="Retry items previously marked skipped_by_user."),
    headed: bool = typer.Option(False, "--headed", help="Keep Chromium window visible throughout scraping."),
    keep_videos: Optional[bool] = typer.Option(
        None,
        "--keep-videos/--no-keep-videos",
        help="Override profile setting to retain or discard downloaded .mp4 files (default: false).",
    ),
    prefer_whisper: Optional[bool] = typer.Option(
        None,
        "--prefer-whisper/--no-prefer-whisper",
        help="Prefer local Whisper transcription over native subtitles/transcripts.",
    ),
    local_transcribe: Optional[bool] = typer.Option(
        None,
        "--local-transcribe/--no-local-transcribe",
        help="Enable or disable local Whisper fallback when native transcripts are absent.",
    ),
    whisper_model: str = typer.Option(
        DEFAULT_WHISPER_MODEL,
        "--whisper-model",
        help="Whisper model (large-v3-turbo, large-v3-turbo-q8_0, large-v3, medium, small).",
    ),
    whisper_backend: str = typer.Option(
        DEFAULT_WHISPER_BACKEND,
        "--whisper-backend",
        help="Local transcription backend: auto, whisper-cpp, or faster-whisper.",
    ),
    whisper_language: Optional[str] = typer.Option(
        None,
        "--whisper-language",
        help=f"ISO language code or 'auto' (overrides profile language; default: {DEFAULT_WHISPER_LANGUAGE}).",
    ),
) -> None:
    """Extract modules, lessons, transcripts, and attachments into a structured Markdown knowledge base."""
    cfg = load_profile(profile)
    scrape_source(
        cfg,
        target=target,
        only_module=module,
        force=force,
        retry_skipped=retry_skipped,
        headed=headed,
        keep_videos=keep_videos,
        prefer_whisper=prefer_whisper,
        local_transcribe=local_transcribe,
        whisper_model=whisper_model,
        whisper_backend=whisper_backend,
        whisper_language=whisper_language,
    )


@app.command()
def transcribe(
    media_file: Path = typer.Argument(..., exists=True, dir_okay=False, help="Path to a local video or audio file."),
    output: Optional[Path] = typer.Option(None, "--output", "-o", help="Output .md path (default: <file>.transcript.md)."),
    model: str = typer.Option(DEFAULT_WHISPER_MODEL, "--model", help="Whisper model name."),
    backend: str = typer.Option(DEFAULT_WHISPER_BACKEND, "--backend", help="Backend: auto, whisper-cpp, or faster-whisper."),
    language: str = typer.Option(DEFAULT_WHISPER_LANGUAGE, "--language", help="Language code or 'auto'."),
    prompt: str = typer.Option("", "--prompt", help="Optional domain context prompt for technical terminology."),
) -> None:
    """Transcribe a standalone local video/audio file into Markdown using Whisper."""
    dest = output or media_file.with_suffix(".transcript.md")
    res = transcribe_video(media_file, model=model, backend=backend, language=language, initial_prompt=prompt)
    format_whisper_transcript(
        res.text,
        dest,
        title=media_file.stem,
        source_url=str(media_file.resolve()),
        module_name="Standalone Transcription",
        backend=res.backend,
        model=res.model,
        language=res.language,
        duration_s=res.duration_s,
    )
    console.print(f"[bold green]Transcript saved to:[/bold green] {dest}")


@app.command()
def status(
    target: Optional[str] = typer.Argument(None, help="Optional filter by course slug, name, or ID."),
    output_dir: Optional[Path] = typer.Option(None, "--output-dir", help="Custom output directory containing extracted courses."),
) -> None:
    """Show extraction completeness summaries from manifest.json files."""
    show_status(output_dir=output_dir, query=target)


if __name__ == "__main__":
    app()
