from collections.abc import Callable
from functools import wraps
from typing import Any, ParamSpec, TypeVar

from . import PidFile

P = ParamSpec("P")
R = TypeVar("R")


def pidfile(*pid_args: Any, **pid_kwargs: Any) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """Pid file decorator. Wraps a function in a `PidFile` context manager, so that the
    pid file is created when the function is entered and removed when it exits.

    The decorator must be called, with or without arguments::

        @pidfile()
        def worker(): ...

        @pidfile(pidname="worker", piddir="/tmp")
        def worker(): ...

        @pidfile("worker", force_tmpdir=True)
        def worker(): ...
    """
    if pid_args and callable(pid_args[0]):
        raise TypeError("pidfile decorator must be called with parentheses, like: @pidfile()")

    def decorator(func: Callable[P, R]) -> Callable[P, R]:
        @wraps(func)
        def wrapper(*call_args: P.args, **call_kwargs: P.kwargs) -> R:
            with PidFile(*pid_args, **pid_kwargs):
                return func(*call_args, **call_kwargs)

        return wrapper

    return decorator
