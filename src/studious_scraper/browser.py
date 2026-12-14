"""Persistent Playwright browser context, profile-driven authentication, and manual intervention helpers."""

from __future__ import annotations

import json
import shutil
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlparse

from playwright.sync_api import BrowserContext, Download, Page, Playwright, sync_playwright
from playwright.sync_api import Error as PlaywrightError
from rich.console import Console

from .config import AUTH_DIR, COOKIES_FILE
from .profile import AuthConfig, SourceProfile, resolve_endpoint

console = Console()

HEADED_CHROMIUM_ARGS = [
    "--ozone-platform-hint=auto",
    "--disable-blink-features=AutomationControlled",
]
HEADLESS_CHROMIUM_ARGS = [
    "--disable-blink-features=AutomationControlled",
]
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def strip_xssi_prefix(text: str, prefix: str = "") -> Any:
    """Parse JSON while optionally stripping a leading XSSI protection prefix (e.g. 'while(1);')."""
    cleaned = text.lstrip()
    if prefix and cleaned.startswith(prefix):
        cleaned = cleaned[len(prefix) :].lstrip()
    return json.loads(cleaned)


def _ensure_auth_dir() -> Path:
    AUTH_DIR.mkdir(parents=True, exist_ok=True)
    return AUTH_DIR


