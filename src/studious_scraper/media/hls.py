"""HLS manifest parsing, WebVTT subtitle extraction, and MP4 remuxing via ffmpeg."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx
from playwright.sync_api import Page, Response
from playwright.sync_api import Error as PlaywrightError

from ..browser import DEFAULT_USER_AGENT
from ..extractors import cues_to_paragraphs, parse_webvtt_segments

_BANDWIDTH_RE = re.compile(r"BANDWIDTH=(\d+)", re.IGNORECASE)
_RESOLUTION_RE = re.compile(r"RESOLUTION=(\d+)x(\d+)", re.IGNORECASE)
_ATTR_LANGUAGE_RE = re.compile(r'LANGUAGE="([^"]+)"', re.IGNORECASE)
_ATTR_URI_RE = re.compile(r'URI="([^"]+)"', re.IGNORECASE)


def select_best_hls_variant(master_url: str, master_text: str) -> tuple[str, str]:
    """Select the highest-bandwidth/resolution variant playlist from an HLS master manifest."""
    lines = [ln.strip() for ln in (master_text or "").splitlines()]
    candidates: list[tuple[int, int, str, str]] = []

    for idx, line in enumerate(lines):
        if not line.upper().startswith("#EXT-X-STREAM-INF:"):
            continue
        bw_m = _BANDWIDTH_RE.search(line)
        res_m = _RESOLUTION_RE.search(line)
        bandwidth = int(bw_m.group(1)) if bw_m else 0
        if res_m:
            w, h = int(res_m.group(1)), int(res_m.group(2))
            pixels = w * h
            res_label = f"{w}x{h}"
        else:
            pixels = 0
            res_label = f"bw-{bandwidth}" if bandwidth else "unknown"

        uri: str | None = None
        for j in range(idx + 1, len(lines)):
            nxt = lines[j]
            if not nxt or nxt.startswith("#"):
                continue
            uri = nxt
            break
        if uri:
            candidates.append((bandwidth, pixels, urljoin(master_url, uri), res_label))

    if not candidates:
        return master_url, "master"

    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    _, _, best_url, best_res = candidates[0]
    return best_url, best_res


def select_hls_subtitle_playlist(
    master_url: str,
    master_text: str,
    preferred_lang: str = "auto",
) -> tuple[str | None, str]:
    """Select the preferred subtitle playlist URI from an HLS master manifest."""
    pref = (preferred_lang or "").strip().lower()
    subtitles: list[tuple[str, str]] = []

    for line in (master_text or "").splitlines():
        stripped = line.strip()
        if not stripped.upper().startswith("#EXT-X-MEDIA:") or "TYPE=SUBTITLES" not in stripped.upper():
            continue
        uri_m = _ATTR_URI_RE.search(stripped)
        if not uri_m:
            continue
        lang_m = _ATTR_LANGUAGE_RE.search(stripped)
        lang = (lang_m.group(1) if lang_m else "").strip()
        subtitles.append((urljoin(master_url, uri_m.group(1)), lang))

    if not subtitles:
        return None, ""

    if pref and pref != "auto":
        for sub_url, lang in subtitles:
            if lang.lower().startswith(pref):
                return sub_url, lang

    return subtitles[0]


def parse_media_playlist_segments(playlist_url: str, playlist_text: str) -> list[str]:
    """Extract ordered segment URLs from an HLS media or subtitle playlist."""
    segments: list[str] = []
    for line in (playlist_text or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        segments.append(urljoin(playlist_url, stripped))
    return segments


def capture_lesson_hls(
    page: Page,
    target_url: str,
    *,
    expected_media_code: str | None = None,
    url_hint: str = "",
    timeout_ms: int = 25_000,
    navigate: bool = True,
) -> tuple[str | None, str | None]:
    """Observe network traffic on a lesson page and capture its HLS master playlist (.m3u8)."""
    matched: dict[str, str | None] = {"url": None, "text": None}
    fallback: dict[str, str | None] = {"url": None, "text": None}
    hint_lower = url_hint.strip().lower()

    def _on_response(resp: Response) -> None:
        url = resp.url or ""
        lowered = url.lower()
        if ".m3u8" not in lowered or not resp.ok:
            return
        try:
            body = resp.text()
        except Exception:
            return
        if "#EXT-X-STREAM-INF" not in body.upper():
            return

        if expected_media_code and expected_media_code.lower() in lowered:
            if not matched["url"]:
                matched["url"] = url
                matched["text"] = body
        elif (hint_lower and hint_lower in lowered) or not fallback["url"]:
            if not fallback["url"]:
                fallback["url"] = url
                fallback["text"] = body

    page.on("response", _on_response)
    try:
        if navigate:
            page.goto(target_url, wait_until="domcontentloaded", timeout=35_000)
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        while time.monotonic() < deadline:
            if matched["url"] and matched["text"]:
                return matched["url"], matched["text"]
            if not expected_media_code and fallback["url"] and fallback["text"]:
                return fallback["url"], fallback["text"]
            try:
                page.wait_for_timeout(300)
            except PlaywrightError:
                break
        if matched["url"] and matched["text"]:
            return matched["url"], matched["text"]
        if fallback["url"] and fallback["text"]:
            return fallback["url"], fallback["text"]
        return None, None
    finally:
        try:
            page.remove_listener("response", _on_response)
        except Exception:
            pass


def _fetch_text_with_retry(client: httpx.Client, url: str, retries: int = 2) -> str:
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            resp = client.get(url)
            if resp.status_code == 200:
                return resp.text
            last_exc = RuntimeError(f"HTTP {resp.status_code} fetching {url.split('?')[0]}")
        except Exception as exc:
            last_exc = exc
        if attempt < retries:
            time.sleep(0.4 * (attempt + 1))
    raise RuntimeError(str(last_exc) if last_exc else f"Failed to fetch {url.split('?')[0]}")


def _build_request_headers(headers: dict[str, str] | None) -> dict[str, str]:
    merged = {"User-Agent": DEFAULT_USER_AGENT}
    if headers:
        merged.update(headers)
    return merged


def download_hls_subtitles(
    master_url: str,
    master_text: str,
    *,
    headers: dict[str, str] | None = None,
    preferred_lang: str = "auto",
) -> tuple[str | None, str | None]:
    """Download WebVTT subtitle segments from an HLS master playlist and format into paragraphs."""
    sub_url, lang = select_hls_subtitle_playlist(master_url, master_text, preferred_lang=preferred_lang)
    if not sub_url:
        return None, None

    req_headers = _build_request_headers(headers)
    with httpx.Client(headers=req_headers, follow_redirects=True, timeout=30.0) as client:
        sub_playlist_text = _fetch_text_with_retry(client, sub_url)
        seg_urls = parse_media_playlist_segments(sub_url, sub_playlist_text)
        if not seg_urls:
            return None, None

        with ThreadPoolExecutor(max_workers=8) as pool:
            vtt_texts = list(pool.map(lambda u: _fetch_text_with_retry(client, u), seg_urls))

    cues = parse_webvtt_segments(vtt_texts)
    formatted = cues_to_paragraphs(cues)
    if not formatted.strip():
        return None, None
    return formatted, (lang or preferred_lang)


def _format_ffmpeg_headers(headers: dict[str, str]) -> str:
    return "".join(f"{k}: {v}\r\n" for k, v in headers.items())


def _probe_mp4(file_path: Path) -> tuple[float, int]:
    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin:
        raise RuntimeError("Binary 'ffprobe' not found on PATH.")
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-show_entries",
        "format=duration,size",
        "-of",
        "json",
        str(file_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed for {file_path.name}: {proc.stderr.strip()[:300]}")
    data = json.loads(proc.stdout or "{}")
    fmt = data.get("format") or {}
    duration = float(fmt.get("duration") or 0.0)
    size = int(fmt.get("size") or file_path.stat().st_size)
    return duration, size


def download_hls_video(
    master_url: str,
    master_text: str,
    dest_mp4: Path,
    *,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Download and remux the highest-quality HLS variant into an MP4 atomically via ffmpeg."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise RuntimeError("Binary 'ffmpeg' not found on PATH.")

    variant_url, res_label = select_best_hls_variant(master_url, master_text)
    dest_mp4.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_mp4.with_name(f"{dest_mp4.stem}.part.mp4")
    part_path.unlink(missing_ok=True)

    req_headers = _build_request_headers(headers)
    hdrs_str = _format_ffmpeg_headers(req_headers)
    base_cmd = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-headers",
        hdrs_str,
        "-i",
        variant_url,
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-c",
        "copy",
    ]
    cmd_with_bsf = [*base_cmd, "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart", str(part_path)]
    cmd_plain = [*base_cmd, "-movflags", "+faststart", str(part_path)]

    try:
        proc = subprocess.run(cmd_with_bsf, capture_output=True, text=True)
        if proc.returncode != 0:
            part_path.unlink(missing_ok=True)
            proc = subprocess.run(cmd_plain, capture_output=True, text=True)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()[-400:]
            raise RuntimeError(f"ffmpeg failed downloading video ({res_label}): {err}")

        if not part_path.exists() or part_path.stat().st_size <= 10_240:
            raise RuntimeError(f"Generated MP4 file is invalid or too small: {part_path.name}")

        duration_s, size_bytes = _probe_mp4(part_path)
        if size_bytes <= 10_240 or duration_s <= 1.0:
            raise RuntimeError(f"ffprobe validation failed (size={size_bytes}, duration={duration_s:.2f}s).")

        part_path.replace(dest_mp4)
        return {
            "file": dest_mp4.name,
            "size_bytes": size_bytes,
            "duration_s": round(duration_s, 1),
            "resolution": res_label,
        }
    except Exception:
        part_path.unlink(missing_ok=True)
        raise
