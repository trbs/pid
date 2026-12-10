"""Configuring PidFile.

Run it with::

    uv run python examples/config.py

Shows the knobs worth knowing about: an explicit ``pidname`` and ``piddir``,
skipping the automatic ``.pid`` postfix, the file mode (``chmod``), ownership
(``uid``/``gid``) and the fallback to the system temporary directory.
"""

import os
import shutil
import stat
import tempfile
from typing import Any

from pid import DEFAULT_PID_DIR, PidFile


def describe(piddir: str, pidname: str, **kwargs: Any) -> str:
    """Create a pid file with the given options and describe it while held.

    The pid file is removed by ``close()``, so anything worth reporting has to
    be collected before the file goes away.
    """
    pidfile = PidFile(pidname=pidname, piddir=piddir, **kwargs)
    try:
        pidfile.create()
        filename = str(pidfile.filename)
        st = os.stat(filename)
        return f"{os.path.basename(filename):<16} mode {oct(stat.S_IMODE(st.st_mode))} uid/gid {st.st_uid}/{st.st_gid}"
    finally:
        pidfile.close()


def main() -> None:
    print("PidFile - Configuration example")
    print("-------------------------------")

    piddir = tempfile.mkdtemp(prefix="pid-example-config.")
    try:
        # An explicit name and directory. The '.pid' postfix is added because
        # enforce_dotpid_postfix defaults to True.
        print(describe(piddir, "worker"))

        # Without the postfix the name is used exactly as given.
        print(describe(piddir, "worker", enforce_dotpid_postfix=False))

        # The default mode is world readable; 0o600 keeps the pid private and
        # chmod=None leaves the file at the 0o600 it is created with.
        print(describe(piddir, "private", chmod=0o600))
        print(describe(piddir, "unset", chmod=None))

        # chown needs root, so only attempt it when we actually are root.
        if os.geteuid() == 0:
            print(describe(piddir, "owned", uid=0, gid=0))
        else:
            print("chown requires root, skipping the uid/gid demo")

        # force_tmpdir ignores the platform pid directory (/run on Linux) and
        # always uses the system temporary directory.
        with PidFile(pidname="tmp", force_tmpdir=True) as p:
            print(f"DEFAULT_PID_DIR {DEFAULT_PID_DIR} -> force_tmpdir {os.path.dirname(str(p.filename))}")
    finally:
        shutil.rmtree(piddir, ignore_errors=True)


if __name__ == "__main__":
    main()
