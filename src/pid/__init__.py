import sys
import importlib.metadata
from .exceptions import (
    PidFileError,
    PidFileConfigurationError,
    PidFileUnreadableError,
    PidFileAlreadyRunningError,
    PidFileAlreadyLockedError,
    PidFilePermissionError,
)
from .base import (
    DEFAULT_PID_DIR,
    PID_CHECK_EMPTY,
    PID_CHECK_NOFILE,
    PID_CHECK_SAMEPID,
    PID_CHECK_NOTRUNNING,
)

if sys.platform == "win32":
    from .win32 import PidFile  # NOQA
else:
    from .posix import PidFile  # NOQA

try:
    __version__ = importlib.metadata.version("pid")
except importlib.metadata.PackageNotFoundError:
    # Not installed (e.g. running from a bare source checkout): fall back so
    # the public pid.__version__ attribute keeps working.
    __version__ = "0.0.0.dev0"

__all__ = [
    '__version__',
    'DEFAULT_PID_DIR',
    'PID_CHECK_EMPTY',
    'PID_CHECK_NOFILE',
    'PID_CHECK_SAMEPID',
    'PID_CHECK_NOTRUNNING',
    'PidFile',
    'PidFileError',
    'PidFileConfigurationError',
    'PidFileUnreadableError',
    'PidFileAlreadyRunningError',
    'PidFileAlreadyLockedError',
    'PidFilePermissionError',
]
