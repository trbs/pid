import os
import sys
import errno
import functools
import signal
import logging
import stat
import tempfile
from collections.abc import Callable
from types import TracebackType
from typing import Any, TextIO, Self, Literal

from .config import (
    DEFAULT_DIR_MODE,
    DEFAULT_MODE,
    DEFAULT_PID_DIR,
    PinningPolicy,
    PidFileConfig,
    _UNSET,
    _UnsetType,
)
from .exceptions import (
    PidFileAlreadyLockedError,
    PidFileAlreadyRunningError,
    PidFileConfigurationError,
    PidFileError,
    PidFileHandleClosedError,
    PidFilePermissionError,
    PidFileUnreadableError,
)
from .utils import (
    effective_access,
    has_separator,
    is_within_directory,
    lstat_or_none,
    make_pid_directory,
    nofollow_errnos,
    pin_directory,
    register_weak_at_fork,
    register_weak_atexit,
    supports_dir_fd,
    symlink_is_trusted,
    trusted_uids,
    validate_pidname,
    PID_T_MAX,
)


O_NOFOLLOW_ERRNOS = nofollow_errnos()
PID_CHECK_EMPTY = "PID_CHECK_EMPTY"
PID_CHECK_NOFILE = "PID_CHECK_NOFILE"
PID_CHECK_SAMEPID = "PID_CHECK_SAMEPID"
PID_CHECK_NOTRUNNING = "PID_CHECK_NOTRUNNING"

logger = logging.getLogger(__name__)


