"""Run one Bash script through Render's exec stream as a process Hermes can poll, read and kill.

Render ends an exec stream only when every process holding its output has exited, so
``server &`` would keep a finished command open. The launcher therefore prints a random
marker with the exit status once the shell itself exits, and the reader stops there.
"""

from __future__ import annotations

import base64
import logging
import os
import select
import shlex
import subprocess
import tempfile
import threading
import uuid

from hermes_sdk.terminal import EnvironmentConnectionError, ShellScript

logger = logging.getLogger(__name__)

# Render passes the command as one argv word, which Linux limits to 128 KiB.
INLINE_LIMIT = 90_000
KILL_WAIT_SECONDS = 5.0

# TERM first so programs can clean up, then KILL whatever is left in the group. The stop file
# covers a kill that arrives before the launcher has recorded its PID.
KILL_SCRIPT = """d={dir}
mkdir -p "$d" && : > "$d/stop"
p=$(cat "$d/pid" 2>/dev/null) || exit 0
[ -n "$p" ] || exit 0
kill -TERM -- "-$p" 2>/dev/null || exit 0
for _ in 1 2 3 4 5 6 7 8 9 10; do kill -0 -- "-$p" 2>/dev/null || exit 0; sleep 0.1; done
kill -KILL -- "-$p" 2>/dev/null
exit 0"""


def launcher(directory: str, marker: str, login: bool, script: bytes | None, stdin: bytes | None) -> str:
    """The remote command. ``None`` for *script* or *stdin* means that file was already uploaded."""
    lines = [f"d={shlex.quote(directory)}", 'umask_was=$(umask); umask 077; mkdir -p "$d" || exit 125']
    for name, data in (("script", script), ("stdin", stdin)):
        if data is not None:
            encoded = base64.b64encode(data).decode()
            lines.append(f"printf %s {shlex.quote(encoded)} | base64 -d > \"$d/{name}\" || exit 125")
    lines += [
        'umask "$umask_was"',
        'if [ -e "$d/stop" ]; then rc=130; else',
        # setsid makes the shell a group leader, so a kill reaches everything it started.
        f'setsid bash {"-l " if login else ""}"$d/script" < "$d/stdin" 2>&1 &',
        'p=$!; echo "$p" > "$d/pid"',
        '[ -e "$d/stop" ] && { sleep 0.1; kill -KILL -- "-$p" 2>/dev/null; }',
        'wait "$p" 2>/dev/null; rc=$?',
        "fi",
        'rm -rf "$d"',
        f"printf '%s%s\\n' {marker} \"$rc\"",
    ]
    return "\n".join(lines)


class MarkerFilter:
    """Pass output through until the marker, holding back only text that could be its start."""

    def __init__(self, marker: str) -> None:
        self._marker = marker
        self._held = ""
        self.returncode: int | None = None

    def feed(self, data: str) -> str:
        self._held += data
        at = self._held.find(self._marker)
        if at >= 0:
            status, newline, _ = self._held[at + len(self._marker):].partition("\n")
            if newline:
                self.returncode = int(status)
                text, self._held = self._held[:at], ""
                return text
            keep = len(self._held) - at
        else:
            longest = min(len(self._held), len(self._marker) - 1)
            keep = next((n for n in range(longest, 0, -1) if self._marker.startswith(self._held[-n:])), 0)
        cut = len(self._held) - keep
        text, self._held = self._held[:cut], self._held[cut:]
        return text

    def flush(self) -> str:
        text, self._held = self._held, ""
        return text


