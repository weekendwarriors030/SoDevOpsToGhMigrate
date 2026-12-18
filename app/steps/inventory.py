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

import csv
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


def run_inventory_report(cfg: Config, projects: list[str]) -> tuple[int, list[dict]]:
    os.makedirs("logs", exist_ok=True)
    report_dir = tempfile.mkdtemp(prefix="inventory-", dir="logs")
    scopes = list(dict.fromkeys(projects)) or [None]
    repo_rows = []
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
            return result.returncode, repo_rows

        inventory_csv = os.path.join(cwd, "repos.csv")
        if os.path.isfile(inventory_csv):
            with open(inventory_csv, encoding="utf-8-sig", newline="") as f:
                repo_rows.extend(csv.DictReader(f))
        else:
            log.warning("gh ado2gh inventory-report did not create %s", inventory_csv)
    return 0, repo_rows


def report_repo_size(row: dict) -> int:
    raw = row.get("compressed-repo-size-in-bytes") or row.get("size_bytes") or "0"
    try:
        return int(str(raw).replace(",", "").strip())
    except ValueError:
        return 0


def report_pipeline_count(row: dict) -> int:
    raw = row.get("pipeline-count") or row.get("pipelines") or "0"
    try:
        return int(str(raw).replace(",", "").strip())
    except ValueError:
        return 0


def run(args, context: MigrationContext) -> int:
    cfg, ado, gh = context.cfg, context.ado, context.gh
    code, report_repos = run_inventory_report(cfg, args.project)
    if code != 0:
        return code

    reported_by_project: dict[str, dict[str, dict]] = {}
    reported_project_names: dict[str, str] = {}
    for item in report_repos:
        project = (item.get("teamproject") or item.get("ado_project") or "").strip()
        repo = (item.get("repo") or item.get("ado_repo") or "").strip()
        if project and repo:
            project_key = project.casefold()
            reported_project_names.setdefault(project_key, project)
            reported_by_project.setdefault(project_key, {})[repo.casefold()] = item

    existing = {(r["ado_project"].casefold(), r["ado_repo"].casefold()): r
                for r in (load_repos(cfg.repos_csv) if os.path.exists(cfg.repos_csv) else [])}
    rows, pipelines = [], []
    projects = [p["name"] for p in ado.projects()]
    if args.project:
        requested = {p.casefold() for p in args.project}
        projects = [p for p in projects if p.casefold() in requested]
        projects.extend(name for key, name in reported_project_names.items()
                        if key in requested and name.casefold() not in
                        {project.casefold() for project in projects})
    else:
        known = {project.casefold() for project in projects}
        projects.extend(name for key, name in reported_project_names.items() if key not in known)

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
        api_repos = {r["name"].casefold(): r for r in ado.repositories(project)}
        project_reports = reported_by_project.get(project.casefold(), {})
        missing_from_api = project_reports.keys() - api_repos.keys()
        if missing_from_api:
            log.info("Using inventory-report fallback for %d repo(s) in %s",
                     len(missing_from_api), project)
        repo_names = list(dict.fromkeys([*project_reports, *api_repos]))
        for repo_key in repo_names:
            report_row = project_reports.get(repo_key, {})
            r = api_repos.get(repo_key) or {
                "id": "",
                "name": report_row.get("repo") or report_row.get("ado_repo") or repo_key,
                "defaultBranch": "",
                "size": report_repo_size(report_row),
            }
            repo_name = r["name"]
            old = existing.pop((project.casefold(), repo_name.casefold()), {})
            rows.append({
                "wave": old.get("wave", ""),
                "ado_project": project,
                "ado_repo": repo_name,
                "gh_repo": old.get("gh_repo") or gh_repo_name(repo_name),
                "gh_visibility": old.get("gh_visibility") or "private",
                "gh_teams": old.get("gh_teams", ""),
                "ado_repo_id": r["id"],
                "ado_default_branch": (r.get("defaultBranch") or "").removeprefix("refs/heads/"),
                "size_bytes": r.get("size", 0),
                "pipelines": (per_repo.get(r["id"], 0) + per_repo.get(repo_name, 0)
                              or report_pipeline_count(report_row)),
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
