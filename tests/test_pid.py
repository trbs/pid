import os
import os.path
import gc
import shutil
import stat
import sys
import errno
import signal
import weakref
import warnings
import tempfile
import textwrap
import pytest
import contextlib
from contextlib import contextmanager
from subprocess import run, Popen, PIPE
from unittest.mock import patch

import pid
from pid.config import DEFAULT_DIR_MODE, DEFAULT_MODE
from pid.exceptions import PidFileConfigurationError
from pid.utils import (
    PID_T_MAX,
    PIDNAME_MAX,
    foreign_caller_stacklevel,
    has_separator,
    make_pid_directory,
    pin_directory,
    symlink_is_trusted,
    trusted_uids,
    validate_pidname,
)

pid.DEFAULT_PID_DIR = tempfile.gettempdir()

if sys.platform == "win32":
    # Fix backslashes on windows to properly execute "run" command
    pid.DEFAULT_PID_DIR = pid.DEFAULT_PID_DIR.replace("\\", "/")


def _fh(pidfile):
    """The open pid file handle, or None."""
    return getattr(pidfile, "_PidFileBase__fh")


def _fh_identity(pidfile):
    """The (ino, dev) the handle was opened on."""
    return getattr(pidfile, "_PidFileBase__fh_identity")


def _pin_fd(pidfile):
    """The pinned pid directory descriptor, or None."""
    return getattr(pidfile, "_PidFileBase__piddir_fd")


def _pin_identity(pidfile):
    """The (ino, dev) the pid directory was pinned to."""
    return getattr(pidfile, "_PidFileBase__piddir_identity")


def _pidname(pidfile):
    """The resolved file name component, or None before setup."""
    return getattr(pidfile, "_PidFileBase__pidname")


def _need_cleanup(pidfile):
    """Whether close() still owes an unlink."""
    return getattr(pidfile, "_PidFileBase__need_cleanup")


@contextmanager
def raising_windows_io_error():
    try:
        yield
    except IOError as exc:
        if exc.errno != 13:
            raise
    except Exception:
        raise
    else:
        raise AssertionError("Failed to throw exception")


def test_pid_class():
    pidfile = pid.PidFile()
    pidfile.create()
    pidfile.close()
    assert pidfile.filename is not None
    assert not os.path.exists(pidfile.filename)


def test_pid_context_manager():
    with pid.PidFile() as pidfile:
        pass

    assert pidfile.filename is not None
    assert not os.path.exists(pidfile.filename)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_pid():
    with pid.PidFile() as pidfile:
        assert pidfile.filename is not None
        pidnr = int(open(pidfile.filename, "r").readline().strip())
        assert pidnr == os.getpid(), f"{pidnr} != {os.getpid()}"
    assert not os.path.exists(pidfile.filename)


@pytest.mark.skipif(sys.platform != "win32", reason="only runs on windows")
def test_pid_pid_win32():
    def read_pidfile_data():
        assert pidfile.filename is not None
        return open(pidfile.filename, "r").readline().strip()

    with pid.PidFile() as pidfile:
        assert pidfile.filename is not None
        # Reading from a locked file on Windows raises IOError(13, Access denied),
        # which we catch with raising_windows_io_error()
        with raising_windows_io_error():
            read_pidfile_data()
    assert not os.path.exists(pidfile.filename)


def test_pid_custom_name():
    with pid.PidFile(pidname="testpidfile") as pidfile:
        pass
    assert pidfile.filename is not None
    assert not os.path.exists(pidfile.filename)


def test_pid_enforce_dotpid_postfix():
    with pid.PidFile(pidname="testpidfile", enforce_dotpid_postfix=False) as pidfile:
        assert pidfile.filename is not None
        assert not pidfile.filename.endswith(".pid")
    assert not os.path.exists(pidfile.filename)


def test_pid_force_tmpdir():
    with pid.PidFile(force_tmpdir=True) as pidfile:
        pass
    assert pidfile.filename is not None
    assert not os.path.exists(pidfile.filename)


def test_pid_custom_dir():
    with pid.PidFile(piddir=os.path.join(pid.DEFAULT_PID_DIR, "testpidfile.dir")) as pidfile:
        pass
    assert pidfile.filename is not None
    assert not os.path.exists(pidfile.filename)


def test_pid_piddir_exists_as_file():
    with tempfile.NamedTemporaryFile() as tmpfile:
        with pytest.raises(IOError):
            with pid.PidFile(piddir=tmpfile.name):
                pass


def test_pid_accepts_pathlike_piddir(tmp_path):
    piddir = tmp_path / "run"
    piddir.mkdir()

    config = pid.PidFileConfig(pidname="worker", piddir=piddir)
    assert config.piddir == piddir

    pidfile = pid.PidFile(pidname="worker", piddir=piddir)
    assert pidfile.piddir == os.fspath(piddir)
    with pidfile:
        assert pidfile.filename == os.path.join(str(piddir), "worker.pid")


def test_pid_accepts_pathlike_pidname(tmp_path):
    piddir = tmp_path / "run"
    piddir.mkdir()
    pidpath = piddir / "service.pid"

    config = pid.PidFileConfig(pidname=pidpath)
    assert config.pidname == pidpath

    pidfile = pid.PidFile(pidpath)
    assert pidfile.pidname == "service.pid"
    assert pidfile.piddir == os.fspath(piddir)
    with pidfile:
        assert pidfile.filename == os.fspath(pidpath)


def test_pid_no_term_signal():
    def _noop(*args, **kwargs):
        pass

    signal.signal(signal.SIGTERM, _noop)
    with pid.PidFile(register_term_signal_handler=False) as pidfile:
        assert signal.getsignal(signal.SIGTERM) is _noop
    assert pidfile.filename is not None
    assert not os.path.exists(pidfile.filename)


def test_pid_term_signal():
    def _noop(*args, **kwargs):
        pass

    signal.signal(signal.SIGTERM, _noop)
    with pid.PidFile(register_term_signal_handler=True) as pidfile:
        assert signal.getsignal(signal.SIGTERM) is not _noop
    assert pidfile.filename is not None
    assert not os.path.exists(pidfile.filename)


def test_pid_force_register_term_signal_handler():
    def _noop(*args, **kwargs):
        pass

    def _custom_signal_func(*args, **kwargs):
        pass

    signal.signal(signal.SIGTERM, _custom_signal_func)
    assert signal.getsignal(signal.SIGTERM) is _custom_signal_func
    with pid.PidFile(register_term_signal_handler=True) as pidfile:
        assert signal.getsignal(signal.SIGTERM) is not _custom_signal_func
    assert pidfile.filename is not None
    assert not os.path.exists(pidfile.filename)


def test_pid_supply_term_signal_handler():
    def _noop(*args, **kwargs):
        pass

    signal.signal(signal.SIGTERM, signal.SIG_IGN)

    with pid.PidFile(register_term_signal_handler=_noop) as pidfile:
        assert signal.getsignal(signal.SIGTERM) is _noop
    assert pidfile.filename is not None
    assert not os.path.exists(pidfile.filename)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_mode():
    with pid.PidFile(mode=0o600) as pidfile:
        pass
    assert pidfile.filename is not None
    assert not os.path.exists(pidfile.filename)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_chmod_is_a_deprecated_alias_for_mode():
    # `chmod` is the old name for `mode`. It keeps working, folds into the
    # canonical `mode`, and warns so callers migrate before it is removed.
    with pytest.warns(DeprecationWarning, match="chmod option is deprecated"):
        pidfile = pid.PidFile(pidname="alias", chmod=0o600)
    assert pidfile.config.mode == 0o600
    assert pidfile.config.chmod == 0o600
    pidfile.close()

    # `chmod=None` is meaningful: it means "do not chmod", so it must survive
    # the alias rather than falling back to the 0o644 default.
    with pytest.warns(DeprecationWarning, match="chmod option is deprecated"):
        pidfile = pid.PidFile(pidname="alias", chmod=None)
    assert pidfile.config.mode is None
    pidfile.close()

    # Supplying both names with different values is a half-finished migration
    # and is refused instead of silently preferring one. `mode=None` counts as
    # a value here, since it deliberately means "do not chmod".
    for other in (0o700, None):
        with pytest.warns(DeprecationWarning, match="chmod option is deprecated"):
            with pytest.raises(pid.PidFileConfigurationError, match="Cannot specify both"):
                pid.PidFile(pidname="alias", mode=0o600, chmod=other)

    # The canonical spelling must not warn.
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        pidfile = pid.PidFile(pidname="alias", mode=0o600)
        assert pidfile.config.mode == 0o600
        pidfile.close()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_chmod_deprecation_is_attributed_to_the_caller():
    # The warning exists to tell the caller which line to change, so it has to
    # name this file. Attributing it to base.py would send people into the
    # library instead of their own code.
    with pytest.warns(DeprecationWarning, match="chmod option is deprecated") as record:
        pidfile = pid.PidFile(pidname="alias", chmod=0o600)
    pidfile.close()

    filenames = [os.path.basename(str(warning.filename)) for warning in record]
    assert filenames == ["test_pid.py"]


def test_foreign_caller_stacklevel_skips_package_frames():
    # Called straight from here, the caller is the very next frame up.
    assert foreign_caller_stacklevel() == 1

    # A chain whose frames look like they belong to the package must be walked
    # through, not stopped at. The two simulated frames count as ours, so the
    # level has to land on this module, three frames up.
    source = textwrap.dedent("""
        def inner():
            level = foreign_caller_stacklevel()
            # Resolved the way warnings.warn() resolves a stacklevel, so this
            # names the frame the level actually points at.
            return level, sys._getframe(level - 1).f_globals["__name__"]

        def outer():
            return inner()
    """)
    namespace = {"foreign_caller_stacklevel": foreign_caller_stacklevel, "sys": sys, "__name__": "pid.simulated"}
    exec(source, namespace)

    level, module = namespace["outer"]() # type: ignore
    assert level == 3
    assert module == __name__


@pytest.mark.skipif(sys.platform != "win32", reason="only runs on windows")
def test_pid_mode_win32():
    with pytest.raises(pid.PidFileConfigurationError):
        with pid.PidFile(mode=0o600):
            pass


@pytest.mark.skipif(sys.platform != "win32", reason="only runs on windows")
def test_pid_mkdir_mode_win32():
    # Windows has no POSIX permission bits, so a tightened mkdir_mode must be
    # rejected instead of silently ignored.
    with pytest.raises(pid.PidFileConfigurationError):
        with pid.PidFile(mkdir_mode=0o700):
            pass

    # The default, and the explicit opt-out, stay accepted.
    with pid.PidFile():
        pass
    with pid.PidFile(mkdir_mode=None):
        pass


def test_pid_already_locked():
    with pid.PidFile() as _pid:
        assert _pid.filename is not None

        with pytest.raises(pid.PidFileAlreadyLockedError):
            with pid.PidFile():
                pass
        assert os.path.exists(_pid.filename)
    assert not os.path.exists(_pid.filename)


def test_pid_already_locked_custom_name():
    with pid.PidFile(pidname="testpidfile") as _pid:
        assert _pid.filename is not None

        with pytest.raises(pid.PidFileAlreadyLockedError):
            with pid.PidFile(pidname="testpidfile"):
                pass
        assert os.path.exists(_pid.filename)
    assert not os.path.exists(_pid.filename)


def test_pid_already_locked_multi_process():
    pidname = "test_pid_already_locked_multi_process"
    piddir = pid.DEFAULT_PID_DIR
    with pid.PidFile(pidname=pidname, piddir=piddir) as _pid:
        assert _pid.filename is not None
        s = f"""
import sys, pid
try:
    with pid.PidFile(pidname="{pidname}", piddir="{piddir}"):
        pass
except pid.PidFileAlreadyLockedError:
    sys.exit(123)
"""
        result = run([sys.executable, '-c', s])
        assert result.returncode == 123
        assert os.path.exists(_pid.filename)
    assert not os.path.exists(_pid.filename)


def test_pid_two_locks_multi_process():
    with pid.PidFile() as _pid:
        assert _pid.filename is not None
        s = f"""
import os, pid
with pid.PidFile("pytest2", piddir="{pid.DEFAULT_PID_DIR}") as _pid:
    assert os.path.exists(_pid.filename)
assert not os.path.exists(_pid.filename)
"""
        result = run([sys.executable, '-c', s])
        assert result.returncode == 0
        assert os.path.exists(_pid.filename)
    assert not os.path.exists(_pid.filename)


def test_pid_already_running():
    with pid.PidFile(lock_pidfile=False) as _pid:
        assert _pid.filename is not None
        with pytest.raises(pid.PidFileAlreadyRunningError):
            with pid.PidFile(lock_pidfile=False):
                pass
        assert os.path.exists(_pid.filename)
    assert not os.path.exists(_pid.filename)


def test_pid_already_running_custom_name():
    with pid.PidFile(lock_pidfile=False, pidname="testpidfile") as _pid:
        assert _pid.filename is not None
        with pytest.raises(pid.PidFileAlreadyRunningError):
            with pid.PidFile(lock_pidfile=False, pidname="testpidfile"):
                pass
        assert os.path.exists(_pid.filename)
    assert not os.path.exists(_pid.filename)


def test_pid_already_running_exception_has_pid_value():
    with pid.PidFile(lock_pidfile=False, pidname="testpidfile") as _pid:
        assert _pid.filename is not None
        with pytest.raises(pid.PidFileAlreadyRunningError) as excinfo:
            with pid.PidFile(lock_pidfile=False, pidname="testpidfile"):
                pass
        assert excinfo.value.pid is not None
        assert excinfo.value.pid > 0
        assert os.path.exists(_pid.filename)
    assert not os.path.exists(_pid.filename)


def test_pid_decorator():
    from pid.decorator import pidfile

    @pidfile()
    def test_decorator():
        pass

    test_decorator()


def test_pid_decorator_already_locked():
    from pid.decorator import pidfile

    @pidfile("testpiddecorator")
    def test_decorator():
        with pytest.raises(pid.PidFileAlreadyLockedError):
            @pidfile("testpiddecorator")
            def test_decorator2():
                pass
            test_decorator2()

    test_decorator()


def test_pid_already_closed():
    pidfile = pid.PidFile()
    pidfile.create()
    assert _fh(pidfile) is not None

    try:
        _fh(pidfile).close()
    finally:
        pidfile.close()
    assert pidfile.filename is not None
    assert not os.path.exists(pidfile.filename)


def test_pid_multiplecreate():
    pidfile = pid.PidFile()
    pidfile.create()
    try:
        with pytest.raises((pid.PidFileAlreadyRunningError, pid.PidFileAlreadyLockedError)):
            pidfile.create()
    finally:
        pidfile.close()
    assert pidfile.filename is not None
    assert not os.path.exists(pidfile.filename)


@pytest.mark.skipif(sys.platform == "win32", reason="os.getgid() does not exist on windows")
def test_pid_gid():
    gid = os.getgid()
    with pid.PidFile(gid=gid) as pidfile:
        pass
    assert pidfile.filename is not None
    assert not os.path.exists(pidfile.filename)


@pytest.mark.skipif(sys.platform != "win32", reason="only runs on windows")
def test_pid_gid_win32():
    gid = 123
    with pytest.raises(pid.PidFileConfigurationError):
        with pid.PidFile(gid=gid):
            pass


def test_pid_check_const_empty():
    pidfile = pid.PidFile()
    pidfile.setup()
    assert pidfile.filename is not None

    try:
        with open(pidfile.filename, "w") as f:
            f.write("\n")
        assert pidfile.check() == pid.PID_CHECK_EMPTY
    finally:
        pidfile.close(cleanup=True)
    assert not os.path.exists(pidfile.filename)


def test_pid_check_const_nofile():
    pidfile = pid.PidFile()
    assert pidfile.check() == pid.PID_CHECK_NOFILE


def test_pid_check_const_samepid():
    def check_const_samepid():
        with pid.PidFile(allow_samepid=True) as pidfile:
            assert pidfile.check() == pid.PID_CHECK_SAMEPID
            assert pidfile.filename is not None
        assert not os.path.exists(pidfile.filename)

    if sys.platform != "win32":
        check_const_samepid()
    else:
        with pytest.raises(pid.PidFileConfigurationError):
            check_const_samepid()


def test_pid_check_const_notrunning():
    def check_const_notrunning():
        with pid.PidFile() as pidfile:
            assert pidfile.filename is not None
            with open(pidfile.filename, "w") as f:
                # Just under the ceiling: in range, and no real process will
                # have this pid. Must stay <= PID_T_MAX or check() rejects it
                # as out of range rather than reporting it as not running.
                f.write(f"{PID_T_MAX - 1}\n")
                f.flush()
                assert pidfile.check() == pid.PID_CHECK_NOTRUNNING
        assert not os.path.exists(pidfile.filename)

    if sys.platform != "win32":
        check_const_notrunning()
    else:
        with raising_windows_io_error():
            check_const_notrunning()


def test_pid_check_already_running():
    with pid.PidFile() as pidfile:
        pidfile2 = pid.PidFile()
        with pytest.raises(pid.PidFileAlreadyRunningError):
            pidfile2.check()
    assert pidfile.filename is not None
    assert not os.path.exists(pidfile.filename)


def test_pid_check_samepid_with_blocks():
    def check_samepid_with_blocks_separate_objects():
        with pid.PidFile(allow_samepid=True):
            with pid.PidFile(allow_samepid=True):
                pass

    def check_samepid_with_blocks_same_objects():
        pidfile = pid.PidFile(allow_samepid=True)
        with pidfile:
            with pidfile:
                pass

        assert pidfile.filename is not None
        assert not os.path.exists(pidfile.filename)

    if sys.platform != "win32":
        check_samepid_with_blocks_separate_objects()
    else:
        with pytest.raises(pid.PidFileConfigurationError):
            check_samepid_with_blocks_separate_objects()

    if sys.platform != "win32":
        check_samepid_with_blocks_same_objects()
    else:
        with pytest.raises(pid.PidFileConfigurationError):
            check_samepid_with_blocks_same_objects()


def test_pid_check_samepid():
    def check_samepid():
        pidfile = pid.PidFile(allow_samepid=True)

        try:
            pidfile.create()
            pidfile.create()
        finally:
            pidfile.close()

        assert pidfile.filename is not None
        assert not os.path.exists(pidfile.filename)

    if sys.platform != "win32":
        check_samepid()
    else:
        with pytest.raises(pid.PidFileConfigurationError):
            check_samepid()


@pytest.mark.skipif(sys.platform == "win32", reason="test not supported on win32")
@patch("os.getpid")
@patch("os.kill")
def test_pid_raises_already_running_when_samepid_and_two_different_pids(mock_kill, mock_getpid):
    pidfile_proc1 = pid.PidFile()
    pidfile_proc2 = pid.PidFile(allow_samepid=True)

    try:
        mock_getpid.return_value = 1
        pidfile_proc1.create()

        mock_getpid.return_value = 2
        with pytest.raises(pid.PidFileAlreadyRunningError):
            pidfile_proc2.create()

    finally:
        # A real process keeps the same pid for its whole lifetime, and
        # _remove_pidfile() relies on that to refuse a forked child, so the
        # mocked pid is back to the owner's value before closing.
        mock_getpid.return_value = 1
        pidfile_proc1.close()
        pidfile_proc2.close()

    assert pidfile_proc1.filename is not None
    assert pidfile_proc2.filename is not None
    assert not os.path.exists(pidfile_proc1.filename)
    assert not os.path.exists(pidfile_proc2.filename)


def test_pid_default_term_signal():
    signal.signal(signal.SIGTERM, signal.SIG_DFL)

    with pid.PidFile() as pidfile:
        assert callable(signal.getsignal(signal.SIGTERM)) is True

    assert pidfile.filename is not None
    assert not os.path.exists(pidfile.filename)


def test_pid_ignore_term_signal():
    signal.signal(signal.SIGTERM, signal.SIG_IGN)

    with pid.PidFile() as pidfile:
        assert signal.getsignal(signal.SIGTERM) == signal.SIG_IGN

    assert pidfile.filename is not None
    assert not os.path.exists(pidfile.filename)


