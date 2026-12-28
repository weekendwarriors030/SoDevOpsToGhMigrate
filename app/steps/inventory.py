"""Inventory: list every ADO repo and pipeline.

Writes:
  output/ado/inventory/  raw CSV reports from gh ado2gh inventory-report.
  output/logs/           logs from each inventory-report invocation.
  output/ado/repos.csv   one row per ADO repo. Edit 'wave', 'gh_repo', 'gh_visibility' and 'gh_teams'
                 to plan the migration. Re-running keeps your edits and adds new repos.
  output/ado/pipelines.csv  one row per ADO pipeline (informational).
  output/ado/failed_pipelines_report.json  definitions and build details for pipelines whose latest run failed.
  output/ado/team_repos.csv  GitHub team slugs and roles.
  output/repo_status.csv  repo metrics, migration state, and GitHub settings status.

Usage:
    python run_migration.py --steps 1
    python run_migration.py --steps 1 --project MyProject
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import tempfile
import time
from collections import Counter
from pathlib import Path
from urllib.parse import quote

from .. import output
from ..ado_client import AdoClient
from ..cli_helpers import run_ado2gh, write_report
from ..config import Config
from ..http import ApiError
from ..logging_config import log
from ..migration_context import MigrationContext
from ..naming import (DUPLICATE_GH_REPO_NOTE, github_repo_target, github_team_role,
                      gh_repo_name)
from ..repositories import load_repos, save_repos
from ..repo_status import key as status_key, load as load_status, save as save_status, set_settings_target
from ..secret_files import write_json_file


PIPELINE_FIELDS = [
    "ado_project", "pipeline_id", "pipeline_name", "folder", "repo_type", "ado_repo",
    "yaml_file", "variables", "variable_groups", "disabled",
    "latest_run_result", "last_completed_result", "latest_run_finished_at",
    "failed_build_url", "last_succeeded_at",
]
INVENTORY_REPORT_TTL_SECONDS = 2 * 60 * 60


def read_inventory_rows(directory: Path) -> list[dict] | None:
    path = directory / "repos.csv"
    if not path.is_file():
        log.warning("Missing inventory report %s", path)
        return None
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        columns = reader.fieldnames or []
        if not ({"repo", "ado_repo"}.intersection(columns)
                and {"teamproject", "ado_project"}.intersection(columns)):
            log.warning("Missing repository columns in %s", path)
            return None
        return list(reader)


def cached_inventory_rows(prefix: str) -> list[dict] | None:
    markers = output.INVENTORY.glob(f"{prefix}*/.complete")
    try:
        marker = max(markers, key=os.path.getmtime, default=None)
        if marker is None:
            return None
        age = time.time() - marker.stat().st_mtime
        if not 0 <= age < INVENTORY_REPORT_TTL_SECONDS:
            return None
        rows = read_inventory_rows(marker.parent)
    except (OSError, csv.Error, UnicodeError) as exc:
        log.warning("Could not read cached inventory report: %s", exc)
        return None
    if rows is not None:
        log.info("Reusing gh ado2gh inventory-report from %s", marker.parent)
    return rows


def run_inventory_report(cfg: Config, projects: list[str]) -> tuple[int, list[dict]]:
    output.INVENTORY.mkdir(parents=True, exist_ok=True)
    scopes = {project.casefold(): project for project in projects} or {None: None}
    repo_rows = []
    for project_key, project in scopes.items():
        scope = json.dumps([cfg.ado_org.casefold(), project_key]).encode("utf-8")
        prefix = f"inventory-{hashlib.sha256(scope).hexdigest()[:24]}-"
        rows = cached_inventory_rows(prefix)
        if rows is not None:
            repo_rows.extend(rows)
            continue

        archive = Path(tempfile.mkdtemp(prefix=prefix, dir=output.INVENTORY))
        cwd = output.LOGS / archive.name
        cwd.mkdir(parents=True, exist_ok=True)
        cmd = ["inventory-report", "--ado-org", cfg.ado_org]
        if project is not None:
            cmd += ["--ado-team-project", project]
        log.info("Running gh ado2gh inventory-report for %s in %s", project or cfg.ado_org, cwd)
        result = run_ado2gh(cfg, cmd, cwd=cwd)
        log_path = cwd / "inventory-report.log"
        log_path.write_text(result.stdout + result.stderr, encoding="utf-8")
        for report in cwd.glob("*.csv"):
            report.replace(archive / report.name)
        if result.returncode != 0:
            log.error("gh ado2gh inventory-report failed (exit code %d). See %s",
                      result.returncode, log_path)
            return result.returncode, repo_rows

        rows = read_inventory_rows(archive)
        if rows is not None:
            (archive / ".complete").touch()
            repo_rows.extend(rows)
    return 0, repo_rows


def report_repo_size(row: dict) -> int:
    raw = row.get("compressed-repo-size-in-bytes") or row.get("size_bytes") or "0"
    try:
        return int(str(raw).replace(",", "").strip())
    except ValueError:
        return 0


def report_count(row: dict, *columns: str) -> int | None:
    raw = next((row[column] for column in columns
                if row.get(column) is not None and str(row[column]).strip()), None)
    if raw is None:
        return None
    try:
        return int(str(raw).replace(",", "").strip())
    except ValueError:
        return None


def report_pipeline_count(row: dict) -> int:
    return report_count(row, "pipeline-count", "pipelines") or 0


def build_web_url(ado: AdoClient, project: str, build: dict) -> str:
    web = (build.get("_links") or {}).get("web") or {}
    if web.get("href"):
        return web["href"]
    if build.get("id") is not None:
        return f"{ado.base}/{quote(project, safe='')}/_build/results?buildId={build['id']}"
    return build.get("url") or ""


def inventory_pipelines(ado: AdoClient, project: str) -> tuple[list[dict], list[dict], Counter]:
    pipelines = []
    failures = {}
    per_repo = Counter()
    for definition in ado.build_definitions(project, include_latest_builds=True):
        repo = definition.get("repository") or {}
        per_repo[repo.get("id") or repo.get("name")] += 1
        last_completed = definition.get("latestCompletedBuild") or {}
        latest = definition.get("latestBuild") or last_completed
        status = latest.get("status") or ""
        finished = status == "completed"
        result = (latest.get("result") or "") if finished else ""
        if finished and not last_completed:
            last_completed = latest
        last_result = last_completed.get("result") or ""
        last_success = last_completed if last_result == "succeeded" else None
        row = {
            "ado_project": project, "pipeline_id": definition["id"], "pipeline_name": definition["name"],
            "folder": definition.get("path", ""), "repo_type": repo.get("type", ""),
            "ado_repo": (repo.get("name") or "").split("/")[-1],
            "yaml_file": (definition.get("process") or {}).get("yamlFilename") or "classic",
            "variables": len(definition.get("variables") or {}),
            "variable_groups": len(definition.get("variableGroups") or []),
            "disabled": definition.get("queueStatus") == "disabled",
            "latest_run_result": result,
            "last_completed_result": last_result,
            "latest_run_finished_at": latest.get("finishTime", "") if finished else "",
            "failed_build_url": "",
            "last_succeeded_at": (last_success or {}).get("finishTime", ""),
        }
        pipelines.append(row)
        if result == "failed":
            row["failed_build_url"] = build_web_url(ado, project, latest)
            failures[definition["id"]] = {
                "pipeline": row, "definition": definition, "last_successful_build": last_success,
            }

    missing_history = [pipeline_id for pipeline_id, failure in failures.items()
                       if failure["last_successful_build"] is None]
    for pipeline_id, success in ado.latest_successful_builds(project, missing_history).items():
        failure = failures[pipeline_id]
        failure["last_successful_build"] = success
        failure["pipeline"]["last_succeeded_at"] = success.get("finishTime", "")
    return pipelines, list(failures.values()), per_repo


def run(args, context: MigrationContext) -> int:
    cfg, ado, gh = context.cfg, context.ado, context.gh
    prior_status = {status_key(row): row for row in load_status()}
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
    inventory_repo_rows = {
        (project_key, repo_key): item
        for project_key, project_rows in reported_by_project.items()
        for repo_key, item in project_rows.items()
    }

    existing = {(r["ado_project"].casefold(), r["ado_repo"].casefold()): r
                for r in (load_repos(output.REPOS) if output.REPOS.exists() else [])}
    rows, pipelines, failed_pipelines = [], [], []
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
        project_pipelines, project_failures, per_repo = inventory_pipelines(ado, project)
        pipelines.extend(project_pipelines)
        failed_pipelines.extend(project_failures)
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
                "gh_repo_override": old.get("gh_repo_override", ""),
                "gh_visibility": old.get("gh_visibility") or "private",
                "gh_teams": old.get("gh_teams", ""),
                "ado_repo_id": r["id"],
                "ado_default_branch": (r.get("defaultBranch") or "").removeprefix("refs/heads/"),
                "size_bytes": r.get("size", 0),
                "pipelines": (per_repo.get(r["id"], 0) + per_repo.get(repo_name, 0)
                              or report_pipeline_count(report_row)),
                "notes": old.get("notes", ""),
            })
    scanned_rows = list(rows)
    rows.extend(existing.values())

    # Mark duplicate base names before resolving targets so the target helper can add the
    # ADO project component. The separate "already exists" warning must not trigger it.
    for r in rows:
        flags = [f for f in r["notes"].split("; ")
                 if f and f != DUPLICATE_GH_REPO_NOTE]
        r["notes"] = "; ".join(flags)
    base_counts = Counter(r["gh_repo"].casefold() for r in rows if r["gh_repo"])
    for r in rows:
        if r["gh_repo"] and base_counts[r["gh_repo"].casefold()] > 1:
            flags = [f for f in r["notes"].split("; ") if f]
            flags.append(DUPLICATE_GH_REPO_NOTE)
            r["notes"] = "; ".join(flags)

    # Project-prefixing resolves most collisions. Repeat after marking any remaining target
    # collisions, including custom gh_repo values that collide with a generated target.
    while True:
        targets = [github_repo_target(r, cfg.ado_org, cfg.gh_repo_org_prefix,
                                      args.repo_suffix).casefold() for r in rows]
        counts = Counter(target for target in targets if target)
        colliding = [r for r, target in zip(rows, targets) if target and counts[target] > 1]
        changed = False
        for r in colliding:
            if DUPLICATE_GH_REPO_NOTE not in r["notes"]:
                flags = [f for f in r["notes"].split("; ") if f]
                flags.append(DUPLICATE_GH_REPO_NOTE)
                r["notes"] = "; ".join(flags)
                changed = True
        if not changed:
            break

    for r in scanned_rows:
        target = github_repo_target(r, cfg.ado_org, cfg.gh_repo_org_prefix, args.repo_suffix)
        flags = [f for f in r["notes"].split("; ") if f and not f.startswith("CHECK:")]
        if DUPLICATE_GH_REPO_NOTE in r["notes"]:
            flags.append(DUPLICATE_GH_REPO_NOTE)
        if str(r["size_bytes"]) == "0" and not r["ado_default_branch"]:
            flags.append("CHECK: empty repo, GEI can't migrate it")
        if target and gh.repo_exists(target):
            flags.append("CHECK: GitHub repo already exists")
        r["notes"] = "; ".join(flags)

    rows.sort(key=lambda r: (r["ado_project"].lower(), r["ado_repo"].lower()))
    save_repos(output.REPOS, rows)

    status_rows = []
    for repo_row in scanned_rows:
        target = github_repo_target(repo_row, cfg.ado_org, cfg.gh_repo_org_prefix,
                                    args.repo_suffix)
        previous = prior_status.get((repo_row["ado_project"].casefold(),
                                     repo_row["ado_repo"].casefold()), {})
        report_row = inventory_repo_rows.get((repo_row["ado_project"].casefold(),
                                              repo_row["ado_repo"].casefold()), {})
        pr_count = report_count(report_row, "pr-count", "pr_count")
        pipeline_count = report_count(report_row, "pipeline-count", "pipeline_count")
        if pipeline_count is None:
            pipeline_count = report_count(report_row, "pipelines")
        if pipeline_count is None:
            pipeline_count = report_count(repo_row, "pipelines")
        last_push_at = (report_row.get("last-push-date")
                        or report_row.get("last_push_date") or "")
        inventory_errors = []
        if not report_row:
            inventory_errors.append(
                "Repo missing from raw inventory report; PR count and last-push date unavailable"
            )
        else:
            if pr_count is None:
                inventory_errors.append("PR count missing from inventory report")
            if not last_push_at:
                inventory_errors.append("Last-push date missing from inventory report")

        teams_requested = repo_row.get("gh_teams", "")
        set_settings_target(previous, target)
        status = {**previous,
                  "ado_project": repo_row["ado_project"],
                  "ado_repo": repo_row["ado_repo"],
                  "ado_repo_id": repo_row.get("ado_repo_id") or "",
                  "ado_pipeline_count": pipeline_count if pipeline_count is not None else "",
                  "ado_pr_count": pr_count,
                  "ado_last_push_at": last_push_at,
                  "ado_default_branch": repo_row.get("ado_default_branch", ""),
                  "gh_default_branch": repo_row.get("ado_default_branch", ""),
                  "gh_repo": target,
                  "migrated": str(bool(target and gh.repo_exists(target))).lower(),
                  "teams_requested": teams_requested,
                  "teams_assigned": previous.get("teams_assigned", ""),
                  "pipelines_rewired_count": previous.get("pipelines_rewired_count", ""),
                  "codeowners_owners_requested": previous.get(
                      "codeowners_owners_requested", teams_requested),
                  "inventory_errors": "; ".join(inventory_errors)}
        for field in ("codeowners", "protected", "autolink", "codeql"):
            status[field] = previous.get(field, "false") or "false"
        status.setdefault("settings_updated_at", "")
        status.setdefault("settings_errors", "")
        status_rows.append(status)

    # Project-scoped inventory runs keep status for repos in other projects.
    if args.project:
        refreshed = {status_key(row) for row in status_rows}
        status_rows.extend(row for old_key, row in prior_status.items() if old_key not in refreshed)
    save_status(status_rows)
    log.info("Wrote %s: %d ADO repositories", output.REPO_STATUS, len(status_rows))

    write_report(output.ADO / "pipelines.csv", pipelines, PIPELINE_FIELDS)
    failure_report = output.ADO / "failed_pipelines_report.json"
    write_json_file(failure_report, {"pipelines": failed_pipelines})
    log.info("Wrote %s: %d failed pipelines", failure_report, len(failed_pipelines))
    log.info("Wrote %s: %d repos (%d already have a wave), %d pipelines", output.REPOS,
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
    write_report(output.ADO / "team_repos.csv", team_rows, ["team_slug", "team_name", "role"])
    log.info("Next: fill in the 'wave' and 'gh_teams' columns in %s", output.REPOS)
    return 0
