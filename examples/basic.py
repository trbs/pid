"""PidFile as a context manager.

Run it with::

    uv run python examples/basic.py

The pid file is written into a private temporary directory and is removed
automatically when the ``with`` block exits, so this example leaves nothing
behind.
"""

import os
import shutil
import tempfile

from pid import PidFile


def main() -> None:
    print("PidFile - Context Manager example")
    print("---------------------------------")
    piddir = tempfile.mkdtemp(prefix="pid-example-basic.")
    try:
        with PidFile(pidname="basic", piddir=piddir) as p:
            assert p.filename is not None
            print(f"pid:     {p.pid}")
            print(f"pidname: {p.pidname}")
            print(f"pidfile: {p.filename}")
            print(f"mode:    {oct(os.stat(p.filename).st_mode & 0o777)}")

        # Leaving the block closes the handle and deletes the pid file.
        assert not os.path.exists(p.filename)
    finally:
        shutil.rmtree(piddir, ignore_errors=True)


if __name__ == "__main__":
    main()