def save_session_cookies(context: BrowserContext) -> None:
    """Persist browser context cookies (including session cookies) to COOKIES_FILE."""
    try:
        cookies = context.cookies()
        COOKIES_FILE.parent.mkdir(parents=True, exist_ok=True)
        COOKIES_FILE.write_text(json.dumps(cookies, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _restore_session_cookies(context: BrowserContext) -> None:
    if not COOKIES_FILE.exists():
        return
    try:
        cookies = json.loads(COOKIES_FILE.read_text(encoding="utf-8"))
    except Exception:
        return
    if not isinstance(cookies, list):
        return
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        try:
            context.add_cookies([cookie])  # type: ignore[arg-type]
        except Exception:
            continue


def _launch_persistent(
    pw: Playwright,
    *,
    headless: bool,
    downloads_path: Path | None = None,
) -> BrowserContext:
    user_data_dir = _ensure_auth_dir()
    kwargs: dict[str, Any] = {
        "user_data_dir": str(user_data_dir),
        "headless": headless,
        "accept_downloads": True,
        "viewport": {"width": 1440, "height": 900},
        "user_agent": DEFAULT_USER_AGENT,
        "args": HEADLESS_CHROMIUM_ARGS if headless else HEADED_CHROMIUM_ARGS,
    }
    if downloads_path is not None:
        downloads_path.mkdir(parents=True, exist_ok=True)
        kwargs["downloads_path"] = str(downloads_path)
    context = pw.chromium.launch_persistent_context(**kwargs)
    _restore_session_cookies(context)
    return context


@contextmanager
def open_browser(
    *,
    headless: bool = True,
    downloads_path: Path | None = None,
) -> Iterator[BrowserContext]:
    """Open the persistent Chromium browser context and close it cleanly on exit."""
    with sync_playwright() as pw:
        context = _launch_persistent(pw, headless=headless, downloads_path=downloads_path)
        try:
            yield context
        finally:
            context.close()


def is_login_url(url: str, auth_cfg: AuthConfig) -> bool:
    """Return True if URL matches known SSO, OAuth, or login path patterns."""
    if not url:
        return False
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    for pattern in auth_cfg.login_host_patterns:
        pat = pattern.lower().lstrip(".")
        if host == pat or host.endswith(f".{pat}") or pat in host:
            return True
    lowered_path = (parsed.path or "").lower()
    return any(tok.lower() in lowered_path for tok in auth_cfg.login_path_tokens)


def is_authenticated_url(url: str, base_url: str, auth_cfg: AuthConfig) -> bool:
    """Return True when URL points inside the authenticated target domain and is not a login route."""
    if not url or is_login_url(url, auth_cfg):
        return False
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"}:
        return False
    host = (parsed.hostname or "").lower()
    base_host = (urlparse(base_url).hostname or "").lower()

    if auth_cfg.authenticated_host_patterns:
        host_ok = any(
            host == pat.lower() or host.endswith(f".{pat.lower()}") or pat.lower() in host
            for pat in auth_cfg.authenticated_host_patterns
        )
    else:
        host_ok = host == base_host or (bool(base_host) and host.endswith(f".{base_host}"))

    if not host_ok:
        return False

    if auth_cfg.authenticated_path_patterns:
        lowered_path = (parsed.path or "").lower()
        return any(pat.lower() in lowered_path for pat in auth_cfg.authenticated_path_patterns)
    return True


def page_has_login_form(page: Page) -> bool:
    """Inspect DOM and open shadow roots for visible password inputs, login forms, or sign-in prompts."""
    try:
        return bool(
            page.evaluate(
                """() => {
                    const isVisible = (el) => {
                        if (!el) return false;
                        const style = window.getComputedStyle(el);
                        if (!style || style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') {
                            return false;
                        }
                        const rect = el.getBoundingClientRect();
                        return rect.width > 0 && rect.height > 0;
                    };

                    const roots = [document];
                    const visited = new Set([document]);
                    const queue = [document];
                    while (queue.length > 0 && roots.length < 40) {
                        const root = queue.shift();
                        const all = root.querySelectorAll ? root.querySelectorAll('*') : [];
                        for (const el of all) {
                            if (el.shadowRoot && !visited.has(el.shadowRoot)) {
                                visited.add(el.shadowRoot);
                                roots.push(el.shadowRoot);
                                queue.push(el.shadowRoot);
                            }
                        }
                    }

                    for (const root of roots) {
                        const pwInputs = root.querySelectorAll('input[type="password"]');
                        for (const inp of pwInputs) {
                            if (isVisible(inp)) return true;
                        }

                        const forms = root.querySelectorAll('form');
                        for (const form of forms) {
                            if (!isVisible(form)) continue;
                            const action = (form.getAttribute('action') || '').toLowerCase();
                            const text = (form.innerText || '').toLowerCase();
                            if (
                                action.includes('login') ||
                                action.includes('sso') ||
                                action.includes('auth') ||
                                (form.querySelector('input[type="email"], input[name*="email" i], input[name*="user" i]') &&
                                 (text.includes('sign in') || text.includes('log in') || text.includes('login') ||
                                  text.includes('entrar') || text.includes('continue') || text.includes('continuar')))
                            ) {
                                return true;
                            }
                        }
                    }

                    const hasAppNav = Boolean(
                        document.querySelector('nav, aside, [data-testid*="module" i], [data-testid*="lesson" i], a[href*="/courses/"], a[href*="/lesson"]')
                    );
                    if (!hasAppNav) {
                        const headings = document.querySelectorAll('h1, h2, h3, [role="heading"]');
                        for (const h of headings) {
                            if (!isVisible(h)) continue;
                            const txt = (h.textContent || '').trim().toLowerCase();
                            if (txt === 'sign in' || txt === 'log in' || txt === 'entrar' || txt === 'fazer login') {
                                return true;
                            }
                        }
                    }
                    return false;
                }"""
            )
        )
    except PlaywrightError:
        return False


def _page_has_authenticated_shell(page: Page, profile: SourceProfile) -> bool:
    """Return True if the page is on an authenticated URL, lacks login forms, and shows populated content."""
    try:
        current_url = page.url or ""
        if not current_url or current_url == "about:blank":
            current_url = page.evaluate("() => window.location.href") or current_url
    except PlaywrightError:
        return False

    if not is_authenticated_url(current_url, profile.base_url, profile.auth):
        return False
    if page_has_login_form(page):
        return False

    if profile.auth.shell_selectors:
        try:
            selector = ", ".join(profile.auth.shell_selectors)
            if page.locator(selector).count() > 0:
                return True
        except PlaywrightError:
            pass

    try:
        return bool(
            page.evaluate(
                """(minLen) => {
                    if (document.readyState !== 'complete' && document.readyState !== 'interactive') {
                        return false;
                    }
                    const textLen = (document.body?.innerText || '').trim().length;
                    return textLen >= minLen;
                }""",
                profile.auth.min_body_text_length,
            )
        )
    except PlaywrightError:
        return False


def probe_auth_endpoint(context: BrowserContext, profile: SourceProfile) -> dict[str, Any] | None:
    """Query the configured auth probe REST endpoint using the browser session cookies/headers."""
    if not profile.auth.probe_endpoint:
        return None
    url = resolve_endpoint(profile.base_url, profile.auth.probe_endpoint)
    try:
        resp = context.request.get(url, headers=profile.auth.static_headers or None, timeout=15_000)
        if not resp.ok:
            return None
        data = strip_xssi_prefix(resp.text(), profile.auth.xssi_prefix)
        if isinstance(data, dict) and data:
            return data
        if isinstance(data, list) and data:
            return {"items": data}
    except Exception:
        pass
    return None


def is_authenticated(context: BrowserContext, profile: SourceProfile) -> bool:
    """Verify whether the persistent browser context holds an active session for profile."""
    if profile.auth.mode == "none":
        return True

    if profile.auth.mode == "probe" and probe_auth_endpoint(context, profile) is not None:
        return True

    page = context.pages[0] if context.pages else context.new_page()
    try:
        page.goto(profile.effective_login_url, wait_until="domcontentloaded", timeout=25_000)
    except Exception:
        return False

    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        try:
            current_url = page.url or ""
        except PlaywrightError:
            return False

        if is_login_url(current_url, profile.auth):
            return False

        if profile.auth.mode == "probe" and probe_auth_endpoint(context, profile) is not None:
            save_session_cookies(context)
            return True

        if _page_has_authenticated_shell(page, profile):
            try:
                page.wait_for_timeout(1200)
            except PlaywrightError:
                return False
            if is_login_url(page.url or "", profile.auth):
                return False
            if _page_has_authenticated_shell(page, profile):
                save_session_cookies(context)
                return True

        try:
            page.wait_for_timeout(500)
        except PlaywrightError:
            return False

    return False


def run_interactive_login(profile: SourceProfile, timeout_s: int = 300) -> bool:
    """Open visible Chromium at the source login/entry URL and wait until authentication succeeds."""
    target_url = profile.effective_login_url
    console.print(
        f"[bold cyan]Opening visible browser for login at {target_url}...[/bold cyan]\n"
        "[dim]Complete sign-in normally (including SSO, MFA, or CAPTCHA if prompted). "
        f"The window will close automatically once an authenticated session is detected (timeout: {timeout_s}s).[/dim]"
    )
    sys.stdout.flush()

    with open_browser(headless=False) as context:
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(target_url, wait_until="domcontentloaded", timeout=30_000)

        last_logged_loc = ""
        last_probe_check = 0.0
        consecutive_hits: dict[int, int] = {}
        deadline = time.monotonic() + timeout_s

        while time.monotonic() < deadline:
            pages = list(context.pages)
            if not pages:
                console.print("[yellow]Browser closed before authentication completed.[/yellow]")
                sys.stdout.flush()
                return False

            for current_page in pages:
                try:
                    current_url = current_page.url
                    if not current_url or current_url == "about:blank":
                        current_url = current_page.evaluate("() => window.location.href") or current_url
                except PlaywrightError:
                    continue

                parsed = urlparse(current_url)
                loc_label = f"{parsed.netloc}{parsed.path}"
                if loc_label and loc_label != last_logged_loc:
                    last_logged_loc = loc_label
                    console.print(f"[dim]Navigation detected: {loc_label}[/dim]")
                    sys.stdout.flush()

                if profile.auth.mode == "probe" and is_authenticated_url(current_url, profile.base_url, profile.auth):
                    user = probe_auth_endpoint(context, profile)
                    if user is not None:
                        save_session_cookies(context)
                        try:
                            current_page.wait_for_timeout(1000)
                        except PlaywrightError:
                            pass
                        save_session_cookies(context)
                        label = user.get("name") or user.get("short_name") or user.get("email") or user.get("id") or "user"
                        console.print(f"[bold green]Authenticated successfully as:[/bold green] {label}")
                        sys.stdout.flush()
                        return True

                page_key = id(current_page)
                if _page_has_authenticated_shell(current_page, profile):
                    hits = consecutive_hits.get(page_key, 0) + 1
                    consecutive_hits[page_key] = hits
                    if hits >= 2:
                        try:
                            current_page.wait_for_timeout(1200)
                        except PlaywrightError:
                            pass
                        save_session_cookies(context)
                        console.print(f"[bold green]Authenticated session detected at:[/bold green] {current_url}")
                        sys.stdout.flush()
                        return True
                else:
                    consecutive_hits[page_key] = 0

            now = time.monotonic()
            if profile.auth.mode == "probe" and now - last_probe_check >= 3.0:
                last_probe_check = now
                user = probe_auth_endpoint(context, profile)
                if user is not None:
                    save_session_cookies(context)
                    label = user.get("name") or user.get("short_name") or user.get("email") or user.get("id") or "user"
                    console.print(f"[bold green]Authenticated successfully as:[/bold green] {label}")
                    sys.stdout.flush()
                    return True

            try:
                pages[0].wait_for_timeout(1500)
            except PlaywrightError:
                pass

    console.print("[bold red]Timed out waiting for authentication.[/bold red]")
    sys.stdout.flush()
    return False


def ensure_authenticated(profile: SourceProfile, *, headed: bool = False) -> None:
    """Verify an active session for profile, launching interactive login if needed."""
    if profile.auth.mode == "none":
        return

    with open_browser(headless=not headed) as context:
        if is_authenticated(context, profile):
            save_session_cookies(context)
            return

    console.print("[yellow]Session is missing or expired. Opening browser for interactive login...[/yellow]")
    if not run_interactive_login(profile):
        raise RuntimeError(f"Authentication did not complete for source '{profile.name}'.")


def _has_youtube_auth_cookies(context: BrowserContext) -> bool:
    """Return True if persistent context holds authenticated YouTube/Google cookies."""
    try:
        cookies = context.cookies(["https://www.youtube.com", "https://accounts.google.com"])
    except Exception:
        return False
    for c in cookies:
        name = str(c.get("name") or "")
        value = str(c.get("value") or "").strip()
        domain = str(c.get("domain") or "").lower()
        if not value:
            continue
        if name in {"SAPISID", "__Secure-3PAPISID", "__Secure-1PAPISID"} and (
            "youtube.com" in domain or "google.com" in domain
        ):
            return True
    return False


def run_youtube_login(timeout_s: int = 300) -> bool:
    """Open visible Chromium on YouTube so the user can sign in and persist cookies for embedded videos."""
    console.print(
        "[bold cyan]Opening visible browser at https://www.youtube.com for login...[/bold cyan]\n"
        "[dim]Sign in to your YouTube account if private/age-gated embedded videos require it. "
        f"The window will close automatically once cookies are saved (timeout: {timeout_s}s).[/dim]"
    )

    with open_browser(headless=False) as context:
        page = context.pages[0] if context.pages else context.new_page()
        page.goto("https://www.youtube.com", wait_until="domcontentloaded", timeout=30_000)
        if _has_youtube_auth_cookies(context):
            save_session_cookies(context)
            console.print("[bold green]YouTube session is already connected in this profile.[/bold green]")
            return True

        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            pages = list(context.pages)
            if not pages:
                console.print("[yellow]Browser closed before YouTube login completed.[/yellow]")
                return False

            if _has_youtube_auth_cookies(context):
                try:
                    pages[0].wait_for_timeout(1500)
                except PlaywrightError:
                    pass
                save_session_cookies(context)
                console.print("[bold green]YouTube session connected and saved.[/bold green]")
                return True

            try:
                pages[0].wait_for_timeout(1000)
            except PlaywrightError:
                pass

    console.print("[bold red]Timed out waiting for YouTube login.[/bold red]")
    return False


def intervene_for_video(
    url: str,
    reason: str,
    target_path: Path,
    *,
    expected_count: int = 1,
    video_labels: list[str] | None = None,
    timeout_s: int = 300,
) -> tuple[str, list[Path]]:
    """Open visible Chromium on a video page so the user can download transcripts/videos or close to skip.

    Returns ('downloaded', paths), ('partial', paths), ('skipped_by_user', []), or ('timeout', paths).
    Caller MUST have closed any active persistent BrowserContext before calling this function.
    """
    labels_hint = f" ({', '.join(video_labels)})" if video_labels else ""
    console.print(
        f"\n[bold yellow]Manual intervention needed ({expected_count} video(s){labels_hint}):[/bold yellow] {reason}\n"
        f"[cyan]URL:[/cyan] {url}\n"
        "[dim]A visible Chromium window will open. Download the transcript file (or the video file itself, "
        "which will be transcribed locally) — each download is captured automatically. "
        "Close the window or tab to finish or skip.[/dim]"
    )

    tmp_download_dir = target_path.parent / ".tmp_downloads"
    tmp_download_dir.mkdir(parents=True, exist_ok=True)
    captured_paths: list[Path] = []

    with open_browser(headless=False, downloads_path=tmp_download_dir) as context:
        page: Page = context.pages[0] if context.pages else context.new_page()
        closed_flag = {"closed": False}

        def _on_close(_: object = None) -> None:
            closed_flag["closed"] = True

        def _on_download(download: Download) -> None:
            idx = len(captured_paths) + 1
            suggested = download.suggested_filename or f"download-{idx:02d}.txt"
            ext = Path(suggested).suffix or ".txt"
            dest = target_path.with_name(f"{target_path.stem}-{idx:02d}{ext}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            download.save_as(str(dest))
            captured_paths.append(dest)
            console.print(
                f"[bold green]Captured download {len(captured_paths)}/{expected_count}:[/bold green] {dest.name}"
            )

        page.on("close", _on_close)
        page.on("download", _on_download)
        context.on("page", lambda p: p.on("download", _on_download))

        page.goto(url, wait_until="domcontentloaded", timeout=30_000)

        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if len(captured_paths) >= expected_count:
                page.wait_for_timeout(1000)
                save_session_cookies(context)
                shutil.rmtree(tmp_download_dir, ignore_errors=True)
                return "downloaded", captured_paths

            if closed_flag["closed"] or not context.pages:
                shutil.rmtree(tmp_download_dir, ignore_errors=True)
                if captured_paths:
                    console.print(
                        f"[yellow]Window closed with {len(captured_paths)}/{expected_count} download(s) captured.[/yellow]"
                    )
                    return "partial", captured_paths
                console.print("[yellow]Window closed by user — marking video as skipped.[/yellow]")
                return "skipped_by_user", []

            try:
                page.wait_for_timeout(500)
            except PlaywrightError:
                shutil.rmtree(tmp_download_dir, ignore_errors=True)
                return ("partial", captured_paths) if captured_paths else ("skipped_by_user", [])

    shutil.rmtree(tmp_download_dir, ignore_errors=True)
    console.print("[red]Timed out waiting for manual video intervention.[/red]")
    return "timeout", captured_paths
