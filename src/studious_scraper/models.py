"""Typed domain models shared across adapters, media pipelines, and the orchestrator."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class CourseSummary:
    """Represents a discoverable course or collection within a source."""

    id: str
    name: str
    url: str = ""
    code: str = ""
    state: str = "available"
    description: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class AttachmentRef:
    """Reference to a downloadable attachment associated with a lesson or module item."""

    id: str = ""
    name: str = ""
    url: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class LessonItem:
    """Normalized item inside a course module."""

    id: str
    title: str
    item_type: str = "Lesson"  # e.g. Page, File, Lesson, ExternalTool, ExternalUrl, Quiz, SubHeader
    url: str = ""
    external_url: str = ""
    page_slug: str = ""
    content_id: str = ""
    position: int = 0
    duration_s: float = 0.0
    locked: bool = False
    has_video_hint: bool = False
    media_code: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class ModuleInfo:
    """Normalized course module containing ordered lesson items."""

    id: str
    name: str
    position: int = 0
    items: list[LessonItem] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class LessonContent:
    """Normalized lesson payload fetched by an adapter."""

    html: str = ""
    text: str = ""
    source_url: str = ""
    has_video: bool = False
    media_code: str = ""
    attachments: list[AttachmentRef] = field(default_factory=list)
    complementary_readings: list[dict[str, Any]] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class PendingVideo:
    """Metadata for a video that still requires manual user intervention."""

    index: int
    total: int
    md_name: str
    video_label: str
    video_title: str = ""
    reason: str = ""


@dataclass
class VideoOutcome:
    """Result of inspecting and extracting videos/transcripts on a single lesson item."""

    videos_detected: int = 0
    transcript_files: list[str] = field(default_factory=list)
    transcript_sources: dict[str, str] = field(default_factory=dict)
    saved_videos: list[str] = field(default_factory=list)
    video_resolutions: dict[str, str] = field(default_factory=dict)
    video_sizes: dict[str, int] = field(default_factory=dict)
    needs_intervention: bool = False
    intervention_reason: str = ""
    pending_videos: list[PendingVideo] = field(default_factory=list)


@dataclass
class AttachmentResult:
    """Outcome of downloading and extracting text from an attachment."""

    id: str = ""
    original_name: str = ""
    saved_file: str | None = None
    size_bytes: int = 0
    extract_status: str = "skipped"
    extracted_file: str | None = None
    status: str = "completed"
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": self.id,
            "original_name": self.original_name,
            "status": self.status,
        }
        if self.saved_file is not None:
            out["saved_file"] = self.saved_file
        if self.size_bytes:
            out["size_bytes"] = self.size_bytes
        if self.extract_status:
            out["extract_status"] = self.extract_status
        if self.extracted_file is not None:
            out["extracted_file"] = self.extracted_file
        if self.error:
            out["error"] = self.error
        return out
