"""Migrate blocking Azure Repos work-item policies to GitHub rulesets."""

from __future__ import annotations

import base64
import json
import os
from collections import Counter
from pathlib import Path
from urllib.parse import quote, urlsplit

import requests

from .. import output
from ..cli_helpers import write_report
from ..http import ApiError, _check, _request
from ..logging_config import log
from ..migration_context import MigrationContext

POLICY_TYPE = "40e92b44-2fe1-4dd6-b3d8-74a9c21d0c6e"
WORKFLOW_PATH = ".github/workflows/azure-boards-work-item.yml"
RULESET_NAME = "Migration: Azure Boards work item"
CHECK_NAME = "Azure Boards work item"
TEMPLATE = Path(__file__).resolve().parents[2] / "yaml" / "azure_boards_check.yml"
CONNECTION_API = "7.2-preview.1"


def policy_patterns(policies: list[dict], row: dict) -> list[str]:
    """Translate matching enabled, blocking policy scopes to GitHub ref patterns."""
    patterns = set()
    repo_id = row["ado_repo_id"].lower()
    if not repo_id:
        raise ValueError(f"{row['ado_repo']}: missing Azure Repos repository ID")
    for policy in policies:
        if not policy.get("isEnabled") or not policy.get("isBlocking") or policy.get("isDeleted"):
            continue
        scopes = (policy.get("settings") or {}).get("scope")
        if not scopes:
            raise ValueError(f"Work-item policy {policy.get('id')} has no scopes")
        for scope in scopes:
            scoped_repo = scope.get("repositoryId")
            if scoped_repo and scoped_repo.lower() != repo_id:
                continue
            match_type = (scope.get("matchKind") or "").lower()
            ref = scope.get("refName") or ""
            if match_type == "defaultbranch":
                patterns.add("~DEFAULT_BRANCH")
            elif match_type in ("exact", "prefix") and ref.startswith("refs/heads/"):
                if match_type == "exact":
                    patterns.add(ref)
                else:
                    patterns.update((ref + "*", ref + "*/**/*"))
            else:
                raise ValueError(f"Unsupported Azure Repos work-item policy scope: {scope}")
    return sorted(patterns)


def _gh_pages(gh, path: str, **params) -> list[dict]:
    items, page = [], 1
    while True:
        response = _check(gh._call("GET", path, params={**params, "per_page": 100, "page": page}))
        batch = response.json()
        items.extend(batch)
        if "next" not in response.links:
            return items
        page += 1


def _connection(ado, project: str, repo_url: str) -> tuple[str, bool]:
    path = f"{quote(project, safe='')}/_apis/githubconnections"
    connections = ado._get(path, api=CONNECTION_API).get("value", [])
    valid = [c for c in connections if c.get("isConnectionValid")]
    existing = []
    for connection in valid:
        result = ado._get(f"{path}/{quote(connection['id'], safe='')}/repos", api=CONNECTION_API)
        if any(r.get("gitHubRepositoryUrl", "").rstrip("/").casefold() == repo_url.rstrip("/").casefold()
               for r in result.get("value", [])):
            existing.append(connection["id"])
    if len(existing) == 1:
        return existing[0], True
    if existing:
        raise ValueError(f"{project}: repository appears in multiple Azure Boards connections")
    if len(valid) != 1:
        raise ValueError(f"{project}: expected one valid Azure Boards GitHub connection; found {len(valid)}")
    return valid[0]["id"], False


def _add_connection(ado, project: str, connection_id: str, repo_url: str) -> None:
    path = (f"{quote(project, safe='')}/_apis/githubconnections/"
            f"{quote(connection_id, safe='')}/reposBatch")
    response = _check(_request(ado.s, "POST", f"{ado.base}/{path}",
                               params={"api-version": CONNECTION_API},
                               json={"gitHubRepositoryUrls": [{"gitHubRepositoryUrl": repo_url}],
                                     "operationType": "add"}))
    result = response.json().get("value", [])
    if len(result) != 1 or result[0].get("errorMessage"):
        raise ValueError(f"Azure Boards connection failed: {result}")


