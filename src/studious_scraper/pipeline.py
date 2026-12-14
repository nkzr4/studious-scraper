"""Unified end-to-end scraping orchestrator with atomic manifest persistence and Markdown index generation."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.table import Table

from .adapters import get_adapter
from .adapters.base import extract_leading_number
from .browser import ensure_authenticated, intervene_for_video, open_browser, save_session_cookies
from .config import DEFAULT_WHISPER_BACKEND, DEFAULT_WHISPER_LANGUAGE, DEFAULT_WHISPER_MODEL, OUTPUT_DIR
from .extractors import (
    format_course_dir_name,
    format_downloaded_transcript,
    format_whisper_transcript,
    html_to_markdown,
    slugify,
)
from .models import CourseSummary, ModuleInfo, PendingVideo
from .profile import SourceProfile
from .transcribe import resolve_backend, transcribe_video

console = Console()

MEDIA_EXTS = {".mp4", ".webm", ".mkv", ".mov", ".m4a", ".mp3", ".wav", ".ogg", ".flac"}


def _resolve_output_root(profile: SourceProfile) -> Path:
    if profile.output.output_dir:
        return Path(profile.output.output_dir).expanduser().resolve()
    return OUTPUT_DIR


def _resolve_course_dir(output_root: Path, profile: SourceProfile, course: CourseSummary) -> Path:
    if profile.output.course_dir_template:
        rendered = profile.output.course_dir_template.format(
            course_id=course.id,
            course_slug=slugify(course.name, max_len=65),
            source_name=slugify(profile.name, max_len=40),
        )
        return output_root / rendered
    return output_root / format_course_dir_name(course.name, course.id)


def _load_manifest(manifest_path: Path, profile: SourceProfile, course: CourseSummary) -> dict[str, Any]:
    if manifest_path.exists():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    now = datetime.now(timezone.utc).isoformat()
    return {
        "source_name": profile.name,
        "adapter": profile.adapter,
        "course_id": course.id,
        "course_name": course.name,
        "course_code": course.code,
        "source_url": course.url or profile.entry_url,
        "created_at": now,
        "updated_at": now,
        "items": {},
    }


def _save_manifest(manifest_path: Path, manifest: dict[str, Any]) -> None:
    manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = manifest_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp_path.replace(manifest_path)


def _format_duration(seconds: float | None) -> str:
    if not seconds or seconds <= 0:
        return "-"
    sec = int(round(seconds))
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _write_course_index(
    course_dir: Path,
    profile: SourceProfile,
    course: CourseSummary,
    modules: list[ModuleInfo],
    manifest: dict[str, Any],
) -> None:
    total_items = sum(len(m.items) for m in modules)
    lines = [
        f"# {course.name}",
        "",
        f"- **Source:** {profile.name} (`{profile.adapter}`)",
        f"- **Course ID:** `{course.id}`",
        f"- **URL:** {course.url or profile.entry_url}",
        f"- **Modules:** {len(modules)}",
        f"- **Total items:** {total_items}",
        "",
    ]
    if course.description:
        lines.extend(["## Description", "", course.description.strip(), ""])

    lines.extend(["## Syllabus & Extracted Assets", ""])
    items_map = manifest.get("items") or {}

    for mod_idx, mod in enumerate(modules, start=1):
        mod_dir_name = f"{mod_idx:02d}-{slugify(mod.name, max_len=55)}"
        lines.append(f"### {mod_idx:02d}. {mod.name}")
        lines.append("")
        lines.append("| # | Item | Type | Duration | Status | Assets |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for item_idx, item in enumerate(mod.items, start=1):
            entry = items_map.get(item.id) or {}
            status = str(entry.get("status") or ("locked" if item.locked else "pending"))
            dur = _format_duration(item.duration_s)
            links: list[str] = []
            for f in entry.get("files") or []:
                links.append(f"[Notes](modules/{mod_dir_name}/{f})")
            for tr in entry.get("transcripts") or []:
                links.append(f"[Transcript](modules/{mod_dir_name}/{tr})")
            for vid in entry.get("saved_videos") or []:
                links.append(f"[Video](modules/{mod_dir_name}/videos/{vid})")
            atts = entry.get("attachments") or []
            if atts:
                links.append(f"{len(atts)} attachment(s)")
            safe_title = item.title.replace("|", "/")
            lines.append(f"| {item_idx:02d} | {safe_title} | `{item.item_type}` | {dur} | {status} | {' · '.join(links) or '-'} |")
        lines.append("")

    (course_dir / "index.md").write_text("\n".join(lines), encoding="utf-8")


def _item_is_complete_on_disk(
    existing: Any,
    mod_dir: Path,
    *,
    keep_videos: bool,
    skip_statuses: set[str],
) -> bool:
    if not isinstance(existing, dict):
        return False
    status = existing.get("status")
    if status in (skip_statuses - {"completed"}):
        return True
    if status != "completed":
        return False

    for fname in existing.get("files") or []:
        if not (mod_dir / str(fname)).exists():
            return False

    for tr in existing.get("transcripts") or []:
        if not (mod_dir / str(tr)).exists():
            return False

    if keep_videos and int(existing.get("videos_detected") or 0) > 0:
        saved_vids = existing.get("saved_videos") or []
        if not saved_vids:
            return False
        for vid in saved_vids:
            vp = mod_dir / "videos" / str(vid)
            if not vp.exists() or vp.stat().st_size <= 10_240:
                return False

    for att in existing.get("attachments") or []:
        if att.get("status") != "completed":
            return False
        saved = att.get("saved_file")
        if not saved or not (mod_dir / "attachments" / str(saved)).exists():
            return False

    return True


def list_source(
    profile: SourceProfile,
    *,
    target: str | None = None,
    headed: bool = False,
) -> None:
    """List available courses or detailed module/lesson structure for a configured source."""
    ensure_authenticated(profile, headed=headed)
    adapter = get_adapter(profile)

    with open_browser(headless=not headed) as context:
        page = context.pages[0] if context.pages else context.new_page()
        adapter.prepare_session(context, page)
        courses = adapter.list_courses(context, page)
        save_session_cookies(context)

        if profile.discovery.multi_course and not target:
            table = Table(title=f"Available Courses — {profile.name}")
            table.add_column("#", justify="right", style="magenta")
            table.add_column("ID", style="cyan")
            table.add_column("Name")
            table.add_column("State")
            for c in courses:
                num = extract_leading_number(c.name)
                num_label = f"{num:02d}" if num is not None else "-"
                table.add_row(num_label, c.id, c.name, c.state)
            console.print(table)
            return

        course = adapter.resolve_course(courses, target)
        if not course:
            raise RuntimeError(f"Course '{target}' not found in source '{profile.name}'.")

        modules = adapter.fetch_modules(context, page, course)
        save_session_cookies(context)

    table = Table(title=f"{course.name} ({profile.name})")
    table.add_column("Module", style="cyan")
    table.add_column("#", justify="right", style="magenta")
    table.add_column("Type")
    table.add_column("Title")
    table.add_column("Duration", justify="right")

    total_items = 0
    for mod_idx, mod in enumerate(modules, start=1):
        mod_label = f"{mod_idx:02d}. {mod.name}"
        for item_idx, it in enumerate(mod.items, start=1):
            total_items += 1
            table.add_row(
                mod_label if item_idx == 1 else "",
                f"{item_idx:02d}",
                it.item_type,
                it.title,
                _format_duration(it.duration_s),
            )

    console.print(table)
    console.print(f"[bold]Totals:[/bold] {len(modules)} modules, {total_items} items.")


def scrape_source(
    profile: SourceProfile,
    *,
    target: str | None = None,
    only_module: int | None = None,
    force: bool = False,
    retry_skipped: bool = False,
    headed: bool = False,
    keep_videos: bool | None = None,
    prefer_whisper: bool | None = None,
    local_transcribe: bool | None = None,
    whisper_model: str = DEFAULT_WHISPER_MODEL,
    whisper_backend: str = DEFAULT_WHISPER_BACKEND,
    whisper_language: str | None = None,
) -> Path:
    """Run the full extraction pipeline for a source profile and optional target course."""
    eff_keep_videos = profile.media.keep_videos if keep_videos is None else keep_videos
    eff_prefer_whisper = profile.media.prefer_whisper if prefer_whisper is None else prefer_whisper
    eff_local_transcribe = profile.media.local_transcribe if local_transcribe is None else local_transcribe
    eff_language = whisper_language or profile.media.language or DEFAULT_WHISPER_LANGUAGE

    ensure_authenticated(profile, headed=headed)
    active_backend = resolve_backend(whisper_backend) if eff_local_transcribe else "disabled"
    adapter = get_adapter(profile)

    with open_browser(headless=not headed) as context:
        page = context.pages[0] if context.pages else context.new_page()
        adapter.prepare_session(context, page)
        courses = adapter.list_courses(context, page)
        course = adapter.resolve_course(courses, target)
        if not course:
            raise RuntimeError(f"Course '{target}' not found. Run 'studious-scraper list' to inspect options.")

        modules = adapter.fetch_modules(context, page, course)
        save_session_cookies(context)

    if only_module is not None and not (1 <= only_module <= len(modules)):
        raise ValueError(f"Invalid module index {only_module} (available: 1 to {len(modules)}).")

    output_root = _resolve_output_root(profile)
    course_dir = _resolve_course_dir(output_root, profile, course)
    modules_dir = course_dir / "modules"
    modules_dir.mkdir(parents=True, exist_ok=True)
    if profile.output.create_notes_dir:
        notes_dir = course_dir / "notes"
        notes_dir.mkdir(parents=True, exist_ok=True)
        gitkeep = notes_dir / ".gitkeep"
        if not gitkeep.exists():
            gitkeep.touch()

    manifest_path = course_dir / "manifest.json"
    manifest = _load_manifest(manifest_path, profile, course)
    _save_manifest(manifest_path, manifest)
    if profile.output.generate_index:
        _write_course_index(course_dir, profile, course, modules, manifest)

    console.print(f"\n[bold cyan]Source:[/bold cyan] {profile.name} ({profile.adapter})")
    console.print(f"[bold cyan]Course:[/bold cyan] {course.name} (ID: {course.id})")
    console.print(f"[bold cyan]Destination:[/bold cyan] {course_dir}")
    console.print(f"[bold cyan]Keep MP4 videos:[/bold cyan] {'yes' if eff_keep_videos else 'no (Markdown-only)'}")
    if eff_local_transcribe:
        console.print(
            f"[bold cyan]Local transcription:[/bold cyan] active ({active_backend}, model '{whisper_model}', lang '{eff_language}')"
        )
    else:
        console.print("[bold cyan]Local transcription:[/bold cyan] disabled (--no-local-transcribe)")

    skip_types = {t.lower() for t in profile.discovery.skip_types}
    skip_statuses = {"completed", "skipped_type", "skipped_locked"}
    if not retry_skipped:
        skip_statuses.add("skipped_by_user")

    pending_interventions: list[dict[str, Any]] = []

    with open_browser(headless=not headed) as context:
        page = context.pages[0] if context.pages else context.new_page()
        adapter.prepare_session(context, page)

        for mod_idx, mod in enumerate(modules, start=1):
            if only_module is not None and mod_idx != only_module:
                continue

            mod_dir = modules_dir / f"{mod_idx:02d}-{slugify(mod.name, max_len=55)}"
            attachments_dir = mod_dir / "attachments"
            mod_dir.mkdir(parents=True, exist_ok=True)

            console.print(f"\n[bold blue][Module {mod_idx:02d}/{len(modules):02d}][/bold blue] {mod.name} ({len(mod.items)} items)")

            for item_idx, item in enumerate(mod.items, start=1):
                existing = manifest["items"].get(item.id)
                if not force and _item_is_complete_on_disk(
                    existing,
                    mod_dir,
                    keep_videos=eff_keep_videos,
                    skip_statuses=skip_statuses,
                ):
                    console.print(f"  [dim]✓ Skipping (already complete): {item.title}[/dim]")
                    continue

                if item.item_type.lower() in skip_types:
                    if item.item_type.lower() != "subheader":
                        console.print(f"  [yellow]- Skipping {item.item_type}:[/yellow] {item.title}")
                    manifest["items"][item.id] = {
                        "module": mod.name,
                        "module_dir": mod_dir.name,
                        "title": item.title,
                        "type": item.item_type,
                        "url": item.url,
                        "status": "skipped_type",
                    }
                    _save_manifest(manifest_path, manifest)
                    continue

                if item.locked:
                    console.print(f"  [yellow]- Skipping locked item:[/yellow] {item.title}")
                    manifest["items"][item.id] = {
                        "module": mod.name,
                        "module_dir": mod_dir.name,
                        "title": item.title,
                        "type": item.item_type,
                        "url": item.url,
                        "status": "skipped_locked",
                    }
                    _save_manifest(manifest_path, manifest)
                    continue

                base_stem = f"{item_idx:02d}-{slugify(item.title, max_len=55)}"
                prev_sources = (
                    dict(existing.get("transcript_sources") or {})
                    if isinstance(existing, dict) and not force
                    else {}
                )
                entry: dict[str, Any] = {
                    "module": mod.name,
                    "module_dir": mod_dir.name,
                    "title": item.title,
                    "type": item.item_type,
                    "url": item.url,
                    "duration_seconds": item.duration_s,
                    "files": [],
                    "videos_detected": 0,
                    "transcripts": [],
                    "transcript_sources": prev_sources,
                    "saved_videos": [],
                    "attachments": [],
                    "status": "in_progress",
                }

                def _on_video_done(md_name: str, source_tag: str, saved_vid: str | None, vid_size: int) -> None:
                    if md_name not in entry["transcripts"]:
                        entry["transcripts"].append(md_name)
                    entry["transcript_sources"][md_name] = source_tag
                    if saved_vid and saved_vid not in entry["saved_videos"]:
                        entry["saved_videos"].append(saved_vid)
                    manifest["items"][item.id] = entry
                    _save_manifest(manifest_path, manifest)

                try:
                    content = adapter.fetch_lesson_content(context, page, course, mod, item)
                    if content.source_url:
                        entry["url"] = content.source_url

                    # 1. Attachments
                    att_results = adapter.download_item_attachments(context, page, course, content, attachments_dir)
                    entry["attachments"] = [r.to_dict() for r in att_results]
                    for r in att_results:
                        if r.status == "completed":
                            console.print(f"    [green]✓ Attachment:[/green] {r.saved_file} (extract: {r.extract_status})")
                        else:
                            console.print(f"    [red]✗ Attachment failed ({r.original_name}):[/red] {r.error}")
                    if any(r.status != "completed" for r in att_results):
                        raise RuntimeError("One or more attachments failed to download.")

                    # 2. Videos & Transcripts
                    vid_res = adapter.extract_item_media(
                        context,
                        page,
                        course,
                        mod,
                        item,
                        content,
                        mod_dir,
                        base_stem,
                        force=force,
                        keep_videos=eff_keep_videos,
                        prefer_whisper=eff_prefer_whisper,
                        local_transcribe=eff_local_transcribe,
                        whisper_model=whisper_model,
                        whisper_backend=whisper_backend,
                        whisper_language=eff_language,
                        on_video_done=_on_video_done,
                    )
                    entry["videos_detected"] = vid_res.videos_detected
                    entry["transcripts"] = list(dict.fromkeys([*entry["transcripts"], *vid_res.transcript_files]))
                    for tname, tsrc in vid_res.transcript_sources.items():
                        if tsrc != "existing" or tname not in entry["transcript_sources"]:
                            entry["transcript_sources"][tname] = tsrc
                    entry["saved_videos"] = list(dict.fromkeys([*entry["saved_videos"], *vid_res.saved_videos]))

                    # 3. Lesson Markdown (skip creating empty shell for standalone File items unless they have body HTML)
                    if item.item_type != "File" or content.html.strip() or content.complementary_readings:
                        md_content = html_to_markdown(
                            content.html,
                            title=item.title,
                            source_url=content.source_url or item.url,
                            module_name=mod.name,
                            item_type=item.item_type,
                            item_id=item.id,
                            duration_s=item.duration_s,
                            video_rel_paths=[f"videos/{v}" for v in entry["saved_videos"]],
                            transcript_rel_paths=entry["transcripts"],
                            attachments=entry["attachments"],
                            complementary_readings=content.complementary_readings,
                            video_frame_hosts=profile.media.video_frame_hosts,
                        )
                        md_path = mod_dir / f"{base_stem}.md"
                        md_path.write_text(md_content, encoding="utf-8")
                        entry["files"].append(md_path.name)

                    if vid_res.needs_intervention:
                        entry["status"] = "needs_intervention"
                        entry["intervention_reason"] = vid_res.intervention_reason
                        pending_interventions.append(
                            {
                                "item_id": item.id,
                                "url": content.source_url or item.url,
                                "title": item.title,
                                "module": mod.name,
                                "module_dir": mod_dir,
                                "base_stem": base_stem,
                                "reason": vid_res.intervention_reason,
                                "pending_videos": vid_res.pending_videos,
                            }
                        )
                    else:
                        entry["status"] = "completed"

                except Exception as exc:
                    console.print(f"  [red]✗ Error in '{item.title}':[/red] {exc}")
                    entry["status"] = "error"
                    entry["error"] = str(exc)

                manifest["items"][item.id] = entry
                _save_manifest(manifest_path, manifest)

                if entry["status"] == "completed":
                    extras = []
                    if entry["transcripts"]:
                        extras.append(f"{len(entry['transcripts'])} transcript(s)")
                    if entry["saved_videos"]:
                        extras.append(f"{len(entry['saved_videos'])} video(s)")
                    if entry["attachments"]:
                        extras.append(f"{len(entry['attachments'])} attachment(s)")
                    suffix = f" ({', '.join(extras)})" if extras else ""
                    console.print(f"  [green]✓[/green] {item.title}{suffix}")
                elif entry["status"] == "needs_intervention":
                    console.print(f"  [yellow]⚠ Pending manual intervention:[/yellow] {item.title} — {entry.get('intervention_reason')}")

            save_session_cookies(context)

    # Headless browser is closed; handle any queued manual interventions safely in visible Chromium
    for job in pending_interventions:
        pending_vids: list[PendingVideo] = job.get("pending_videos") or [
            PendingVideo(index=1, total=1, md_name=f"{job['base_stem']}.transcript.md", video_label="")
        ]
        raw_target = job["module_dir"] / f".manual_{job['base_stem']}.txt"
        status, saved_files = intervene_for_video(
            job["url"],
            job["reason"],
            raw_target,
            expected_count=len(pending_vids),
            video_labels=[pv.video_label or f"Video {pv.index:02d}" for pv in pending_vids],
        )
        item_entry = manifest["items"][job["item_id"]]
        item_entry.setdefault("transcript_sources", {})
        item_entry.setdefault("saved_videos", [])

        if saved_files:
            for saved_raw, pv in zip(saved_files, pending_vids):
                dest_md = job["module_dir"] / pv.md_name
                if saved_raw.suffix.lower() in MEDIA_EXTS and eff_local_transcribe:
                    tr_res = transcribe_video(
                        saved_raw,
                        model=whisper_model,
                        backend=whisper_backend,
                        language=eff_language,
                        initial_prompt=f"{course.name} - {job['module']} - {job['title']}",
                    )
                    format_whisper_transcript(
                        tr_res.text,
                        dest_md,
                        title=job["title"],
                        source_url=job["url"],
                        module_name=job["module"],
                        video_label=pv.video_label,
                        video_title=pv.video_title,
                        backend=tr_res.backend,
                        model=tr_res.model,
                        language=tr_res.language,
                        duration_s=tr_res.duration_s,
                    )
                    item_entry["transcript_sources"][pv.md_name] = f"local_{tr_res.backend}"
                    if eff_keep_videos:
                        vids_dir = job["module_dir"] / "videos"
                        vids_dir.mkdir(parents=True, exist_ok=True)
                        final_vid = vids_dir / Path(pv.md_name).with_suffix("").with_suffix(saved_raw.suffix).name
                        saved_raw.replace(final_vid)
                        if final_vid.name not in item_entry["saved_videos"]:
                            item_entry["saved_videos"].append(final_vid.name)
                    else:
                        saved_raw.unlink(missing_ok=True)
                else:
                    format_downloaded_transcript(
                        saved_raw,
                        dest_md,
                        title=job["title"],
                        source_url=job["url"],
                        module_name=job["module"],
                        video_label=pv.video_label,
                    )
                    item_entry["transcript_sources"][pv.md_name] = "manual_download"
                    saved_raw.unlink(missing_ok=True)

                if pv.md_name not in item_entry["transcripts"]:
                    item_entry["transcripts"].append(pv.md_name)

            item_entry["manual_intervention"] = True
            item_entry["status"] = "completed" if len(saved_files) >= len(pending_vids) else "skipped_by_user"
        elif status == "skipped_by_user":
            item_entry["status"] = "skipped_by_user"
        else:
            item_entry["status"] = "error"
            item_entry["error"] = "Timed out waiting for manual video intervention."
        _save_manifest(manifest_path, manifest)

    if profile.output.generate_index:
        _write_course_index(course_dir, profile, course, modules, manifest)
    _save_manifest(manifest_path, manifest)
    _print_course_summary(course.name, course_dir, manifest)
    return course_dir


def _print_course_summary(course_name: str, course_dir: Path, manifest: dict[str, Any]) -> None:
    items = list((manifest.get("items") or {}).values())
    completed = sum(1 for i in items if i.get("status") == "completed")
    skipped_type = sum(1 for i in items if i.get("status") in {"skipped_type", "skipped_locked"})
    skipped_user = sum(1 for i in items if i.get("status") == "skipped_by_user")
    errors = sum(1 for i in items if i.get("status") in {"error", "needs_intervention"})

    transcripts = sum(len(i.get("transcripts") or []) for i in items)
    local_transcripts = sum(
        1
        for i in items
        for src in (i.get("transcript_sources") or {}).values()
        if str(src).startswith("local_")
    )
    hls_transcripts = sum(
        1
        for i in items
        for src in (i.get("transcript_sources") or {}).values()
        if src == "hls_subtitles"
    )
    yt_transcripts = sum(
        1
        for i in items
        for src in (i.get("transcript_sources") or {}).values()
        if src == "youtube_transcript"
    )

    total_videos = 0
    total_video_bytes = 0
    total_atts_ok = 0
    total_atts_extracted = 0
    for i in items:
        mod_dir_name = i.get("module_dir")
        for vid in i.get("saved_videos") or []:
            if mod_dir_name:
                vp = course_dir / "modules" / str(mod_dir_name) / "videos" / str(vid)
                if vp.exists():
                    total_videos += 1
                    total_video_bytes += vp.stat().st_size
        for att in i.get("attachments") or []:
            if att.get("status") == "completed":
                total_atts_ok += 1
                if att.get("extract_status") == "extracted":
                    total_atts_extracted += 1

    table = Table(title=f"Summary — {course_name}")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", justify="right")
    table.add_row("Completed items", f"[green]{completed}[/green]")
    table.add_row("Transcripts (total)", str(transcripts))
    if hls_transcripts:
        table.add_row("  ↳ HLS subtitles", str(hls_transcripts))
    if yt_transcripts:
        table.add_row("  ↳ YouTube panel", str(yt_transcripts))
    if local_transcripts:
        table.add_row("  ↳ Local Whisper", str(local_transcripts))
    table.add_row("Saved MP4 videos", f"{total_videos} ({total_video_bytes / (1024 * 1024):.1f} MB)")
    table.add_row("Attachments downloaded", str(total_atts_ok))
    table.add_row("Attachments text-extracted", str(total_atts_extracted))
    table.add_row("Skipped (filtered/locked)", str(skipped_type))
    table.add_row("Skipped by user", str(skipped_user))
    table.add_row("Errors / Pending", f"[red]{errors}[/red]" if errors else "0")
    console.print(table)


def show_status(output_dir: Path | None = None, query: str | None = None) -> None:
    """Display completion summaries from manifest.json across extracted courses."""
    root = (output_dir or OUTPUT_DIR).expanduser().resolve()
    if not root.exists():
        console.print(f"[yellow]No extracted content found in {root}.[/yellow]")
        return

    manifests = sorted(root.glob("*/manifest.json"))
    if query:
        q = query.strip().lower()
        filtered: list[Path] = []
        for m in manifests:
            try:
                data = json.loads(m.read_text(encoding="utf-8"))
            except Exception:
                continue
            if (
                q in m.parent.name.lower()
                or q == str(data.get("course_id", "")).lower()
                or q in str(data.get("course_name", "")).lower()
            ):
                filtered.append(m)
        manifests = filtered

    if not manifests:
        console.print(f"[yellow]No manifest.json files matched in {root}.[/yellow]")
        return

    for mpath in manifests:
        data = json.loads(mpath.read_text(encoding="utf-8"))
        _print_course_summary(str(data.get("course_name") or mpath.parent.name), mpath.parent, data)
