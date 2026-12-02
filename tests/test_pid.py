import os
import os.path
import sys
import errno
import signal
import tempfile
import pytest
from contextlib import contextmanager
try:
    from unittest.mock import patch
except ImportError:
    from mock import patch

try:
    from subprocess import run
except ImportError:
    # python2 support
    from subprocess import call as run

import pid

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
    assert not os.path.exists(pidfile.filename)


def test_pid_context_manager():
    with pid.PidFile() as pidfile:
        pass

    assert not os.path.exists(pidfile.filename)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_pid():
    with pid.PidFile() as pidfile:
        pidnr = int(open(pidfile.filename, "r").readline().strip())
        assert pidnr == os.getpid(), "%s != %s" % (pidnr, os.getpid())
    assert not os.path.exists(pidfile.filename)


@pytest.mark.skipif(sys.platform != "win32", reason="only runs on windows")
def test_pid_pid_win32():
    def read_pidfile_data():
        return open(pidfile.filename, "r").readline().strip()

    with pid.PidFile() as pidfile:
        # On windows Python2 opens a file but reads an empty line from it
        # Python3 throws IOError(13, Access denied) instead, which we are catching with raising_windows_io_error()
        if sys.version_info.major < 3:
            pidtext = read_pidfile_data()
            assert pidtext == "", "Read '%s' from locked file on Windows with Python2" % (pidtext)
        else:
            with raising_windows_io_error():
                pidtext = read_pidfile_data()
    assert not os.path.exists(pidfile.filename)


def test_pid_custom_name():
    with pid.PidFile(pidname="testpidfile") as pidfile:
        pass
    assert not os.path.exists(pidfile.filename)


def test_pid_enforce_dotpid_postfix():
    with pid.PidFile(pidname="testpidfile", enforce_dotpid_postfix=False) as pidfile:
        assert not pidfile.filename.endswith(".pid")
    assert not os.path.exists(pidfile.filename)


def test_pid_force_tmpdir():
    with pid.PidFile(force_tmpdir=True) as pidfile:
        pass
    assert not os.path.exists(pidfile.filename)


def test_pid_custom_dir():
    with pid.PidFile(piddir=os.path.join(pid.DEFAULT_PID_DIR, "testpidfile.dir")) as pidfile:
        pass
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
    assert not os.path.exists(pidfile.filename)


def test_pid_term_signal():
    def _noop(*args, **kwargs):
        pass

    signal.signal(signal.SIGTERM, _noop)
    with pid.PidFile(register_term_signal_handler=True) as pidfile:
        assert signal.getsignal(signal.SIGTERM) is not _noop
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
    assert not os.path.exists(pidfile.filename)


def test_pid_supply_term_signal_handler():
    def _noop(*args, **kwargs):
        pass

    signal.signal(signal.SIGTERM, signal.SIG_IGN)

    with pid.PidFile(register_term_signal_handler=_noop) as pidfile:
        assert signal.getsignal(signal.SIGTERM) is _noop
    assert not os.path.exists(pidfile.filename)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_chmod():
    with pid.PidFile(chmod=0o600) as pidfile:
        pass
    assert not os.path.exists(pidfile.filename)


@pytest.mark.skipif(sys.platform != "win32", reason="only runs on windows")
def test_pid_chmod_win32():
    with pytest.raises(pid.PidFileConfigurationError):
        with pid.PidFile(chmod=0o600):
            pass


def test_pid_already_locked():
    with pid.PidFile() as _pid:
        with pytest.raises(pid.PidFileAlreadyLockedError):
            with pid.PidFile():
                pass
        assert os.path.exists(_pid.filename)
    assert not os.path.exists(_pid.filename)


def test_pid_already_locked_custom_name():
    with pid.PidFile(pidname="testpidfile") as _pid:
        with pytest.raises(pid.PidFileAlreadyLockedError):
            with pid.PidFile(pidname="testpidfile"):
                pass
        assert os.path.exists(_pid.filename)
    assert not os.path.exists(_pid.filename)


