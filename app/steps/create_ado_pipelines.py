"""Create Azure Pipelines for the migrated GitHub repositories.

Match existing build definitions within the repo's source ADO project.

Configuration:
  ADO_GITHUB_SERVICE_CONNECTION_ID  shared GitHub service connection ID (required)
  ADO_PIPELINE_BRANCH               branch to build (default: main)
  ADO_PIPELINE_YAML_PATH            path to the pipeline YAML file (default: azure-pipelines.yml)
  OVERWRITE_PIPELINE                true rewires existing pipelines in place (default).
                                    false clones each source Azure Repos pipeline with its
                                    resource grants. Without a source, create a new YAML pipeline.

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
from threading import Lock
from urllib.parse import quote
from uuid import uuid4

from requests.exceptions import RequestException

from ..ado_client import AdoClient
from ..cli_helpers import run_ado2gh, write_report
from ..config import Config
from ..github_client import GhClient
from ..http import ApiError, _check, _request
from ..logging_config import log
from ..migration_context import MigrationContext
from ..naming import github_repo_key
from ..output import step_report
from ..repo_status import key as status_key, load as load_status, save as save_status

API_VERSION = "7.1"
PERMISSIONS_API_VERSION = "7.1-preview.1"
PERMISSION_READ_WORKERS = 5
PIPELINE_WORKERS = 4


class PipelineCheckpoint:
    """Store completed operations by definition ID in the repository's status row."""

    def __init__(self, rows: dict, cfg: Config, project: str, repo: dict, lock: Lock):
        source = {"ado_project": project, "ado_repo": repo["ado_repo"]}
        self.rows = rows
        self.row = rows.setdefault(status_key(source), {
            **source, "ado_repo_id": repo.get("ado_repo_id", ""), "gh_repo": repo["gh_repo"],
        })
        self.target = f"{github_web_base(cfg.gh_api_url)}/{cfg.gh_org}/{repo['gh_repo']}".casefold()
        self.connection = cfg.ado_github_service_connection_id.casefold()
        same_target = (self.row.get("pipeline_target") == self.target
                       and self.row.get("pipeline_service_connection_id") == self.connection)
        self.connected = self._ids("pipelines_connected_ids") if same_target else set()
        self.triggers = self._ids("pr_trigger_ensured_ids") if same_target else set()
        legacy = (not self.row.get("pipeline_target")
                  and self.row["gh_repo"].casefold() == repo["gh_repo"].casefold())
        self.rewired_count = int(self.row.get("pipelines_rewired_count") or 0) if same_target or legacy else 0
        self.lock = lock

    def _ids(self, field: str) -> set[str]:
        return set(filter(None, (self.row.get(field) or "").split(";")))

    def _save(self) -> None:
        self.row.update(pipeline_target=self.target, pipeline_service_connection_id=self.connection,
                        pipelines_connected_ids=";".join(sorted(self.connected, key=int)),
                        pr_trigger_ensured_ids=";".join(sorted(self.triggers, key=int)),
                        pipelines_rewired_count=str(self.rewired_count))
        save_status(list(self.rows.values()))

    def record_connection(self, pipeline_id: str, status: str) -> None:
        with self.lock:
            if status == "already-connected" and pipeline_id in self.connected:
                return
            if status == "rewired" and pipeline_id not in self.connected:
                self.rewired_count += 1
            if status != "already-connected":
                self.triggers.discard(pipeline_id)
            self.connected.add(pipeline_id)
            self._save()

    def forget_connection(self, pipeline_id: str) -> None:
        with self.lock:
            if pipeline_id in self.connected:
                self.connected.remove(pipeline_id)
                self.triggers.discard(pipeline_id)
                self._save()

    def record_trigger(self, pipeline_id: str, enabled: bool) -> None:
        with self.lock:
            if (pipeline_id in self.triggers) == enabled:
                return
            if enabled:
                self.triggers.add(pipeline_id)
            else:
                self.triggers.discard(pipeline_id)
            self._save()


