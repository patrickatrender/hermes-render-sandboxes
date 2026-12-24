"""Runs against real, billed Render sandboxes: RENDER_API_KEY=... RENDER_WORKSPACE_ID=... pytest -m live"""

import os
import time
import uuid

import pytest
from hermes_sdk.testing import FakeServices
from render_plugin.render_sandboxes.provider import RenderSandboxProvider

KEYS = ("RENDER_API_KEY", "RENDER_WORKSPACE_ID")
pytestmark = [pytest.mark.live, pytest.mark.skipif(not all(map(os.getenv, KEYS)), reason="needs Render credentials")]


@pytest.fixture
def services():
    services = FakeServices(secrets={key: os.environ[key] for key in KEYS}, settings={"lifetime_seconds": 900})
    yield services


def open_env(services, task_id, persistent):
    return RenderSandboxProvider(services).create_environment(
        cwd="/root", timeout=60, task_id=task_id, container_config={"container_persistent": persistent})


def test_commands(services):
    env = open_env(services, f"live-{uuid.uuid4().hex[:8]}", False)
    try:
        env.execute("mkdir -p work; cd work; export COLOR=blue")
        assert env.execute('echo "$COLOR:$PWD"')["output"].strip() == "blue:/root/work"
        assert env.execute("exit 3")["returncode"] == 3
        assert env.execute("wc -c", stdin_data="é" * 200_000)["output"].strip() == "400000"
        assert env.execute("seq 200000 | md5sum; seq 200000")["output"].count("\n") >= 200_000
        started = time.monotonic()
        assert "ready" in env.execute("sleep 40 & echo ready")["output"]
        assert time.monotonic() - started < 10
        assert env.execute("sleep 77", timeout=2)["returncode"] == 124
        assert env.execute("pgrep -fx 'sleep 77'")["returncode"] == 1
        assert "RENDER_API_KEY" not in env.execute("env")["output"]
    finally:
        env.cleanup()


def test_files_and_processes_survive_suspend(services):
    task = f"live-{uuid.uuid4().hex[:8]}"
    env = open_env(services, task, True)
    backend = env._backend
    try:
        env.execute("echo kept > note; setsid nohup sleep 9999 >/dev/null 2>&1 &")
        env.cleanup()
        # Straight away, while Render may still be suspending it.
        env = open_env(services, task, True)
        assert env._backend.sandbox_id == backend.sandbox_id
        assert env.execute("cat note; pgrep -fx 'sleep 9999' | wc -l")["output"].split() == ["kept", "1"]
        env.cleanup()
        deadline = time.monotonic() + 40
        while (status := backend._sandboxes.from_id(backend.sandbox_id).status) != "suspended":
            assert time.monotonic() < deadline, status
            time.sleep(1)
        env = open_env(services, task, True)
        assert env.execute("cat note")["output"].strip() == "kept"
    finally:
        backend._sandboxes.terminate(backend.sandbox_id)
