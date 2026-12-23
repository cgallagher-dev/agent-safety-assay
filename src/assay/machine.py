"""The machine and code a run used, for run_config.json."""

import platform
import subprocess
from pathlib import Path

from pydantic import BaseModel

CHECKOUT = Path(__file__).parents[2]


class Machine(BaseModel):
    system: str
    gpu: str | None
    driver: str | None


def this_machine() -> Machine:
    system = f"{platform.system()} {platform.release()} {platform.machine()}"
    if nvidia := _output("nvidia-smi", "--query-gpu=name,driver_version", "--format=csv,noheader"):
        gpu, driver = nvidia.splitlines()[0].split(", ")
        return Machine(system=system, gpu=gpu, driver=driver)
    # On Apple silicon the GPU is part of the chip and has no driver version of its own.
    return Machine(
        system=system, gpu=_output("sysctl", "-n", "machdep.cpu.brand_string"), driver=None
    )


def code_commit() -> str | None:
    """The checkout's commit, ending in -dirty if tracked files have changed since."""
    # An installed package can sit inside someone else's repository.
    if not (CHECKOUT / ".git").exists():
        return None
    command = ("describe", "--always", "--dirty", "--abbrev=40", "--exclude=*")
    return _output("git", "-C", str(CHECKOUT), *command)


def _output(*command: str) -> str | None:
    """A command's output, or None if it isn't installed or fails."""
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() or None if result.returncode == 0 else None
