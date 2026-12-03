"""Create .env from .env.example with random local secrets.

Idempotent: an existing .env is never overwritten. Keys that were added to .env.example since it was made are
appended with fresh values, so `make env` after a pull is enough. ``--force`` regenerates everything.
"""

from __future__ import annotations

import base64
import os
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _value(key: str, value: str) -> str:
    if key == "DCS_LOCAL_MASTER_KEY":
        return base64.b64encode(os.urandom(32)).decode()
    if value == "change-me":
        return secrets.token_urlsafe(24)
    return value


def _keys(lines: list[str]) -> set[str]:
    return {line.split("=", 1)[0] for line in lines if "=" in line and not line.lstrip().startswith("#")}


def render(example: list[str]) -> list[str]:
    out = []
    for line in example:
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            line = f"{key}={_value(key, value)}"
        out.append(line)
    return out


def missing(example: list[str], existing: list[str]) -> list[str]:
    have = _keys(existing)
    added = []
    for line in render(example):
        if "=" in line and not line.lstrip().startswith("#") and line.split("=", 1)[0] not in have:
            added.append(line)
    return added


def main() -> int:
    target = ROOT / ".env"
    example = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    if target.exists() and "--force" not in sys.argv:
        existing = target.read_text(encoding="utf-8").splitlines()
        added = missing(example, existing)
        if not added:
            print(".env is up to date (use --force to regenerate)")
            return 0
        text = target.read_text(encoding="utf-8")
        sep = "" if text.endswith("\n") else "\n"
        target.write_text(text + sep + "\n# added by make env\n" + "\n".join(added) + "\n", encoding="utf-8")
        print("added to .env: " + ", ".join(line.split("=", 1)[0] for line in added))  # names only, never values
        return 0
    target.write_text("\n".join(render(example)) + "\n", encoding="utf-8")
    print(f"wrote {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
