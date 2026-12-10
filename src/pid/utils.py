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


def lstat_or_none(path: str | bytes) -> os.stat_result | None:
    """Return os.lstat(path), or None when it cannot be stated."""
    try:
        return os.lstat(path)
    except OSError:
        return None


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