def test_pid_already_locked_multi_process():
    pidname = "test_pid_already_locked_multi_process"
    piddir = pid.DEFAULT_PID_DIR
    with pid.PidFile(pidname=pidname, piddir=piddir) as _pid:
        s = """
import sys, pid
try:
    with pid.PidFile(pidname="%s", piddir="%s"):
        pass
except pid.PidFileAlreadyLockedError:
    sys.exit(123)
""" % (pidname, piddir)
        result = run([sys.executable, '-c', s])
        returncode = result if isinstance(result, int) else result.returncode
        assert returncode == 123
        assert os.path.exists(_pid.filename)
    assert not os.path.exists(_pid.filename)


def test_pid_two_locks_multi_process():
    with pid.PidFile() as _pid:
        s = """
import os, pid
with pid.PidFile("pytest2", piddir="%s") as _pid:
    assert os.path.exists(_pid.filename)
assert not os.path.exists(_pid.filename)
""" % pid.DEFAULT_PID_DIR
        result = run([sys.executable, '-c', s])
        returncode = result if isinstance(result, int) else result.returncode
        assert returncode == 0
        assert os.path.exists(_pid.filename)
    assert not os.path.exists(_pid.filename)


def test_pid_already_running():
    with pid.PidFile(lock_pidfile=False) as _pid:
        with pytest.raises(pid.PidFileAlreadyRunningError):
            with pid.PidFile(lock_pidfile=False):
                pass
        assert os.path.exists(_pid.filename)
    assert not os.path.exists(_pid.filename)


def test_pid_already_running_custom_name():
    with pid.PidFile(lock_pidfile=False, pidname="testpidfile") as _pid:
        with pytest.raises(pid.PidFileAlreadyRunningError):
            with pid.PidFile(lock_pidfile=False, pidname="testpidfile"):
                pass
        assert os.path.exists(_pid.filename)
    assert not os.path.exists(_pid.filename)


def test_pid_already_running_exception_has_pid_value():
    with pid.PidFile(lock_pidfile=False, pidname="testpidfile") as _pid:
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
    try:
        pidfile.fh.close()
    finally:
        pidfile.close()
    assert not os.path.exists(pidfile.filename)


def test_pid_multiplecreate():
    pidfile = pid.PidFile()
    pidfile.create()
    try:
        with pytest.raises((pid.PidFileAlreadyRunningError, pid.PidFileAlreadyLockedError)):
            pidfile.create()
    finally:
        pidfile.close()
    assert not os.path.exists(pidfile.filename)


@pytest.mark.skipif(sys.platform == "win32", reason="os.getgid() does not exist on windows")
def test_pid_gid():
    gid = os.getgid()
    with pid.PidFile(gid=gid) as pidfile:
        pass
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
        assert not os.path.exists(pidfile.filename)

    if sys.platform != "win32":
        check_const_samepid()
    else:
        with pytest.raises(pid.PidFileConfigurationError):
            check_const_samepid()


def test_pid_check_const_notrunning():
    def check_const_notrunning():
        with pid.PidFile() as pidfile:
            with open(pidfile.filename, "w") as f:
                # hope this does not clash
                f.write("999999999\n")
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

        assert not os.path.exists(pidfile.filename)

    if sys.platform != "win32":
        check_samepid()
    else:
        with pytest.raises(pid.PidFileConfigurationError):
            check_samepid()


@pytest.mark.skipif(sys.platform == "win32", reason="test not supported on win32")
@patch("os.getpid")
@patch("os.kill")
def test_pid_raises_already_running_when_samepid_and_two_different_pids(mock_getpid, mock_kill):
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

    assert not os.path.exists(pidfile_proc1.filename)
    assert not os.path.exists(pidfile_proc2.filename)


def test_pid_default_term_signal():
    signal.signal(signal.SIGTERM, signal.SIG_DFL)

    with pid.PidFile() as pidfile:
        assert callable(signal.getsignal(signal.SIGTERM)) is True

    assert not os.path.exists(pidfile.filename)


