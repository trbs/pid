import os
import sys
import errno
import atexit
import signal
import logging
import stat
import tempfile
import weakref
from collections.abc import Callable
from contextlib import ContextDecorator
from types import TracebackType
from typing import TextIO, Self, Literal
from .exceptions import (
    PidFileAlreadyLockedError,
    PidFileAlreadyRunningError,
    PidFileConfigurationError,
    PidFileError,
    PidFilePermissionError,
    PidFileUnreadableError,
)
from .utils import (
    determine_pid_directory,
    effective_access,
    has_separator,
    is_within_directory,
    lstat_or_none,
    make_pid_directory,
    nofollow_errnos,
    pin_directory,
    supports_dir_fd,
    validate_pidname,
    PID_T_MAX,
)


DEFAULT_PID_DIR = determine_pid_directory()
DEFAULT_CHMOD = 0o644
DEFAULT_DIR_MODE = 0o755
O_NOFOLLOW_ERRNOS = nofollow_errnos()
PID_CHECK_EMPTY = "PID_CHECK_EMPTY"
PID_CHECK_NOFILE = "PID_CHECK_NOFILE"
PID_CHECK_SAMEPID = "PID_CHECK_SAMEPID"
PID_CHECK_NOTRUNNING = "PID_CHECK_NOTRUNNING"


def _trusted_uids() -> frozenset[int]:
    """Return a set of trusted user ids.

    User ids that cannot be an unprivileged local attacker.
    """
    uids = [0]
    if hasattr(os, "geteuid"):
        uids.append(os.geteuid())
    if hasattr(os, "getuid"):
        uids.append(os.getuid())
    return frozenset(uids)


def _symlink_is_trusted(st: os.stat_result, parent_st: os.stat_result) -> bool:
    """Return True if an existing symlink could not have been planted here.

    The link itself must be owned by root or by us, and its parent directory
    must either be owned by root or by us, or carry the sticky bit -- which
    stops anyone but the owner from replacing or removing the entry.
    """
    trusted_uids = _trusted_uids()
    if st.st_uid not in trusted_uids:
        return False
    if parent_st.st_uid in trusted_uids:
        return True
    return bool(parent_st.st_mode & stat.S_ISVTX)


def _register_weak_atexit(pidfile: "PidFileBase") -> None:
    """Register exit cleanup without pinning the instance in memory.

    ``atexit.register(pidfile.close)`` keeps the object alive for the whole
    life of the process: the bound method holds a strong reference to
    ``self``, and atexit never unregisters it. A PidFile that the caller
    abandons then never becomes garbage, so neither it nor the descriptor it
    pinned to the pid directory is ever released (CWE-775). Referring to the
    object weakly keeps the promised cleanup at exit while leaving the
    instance collectable, so ``__del__`` can reclaim resources as soon as
    the caller drops it.
    """
    ref = weakref.ref(pidfile)

    def cleanup() -> None:
        obj = ref()
        if obj is not None:
            obj.close()

    atexit.register(cleanup)


