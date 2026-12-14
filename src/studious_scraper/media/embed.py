"""Embedded player detection, YouTube transcript extraction, stream download, and Whisper fallback."""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlparse

import httpx
from bs4 import BeautifulSoup
from playwright.sync_api import Frame, Page, Response
from playwright.sync_api import Error as PlaywrightError
from rich.console import Console
from rich.progress import BarColumn, DownloadColumn, Progress, TextColumn, TimeRemainingColumn, TransferSpeedColumn

from ..browser import DEFAULT_USER_AGENT
from ..config import DEFAULT_WHISPER_BACKEND, DEFAULT_WHISPER_LANGUAGE, DEFAULT_WHISPER_MODEL
from ..extractors import format_downloaded_transcript, format_whisper_transcript, format_youtube_transcript
from ..models import PendingVideo, VideoOutcome
from ..profile import DEFAULT_VIDEO_FRAME_HOSTS, MediaConfig
from ..transcribe import transcribe_video

console = Console()

YOUTUBE_HOSTS = ("youtube.com", "youtube-nocookie.com", "youtu.be")
YOUTUBE_NON_VIDEO_PATHS = ("/live_chat", "/live_chat_replay", "/redirect", "/signin", "/account")
YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,}$")


def extract_youtube_video_id(url: str | None) -> str | None:
    """Return the YouTube video ID if url points to an actual YouTube video, else None."""
    if not url:
        return None
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if not host:
        return None
    is_yt_host = any(host == h or host.endswith(f".{h}") for h in YOUTUBE_HOSTS)
    if not is_yt_host or host == "consent.youtube.com":
        return None

    path = parsed.path or ""
    lowered_path = path.lower()
    if any(lowered_path.startswith(p) for p in YOUTUBE_NON_VIDEO_PATHS):
        return None

    vid: str | None = None
    if host == "youtu.be" or host.endswith(".youtu.be"):
        parts = [p for p in path.split("/") if p]
        if parts:
            vid = parts[0]
    else:
        qs = parse_qs(parsed.query)
        if "v" in qs and qs["v"]:
            vid = qs["v"][0]
        else:
            parts = [p for p in path.split("/") if p]
            if len(parts) >= 2 and parts[0] in {"embed", "shorts", "live", "v"}:
                vid = parts[1]

    if vid and YOUTUBE_ID_RE.match(vid):
        return vid
    return None


def _is_youtube_host(host: str) -> bool:
    return any(host == h or host.endswith(f".{h}") for h in YOUTUBE_HOSTS)


def count_html_video_hints(
    html: str | None,
    frame_hosts: list[str] | tuple[str, ...] = DEFAULT_VIDEO_FRAME_HOSTS,
    pending_hints: list[str] | tuple[str, ...] = ("external_tools/retrieve",),
) -> int:
    """Count embedded video iframes and <video> tags present in raw page HTML."""
    if not html:
        return 0
    soup = BeautifulSoup(html, "lxml")
    count = 0
    hints = [h.lower() for h in (*frame_hosts, *pending_hints)]
    for iframe in soup.find_all("iframe"):
        src = str(iframe.get("src") or "").lower()
        if any(hint in src for hint in hints):
            count += 1
    count += len(soup.find_all("video"))
    return count


def html_has_video_hint(
    html: str | None,
    frame_hosts: list[str] | tuple[str, ...] = DEFAULT_VIDEO_FRAME_HOSTS,
) -> bool:
    """Return True if raw page HTML contains an iframe or video element worth inspecting in a browser."""
    if count_html_video_hints(html, frame_hosts=frame_hosts) > 0:
        return True
    if not html:
        return False
    lowered = html.lower()
    return any(tok in lowered for tok in ("<iframe", "<video", *(h.lower() for h in frame_hosts)))