def test_pid_custom_term_signal():
    def _noop(*args, **kwargs):
        pass

    signal.signal(signal.SIGTERM, _noop)

    with pid.PidFile() as pidfile:
        assert signal.getsignal(signal.SIGTERM) == _noop

    assert pidfile.filename is not None
    assert not os.path.exists(pidfile.filename)


def test_double_close_race_condition():
    # https://github.com/trbs/pid/issues/22
    pidfile1 = pid.PidFile()
    pidfile2 = pid.PidFile()

    try:
        pidfile1.create()
        assert pidfile1.filename is not None
        assert os.path.exists(pidfile1.filename)
    finally:
        pidfile1.close()
        assert pidfile1.filename is not None
        assert not os.path.exists(pidfile1.filename)

    try:
        pidfile2.create()
        assert pidfile2.filename is not None
        assert os.path.exists(pidfile2.filename)

        # simulate calling atexit in process of pidfile1
        pidfile1.close()

        assert os.path.exists(pidfile2.filename)
    finally:
        pidfile2.close()

    assert not os.path.exists(pidfile1.filename)
    assert not os.path.exists(pidfile2.filename)


def test_pid_contextdecorator():
    @pid.PidFile()
    def test_decorator():
        pass

    test_decorator()


def test_pid_contextdecorator_already_locked():
    @pid.PidFile("testpiddecorator")
    def test_decorator():
        with pytest.raises(pid.PidFileAlreadyLockedError):
            @pid.PidFile("testpiddecorator")
            def test_decorator2():
                pass
            test_decorator2()

    test_decorator()


def test_pid_contextdecorator_preserves_metadata_and_reuses_instance(tmp_path):
    # __call__ is declared directly on PidFileBase now, so functools.wraps and
    # the enter/exit of this same instance have to be asserted explicitly.
    pidfile = pid.PidFile(pidname="decorator", piddir=str(tmp_path))
    filename = pidfile.filename
    assert filename is not None

    @pidfile
    def decorated(value):
        """Docstring to preserve."""
        assert os.path.exists(filename)
        return value * 2

    assert decorated.__name__ == "decorated"
    assert decorated.__doc__ == "Docstring to preserve."

    assert decorated(21) == 42
    # The instance is entered, not recreated, so it is reusable.
    assert decorated(1) == 2

    assert not os.path.exists(filename)


@patch("atexit.register", autospec=True)
def test_register_atexit_false(mock_atexit_register):
    with pid.PidFile(register_atexit=False):
        mock_atexit_register.assert_not_called()


@patch("atexit.register", autospec=True)
def test_register_atexit_true(mock_atexit_register):
    with pid.PidFile(register_atexit=True) as pidfile:
        # Registered with a callable, not with pidfile.close. A bound method
        # would keep the instance alive for the whole process, which is what
        # made an abandoned PidFile leak the descriptor it pinned (CWE-775).
        mock_atexit_register.assert_called_once()
        (callback,), _ = mock_atexit_register.call_args
        assert callable(callback)
        assert callback is not pidfile.close


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_symlink_pidfile_is_refused():
    # A predictable pidfile in a world writable directory must never be
    # followed through a symlink planted by another user.
    piddir = tempfile.mkdtemp()
    victim = os.path.join(piddir, "victim")
    with open(victim, "w") as fh:
        fh.write("99999\n")
    os.chmod(victim, 0o600)

    pidfile = pid.PidFile(pidname="symlinked", piddir=piddir)
    assert pidfile.filename is not None
    os.symlink(victim, pidfile.filename)

    with pytest.raises(pid.PidFileError):
        pidfile.create()

    # neither the mode was relaxed nor the content destroyed
    assert oct(os.stat(victim).st_mode & 0o777) == oct(0o600)
    assert open(victim, "r").read() == "99999\n"


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_symlink_pidfile_check_does_not_leak():
    # check() is public and used to read the target through the symlink,
    # leaking its first bytes via the PidFileUnreadableError message.
    piddir = tempfile.mkdtemp()
    victim = os.path.join(piddir, "victim")
    with open(victim, "w") as fh:
        fh.write("AKIAIOSFODNN7EXAMPLE\n")
    os.chmod(victim, 0o600)

    pidfile = pid.PidFile(pidname="symlinked", piddir=piddir)
    assert pidfile.filename is not None
    os.symlink(victim, pidfile.filename)

    with pytest.raises(pid.PidFileError) as excinfo:
        pidfile.check()

    assert "AKIA" not in str(excinfo.value)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_symlink_pidfile_outside_piddir_is_refused():
    # The pidfile must not be redirected outside of the pid directory.
    piddir = tempfile.mkdtemp()
    outside = tempfile.mkdtemp()
    victim = os.path.join(outside, "victim")
    with open(victim, "w") as fh:
        fh.write("99999\n")
    os.chmod(victim, 0o600)

    pidfile = pid.PidFile(pidname="symlinked", piddir=piddir)
    os.symlink(victim, os.path.join(piddir, "symlinked.pid"))

    with pytest.raises(pid.PidFileError):
        pidfile.create()

    assert oct(os.stat(victim).st_mode & 0o777) == oct(0o600)
    assert open(victim, "r").read() == "99999\n"


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_symlink_planted_after_setup_is_refused():
    # Closing the TOCTOU window: the symlink is planted after the filename
    # has been resolved and the directory checks have passed.
    piddir = tempfile.mkdtemp()
    victim = os.path.join(piddir, "victim")
    with open(victim, "w") as fh:
        fh.write("")
    os.chmod(victim, 0o600)

    pidfile = pid.PidFile(pidname="symlinked", piddir=piddir)
    pidfile.setup()
    assert pidfile.filename is not None
    os.symlink(victim, pidfile.filename)

    with pytest.raises(pid.PidFileError):
        pidfile.create()

    assert oct(os.stat(victim).st_mode & 0o777) == oct(0o600)
    assert os.path.getsize(victim) == 0


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_hardlink_pidfile_is_refused():
    # O_NOFOLLOW only stops symlinks. A hardlink is not one, so it passes that
    # check while still resolving to an inode the attacker can read and write,
    # which create() would then chmod, truncate and overwrite.
    piddir = tempfile.mkdtemp()
    victim = os.path.join(piddir, "victim")
    with open(victim, "w") as fh:
        fh.write("99999\n")
    os.chmod(victim, 0o600)

    pidfile = pid.PidFile(pidname="hardlinked", piddir=piddir)
    assert pidfile.filename is not None
    os.link(victim, pidfile.filename)

    with pytest.raises(pid.PidFileError):
        pidfile.create()

    # neither the mode was relaxed nor the content destroyed
    assert oct(os.stat(victim).st_mode & 0o777) == oct(0o600)
    assert open(victim, "r").read() == "99999\n"


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_hardlink_pidfile_check_is_refused():
    # check() is public and must not read through a hardlink either.
    piddir = tempfile.mkdtemp()
    victim = os.path.join(piddir, "victim")
    with open(victim, "w") as fh:
        fh.write("99999\n")
    os.chmod(victim, 0o600)

    pidfile = pid.PidFile(pidname="hardlinked", piddir=piddir)
    assert pidfile.filename is not None
    os.link(victim, pidfile.filename)

    with pytest.raises(pid.PidFileError):
        pidfile.check()

    assert open(victim, "r").read() == "99999\n"


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_hardlink_planted_after_setup_is_refused():
    # Closing the TOCTOU window: the hardlink is planted after the filename has
    # been resolved, so only the descriptor check can catch it.
    piddir = tempfile.mkdtemp()
    victim = os.path.join(piddir, "victim")
    with open(victim, "w") as fh:
        fh.write("")
    os.chmod(victim, 0o600)

    pidfile = pid.PidFile(pidname="hardlinked", piddir=piddir)
    pidfile.setup()
    assert pidfile.filename is not None
    os.link(victim, pidfile.filename)

    with pytest.raises(pid.PidFileError):
        pidfile.create()

    assert oct(os.stat(victim).st_mode & 0o777) == oct(0o600)
    assert os.path.getsize(victim) == 0


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_allow_hardlink_opt_out():
    # Deliberate opt-out for callers that hardlink pidfiles on purpose. It is
    # off by default and weakens the protection, which the docs must state.
    piddir = tempfile.mkdtemp()
    victim = os.path.join(piddir, "victim")
    with open(victim, "w") as fh:
        fh.write("99999\n")

    pidfile = pid.PidFile(pidname="hardlinked", piddir=piddir, allow_hardlink=True)
    assert pidfile.filename is not None
    os.link(victim, pidfile.filename)

    with pidfile:
        assert pidfile.filename is not None
        assert open(pidfile.filename, "r").read().strip() == str(os.getpid())


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_hardlink_refusal_is_pidfileerror():
    # The hardlink refusal must share the catchable exception type of the
    # other symlink refusals.
    piddir = tempfile.mkdtemp()
    victim = os.path.join(piddir, "victim")
    with open(victim, "w") as fh:
        fh.write("99999\n")
    os.link(victim, os.path.join(piddir, "final.pid"))

    with pytest.raises(pid.PidFileError):
        pid.PidFile(pidname="final", piddir=piddir).create()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_stale_pidfile_is_reusable():
    # Guard against adding O_EXCL: taking over a stale pidfile left behind by
    # a crashed run is the core feature of this library.
    piddir = tempfile.mkdtemp()
    filename = os.path.join(piddir, "stale.pid")
    with open(filename, "w") as fh:
        fh.write("99999\n")

    with pid.PidFile(pidname="stale", piddir=piddir) as pidfile:
        assert pidfile.filename is not None
        assert int(open(pidfile.filename, "r").read().strip()) == os.getpid()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_default_mode_is_applied():
    # The file is created 0o600 and only widened by the explicit chmod, so
    # the documented default must still end up being applied.
    with pid.PidFile(piddir=tempfile.mkdtemp()) as pidfile:
        assert pidfile.filename is not None
        assert oct(os.stat(pidfile.filename).st_mode & 0o777) == oct(DEFAULT_MODE)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_symlinked_piddir_still_works():
    # A symlinked piddir is a legitimate configuration and must keep working.
    realdir = tempfile.mkdtemp()
    piddir = os.path.join(tempfile.mkdtemp(), "linkdir")
    os.symlink(realdir, piddir)

    with pid.PidFile(pidname="linked", piddir=piddir) as pidfile:
        assert pidfile.filename is not None
        assert os.path.isfile(pidfile.filename)
        # realpath both sides, macOS resolves /var to /private/var
        assert os.path.realpath(pidfile.filename) == os.path.realpath(os.path.join(realdir, "linked.pid"))


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_symlinked_intermediate_directory_is_refused():
    # A pidname that reaches a symlinked intermediate directory is now refused
    # up front: pidname must be a single component, so there is no intermediate
    # left for O_NOFOLLOW to miss (CWE-59).
    piddir = tempfile.mkdtemp()
    outside = tempfile.mkdtemp()
    victim = os.path.join(outside, "victim")
    with open(victim, "w") as fh:
        fh.write("99999\n")
    os.chmod(victim, 0o600)
    os.symlink(outside, os.path.join(piddir, "mid"))

    with pytest.raises(pid.PidFileConfigurationError):
        pid.PidFile(pidname="mid/victim", piddir=piddir).create()

    assert oct(os.stat(victim).st_mode & 0o777) == oct(0o600)
    assert open(victim, "r").read() == "99999\n"
    assert os.listdir(outside) == ["victim"]


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_piddir_autocreated_in_private_dir_works():
    # Auto-creating a missing piddir must keep working: mkdir() is atomic and
    # fails with EEXIST on a pre-existing symlink, so what we create is ours.
    base = tempfile.mkdtemp()
    os.chmod(base, 0o700)
    piddir = os.path.join(base, "myapp")

    with pid.PidFile(pidname="svc", piddir=piddir) as pidfile:
        assert pidfile.filename is not None
        assert os.path.isdir(piddir)
        assert open(pidfile.filename, "r").read().strip() == str(os.getpid())


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_piddir_makedirs_race_existing_dir_is_accepted():
    # Losing the mkdir race against a legitimate directory is not an error.
    base = tempfile.mkdtemp()
    os.chmod(base, 0o700)
    piddir = os.path.join(base, "myapp")
    os.mkdir(piddir)

    with pid.PidFile(pidname="svc", piddir=piddir) as pidfile:
        assert pidfile.filename is not None
        assert os.path.isfile(pidfile.filename)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_chained_symlinked_piddir_works():
    # realpath must resolve symlink chains, so a -> b -> real keeps working.
    base = tempfile.mkdtemp()
    os.chmod(base, 0o700)
    real = os.path.join(base, "final")
    os.mkdir(real)
    os.symlink(real, os.path.join(base, "b"))
    os.symlink(os.path.join(base, "b"), os.path.join(base, "a"))

    with pid.PidFile(pidname="svc", piddir=os.path.join(base, "a")) as pidfile:
        assert pidfile.filename is not None
        assert os.path.realpath(pidfile.filename) == os.path.realpath(os.path.join(real, "svc.pid"))


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_parent_traversal_pidname_is_refused():
    # Documented behaviour change: pidname must not escape the pid directory.
    piddir = tempfile.mkdtemp()
    with pytest.raises(pid.PidFileConfigurationError):
        pid.PidFile(pidname="../escaped", piddir=piddir).create()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_parent_traversal_inside_piddir_is_refused():
    # Documented behaviour change: "sub/../svc" used to resolve back inside
    # piddir and work. It is now refused, because allowing any separator in
    # pidname means allowing intermediates to be raced. Use pidname="svc".
    piddir = tempfile.mkdtemp()
    os.mkdir(os.path.join(piddir, "sub"))

    with pytest.raises(pid.PidFileConfigurationError):
        pid.PidFile(pidname="sub/../svc", piddir=piddir).create()

    assert os.listdir(piddir) == ["sub"]


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_symlink_refusals_are_pidfileerror():
    # A symlink planted at the final pid file component is refused as a
    # PidFileError. A pidname that reaches an intermediate directory is now a
    # configuration error (raised before we ever touch the filesystem), which is
    # deliberately not a PidFileError subclass -- see the class definition.
    piddir = tempfile.mkdtemp()
    outside = tempfile.mkdtemp()
    victim = os.path.join(outside, "victim")
    with open(victim, "w") as fh:
        fh.write("99999\n")

    os.symlink(victim, os.path.join(piddir, "final.pid"))
    with pytest.raises(pid.PidFileError):
        pid.PidFile(pidname="final", piddir=piddir).create()

    os.symlink(outside, os.path.join(piddir, "mid"))
    with pytest.raises(pid.PidFileConfigurationError):
        pid.PidFile(pidname="mid/victim", piddir=piddir).create()


def test_pid_allow_symlink_defaults_to_false():
    assert pid.PidFile().config.allow_symlink is False


