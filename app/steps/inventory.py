"""Inventory: list every ADO repo and pipeline.

Writes:
  logs/inventory-*/  CSV reports from gh ado2gh inventory-report.
  repos.csv      one row per ADO repo. Edit 'wave', 'gh_repo', 'gh_visibility' and 'gh_teams'
                 to plan the migration. Re-running keeps your edits and adds new repos.
  pipelines.csv  one row per ADO pipeline (informational).
  team_repos.csv GitHub team slugs and roles.

Usage:
    python run_migration.py --steps 1
    python run_migration.py --steps 1 --project MyProject
"""

from __future__ import annotations

import os
import tempfile
from collections import Counter

from ..cli_helpers import run_ado2gh, write_report
from ..config import Config
from ..http import ApiError
from ..logging_config import log
from ..migration_context import MigrationContext
from ..naming import github_repo_target, github_team_role, gh_repo_name
from ..repositories import load_repos, save_repos


def run_inventory_report(cfg: Config, projects: list[str]) -> int:
    os.makedirs("logs", exist_ok=True)
    report_dir = tempfile.mkdtemp(prefix="inventory-", dir="logs")
    scopes = list(dict.fromkeys(projects)) or [None]
    for i, project in enumerate(scopes, start=1):
        cwd = os.path.join(report_dir, str(i)) if len(scopes) > 1 else report_dir
        cmd = ["inventory-report", "--ado-org", cfg.ado_org]
        if project is not None:
            cmd += ["--ado-team-project", project]
        log.info("Running gh ado2gh inventory-report for %s in %s", project or cfg.ado_org, cwd)
        result = run_ado2gh(cfg, cmd, cwd=cwd)
        log_path = os.path.join(cwd, "inventory-report.log")
        with open(log_path, "w", encoding="utf-8") as f:
            f.write(result.stdout + result.stderr)
        if result.returncode != 0:
            log.error("gh ado2gh inventory-report failed (exit code %d). See %s",
                      result.returncode, log_path)
            return result.returncode
    return 0


def run(args, context: MigrationContext) -> int:
    cfg, ado, gh = context.cfg, context.ado, context.gh
    code = run_inventory_report(cfg, args.project)
    if code != 0:
        return code

    existing = {(r["ado_project"], r["ado_repo"]): r
                for r in (load_repos(cfg.repos_csv) if os.path.exists(cfg.repos_csv) else [])}
    rows, pipelines = [], []
    projects = [p["name"] for p in ado.projects()]
    if args.project:
        projects = [p for p in projects if p in args.project]

    for project in projects:
        log.info("Project: %s", project)
        definitions = ado.all_build_definitions(project)
        per_repo = Counter()
        for d in definitions:
            repo = d.get("repository") or {}
            per_repo[repo.get("id") or repo.get("name")] += 1
            pipelines.append({
                "ado_project": project, "pipeline_id": d["id"], "pipeline_name": d["name"],
                "folder": d.get("path", ""), "repo_type": repo.get("type", ""),
                "ado_repo": (repo.get("name") or "").split("/")[-1],
                "yaml_file": (d.get("process") or {}).get("yamlFilename") or "classic",
                "variables": len(d.get("variables") or {}),
                "variable_groups": len(d.get("variableGroups") or []),
                "disabled": d.get("queueStatus") == "disabled",
            })
        for r in ado.repositories(project):
            old = existing.pop((project, r["name"]), {})
            rows.append({
                "wave": old.get("wave", ""),
                "ado_project": project,
                "ado_repo": r["name"],
                "gh_repo": old.get("gh_repo") or gh_repo_name(r["name"]),
                "gh_visibility": old.get("gh_visibility") or "private",
                "gh_teams": old.get("gh_teams", ""),
                "ado_repo_id": r["id"],
                "ado_default_branch": (r.get("defaultBranch") or "").removeprefix("refs/heads/"),
                "size_bytes": r.get("size", 0),
                "pipelines": per_repo.get(r["id"], 0) + per_repo.get(r["name"], 0),
                "notes": old.get("notes", ""),
            })
    # Keep rows of projects not scanned this time (e.g. with --project)
    rows.extend(existing.values())

    # Flag problems that would break later steps
    targets = [github_repo_target(row, cfg.gh_repo_project_prefix, args.repo_suffix) for row in rows]
    counts = Counter(target.casefold() for target in targets)
    for r, target in zip(rows, targets):
        flags = [f for f in r["notes"].split("; ") if f and not f.startswith("CHECK:")]
        if counts[target.casefold()] > 1:
            flags.append("CHECK: duplicate gh_repo name, rename one")
        if str(r["size_bytes"]) == "0" and not r["ado_default_branch"]:
            flags.append("CHECK: empty repo, GEI can't migrate it")
        if target and gh.repo(target) is not None:
            flags.append("CHECK: GitHub repo already exists")
        r["notes"] = "; ".join(flags)

    rows.sort(key=lambda r: (r["ado_project"].lower(), r["ado_repo"].lower()))
    save_repos(cfg.repos_csv, rows)
    write_report("pipelines.csv", pipelines, list(pipelines[0]) if pipelines else ["ado_project"])
    log.info("Wrote %s: %d repos (%d already have a wave), %d pipelines", cfg.repos_csv,
             len(rows), sum(1 for r in rows if r["wave"]), len(pipelines))
    for r in rows:
        if "CHECK:" in r["notes"]:
            log.warning("%s/%s: %s", r["ado_project"], r["ado_repo"], r["notes"])
    try:
        teams = gh.teams()
    except ApiError as exc:
        log.error("Could not list GitHub teams: %s", exc)
        return 1
    team_rows = [{"team_slug": team["slug"], "team_name": team["name"],
                  "role": github_team_role(team["name"])}
                 for team in sorted(teams, key=lambda team: team["name"].casefold())]
    write_report(args.team_map, team_rows, ["team_slug", "team_name", "role"])
    log.info("Next: fill in the 'wave' and 'gh_teams' columns in %s", cfg.repos_csv)
    return 0
