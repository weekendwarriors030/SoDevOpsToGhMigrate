"""Step 5 - Create an empty placeholder GitHub Actions workflow for every ADO pipeline of the
selected repos. Nothing is converted: each workflow
  - has the same name as the ADO pipeline (file: .github/workflows/<pipeline-name>.yml),
  - only runs manually (workflow_dispatch),
  - uses the GitHub environment named after the pipeline, if step 4 created one,
  - lists every variable/secret the pipeline uses in its env: block (vars.X / secrets.X).
Run it after step 4. Pipelines that already have a workflow with the same name are skipped.
Dry runs write previews to logs/step5_<repo>_<file>.yml.

Usage:
    python step5_placeholder_workflows.py --wave 1 --dry-run
    python step5_placeholder_workflows.py --wave 1
"""

from __future__ import annotations

import json
import os
import sys

from common import (AdoClient, ApiError, GhClient, RepoIndex, base_parser, gh_name,
                    is_split_entry, load_config, load_repos, log, select_repos, setup_logging,
                    slugify, write_report)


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


def render(project: str, d: dict, environment: str | None, used: dict[str, bool],
           variables: set[str], secrets: set[str]) -> str:
    lines = [
        f"# Placeholder for Azure DevOps pipeline {json.dumps(d['name'])} "
        f"(project {json.dumps(project)}, pipeline id {d['id']}).",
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
        for name, is_secret in used.items():
            in_secrets, in_vars = name in secrets, name in variables
            if (is_secret and in_secrets) or (in_secrets and not in_vars):
                lines.append(f"      {name}: ${{{{ secrets.{name} }}}}")
            elif in_vars:
                lines.append(f"      {name}: ${{{{ vars.{name} }}}}")
            else:
                lines.append(f"      # {name}: not found in GitHub - run step 4 / check secrets.json")
    lines += ["    steps:",
              '      - run: echo "Placeholder workflow - replace with the converted pipeline"']
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = base_parser(__doc__)
    parser.add_argument("--report", default="step5_report.csv")
    parser.add_argument("--trigger", action="store_true",
                        help="start each placeholder once so it shows up with a run in the "
                             "Actions tab (also re-triggers existing placeholders)")
    args = parser.parse_args()
    setup_logging()
    cfg = load_config(args.env_file)
    ado = AdoClient(cfg.ado_org_url, cfg.ado_pat)
    gh = GhClient(cfg.gh_api_url, cfg.gh_org, cfg.gh_token, args.dry_run)
    selected = select_repos(load_repos(cfg.repos_csv), args)
    index = RepoIndex(selected)
    secrets_file = load_secrets_file()
    os.makedirs("logs", exist_ok=True)

    report, failures = [], 0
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

            if gh.repo(repo) is None:
                report.append({**entry, "status": "skipped", "detail": "GitHub repo not found"})
                log.warning("[skipped] %s: GitHub repo %s not found", d["name"], repo)
                continue
            if gh.has_workflow(repo, d["name"]):
                existing = next(w for w in gh.workflows(repo)
                                if w.get("name", "").lower() == d["name"].lower()
                                or w.get("path", "").endswith(f"/{slugify(d['name'])}.yml"))
                status = "exists"
                if args.trigger and not args.dry_run:
                    try:
                        gh.dispatch_workflow(repo, existing["path"])
                        status = "exists, triggered"
                    except ApiError as e:
                        status, failures = "trigger failed", failures + 1
                        log.error("%s: %s", d["name"], e)
                report.append({**entry, "path": existing["path"], "status": status,
                               "detail": "workflow already exists"})
                log.info("[%s] %s -> %s", status, d["name"], repo)
                continue
            environment = d["name"] if d["name"] in gh.environments(repo) else None
            variables, secrets = gh.repo_visible_names(repo, environment)
            used = used_variables(project, d, groups, authorized, secrets_file)
            content = render(project, d, environment, used, variables, secrets)
            missing = sum(1 for line in content.splitlines() if "not found in GitHub" in line)

            if args.dry_run:
                status = "dry-run"
                preview = os.path.join("logs", f"step5_{repo}_{os.path.basename(path)}")
                with open(preview, "w", encoding="utf-8", newline="\n") as f:
                    f.write(content)
            else:
                try:
                    status = gh.create_file(repo, path, content,
                                            f"Add placeholder workflow for ADO pipeline {d['name']}")
                    if args.trigger:
                        gh.dispatch_workflow(repo, path)
                        status += ", triggered"
                except ApiError as e:
                    status, failures = "failed", failures + 1
                    log.error("%s: %s", d["name"], e)
            detail = f"{len(used)} variables/secrets referenced"
            if missing:
                detail += f", {missing} not found in GitHub"
            if environment:
                detail += f", environment '{environment}'"
            report.append({**entry, "status": status, "detail": detail})
            log.info("[%s] %s -> %s/%s (%s)", status, d["name"], repo, path, detail)

    write_report(args.report, report,
                 ["ado_project", "pipeline", "gh_repo", "path", "status", "detail"])
    log.info("Done: %d pipelines, %d failed%s", len(report), failures,
             " (dry run, previews in logs/)" if args.dry_run else "")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())