class RenderProcess:
    """Hermes's ``ProcessHandle`` for one script in a sandbox."""

    def __init__(self, sandboxes, sandbox_id: str, run_root: str, request: ShellScript, before=None) -> None:
        self._sandboxes, self._sandbox_id = sandboxes, sandbox_id
        self._before = before
        self._directory = f"{run_root}/{uuid.uuid4().hex}"
        self._marker = f"__render_exit_{uuid.uuid4().hex}:"
        self._done = threading.Event()
        self._killed = threading.Event()
        self._kill_lock = threading.Lock()
        self._error: EnvironmentConnectionError | None = None
        self._returncode: int | None = None
        self._abandoned = False  # Nobody reads stdout any more, so output is dropped.
        read_fd, self._write_fd = os.pipe()
        os.set_blocking(self._write_fd, False)
        self.stdout = os.fdopen(read_fd, "r", encoding="utf-8", errors="replace")
        threading.Thread(target=self._run, args=(request,), name="render-exec", daemon=True).start()

    def _command(self, request: ShellScript) -> str:
        script = request.script.encode("utf-8", "surrogateescape")
        stdin = (request.stdin or "").encode("utf-8", "surrogateescape")
        if (len(script) + len(stdin)) * 4 / 3 <= INLINE_LIMIT:
            return launcher(self._directory, self._marker, request.login, script, stdin)
        with tempfile.TemporaryDirectory(prefix="hermes-render-") as staging:
            for name, data in (("script", script), ("stdin", stdin)):
                path = os.path.join(staging, name)
                with open(path, "wb") as file:
                    file.write(data)
                self._sandboxes.copy_to(self._sandbox_id, path, f"{self._directory}/{name}")
        return launcher(self._directory, self._marker, request.login, None, None)

    def _run(self, request: ShellScript) -> None:
        output = MarkerFilter(self._marker)
        try:
            if self._before:
                self._before()
            events = self._sandboxes.exec(self._sandbox_id, self._command(request))
            try:
                for event in events:
                    if hasattr(event, "exit_code"):
                        self._write(output.flush())
                        # No marker: the launcher failed or something killed it.
                        self._returncode = event.exit_code or 1
                        break
                    self._write(output.feed(event.data))
                    if output.returncode is not None:
                        self._returncode = output.returncode
                        break
            finally:
                close = getattr(events, "close", None)
                if close:
                    close()
            if self._returncode is None:
                raise RuntimeError("exec stream ended without an exit status")
        except Exception as exc:
            # SDK messages can include request details, so only the type reaches the agent.
            logger.debug("Render exec failed", exc_info=True)
            self._error = EnvironmentConnectionError(
                f"Lost the connection to Render sandbox {self._sandbox_id} ({type(exc).__name__}). "
                "The command may still have run.",
                retry_hint="Check what the command changed before running it again.",
            )
        finally:
            os.close(self._write_fd)
            self._done.set()

    def _write(self, text: str) -> None:
        data = memoryview(text.encode("utf-8", "replace"))
        while data and not self._abandoned:
            # Hermes stops reading after a kill; without this check the thread would wait forever.
            _, ready, _ = select.select([], [self._write_fd], [], 0.5)
            if ready:
                try:
                    data = data[os.write(self._write_fd, data):]
                except BlockingIOError:
                    continue
                except BrokenPipeError:
                    self._abandoned = True
            elif self._killed.is_set():
                self._abandoned = True

    @property
    def returncode(self) -> int | None:
        return self._returncode if self._done.is_set() else None

    def poll(self) -> int | None:
        if not self._done.is_set():
            return None
        if self._error is not None and not self._killed.is_set():
            raise self._error
        return self._returncode if self._returncode is not None else 130

    def wait(self, timeout: float | None = None) -> int:
        if not self._done.wait(timeout):
            raise subprocess.TimeoutExpired("Render sandbox command", timeout or 0)
        status = self.poll()
        assert status is not None
        return status

    def kill(self) -> None:
        with self._kill_lock:
            if self._done.is_set() or self._killed.is_set():
                return
            self._killed.set()
        killer = threading.Thread(target=self._kill_remote, name="render-kill", daemon=True)
        killer.start()
        killer.join(KILL_WAIT_SECONDS)

    def _kill_remote(self) -> None:
        try:
            for _ in self._sandboxes.exec(self._sandbox_id, KILL_SCRIPT.format(dir=shlex.quote(self._directory))):
                pass
        except Exception as exc:
            logger.warning("Could not stop a command in Render sandbox %s (%s); it may still be running.",
                           self._sandbox_id, type(exc).__name__)
