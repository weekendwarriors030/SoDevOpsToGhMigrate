"""Step 5 - Create a GitHub Actions workflow for every ADO pipeline of the selected repos.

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

Without a golden path, the pipeline gets the placeholder workflow as before: committed to the
default branch, manual trigger only, with an env: block for the pipeline's variables/secrets.

Either way the workflow has the ADO pipeline's name (file .github/workflows/<pipeline-name>.yml),
so step 6 recognises it. Golden-path workflows proposed as a pull request are only counted by
step 6 after the pull request is merged.

Run it after step 4. Pipelines that already have a workflow with the same name are skipped.
Before starting, the golden paths are checked in GOLDEN_PATH_REPO; a missing one is treated as
"no golden path" instead of creating workflows that would fail.
Dry runs write previews to logs/step5_<repo>_<file>.yml.

.env settings (all optional):
    GOLDEN_PATH_REPO=pipeline-templates    repo with the reusable workflows (same org)
    GOLDEN_PATH_REF=main                   branch or tag of that repo

Usage:
    python step5_placeholder_workflows.py --wave 1 --dry-run
    python step5_placeholder_workflows.py --wave 1
    python step5_placeholder_workflows.py --wave 1 --direct     # no pull request
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
from urllib.parse import quote

from common import (AdoClient, ApiError, GhClient, RepoIndex, _check, base_parser, gh_name,
                    is_split_entry, load_config, load_repos, log, select_repos, setup_logging,
                    slugify, write_report)

# archetype -> file in GOLDEN_PATH_REPO/.github/workflows/
GOLDEN_PATHS = {"nuget": "nuget.yml", "dotnet-ci": "dotnet-ci.yml", "container": "container.yml"}
# A called workflow may only use the permissions the caller grants it, so the caller job has to
# grant what the golden path's jobs request (nuget/container: packages: write, for publishing).
GOLDEN_PERMISSIONS = {
    "nuget": {"contents": "read", "packages": "write"},
    "container": {"contents": "read", "packages": "write"},
    "dotnet-ci": {"contents": "read"},
}
PR_BRANCH = "migratie/golden-path"


# --------------------------------------------------------------------------- variables

def load_secrets_file() -> dict:
    path = os.getenv("SECRETS_FILE") or "secrets.json"
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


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
            lines.append(f"{indent}# {name}: not found in GitHub - run step 4 / check secrets.json")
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
        "# Created by step5_placeholder_workflows.py. The build logic lives in the golden path.",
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
        "# Created by step5_placeholder_workflows.py - replace the steps with the converted "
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


def ensure_branch(gh: GhClient, repo: str, base: str) -> None:
    rp = gh._repo_path(repo)
    if gh._call("GET", f"{rp}/git/ref/heads/{quote(PR_BRANCH, safe='')}").ok:
        return
    sha = _check(gh._call("GET", f"{rp}/git/ref/heads/{quote(base, safe='')}")).json()["object"]["sha"]
    _check(gh._call("POST", f"{rp}/git/refs", json={"ref": f"refs/heads/{PR_BRANCH}", "sha": sha}))


def put_file(gh: GhClient, repo: str, path: str, content: str, message: str, branch: str) -> str:
    body = {"message": message, "content": base64.b64encode(content.encode()).decode(),
            "branch": branch}
    resp = gh._call("PUT", f"{gh._repo_path(repo)}/contents/{quote(path)}", json=body)
    if resp.status_code == 422 and "sha" in resp.text:
        return "exists"
    _check(resp)
    return "created"


def ensure_pull_request(gh: GhClient, repo: str, base: str, body: str) -> str:
    rp = gh._repo_path(repo)
    resp = gh._call("POST", f"{rp}/pulls", json={
        "title": "GitHub Actions workflows (golden path)", "head": PR_BRANCH, "base": base,
        "body": body})
    if resp.status_code == 422:
        existing = _check(gh._call("GET", f"{rp}/pulls", params={
            "head": f"{gh.org}:{PR_BRANCH}", "state": "open"})).json()
        if existing:
            return existing[0]["html_url"]
    return _check(resp).json()["html_url"]


# --------------------------------------------------------------------------- main

def main() -> int:
    parser = base_parser(__doc__)
    parser.add_argument("--report", default="step5_report.csv")
    parser.add_argument("--trigger", action="store_true",
                        help="start each workflow on the default branch once so it shows up in "
                             "the Actions tab (pull-request workflows run on the PR instead)")
    parser.add_argument("--direct", action="store_true",
                        help="commit golden-path workflows to the default branch, no pull request")
    args = parser.parse_args()
    setup_logging()
    cfg = load_config(args.env_file)
    ado = AdoClient(cfg.ado_org_url, cfg.ado_pat)
    gh = GhClient(cfg.gh_api_url, cfg.gh_org, cfg.gh_token, args.dry_run)
    selected = select_repos(load_repos(cfg.repos_csv), args)
    index = RepoIndex(selected)
    secrets_file = load_secrets_file()
    os.makedirs("logs", exist_ok=True)

    templates_repo = os.getenv("GOLDEN_PATH_REPO") or "pipeline-templates"
    templates_ref = os.getenv("GOLDEN_PATH_REF") or "main"
    golden = available_golden_paths(gh, templates_repo, templates_ref)
    log.info("Golden paths in %s/%s@%s: %s", cfg.gh_org, templates_repo, templates_ref,
             ", ".join(golden) or "none")

    report, failures = [], 0
    detected: dict[str, tuple[str, dict, str]] = {}
    pr_files: dict[str, list[tuple[str, str, dict]]] = {}  # repo -> [(path, content, entry)]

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
            path = f".github/workflows/{slugify(d['name'])}.yml"
            if (repo, path) in planned_paths:
                path = f".github/workflows/{slugify(d['name'])}-{d['id']}.yml"
            planned_paths.add((repo, path))
            entry = {"ado_project": project, "pipeline": d["name"], "gh_repo": repo, "path": path}

            info = gh.repo(repo)
            if info is None:
                report.append({**entry, "type": "", "status": "skipped",
                               "detail": "GitHub repo not found"})
                log.warning("[skipped] %s: GitHub repo %s not found", d["name"], repo)
                continue
            base = info["default_branch"]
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

            if archetype in golden:
                uses = (f"{cfg.gh_org}/{templates_repo}/.github/workflows/"
                        f"{golden[archetype]}@{templates_ref}")
                content = render_golden(project, d, archetype, params, uses, base, environment,
                                        used, variables, secrets)
                kind = "golden path"
            else:
                why = (f"golden path '{archetype}' missing in {templates_repo}"
                       if archetype in GOLDEN_PATHS else f"'{archetype}' ({reason})")
                content = render_placeholder(project, d, environment, used, variables, secrets,
                                             why)
                kind = "placeholder"
            entry["type"] = kind

            if args.dry_run:
                preview = os.path.join("logs", f"step5_{repo}_{os.path.basename(path)}")
                with open(preview, "w", encoding="utf-8", newline="\n") as f:
                    f.write(content)
                report.append({**entry, "status": "dry-run", "detail": detail})
                log.info("[dry-run] %s -> %s/%s: %s (%s)", d["name"], repo, path, kind, detail)
                continue

            if kind == "golden path" and not args.direct:
                pr_files.setdefault(repo, []).append((path, content, {**entry, "detail": detail}))
                continue

            try:
                message = (f"Add golden-path workflow ({archetype}) for ADO pipeline {d['name']}"
                           if kind == "golden path"
                           else f"Add placeholder workflow for ADO pipeline {d['name']}")
                status = gh.create_file(repo, path, content, message)
                if args.trigger:
                    gh.dispatch_workflow(repo, path)
                    status += ", triggered"
            except ApiError as e:
                status, failures = "failed", failures + 1
                log.error("%s: %s", d["name"], e)
            report.append({**entry, "status": status, "detail": detail})
            log.info("[%s] %s -> %s/%s: %s (%s)", status, d["name"], repo, path, kind, detail)

    # One pull request per repo with all its golden-path workflows
    for repo, files in pr_files.items():
        base = gh.repo(repo)["default_branch"]
        archetype, params, reason = detected[repo]
        try:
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

    write_report(args.report, report,
                 ["ado_project", "pipeline", "gh_repo", "path", "type", "status", "detail"])
    log.info("Done: %d pipelines, %d failed%s", len(report), failures,
             " (dry run, previews in logs/)" if args.dry_run else "")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
