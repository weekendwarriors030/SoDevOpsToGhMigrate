"""Name normalization helpers used by migration steps."""

from __future__ import annotations

import re
from urllib.parse import urlparse


def gh_name(ado_name: str) -> str:
    """GitHub variable/secret names allow only [A-Z0-9_] and can't start with a digit."""
    name = re.sub(r"[^A-Za-z0-9_]", "_", ado_name).upper()
    return f"_{name}" if name[:1].isdigit() else name


def gh_repo_name(ado_repo: str) -> str:
    """GitHub repo names allow [A-Za-z0-9._-]."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", ado_repo).strip("-") or "repo"


def github_repo_target(row: dict, project_prefix: bool, suffix: str) -> str:
    name = row["gh_repo"]
    if not name:
        return name
    if project_prefix:
        prefix = f"{gh_repo_name(row['ado_project'])}-"
        if not name.casefold().startswith(prefix.casefold()):
            name = prefix + name
    return name + suffix


def github_team_role(team_name: str) -> str:
    return "admin" if "star" in team_name.casefold() else "push"


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "pipeline"


def github_repo_key(value: str, default_org: str) -> str:
    """Normalize a GitHub repository URL or short name to a case-folded owner/repo key."""
    if not value:
        return ""
    path = urlparse(value).path if "://" in value else value
    parts = [part for part in path.strip("/").split("/") if part]
    if not parts:
        return ""
    parts[-1] = parts[-1].removesuffix(".git")
    if len(parts) == 1:
        parts.insert(0, default_org)
    return "/".join(parts[-2:]).casefold()