def test_pid_ignore_term_signal():
    signal.signal(signal.SIGTERM, signal.SIG_IGN)

    with pid.PidFile() as pidfile:
        assert signal.getsignal(signal.SIGTERM) == signal.SIG_IGN

    assert not os.path.exists(pidfile.filename)


def test_pid_custom_term_signal():
    def _noop(*args, **kwargs):
        pass

    signal.signal(signal.SIGTERM, _noop)

    with pid.PidFile() as pidfile:
        assert signal.getsignal(signal.SIGTERM) == _noop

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
        assert os.path.exists(pidfile1.filename)
    finally:
        pidfile1.close()
        assert not os.path.exists(pidfile1.filename)

    try:
        pidfile2.create()
        assert os.path.exists(pidfile2.filename)

        # simulate calling atexit in process of pidfile1
        pidfile1.close()

        assert os.path.exists(pidfile2.filename)
    finally:
        pidfile2.close()

    assert not os.path.exists(pidfile1.filename)
    assert not os.path.exists(pidfile2.filename)


@pytest.mark.skipif(sys.version_info < (3, 2), reason="requires python3.2 or higher")
def test_pid_contextdecorator():
    @pid.PidFile()
    def test_decorator():
        pass

    test_decorator()


@pytest.mark.skipif(sys.version_info < (3, 2), reason="requires python3.2 or higher")
def test_pid_contextdecorator_already_locked():
    @pid.PidFile("testpiddecorator")
    def test_decorator():
        with pytest.raises(pid.PidFileAlreadyLockedError):
            @pid.PidFile("testpiddecorator")
            def test_decorator2():
                pass
            test_decorator2()

    test_decorator()


@pytest.mark.skipif(sys.version_info < (3, 5), reason="requires python3.5 or higher")
@patch("atexit.register", autospec=True)
def test_register_atexit_false(mock_atexit_register):
    with pid.PidFile(register_atexit=False):
        mock_atexit_register.assert_not_called()


