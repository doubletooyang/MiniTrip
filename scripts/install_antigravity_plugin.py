#!/usr/bin/env python3
"""Deploy or sync MiniTrip as an Antigravity local plugin under `~/.gemini/config/plugins/minitrip/`.

Usage:
  # Link existing cloned repo (preserves repo/data/minitrip.db):
  python scripts/install_antigravity_plugin.py

  # Also run `uv sync` inside backend/:
  python scripts/install_antigravity_plugin.py --sync
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path


def resolve_plugin_dir(custom_dir: str | None = None) -> Path:
    if custom_dir:
        return Path(custom_dir).expanduser().resolve()
    return (Path.home() / ".gemini" / "config" / "plugins" / "minitrip").resolve()


def main() -> int:
    parser = argparse.ArgumentParser(description="Install or sync MiniTrip as an Antigravity local plugin.")
    parser.add_argument(
        "--plugin-dir",
        default=None,
        help="Target Antigravity plugin directory (default: ~/.gemini/config/plugins/minitrip)",
    )
    parser.add_argument(
        "--sync",
        action="store_true",
        help="Run `uv sync` in backend/ after deploying plugin files",
    )
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parent.parent
    plugin_dir = resolve_plugin_dir(args.plugin_dir)
    backend_dir = (repo_root / "backend").resolve()

    if not (backend_dir / "mcp_server.py").is_file():
        print(f"Error: backend/mcp_server.py not found under {repo_root}", file=sys.stderr)
        return 1

    # Case 1: Repo was cloned directly into ~/.gemini/config/plugins/minitrip
    if repo_root.resolve() == plugin_dir:
        # Ensure skills/minitrip/SKILL.md and references match repo root
        skill_dst = plugin_dir / "skills" / "minitrip" / "SKILL.md"
        skill_src = repo_root / "SKILL.md"
        if skill_src.is_file():
            skill_dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(skill_src, skill_dst)
        refs_src = repo_root / "references"
        if refs_src.is_dir():
            refs_dst = plugin_dir / "skills" / "minitrip" / "references"
            refs_dst.mkdir(parents=True, exist_ok=True)
            for ref_file in refs_src.glob("*.md"):
                shutil.copy2(ref_file, refs_dst / ref_file.name)
        print(f"MiniTrip is already installed directly at {plugin_dir} (using ${{PLUGIN_ROOT}}).")
    else:
        # Case 2: Repo lives in a separate folder; deploy thin plugin wrapper pointing to repo/backend
        plugin_dir.mkdir(parents=True, exist_ok=True)
        (plugin_dir / "assets").mkdir(parents=True, exist_ok=True)
        (plugin_dir / "skills" / "minitrip").mkdir(parents=True, exist_ok=True)

        for rel in ("plugin.json", "assets/logo.svg", "README.md"):
            src = repo_root / rel
            if src.is_file():
                shutil.copy2(src, plugin_dir / rel)

        skill_src = repo_root / "skills" / "minitrip" / "SKILL.md"
        if not skill_src.is_file():
            skill_src = repo_root / "SKILL.md"
        if skill_src.is_file():
            shutil.copy2(skill_src, plugin_dir / "skills" / "minitrip" / "SKILL.md")

        refs_src = repo_root / "skills" / "minitrip" / "references"
        if not refs_src.is_dir():
            refs_src = repo_root / "references"
        if refs_src.is_dir():
            refs_dst = plugin_dir / "skills" / "minitrip" / "references"
            refs_dst.mkdir(parents=True, exist_ok=True)
            for ref_file in refs_src.glob("*.md"):
                shutil.copy2(ref_file, refs_dst / ref_file.name)

        mcp_cfg = {
            "mcpServers": {
                "minitrip": {
                    "command": "uv",
                    "args": [
                        "--directory",
                        backend_dir.as_posix(),
                        "run",
                        "python",
                        "mcp_server.py",
                    ],
                }
            }
        }
        (plugin_dir / "mcp_config.json").write_text(
            json.dumps(mcp_cfg, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"Synced Antigravity local plugin at: {plugin_dir}")
        print(f"Linked MCP server backend: {backend_dir.as_posix()}")

    if args.sync:
        print("Running `uv sync` in backend/ ...")
        proc = subprocess.run(["uv", "sync"], cwd=str(backend_dir), check=False)
        if proc.returncode != 0:
            print("Warning: `uv sync` exited with non-zero status.", file=sys.stderr)
            return proc.returncode

    print("Done! Open MiniTrip from Antigravity's left sidebar or Plugins panel.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
