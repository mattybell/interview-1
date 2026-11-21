"""Exception hierarchy.

Every error a user can cause or hit at runtime is a :class:`FleetctlError`. The CLI catches
that base class and turns it into a clean message with exit code 1. Anything else is a bug
and surfaces with a traceback.
"""

from __future__ import annotations


class FleetctlError(Exception):
    """Base class for expected, user-facing failures."""


class UnsafeEndpointError(FleetctlError):
    """The configured endpoint is real AWS and ``--allow-real-aws`` was not given."""


class ArtifactNotFoundError(FleetctlError):
    """A requested image tag or config version does not exist."""


class InvalidArtifactError(FleetctlError):
    """An artifact exists but is missing metadata or is otherwise unusable."""


class SelectionError(FleetctlError):
    """The requested devices don't exist or don't match the artifact."""


class IncompatibleError(FleetctlError):
    """An image and a config would not work together (config schema mismatch)."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("Incompatible artifacts:\n  - " + "\n  - ".join(problems))


class ManifestError(FleetctlError):
    """A release manifest could not be parsed or failed schema validation."""


class LockError(FleetctlError):
    """A device is already locked by another deployment."""
