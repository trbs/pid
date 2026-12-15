"""Configuration for the pid package.

Everything that decides *where* a pid file lives and *how* an instance behaves
is settled here, on a frozen :class:`PidFileConfig`, before any filesystem
operation happens. Keeping it out of :mod:`pid.base` leaves that module to the
lifecycle of the pid file itself.
"""

import os
import enum
import codecs
import warnings
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Final

from .exceptions import PidFileConfigurationError
from .utils import (
    PIDNAME_MAX,
    determine_pid_directory,
    foreign_caller_stacklevel,
    supports_dir_fd,
)


DEFAULT_PID_DIR = determine_pid_directory()
DEFAULT_MODE = 0o644
DEFAULT_DIR_MODE = 0o755
DEFAULT_CHMOD = DEFAULT_MODE  # deprecated alias


class PinningPolicy(enum.StrEnum):
    """How the pid directory is anchored.

    ``STRICT``
        Pin at setup and never re-acquire. The descriptor is the only path
        to the directory for the lifetime of the instance, which is the
        strongest guarantee and the one to choose when the process does not
        fork. A forked child gets a dead descriptor and raises
        :class:`PidFileHandleClosedError` instead of silently re-resolving
        the path.
    ``REPIN``
        Pin at setup, and re-acquire the pin in a forked child if the
        inherited descriptor turned out to be closed. The re-acquired
        directory is verified against the identity recorded at setup, so a
        directory swapped for a symlink in between is refused. This is the
        default on platforms with ``dir_fd`` support.
    ``DISABLED``
        Never pin; resolve the path on every operation. This is the behaviour
        of the library before 4.0.0. It survives any amount of forking, but
        it re-traverses the path each time, so it gives up the containment
        guarantee. This can be useful in situations where the pid file is on
        a network filesystem or a directory that is expected to be moved
        around, but it is not recommended for general use.
    ``AUTO``
        Resolve to ``REPIN`` where ``dir_fd`` is supported, ``DISABLED``
        where it is not. Never survives construction, so ``piddir_pinning``
        always reports the policy actually in force.

    ``STRICT`` and ``REPIN`` require ``dir_fd`` support. Requesting either
    explicitly on a platform without it raises :class:`PidFileConfigurationError`
    at construction, rather than reporting a containment guarantee that cannot
    be honoured; use ``DISABLED`` (or ``AUTO``) there.
    """

    AUTO = "auto"
    STRICT = "strict"
    REPIN = "repin"
    DISABLED = "disabled"


class _UnsetType(enum.Enum):
    UNSET = enum.auto()

_UNSET: Final = _UnsetType.UNSET


