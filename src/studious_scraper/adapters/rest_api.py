"""Cookie/SSO paginated REST API adapter with DOM fallback and embedded/YouTube media support."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin

from bs4 import BeautifulSoup
from playwright.sync_api import BrowserContext, Page

from ..browser import strip_xssi_prefix
from ..media.attachments import download_http_attachment
from ..media.embed import count_html_video_hints, extract_page_videos, html_has_video_hint
from ..models import AttachmentRef, AttachmentResult, CourseSummary, LessonContent, LessonItem, ModuleInfo, VideoOutcome
from ..profile import get_by_path, resolve_endpoint
from .base import SourceAdapter, extract_leading_number


def _parse_next_link(link_header: str | None) -> str | None:
    if not link_header:
        return None
    for part in link_header.split(","):
        if 'rel="next"' in part or "rel='next'" in part:
            match = re.search(r"<([^>]+)>", part)
            if match:
                return match.group(1)
    return None


class RestApiAdapter(SourceAdapter):
    """Adapter for cookie/SSO-authenticated paginated REST LMS portals with optional DOM fallbacks."""

    def _fetch_paginated(self, context: BrowserContext, url: str) -> tuple[bool, int, list[Any]]:
        items: list[Any] = []
        next_url: str | None = url
        last_status = 0
        headers = self.profile.auth.static_headers or None
        while next_url:
            resp = context.request.get(next_url, headers=headers, timeout=25_000)
            last_status = resp.status
            if not resp.ok:
                return False, last_status, items
            data = strip_xssi_prefix(resp.text(), self.profile.auth.xssi_prefix)
            if isinstance(data, list):
                items.extend(data)
            else:
                items.append(data)
                break
            next_url = _parse_next_link(resp.headers.get("link"))
        return True, last_status, items

    def _get_json(self, context: BrowserContext, url: str) -> dict[str, Any] | None:
        headers = self.profile.auth.static_headers or None
        resp = context.request.get(url, headers=headers, timeout=25_000)
        if not resp.ok:
            return None
        data = strip_xssi_prefix(resp.text(), self.profile.auth.xssi_prefix)
        return data if isinstance(data, dict) else None

    def list_courses(self, context: BrowserContext, page: Page) -> list[CourseSummary]:
        disc = self.profile.discovery
        jf = disc.json_fields
        courses: list[CourseSummary] = []

        if disc.multi_course and disc.courses_endpoint:
            url = resolve_endpoint(self.profile.base_url, disc.courses_endpoint)
            ok, _, api_items = self._fetch_paginated(context, url)
            if ok:
                for raw in api_items:
                    if not isinstance(raw, dict):
                        continue
                    cid = str(get_by_path(raw, jf.get("course_id", "id"), "") or "").strip()
                    if not cid:
                        continue
                    cname = str(
                        get_by_path(raw, jf.get("course_name", "name"))
                        or get_by_path(raw, jf.get("course_alt_name", "title"))
                        or cid
                    )
                    courses.append(
                        CourseSummary(
                            id=cid,
                            name=cname,
                            url=resolve_endpoint(self.profile.base_url, f"/courses/{cid}"),
                            code=str(get_by_path(raw, jf.get("course_code", "course_code"), "") or ""),
                            state=str(get_by_path(raw, jf.get("course_state", "workflow_state"), "available") or "available"),
                            description=str(get_by_path(raw, jf.get("course_description", "description"), "") or ""),
                            raw=raw,
                        )
                    )

        if not courses and disc.multi_course and disc.courses_dom_link_selector:
            page.goto(self.profile.entry_url, wait_until="domcontentloaded", timeout=30_000)
            page.wait_for_timeout(1500)
            rows = page.evaluate(
                """([sel, idPattern]) => {
                    const re = new RegExp(idPattern);
                    const results = [];
                    const seen = new Set();
                    for (const a of document.querySelectorAll(sel)) {
                        const href = a.getAttribute('href') || '';
                        const m = href.match(re);
                        if (!m) continue;
                        const id = String(m[1]);
                        if (seen.has(id)) continue;
                        seen.add(id);
                        results.push({ id, name: (a.textContent || '').trim() || id, href });
                    }
                    return results;
                }""",
                [disc.courses_dom_link_selector, disc.courses_id_regex],
            )
            for row in rows:
                courses.append(
                    CourseSummary(
                        id=str(row["id"]),
                        name=str(row["name"]),
                        url=urljoin(self.profile.base_url + "/", str(row["href"])),
                    )
                )

        if not courses and not disc.multi_course:
            cid = "default"
            m = re.search(disc.courses_id_regex, self.profile.entry_url)
            if m:
                cid = m.group(1)
            courses.append(CourseSummary(id=cid, name=self.profile.name, url=self.profile.entry_url))

        def _sort_key(c: CourseSummary) -> tuple[int, int, str]:
            num = extract_leading_number(c.name)
            return (0 if num is not None else 1, num if num is not None else 9999, c.name.lower())

        return sorted(courses, key=_sort_key)

    def fetch_modules(self, context: BrowserContext, page: Page, course: CourseSummary) -> list[ModuleInfo]:
        disc = self.profile.discovery
        jf = disc.json_fields
        raw_mods: list[dict[str, Any]] = []

        if disc.modules_endpoint:
            url = resolve_endpoint(self.profile.base_url, disc.modules_endpoint, course_id=course.id)
            ok, status, api_mods = self._fetch_paginated(context, url)
            if ok and api_mods:
                raw_mods = [m for m in api_mods if isinstance(m, dict)]
            elif not disc.modules_dom_selector:
                raise RuntimeError(f"Failed to fetch modules for course '{course.name}' (HTTP {status}).")

        if not raw_mods and disc.modules_dom_selector:
            mod_url = course.url or self.profile.entry_url
            page.goto(mod_url, wait_until="domcontentloaded", timeout=30_000)
            page.wait_for_timeout(1500)
            raw_mods = page.evaluate(
                """([modSel, nameSel, itemSel, linkSel]) => {
                    const mods = [];
                    let pos = 1;
                    for (const modEl of document.querySelectorAll(modSel)) {
                        const modName = (modEl.querySelector(nameSel)?.textContent || '').trim() || `Module ${pos}`;
                        const items = [];
                        let itemPos = 1;
                        const itemEls = itemSel ? modEl.querySelectorAll(itemSel) : modEl.querySelectorAll('li, a');
                        for (const el of itemEls) {
                            const link = el.matches('a') ? el : el.querySelector(linkSel || 'a[href]');
                            const href = link?.getAttribute('href') || '';
                            const cls = el.className || '';
                            let type = 'Page';
                            if (cls.includes('attachment')) type = 'File';
                            else if (cls.includes('quiz')) type = 'Quiz';
                            else if (cls.includes('external_tool')) type = 'ExternalTool';
                            else if (cls.includes('external_url')) type = 'ExternalUrl';
                            else if (cls.includes('sub_header')) type = 'SubHeader';
                            items.push({
                                id: itemPos,
                                position: itemPos++,
                                title: (link?.textContent || el.textContent || '').trim(),
                                type,
                                html_url: href,
                            });
                        }
                        mods.push({ id: pos, position: pos++, name: modName, items });
                    }
                    return mods;
                }""",
                [disc.modules_dom_selector, disc.module_name_selector, disc.item_selector, disc.item_link_selector],
            )

        modules: list[ModuleInfo] = []
        for mod_idx, mod in enumerate(raw_mods, start=1):
            mod_id = str(get_by_path(mod, jf.get("module_id", "id"), mod_idx))
            mod_name = str(get_by_path(mod, jf.get("module_name", "name"), f"Module {mod_idx}"))
            mod_pos = int(get_by_path(mod, jf.get("module_position", "position"), mod_idx) or mod_idx)
            raw_items = get_by_path(mod, jf.get("items", "items"), []) or []
            items: list[LessonItem] = []
            for item_idx, it in enumerate(raw_items, start=1):
                if not isinstance(it, dict):
                    continue
                item_id = str(get_by_path(it, jf.get("item_id", "id"), f"{mod_idx}-{item_idx}"))
                item_url = str(get_by_path(it, jf.get("item_url", "html_url"), "") or "")
                if item_url.startswith("/"):
                    item_url = f"{self.profile.base_url}{item_url}"
                ext_url = str(get_by_path(it, jf.get("item_external_url", "external_url"), "") or "")
                items.append(
                    LessonItem(
                        id=item_id,
                        title=str(get_by_path(it, jf.get("item_title", "title"), f"Item {item_idx}") or f"Item {item_idx}"),
                        item_type=str(get_by_path(it, jf.get("item_type", "type"), "Page") or "Page"),
                        url=item_url,
                        external_url=ext_url,
                        page_slug=str(get_by_path(it, jf.get("item_page_slug", "page_url"), "") or ""),
                        content_id=str(get_by_path(it, jf.get("item_content_id", "content_id"), "") or ""),
                        position=int(get_by_path(it, jf.get("item_position", "position"), item_idx) or item_idx),
                        duration_s=float(get_by_path(it, jf.get("item_duration", "mediaDurationInSeconds"), 0) or 0),
                        locked=bool(get_by_path(it, jf.get("item_locked", "locked"), False)),
                        raw=it,
                    )
                )
            modules.append(ModuleInfo(id=mod_id, name=mod_name, position=mod_pos, items=items, raw=mod))
        return modules

    def _extract_inline_attachments(self, html: str, course_id: str) -> list[AttachmentRef]:
        pattern_str = self.profile.attachments.inline_file_href_regex
        if not html or not pattern_str:
            return []
        rendered_pattern = pattern_str.replace("{course_id}", re.escape(course_id))
        regex = re.compile(rendered_pattern)
        soup = BeautifulSoup(html, "lxml")
        refs: list[AttachmentRef] = []
        seen: set[str] = set()
        for anchor in soup.find_all("a", href=True):
            href = str(anchor["href"])
            m = regex.search(href)
            if not m:
                continue
            fid = m.group(1) if m.groups() else href
            if fid in seen:
                continue
            seen.add(fid)
            refs.append(AttachmentRef(id=fid, name=(anchor.get_text() or "").strip(), url=href))
        return refs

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
        itype = item.item_type

        if itype == "File":
            fid = item.content_id or item.id
            att_url = ""
            att_name = item.title
            if self.profile.attachments.file_metadata_endpoint and fid:
                meta_url = resolve_endpoint(
                    self.profile.base_url,
                    self.profile.attachments.file_metadata_endpoint,
                    course_id=course.id,
                    file_id=fid,
                )
                meta = self._get_json(context, meta_url)
                if not meta and self.profile.attachments.file_fallback_endpoint:
                    fb_url = resolve_endpoint(
                        self.profile.base_url,
                        self.profile.attachments.file_fallback_endpoint,
                        course_id=course.id,
                        file_id=fid,
                    )
                    meta = self._get_json(context, fb_url)
                if meta:
                    att_url = str(get_by_path(meta, jf.get("file_url", "url"), "") or "")
                    att_name = str(
                        get_by_path(meta, jf.get("file_name", "display_name"))
                        or get_by_path(meta, jf.get("file_fallback_name", "filename"))
                        or item.title
                    )
            return LessonContent(
                source_url=item.url,
                attachments=[AttachmentRef(id=fid, name=att_name, url=att_url or item.url)],
            )

        if itype in {"ExternalTool", "ExternalUrl"}:
            target = item.url or item.external_url
            ext_url = item.external_url or target
            frame_hosts = self.profile.media.video_frame_hosts
            is_video_external = itype == "ExternalTool" or any(h.lower() in ext_url.lower() for h in frame_hosts)
            if not is_video_external and target:
                body_text = ""
                try:
                    page.goto(target, wait_until="domcontentloaded", timeout=20_000)
                    page.wait_for_timeout(1000)
                    body_text = page.evaluate(
                        "(sel) => (document.querySelector(sel)?.innerText || document.body?.innerText || '').trim()",
                        disc.body_selector,
                    )
                except Exception:
                    pass
                html = f"<p><strong>Type:</strong> {itype}</p><p><strong>Link:</strong> <a href=\"{ext_url}\">{ext_url}</a></p><pre>{body_text[:8000]}</pre>"
                return LessonContent(html=html, text=body_text[:8000], source_url=ext_url, has_video=False)
            return LessonContent(source_url=target, has_video=bool(target))

        # Default Page / Lesson handling
        body_html = ""
        if disc.page_endpoint and item.page_slug:
            page_url = resolve_endpoint(
                self.profile.base_url,
                disc.page_endpoint,
                course_id=course.id,
                page_slug=item.page_slug,
            )
            page_data = self._get_json(context, page_url)
            if page_data:
                body_html = str(get_by_path(page_data, jf.get("page_body", "body"), "") or "")

        if not body_html and item.url:
            page.goto(item.url, wait_until="domcontentloaded", timeout=30_000)
            page.wait_for_timeout(1500)
            body_html = page.evaluate(
                "(sel) => document.querySelector(sel)?.innerHTML || ''",
                disc.body_selector,
            )

        attachments = self._extract_inline_attachments(body_html, course.id)
        has_vid = html_has_video_hint(body_html, self.profile.media.video_frame_hosts)
        return LessonContent(
            html=body_html,
            source_url=item.url,
            has_video=has_vid,
            attachments=attachments,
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

        jf = self.profile.discovery.json_fields
        att_cfg = self.profile.attachments
        results: list[AttachmentResult] = []
        for ref in lesson_content.attachments:
            dl_url = ref.url
            preferred_name = ref.name
            if att_cfg.file_metadata_endpoint and ref.id and (not dl_url or dl_url.startswith("/")):
                meta_url = resolve_endpoint(
                    self.profile.base_url,
                    att_cfg.file_metadata_endpoint,
                    course_id=course.id,
                    file_id=ref.id,
                )
                meta = self._get_json(context, meta_url)
                if not meta and att_cfg.file_fallback_endpoint:
                    fb_url = resolve_endpoint(
                        self.profile.base_url,
                        att_cfg.file_fallback_endpoint,
                        course_id=course.id,
                        file_id=ref.id,
                    )
                    meta = self._get_json(context, fb_url)
                if meta:
                    dl_url = str(get_by_path(meta, jf.get("file_url", "url"), "") or dl_url)
                    preferred_name = str(
                        get_by_path(meta, jf.get("file_name", "display_name"))
                        or get_by_path(meta, jf.get("file_fallback_name", "filename"))
                        or preferred_name
                    )

            if not dl_url:
                results.append(
                    AttachmentResult(
                        id=ref.id,
                        original_name=preferred_name or f"file-{ref.id}",
                        status="error",
                        error="Attachment download URL unavailable.",
                    )
                )
                continue

            if dl_url.startswith("/"):
                dl_url = f"{self.profile.base_url}{dl_url}"
            results.append(
                download_http_attachment(
                    context,
                    dl_url,
                    dest_dir,
                    preferred_name=preferred_name or None,
                    attachment_id=ref.id,
                    extract_text=att_cfg.extract_text,
                )
            )
        return results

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
        if self.profile.media.strategy == "none" or not lesson_content.has_video or not lesson_content.source_url:
            return VideoOutcome()

        expected = count_html_video_hints(
            lesson_content.html,
            frame_hosts=self.profile.media.video_frame_hosts,
            pending_hints=self.profile.media.lti_pending_hints,
        )
        return extract_page_videos(
            page,
            media_cfg=self.profile.media,
            item_url=lesson_content.source_url,
            item_title=item.title,
            module_name=module.name,
            module_dir=mod_dir,
            base_stem=base_stem,
            course_name=course.name,
            expected_videos=expected,
            force=force,
            strict_hosts=(item.item_type == "ExternalUrl"),
            local_transcribe=local_transcribe,
            keep_videos=keep_videos,
            prefer_whisper=prefer_whisper,
            whisper_model=whisper_model,
            whisper_backend=whisper_backend,
            whisper_language=whisper_language,
            on_video_done=on_video_done,
        )
