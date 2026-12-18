"""Project-wide error types."""

from __future__ import annotations


class OfflineError(Exception):
    """Base class for expected, user-facing failures."""


class ConfigError(OfflineError):
    """Invalid or missing configuration. Callers must fail safe."""


class FetchError(OfflineError):
    """A resource could not be downloaded or verified."""


class BuildError(OfflineError):
    """The upstream source could not be prepared or built."""


class PatchError(OfflineError):
    """A source patch series could not be applied."""


class InspectionError(OfflineError):
    """The produced APK failed a required check."""


class SigningError(OfflineError):
    """The APK could not be signed or the signer is not the isolated channel key."""


class ReleaseError(OfflineError):
    """Publishing to the private release repository is not allowed."""
