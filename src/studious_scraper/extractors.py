"""Slugification, HTML-to-Markdown conversion, WebVTT parsing, transcript formatting, and attachment text extraction."""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pymupdf
from bs4 import BeautifulSoup
from docx import Document
from markdownify import markdownify as md
from pptx import Presentation

SUPPORTED_EXTRACT_EXTS = {".pdf", ".pptx", ".docx", ".txt", ".csv", ".md"}

_VTT_TIMESTAMP_RE = re.compile(
    r"^(?:(\d{1,3}):)?(\d{2}):(\d{2})[.,](\d{3})\s*-->\s*(?:(\d{1,3}):)?(\d{2}):(\d{2})[.,](\d{3})"
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def slugify(text: str, max_len: int = 60) -> str:
    """Convert arbitrary text into an ASCII lowercase filesystem-safe kebab-case slug."""
    normalized = unicodedata.normalize("NFKD", text)
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", ascii_text.lower()).strip("-")
    if not cleaned:
        cleaned = "item"
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip("-")
    return cleaned or "item"


def sanitize_filename(name: str, max_stem_len: int = 80) -> str:
    """Sanitize a filename while preserving its original extension."""
    p = Path(name)
    stem = slugify(p.stem, max_len=max_stem_len)
    ext = p.suffix.lower()
    return f"{stem}{ext}"


def format_course_dir_name(course_name: str, course_id: int | str) -> str:
    """Build a readable course directory slug, preserving optional leading index numbers."""
    match = re.match(r"^\s*(\d{1,2})\s*[-–:]\s*(.+)$", course_name)
    if match:
        num = match.group(1).zfill(2)
        rest = slugify(match.group(2), max_len=65)
        return f"{num}-{rest}"
    slug = slugify(course_name, max_len=65)
    cid = str(course_id).strip()
    if cid and cid.isdigit() and len(cid) <= 10:
        return f"{cid}-{slug}"
    return slug


def _yaml_escape(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ").strip()
    return f'"{escaped}"'


def build_frontmatter(fields: dict[str, str]) -> str:
    """Build a YAML frontmatter block from string key-value pairs."""
    lines = ["---"]
    for k, v in fields.items():
        lines.append(f"{k}: {_yaml_escape(v)}")
    lines.append("---\n")
    return "\n".join(lines)


def html_to_markdown(
    html: str,
    *,
    title: str,
    source_url: str,
    module_name: str,
    item_type: str = "Lesson",
    item_id: str = "",
    duration_s: float = 0.0,
    video_rel_paths: list[str] | None = None,
    transcript_rel_paths: list[str] | None = None,
    attachments: list[dict[str, Any]] | None = None,
    complementary_readings: list[dict[str, Any]] | None = None,
    video_frame_hosts: tuple[str, ...] | list[str] = ("youtube", "youtu.be", "vimeo", "loom.com", "wistia"),
) -> str:
    """Clean lesson HTML and convert it into structured Markdown with YAML frontmatter and asset links."""
    soup = BeautifulSoup(html or "", "lxml")

    for tag in soup.find_all(["script", "style", "noscript"]):
        tag.decompose()

    for img in soup.find_all("img"):
        if img.get("data-decorative") == "true" or (
            img.get("alt") == "" and "banner" in str(img.parent.get("id", "")).lower()
        ):
            img.decompose()
    for span in soup.find_all("span", class_="external_link_icon"):
        span.decompose()

    for iframe in soup.find_all("iframe"):
        src = str(iframe.get("src") or "").lower()
        if any(h.lower() in src for h in video_frame_hosts) or "external_tools/retrieve" in src or "player" in src:
            marker = soup.new_tag("p")
            marker.string = "[Embedded video — see the corresponding .transcript.md file]"
            iframe.replace_with(marker)
        else:
            iframe.decompose()

    converted = md(str(soup), heading_style="ATX", bullets="-")
    converted = re.sub(r"\n{3,}", "\n\n", converted).strip()
    converted = re.sub(r"\(Links to an external site\.\)|\(Links para um site externo\)", "", converted).strip()

    fm_fields: dict[str, str] = {
        "title": title,
        "module": module_name,
        "type": item_type,
        "source_url": source_url,
    }
    if item_id:
        fm_fields["item_id"] = item_id
    if duration_s and float(duration_s) > 0:
        fm_fields["duration_seconds"] = str(int(round(float(duration_s))))
    fm_fields["scraped_at"] = datetime.now(timezone.utc).isoformat()

    parts: list[str] = [build_frontmatter(fm_fields), f"# {title}\n"]
    if converted:
        parts.append(converted + "\n")
    else:
        parts.append("*(No additional body text beyond linked media or attachments.)*\n")

    resource_lines: list[str] = []
    for vrel in video_rel_paths or []:
        resource_lines.append(f"- **Video:** [{Path(vrel).name}]({vrel})")
    for trel in transcript_rel_paths or []:
        resource_lines.append(f"- **Transcript:** [{Path(trel).name}]({trel})")

    for att in attachments or []:
        saved = att.get("saved_file")
        extracted = att.get("extracted_file")
        orig = att.get("original_name") or saved or "Attachment"
        if saved:
            line = f"- **Attachment:** [{orig}](attachments/{saved})"
            if extracted:
                line += f" ([extracted text](attachments/{extracted}))"
            resource_lines.append(line)

    for reading in complementary_readings or []:
        r_title = str(reading.get("title") or reading.get("name") or reading.get("url") or "Supplementary reading")
        r_url = str(reading.get("url") or reading.get("link") or "").strip()
        if r_url:
            resource_lines.append(f"- **Supplementary reading:** [{r_title}]({r_url})")
        else:
            resource_lines.append(f"- **Supplementary reading:** {r_title}")

    if resource_lines:
        parts.append("## Materials & Local Assets\n\n" + "\n".join(resource_lines) + "\n")

    return "\n".join(parts)


def _parse_vtt_hms(hours: str | None, minutes: str, seconds: str, millis: str) -> float:
    h = int(hours) if hours else 0
    return h * 3600.0 + int(minutes) * 60.0 + int(seconds) + int(millis) / 1000.0


def _norm_cue_text(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[\W_]+", " ", text.lower())).strip()


def parse_webvtt_segments(vtt_texts: list[str]) -> list[tuple[float, float, str]]:
    """Parse sequential WebVTT/SRT segments into deduplicated (start_s, end_s, clean_text) cues."""
    raw_cues: list[tuple[str | None, float, float, str]] = []

    for vtt in vtt_texts:
        if not vtt:
            continue
        lines = vtt.lstrip("\ufeff").splitlines()
        i = 0
        prev_nonempty: str | None = None
        while i < len(lines):
            stripped = lines[i].strip()
            if not stripped:
                prev_nonempty = None
                i += 1
                continue
            upper = stripped.upper()
            if upper.startswith(("WEBVTT", "X-TIMESTAMP-MAP", "NOTE", "STYLE", "REGION")):
                if upper.startswith(("NOTE", "STYLE", "REGION")):
                    while i < len(lines) and lines[i].strip():
                        i += 1
                prev_nonempty = None
                i += 1
                continue

            m = _VTT_TIMESTAMP_RE.match(stripped)
            if m:
                start_s = _parse_vtt_hms(m.group(1), m.group(2), m.group(3), m.group(4))
                end_s = _parse_vtt_hms(m.group(5), m.group(6), m.group(7), m.group(8))
                cue_id = prev_nonempty
                i += 1
                cue_lines: list[str] = []
                while i < len(lines) and lines[i].strip():
                    cleaned_line = _HTML_TAG_RE.sub("", lines[i]).strip()
                    if cleaned_line:
                        cue_lines.append(cleaned_line)
                    i += 1
                cue_text = re.sub(r"\s+", " ", " ".join(cue_lines)).strip()
                if cue_text:
                    raw_cues.append((cue_id, start_s, end_s, cue_text))
                prev_nonempty = None
            else:
                prev_nonempty = stripped
                i += 1

    seen_ids: set[str] = set()
    seen_time_text: set[tuple[int, str]] = set()
    deduped: list[tuple[float, float, str]] = []

    for cue_id, start_s, end_s, text in raw_cues:
        norm = _norm_cue_text(text)
        if not norm:
            continue
        if cue_id and cue_id in seen_ids:
            continue
        time_key = (int(round(start_s * 10)), norm)
        if time_key in seen_time_text:
            continue
        if deduped:
            last_start, last_end, last_text = deduped[-1]
            if _norm_cue_text(last_text) == norm and abs(start_s - last_start) < 2.0:
                continue
            if text == last_text and start_s <= last_end + 1.0:
                continue

        if cue_id:
            seen_ids.add(cue_id)
        seen_time_text.add(time_key)
        deduped.append((start_s, end_s, text))

    deduped.sort(key=lambda c: (c[0], c[1]))
    return deduped


def cues_to_paragraphs(segments: list[tuple[float, float, str]]) -> str:
    """Group timestamped subtitle cues into clean, readable paragraphs."""
    if not segments:
        return ""

    cleaned: list[tuple[float, float, str]] = []
    for start, end, raw_text in segments:
        txt = re.sub(r"\s+", " ", (raw_text or "")).strip()
        if txt:
            cleaned.append((start, end, txt))

    if not cleaned:
        return ""

    paragraphs: list[str] = []
    buf: list[str] = []
    buf_len = 0
    prev_end = cleaned[0][0]

    for start, end, txt in cleaned:
        gap = start - prev_end
        ends_sentence = bool(buf) and buf[-1][-1:] in ".!?"
        if buf and ((gap >= 2.2 and buf_len >= 120) or (buf_len >= 650 and ends_sentence)):
            paragraphs.append(" ".join(buf))
            buf = []
            buf_len = 0

        buf.append(txt)
        buf_len += len(txt) + 1
        prev_end = max(prev_end, end)

    if buf:
        paragraphs.append(" ".join(buf))

    return "\n\n".join(paragraphs)


def format_downloaded_transcript(
    raw_path: Path,
    dest_md_path: Path,
    *,
    title: str,
    source_url: str,
    module_name: str,
    video_label: str = "",
) -> Path:
    """Format a downloaded transcript file (.txt/.vtt/.srt/.docx) into clean Markdown."""
    ext = raw_path.suffix.lower()
    if ext == ".docx":
        doc = Document(str(raw_path))
        text = "\n\n".join(p.text.strip() for p in doc.paragraphs if p.text.strip())
    else:
        raw_text = raw_path.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff")
        if ext in {".vtt", ".srt"} or "WEBVTT" in raw_text[:40] or _VTT_TIMESTAMP_RE.search(raw_text[:200]):
            cues = parse_webvtt_segments([raw_text])
            text = cues_to_paragraphs(cues) if cues else raw_text
        else:
            paragraphs = [re.sub(r"[ \t]{2,}", " ", p).strip() for p in re.split(r"\n\s*\n", raw_text)]
            text = "\n\n".join(p for p in paragraphs if p)

    return _write_transcript_markdown(
        text,
        dest_md_path,
        title=title,
        source_url=source_url,
        module_name=module_name,
        transcription_source="downloaded_transcript",
        video_label=video_label,
        extra_fields={"original_filename": raw_path.name},
    )


def format_hls_transcript(
    text: str,
    dest_md_path: Path,
    *,
    title: str,
    source_url: str,
    module_name: str,
    language: str = "auto",
    media_code: str = "",
    video_label: str = "",
) -> Path:
    """Format a transcript extracted from HLS WebVTT subtitles into Markdown."""
    extra: dict[str, str] = {"language": language}
    if media_code:
        extra["media_code"] = media_code
    return _write_transcript_markdown(
        text,
        dest_md_path,
        title=title,
        source_url=source_url,
        module_name=module_name,
        transcription_source="hls_subtitles",
        video_label=video_label,
        extra_fields=extra,
    )


def format_youtube_transcript(
    text: str,
    dest_md_path: Path,
    *,
    title: str,
    source_url: str,
    module_name: str,
    youtube_url: str,
    video_label: str = "",
    video_title: str = "",
) -> Path:
    """Format a transcript extracted from a YouTube transcript panel into clean Markdown."""
    extra: dict[str, str] = {"youtube_url": youtube_url}
    if video_title:
        extra["video_title"] = video_title
    return _write_transcript_markdown(
        text,
        dest_md_path,
        title=title,
        source_url=source_url,
        module_name=module_name,
        transcription_source="youtube_transcript",
        video_label=video_label,
        extra_fields=extra,
    )


def format_whisper_transcript(
    text: str,
    dest_md_path: Path,
    *,
    title: str,
    source_url: str,
    module_name: str,
    video_label: str = "",
    video_title: str = "",
    media_code: str = "",
    backend: str = "",
    model: str = "",
    language: str = "auto",
    duration_s: float = 0.0,
) -> Path:
    """Format a locally generated Whisper transcript into clean Markdown with YAML frontmatter."""
    extra: dict[str, str] = {"language": language}
    if video_title:
        extra["video_title"] = video_title
    if media_code:
        extra["media_code"] = media_code
    if backend:
        extra["whisper_backend"] = backend
    if model:
        extra["whisper_model"] = model
    if duration_s > 0:
        extra["duration_seconds"] = f"{duration_s:.1f}"
    return _write_transcript_markdown(
        text,
        dest_md_path,
        title=title,
        source_url=source_url,
        module_name=module_name,
        transcription_source="local_whisper",
        video_label=video_label,
        extra_fields=extra,
    )


def _write_transcript_markdown(
    text: str,
    dest_md_path: Path,
    *,
    title: str,
    source_url: str,
    module_name: str,
    transcription_source: str,
    video_label: str = "",
    extra_fields: dict[str, str] | None = None,
) -> Path:
    heading_suffix = f" ({video_label})" if video_label else ""
    fields: dict[str, str] = {
        "title": f"{title}{heading_suffix} — Transcript",
        "module": module_name,
        "type": "VideoTranscript",
        "source_url": source_url,
        "transcription_source": transcription_source,
    }
    if extra_fields:
        fields.update(extra_fields)
    fields["scraped_at"] = datetime.now(timezone.utc).isoformat()

    frontmatter = build_frontmatter(fields)
    heading = f"# {title}{heading_suffix} — Transcript\n\n"
    dest_md_path.parent.mkdir(parents=True, exist_ok=True)
    dest_md_path.write_text(frontmatter + "\n" + heading + text.strip() + "\n", encoding="utf-8")
    return dest_md_path


def _extract_pdf(file_path: Path) -> str:
    sections: list[str] = []
    with pymupdf.open(str(file_path)) as doc:
        if doc.is_encrypted and not doc.authenticate(""):
            raise ValueError("PDF is password-protected.")
        for idx, page in enumerate(doc, start=1):
            page_text = (page.get_text("text") or "").strip()
            if page_text:
                sections.append(f"## Page {idx}\n\n{page_text}")
    return "\n\n".join(sections)


def _extract_pptx(file_path: Path) -> str:
    prs = Presentation(str(file_path))
    sections: list[str] = []
    for idx, slide in enumerate(prs.slides, start=1):
        parts: list[str] = []
        for shape in slide.shapes:
            if shape.has_text_frame:
                txt = "\n".join(p.text.strip() for p in shape.text_frame.paragraphs if p.text.strip())
                if txt:
                    parts.append(txt)
            if shape.has_table:
                rows = []
                for row in shape.table.rows:
                    cells = [c.text.strip().replace("\n", " ") for c in row.cells]
                    rows.append("| " + " | ".join(cells) + " |")
                if rows:
                    header_sep = "| " + " | ".join(["---"] * len(shape.table.rows[0].cells)) + " |"
                    rows.insert(1, header_sep)
                    parts.append("\n".join(rows))
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                parts.append(f"### Presenter Notes\n\n{notes}")
        if parts:
            sections.append(f"## Slide {idx}\n\n" + "\n\n".join(parts))
    return "\n\n".join(sections)


def _extract_docx(file_path: Path) -> str:
    doc = Document(str(file_path))
    parts: list[str] = []
    for para in doc.paragraphs:
        txt = para.text.strip()
        if not txt:
            continue
        style_name = (para.style.name or "").lower() if para.style else ""
        if "heading 1" in style_name:
            parts.append(f"# {txt}")
        elif "heading 2" in style_name:
            parts.append(f"## {txt}")
        elif "heading 3" in style_name:
            parts.append(f"### {txt}")
        else:
            parts.append(txt)

    for table in doc.tables:
        rows = []
        for row in table.rows:
            cells = [c.text.strip().replace("\n", " ") for c in row.cells]
            rows.append("| " + " | ".join(cells) + " |")
        if rows:
            sep = "| " + " | ".join(["---"] * len(table.rows[0].cells)) + " |"
            rows.insert(1, sep)
            parts.append("\n".join(rows))
    return "\n\n".join(parts)


def extract_attachment_text(file_path: Path) -> tuple[str, Path | None]:
    """Extract text from a supported attachment into '<stem>.extracted.md' alongside it.

    Returns (status, extracted_path), where status is 'extracted', 'empty', 'unsupported', or 'error'.
    """
    ext = file_path.suffix.lower()
    if ext not in SUPPORTED_EXTRACT_EXTS:
        return "unsupported", None

    try:
        if ext == ".pdf":
            body = _extract_pdf(file_path)
        elif ext == ".pptx":
            body = _extract_pptx(file_path)
        elif ext == ".docx":
            body = _extract_docx(file_path)
        else:
            body = file_path.read_text(encoding="utf-8", errors="replace").strip()
    except Exception:
        return "error", None

    extracted_path = file_path.with_name(f"{file_path.stem}.extracted.md")
    frontmatter = build_frontmatter(
        {
            "source_file": file_path.name,
            "extracted_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    if not body.strip():
        content = (
            frontmatter
            + f"\n# {file_path.name}\n\n*(No selectable text extracted — file may be scanned or empty.)*\n"
        )
        extracted_path.write_text(content, encoding="utf-8")
        return "empty", extracted_path

    extracted_path.write_text(frontmatter + f"\n# {file_path.name}\n\n{body.strip()}\n", encoding="utf-8")
    return "extracted", extracted_path