def _is_video_frame(frame: Frame, *, frame_hosts: list[str], strict_hosts: bool = False) -> bool:
    url = frame.url or ""
    lowered = url.lower()
    if not lowered or lowered == "about:blank" or "post_message_forwarding" in lowered:
        return False

    host = (urlparse(url).hostname or "").lower()
    if _is_youtube_host(host):
        return extract_youtube_video_id(url) is not None

    for hint in frame_hosts:
        h = hint.lower()
        if _is_youtube_host(h):
            continue
        if host == h or host.endswith(f".{h}") or h in host:
            return True

    if strict_hosts:
        return False
    try:
        return frame.locator("video").count() > 0
    except PlaywrightError:
        return False


def _frame_has_ready_player(frame: Frame, ready_selectors: list[str]) -> bool:
    try:
        if ready_selectors:
            sel = ", ".join(ready_selectors)
            if frame.locator(sel).count() == 0:
                return False
        video_ready = frame.evaluate(
            """() => {
                const v = document.querySelector('video');
                if (!v) return false;
                if (v.currentSrc || v.src) return true;
                return Array.from(v.querySelectorAll('source')).some(s => Boolean(s.src));
            }"""
        )
        return bool(video_ready)
    except PlaywrightError:
        return False


def _wait_for_video_frames(
    page: Page,
    media_cfg: MediaConfig,
    *,
    wait_ms: int = 35_000,
    strict_hosts: bool = False,
    expected_videos: int = 0,
) -> list[Frame]:
    """Wait for all embedded video frames on a page to finish launching and mount their UI."""
    try:
        page.wait_for_load_state("load", timeout=15_000)
    except PlaywrightError:
        pass

    elapsed = 0
    step = 500
    controls_ready_since: int | None = None
    dom_hints = [h.lower() for h in (*media_cfg.video_frame_hosts, *media_cfg.lti_pending_hints)]
    pending_hints = [h.lower() for h in media_cfg.lti_pending_hints]

    while elapsed < wait_ms:
        page.wait_for_timeout(step)
        elapsed += step

        dom_iframe_count = 0
        try:
            dom_iframe_count = int(
                page.evaluate(
                    """(hints) => {
                        return Array.from(document.querySelectorAll('iframe')).filter(f => {
                            const src = (f.getAttribute('src') || '').toLowerCase();
                            return hints.some(h => src.includes(h));
                        }).length;
                    }""",
                    dom_hints,
                )
            )
        except PlaywrightError:
            pass

        target_count = max(expected_videos, dom_iframe_count)
        pending_frames = [
            f
            for f in page.frames
            if any(ph in (f.url or "").lower() for ph in pending_hints)
            and not any(c for c in f.child_frames if _is_video_frame(c, frame_hosts=media_cfg.video_frame_hosts, strict_hosts=True))
        ]
        if pending_frames:
            continue

        mounted_frames = [
            f
            for f in page.frames
            if _is_video_frame(f, frame_hosts=media_cfg.video_frame_hosts, strict_hosts=strict_hosts)
        ]

        if mounted_frames:
            if target_count > 0 and len(mounted_frames) < target_count:
                continue

            if all(_frame_has_ready_player(mf, media_cfg.player_ready_selectors) for mf in mounted_frames):
                page.wait_for_timeout(600)
                break

            if media_cfg.player_ready_selectors:
                sel = ", ".join(media_cfg.player_ready_selectors)
                all_controls = True
                for mf in mounted_frames:
                    try:
                        if mf.locator(sel).count() == 0:
                            all_controls = False
                            break
                    except PlaywrightError:
                        all_controls = False
                        break
                if all_controls:
                    if controls_ready_since is None:
                        controls_ready_since = elapsed
                    elif elapsed - controls_ready_since >= 4000:
                        break
            elif elapsed >= 4000:
                break
        else:
            if target_count > 0:
                if elapsed >= 15_000:
                    break
                continue
            if elapsed >= 3500:
                break

    result: list[Frame] = []
    seen_urls: set[str] = set()
    seen_yt_ids: set[str] = set()
    for frame in page.frames:
        if not _is_video_frame(frame, frame_hosts=media_cfg.video_frame_hosts, strict_hosts=strict_hosts):
            continue
        furl = frame.url or ""
        yt_id = extract_youtube_video_id(furl)
        if yt_id:
            if yt_id in seen_yt_ids:
                continue
            seen_yt_ids.add(yt_id)
        if any(ph in furl.lower() for ph in pending_hints) and frame.child_frames:
            continue
        if furl and furl in seen_urls:
            continue
        seen_urls.add(furl)
        result.append(frame)

    return result


