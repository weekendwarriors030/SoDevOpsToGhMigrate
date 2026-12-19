"""Migrate the git repos of a wave to GitHub with GEI (gh ado2gh migrate-repo).

Repos that already exist in GitHub are skipped, so re-running a wave is safe.
Each migration's log is saved in logs/step2_<repo>.log.

Usage:
    python run_migration.py --steps 2 --wave 1 --dry-run
    python run_migration.py --steps 2 --wave 1
    python run_migration.py --steps 2 --wave 1 --repo-suffix=-test
    python run_migration.py --steps 2 --repo my-repo
"""

from __future__ import annotations

import os

from requests.exceptions import RequestException

from ..cli_helpers import run_ado2gh, write_report
from ..http import ApiError
from ..logging_config import log
from ..migration_context import MigrationContext


def run(args, context: MigrationContext) -> int:
    cfg, gh, rows = context.cfg, context.gh, context.selected
    os.makedirs("logs", exist_ok=True)

    report = []
    pending: set[str] = set()
    for r in rows:
        target_repo = r["gh_repo"]
        name = f"{r['ado_project']}/{r['ado_repo']} -> {cfg.gh_org}/{target_repo}"
        cmd = [
            "migrate-repo",
            "--ado-org", cfg.ado_org,
            "--ado-team-project", r["ado_project"],
            "--ado-repo", r["ado_repo"],
            "--github-org", cfg.gh_org,
            "--github-repo", target_repo,
            "--target-repo-visibility", r["gh_visibility"] or "private",
            "--target-api-url", cfg.gh_api_url,
        ]
        if target_repo.casefold() in pending:
            status, detail = "skipped", "GitHub repo already submitted in this wave"
        elif gh.repo_exists(target_repo):
            status, detail = "skipped", "GitHub repo already exists"
        elif str(r["size_bytes"]) == "0" and not r["ado_default_branch"]:
            status, detail = "skipped", "empty ADO repo; create it in GitHub manually if needed"
        elif args.dry_run:
            status, detail = "dry-run", "gh ado2gh " + " ".join(cmd)
        else:
            log.info("Migrating %s ...", name)
            result = run_ado2gh(cfg, cmd)
            with open(os.path.join("logs", f"step2_{target_repo}.log"), "w",
                      encoding="utf-8") as f:
                f.write(result.stdout + result.stderr)
            if result.returncode == 0:
                pending.add(target_repo.casefold())
                status, detail = "verifying", ""
            else:
                lines = [l for l in (result.stdout + result.stderr).splitlines() if l.strip()]
                status, detail = "failed", lines[-1] if lines else f"exit code {result.returncode}"
        (log.error if status == "failed" else log.info)("[%s] %s %s", status, name, detail)
        report.append({"ado_project": r["ado_project"], "ado_repo": r["ado_repo"],
                       "gh_repo": target_repo, "status": status, "detail": detail})

    if pending:
        missing_detail = "Migration finished but repository is missing from the GitHub organization list"
        try:
            present = gh.repo_names(refresh=True)
        except (ApiError, RequestException) as exc:
            present = set()
            missing_detail = f"Migration finished but GitHub verification failed: {exc}"
        for row in report:
            if row["status"] != "verifying":
                continue
            if row["gh_repo"].casefold() in present:
                row["status"] = "migrated"
            else:
                row.update(status="failed", detail=missing_detail)
                log.error("[failed] %s: %s", row["gh_repo"], missing_detail)

    failures = sum(row["status"] == "failed" for row in report)
    write_report(args.report or "step2_report.csv", report, ["ado_project", "ado_repo", "gh_repo", "status", "detail"])
    log.info("Done: %d repos, %d failed%s", len(rows), failures, " (dry run)" if args.dry_run else "")
    return 1 if failures else 0
