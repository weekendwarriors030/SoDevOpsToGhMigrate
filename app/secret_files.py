"""Helpers for reading and writing migration secret files."""

from __future__ import annotations

import json
import os
from pathlib import Path

from .logging_config import log


SECRET_PLACEHOLDER = "<SECRET - enter value manually>"


def is_placeholder(value) -> bool:
    return not isinstance(value, str) or value.startswith("<SECRET")


def is_split_entry(entry) -> bool:
    """secrets.json entry format: {"variables": {...}, "secrets": {...}} per group/pipeline."""
    return isinstance(entry, dict) and bool(entry) and set(entry) <= {"variables", "secrets"}


def split_secret_entry(entry) -> dict[str, dict]:
    """Normalize a secrets.json group/pipeline entry to the variables/secrets format."""
    if is_split_entry(entry):
        return {"variables": dict(entry.get("variables") or {}),
                "secrets": dict(entry.get("secrets") or {})}
    return {"variables": {}, "secrets": dict(entry or {})}


def placeholder_secret_entries(data: dict) -> list[tuple[str, str, str]]:
    """Return (section, entry key, variable name) tuples for secrets still needing a value."""
    missing = []
    for section in ("variableGroups", "pipelines"):
        for key, entry in (data.get(section) or {}).items():
            for name, value in split_secret_entry(entry)["secrets"].items():
                if is_placeholder(value):
                    missing.append((section, key, name))
    return missing


def read_json_file(path: str | Path, label: str = "") -> dict:
    """Read a JSON object; absent or empty optional files resolve to an empty object."""
    if not path or not os.path.exists(path) or os.path.getsize(path) == 0:
        if label:
            log.info("No %s found at '%s', continuing without it", label, path)
        return {}
    with open(path, encoding="utf-8") as f:
        text = f.read()
    return json.loads(text) if text.strip() else {}


def write_json_file(path: str | Path, data: dict) -> None:
    """Write formatted UTF-8 JSON with a final newline."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
