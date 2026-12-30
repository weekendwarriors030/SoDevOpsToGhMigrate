"""Persistent inventory and GitHub settings status for every ADO repository."""

from __future__ import annotations

import csv
import os
import tempfile
from pathlib import Path

from .output import REPO_STATUS


FIELDS = [
    "ado_project", "ado_repo", "ado_repo_id", "ado_pipeline_count", "ado_pr_count",
    "ado_last_push_at", "ado_default_branch", "gh_default_branch", "gh_repo", "migrated",
    "teams_requested", "teams_assigned", "pipelines_rewired_count",
    "pipeline_target", "pipeline_service_connection_id", "pipelines_connected_ids", "pr_trigger_ensured_ids",
    "codeowners_owners_requested", "codeowners", "protected", "ruleset_id", "autolink", "codeql",
    "dependabot_security_updates_disabled",
    "gh_migration_pr", "needs_sync",
    "allow_auto_merge",
    "ruleset_checks_disabled", "ruleset_conversation_resolution_required",
    "quality_gate_disabled", "format_check_disabled",
    "settings_updated_at", "settings_errors", "inventory_errors",
]
BOOLEAN_FIELDS = {"migrated", "codeowners", "protected", "autolink", "codeql",
                  "dependabot_security_updates_disabled", "needs_sync", "allow_auto_merge",
                  "ruleset_checks_disabled", "ruleset_conversation_resolution_required",
                  "quality_gate_disabled", "format_check_disabled"}


def set_settings_target(row: dict, target: str) -> None:
    """Settings checkpoints belong to the GitHub destination on which they succeeded."""
    if (row.get("gh_repo") or "").casefold() != target.casefold():
        for field in ("codeowners", "protected", "autolink", "codeql",
                      "dependabot_security_updates_disabled", "allow_auto_merge",
                      "ruleset_checks_disabled", "ruleset_conversation_resolution_required",
                      "quality_gate_disabled", "format_check_disabled"):
            row[field] = "false"
        for field in ("ruleset_id", "settings_updated_at", "settings_errors"):
            row[field] = ""
    row["gh_repo"] = target


def key(row: dict) -> tuple[str, str]:
    return row.get("ado_project", "").strip().casefold(), row.get("ado_repo", "").strip().casefold()


def load(path: str | Path = REPO_STATUS) -> list[dict]:
    path = Path(path)
    if not path.is_file():
        return []
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    for row in rows:
        for field in BOOLEAN_FIELDS:
            row[field] = (row.get(field) or "false").strip().casefold()
        for field in FIELDS:
            row.setdefault(field, "")
    return rows


def save(rows: list[dict], path: str | Path = REPO_STATUS) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=FIELDS, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def truth(value: str | bool | None) -> bool:
    return str(value or "").strip().casefold() in {"1", "true", "yes", "y"}


def add_error(row: dict, setting: str, message: str) -> None:
    errors = [item for item in row.get("settings_errors", "").split("; ") if item]
    errors = [item for item in errors if not item.startswith(f"{setting}:")]
    errors.append(f"{setting}: {message}")
    row["settings_errors"] = "; ".join(errors)


def clear_error(row: dict, setting: str) -> None:
    row["settings_errors"] = "; ".join(
        item for item in row.get("settings_errors", "").split("; ")
        if item and not item.startswith(f"{setting}:")
    )
