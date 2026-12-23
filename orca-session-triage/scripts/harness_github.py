"""Run this process's gh and git as Eotel through the installed harness, whichever gh account is active."""

import importlib.util
import os
from pathlib import Path


def use_harness_account() -> None:
    """Change only this process and its children; without the harness, gh keeps the active account."""
    binary = Path(os.environ.get("ORCA_BRIEFS_BIN") or "~/.local/share/eotel-harness/current/bin").expanduser()
    source = binary / "github_account.py"
    if not source.is_file():
        return
    spec = importlib.util.spec_from_file_location("harness_github_account", source)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {source}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.route(os.environ)
