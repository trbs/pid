from pid import PidFile, PidFileConfig
from pid.decorator import pidfile


config: PidFileConfig = PidFileConfig(pidname="typing-smoke")
pid_file: PidFile = PidFile(pidname="typing-smoke", lazy=True)

with pid_file:
    current_pid: int | None = pid_file.pid


@pidfile()
def typed_worker(value: int) -> str:
    return str(value)


result: str = typed_worker(42)
