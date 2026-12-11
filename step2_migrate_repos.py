"""Step 2 - Migrate the git repos of a wave to GitHub with GEI (gh ado2gh migrate-repo).

Repos that already exist in GitHub are skipped, so re-running a wave is safe.
Each migration's log is saved in logs/step2_<repo>.log.

Usage:
    python step2_migrate_repos.py --wave 1 --dry-run
    python step2_migrate_repos.py --wave 1
    python step2_migrate_repos.py --wave 1 --repo-suffix=-test
    python step2_migrate_repos.py --repo my-repo
"""

from __future__ import annotations

import os
import sys

from common import (base_parser, load_migration_context, log, run_ado2gh, setup_logging,
                    write_report)


def main() -> int:
    parser = base_parser(__doc__)
    parser.add_argument("--report", default="step2_report.csv")
    parser.add_argument("--repo-suffix", default="",
                        help="append this suffix to each GitHub repo name for this step")
    args = parser.parse_args()
    setup_logging()
    context = load_migration_context(args)
    cfg, gh, rows = context.cfg, context.gh, context.selected
    assert gh is not None
    os.makedirs("logs", exist_ok=True)

    report, failures = [], 0
    for r in rows:
        target_repo = r["gh_repo"] + args.repo_suffix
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
        if gh.repo(target_repo) is not None:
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
            ok = result.returncode == 0 and gh.repo(target_repo, refresh=True) is not None
            status = "migrated" if ok else "failed"
            lines = [l for l in (result.stdout + result.stderr).splitlines() if l.strip()]
            detail = "" if ok else (lines[-1] if lines else f"exit code {result.returncode}")
            failures += not ok
        (log.error if status == "failed" else log.info)("[%s] %s %s", status, name, detail)
        report.append({"ado_project": r["ado_project"], "ado_repo": r["ado_repo"],
                       "gh_repo": target_repo, "status": status, "detail": detail})

    write_report(args.report, report, ["ado_project", "ado_repo", "gh_repo", "status", "detail"])
    log.info("Done: %d repos, %d failed%s", len(rows), failures, " (dry run)" if args.dry_run else "")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