@patch("atexit.register", autospec=True)
def test_register_atexit_true(mock_atexit_register):
    with pid.PidFile(register_atexit=True) as pidfile:
        mock_atexit_register.assert_called_once_with(pidfile.close)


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
    os.symlink(victim, pidfile.filename)

    with pytest.raises(pid.PidFileError):
        pidfile.create()

    assert oct(os.stat(victim).st_mode & 0o777) == oct(0o600)
    assert os.path.getsize(victim) == 0


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_stale_pidfile_is_reusable():
    # Guard against adding O_EXCL: taking over a stale pidfile left behind by
    # a crashed run is the core feature of this library.
    piddir = tempfile.mkdtemp()
    filename = os.path.join(piddir, "stale.pid")
    with open(filename, "w") as fh:
        fh.write("99999\n")

    with pid.PidFile(pidname="stale", piddir=piddir) as pidfile:
        assert int(open(pidfile.filename, "r").read().strip()) == os.getpid()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_default_chmod_is_applied():
    # The file is created 0o600 and only widened by the explicit chmod, so
    # the documented default must still end up being applied.
    with pid.PidFile(piddir=tempfile.mkdtemp()) as pidfile:
        assert oct(os.stat(pidfile.filename).st_mode & 0o777) == oct(0o644)


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_symlinked_piddir_still_works():
    # A symlinked piddir is a legitimate configuration and must keep working.
    realdir = tempfile.mkdtemp()
    piddir = os.path.join(tempfile.mkdtemp(), "linkdir")
    os.symlink(realdir, piddir)

    with pid.PidFile(pidname="linked", piddir=piddir) as pidfile:
        assert os.path.isfile(pidfile.filename)
        # realpath both sides, macOS resolves /var to /private/var
        assert os.path.realpath(pidfile.filename) == os.path.realpath(os.path.join(realdir, "linked.pid"))


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_symlinked_intermediate_directory_is_refused():
    # O_NOFOLLOW only guards the last component, so a symlinked directory
    # reached through pidname must be caught by the containment check.
    piddir = tempfile.mkdtemp()
    outside = tempfile.mkdtemp()
    victim = os.path.join(outside, "victim")
    with open(victim, "w") as fh:
        fh.write("99999\n")
    os.chmod(victim, 0o600)
    os.symlink(outside, os.path.join(piddir, "mid"))

    with pytest.raises(pid.PidFileError):
        pid.PidFile(pidname="mid/victim", piddir=piddir).create()

    assert oct(os.stat(victim).st_mode & 0o777) == oct(0o600)
    assert open(victim, "r").read() == "99999\n"


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_piddir_autocreated_in_private_dir_works():
    # Auto-creating a missing piddir must keep working: mkdir() is atomic and
    # fails with EEXIST on a pre-existing symlink, so what we create is ours.
    base = tempfile.mkdtemp()
    os.chmod(base, 0o700)
    piddir = os.path.join(base, "myapp")

    with pid.PidFile(pidname="svc", piddir=piddir) as pidfile:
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
        assert os.path.realpath(pidfile.filename) == os.path.realpath(os.path.join(real, "svc.pid"))


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_parent_traversal_pidname_is_refused():
    # Documented behaviour change: pidname must not escape the pid directory.
    piddir = tempfile.mkdtemp()
    with pytest.raises(pid.PidFileError):
        pid.PidFile(pidname="../escaped", piddir=piddir).create()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_parent_traversal_inside_piddir_works():
    piddir = tempfile.mkdtemp()
    os.mkdir(os.path.join(piddir, "sub"))

    with pid.PidFile(pidname="sub/../svc", piddir=piddir) as pidfile:
        assert os.path.realpath(pidfile.filename) == os.path.realpath(os.path.join(piddir, "svc.pid"))


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_symlink_refusals_are_pidfileerror():
    # All symlink refusals must share one catchable exception type.
    piddir = tempfile.mkdtemp()
    outside = tempfile.mkdtemp()
    victim = os.path.join(outside, "victim")
    with open(victim, "w") as fh:
        fh.write("99999\n")

    cases = []

    os.symlink(victim, os.path.join(piddir, "final.pid"))
    cases.append(dict(pidname="final", piddir=piddir))

    os.symlink(outside, os.path.join(piddir, "mid"))
    cases.append(dict(pidname="mid/victim", piddir=piddir))

    for kwargs in cases:
        with pytest.raises(pid.PidFileError):
            pid.PidFile(**kwargs).create()


@pytest.mark.skipif(sys.platform == "win32", reason="does not run on windows")
def test_pid_symlink_trust_predicate():
    # The foreign-uid branches cannot be exercised end-to-end by a single
    # unprivileged user, so assert the trust decisions directly.
    from pid.base import _symlink_is_trusted

    class FakeStat(object):
        def __init__(self, uid, mode):
            self.st_uid = uid
            self.st_mode = mode

    me = os.geteuid()
    attacker = 65534
    sticky = 0o1777
    world_w = 0o777
    root_owned = 0o755

    # /var/run -> /run style: root owns the link and the parent.
    assert _symlink_is_trusted(FakeStat(0, 0o777), FakeStat(0, root_owned)) is True
    # We own the link, parent is ours: nothing foreign could have planted it.
    assert _symlink_is_trusted(FakeStat(me, 0o777), FakeStat(me, world_w)) is True
    # Attacker owns the link: never trusted, even in a sticky directory.
    assert _symlink_is_trusted(FakeStat(attacker, 0o777), FakeStat(0, sticky)) is False
    # Foreign parent without the sticky bit means the attacker could have
    # created or replaced the entry.
    assert _symlink_is_trusted(FakeStat(me, 0o777), FakeStat(attacker, world_w)) is False
    # Foreign parent with the sticky bit protects our existing entry.
    assert _symlink_is_trusted(FakeStat(me, 0o777), FakeStat(attacker, sticky)) is True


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
