"""Exception hierarchy."""

from __future__ import annotations


class SourceDiscoveryError(Exception):
    """Base class of all errors raised by Source Discovery."""


class ConfigError(SourceDiscoveryError):
    """A profile could not be loaded or is invalid."""


class PluginError(SourceDiscoveryError):
    """A plugin could not be found, loaded or instantiated."""


class ExpressionError(SourceDiscoveryError):
    """A rule expression is syntactically invalid or uses forbidden constructs."""


class FetchError(SourceDiscoveryError):
    """A network request failed in a way that cannot be represented as a result."""


class StorageError(SourceDiscoveryError):
    """Reading from or writing to the workspace failed."""


class IntegrityError(StorageError):
    """Stored evidence does not match its recorded digest."""


class WorkspaceBusy(StorageError):
    """Another run is using the workspace."""
