import os
import re
import sys
import atexit
import errno
import stat
import weakref
import tempfile
from collections.abc import Iterable

from typing import Any, Protocol

from .exceptions import PidFileConfigurationError


# Largest pid we will accept, chosen to be portable without probing the
# platform: 4_194_304 is Linux's maximum kernel.pid_max, and 32_768 is the
# ceiling every 32-bit pid space we support stays under.
PID_T_MAX = 4_194_304 if sys.maxsize > 2**32 else 32_768

# Conservative upper bound for the pidfile filename. Most filesystems allow
# 255 bytes; the kernel still enforces the real, possibly smaller, limit of
# the filesystem in use.
PIDNAME_MAX = 255

# Control characters are refused.
_INVALID_PIDNAME_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")

# Reserved device names on Windows. Rejected on every platform, so that
# the same pidname is valid everywhere and a name that silently opens a console
# or serial port on Windows never appears in working configuration.
_WINDOWS_RESERVED_NAMES = re.compile(r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", re.IGNORECASE)


class _Closable(Protocol):
    """Anything that can be closed, which is all register_weak_atexit() needs."""

    def close(self) -> None: ...


def nofollow_errnos() -> frozenset[int]:
    """Return the errno values open() reports when O_NOFOLLOW refuses a link.

    POSIX specifies ELOOP, but the BSDs diverge: FreeBSD and DragonFly report
    EMLINK, NetBSD reports EFTYPE. EFTYPE is only requested on NetBSD, since
    elsewhere it also means an unrelated file type error. EMLINK is safe to
    accept everywhere: the only other flag producing it is O_NOLINKS, which is
    never used here.
    """
    names = ["ELOOP", "EMLINK"]
    if sys.platform.startswith("netbsd"):
        names.append("EFTYPE")

    return frozenset(
        value for value in (getattr(errno, name, None) for name in names)
        if value is not None
    )


def has_separator(name: str) -> bool:
    """Return True if name is a path rather than a bare filename.

    Checks os.altsep as well, since Windows accepts both separators.
    """
    if os.sep in name:
        return True
    if os.altsep is not None and os.altsep in name:
        return True
    return False


def validate_pidname(pidname: str) -> str:
    """Reject pid file names that cannot safely name a file in the pid directory.

    What is checked here is that the name is a usable, legible, portable file name:

    * control characters, which can truncate or forge log and listing output
      (CWE-117), and NUL, which cannot reach the filesystem at all
    * an empty name, and names with a leading dot including the ``'.'`` and
      ``'..'`` that would otherwise name the pid directory itself or its parent.
    * names that are reserved device names on Windows, which there open a
      console or serial port instead of a file
    * names too long for the filesystem (conservatively limited to 255 bytes,
      which is the maximum on most filesystems)

    Returns the name unchanged. Raises `PidFileConfigurationError` on refusal.
    """
    if _INVALID_PIDNAME_CHARS.search(pidname):
        raise PidFileConfigurationError(
            f"Invalid pid file name {pidname!r}: must not contain control characters")

    if not pidname:
        raise PidFileConfigurationError(
            "Invalid pid file name: must name a file inside the pid directory")

    if pidname.startswith("."):
        raise PidFileConfigurationError(
            f"Invalid pid file name {pidname!r}: must not begin with a dot, "
            "which would hide the pid file")

    if len(pidname.encode()) > PIDNAME_MAX:
        raise PidFileConfigurationError(
            f"Invalid pid file name: {len(pidname.encode())} bytes exceeds the maximum of {PIDNAME_MAX}")

    if _WINDOWS_RESERVED_NAMES.match(pidname):
        raise PidFileConfigurationError(
            f"Invalid pid file name {pidname!r}: reserved device name on Windows")

    return pidname


def supports_dir_fd() -> bool:
    """Return True if os.open() accepts a dir_fd argument.

    False on Windows, where the fd-relative containment used to close CWE-59 is
    unavailable and the caller has to fall back to a path based open.
    """
    try:
        return os.open in os.supports_dir_fd
    except AttributeError:
        return False


def lstat_or_none(path: str | bytes) -> os.stat_result | None:
    """Return os.lstat(path), or None when it cannot be stated."""
    try:
        return os.lstat(path)
    except OSError:
        return None


def trusted_uids(uids: int | Iterable[int] = ()) -> frozenset[int]:
    """Return the system-trusted user ids plus any explicitly trusted ids.

    User ids that cannot be an unprivileged local attacker are trusted by
    default. Callers may supply additional ids they explicitly trust for their
    own validation. Negative ids (including the -1 sentinel) are ignored.
    """
    if isinstance(uids, bool):
        raise TypeError("uids must be an int or an iterable of ints, not bool")
    if isinstance(uids, int):
        uids = (uids,)

    trusted = {0}
    if hasattr(os, "geteuid"):
        trusted.add(os.geteuid())
    if hasattr(os, "getuid"):
        trusted.add(os.getuid())

    for uid in uids:
        if isinstance(uid, bool) or not isinstance(uid, int):
            raise TypeError("uids must contain only ints")
        if uid >= 0:
            trusted.add(uid)
    return frozenset(trusted)


def symlink_is_trusted(st: os.stat_result, parent_st: os.stat_result) -> bool:
    """Return True if an existing symlink could not have been planted here.

    The link itself must be owned by root or by us, and its parent directory
    must either be owned by root or by us, or carry the sticky bit -- which
    stops anyone but the owner from replacing or removing the entry.
    """
    trusted = trusted_uids()
    if st.st_uid not in trusted:
        return False
    if parent_st.st_uid in trusted:
        return True
    return bool(parent_st.st_mode & stat.S_ISVTX)


def make_pid_directory(path: str, mode: int | None) -> None:
    """Create the pid directory and any missing parents with an explicit mode.

    `os.makedirs()` applies its mode argument to the final component only, so
    every intermediate directory it creates keeps the permissive default of
    0o777 & ~umask (CWE-276).

    Only the components this call actually creates are affected. A name that
    already exists is left exactly as it is -- the library never re-modes a
    directory it did not create -- and mkdir() still fails with EEXIST on a
    symbolic link, so the symlink checks in _validate_piddir() keep seeing the
    same filesystem state they saw before.

    `mode` is a ceiling, not a floor: the process umask still removes bits from
    it. Pass mode=None to fall back to the os.makedirs() default.
    """
    if mode is None:
        os.makedirs(path)
        return

    # Walk up to the deepest name that already exists, in any form, then
    # create forward from there. Stopping at the first existing name is what
    # leaves a pre-existing ancestor untouched.
    absolute = os.path.abspath(path)
    missing: list[str] = []
    ancestor = absolute
    while not os.path.lexists(ancestor):
        missing.append(ancestor)
        parent = os.path.dirname(ancestor)
        if parent == ancestor:
            break
        ancestor = parent

    if not missing:
        # Nothing to create. os.makedirs() reports EEXIST here, including when
        # the name is a symlink or a regular file.
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), absolute)

    # Create the missing components in order, applying the mode to each.
    for prefix in reversed(missing):
        try:
            os.mkdir(prefix, mode)
        except FileExistsError:
            # Directory already exists, which is fine.
            if prefix == absolute:
                # The final component is the one that os.makedirs() reports EEXIST on.
                raise