def _ruleset_body(patterns: list[str], actions_app_id: int) -> dict:
    return {
        "name": RULESET_NAME,
        "target": "branch",
        "enforcement": "active",
        "conditions": {"ref_name": {"include": patterns, "exclude": []}},
        "rules": [
            {"type": "pull_request", "parameters": {
                "dismiss_stale_reviews_on_push": False, "require_code_owner_review": False,
                "require_last_push_approval": False, "required_approving_review_count": 0,
                "required_review_thread_resolution": False,
            }},
            {"type": "required_status_checks", "parameters": {
                "strict_required_status_checks_policy": False,
                "required_status_checks": [{"context": CHECK_NAME, "integration_id": actions_app_id}],
            }},
        ],
    }


def _existing_ruleset(gh, repo: str, actions_app_id: int) -> dict | None:
    path = f"{gh._repo_path(repo)}/rulesets"
    rulesets = _gh_pages(gh, path, includes_parents="false")
    matching = [r for r in rulesets if r.get("name") == RULESET_NAME]
    if len(matching) > 1:
        raise ValueError(f"{repo}: multiple rulesets named {RULESET_NAME!r}")
    if not matching:
        return None
    ruleset = _check(gh._call("GET", f"{path}/{matching[0]['id']}")).json()
    current = {rule["type"]: rule for rule in ruleset.get("rules", [])}
    expected = {rule["type"]: rule for rule in _ruleset_body([], actions_app_id)["rules"]}
    conditions = ruleset.get("conditions") or {}
    refs = conditions.get("ref_name") or {}
    if (current != expected or ruleset.get("bypass_actors") or ruleset.get("target") != "branch"
            or ruleset.get("enforcement") != "active" or set(conditions) != {"ref_name"}
            or set(refs) - {"include", "exclude"} or refs.get("exclude") or not refs.get("include")):
        raise ValueError(f"{repo}: existing {RULESET_NAME!r} ruleset was modified; refusing to overwrite it")
    return ruleset


def _check_merge_queues(gh, repo: str) -> None:
    for branch in gh.branch_heads(repo):
        path = f"{gh._repo_path(repo)}/rules/branches/{quote(branch, safe='')}"
        if any(rule.get("type") == "merge_queue" for rule in _gh_pages(gh, path)):
            raise ValueError(f"{repo}: merge queues are not supported by the Azure Boards check")


def _check_actions(gh, repo: str) -> None:
    permissions = _check(gh._call("GET", f"{gh._repo_path(repo)}/actions/permissions")).json()
    if permissions.get("enabled") is not True:
        raise ValueError(f"{repo}: GitHub Actions must be enabled before creating a required check")


def _existing_workflow(gh, repo: str, branch: str, content: str) -> bool:
    response = gh._call("GET", f"{gh._repo_path(repo)}/contents/{WORKFLOW_PATH}",
                        params={"ref": branch})
    if response.status_code == 404:
        return False
    data = _check(response).json()
    existing = base64.b64decode(data["content"]).decode("utf-8")
    if existing != content:
        raise ValueError(f"{repo}: {WORKFLOW_PATH} already exists with different content")
    return True


def _verify_token(org_url: str, token: str) -> None:
    with requests.Session() as session:
        session.auth = ("", token)
        response = _request(session, "POST", f"{org_url}/_apis/wit/wiql",
                            params={"api-version": "7.1"}, allow_redirects=False,
                            json={"query": "SELECT [System.Id] FROM WorkItems WHERE [System.Id] = 0"})
        if response.status_code != 200:
            raise ValueError(f"Azure Boards token verification failed (HTTP {response.status_code})")
        result = response.json()
        if result.get("queryType") != "flat" or not isinstance(result.get("workItems"), list):
            raise ValueError("Azure Boards token verification returned an unexpected response")


