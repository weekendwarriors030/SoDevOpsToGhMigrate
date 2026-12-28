"""Prepare migration pull requests and golden-path workflows for selected repos.

Per repo, the type of application is detected from the files in the migrated GitHub repo:
  nuget       .NET library (.csproj without Web SDK)
  dotnet-ci   .NET application (.csproj with Microsoft.NET.Sdk.Web or OutputType Exe)
  container   repo with a Dockerfile
Other types (Azure Function, Python, Node, unknown) have no golden path yet.

With a golden path, each ADO pipeline gets a workflow that calls the shared reusable workflow
in GOLDEN_PATH_REPO (default: pipeline-templates), e.g.
    uses: <org>/pipeline-templates/.github/workflows/nuget.yml@main
All golden-path workflows of a repo are proposed in ONE pull request (branch
migratie/golden-path), so a person reviews them before they replace the ADO pipeline.
The pull request runs the workflow right away, so you see whether it's green before merging.
Use --direct to commit straight to the default branch instead.

Placeholder workflows are currently disabled. Step 5 also proposes Azure Pipelines template
source updates, a basic PR validation workflow, and CODEOWNERS in a date-stamped PR.

Either way the workflow has the ADO pipeline's name (file .github/workflows/<pipeline-name>.yml).
Golden-path workflows proposed as a pull request become available after the pull request is merged.

Run it after step 4. Pipelines that already have a workflow with the same name are skipped.
Before starting, the golden paths are checked in GOLDEN_PATH_REPO; a missing one is treated as
"no golden path" instead of creating workflows that would fail.
Dry runs write previews to output/gh/workflows/step5_<repo>_<file>.yml.
Rewritten Azure Pipelines YAML previews are written to output/ado/pipelines/;
the migration PR keeps each file at its existing repository path so ADO continues to use it.

.env settings (all optional):
    GOLDEN_PATH_REPO=pipeline-templates    repo with the reusable workflows (same org)
    GOLDEN_PATH_REF=main                   branch or tag of that repo

Usage:
    python run_migration.py --steps 5 --wave 1 --dry-run
    python run_migration.py --steps 5 --wave 1
    python run_migration.py --steps 5 --wave 1 --rewrite-default-branch main
    python run_migration.py --steps 5 --wave 1 --direct     # no pull request
"""

from __future__ import annotations

import base64
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from requests.exceptions import RequestException
from ruamel.yaml.error import YAMLError

from .. import output
from ..ado_client import AdoClient
from ..cli_helpers import write_report
from ..github_client import GhClient
from ..http import ApiError, _check
from ..logging_config import log
from ..migration_context import MigrationContext
from ..naming import gh_name, slugify
from ..pipeline_yaml import rewrite_branch_references_yaml, transform_yaml
from ..repo_index import RepoIndex
from ..repo_status import key as status_key, load as load_status, save as save_status
from ..secret_files import is_split_entry, read_json_file

# archetype -> file in GOLDEN_PATH_REPO/.github/workflows/
# GOLDEN_PATHS = {"nuget": "nuget.yml", "dotnet-ci": "dotnet-ci.yml", "container": "container.yml"}
GOLDEN_PATHS = []
# A called workflow may only use the permissions the caller grants it, so the caller job has to
# grant what the golden path's jobs request (nuget/container: packages: write, for publishing).
GOLDEN_PERMISSIONS = {
    "nuget": {"contents": "read", "packages": "write"},
    "container": {"contents": "read", "packages": "write"},
    "dotnet-ci": {"contents": "read"},
}
PR_BRANCH = "migratie/golden-path"


# --------------------------------------------------------------------------- variables

def used_variables(project: str, d: dict, groups: dict[int, dict],
                   authorized: dict[int, set[int]], secrets_file: dict) -> dict[str, bool]:
    """{GH_NAME: is_secret} for the pipeline's own variables and its variable groups."""
    used: dict[str, bool] = {}

    def add(name: str, secret: bool) -> None:
        used[gh_name(name)] = used.get(gh_name(name), False) or secret

    group_ids = {g["id"] for g in d.get("variableGroups") or []}
    group_ids |= {gid for gid, pipeline_ids in authorized.items() if d["id"] in pipeline_ids}
    for gid in group_ids:
        g = groups.get(gid)
        if not g:
            continue
        entry = (secrets_file.get("variableGroups") or {}).get(f"{project}/{g['name']}", {})
        file_secrets = entry.get("secrets", {}) if is_split_entry(entry) else {}
        for name, meta in (g.get("variables") or {}).items():
            add(name, g.get("type") == "AzureKeyVault" or bool((meta or {}).get("isSecret"))
                or name in file_secrets)
    entry = (secrets_file.get("pipelines") or {}).get(f"{project}/{d['name']}", {})
    if is_split_entry(entry):
        for name in entry.get("variables") or {}:
            add(name, False)
        for name in entry.get("secrets") or {}:
            add(name, True)
    for name, meta in (d.get("variables") or {}).items():
        add(name, bool((meta or {}).get("isSecret")))
    return dict(sorted(used.items()))


