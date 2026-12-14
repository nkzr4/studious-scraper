"""TOML source profile schema, loader, and nested JSON field helpers."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

DEFAULT_LOGIN_HOST_PATTERNS: list[str] = [
    "accounts.google.com",
    "login.microsoftonline.com",
    "login.live.com",
    "appleid.apple.com",
    "facebook.com",
    "auth0.com",
    "okta.com",
]

DEFAULT_LOGIN_PATH_TOKENS: list[str] = [
    "/login",
    "/logout",
    "/signin",
    "/sign-in",
    "/sso",
    "/oauth",
    "/auth",
    "/password",
    "/verification",
    "/2fa",
    "/mfa",
    "/register",
]

DEFAULT_VIDEO_FRAME_HOSTS: list[str] = [
    "youtube.com",
    "youtube-nocookie.com",
    "youtu.be",
    "vimeo.com",
    "player.vimeo.com",
    "loom.com",
    "wistia.com",
    "fast.wistia.net",
    "panopto",
    "kaltura",
    "microsoftstream.com",
]

DEFAULT_JSON_FIELDS: dict[str, str] = {
    "course_id": "id",
    "course_name": "name",
    "course_alt_name": "title",
    "course_code": "course_code",
    "course_description": "description",
    "course_state": "workflow_state",
    "modules": "modules",
    "module_id": "id",
    "module_name": "name",
    "module_position": "position",
    "items": "items",
    "item_id": "id",
    "item_title": "title",
    "item_type": "type",
    "item_url": "html_url",
    "item_external_url": "external_url",
    "item_page_slug": "page_url",
    "item_content_id": "content_id",
    "item_position": "position",
    "item_duration": "mediaDurationInSeconds",
    "item_locked": "locked",
    "item_has_video": "hasPlayerMedia",
    "item_media_code": "firstMediaCode",
    "page_body": "body",
    "lesson_body": "content",
    "lesson_medias": "medias",
    "attachments": "attachments",
    "readings": "complementaryReadings",
    "file_name": "display_name",
    "file_fallback_name": "filename",
    "file_url": "url",
}


@dataclass
class AuthConfig:
    """Authentication and session verification settings."""

    mode: str = "dom"  # "probe" | "dom" | "none"
    login_url: str = ""
    probe_endpoint: str = ""
    xssi_prefix: str = ""
    authenticated_host_patterns: list[str] = field(default_factory=list)
    authenticated_path_patterns: list[str] = field(default_factory=list)
    login_host_patterns: list[str] = field(default_factory=lambda: list(DEFAULT_LOGIN_HOST_PATTERNS))
    login_path_tokens: list[str] = field(default_factory=lambda: list(DEFAULT_LOGIN_PATH_TOKENS))
    shell_selectors: list[str] = field(default_factory=list)
    min_body_text_length: int = 150
    capture_headers_url_pattern: str = ""
    capture_header_names: list[str] = field(default_factory=lambda: ["authorization"])
    static_headers: dict[str, str] = field(default_factory=dict)


@dataclass
class DiscoveryConfig:
    """Course, module, lesson, and content discovery configuration."""

    multi_course: bool = False
    courses_endpoint: str = ""
    courses_dom_link_selector: str = "a[href]"
    courses_id_regex: str = r"/courses/(\d+)(?:$|[?#/])"
    modules_endpoint: str = ""
    modules_dom_selector: str = ""
    module_name_selector: str = "h2, h3, .name, summary"
    item_selector: str = ""
    item_link_selector: str = "a[href]"
    page_endpoint: str = ""
    lesson_endpoint: str = ""
    complementary_endpoint: str = ""
    product_endpoint: str = ""
    navigation_endpoint: str = ""
    lesson_url_template: str = ""
    body_selector: str = "main, article, #content, .content, body"
    skip_types: list[str] = field(default_factory=lambda: ["Quiz", "SubHeader"])
    json_fields: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_JSON_FIELDS))


@dataclass
class MediaConfig:
    """Video stream, subtitle, embed transcript, and local Whisper settings."""

    strategy: str = "auto"  # "auto" | "hls" | "embed" | "none"
    keep_videos: bool = False
    prefer_whisper: bool = False
    local_transcribe: bool = True
    language: str = "auto"
    player_headers: dict[str, str] = field(default_factory=dict)
    hls_url_hint: str = ""
    video_frame_hosts: list[str] = field(default_factory=lambda: list(DEFAULT_VIDEO_FRAME_HOSTS))
    lti_pending_hints: list[str] = field(default_factory=lambda: ["external_tools/retrieve", "/lti/launch"])
    player_ready_selectors: list[str] = field(default_factory=list)
    transcript_menu_button_selectors: list[str] = field(default_factory=list)
    transcript_menu_item_regex: str = r"download\s+transcript|transcript"
    video_title_prefix_regex: str = r"^(?:actions\s+for)\s+"
    manual_intervention: bool = True


@dataclass
class AttachmentConfig:
    """Attachment download and text extraction settings."""

    strategy: str = "auto"  # "auto" | "http" | "ui-click" | "none"
    file_metadata_endpoint: str = ""
    file_fallback_endpoint: str = ""
    inline_file_href_regex: str = ""
    ui_tab_regex: str = r"materials|attachments|files|resources"
    ui_panel_selector: str = ""
    ui_item_selector: str = "li"
    ui_name_selector: str = ""
    ui_download_button_selector: str = "button, a"
    extract_text: bool = True


@dataclass
class OutputConfig:
    """Output directory structure and index generation settings."""

    output_dir: str = ""
    course_dir_template: str = ""
    generate_index: bool = True
    create_notes_dir: bool = True


@dataclass
class SourceProfile:
    """Complete parsed configuration for a content source."""

    name: str
    adapter: str
    base_url: str
    entry_url: str
    auth: AuthConfig = field(default_factory=AuthConfig)
    discovery: DiscoveryConfig = field(default_factory=DiscoveryConfig)
    media: MediaConfig = field(default_factory=MediaConfig)
    attachments: AttachmentConfig = field(default_factory=AttachmentConfig)
    output: OutputConfig = field(default_factory=OutputConfig)
    profile_path: Path | None = None

    @property
    def base_host(self) -> str:
        return (urlparse(self.base_url).hostname or "").lower()

    @property
    def effective_login_url(self) -> str:
        return self.auth.login_url or self.entry_url or self.base_url


def get_by_path(data: Any, path: str, default: Any = None) -> Any:
    """Resolve a dotted path (e.g. 'data.attributes.name') safely inside nested dicts/lists."""
    if not path:
        return default
    current = data
    for part in path.split("."):
        if isinstance(current, dict) and part in current:
            current = current[part]
        elif isinstance(current, list) and part.isdigit():
            idx = int(part)
            if 0 <= idx < len(current):
                current = current[idx]
            else:
                return default
        else:
            return default
    return current if current is not None else default


def resolve_endpoint(base_url: str, endpoint: str, **params: Any) -> str:
    """Resolve an endpoint template (relative or absolute) against base_url."""
    formatted = endpoint.format(**params) if params else endpoint
    if formatted.startswith(("http://", "https://")):
        return formatted
    return f"{base_url.rstrip('/')}/{formatted.lstrip('/')}"


def _as_str_list(value: Any, default: list[str]) -> list[str]:
    if value is None:
        return list(default)
    if isinstance(value, list):
        return [str(v) for v in value]
    return [str(value)]


def _as_str_dict(value: Any, default: dict[str, str]) -> dict[str, str]:
    merged = dict(default)
    if isinstance(value, dict):
        for k, v in value.items():
            merged[str(k)] = str(v)
    return merged


def load_profile(path: Path) -> SourceProfile:
    """Load and validate a SourceProfile from a TOML file."""
    resolved = path.expanduser().resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"Profile file not found: {resolved}")

    with resolved.open("rb") as fh:
        raw = tomllib.load(fh)

    source_raw = raw.get("source") if isinstance(raw.get("source"), dict) else raw
    name = str(source_raw.get("name") or resolved.stem).strip()
    adapter = str(source_raw.get("adapter") or "generic-dom").strip().lower()
    base_url = str(source_raw.get("base_url") or "").strip().rstrip("/")
    entry_url = str(source_raw.get("entry_url") or base_url).strip()

    if not base_url and entry_url:
        parsed = urlparse(entry_url)
        if parsed.scheme and parsed.netloc:
            base_url = f"{parsed.scheme}://{parsed.netloc}"
    if not base_url:
        raise ValueError(f"Profile '{resolved}' must define 'base_url' or 'entry_url'.")

    auth_raw = raw.get("auth") or {}
    auth = AuthConfig(
        mode=str(auth_raw.get("mode") or "dom").strip().lower(),
        login_url=str(auth_raw.get("login_url") or entry_url or base_url).strip(),
        probe_endpoint=str(auth_raw.get("probe_endpoint") or "").strip(),
        xssi_prefix=str(auth_raw.get("xssi_prefix") or ""),
        authenticated_host_patterns=_as_str_list(auth_raw.get("authenticated_host_patterns"), []),
        authenticated_path_patterns=_as_str_list(auth_raw.get("authenticated_path_patterns"), []),
        login_host_patterns=_as_str_list(auth_raw.get("login_host_patterns"), DEFAULT_LOGIN_HOST_PATTERNS),
        login_path_tokens=_as_str_list(auth_raw.get("login_path_tokens"), DEFAULT_LOGIN_PATH_TOKENS),
        shell_selectors=_as_str_list(auth_raw.get("shell_selectors"), []),
        min_body_text_length=int(auth_raw.get("min_body_text_length", 150)),
        capture_headers_url_pattern=str(auth_raw.get("capture_headers_url_pattern") or "").strip(),
        capture_header_names=_as_str_list(auth_raw.get("capture_header_names"), ["authorization"]),
        static_headers=_as_str_dict(auth_raw.get("static_headers"), {}),
    )
    if auth.mode not in {"probe", "dom", "none"}:
        raise ValueError(f"Invalid auth.mode '{auth.mode}' in {resolved}. Expected 'probe', 'dom', or 'none'.")

    disc_raw = raw.get("discovery") or {}
    discovery = DiscoveryConfig(
        multi_course=bool(disc_raw.get("multi_course", False)),
        courses_endpoint=str(disc_raw.get("courses_endpoint") or "").strip(),
        courses_dom_link_selector=str(disc_raw.get("courses_dom_link_selector") or "a[href]").strip(),
        courses_id_regex=str(disc_raw.get("courses_id_regex") or r"/courses/(\d+)(?:$|[?#/])").strip(),
        modules_endpoint=str(disc_raw.get("modules_endpoint") or "").strip(),
        modules_dom_selector=str(disc_raw.get("modules_dom_selector") or "").strip(),
        module_name_selector=str(disc_raw.get("module_name_selector") or "h2, h3, .name, summary").strip(),
        item_selector=str(disc_raw.get("item_selector") or "").strip(),
        item_link_selector=str(disc_raw.get("item_link_selector") or "a[href]").strip(),
        page_endpoint=str(disc_raw.get("page_endpoint") or "").strip(),
        lesson_endpoint=str(disc_raw.get("lesson_endpoint") or "").strip(),
        complementary_endpoint=str(disc_raw.get("complementary_endpoint") or "").strip(),
        product_endpoint=str(disc_raw.get("product_endpoint") or "").strip(),
        navigation_endpoint=str(disc_raw.get("navigation_endpoint") or "").strip(),
        lesson_url_template=str(disc_raw.get("lesson_url_template") or "").strip(),
        body_selector=str(disc_raw.get("body_selector") or "main, article, #content, .content, body").strip(),
        skip_types=_as_str_list(disc_raw.get("skip_types"), ["Quiz", "SubHeader"]),
        json_fields=_as_str_dict(disc_raw.get("json_fields"), DEFAULT_JSON_FIELDS),
    )

    media_raw = raw.get("media") or {}
    extra_hosts = _as_str_list(media_raw.get("extra_video_frame_hosts"), [])
    configured_hosts = media_raw.get("video_frame_hosts")
    frame_hosts = _as_str_list(configured_hosts, DEFAULT_VIDEO_FRAME_HOSTS)
    for host in extra_hosts:
        if host not in frame_hosts:
            frame_hosts.append(host)

    media = MediaConfig(
        strategy=str(media_raw.get("strategy") or "auto").strip().lower(),
        keep_videos=bool(media_raw.get("keep_videos", False)),
        prefer_whisper=bool(media_raw.get("prefer_whisper", False)),
        local_transcribe=bool(media_raw.get("local_transcribe", True)),
        language=str(media_raw.get("language") or "auto").strip(),
        player_headers=_as_str_dict(media_raw.get("player_headers"), {}),
        hls_url_hint=str(media_raw.get("hls_url_hint") or "").strip(),
        video_frame_hosts=frame_hosts,
        lti_pending_hints=_as_str_list(
            media_raw.get("lti_pending_hints"),
            ["external_tools/retrieve", "/lti/launch"],
        ),
        player_ready_selectors=_as_str_list(media_raw.get("player_ready_selectors"), []),
        transcript_menu_button_selectors=_as_str_list(media_raw.get("transcript_menu_button_selectors"), []),
        transcript_menu_item_regex=str(
            media_raw.get("transcript_menu_item_regex") or r"download\s+transcript|transcript"
        ),
        video_title_prefix_regex=str(media_raw.get("video_title_prefix_regex") or r"^(?:actions\s+for)\s+"),
        manual_intervention=bool(media_raw.get("manual_intervention", True)),
    )

    att_raw = raw.get("attachments") or {}
    attachments = AttachmentConfig(
        strategy=str(att_raw.get("strategy") or "auto").strip().lower(),
        file_metadata_endpoint=str(att_raw.get("file_metadata_endpoint") or "").strip(),
        file_fallback_endpoint=str(att_raw.get("file_fallback_endpoint") or "").strip(),
        inline_file_href_regex=str(att_raw.get("inline_file_href_regex") or "").strip(),
        ui_tab_regex=str(att_raw.get("ui_tab_regex") or r"materials|attachments|files|resources"),
        ui_panel_selector=str(att_raw.get("ui_panel_selector") or "").strip(),
        ui_item_selector=str(att_raw.get("ui_item_selector") or "li").strip(),
        ui_name_selector=str(att_raw.get("ui_name_selector") or "").strip(),
        ui_download_button_selector=str(att_raw.get("ui_download_button_selector") or "button, a").strip(),
        extract_text=bool(att_raw.get("extract_text", True)),
    )

    out_raw = raw.get("output") or {}
    output = OutputConfig(
        output_dir=str(out_raw.get("output_dir") or "").strip(),
        course_dir_template=str(out_raw.get("course_dir_template") or "").strip(),
        generate_index=bool(out_raw.get("generate_index", True)),
        create_notes_dir=bool(out_raw.get("create_notes_dir", True)),
    )

    return SourceProfile(
        name=name,
        adapter=adapter,
        base_url=base_url,
        entry_url=entry_url or base_url,
        auth=auth,
        discovery=discovery,
        media=media,
        attachments=attachments,
        output=output,
        profile_path=resolved,
    )