class PidFileBase:
    """Base class for the platform specific PidFile implementations."""

    _config: PidFileConfig
    __filename: str | None
    __fh: TextIO | None
    __fh_identity: tuple[int, int] | None
    __is_setup: bool
    __need_cleanup: bool
    __cleanup_pid: int | None
    __pid: int | None
    __pidname: str | None
    __piddir: str | None
    __piddir_fd: int | None
    __piddir_identity: tuple[int, int] | None
    __piddir_pid: int | None
    __piddir_pinned: bool
    __cleanup_registered: bool
    __created_symlink_target: str | None

    __slots__ = (
        "_config",
        "__filename",
        "__fh",
        "__fh_identity",
        "__is_setup",
        "__need_cleanup",
        "__cleanup_pid",
        "__pid",
        "__pidname",
        "__piddir",
        "__piddir_fd",
        "__piddir_identity",
        "__piddir_pid",
        "__piddir_pinned",
        "__cleanup_registered",
        "__created_symlink_target",
        "__weakref__",
    )

    _config_class = PidFileConfig

    def __init__(
        self,
        pidname: str | os.PathLike[str] | None = None,
        piddir: str | os.PathLike[str] | None = None,
        enforce_dotpid_postfix: bool = True,
        register_term_signal_handler: bool | str | Callable[..., None] = "auto",
        register_atexit: bool = True,
        lock_pidfile: bool = True,
        mode: int | None = DEFAULT_MODE,
        uid: int = -1,
        gid: int = -1,
        force_tmpdir: bool = False,
        allow_samepid: bool = False,
        allow_hardlink: bool = False,
        allow_foreign_owner: bool = False,
        encoding: str = "utf-8",
        mkdir_mode: int | None = DEFAULT_DIR_MODE,
        lazy: bool = False,
        piddir_pinning: PinningPolicy | str = PinningPolicy.AUTO,
        create_piddir_on_setup: bool = False,
        fsync: bool = False,
        allow_symlink: bool = False,
        chmod: int | None | _UnsetType = _UNSET,
    ):
        config = self._config_class(
            pidname=pidname,
            piddir=piddir,
            enforce_dotpid_postfix=enforce_dotpid_postfix,
            register_term_signal_handler=register_term_signal_handler,
            register_atexit=register_atexit,
            lock_pidfile=lock_pidfile,
            mode=mode,
            uid=uid,
            gid=gid,
            force_tmpdir=force_tmpdir,
            allow_samepid=allow_samepid,
            allow_hardlink=allow_hardlink,
            allow_foreign_owner=allow_foreign_owner,
            encoding=encoding,
            mkdir_mode=mkdir_mode,
            lazy=lazy,
            piddir_pinning=piddir_pinning,
            create_piddir_on_setup=create_piddir_on_setup,
            fsync=fsync,
            allow_symlink=allow_symlink,
            chmod=chmod,
        )
        self._config = config
        self.__filename = None
        self.__fh = None
        self.__fh_identity = None
        self.__is_setup = False
        self.__need_cleanup = False
        self.__cleanup_pid = None
        self.__pid = None
        self.__pidname = None
        self.__piddir = None
        self.__piddir_fd = None
        self.__piddir_identity = None
        self.__piddir_pid = None
        self.__piddir_pinned = False
        self.__cleanup_registered = False
        self.__created_symlink_target = None

        if not config.lazy:
            self.setup()

    @property
    def config(self) -> PidFileConfig:
        return self._config

    @property
    def pid(self) -> int | None:
        return self.__pid

    @property
    def filename(self) -> str | None:
        return self.__filename

    @property
    def pidname(self) -> str | None:
        return self.__pidname

    @property
    def piddir(self) -> str | None:
        return self.__piddir

    def setup(self) -> None:
        if not self.__is_setup:
            logger.debug("%r entering setup", self)
            try:
                if self.__filename is None:
                    piddir, pidname, filename = self._resolve_location()
                    self.__piddir = piddir
                    self.__pidname = pidname
                    self.__filename = filename

                if self._config.create_piddir_on_setup:
                    self._ensure_piddir()
                elif self.__piddir is not None and lstat_or_none(self.__piddir) is not None:
                    # The directory is already there, so nothing has to be
                    # created to validate and anchor it.
                    self._validate_piddir(self.__piddir)
                    self._pin_piddir(self.__piddir)
            except Exception:
                self._release_piddir_fd()
                raise

            # setup should only be performed once
            self.__is_setup = True

    def _resolve_location(self) -> tuple[str, str, str]:
        config = self._config
        pidname = config.pidname
        piddir = config.piddir
        if pidname is not None:
            pidname = os.fspath(pidname)
        if piddir is not None:
            piddir = os.fspath(piddir)
        if pidname is None:
            argv_basename = os.path.basename(sys.argv[0]) if sys.argv else ""
            if not argv_basename:
                # An empty basename would yield the hidden, colliding name
                # '.pid'. Refusing it keeps every pid file both visible and
                # explicitly attributable to the process that owns it.
                raise PidFileConfigurationError(
                    f"Cannot derive a pid file name from sys.argv[0] '{sys.argv[0]}': "
                    "no file name could be determined; pass an explicit pidname")
            pidname = f"{argv_basename}.pid"
        if config.enforce_dotpid_postfix and not pidname.endswith(".pid"):
            pidname = f"{pidname}.pid"

        if has_separator(pidname):
            if piddir is not None:
                raise PidFileConfigurationError(
                    f"Pid file name '{pidname}' must not contain a path separator when piddir is set; "
                    "pass the directory in piddir and the file name in pidname")
            piddir, pidname = os.path.split(pidname)

        validate_pidname(pidname)

        if piddir is None:
            if config.force_tmpdir:
                piddir = tempfile.gettempdir()
            else:
                piddir = DEFAULT_PID_DIR

        filename = os.path.abspath(os.path.join(piddir, pidname))

        return piddir, pidname, filename

    def _ensure_piddir(self) -> None:
        piddir = self.__piddir
        if piddir is None:  # pragma: no cover - setup() always resolves first
            raise PidFileError("Cannot prepare pid directory because piddir is not set")

        # A forked child inherits the pin, or has to re-acquire it under the
        # ``repin`` policy, before anything else looks at the directory.
        self._repin_if_forked()

        if self.__piddir_pinned:
            if self.__piddir_fd is None:
                # The pin was deliberately given back; recreating the directory
                # to get it back would defeat _release_piddir_fd() (CWE-59).
                raise PidFileHandleClosedError(
                    f"Cannot prepare pid directory '{piddir}' because the pid directory "
                    "descriptor was released; construct a new PidFile")
            return

        self._create_piddir(piddir)
        self._validate_piddir(piddir, require_write=True)
        self._pin_piddir(piddir)

    def _create_piddir(self, piddir: str) -> None:
        if lstat_or_none(piddir) is not None:
            return

        try:
            make_pid_directory(piddir, self._config.mkdir_mode)
        except OSError as exc:
            if exc.errno == errno.EEXIST:
                # Somebody else won the creation race, find out what is there now.
                if lstat_or_none(piddir) is not None:
                    # Something is there, let _validate_piddir() judge it.
                    return
            raise

    def _adopt_piddir_if_present(self) -> None:
        piddir = self.__piddir
        if piddir is None or self.__piddir_pinned or self.__piddir_fd is not None:
            return
        if self._config.piddir_pinning is PinningPolicy.DISABLED or not supports_dir_fd():
            return
        if lstat_or_none(piddir) is None:
            return

        self._validate_piddir(piddir)
        self._pin_piddir(piddir)

    def _validate_piddir(self, piddir: str, require_write: bool = False) -> None:
        st = lstat_or_none(piddir)

        if st is not None and stat.S_ISLNK(st.st_mode):
            parent_st = lstat_or_none(os.path.dirname(os.path.abspath(piddir)))
            if parent_st is None or not symlink_is_trusted(st, parent_st):
                raise PidFileError(
                    f"Refusing to use pid file directory '{piddir}' because it is an untrusted symbolic link")
            st = os.stat(piddir)

        if st is None or not stat.S_ISDIR(st.st_mode):
            raise IOError(f"Pid file directory '{piddir}' exists but is not a directory")

        if not effective_access(piddir, os.R_OK):
            raise IOError(f"Pid file directory '{piddir}' cannot be read")
        if require_write and not effective_access(piddir, os.W_OK | os.X_OK):
            raise IOError(f"Pid file directory '{piddir}' cannot be written to")

        # O_NOFOLLOW only protects the last path component, so make sure the
        # pid file was not redirected out of the pid directory by a symlinked
        # intermediate directory (CWE-59). allow_symlink gives that up on
        # purpose: the pid file is then allowed to resolve outside piddir.
        if not self._config.allow_symlink:
            real_piddir = os.path.realpath(piddir)
            real_filename = os.path.realpath(self.__filename or "")
            if self.__filename and not is_within_directory(real_filename, real_piddir):
                raise PidFileError(
                    f"Pid file '{self.__filename}' resolves outside of pid file directory '{piddir}'")

    def _pin_piddir(self, piddir: str) -> None:
        if self.__piddir_pinned:
            return
        if self._config.piddir_pinning is PinningPolicy.DISABLED or not supports_dir_fd():
            return

        try:
            fd = pin_directory(piddir)
        except OSError as exc:
            raise IOError(f"Pid file directory '{piddir}' cannot be pinned: {exc.strerror}") from exc

        # The identity of what was validated has to be recorded alongside
        # the descriptor. pin_directory() only compares its own descriptor
        # against the path, and both follow symlinks, so on its own it
        # cannot tell a swapped-in directory from the one asked for. The
        # inode recorded here is what lets a forked child refuse a
        # re-pinned victim (CWE-59).
        st = os.fstat(fd)
        self.__piddir_identity = (st.st_ino, st.st_dev)
        self.__piddir_pid = os.getpid()
        self.__piddir_fd = fd
        self.__piddir_pinned = True

    def _repin_if_forked(self) -> None:
        """Re-acquire the pid directory pin in a forked child."""

        if self._config.piddir_pinning is not PinningPolicy.REPIN:
            return

        if self.__piddir_identity is None or self.__piddir is None:
            return

        pid = os.getpid()
        if self.__piddir_pid == pid:
            # Same process as the one that pinned.
            return

        fd = self.__piddir_fd
        if fd is not None:
            try:
                st = os.fstat(fd)
            except OSError:
                st = None
            if st is not None and stat.S_ISDIR(st.st_mode):
                self.__piddir_pid = pid
                return

        try:
            new_fd = pin_directory(self.__piddir)
        except OSError as exc:
            raise PidFileHandleClosedError(
                f"Cannot re-pin pid directory '{self.__piddir}' after fork: {exc.strerror}") from exc

        st = os.fstat(new_fd)
        if (st.st_ino, st.st_dev) != self.__piddir_identity:
            os.close(new_fd)
            raise PidFileError(
                f"Refusing to re-pin pid directory '{self.__piddir}' after fork: inode changed from "
                f"{self.__piddir_identity} to {(st.st_ino, st.st_dev)}")

        self.__piddir_fd = new_fd
        self.__piddir_pid = pid

    def _open_pidfile(self, create: bool = False) -> TextIO:
        """Open the pid file"""
        # NB: no O_TRUNC/O_EXCL for the create path -- the file is only truncated
        # by create(), after check() has cleared it, and stale pidfiles have to
        # stay reusable.
        # NB: no O_APPEND either. Append would send every write to the end of the
        # file no matter where we seek, which is what forced the
        # truncate-before-write ordering that leaves a 0 byte window (CWE-365).
        flags = (os.O_RDWR | os.O_CREAT) if create else os.O_RDONLY
        mode: Literal["r", "r+"] = "r+" if create else "r"
        purpose = "creating" if create else "checking"

        if not self.__filename:
            raise PidFileError("Cannot open pid file because filename is not set")

        self._repin_if_forked()

        if self.__piddir_pinned and self.__piddir_fd is None:
            # Pinning was acquired and the pin is gone: either it was
            # released in this very process or a forked child under ``strict``
            # lost it. Neither may fall back to the path (CWE-59). An
            # instance that never pinned -- a missing piddir first reached by
            # check() -- is a different state and is handled by _ensure_piddir()
            # in create().
            raise PidFileHandleClosedError(
                f"Cannot open pid file '{self.__filename}' for {purpose} because the pid directory "
                "descriptor was released; construct a new PidFile")

        if self.__piddir_fd is None and not self.__piddir_pinned:
            # Setup deferred the pin because piddir did not exist at that
            # point. If it exists now, anchor to it before opening: that keeps
            # the containment guarantee without writing anything, and keeps a
            # monitoring loop working when the service creates its directory
            # after this instance was constructed.
            self._adopt_piddir_if_present()

        if self.__piddir_fd is None and self._config.piddir_pinning is PinningPolicy.STRICT:
            # ``strict`` promises the path is never consulted again. With no
            # directory to anchor to there is nothing to open through, so
            # honour the promise instead of quietly downgrading to a racy path
            # based open. Reaching this means the directory appeared and
            # disappeared again between the stat and here.
            raise PidFileHandleClosedError(
                f"Cannot open pid file '{self.__filename}' for {purpose} because piddir_pinning=strict "
                "has no pid directory descriptor yet; call create() or construct a new PidFile")

        # O_NOFOLLOW is not available on all platforms (e.g. Windows), where
        # this racy check is the only protection we can offer.
        if not self._config.allow_symlink:
            if not hasattr(os, "O_NOFOLLOW") and os.path.islink(self.__filename):
                raise PidFileError(
                    f"Refusing to use pid file '{self.__filename}' for {purpose} because it is a symbolic link")

            flags |= getattr(os, "O_NOFOLLOW", 0)

        file_mode = 0o600 if self._config.mode is not None else 511
        try:
            if self.__piddir_fd is not None and self.__pidname is not None:
                # Created 0o600 on purpose: _chmod() widens it again once pid
                # owns the file, so the file is never briefly world readable
                # while it still could be a symlink to someone else's file.
                fd = os.open(self.__pidname, flags, file_mode, dir_fd=self.__piddir_fd)
            else:
                # No pin: the platform has no dir_fd support (Windows), so this
                # is the only open available and it follows symlinks.
                fd = os.open(self.__filename, flags, file_mode)
        except OSError as exc:
            if exc.errno in O_NOFOLLOW_ERRNOS:
                # With allow_symlink the flag is not set, so these errnos can no
                # longer mean "we refused a link"; they mean the link genuinely
                # loops and there is no file to be had.
                if self._config.allow_symlink:
                    raise PidFileError(
                        f"Pid file '{self.__filename}' could not be opened for {purpose}: "
                        "the symbolic link does not resolve to a file") from exc
                raise PidFileError(
                    f"Refusing to use pid file '{self.__filename}' for {purpose} because it is a symbolic link")
            if exc.errno == errno.EBADF and self.__piddir_fd is not None:
                # EBADF here can only come from the directory descriptor: the
                # pin was closed behind our back. Report it as a released pin
                # rather than as an unexplained error, and do not retry by path
                # (CWE-59).
                raise PidFileHandleClosedError(
                    f"Cannot open pid file '{self.__filename}' for {purpose} because the pid directory "
                    "descriptor was closed; construct a new PidFile") from exc
            raise

        try:
            self._validate_pidfile_fd(fd, purpose, writable=mode != "r")
        except BaseException:
            # The descriptor is ours alone at this point, so close it before
            # propagating the refusal.
            os.close(fd)
            raise

        try:
            return open(fd, mode, encoding=self._config.encoding, closefd=True)
        except Exception:
            # os.fdopen() does not take ownership of the descriptor when it
            # fails, so close it here to avoid leaking it.
            os.close(fd)
            raise

    def _register_cleanup(self) -> None:
        if self.__cleanup_registered:
            return
        self.__cleanup_registered = True

        self._register_term_signal()

        if self._config.register_atexit:
            register_weak_atexit(self)

        register_weak_at_fork(self, "_disarm_after_fork")

    def _disarm_after_fork(self) -> None:
        """Make a forked child inert with respect to the parent's pid file."""
        self.__need_cleanup = False

    def _register_term_signal(self) -> None:
        register_term_signal_handler = self._config.register_term_signal_handler
        if register_term_signal_handler == "auto":
            if signal.getsignal(signal.SIGTERM) == signal.SIG_DFL:
                register_term_signal_handler = True
            else:
                register_term_signal_handler = False

        if callable(register_term_signal_handler):
            signal.signal(signal.SIGTERM, register_term_signal_handler)
        elif register_term_signal_handler:
            # Register TERM signal handler to make sure atexit runs on TERM signal
            def sigterm_noop_handler(*args, **kwargs):
                raise SystemExit(1)

            signal.signal(signal.SIGTERM, sigterm_noop_handler)

    def _pidfile_unreadable(self, fh: TextIO, reason: str) -> PidFileUnreadableError:
        if fh is not self.__fh:
            # Transient handle from check(): nothing is locked through it.
            self.close(fh=fh, cleanup=False)
        # Never interpolate the content: it reaches the exception message and
        # then the logs (CWE-209).
        return PidFileUnreadableError(f"Pid file '{self.__filename}' {reason}")

    def _inner_check(self, fh: TextIO) -> str:
        try:
            fh.seek(0)
            pid_str = fh.read(16).split("\n", 1)[0].strip()
        except IOError as exc:
            raise self._pidfile_unreadable(fh, "could not be read") from exc

        if not pid_str:
            return PID_CHECK_EMPTY

        # create() only ever writes ASCII digits, so anything else means the
        # file was tampered with or corrupted (CWE-20). Coercing it is not
        # safe: int() accepts '-1', '+42', '1_000' and non-ASCII digits, and a
        # negative value reaching kill(2) signals every process the caller is
        # allowed to signal. Validate the text, then the value, and only then
        # let it near _pid_exists().
        if not (pid_str.isascii() and pid_str.isdigit()):
            raise self._pidfile_unreadable(fh, "does not contain a valid pid")

        pid = int(pid_str)
        if pid <= 0 or pid > PID_T_MAX:
            raise self._pidfile_unreadable(fh, "contains an out of range pid")

        if self._config.allow_samepid and self.__pid == pid:
            return PID_CHECK_SAMEPID

        try:
            if self._pid_exists(pid):
                raise PidFileAlreadyRunningError(f"Program already running with pid: {pid}", pid=pid)
            else:
                return PID_CHECK_NOTRUNNING
        except PidFileAlreadyRunningError:
            self.close(fh=fh, cleanup=False)
            raise

    def _pid_exists(self, pid: int) -> bool:
        raise NotImplementedError()

    def _validate_pidfile_fd(self, fd: int, purpose: str, writable: bool = True) -> None:
        if self.__filename is None:
            raise PidFileError("Cannot validate pid file because filename is not set")
        st = os.fstat(fd)

        if not stat.S_ISREG(st.st_mode):
            raise PidFileError(
                f"Refusing to use pid file '{self.__filename}' for {purpose} because it is not a regular file")

        # A pre-existing pid file owned by somebody else is not ours to modify.
        if st.st_uid not in trusted_uids(self._config.uid):
            if writable:
                raise PidFilePermissionError(
                    f"Refusing to use pid file '{self.__filename}' for {purpose} because it is owned by another user")
            if not self._config.allow_foreign_owner:
                raise PidFilePermissionError(
                    f"Refusing to use pid file '{self.__filename}' for {purpose} because it is owned by another user "
                    "(pass allow_foreign_owner=True to read a pid file published by another user)")

        # st_nlink is not meaningful on platforms without hardlink semantics.
        if not self._config.allow_hardlink and getattr(st, "st_nlink", 1) != 1:
            raise PidFileError(
                f"Refusing to use pid file '{self.__filename}' for {purpose} because it is hard linked")

    def _flock(self, fh: TextIO) -> None:
        raise NotImplementedError()

    def _chmod(self, fh: TextIO) -> None:
        raise NotImplementedError()

    def _chown(self, fh: TextIO) -> None:
        raise NotImplementedError()

    def _stat_pidfile(self) -> os.stat_result | None:
        self._repin_if_forked()

        if self.__piddir_fd is not None and self.__pidname is not None:
            try:
                return os.stat(self.__pidname, dir_fd=self.__piddir_fd, follow_symlinks=False)
            except OSError:
                return None

        if not self.__filename:
            return None
        try:
            return os.lstat(self.__filename)
        except OSError:
            return None

    def _resolve_dangling_target(self) -> str | None:
        """Return the target path if the pid file name is a dangling symlink."""
        filename = self.__filename
        if filename is None:
            return None

        st = lstat_or_none(filename)
        if st is None or not stat.S_ISLNK(st.st_mode):
            return None

        try:
            os.stat(filename)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                return os.path.realpath(filename)
            # Cannot tell whether the target exists, so assume it is not ours.
            return None
        return None

    def _empty_symlinked_target(self, fh: TextIO) -> None:
        """Empty the file behind a symlinked pid file name instead of removing it.

        If the target file exists before it is not ours to remove.
        Since we already write the pid to it, we can empty it to avoid leaving
        a stale pid behind.
        """
        if not self._config.allow_symlink or self.__created_symlink_target is not None:
            return

        st = self._stat_pidfile()
        if st is None or not stat.S_ISLNK(st.st_mode):
            return

        try:
            fh.seek(0)
            fh.truncate()
        except (OSError, ValueError) as exc:
            # Best effort: the target is somebody else's file and may well be
            # read-only to us. Failing here must not fail close().
            logger.debug("%r could not empty the pid file behind the symlink: %s", self, exc)

    def _remove_created_symlink_target(self) -> None:
        """Remove the file create() made behind a dangling symlink."""
        target = self.__created_symlink_target
        self.__created_symlink_target = None
        if target is None:
            return

        try:
            st = os.stat(target)
        except FileNotFoundError:
            return
        except OSError as exc:
            logger.debug("%r could not stat the pid file it created at %s: %s", self, target, exc)
            return

        current = (st.st_ino, st.st_dev)
        if self.__fh_identity is not None and current != self.__fh_identity:
            logger.debug(
                "%r leaving pid file in place: inode changed from %s to %s",
                self, self.__fh_identity, current)
            return

        os.unlink(target)

    def _remove_pidfile(self) -> None:
        if self.__cleanup_pid is not None and os.getpid() != self.__cleanup_pid:
            # Only the process that armed cleanup may remove the file. A forked
            # child inherits the instance, the recorded inode and the atexit hook,
            # and the inode guard below cannot help: it is genuinely the same file.
            # Without this check a child that exits via sys.exit() deletes the
            # parent's live pid file (CWE-664). os.getpid() is constant for the
            # life of a process, so a mismatch here can only mean a fork.
            logger.debug(
                "%r leaving pid file in place: cleanup armed by pid %d, running as pid %d",
                self, self.__cleanup_pid, os.getpid())
            return

        st = self._stat_pidfile()
        if st is None:
            return

        if self._config.allow_symlink:
            # With allow_symlink the name is allowed to be a symlink, and a
            # symlink is never ours to remove as PidFile does not create symlinks.
            # The only file we may remove is the one create() made behind a
            # dangling link. Everything else is left exactly as we found it.
            if stat.S_ISLNK(st.st_mode):
                self._remove_created_symlink_target()
                return

        if not stat.S_ISREG(st.st_mode):
            return

        if self.__fh_identity is not None:
            # Guard against deleting somebody else's file (CWE-59).
            # If we recorded the inode we created, refuse to unlink anything that has
            # since been swapped in the time before running _remove_pidfile(), otherwise
            # we might be deleting a planted file (CWE-367).
            current = (st.st_ino, st.st_dev)
            if current != self.__fh_identity:
                logger.debug(
                    "%r leaving pid file in place: inode changed from %s to %s",
                    self, self.__fh_identity, current)
                return

        if self.__piddir_fd is not None and self.__pidname is not None:
            os.unlink(self.__pidname, dir_fd=self.__piddir_fd)
        elif self.__filename:
            os.remove(self.__filename)

    def check(self) -> str:
        self.setup()

        logger.debug("%r check pidfile: %s", self, self.__filename)

        if self.__fh is None:
            st = self._stat_pidfile()
            # A symlink is deliberately not filtered out here: reporting
            # PID_CHECK_NOFILE would hide the tampering, and _open_pidfile()
            # owns the refusal message (CWE-59).
            if st is None or (not stat.S_ISREG(st.st_mode) and not stat.S_ISLNK(st.st_mode)):
                return PID_CHECK_NOFILE

            try:
                fh_ctx = self._open_pidfile()
            except OSError as exc:
                # With allow_symlink a dangling link is a legitimate state the
                # operator declared, and open() reports it as ENOENT: there is
                # genuinely no pid file to read. Without the flag the same link
                # is refused as tampering, so this only triggers when the knob
                # is on. PidFileError subclasses are not OSError, so the
                # refusal messages pass through untouched.
                if exc.errno in (errno.ENOENT, errno.ENOTDIR) and self._config.allow_symlink:
                    return PID_CHECK_NOFILE
                raise
            with fh_ctx as fh:
                return self._inner_check(fh)

        return self._inner_check(self.__fh)

    def create(self) -> Self:
        self.setup()

        # The pid is resolved here rather than in setup(): a process that
        # forks after constructing the PidFile must record the pid of whoever
        # actually owns the file, not the pid of the parent that built it.
        pid = os.getpid()
        if not isinstance(pid, int) or pid <= 0:
            raise PidFileError("Cannot create pid file because pid number is not detected or set")
        self.__pid = pid

        logger.debug("%r create pidfile: %s", self, self.__filename)

        # Creating the pid directory belongs here and nowhere earlier: this is
        # the first point where the caller has actually asked for a pid file
        # to exist, so only here may a missing piddir be created and pinned.
        self._ensure_piddir()

        # Reuse the handle we already hold. Opening a second descriptor for the
        # same file would orphan the first: the flock of an open file
        # description is only released when that descriptor is closed, so an
        # unreachable descriptor keeps the lock for the life of the process and
        # close() can no longer give it back (CWE-775, CWE-367).
        fh = self.__fh
        if fh is not None:
            if not self._config.allow_samepid:
                # Re-creating without allow_samepid is a second claim on the
                # lock and is refused. The handle we hold is
                # closed here rather than abandoned: that is what releases the
                # lock, and what lets close() remove the file again.
                self.__fh = None
                try:
                    fh.close()
                except (IOError, OSError, ValueError):
                    pass
                raise PidFileAlreadyLockedError("Pid file is already locked by this process")

            try:
                st = os.fstat(fh.fileno())
            except (OSError, ValueError):
                # Closed behind our back: nothing to reuse, and nothing to release.
                self.__fh = None
                self.__fh_identity = None
                fh = None
            else:
                if self.__fh_identity is not None and (st.st_ino, st.st_dev) != self.__fh_identity:
                    # The handle no longer names the file we claimed.
                    self.__fh = None
                    self.__fh_identity = None
                    try:
                        fh.close()
                    except OSError:
                        pass
                    fh = None

        if fh is None:
            # With allow_symlink, a dangling link means the file behind it does
            # not exist yet and open(O_CREAT) will make it so that file is ours
            # and cleanup may remove it so record the target path to remove it later.
            created_symlink_target = self._resolve_dangling_target() if self._config.allow_symlink else None

            fh = self._open_pidfile(create=True)
            self.__fh = fh
            self.__created_symlink_target = created_symlink_target
            # Remember which inode we actually took ownership of, so close() can
            # tell our file from one that was swapped in later (CWE-367).
            st = os.fstat(fh.fileno())
            self.__fh_identity = (st.st_ino, st.st_dev)

        # There is now something of ours on disk and locked by us, so arm the
        # cleanup hooks.
        self._register_cleanup()

        lock_success = False
        if self._config.lock_pidfile:
            try:
                self._flock(fh)
                lock_success = True
            except IOError as exc:
                if not self._config.allow_samepid:
                    # Close our handle, but deliberately keep the pinned
                    # directory descriptor: a retry of create() must stay
                    # contained to the validated inode instead of falling back
                    # to the racy path based open (CWE-59).
                    self.__fh = None
                    fh.close()
                    raise PidFileAlreadyLockedError(exc)

        check_result = self.check()
        if check_result == PID_CHECK_SAMEPID:
            return self

        if self._config.lock_pidfile and not lock_success:
            # We failed to lock the file, but check() did not find our pid in
            # it. That means another process has the lock and is running, so
            # we cannot create a new pidfile.
            self.__fh = None
            fh.close()
            raise PidFileAlreadyLockedError("Pid file is locked by another process")

        self.__need_cleanup = True
        self.__cleanup_pid = os.getpid()  # the process that created the pid file is the one that owns the cleanup

        try:
            self._chmod(fh)
            self._chown(fh)

            # Write before truncating.
            # pidfile must be composed of the pid number and a newline character
            fh.seek(0)
            fh.write(f"{self.__pid}\n")
            fh.flush()
            fh.truncate()

            if self._config.fsync:
                os.fsync(fh.fileno())

            fh.seek(0)
            if fh.read(len(str(self.__pid)) + 1) != f"{self.__pid}\n":
                raise PidFileError(
                    f"Pid file '{self.__filename}' got corrupted while writing: does not contain the expected pid")
        except BaseException:
            # Not Exception: sigterm_noop_handler() turns SIGTERM into
            # SystemExit(1), Ctrl+C is a KeyboardInterrupt, and both can be
            # delivered right here. Whatever interrupted us, we hold the file,
            # so we are the only one who can keep it from being left behind.
            try:
                self.close(cleanup=True)
            except OSError as exc:
                # A failed flush usually fails again on close, so log it and let the original exception propagate.
                logger.debug("%r could not close pid file after interrupted write: %s", self, exc)
            raise

        return self

    def close(self, fh: TextIO | None = None, cleanup: bool | None = None) -> None:
        logger.debug("%r closing pidfile: %s", self, self.__filename)
        cleanup = self.__need_cleanup if cleanup is None else cleanup

        if not fh:
            fh = self.__fh
        try:
            if fh is None:
                return
            if cleanup:
                # Emptying of symlink target has to happen while the handle is
                # still open: it is the only guaranteed reference to the inode we claimed.
                self._empty_symlinked_target(fh)
            fh.close()
        except IOError as exc:
            # ignore error when file was already closed
            if exc.errno != errno.EBADF:
                raise
        except ValueError:
            # Already closed: nothing left to do with the handle.
            pass
        finally:
            # Removal has to happen while _fh_identity is still recorded: that
            # is what stops close() from deleting a file that was swapped in
            # under our name (CWE-367).
            if cleanup:
                self._remove_pidfile()
                self.__need_cleanup = False
            if fh is self.__fh:
                self.__fh = None
                self.__fh_identity = None

    def _release_piddir_fd(self) -> None:
        """Give back the pinned pid directory descriptor.

        Called when setup failed and from ``__del__()``. Afterwards the instance
        can no longer open its pid file, and nothing re-acquires the pin in the
        same process (CWE-59).
        """
        fd = getattr(self, "_PidFileBase__piddir_fd", None)
        if fd is None:
            return
        try:
            os.close(fd)
        except OSError:
            pass
        self.__piddir_fd = None

    def __del__(self) -> None:
        if getattr(self, "_config", None) is None:
            return
        try:
            self.close()
        except Exception as exc:  # noqa: BLE001 - do not raise in __del__
            logger.debug("%r cleanup on destruction failed: %s", self, exc)
        try:
            self._release_piddir_fd()
        except Exception:  # noqa: BLE001 - do not raise in __del__
            pass

    def __enter__(self) -> Self:
        self.create()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        exc_tb: TracebackType | None = None,
    ) -> None:
        self.close()

    def __call__(self, func: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(func)
        def helper(*args: Any, **kwds: Any) -> Any:
            with self:
                return func(*args, **kwds)

        return helper