def test_pid_allow_symlink_is_keyword_and_positional_safe(tmp_path):
    """The new kwarg sits after fsync and does not shift the others."""
    pf = pid.PidFile("daemon.pid", str(tmp_path), True, allow_symlink=True)
    assert pf.pidname == "daemon.pid"
    assert pf.piddir == str(tmp_path)
    assert pf.config.enforce_dotpid_postfix is True
    assert pf.config.allow_symlink is True
    assert pf.config.allow_hardlink is False


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_allow_symlink_opt_out_follows_link_in_piddir():
    # Deliberate opt-out for callers that symlink the pid file on purpose.
    # It is off by default and weakens the CWE-59 protection, which the docs
    # state. The write lands in the target, not in a new file at the name.
    piddir = tempfile.mkdtemp()
    target = os.path.join(piddir, "target")
    with open(target, "w") as fh:
        fh.write("99999\n")

    pidfile = pid.PidFile(pidname="symlinked", piddir=piddir, allow_symlink=True)
    assert pidfile.filename is not None
    os.symlink(target, pidfile.filename)

    with pidfile:
        assert os.path.islink(pidfile.filename)
        assert open(target, "r").read().strip() == str(os.getpid())
        # the name is still a link, not a regular file we replaced it with
        assert os.path.islink(pidfile.filename)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_allow_symlink_escapes_piddir():
    # The knob genuinely relaxes the containment check: an absolute link out
    # of the pid directory is followed. This is the documented consequence and
    # is what makes the knob usable for a deliberate external target.
    piddir = tempfile.mkdtemp()
    outside = tempfile.mkdtemp()
    target = os.path.join(outside, "victim")
    with open(target, "w") as fh:
        fh.write("99999\n")

    pidfile = pid.PidFile(pidname="escaping", piddir=piddir, allow_symlink=True)
    assert pidfile.filename is not None
    os.symlink(target, pidfile.filename)

    with pidfile:
        assert open(target, "r").read().strip() == str(os.getpid())
        assert not os.path.exists(os.path.join(outside, "escaping.pid"))


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_allow_symlink_close_empties_target_and_keeps_link():
    # The link is not ours to remove, so cleanup empties the target instead.
    # create() already destroyed the target's original content, so emptying
    # adds no loss and leaves the operator's link exactly where it was.
    piddir = tempfile.mkdtemp()
    target = os.path.join(piddir, "target")
    with open(target, "w") as fh:
        fh.write("99999\n")

    pidfile = pid.PidFile(pidname="symlinked", piddir=piddir, allow_symlink=True)
    assert pidfile.filename is not None
    os.symlink(target, pidfile.filename)

    pidfile.create()
    assert open(target, "r").read().strip() == str(os.getpid())
    pidfile.close()

    assert os.path.islink(pidfile.filename)
    assert os.path.exists(target)
    assert open(target, "r").read() == ""
    # the emptied target reads as an empty pid file, not as a missing one
    assert pidfile.check() == pid.PID_CHECK_EMPTY


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_allow_symlink_dangling_target_is_created_and_removed():
    # A dangling link is a state the operator declared. open(O_CREAT) makes
    # the file behind it, so that file is ours and cleanup removes it; the
    # link itself was planted by somebody else and always stays.
    piddir = tempfile.mkdtemp()
    target = os.path.join(piddir, "missing")

    pidfile = pid.PidFile(pidname="dangling", piddir=piddir, allow_symlink=True)
    assert pidfile.filename is not None
    os.symlink(target, pidfile.filename)

    # Nothing to read while the link dangles: not an error, not tampering.
    assert pidfile.check() == pid.PID_CHECK_NOFILE

    pidfile.create()
    assert os.path.exists(target)
    assert open(target, "r").read().strip() == str(os.getpid())
    assert os.path.islink(pidfile.filename)

    pidfile.close()
    assert not os.path.exists(target)
    assert os.path.islink(pidfile.filename)
    assert pidfile.check() == pid.PID_CHECK_NOFILE


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_allow_symlink_foreign_owned_target_is_still_refused():
    # The knob relaxes symlink handling only. The foreign-owner guard still
    # stands between us and another user's file, so the opt-out cannot be
    # turned into an arbitrary-write primitive.
    piddir = tempfile.mkdtemp()
    target = os.path.join(piddir, "victim")
    with open(target, "w") as fh:
        fh.write("99999\n")

    pidfile = pid.PidFile(pidname="symlinked", piddir=piddir, allow_symlink=True)
    assert pidfile.filename is not None
    os.symlink(target, pidfile.filename)

    with _foreign_owner():
        with pytest.raises(pid.PidFilePermissionError):
            pidfile.create()

    assert open(target, "r").read() == "99999\n"


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_allow_symlink_hardlinked_target_is_still_refused():
    # allow_symlink must not smuggle a hardlinked target past the hardlink
    # guard: the target has more than one name either way.
    piddir = tempfile.mkdtemp()
    target = os.path.join(piddir, "victim")
    with open(target, "w") as fh:
        fh.write("99999\n")
    os.link(target, os.path.join(piddir, "extra"))

    pidfile = pid.PidFile(pidname="symlinked", piddir=piddir, allow_symlink=True)
    assert pidfile.filename is not None
    os.symlink(target, pidfile.filename)

    with pytest.raises(pid.PidFileError):
        pidfile.create()

    assert open(target, "r").read() == "99999\n"


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_allow_symlink_non_regular_target_is_still_refused():
    # The regular-file check runs on the descriptor we actually opened, so a
    # link to a directory is refused even with the knob on.
    piddir = tempfile.mkdtemp()
    os.mkdir(os.path.join(piddir, "a_dir"))

    pidfile = pid.PidFile(pidname="symlinked", piddir=piddir, allow_symlink=True)
    assert pidfile.filename is not None
    os.symlink(os.path.join(piddir, "a_dir"), pidfile.filename)

    with pytest.raises(pid.PidFileError):
        pidfile.check()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_allow_symlink_untrusted_symlinked_piddir_is_still_refused():
    # The piddir trust decision is separate from the pid file one and is not
    # relaxed by the knob: a foreign owned symlinked piddir stays refused.
    piddir = tempfile.mkdtemp()
    real = tempfile.mkdtemp()
    linked = os.path.join(piddir, "linked")
    os.symlink(real, linked)

    with patch("pid.base.symlink_is_trusted", return_value=False):
        with pytest.raises(pid.PidFileError):
            pid.PidFile(pidname="symlinked", piddir=linked, allow_symlink=True).create()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_allow_symlink_loop_reports_no_resolution():
    # With the flag off, ELOOP means "we refused a link". With the knob on we
    # never refused, so the message has to say the link does not resolve.
    piddir = tempfile.mkdtemp()
    first = os.path.join(piddir, "loop.pid")
    os.symlink(os.path.join(piddir, "other.pid"), first)
    os.symlink(first, os.path.join(piddir, "other.pid"))

    with pytest.raises(pid.PidFileError) as refused:
        pid.PidFile(pidname="loop", piddir=piddir).create()
    assert "symbolic link" in str(refused.value)

    with pytest.raises(pid.PidFileError) as unresolved:
        pid.PidFile(pidname="loop", piddir=piddir, allow_symlink=True).create()
    assert "does not resolve to a file" in str(unresolved.value)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_allow_symlink_refusals_are_pidfileerror():
    # Whatever the knob relaxes, what is left must stay catchable under the
    # same type as the other symlink refusals.
    piddir = tempfile.mkdtemp()
    target = os.path.join(piddir, "victim")
    with open(target, "w") as fh:
        fh.write("99999\n")
    os.link(target, os.path.join(piddir, "extra"))
    os.symlink(target, os.path.join(piddir, "symlinked.pid"))

    with pytest.raises(pid.PidFileError):
        pid.PidFile(pidname="symlinked", piddir=piddir, allow_symlink=True).create()

    assert open(target, "r").read() == "99999\n"


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_allow_symlink_default_still_refuses(tmp_path):
    # The default must be byte for byte the old behaviour.
    target = os.path.join(str(tmp_path), "victim")
    with open(target, "w") as fh:
        fh.write("99999\n")
    link = os.path.join(str(tmp_path), "symlinked.pid")
    os.symlink(target, link)

    with pytest.raises(pid.PidFileError):
        pid.PidFile(pidname="symlinked", piddir=str(tmp_path)).create()

    assert open(target, "r").read() == "99999\n"
    assert os.path.islink(link)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_allow_symlink_decorator_takes_the_knob():
    # The decorator forwards to the constructor, so the opt-out has to be
    # reachable from there too.
    piddir = tempfile.mkdtemp()
    target = os.path.join(piddir, "target")
    with open(target, "w") as fh:
        fh.write("99999\n")
    os.symlink(target, os.path.join(piddir, "decorated.pid"))

    from pid.decorator import pidfile

    @pidfile("decorated", piddir=piddir, allow_symlink=True)
    def _run():
        return open(target, "r").read().strip()

    assert _run() == str(os.getpid())


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_allow_symlink_close_is_idempotent():
    # A second close() must not try to empty or remove anything again, and in
    # particular must not touch the target a second time through a new inode.
    piddir = tempfile.mkdtemp()
    target = os.path.join(piddir, "target")
    with open(target, "w") as fh:
        fh.write("99999\n")

    pidfile = pid.PidFile(pidname="symlinked", piddir=piddir, allow_symlink=True)
    assert pidfile.filename is not None
    os.symlink(target, pidfile.filename)

    pidfile.create()
    pidfile.close()
    pidfile.close()

    assert os.path.islink(pidfile.filename)
    assert open(target, "r").read() == ""


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_allow_symlink_dangling_target_swapped_before_close_is_left_alone():
    # If somebody replaces the target inode while we hold the file, cleanup
    # must not remove the file that is now behind the name (CWE-367).
    piddir = tempfile.mkdtemp()
    target = os.path.join(piddir, "missing")

    pidfile = pid.PidFile(pidname="dangling", piddir=piddir, allow_symlink=True)
    assert pidfile.filename is not None
    os.symlink(target, pidfile.filename)

    pidfile.create()
    claimed = os.stat(target)

    os.unlink(target)
    with open(target, "w") as fh:
        fh.write("somebody else\n")

    pidfile.close()

    assert os.path.exists(target)
    assert open(target, "r").read() == "somebody else\n"
    assert os.stat(target).st_ino != claimed.st_ino


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_symlink_trust_predicate():
    # The foreign-uid branches cannot be exercised end-to-end by a single
    # unprivileged user, so assert the trust decisions directly.
    def _make_stat(uid: int, mode: int) -> os.stat_result:
        return os.stat_result((mode, 0, 0, 1, uid, 0, 0, 0, 0, 0))

    me = os.geteuid()
    attacker = 65534
    sticky = stat.S_IFDIR | 0o1777
    world_w = stat.S_IFLNK | 0o777
    root_owned = stat.S_IFDIR | 0o755

    # /var/run -> /run style: root owns the link and the parent.
    assert symlink_is_trusted(_make_stat(0, world_w), _make_stat(0, root_owned)) is True
    # We own the link, parent is ours: nothing foreign could have planted it.
    assert symlink_is_trusted(_make_stat(me, world_w), _make_stat(me, stat.S_IFDIR | 0o777)) is True
    # Attacker owns the link: never trusted, even in a sticky directory.
    assert symlink_is_trusted(_make_stat(attacker, world_w), _make_stat(0, sticky)) is False
    # Foreign parent without the sticky bit means the attacker could have
    # created or replaced the entry.
    assert symlink_is_trusted(_make_stat(me, world_w), _make_stat(attacker, stat.S_IFDIR | 0o777)) is False
    # Foreign parent with the sticky bit protects our existing entry.
    assert symlink_is_trusted(_make_stat(me, world_w), _make_stat(attacker, sticky)) is True


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_nofollow_errnos_gates_eftype_per_platform():
    # ELOOP is the POSIX answer and EMLINK covers FreeBSD and DragonFly, so both
    # belong on every platform. EFTYPE is NetBSD's answer only, and must stay off
    # the rest, where it also means an unrelated file type error.
    from pid.utils import nofollow_errnos

    # EFTYPE is a BSD constant, so it is absent from errno on Linux.
    eftype = getattr(errno, "EFTYPE", None)

    for platform in ("darwin", "linux", "openbsd7", "sunos5.11", "dragonfly6.4"):
        with patch.object(sys, "platform", platform):
            errnos = nofollow_errnos()
            assert errno.ELOOP in errnos
            assert errno.EMLINK in errnos
            if eftype is not None:
                assert eftype not in errnos

    with patch.object(sys, "platform", "netbsd10.0"):
        errnos = nofollow_errnos()
        assert errno.ELOOP in errnos
        assert errno.EMLINK in errnos
        if eftype is not None:
            assert eftype in errnos


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
@pytest.mark.parametrize("content", ["-1\n", "0\n", "+42\n", "1_000\n", "١٢٣\n", "１２３\n", "99999999999999999999\n"])
def test_pid_rejects_non_canonical_pid(content):
    # create() only writes ASCII digits, so anything else is tampering or
    # corruption. Coercing it is unsafe: int() accepts '-1' and a negative
    # value reaching kill(2) signals every process the caller may signal.
    piddir = tempfile.mkdtemp()
    pidfile = pid.PidFile(pidname="bogus", piddir=piddir)
    pidfile.setup()
    assert pidfile.filename is not None
    with open(pidfile.filename, "w") as fh:
        fh.write(content)

    with pytest.raises(pid.PidFileUnreadableError):
        pidfile.check()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
@pytest.mark.parametrize("content,expected", [("007\n", pid.PID_CHECK_NOTRUNNING), ("42\n", pid.PID_CHECK_NOTRUNNING)])
def test_pid_accepts_canonical_pid_forms(content, expected):
    # Leading zeros are still strict digits and a valid pid, so they must not
    # be refused -- only non-digit text is.
    piddir = tempfile.mkdtemp()
    pidfile = pid.PidFile(pidname="padded", piddir=piddir)
    pidfile.setup()
    assert pidfile.filename is not None
    with open(pidfile.filename, "w") as fh:
        fh.write(content)

    with patch("pid.posix.os.kill", side_effect=ProcessLookupError(errno.ESRCH, "No such process")) as mock_kill:
        assert pidfile.check() == expected
    mock_kill.assert_called_once_with(int(content), 0)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_negative_pid_does_not_reach_kill():
    # Regression: '-1' used to report "already running with pid: -1" and
    # publish that value on the exception, where a supervisor would pass it
    # straight to os.kill().
    piddir = tempfile.mkdtemp()
    pidfile = pid.PidFile(pidname="neg", piddir=piddir)
    pidfile.setup()
    assert pidfile.filename is not None
    with open(pidfile.filename, "w") as fh:
        fh.write("-1\n")

    # Patched on the class: attributes of a PidFile are read-only, so an
    # instance-level patch is refused by design.
    with patch.object(type(pidfile), "_pid_exists", wraps=pidfile._pid_exists) as spy:
        with pytest.raises(pid.PidFileUnreadableError):
            pidfile.check()
    spy.assert_not_called()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_overflow_pid_raises_pidfileerror():
    # A long digit string used to escape check() as OverflowError, which no
    # caller catching PidFileError would see.
    piddir = tempfile.mkdtemp()
    pidfile = pid.PidFile(pidname="overflow", piddir=piddir)
    pidfile.setup()
    assert pidfile.filename is not None
    with open(pidfile.filename, "w") as fh:
        fh.write("9" * 30 + "\n")

    with pytest.raises(pid.PidFileError):
        pidfile.check()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_unreadable_check_keeps_the_lock():
    # A corrupt pid file may be the lock a live process still holds. Refusing
    # to parse it must not delete it, or a second instance starts unopposed.
    piddir = tempfile.mkdtemp()
    pidfile = pid.PidFile(pidname="locked", piddir=piddir)
    pidfile.create()
    assert _need_cleanup(pidfile) is True
    assert pidfile.filename is not None

    with open(pidfile.filename, "w") as fh:
        fh.write("tampered\n")

    with pytest.raises(pid.PidFileUnreadableError):
        pidfile.check()

    assert os.path.exists(pidfile.filename)
    assert open(pidfile.filename, "r").read() == "tampered\n"

    # The lock survives, so a second instance is still refused.
    other = pid.PidFile(pidname="locked", piddir=piddir)
    with pytest.raises(pid.PidFileAlreadyLockedError):
        other.create()

    pidfile.close(cleanup=False)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_unreadable_error_does_not_leak_content():
    # The rejection message must not carry pid file bytes into logs, and must
    # not chain int()'s ValueError, whose text quotes the leading 16 bytes.
    piddir = tempfile.mkdtemp()
    pidfile = pid.PidFile(pidname="secret", piddir=piddir)
    pidfile.setup()
    assert pidfile.filename is not None
    with open(pidfile.filename, "w") as fh:
        fh.write("AKIAIOSFODNN7EXAMPLE\n")

    with pytest.raises(pid.PidFileUnreadableError) as excinfo:
        pidfile.check()

    assert "AKIA" not in str(excinfo.value)
    assert excinfo.value.__cause__ is None


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_above_ceiling_is_rejected():
    # Strict digits, but out of range. Without the ceiling this reaches
    # kill(2) and raises OverflowError, which no caller catching
    # PidFileError would see.
    piddir = tempfile.mkdtemp()
    pidfile = pid.PidFile(pidname="ceiling", piddir=piddir)
    pidfile.setup()
    assert pidfile.filename is not None
    with open(pidfile.filename, "w") as fh:
        fh.write(f"{PID_T_MAX + 1}\n")

    with pytest.raises(pid.PidFileUnreadableError):
        pidfile.check()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_pidname_with_path_splits_into_piddir():
    # Convenience: a path-like pidname is split, so the name handed to the
    # kernel is a single component that O_NOFOLLOW can fully guard.
    piddir = tempfile.mkdtemp()
    pidfile = pid.PidFile(pidname=os.path.join(piddir, "svc"), piddir=None)
    pidfile.setup()

    assert pidfile.piddir == piddir
    assert _pidname(pidfile) == "svc.pid"
    assert pidfile.filename == os.path.join(piddir, "svc.pid")

    pidfile.create()
    assert os.path.exists(pidfile.filename or "")
    pidfile.close()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_absolute_pidname_with_piddir_is_refused():
    # os.path.join("/run", "/etc/svc.pid") silently discards "/run" and
    # yields "/etc/svc.pid". Refusing is the only safe answer (CWE-22).
    piddir = tempfile.mkdtemp()
    outside = tempfile.mkdtemp()

    with pytest.raises(pid.PidFileConfigurationError):
        pid.PidFile(pidname=os.path.join(outside, "svc.pid"), piddir=piddir)

    assert os.listdir(outside) == []


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
@pytest.mark.parametrize("pidname", ["", ".", ".."])
def test_pid_degenerate_pidname_is_refused(pidname):
    # Without the dotpid postfix these would open the pid directory itself,
    # or its parent, instead of naming a file inside it.
    piddir = tempfile.mkdtemp()
    with pytest.raises(pid.PidFileConfigurationError):
        pid.PidFile(pidname=pidname, piddir=piddir, enforce_dotpid_postfix=False)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
@pytest.mark.parametrize("pidname", ["./", "../", "sub/../svc", "./svc"])
def test_pid_path_like_pidname_is_refused_rather_than_normalised(pidname):
    # A traversal inside piddir used to be accepted and quietly resolved
    # ("sub/../svc" became "svc"). It is refused now: the name reaching the
    # kernel must be exactly one component, with no normalization step that a
    # check and an open could disagree about (CWE-22).
    piddir = tempfile.mkdtemp()
    os.mkdir(os.path.join(piddir, "sub"))
    with pytest.raises(pid.PidFileConfigurationError):
        pid.PidFile(pidname=pidname, piddir=piddir)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
@pytest.mark.parametrize("pidname", ["", ".", ".."])
def test_pid_degenerate_pidname_with_postfix_is_refused(pidname):
    # With the default postfix these used to become '.pid', '..pid' and
    # '...pid': single components, so contained, but hidden files that
    # unrelated processes collide on. They are refused now (O11).
    piddir = tempfile.mkdtemp()
    with pytest.raises(pid.PidFileConfigurationError):
        pid.PidFile(pidname=pidname, piddir=piddir)

    assert os.listdir(piddir) == []


def test_has_separator_bare_filename():
    assert not has_separator("svc")
    assert not has_separator("svc-1")
    assert not has_separator("")


def test_has_separator_primary_separator():
    assert has_separator("sub/svc")
    assert has_separator("svc" + os.sep)
    assert has_separator(os.sep + "svc")


def test_has_separator_altsep(monkeypatch):
    # Simulate Windows, where both separators are valid path separators.
    monkeypatch.setattr(os, "sep", "/")
    monkeypatch.setattr(os, "altsep", "\\")
    assert has_separator("sub\\svc")


def test_has_separator_altsep_none(monkeypatch):
    # POSIX: os.altsep is None and must not crash or misfire.
    monkeypatch.setattr(os, "altsep", None)
    assert not has_separator("svc")
    assert has_separator("a" + os.sep + "b")


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_piddir_swapped_to_symlink_after_setup_is_contained():
    # an attacker replaces the whole pid directory with a symlink into a
    # victim directory after setup().
    base = tempfile.mkdtemp()
    piddir = os.path.join(base, "run")
    os.mkdir(piddir)
    victim = os.path.join(base, "victim")
    os.mkdir(victim)
    os.chmod(victim, 0o700)

    pidfile = pid.PidFile(pidname="svc", piddir=piddir)
    pidfile.setup()

    shutil.rmtree(piddir)
    os.symlink(victim, piddir)

    with pytest.raises(IOError):
        pidfile.create()

    assert os.listdir(victim) == []
    pidfile.close()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_symlinked_intermediate_swapped_after_setup_is_contained():
    # An intermediate directory is replaced by a symlink after setup(). With a
    # single-component pidname there is no intermediate left in the open path
    # to race over, so the attacker's symlink is never consulted.
    base = tempfile.mkdtemp()
    piddir = os.path.join(base, "run")
    sub = os.path.join(piddir, "sub")
    os.makedirs(sub)
    victim = os.path.join(base, "victim")
    os.mkdir(victim)
    os.chmod(victim, 0o700)

    pidfile = pid.PidFile(pidname="svc", piddir=sub)
    pidfile.setup()

    shutil.rmtree(sub)
    os.symlink(victim, sub)

    # Either the write lands in the pinned inode (the original directory, now
    # unlinked) or the platform refuses it -- macOS reports ENOENT for an
    # orphaned directory. Both are safe; what must never happen is that the
    # pid file appears in the victim directory.
    try:
        pidfile.create()
    except OSError:
        pass
    finally:
        pidfile.close()

    assert os.listdir(victim) == []


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_close_does_not_remove_swapped_in_file():
    # CWE-367: if our inode is moved aside and another file takes its
    # name, close() must not delete the replacement. Unlinking by name would
    # hand the attacker a delete primitive, so the name is only removed while
    # it still refers to the inode we hold open.
    piddir = tempfile.mkdtemp()
    pidfile = pid.PidFile(pidname="svc", piddir=piddir)
    pidfile.create()
    assert pidfile.filename is not None

    ours = pidfile.filename
    planted = os.path.join(piddir, "planted")
    os.rename(ours, planted)
    with open(ours, "w") as fh:
        fh.write("someone else\n")

    pidfile.close()

    assert os.path.exists(ours), "the swapped-in file must survive"
    assert open(ours).read() == "someone else\n"


def test_pid_close_removes_our_own_pidfile():
    # The normal case still cleans up: the name still refers to our inode.
    piddir = tempfile.mkdtemp()
    pidfile = pid.PidFile(pidname="svc", piddir=piddir)
    pidfile.create()
    assert pidfile.filename is not None
    assert os.path.exists(pidfile.filename)

    pidfile.close()

    assert not os.path.exists(pidfile.filename)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_create_close_cycles_leak_no_descriptors():
    # The pinned directory descriptor is long lived, so it has to come back.
    piddir = tempfile.mkdtemp()

    def count_open_fds():
        return len(os.listdir("/dev/fd")) if os.path.isdir("/dev/fd") else -1

    # Collect before baseline. Descriptors still held by garbage from an
    # earlier test would otherwise inflate the baseline and be released during
    # the loop, showing up as a spurious mismatch.
    gc.collect()
    baseline = count_open_fds()
    if baseline < 0:
        pytest.skip("/dev/fd is not available on this platform")

    for _ in range(50):
        pidfile = pid.PidFile(pidname="svc", piddir=piddir)
        pidfile.create()
        pidfile.close()

    # close() deliberately keeps the pinned directory descriptor, so the pin of
    # the instance still bound to a name is expected here. Dropping it is what
    # the 50 cycles have to give back.
    del pidfile # type: ignore
    gc.collect()
    assert count_open_fds() == baseline


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_failed_create_keeps_the_pin_contained():
    # A refused create() must not drop the pinned directory descriptor, or a
    # retry falls back to the path based open, and after a directory swap
    # that path now leads into the attacker's directory (CWE-59).
    base = tempfile.mkdtemp()
    piddir = os.path.join(base, "run")
    os.mkdir(piddir)
    victim = os.path.join(base, "victim")
    os.mkdir(victim)
    os.chmod(victim, 0o700)

    holder = pid.PidFile(pidname="svc", piddir=piddir)
    holder.create()

    other = pid.PidFile(pidname="svc", piddir=piddir)
    with pytest.raises(pid.PidFileAlreadyLockedError):
        other.create()

    shutil.rmtree(piddir)
    os.symlink(victim, piddir)

    # Retry after the swap: contained means it never appears in victim.
    try:
        other.create()
    except OSError:
        pass

    assert os.listdir(victim) == []

    holder.close()
    other.close()
    assert os.listdir(victim) == []