def _extract_menu_video_title(frame: Frame, media_cfg: MediaConfig) -> str:
    """Read a player's accessible title from configured menu button aria-labels if present."""
    if not media_cfg.transcript_menu_button_selectors:
        return ""
    try:
        btn = frame.locator(", ".join(media_cfg.transcript_menu_button_selectors)).first
        if btn.count() > 0:
            aria = (btn.get_attribute("aria-label") or "").strip()
            if aria and media_cfg.video_title_prefix_regex:
                return re.sub(media_cfg.video_title_prefix_regex, "", aria, flags=re.IGNORECASE).strip()
            return aria
    except PlaywrightError:
        pass
    return ""


def _close_player_menu(page: Page, frame: Frame, media_cfg: MediaConfig) -> None:
    try:
        page.keyboard.press("Escape")
        page.wait_for_timeout(200)
    except PlaywrightError:
        pass
    if not media_cfg.transcript_menu_button_selectors:
        return
    try:
        if frame.locator('[role="menu"]').count() > 0:
            btn = frame.locator(", ".join(media_cfg.transcript_menu_button_selectors)).first
            if btn.count() > 0:
                btn.click(timeout=2000)
                page.wait_for_timeout(200)
    except PlaywrightError:
        pass


def _try_extract_youtube_transcript(page: Page, frame_url: str) -> tuple[bool, str, str, str, str]:
    """Open a YouTube watch page in Playwright and extract text from the 'Show transcript' panel."""
    video_id = extract_youtube_video_id(frame_url)
    if not video_id:
        return False, "", "", frame_url, "Unrecognized YouTube video ID."

    canonical_url = f"https://www.youtube.com/watch?v={video_id}"
    current_path = (urlparse(page.url).path or "").lower()
    use_current = extract_youtube_video_id(page.url) == video_id and "/watch" in current_path
    target_page = page if use_current else page.context.new_page()

    try:
        if not use_current:
            target_page.goto(canonical_url, wait_until="domcontentloaded", timeout=30_000)

        try:
            target_page.wait_for_selector(
                "ytd-watch-metadata, #expand, ytd-video-description-transcript-section-renderer",
                timeout=8_000,
            )
        except PlaywrightError:
            pass
        target_page.wait_for_timeout(1_000)

        consent_btn = target_page.locator(
            'button[aria-label*="Accept all" i], button[aria-label*="Aceitar tudo" i]'
        ).first
        if consent_btn.count() > 0:
            try:
                if consent_btn.is_visible():
                    consent_btn.click(timeout=3_000)
                    target_page.wait_for_timeout(1_500)
            except PlaywrightError:
                pass

        meta = target_page.evaluate(
            """() => {
                const pr = window.ytInitialPlayerResponse || {};
                const rawTitle = pr?.videoDetails?.title || document.title || '';
                return {
                    title: rawTitle.replace(/\\s*-\\s*YouTube$/i, '').trim(),
                    status: pr?.playabilityStatus?.status || '',
                    reason: pr?.playabilityStatus?.reason || ''
                };
            }"""
        )
        video_title = str(meta.get("title") or "").strip()
        play_status = str(meta.get("status") or "").strip().upper()
        play_reason = str(meta.get("reason") or "").strip()

        if play_status == "LOGIN_REQUIRED":
            return (
                False,
                "",
                video_title,
                canonical_url,
                "YouTube login required (run 'studious-scraper login-youtube' to connect an account).",
            )
        if play_status in {"ERROR", "UNPLAYABLE"}:
            return (
                False,
                "",
                video_title,
                canonical_url,
                f"YouTube video unavailable ({play_status}: {play_reason or 'no details'}).",
            )

        for sel in ("#expand", "tp-yt-paper-button#expand", "ytd-text-inline-expander #expand"):
            exp = target_page.locator(sel).first
            if exp.count() > 0:
                try:
                    if exp.is_visible():
                        exp.click(timeout=2_500)
                        target_page.wait_for_timeout(800)
                        break
                except PlaywrightError:
                    pass

        btn_sel = (
            "ytd-video-description-transcript-section-renderer button, "
            'button[aria-label*="transcript" i], '
            'button[aria-label*="transcri" i]'
        )
        btn = target_page.locator(btn_sel).first
        if btn.count() == 0:
            target_page.wait_for_timeout(2_000)
            btn = target_page.locator(btn_sel).first
        if btn.count() == 0:
            return (
                False,
                "",
                video_title,
                canonical_url,
                "Transcript panel button unavailable on this YouTube video.",
            )

        try:
            btn.scroll_into_view_if_needed(timeout=3_000)
        except PlaywrightError:
            pass
        btn.click(timeout=5_000)

        prev_count = -1
        stable_hits = 0
        for _ in range(20):
            target_page.wait_for_timeout(500)
            count = int(
                target_page.evaluate(
                    "() => document.querySelectorAll('transcript-segment-view-model, ytd-transcript-segment-renderer').length"
                )
            )
            if count > 0 and count == prev_count:
                stable_hits += 1
                if stable_hits >= 2:
                    break
            else:
                stable_hits = 0
            prev_count = count

        segments: list[str] = target_page.evaluate(
            """() => {
                const vm = Array.from(document.querySelectorAll('transcript-segment-view-model'));
                if (vm.length > 0) {
                    return vm.map(el => (
                        el.querySelector('span[role="text"], .ytAttributedStringHost, .yt-core-attributed-string')?.innerText || ''
                    ).replace(/\\s+/g, ' ').trim()).filter(Boolean);
                }
                const old = Array.from(document.querySelectorAll('ytd-transcript-segment-renderer'));
                return old.map(el => (
                    el.querySelector('.segment-text')?.innerText || ''
                ).replace(/\\s+/g, ' ').trim()).filter(Boolean);
            }"""
        )

        if not segments:
            return (
                False,
                "",
                video_title,
                canonical_url,
                "Transcript panel opened without loaded text segments.",
            )

        paragraphs = [" ".join(segments[i : i + 8]) for i in range(0, len(segments), 8)]
        return True, "\n\n".join(paragraphs), video_title, canonical_url, ""
    except Exception as exc:
        return False, "", "", canonical_url, f"Failed to extract YouTube transcript: {exc}"
    finally:
        if not use_current:
            try:
                target_page.close()
            except PlaywrightError:
                pass


