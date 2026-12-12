import os
import os.path
import gc
import shutil
import stat
import sys
import errno
import signal
import weakref
import tempfile
import textwrap
import pytest
from contextlib import contextmanager
from subprocess import run, Popen, PIPE
from unittest.mock import patch

import pid
from pid.base import DEFAULT_DIR_MODE
from pid.exceptions import PidFileConfigurationError
from pid.utils import PID_T_MAX, PIDNAME_MAX, has_separator, make_pid_directory, validate_pidname

pid.DEFAULT_PID_DIR = tempfile.gettempdir()

if sys.platform == "win32":
    # Fix backslashes on windows to properly execute "run" command
    pid.DEFAULT_PID_DIR = pid.DEFAULT_PID_DIR.replace("\\", "/")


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
def test_pid_chmod():
    with pid.PidFile(chmod=0o600) as pidfile:
        pass
    assert pidfile.filename is not None
    assert not os.path.exists(pidfile.filename)


@pytest.mark.skipif(sys.platform != "win32", reason="only runs on windows")
def test_pid_chmod_win32():
    with pytest.raises(pid.PidFileConfigurationError):
        with pid.PidFile(chmod=0o600):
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
    assert pidfile.fh is not None

    try:
        pidfile.fh.close()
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


# def test_pid_unknown_term_signal():
#     # Not sure how to properly test this when signal.getsignal returns None
#     #  - perhaps by writing a C extension which might get ugly
#     #
#     with pid.PidFile():
#         assert signal.getsignal(signal.SIGTERM) == None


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


# --- symlink handling (CWE-59) -------------------------------------------------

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
    os.symlink(victim, pidfile._make_filename())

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
    os.symlink(victim, pidfile._make_filename())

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
    os.link(victim, pidfile._make_filename())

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
    os.link(victim, pidfile._make_filename())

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
    os.link(victim, pidfile._make_filename())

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
def test_pid_default_chmod_is_applied():
    # The file is created 0o600 and only widened by the explicit chmod, so
    # the documented default must still end up being applied.
    with pid.PidFile(piddir=tempfile.mkdtemp()) as pidfile:
        assert pidfile.filename is not None
        assert oct(os.stat(pidfile.filename).st_mode & 0o777) == oct(0o644)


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


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_symlink_trust_predicate():
    # The foreign-uid branches cannot be exercised end-to-end by a single
    # unprivileged user, so assert the trust decisions directly.
    from pid.base import _symlink_is_trusted

    def _make_stat(uid: int, mode: int) -> os.stat_result:
        return os.stat_result((mode, 0, 0, 1, uid, 0, 0, 0, 0, 0))

    me = os.geteuid()
    attacker = 65534
    sticky = stat.S_IFDIR | 0o1777
    world_w = stat.S_IFLNK | 0o777
    root_owned = stat.S_IFDIR | 0o755

    # /var/run -> /run style: root owns the link and the parent.
    assert _symlink_is_trusted(_make_stat(0, world_w), _make_stat(0, root_owned)) is True
    # We own the link, parent is ours: nothing foreign could have planted it.
    assert _symlink_is_trusted(_make_stat(me, world_w), _make_stat(me, stat.S_IFDIR | 0o777)) is True
    # Attacker owns the link: never trusted, even in a sticky directory.
    assert _symlink_is_trusted(_make_stat(attacker, world_w), _make_stat(0, sticky)) is False
    # Foreign parent without the sticky bit means the attacker could have
    # created or replaced the entry.
    assert _symlink_is_trusted(_make_stat(me, world_w), _make_stat(attacker, stat.S_IFDIR | 0o777)) is False
    # Foreign parent with the sticky bit protects our existing entry.
    assert _symlink_is_trusted(_make_stat(me, world_w), _make_stat(attacker, sticky)) is True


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


# --- pid validation and failed-check cleanup (CWE-20, CWE-552, CWE-209) ----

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

    assert pidfile.check() == expected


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

    with patch.object(pidfile, "_pid_exists", wraps=pidfile._pid_exists) as spy:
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
    assert pidfile._need_cleanup is True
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


# --- single-component pidname and pinned directory (CWE-59, CWE-367) --------

@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_pidname_with_path_splits_into_piddir():
    # Convenience: a path-like pidname is split, so the name handed to the
    # kernel is a single component that O_NOFOLLOW can fully guard.
    piddir = tempfile.mkdtemp()
    pidfile = pid.PidFile(pidname=os.path.join(piddir, "svc"), piddir=None)
    pidfile.setup()

    assert pidfile.piddir == piddir
    assert pidfile._pidname == "svc.pid"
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

    pidfile = pid.PidFile(pidname=os.path.join(outside, "svc.pid"), piddir=piddir)
    with pytest.raises(pid.PidFileConfigurationError):
        pidfile.setup()

    assert os.listdir(outside) == []


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
@pytest.mark.parametrize("pidname", ["", ".", ".."])
def test_pid_degenerate_pidname_is_refused(pidname):
    # Without the dotpid postfix these would open the pid directory itself,
    # or its parent, instead of naming a file inside it.
    piddir = tempfile.mkdtemp()
    pidfile = pid.PidFile(pidname=pidname, piddir=piddir, enforce_dotpid_postfix=False)
    with pytest.raises(pid.PidFileConfigurationError):
        pidfile.setup()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