def run(context: MigrationContext, dry_run: bool, rows: list[dict]) -> int:
    cfg, ado, gh = context.cfg, context.ado, context.gh
    org_url = cfg.ado_org_url.rstrip("/")
    parsed = urlsplit(org_url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("ADO_ORG_URL must be an HTTPS Azure DevOps organization URL")
    content = TEMPLATE.read_text(encoding="utf-8").replace("{{ADO_ORG_URL}}", json.dumps(org_url))
    report, failures = [], 0
    token = os.getenv("AZURE_BOARDS_READ_TOKEN", "").strip()
    policies_by_project = {}
    targets = Counter(row["gh_repo"].casefold() for row in rows)
    verified_token = False
    actions_app_id = None

    for row in rows:
        project, repo = row["ado_project"], row["gh_repo"]
        entry = {"ado_project": project, "ado_repo": row["ado_repo"], "gh_repo": repo,
                 "branches": "", "status": "", "detail": ""}
        report.append(entry)
        try:
            if targets[repo.casefold()] > 1:
                raise ValueError(f"Duplicate target repository {repo}; refusing to combine policy scopes")
            if project not in policies_by_project:
                policies_by_project[project] = ado._paged(
                    f"{ado.base}/{quote(project, safe='')}/_apis/policy/configurations",
                    {"api-version": "7.1", "policyType": POLICY_TYPE})
            patterns = policy_patterns(policies_by_project[project], row)
            entry["branches"] = "; ".join(patterns)
            if not patterns:
                entry.update(status="skipped", detail="no blocking work-item policy")
                continue
            if not token:
                raise ValueError("Set AZURE_BOARDS_READ_TOKEN to a dedicated work-item read token")
            if token == cfg.ado_pat:
                raise ValueError("AZURE_BOARDS_READ_TOKEN must differ from the migration ADO_PAT")
            if not verified_token:
                _verify_token(org_url, token)
                verified_token = True
            if dry_run:
                output.WORKFLOW_PREVIEWS.mkdir(parents=True, exist_ok=True)
                (output.WORKFLOW_PREVIEWS / f"step2_{repo}_azure-boards-work-item.yml").write_text(
                    content, encoding="utf-8", newline="\n")
            info = gh.repo(repo)
            if info is None:
                if dry_run:
                    entry.update(status="dry-run", detail="configure gate after repository migration")
                    continue
                raise ValueError(f"GitHub repository {repo} not found")
            if actions_app_id is None:
                actions_app_id = _check(gh._call("GET", "/apps/github-actions")).json()["id"]
            connection_id, connected = _connection(ado, project, info["html_url"])
            _check_actions(gh, repo)
            _check_merge_queues(gh, repo)
            workflow_exists = _existing_workflow(gh, repo, info["default_branch"], content)
            ruleset = _existing_ruleset(gh, repo, actions_app_id)
            if dry_run:
                entry.update(status="dry-run", detail="connect repository, install workflow and require check")
                continue
            if not connected:
                _add_connection(ado, project, connection_id, info["html_url"])
                _, connected = _connection(ado, project, info["html_url"])
                if not connected:
                    raise ValueError("Azure Boards connection could not be verified")
            gh.set_secret(gh.scope_path("repo", repo), "AZURE_BOARDS_READ_TOKEN", token, {})
            if not workflow_exists:
                status = gh.create_file(repo, WORKFLOW_PATH, content, "Add Azure Boards work-item check")
                if status != "created" or not _existing_workflow(gh, repo, info["default_branch"], content):
                    raise ValueError("Azure Boards workflow could not be verified")
            path = f"{gh._repo_path(repo)}/rulesets"
            body = _ruleset_body(patterns, actions_app_id)
            if ruleset:
                result = _check(gh._call("PUT", f"{path}/{ruleset['id']}", json=body)).json()
            else:
                result = _check(gh._call("POST", path, json=body)).json()
            refs = (result.get("conditions") or {}).get("ref_name") or {}
            rules = {rule["type"]: rule for rule in result.get("rules", [])}
            checks = (rules.get("required_status_checks") or {}).get("parameters", {}).get(
                "required_status_checks", [])
            if (result.get("enforcement") != "active" or result.get("target") != "branch"
                    or set(refs.get("include") or []) != set(patterns) or refs.get("exclude")
                    or "pull_request" not in rules
                    or {"context": CHECK_NAME, "integration_id": actions_app_id} not in checks):
                raise ValueError(f"{repo}: GitHub did not confirm the requested active ruleset")
            entry.update(status="created" if not ruleset else "updated",
                         detail="Azure Boards connection and required check configured")
        except (ApiError, ValueError, requests.RequestException) as exc:
            failures += 1
            entry.update(status="failed", detail=str(exc))
            log.error("Azure Boards gate for %s failed: %s", repo, exc)
    write_report(output.ROOT / "progress" / "step2_work_item_gates.csv", report,
                 ["ado_project", "ado_repo", "gh_repo", "branches", "status", "detail"])
    return failures
