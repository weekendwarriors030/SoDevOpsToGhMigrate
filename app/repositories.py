"""Repository inventory and selection helpers."""

from __future__ import annotations

import argparse
import csv
from pathlib import Path

REPO_FIELDS = ["wave", "ado_project", "ado_repo", "gh_repo", "gh_visibility", "gh_teams", "ado_repo_id",
               "ado_default_branch", "size_bytes", "pipelines", "notes"]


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
    """Rows matching --wave / --repo (repo or project/repo), or all rows with --all."""
    if args.all:
        return rows
    wanted = {r.lower() for r in args.repo}
    return [r for r in rows
            if (args.wave and r["wave"] in args.wave)
            or r["ado_repo"].lower() in wanted
            or f"{r['ado_project']}/{r['ado_repo']}".lower() in wanted]


