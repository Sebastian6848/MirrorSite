"""Strict SemVer 2.0.0 precedence and npm's stable-first latest policy."""

import re
from typing import Iterable


_NUMBER = r"(?:0|[1-9][0-9]*)"
_IDENTIFIER = r"[0-9A-Za-z-]+"
_VERSION = re.compile(
    rf"({_NUMBER})\.({_NUMBER})\.({_NUMBER})"
    rf"(?:-({_IDENTIFIER}(?:\.{_IDENTIFIER})*))?"
    rf"(?:\+{_IDENTIFIER}(?:\.{_IDENTIFIER})*)?"
)


def _number_key(value: str) -> tuple[int, str]:
    # Length and ASCII digits compare numerically without overflowing integer parsers.
    return len(value), value


def semver_key(version: str) -> tuple:
    """Return a precedence key, with build metadata ignored."""
    match = _VERSION.fullmatch(version) if isinstance(version, str) else None
    if match is None:
        raise ValueError(f"invalid SemVer version: {version!r}")
    major, minor, patch, prerelease = match.groups()
    identifiers = []
    if prerelease is not None:
        for part in prerelease.split("."):
            if part.isascii() and part.isdecimal():
                if len(part) > 1 and part.startswith("0"):
                    raise ValueError(f"invalid SemVer version: {version!r}")
                identifiers.append((0, _number_key(part)))
            else:
                identifiers.append((1, part))
    return (*map(_number_key, (major, minor, patch)), prerelease is None, tuple(identifiers))


def latest_version(versions: Iterable[str]) -> str | None:
    """Select the greatest stable version, falling back to prereleases."""
    def latest_key(version: str) -> tuple:
        precedence = semver_key(version)
        return precedence[3], precedence, version

    return max(versions, key=latest_key, default=None)
