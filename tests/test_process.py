import time

import pytest
from hermes_sdk.terminal import EnvironmentConnectionError, ShellScript
from render_plugin.render_sandboxes.process import MarkerFilter, RenderProcess


def run(sandboxes, tmp_path, script, stdin=None, login=False):
    return RenderProcess(sandboxes, "sbx-0", str(tmp_path / "run"), ShellScript(script, login, 30, stdin))


def test_output_status_and_stdin(sandboxes, tmp_path):
    process = run(sandboxes, tmp_path, 'read -r x; echo "got $x"; echo err >&2; exit 7', "a 'b' $c\n")
    assert process.stdout.read() == "got a 'b' $c\nerr\n"
    assert process.wait(5) == process.returncode == 7
    assert not list((tmp_path / "run").iterdir())


def test_background_child_does_not_hold_the_command_open(sandboxes, tmp_path):
    started = time.monotonic()
    process = run(sandboxes, tmp_path, "sleep 8 & echo ready")
    assert process.stdout.read() == "ready\n"
    assert process.wait(5) == 0
    assert time.monotonic() - started < 4


def test_large_script_is_uploaded(sandboxes, tmp_path):
    process = run(sandboxes, tmp_path, "wc -c", "x" * 300_000)
    assert process.stdout.read().strip() == "300000"
    assert process.wait(5) == 0
    assert all(len(command) < 128 * 1024 for command in sandboxes.commands)


def test_kill_stops_children(sandboxes, tmp_path):
    ticks = tmp_path / "ticks"
    process = run(sandboxes, tmp_path, f"(while :; do echo x >> {ticks}; sleep 0.1; done) & wait")
    while not ticks.exists():
        time.sleep(0.05)
    process.kill()
    assert process.wait(5) != 0
    size = ticks.stat().st_size
    time.sleep(0.5)
    assert ticks.stat().st_size == size


def test_kill_with_unread_output_finishes(sandboxes, tmp_path):
    process = run(sandboxes, tmp_path, "yes")
    time.sleep(0.5)
    process.kill()
    assert process.wait(5) != 0


def test_lost_connection_is_not_reported_as_an_exit_status(sandboxes, tmp_path):
    sandboxes.fail_exec = OSError("https://secret.example")
    process = run(sandboxes, tmp_path, "true")
    with pytest.raises(EnvironmentConnectionError) as raised:
        process.wait(5)
    assert "secret" not in str(raised.value)


@pytest.mark.parametrize("size", [1, 2, 5, 100])
def test_marker_split_anywhere(size):
    text = "no newline __mar __mark" + "__marker:" + "12\n" + "late"
    output, seen = MarkerFilter("__marker:"), ""
    for at in range(0, len(text), size):
        seen += output.feed(text[at:at + size])
        if output.returncode is not None:
            break
    assert (seen, output.returncode) == ("no newline __mar __mark", 12)