def env_lines(used: dict[str, bool], variables: set[str], secrets: set[str],
              indent: str, comment: bool = False) -> list[str]:
    """env: entries (or comments) for the variables/secrets a pipeline uses."""
    lines = []
    prefix = f"{indent}# " if comment else indent
    for name, is_secret in used.items():
        in_secrets, in_vars = name in secrets, name in variables
        if (is_secret and in_secrets) or (in_secrets and not in_vars):
            lines.append(f"{prefix}{name}: ${{{{ secrets.{name} }}}}")
        elif in_vars:
            lines.append(f"{prefix}{name}: ${{{{ vars.{name} }}}}")
        else:
            lines.append(f"{indent}# {name}: not found in GitHub - run step 4 / check {output.SECRETS.as_posix()}")
    return lines


# --------------------------------------------------------------------------- detection

def detect(gh: GhClient, repo: str, branch: str) -> tuple[str, dict, str]:
    """(archetype, golden-path inputs, reason) from the files in the GitHub repo."""
    resp = gh._call("GET", f"{gh._repo_path(repo)}/git/trees/{quote(branch, safe='')}",
                    params={"recursive": "1"})
    if resp.status_code in (404, 409):  # 409: empty repo
        return "unknown", {}, "no files found"
    files = [t["path"] for t in _check(resp).json().get("tree", []) if t.get("type") == "blob"]

    def read(path: str) -> str:
        r = gh._call("GET", f"{gh._repo_path(repo)}/contents/{quote(path)}",
                     params={"ref": branch})
        return base64.b64decode(_check(r).json().get("content", "")).decode("utf-8", "replace")

    def parent(path: str) -> str:
        return path.rsplit("/", 1)[0] if "/" in path else "."

    dockerfiles = sorted(f for f in files if f.rsplit("/", 1)[-1].startswith("Dockerfile"))
    if dockerfiles:
        d = dockerfiles[0]
        return "container", {"dockerfile": d, "context": parent(d)}, f"{d} found"

    csprojs = [f for f in files if f.endswith(".csproj")]
    if csprojs:
        apps = [f for f in csprojs if "test" not in f.rsplit("/", 1)[-1].lower()] or csprojs
        text = {f: read(f) for f in apps}
        tfm = re.search(r"<TargetFrameworks?>\s*net(\d+)\.", "".join(text.values()))
        params = {"dotnet-version": f"{tfm.group(1)}.x"} if tfm else {}
        for f, t in text.items():
            if "AzureFunctionsVersion" in t:
                return "azure-function", {}, f"{f} is an Azure Function"
        for f, t in text.items():
            if "Microsoft.NET.Sdk.Web" in t or "<OutputType>Exe" in t:
                params.update({"publish-project": f, "artifact-name": repo})
                return "dotnet-ci", params, f"{f} is an application"
        return "nuget", params, f"{apps[0]} is a library"

    names = {f.rsplit("/", 1)[-1] for f in files}
    if "package.json" in names:
        return "node", {}, "package.json found"
    if names & {"pyproject.toml", "requirements.txt"} or any(f.endswith(".py") for f in files):
        return "python", {}, "Python files found"
    return "unknown", {}, "no known project type found"


# --------------------------------------------------------------------------- rendering