def matching_pipelines(definitions: list[dict], project: str, row: dict,
                       gh_org: str) -> tuple[list[dict], list[dict]]:
    """Find the original Azure Repos definitions and those already wired to the target."""
    sources, targets = [], []
    source_id = row.get("ado_repo_id")
    source_name = row["ado_repo"].casefold()
    qualified_name = f"{project}/{row['ado_repo']}".casefold()
    target = f"{gh_org}/{row['gh_repo']}".casefold()
    for definition in definitions:
        repository = definition.get("repository") or {}
        kind = (repository.get("type") or "").casefold()
        if kind == "tfsgit":
            repo_id = repository.get("id")
            if source_id and repo_id:
                matches = str(repo_id).casefold() == str(source_id).casefold()
            else:
                matches = (repository.get("name") or "").casefold() in {source_name, qualified_name}
            if matches:
                sources.append(definition)
        elif kind in {"github", "githubenterprise"}:
            key = github_repo_key(repository.get("url") or repository.get("name", ""), gh_org)
            if key == target:
                targets.append(definition)
    return sources, targets


def pipeline_yaml_file(definition: dict) -> str:
    """Return the configured YAML path, or 'classic' for a designer pipeline."""
    process = definition.get("process") or {}
    return process.get("yamlFilename") or "classic"


def variable_groups(definition: dict) -> list[dict]:
    """Return unique variable group references from a build definition."""
    groups: dict[str, dict] = {}
    for group in definition.get("variableGroups") or []:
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
    for key in ("id", "revision", "_links", "uri", "url"):
        body.pop(key, None)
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
    if source["process"].get("yamlFilename"):
        # Keep source trigger overrides and schedules. Register missing GitHub YAML triggers.
        triggers = body.get("triggers") or []
        kinds = {str(t.get("triggerType")).casefold() for t in triggers}
        if kinds.isdisjoint({"2", "4", "continuousintegration", "batchedcontinuousintegration"}):
            triggers.append({"settingsSourceType": 2, "triggerType": 2})
        if kinds.isdisjoint({"64", "pullrequest"}):
            triggers.append({"forks": {"enabled": "true", "allowSecrets": "false"},
                             "settingsSourceType": 2, "triggerType": "pullRequest"})
        body["triggers"] = triggers
        if yaml_path:
            body["process"]["yamlFilename"] = yaml_path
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
    """Find restricted groups that explicitly authorize the source pipeline."""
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
    return [group for group in permissions.values()
            if not group["all_pipelines"] and str(source_id) in group["authorized_pipeline_ids"]]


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


def create_pipeline(cfg: Config, project: str, gh_repo: str, *, branch: str | None = None,
                    yaml_path: str | None = None, dry_run: bool = False) -> dict:
    """Create one GitHub-backed YAML pipeline and return its step 6 report fields."""
    branch = branch or os.getenv("ADO_PIPELINE_BRANCH", "").strip() or "main"
    yaml_path = yaml_path or os.getenv("ADO_PIPELINE_YAML_PATH", "").strip() or "azure-pipelines.yml"
    name = f"{gh_repo}-{uuid4().hex[:12]}"
    command = ["az", "pipelines", "create", "--name", name,
               "--repository", f"{github_web_base(cfg.gh_api_url)}/{cfg.gh_org}/{gh_repo}",
               "--repository-type", "github", "--branch", branch, "--yml-path", yaml_path,
               "--service-connection", cfg.ado_github_service_connection_id,
               "--org", cfg.ado_org_url, "--project", project, "--output", "json"]
    fields = {"pipeline_name": name, "pipeline_id": "", "yaml_file": yaml_path}
    if dry_run:
        return {**fields, "status": "dry-run", "detail": shlex.join(command)}

    command[0] = shutil.which("az") or "az"
    env = {**os.environ, "AZURE_DEVOPS_EXT_PAT": cfg.ado_pat,
           "AZURE_DEVOPS_EXT_GITHUB_PAT": cfg.gh_token}
    try:
        result = subprocess.run(command, capture_output=True, text=True, env=env,
                                encoding="utf-8", errors="replace")
    except OSError as exc:
        return {**fields, "status": "failed", "detail": str(exc)}
    if result.returncode:
        return {**fields, "status": "failed", "detail": command_error(result)}
    try:
        payload = json.loads(result.stdout)
        # A queued first build has its own ID and nests the pipeline under "definition".
        definition = payload.get("definition", payload)
        fields["pipeline_id"] = str(int(definition["id"]))
    except (ValueError, TypeError, KeyError, AttributeError):
        return {**fields, "status": "failed",
                "detail": f"az reported creation of {name} but returned no pipeline definition ID"}
    return {**fields, "status": "created", "detail": ""}