def _try_download_menu_transcript(
    page: Page,
    frame: Frame,
    tmp_dir: Path,
    media_cfg: MediaConfig,
) -> tuple[bool, Path | None, str]:
    """Attempt to open a player's configured action menu and download its native transcript file."""
    if not media_cfg.transcript_menu_button_selectors:
        return False, None, "No transcript menu selectors configured for embedded player."

    try:
        menu_btn = frame.locator(", ".join(media_cfg.transcript_menu_button_selectors)).first
        if menu_btn.count() == 0:
            return False, None, "Action menu button not found inside embedded player."
        menu_btn.click(timeout=5000)
        page.wait_for_timeout(600)

        item_re = re.compile(media_cfg.transcript_menu_item_regex, re.IGNORECASE)
        menu_item = frame.locator('[role="menuitem"]').filter(has_text=item_re).first
        if menu_item.count() == 0:
            menu_item = frame.get_by_text(item_re).first
        if menu_item.count() == 0:
            _close_player_menu(page, frame, media_cfg)
            return False, None, "Transcript download option not present in player menu."

        disabled = menu_item.get_attribute("disabled") is not None or menu_item.get_attribute("aria-disabled") == "true"
        if disabled:
            _close_player_menu(page, frame, media_cfg)
            return False, None, "Transcript download option is disabled for this video."

        with page.expect_download(timeout=20_000) as dl_info:
            menu_item.click(timeout=5000)
        download = dl_info.value
        tmp_dir.mkdir(parents=True, exist_ok=True)
        suggested = Path(download.suggested_filename or "transcript.txt").name
        raw_path = tmp_dir / suggested
        download.save_as(str(raw_path))
        return True, raw_path, ""
    except Exception as exc:
        _close_player_menu(page, frame, media_cfg)
        return False, None, f"Failed to download transcript from player menu: {exc}"


