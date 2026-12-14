"""Universal diagnostic inspector for discovering APIs, DOM structure, media streams, and attachments."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlparse, urlsplit, urlunsplit

from playwright.sync_api import Frame, Page, Response
from playwright.sync_api import Error as PlaywrightError
from rich.console import Console
from rich.table import Table

from .browser import (
    is_authenticated,
    open_browser,
    page_has_login_form,
    run_interactive_login,
    save_session_cookies,
)
from .config import DEBUG_DIR
from .profile import AuthConfig, SourceProfile

console = Console()

SENSITIVE_KEY_RE = re.compile(
    r"(token|jwt|secret|password|auth|cookie|signature|credential|bearer)",
    re.IGNORECASE,
)
SENSITIVE_QUERY_PARAM_RE = re.compile(
    r"^(token|signature|policy|key-pair-id|expires|hdnts|hdntl|auth|jwt|code|secret|password|sig)$",
    re.IGNORECASE,
)
JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*\b")
BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]+", re.IGNORECASE)

ANALYTICS_IGNORE_HOSTS = (
    "google-analytics.com",
    "googletagmanager.com",
    "doubleclick.net",
    "facebook.net",
    "connect.facebook.net",
    "hotjar.com",
    "sentry.io",
    "datadoghq.com",
    "segment.io",
    "segment.com",
    "clarity.ms",
    "intercom.io",
    "amplitude.com",
    "mixpanel.com",
)

MEDIA_HINT_TOKENS = (
    ".m3u8",
    ".mpd",
    ".vtt",
    ".srt",
    ".mp4",
    ".webm",
    ".pdf",
    ".pptx",
    ".docx",
    ".xlsx",
    ".zip",
    "drm",
    "widevine",
    "license",
    "clearkey",
    "playback",
    "media",
    "player",
    "vimeo",
    "youtube",
    "wistia",
    "loom",
)

MANIFEST_OR_SUB_EXTS = (".m3u8", ".mpd", ".vtt", ".srt")

PLAYER_AND_ATTACHMENT_KEYWORDS = [
    "download",
    "baixar",
    "transcript",
    "transcrição",
    "transcricao",
    "captions",
    "subtitles",
    "legenda",
    "attachment",
    "anexo",
    "material",
    "file",
    "arquivo",
    "pdf",
    "slide",
]


def _redact_string(text: str) -> str:
    masked = JWT_RE.sub("[REDACTED_JWT]", text)
    masked = BEARER_RE.sub(r"\1[REDACTED]", masked)
    return masked


def redact_url(url: str) -> str:
    """Redact sensitive query parameter values in a URL while keeping path and parameter keys intact."""
    if not url:
        return url
    try:
        parts = urlsplit(url)
    except Exception:
        return _redact_string(url)

    if not parts.query:
        return _redact_string(url)

    pairs = parse_qsl(parts.query, keep_blank_values=True)
    redacted_pairs: list[str] = []
    for k, v in pairs:
        if SENSITIVE_QUERY_PARAM_RE.match(k):
            redacted_pairs.append(f"{k}=REDACTED")
        else:
            redacted_pairs.append(f"{k}={_redact_string(v)}")
    new_query = "&".join(redacted_pairs)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, ""))


def redact_sensitive_data(obj: Any) -> Any:
    """Recursively redact sensitive keys, JWTs, Bearer tokens, and signed URLs from JSON-like structures."""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            key_str = str(k)
            if SENSITIVE_KEY_RE.search(key_str):
                out[key_str] = "[REDACTED]"
            else:
                out[key_str] = redact_sensitive_data(v)
        return out
    if isinstance(obj, list):
        return [redact_sensitive_data(item) for item in obj]
    if isinstance(obj, str):
        if obj.startswith(("http://", "https://")):
            return redact_url(obj)
        return _redact_string(obj)
    return obj


def _slug_for_filename(text: str, max_len: int = 48) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", text.lower()).strip("-")
    if not cleaned:
        return "sample"
    return cleaned[:max_len].rstrip("-") or "sample"


def _is_ignored_analytics(host: str) -> bool:
    return any(host == h or host.endswith(f".{h}") for h in ANALYTICS_IGNORE_HOSTS)


def _describe_json_shape(data: Any) -> dict[str, Any]:
    if isinstance(data, dict):
        return {"root_type": "dict", "keys": list(data.keys())[:40]}
    if isinstance(data, list):
        first_keys = list(data[0].keys())[:40] if data and isinstance(data[0], dict) else []
        return {"root_type": "list", "length": len(data), "first_item_keys": first_keys}
    return {"root_type": type(data).__name__}


def _extract_tree_candidates(data: Any, source_file: str) -> list[dict[str, Any]]:
    """Heuristically locate module/lesson arrays inside captured JSON payloads."""
    findings: list[dict[str, Any]] = []

    def _walk(node: Any, path: str, depth: int) -> None:
        if depth > 6:
            return
        if isinstance(node, list) and len(node) >= 1 and isinstance(node[0], dict):
            sample_keys = set(node[0].keys())
            module_like = sample_keys & {"modules", "pages", "lessons", "contents", "items", "chapters", "sections"}
            title_like = sample_keys & {"name", "title", "label", "slug", "id", "hash", "uuid", "type"}
            if module_like or len(title_like) >= 2:
                preview_items = []
                for entry in node[:15]:
                    if not isinstance(entry, dict):
                        continue
                    item_summary: dict[str, Any] = {}
                    for k in ("id", "hash", "uuid", "name", "title", "type", "contentType", "mediaType", "slug", "order"):
                        if k in entry:
                            item_summary[k] = entry[k]
                    for nested_k in ("pages", "lessons", "contents", "items", "modules"):
                        if isinstance(entry.get(nested_k), list):
                            item_summary[f"{nested_k}_count"] = len(entry[nested_k])
                    if item_summary:
                        preview_items.append(item_summary)
                if preview_items:
                    findings.append(
                        {
                            "source_file": source_file,
                            "json_path": path or "$",
                            "total_entries": len(node),
                            "sample_keys": sorted(sample_keys)[:25],
                            "preview": preview_items,
                        }
                    )
        if isinstance(node, dict):
            for k, v in list(node.items())[:50]:
                _walk(v, f"{path}.{k}" if path else str(k), depth + 1)
        elif isinstance(node, list):
            for idx, v in enumerate(node[:5]):
                _walk(v, f"{path}[{idx}]", depth + 1)

    _walk(data, "$", 0)
    return findings


def _inspect_frame_elements(frame: Frame) -> dict[str, Any]:
    info: dict[str, Any] = {
        "name": frame.name,
        "url": redact_url(frame.url or ""),
        "videos": [],
        "audio_count": 0,
        "iframe_srcs": [],
        "candidate_controls": [],
        "error": None,
    }
    try:
        data = frame.evaluate(
            """(keywords) => {
                const videos = Array.from(document.querySelectorAll('video')).map(v => ({
                    src: v.getAttribute('src') || '',
                    currentSrc: v.currentSrc || '',
                    poster: v.getAttribute('poster') || '',
                    tracks: Array.from(v.querySelectorAll('track')).map(t => ({
                        kind: t.kind || '',
                        srclang: t.srclang || '',
                        label: t.label || '',
                        src: t.src || ''
                    }))
                }));

                const iframes = Array.from(document.querySelectorAll('iframe')).map(f => ({
                    src: f.getAttribute('src') || '',
                    id: f.id || '',
                    title: f.getAttribute('title') || '',
                    className: (typeof f.className === 'string' ? f.className : '')
                }));

                const roots = [document];
                const visited = new Set([document]);
                const queue = [document];
                while (queue.length > 0 && roots.length < 40) {
                    const root = queue.shift();
                    for (const el of root.querySelectorAll('*')) {
                        if (el.shadowRoot && !visited.has(el.shadowRoot)) {
                            visited.add(el.shadowRoot);
                            roots.push(el.shadowRoot);
                            queue.push(el.shadowRoot);
                        }
                    }
                }

                const controls = [];
                for (const root of roots) {
                    const els = root.querySelectorAll('button, a, [role="button"], [role="menuitem"], [role="tab"], [aria-label], [title]');
                    for (const el of els) {
                        const text = (el.textContent || '').trim().replace(/\\s+/g, ' ');
                        const aria = (el.getAttribute('aria-label') || '').trim();
                        const title = (el.getAttribute('title') || '').trim();
                        const href = (el.getAttribute('href') || '').trim();
                        const combined = `${text} ${aria} ${title} ${href}`.toLowerCase();
                        if (keywords.some(k => combined.includes(k))) {
                            controls.push({
                                tag: el.tagName.toLowerCase(),
                                text: text.slice(0, 120),
                                aria_label: aria.slice(0, 120),
                                title: title.slice(0, 120),
                                href: href.slice(0, 220),
                                className: (typeof el.className === 'string' ? el.className : '').slice(0, 120),
                            });
                            if (controls.length >= 40) break;
                        }
                    }
                    if (controls.length >= 40) break;
                }

                return {
                    title: document.title || '',
                    videos,
                    audio_count: document.querySelectorAll('audio').length,
                    iframe_srcs: iframes,
                    candidate_controls: controls,
                };
            }""",
            PLAYER_AND_ATTACHMENT_KEYWORDS,
        )
        for v in data.get("videos") or []:
            v["src"] = redact_url(v.get("src") or "")
            v["currentSrc"] = redact_url(v.get("currentSrc") or "")
            v["poster"] = redact_url(v.get("poster") or "")
            for tr in v.get("tracks") or []:
                tr["src"] = redact_url(tr.get("src") or "")
        for ifr in data.get("iframe_srcs") or []:
            ifr["src"] = redact_url(ifr.get("src") or "")
        for ctrl in data.get("candidate_controls") or []:
            ctrl["href"] = redact_url(ctrl.get("href") or "")
        info.update(data)
    except Exception as exc:
        info["error"] = str(exc)
    return info


def _extract_dom_snapshot(page: Page) -> dict[str, Any]:
    try:
        snap = page.evaluate(
            """() => {
                const headings = Array.from(document.querySelectorAll('h1, h2, h3')).map(h => ({
                    tag: h.tagName.toLowerCase(),
                    text: (h.textContent || '').trim().replace(/\\s+/g, ' ').slice(0, 200)
                })).filter(h => h.text);

                const links = Array.from(document.querySelectorAll('a[href]')).map(a => ({
                    text: (a.textContent || '').trim().replace(/\\s+/g, ' ').slice(0, 200),
                    href: a.getAttribute('href') || '',
                    className: (typeof a.className === 'string' ? a.className : '').slice(0, 120),
                    testId: a.getAttribute('data-testid') || '',
                    download: a.getAttribute('download') || ''
                })).filter(a => a.href);

                const navItems = Array.from(
                    document.querySelectorAll('nav li, aside li, nav button, aside button, [role="treeitem"], [role="listitem"], [data-testid*="lesson" i], [data-testid*="module" i], [data-testid*="content" i]')
                ).map(el => ({
                    tag: el.tagName.toLowerCase(),
                    text: (el.textContent || '').trim().replace(/\\s+/g, ' ').slice(0, 220),
                    ariaExpanded: el.getAttribute('aria-expanded'),
                    testId: el.getAttribute('data-testid') || '',
                    className: (typeof el.className === 'string' ? el.className : '').slice(0, 120),
                })).filter(x => x.text).slice(0, 250);

                const tabs = Array.from(document.querySelectorAll('[role="tab"], [role="tablist"] button')).map(t => ({
                    text: (t.textContent || '').trim().replace(/\\s+/g, ' ').slice(0, 100),
                    selected: t.getAttribute('aria-selected')
                })).filter(t => t.text);

                const embeddedState = {};
                const nextEl = document.querySelector('#__NEXT_DATA__');
                if (nextEl && nextEl.textContent) {
                    embeddedState.__NEXT_DATA__ = nextEl.textContent.slice(0, 200000);
                }
                if (window.__NUXT__) {
                    try { embeddedState.__NUXT__ = JSON.stringify(window.__NUXT__).slice(0, 100000); } catch {}
                }

                const bodyText = (document.body?.innerText || '').trim();
                return {
                    title: document.title || '',
                    headings: headings.slice(0, 60),
                    links: links.slice(0, 400),
                    nav_items: navItems,
                    tabs,
                    embedded_state_raw: embeddedState,
                    body_text_preview: bodyText.slice(0, 3000),
                    body_text_length: bodyText.length,
                };
            }"""
        )
    except PlaywrightError as exc:
        return {"error": str(exc)}

    for lk in snap.get("links") or []:
        lk["href"] = redact_url(lk.get("href") or "")

    embedded_parsed: dict[str, Any] = {}
    for k, raw in (snap.pop("embedded_state_raw", {}) or {}).items():
        try:
            embedded_parsed[k] = redact_sensitive_data(json.loads(raw))
        except Exception:
            embedded_parsed[k] = _redact_string(str(raw)[:2000])
    snap["embedded_state"] = embedded_parsed
    return snap


def _expand_collapsed_accordions(page: Page, limit: int = 30) -> int:
    clicked = 0
    try:
        loc = page.locator(
            'main button[aria-expanded="false"], nav button[aria-expanded="false"], '
            'aside button[aria-expanded="false"], [role="button"][aria-expanded="false"]'
        )
        total = min(loc.count(), limit)
        for i in range(total):
            try:
                btn = loc.nth(i)
                if btn.is_visible():
                    btn.click(timeout=1500)
                    page.wait_for_timeout(200)
                    clicked += 1
            except PlaywrightError:
                continue
    except PlaywrightError:
        pass
    return clicked


def _collect_candidate_lesson_links(dom_snap: dict[str, Any], base_url: str) -> list[dict[str, str]]:
    seen: set[str] = set()
    candidates: list[dict[str, str]] = []
    parsed_base = urlparse(base_url)
    base_host = (parsed_base.hostname or "").lower()

    for lk in dom_snap.get("links") or []:
        href = (lk.get("href") or "").strip()
        text = (lk.get("text") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:")):
            continue
        full = f"{parsed_base.scheme}://{parsed_base.netloc}{href}" if href.startswith("/") else href
        p = urlparse(full)
        host = (p.hostname or "").lower()
        if host != base_host and not (base_host and host.endswith(f".{base_host}")):
            continue
        lowered_path = (p.path or "").lower()
        if any(skip in lowered_path for skip in ("/login", "/logout", "/profile", "/account", "/purchases", "/support")):
            continue
        if full.rstrip("/") == base_url.rstrip("/"):
            continue
        norm = full.split("#")[0]
        if norm in seen:
            continue
        seen.add(norm)
        candidates.append({"title": text or norm, "url": norm})

    return candidates


def _is_attachment_candidate(link: dict[str, str]) -> bool:
    combined = f"{link.get('text', '')} {link.get('href', '')} {link.get('download', '')}".lower()
    return any(
        tok in combined
        for tok in (".pdf", ".docx", ".doc", ".pptx", ".xlsx", ".zip", ".rar", "attachment", "anexo", "material", "download", "baixar")
    )


def _recommend_adapter(report: dict[str, Any]) -> tuple[str, str]:
    has_hls = any(
        any(".m3u8" in (m.get("url") or "").lower() for m in (les.get("network") or {}).get("media_and_assets") or [])
        for les in report.get("sampled_lessons") or []
    )
    has_bearer_or_tree = bool(report.get("api_tree_candidates")) or len(
        (report.get("course_home_network") or {}).get("json_apis") or []
    ) >= 2
    if has_hls:
        return "spa-hls", "Detected HLS (.m3u8) streaming manifests and JSON SPA endpoints."
    if has_bearer_or_tree:
        return "rest-api", "Detected structured JSON API responses / module-lesson trees without HLS streaming."
    return "generic-dom", "Minimal or no structured JSON APIs observed; DOM-driven scraping fits best."


def inspect_url(
    url: str,
    *,
    profile: SourceProfile | None = None,
    headed: bool = False,
    max_lessons: int = 6,
    output_dir: Path | None = None,
) -> Path:
    """Inspect any URL (or profile) for JSON APIs, module trees, video players, and attachments."""
    target_url = (url or (profile.entry_url if profile else "")).strip()
    if not target_url:
        raise ValueError("Provide either a target URL or a --profile.")

    parsed_target = urlparse(target_url)
    base_url = f"{parsed_target.scheme}://{parsed_target.netloc}" if parsed_target.scheme else target_url
    effective_profile = profile or SourceProfile(
        name="inspect-session",
        adapter="generic-dom",
        base_url=base_url,
        entry_url=target_url,
        auth=AuthConfig(mode="dom", login_url=target_url),
    )

    if profile is not None:
        with open_browser(headless=not headed) as context:
            authed = is_authenticated(context, profile)
        if not authed:
            console.print("[yellow]Session is missing or expired. Launching interactive login...[/yellow]")
            if not run_interactive_login(profile):
                raise RuntimeError("Authentication did not complete.")
    else:
        # Probe anonymously first; if redirected to a login form, let the user sign in interactively
        needs_login = False
        with open_browser(headless=not headed) as context:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(target_url, wait_until="domcontentloaded", timeout=30_000)
            page.wait_for_timeout(1500)
            if page_has_login_form(page):
                needs_login = True
        if needs_login:
            console.print("[yellow]Login form detected. Opening visible browser for sign-in...[/yellow]")
            if not run_interactive_login(effective_profile):
                raise RuntimeError("Authentication did not complete.")

    debug_root = (output_dir or DEBUG_DIR).expanduser().resolve()
    debug_root.mkdir(parents=True, exist_ok=True)
    samples_dir = debug_root / "api_samples"
    if samples_dir.exists():
        shutil.rmtree(samples_dir, ignore_errors=True)
    samples_dir.mkdir(parents=True, exist_ok=True)

    bucket_records: dict[str, dict[str, list[dict[str, Any]]]] = {}
    current_bucket: dict[str, str] = {"name": "entry_page"}
    sample_seq = {"n": 0}
    target_host = (parsed_target.hostname or "").lower()

    def _ensure_bucket(name: str) -> dict[str, list[dict[str, Any]]]:
        if name not in bucket_records:
            bucket_records[name] = {"json_apis": [], "media_and_assets": []}
        return bucket_records[name]

    with open_browser(headless=not headed) as context:

        def _on_response(response: Response) -> None:
            rurl = response.url or ""
            parsed = urlparse(rurl)
            host = (parsed.hostname or "").lower()
            if not host or _is_ignored_analytics(host):
                return

            bname = current_bucket["name"]
            bucket = _ensure_bucket(bname)
            headers = response.headers or {}
            content_type = (headers.get("content-type") or "").lower()
            lowered_url = rurl.lower()
            red_url = redact_url(rurl)

            is_json = "application/json" in content_type or "+json" in content_type
            is_relevant_host = (
                host == target_host
                or (bool(target_host) and host.endswith(f".{target_host}"))
                or any(tok in lowered_url for tok in MEDIA_HINT_TOKENS)
            )

            if is_json and is_relevant_host:
                try:
                    raw_body = response.body()
                except Exception:
                    raw_body = b""
                byte_size = len(raw_body)
                shape: dict[str, Any] = {}
                sample_rel_path: str | None = None
                if raw_body and byte_size <= 1_048_576:
                    try:
                        text_body = raw_body.decode("utf-8", errors="replace").lstrip()
                        xssi = effective_profile.auth.xssi_prefix
                        if xssi and text_body.startswith(xssi):
                            text_body = text_body[len(xssi) :].lstrip()
                        parsed_json = json.loads(text_body)
                        shape = _describe_json_shape(parsed_json)
                        redacted_json = redact_sensitive_data(parsed_json)
                        sample_seq["n"] += 1
                        slug = _slug_for_filename(parsed.path.strip("/").replace("/", "-") or host)
                        sample_file = samples_dir / f"{sample_seq['n']:03d}-{bname}-{slug}.json"
                        sample_file.write_text(
                            json.dumps(redacted_json, indent=2, ensure_ascii=False),
                            encoding="utf-8",
                        )
                        sample_rel_path = str(sample_file.relative_to(debug_root))
                    except Exception:
                        shape = {"parse_error": True}

                bucket["json_apis"].append(
                    {
                        "url": red_url,
                        "status": response.status,
                        "content_type": content_type,
                        "byte_size": byte_size,
                        "shape": shape,
                        "sample_file": sample_rel_path,
                    }
                )

            if any(tok in lowered_url for tok in MEDIA_HINT_TOKENS) or any(
                mt in content_type for mt in ("mpegurl", "dash+xml", "vtt", "video/", "audio/", "application/pdf")
            ):
                entry: dict[str, Any] = {
                    "url": red_url,
                    "status": response.status,
                    "content_type": content_type,
                    "byte_size": None,
                }
                is_manifest_or_sub = any(ext in lowered_url for ext in MANIFEST_OR_SUB_EXTS) or any(
                    mt in content_type for mt in ("mpegurl", "dash+xml", "vtt")
                )
                if is_manifest_or_sub:
                    try:
                        raw_text = response.text()
                        entry["byte_size"] = len(raw_text.encode("utf-8", errors="replace"))
                        entry["preview_lines"] = [redact_url(line) for line in raw_text.splitlines()[:50]]
                        upper_body = raw_text.upper()
                        entry["has_ext_x_key"] = "#EXT-X-KEY" in upper_body
                        entry["has_widevine_uuid"] = "EDEF8BA9-79D6-4ACE-A3C8-27DCD51D21ED" in upper_body
                        entry["has_subtitles_tag"] = "#EXT-X-MEDIA:TYPE=SUBTITLES" in upper_body
                        entry["has_audio_tag"] = "#EXT-X-MEDIA:TYPE=AUDIO" in upper_body
                    except Exception:
                        pass
                bucket["media_and_assets"].append(entry)

        page = context.pages[0] if context.pages else context.new_page()
        page.on("response", _on_response)

        console.print(f"[bold cyan]Phase A:[/bold cyan] Loading entry page {target_url}...")
        page.goto(target_url, wait_until="domcontentloaded", timeout=35_000)
        try:
            page.wait_for_load_state("networkidle", timeout=10_000)
        except Exception:
            pass
        page.wait_for_timeout(3500)

        expanded_count = _expand_collapsed_accordions(page, limit=30)
        if expanded_count > 0:
            page.wait_for_timeout(1200)

        home_dom = _extract_dom_snapshot(page)
        home_final_url = redact_url(page.url or target_url)
        save_session_cookies(context)

        api_tree_candidates: list[dict[str, Any]] = []
        for api_rec in _ensure_bucket("entry_page")["json_apis"]:
            sf = api_rec.get("sample_file")
            if not sf:
                continue
            try:
                sample_data = json.loads((debug_root / sf).read_text(encoding="utf-8"))
                api_tree_candidates.extend(_extract_tree_candidates(sample_data, sf))
            except Exception:
                continue

        lesson_links = _collect_candidate_lesson_links(home_dom, page.url or target_url)
        console.print(
            f"[bold cyan]Phase B:[/bold cyan] Found {len(lesson_links)} candidate link(s) in DOM; "
            f"sampling up to {max_lessons}..."
        )

        sampled_lessons: list[dict[str, Any]] = []
        if lesson_links:
            if len(lesson_links) > max_lessons:
                step = len(lesson_links) / max_lessons
                chosen = [lesson_links[int(i * step)] for i in range(max_lessons)]
            else:
                chosen = lesson_links[:max_lessons]

            for idx, cand in enumerate(chosen, start=1):
                bname = f"sample_{idx:02d}"
                current_bucket["name"] = bname
                console.print(f"  [cyan]Sample {idx}/{len(chosen)}:[/cyan] {cand['title'][:70]}")
                try:
                    page.goto(cand["url"], wait_until="domcontentloaded", timeout=35_000)
                    try:
                        page.wait_for_load_state("networkidle", timeout=10_000)
                    except Exception:
                        pass
                    page.wait_for_timeout(4500)
                except PlaywrightError as exc:
                    sampled_lessons.append({"title": cand["title"], "url": redact_url(cand["url"]), "error": str(exc)})
                    continue

                dom_snap = _extract_dom_snapshot(page)
                frames_info = [_inspect_frame_elements(f) for f in page.frames]
                attachments = [lk for lk in (dom_snap.get("links") or []) if _is_attachment_candidate(lk)]

                sampled_lessons.append(
                    {
                        "bucket": bname,
                        "title": cand["title"],
                        "requested_url": redact_url(cand["url"]),
                        "final_url": redact_url(page.url or ""),
                        "headings": dom_snap.get("headings", [])[:15],
                        "tabs": dom_snap.get("tabs", []),
                        "frames_count": len(frames_info),
                        "frames": frames_info,
                        "attachment_links": attachments[:30],
                        "body_text_preview": dom_snap.get("body_text_preview", "")[:1500],
                        "network": _ensure_bucket(bname),
                    }
                )
        else:
            console.print("  [yellow]No direct <a href> lesson links found; probing clickable navigation items...[/yellow]")
            clickable_items = page.locator(
                'nav button, aside button, [role="treeitem"], [data-testid*="lesson" i], [data-testid*="content" i]'
            )
            clicked_idx = 0
            seen_texts: set[str] = set()
            total_btns = min(clickable_items.count(), 40)
            for i in range(total_btns):
                if clicked_idx >= max_lessons:
                    break
                try:
                    el = clickable_items.nth(i)
                    if not el.is_visible():
                        continue
                    label = (el.inner_text() or "").strip().replace("\n", " ")
                    if not label or len(label) < 4 or label in seen_texts:
                        continue
                    seen_texts.add(label)
                    clicked_idx += 1
                    bname = f"sample_{clicked_idx:02d}"
                    current_bucket["name"] = bname
                    console.print(f"  [cyan]Clickable item {clicked_idx}/{max_lessons}:[/cyan] {label[:70]}")
                    el.click(timeout=3000)
                    page.wait_for_timeout(3500)

                    dom_snap = _extract_dom_snapshot(page)
                    frames_info = [_inspect_frame_elements(f) for f in page.frames]
                    attachments = [lk for lk in (dom_snap.get("links") or []) if _is_attachment_candidate(lk)]
                    sampled_lessons.append(
                        {
                            "bucket": bname,
                            "title": label,
                            "final_url": redact_url(page.url or ""),
                            "headings": dom_snap.get("headings", [])[:15],
                            "tabs": dom_snap.get("tabs", []),
                            "frames_count": len(frames_info),
                            "frames": frames_info,
                            "attachment_links": attachments[:30],
                            "body_text_preview": dom_snap.get("body_text_preview", "")[:1500],
                            "network": _ensure_bucket(bname),
                        }
                    )
                except PlaywrightError:
                    continue

        save_session_cookies(context)

        report: dict[str, Any] = {
            "target_url": redact_url(target_url),
            "home_final_url": home_final_url,
            "accordions_expanded": expanded_count,
            "entry_page_dom": home_dom,
            "course_home_network": _ensure_bucket("entry_page"),
            "api_tree_candidates": api_tree_candidates,
            "candidate_lesson_links_count": len(lesson_links),
            "candidate_lesson_links": lesson_links[:100],
            "sampled_lessons": sampled_lessons,
        }
        rec_adapter, rec_reason = _recommend_adapter(report)
        report["recommended_adapter"] = {"adapter": rec_adapter, "reason": rec_reason}

        report_path = debug_root / "inspect_report.json"
        report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    console.print(f"\n[bold green]Inspection report saved to:[/bold green] {report_path}")

    api_table = Table(title="Captured JSON APIs (Entry Page)")
    api_table.add_column("Status", justify="right")
    api_table.add_column("Bytes", justify="right")
    api_table.add_column("URL")
    api_table.add_column("Sample")
    for rec in report["course_home_network"]["json_apis"][:25]:
        api_table.add_row(
            str(rec.get("status")),
            str(rec.get("byte_size")),
            str(rec.get("url"))[:90],
            str(rec.get("sample_file") or "-"),
        )
    console.print(api_table)

    sample_table = Table(title="Sampled Pages / Lessons")
    sample_table.add_column("#", justify="right")
    sample_table.add_column("Title")
    sample_table.add_column("Frames", justify="right")
    sample_table.add_column("Videos", justify="right")
    sample_table.add_column("Media/Subs", justify="right")
    sample_table.add_column("Attachments", justify="right")
    for idx, les in enumerate(sampled_lessons, start=1):
        vid_count = sum(len(f.get("videos") or []) for f in (les.get("frames") or []))
        media_count = len((les.get("network") or {}).get("media_and_assets") or [])
        att_count = len(les.get("attachment_links") or [])
        sample_table.add_row(
            str(idx),
            str(les.get("title") or "")[:50],
            str(les.get("frames_count", 0)),
            str(vid_count),
            str(media_count),
            str(att_count),
        )
    console.print(sample_table)

    console.print(
        f"\n[bold cyan]Recommended adapter:[/bold cyan] [bold green]{rec_adapter}[/bold green] — {rec_reason}\n"
        f"[dim]Generate a starter profile with: studious-scraper init-profile {rec_adapter if rec_adapter != 'rest-api' else 'rest-lms'} -o profile.toml[/dim]"
    )
    return report_path
