"""Abstract SourceAdapter contract shared across all protocol implementations."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Callable

from playwright.sync_api import BrowserContext, Page

from ..models import AttachmentResult, CourseSummary, LessonContent, LessonItem, ModuleInfo, VideoOutcome
from ..profile import SourceProfile


def extract_leading_number(name: str) -> int | None:
    """Extract a leading two-digit course index (e.g. '01 - Intro' -> 1) if present."""
    match = re.match(r"^\s*(\d{1,2})\s*[-–:]", name)
    if match:
        return int(match.group(1))
    return None


class SourceAdapter(ABC):
    """Pluggable protocol adapter for discovering and extracting educational sources."""

    def __init__(self, profile: SourceProfile) -> None:
        self.profile = profile

    def prepare_session(self, context: BrowserContext, page: Page) -> None:
        """Optional hook run once after browser launch to capture SPA headers or warm session."""
        return None

    @abstractmethod
    def list_courses(self, context: BrowserContext, page: Page) -> list[CourseSummary]:
        """Return available courses/collections for this source."""

    def resolve_course(self, courses: list[CourseSummary], query: str | None) -> CourseSummary | None:
        """Resolve a course by ID, leading index number, substring, or default first item."""
        if not courses:
            return None
        if not query:
            return courses[0]

        q = query.strip().lower()
        for course in courses:
            if course.id.lower() == q:
                return course

        if q.isdigit():
            target_num = int(q)
            for course in courses:
                if extract_leading_number(course.name) == target_num:
                    return course

        for course in courses:
            if q in course.name.lower() or q in course.code.lower():
                return course
        return None

    @abstractmethod
    def fetch_modules(self, context: BrowserContext, page: Page, course: CourseSummary) -> list[ModuleInfo]:
        """Return ordered modules and lesson items for a selected course."""

    @abstractmethod
    def fetch_lesson_content(
        self,
        context: BrowserContext,
        page: Page,
        course: CourseSummary,
        module: ModuleInfo,
        item: LessonItem,
    ) -> LessonContent:
        """Fetch raw lesson HTML/text, video hints, and attachment references for an item."""

    @abstractmethod
    def download_item_attachments(
        self,
        context: BrowserContext,
        page: Page,
        course: CourseSummary,
        lesson_content: LessonContent,
        dest_dir: Path,
    ) -> list[AttachmentResult]:
        """Download and extract text from any attachments linked to the lesson."""

    @abstractmethod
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
        """Extract transcripts and/or video streams for an item."""