def render_golden(project: str, d: dict, archetype: str, params: dict, uses: str,
                  branch: str, environment: str | None, used: dict[str, bool],
                  variables: set[str], secrets: set[str]) -> str:
    lines = [
        f"# Golden path '{archetype}' for Azure DevOps pipeline {json.dumps(d['name'])} "
        f"(project {json.dumps(project)}, pipeline id {d['id']}).",
        "# Created by the migration tool. The build logic lives in the golden path.",
        f"name: {json.dumps(d['name'])}",
        "",
        "on:",
        "  push:",
        f"    branches: [{json.dumps(branch)}]",
        "  pull_request:",
        "  workflow_dispatch:",
        "",
        "jobs:",
        "  build:",
        f"    uses: {uses}",
    ]
    perms = GOLDEN_PERMISSIONS.get(archetype)
    if perms:
        lines.append("    permissions:")
        lines += [f"      {k}: {v}" for k, v in perms.items()]
    if params:
        lines.append("    with:")
        lines += [f"      {k}: {json.dumps(v)}" for k, v in params.items()]
    lines.append("    secrets: inherit")
    if used:
        lines.append("    # Variables/secrets of the ADO pipeline; add them to the golden path"
                     " inputs if the build needs them:")
        lines += env_lines(used, variables, secrets, "    ", comment=True)
    if environment:
        lines.append(f"    # The ADO pipeline had GitHub environment {json.dumps(environment)}.")
    return "\n".join(lines) + "\n"


def render_placeholder(project: str, d: dict, environment: str | None, used: dict[str, bool],
                       variables: set[str], secrets: set[str], reason: str) -> str:
    lines = [
        f"# Placeholder for Azure DevOps pipeline {json.dumps(d['name'])} "
        f"(project {json.dumps(project)}, pipeline id {d['id']}).",
        f"# No golden path: {reason}.",
        "# Created by the migration tool - replace the steps with the converted "
        "pipeline.",
        f"name: {json.dumps(d['name'])}",
        "",
        "on:",
        "  workflow_dispatch:",
        "",
        "jobs:",
        "  placeholder:",
        "    runs-on: ubuntu-latest",
    ]
    if environment:
        lines.append(f"    environment: {json.dumps(environment)}")
    if used:
        lines.append("    env:")
        lines += env_lines(used, variables, secrets, "      ")
    lines += ["    steps:",
              '      - run: echo "Placeholder workflow - replace with the converted pipeline"']
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- GitHub writes

def existing_workflow(gh: GhClient, repo: str, base: str, pipeline: str) -> dict | None:
    """The repo's workflow for this pipeline, if its file is on the default branch.

    GitHub's workflow list also keeps workflows that only ran on a pull-request branch, even
    after that branch is deleted, so the file itself is checked on the default branch.
    """
    slug = slugify(pipeline)
    for w in gh.workflows(repo):
        if (w.get("name", "").lower() == pipeline.lower()
                or os.path.splitext(os.path.basename(w.get("path", "")))[0] == slug):
            resp = gh._call("GET", f"{gh._repo_path(repo)}/contents/{quote(w['path'])}",
                            params={"ref": base})
            if resp.ok:
                return w
    return None


def available_golden_paths(gh: GhClient, repo: str, ref: str) -> dict[str, str]:
    """Golden paths that really exist in the templates repo."""
    found = {}
    for archetype, file in GOLDEN_PATHS.items():
        resp = gh._call("GET", f"{gh._repo_path(repo)}/contents/.github/workflows/{file}",
                        params={"ref": ref})
        if resp.ok:
            found[archetype] = file
        else:
            log.warning("Golden path %s not found in %s/%s@%s (HTTP %s): '%s' repos get a "
                        "placeholder", file, gh.org, repo, ref, resp.status_code, archetype)
    return found


def ensure_branch(gh: GhClient, repo: str, base: str, branch: str = PR_BRANCH) -> None:
    rp = gh._repo_path(repo)
    if gh._call("GET", f"{rp}/git/ref/heads/{quote(branch, safe='')}").ok:
        return
    sha = _check(gh._call("GET", f"{rp}/git/ref/heads/{quote(base, safe='')}")).json()["object"]["sha"]
    _check(gh._call("POST", f"{rp}/git/refs", json={"ref": f"refs/heads/{branch}", "sha": sha}))


def put_file(gh: GhClient, repo: str, path: str, content: str, message: str, branch: str) -> str:
    body = {"message": message, "content": base64.b64encode(content.encode()).decode(),
            "branch": branch}
    existing = gh._call("GET", f"{gh._repo_path(repo)}/contents/{quote(path)}",
                        params={"ref": branch})
    if existing.ok:
        current = _check(existing).json()
        current_content = base64.b64decode(current.get("content", "")).decode("utf-8", "replace")
        if current_content == content:
            return "unchanged"
        body["sha"] = current["sha"]
    elif existing.status_code != 404:
        _check(existing)
    resp = gh._call("PUT", f"{gh._repo_path(repo)}/contents/{quote(path)}", json=body)
    _check(resp)
    return "updated" if "sha" in body else "created"