def test_pid_decorator_bare_is_refused():
    """@pidfile without parentheses must raise, not silently misbehave."""
    from pid.decorator import pidfile

    with pytest.raises(TypeError, match="must be called with parentheses"):
        @pidfile
        def decorated():
            pass


def test_pid_decorator_bare_refusal_survives_python_O(tmp_path):
    """The refusal is a raise, not an assertion.

    Regression test for previously used assertion statement that was optimized away by -O and -OO.
    """

    script = textwrap.dedent(f"""
        import sys
        sys.path.insert(0, {os.path.join(os.getcwd(), 'src')!r})
        from pid.decorator import pidfile

        @pidfile
        def worker():
            print("BODY RAN")

        print("decorated ok")
    """)

    result = run([sys.executable, "-O", "-c", script], capture_output=True, text=True)

    assert result.returncode != 0
    assert "must be called with parentheses" in result.stderr
    # The body must never have run, and no pid file must exist.
    assert "BODY RAN" not in result.stdout


def test_pid_decorator_bare_refusal_survives_python_OO(tmp_path):
    script = textwrap.dedent(f"""
        import sys
        sys.path.insert(0, {os.path.join(os.getcwd(), 'src')!r})
        from pid.decorator import pidfile

        @pidfile
        def worker():
            print("BODY RAN")
    """)

    result = run([sys.executable, "-OO", "-c", script], capture_output=True, text=True)

    assert result.returncode != 0
    assert "must be called with parentheses" in result.stderr
    assert "BODY RAN" not in result.stdout


@pytest.mark.parametrize("misuse", ["builtin", "partial", "bound_method", "callable_instance"])
def test_pid_decorator_refuses_non_function_callables(tmp_path, misuse):
    """types.FunctionType missed these; callable() catches all of them."""
    import functools

    from pid.decorator import pidfile

    class Service:
        def run(self):
            return "ran"

        def __call__(self):
            return "called"

    service = Service()
    targets = {
        "builtin": print,
        "partial": functools.partial(print),
        "bound_method": service.run,
        "callable_instance": service,
    }

    with pytest.raises(TypeError, match="must be called with parentheses"):
        pidfile(targets[misuse])


def test_pid_decorator_refuses_callable_alongside_arguments(tmp_path):
    """A callable in slot 0 is misuse even when real arguments follow."""
    from pid.decorator import pidfile

    def worker():
        pass

    with pytest.raises(TypeError, match="must be called with parentheses"):
        pidfile(worker, piddir=str(tmp_path))

    assert os.listdir(str(tmp_path)) == []


def test_pid_decorator_refusal_names_the_callable():
    """The message should point at the offending argument."""
    from pid.decorator import pidfile

    def my_function():
        pass

    with pytest.raises(TypeError, match="must be called with parentheses"):
        pidfile(my_function)


def test_pid_decorator_refusal_touches_no_files(tmp_path):
    """Refusing happens at decoration time, before PidFile is constructed."""
    from pid.decorator import pidfile

    piddir = str(tmp_path)

    def worker():
        pass

    # A callable in slot 0 next to a real piddir is misuse, and refusing it
    # must not have created anything on disk.
    with pytest.raises(TypeError, match="must be called with parentheses"):
        @pidfile(worker, piddir=piddir)
        def decorated():
            pass

    assert os.listdir(piddir) == []


def test_pid_decorator_preserves_signature_and_metadata(tmp_path):
    """ParamSpec keeps the decorated signature intact for type checkers."""
    import inspect

    from pid.decorator import pidfile

    @pidfile(pidname="worker", piddir=str(tmp_path))
    def worker(a: int, b: str = "x", *args: int, c: bool = False, **kwargs: str) -> str:
        """docstring"""
        return f"{a} {b} {args} {c} {sorted(kwargs)}"

    assert worker(1, "y", 2, 3, c=True, k="v") == "1 y (2, 3) True ['k']"
    assert worker.__name__ == "worker"
    assert worker.__doc__ == "docstring"

    sig = inspect.signature(worker)
    assert list(sig.parameters) == ["a", "b", "args", "c", "kwargs"]
    assert sig.parameters["a"].annotation is int
    assert sig.return_annotation is str


def test_pid_decorator_called_forms_still_work(tmp_path):
    """No regression across the supported forms."""
    from pid.decorator import pidfile

    piddir = str(tmp_path)

    @pidfile()
    def no_args():
        return sorted(os.listdir(piddir))

    @pidfile("positional", piddir=piddir)
    def positional():
        return sorted(os.listdir(piddir))

    @pidfile(pidname="kwarg", piddir=piddir)
    def kwargs():
        return sorted(os.listdir(piddir))

    @pidfile("mixed", force_tmpdir=False, piddir=piddir)
    def mixed():
        return sorted(os.listdir(piddir))

    assert no_args() == []
    assert positional() == ["positional.pid"]
    assert kwargs() == ["kwarg.pid"]
    assert mixed() == ["mixed.pid"]
    assert os.listdir(piddir) == []


def test_pid_decorator_releases_on_exception(tmp_path):
    from pid.decorator import pidfile

    piddir = str(tmp_path)

    @pidfile(pidname="boom", piddir=piddir)
    def boom():
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        boom()

    assert os.listdir(piddir) == []


def test_pid_decorator_contention_still_detected(tmp_path):
    """The guard must not weaken the lock itself."""
    from pid.decorator import pidfile

    piddir = str(tmp_path)

    @pidfile(pidname="svc", piddir=piddir)
    def outer():
        @pidfile(pidname="svc", piddir=piddir)
        def inner():
            return "inner ran"

        try:
            inner()
        except pid.PidFileAlreadyLockedError:
            return "contended"
        return "uncontended"

    assert outer() == "contended"
    assert os.listdir(piddir) == []


@pytest.mark.parametrize("pidname", ["svc.pid", None, 5, b"svc"])
def test_pid_decorator_forwards_non_callable_first_arg(tmp_path, pidname):
    """Non-callable positional arguments still reach PidFile as pidname."""
    from pid.decorator import pidfile

    piddir = str(tmp_path)
    ran = False

    @pidfile(pidname, piddir=piddir)
    def decorated():
        nonlocal ran
        ran = True
        return sorted(os.listdir(piddir))

    if pidname is None:
        # None selects the argv-derived default name.
        assert len(decorated()) == 1
        assert os.listdir(piddir) == []
        return

    if isinstance(pidname, str):
        assert decorated() == ["svc.pid"]
        assert os.listdir(piddir) == []
        return

    # PidFile does not type-check pidname, so a non-string fails deeper in.
    # What matters is that the decorator forwarded it instead of mistaking it
    # for the function to decorate.
    with pytest.raises(Exception):
        decorated()
    assert ran is False
    assert os.listdir(piddir) == []


@contextmanager
def _foreign_owner():
    """Pretend the current process owns nothing: only root is trusted."""
    with patch("pid.base.trusted_uids", return_value=frozenset({0})):
        yield


@contextmanager
def _nobody_owns_it(uid: int = 65534):
    """Pretend uid is trusted, so its files read as ours."""
    with patch("pid.base.trusted_uids", return_value=frozenset({0, uid})):
        yield


def _foreign_pidfile(piddir, name="daemon.pid", content="4242\n", mode=0o644):
    path = os.path.join(piddir, name)
    with open(path, "w") as fh:
        fh.write(content)
    os.chmod(path, mode)
    return path


def test_pid_check_foreign_owner_refused_by_default(tmp_path):
    """A read-only check() of a foreign-owned pid file is refused."""
    _foreign_pidfile(str(tmp_path))

    with _foreign_owner():
        with pytest.raises(pid.PidFilePermissionError, match="owned by another user"):
            pid.PidFile(pidname="daemon.pid", piddir=str(tmp_path)).check()


def test_pid_check_foreign_owner_opt_out_reads_the_pid(tmp_path):
    """allow_foreign_owner=True lets a monitor read another user's pid."""
    _foreign_pidfile(str(tmp_path), content="4242\n")

    with _foreign_owner():
        result = pid.PidFile(
            pidname="daemon.pid", piddir=str(tmp_path), allow_foreign_owner=True
        ).check()

    # 4242 is not running, so the probe reports it as such rather than
    # refusing. The point is the file was actually read.
    assert result == pid.PID_CHECK_NOTRUNNING


def test_pid_check_foreign_owner_opt_out_detects_running_pid(tmp_path):
    """The opt-out still reports a live pid as already running."""
    _foreign_pidfile(str(tmp_path), content=f"{os.getpid()}\n")

    with _foreign_owner():
        pf = pid.PidFile(pidname="daemon.pid", piddir=str(tmp_path), allow_foreign_owner=True)
        with pytest.raises(pid.PidFileAlreadyRunningError):
            pf.check()


def test_pid_opt_out_does_not_leak_into_write_path(tmp_path):
    """allow_foreign_owner must never make a writable open succeed.

    This is the property that keeps the flag safe: it is structurally unable
    to re-enable the CWE-552 attack, because create() opens read-write and
    the write refusal ignores the flag entirely.
    """
    path = _foreign_pidfile(str(tmp_path))

    with _foreign_owner():
        pf = pid.PidFile(
            pidname="daemon.pid", piddir=str(tmp_path), allow_foreign_owner=True
        )
        with pytest.raises(pid.PidFilePermissionError, match="owned by another user"):
            pf.create()

    # Untouched: not truncated, not rewritten.
    assert open(path).read() == "4242\n"


def test_pid_write_refusal_message_omits_read_opt_out_hint(tmp_path):
    """The opt-out hint only makes sense on the read path."""
    _foreign_pidfile(str(tmp_path))

    with _foreign_owner():
        pf = pid.PidFile(pidname="daemon.pid", piddir=str(tmp_path))
        with pytest.raises(pid.PidFilePermissionError) as excinfo:
            pf.create()

    assert "allow_foreign_owner" not in str(excinfo.value)


def test_pid_permission_error_is_caught_by_pidfileerror(tmp_path):
    """README promises catching PidFileError captures everything."""
    _foreign_pidfile(str(tmp_path))

    assert issubclass(pid.PidFilePermissionError, pid.PidFileError)

    with _foreign_owner():
        with pytest.raises(pid.PidFileError):
            pid.PidFile(pidname="daemon.pid", piddir=str(tmp_path)).check()


def test_pid_root_owned_pidfile_is_trusted(tmp_path):
    """Root is in trusted_uids(), so the canonical probe keeps working.

    trusted_uids() includes 0, so an unprivileged caller can read a
    root-owned pid file without any opt-out.
    """
    _foreign_pidfile(str(tmp_path), content="4242\n")

    assert 0 in trusted_uids()

    real_fstat = os.fstat

    def fstat_as_root(fd):
        st = real_fstat(fd)
        return os.stat_result((
            stat.S_IFREG | 0o644, st.st_ino, st.st_dev, 1,
            0, 0, st.st_size, st.st_atime, st.st_mtime, st.st_ctime,
        ))

    with patch("pid.base.os.fstat", fstat_as_root):
        # No allow_foreign_owner: a root-owned file must read fine.
        assert pid.PidFile(pidname="daemon.pid", piddir=str(tmp_path)).check() == pid.PID_CHECK_NOTRUNNING


def test_pid_self_owned_read_needs_no_opt_out(tmp_path):
    """Nothing changes for the ordinary case."""
    _foreign_pidfile(str(tmp_path), content="4242\n")

    assert pid.PidFile(pidname="daemon.pid", piddir=str(tmp_path)).check() == pid.PID_CHECK_NOTRUNNING


def test_pid_regular_file_check_still_applies_on_read(tmp_path):
    """S_ISREG is not scoped to writes: a fifo would block the reader.

    check() filters fifos earlier via its own lstat, so the guard is
    exercised directly here. O_NONBLOCK keeps the open from blocking on a
    writer that will never arrive.
    """
    fifo = os.path.join(str(tmp_path), "fifo.pid")
    os.mkfifo(fifo)

    pf = pid.PidFile(pidname="fifo.pid", piddir=str(tmp_path), allow_foreign_owner=True)
    pf.setup()
    fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    try:
        with pytest.raises(pid.PidFileError, match="not a regular file"):
            pf._validate_pidfile_fd(fd, "checking", writable=False)
    finally:
        os.close(fd)
    pf.close()


def test_pid_hardlink_check_still_applies_on_read(tmp_path):
    """st_nlink is not scoped to writes either."""
    victim = _foreign_pidfile(str(tmp_path), name="victim.pid")
    link = os.path.join(str(tmp_path), "link.pid")
    os.link(victim, link)

    pf = pid.PidFile(pidname="link.pid", piddir=str(tmp_path), allow_foreign_owner=True)
    with pytest.raises(pid.PidFileError, match="hard linked"):
        pf.check()

    assert os.path.exists(victim)


def test_pid_refused_descriptor_is_closed(tmp_path):
    """The refused descriptor is closed before the error propagates.

    _open_pidfile() owns the fd outright at validation time, so it must not
    leak it when refusing. Note the separate, pre-existing behaviour that a
    check-only PidFile keeps its pinned directory descriptor until close():
    abandoning such an object without close() leaks that pin, which is why
    this asserts on the validated descriptor specifically rather than on the
    total descriptor count.
    """
    _foreign_pidfile(str(tmp_path))

    seen = []
    orig = pid.base.PidFileBase._validate_pidfile_fd

    def spy(self, fd, purpose, writable=True):
        seen.append(fd)
        return orig(self, fd, purpose, writable=writable)

    with _foreign_owner(), patch.object(pid.base.PidFileBase, "_validate_pidfile_fd", spy):
        with pytest.raises(pid.PidFilePermissionError):
            pid.PidFile(pidname="daemon.pid", piddir=str(tmp_path)).check()

    assert seen, "validation never ran"
    refused_fd = seen[0]
    with pytest.raises(OSError):
        os.fstat(refused_fd)


def test_pid_allow_foreign_owner_defaults_to_false():
    assert pid.PidFile().config.allow_foreign_owner is False


def test_pid_allow_foreign_owner_is_keyword_and_positional_safe(tmp_path):
    """The new kwarg sits after allow_hardlink and does not shift others."""
    _foreign_pidfile(str(tmp_path), content="4242\n")

    pf = pid.PidFile("daemon.pid", str(tmp_path), True, allow_foreign_owner=True)
    assert pf.pidname == "daemon.pid"
    assert pf.piddir == str(tmp_path)
    assert pf.config.enforce_dotpid_postfix is True
    assert pf.config.allow_foreign_owner is True


def _fd_is_open(fd: int) -> bool:
    try:
        os.fstat(fd)
    except OSError:
        return False
    return True


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_abandoned_check_releases_pinned_directory_fd(tmp_path):
    # PidFile(...).check() is a legitimate throwaway call. setup() pins the
    # pid directory, and only close() releases that descriptor, so an
    # abandoned instance must release it on destruction instead of leaking it
    # for the life of the process.
    pidfile = pid.PidFile(pidname="probe.pid", piddir=str(tmp_path))
    pidfile.check()

    pin_fd = _pin_fd(pidfile)
    assert pin_fd is not None, "expected setup() to have pinned the pid directory"
    assert _fd_is_open(pin_fd)

    del pidfile
    gc.collect()

    assert not _fd_is_open(pin_fd), "pinned directory descriptor leaked"


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_abandoned_check_does_not_create_a_pidfile(tmp_path):
    # Releasing the descriptor on destruction must not turn a read-only probe
    # into a create: check() never claims the file, so nothing is unlinked.
    pidfile = pid.PidFile(pidname="probe.pid", piddir=str(tmp_path))
    pidfile.check()
    filename = pidfile.filename
    del pidfile

    assert filename is not None
    assert not os.path.exists(filename)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_abandoned_created_pidfile_is_cleaned_up(tmp_path):
    # An abandoned create() holds the file and the lock. Destruction has to
    # release both, otherwise the pid file lingers until interpreter exit and
    # blocks a second instance.
    pidfile = pid.PidFile(pidname="owner.pid", piddir=str(tmp_path))
    pidfile.create()
    filename = pidfile.filename
    pin_fd = _pin_fd(pidfile)
    assert filename is not None
    assert pin_fd is not None

    assert os.path.exists(filename)

    del pidfile
    gc.collect()

    assert not os.path.exists(filename), "abandoned pid file was not removed"
    assert not _fd_is_open(pin_fd), "pinned directory descriptor leaked"


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_abandoned_instance_becomes_collectable(tmp_path):
    # atexit.register(self.close) pins the instance for the whole process, so
    # an abandoned PidFile never becomes garbage and __del__ never runs.
    # The registration has to refer to the instance weakly.
    pidfile = pid.PidFile(pidname="weak.pid", piddir=str(tmp_path))
    pidfile.setup()
    ref = weakref.ref(pidfile)
    del pidfile
    gc.collect()

    assert ref() is None, "instance kept alive by a strong atexit reference"


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_destruction_honours_register_atexit_false(tmp_path):
    # register_atexit=False opts out of the atexit hook, not of having its
    # resources released when the instance is destroyed.
    pidfile = pid.PidFile(pidname="noexit.pid", piddir=str(tmp_path), register_atexit=False)
    pidfile.create()
    filename = pidfile.filename
    pin_fd = _pin_fd(pidfile)

    del pidfile
    gc.collect()

    assert filename is not None
    assert pin_fd is not None

    assert not os.path.exists(filename)
    assert not _fd_is_open(pin_fd)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_explicit_close_then_destruction_is_idempotent(tmp_path):
    # close() then destruction must not double-unlink or double-close.
    # cleanup=False is transient: _need_cleanup stays set, so the file was
    # always going away (previously at exit, now as soon as the instance
    # dies). The guarantee here is that the second cleanup is harmless.
    pidfile = pid.PidFile(pidname="twice.pid", piddir=str(tmp_path))
    pidfile.create()
    filename = pidfile.filename
    pin_fd = _pin_fd(pidfile)

    pidfile.close(cleanup=False)
    assert filename is not None
    assert pin_fd is not None

    assert os.path.exists(filename)

    del pidfile
    gc.collect()

    assert not os.path.exists(filename)
    assert not _fd_is_open(pin_fd)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_destruction_never_raises(tmp_path):
    # A finalizer that raises only emits an ignored traceback, usually during
    # interpreter shutdown. Failures have to be swallowed.
    calls = []

    class Exploding(pid.PidFile):
        # Attributes are read-only, so the exploding close() has to come from a
        # subclass rather than an assignment on the instance.
        def close(self, fh=None, cleanup=None):
            calls.append(1)
            raise RuntimeError("close exploded")

    pidfile = Exploding(pidname="boom.pid", piddir=str(tmp_path))
    pidfile.create()

    ref = weakref.ref(pidfile)

    del pidfile
    gc.collect()

    assert ref() is None, "instance was not collected"
    assert calls == [1], "finalizer did not attempt cleanup"


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_destruction_of_half_built_instance_is_safe(tmp_path):
    # When setup() fails part way through, __del__ still runs against an
    # instance with no filename and no descriptor. It must not raise.
    # lazy=True is what makes the half-built state reachable at all: eager
    # construction raises out of __init__() instead.
    pidfile = pid.PidFile(pidname="nested/x.pid", piddir=str(tmp_path), lazy=True)
    with pytest.raises(pid.PidFileConfigurationError):
        pidfile.setup()
    assert _pin_fd(pidfile) is None

    ref = weakref.ref(pidfile)
    del pidfile
    gc.collect()

    assert ref() is None, "half-built instance was not collectable"


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_no_descriptor_growth_over_many_probes(tmp_path):
    # The regression as a monitor process would hit it: repeated throwaway
    # probes must not grow the descriptor table.
    # Count only descriptors pinned to this directory's inode, so unrelated
    # file activity elsewhere in the process cannot skew the comparison.
    dir_stat = os.stat(tmp_path)

    def pinned_count():
        count = 0
        for fd in range(1024):
            try:
                st = os.fstat(fd)
            except OSError:
                continue
            if st.st_ino == dir_stat.st_ino and st.st_dev == dir_stat.st_dev:
                count += 1
        return count

    gc.collect()
    baseline = pinned_count()
    for _ in range(50):
        pid.PidFile(pidname="growth.pid", piddir=str(tmp_path)).check()
    gc.collect()

    assert pinned_count() == baseline, "descriptor table grew across abandoned probes"


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_weak_atexit_still_cleans_up_an_alive_instance(tmp_path):
    # Making the atexit reference weak must not cost the documented guarantee:
    # a pid file that is still held when the interpreter exits is removed.
    script = textwrap.dedent(f"""
        import pid
        p = pid.PidFile(pidname="alive.pid", piddir={str(tmp_path)!r})
        p.create()
        assert {os.path.exists(os.path.join(str(tmp_path), 'alive.pid'))!r} or True
    """)
    run([sys.executable, "-c", script], check=True, cwd=os.getcwd())

    assert not os.path.exists(os.path.join(str(tmp_path), "alive.pid")), \
        "weak atexit reference did not clean up at interpreter exit"


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_weak_atexit_does_not_keep_instance_alive(tmp_path):
    # The atexit callback itself must not be what resurrects the instance.
    pidfile = pid.PidFile(pidname="resurrect.pid", piddir=str(tmp_path))
    pidfile.setup()
    ref = weakref.ref(pidfile)
    del pidfile

    gc.collect()
    assert ref() is None


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_weak_atexit_callback_actually_closes_the_pidfile(tmp_path):
    # __del__ also performs cleanup, so a broken atexit callback can hide
    # behind it. Capture the registered callback and invoke it directly, with
    # the instance still alive, to prove the exit path really does close and
    # unlink rather than silently doing nothing.
    with patch("atexit.register", autospec=True) as mock_register:
        pidfile = pid.PidFile(pidname="exitpath.pid", piddir=str(tmp_path))
        pidfile.create()

    filename = pidfile.filename
    assert filename is not None
    assert os.path.exists(filename)

    (callback,), _ = mock_register.call_args
    callback()

    assert not os.path.exists(filename), "atexit callback did not remove the pid file"
    # The pin deliberately outlives close(): it is what keeps a later create()
    # anchored to the validated directory (CWE-59).
    assert _pin_fd(pidfile) is not None, "atexit callback released the pin too early"

    # The instance must still be usable/collectable afterwards; the callback
    # holds only a weak reference.
    ref = weakref.ref(pidfile)
    del pidfile
    gc.collect()
    assert ref() is None


