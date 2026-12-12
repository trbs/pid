from typing import Any, TextIO

import msvcrt  # NOQA
# Using psutil library for windows instead of os.kill call
import psutil  # type: ignore[import-untyped]
from .base import DEFAULT_CHMOD, DEFAULT_DIR_MODE, PidFileBase
from .exceptions import (
    PidFileAlreadyRunningError,
    PidFileConfigurationError,
    PidFileError,
)


class PidFile(PidFileBase):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super(PidFile, self).__init__(*args, **kwargs)
        if self.allow_samepid:
            raise PidFileConfigurationError("Flag allow_samepid is not supported on non-POSIX systems")

        if self.chmod and self.chmod != DEFAULT_CHMOD:
            raise PidFileConfigurationError("chmod is not supported on non-POSIX systems")

        if self.uid >= 0 or self.gid >= 0:
            raise PidFileConfigurationError("chown is not supported on non-POSIX systems")

        if self.mkdir_mode is not None and self.mkdir_mode != DEFAULT_DIR_MODE:
            raise PidFileConfigurationError("mkdir_mode is not supported on non-POSIX systems")

    def _inner_check(self, fh: TextIO) -> str:
        # Try to read from file to check if it is locked by the same process
        try:
            fh.seek(0)
            fh.read(1)
        except IOError as exc:
            self.close(fh=fh, cleanup=False)
            if exc.errno == 13:
                raise PidFileAlreadyRunningError(exc)
            raise
        return super(PidFile, self)._inner_check(fh)

    def _pid_exists(self, pid: int) -> bool:
        return bool(psutil.pid_exists(pid))

    def _flock(self, fileno: int) -> None:
        if not self.fh:
            raise PidFileError("Cannot lock pid file because file handle is not set")
        msvcrt.locking(self.fh.fileno(), msvcrt.LK_NBLCK, 1) # type: ignore
        # Try to read from file to check if it is actually locked
        self.fh.seek(0)
        self.fh.read(1)

    def _chmod(self) -> None:
        pass

    def _chown(self) -> None:
        pass