def ensure_pull_request(gh: GhClient, repo: str, base: str, body: str,
                        *, branch: str = PR_BRANCH,
                        title: str = "GitHub Actions workflows (golden path)") -> str:
    rp = gh._repo_path(repo)
    resp = gh._call("POST", f"{rp}/pulls", json={
        "title": title, "head": branch, "base": base,
        "body": body})
    if resp.status_code == 422:
        existing = _check(gh._call("GET", f"{rp}/pulls", params={
            "head": f"{gh.org}:{branch}", "state": "open"})).json()
        if existing:
            return existing[0]["html_url"]
    return _check(resp).json()["html_url"]


def migration_template(name: str) -> str:
    path = Path(__file__).resolve().parents[2] / "templates" / "step5" / name
    return path.read_text(encoding="utf-8")


def prepare_repository_migration(ado: AdoClient, gh: GhClient, repo: str, base: str,
                                yaml_paths: dict[str, str], source_index: RepoIndex,
                                gh_org: str, endpoint_id: str,
                                teams: str, default_branch: str | None = None,
                                assume_repo_exists: bool = False
                                ) -> tuple[dict[str, tuple[str, str]], list[dict]]:
    """Prepare YAML, CODEOWNERS and validation workflow changes for one repo."""
    files: dict[str, tuple[str, str]] = {}
    report = []
    if not assume_repo_exists and gh.repo(repo) is None:
        return files, [{"gh_repo": repo, "path": "", "status": "repo-missing",
                        "detail": "GitHub repository not found"}]

    for path, project in sorted(yaml_paths.items()):
        response = gh._call("GET", f"{gh._repo_path(repo)}/contents/{quote(path)}",
                            params={"ref": base})
        if response.status_code == 404:
            report.append({"gh_repo": repo, "path": path, "status": "file-missing",
                           "detail": f"pipeline YAML not found on {base}"})
            continue
        text = base64.b64decode(_check(response).json().get("content", "")).decode(
            "utf-8", "replace")

        def resolve(source_project: str, source_repo: str):
            return source_index.for_name(source_project, source_repo)

        try:
            endpoint_name = (ado.service_endpoint_name(project, endpoint_id)
                             if endpoint_id else "")
            transformed, changed, refs = transform_yaml(
                text, project, resolve, gh_org, endpoint_name, default_branch
            )
        except YAMLError as exc:
            report.append({"gh_repo": repo, "path": path, "status": "parse-error",
                           "detail": str(exc).splitlines()[0] if str(exc) else "invalid YAML"})
            continue
        for ref in refs:
            status = ref.get("status", "unchanged")
            detail = (f"{ref.get('type') or '(implicit type)'} "
                      f"{ref.get('source_candidate') or '(unnamed)'}"
                      f" -> {ref.get('github_name', '')}")
            if ref.get("source_inferred"):
                detail += " (source inferred from project and repository alias)"
            if not ref.get("template_reference"):
                detail += " (resource alias is not used by a template include)"
            report.append({"gh_repo": repo, "path": path, "alias": ref.get("alias", ""),
                           "status": status, "detail": detail})
        if changed:
            files[path] = (transformed, "Migrate Azure Pipelines repository resources")

    tree = gh._call("GET", f"{gh._repo_path(repo)}/git/trees/{quote(base, safe='')}",
                    params={"recursive": "1"})
    existing_paths = {item.get("path") for item in _check(tree).json().get("tree", [])
                      if item.get("type") == "blob"}

    if default_branch:
        workflow_paths = sorted(
            path for path in existing_paths
            if path.startswith(".github/workflows/")
            and path.lower().endswith((".yml", ".yaml"))
        )
        for path in workflow_paths:
            response = gh._call("GET", f"{gh._repo_path(repo)}/contents/{quote(path)}",
                                params={"ref": base})
            if response.status_code == 404:
                continue
            content = base64.b64decode(_check(response).json().get("content", "")).decode(
                "utf-8", "replace")
            if path in files:
                content = files[path][0]
            try:
                rewritten, changed = rewrite_branch_references_yaml(content, default_branch)
            except YAMLError as exc:
                report.append({"gh_repo": repo, "path": path, "status": "parse-error",
                               "detail": str(exc).splitlines()[0] if str(exc) else "invalid YAML"})
                continue
            if changed:
                files[path] = (rewritten, "Update workflow branch references")

    if ".github/workflows/basic-validation.yml" not in existing_paths:
        content = migration_template("basic-validation.yml").replace(
            "@@BASE_BRANCH@@", default_branch or base)
        files[".github/workflows/basic-validation.yml"] = (
            content, "Add basic GitHub Actions PR validation")

    work_item_workflow = ".github/workflows/pr-work-item-reference.yml"
    if work_item_workflow not in existing_paths:
        content = migration_template("pr-work-item-reference.yml").replace(
            "@@BASE_BRANCH@@", json.dumps(default_branch or base))
        files[work_item_workflow] = (content, "Require an Azure Boards reference on pull requests")

    codeowners_paths = {"CODEOWNERS", ".github/CODEOWNERS", "docs/CODEOWNERS"}
    if not existing_paths.intersection(codeowners_paths):
        owner_list = [part.strip() for part in (teams or "").split(";") if part.strip()]
        owners = " ".join(owner if owner.startswith("@") else f"@{gh_org}/{owner}"
                           for owner in owner_list)
        if owners:
            content = migration_template("CODEOWNERS").replace("@@OWNERS@@", owners)
            files["CODEOWNERS"] = (content, "Add CODEOWNERS")
        else:
            report.append({"gh_repo": repo, "path": "CODEOWNERS", "status": "no-teams",
                           "detail": "no gh_teams configured; CODEOWNERS not generated"})

    return files, report