def command_error(result: subprocess.CompletedProcess) -> str:
    return (result.stderr.strip() or result.stdout.strip()
            or f"Command exited with code {result.returncode}")


def has_pr_trigger(triggers: list) -> bool:
    return any(str(item.get("triggerType", "")).casefold() in {"64", "pullrequest"}
               for item in triggers if isinstance(item, dict))


def ensure_yaml_pr_trigger(ado: AdoClient, project: str, pipeline_id: int) -> dict:
    """Add a YAML-sourced pull request trigger to a GitHub-backed definition if missing."""
    definition = ado.build_definition(project, pipeline_id)
    repository_type = str((definition.get("repository") or {}).get("type", "")).casefold()
    if repository_type not in {"github", "githubenterprise"}:
        raise ApiError(f"Pipeline {pipeline_id} is not connected to a GitHub repository")
    triggers = definition.get("triggers") or []
    if not isinstance(triggers, list):
        raise ApiError(f"Pipeline {pipeline_id} has an invalid triggers value")
    if has_pr_trigger(triggers):
        return {"status": "already-enabled", "pipeline_id": pipeline_id}

    trigger = {
        # settingsSourceType 2 leaves branch and path filtering to the YAML file.
        "branchFilters": [],
        "pathFilters": [],
        "settingsSourceType": 2,
        "triggerType": "pullRequest",
    }
    updated = deepcopy(definition)
    updated["triggers"] = [*triggers, trigger]
    saved = ado.update_build_definition(project, pipeline_id, updated)
    saved_triggers = saved.get("triggers") or []
    if not has_pr_trigger(saved_triggers):
        raise ApiError(f"Pipeline {pipeline_id} update did not retain its pullRequest trigger")
    return {"status": "updated", "pipeline_id": pipeline_id,
            "revision": saved.get("revision")}


def rewire_pipeline(cfg: Config, project: str, gh_repo: str, definition: dict, *,
                    dry_run: bool) -> dict:
    """Point an existing definition at GitHub in place, preserving its ID and YAML path."""
    pipeline_id = str(definition["id"])
    fields = {"pipeline_name": definition["name"], "pipeline_id": pipeline_id,
              "yaml_file": pipeline_yaml_file(definition)}
    command = [
        "rewire-pipeline",
        "--ado-org", cfg.ado_org,
        "--ado-team-project", project,
        "--ado-pipeline-id", pipeline_id,
        "--github-org", cfg.gh_org,
        "--github-repo", gh_repo,
        "--service-connection-id", cfg.ado_github_service_connection_id,
    ]
    if dry_run:
        # Step-level dry-run previews this command without invoking the extension's
        # own --dry-run, which temporarily rewires the pipeline and queues a build.
        return {**fields, "status": "dry-run", "detail": shlex.join(["gh", "ado2gh", *command])}
    try:
        result = run_ado2gh(cfg, command)
    except OSError as exc:
        return {**fields, "status": "failed", "detail": str(exc)}
    if result.returncode:
        return {**fields, "status": "failed", "detail": command_error(result)}
    # The extension can exit successfully after an HTTP error prevented the update.
    for line in (result.stdout + "\n" + result.stderr).splitlines():
        if "skipping pipeline rewiring" in line.casefold():
            return {**fields, "status": "failed", "detail": line.strip()}
    return {**fields, "status": "rewired", "detail": ""}


