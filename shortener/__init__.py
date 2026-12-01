"""Provider adapter registry: detection, lookup and the shorten entry point.

Every adapter exposes the same interface::

    await provider.shorten(domain, api_key, url) -> "https://short.domain/abc"

and raises :class:`ShortenerError` (with a user-facing sentence) on failure.
"""

from __future__ import annotations

from .adapters import (
    ArolinksShortener,
    AtlinksShortener,
    GenericFamilyShortener,
    GplinksShortener,
    LiteshortShortener,
    MdiskshortShortener,
    ShortestShortener,
)
from .base import (
    PROBE_FAMILY_ERROR,
    PROBE_NOT_FAMILY,
    PROBE_SUCCESS,
    PROBE_UNREACHABLE,
    BaseShortener,
    ProbeResult,
    ShortenerError,
)
from .family import FamilyShortener

# Named adapters first, in detection order; the fallback adapter is registered
# LAST so it can never shadow a named provider.
_ADAPTERS: tuple[type[BaseShortener], ...] = (
    ArolinksShortener,
    MdiskshortShortener,
    GplinksShortener,
    AtlinksShortener,
    ShortestShortener,
    LiteshortShortener,
    GenericFamilyShortener,
)

PROVIDERS: dict[str, BaseShortener] = {cls.name: cls() for cls in _ADAPTERS}

# The order the picker shows: auto-detectable hosted providers first, the
# self-hosted one last (it always needs a manual pick). The fallback adapter is
# deliberately absent — it is offered through the add-flow's probe instead.
PROVIDER_ORDER: tuple[str, ...] = tuple(cls.name for cls in _ADAPTERS if not cls.fallback)

GENERIC = GenericFamilyShortener.name
GENERIC_LABEL = GenericFamilyShortener.label


def get_provider(name: str | None) -> BaseShortener | None:
    if not name:
        return None
    return PROVIDERS.get(name.strip().lower())


def label_for(name: str | None) -> str:
    provider = get_provider(name)
    return provider.label if provider else (name or "Unknown")


def detect_provider(domain: str) -> str | None:
    """Return the adapter name whose host aliases match ``domain`` (or None)."""
    for name in PROVIDER_ORDER:
        provider = PROVIDERS[name]
        if provider.manual_only or provider.fallback:
            continue
        if provider.matches(domain):
            return name
    return None


def provider_choices(include_manual: bool = True) -> list[tuple[str, str]]:
    """(name, label) pairs for the picker keyboard."""
    choices = []
    for name in PROVIDER_ORDER:
        provider = PROVIDERS[name]
        if provider.fallback:
            continue
        if provider.manual_only and not include_manual:
            continue
        choices.append((provider.name, provider.label))
    return choices


def assumed_notes() -> list[tuple[str, str]]:
    """Providers whose contract partly rests on the family standard."""
    return [(p.label, p.assumed) for p in PROVIDERS.values() if p.assumed]


async def shorten(provider_name: str, domain: str, api_key: str, url: str) -> str:
    """Shorten through a named adapter. Raises ShortenerError on any failure."""
    provider = get_provider(provider_name)
    if provider is None:
        raise ShortenerError(
            "That shortener provider is not supported yet.", "unsupported", provider_name
        )
    return await provider.shorten(domain, api_key, url)


async def probe(domain: str, api_key: str, url: str) -> ProbeResult:
    """Run the generic family probe (never raises)."""
    provider = PROVIDERS[GENERIC]
    return await provider.probe(domain, api_key, url)


__all__ = [
    "BaseShortener",
    "FamilyShortener",
    "GENERIC",
    "GENERIC_LABEL",
    "PROBE_FAMILY_ERROR",
    "PROBE_NOT_FAMILY",
    "PROBE_SUCCESS",
    "PROBE_UNREACHABLE",
    "PROVIDERS",
    "PROVIDER_ORDER",
    "ShortenerError",
    "assumed_notes",
    "detect_provider",
    "get_provider",
    "label_for",
    "probe",
    "provider_choices",
    "shorten",
]
