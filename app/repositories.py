"""Repository inventory and selection helpers."""

from __future__ import annotations

import argparse
import csv
from pathlib import Path

REPO_FIELDS = ["wave", "ado_project", "ado_repo", "gh_repo", "gh_visibility", "gh_teams", "ado_repo_id",
               "ado_default_branch", "size_bytes", "pipelines", "notes", "gh_repo_override"]


def load_repos(path: str | Path) -> list[dict]:
    if not Path(path).exists():
        raise SystemExit(f"{path} not found - run run_migration.py --steps 1 first")
    with open(path, encoding="utf-8-sig", newline="") as f:
        return [{k: (v or "").strip() for k, v in row.items()} for row in csv.DictReader(f)]


def save_repos(path: str | Path, rows: list[dict]) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=REPO_FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def select_repos(rows: list[dict], args: argparse.Namespace) -> list[dict]:
    """Select repos by wave, name, all, and optionally scope them to ADO projects."""
    if args.all:
        selected = rows
    elif args.project and not (args.wave or args.repo):
        selected = rows
    else:
        wanted = {r.lower() for r in args.repo}
        selected = [r for r in rows
                    if (args.wave and r["wave"] in args.wave)
                    or r["ado_repo"].lower() in wanted
                    or f"{r['ado_project']}/{r['ado_repo']}".lower() in wanted]

    if args.project:
        projects = {project.casefold() for project in args.project}
        selected = [r for r in selected if r["ado_project"].casefold() in projects]
    return selected


