"""PidFile as a decorator.

Run it with::

    uv run python examples/decorator.py

``@pidfile()`` wraps the call in a PidFile context manager: the pid file is
acquired before the function body runs and released when it returns, including
when it raises. The decorator has to be *called* -- ``@pidfile()`` and not
``@pidfile`` -- otherwise it receives the function as its first argument.
"""

import os
import shutil
import tempfile

from pid.decorator import pidfile

PIDDIR = tempfile.mkdtemp(prefix="pid-example-decorator.")


@pidfile(pidname="decorated", piddir=PIDDIR)
def worker() -> str:
    filename = os.path.join(PIDDIR, "decorated.pid")
    with open(filename, encoding="utf-8") as fh:
        contents = fh.read()
    print(f"inside worker(): {filename} holds {contents!r}")
    return contents


def main() -> None:
    print("PidFile - Decorator example")
    print("---------------------------")
    try:
        contents = worker()
        print(f"worker() returned {contents!r}")
        # The pid file is gone now that worker() has returned.
        print(f"exists after worker(): {os.path.exists(os.path.join(PIDDIR, 'decorated.pid'))}")
    finally:
        shutil.rmtree(PIDDIR, ignore_errors=True)


if __name__ == "__main__":
    main()
