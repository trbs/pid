import os
import errno
import fcntl
from .base import PidFileBase
from .exceptions import (
    PidFileAlreadyRunningError,
    PidFileError,
)


class PidFile(PidFileBase):
    def _pid_exists(self, pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except OSError as exc:
            if exc.errno == errno.ESRCH:
                # this pid is not running
                return False
            raise PidFileAlreadyRunningError(exc)
        return True

    def _flock(self, fileno: int) -> None:
        if not self.fh:
            raise PidFileError("Cannot lock pid file because file handle is not set")
        fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _chmod(self) -> None:
        if self.chmod:
            if not self.fh:
                raise PidFileError("Cannot chmod pid file because file handle is not set")
            os.fchmod(self.fh.fileno(), self.chmod)

    def _chown(self) -> None:
        if self.uid >= 0 or self.gid >= 0:
            if not self.fh:
                raise PidFileError("Cannot chown pid file because file handle is not set")
            os.fchown(self.fh.fileno(), self.uid, self.gid)
