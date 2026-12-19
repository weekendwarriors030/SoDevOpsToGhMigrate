"""Create Azure Pipelines for the migrated GitHub repositories.

Loads existing build definitions once per ADO project, skips any pipeline already connected
to the GitHub repo, and creates missing pipelines. The ADO project is always the repo's source
project.

Configuration:
  ADO_GITHUB_SERVICE_CONNECTION_ID  shared GitHub service connection ID (required)
  ADO_PIPELINE_BRANCH               branch to build (default: master)
  ADO_PIPELINE_YAML_PATH            path to the pipeline YAML file (default: azure-pipelines.yml)
  OVERWRITE_PIPELINE                true creates a fresh pipeline; false clones each source TfsGit
                                    pipeline to GitHub and copies variable-group and environment
                                    pipeline permissions

Usage:
    python run_migration.py --steps 6 --wave 1 --dry-run
    python run_migration.py --steps 6 --wave 1
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime
from urllib.parse import quote

from ..ado_client import AdoClient
from ..cli_helpers import write_report
from ..http import ApiError, _check, _request
from ..logging_config import log
from ..migration_context import MigrationContext
from ..naming import github_repo_key
from ..output import step_report
from ..secret_files import write_json_file

API_VERSION = "7.1"
PERMISSIONS_API_VERSION = "7.1-preview.1"
PERMISSION_READ_WORKERS = 5


def existing_github_pipelines(definitions: list[dict], gh_org: str) -> dict[str, list[dict]]:
    """Index all GitHub-backed build definitions in one ADO project listing."""
    found: dict[str, list[dict]] = {}
    for definition in definitions:
        repository = definition.get("repository") or {}
        if (repository.get("type") or "").casefold() not in {"github", "githubenterprise"}:
            continue
        key = (github_repo_key(repository.get("name", ""), gh_org)
               or github_repo_key(repository.get("url", ""), gh_org))
        if key:
            found.setdefault(key, []).append(definition)
    return found


def source_pipelines(ado: AdoClient, definitions: list[dict], project: str,
                     ado_repo_id: str, ado_repo_name: str) -> list[dict]:
    """Load the full TfsGit definitions associated with one source repo."""
    matches = []
    for summary in definitions:
        repository = summary.get("repository") or {}
        if (repository.get("type") or "").casefold() != "tfsgit":
            continue
        repo_id = repository.get("id")
        same_repo = (str(repo_id) == str(ado_repo_id) if ado_repo_id and repo_id
                     else (repository.get("name") or "").split("/")[-1].casefold()
                     == ado_repo_name.casefold())
        if not same_repo:
            continue
        matches.append(ado.build_definition(project, int(summary["id"])))
    return matches


def pipeline_yaml_file(definition: dict) -> str:
    """Return the configured YAML path, or 'classic' for a designer pipeline."""
    process = definition.get("process") or {}
    return process.get("yamlFilename") or "classic"


def variable_groups(definition: dict) -> list[dict]:
    """Return unique variable group references from a build definition."""
    groups: dict[str, dict] = {}
    for group in definition.get("variableGroups", []):
        group_id = group.get("id")
        if group_id is None:
            raise ApiError(f"Definition contains a variable group without an id: {group!r}")
        groups[str(group_id)] = {"id": int(group_id), "name": group.get("name", str(group_id))}
    return list(groups.values())


def pipeline_permissions(ado: AdoClient, project: str, resource_type: str,
                         resource_id: int) -> dict:
    return ado.pipeline_permissions(project, resource_type, resource_id,
                                    api_version=PERMISSIONS_API_VERSION)


def project_variable_group_permissions(ado: AdoClient, project: str) -> dict[str, dict]:
    """Read every group's pipeline grants once and index them by group ID."""
    groups = ado.variable_groups(project)

    def read_group(group: dict) -> tuple[dict, dict]:
        group_id = int(group["id"])
        permissions = pipeline_permissions(ado, project, "variablegroup", group_id)
        return group, permissions

    workers = min(PERMISSION_READ_WORKERS, len(groups)) or 1
    with ThreadPoolExecutor(max_workers=workers) as executor:
        group_permissions = list(executor.map(read_group, groups))

    result = {}
    for group, permissions in group_permissions:
        group_id = int(group["id"])
        result[str(group_id)] = {
            "id": group_id,
            "name": group.get("name", str(group_id)),
            "all_pipelines": bool((permissions.get("allPipelines") or {}).get("authorized")),
            "authorized_pipeline_ids": {
                str(item["id"])
                for item in permissions.get("pipelines", [])
                if item.get("authorized")
            },
        }
    return result


