"""Step 6 - Validate the selected repos after steps 2-5.

Checks per repo:
  repo       the GitHub repo exists
  branches   every ADO branch exists in GitHub and points to the same commit
  variables  every variable step 4 would set exists in GitHub with the same value
  secrets    every secret step 4 would set exists in GitHub (values can't be read back)
  workflows  every ADO pipeline has a GitHub workflow with the same name

Usage:
    python step6_validate.py --wave 1
"""

from __future__ import annotations

import sys

from common import (AdoClient, GhClient, RepoIndex, base_parser, load_config, load_repos, log,
                    select_repos, setup_logging, write_report)
from step4_migrate_variables import build_plan, plan_config


def main() -> int:
    parser = base_parser(__doc__, dry_run=False)
    parser.add_argument("--report", default="step6_report.csv")
    args = parser.parse_args()
    setup_logging()
    cfg = load_config(args.env_file)
    ado = AdoClient(cfg.ado_org_url, cfg.ado_pat)
    gh = GhClient(cfg.gh_api_url, cfg.gh_org, cfg.gh_token, dry_run=True)
    all_rows = load_repos(cfg.repos_csv)
    selected = select_repos(all_rows, args)
    report: list[dict] = []

    def check(repo: str, what: str, ok: bool, detail: str = "") -> None:
        status = "ok" if ok else "FAIL"
        report.append({"gh_repo": repo, "check": what, "status": status, "detail": detail})
        (log.info if ok else log.error)("[%s] %-28s %-10s %s", status, repo, what, detail)

    present = []
    for r in selected:
        repo = r["gh_repo"]
        exists = gh.repo(repo, refresh=True) is not None
        check(repo, "repo", exists, "" if exists else f"{cfg.gh_org}/{repo} not found")
        if not exists:
            continue
        present.append(r)
        if r["ado_repo_id"]:
            ado_heads = ado.branch_heads(r["ado_project"], r["ado_repo_id"])
            gh_heads = gh.branch_heads(repo)
            missing = sorted(b for b in ado_heads if b not in gh_heads)
            # GitHub may be ahead (e.g. the step 5 placeholder commit); ADO's commit must be in it
            differ, ahead = [], []
            for b in sorted(b for b in ado_heads if b in gh_heads and gh_heads[b] != ado_heads[b]):
                state = gh.compare(repo, ado_heads[b], gh_heads[b])
                (ahead if state == "ahead" else differ).append(f"{b} ({state})")
            detail = f"{len(ado_heads)} branches"
            if ahead:
                detail += f"; ahead of ADO (ok): {', '.join(ahead[:5])}"
            if missing:
                detail += f"; missing: {', '.join(missing[:5])}"
            if differ:
                detail += f"; not matching ADO: {', '.join(differ[:5])}"
            check(repo, "branches", not missing and not differ, detail)

    # Variables / secrets: compare GitHub with what step 4 would set
    if present:
        plan = build_plan(ado, gh, plan_config(cfg), all_rows, present)
        cache: dict[tuple[str, str], dict] = {}
        results: dict[tuple[str, str], list[str]] = {}
        for item in plan.items.values():
            t = item.target
            scope = gh.scope_path(t.kind, t.repo, t.environment)
            what = "secrets" if item.is_secret else "variables"
            if (scope, what) not in cache:
                cache[(scope, what)] = gh.list_names(scope, what)
            found = cache[(scope, what)]
            key = (t.repo or "(org)", what)
            results.setdefault(key, [])
            if item.gh_name not in found:
                results[key].append(f"{item.gh_name} missing on {t.label()}")
            elif not item.is_secret and found[item.gh_name] != item.value:
                results[key].append(f"{item.gh_name} has a different value on {t.label()}")
        for (repo, what), problems in sorted(results.items()):
            total = sum(1 for i in plan.items.values()
                        if (i.target.repo or "(org)") == repo
                        and ("secrets" if i.is_secret else "variables") == what)
            check(repo, what, not problems, f"{total} checked" +
                  (f"; {'; '.join(problems[:5])}" if problems else ""))
        for row in plan.report:
            if row["status"] in ("skipped", "conflict") and row["type"] == "secret":
                check(row["target"].removeprefix("repo:"), "secrets", False,
                      f"{row['gh_name']}: {row['detail']}")

    # Workflows: one per ADO pipeline
    index = RepoIndex(present)
    for project in sorted({r["ado_project"] for r in present}):
        per_repo: dict[str, list[str]] = {}
        for d in ado.all_build_definitions(project):
            row = index.for_definition(project, d)
            if row:
                per_repo.setdefault(row["gh_repo"], []).append(d["name"])
        for repo, names in per_repo.items():
            missing = [n for n in names if not gh.has_workflow(repo, n, refresh=True)]
            check(repo, "workflows", not missing, f"{len(names)} pipelines" +
                  (f"; no workflow for: {', '.join(missing[:5])}" if missing else ""))

    write_report(args.report, report, ["gh_repo", "check", "status", "detail"])
    failed = sum(1 for r in report if r["status"] == "FAIL")
    log.info("Done: %d checks, %d failed", len(report), failed)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())