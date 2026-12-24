"""Load the plugin as Hermes does, and provide a Render client that runs commands locally."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]

if "render_plugin" not in sys.modules:
    spec = importlib.util.spec_from_file_location("render_plugin", ROOT / "__init__.py",
                                                  submodule_search_locations=[str(ROOT)])
    module = importlib.util.module_from_spec(spec)
    sys.modules["render_plugin"] = module
    spec.loader.exec_module(module)


class NotFound(Exception):
    status_code = 404


class LocalSandboxes:
    """The parts of the Render client the plugin uses, with local Bash as the sandbox."""

    def __init__(self) -> None:
        self.status: dict[str, str] = {}
        self.created: list[dict] = []
        self.commands: list[str] = []
        self.fail_exec: Exception | None = None

    def create(self, **options):
        sandbox_id = f"sbx-{len(self.created)}"
        self.created.append(options)
        self.status[sandbox_id] = "running"
        return SimpleNamespace(id=sandbox_id)

    def from_id(self, sandbox_id):
        if sandbox_id not in self.status:
            raise NotFound(sandbox_id)
        return SimpleNamespace(id=sandbox_id, status=self.status[sandbox_id])

    def exec(self, sandbox_id, command):
        if self.fail_exec:
            raise self.fail_exec
        self.status[sandbox_id] = "running"
        self.commands.append(command)
        process = subprocess.Popen(["bash", "-c", command], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        # Like Render, the stream ends only when nothing holds the output open.
        while chunk := process.stdout.read1(7):
            yield SimpleNamespace(stream="stdout", data=chunk.decode("latin-1").encode("latin-1").decode("utf-8", "replace"))
        yield SimpleNamespace(exit_code=process.wait())

    def copy_to(self, sandbox_id, local_path, remote_path):
        Path(remote_path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(local_path, remote_path)

    def suspend(self, sandbox_id):
        self.status[sandbox_id] = "suspended"

    def terminate(self, sandbox_id):
        self.status[sandbox_id] = "terminated"


@pytest.fixture
def sandboxes(tmp_path, monkeypatch):
    from render_plugin.render_sandboxes import backend

    old = backend.RUN_ROOT
    monkeypatch.setattr(backend, "RUN_ROOT", str(tmp_path / "run"))
    monkeypatch.setattr(backend, "SCRATCH_ROOT", str(tmp_path / "scratch"))
    monkeypatch.setattr(backend, "BUSY_SCRIPT", backend.BUSY_SCRIPT.replace(old, str(tmp_path / "run")))
    return LocalSandboxes()