def add_pipeline_permission(ado: AdoClient, project: str, resource_type: str,
                            resource_id: int, pipeline_ids: list[int]) -> None:
    """Authorize cloned pipelines without replacing existing resource grants."""
    url = (f"{ado.base}/{quote(project)}/_apis/pipelines/pipelinePermissions/"
           f"{resource_type}/{resource_id}")
    response = _request(
        ado.s,
        "PATCH",
        url,
        params={"api-version": PERMISSIONS_API_VERSION},
        json={"pipelines": [{"id": pipeline_id, "authorized": True}
                            for pipeline_id in pipeline_ids]},
    )
    _check(response)
    ado.invalidate_pipeline_permissions(project, resource_type, resource_id)


def clone_definition(ado: AdoClient, project: str, source: dict, new_name: str,
                     gh_repo: str, branch: str, service_connection_id: str,
                     github_api_url: str, github_web_url: str,
                     yaml_path: str | None = None) -> dict:
    """Clone a TfsGit definition, retargeting the clone to its migrated GitHub repo."""
    body = deepcopy(source)
    body["name"] = new_name
    body["repository"] = {
        "id": gh_repo,
        "name": gh_repo,
        "type": "GitHub",
        "url": f"{github_web_url.rstrip('/')}/{gh_repo}",
        "defaultBranch": branch,
        "properties": {
            "connectedServiceId": service_connection_id,
            "defaultBranch": branch,
            "apiUrl": github_api_url,
        },
    }
    # Match the GitHub trigger defaults used by `az pipelines create`.
    body["triggers"] = [
        {"settingsSourceType": 2, "triggerType": 2},
        {"forks": {"enabled": "true", "allowSecrets": "false"},
         "settingsSourceType": 2, "triggerType": "pullRequest"},
    ]
    if yaml_path:
        body.setdefault("process", {})["yamlFilename"] = yaml_path
    url = f"{ado.base}/{quote(project)}/_apis/build/definitions"
    response = _check(_request(
        ado.s,
        "POST",
        url,
        params={
            "api-version": API_VERSION,
            "definitionToCloneId": source["id"],
            "definitionToCloneRevision": source["revision"],
        },
        json=body,
    ))
    return response.json()


def clone_groups_for_source(ado: AdoClient, project: str, source: dict, source_id: int,
                            permissions: dict[str, dict]) -> list[dict]:
    """Find groups granted to a pipeline or explicitly referenced by its definition."""
    for reference in variable_groups(source):
        key = str(reference["id"])
        if key not in permissions:
            detail = pipeline_permissions(ado, project, "variablegroup", reference["id"])
            permissions[key] = {
                **reference,
                "all_pipelines": bool((detail.get("allPipelines") or {}).get("authorized")),
                "authorized_pipeline_ids": {
                    str(item["id"])
                    for item in detail.get("pipelines", [])
                    if item.get("authorized")
                },
            }
    return [group for key, group in permissions.items()
            if str(source_id) in group["authorized_pipeline_ids"]
            or key in {str(item["id"]) for item in variable_groups(source)}]


def env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().casefold()
    if value not in {"true", "false"}:
        raise SystemExit(f"{name} must be true or false, got {raw!r}")
    return value == "true"


def github_web_base(api_url: str) -> str:
    """Get the GitHub web host from its API URL, including GitHub Enterprise Server."""
    base = api_url.rstrip("/")
    if base.endswith("/api/v3"):
        return base.removesuffix("/api/v3")
    if base == "https://api.github.com":
        return "https://github.com"
    return base


