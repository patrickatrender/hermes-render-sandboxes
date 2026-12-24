"""The ``render`` entry in Hermes's terminal backends."""

from __future__ import annotations

import importlib.util

from hermes_sdk.terminal import EnvironmentConnectionError, TerminalEnvironment, TerminalEnvironmentProvider

from .config import Config

PROBE_TASK = "prompt-backend-probe"


class RenderSandboxProvider(TerminalEnvironmentProvider):
    name = "render"
    display_name = "Render Sandbox"
    is_remote = True
    is_container = True
    # The workspace is kept and has network access, so risky commands still ask for approval.
    skip_container_guards = False
    session_isolated_when_nonpersistent = True
    strip_env_keys = frozenset({"RENDER_API_KEY"})
    description = "cloud sandbox that suspends between sessions and keeps files and processes"
    env_description = "a Render Sandbox (remote Linux, no access to the user's local files)"

    def __init__(self, services) -> None:
        self._services = services

    def _missing(self) -> list[str]:
        missing = [n for n in ("RENDER_API_KEY", "RENDER_WORKSPACE_ID") if not self._services.secrets.get(n)]
        if importlib.util.find_spec("render") is None:
            missing.append("the render Python package")
        return missing

    def is_available(self) -> bool:
        return not self._missing()

    def probe(self) -> tuple[str, str]:
        missing = self._missing()
        return ("needs_setup", f"Missing {', '.join(missing)}.") if missing else ("ready", "")

    def doctor_checks(self) -> list[tuple[bool, str, str]]:
        missing = self._missing()
        return [(not missing, "Render Sandbox backend", f"(missing {', '.join(missing)})" if missing else "(configured)")]

    def setup_instructions(self) -> list[str]:
        return [
            "Create an API key: https://dashboard.render.com/settings#api-keys",
            f"Set RENDER_API_KEY and RENDER_WORKSPACE_ID in {self._services.secrets.location()}",
            "Render bills your workspace while a sandbox is running.",
        ]

    def create_environment(self, *, cwd: str, timeout: int, task_id: str = "default", image: str | None = None,
                           container_config: dict[str, object] | None = None, **kwargs: object) -> TerminalEnvironment:
        missing = self._missing()
        if missing:
            raise EnvironmentConnectionError(f"Render Sandbox is missing {', '.join(missing)}.",
                                             retry_hint="Finish the plugin setup, then retry.")
        from render import Render

        from .backend import RenderBackend

        secrets = self._services.secrets
        try:
            config = Config.load(self._services.settings, secrets.get("RENDER_WORKSPACE_ID"), image)
        except ValueError as exc:
            raise EnvironmentConnectionError(f"Invalid render-sandboxes setting: {exc}",
                                             retry_hint="Fix the setting, then retry.") from exc
        persistent = bool((container_config or {}).get("container_persistent", True)) and task_id != PROBE_TASK
        client = Render(token=secrets.get("RENDER_API_KEY"), owner_id=config.workspace_id)
        backend = RenderBackend(client.sandboxes, config, self._services.state,
                                task_id=str(task_id), persistent=persistent)
        try:
            environment = backend.open(cwd=cwd, timeout=timeout, scratch=backend.scratch)
        except BaseException:
            backend.close()
            raise
        # Hermes closes plugin environments after every turn unless this is set, which would stop
        # background processes. The SDK has no public equivalent yet; without it, files still persist.
        environment._persistent = persistent
        return environment