def overwrite_pipeline(cfg: Config, ado: AdoClient, project: str, gh_repo: str,
                       summary: dict | None, checkpoint: PipelineCheckpoint, *,
                       branch: str | None, yaml_path: str | None, dry_run: bool) -> dict:
    if summary is None:
        result = create_pipeline(cfg, project, gh_repo, branch=branch, yaml_path=yaml_path,
                                 dry_run=dry_run)
    else:
        pipeline_id = str(summary["id"])
        definition = summary
        try:
            listed_repo = summary.get("repository") or {}
            missing_service = (str(listed_repo.get("type")).casefold() in {"github", "githubenterprise"}
                               and not (listed_repo.get("properties") or {}).get("connectedServiceId")
                               and pipeline_id not in checkpoint.connected)
            if not definition.get("process") or missing_service:
                definition = ado.build_definition(project, int(pipeline_id))
            repo = definition.get("repository") or {}
            service = (repo.get("properties") or {}).get("connectedServiceId")
            target = github_repo_key(repo.get("url") or repo.get("name", ""), cfg.gh_org)
            already_connected = (
                str(repo.get("type")).casefold() in {"github", "githubenterprise"}
                and target == f"{cfg.gh_org}/{gh_repo}".casefold()
                and (str(service).casefold() == checkpoint.connection
                     or (not service and pipeline_id in checkpoint.connected))
            )
            if already_connected:
                result = {"pipeline_name": definition["name"], "pipeline_id": pipeline_id,
                          "yaml_file": pipeline_yaml_file(definition),
                          "status": "already-connected", "detail": ""}
            else:
                if not dry_run:
                    checkpoint.forget_connection(pipeline_id)
                result = rewire_pipeline(cfg, project, gh_repo, definition, dry_run=dry_run)
        except (ApiError, RequestException, KeyError, ValueError) as exc:
            return {"pipeline_name": summary["name"], "pipeline_id": pipeline_id,
                    "yaml_file": pipeline_yaml_file(summary), "status": "failed",
                    "pr_trigger": "pending", "detail": str(exc)}

    result["pr_trigger"] = "pending"
    if result["status"] == "failed":
        return result

    pipeline_id = result["pipeline_id"]
    if not dry_run:
        checkpoint.record_connection(pipeline_id, result["status"])
    if result["yaml_file"] == "classic":
        result["pr_trigger"] = "not-applicable"
        if not dry_run:
            checkpoint.record_trigger(pipeline_id, False)
        return result

    if result["status"] == "already-connected":
        triggers = definition.get("triggers")
        if ((isinstance(triggers, list) and has_pr_trigger(triggers))
                or ("triggers" not in definition and pipeline_id in checkpoint.triggers)):
            result["pr_trigger"] = "already-enabled"
            if not dry_run:
                checkpoint.record_trigger(pipeline_id, True)
            return result
    if dry_run:
        result["pr_trigger"] = "dry-run"
        return result

    checkpoint.record_trigger(pipeline_id, False)
    try:
        trigger = ensure_yaml_pr_trigger(ado, project, int(pipeline_id))
    except (ApiError, RequestException, KeyError, ValueError) as exc:
        result.update(status="failed", pr_trigger="failed",
                      detail=f"Could not ensure PR trigger for #{pipeline_id}: {exc}")
    else:
        result["pr_trigger"] = trigger["status"]
        checkpoint.record_trigger(pipeline_id, True)
    return result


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
        except (ApiError, RequestException) as exc:
            message = (f"Environment {environment.get('name', environment_id)} "
                       f"(#{environment_id}) permission failed: {exc}")
            for clone_id in clone_ids:
                failures.setdefault(clone_id, []).append(message)
            log.error("Could not authorize cloned pipeline(s) for environment %s (#%s): %s",
                      environment.get("name", environment_id), environment_id, exc)
    return failures