def pin_directory(path: str) -> int:
    """Return a descriptor pinned to the resolved inode of directory `path`.

    The point of pinning is that a descriptor names an inode, not a path. While
    we hold one, a symlink swap of `path` cannot redirect our opens, which closes
    the window between the containment check in _validate_piddir() and the actual
    open in _open_pidfile() (CWE-59).

    A component walk would be the stronger construction, but it is not viable
    here: on macOS the absolute prefix itself contains symlinks (/var resolves
    to /private/var), and opening /private component-wise is refused. So we
    realpath() first and then verify the descriptor we ended up with really is
    the directory that was asked for.

    Residual window: realpath() and the verifying stat() both follow symlinks,
    so a swap landing between realpath() and open() pins the swapped-in target
    and the verification agrees with it. Everything after this call returns is
    contained, because later opens are relative to the descriptor and never
    consult the path again. Closing that window needs a component walk, which
    the platform refuses.

    Caller owns the descriptor and must close it. Raises OSError on refusal
    and NotImplementedError when directory pinning flags are unavailable.
    """
    if sys.platform == "win32":
        raise NotImplementedError("Directory pinning is not supported on Windows")

    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    except AttributeError as exc:
        raise NotImplementedError(
            "pin_directory requires os.O_DIRECTORY and os.O_NOFOLLOW"
        ) from exc

    real = os.path.realpath(path)
    fd = os.open(real, flags)

    try:
        pinned = os.fstat(fd)
        current = os.stat(path)
    except OSError:
        os.close(fd)
        raise

    if (pinned.st_ino, pinned.st_dev) != (current.st_ino, current.st_dev):
        os.close(fd)
        raise OSError(f"'{path}' does not resolve to a stable directory inode")

    return fd


