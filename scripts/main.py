"""Compatibility entry point for users of the original repository-level agent skill."""

from functools import partial
from pathlib import Path
from runpy import run_path
import sys


ROOT = Path(__file__).resolve().parents[1]
agent = run_path(str(ROOT / "skills" / "maxkb-agents" / "scripts" / "main.py"))
# The old CLI and Python API retain their original config location.
list_agents = partial(agent["list_agents"], env_file=ROOT / ".env")
chat_to_agent = partial(agent["chat_to_agent"], env_file=ROOT / ".env")


if __name__ == "__main__":
    sys.exit(agent["main"](env_file=ROOT / ".env"))