def clone_pipeline(cfg: Config, ado: AdoClient, project: str, gh_repo: str, source: dict, *,
                   branch: str, yaml_path: str | None, dry_run: bool) -> dict:
    """Create a distinct GitHub-backed copy and retain the source definition."""
    source_id = source["id"]
    name = f"{source['name']}_gh_{source_id}_{uuid4().hex[:12]}"
    target = f"{cfg.gh_org}/{gh_repo}"
    source_yaml = source["process"].get("yamlFilename")
    fields = {"pipeline_name": name, "pipeline_id": "",
              "yaml_file": (yaml_path or source_yaml) if source_yaml else "classic"}
    if dry_run:
        return {**fields, "status": "dry-run",
                "detail": f"Clone {source['name']} (#{source_id}) as {name} for {target} on {branch}"}

    cloned = clone_definition(ado, project, source, name, target, branch,
                              cfg.ado_github_service_connection_id,
                              f"{cfg.gh_api_url.rstrip('/')}/repos/{target}",
                              github_web_base(cfg.gh_api_url), yaml_path)
    fields["pipeline_id"] = str(int(cloned["id"]))
    if fields["pipeline_id"] == str(source_id):
        raise ApiError(f"ADO returned the original definition ID #{source_id} when creating {name}")
    repository = cloned.get("repository") or {}
    key = github_repo_key(repository.get("url") or repository.get("name", ""), cfg.gh_org)
    if ((repository.get("type") or "").casefold() not in {"github", "githubenterprise"}
            or key != target.casefold()):
        return {**fields, "status": "failed",
                "detail": f"Clone #{cloned['id']} points at {repository.get('name')!r}, expected {target}"}
    return {**fields, "status": "created", "detail": ""}


def copy_clone_permissions(ado: AdoClient, project: str, by_group: dict[int, list[int]],
                           by_source: dict[int, list[int]], reports: dict[int, dict]) -> None:
    """Batch grants per resource, recording failures against the affected clones."""
    def record_error(clone_id: int, message: str) -> None:
        row = reports[clone_id]
        row["status"] = "failed"
        row["detail"] = "; ".join(filter(None, [row["detail"], message]))
        log.error("Clone #%s: %s", clone_id, message)

    for group_id, clone_ids in by_group.items():
        try:
            add_pipeline_permission(ado, project, "variablegroup", group_id, clone_ids)
        except (ApiError, RequestException) as exc:
            for clone_id in clone_ids:
                record_error(clone_id, f"Variable group #{group_id} permission failed: {exc}")

    try:
        failures = copy_environment_permissions(ado, project, by_source)
    except (ApiError, RequestException) as exc:
        for clone_id in reports:
            record_error(clone_id, f"Could not inspect environment permissions: {exc}")
    else:
        for clone_id, messages in failures.items():
            for message in messages:
                record_error(clone_id, message)


def summarize_pipelines(row: dict, results: list[dict]) -> None:
    for result in results:
        logger = log.error if result["status"] == "failed" else log.info
        logger("[%s] %s/%s %s %s", result["status"], row["ado_project"], row["gh_repo"],
               result["pipeline_name"], result["detail"])
    for key in ("pipeline_name", "pipeline_id", "yaml_file"):
        row[key] = ";".join(result[key] for result in results)
    row["status"] = "failed" if any(r["status"] == "failed" for r in results) else results[0]["status"]
    row["detail"] = "; ".join(r["detail"] for r in results if r["detail"])


def pr_trigger_status(results: list[dict], dry_run: bool) -> str:
    statuses = {result["pr_trigger"] for result in results}
    if "failed" in statuses:
        return "failed"
    if "pending" in statuses:
        return "pending"
    if "dry-run" in statuses:
        return "dry-run"
    if statuses == {"not-applicable"}:
        return "not-applicable"
    if statuses.issubset({"updated", "already-enabled", "not-applicable"}):
        return "enabled"
    return "dry-run" if dry_run else "pending"