def is_within_directory(path: str, directory: str) -> bool:
    """Return True if path is directory itself or located inside it.

    Both arguments must already be resolved (realpath) so that a symlinked
    intermediate directory cannot be used to escape.
    """
    if path == directory:
        return True
    prefix = directory if directory.endswith(os.sep) else directory + os.sep
    return path.startswith(prefix)


def effective_access(*args, **kwargs) -> bool:
    if 'effective_ids' not in kwargs:
        try:
            kwargs['effective_ids'] = os.access in os.supports_effective_ids
        except AttributeError:
            pass

    return os.access(*args, **kwargs)


def foreign_caller_stacklevel() -> int:
    """Stack level of the nearest frame outside this package.

    A deprecation warning is only useful if it names the code that has to
    change. The level cannot be a constant here: the config is built by a
    generated ``__init__``, so the depth from ``warnings.warn()`` to the
    caller differs between ``PidFile(...)`` and a direct ``PidFileConfig(...)``.
    """
    level = 1
    while True:
        try:
            frame = sys._getframe(level)
        except ValueError:  # pragma: no cover - the interpreter frame is always there
            return level
        module = str(frame.f_globals.get("__name__", ""))
        if module != __package__ and not module.startswith(f"{__package__}."):
            return level
        level += 1


def determine_pid_directory() -> str:
    if sys.platform == "win32":
        if 'APPDATA' in os.environ:
            paths = [os.environ['APPDATA']]
        else:
            paths = [os.path.expanduser('~\\AppData\\Roaming')]
    else:
        uid = os.geteuid() if hasattr(os, "geteuid") else os.getuid()  # pylint: disable=no-member

        paths = [
            f"/run/user/{uid}/",
            f"/var/run/user/{uid}/",
            "/run/",
            "/var/run/",
        ]

    for path in paths:
        if effective_access(os.path.realpath(path), os.W_OK | os.X_OK):
            return path

    return tempfile.gettempdir()


def register_weak_atexit(obj: _Closable) -> None:
    """Register exit cleanup without pinning the object in memory.

    ``atexit.register(obj.close)`` keeps the object alive for the whole
    life of the process: the bound method holds a strong reference to
    ``self``, and atexit never unregisters it. An object that the caller
    abandons then never becomes garbage, so neither it nor the descriptor it
    pinned to the pid directory is ever released (CWE-775). Referring to the
    object weakly keeps the promised cleanup at exit while leaving the
    instance collectable, so ``__del__`` can reclaim resources as soon as
    the caller drops it.
    """
    ref = weakref.ref(obj)

    def cleanup() -> None:
        target = ref()
        if target is not None:
            target.close()

    atexit.register(cleanup)


def register_weak_at_fork(obj: Any, method_name: str) -> None:
    if not hasattr(os, "register_at_fork"):
        return

    ref = weakref.ref(obj)

    def after_in_child() -> None:
        target = ref()
        if target is not None:
            getattr(target, method_name)()

    os.register_at_fork(after_in_child=after_in_child)
