import subprocess
import time

import pytest
from hermes_sdk.terminal import EnvironmentConnectionError, ShellScript
from hermes_sdk.testing import FakeServices
from render_plugin.render_sandboxes.backend import RenderBackend
from render_plugin.render_sandboxes.config import Config
from render_plugin.render_sandboxes.provider import RenderSandboxProvider

CONFIG = Config("tea-1")


@pytest.fixture
def state():
    return FakeServices().state


def make(sandboxes, state, config=CONFIG, persistent=True, task_id="chat"):
    return RenderBackend(sandboxes, config, state, task_id=task_id, persistent=persistent)


def test_kept_sandbox_is_suspended_then_reused(sandboxes, state):
    first = make(sandboxes, state)
    first.close()
    first.close()
    assert sandboxes.status[first.sandbox_id] == "suspended"
    assert make(sandboxes, state).sandbox_id == first.sandbox_id
    assert make(sandboxes, state, task_id="other").sandbox_id != first.sandbox_id


def test_temporary_sandbox_is_deleted(sandboxes, state):
    backend = make(sandboxes, state, persistent=False)
    backend.close()
    assert sandboxes.status[backend.sandbox_id] == "terminated"
    assert state.get("sandbox:chat") is None


def test_ended_sandbox_or_changed_settings_create_a_new_one(sandboxes, state):
    first = make(sandboxes, state)
    sandboxes.status[first.sandbox_id] = "terminated"
    second = make(sandboxes, state)
    third = make(sandboxes, state, Config("tea-1", network_policy="deny-all"))
    assert len({first.sandbox_id, second.sandbox_id, third.sandbox_id}) == 3
    assert sandboxes.status[second.sandbox_id] == "running"


def test_outage_does_not_replace_the_workspace(sandboxes, state, monkeypatch):
    make(sandboxes, state).close()

    def down(sandbox_id):
        raise OSError("down")

    monkeypatch.setattr(sandboxes, "from_id", down)
    with pytest.raises(EnvironmentConnectionError):
        make(sandboxes, state)
    assert len(sandboxes.created) == 1


def test_sandbox_in_use_elsewhere_is_left_running(sandboxes, state, tmp_path):
    backend = make(sandboxes, state)
    other = subprocess.Popen(["sleep", "30"])
    try:
        (tmp_path / "run" / "other").mkdir()
        (tmp_path / "run" / "other" / "pid").write_text(str(other.pid))
        backend.close()
        assert sandboxes.status[backend.sandbox_id] == "running"
    finally:
        other.kill()
        other.wait()


def test_failed_delete_is_reported(sandboxes, state, monkeypatch):
    backend = make(sandboxes, state, persistent=False)

    def fail(sandbox_id):
        raise OSError("down")

    monkeypatch.setattr(sandboxes, "terminate", fail)
    with pytest.raises(OSError):
        backend.close()


def test_hermes_shell_keeps_cwd_and_exports(sandboxes, state, tmp_path):
    backend = make(sandboxes, state)
    shell = backend.open(cwd=str(tmp_path), timeout=15, scratch=backend.scratch)
    try:
        assert shell.execute("mkdir work; cd work; export COLOR=blue")["returncode"] == 0
        reply = shell.execute('read -r x; echo "$x:$COLOR:$PWD"', stdin_data="in\n")
        assert reply["output"].strip() == f"in:blue:{tmp_path}/work"
        assert shell.execute("sleep 30", timeout=1)["returncode"] == 124
        assert shell.execute("echo still here")["output"].strip() == "still here"
    finally:
        shell.cleanup()


def test_settings():
    services = FakeServices(settings={"allowed_domains": ["pypi.org"], "snapshot": "base", "lifetime_seconds": 0})
    options = Config.load(services.settings, "tea-1").create_options()
    assert options["snapshot_name"] == "base" and options["timeout_seconds"] == 0
    assert options["network_policy"].type == "allow-list"
    assert Config.load(services.settings, "tea-1", "custom").create_options()["image"] == "custom"
    with pytest.raises(ValueError):
        Config("tea-1", image="a", snapshot="b")
    with pytest.raises(ValueError):
        Config("tea-1", network_policy="open")


def test_provider_reports_missing_setup():
    provider = RenderSandboxProvider(FakeServices(secrets={"RENDER_API_KEY": "k"}))
    assert not provider.is_available()
    assert provider.probe() == ("needs_setup", "Missing RENDER_WORKSPACE_ID.")
    assert "RENDER_API_KEY" in provider.strip_env_keys


@pytest.mark.parametrize("keep", [True, False])
def test_exports_carry_over_whether_or_not_the_sandbox_is_kept(sandboxes, monkeypatch, tmp_path, keep):
    import render

    monkeypatch.setattr(render, "Render", lambda **options: type("Client", (), {"sandboxes": sandboxes})())
    services = FakeServices(secrets={"RENDER_API_KEY": "k", "RENDER_WORKSPACE_ID": "tea-1"})
    env = RenderSandboxProvider(services).create_environment(
        cwd=str(tmp_path), timeout=15, task_id="chat", container_config={"container_persistent": keep})
    try:
        env.execute("export COLOR=blue")
        assert env.execute('echo "$COLOR"')["output"].strip() == "blue"
    finally:
        env.cleanup()
    assert sandboxes.status["sbx-0"] == ("suspended" if keep else "terminated")



def suspending_twice(sandboxes, monkeypatch):
    """Report "suspending" two times, and fail any command sent before that has ended."""
    monkeypatch.setattr("render_plugin.render_sandboxes.backend.SETTLE_POLL_SECONDS", 0)
    look, run, left = sandboxes.from_id, sandboxes.exec, [1, 1, 1]

    def from_id(sandbox_id):
        sandbox = look(sandbox_id)
        if left:
            left.pop()
            sandbox.status = "suspending" if left else "suspended"
        return sandbox

    def strict_exec(sandbox_id, command):
        assert not left, "command sent while suspending"
        return run(sandbox_id, command)

    monkeypatch.setattr(sandboxes, "from_id", from_id)
    monkeypatch.setattr(sandboxes, "exec", strict_exec)


def test_reopening_waits_for_the_suspend_to_finish(sandboxes, state, monkeypatch):
    first = make(sandboxes, state)
    first.close()
    suspending_twice(sandboxes, monkeypatch)
    assert make(sandboxes, state).sandbox_id == first.sandbox_id


def test_command_after_idling_waits_for_the_suspend_to_finish(sandboxes, state, monkeypatch):
    backend = make(sandboxes, state)
    suspending_twice(sandboxes, monkeypatch)
    backend._last_used -= 1000
    process = backend.start(ShellScript("echo ok", False, 10, None))
    assert process.stdout.read() == "ok\n" and process.wait(5) == 0


def test_stuck_resume_is_reported(sandboxes, state, monkeypatch):
    monkeypatch.setattr("render_plugin.render_sandboxes.backend.WAKE_SECONDS", 0.2)
    monkeypatch.setattr(sandboxes, "exec", lambda *_: time.sleep(2) or iter(()))
    with pytest.raises(EnvironmentConnectionError, match="TimeoutError"):
        make(sandboxes, state)
