pid
===

[![PyPI version](https://img.shields.io/pypi/v/pid.svg)](https://pypi.python.org/pypi/pid/)
[![PyPI downloads](https://img.shields.io/pypi/dm/pid.svg)](https://pypi.python.org/pypi/pid/)

PidFile class featuring:

- stale detection
- pidfile locking (fcntl)
- chmod (default is 0o644)
- mkdir_mode for created pid directories (default is 0o755)
- chown
- custom exceptions

Examples
--------

Runnable examples live in the [examples](examples/) directory. Each one is a
standalone script that writes its pid file into a temporary directory and cleans
up after itself, so they can be run as-is from a source checkout:

```console
uv run python examples/basic.py
```

Symlink and hardlink protection
-------------------------------

The pid file is never followed through a symlink and is refused when it is a
hard link, so a predictable pid file name in a shared directory cannot be used
to redirect `chmod`, `truncate` or `write` at a file owned by somebody else.

Callers that hardlink pid files on purpose can opt out with
`PidFile(allow_hardlink=True)`. This only disables the hardlink check; the
pid file is still refused when it is not a regular file or when it is owned by
another user.

The ownership check exists to stop `chmod`, `truncate` and `write` landing on
somebody else's inode. Root is always trusted, so an unprivileged caller can
always read a root-owned pid file. A pid file owned by a *third* user is
refused, whether the open is for reading or writing.

For the read-only `check()` the ownership check can be relaxed, e.g. for
monitoring processes that legitimately watch another user's service in a
shared directory:

```python
# Monitoring another user's service from a shared pid directory.
pidfile = pid.PidFile(
    pidname="some_service",
    piddir="/var/run/myservices",
    allow_foreign_owner=True,
)

if pidfile.check() == pid.PID_CHECK_NOTRUNNING:
    ...
```

`allow_foreign_owner` never relaxes writes. `create()` opens the pid file
read-write and is refused regardless of the flag, so it cannot be used to
modify or overwrite a file owned by somebody else.

The pid directory is pinned to a file descriptor once it has been validated.
Later operations like open, stat and unlink happen relative to that descriptor,
so a symlink swap of the directory after setup cannot redirect the pid file
somewhere else.

On Windows there is no `openat()`, so this descriptor relative containment is
unavailable and the library falls back to a path based open. The symlink checks
still apply, but they remain a check-then-use race there.

Pid file names
--------------

When `pidname` is omitted it is derived from `sys.argv[0]`, which whoever
launches the process controls. The name is always reduced to a single path
component opened relative to the pid directory, so it cannot escape that
directory; it is additionally validated so that it is legible, visible and
portable. A `PidFileConfigurationError` is raised for names that:

- contain control characters, which otherwise survive into directory listings,
  log lines and error messages, where a newline can forge or truncate output
  (CWE-117)
- begin with a dot, which would create a 'hidden' file
- are reserved device names on Windows (`con`, `nul`, `com1`, ...). These are
  refused on every platform, so a name that silently opens a console or serial
  port on Windows cannot appear in working configuration
- are longer than 255 bytes

Names are measured in bytes, and the limit applies to the final component, so
`PidFile(pidname="/run/foo/.hidden")` is refused for its file part.

Pid directory modes
-------------------

When the pid directory does not exist yet, `pid` creates it. Every directory it
creates is made with `mkdir_mode`, which defaults to `0o755`
(`pid.base.DEFAULT_DIR_MODE`) instead of using the system umask (`0o777 & ~umask`).

`0o755` keeps the directory world-readable, which is what lets another user
read a pid file published there to monitor a service they do not own. To close
that off, pass a stricter mode:

```python
PidFile(piddir="/var/run/myservice", mkdir_mode=0o700)
```

Two properties are worth knowing. The mode is a **ceiling, not a floor**, the
process umask still removes bits, so this can never widen access and it applies
to every level it creates. A directory that already existed is never changed:
`pid` only ever sets the mode on directories it created itself.

To use system default behaviour for creating directories set `mkdir_mode=None`.

Context Manager, Daemons and Logging
------------------------------------

PidFile can be used as a context manager:

```python
from pid import PidFile
import os

with PidFile('foo') as p:
    print(p.pidname) # -> 'foo'
    print(p.piddir) # -> '/var/run' But you can modify it when initialize PidFile.
    print(os.listdir('/var/run')) # -> ['foo.pid']

# pid file will delete after 'with' literal.
```

Logging to file is also possible when using PidFile with a daemon context manager
(e.g. [python-daemon](https://pypi.python.org/pypi/python-daemon/)). This requires some care in
handling the open files when the daemon starts to avoid closing them, which causes problems with the
logging. In particular, the open handlers should be preserved:

```python
import sys
import logging
import logging.config

import daemon
from pid import PidFile

logging.config.fileConfig(fname="logging.conf", disable_existing_loggers=False)
log = logging.getLogger(__name__)

PIDNAME = "/tmp/mydaemon.pid"

def get_logging_handles(logger):
    handles = []
    for handler in logger.handlers:
        handles.append(handler.stream.fileno())
    if logger.parent:
        handles += get_logging_handles(logger.parent)
    return handles

def daemonize():
    file_preserve = get_logging_handles(logging.root)
    pid_file = PidFile(pidname=PIDNAME)

    with daemon.DaemonContext(stdout=sys.stdout,
                              stderr=sys.stderr,
                              stdin=sys.stdin,
                              pidfile=_pid_file,
                              files_preserve=files_preserve):

        run_daemon_job()
    print("DONE!")

if __name__ == "__main__":
    daemonize()
```

This assumes a `logging.conf` file has been created, see e.g. [basic tutorial](https://docs.python.org/3/howto/logging.html#logging-basic-tutorial) for logging.

Decorator
---------

PidFile can also be used as a decorator:

```python
from pid.decorator import pidfile

@pidfile()
def main():
    pass

if __name__ == "__main__":
    main()
```

The decorator has to be *called*, `@pidfile()` and not `@pidfile`. Arguments are
forwarded to `PidFile`, so `@pidfile("worker")` is the same as
`@pidfile(pidname="worker")`.

Exception Order
---------------

In default mode PidFile will try to acquire a file lock before anything else.
This means that normally you get a PidFileAlreadyLockedError instead of the
PidFileAlreadyRunningError when running a program twice.

If you just want to know if a program is already running its easiest to catch
just PidFileError since it will capture all possible PidFile exceptions.

`PidFilePermissionError` is raised when the pid file is refused because of who
owns it. It is a `PidFileError` subclass, so it is already captured by the
advice above; catching it separately lets you tell a refusal apart from a
missing or unreadable pid file.

Platform Support & Caveats
--------------------------

CI runs on Linux and macOS (including PyPy) via GitHub Actions. The win32
implementation (`pid.win32`) is untested by the developers. CI does not run on
Windows and none of the maintainers work on that platform, so the Windows
specific code paths -- `msvcrt` based locking, the `psutil` based process check
and the platform specific pid file locations -- are not validated before a
release.

Windows has no POSIX permission bits, so a non-default `chmod`, `chown` or
`mkdir_mode` is refused there with `PidFileConfigurationError` rather than
silently ignored, as is `allow_samepid`.

The code is shipped in the hope that it works and we do appreciate issue
reports from Windows users, but please expect rough edges and be prepared to
help debug a report.

Development
-----------

This project uses [uv](https://docs.astral.sh/uv/) and
[uv_build](https://docs.astral.sh/uv/concepts/build-backend/) for packaging.

```console
uv sync --extra tests   # create the dev environment
uv run pytest           # run the tests
uv run ruff check .     # lint
uv build                # build sdist and wheel
tox                     # run the tox env matrix (needs tox installed)
```

Behaviour
---------

Changes in version 2.0.0 and going forward:

- pid is now friendly with daemon context managers such as
  [python-daemon](https://pypi.python.org/pypi/python-daemon/) where
  the PidFile context manager is passed as a parameter. The
  new corrected behaviour will ensure the process environment is
  determined at the time of acquiring/checking the lock. Prior
  behaviour would determine the process environment when
  instancing the class which may result in incorrect determination
  of the PID in the case of a process forking after instancing
  PidFile.

- Cleanup of pidfile on termination is done using `atexit` module.
  The default SIGTERM handler doesn't cleanly exit and therefore
  the atexit registered functions will not execute. A custom
  handler which triggers the atexit registered functions for cleanup
  will override the default SIGTERM handler. If a prior signal handler
  has been configured, then it will not be overridden.

- Cleanup also happens when the `PidFile` instance is destroyed, so a
  pidfile that is never explicitly closed does not hold on to the
  descriptor pinned to the pid directory. To make that possible the
  `atexit` handler refers to the instance weakly, which means the
  instance must not be relied upon to stay alive until exit. Passing
  `register_atexit=False` skips the exit handler, but resources are
  still released when the instance is destroyed.
