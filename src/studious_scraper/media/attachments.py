"""HTTP-authenticated and UI-triggered attachment downloading with text extraction."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from playwright.sync_api import BrowserContext, Page

from ..extractors import extract_attachment_text, sanitize_filename
from ..models import AttachmentResult
from ..profile import AttachmentConfig


def _filename_from_cd(content_disposition: str | None) -> str | None:
    if not content_disposition:
        return None
    star = re.search(r"filename\*\s*=\s*(?:UTF-8''|utf-8'')([^;]+)", content_disposition)
    if star:
        return unquote(star.group(1).strip().strip('"'))
    normal = re.search(r'filename\s*=\s*"?([^";]+)"?', content_disposition)
    if normal:
        return unquote(normal.group(1).strip())
    return None


def unique_attachment_path(dest_dir: Path, filename: str, used_names: set[str] | None = None) -> Path:
    """Sanitize a filename and guarantee uniqueness inside dest_dir."""
    safe = sanitize_filename(filename)
    used = used_names if used_names is not None else set()
    candidate = dest_dir / safe
    if safe not in used and not candidate.exists():
        used.add(safe)
        return candidate
    p = Path(safe)
    counter = 2
    while True:
        alt = f"{p.stem}-{counter}{p.suffix}"
        alt_path = dest_dir / alt
        if alt not in used and not alt_path.exists():
            used.add(alt)
            return alt_path
        counter += 1


def download_http_attachment(
    context: BrowserContext,
    url: str,
    dest_dir: Path,
    *,
    preferred_name: str | None = None,
    attachment_id: str = "",
    extract_text: bool = True,
) -> AttachmentResult:
    """Download a file via Playwright's authenticated request context and optionally extract its text."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    resp = context.request.get(url, timeout=60_000)
    if not resp.ok:
        return AttachmentResult(
            id=attachment_id,
            original_name=preferred_name or url,
            status="error",
            error=f"HTTP {resp.status} downloading attachment: {url}",
        )

    content_type = (resp.headers.get("content-type") or "").lower()
    if "text/html" in content_type and "download" not in url.lower():
        return AttachmentResult(
            id=attachment_id,
            original_name=preferred_name or url,
            status="error",
            error=f"Unexpected HTML response downloading attachment ({url}).",
        )

    cd_name = _filename_from_cd(resp.headers.get("content-disposition"))
    url_name = Path(unquote(urlparse(resp.url).path)).name
    raw_name = preferred_name or cd_name or url_name or "attachment.bin"
    raw_name = Path(raw_name).name
    if cd_name and Path(cd_name).suffix and not Path(raw_name).suffix:
        raw_name = f"{raw_name}{Path(cd_name).suffix}"

    target = unique_attachment_path(dest_dir, raw_name)
    target.write_bytes(resp.body())

    extract_status = "skipped"
    extracted_path: Path | None = None
    if extract_text:
        extract_status, extracted_path = extract_attachment_text(target)

    return AttachmentResult(
        id=attachment_id,
        original_name=raw_name,
        saved_file=target.name,
        size_bytes=target.stat().st_size if target.exists() else 0,
        extract_status=extract_status,
        extracted_file=extracted_path.name if extracted_path else None,
        status="completed",
    )


def download_ui_attachments(
    page: Page,
    expected_attachments: list[dict[str, Any]],
    dest_dir: Path,
    cfg: AttachmentConfig,
) -> list[AttachmentResult]:
    """Open an attachments/materials UI tab, trigger browser downloads per row, and extract text."""
    if not expected_attachments:
        return []

    if cfg.ui_tab_regex:
        tab_re = re.compile(cfg.ui_tab_regex, re.IGNORECASE)
        tab = page.locator('[role="tab"], button').filter(has_text=tab_re).first
        if tab.count() > 0:
            tab.scroll_into_view_if_needed()
            tab.click(force=True)

    panel = page.locator(cfg.ui_panel_selector).first if cfg.ui_panel_selector else page.locator('[role="tabpanel"]').first
    panel.wait_for(state="visible", timeout=8_000)

    item_loc = panel.locator(cfg.ui_item_selector or "li")
    item_count = item_loc.count()
    if item_count == 0:
        raise RuntimeError("Attachments panel is empty despite expected attachments from API.")

    dest_dir.mkdir(parents=True, exist_ok=True)
    results: list[AttachmentResult] = []
    used_names: set[str] = {p.name for p in dest_dir.iterdir() if p.is_file()}

    expected_by_name = {
        str(a.get("fileName") or a.get("name") or a.get("title") or "").strip(): a
        for a in expected_attachments
    }

    for idx in range(item_count):
        row = item_loc.nth(idx)
        dom_name = ""
        if cfg.ui_name_selector:
            name_loc = row.locator(cfg.ui_name_selector)
            if name_loc.count() > 0:
                dom_name = (name_loc.first.inner_text() or "").strip()
        if not dom_name:
            dom_name = (row.inner_text() or "").strip().splitlines()[0] if row.inner_text() else ""

        meta = expected_by_name.get(dom_name) or (
            expected_attachments[idx] if idx < len(expected_attachments) else {}
        )
        orig_name = dom_name or str(meta.get("fileName") or meta.get("name") or f"attachment-{idx + 1}")
        att_id = str(meta.get("fileMembershipId") or meta.get("id") or "")

        dl_btn = row.locator(cfg.ui_download_button_selector or "button, a").first
        if dl_btn.count() == 0:
            results.append(
                AttachmentResult(
                    id=att_id,
                    original_name=orig_name,
                    status="error",
                    error="Download button not found on attachment row.",
                )
            )
            continue

        try:
            with page.expect_download(timeout=60_000) as dl_info:
                dl_btn.click()
            dl = dl_info.value
            suggested = dl.suggested_filename or orig_name
            if not Path(orig_name).suffix and Path(suggested).suffix:
                target_name = f"{orig_name}{Path(suggested).suffix}"
            else:
                target_name = orig_name
            dest_path = unique_attachment_path(dest_dir, target_name, used_names)
            dl.save_as(str(dest_path))

            extract_status = "skipped"
            extracted_path: Path | None = None
            if cfg.extract_text:
                extract_status, extracted_path = extract_attachment_text(dest_path)

            results.append(
                AttachmentResult(
                    id=att_id,
                    original_name=orig_name,
                    saved_file=dest_path.name,
                    size_bytes=dest_path.stat().st_size if dest_path.exists() else 0,
                    extract_status=extract_status,
                    extracted_file=extracted_path.name if extracted_path else None,
                    status="completed",
                )
            )
        except Exception as exc:
            results.append(
                AttachmentResult(
                    id=att_id,
                    original_name=orig_name,
                    status="error",
                    error=str(exc),
                )
            )

    return results
