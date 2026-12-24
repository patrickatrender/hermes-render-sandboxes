"""Hermes plugin entry point."""

from hermes_sdk import Plugin

from .render_sandboxes.provider import RenderSandboxProvider

plugin = Plugin()
plugin.provider(lambda services: RenderSandboxProvider(services))
