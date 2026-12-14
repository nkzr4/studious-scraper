"""Zero-API pure DOM adapter for documentation sites, wikis, and SSR course portals."""

from __future__ import annotations

from pathlib import Path
from typing import Callable
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
from playwright.sync_api import BrowserContext, Page

from ..media.attachments import download_http_attachment
from ..media.embed import count_html_video_hints, extract_page_videos, html_has_video_hint
from ..models import AttachmentRef, AttachmentResult, CourseSummary, LessonContent, LessonItem, ModuleInfo, VideoOutcome
from .base import SourceAdapter

DOC_EXTS = (".pdf", ".pptx", ".ppt", ".docx", ".doc", ".xlsx", ".csv", ".txt", ".md", ".zip")


class GenericDomAdapter(SourceAdapter):
    """DOM-only adapter requiring no REST API knowledge — driven entirely by CSS selectors."""

    def list_courses(self, context: BrowserContext, page: Page) -> list[CourseSummary]:
        return [
            CourseSummary(
                id="default",
                name=self.profile.name,
                url=self.profile.entry_url,
            )
        ]

    def fetch_modules(self, context: BrowserContext, page: Page, course: CourseSummary) -> list[ModuleInfo]:
        disc = self.profile.discovery
        target_url = course.url or self.profile.entry_url
        page.goto(target_url, wait_until="domcontentloaded", timeout=30_000)
        page.wait_for_timeout(1500)

        if disc.modules_dom_selector:
            raw_mods = page.evaluate(
                """([modSel, nameSel, itemSel, linkSel]) => {
                    const mods = [];
                    let mIdx = 1;
                    for (const modEl of document.querySelectorAll(modSel)) {
                        const modName = (modEl.querySelector(nameSel)?.textContent || '').trim() || `Module ${mIdx}`;
                        const items = [];
                        let iIdx = 1;
                        const itemEls = itemSel ? modEl.querySelectorAll(itemSel) : modEl.querySelectorAll('a[href]');
                        for (const el of itemEls) {
                            const link = el.matches('a[href]') ? el : el.querySelector(linkSel || 'a[href]');
                            const href = link?.getAttribute('href') || '';
                            const title = (link?.textContent || el.textContent || '').trim();
                            if (!href || !title) continue;
                            items.push({ id: `${mIdx}-${iIdx}`, position: iIdx++, title, href });
                        }
                        if (items.length > 0) {
                            mods.push({ id: String(mIdx), position: mIdx++, name: modName, items });
                        }
                    }
                    return mods;
                }""",
                [disc.modules_dom_selector, disc.module_name_selector, disc.item_selector, disc.item_link_selector],
            )
            modules: list[ModuleInfo] = []
            for mod in raw_mods:
                items = [
                    LessonItem(
                        id=str(it["id"]),
                        title=str(it["title"]),
                        item_type="Lesson",
                        url=urljoin(target_url, str(it["href"])),
                        position=int(it["position"]),
                    )
                    for it in mod["items"]
                ]
                modules.append(ModuleInfo(id=str(mod["id"]), name=str(mod["name"]), position=int(mod["position"]), items=items))
            if modules:
                return modules

        # Flat fallback: gather unique internal links from item_link_selector on the entry page
        base_host = self.profile.base_host
        raw_links = page.evaluate(
            """(sel) => {
                return Array.from(document.querySelectorAll(sel || 'main a[href], nav a[href], article a[href]'))
                    .map(a => ({
                        title: (a.textContent || '').trim().replace(/\\s+/g, ' '),
                        href: a.getAttribute('href') || ''
                    }))
                    .filter(x => x.title && x.href && !x.href.startsWith('#') && !x.href.startsWith('javascript:'));
            }""",
            disc.item_link_selector,
        )
        seen: set[str] = set()
        items: list[LessonItem] = []
        for idx, lk in enumerate(raw_links, start=1):
            full = urljoin(target_url, str(lk["href"])).split("#")[0]
            if urlparse(full).hostname and (urlparse(full).hostname or "").lower() != base_host:
                continue
            if full in seen:
                continue
            seen.add(full)
            items.append(LessonItem(id=str(idx), title=str(lk["title"]), item_type="Lesson", url=full, position=idx))

        if not items:
            items = [LessonItem(id="1", title=self.profile.name, item_type="Lesson", url=target_url, position=1)]

        return [ModuleInfo(id="1", name=self.profile.name, position=1, items=items)]

    def fetch_lesson_content(
        self,
        context: BrowserContext,
        page: Page,
        course: CourseSummary,
        module: ModuleInfo,
        item: LessonItem,
    ) -> LessonContent:
        disc = self.profile.discovery
        target = item.url or self.profile.entry_url
        page.goto(target, wait_until="domcontentloaded", timeout=30_000)
        page.wait_for_timeout(1500)

        body_html = page.evaluate(
            "(sel) => document.querySelector(sel)?.innerHTML || document.body?.innerHTML || ''",
            disc.body_selector,
        )
        soup = BeautifulSoup(body_html, "lxml")
        attachments: list[AttachmentRef] = []
        seen_urls: set[str] = set()
        for idx, a in enumerate(soup.find_all("a", href=True), start=1):
            href = str(a["href"]).strip()
            full = urljoin(target, href)
            if any(full.lower().split("?")[0].endswith(ext) for ext in DOC_EXTS):
                if full in seen_urls:
                    continue
                seen_urls.add(full)
                attachments.append(AttachmentRef(id=str(idx), name=(a.get_text() or "").strip(), url=full))

        has_vid = html_has_video_hint(body_html, self.profile.media.video_frame_hosts)
        return LessonContent(
            html=body_html,
            source_url=target,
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
        return [
            download_http_attachment(
                context,
                ref.url,
                dest_dir,
                preferred_name=ref.name or None,
                attachment_id=ref.id,
                extract_text=self.profile.attachments.extract_text,
            )
            for ref in lesson_content.attachments
        ]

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
            strict_hosts=False,
            local_transcribe=local_transcribe,
            keep_videos=keep_videos,
            prefer_whisper=prefer_whisper,
            whisper_model=whisper_model,
            whisper_backend=whisper_backend,
            whisper_language=whisper_language,
            on_video_done=on_video_done,
        )