# --------------------------------------------------------------------------- main

def run(args, context: MigrationContext) -> int:
    cfg, ado, gh = context.cfg, context.ado, context.gh
    selected = context.selected
    index = RepoIndex(selected)
    secrets_file = read_json_file(output.SECRETS)

    templates_repo = os.getenv("GOLDEN_PATH_REPO") or "pipeline-templates"
    templates_ref = os.getenv("GOLDEN_PATH_REF") or "main"
    golden = available_golden_paths(gh, templates_repo, templates_ref)
    log.info("Golden paths in %s/%s@%s: %s", cfg.gh_org, templates_repo, templates_ref,
             ", ".join(golden) or "none")

    report, failures = [], 0
    detected: dict[str, tuple[str, dict, str]] = {}
    pr_files: dict[str, list[tuple[str, str, dict]]] = {}  # repo -> [(path, content, entry)]
    pipeline_yaml_paths: dict[str, dict[str, str]] = {}
    stamp = datetime.now(timezone.utc)
    migration_branch = f"gh-migration" #-{stamp.strftime('%Y%m%dT%H%M%SZ')}"
    migration_title = f"[{stamp.strftime('%Y-%m-%d %H:%M UTC')}] GitHub migration preparation"

    requested_default_branch = getattr(args, "rewrite_default_branch", None)
    default_branches: dict[str, tuple[str, str]] = {}
    branch_failures: dict[str, str] = {}
    status_rows = load_status() if requested_default_branch else []
    status_by_source = {status_key(row): row for row in status_rows}
    status_changed = False
    if requested_default_branch:
        requested_default_branch = requested_default_branch.strip()
        if not requested_default_branch:
            raise SystemExit("--rewrite-default-branch requires a branch name")
        source_by_repo = {row["gh_repo"]: row for row in selected}
        for repo in dict.fromkeys(row["gh_repo"] for row in selected):
            source_row = source_by_repo[repo]
            status_entry = status_by_source.get(status_key(source_row), {})
            ado_branch = (status_entry.get("ado_default_branch") or "").strip()
            ado_branch = ado_branch.removeprefix("refs/heads/")
            if ado_branch == requested_default_branch:
                default_branches[repo] = (requested_default_branch, requested_default_branch)
                report.append({"gh_repo": repo, "pipeline": "default branch", "type": "branch",
                               "status": "unchanged",
                               "detail": "ADO inventory already matches; skipped GitHub branch check"})
                if (not args.dry_run and status_entry
                        and status_entry.get("gh_default_branch") != requested_default_branch):
                    status_entry["gh_default_branch"] = requested_default_branch
                    status_changed = True
                continue
            info = gh.repo(repo)
            if info is None:
                continue
            current = info["default_branch"]
            if args.dry_run:
                default_branches[repo] = (current, requested_default_branch)
                report.append({"gh_repo": repo, "pipeline": "default branch", "type": "branch",
                               "status": "dry-run",
                               "detail": f"would set default branch {current} -> "
                                         f"{requested_default_branch}"})
                continue
            try:
                gh.rename_default_branch(repo, current, requested_default_branch)
                default_branches[repo] = (requested_default_branch, requested_default_branch)
                branch_status = "unchanged" if current == requested_default_branch else "updated"
                report.append({"gh_repo": repo, "pipeline": "default branch", "type": "branch",
                               "status": branch_status,
                               "detail": f"default branch: {current} -> {requested_default_branch}"})
                if status_row := status_by_source.get(status_key(source_row)):
                    if status_row.get("gh_default_branch") != requested_default_branch:
                        status_row["gh_default_branch"] = requested_default_branch
                        status_changed = True
                log.info("[%s] %s default branch %s -> %s", branch_status, repo, current,
                         requested_default_branch)
            except (ApiError, RequestException) as exc:
                branch_failures[repo] = str(exc)
                failures += 1
                report.append({"gh_repo": repo, "pipeline": "default branch", "type": "branch",
                               "status": "failed", "detail": str(exc)[:300]})
                log.error("Could not set %s default branch to %s: %s",
                          repo, requested_default_branch, exc)
        if status_changed:
            save_status(status_rows)

    def repo_default_branch(repo: str) -> str:
        if repo in default_branches:
            return default_branches[repo][1]
        info = gh.repo(repo)
        if info is None:
            raise ApiError(f"GitHub repository {repo} not found")
        return info["default_branch"]

    for project in sorted({r["ado_project"] for r in selected}):
        log.info("Project: %s", project)
        groups = {g["id"]: g for g in ado.variable_groups(project)}
        authorized: dict[int, set[int]] = {}
        for gid in groups:
            perms = ado.group_pipeline_permissions(project, gid)
            if not (perms.get("allPipelines") or {}).get("authorized"):
                authorized[gid] = {p["id"] for p in perms.get("pipelines") or []
                                   if p.get("authorized")}
        planned_paths: set[tuple[str, str]] = set()
        for d in ado.all_build_definitions(project):
            row = index.for_definition(project, d)
            if not row:
                continue
            repo = row["gh_repo"]
            process = d.get("process") or {}
            yaml_path = process.get("yamlFilename")
            if yaml_path:
                pipeline_yaml_paths.setdefault(repo, {})[yaml_path] = project
            path = f".github/workflows/{slugify(d['name'])}.yml"
            if (repo, path) in planned_paths:
                path = f".github/workflows/{slugify(d['name'])}-{d['id']}.yml"
            planned_paths.add((repo, path))
            entry = {"ado_project": project, "pipeline": d["name"], "gh_repo": repo, "path": path}

            if repo in branch_failures:
                report.append({**entry, "type": "branch", "status": "failed",
                               "detail": branch_failures[repo]})
                continue
            if repo in default_branches:
                source_base, target_base = default_branches[repo]
            else:
                info = gh.repo(repo)
                if info is None:
                    report.append({**entry, "type": "", "status": "skipped",
                                   "detail": "GitHub repo not found"})
                    log.warning("[skipped] %s: GitHub repo %s not found", d["name"], repo)
                    continue
                source_base, target_base = default_branches.get(
                    repo, (info["default_branch"], info["default_branch"]))
            base = source_base
            existing = existing_workflow(gh, repo, base, d["name"])
            if existing:
                status = "exists"
                if args.trigger and not args.dry_run:
                    try:
                        gh.dispatch_workflow(repo, existing["path"])
                        status = "exists, triggered"
                    except ApiError as e:
                        status, failures = "trigger failed", failures + 1
                        log.error("%s: %s", d["name"], e)
                report.append({**entry, "path": existing["path"], "type": "", "status": status,
                               "detail": "workflow already exists"})
                log.info("[%s] %s -> %s", status, d["name"], repo)
                continue

            if repo not in detected:
                try:
                    detected[repo] = detect(gh, repo, base)
                except ApiError as e:
                    detected[repo] = ("unknown", {}, f"detection failed: {e}")
                log.info("%s: %s (%s)", repo, detected[repo][0], detected[repo][2])
            archetype, params, reason = detected[repo]

            if archetype not in golden:
                why = (f"golden path '{archetype}' missing in {templates_repo}"
                       if archetype in GOLDEN_PATHS else f"'{archetype}' ({reason})")
                report.append({**entry, "type": "placeholder", "status": "placeholder-disabled",
                               "detail": f"placeholder workflow generation disabled: {why}"})
                log.info("[placeholder-disabled] %s -> %s/%s", d["name"], repo, path)
                continue

            environment = d["name"] if d["name"] in gh.environments(repo) else None
            variables, secrets = gh.repo_visible_names(repo, environment)
            used = used_variables(project, d, groups, authorized, secrets_file)
            missing = sum(1 for line in env_lines(used, variables, secrets, "")
                          if "not found in GitHub" in line)
            detail = f"{archetype} ({reason}); {len(used)} variables/secrets"
            if missing:
                detail += f", {missing} not found in GitHub"
            if environment:
                detail += f", environment '{environment}'"

            uses = (f"{cfg.gh_org}/{templates_repo}/.github/workflows/"
                    f"{golden[archetype]}@{templates_ref}")
            content = render_golden(project, d, archetype, params, uses, target_base, environment,
                                    used, variables, secrets)
            kind = "golden path"
            entry["type"] = kind

            if args.dry_run:
                output.WORKFLOW_PREVIEWS.mkdir(parents=True, exist_ok=True)
                preview = output.WORKFLOW_PREVIEWS / f"step5_{repo}_{os.path.basename(path)}"
                preview.write_text(content, encoding="utf-8", newline="\n")
                report.append({**entry, "status": "dry-run", "detail": detail})
                log.info("[dry-run] %s -> %s/%s: %s (%s)", d["name"], repo, path, kind, detail)
                continue

            if kind == "golden path" and not args.direct:
                pr_files.setdefault(repo, []).append((path, content, {**entry, "detail": detail}))
                continue

            try:
                message = f"Add golden-path workflow ({archetype}) for ADO pipeline {d['name']}"
                status = gh.create_file(repo, path, content, message)
                if args.trigger:
                    gh.dispatch_workflow(repo, path)
                    status += ", triggered"
            except ApiError as e:
                status, failures = "failed", failures + 1
                log.error("%s: %s", d["name"], e)
            report.append({**entry, "status": status, "detail": detail})
            log.info("[%s] %s -> %s/%s: %s (%s)", status, d["name"], repo, path, kind, detail)

    # Prepare a single migration PR per repository with its Azure YAML edits and base files.
    migration_files: dict[str, dict[str, tuple[str, str]]] = {}
    template_report = []
    source_index = RepoIndex(context.all_rows)
    selected_by_repo = {row["gh_repo"]: row for row in selected}
    for repo, repo_row in selected_by_repo.items():
        if repo in branch_failures:
            continue
        if repo in default_branches:
            source_base = default_branches[repo][0]
        else:
            info = gh.repo(repo)
            if info is None:
                failures += 1
                template_report.append({"gh_repo": repo, "path": "", "alias": "",
                                        "status": "repo-missing", "detail": "GitHub repository not found"})
                continue
            source_base = default_branches.get(
                repo, (info["default_branch"], info["default_branch"]))[0]
        try:
            files, refs = prepare_repository_migration(
                ado, gh, repo, source_base,
                pipeline_yaml_paths.get(repo, {}), source_index, cfg.gh_org,
                cfg.ado_github_service_connection_id,
                repo_row.get("gh_teams", ""),
                default_branch=requested_default_branch,
                assume_repo_exists=(repo in default_branches),
            )
        except (ApiError, RequestException, ValueError, KeyError) as exc:
            failures += 1
            template_report.append({"gh_repo": repo, "path": "", "alias": "",
                                    "status": "failed", "detail": str(exc)[:300]})
            log.error("Could not prepare migration files for %s: %s", repo, exc)
            continue

        for ref in refs:
            template_report.append(ref)
            if ref.get("status") in {
                "unmapped", "missing-endpoint", "file-missing", "parse-error", "no-teams"
            }:
                failures += 1
        if not files:
            continue
        migration_files[repo] = files
        if args.dry_run:
            for path, (content, _) in files.items():
                safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{repo}_{path}")
                if path in pipeline_yaml_paths.get(repo, {}):
                    preview_root = output.ADO_PIPELINE_PREVIEWS
                elif path.startswith(".github/workflows/"):
                    preview_root = output.WORKFLOW_PREVIEWS
                else:
                    preview_root = output.GH_MIGRATION_PREVIEWS
                preview_root.mkdir(parents=True, exist_ok=True)
                preview = preview_root / f"step5_migration_{safe_name}"
                preview.write_text(content, encoding="utf-8", newline="\n")
                report.append({"ado_project": repo_row["ado_project"],
                               "pipeline": "migration files", "gh_repo": repo, "path": path,
                               "type": "migration", "status": "dry-run",
                               "detail": f"would add to {migration_branch}; PR title: {migration_title}"})

    write_report(output.ROOT / "progress" / "step5_template_refs.csv", template_report,
                 ["gh_repo", "path", "alias", "status", "detail"])

    if not args.dry_run:
        for repo, files in migration_files.items():
            try:
                base = repo_default_branch(repo)
                ensure_branch(gh, repo, base, migration_branch)
                statuses = {
                    path: put_file(gh, repo, path, content, message, migration_branch)
                    for path, (content, message) in files.items()
                }
                body = "\n".join([
                    "This PR adds the repository migration files and updates mapped Azure "
                    "Pipelines repository resources.",
                    "",
                    "Files: " + ", ".join(f"`{path}`" for path in files),
                    "",
                    "Review the Azure repository mappings and the workflow/CODEOWNERS content "
                    "before merging.",
                ])
                url = ensure_pull_request(gh, repo, base, body,
                                          branch=migration_branch, title=migration_title)
                for path, (_, message) in files.items():
                    report.append({"ado_project": selected_by_repo[repo]["ado_project"],
                                   "pipeline": "migration files", "gh_repo": repo, "path": path,
                                   "type": "migration", "status": f"pull request ({statuses[path]})",
                                   "detail": f"{message}; {url}"})
            except (ApiError, RequestException, KeyError, ValueError) as exc:
                failures += len(files)
                log.error("Could not create migration PR for %s: %s", repo, exc)
                for path in files:
                    report.append({"ado_project": selected_by_repo[repo]["ado_project"],
                                   "pipeline": "migration files", "gh_repo": repo, "path": path,
                                   "type": "migration", "status": "failed",
                                   "detail": str(exc)[:300]})

    # One pull request per repo with all its golden-path workflows
    for repo, files in pr_files.items():
        archetype, params, reason = detected[repo]
        try:
            base = repo_default_branch(repo)
            ensure_branch(gh, repo, base)
            statuses = [put_file(gh, repo, path, content,
                                 f"Add golden-path workflow ({archetype}) for ADO pipeline "
                                 f"{entry['pipeline']}", PR_BRANCH)
                        for path, content, entry in files]
            body = "\n".join([
                "Created by step 5 of the ADO -> GitHub migration.",
                "",
                f"- Detected type: **{archetype}** ({reason})",
                f"- Golden path: `{GOLDEN_PATHS[archetype]}` in `{templates_repo}@{templates_ref}`",
                f"- Inputs: `{json.dumps(params)}`",
                "- Workflows: " + ", ".join(f"`{p}`" for p, _, _ in files),
                "",
                "The workflows run on this pull request. Please review, and merge when green.",
            ])
            url = ensure_pull_request(gh, repo, base, body)
            for (path, _, entry), st in zip(files, statuses):
                report.append({**entry, "status": f"pull request ({st})",
                               "detail": f"{entry['detail']}; {url}"})
                log.info("[pull request] %s -> %s/%s: %s", entry["pipeline"], repo, path, url)
        except ApiError as e:
            failures += len(files)
            log.error("%s: %s", repo, e)
            for path, _, entry in files:
                report.append({**entry, "status": "failed", "detail": str(e)[:300]})

    write_report(output.step_report(5), report,
                 ["ado_project", "pipeline", "gh_repo", "path", "type", "status", "detail"])
    log.info("Done: %d pipelines, %d failed%s", len(report), failures,
             (f" (dry run; Azure Pipelines previews in {output.ADO_PIPELINE_PREVIEWS}, "
              f"GitHub workflow previews in {output.WORKFLOW_PREVIEWS}, "
              f"other migration files in {output.GH_MIGRATION_PREVIEWS})")
             if args.dry_run else "")
    return 1 if failures else 0