@dataclass(frozen=True, slots=True)
class PidFileConfig:
    pidname: str | os.PathLike[str] | None = None
    piddir: str | os.PathLike[str] | None = None
    enforce_dotpid_postfix: bool = True
    register_term_signal_handler: bool | str | Callable[..., None] = "auto"
    register_atexit: bool = True
    lock_pidfile: bool = True
    mode: int | None = DEFAULT_MODE
    uid: int = -1
    gid: int = -1
    force_tmpdir: bool = False
    allow_samepid: bool = False
    allow_hardlink: bool = False
    allow_foreign_owner: bool = False
    encoding: str = "utf-8"
    mkdir_mode: int | None = DEFAULT_DIR_MODE
    lazy: bool = False
    piddir_pinning: PinningPolicy | str = PinningPolicy.AUTO
    create_piddir_on_setup: bool = False
    fsync: bool = False
    allow_symlink: bool = False

    # Deprecated alias for `mode`, kept for backwards compatibility
    chmod: int | None | _UnsetType = field(default=_UNSET, repr=False, compare=False)

    def __post_init__(self) -> None:
        self._resolve_deprecated_mode()
        self._validate_pidname()
        self._validate_piddir()
        self._validate_mode("mode")
        self._validate_mode("mkdir_mode")
        self._validate_posix_id("uid")
        self._validate_posix_id("gid")
        self._validate_signal_handler()
        self._validate_encoding()

        object.__setattr__(self, "piddir_pinning", self._normalize_pinning(self.piddir_pinning))
        self._validate_pinning_support()
        self._validate_platform()

    def _resolve_deprecated_mode(self) -> None:
        has_mode = self.mode is not DEFAULT_MODE
        has_chmod = self.chmod is not _UNSET

        if has_chmod:
            warnings.warn(
                "the chmod option is deprecated, use mode instead",
                DeprecationWarning,
                stacklevel=foreign_caller_stacklevel(),
            )

            if has_mode:
                raise PidFileConfigurationError("Cannot specify both 'mode' and 'chmod'; use 'mode' only")

            object.__setattr__(self, "mode", self.chmod)

    @staticmethod
    def _normalize_pinning(value: PinningPolicy | str) -> PinningPolicy:
        try:
            if not isinstance(value, (str, PinningPolicy)):
                raise ValueError("Invalid value for piddir_pinning")
            policy = PinningPolicy(value.lower() if isinstance(value, str) else str(value))
        except ValueError as exc:
            raise PidFileConfigurationError(f"piddir_pinning must be one of {', '.join(PinningPolicy)}") from exc

        if policy is PinningPolicy.AUTO:
            policy = PinningPolicy.REPIN if supports_dir_fd() else PinningPolicy.DISABLED
        return policy

    def _validate_pidname(self) -> None:
        if self.pidname is None:
            return
        if not isinstance(self.pidname, (str, os.PathLike)):
            raise PidFileConfigurationError("pidname must be a string or path-like object, or None")
        try:
            pidname = os.fspath(self.pidname)
        except TypeError as exc:
            raise PidFileConfigurationError("pidname must resolve to a string path") from exc
        if not isinstance(pidname, str):
            raise PidFileConfigurationError("pidname must resolve to a string path")
        if len(pidname) > PIDNAME_MAX:
            raise PidFileConfigurationError(f"pidname must be at most {PIDNAME_MAX} characters")

    def _validate_piddir(self) -> None:
        if self.piddir is not None and not isinstance(self.piddir, (str, os.PathLike)):
            raise PidFileConfigurationError("piddir must be a path or None")

    def _validate_mode(self, field_name: str) -> None:
        value = getattr(self, field_name)
        if value is None:
            return
        if isinstance(value, bool) or not isinstance(value, int):
            raise PidFileConfigurationError(f"{field_name} must be an int or None")
        if not 0 <= value <= 0o7777:
            raise PidFileConfigurationError(f"{field_name} must be a mode between 0o0000 and 0o7777")

    def _validate_posix_id(self, field_name: str) -> None:
        value = getattr(self, field_name)
        if isinstance(value, bool) or not isinstance(value, int) or value < -1:
            raise PidFileConfigurationError(f"{field_name} must be a {field_name} or -1")

    def _validate_signal_handler(self) -> None:
        handler = self.register_term_signal_handler
        if not isinstance(handler, (bool, str)) and not callable(handler):
            raise PidFileConfigurationError("register_term_signal_handler must be a bool, a string or a callable")

    def _validate_encoding(self) -> None:
        try:
            codecs.lookup(self.encoding)
        except LookupError as exc:
            raise PidFileConfigurationError(f"unsupported encoding: {self.encoding}") from exc

    def _validate_pinning_support(self) -> None:
        if self.piddir_pinning in (PinningPolicy.STRICT, PinningPolicy.REPIN) and not supports_dir_fd():
            raise PidFileConfigurationError(
                f"piddir_pinning={self.piddir_pinning} requires dir_fd support, which this platform does not provide; "
                "use PinningPolicy.DISABLED"
            )

    def _validate_platform(self) -> None:
        """Hook for platform specific validation; runs before any side effect."""