def overwrite_pipelines(cfg: Config, ado: AdoClient, project: str, repos: list[dict],
                        definitions: list[dict], *, branch: str | None, yaml_path: str | None,
                        dry_run: bool) -> list[dict]:
    status_by_repo = {status_key(row): row for row in load_status()}
    status_lock = Lock()
    report = []
    pending = {}

    def finish(row, matches, checkpoint, futures):
        results = [future.result() for future in futures]
        summarize_pipelines(row, results)
        row["pr_trigger"] = pr_trigger_status(results, dry_run)
        row["pipelines_rewired_count"] = checkpoint.rewired_count
        # A later plan row may select the same destination. Let it reuse the definition.
        for summary, result in zip(matches, results, strict=True):
            if dry_run or result["pr_trigger"] == "pending":
                continue
            if summary is None:
                summary = {"id": int(result["pipeline_id"]), "name": result["pipeline_name"],
                           "process": {"yamlFilename": result["yaml_file"]}}
                definitions.append(summary)
            summary["repository"] = {
                "type": "GitHub", "name": f"{cfg.gh_org}/{row['gh_repo']}",
                "properties": {"connectedServiceId": cfg.ado_github_service_connection_id},
            }

    executor = ThreadPoolExecutor(max_workers=PIPELINE_WORKERS)
    try:
        for repo in repos:
            target = repo["gh_repo"].casefold()
            if target in pending:
                finish(*pending.pop(target))
            sources, targets = matching_pipelines(definitions, project, repo, cfg.gh_org)
            matches = sources + targets or [None]
            with status_lock:
                checkpoint = PipelineCheckpoint(status_by_repo, cfg, project, repo, status_lock)
            row = {"ado_project": project, "ado_repo": repo["ado_repo"], "gh_repo": repo["gh_repo"],
                   "gh_repo_id": repo.get("gh_repo_id", "")}
            report.append(row)
            futures = [executor.submit(overwrite_pipeline, cfg, ado, project, repo["gh_repo"],
                                       summary, checkpoint, branch=branch, yaml_path=yaml_path,
                                       dry_run=dry_run) for summary in matches]
            pending[target] = (row, matches, checkpoint, futures)
        for job in pending.values():
            finish(*job)
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
    return report


