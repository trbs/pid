from dataclasses import dataclass
import logging
from typing import TextIO

import msvcrt  # NOQA
# Using psutil library for windows instead of os.kill call
import psutil  # type: ignore[import-untyped]
from .base import PidFileBase
from .config import DEFAULT_DIR_MODE, DEFAULT_MODE, PidFileConfig
from .exceptions import (
    PidFileAlreadyRunningError,
    PidFileConfigurationError,
)


logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PidFileConfigWin32(PidFileConfig):
    """Windows refuses the options that have no meaning there."""

    def _validate_platform(self) -> None:
        if self.allow_samepid:
            raise PidFileConfigurationError("Flag allow_samepid is not supported on non-POSIX systems")

        if self.mode is not None and self.mode != DEFAULT_MODE:
            raise PidFileConfigurationError("mode is not supported on non-POSIX systems")

        if self.uid >= 0 or self.gid >= 0:
            raise PidFileConfigurationError("chown is not supported on non-POSIX systems")

        if self.mkdir_mode is not None and self.mkdir_mode != DEFAULT_DIR_MODE:
            raise PidFileConfigurationError("mkdir_mode is not supported on non-POSIX systems")


class PidFile(PidFileBase):
    """The Windows PidFile."""

    __slots__ = ()

    _config_class = PidFileConfigWin32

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

    def _flock(self, fh: TextIO) -> None:
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore
        # Try to read from file to check if it is actually locked
        fh.seek(0)
        fh.read(1)

    def _chmod(self, fh: TextIO) -> None:
        pass

    def _chown(self, fh: TextIO) -> None:
        pass