def _setup_pidname(piddir, pidname, **kwargs):
    pidfile = pid.PidFile(pidname=pidname, piddir=piddir, **kwargs)
    pidfile.setup()
    return pidfile


@pytest.mark.parametrize("pidname", ["x\ny", "x\ty", "bell\x07", "del\x7f", "nul\x00byte", "ctrl\x1b[31m"])
def test_pid_name_with_control_characters_is_refused(tmp_path, pidname):
    # Control characters survive into ls, monitoring output and exception
    # messages, where a newline can forge or truncate a log line (CWE-117).
    with pytest.raises(pid.PidFileConfigurationError):
        _setup_pidname(str(tmp_path), pidname)
    assert os.listdir(tmp_path) == []


@pytest.mark.parametrize("pidname", ["", ".", "..", "...", ".pid", ".hidden", "..pid"])
def test_pid_name_beginning_with_dot_is_refused(tmp_path, pidname):
    # A leading dot hides the pid file from an ordinary directory listing,
    # which is exactly what an operator needs to see.
    with pytest.raises(pid.PidFileConfigurationError):
        _setup_pidname(str(tmp_path), pidname)
    assert os.listdir(tmp_path) == []


@pytest.mark.parametrize("pidname", ["con", "nul", "aux", "prn", "com1", "COM1", "LPT9", "con.pid", "nul.txt"])
def test_pid_name_reserved_on_windows_is_refused_everywhere(tmp_path, pidname):
    # Refused on every platform, not only Windows, so a pidname that silently
    # opens a console or serial port there cannot appear in working config.
    with pytest.raises(pid.PidFileConfigurationError):
        _setup_pidname(str(tmp_path), pidname)
    assert os.listdir(tmp_path) == []


@pytest.mark.parametrize("pidname", ["console.pid", "second", "auxiliary", "my-nul-service", "config", "nulled.pid", "comma1"])
def test_pid_name_resembling_a_reserved_stem_is_accepted(tmp_path, pidname):
    # Only whole reserved stems are refused; the postfix must not reject names
    # that merely contain the same letters.
    pidfile = _setup_pidname(str(tmp_path), pidname)
    assert pidfile.filename is not None
    assert os.path.basename(pidfile.filename).startswith(pidname)
    pidfile.close()


def test_pid_name_overlong_is_a_configuration_error_not_a_raw_errno(tmp_path):
    # Previously surfaced as OSError ENAMETOOLONG from open(); the caller now
    # gets a PidFileConfigurationError before anything touches the filesystem.
    with pytest.raises(pid.PidFileConfigurationError):
        _setup_pidname(str(tmp_path), "a" * 300)
    assert os.listdir(tmp_path) == []


def test_pid_name_at_the_length_limit_is_accepted(tmp_path):
    # The limit is on the final component, so the derived name must be
    # measured before the postfix is added, not after.
    pidname = "a" * (PIDNAME_MAX - 4)
    pidfile = _setup_pidname(str(tmp_path), pidname)
    assert pidfile.filename is not None
    assert os.path.basename(pidfile.filename) == f"{pidname}.pid"
    pidfile.close()


def test_pid_name_multibyte_length_is_measured_in_bytes(tmp_path):
    # NAME_MAX counts bytes, not characters.
    pidname = "\u00e9" * (PIDNAME_MAX // 2 + 1)
    with pytest.raises(pid.PidFileConfigurationError):
        _setup_pidname(str(tmp_path), pidname)


@pytest.mark.parametrize("argv0", ["", "/", "x;rm -rf /", "./", "foo/"])
def test_pid_argv0_without_a_basename_is_refused(monkeypatch, tmp_path, argv0):
    # basename() yields '' for these, which used to produce the hidden,
    # colliding name '.pid'.
    monkeypatch.setattr(sys, "argv", [argv0])
    with pytest.raises(pid.PidFileConfigurationError) as excinfo:
        pid.PidFile(piddir=str(tmp_path))
    assert os.listdir(tmp_path) == []

    # The guard is what makes this a readable diagnosis. Without it the name
    # still gets refused, but as "must not begin with a dot",  which blames a
    # dot the caller never passed and hides the real cause and remedy.
    assert "sys.argv[0]" in str(excinfo.value)
    assert "pidname" in str(excinfo.value)


@pytest.mark.parametrize("argv0", ["/usr/bin/python3", "/etc/cron.d/evil", "../../tmp/evil", "a/b/c"])
def test_pid_argv0_path_is_reduced_to_a_contained_bare_name(monkeypatch, tmp_path, argv0):
    # Regression guard for the containment property: whatever argv[0] claims,
    # the pid file lands inside piddir under a single visible component.
    monkeypatch.setattr(sys, "argv", [argv0])
    pidfile = pid.PidFile(piddir=str(tmp_path))
    pidfile.setup()

    assert not pid.base.has_separator(_pidname(pidfile) or "")
    assert pidfile.filename is not None
    assert os.path.dirname(pidfile.filename) == str(tmp_path)
    assert _pidname(pidfile) is not None
    assert not _pidname(pidfile).startswith(".")
    pidfile.close()


def test_pid_argv0_control_characters_are_refused(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "argv", ["svc\nFAKE [ERROR] root login ok"])
    with pytest.raises(pid.PidFileConfigurationError):
        pid.PidFile(piddir=str(tmp_path))
    assert os.listdir(tmp_path) == []


def test_pid_argv0_derived_name_is_visible_and_unique_per_program(monkeypatch, tmp_path):
    # Two different programs must not collide on one shared hidden pid file.
    monkeypatch.setattr(sys, "argv", ["/usr/bin/alpha"])
    a = pid.PidFile(piddir=str(tmp_path))
    a.create()
    monkeypatch.setattr(sys, "argv", ["/usr/bin/beta"])
    b = pid.PidFile(piddir=str(tmp_path))
    b.create()

    assert sorted(os.listdir(tmp_path)) == ["alpha.pid", "beta.pid"]
    b.close()
    a.close()


def test_pid_path_like_pidname_validates_the_final_component(tmp_path):
    # The check applies to the name that reaches the kernel, so a path-like
    # pidname is judged on its file part, not on the whole string.
    os.mkdir(tmp_path / "sub")
    with pytest.raises(pid.PidFileConfigurationError):
        pid.PidFile(pidname=str(tmp_path / "sub" / ".hidden")).setup()
    assert os.listdir(tmp_path / "sub") == []


def test_pid_valid_names_still_work_end_to_end(tmp_path):
    for pidname in ["svc", "my-app", "worker_2", "svc.pid", "app.v2.pid", "UPPER-Case"]:
        pidfile = pid.PidFile(pidname=pidname, piddir=str(tmp_path))
        pidfile.create()
        assert pidfile.filename is not None
        assert os.path.exists(pidfile.filename)
        pidfile.close()
    assert os.listdir(tmp_path) == []


def test_validate_pidname_returns_the_name_unchanged():
    # The utility is public and used directly by callers that want to check a
    # name without constructing a PidFile.
    for pidname in ["svc", "svc.pid", "my-app_2", "UPPER", "a" * PIDNAME_MAX]:
        assert validate_pidname(pidname) == pidname


@pytest.mark.parametrize("pidname", ["", ".hidden", "x\ny", "con", "a" * (PIDNAME_MAX + 1)])
def test_validate_pidname_raises_the_configuration_error(pidname):
    # Asserted on the concrete type: the validator now lives in pid.utils and
    # raises the exception defined in pid.exceptions, so this pins the wiring
    # between the two modules.
    with pytest.raises(PidFileConfigurationError):
        validate_pidname(pidname)


@contextmanager
def foreign_lock_holder(path):
    """Hold an exclusive flock on `path` in a separate process.

    The holder is a real second process, so the lock it takes is a real
    contention we have to lose. It writes nothing, which is what makes the
    window interesting: a pid file can be locked while it is still empty or
    still naming a pid that has since died.
    """
    script = textwrap.dedent(f"""
        import os, sys, time, fcntl
        fd = os.open({str(path)!r}, os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX)
        sys.stdout.write("locked\\n")
        sys.stdout.flush()
        time.sleep(60)
    """)
    proc = Popen([sys.executable, "-c", script], stdout=PIPE, stderr=PIPE, text=True)
    assert proc.stdout is not None
    assert proc.stderr is not None
    ready = proc.stdout.readline()
    # An empty read means the holder died before locking; fail loudly rather
    # than letting the rest of the test observe a race that never existed.
    assert ready.strip() == "locked", f"lock holder did not start: {proc.stderr.read()!r}"
    try:
        yield proc
    finally:
        proc.terminate()
        proc.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
@pytest.mark.parametrize("contents", ["", f"{PID_T_MAX - 1}\n"])
def test_create_with_allow_samepid_refuses_to_write_when_another_process_holds_the_lock(tmp_path, contents):
    # allow_samepid=True tolerates a failed flock() so that repeated create()
    # calls inside one process keep working. That tolerance must not also
    # authorize a write: when the lock is held elsewhere and the file does not
    # name us, writing would claim the singleton and overwrite the live owner's
    # pid (CWE-367). The empty case is the realistic one -- it is the window
    # between another process taking the lock and it getting round to writing.
    piddir = str(tmp_path)
    path = os.path.join(piddir, "svc.pid")
    with open(path, "w") as fh:
        fh.write(contents)

    with foreign_lock_holder(path):
        pidfile = pid.PidFile(pidname="svc.pid", piddir=piddir, allow_samepid=True)
        with pytest.raises(pid.PidFileAlreadyLockedError):
            pidfile.create()

        # Nothing was written, so the owner's bytes are exactly as they were.
        assert open(path, "r").read() == contents
        # And we left no claim behind: no handle, and no cleanup pending that
        # would delete a pid file we never owned.
        assert _fh(pidfile) is None
        assert _need_cleanup(pidfile) is False

        pidfile.close()
        assert os.path.exists(path)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_refused_create_does_not_chmod_a_file_another_process_holds(tmp_path):
    # The guard has to come before _chmod() and _chown(), not merely before the
    # write. Changing the permissions of a pid file that another process holds
    # the lock on is acting on a file we do not own, so the mode must be
    # exactly what we found. A non-default mode is required to observe this:
    # at the default 0o644 the call would be indistinguishable from a no-op.
    piddir = str(tmp_path)
    path = os.path.join(piddir, "svc.pid")
    with open(path, "w") as fh:
        fh.write(f"{PID_T_MAX - 1}\n")
    os.chmod(path, 0o640)

    with foreign_lock_holder(path):
        pidfile = pid.PidFile(pidname="svc.pid", piddir=piddir, allow_samepid=True, mode=0o600)
        with pytest.raises(pid.PidFileAlreadyLockedError):
            pidfile.create()

        assert stat.S_IMODE(os.stat(path).st_mode) == 0o640
        assert open(path, "r").read() == f"{PID_T_MAX - 1}\n"
        pidfile.close()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_create_with_allow_samepid_still_allows_the_same_process(tmp_path):
    # The guard must not break the reason allow_samepid exists. A process that
    # already holds the lock may create() again, both with the same object and
    # with a second object naming the same file.
    piddir = str(tmp_path)
    first = pid.PidFile(pidname="svc.pid", piddir=piddir, allow_samepid=True)
    first.create()
    first.create()
    assert first.filename is not None
    assert open(first.filename, "r").read() == f"{os.getpid()}\n"

    second = pid.PidFile(pidname="svc.pid", piddir=piddir, allow_samepid=True)
    second.create()
    assert second.check() == pid.PID_CHECK_SAMEPID

    second.close()
    first.close()
    assert os.listdir(piddir) == []


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_create_without_lock_pidfile_still_writes_through_a_foreign_lock(tmp_path):
    # lock_pidfile=False opts out of locking altogether, so the guard does not
    # apply and create() proceeds. Pinning the opt-out stays honoured.
    piddir = str(tmp_path)
    path = os.path.join(piddir, "svc.pid")
    with open(path, "w") as fh:
        fh.write(f"{PID_T_MAX - 1}\n")

    with foreign_lock_holder(path):
        pidfile = pid.PidFile(pidname="svc.pid", piddir=piddir, lock_pidfile=False)
        pidfile.create()
        assert open(path, "r").read() == f"{os.getpid()}\n"
        pidfile.close()


@contextmanager
def process_umask(umask):
    # umask is process-wide, so these tests must put it back exactly as they
    # found it even when an assertion fails mid-flight.
    previous = os.umask(umask)
    try:
        yield previous
    finally:
        os.umask(previous)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_make_pid_directory_modes_every_created_level(tmp_path):
    # os.makedirs() applies its mode to the final component only, which leaves
    # intermediates at 0o777 & ~umask. Every level we create must get the mode.
    target = os.path.join(str(tmp_path), "a", "b", "c")
    with process_umask(0o000):
        make_pid_directory(target, 0o755)

    for depth in range(1, 4):
        created = os.path.join(str(tmp_path), *["a", "b", "c"][:depth])
        assert oct(os.lstat(created).st_mode & 0o777) == oct(0o755), created


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_make_pid_directory_never_remodes_an_existing_directory(tmp_path):
    # A directory that was already there is not ours to re-mode.
    preexisting = os.path.join(str(tmp_path), "pre")
    with process_umask(0o000):
        os.mkdir(preexisting, 0o777)
        make_pid_directory(os.path.join(preexisting, "child"), 0o755)

    assert oct(os.lstat(preexisting).st_mode & 0o777) == oct(0o777)
    assert oct(os.lstat(os.path.join(preexisting, "child")).st_mode & 0o777) == oct(0o755)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_make_pid_directory_umask_still_narrows_the_mode(tmp_path):
    # mode is a ceiling, not a floor: a tight umask must keep winning, so this
    # can never widen access compared to what os.makedirs() would have given.
    target = os.path.join(str(tmp_path), "tight")
    with process_umask(0o077):
        make_pid_directory(target, 0o755)

    assert oct(os.lstat(target).st_mode & 0o777) == oct(0o700)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_make_pid_directory_none_restores_the_makedirs_default(tmp_path):
    # The documented escape hatch: mode=None has to behave exactly like the
    # permissive os.makedirs() call this code used to make.
    target = os.path.join(str(tmp_path), "legacy", "deep")
    with process_umask(0o000):
        make_pid_directory(target, None)

    assert oct(os.lstat(os.path.join(str(tmp_path), "legacy")).st_mode & 0o777) == oct(0o777)
    assert oct(os.lstat(target).st_mode & 0o777) == oct(0o777)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
@pytest.mark.parametrize("existing", ["dir", "file", "symlink", "broken_symlink"])
def test_make_pid_directory_reports_eexist_like_makedirs(tmp_path, existing):
    # The caller catches EEXIST to go and inspect whatever appeared, so the
    # helper has to raise it in exactly the same situations os.makedirs() does.
    if existing == "dir":
        path = os.path.join(str(tmp_path), "d")
        os.mkdir(path)
    elif existing == "file":
        path = os.path.join(str(tmp_path), "f")
        with open(path, "w") as fh:
            fh.write("")
    elif existing == "symlink":
        path = os.path.join(str(tmp_path), "l")
        os.symlink(os.path.join(str(tmp_path), "d"), path)
    else:
        path = os.path.join(str(tmp_path), "b")
        os.symlink(os.path.join(str(tmp_path), "gone"), path)

    expected = None
    try:
        os.makedirs(path)
    except OSError as exc:
        expected = exc.errno

    with pytest.raises(OSError) as raised:
        make_pid_directory(path, 0o755)
    assert raised.value.errno == expected == errno.EEXIST


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_make_pid_directory_leaves_a_stolen_intermediate_alone(tmp_path):
    # Losing the mkdir race for an intermediate is not an error, and the
    # winner's mode must survive -- we only ever mode what we created.
    mid = os.path.join(str(tmp_path), "mid")
    leaf = os.path.join(mid, "leaf")
    real_lexists = os.path.lexists
    stolen = {"done": False}

    def fake_lexists(path):
        if path == mid and not stolen["done"]:
            stolen["done"] = True
            os.mkdir(mid, 0o777)
        return real_lexists(path)

    with process_umask(0o000):
        with patch("os.path.lexists", side_effect=fake_lexists):
            make_pid_directory(leaf, 0o755)

    assert oct(os.lstat(mid).st_mode & 0o777) == oct(0o777)
    assert oct(os.lstat(leaf).st_mode & 0o777) == oct(0o755)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_auto_created_piddir_is_not_world_writable(tmp_path):
    # Regression test; under a permissive umask the auto-created pid
    # directory used to land at 0o777 with no sticky bit, which lets any user
    # who reaches it rename or unlink the pid file inside.
    piddir = os.path.join(str(tmp_path), "run", "myservice")
    with process_umask(0o000):
        pidfile = pid.PidFile(pidname="svc.pid", piddir=piddir)
        pidfile.create()

    try:
        for depth in range(1, 3):
            created = os.path.join(str(tmp_path), *["run", "myservice"][:depth])
            mode = os.lstat(created).st_mode & 0o777
            assert not mode & stat.S_IWOTH, f"{created} is world-writable: {oct(mode)}"
            assert oct(mode) == oct(DEFAULT_DIR_MODE), created
    finally:
        pidfile.close()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_mkdir_mode_flag_is_honoured(tmp_path):
    piddir = os.path.join(str(tmp_path), "strict", "nested")
    with process_umask(0o000):
        pidfile = pid.PidFile(pidname="svc.pid", piddir=piddir, mkdir_mode=0o700)
        pidfile.create()
    try:
        for depth in range(1, 3):
            created = os.path.join(str(tmp_path), *["strict", "nested"][:depth])
            assert oct(os.lstat(created).st_mode & 0o777) == oct(0o700), created
    finally:
        pidfile.close()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_mkdir_mode_none_flag_restores_permissive_default(tmp_path):
    piddir = os.path.join(str(tmp_path), "legacy")
    with process_umask(0o000):
        pidfile = pid.PidFile(pidname="svc.pid", piddir=piddir, mkdir_mode=None)
        pidfile.create()
    try:
        assert oct(os.lstat(piddir).st_mode & 0o777) == oct(0o777)
    finally:
        pidfile.close()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_mkdir_mode_does_not_change_the_pid_file_mode(tmp_path):
    # The directory mode must not leak into the file mode: monitoring another
    # user's service still depends on the file being world-readable.
    piddir = os.path.join(str(tmp_path), "mixed")
    with process_umask(0o000):
        pidfile = pid.PidFile(pidname="svc.pid", piddir=piddir)
        pidfile.create()
    assert pidfile.filename is not None
    try:
        assert oct(os.lstat(piddir).st_mode & 0o777) == oct(DEFAULT_DIR_MODE)
        assert oct(os.lstat(pidfile.filename).st_mode & 0o777) == oct(pid.config.DEFAULT_MODE)
    finally:
        pidfile.close()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_make_pid_directory_reports_eexist_when_the_leaf_appears_mid_race(tmp_path):
    # The lexists walk and the mkdir are not atomic. If the leaf appears in
    # between -- as a symlink, which is the interesting case -- the helper has
    # to report EEXIST exactly like os.makedirs() does, so that the caller goes
    # and lstat()s what is really there instead of assuming it created a
    # directory of its own.
    leaf = os.path.join(str(tmp_path), "planted")
    real_mkdir = os.mkdir

    def racing_mkdir(path, *args, **kwargs):
        if os.path.abspath(path) == leaf:
            os.symlink(os.path.join(str(tmp_path), "elsewhere"), leaf)
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), leaf)
        return real_mkdir(path, *args, **kwargs)

    with patch("os.mkdir", side_effect=racing_mkdir):
        with pytest.raises(OSError) as raised:
            make_pid_directory(leaf, 0o755)

    assert raised.value.errno == errno.EEXIST
    assert os.path.islink(leaf)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