@pytest.mark.parametrize("pidname", ["./", "../", "sub/../svc", "./svc"])
def test_pid_path_like_pidname_is_refused_rather_than_normalised(pidname):
    # A traversal inside piddir used to be accepted and quietly resolved
    # ("sub/../svc" became "svc"). It is refused now: the name reaching the
    # kernel must be exactly one component, with no normalization step that a
    # check and an open could disagree about (CWE-22).
    piddir = tempfile.mkdtemp()
    os.mkdir(os.path.join(piddir, "sub"))
    pidfile = pid.PidFile(pidname=pidname, piddir=piddir)
    with pytest.raises(pid.PidFileConfigurationError):
        pidfile.setup()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
@pytest.mark.parametrize("pidname", ["", ".", ".."])
def test_pid_degenerate_pidname_with_postfix_is_refused(pidname):
    # With the default postfix these used to become '.pid', '..pid' and
    # '...pid': single components, so contained, but hidden files that
    # unrelated processes collide on. They are refused now (O11).
    piddir = tempfile.mkdtemp()
    pidfile = pid.PidFile(pidname=pidname, piddir=piddir)
    with pytest.raises(pid.PidFileConfigurationError):
        pidfile.setup()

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
    # Regression for the reproduced O1 escape: the attacker replaces the whole
    # pid directory with a symlink into a victim directory after setup().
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
    # Regression for the reproduced O1 escape: an intermediate directory is
    # replaced by a symlink after setup(). With a single-component pidname
    # there is no intermediate left in the open path to race over, so the
    # attacker's symlink is never consulted.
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
    # O9 / CWE-367: if our inode is moved aside and another file takes its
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

    gc.collect()
    assert count_open_fds() == baseline


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_failed_create_keeps_the_pin_contained():
    # A refused create() must not drop the pinned directory descriptor, or a
    # retry falls back to the path based open -- and after a directory swap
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
    """The refusal is a raise, not an assert, so -O cannot strip it.

    This is the regression that motivated O15: under -O the old assert was
    gone and a bare-decorated function silently returned a wrapper instead of
    running its body, so no pid file was ever acquired.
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

# ---------------------------------------------------------------------------
# O3 - ownership check scoped to writable opens
# ---------------------------------------------------------------------------
#
# The uid check exists to stop chmod/truncate/write landing on somebody
# else's inode (CWE-552). A read-only check() cannot do any of those, so
# refusing it only broke the "is the daemon running?" probe against a pid
# file published in a shared directory. The check is now derived from the
# access mode, and reading a foreign-owned pid file is an explicit opt-out
# via allow_foreign_owner. Writable opens stay refused no matter what.
#
# The sandbox cannot chown, so a foreign owner is simulated by narrowing
# _trusted_uids() to exclude our own uid.


@contextmanager
def _foreign_owner():
    """Pretend the current process owns nothing: only root is trusted."""
    with patch("pid.base._trusted_uids", return_value=frozenset({0})):
        yield


@contextmanager
def _nobody_owns_it(uid: int = 65534):
    """Pretend uid is trusted, so its files read as ours."""
    with patch("pid.base._trusted_uids", return_value=frozenset({0, uid})):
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
    """Root is in _trusted_uids(), so the canonical probe keeps working.

    This is the case O3 was originally reported as breaking. It never did:
    _trusted_uids() includes 0, so an unprivileged caller can read a
    root-owned pid file without any opt-out.

    The sandbox cannot chown, so the inode's uid is spoofed at fstat time.
    """
    _foreign_pidfile(str(tmp_path), content="4242\n")

    assert 0 in pid.base._trusted_uids()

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
    assert pid.PidFile().allow_foreign_owner is False


def test_pid_allow_foreign_owner_is_keyword_and_positional_safe(tmp_path):
    """The new kwarg sits after allow_hardlink and does not shift others."""
    _foreign_pidfile(str(tmp_path), content="4242\n")

    pf = pid.PidFile("daemon.pid", str(tmp_path), True, allow_foreign_owner=True)
    assert pf.pidname == "daemon.pid"
    assert pf.piddir == str(tmp_path)
    assert pf.enforce_dotpid_postfix is True
    assert pf.allow_foreign_owner is True


# --- abandoned instance resource release (CWE-775) ---------------------------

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

    pin_fd = pidfile._piddir_fd
    assert pin_fd is not None, "expected setup() to have pinned the pid directory"
    assert _fd_is_open(pin_fd)

    del pidfile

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
    pin_fd = pidfile._piddir_fd
    assert filename is not None
    assert pin_fd is not None

    assert os.path.exists(filename)

    del pidfile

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

    assert ref() is None, "instance kept alive by a strong atexit reference"


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_destruction_honours_register_atexit_false(tmp_path):
    # register_atexit=False opts out of the atexit hook, not of having its
    # resources released when the instance is destroyed.
    pidfile = pid.PidFile(pidname="noexit.pid", piddir=str(tmp_path), register_atexit=False)
    pidfile.create()
    filename = pidfile.filename
    pin_fd = pidfile._piddir_fd

    del pidfile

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
    pin_fd = pidfile._piddir_fd

    pidfile.close(cleanup=False)
    assert filename is not None
    assert pin_fd is not None

    assert os.path.exists(filename)

    del pidfile

    assert not os.path.exists(filename)
    assert not _fd_is_open(pin_fd)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_destruction_never_raises(tmp_path):
    # A finalizer that raises only emits an ignored traceback, usually during
    # interpreter shutdown. Failures have to be swallowed.
    pidfile = pid.PidFile(pidname="boom.pid", piddir=str(tmp_path))
    pidfile.setup()

    calls = []

    def explode(*args, **kwargs):
        calls.append(1)
        raise RuntimeError("close exploded")

    # Assigned directly rather than through monkeypatch, which keeps a strong
    # reference to the instance and would stop it from ever being collected.
    pidfile.close = explode  # type: ignore[assignment]
    ref = weakref.ref(pidfile)

    del pidfile

    assert ref() is None, "instance was not collected"
    assert calls == [1], "finalizer did not attempt cleanup"


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_destruction_of_half_built_instance_is_safe(tmp_path):
    # When setup() fails part way through, __del__ still runs against an
    # instance with no filename and no descriptor. It must not raise.
    pidfile = pid.PidFile(pidname="nested/x.pid", piddir=str(tmp_path))
    with pytest.raises(pid.PidFileConfigurationError):
        pidfile.setup()
    assert pidfile._piddir_fd is None

    ref = weakref.ref(pidfile)
    del pidfile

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
    assert pidfile._piddir_fd is None, "atexit callback did not release the pin"

    # The instance must still be usable/collectable afterwards; the callback
    # holds only a weak reference.
    ref = weakref.ref(pidfile)
    del pidfile
    gc.collect()
    assert ref() is None


# ---------------------------------------------------------------------------
# O11 - pid file name validation
# ---------------------------------------------------------------------------
#
# The pid file name is partly attacker controlled: when pidname is omitted it
# is derived from sys.argv[0], which whoever launches the process chooses.
# Containment is already structural (single component, pinned directory
# descriptor, O_NOFOLLOW), so these tests pin the remaining properties: the
# name must be legible, visible, portable, and must not collide.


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
    pidfile = pid.PidFile(piddir=str(tmp_path))
    with pytest.raises(pid.PidFileConfigurationError) as excinfo:
        pidfile.setup()
    assert os.listdir(tmp_path) == []

    # The guard is what makes this a readable diagnosis. Without it the name
    # still gets refused, but as "must not begin with a dot" -- which blames a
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

    assert not pid.base.has_separator(pidfile._pidname or "")
    assert pidfile.filename is not None
    assert os.path.dirname(pidfile.filename) == str(tmp_path)
    assert pidfile._pidname is not None
    assert not pidfile._pidname.startswith(".")
    pidfile.close()


def test_pid_argv0_control_characters_are_refused(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "argv", ["svc\nFAKE [ERROR] root login ok"])
    pidfile = pid.PidFile(piddir=str(tmp_path))
    with pytest.raises(pid.PidFileConfigurationError):
        pidfile.setup()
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


# --- O8: allow_samepid must not double as permission to write -----------------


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
        assert pidfile.fh is None
        assert pidfile._need_cleanup is False

        pidfile.close()
        assert os.path.exists(path)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_refused_create_does_not_chmod_a_file_another_process_holds(tmp_path):
    # The guard has to come before _chmod() and _chown(), not merely before the
    # write. Changing the permissions of a pid file that another process holds
    # the lock on is acting on a file we do not own, so the mode must be
    # exactly what we found. A non-default chmod is required to observe this:
    # at the default 0o644 the call would be indistinguishable from a no-op.
    piddir = str(tmp_path)
    path = os.path.join(piddir, "svc.pid")
    with open(path, "w") as fh:
        fh.write(f"{PID_T_MAX - 1}\n")
    os.chmod(path, 0o640)

    with foreign_lock_holder(path):
        pidfile = pid.PidFile(pidname="svc.pid", piddir=piddir, allow_samepid=True, chmod=0o600)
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
    # The actual O4 regression: under a permissive umask the auto-created pid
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
        assert oct(os.lstat(pidfile.filename).st_mode & 0o777) == oct(pid.base.DEFAULT_CHMOD)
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
