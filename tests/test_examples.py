"""Smoke tests for the runnable scripts in ``examples/``.

Every example is executed in a subprocess and must exit cleanly. This keeps the
examples from rotting as the API evolves, since CI runs them along with the
rest of the suite.
"""

import pathlib
import subprocess
import sys

import pytest

EXAMPLES_DIR = pathlib.Path(__file__).resolve().parent.parent / "examples"
EXAMPLES = sorted(p.name for p in EXAMPLES_DIR.glob("*.py"))


@pytest.mark.parametrize("example", EXAMPLES)
def test_example_runs_cleanly(example: str) -> None:
    result = subprocess.run(
        [sys.executable, str(EXAMPLES_DIR / example)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, (
        f"examples/{example} exited with {result.returncode}\n"
        f"--- stdout ---\n{result.stdout}\n"
        f"--- stderr ---\n{result.stderr}"
    )
    assert result.stdout, f"examples/{example} produced no output"


def test_examples_are_discovered() -> None:
    # Guards against the glob silently matching nothing, which would make the
    # parametrized test above vacuously pass.
    assert EXAMPLES == ["basic.py", "config.py", "decorator.py"]
