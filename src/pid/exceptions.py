"""Exception hierarchy for the pid package."""


class PidFileError(Exception):
    pass


class PidFileConfigurationError(Exception):
    pass


class PidFileUnreadableError(PidFileError):
    pass


class PidFileAlreadyRunningError(PidFileError):
    def __init__(self, message: str | Exception, pid: int | None = None):
        self.message = message
        self.pid = pid


class PidFileAlreadyLockedError(PidFileError):
    pass


class PidFilePermissionError(PidFileError):
    """Raised when the pid file is refused because of who owns it."""


class PidFileHandleClosedError(PidFileError):
    """Raised when the handle or pinned file descriptor needed to reach the pid file is gone."""
