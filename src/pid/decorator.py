import types
from functools import wraps
from typing import Any, Callable
from . import PidFile


def pidfile(*pid_args: Any, **pid_kwargs: Any) -> Callable[[Callable], Callable]:
    if len(pid_args) > 0:
        assert not isinstance(pid_args[0], types.FunctionType), "pidfile decorator must be called with parentheses, like: @pidfile()"

    def wrapper(func: Callable) -> Callable:
        @wraps(func)
        def decorator(*func_args: Any, **func_kwargs: Any) -> Any:
            with PidFile(*pid_args, **pid_kwargs):
                return func(*func_args, **func_kwargs)
        return decorator
    return wrapper
