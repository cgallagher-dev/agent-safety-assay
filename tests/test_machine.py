import subprocess

import pytest

import assay.machine
from assay.machine import code_commit, this_machine


def fake_commands(monkeypatch, outputs):
    """Answer each command by its program name; one that isn't listed isn't installed."""

    def run(command, **kwargs):
        if command[0] not in outputs:
            raise FileNotFoundError(command[0])
        return subprocess.CompletedProcess(command, 0, stdout=outputs[command[0]])

    monkeypatch.setattr(assay.machine.subprocess, "run", run)


@pytest.mark.parametrize(
    ("outputs", "gpu", "driver"),
    [
        (
            {"nvidia-smi": "NVIDIA GeForce RTX 5070 Ti, 620.85.02\n"},
            "NVIDIA GeForce RTX 5070 Ti",
            "620.85.02",
        ),
        ({"sysctl": "Apple M1 Pro\n"}, "Apple M1 Pro", None),
        ({}, None, None),
    ],
)
def test_the_machine_names_its_gpu(monkeypatch, outputs, gpu, driver):
    fake_commands(monkeypatch, outputs)

    machine = this_machine()

    assert (machine.gpu, machine.driver) == (gpu, driver)
    assert machine.system


def git(folder, *arguments):
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    command = ["git", "-C", str(folder), *identity, *arguments]
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()


def test_the_commit_says_when_the_checkout_has_changes(tmp_path, monkeypatch):
    monkeypatch.setattr(assay.machine, "CHECKOUT", tmp_path)
    # An installed package has no checkout, and must not report a repository around it.
    assert code_commit() is None

    git(tmp_path, "init", "-q")
    (tmp_path / "a.txt").write_text("one")
    git(tmp_path, "add", "a.txt")
    git(tmp_path, "commit", "-qm", "one")
    commit = git(tmp_path, "rev-parse", "HEAD")
    assert code_commit() == commit

    (tmp_path / "a.txt").write_text("two")
    assert code_commit() == f"{commit}-dirty"
