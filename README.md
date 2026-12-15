pid
===

[![PyPI version](https://img.shields.io/pypi/v/pid.svg)](https://pypi.python.org/pypi/pid/)
[![PyPI downloads](https://img.shields.io/pypi/dm/pid.svg)](https://pypi.python.org/pypi/pid/)

PidFile class featuring:

- stale detection
- pidfile locking (fcntl)
- mode for the pid file (default is 0o644)
- mkdir_mode for created pid directories (default is 0o755)
- chown
- custom exceptions
- immutable configuration
- pid directory pinning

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

If a pid file is a symlink on purpose it can opt out with `allow_symlink=True`.
This disables `O_NOFOLLOW` and the containment check, so the pid is written to
the file the link points at, even when that file lives outside the pid
directory. Note that pinning does not limit an absolute symlink: once the
flag is on, the writing of the pidfile can leaves the pid directory. What stays
enforced is the boundary on the file that is finally opened: By default it must
be a regular file, it must not be a hard link, and it must not be owned by
another user. A symlinked *pid directory* is still subject to the usual trust
decision and is refused when it is foreign owned.

Because `pid` never creates a symlink itself, the symlinked pid file name
always predates the run, and cleanup reflects that, i

- The link points at an existing file. `create()` writes the pid into that
  file, and `close()` empties it instead of removing it. The link is left
  exactly where it was, since removing it would delete a name that was never
  ours.
- The link is dangling. `create()` creates the file behind it, so that file is
  ours and `close()` removes it. The link itself is kept. `check()` reports
  `PID_CHECK_NOFILE` while the link dangles.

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

`pidname` accepts a string or `os.PathLike[str]` (such as `pathlib.Path`). If it
includes a directory and `piddir` is omitted, the path is split into its
directory and file name:

```python
pidfile = PidFile(BASE_DIR / "run" / "service.pid")
```

If `piddir` is set separately, `pidname` must be a single file name.

Pid file mode
-------------

The pid file itself is created with `mode`, which defaults to `0o644`
(`pid.config.DEFAULT_MODE`). The file is opened 0o600 and only widened once the
pid owns it. Pass `mode=None` to skip the chmod and leave the file at system
default permissions.

Handing the pid file to another user
-----------------------------------

`uid` and `gid` chown the pid file after `create()` has claimed and locked it,
which is how a process that starts as root hands ownership to the user it is
about to become. `-1` leaves the corresponding id untouched, so `gid=999`
changes only the group.

```python
# Starts as root, hands the pid file to user 999.
with PidFile("some_service", uid=999, gid=999) as p:
    os.setgid(999)
    os.setuid(999)
    ...

# After a restart, the same declaration recognizes the file again.
PidFile("some_service", uid=999).check()
```

The declaration is honoured only when the file actually carries that uid. A
file owned by someone else is still refused, and `gid` is never part of the
ownership decision at all, so chown the group has no bearing on it. On
Windows, where there is no `chown`, passing `uid` or `gid` raises
`PidFileConfigurationError` at construction.

Pid directory modes
-------------------

When the pid directory does not exist yet, `create()` makes it. Every directory
it creates is made with `mkdir_mode`, which defaults to `0o755`
(`pid.config.DEFAULT_DIR_MODE`) instead of using the system umask (`0o777 & ~umask`).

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
    print(p.piddir) # -> '/var/run'
    print(os.listdir('/var/run')) # -> ['foo.pid']

# pid file will delete after 'with' literal.
```

Immutable configuration
----------------------

All of the options that decide *where* the pid file is written and *how* the
instance behaves are settled at construction, on a frozen `PidFileConfig`
reachable as `PidFile.config`. The instance itself only exposes `config`, `pid`,
`filename`, `pidname` and `piddir`, and those are read-only:

```python
pidfile = PidFile("foo")
pidfile.piddir = "/tmp/elsewhere"   # AttributeError: read-only
pidfile.config.encoding             # 'utf-8'
```

Construct a new `PidFile` if any change to the configuration is needed.

Instantiating PidFile is eager about *resolving*, it works out the location and
validates the configuration, so a bad configuration raises where the object is
constructed instead of at some later `create()`. It is not eager about
*writing*: by default before actually creating the pidfile it will never
create `piddir` nor register the TERM handler or the `atexit` hook. Pass
`lazy=True` to defer even the resolution until the pidfile is read or created.

When `piddir` already exists, a fresh PidFile object validates and pins it, so
even a read-only `check()` keeps the containment guarantee of every later
operation. When it is missing, both creating it and pinning it happen at `create()`.

Checking whether a service is running therefore never touches the filesystem:

```python
PidFile("/run/some/service.pid").check()   # -> 'PID_CHECK_NOFILE', no mkdir
```

It is possible to force creating the missing directory and pinning it right away
by passing `create_piddir_on_setup=True`.

The **pid number** is the one value that is *not* frozen at construction: it
is resolved when the file is created, so a process that forks after building
the `PidFile` records the pid of whoever owns the file.

Pinning the pid directory
-------------------------

`piddir_pinning` decides how the directory containing the pidfile is anchored.
It takes a `PinningPolicy` or the equivalent string, and is reported back as
the canonical `PinningPolicy` actually in force:

| Value | Behaviour |
| --- | --- |
| `auto` | Sets `repin` if `os.supports_dir_fd` is supported, `disabled` where it is not.  **The default.** |
| `strict` | Pin once and never re-acquire. A forked child that lost the descriptor or if otherwise closed raises `PidFileHandleClosedError`. |
| `repin` | Pin, and re-acquire in a forked child if the inherited descriptor turned out to be closed. |
| `disabled` | Never pin; resolve the path on every operation. |

Pinning happens at setup when `piddir` already exists, and otherwise at the
`create()` that first creates it.  Under `strict`, a directory that is absent
at open time is refused with `PidFileHandleClosedError` rather than opened by
its path; `check()` on a missing directory still returns `'PID_CHECK_NOFILE'`.

```python
from pid import PidFile, PinningPolicy

pidfile = PidFile("foo", piddir_pinning=PinningPolicy.STRICT)
pidfile.config.piddir_pinning       # <PinningPolicy.STRICT: 'strict'>
str(pidfile.config.piddir_pinning)  # 'strict'
```

`repin` is what makes forking (e.g. the daemon flow below) work without listing
the pin in `files_preserve`: a forked child re-acquires the descriptor and
verifies it against the directory inode recorded at setup, so a directory
removed and replaced with a symlink in between is refused rather than adopted.
A fork that inherits a live descriptor keeps it rather than opening a second one.

`strict` is the hardened choice when the process does not fork. Nothing after
setup consults the path again, which is both the strongest guarantee and the
easiest to audit.

`disabled` keeps no director descriptor open and survives any amount of forking,
but it re-traverses the path every time and gives up the containment guarantee.

Fork safety
-----------

A forked child inherits the `PidFile` object, its open descriptors and its
`atexit` registration. The library therefore disarms cleanup in the child
and records the pid that created the file. Removal is refused unless the process
asking for it is the one that created the file, so a child cannot delete the
parent's pid file even when it asks for cleanup explicitly:

```python
pidfile = PidFile("worker")
pidfile.create()          # records this process as the owner

if os.fork() == 0:
    ...
    pidfile.close(cleanup=True)   # refused: the parent owns the file
    ...
```

A child that wants a pid file of its own makes one with `create()`, which
takes ownership and re-arms cleanup for that child. That file is then the
child's to remove, and the parent's is still untouched.

PEP 3143 - Standard daemon process library
-------------------------------------------

It is also possible to PidFile with a daemon context manager
(e.g. [python-daemon](https://pypi.python.org/pypi/python-daemon/)).

The daemon context manager closes inherited descriptors when it forks, so
anything the `PidFile` holds would normally have to be listed in
`files_preserve`. With the default `piddir_pinning="repin"` that is no longer
needed for the pin as the child re-acquires it.

```python
import daemon
from pid import PidFile

PIDNAME = "/tmp/mydaemon.pid"

def daemonize():
    pid_file = PidFile(pidname=PIDNAME)

    with daemon.DaemonContext(pidfile=pid_file):

        run_daemon_job()
    print("DONE!")

if __name__ == "__main__":
    daemonize()
```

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

Note; The decorator has to be *called*, `@pidfile()` and not `@pidfile`.
Arguments are forwarded to `PidFile`, so `@pidfile("worker")` is the same as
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
and the platform specific pid file locations, are not validated before a
release.

Windows has no POSIX permission bits, so a non-default `mode`, `chown` or
`mkdir_mode` is refused with `PidFileConfigurationError` rather than silently
ignored, as is `allow_samepid`.

There is no `dir_fd` on Windows, so pinning is impossible: `piddir_pinning="auto"`
resolves to `disabled` and the pid file is reached by path. Passing `strict` or
`repin` there is refused with `PidFileConfigurationError`, since the guarantee
they ask for cannot be honoured; use `auto` or `disabled` in configuration that
has to run on Windows.

The code is shipped in the hope that it works and we do appreciate issue
reports from Windows users, but please expect rough edges and be prepared to
help debug any issue report.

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
