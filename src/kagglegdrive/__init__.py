"""Google Drive for Kaggle Notebooks, with the same syntax as Colab.

from kagglegdrive import drive
drive.mount("/content/drive")
"""

from . import drive
from .errors import (
    AuthError,
    DriveError,
    KaggleGDriveError,
    LocalPathError,
    NetworkError,
    NotFoundError,
    RateLimitError,
    StorageFullError,
    SyncFailedError,
)

__version__ = "1.0.1"

__all__ = [
    "AuthError",
    "DriveError",
    "KaggleGDriveError",
    "LocalPathError",
    "NetworkError",
    "NotFoundError",
    "RateLimitError",
    "StorageFullError",
    "SyncFailedError",
    "__version__",
    "drive",
]