def create_pipelines(cfg: Config, ado: AdoClient, project: str, repos: list[dict], *,
                     overwrite: bool | None = None, branch: str | None = None,
                     yaml_path: str | None = None, dry_run: bool = False,
                     github: GhClient | None = None) -> list[dict]:
    """Create or rewire pipelines for selected repos in one Azure DevOps project."""
    if overwrite is None:
        overwrite = env_bool("OVERWRITE_PIPELINE", default=True)

    report = []
    eligible_repos = []
    for repo in repos:
        item = {**repo}
        if github is not None:
            try:
                repo_id = github.repo_id(item["gh_repo"])
            except (ApiError, RequestException) as exc:
                report.append({
                    "ado_project": project, "ado_repo": item["ado_repo"],
                    "gh_repo": item["gh_repo"], "gh_repo_id": "",
                    "pipeline_name": "", "pipeline_id": "", "yaml_file": "",
                    "pipelines_rewired_count": 0, "status": "failed",
                    "detail": f"Could not check whether GitHub repo exists: {exc}",
                })
                continue
            if repo_id is None:
                report.append({
                    "ado_project": project, "ado_repo": item["ado_repo"],
                    "gh_repo": item["gh_repo"], "gh_repo_id": "",
                    "pipeline_name": "", "pipeline_id": "", "yaml_file": "",
                    "pipelines_rewired_count": 0, "status": "skipped",
                    "detail": "GitHub repo does not exist; skipped pipeline operation",
                })
                continue
            item["gh_repo_id"] = str(repo_id)
        else:
            item.setdefault("gh_repo_id", "")
        eligible_repos.append(item)

    if not eligible_repos:
        return report

    try:
        definitions = [dict(item) for item in ado.build_definitions(project)]
    except (ApiError, RequestException) as exc:
        detail = f"Could not list pipeline definitions in {project}: {exc}"
        log.error(detail)
        report.extend({"ado_project": project, "ado_repo": repo["ado_repo"],
                       "gh_repo": repo["gh_repo"], "gh_repo_id": repo.get("gh_repo_id", ""),
                       "pipeline_name": "", "pipeline_id": "", "yaml_file": "",
                       "pipelines_rewired_count": 0, "status": "failed", "detail": detail}
                      for repo in eligible_repos)
        return report
    if overwrite:
        return report + overwrite_pipelines(cfg, ado, project, eligible_repos, definitions,
                                            branch=branch, yaml_path=yaml_path, dry_run=dry_run)
    permissions = None
    by_group: dict[int, list[int]] = {}
    by_source: dict[int, list[int]] = {}
    clone_reports: dict[int, dict] = {}
    for repo in eligible_repos:
        gh_repo = repo["gh_repo"]
        row = {"ado_project": project, "ado_repo": repo["ado_repo"], "gh_repo": gh_repo,
               "gh_repo_id": repo.get("gh_repo_id", "")}
        sources, _ = matching_pipelines(definitions, project, repo, cfg.gh_org)
        results = []
        if not sources:
            result = create_pipeline(cfg, project, gh_repo, branch=branch,
                                     yaml_path=yaml_path, dry_run=dry_run)
            results.append(result)
        for summary in sources:
            definition = summary
            source_id = int(summary["id"])
            try:
                if not definition.get("process") or "revision" not in definition:
                    definition = ado.build_definition(project, source_id)
                if permissions is None:
                    permissions = project_variable_group_permissions(ado, project)
                groups = clone_groups_for_source(ado, project, definition, source_id, permissions)
                clone_branch = (branch or definition["repository"].get("defaultBranch")
                                or repo.get("ado_default_branch")
                                or os.getenv("ADO_PIPELINE_BRANCH", "").strip() or "master")
                result = clone_pipeline(cfg, ado, project, gh_repo, definition,
                                        branch=clone_branch.removeprefix("refs/heads/"),
                                        yaml_path=yaml_path, dry_run=dry_run)
                if dry_run and groups:
                    result["detail"] += "; copy variable-group grants: " + ", ".join(
                        group["name"] for group in groups)
                if result["status"] == "created":
                    clone_id = int(result["pipeline_id"])
                    clone_reports[clone_id] = row
                    by_source.setdefault(source_id, []).append(clone_id)
                    for group in groups:
                        by_group.setdefault(group["id"], []).append(clone_id)
            except (ApiError, RequestException, KeyError, ValueError) as exc:
                result = {"pipeline_name": definition["name"], "pipeline_id": "",
                          "yaml_file": pipeline_yaml_file(definition), "status": "failed", "detail": str(exc)}
            results.append(result)

        summarize_pipelines(row, results)
        row["pr_trigger"] = ""
        row["pipelines_rewired_count"] = 0
        report.append(row)

    if clone_reports:
        copy_clone_permissions(ado, project, by_group, by_source, clone_reports)
    return report


def run(args, context: MigrationContext) -> int:
    by_project: dict[str, list[dict]] = {}
    for row in context.selected:
        by_project.setdefault(row["ado_project"], []).append(row)

    report = []
    for project, repos in by_project.items():
        report.extend(create_pipelines(context.cfg, context.ado, project, repos, branch=args.branch,
                                       yaml_path=args.yaml_path, dry_run=args.dry_run,
                                       github=getattr(context, "gh", None)))
    write_report(step_report(6), report,
                 ["ado_project", "ado_repo", "gh_repo", "gh_repo_id", "pipeline_name", "pipeline_id",
                  "yaml_file", "pipelines_rewired_count", "pr_trigger", "status", "detail"])
    failures = sum(item["status"] == "failed" for item in report)
    log.info("Done: %d repos, %d failed%s", len(report), failures, " (dry run)" if args.dry_run else "")
    return 1 if failures else 0
