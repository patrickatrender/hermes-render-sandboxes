# Render Sandboxes for Hermes Agent

Adds `render` as a terminal backend for [Hermes Agent](https://github.com/NousResearch/hermes-agent). Hermes's terminal, file and code tools then run in a [Render](https://render.com) sandbox instead of on your machine.

Files and running processes survive between turns. When a session ends, the plugin suspends the sandbox, and the next session resumes it.

## Set up

You need Hermes 1.0.6 or later on Linux or macOS, and a Render workspace that can create sandboxes. Render bills that workspace for sandbox use.

```sh
hermes plugins install patrickatrender/hermes-render-sandboxes
hermes plugins enable render-sandboxes
hermes config set terminal.backend render
```

Set these in Hermes's `.env` file:

| Variable | Value |
| --- | --- |
| `RENDER_API_KEY` | A [Render API key](https://dashboard.render.com/settings#api-keys). It stays on your machine and is not sent into the sandbox. |
| `RENDER_WORKSPACE_ID` | The workspace that owns the sandboxes, such as `tea-abc123`. |

## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `plan` | `1c-2g` | Sandbox size. |
| `sandbox_group` | workspace default | Sandbox group ID (`sbg-...`). |
| `image` | Render's base image | Image imported into the sandbox group. |
| `snapshot` | none | Snapshot name or ID to start from. Can't be combined with `image`. |
| `network_policy` | workspace default | `allow-all` or `deny-all`. |
| `allowed_domains` | none | Allow outbound traffic to these domains only. |
| `idle_timeout_seconds` | `900` | Render suspends the sandbox after this many idle seconds. |
| `lifetime_seconds` | `604800` (7 days) | Render deletes the sandbox and its files this long after creation. `0` means never. |

To delete the sandbox at the end of each session instead of keeping it, set `terminal.container_persistent` to `false`.

## Good to know

- **Kept sandboxes are deleted after 7 days by default.** Push or copy out work you need, or raise `lifetime_seconds`.
- **Background processes pause when the sandbox is suspended**, including after the idle timeout. They continue when it resumes.
- **Changing a setting creates a new sandbox.** The old one keeps its files until its lifetime ends or you delete it.
- **Local files are not copied in.** Clone or create what you need inside the sandbox.
- **Risky commands still ask for approval**, because the workspace is kept and may have network access.
- **If the connection drops mid-command**, the plugin reports an error and does not rerun the command, because it may have finished.
- **`plugins.isolation: host` is not supported.** Hermes can't run this kind of backend there; use the default, `in_process`.

## Development

Install Hermes and `render>=1.16.0,<1.17` in one environment, then run:

```sh
pytest -m "not live"
RENDER_API_KEY=... RENDER_WORKSPACE_ID=... pytest -m live   # creates billed sandboxes, then deletes them
```

SDK 1.17 needs a newer `websockets` than Hermes allows, so the plugin stays on 1.16 for now.

## License

MIT
