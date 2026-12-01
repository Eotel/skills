"""Workspaces and Orca launch choices for the lead and hourly triage roles."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path


@dataclass(frozen=True)
class Role:
    workspace: Path
    agent_id: str | None = None
    model: str | None = None


def load_roles() -> dict[str, Role]:
    configured = os.environ.get("ORCA_TRIAGE_ROLES")
    if not configured:
        return {}
    path = Path(configured).expanduser()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.keys() - {"lead", "hourly"}:
        raise ValueError(f"{path}: expected lead and/or hourly roles")
    roles = {}
    for name, role in data.items():
        if (not isinstance(role, dict) or role.keys() - {"workspace", "agentId", "model"}
                or not all(isinstance(value, str) and value.strip() for value in role.values())
                or not role.get("workspace")):
            raise ValueError(f"{path}: {name} requires workspace and accepts agentId and model")
        workspace = Path(role["workspace"].split("::", 1)[-1]).expanduser()
        if not workspace.is_absolute():
            raise ValueError(f"{path}: {name}.workspace must be an absolute path or Orca workspace ID")
        roles[name] = Role(workspace.resolve(), role.get("agentId"), role.get("model"))
    return roles


def role_for(name: str, workspace: str | Path) -> Role | None:
    role = load_roles().get(name)
    return role if role and role.workspace == Path(workspace).resolve() else None
