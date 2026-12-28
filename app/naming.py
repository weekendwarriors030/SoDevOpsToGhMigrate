"""Name normalization helpers used by migration steps."""

from __future__ import annotations

import re
from urllib.parse import urlparse

DUPLICATE_GH_REPO_NOTE = "CHECK: duplicate gh_repo name, rename one"


def gh_name(ado_name: str) -> str:
    """GitHub variable/secret names allow only [A-Z0-9_] and can't start with a digit."""
    name = re.sub(r"[^A-Za-z0-9_]", "_", ado_name).upper()
    return f"_{name}" if name[:1].isdigit() else name


def gh_repo_name(ado_repo: str) -> str:
    """GitHub repo names allow [A-Za-z0-9._-]."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", ado_repo).strip("-") or "repo"


def github_repo_target(row: dict, ado_org: str, org_prefix: bool, suffix: str) -> str:
    """Resolve a GitHub repo name, adding ADO org/project components when needed."""
    if row.get("gh_repo_override"):
        return row["gh_repo_override"]
    name = row["gh_repo"]
    if not name:
        return name

    parts = []
    base = name
    org = gh_repo_name(ado_org) if ado_org else ""
    if org_prefix and org:
        if org == "kpn-irma":
            org = 'Irma'
        parts.append(org)
        if base.casefold().startswith(f"{org}.".casefold()):
            base = base[len(org) + 1:]

    if DUPLICATE_GH_REPO_NOTE in row.get("notes", "").split("; "):
        project = gh_repo_name(row["ado_project"])
        parts.append(project)
        if base.casefold().startswith(f"{project}.".casefold()):
            base = base[len(project) + 1:]

    parts.append(base)
    suffix_part = suffix.lstrip(".-_")
    if suffix_part:
        parts.append(suffix_part)
    return "-".join(parts) # convention is -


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


