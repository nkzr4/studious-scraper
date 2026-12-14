"""Unified media, subtitle, video, and attachment extraction pipelines."""

from .attachments import download_http_attachment, download_ui_attachments
from .embed import count_html_video_hints, download_video_stream, extract_page_videos, extract_youtube_video_id, html_has_video_hint
from .hls import (
    capture_lesson_hls,
    download_hls_subtitles,
    download_hls_video,
    parse_media_playlist_segments,
    select_best_hls_variant,
    select_hls_subtitle_playlist,
)

__all__ = [
    "capture_lesson_hls",
    "count_html_video_hints",
    "download_hls_subtitles",
    "download_hls_video",
    "download_http_attachment",
    "download_ui_attachments",
    "download_video_stream",
    "extract_page_videos",
    "extract_youtube_video_id",
    "html_has_video_hint",
    "parse_media_playlist_segments",
    "select_best_hls_variant",
    "select_hls_subtitle_playlist",
]
