"""Step 7 - Create Azure Pipelines for the migrated GitHub repositories.

Loads existing build definitions once per target ADO project, skips any pipeline already
connected to the GitHub repo, and creates the missing ones with ``az pipelines create``.

Configuration:
  ADO_GITHUB_SERVICE_CONNECTION_ID  shared GitHub service connection ID (required)
  ADO_PIPELINE_PROJECT              target project; defaults to each repo's ADO project
  ADO_PIPELINE_BRANCH               branch to build (default: master)
  ADO_PIPELINE_YAML_PATH            YAML path in each GitHub repo (default: azure-pipelines.yml)

Usage:
    python step7_create_ado_pipelines.py --wave 1 --dry-run
    python step7_create_ado_pipelines.py --wave 1
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from datetime import datetime
from urllib.parse import urlparse

from common import (AdoClient, base_parser, load_config, load_repos, log, select_repos,
                    setup_logging, write_report)


def github_repo_key(value: str, default_org: str) -> str:
    """Normalize a GitHub repo URL or name to owner/repo."""
    if not value:
        return ""
    path = urlparse(value).path if "://" in value else value
    parts = [part for part in path.strip("/").split("/") if part]
    if not parts:
        return ""
    parts[-1] = parts[-1].removesuffix(".git")
    if len(parts) == 1:
        parts.insert(0, default_org)
    return "/".join(parts[-2:]).casefold()


def existing_github_pipelines(ado: AdoClient, project: str, gh_org: str) -> dict[str, list[dict]]:
    """Index all GitHub-backed build definitions in one ADO project listing."""
    found: dict[str, list[dict]] = {}
    for definition in ado.build_definitions(project):
        repository = definition.get("repository") or {}
        if (repository.get("type") or "").casefold() not in {"github", "githubenterprise"}:
            continue
        key = (github_repo_key(repository.get("name", ""), gh_org)
               or github_repo_key(repository.get("url", ""), gh_org))
        if key:
            found.setdefault(key, []).append(definition)
    return found


def main() -> int:
    parser = base_parser(__doc__)
    parser.add_argument("--target-project", help="target ADO project (defaults to each source project)")
    parser.add_argument("--service-connection-id", help="GitHub service connection ID")
    parser.add_argument("--branch", help="branch to build (default: ADO_PIPELINE_BRANCH or master)")
    parser.add_argument("--yaml-path", help="pipeline YAML path (default: ADO_PIPELINE_YAML_PATH or azure-pipelines.yml)")
    parser.add_argument("--report", default="step7_report.csv")
    args = parser.parse_args()
    setup_logging()

    cfg = load_config(args.env_file)
    service_connection_id = (args.service_connection_id
                             or os.getenv("ADO_GITHUB_SERVICE_CONNECTION_ID", "").strip())
    if not service_connection_id:
        raise SystemExit("Set ADO_GITHUB_SERVICE_CONNECTION_ID in .env or pass --service-connection-id")
    default_project = args.target_project or os.getenv("ADO_PIPELINE_PROJECT", "").strip()
    branch = args.branch or os.getenv("ADO_PIPELINE_BRANCH", "master").strip() or "master"
    yaml_path = (args.yaml_path or os.getenv("ADO_PIPELINE_YAML_PATH", "azure-pipelines.yml").strip()
                 or "azure-pipelines.yml")

    az_cli = shutil.which("az")
    if not az_cli:
        raise SystemExit("Azure CLI 'az' was not found on PATH")

    all_rows = load_repos(cfg.repos_csv)
    selected = select_repos(all_rows, args)
    ado = AdoClient(cfg.ado_org_url, cfg.ado_pat)

    # One cached ADO definitions listing per target project, not one lookup per repo.
    target_projects = sorted({default_project or row["ado_project"] for row in selected})
    by_project = {project: existing_github_pipelines(ado, project, cfg.gh_org)
                  for project in target_projects}

    env = {
        **os.environ,
        "AZURE_DEVOPS_EXT_PAT": cfg.ado_pat,
        "AZURE_DEVOPS_EXT_GITHUB_PAT": cfg.gh_token,
    }
    report = []
    failures = 0
    for row in selected:
        repo = row["gh_repo"]
        project = default_project or row["ado_project"]
        key = f"{cfg.gh_org}/{repo}".casefold()
        existing = by_project[project].get(key, [])
        if existing:
            names = ", ".join(f"{d.get('name', '(unnamed)')} (#{d.get('id')})" for d in existing)
            log.info("[exists] %s/%s already has pipeline(s): %s", project, repo, names)
            report.append({"ado_project": project, "gh_repo": repo, "pipeline_name": names,
                           "pipeline_id": ";".join(str(d.get("id", "")) for d in existing),
                           "status": "exists", "detail": "GitHub repo already has an ADO pipeline"})
            continue

        pipeline_name = f"{repo}-{datetime.now().strftime('%H%I%S')}"
        command = [az_cli, "pipelines", "create", "--name", pipeline_name,
                   "--repository", f"https://github.com/{cfg.gh_org}/{repo}",
                   "--repository-type", "github", "--branch", branch,
                   "--yml-path", yaml_path, "--service-connection", service_connection_id,
                   "--org", cfg.ado_org_url, "--project", project]
        if args.dry_run:
            detail = shlex.join(command)
            log.info("[dry-run] %s", detail)
            status, pipeline_id = "dry-run", ""
        else:
            log.info("Creating pipeline for %s/%s as %s", project, repo, pipeline_name)
            result = subprocess.run(command, capture_output=True, text=True, env=env,
                                    encoding="utf-8", errors="replace")
            if result.returncode == 0:
                status, detail, pipeline_id = "created", "", ""
                try:
                    output = json.loads(result.stdout)
                    pipeline_id = str(output.get("id", ""))
                except (json.JSONDecodeError, AttributeError):
                    pass
                # Keep the in-memory index current (also handles duplicate GH mappings).
                by_project[project].setdefault(key, []).append(
                    {"id": pipeline_id, "name": pipeline_name})
            else:
                status = "failed"
                lines = [line for line in (result.stderr + "\n" + result.stdout).splitlines()
                         if line.strip()]
                detail = lines[-1] if lines else f"az exited with code {result.returncode}"
                pipeline_id = ""
                failures += 1
                log.error("[failed] %s/%s: %s", project, repo, detail)
        if status != "failed":
            log.info("[%s] %s/%s pipeline %s", status, project, repo, pipeline_name)
        report.append({"ado_project": project, "gh_repo": repo, "pipeline_name": pipeline_name,
                       "pipeline_id": pipeline_id, "status": status, "detail": detail})

    write_report(args.report, report,
                 ["ado_project", "gh_repo", "pipeline_name", "pipeline_id", "status", "detail"])
    log.info("Done: %d repos, %d failed%s", len(selected), failures,
             " (dry run)" if args.dry_run else "")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
