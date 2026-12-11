import os
import sys
import errno
import tempfile


# Largest pid we will accept, chosen to be portable without probing the
# platform: 4_194_304 is Linux's maximum kernel.pid_max, and 32_768 is the
# ceiling every 32-bit pid space we support stays under.
PID_T_MAX = 4_194_304 if sys.maxsize > 2**32 else 32_768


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


def pin_directory(path: str) -> int:
    """Return a descriptor pinned to the resolved inode of directory `path`.

    The point of pinning is that a descriptor names an inode, not a path. While
    we hold one, a symlink swap of `path` cannot redirect our opens, which closes
    the window between the containment check in _make_filename() and the actual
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

    Caller owns the descriptor and must close it. Raises OSError on refusal.
    """
    real = os.path.realpath(path)
    fd = os.open(real, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)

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