def copy_environment_permissions(ado: AdoClient, project: str,
                                 source_clones: dict[int, list[int]]) -> dict[int, list[str]]:
    """Copy source pipeline authorization to its clones for each existing ADO environment.

    Returns errors keyed by clone pipeline ID. Environment approvals and checks stay attached
    to the environment; this copies only its pipeline permission grants.
    """
    environments = ado.environments(project)
    failures: dict[int, list[str]] = {}

    def read_environment(environment: dict) -> tuple[dict, dict]:
        environment_id = int(environment["id"])
        permission = pipeline_permissions(ado, project, "environment", environment_id)
        return environment, permission

    workers = min(PERMISSION_READ_WORKERS, len(environments)) or 1
    with ThreadPoolExecutor(max_workers=workers) as executor:
        environment_permissions = list(executor.map(read_environment, environments))

    for environment, permission in environment_permissions:
        environment_id = int(environment["id"])
        if (permission.get("allPipelines") or {}).get("authorized"):
            continue
        authorized_sources = {
            int(item["id"])
            for item in permission.get("pipelines", [])
            if item.get("authorized")
        }
        clone_ids = sorted({clone_id
                            for source_id, clones in source_clones.items()
                            if source_id in authorized_sources
                            for clone_id in clones})
        if not clone_ids:
            continue
        try:
            add_pipeline_permission(ado, project, "environment", environment_id, clone_ids)
            log.info("Authorized %d cloned pipeline(s) for environment %s (#%s)",
                     len(clone_ids), environment.get("name", environment_id), environment_id)
        except ApiError as exc:
            message = (f"Environment {environment.get('name', environment_id)} "
                       f"(#{environment_id}) permission failed: {exc}")
            for clone_id in clone_ids:
                failures.setdefault(clone_id, []).append(message)
            log.error("Could not authorize cloned pipeline(s) for environment %s (#%s): %s",
                      environment.get("name", environment_id), environment_id, exc)
    return failures