def _read_video_src_from_frame(frame: Frame) -> str | None:
    """Return the first direct http(s) media URL exposed by <video>/<source> elements in frame."""
    try:
        url = frame.evaluate(
            """() => {
                const videos = Array.from(document.querySelectorAll('video'));
                const candidates = [];
                for (const v of videos) {
                    if (v.currentSrc) candidates.push({src: v.currentSrc, type: ''});
                    if (v.src) candidates.push({src: v.src, type: ''});
                    for (const s of v.querySelectorAll('source')) {
                        if (s.src) candidates.push({src: s.src, type: (s.type || '').toLowerCase()});
                    }
                }
                const mp4 = candidates.find(c => /^https?:\\/\\//i.test(c.src) && (c.type.includes('mp4') || c.src.includes('.mp4')));
                if (mp4) return mp4.src;
                const anyHttp = candidates.find(c => /^https?:\\/\\//i.test(c.src));
                return anyHttp ? anyHttp.src : '';
            }"""
        )
        return str(url).strip() or None
    except PlaywrightError:
        return None


def _extract_frame_video_url(page: Page, frame: Frame) -> str | None:
    """Extract a downloadable media URL from a video frame, triggering muted playback if lazy-loaded."""
    direct = _read_video_src_from_frame(frame)
    if direct:
        return direct

    captured: list[str] = []

    def _on_resp(resp: Response) -> None:
        rurl = resp.url
        ctype = (resp.headers.get("content-type") or "").lower()
        if ("video/mp4" in ctype or ".mp4" in rurl.lower()) and rurl.startswith("http"):
            captured.append(rurl)

    page.on("response", _on_resp)
    try:
        try:
            frame.evaluate("() => { for (const v of document.querySelectorAll('video')) { v.muted = true; } }")
        except PlaywrightError:
            pass

        play_btn = frame.locator(
            'button[aria-label*="Play" i], button[aria-label*="Reproduzir" i], .vjs-big-play-button'
        ).first
        if play_btn.count() > 0:
            try:
                play_btn.click(timeout=3000)
            except PlaywrightError:
                pass

        for _ in range(10):
            page.wait_for_timeout(400)
            direct = _read_video_src_from_frame(frame)
            if direct:
                break
            if captured:
                direct = captured[-1]
                break

        try:
            frame.evaluate("() => { for (const v of document.querySelectorAll('video')) { v.pause(); } }")
        except PlaywrightError:
            pass
    finally:
        page.remove_listener("response", _on_resp)

    return direct