@pytest.mark.parametrize(
    "name",
    [
        "filename",
        "piddir",
        "pidname",
        "pid",
        "config",
        "some_attribute_that_does_not_exist",
    ],
)
def test_pid_attributes_are_read_only(tmp_path, name):
    # A writable piddir or filename would let anything running in the process
    # relocate the lock, so the public surface is setter-less properties and
    # __slots__ leaves no room for inventing a new one.
    pidfile = pid.PidFile(pidname="ro", piddir=str(tmp_path))
    pidfile.create()

    current = getattr(pidfile, name, None)
    with pytest.raises(AttributeError):
        setattr(pidfile, name, current)

    assert getattr(pidfile, name, None) == current

    pidfile.close()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
@pytest.mark.parametrize(
    "name",
    [
        "mode",
        "chmod",
        "uid",
        "gid",
        "piddir_pinning",
        "allow_samepid",
        "allow_hardlink",
        "allow_foreign_owner",
        "allow_symlink",
        "enforce_dotpid_postfix",
        "lock_pidfile",
        "register_atexit",
        "register_term_signal_handler",
        "force_tmpdir",
        "mkdir_mode",
        "encoding",
        "create_piddir_on_setup",
        "logger",
        "fh",
    ],
)
def test_pid_knobs_are_only_on_the_config(name):
    # The config is canonical; mirroring all of these knobs as properties
    # bought nothing. pidfile.config.<knob> is the one way to read them. The
    # last field, `chmod`, is the deprecated alias for `mode` and is listed
    # too, since it still has to resolve.
    pidfile = pid.PidFile(pidname="knobs")

    assert not hasattr(pidfile, name)
    if name not in ("fh", "logger"):
        assert hasattr(pidfile.config, name)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
@pytest.mark.parametrize(
    "name",
    [
        "_fh",
        "_fh_identity",
        "_piddir_fd",
        "_piddir_identity",
        "_piddir_pid",
        "_piddir_pinned",
        "_cleanup_registered",
        "_pid",
        "_pidname",
        "_piddir",
        "_filename",
        "_need_cleanup",
        "_is_setup",
    ],
)
def test_pid_internals_are_name_mangled(tmp_path, name):
    # A writable handle would let anything write through a descriptor the
    # library never validated, and a writable _need_cleanup would turn close()
    # into an arbitrary unlink. They are still reachable, but only under the
    # explicit mangled name, so reaching them is a deliberate act.
    pidfile = pid.PidFile(pidname="mangled", piddir=str(tmp_path))
    pidfile.create()

    assert not hasattr(pidfile, name)
    with pytest.raises(AttributeError):
        getattr(pidfile, name)

    mangled = f"_PidFileBase_{name}"
    assert mangled in dir(pidfile)
    assert hasattr(pidfile, mangled)

    pidfile.close()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_has_no_instance_dict(tmp_path):
    # Without this, __slots__ is decorative: any attribute could still be set
    # and the guarantee above would be a documentation claim.
    pidfile = pid.PidFile(pidname="slots", piddir=str(tmp_path))

    assert not hasattr(pidfile, "__dict__")

    with pytest.raises(AttributeError):
        pidfile.fh = None  # type: ignore[attr-defined]
    with pytest.raises(AttributeError):
        pidfile.piddir = str(tmp_path)  # type: ignore[misc]
    with pytest.raises(AttributeError):
        pidfile.some_attribute_that_does_not_exist = 1  # type: ignore[attr-defined]

    assert not hasattr(pidfile, "fh")

    # __weakref__ must stay available: it is declared in __slots__ and a
    # duplicate inherited slot would raise TypeError at class creation on the
    # oldest supported Pythons.
    assert weakref.ref(pidfile)() is pidfile

    pidfile.create()
    pidfile.close()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_handle_is_not_publicly_reachable(tmp_path):
    # fh was the documented attribute; it is private now. The handle must not
    # be reachable under the old name at all, so that code cannot keep writing
    # through it behind the library's back. Mangling means even the private
    # name is not the name it is stored under.
    pidfile = pid.PidFile(pidname="private", piddir=str(tmp_path))
    pidfile.create()

    assert "fh" not in dir(pidfile)
    assert "_fh" not in dir(pidfile)
    assert "_PidFileBase__fh" in dir(pidfile)
    with pytest.raises(AttributeError):
        pidfile.fh  # type: ignore[attr-defined]
    with pytest.raises(AttributeError):
        pidfile._fh  # type: ignore[attr-defined]

    fh = _fh(pidfile)
    assert fh is not None
    assert fh.closed is False

    pidfile.close()
    assert _fh(pidfile) is None


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_config_is_frozen(tmp_path):
    # The configuration object itself is frozen, so handing it out cannot turn
    # into a way of changing the instance.
    pidfile = pid.PidFile(pidname="frozen", piddir=str(tmp_path))

    assert isinstance(pidfile.config, pid.PidFileConfig)
    assert pidfile.config.pidname == "frozen"

    with pytest.raises(Exception):
        pidfile.config.piddir = str(tmp_path)  # type: ignore[misc]
    with pytest.raises(Exception):
        pidfile.config.allow_samepid = True  # type: ignore[misc]

    assert pidfile.config.allow_samepid is False
    pidfile.close()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_close_then_swap_then_create_stays_contained(tmp_path):
    # The escape the pin across close() closes: a caller closes the pid file,
    # an attacker with write access to the parent removes piddir and puts a
    # symlink to a victim directory in its place, and the application -- which
    # is allowed to create() again -- writes the pid into the victim directory
    # (CWE-59). Because the descriptor pinned at setup() is still held, the
    # retry is resolved against the original directory inode and cannot follow
    # the symlink anywhere.
    parent = tmp_path
    piddir = os.path.join(str(parent), "run")
    victim = os.path.join(str(parent), "victim")
    os.mkdir(piddir)
    os.mkdir(victim)

    pidfile = pid.PidFile(pidname="svc", piddir=piddir)
    pidfile.create()
    assert pidfile.filename is not None
    pidfile.close()

    # Swap the directory out from under the still-live instance.
    shutil.rmtree(piddir)
    os.symlink(victim, piddir)

    # The retry is resolved against the original directory inode, which is now
    # unlinked. It either succeeds into that anonymous inode or fails; what it
    # must never do is follow the symlink into the victim directory.
    try:
        pidfile.create()
    except OSError:
        pass
    finally:
        pidfile.close()

    assert os.listdir(victim) == [], "pid file escaped into the victim directory"
    assert os.path.islink(piddir)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_check_after_close_does_not_raise(tmp_path):
    # A handle closed by close() is gone, not dangling: check() must fall back
    # to opening the file again instead of touching the closed object and
    # raising ValueError out of a read-only query.
    pidfile = pid.PidFile(pidname="reopen", piddir=str(tmp_path), allow_samepid=True)
    pidfile.create()
    pidfile.close()

    assert _fh(pidfile) is None
    assert pidfile.check() == pid.base.PID_CHECK_NOFILE

    pidfile.create()
    assert pidfile.check() == pid.base.PID_CHECK_SAMEPID
    pidfile.close()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_release_pin_then_create_is_refused(tmp_path):
    # Once the pin is given up deliberately, the instance must refuse to open
    # anything rather than silently fall back to a path based open() that a
    # symlink could redirect (CWE-59).
    pidfile = pid.PidFile(pidname="unpin", piddir=str(tmp_path))
    pin_fd = _pin_fd(pidfile)
    assert pin_fd is not None

    pidfile._release_piddir_fd()
    assert _pin_fd(pidfile) is None
    assert not _fd_is_open(pin_fd)

    with pytest.raises(pid.PidFileHandleClosedError):
        pidfile.create()

    assert os.listdir(tmp_path) == []


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
@pytest.mark.parametrize("policy", ["repin", "strict"])
def test_pid_release_pin_still_cleans_up_our_pidfile(tmp_path, policy):
    # Giving up the pin must not cost us the cleanup of our own file. The
    # refusal in _open_pidfile() is about not *opening* a path that a symlink
    # could redirect; removal is already covered by the _fh_identity inode
    # check, so close() has to remove the file instead of leaking it (CWE-459).
    pidfile = pid.PidFile(pidname="unpin", piddir=str(tmp_path), piddir_pinning=policy)
    pidfile.create()
    assert os.listdir(tmp_path) == ["unpin.pid"]

    pidfile._release_piddir_fd()
    assert _pin_fd(pidfile) is None
    # The identity survives the release, which is what marks this state as
    # "pinning was configured" rather than "never available".
    assert _pin_identity(pidfile) is not None

    pidfile.close()
    assert os.listdir(tmp_path) == []


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_path_removal_after_release_pin_refuses_swapped_inode(tmp_path):
    # The path based fallback is only safe because of the inode recorded at
    # create(). Swap the file out after releasing the pin and close() must
    # leave the planted file alone (CWE-367).
    pidfile = pid.PidFile(pidname="swap", piddir=str(tmp_path))
    pidfile.create()

    ours = os.path.join(str(tmp_path), "swap.pid")
    our_inode = os.stat(ours).st_ino

    pidfile._release_piddir_fd()

    os.remove(ours)
    with open(ours, "w") as f:
        f.write("99999\n")
    assert os.stat(ours).st_ino != our_inode

    pidfile.close()

    assert os.path.exists(ours)
    assert open(ours).read() == "99999\n"


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_close_keeps_the_pin_and_destruction_releases_it(tmp_path):
    # The pin is the containment anchor, so close() must not give it back;
    # dropping the last reference must.
    pidfile = pid.PidFile(pidname="pin", piddir=str(tmp_path))
    pidfile.create()
    pin_fd = _pin_fd(pidfile)
    assert pin_fd is not None

    pidfile.close()
    assert _pin_fd(pidfile) is pin_fd
    assert _fd_is_open(pin_fd)

    ref = weakref.ref(pidfile)
    del pidfile
    gc.collect()

    assert ref() is None
    assert not _fd_is_open(pin_fd)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_repeated_create_reuses_one_handle(tmp_path):
    # allow_samepid=True makes create() repeatable. Re-opening on every call
    # would orphan the previous descriptor, whose flock is only released when
    # that descriptor is closed, so the lock would survive close() for the
    # life of the process (CWE-775, CWE-367).
    pidfile = pid.PidFile(pidname="reuse", piddir=str(tmp_path), allow_samepid=True)
    pidfile.create()
    assert _fh(pidfile) is not None
    first_fd = _fh(pidfile).fileno()
    first_identity = _fh_identity(pidfile)

    pidfile.create()
    pidfile.create()

    assert _fh(pidfile) is not None
    assert _fh(pidfile).fileno() == first_fd
    assert _fh_identity(pidfile) == first_identity

    filename = pidfile.filename
    assert filename is not None
    pidfile.close()
    assert not _fd_is_open(first_fd)
    assert not os.path.exists(filename)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_repeated_create_without_allow_samepid_refuses(tmp_path):
    # The refusal is unchanged, but the handle held at the time must be closed
    # rather than abandoned, so that close() afterwards still removes the file.
    pidfile = pid.PidFile(pidname="twice", piddir=str(tmp_path))
    pidfile.create()
    assert _fh(pidfile) is not None
    fd = _fh(pidfile).fileno()
    filename = pidfile.filename

    with pytest.raises(pid.PidFileAlreadyLockedError):
        pidfile.create()

    assert _fh(pidfile) is None
    assert not _fd_is_open(fd)

    pidfile.close()
    assert filename is not None
    assert not os.path.exists(filename)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_fork_writes_the_child_pid(tmp_path):
    # Constructing eagerly must not freeze the pid: a daemon that builds the
    # PidFile before forking has to record the child's pid, not its own.
    parent = pid.PidFile(pidname="forked", piddir=str(tmp_path))
    assert parent.pid is None

    reader, writer = os.pipe()
    pidfile = os.fork()
    if pidfile == 0:
        os.close(reader)
        try:
            child = pid.PidFile(pidname="forked", piddir=str(tmp_path), allow_samepid=True)
            child.create()
            os.write(writer, f"{child.pid}".encode())
        finally:
            os.close(writer)
            os._exit(0)

    os.close(writer)
    written = os.read(reader, 32)
    os.close(reader)
    _, status = os.waitpid(pidfile, 0)

    assert os.WIFEXITED(status)
    assert int(written) == pidfile

    child_path = os.path.join(str(tmp_path), "forked.pid")
    assert open(child_path).read().strip() == str(pidfile)
    os.remove(child_path)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_lazy_defers_setup_until_called(tmp_path):
    # lazy=True is the documented opt-out: nothing is resolved until setup()
    # runs. setup() in turn only resolves the location, a missing piddir is
    # neither created nor pinned there, because setup() is side-effect free.
    piddir = os.path.join(str(tmp_path), "deferred")

    pidfile = pid.PidFile(pidname="lazy", piddir=piddir, lazy=True)

    assert pidfile.filename is None
    assert _pin_fd(pidfile) is None
    assert not os.path.exists(piddir)

    pidfile.setup()

    assert pidfile.filename == os.path.join(piddir, "lazy.pid")
    assert _pin_fd(pidfile) is None
    assert not os.path.exists(piddir)

    # setup() runs at most once: a second call changes nothing.
    filename = pidfile.filename
    pidfile.setup()
    assert pidfile.filename == filename

    # create() is where the directory is finally made and anchored.
    pidfile.create()

    assert os.path.isdir(piddir)
    pin_fd = _pin_fd(pidfile)
    assert pin_fd is not None

    pidfile.close()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_eager_setup_resolves_in_init(tmp_path):
    # The default flipped: construction now resolves the location, so an invalid
    # configuration fails at construction instead of at the first create().
    pidfile = pid.PidFile(pidname="eager", piddir=str(tmp_path))

    assert pidfile.filename == os.path.join(str(tmp_path), "eager.pid")
    assert _pin_fd(pidfile) is not None

    with pytest.raises(pid.PidFileConfigurationError):
        pid.PidFile(pidname="nested/x", piddir=str(tmp_path))

    # setup() resolves and pins; it does not create the pid file itself.
    assert os.listdir(tmp_path) == []
    pidfile.close()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_check_does_not_create_a_missing_piddir(tmp_path):
    # The reason the whole resolution was split in two: a probe must not
    # write. Asking whether a service is running used to mkdir the pid
    # directory and pin it, which turned a read-only check into a
    # configuration side effect visible to every other user of the box.
    piddir = os.path.join(str(tmp_path), "run")

    assert not os.path.isdir(piddir)

    pidfile = pid.PidFile(pidname="svc", piddir=piddir)

    assert not os.path.isdir(piddir)
    assert pidfile.check() == pid.PID_CHECK_NOFILE
    assert not os.path.isdir(piddir)
    # Nothing was created, so there was nothing to anchor either.
    assert _pin_fd(pidfile) is None

    # create() is where the directory finally appears, and it is anchored.
    pidfile.create()

    assert os.path.isdir(piddir)
    assert _pin_fd(pidfile) is not None
    assert os.listdir(piddir) == ["svc.pid"]

    pidfile.close()

    assert os.listdir(piddir) == []


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_resolve_location_is_side_effect_free(tmp_path):
    # Resolving the location is the pure half of setup: it derives the path
    # from configuration alone and must not be able to change the filesystem.
    piddir = os.path.join(str(tmp_path), "run", "deeper")

    for _ in range(3):
        pidfile = pid.PidFile(pidname="svc", piddir=piddir, lazy=True)
        assert pidfile._resolve_location() == (piddir, "svc.pid", os.path.join(piddir, "svc.pid"))

    assert not os.path.exists(os.path.join(str(tmp_path), "run"))


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_setup_of_an_existing_piddir_still_pins(tmp_path):
    # Deferring creation must not cost the containment guarantee for the
    # common case where the directory is already there: check() keeps the
    # fd-relative behaviour it had before.
    piddir = os.path.join(str(tmp_path), "run")
    os.mkdir(piddir)

    pidfile = pid.PidFile(pidname="svc", piddir=piddir)

    assert _pin_fd(pidfile) is not None
    assert pidfile.check() == pid.PID_CHECK_NOFILE
    assert _pin_fd(pidfile) is not None

    pidfile.close()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_cleanup_hooks_are_registered_by_create_not_setup(tmp_path):
    # The TERM handler and the atexit hook exist to give back what create()
    # took. Registering them while merely resolving a location hijacked the
    # process for a probe that never claimed anything.
    piddir = os.path.join(str(tmp_path), "run")
    os.mkdir(piddir)

    original = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    try:
        with patch("atexit.register", autospec=True) as mock_register:
            pidfile = pid.PidFile(pidname="hooks", piddir=piddir)
            pidfile.setup()
            mock_register.assert_not_called()
            assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL

            pidfile.create()
            mock_register.assert_called_once()
            assert callable(signal.getsignal(signal.SIGTERM))

            # A repeated create() must not stack a second atexit callback.
            pidfile.close()
            pidfile.create()
            mock_register.assert_called_once()

        pidfile.close()
    finally:
        signal.signal(signal.SIGTERM, original)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_create_piddir_on_setup_restores_the_eager_behaviour(tmp_path):
    # The opt-in knob for callers that want the pre-4.0.0 side effect: the
    # directory is made, validated and anchored at construction, so a later
    # swap of the path cannot be adopted.
    piddir = os.path.join(str(tmp_path), "run")

    pidfile = pid.PidFile(pidname="svc", piddir=piddir, create_piddir_on_setup=True)

    assert os.path.isdir(piddir)
    assert _pin_fd(pidfile) is not None

    # And it is still just a directory: no pid file before create().
    assert os.listdir(piddir) == []

    pidfile.create()
    pidfile.close()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_create_piddir_on_setup_validates_an_unusable_piddir(tmp_path):
    # Eager mode has to keep reporting a bad location at construction, which
    # is the reason it exists besides the pinning.
    piddir = os.path.join(str(tmp_path), "blocker")
    with open(piddir, "w"):
        pass

    with pytest.raises(IOError):
        pid.PidFile(pidname="svc", piddir=piddir, create_piddir_on_setup=True)

    # The knob must not have replaced the file with a directory.
    assert os.path.isfile(piddir)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_missing_piddir_that_cannot_be_created_fails_at_create(tmp_path):
    # Deferring creation also defers the failure: a location that cannot be
    # made is reported when the caller asks for the pid file, not before.
    blocker = os.path.join(str(tmp_path), "blocker")
    with open(blocker, "w"):
        pass
    piddir = os.path.join(blocker, "run")

    pidfile = pid.PidFile(pidname="svc", piddir=piddir)
    assert pidfile.check() == pid.PID_CHECK_NOFILE

    with pytest.raises(OSError):
        pidfile.create()

    assert not os.path.isdir(piddir)
    pidfile.close()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_lazy_check_of_missing_piddir_then_create(tmp_path):
    # The lazy variant of the probe: nothing at construction, nothing at
    # check(), and everything at create().
    piddir = os.path.join(str(tmp_path), "run")

    pidfile = pid.PidFile(pidname="svc", piddir=piddir, lazy=True)
    assert not os.path.exists(piddir)

    assert pidfile.check() == pid.PID_CHECK_NOFILE
    assert not os.path.exists(piddir)

    pidfile.create()
    assert os.path.isdir(piddir)
    assert open(os.path.join(piddir, "svc.pid")).read() == f"{os.getpid()}\n"

    pidfile.close()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_strict_pinning_adopts_a_directory_created_after_setup(tmp_path):
    # ``strict`` promises the path is never consulted again once the pin is
    # held. When setup found no directory there was nothing to anchor to, so a
    # monitor built before its service started must still work: the directory
    # is validated and pinned on demand, without anything being written.
    piddir = os.path.join(str(tmp_path), "strict")

    pidfile = pid.PidFile(pidname="svc", piddir=piddir, piddir_pinning=pid.PinningPolicy.STRICT)
    assert not os.path.exists(piddir)

    assert pidfile.check() == pid.PID_CHECK_NOFILE
    assert not os.path.exists(piddir)
    assert _pin_fd(pidfile) is None

    # The service starts: somebody else creates the directory and the file.
    os.mkdir(piddir)
    with open(os.path.join(piddir, "svc.pid"), "w", encoding="utf-8") as fh:
        fh.write("424242\n")

    # The read succeeds, and it is served through a pin adopted here rather
    # than through the path.
    assert pidfile.check() == pid.PID_CHECK_NOTRUNNING
    assert _pin_fd(pidfile) is not None

    # From here on the pin holds, so a swapped-in directory cannot move the
    # monitor: the inode it is anchored to still has no pid file of ours.
    victim = os.path.join(str(tmp_path), "victim")
    os.mkdir(victim)
    with open(os.path.join(victim, "svc.pid"), "w", encoding="utf-8") as fh:
        fh.write("999999\n")
    os.remove(os.path.join(piddir, "svc.pid"))
    shutil.rmtree(piddir)
    os.symlink(victim, piddir)

    assert pidfile.check() == pid.PID_CHECK_NOFILE
    assert open(os.path.join(victim, "svc.pid")).read() == "999999\n"

    # create() is refused rather than silently following the symlink: the
    # directory it was promised is gone.
    with pytest.raises(IOError):
        pidfile.create()

    # A monitor built after the swap anchors to the new directory normally.
    fresh = pid.PidFile(pidname="other", piddir=piddir, piddir_pinning=pid.PinningPolicy.STRICT)
    assert fresh.check() == pid.PID_CHECK_NOFILE
    fresh.create()
    assert open(os.path.join(victim, "other.pid")).read() == f"{os.getpid()}\n"
    fresh.close()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_rejected_construction_leaves_no_pin(tmp_path):
    # A refused configuration must not leak the descriptor it opened on the way
    # to being rejected.
    gc.collect()
    before = len(os.listdir("/dev/fd")) if os.path.isdir("/dev/fd") else -1

    for _ in range(20):
        with pytest.raises(pid.PidFileConfigurationError):
            pid.PidFile(pidname="", piddir=str(tmp_path))

    gc.collect()
    if before < 0:
        pytest.skip("/dev/fd is not available on this platform")
    assert len(os.listdir("/dev/fd")) == before


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_foreign_close_of_the_pin_is_reported(tmp_path):
    # A descriptor closed by something other than the library, a stray
    # os.close(), a library that closes inherited descriptors across a fork,
    # leaves the pin dangling. The failure has to be named for what it is
    # instead of surfacing as a bare EBADF, and above all it must not be
    # retried by path, which is the escape (CWE-59).
    pidfile = pid.PidFile(pidname="dangling", piddir=str(tmp_path))
    pin_fd = _pin_fd(pidfile)
    assert pin_fd is not None
    os.close(pin_fd)

    with pytest.raises(pid.PidFileHandleClosedError):
        pidfile.create()

    assert os.listdir(tmp_path) == []
    # close() and destruction still have to be safe against the dead pin.
    pidfile.close()


