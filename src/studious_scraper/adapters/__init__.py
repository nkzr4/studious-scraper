"""Adapter registry for built-in and user-registered SourceAdapter implementations."""

from __future__ import annotations

from ..profile import SourceProfile
from .base import SourceAdapter
from .generic_dom import GenericDomAdapter
from .rest_api import RestApiAdapter
from .spa_hls import SpaHlsAdapter

ADAPTER_REGISTRY: dict[str, type[SourceAdapter]] = {
    "rest-api": RestApiAdapter,
    "spa-hls": SpaHlsAdapter,
    "generic-dom": GenericDomAdapter,
}


def register_adapter(name: str, adapter_cls: type[SourceAdapter]) -> None:
    """Register a custom SourceAdapter subclass under a profile adapter name."""
    ADAPTER_REGISTRY[name.strip().lower()] = adapter_cls


def get_adapter(profile: SourceProfile) -> SourceAdapter:
    """Instantiate the adapter configured by a SourceProfile."""
    key = profile.adapter.strip().lower()
    adapter_cls = ADAPTER_REGISTRY.get(key)
    if adapter_cls is None:
        available = ", ".join(sorted(ADAPTER_REGISTRY))
        raise ValueError(f"Unknown adapter '{profile.adapter}'. Available adapters: {available}")
    return adapter_cls(profile)


__all__ = [
    "ADAPTER_REGISTRY",
    "GenericDomAdapter",
    "RestApiAdapter",
    "SourceAdapter",
    "SpaHlsAdapter",
    "get_adapter",
    "register_adapter",
]
