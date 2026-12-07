"""Semantic version helpers.

Artifacts are versioned with semver strings (``1.2.0``, ``2.0.0-rc.1``). "Newer" always means
semver ordering (so ``1.10.0 > 1.9.0``), never upload time or lexical order. Tags that aren't valid
versions (e.g. ``latest``) are ignored on purpose: fleetctl only deploys pinned versions.
"""

from __future__ import annotations

from collections.abc import Iterable

from packaging.version import InvalidVersion, Version


def parse(value: str | None) -> Version | None:
    """Parse a version string, returning None for anything that isn't a valid version.

    Args:
        value: Candidate version such as ``"1.2.0"`` or ``"v1.2.0"``.

    Returns:
        The parsed :class:`~packaging.version.Version`, or None.
    """
    if not value:
        return None
    try:
        return Version(value)
    except InvalidVersion:
        return None


def latest(values: Iterable[str], *, include_prerelease: bool = False) -> str | None:
    """Return the highest version string in ``values``.

    Args:
        values: Version strings; invalid ones are skipped.
        include_prerelease: Consider ``-rc``/``-beta`` style versions too.

    Returns:
        The original string of the highest version, or None if there are no valid candidates.
    """
    best: tuple[Version, str] | None = None
    for raw in values:
        version = parse(raw)
        if version is None or (version.is_prerelease and not include_prerelease):
            continue
        if best is None or version > best[0]:
            best = (version, raw)
    return best[1] if best else None


def is_newer(candidate: str | None, current: str | None) -> bool:
    """True if ``candidate`` is a valid version strictly newer than ``current``.

    A device with no (or an unparseable) current version is always considered out of date.
    """
    new = parse(candidate)
    if new is None:
        return False
    old = parse(current)
    return old is None or new > old


def sort_key(value: str) -> tuple[int, Version | str]:
    """Sort key that orders valid versions semantically and puts anything else first."""
    version = parse(value)
    return (1, version) if version is not None else (0, value)