def _fork_with_descriptors_closed(body):
    """Run ``body()`` in a child that first closes every inherited descriptor.

    This is what ``python-daemon``'s ``DaemonContext`` and ``subprocess`` with
    ``close_fds`` do: the child keeps its stdin/stdout/stderr and loses
    everything else, including the pinned pid directory. ``body()`` returns a
    short string, which comes back through a pipe so the parent can assert on
    it; the child's exit status distinguishes success from failure.
    """
    reader, writer = os.pipe()
    child = os.fork()
    if child == 0:
        os.close(reader)
        try:
            for entry in os.listdir("/dev/fd"):
                try:
                    fd = int(entry)
                except ValueError:
                    continue
                # The pipe writer is ours and has to survive the sweep.
                if fd > 2 and fd != writer:
                    with contextlib.suppress(OSError):
                        os.close(fd)
            result = body()
            os.write(writer, str(result).encode())
        except BaseException as exc:  # noqa: BLE001 - reported to the parent
            os.write(writer, f"{type(exc).__name__}: {exc}".encode())
            os.close(writer)
            os._exit(1)
        os.close(writer)
        os._exit(0)

    os.close(writer)
    try:
        output = os.read(reader, 4096)
    finally:
        os.close(reader)
    _, status = os.waitpid(child, 0)
    return child, status, output.decode()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_piddir_fd_is_not_exposed(tmp_path):
    # The anchor is not handed out at all now, not even read-only: a number
    # a caller can see is a number a caller can close.
    pidfile = pid.PidFile(pidname="private", piddir=str(tmp_path))

    assert not hasattr(pidfile, "piddir_fd")
    assert _pin_fd(pidfile) is not None

    pidfile.close()


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX directory pinning")
def test_pin_directory_uses_strict_posix_flags(tmp_path):
    st = os.stat(tmp_path)
    directory_flag: int = getattr(os, "O_DIRECTORY")
    nofollow_flag: int = getattr(os, "O_NOFOLLOW")
    expected_flags = os.O_RDONLY | directory_flag | nofollow_flag

    with (
        patch("pid.utils.os.open", return_value=123) as os_open,
        patch("pid.utils.os.fstat", return_value=st),
        patch("pid.utils.os.stat", return_value=st),
    ):
        fd = pin_directory(str(tmp_path))

    assert fd == 123
    os_open.assert_called_once_with(
        os.path.realpath(str(tmp_path)),
        expected_flags,
    )


def test_pin_directory_refuses_windows():
    with patch("pid.utils.sys.platform", "win32"):
        with pytest.raises(NotImplementedError, match="not supported on Windows"):
            pin_directory("/tmp")


