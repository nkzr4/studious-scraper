"""Bearer-authenticated SPA adapter with HLS stream capture, WebVTT subtitles, and UI/HTTP attachments."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable

from playwright.sync_api import BrowserContext, Page, Request
from playwright.sync_api import Error as PlaywrightError
from rich.console import Console

from ..extractors import format_hls_transcript, format_whisper_transcript
from ..media.attachments import download_http_attachment, download_ui_attachments
from ..media.hls import capture_lesson_hls, download_hls_subtitles, download_hls_video
from ..models import AttachmentRef, AttachmentResult, CourseSummary, LessonContent, LessonItem, ModuleInfo, VideoOutcome
from ..profile import get_by_path, resolve_endpoint
from ..transcribe import transcribe_video
from .base import SourceAdapter

console = Console()


class SpaHlsAdapter(SourceAdapter):
    """Adapter for Bearer-authenticated SPAs that expose JSON navigation APIs and HLS video streams."""

    def __init__(self, profile: Any) -> None:
        super().__init__(profile)
        self._auth_headers: dict[str, str] = dict(profile.auth.static_headers)
        self._cached_product: dict[str, Any] = {}
        self._cached_navigation: dict[str, Any] = {}

    def prepare_session(self, context: BrowserContext, page: Page) -> None:
        pattern = self.profile.auth.capture_headers_url_pattern
        if not pattern:
            return
        self._auth_headers = self._capture_auth_headers(context, page, timeout_s=15.0)

    def _capture_auth_headers(self, context: BrowserContext, page: Page, timeout_s: float = 15.0) -> dict[str, str]:
        pattern = self.profile.auth.capture_headers_url_pattern
        want_names = {h.lower() for h in (self.profile.auth.capture_header_names or ["authorization"])}
        captured: dict[str, str] = dict(self.profile.auth.static_headers)

        def _on_request(req: Request) -> None:
            if pattern and pattern not in (req.url or ""):
                return
            headers = req.headers or {}
            auth_val = headers.get("authorization")
            if "authorization" in want_names and not auth_val:
                return
            for k, v in headers.items():
                lk = k.lower()
                if lk in want_names:
                    captured[lk] = v

        context.on("request", _on_request)
        try:
            try:
                page.goto(self.profile.entry_url, wait_until="domcontentloaded", timeout=35_000)
            except PlaywrightError as exc:
                raise RuntimeError(f"Failed navigating to {self.profile.entry_url} to capture SPA headers: {exc}") from exc

            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                if not want_names or all(k in captured for k in want_names):
                    return captured
                try:
                    page.wait_for_timeout(250)
                except PlaywrightError:
                    break
        finally:
            try:
                context.remove_listener("request", _on_request)
            except Exception:
                pass

        if "authorization" in want_names and "authorization" not in captured:
            raise RuntimeError(
                "Could not capture required authorization headers from SPA network requests. "
                "Verify session authentication with 'studious-scraper login'."
            )
        return captured

    def _get_json(self, context: BrowserContext, page: Page, url: str) -> Any:
        resp = context.request.get(url, headers=self._auth_headers or None, timeout=25_000)
        if resp.status == 401 and self.profile.auth.capture_headers_url_pattern:
            self._auth_headers = self._capture_auth_headers(context, page, timeout_s=15.0)
            resp = context.request.get(url, headers=self._auth_headers or None, timeout=25_000)
        if not resp.ok:
            raise RuntimeError(f"API returned HTTP {resp.status} for {url}: {resp.text()[:300]}")
        return resp.json()

    def _get_product(self, context: BrowserContext, page: Page) -> dict[str, Any]:
        if self._cached_product:
            return self._cached_product
        ep = self.profile.discovery.product_endpoint
        if not ep:
            return {}
        url = resolve_endpoint(self.profile.base_url, ep)
        data = self._get_json(context, page, url)
        self._cached_product = data if isinstance(data, dict) else {}
        return self._cached_product

    def _get_navigation(self, context: BrowserContext, page: Page) -> dict[str, Any]:
        if self._cached_navigation:
            return self._cached_navigation
        ep = self.profile.discovery.navigation_endpoint
        if not ep:
            return {}
        url = resolve_endpoint(self.profile.base_url, ep)
        data = self._get_json(context, page, url)
        self._cached_navigation = data if isinstance(data, dict) else {}
        return self._cached_navigation

    def list_courses(self, context: BrowserContext, page: Page) -> list[CourseSummary]:
        jf = self.profile.discovery.json_fields
        product = self._get_product(context, page)
        cid = str(get_by_path(product, jf.get("course_id", "id"), "") or "default")
        cname = str(
            get_by_path(product, jf.get("course_name", "name"))
            or get_by_path(product, jf.get("course_alt_name", "title"))
            or self.profile.name
        )
        desc = str(get_by_path(product, jf.get("course_description", "description"), "") or "")
        return [
            CourseSummary(
                id=cid,
                name=cname,
                url=self.profile.entry_url,
                description=desc,
                raw=product,
            )
        ]

    def fetch_modules(self, context: BrowserContext, page: Page, course: CourseSummary) -> list[ModuleInfo]:
        disc = self.profile.discovery
        jf = disc.json_fields
        nav = self._get_navigation(context, page)
        raw_mods = get_by_path(nav, jf.get("modules", "modules"), []) or []
        if not raw_mods:
            raise RuntimeError("No modules returned by SPA navigation endpoint.")

        modules: list[ModuleInfo] = []
        for mod_idx, mod in enumerate(raw_mods, start=1):
            if not isinstance(mod, dict):
                continue
            mod_id = str(get_by_path(mod, jf.get("module_id", "id"), mod_idx))
            mod_name = str(get_by_path(mod, jf.get("module_name", "name"), f"Module {mod_idx}"))
            raw_items = get_by_path(mod, jf.get("items", "pages"), []) or []
            items: list[LessonItem] = []
            for item_idx, it in enumerate(raw_items, start=1):
                if not isinstance(it, dict):
                    continue
                item_hash = str(get_by_path(it, jf.get("item_id", "hash"), f"{mod_idx}-{item_idx}"))
                item_title = str(get_by_path(it, jf.get("item_title", "name"), f"Lesson {item_idx}"))
                item_url = ""
                if disc.lesson_url_template:
                    item_url = resolve_endpoint(
                        self.profile.base_url,
                        disc.lesson_url_template,
                        course_id=course.id,
                        item_id=item_hash,
                        lesson_hash=item_hash,
                    )
                else:
                    raw_url = str(get_by_path(it, jf.get("item_url", "url"), "") or "")
                    if raw_url:
                        item_url = resolve_endpoint(self.profile.base_url, raw_url)

                items.append(
                    LessonItem(
                        id=item_hash,
                        title=item_title,
                        item_type=str(get_by_path(it, jf.get("item_type", "type"), "Lesson") or "Lesson"),
                        url=item_url,
                        position=item_idx,
                        duration_s=float(get_by_path(it, jf.get("item_duration", "mediaDurationInSeconds"), 0) or 0),
                        locked=bool(get_by_path(it, jf.get("item_locked", "locked"), False)),
                        has_video_hint=bool(get_by_path(it, jf.get("item_has_video", "hasPlayerMedia"), False)),
                        media_code=str(get_by_path(it, jf.get("item_media_code", "firstMediaCode"), "") or ""),
                        raw=it,
                    )
                )
            modules.append(ModuleInfo(id=mod_id, name=mod_name, position=mod_idx, items=items, raw=mod))
        return modules

    def fetch_lesson_content(
        self,
        context: BrowserContext,
        page: Page,
        course: CourseSummary,
        module: ModuleInfo,
        item: LessonItem,
    ) -> LessonContent:
        disc = self.profile.discovery
        jf = disc.json_fields
        detail: dict[str, Any] = {}
        comp: dict[str, Any] = {}

        if disc.lesson_endpoint:
            url = resolve_endpoint(
                self.profile.base_url,
                disc.lesson_endpoint,
                course_id=course.id,
                item_id=item.id,
                lesson_hash=item.id,
            )
            data = self._get_json(context, page, url)
            if isinstance(data, dict):
                detail = data

        if disc.complementary_endpoint:
            url = resolve_endpoint(
                self.profile.base_url,
                disc.complementary_endpoint,
                course_id=course.id,
                item_id=item.id,
                lesson_hash=item.id,
            )
            data = self._get_json(context, page, url)
            if isinstance(data, dict):
                comp = data

        medias = get_by_path(detail, jf.get("lesson_medias", "medias"), []) or []
        video_media = next(
            (m for m in medias if isinstance(m, dict) and str(m.get("type") or "").upper() == "VIDEO"),
            None,
        )
        has_video = bool(video_media or item.has_video_hint)
        media_code = str((video_media or {}).get("code") or item.media_code or "")

        raw_atts = get_by_path(comp, jf.get("attachments", "attachments"), []) or []
        att_refs: list[AttachmentRef] = []
        for idx, att in enumerate(raw_atts, start=1):
            if not isinstance(att, dict):
                continue
            att_refs.append(
                AttachmentRef(
                    id=str(att.get("fileMembershipId") or att.get("id") or idx),
                    name=str(att.get("fileName") or att.get("name") or att.get("title") or f"attachment-{idx}"),
                    url=str(att.get("url") or att.get("downloadUrl") or ""),
                    raw=att,
                )
            )

        readings = get_by_path(comp, jf.get("readings", "complementaryReadings"), []) or []
        html = str(get_by_path(detail, jf.get("lesson_body", "content"), "") or "")

        # Navigate and capture HLS manifest now if media exists, or open page if UI attachments exist
        raw_extra: dict[str, Any] = {"detail": detail, "complementary": comp}
        if has_video and item.url and self.profile.media.strategy != "none":
            master_url, master_text = capture_lesson_hls(
                page,
                item.url,
                expected_media_code=media_code or None,
                url_hint=self.profile.media.hls_url_hint,
                timeout_ms=25_000,
                navigate=True,
            )
            if not master_url or not master_text:
                raise RuntimeError(f"HLS master manifest (.m3u8) not captured for '{item.title}'.")
            raw_extra["master_url"] = master_url
            raw_extra["master_text"] = master_text
        elif att_refs and item.url:
            page.goto(item.url, wait_until="domcontentloaded", timeout=35_000)
            page.wait_for_timeout(1500)

        return LessonContent(
            html=html,
            source_url=item.url,
            has_video=has_video,
            media_code=media_code,
            attachments=att_refs,
            complementary_readings=readings,
            raw=raw_extra,
        )

    def download_item_attachments(
        self,
        context: BrowserContext,
        page: Page,
        course: CourseSummary,
        lesson_content: LessonContent,
        dest_dir: Path,
    ) -> list[AttachmentResult]:
        if self.profile.attachments.strategy == "none" or not lesson_content.attachments:
            return []

        if self.profile.attachments.strategy == "http" or all(a.url for a in lesson_content.attachments):
            results: list[AttachmentResult] = []
            for ref in lesson_content.attachments:
                dl_url = resolve_endpoint(self.profile.base_url, ref.url) if ref.url.startswith("/") else ref.url
                results.append(
                    download_http_attachment(
                        context,
                        dl_url,
                        dest_dir,
                        preferred_name=ref.name or None,
                        attachment_id=ref.id,
                        extract_text=self.profile.attachments.extract_text,
                    )
                )
            return results

        raw_expected = [ref.raw or {"id": ref.id, "name": ref.name} for ref in lesson_content.attachments]
        return download_ui_attachments(page, raw_expected, dest_dir, self.profile.attachments)

    def extract_item_media(
        self,
        context: BrowserContext,
        page: Page,
        course: CourseSummary,
        module: ModuleInfo,
        item: LessonItem,
        lesson_content: LessonContent,
        mod_dir: Path,
        base_stem: str,
        *,
        force: bool,
        keep_videos: bool,
        prefer_whisper: bool,
        local_transcribe: bool,
        whisper_model: str,
        whisper_backend: str,
        whisper_language: str,
        on_video_done: Callable[[str, str, str | None, int], None] | None = None,
    ) -> VideoOutcome:
        outcome = VideoOutcome()
        if self.profile.media.strategy == "none" or not lesson_content.has_video:
            return outcome

        master_url = lesson_content.raw.get("master_url")
        master_text = lesson_content.raw.get("master_text")
        if not master_url or not master_text:
            return outcome

        outcome.videos_detected = 1
        videos_dir = mod_dir / "videos"
        mp4_path = videos_dir / f"{base_stem}.mp4"
        tr_name = f"{base_stem}.transcript.md"
        tr_path = mod_dir / tr_name
        player_headers = self.profile.media.player_headers or None

        saved_vid_name: str | None = None
        saved_vid_size = 0
        if keep_videos:
            if not force and mp4_path.exists() and mp4_path.stat().st_size > 10_240:
                saved_vid_name = mp4_path.name
                saved_vid_size = mp4_path.stat().st_size
                console.print(f"    [dim]✓ MP4 already exists: videos/{mp4_path.name}[/dim]")
            else:
                console.print("    [cyan]Downloading MP4 video via HLS/ffmpeg...[/cyan]")
                vid_meta = download_hls_video(master_url, master_text, mp4_path, headers=player_headers)
                saved_vid_name = str(vid_meta["file"])
                saved_vid_size = int(vid_meta["size_bytes"])
                outcome.video_resolutions[saved_vid_name] = str(vid_meta["resolution"])
                mb = saved_vid_size / (1024 * 1024)
                console.print(
                    f"    [green]✓ Video saved:[/green] videos/{saved_vid_name} ({mb:.1f} MB, {vid_meta['resolution']})"
                )
            outcome.saved_videos.append(saved_vid_name)
            outcome.video_sizes[saved_vid_name] = saved_vid_size

        if not force and tr_path.exists() and tr_path.stat().st_size > 100:
            console.print(f"    [dim]✓ Transcript already exists: {tr_name}[/dim]")
            outcome.transcript_files.append(tr_name)
            outcome.transcript_sources[tr_name] = "existing"
            return outcome

        transcript_done = False
        if not prefer_whisper:
            sub_text, sub_lang = download_hls_subtitles(
                master_url,
                master_text,
                headers=player_headers,
                preferred_lang=whisper_language,
            )
            if sub_text:
                format_hls_transcript(
                    sub_text,
                    tr_path,
                    title=item.title,
                    source_url=lesson_content.source_url,
                    module_name=module.name,
                    language=sub_lang or whisper_language,
                    media_code=lesson_content.media_code,
                )
                outcome.transcript_files.append(tr_name)
                outcome.transcript_sources[tr_name] = "hls_subtitles"
                if on_video_done:
                    on_video_done(tr_name, "hls_subtitles", saved_vid_name, saved_vid_size)
                console.print(f"    [green]✓ Transcript (HLS subtitles {sub_lang}):[/green] {tr_name}")
                transcript_done = True

        if not transcript_done and local_transcribe:
            reason = "Whisper preferred" if prefer_whisper else "HLS subtitles unavailable"
            console.print(f"    [yellow]Whisper fallback ({reason})...[/yellow]")
            temp_mp4_path: Path | None = None
            if keep_videos and mp4_path.exists():
                audio_source = mp4_path
            else:
                temp_mp4_path = mod_dir / f".tmp-{base_stem}.mp4"
                download_hls_video(master_url, master_text, temp_mp4_path, headers=player_headers)
                audio_source = temp_mp4_path

            try:
                res = transcribe_video(
                    audio_source,
                    model=whisper_model,
                    backend=whisper_backend,
                    language=whisper_language,
                    initial_prompt=f"{course.name} - {module.name} - {item.title}",
                )
                format_whisper_transcript(
                    res.text,
                    tr_path,
                    title=item.title,
                    source_url=lesson_content.source_url,
                    module_name=module.name,
                    media_code=lesson_content.media_code,
                    backend=res.backend,
                    model=res.model,
                    language=res.language,
                    duration_s=res.duration_s,
                )
                source_tag = f"local_{res.backend}"
                outcome.transcript_files.append(tr_name)
                outcome.transcript_sources[tr_name] = source_tag
                if on_video_done:
                    on_video_done(tr_name, source_tag, saved_vid_name, saved_vid_size)
            finally:
                if temp_mp4_path is not None:
                    temp_mp4_path.unlink(missing_ok=True)

        return outcome
