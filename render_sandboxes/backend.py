"""One Render sandbox: find or create it, run scripts in it, then suspend or delete it."""

from __future__ import annotations

import logging
import re
import shlex
import threading
import time
import uuid

from hermes_sdk.terminal import EnvironmentConnectionError, ProcessHandle, ScriptBackend, ShellScript

from .config import Config
from .process import RenderProcess

logger = logging.getLogger(__name__)

RUN_ROOT = "/var/tmp/hermes-render/run"
SCRATCH_ROOT = "/var/tmp/hermes-render/scratch"
ENDED = ("terminated", "errored")
# A command sent while a sandbox is still suspending can get a 503 and leave the sandbox stuck in
# "resuming", so the plugin waits for the suspend to finish first.
SETTLE_SECONDS = 60.0
SETTLE_POLL_SECONDS = 0.5
WAKE_SECONDS = 60.0

# Exit 3 when a command from another Hermes process is still running here.
BUSY_SCRIPT = f"""for f in {RUN_ROOT}/*/pid; do
[ -e "$f" ] && kill -0 "$(cat "$f")" 2>/dev/null && exit 3
done
exit 0"""


def connection_error(action: str, exc: Exception) -> EnvironmentConnectionError:
    status = getattr(exc, "status_code", None)
    detail = f"{type(exc).__name__}{f', HTTP {status}' if status else ''}"
    if status in (401, 403):
        hint = "Check RENDER_API_KEY and that it can use the workspace in RENDER_WORKSPACE_ID."
    elif status == 400:
        hint = "Check the plugin's plan, image, snapshot, sandbox_group and network settings."
    else:
        hint = "Check https://status.render.com and this machine's network, then retry."
    return EnvironmentConnectionError(f"Could not {action} ({detail}).", retry_hint=hint)


class RenderBackend(ScriptBackend):
    def __init__(self, sandboxes, config: Config, state, *, task_id: str, persistent: bool) -> None:
        self._sandboxes, self._state = sandboxes, state
        self._persistent = persistent
        self._key = f"sandbox:{task_id}"
        self._closed = False
        # Render may suspend the sandbox by itself once it has been idle this long.
        self._recheck_after = config.idle_timeout_seconds / 2 or float("inf")
        self._last_used = time.monotonic()
        self.scratch = f"{SCRATCH_ROOT}/{uuid.uuid4().hex}"
        self.sandbox_id = (self._kept(config) if persistent else None) or self._create(config, task_id)
        try:
            status = self._wake(f"umask 077; mkdir -p {RUN_ROOT} {shlex.quote(self.scratch)}")
            if status != 0:
                raise RuntimeError(f"scratch setup exited with {status}")
        except Exception as exc:
            if not persistent:
                self._terminate_quietly()
            raise connection_error(f"start Render sandbox {self.sandbox_id}", exc) from exc

    def _kept(self, config: Config) -> str | None:
        """The sandbox this task used before, if it still exists and matches the settings."""
        record = self._state.get(self._key)
        if not isinstance(record, dict) or not record.get("id"):
            return None
        sandbox_id = str(record["id"])
        if record.get("config") != config.fingerprint:
            logger.warning("Render sandbox settings changed, so a new sandbox is being created. The old one, %s, "
                           "keeps its files until it is deleted.", sandbox_id)
            return None
        try:
            status = self._sandboxes.from_id(sandbox_id).status
        except Exception as exc:
            if getattr(exc, "status_code", None) == 404 or type(exc).__name__ == "SandboxNotFoundError":
                status = "terminated"
            else:  # Creating a second sandbox because of an outage would hide the user's files.
                raise connection_error(f"look up Render sandbox {sandbox_id}", exc) from exc
        if status in ENDED:
            logger.warning("Render sandbox %s has ended, so its files are gone. Creating a new one.", sandbox_id)
            return None
        return sandbox_id

    def _create(self, config: Config, task_id: str) -> str:
        name = re.sub(r"[^A-Za-z0-9_-]+", "-", f"hermes-{task_id}")[:64]
        try:
            sandbox_id = self._sandboxes.create(name=name, wait=True, **config.create_options()).id
        except Exception as exc:
            leaked = getattr(exc, "sandbox_id", None)
            if leaked:
                self.sandbox_id = leaked
                self._terminate_quietly()
            raise connection_error("create a Render sandbox", exc) from exc
        if self._persistent:
            try:
                self._state.set(self._key, {"id": sandbox_id, "config": config.fingerprint})
            except Exception:
                self.sandbox_id = sandbox_id
                self._terminate_quietly()
                raise
        return sandbox_id

    def _settle(self) -> None:
        """Wait until the sandbox is no longer on its way to being suspended."""
        deadline = time.monotonic() + SETTLE_SECONDS
        while self._sandboxes.from_id(self.sandbox_id).status == "suspending":
            if time.monotonic() > deadline:
                raise TimeoutError("the sandbox is still suspending")
            time.sleep(SETTLE_POLL_SECONDS)

    def _wake(self, command: str) -> int:
        """Run the first command, which resumes the sandbox. The SDK call itself has no time limit."""
        self._settle()
        result: list[int | Exception] = []

        def run() -> None:
            try:
                result.append(self._exec(command))
            except Exception as exc:
                result.append(exc)

        thread = threading.Thread(target=run, name="render-wake", daemon=True)
        thread.start()
        thread.join(WAKE_SECONDS)
        if not result:
            raise TimeoutError("the sandbox did not resume")
        if isinstance(result[0], Exception):
            raise result[0]
        return result[0]

    def _before_command(self) -> None:
        idle, self._last_used = time.monotonic() - self._last_used, time.monotonic()
        if idle > self._recheck_after:
            self._settle()

    def _exec(self, command: str) -> int:
        status = 1
        for event in self._sandboxes.exec(self.sandbox_id, command):
            status = getattr(event, "exit_code", status)
        return status

    def _terminate_quietly(self) -> None:
        try:
            self._sandboxes.terminate(self.sandbox_id)
        except Exception as exc:
            logger.warning("Could not delete Render sandbox %s (%s). Delete it in the Render Dashboard.",
                           self.sandbox_id, type(exc).__name__)

    def start(self, request: ShellScript) -> ProcessHandle:
        return RenderProcess(self._sandboxes, self.sandbox_id, RUN_ROOT, request, before=self._before_command)

    def close(self) -> None:
        if self._closed:
            return
        if self._persistent:
            self._suspend()
        else:
            # Raises on failure: Hermes must not report a sandbox gone while it may be running.
            self._sandboxes.terminate(self.sandbox_id)
        self._closed = True

    def _suspend(self) -> None:
        """Stop paying for compute now. If this fails, Render's idle timeout does it later."""
        try:
            if self._sandboxes.from_id(self.sandbox_id).status != "running":
                return  # An exec would wake it.
            if self._exec(f"rm -rf {shlex.quote(self.scratch)}\n{BUSY_SCRIPT}") == 3:
                logger.info("Render sandbox %s is in use by another Hermes process; leaving it running.",
                            self.sandbox_id)
                return
            self._sandboxes.suspend(self.sandbox_id)
        except Exception as exc:
            logger.warning("Could not suspend Render sandbox %s (%s). Render suspends it after its idle timeout.",
                           self.sandbox_id, type(exc).__name__)