def run(args, context: MigrationContext) -> int:
    cfg = context.cfg
    service_connection_id = cfg.ado_github_service_connection_id
    branch = args.branch or os.getenv("ADO_PIPELINE_BRANCH", "master").strip() or "master"
    yaml_path = (args.yaml_path or os.getenv("ADO_PIPELINE_YAML_PATH", "azure-pipelines.yml").strip()
                 or "azure-pipelines.yml")

    overwrite_pipeline = env_bool("OVERWRITE_PIPELINE", default=True)
    az_cli = shutil.which("az") if overwrite_pipeline else None
    if overwrite_pipeline and not az_cli:
        raise SystemExit("Azure CLI 'az' was not found on PATH")

    selected = context.selected
    ado = context.ado

    # The ADO project stays the repo's source project. List definitions once per project.
    projects = sorted({row["ado_project"] for row in selected})
    definitions_by_project = {project: ado.build_definitions(project) for project in projects}
    by_project = {project: existing_github_pipelines(definitions_by_project[project], cfg.gh_org)
                  for project in projects}
    permissions_by_project: dict[str, dict[str, dict]] = {}
    env = {
        **os.environ,
        "AZURE_DEVOPS_EXT_PAT": cfg.ado_pat,
        "AZURE_DEVOPS_EXT_GITHUB_PAT": cfg.gh_token,
    }
    report = []
    clone_ids_by_group: dict[tuple[str, int], list[int]] = {}
    clone_ids_by_source: dict[str, dict[int, list[int]]] = {}
    clone_rows: dict[int, int] = {}
    for row in selected:
        project, ado_repo, gh_repo = row["ado_project"], row["ado_repo"], row["gh_repo"]
        report_repo = {"ado_project": project, "ado_repo": ado_repo, "gh_repo": gh_repo}
        key = f"{cfg.gh_org}/{gh_repo}".casefold()
        existing = by_project[project].get(key, [])
        if existing:
            names = ", ".join(f"{d.get('name', '(unnamed)')} (#{d.get('id')})" for d in existing)
            yaml_files = []
            for definition in existing:
                # The project listing can omit process details; fetch the definition if needed.
                if not (definition.get("process") or {}).get("type"):
                    definition = ado.build_definition(project, int(definition["id"]))
                yaml_files.append(pipeline_yaml_file(definition))
            log.info("[exists] %s/%s already has pipeline(s): %s", project, gh_repo, names)
            report.append({**report_repo, "pipeline_name": names,
                           "pipeline_id": ";".join(str(d.get("id", "")) for d in existing),
                           "yaml_file": ";".join(yaml_files),
                           "status": "exists", "detail": "GitHub repo already has an ADO pipeline"})
            continue

        if overwrite_pipeline:
            pipeline_name = f"{gh_repo}-{datetime.now().strftime('%H%M%S')}"
            command = [az_cli, "pipelines", "create", "--name", pipeline_name,
                       "--repository", f"https://github.com/{cfg.gh_org}/{gh_repo}",
                       "--repository-type", "github", "--branch", branch,
                       "--yml-path", yaml_path, "--service-connection", service_connection_id,
                       "--org", cfg.ado_org_url, "--project", project]
            if args.dry_run:
                detail = shlex.join(command)
                log.info("[dry-run] %s", detail)
                status, pipeline_id = "dry-run", ""
            else:
                log.info("Creating pipeline for %s/%s as %s", project, gh_repo, pipeline_name)
                result = subprocess.run(command, capture_output=True, text=True, env=env,
                                        encoding="utf-8", errors="replace")
                if result.returncode == 0:
                    status, detail, pipeline_id = "created", "", ""
                    try:
                        output = json.loads(result.stdout)
                        pipeline_id = str(output.get("id", ""))
                    except (json.JSONDecodeError, AttributeError):
                        pass
                    by_project[project].setdefault(key, []).append(
                        {"id": pipeline_id, "name": pipeline_name})
                else:
                    status = "failed"
                    lines = [line for line in (result.stderr + "\n" + result.stdout).splitlines()
                             if line.strip()]
                    detail = lines[-1] if lines else f"az exited with code {result.returncode}"
                    pipeline_id = ""
                    log.error("[failed] %s/%s: %s", project, gh_repo, detail)
            if status != "failed":
                log.info("[%s] %s/%s pipeline %s", status, project, gh_repo, pipeline_name)
            report.append({**report_repo, "pipeline_name": pipeline_name,
                           "pipeline_id": pipeline_id, "yaml_file": yaml_path,
                           "status": status, "detail": detail})
            continue

        sources = source_pipelines(ado, definitions_by_project[project], project,
                                   row.get("ado_repo_id", ""), ado_repo)

        if not sources:
            detail = ("OVERWRITE_PIPELINE=false requires at least one TfsGit pipeline "
                      f"for source repo {ado_repo}")
            log.warning("[failed] %s/%s: %s", project, gh_repo, detail)
            report.append({**report_repo, "pipeline_name": "",
                           "pipeline_id": "", "yaml_file": "", "status": "ok", "detail": detail})
            continue

        if project not in permissions_by_project:
            permissions_by_project[project] = project_variable_group_permissions(ado, project)
        project_permissions = permissions_by_project[project]
        branch_name = (row.get("ado_default_branch") or branch).removeprefix("refs/heads/")
        gh_repo_key_name = f"{cfg.gh_org}/{gh_repo}"
        api_url = f"{cfg.gh_api_url.rstrip('/')}/repos/{gh_repo_key_name}"
        web_url = github_web_base(cfg.gh_api_url)
        clone_names, clone_ids, clone_yaml_files, row_errors = [], [], [], []
        report_index = len(report)
        for source in sources:
            source_id = int(source["id"])
            clone_name = f"{source.get('name', ado_repo)}_gh_{source_id}"
            groups = clone_groups_for_source(ado, project, source, source_id, project_permissions)
            log.info("Source: %s (#%s) -> %s/%s", source.get("name", "(unnamed)"),
                     source_id, cfg.gh_org, gh_repo)
            for group in groups:
                action = "already allowed for all pipelines" if group["all_pipelines"] else "authorize clone"
                log.info("Variable group: %s (#%s) - %s", group["name"], group["id"], action)
            if args.dry_run:
                log.info("[dry-run] Would clone as %s, using branch %s", clone_name, branch_name)
                clone_names.append(clone_name)
                clone_yaml_files.append(args.yaml_path or pipeline_yaml_file(source))
                continue
            try:
                cloned = clone_definition(ado, project, source, clone_name, gh_repo_key_name,
                                          branch_name, service_connection_id, api_url, web_url,
                                          args.yaml_path)
                clone_id = int(cloned["id"])
                clone_repository = cloned.get("repository") or {}
                cloned_key = (github_repo_key(clone_repository.get("name", ""), cfg.gh_org)
                              or github_repo_key(clone_repository.get("url", ""), cfg.gh_org))
                if ((clone_repository.get("type") or "").casefold() not in
                        {"github", "githubenterprise"} or cloned_key != key):
                    raise ApiError(
                        f"Clone #{clone_id} was created with repository "
                        f"{clone_repository.get('type')!r}/{clone_repository.get('name')!r}, "
                        f"expected GitHub/{gh_repo_key_name}"
                    )
                clone_names.append(clone_name)
                clone_ids.append(clone_id)
                # Cloning preserves the source process unless an explicit path overrides it.
                clone_yaml_files.append(args.yaml_path or pipeline_yaml_file(source))
                clone_rows[clone_id] = report_index
                clone_ids_by_source.setdefault(project, {}).setdefault(source_id, []).append(clone_id)
                by_project[project].setdefault(key, []).append(
                    {"id": clone_id, "name": clone_name})
                for group in groups:
                    if not group["all_pipelines"]:
                        clone_ids_by_group.setdefault((project, group["id"]), []).append(clone_id)
                log.info("Created pipeline %s (#%s) in project %s", clone_name, clone_id, project)
            except (ApiError, KeyError, ValueError) as exc:
                row_errors.append(f"{source.get('name', source_id)}: {exc}")
                log.error("Failed to clone pipeline #%s for %s/%s: %s", source_id,
                          project, gh_repo, exc)

        status = "failed" if row_errors else ("dry-run" if args.dry_run else "created")
        detail = "; ".join(row_errors)
        report.append({**report_repo,
                       "pipeline_name": ";".join(clone_names),
                       "pipeline_id": ";".join(str(i) for i in clone_ids),
                       "yaml_file": ";".join(clone_yaml_files),
                       "status": status, "detail": detail})

    if not overwrite_pipeline and not args.dry_run:
        group_names = {
            (project, group_id): group["name"]
            for project, groups in permissions_by_project.items()
            for group_id, group in ((int(key), value) for key, value in groups.items())
        }
        for (project, group_id), pipeline_ids in clone_ids_by_group.items():
            try:
                add_pipeline_permission(ado, project, "variablegroup", group_id, pipeline_ids)
                log.info("Authorized %d cloned pipeline(s) for variable group %s (#%s)",
                         len(pipeline_ids), group_names.get((project, group_id), str(group_id)),
                         group_id)
            except ApiError as exc:
                name = group_names.get((project, group_id), str(group_id))
                log.error("Could not authorize cloned pipeline(s) for variable group %s (#%s): %s",
                          name, group_id, exc)
                for pipeline_id in pipeline_ids:
                    row_index = clone_rows[pipeline_id]
                    report[row_index]["status"] = "failed"
                    previous = report[row_index]["detail"]
                    message = f"Variable group {name} (#{group_id}) permission failed: {exc}"
                    report[row_index]["detail"] = f"{previous}; {message}" if previous else message
    if not overwrite_pipeline and not args.dry_run:
        for project, source_clones in clone_ids_by_source.items():
            try:
                environment_failures = copy_environment_permissions(ado, project, source_clones)
            except ApiError as exc:
                log.error("Could not inspect environment permissions in project %s: %s", project, exc)
                environment_failures = {
                    clone_id: [f"Could not inspect environment permissions: {exc}"]
                    for clones in source_clones.values()
                    for clone_id in clones
                }
            for clone_id, messages in environment_failures.items():
                row_index = clone_rows[clone_id]
                report[row_index]["status"] = "failed"
                previous = report[row_index]["detail"]
                message = "; ".join(messages)
                report[row_index]["detail"] = f"{previous}; {message}" if previous else message

    write_report(step_report(6), report,
                 ["ado_project", "ado_repo", "gh_repo", "pipeline_name", "pipeline_id",
                  "yaml_file", "status", "detail"])
    failures = sum(item["status"] == "failed" for item in report)
    log.info("Done: %d repos, %d failed%s", len(selected), failures,
             " (dry run)" if args.dry_run else "")
    return 1 if failures else 0
