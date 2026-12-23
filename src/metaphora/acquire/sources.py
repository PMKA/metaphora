"""Known download sources and their capabilities.

The rest of the app iterates these definitions (settings, API, UI cards) so a
new provider only needs a resolver/downloader module and one entry here.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

LoginKind = Literal["device_code", "oauth"]


@dataclass(frozen=True, slots=True)
class SourceSpec:
    name: str
    label: str
    description: str
    login_kind: LoginKind
    default_quality: str


@dataclass(frozen=True, slots=True)
class QualityOption:
    """One format a source can fetch, with a plain label for the UI."""

    id: str
    label: str
    note: str = ""
    available: bool | None = None  # None = not verified against the account


SOURCE_SPECS: tuple[SourceSpec, ...] = (
    SourceSpec(
        name="tidal",
        label="Tidal",
        description="FLAC through the tiddl CLI (configurable concurrency, hourly cap).",
        login_kind="device_code",
        default_quality="high",
    ),
    SourceSpec(
        name="spotify",
        label="Spotify",
        description="FLAC through the bundled spotify-lossless binary.",
        login_kind="oauth",
        default_quality="flac",
    ),
)
SOURCE_SPECS_BY_NAME = {spec.name: spec for spec in SOURCE_SPECS}
PROVIDERS = tuple(spec.name for spec in SOURCE_SPECS)
SOURCE_LABELS = {spec.name: spec.label for spec in SOURCE_SPECS}

# Declared formats per source. Routes fall back to these when a live probe is
# unavailable so the settings UI never shows an empty format menu.
_DECLARED_QUALITIES: dict[str, tuple[QualityOption, ...]] = {
    "tidal": (
        QualityOption(
            "high",
            "High — FLAC 16-bit / 44.1 kHz (CD lossless)",
            "Standard lossless (Tidal HiFi); never lossy",
        ),
        QualityOption(
            "max",
            "Max — FLAC up to 24-bit / 192 kHz; CD FLAC where hi-res isn't available; never lossy",
            "Ceiling, not a demand: floor is FLAC 16-bit / 44.1 kHz; a track with no "
            "FLAC is refused (no AAC/M4A)",
        ),
    ),
    "spotify": (QualityOption("flac", "FLAC (lossless)", "spotify-lossless; FLAC only"),),
}


def spec_for(name: str) -> SourceSpec | None:
    return SOURCE_SPECS_BY_NAME.get(name.lower())


def declared_qualities(source: str) -> list[QualityOption]:
    options = _DECLARED_QUALITIES.get(source.lower())
    if options:
        return list(options)
    spec = spec_for(source)
    if spec is not None:
        return [QualityOption(spec.default_quality, spec.default_quality)]
    return []


def quality_label(source: str, quality: str) -> str:
    for option in declared_qualities(source):
        if option.id == quality:
            return option.label
    return quality
