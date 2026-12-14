import os
import errno
import fcntl
import logging
from typing import TextIO

from .base import PidFileBase
from .exceptions import (
    PidFileAlreadyRunningError,
)


logger = logging.getLogger(__name__)


class PidFile(PidFileBase):
    __slots__ = ()

    def _pid_exists(self, pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except OSError as exc:
            if exc.errno == errno.ESRCH:
                # this pid is not running
                return False
            raise PidFileAlreadyRunningError(exc)
        return True

    def _flock(self, fh: TextIO) -> None:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _chmod(self, fh: TextIO) -> None:
        mode = self._config.mode
        if mode:
            logger.debug("%r chmod pidfile to %o", self, mode)
            os.fchmod(fh.fileno(), mode)

    def _chown(self, fh: TextIO) -> None:
        if self._config.uid >= 0 or self._config.gid >= 0:
            logger.debug("%r chown pidfile to %d:%d", self, self._config.uid, self._config.gid)
            os.fchown(fh.fileno(), self._config.uid, self._config.gid)