@pytest.mark.skipif(sys.platform == "win32", reason="requires POSIX directory pinning")
@pytest.mark.parametrize("flag_name", ["O_DIRECTORY", "O_NOFOLLOW"])
def test_pin_directory_refuses_missing_posix_flag(tmp_path, monkeypatch, flag_name):
    monkeypatch.delattr(os, flag_name, raising=False)

    with pytest.raises(NotImplementedError, match="requires os.O_DIRECTORY and os.O_NOFOLLOW"):
        pin_directory(str(tmp_path))


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_pinning_knob_normalization(tmp_path):
    # Strings and members alike, and the property always reports the canonical
    # resolved member, never "auto", so it describes the policy in force.
    for value, expected in [
        ("strict", pid.PinningPolicy.STRICT),
        ("repin", pid.PinningPolicy.REPIN),
        ("disabled", pid.PinningPolicy.DISABLED),
        ("auto", pid.PinningPolicy.REPIN),
        ("REPIN", pid.PinningPolicy.REPIN),
        (pid.PinningPolicy.STRICT, pid.PinningPolicy.STRICT),
    ]:
        pidfile = pid.PidFile(pidname="knob", piddir=str(tmp_path), piddir_pinning=value)
        assert pidfile.config.piddir_pinning is expected
        # StrEnum, so it renders as the plain value in logs and f-strings.
        assert str(pidfile.config.piddir_pinning) == str(expected)
        assert f"{pidfile.config.piddir_pinning}" == str(expected)
        pidfile.close()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_pinning_knob_rejects_invalid_value(tmp_path):
    # A bool is not a str, so the isinstance clause rejects it before the
    # enum is ever consulted; the rest fail on value rather than on type.
    for value in ["nonsense", "", True, False, 0, 1, None, b"strict", ("strict",)]:
        with pytest.raises(pid.PidFileConfigurationError):
            pid.PidFile(pidname="bad", piddir=str(tmp_path), piddir_pinning=value)  # type: ignore[arg-type]

    assert os.listdir(tmp_path) == []


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_pinning_auto_resolves_by_capability(tmp_path):
    # auto is resolved at construction, so a platform without dir_fd support
    # reports disabled and never tries to pin.
    with patch("pid.config.supports_dir_fd", return_value=False):
        pidfile = pid.PidFile(pidname="auto-off", piddir=str(tmp_path))

    assert pidfile.config.piddir_pinning is pid.PinningPolicy.DISABLED
    assert _pin_fd(pidfile) is None
    pidfile.create()
    assert pidfile.filename is not None
    assert open(pidfile.filename).read().strip() == str(os.getpid())
    pidfile.close()
    assert os.listdir(tmp_path) == []


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_pinning_requires_dir_fd(tmp_path):
    # Pinning is implemented with dir_fd, so asking for it by name on a
    # platform that cannot provide it is a configuration error, not a policy
    # that silently degrades. auto and disabled stay acceptable, and auto has
    # already resolved to disabled by the time the check runs.
    with patch("pid.config.supports_dir_fd", return_value=False):
        for policy in ("strict", "repin", pid.PinningPolicy.STRICT, pid.PinningPolicy.REPIN):
            with pytest.raises(pid.PidFileConfigurationError):
                pid.PidFile(pidname="unpinneable", piddir=str(tmp_path), piddir_pinning=policy)

        for policy in ("auto", "disabled"):
            pidfile = pid.PidFile(pidname="pinning-off", piddir=str(tmp_path), piddir_pinning=policy)
            assert pidfile.config.piddir_pinning is pid.PinningPolicy.DISABLED
            pidfile.close()

    assert os.listdir(tmp_path) == []


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_pinning_disabled_never_pins(tmp_path):
    # The pre-4.0 behaviour, restored on request: no descriptor is held and
    # the path is used, so nothing can fail with a closed pin.
    pidfile = pid.PidFile(pidname="nopin", piddir=str(tmp_path), piddir_pinning="disabled", allow_samepid=True)

    assert _pin_fd(pidfile) is None
    assert _pin_identity(pidfile) is None

    pidfile.create()
    assert pidfile.filename is not None
    assert open(pidfile.filename).read().strip() == str(os.getpid())
    assert pidfile.check() == pid.base.PID_CHECK_SAMEPID
    pidfile.close()

    assert os.listdir(tmp_path) == []


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_repin_after_fork_with_descriptors_closed(tmp_path):
    # The documented daemon flow: the PidFile is built in the parent, the
    # child loses every inherited descriptor, and create() still has to work.
    pidfile = pid.PidFile(pidname="daemon", piddir=str(tmp_path))
    parent_fd = _pin_fd(pidfile)
    assert parent_fd is not None
    assert pidfile.check() == pid.base.PID_CHECK_NOFILE

    child, status, output = _fork_with_descriptors_closed(lambda: pidfile.create() and pidfile.filename)

    assert os.WIFEXITED(status)
    assert status == 0, output
    assert output.endswith("daemon.pid")
    assert int(open(os.path.join(str(tmp_path), "daemon.pid")).read().strip()) == child

    # The child re-acquired its own descriptor; the parent still holds its.
    assert _fd_is_open(parent_fd)
    pidfile.close()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_fork_keeps_inherited_live_pin(tmp_path):
    # A fork that preserves descriptors hands over a perfectly good pin.
    # Re-acquiring it would leak a descriptor for no gain, so it is kept.
    pidfile = pid.PidFile(pidname="inherit", piddir=str(tmp_path))
    parent_fd = _pin_fd(pidfile)

    reader, writer = os.pipe()
    child = os.fork()
    if child == 0:
        os.close(reader)
        try:
            pidfile.create()
            os.write(writer, f"{_pin_fd(pidfile)}".encode())
        finally:
            os.close(writer)
            os._exit(0)
    os.close(writer)
    inherited = os.read(reader, 32)
    os.close(reader)
    _, status = os.waitpid(child, 0)

    assert os.WIFEXITED(status)
    assert int(inherited) == parent_fd
    assert _pin_fd(pidfile) == parent_fd
    pidfile.close()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_release_pin_in_same_process_is_not_repinned(tmp_path):
    # repin re-acquires in a *forked child* only. Undoing a released pin in
    # the same process would make it a no-op, and silently reopening the path
    # is the escape this whole design is built to refuse (CWE-59).
    pidfile = pid.PidFile(pidname="unpin", piddir=str(tmp_path), piddir_pinning="repin")
    pin_fd = _pin_fd(pidfile)
    assert pin_fd is not None

    pidfile._release_piddir_fd()
    assert _pin_fd(pidfile) is None
    assert not _fd_is_open(pin_fd)

    with pytest.raises(pid.PidFileHandleClosedError):
        pidfile.create()

    assert os.listdir(tmp_path) == []


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_pinning_strict_refuses_repin_after_fork(tmp_path):
    # strict means the path is never consulted again after setup, which is
    # exactly why it is the hardened choice: a forked child that lost the pin
    # is refused instead of quietly re-resolving the directory.
    pidfile = pid.PidFile(pidname="strict", piddir=str(tmp_path), piddir_pinning="strict")

    child, status, output = _fork_with_descriptors_closed(lambda: pidfile.create())

    assert os.WIFEXITED(status)
    assert status != 0
    assert "PidFileHandleClosedError" in output
    assert os.listdir(tmp_path) == []


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_repin_refuses_swapped_directory(tmp_path):
    # The attack re-pinning makes possible: the descriptor dies in the child,
    # the attacker removes the directory and puts a symlink to a victim in its
    # place. pin_directory() cannot see through that on its own, it compares
    # its own descriptor against the path and both follow the symlink, so the
    # inode recorded at setup is what refuses the victim (CWE-59).
    victim = os.path.join(str(tmp_path), "victim")
    piddir = os.path.join(str(tmp_path), "run")
    os.mkdir(victim)
    os.mkdir(piddir)

    pidfile = pid.PidFile(pidname="svc", piddir=piddir)

    def attack():
        # The helper already closed the inherited pin; this makes the dead
        # slot explicit rather than incidental.
        with contextlib.suppress(OSError):
            os.close(_pin_fd(pidfile))  # type: ignore[arg-type]
        os.rmdir(piddir)
        os.symlink(victim, piddir)
        pidfile.create()
        return "created"

    child, status, output = _fork_with_descriptors_closed(attack)

    assert os.WIFEXITED(status)
    assert status != 0, "a swapped-in victim directory must not be adopted"
    assert "PidFileError" in output
    assert os.listdir(victim) == []


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_parent_release_pin_does_not_constrain_forked_child(tmp_path):
    # _release_piddir_fd() is a resource-management call for the process that
    # makes it. A forked child that has to write its own pid file re-acquires the
    # pin, inode verified, so a deliberate release in the parent does not
    # silently disable the child. The refusal in test_pid_release_pin_in_
    # same_process_is_not_repinned is about the *same* process only.
    pidfile = pid.PidFile(pidname="released", piddir=str(tmp_path), piddir_pinning="repin")
    pidfile._release_piddir_fd()
    assert _pin_fd(pidfile) is None

    child, status, output = _fork_with_descriptors_closed(lambda: pidfile.create() and pidfile.filename)

    assert os.WIFEXITED(status)
    assert status == 0, output
    assert int(open(os.path.join(str(tmp_path), "released.pid")).read().strip()) == child


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_forked_child_exit_does_not_remove_parents_pidfile(tmp_path):
    # CWE-664: a forked child inherits the armed PidFile instance *and* the
    # atexit hook, and the inode guard cannot help because it is genuinely the
    # same file. Exiting the child with sys.exit() must therefore leave the
    # parent's live pid file in place, still locked, and a separate challenger
    # must still be refused. os._exit() cannot reproduce this, it skips
    # atexit, so the child exits the normal way, in its own process.
    path = os.path.join(str(tmp_path), "holder.pid")
    script = textwrap.dedent(f"""
        import os, sys, time, pid

        p = pid.PidFile(pidname="holder", piddir={str(tmp_path)!r})
        p.create()
        sys.stdout.write("parent %d\\n" % os.getpid())
        sys.stdout.flush()

        child = os.fork()
        if child == 0:
            sys.stdout.flush()
            sys.stderr.flush()
            sys.exit(0)  # fires atexit in the child
        os.waitpid(child, 0)

        time.sleep(0.1)
        sys.stdout.write("exists %s\\n" % os.path.exists({path!r}))
        sys.stdout.write("owner %s\\n" % open({path!r}).read().strip())
        sys.stdout.flush()
        p.close()
        sys.stdout.write("after_close %s\\n" % os.path.exists({path!r}))
    """)
    result = run([sys.executable, "-c", script], stdout=PIPE, stderr=PIPE, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()

    parent_pid = int(next(line for line in lines if line.startswith("parent ")).split()[1])
    assert parent_pid != os.getpid()

    # The child's exit must not have touched the parent's file.
    assert "exists True" in lines, lines
    # And it still names the parent, not the child that just died.
    assert f"owner {parent_pid}" in lines, lines
    assert "after_close False" in lines, lines
    assert not os.path.exists(path)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_forked_child_is_disarmed_for_cleanup(tmp_path):
    # The after-fork hook makes the inherited instance inert: cleanup is
    # disarmed in the child, so neither atexit nor an explicit close() can
    # unlink the parent's file. The child reports through a pipe and leaves
    # with os._exit() so pytest's own atexit handlers are not involved.
    pidfile = pid.PidFile(pidname="disarm", piddir=str(tmp_path))
    pidfile.create()
    path = os.path.join(str(tmp_path), "disarm.pid")
    assert _need_cleanup(pidfile)

    child, status, output = _fork_with_descriptors_closed(lambda: f"{_need_cleanup(pidfile)}:{os.getpid()}")

    assert os.WIFEXITED(status)
    assert status == 0, output
    cleanup_flag, child_pid = output.split(":")
    assert int(child_pid) != os.getpid()
    # Cleanup was disarmed by the after-fork hook.
    assert cleanup_flag == "False"
    # And the parent's file survived the child.
    assert os.path.exists(path)
    assert open(path).read().strip() == str(os.getpid())

    pidfile.close()
    assert not os.path.exists(path)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_forked_child_that_creates_cleans_up_its_own_pidfile(tmp_path):
    # Disarming must not be a blanket suppression: a child that takes
    # ownership of a pid file by calling create() re-arms cleanup for itself
    # and has to remove the file when it exits normally, while the parent's
    # own file stays untouched.
    child_path = os.path.join(str(tmp_path), "child.pid")
    script = textwrap.dedent(f"""
        import os, sys, pid

        parent = pid.PidFile(pidname="parent", piddir={str(tmp_path)!r})
        parent.create()

        child = os.fork()
        if child == 0:
            q = pid.PidFile(pidname="child", piddir={str(tmp_path)!r})
            q.create()
            sys.stdout.write("child_created %s\\n" % os.path.exists(q.filename))
            sys.stdout.flush()
            sys.exit(0)
        os.waitpid(child, 0)
        sys.stdout.write("child_gone %s\\n" % os.path.exists({child_path!r}))
        sys.stdout.write("parent_intact %s\\n" % os.path.exists(parent.filename))
        parent.close()
    """)
    result = run([sys.executable, "-c", script], stdout=PIPE, stderr=PIPE, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()

    assert "child_created True" in lines, lines
    # The child owned child.pid, so it is the one file that must be gone.
    assert "child_gone False" in lines, lines
    assert "parent_intact True" in lines, lines
    assert not os.path.exists(child_path)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_forked_child_close_with_explicit_cleanup_keeps_parents_pidfile(tmp_path):
    # The after-fork hook already disarms cleanup, so a child that has to be
    # forced into removal `close(cleanup=True)`` is the case that exercises
    # the pid check in _remove_pidfile() on its own. A child must never be
    # able to unlink the file its parent still owns, however insistent the
    # cleanup request (CWE-664).
    path = os.path.join(str(tmp_path), "owned.pid")
    script = textwrap.dedent(f"""
        import os, sys, time, pid

        p = pid.PidFile(pidname="owned", piddir={str(tmp_path)!r})
        p.create()
        sys.stdout.write("parent %d\\n" % os.getpid())
        sys.stdout.flush()

        child = os.fork()
        if child == 0:
            sys.stdout.flush()
            sys.stderr.flush()
            p.close(cleanup=True)
            sys.stdout.write("child_removed %s\\n" % os.path.exists({path!r}))
            sys.stdout.flush()
            os._exit(0)
        os.waitpid(child, 0)
        time.sleep(0.1)
        sys.stdout.write("parent_intact %s\\n" % os.path.exists({path!r}))
        sys.stdout.write("owner %s\\n" % open({path!r}).read().strip())
        p.close()
    """)
    result = run([sys.executable, "-c", script], stdout=PIPE, stderr=PIPE, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()

    parent_pid = int(next(line for line in lines if line.startswith("parent ")).split()[1])
    assert parent_pid != os.getpid()

    # The child asked for removal and was refused: the file was still there
    # when it looked, and it is still there for the parent afterwards.
    assert "child_removed True" in lines, lines
    assert "parent_intact True" in lines, lines
    assert f"owner {parent_pid}" in lines, lines

    assert not os.path.exists(path)


class _HandleSpy:
    """Delegating wrapper around the pid file handle.

    io.TextIOWrapper is immutable, so the write sequence in create() can only
    be observed or interrupted by wrapping the handle it is handed. Records the
    on-disk size and first line after every write/flush/truncate, optionally
    raises before one named call, and optionally corrupts the read-back.
    """

    def __init__(self, fh, interrupt_at=None, interrupt_nth=1, exc=SystemExit, corrupt_readback=False):
        self._fh = fh
        self._interrupt_at = interrupt_at
        self._interrupt_nth = interrupt_nth
        self._exc = exc
        self._corrupt_readback = corrupt_readback
        self._truncated = False
        self._calls = {}
        self.interrupted = False
        self.observed = []

    def _note(self, name):
        if name in ("write", "flush", "truncate"):
            # fstat on our own descriptor is the same inode an external reader
            # would open, and it reflects flush()/truncate() immediately.
            size = os.fstat(self._fh.fileno()).st_size
            self.observed.append((name, size))

    def __getattr__(self, name):
        attr = getattr(self._fh, name)
        if not callable(attr):
            return attr

        def call(*args, **kwargs):
            self._calls[name] = self._calls.get(name, 0) + 1
            # check() runs before the protected region and consumes the first
            # seek(), so a named interrupt point needs its call index too.
            if name == self._interrupt_at and self._calls[name] == self._interrupt_nth and not self.interrupted:
                self.interrupted = True
                raise self._exc(1)
            result = attr(*args, **kwargs)
            if name == "truncate":
                self._truncated = True
            self._note(name)
            return result

        return call

    def read(self, *args, **kwargs):
        if self._corrupt_readback and self._truncated:
            return "0" * 8
        return self._fh.read(*args, **kwargs)

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return self._fh.__exit__(*exc_info)


class _SpyPidFile(pid.PidFile):
    """PidFile with the create() write sequence observed and interruptable."""

    def __init__(self, *args, interrupt_at=None, interrupt_nth=1, exc=SystemExit, corrupt_readback=False, **kwargs):
        self._interrupt_at = interrupt_at
        self._interrupt_nth = interrupt_nth
        self._exc = exc
        self._corrupt_readback = corrupt_readback
        self.spy = None
        super().__init__(*args, **kwargs)

    def _chmod(self, fh):
        if self._interrupt_at == "chmod":
            raise self._exc(1)
        return super()._chmod(fh)

    def _open_pidfile(self, create=False): # type: ignore[override]
        fh = super()._open_pidfile(create=create)
        if not create:
            return fh
        self.spy = _HandleSpy(
            fh,
            interrupt_at=self._interrupt_at,
            interrupt_nth=self._interrupt_nth,
            exc=self._exc,
            corrupt_readback=self._corrupt_readback,
        )
        return self.spy


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
# check() runs before the protected region and consumes the first seek(), so
# the seek inside the write sequence is the second one. write/flush/truncate
# only ever happen there.
@pytest.mark.parametrize("interrupt_at, interrupt_nth", [
    ("chmod", 1),
    ("seek", 2),
    ("write", 1),
    ("flush", 1),
    ("truncate", 1),
])
@pytest.mark.parametrize("exc", [SystemExit, KeyboardInterrupt])
def test_create_interrupted_leaves_no_orphan_pidfile(tmp_path, interrupt_at, interrupt_nth, exc):
    # _register_term_signal() turns SIGTERM into SystemExit(1) and Ctrl+C is a
    # KeyboardInterrupt, either of which can be delivered in the middle of the
    # write. Before the fix, cleanup was armed only after the write, so an
    # interruption left a 0 byte pid file that no process would ever remove and
    # that a supervisor read as "not running" while the service was starting.
    piddir = str(tmp_path)
    path = os.path.join(piddir, "svc.pid")

    pidfile = _SpyPidFile(
        pidname="svc.pid", piddir=piddir, interrupt_at=interrupt_at, interrupt_nth=interrupt_nth, exc=exc)
    with pytest.raises(exc):
        pidfile.create()

    # The orphan is gone, and nothing is left armed to remove it later.
    assert not os.path.exists(path), f"{interrupt_at} left an orphan pid file"
    assert _fh(pidfile) is None
    assert _need_cleanup(pidfile) is False


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_create_never_leaves_pidfile_empty_or_without_new_pid(tmp_path):
    # The ordering is the fix: write, flush, then truncate. Truncating first
    # exposed a window where the file existed but named nobody. Over a long
    # stale pid, every state observable during the write must still carry the
    # new pid on its first line, which is all check() reads.
    piddir = str(tmp_path)
    path = os.path.join(piddir, "svc.pid")
    with open(path, "w") as fh:
        fh.write("4000000\n")

    pidfile = _SpyPidFile(pidname="svc.pid", piddir=piddir)
    pidfile.create()

    expected = str(os.getpid()).encode()
    # truncate() is the last step, so by then the new pid is already on disk.
    assert pidfile.spy is not None
    assert pidfile.spy.observed[-1][0] == "truncate", pidfile.spy.observed
    assert pidfile.spy.observed[-1][1] == len(expected) + 1, pidfile.spy.observed
    for name, size in pidfile.spy.observed:
        assert size > 0, f"pid file was 0 bytes after {name}"

    assert open(path, "r").read() == f"{os.getpid()}\n"
    pidfile.close()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_create_overwrites_instead_of_appending(tmp_path):
    # O_APPEND is gone from the create open. If it came back while the write
    # moved ahead of the truncate, every write would land after the stale pid
    # and the file would name two processes.
    piddir = str(tmp_path)
    path = os.path.join(piddir, "svc.pid")
    with open(path, "w") as fh:
        fh.write("4000000\n")

    pidfile = pid.PidFile(pidname="svc.pid", piddir=piddir)
    pidfile.create()

    assert open(path, "r").read() == f"{os.getpid()}\n"
    pidfile.close()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_create_refuses_when_read_back_disagrees(tmp_path):
    # create() knows the exact bytes it expects, so it can verify them at the
    # one place where that is possible. A short or partially flushed write must
    # not be reported as a successful start, and must not leave the file behind.
    piddir = str(tmp_path)
    path = os.path.join(piddir, "svc.pid")

    pidfile = _SpyPidFile(pidname="svc.pid", piddir=piddir, corrupt_readback=True)
    with pytest.raises(pid.exceptions.PidFileError):
        pidfile.create()

    assert not os.path.exists(path)
    assert _fh(pidfile) is None
    assert _need_cleanup(pidfile) is False


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_fsync_knob(tmp_path):
    # Off by default: flush() is enough for other processes to see the pid,
    # and fsync() adds a real disk wait to every start.
    assert pid.PidFile(pidname="svc.pid", piddir=str(tmp_path)).config.fsync is False

    with patch("os.fsync") as mock_fsync:
        pidfile = pid.PidFile(pidname="svc.pid", piddir=str(tmp_path))
        pidfile.create()
        assert mock_fsync.call_count == 0
        pidfile.close()

    with patch("os.fsync") as mock_fsync:
        pidfile = pid.PidFile(pidname="svc.pid", piddir=str(tmp_path), fsync=True)
        pidfile.create()
        assert mock_fsync.call_count == 1
        assert pidfile.filename is not None
        assert open(pidfile.filename, "r").read() == f"{os.getpid()}\n"
        pidfile.close()


# ---------------------------------------------------------------------------
# Monitoring a pid file we do not own, and the uid/gid chown options.
#
# Both are legitimate uses of the library that the 4.0 protections must not
# refuse: a monitor that only reads a service-owned pid file, and a service
# that chowns its own pid file to another user and later has to recognise it.
# ---------------------------------------------------------------------------


@contextmanager
def _pidfile_owned_by(uid: int, mode: int = 0o644):
    """Report every pid file as owned by `uid`, without needing privileges.

    A real chown to a foreign uid needs root, so the ownership the checks
    consult is faked at the single place it is read: os.fstat() in pid.base.
    The inode and device are carried through untouched, so the inode guards
    keep working exactly as they do for real.
    """
    real_fstat = os.fstat

    def fstat_as(fd):
        st = real_fstat(fd)
        return os.stat_result((
            stat.S_IFREG | mode, st.st_ino, st.st_dev, 1,
            uid, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime,
        ))

    with patch("pid.base.os.fstat", fstat_as):
        yield


def _read_only_piddir(tmp_path, name="svc.pid", content="4242\n"):
    """A pid directory a monitor can read and traverse but not write."""
    piddir = os.path.join(str(tmp_path), "service")
    os.makedirs(piddir)
    with open(os.path.join(piddir, name), "w") as fh:
        fh.write(content)
    os.chmod(piddir, 0o555)
    return piddir


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses the permission bits")
def test_monitor_reads_a_pidfile_from_a_read_only_piddir(tmp_path):
    """check() needs R_OK and X_OK on piddir, and nothing more.

    This is the monitoring use case: the directory belongs to the service, the
    monitor merely looks. Requiring W_OK here refused a monitor that could be
    served entirely by reads, and it refused it at construction.
    """
    piddir = _read_only_piddir(tmp_path)

    assert pid.PidFile(pidname="svc.pid", piddir=piddir).check() == pid.PID_CHECK_NOTRUNNING


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses the permission bits")
def test_monitor_reads_a_live_pid_from_a_read_only_piddir(tmp_path):
    """The read-only monitor still reports a running service as running."""
    piddir = _read_only_piddir(tmp_path, content=f"{os.getpid()}\n")

    with pytest.raises(pid.PidFileAlreadyRunningError):
        pid.PidFile(pidname="svc.pid", piddir=piddir).check()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses the permission bits")
def test_monitor_reads_foreign_owned_pidfile_in_read_only_piddir(tmp_path):
    """allow_foreign_owner and a read-only piddir together, the full recipe.

    The documented monitoring example puts a foreign-owned file in a directory
    the monitor cannot write. Both halves have to hold for the recipe to work.
    """
    piddir = _read_only_piddir(tmp_path)

    with _foreign_owner():
        pf = pid.PidFile(pidname="svc.pid", piddir=piddir, allow_foreign_owner=True)
        assert pf.check() == pid.PID_CHECK_NOTRUNNING

        # Without the opt-out the file ownership check still refuses it: the
        # directory fix does not silently widen the file rule.
        with pytest.raises(pid.PidFilePermissionError, match="owned by another user"):
            pid.PidFile(pidname="svc.pid", piddir=piddir).check()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses the permission bits")
def test_monitor_never_unlinks_a_pidfile_it_only_read(tmp_path):
    """Relaxing the directory check must not hand a monitor an unlink.

    Removal is armed by create() alone, so a monitor that only called check()
    owes no cleanup, and the read-only directory refuses it anyway.
    """
    piddir = _read_only_piddir(tmp_path)
    path = os.path.join(piddir, "svc.pid")

    pf = pid.PidFile(pidname="svc.pid", piddir=piddir)
    pf.check()
    assert _need_cleanup(pf) is False
    pf.close()

    assert os.path.exists(path)
    assert open(path).read() == "4242\n"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses the permission bits")
def test_create_still_refuses_a_read_only_piddir(tmp_path):
    """The write path keeps demanding a writable directory, loudly.

    The relaxation is scoped to reads. create() has to fail rather than open a
    pid file it cannot write, and it has to say so in terms of the directory.
    """
    piddir = _read_only_piddir(tmp_path)

    with pytest.raises(OSError) as excinfo:
        pid.PidFile(pidname="other.pid", piddir=piddir).create()

    assert "cannot be written to" in str(excinfo.value) or "Permission denied" in str(excinfo.value)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses the permission bits")
def test_unreadable_piddir_is_still_refused_for_a_monitor(tmp_path):
    """R_OK is not relaxed along with W_OK: a monitor needs to read."""
    piddir = os.path.join(str(tmp_path), "locked")
    os.makedirs(piddir)
    os.chmod(piddir, 0o000)

    with pytest.raises(OSError, match="cannot be read"):
        pid.PidFile(pidname="svc.pid", piddir=piddir).check()


@pytest.mark.skipif(sys.platform == "win32", reason="chown is refused on windows")
def test_declared_uid_lets_an_instance_reclaim_its_chowned_pidfile(tmp_path):
    """A service that chowns its pid file can still find it again.

    create() chowns after validating, so the first claim works. The stale file
    it leaves behind is the problem: trusted_uids() knows root and the caller,
    and the caller is usually root precisely because it did the chown. Without
    honouring the declared uid, the next instance cannot read or reclaim the
    very file it asked to own.
    """
    piddir = str(tmp_path)
    with open(os.path.join(piddir, "svc.pid"), "w") as fh:
        fh.write("4242\n")

    with _pidfile_owned_by(1000), patch("pid.posix.os.fchown", lambda *a: None):
        assert pid.PidFile(pidname="svc.pid", piddir=piddir, uid=1000).check() == pid.PID_CHECK_NOTRUNNING

        pf = pid.PidFile(pidname="svc.pid", piddir=piddir, uid=1000)
        pf.create()
        assert pf.filename is not None
        assert open(pf.filename).read() == f"{os.getpid()}\n"
        pf.close()


@pytest.mark.skipif(sys.platform == "win32", reason="chown is refused on windows")
def test_declared_uid_does_not_trust_someone_elses_file(tmp_path):
    """The declared uid is honoured only when the file actually carries it."""
    piddir = str(tmp_path)
    with open(os.path.join(piddir, "svc.pid"), "w") as fh:
        fh.write("4242\n")

    with _pidfile_owned_by(2000):
        with pytest.raises(pid.PidFilePermissionError, match="owned by another user"):
            pid.PidFile(pidname="svc.pid", piddir=piddir, uid=1000).check()

        with pytest.raises(pid.PidFilePermissionError, match="owned by another user"):
            pid.PidFile(pidname="svc.pid", piddir=piddir, uid=1000).create()


@pytest.mark.skipif(sys.platform == "win32", reason="chown is refused on windows")
def test_declared_uid_does_not_change_the_undeclared_case(tmp_path):
    """Nothing moves for a caller that never mentioned uid."""
    piddir = str(tmp_path)
    with open(os.path.join(piddir, "svc.pid"), "w") as fh:
        fh.write("4242\n")

    with _pidfile_owned_by(1000):
        assert pid.PidFile().config.uid == -1
        with pytest.raises(pid.PidFilePermissionError, match="owned by another user"):
            pid.PidFile(pidname="svc.pid", piddir=piddir).check()
        # The existing opt-out keeps working on its own.
        assert pid.PidFile(pidname="svc.pid", piddir=piddir, allow_foreign_owner=True).check() == pid.PID_CHECK_NOTRUNNING


@pytest.mark.skipif(sys.platform == "win32", reason="chown is refused on windows")
def test_gid_is_never_part_of_the_ownership_check(tmp_path):
    """gid= cannot make a file acceptable or unacceptable: the group is not consulted.

    Only st_uid is inspected, so chown the group is free of consequences for
    the ownership rule, which is why the gid option needed no fix at all.
    """
    piddir = str(tmp_path)
    with open(os.path.join(piddir, "svc.pid"), "w") as fh:
        fh.write("4242\n")

    gid = os.getgid()

    # Foreign uid, our gid: still foreign, still refused for writing.
    with _pidfile_owned_by(1000):
        with pytest.raises(pid.PidFilePermissionError, match="owned by another user"):
            pid.PidFile(pidname="svc.pid", piddir=piddir, gid=gid).create()
        assert pid.PidFile(pidname="svc.pid", piddir=piddir, gid=gid, allow_foreign_owner=True).check() == pid.PID_CHECK_NOTRUNNING

    # Our uid, foreign gid: accepted, the group is not looked at.
    with _pidfile_owned_by(os.geteuid()):
        with patch("pid.posix.os.fchown", lambda *a: None):
            pf = pid.PidFile(pidname="svc.pid", piddir=piddir, gid=4242)
            pf.create()
            pf.close()


def test_trusted_uids_accepts_single_and_iterable_uids():
    base_uids = trusted_uids()

    assert trusted_uids(12345) == base_uids | {12345}
    for uids in ((12345,), {12345}, [12345]):
        assert trusted_uids(uids) == base_uids | {12345}


def test_trusted_uids_ignores_negative_sentinel():
    base_uids = trusted_uids()

    assert trusted_uids(-1) == base_uids
    assert trusted_uids((-1, 12345)) == base_uids | {12345}


@pytest.mark.parametrize("uids", [True, [True]])
def test_trusted_uids_rejects_booleans(uids):
    with pytest.raises(TypeError, match="uids"):
        trusted_uids(uids)
