"""Plugin settings, validated before any sandbox is created."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass

NETWORK_POLICIES = ("", "allow-all", "deny-all")


@dataclass(frozen=True, slots=True)
class Config:
    workspace_id: str
    plan: str = "1c-2g"
    sandbox_group: str = ""
    image: str = ""
    snapshot: str = ""
    network_policy: str = ""
    allowed_domains: tuple[str, ...] = ()
    idle_timeout_seconds: int = 900
    lifetime_seconds: int = 604800

    def __post_init__(self) -> None:
        if self.image and self.snapshot:
            raise ValueError("Set image or snapshot, not both.")
        if self.network_policy not in NETWORK_POLICIES:
            raise ValueError("network_policy must be allow-all, deny-all or empty.")
        for key in ("idle_timeout_seconds", "lifetime_seconds"):
            if getattr(self, key) < 0:
                raise ValueError(f"{key} cannot be negative.")

    @classmethod
    def load(cls, settings, workspace_id: str, image: str | None = None) -> Config:
        def text(key: str, default: str = "") -> str:
            return str(settings.get(key, default) or default).strip()

        def number(key: str, default: int) -> int:
            value = settings.get(key, default)
            return default if value is None or value == "" else int(value)

        domains = settings.get("allowed_domains", []) or []
        if isinstance(domains, str):
            domains = domains.split(",")
        return cls(
            workspace_id=workspace_id,
            plan=text("plan", "1c-2g"),
            sandbox_group=text("sandbox_group"),
            image=image or text("image"),
            # A per-task image override replaces the configured starting point.
            snapshot="" if image else text("snapshot"),
            network_policy=text("network_policy"),
            allowed_domains=tuple(str(d).strip() for d in domains if str(d).strip()),
            idle_timeout_seconds=number("idle_timeout_seconds", 900),
            lifetime_seconds=number("lifetime_seconds", 604800),
        )

    @property
    def fingerprint(self) -> str:
        """Changes whenever a kept sandbox would no longer match these settings."""
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()[:16]

    def create_options(self) -> dict[str, object]:
        """Keyword arguments for the Render SDK's ``sandboxes.create``."""
        from render.sandbox.types import EgressRule, NetworkPolicy

        options: dict[str, object] = {
            "plan": self.plan,
            "timeout_seconds": self.lifetime_seconds,
            "idle_timeout_seconds": self.idle_timeout_seconds,
        }
        if self.sandbox_group:
            options["sandbox_group_id"] = self.sandbox_group
        if self.image:
            options["image"] = self.image
        if self.snapshot:
            key = "snapshot_id" if self.snapshot.startswith("snp-") else "snapshot_name"
            options[key] = self.snapshot
        if self.allowed_domains:
            options["network_policy"] = NetworkPolicy(
                type="allow-list", rules=[EgressRule(domain=d) for d in self.allowed_domains]
            )
        elif self.network_policy:
            options["network_policy"] = self.network_policy
        return options