class PidFileBase(ContextDecorator):
    __slots__ = (
        "pid", "pidname", "piddir", "enforce_dotpid_postfix",
        "register_term_signal_handler", "register_atexit", "filename",
        "fh", "lock_pidfile", "chmod", "uid", "gid", "force_tmpdir",
        "allow_samepid", "allow_hardlink", "allow_foreign_owner", "encoding",
        "mkdir_mode", "_logger",
        "_is_setup", "_need_cleanup", "_piddir_fd", "_pidname",
        "_fh_identity",
    )

    def __init__(
        self,
        pidname: str | None = None,
        piddir: str | None = None,
        enforce_dotpid_postfix: bool = True,
        register_term_signal_handler: bool | str | Callable[..., None] = "auto",
        register_atexit: bool = True,
        lock_pidfile: bool = True,
        chmod: int = DEFAULT_CHMOD,
        uid: int = -1,
        gid: int = -1,
        force_tmpdir: bool = False,
        allow_samepid: bool = False,
        allow_hardlink: bool = False,
        allow_foreign_owner: bool = False,
        encoding: str = "utf-8",
        mkdir_mode: int | None = DEFAULT_DIR_MODE,
    ):
        self.pidname = pidname
        self.piddir = piddir
        self.enforce_dotpid_postfix = enforce_dotpid_postfix
        self.register_term_signal_handler = register_term_signal_handler
        self.register_atexit = register_atexit
        self.lock_pidfile = lock_pidfile
        self.chmod = chmod
        self.uid = uid
        self.gid = gid
        self.force_tmpdir = force_tmpdir
        self.allow_samepid = allow_samepid
        self.allow_hardlink = allow_hardlink
        self.allow_foreign_owner = allow_foreign_owner
        self.encoding = encoding
        self.mkdir_mode = mkdir_mode

        self.fh: TextIO | None = None
        self.filename: str | None = None
        self.pid: int | None = None

        self._logger: logging.Logger | None = None
        self._is_setup = False
        self._need_cleanup = False

        # Descriptor pinned to the validated pid directory inode, the single
        # path component to open through it, and the identity of the inode we
        # hold open. See _make_filename() and _remove_pidfile().
        self._piddir_fd: int | None = None
        self._pidname: str | None = None
        self._fh_identity: tuple[int, int] | None = None

    @property
    def logger(self) -> logging.Logger:
        if not self._logger:
            self._logger = logging.getLogger("PidFile")

        return self._logger

    def setup(self) -> None:
        if not self._is_setup:
            self.logger.debug("%r entering setup", self)
            if self.filename is None:
                self.pid = os.getpid()
                self.filename = self._make_filename()
                self._register_term_signal()

            if self.register_atexit:
                _register_weak_atexit(self)

            # setup should only be performed once
            self._is_setup = True

    def _make_filename(self) -> str:
        pidname = self.pidname
        piddir = self.piddir
        if pidname is None:
            argv_basename = os.path.basename(sys.argv[0])
            if not argv_basename:
                # An empty basename would yield the hidden, colliding name
                # '.pid'. Refusing it keeps every pid file both visible and
                # explicitly attributable to the process that owns it.
                raise PidFileConfigurationError(
                    f"Cannot derive a pid file name from sys.argv[0] '{sys.argv[0]}': "
                    "no file name could be determined; pass an explicit pidname")
            pidname = f"{argv_basename}.pid"
        if self.enforce_dotpid_postfix and not pidname.endswith(".pid"):
            pidname = f"{pidname}.pid"

        # A pid file name must be a single path component. That is what makes
        # the containment guarantee structural instead of a race: every later
        # open is one component relative to a pinned directory descriptor, and
        # O_NOFOLLOW guards the last component -- with only one component, that
        # is all of them, so there is no intermediate left to swap out between
        # the check and the open (CWE-59).
        #
        # A path-like pidname is split, so that PidFile("/run/foo/foo.pid")
        # just works. Combining it with an explicit piddir is refused.
        if has_separator(pidname):
            if piddir is not None:
                raise PidFileConfigurationError(
                    f"Pid file name '{pidname}' must not contain a path separator when piddir is set; "
                    "pass the directory in piddir and the file name in pidname")
            piddir, pidname = os.path.split(pidname)

        validate_pidname(pidname)

        if piddir is None:
            if self.force_tmpdir:
                piddir = tempfile.gettempdir()
            else:
                piddir = DEFAULT_PID_DIR

        # NB: os.path.isdir() follows symlinks, so it cannot be used to decide
        # whether the pid file directory is safe (CWE-59). An attacker able to
        # write to the parent could pre-create piddir as a symlink into a
        # victim owned directory; isdir() reports True, makedirs() is skipped
        # and the pid file is written into the victim directory instead.
        st = lstat_or_none(piddir)
        if st is None:
            try:
                make_pid_directory(piddir, self.mkdir_mode)
            except OSError as exc:
                if exc.errno != errno.EEXIST:
                    raise
                # Somebody else won the race -- find out what is there now.
                st = lstat_or_none(piddir)
                if st is None:
                    raise
            else:
                # We created it ourselves, so it is ours and cannot be a
                # symlink: mkdir() fails with EEXIST on an existing symlink.
                st = lstat_or_none(piddir)

        if st is not None and stat.S_ISLNK(st.st_mode):
            parent_st = lstat_or_none(os.path.dirname(os.path.abspath(piddir)))
            if parent_st is None or not _symlink_is_trusted(st, parent_st):
                raise PidFileError(
                    f"Refusing to use pid file directory '{piddir}' because it is an untrusted symbolic link")
            st = os.stat(piddir)

        if st is None or not stat.S_ISDIR(st.st_mode):
            raise IOError(f"Pid file directory '{piddir}' exists but is not a directory")

        filename = os.path.abspath(os.path.join(piddir, pidname))

        if not effective_access(piddir, os.R_OK):
            raise IOError(f"Pid file directory '{piddir}' cannot be read")
        if not effective_access(piddir, os.W_OK | os.X_OK):
            raise IOError(f"Pid file directory '{piddir}' cannot be written to")

        # O_NOFOLLOW only protects the last path component, so make sure the
        # pid file was not redirected out of the pid directory by a symlinked
        # intermediate directory (CWE-59).
        real_piddir = os.path.realpath(piddir)
        real_filename = os.path.realpath(filename)
        if not is_within_directory(real_filename, real_piddir):
            raise PidFileError(
                f"Pid file '{filename}' resolves outside of pid file directory '{piddir}'")

        # Validate first, then pin. The checks above only describe the path at
        # this instant; holding a descriptor to the validated inode is what
        # stops an attacker who swaps the directory afterwards, between here
        # and the open in _open_pidfile() (CWE-59).
        self.piddir = piddir
        self._pidname = pidname
        if supports_dir_fd():
            try:
                self._piddir_fd = pin_directory(piddir)
            except OSError as exc:
                raise IOError(f"Pid file directory '{piddir}' cannot be pinned: {exc.strerror}") from exc

        return filename

    def _open_pidfile(self, flags: int, mode: Literal["r", "a+"], purpose: str) -> TextIO:
        """Open self.filename without ever following a symlink (CWE-59).

        When a pinned directory descriptor is available the file is opened by
        its single component relative to that descriptor, so neither the
        directory nor the file can be redirected by a symlink swap after
        setup(). Otherwise this falls back to the path based open, which is
        inherently racy and is what Windows has to rely on.

        Returns a file object that owns the descriptor, so callers get the
        usual ``with``/close semantics and never have to juggle a bare fd.
        """
        if not self.filename:
            raise PidFileError("Cannot open pid file because filename is not set")

        # O_NOFOLLOW is not available on all platforms (e.g. Windows), where
        # this racy check is the only protection we can offer.
        if not hasattr(os, "O_NOFOLLOW") and os.path.islink(self.filename):
            raise PidFileError(
                f"Refusing to use pid file '{self.filename}' for {purpose} because it is a symbolic link")

        flags |= getattr(os, "O_NOFOLLOW", 0)
        try:
            if self._piddir_fd is not None and self._pidname is not None:
                # Created 0o600 on purpose: _chmod() widens it again once pid
                # owns the file, so the file is never briefly world readable
                # while it still could be a symlink to someone else's file.
                fd = os.open(self._pidname, flags, 0o600, dir_fd=self._piddir_fd)
            else:
                # No pin: either the platform has no dir_fd support (Windows)
                # or close() already released it. This open follows symlinks
                # in intermediate components, so it is only reached where the
                # library never had the stronger guarantee to begin with.
                fd = os.open(self.filename, flags, 0o600)
        except OSError as exc:
            if exc.errno in O_NOFOLLOW_ERRNOS:
                raise PidFileError(
                    f"Refusing to use pid file '{self.filename}' for {purpose} because it is a symbolic link")
            raise

        try:
            self._validate_pidfile_fd(fd, purpose, writable=mode != "r")
        except BaseException:
            # The descriptor is ours alone at this point, so close it before
            # propagating the refusal.
            os.close(fd)
            raise

        try:
            return open(fd, mode, encoding=self.encoding, closefd=True)
        except Exception:
            # os.fdopen() does not take ownership of the descriptor when it
            # fails, so close it here to avoid leaking it.
            os.close(fd)
            raise

    def _register_term_signal(self) -> None:
        register_term_signal_handler = self.register_term_signal_handler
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
        """Build the refusal, keeping any lock we already hold.

        A pid file we cannot parse is evidence of tampering, truncation or a
        full disk, and refusing it must not cost us the lock (CWE-552). The
        flock lives on the descriptor, so closing our own handle would release
        it and let a second instance start unopposed -- therefore only the
        transient read handle opened by check() is released here, and the file
        is never deleted, so the operator has something to inspect.
        """
        if fh is not self.fh:
            # Transient handle from check(): nothing is locked through it.
            self.close(fh=fh, cleanup=False)
        # Never interpolate the content: it reaches the exception message and
        # then the logs (CWE-209).
        return PidFileUnreadableError(f"Pid file '{self.filename}' {reason}")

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

        if self.allow_samepid and self.pid == pid:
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
        """Refuse a pid file whose inode is not exclusively ours (CWE-59).

        O_NOFOLLOW only stops the last path component from being a symlink. A
        hardlink is not a symlink, so it passes that check while still resolving
        to an inode somebody else can read and write. chmod, truncate and write
        below would then operate on that inode, so validate the descriptor we
        actually got before touching it.

        The ownership check only applies to writable opens: a read-only check()
        cannot chmod, truncate or write, and refusing it would break the
        standard "is the daemon running?" probe against a pid file published in
        a shared directory. Callers that legitimately monitor another user's
        service can opt out with allow_foreign_owner=True. Writable opens are
        refused regardless of that flag.
        """
        if self.filename is None:
            raise PidFileError("Cannot validate pid file because filename is not set")
        st = os.fstat(fd)

        if not stat.S_ISREG(st.st_mode):
            raise PidFileError(
                f"Refusing to use pid file '{self.filename}' for {purpose} because it is not a regular file")

        # A pre-existing pid file owned by somebody else is not ours to modify.
        if st.st_uid not in _trusted_uids():
            if writable:
                raise PidFilePermissionError(
                    f"Refusing to use pid file '{self.filename}' for {purpose} because it is owned by another user")
            if not self.allow_foreign_owner:
                raise PidFilePermissionError(
                    f"Refusing to use pid file '{self.filename}' for {purpose} because it is owned by another user "
                    "(pass allow_foreign_owner=True to read a pid file published by another user)")

        # st_nlink is not meaningful on platforms without hardlink semantics.
        if not self.allow_hardlink and getattr(st, "st_nlink", 1) != 1:
            raise PidFileError(
                f"Refusing to use pid file '{self.filename}' for {purpose} because it is hard linked")

    def _flock(self, fileno: int) -> None:
        raise NotImplementedError()

    def _chmod(self) -> None:
        raise NotImplementedError()

    def _chown(self) -> None:
        raise NotImplementedError()

    def _stat_pidfile(self) -> os.stat_result | None:
        """Stat the pid file without following a symlink, or None if absent.

        Uses the pinned directory descriptor when we hold one, so the answer
        describes our directory rather than whatever the path now points at.
        """
        if self._piddir_fd is not None and self._pidname is not None:
            try:
                return os.stat(self._pidname, dir_fd=self._piddir_fd, follow_symlinks=False)
            except OSError:
                return None

        if not self.filename:
            return None
        try:
            return os.lstat(self.filename)
        except OSError:
            return None

    def _remove_pidfile(self) -> None:
        """Delete the pid file.

        Guard against deleting somebody else's file (CWE-59).

        If we recorded the inode we created, refuse to unlink anything that has
        since been swapped in the time before running _remove_pidfile(), otherwise
        we might be deleting a planted file (CWE-367).
        """
        st = self._stat_pidfile()
        if st is None or not stat.S_ISREG(st.st_mode):
            return

        if self._fh_identity is not None:
            current = (st.st_ino, st.st_dev)
            if current != self._fh_identity:
                self.logger.debug(
                    "%r leaving pid file in place: inode changed from %s to %s",
                    self, self._fh_identity, current)
                return

        if self._piddir_fd is not None and self._pidname is not None:
            os.unlink(self._pidname, dir_fd=self._piddir_fd)
        elif self.filename:
            os.remove(self.filename)

    def check(self) -> str:
        self.setup()

        self.logger.debug("%r check pidfile: %s", self, self.filename)

        if self.fh is None:
            st = self._stat_pidfile()
            # A symlink is deliberately not filtered out here: reporting
            # PID_CHECK_NOFILE would hide the tampering, and _open_pidfile()
            # owns the refusal message (CWE-59).
            if st is None or (not stat.S_ISREG(st.st_mode) and not stat.S_ISLNK(st.st_mode)):
                return PID_CHECK_NOFILE

            with self._open_pidfile(os.O_RDONLY, "r", "checking") as fh:
                return self._inner_check(fh)

        return self._inner_check(self.fh)

    def create(self) -> None:
        self.setup()

        if not self.pid:
            raise PidFileError("Cannot create pid file because pid number is not detected or set")

        self.logger.debug("%r create pidfile: %s", self, self.filename)
        # NB: no O_TRUNC/O_EXCL here -- the file is only truncated below, after
        # check() has cleared it, and stale pidfiles have to stay reusable.
        self.fh = self._open_pidfile(os.O_RDWR | os.O_CREAT | os.O_APPEND, "a+", "creating")
        # Remember which inode we actually took ownership of, so close() can
        # tell our file from one that was swapped in later (CWE-367).
        st = os.fstat(self.fh.fileno())
        self._fh_identity = (st.st_ino, st.st_dev)

        lock_success = False
        if self.lock_pidfile:
            try:
                self._flock(self.fh.fileno())
                lock_success = True
            except IOError as exc:
                if not self.allow_samepid:
                    # Close our handle, but deliberately keep the pinned
                    # directory descriptor: a retry of create() must stay
                    # contained to the validated inode instead of falling back
                    # to the racy path based open (CWE-59). Re-pinning by path
                    # is not an option -- if the directory was swapped, the
                    # path now leads to the attacker's directory. close()
                    # releases the pin once the object is done with it.
                    fh, self.fh = self.fh, None
                    fh.close()
                    raise PidFileAlreadyLockedError(exc)

        check_result = self.check()
        if check_result == PID_CHECK_SAMEPID:
            return

        if self.lock_pidfile and not lock_success:
            # We failed to lock the file, but check() did not find our pid in
            # it. That means another process has the lock and is running, so
            # we cannot create a new pidfile.
            fh, self.fh = self.fh, None
            fh.close()
            raise PidFileAlreadyLockedError("Pid file is locked by another process")

        self._chmod()
        self._chown()

        self.fh.seek(0)
        self.fh.truncate()
        # pidfile must be composed of the pid number and a newline character
        self.fh.write(f"{self.pid}\n")
        self.fh.flush()
        self.fh.seek(0)
        self._need_cleanup = True

    def close(self, fh: TextIO | None = None, cleanup: bool | None = None) -> None:
        self.logger.debug("%r closing pidfile: %s", self, self.filename)
        cleanup = self._need_cleanup if cleanup is None else cleanup

        if not fh:
            fh = self.fh
        try:
            if fh is None:
                return
            fh.close()
        except IOError as exc:
            # ignore error when file was already closed
            if exc.errno != errno.EBADF:
                raise
        finally:
            if cleanup:
                self._remove_pidfile()
                self._need_cleanup = False
            if fh is self.fh:
                # Closing our own handle means the object is done; a transient
                # handle from check() is not, and must leave the pin in place.
                self._release_piddir_fd()

    def _release_piddir_fd(self) -> None:
        if self._piddir_fd is None:
            return
        try:
            os.close(self._piddir_fd)
        except OSError:
            pass
        self._piddir_fd = None

    def __del__(self) -> None:
        """Release everything this instance still holds when its lifetime ends.

        Whatever the instance claimed must be released, otherwise descriptors
        may leak for the life of the process (CWE-775) and, for a created pid
        file, the file itself lingers until exit.
        """
        try:
            self.close()
        except Exception as exc:  # noqa: BLE001 - do not raise in __del__
            logger = self._logger
            if logger is not None:
                logger.debug("%r cleanup on destruction failed: %s", self, exc)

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