def download_video_stream(
    media_url: str,
    dest_path: Path,
    *,
    referer: str = "",
    cookies: list[dict[str, str]] | None = None,
    label: str = "video.mp4",
) -> Path:
    """Stream-download a direct MP4/media URL to dest_path atomically with a Rich progress bar."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_path.with_suffix(dest_path.suffix + ".part")

    def _matching_cookies(url: str) -> dict[str, str]:
        if not cookies:
            return {}
        host = (urlparse(url).hostname or "").lower()
        out: dict[str, str] = {}
        for c in cookies:
            domain = str(c.get("domain") or "").lstrip(".").lower()
            name = str(c.get("name") or "")
            value = str(c.get("value") or "")
            if name and value and domain and (host == domain or host.endswith(f".{domain}")):
                out[name] = value
        return out

    last_exc: Exception | None = None
    # Attempt 1: clean request (pre-signed CDN URLs often reject unrelated cookies with HTTP 400)
    # Attempt 2: domain-scoped cookies + referer (for authenticated non-signed hosts)
    for attempt in range(1, 3):
        use_auth = attempt == 2
        headers = {"User-Agent": DEFAULT_USER_AGENT}
        if use_auth and referer:
            headers["Referer"] = referer
        req_cookies = _matching_cookies(media_url) if use_auth else {}
        try:
            with httpx.Client(
                follow_redirects=True,
                timeout=httpx.Timeout(30.0, read=120.0),
                headers=headers,
                cookies=req_cookies,
            ) as client:
                with client.stream("GET", media_url) as resp:
                    if resp.status_code not in (200, 206):
                        raise RuntimeError(f"HTTP {resp.status_code} downloading video stream.")
                    ctype = (resp.headers.get("content-type") or "").lower()
                    if "text/html" in ctype:
                        raise RuntimeError("Unexpected HTML response while downloading video stream.")
                    total = int(resp.headers.get("content-length") or 0) or None

                    with Progress(
                        TextColumn("    [cyan]{task.description}[/cyan]"),
                        BarColumn(),
                        DownloadColumn(),
                        TransferSpeedColumn(),
                        TimeRemainingColumn(),
                        console=console,
                        transient=True,
                    ) as progress:
                        task_id = progress.add_task(f"Downloading {label}", total=total)
                        with part_path.open("wb") as fh:
                            for chunk in resp.iter_bytes(chunk_size=1024 * 256):
                                fh.write(chunk)
                                progress.update(task_id, advance=len(chunk))

            if not part_path.exists() or part_path.stat().st_size < 10_000:
                raise RuntimeError("Downloaded video file is empty or corrupted.")

            part_path.replace(dest_path)
            size_mb = dest_path.stat().st_size / (1024 * 1024)
            console.print(f"    [green]✓ Video downloaded ({size_mb:.1f} MB):[/green] {dest_path.name}")
            return dest_path
        except Exception as exc:
            last_exc = exc
            part_path.unlink(missing_ok=True)
            if attempt < 2:
                console.print(f"    [yellow]Attempt {attempt} failed ({exc}). Retrying with session cookies...[/yellow]")

    raise RuntimeError(f"Failed to download video after 2 attempts: {last_exc}")


def _build_whisper_prompt(course_name: str, module_name: str, item_title: str, video_title: str) -> str:
    parts: list[str] = []
    if course_name:
        parts.append(f"Course: {course_name}.")
    if module_name:
        parts.append(f"Module: {module_name}.")
    if item_title:
        parts.append(f"Lesson: {item_title}.")
    if video_title:
        parts.append(f"Video: {video_title}.")
    return " ".join(parts)


def extract_page_videos(
    page: Page,
    *,
    media_cfg: MediaConfig,
    item_url: str,
    item_title: str,
    module_name: str,
    module_dir: Path,
    base_stem: str,
    course_name: str = "",
    expected_videos: int = 0,
    force: bool = False,
    strict_hosts: bool = False,
    local_transcribe: bool = True,
    keep_videos: bool = False,
    prefer_whisper: bool = False,
    whisper_model: str = DEFAULT_WHISPER_MODEL,
    whisper_backend: str = DEFAULT_WHISPER_BACKEND,
    whisper_language: str = DEFAULT_WHISPER_LANGUAGE,
    on_video_done: Callable[[str, str, str | None, int], None] | None = None,
) -> VideoOutcome:
    """Open an item URL in Playwright, detect all videos, and extract transcripts or transcribe locally."""
    outcome = VideoOutcome()
    page.goto(item_url, wait_until="domcontentloaded", timeout=30_000)
    video_frames = _wait_for_video_frames(page, media_cfg, strict_hosts=strict_hosts, expected_videos=expected_videos)

    needs_reload = expected_videos > 0 and len(video_frames) < expected_videos
    if not needs_reload and video_frames and media_cfg.player_ready_selectors:
        sel = ", ".join(media_cfg.player_ready_selectors)
        needs_reload = any(
            not extract_youtube_video_id(f.url or "") and f.locator(sel).count() == 0 for f in video_frames
        )
    if needs_reload:
        page.reload(wait_until="domcontentloaded", timeout=30_000)
        video_frames = _wait_for_video_frames(
            page, media_cfg, strict_hosts=strict_hosts, expected_videos=expected_videos
        )

    if not video_frames:
        if expected_videos > 0:
            outcome.needs_intervention = media_cfg.manual_intervention
            outcome.intervention_reason = (
                f"{expected_videos} embedded video(s) detected in HTML, but the player failed to mount in browser."
            )
            for idx in range(1, expected_videos + 1):
                md_name = f"{base_stem}.transcript.md" if expected_videos == 1 else f"{base_stem}-video-{idx:02d}.transcript.md"
                video_label = "" if expected_videos == 1 else f"Video {idx:02d}"
                outcome.pending_videos.append(
                    PendingVideo(
                        index=idx,
                        total=expected_videos,
                        md_name=md_name,
                        video_label=video_label,
                        reason=outcome.intervention_reason,
                    )
                )
        return outcome

    total_videos = len(video_frames)
    outcome.videos_detected = total_videos
    tmp_dir = module_dir / ".tmp_transcripts"
    tmp_video_dir = module_dir / ".tmp_videos"
    videos_dir = module_dir / "videos"
    context_cookies = [dict(c) for c in page.context.cookies()]

    try:
        for idx, frame in enumerate(video_frames, start=1):
            if total_videos == 1:
                video_stem = base_stem
                md_name = f"{base_stem}.transcript.md"
                video_label = ""
            else:
                video_stem = f"{base_stem}-video-{idx:02d}"
                md_name = f"{video_stem}.transcript.md"
                video_label = f"Video {idx:02d}"

            dest_md = module_dir / md_name
            saved_vid_path = videos_dir / f"{video_stem}.mp4"
            already_has_transcript = not force and dest_md.exists() and dest_md.stat().st_size > 100
            already_has_video = not keep_videos or (saved_vid_path.exists() and saved_vid_path.stat().st_size > 10_240)
            if already_has_transcript and already_has_video:
                console.print(f"    [dim]✓ Video {idx}/{total_videos} already present ({md_name})[/dim]")
                outcome.transcript_files.append(md_name)
                outcome.transcript_sources[md_name] = "existing"
                if keep_videos and saved_vid_path.exists():
                    outcome.saved_videos.append(saved_vid_path.name)
                    outcome.video_sizes[saved_vid_path.name] = saved_vid_path.stat().st_size
                continue

            frame_url = frame.url or ""
            yt_id = extract_youtube_video_id(frame_url)
            video_title = _extract_menu_video_title(frame, media_cfg)

            transcript_err = ""
            if yt_id and not prefer_whisper:
                yt_ok, yt_text, yt_title, yt_canonical, yt_err = _try_extract_youtube_transcript(page, frame_url)
                video_title = yt_title or video_title
                if yt_ok and yt_text:
                    format_youtube_transcript(
                        yt_text,
                        dest_md,
                        title=item_title,
                        source_url=item_url,
                        module_name=module_name,
                        youtube_url=yt_canonical,
                        video_label=video_label,
                        video_title=yt_title,
                    )
                    outcome.transcript_files.append(md_name)
                    outcome.transcript_sources[md_name] = "youtube_transcript"
                    if on_video_done:
                        on_video_done(md_name, "youtube_transcript", None, 0)
                    if total_videos > 1:
                        console.print(f"    [green]✓ Video {idx}/{total_videos}: extracted via YouTube[/green]")
                    continue
                transcript_err = f"YouTube ({yt_canonical}): {yt_err}"
            elif not yt_id and not prefer_whisper and media_cfg.transcript_menu_button_selectors:
                ok, raw_path, err = _try_download_menu_transcript(page, frame, tmp_dir, media_cfg)
                if ok and raw_path is not None and not keep_videos:
                    format_downloaded_transcript(
                        raw_path,
                        dest_md,
                        title=item_title,
                        source_url=item_url,
                        module_name=module_name,
                        video_label=video_label,
                    )
                    outcome.transcript_files.append(md_name)
                    outcome.transcript_sources[md_name] = "player_download"
                    if on_video_done:
                        on_video_done(md_name, "player_download", None, 0)
                    if total_videos > 1:
                        console.print(f"    [green]✓ Video {idx}/{total_videos}: transcript downloaded from player[/green]")
                    continue
                if ok and raw_path is not None and keep_videos:
                    # Save transcript first, then also try downloading the MP4 if available
                    format_downloaded_transcript(
                        raw_path,
                        dest_md,
                        title=item_title,
                        source_url=item_url,
                        module_name=module_name,
                        video_label=video_label,
                    )
                    outcome.transcript_files.append(md_name)
                    outcome.transcript_sources[md_name] = "player_download"
                    media_url = _extract_frame_video_url(page, frame)
                    saved_name: str | None = None
                    saved_size = 0
                    if media_url:
                        try:
                            download_video_stream(
                                media_url,
                                saved_vid_path,
                                referer=frame_url,
                                cookies=context_cookies,
                                label=f"video {idx}/{total_videos}",
                            )
                            saved_name = saved_vid_path.name
                            saved_size = saved_vid_path.stat().st_size
                            outcome.saved_videos.append(saved_name)
                            outcome.video_sizes[saved_name] = saved_size
                        except Exception:
                            pass
                    if on_video_done:
                        on_video_done(md_name, "player_download", saved_name, saved_size)
                    continue
                transcript_err = err
            elif yt_id:
                transcript_err = "YouTube player detected (--prefer-whisper does not download YouTube streams)."
            else:
                transcript_err = f"Embedded player detected ({frame_url[:80]})."

            if (local_transcribe or keep_videos) and not yt_id:
                title_hint = f" ({video_title})" if video_title else ""
                console.print(
                    f"    [yellow]⚠ Video {idx}/{total_videos}{title_hint}: {transcript_err} "
                    "Downloading stream for local processing...[/yellow]"
                )
                media_url = _extract_frame_video_url(page, frame)
                if media_url:
                    video_filename = f"{video_stem}.mp4"
                    video_target = saved_vid_path if keep_videos else (tmp_video_dir / video_filename)
                    try:
                        download_video_stream(
                            media_url,
                            video_target,
                            referer=frame_url,
                            cookies=context_cookies,
                            label=f"video {idx}/{total_videos}" + (f" ({video_title})" if video_title else ""),
                        )
                        saved_vid_name = video_target.name if keep_videos else None
                        saved_vid_size = video_target.stat().st_size if keep_videos and video_target.exists() else 0
                        if keep_videos:
                            outcome.saved_videos.append(video_target.name)
                            outcome.video_sizes[video_target.name] = saved_vid_size

                        if local_transcribe:
                            prompt = _build_whisper_prompt(course_name, module_name, item_title, video_title)
                            tr_res = transcribe_video(
                                video_target,
                                model=whisper_model,
                                backend=whisper_backend,
                                language=whisper_language,
                                initial_prompt=prompt,
                            )
                            format_whisper_transcript(
                                tr_res.text,
                                dest_md,
                                title=item_title,
                                source_url=item_url,
                                module_name=module_name,
                                video_label=video_label,
                                video_title=video_title,
                                backend=tr_res.backend,
                                model=tr_res.model,
                                language=tr_res.language,
                                duration_s=tr_res.duration_s,
                            )
                            if not keep_videos:
                                video_target.unlink(missing_ok=True)

                            source_tag = f"local_{tr_res.backend}"
                            outcome.transcript_files.append(md_name)
                            outcome.transcript_sources[md_name] = source_tag
                            if on_video_done:
                                on_video_done(md_name, source_tag, saved_vid_name, saved_vid_size)
                            continue
                    except Exception as exc:
                        if not keep_videos:
                            video_target.unlink(missing_ok=True)
                        transcript_err = f"{transcript_err} | Local fallback failed: {exc}"
                        console.print(f"    [red]✗ Local fallback failed on video {idx}/{total_videos}:[/red] {exc}")
                else:
                    transcript_err = f"{transcript_err} | Direct media URL not exposed by player."
                    console.print(
                        f"    [yellow]⚠ Direct media URL not found for video {idx}/{total_videos}.[/yellow]"
                    )

            outcome.needs_intervention = media_cfg.manual_intervention
            outcome.intervention_reason = transcript_err
            outcome.pending_videos.append(
                PendingVideo(
                    index=idx,
                    total=total_videos,
                    md_name=md_name,
                    video_label=video_label,
                    video_title=video_title,
                    reason=transcript_err,
                )
            )
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        shutil.rmtree(tmp_video_dir, ignore_errors=True)

    return outcome
