"""Exceptions. Everything raised on purpose, except ValueError for bad arguments, derives
from KaggleGDriveError.

Errors with ``fatal = True`` abort a whole sync run: retrying the next file would
fail in the same way. Other errors are recorded per file and the run continues.
"""

from __future__ import annotations


class KaggleGDriveError(Exception):
    """Base class for all errors raised by this package."""

    fatal = False


class AuthError(KaggleGDriveError):
    """Sign-in failed, was refused or has expired."""

    fatal = True


class NetworkError(KaggleGDriveError):
    """Google could not be reached."""

    fatal = True


class LocalPathError(KaggleGDriveError):
    """The local folder is missing, unusable or out of space."""

    fatal = True


class DriveError(KaggleGDriveError):
    """The Drive API returned an error."""


class NotFoundError(DriveError):
    """A Drive file or folder does not exist."""


class RateLimitError(DriveError):
    """The API rate limit was still exceeded after retries."""

    fatal = True


class StorageFullError(DriveError):
    """The Google account is out of storage."""

    fatal = True


class SyncFailedError(KaggleGDriveError):
    """Raised by ``SyncResult.raise_for_errors()``."""
