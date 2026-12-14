"""Studious Scraper — protocol-driven educational content extractor and transcription pipeline."""

from .adapters import SourceAdapter, get_adapter, register_adapter
from .profile import SourceProfile, load_profile

__version__ = "0.1.0"

__all__ = [
    "SourceAdapter",
    "SourceProfile",
    "__version__",
    "get_adapter",
    "load_profile",
    "register_adapter",
]
