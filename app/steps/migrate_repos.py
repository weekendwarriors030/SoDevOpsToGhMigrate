"""Migrate the git repos of a wave to GitHub with GEI (gh ado2gh migrate-repo).

Repos that already exist in GitHub are skipped, so re-running a wave is safe.
Each migration's log is saved in output/logs/step2_<repo>.log.

Usage:
    python run_migration.py --steps 2 --wave 1 --dry-run
    python run_migration.py --steps 2 --wave 1
    python run_migration.py --steps 2 --wave 1 --repo-suffix=test
    python run_migration.py --steps 2 --repo my-repo
"""

from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Event, Lock
from time import monotonic
from urllib.parse import quote

from requests.exceptions import RequestException

from .. import output
from ..cli_helpers import run_ado2gh, write_report
from ..config import Config
from ..http import ApiError
from ..logging_config import log
from ..migration_context import MigrationContext
from ..repo_status import key as status_key, load as load_status, save as save_status


MIGRATION_WORKERS = 10
MIGRATION_START_INTERVAL_SECONDS = 1.0


def migrate_target(cfg: Config, row: dict, cmd: list[str]) -> bool:
    """Run one CLI command and return whether it submitted the target successfully."""
    target = row["gh_repo"]
    log.info("Migrating %s/%s -> %s/%s ...", row["ado_project"], row["ado_repo"], cfg.gh_org, target)
    filename = quote(target, safe="")
    submitted = False
    try:
        result = run_ado2gh(cfg, cmd, cwd=output.LOGS / "step2" / filename)
        submitted = result.returncode == 0
        cli_output = "\n".join(part for part in (result.stdout, result.stderr) if part)
        (output.LOGS / f"step2_{filename}.log").write_text(cli_output, encoding="utf-8")
    except OSError as exc:
        status, detail = "failed", str(exc)
    else:
        if submitted:
            status, detail = "verifying", ""
        else:
            status, detail = "failed", cli_output.strip() or f"exit code {result.returncode}"
    row.update(status=status, detail=detail)
    (log.error if status == "failed" else log.info)("[%s] %s %s", status, target, detail)
    return submitted


def run(args, context: MigrationContext) -> int:
    cfg, gh, rows = context.cfg, context.gh, context.selected
    output.LOGS.mkdir(parents=True, exist_ok=True)
    jobs: dict[str, deque[tuple[dict, list[str]]]] = {}
    report = []
    for r in rows:
        target = r["gh_repo"]
        row = {"ado_project": r["ado_project"], "ado_repo": r["ado_repo"], "gh_repo": target}
        report.append(row)
        if gh.repo_exists(target):
            row.update(status="skipped", detail="GitHub repo already exists")
        elif str(r["size_bytes"]) == "0" and not r["ado_default_branch"]:
            row.update(status="skipped", detail="empty ADO repo; create it in GitHub manually if needed")
        else:
            cmd = [
                "migrate-repo",
                "--ado-org", cfg.ado_org,
                "--ado-team-project", r["ado_project"],
                "--ado-repo", r["ado_repo"],
                "--github-org", cfg.gh_org,
                "--github-repo", target,
                "--target-repo-visibility", r["gh_visibility"] or "private",
                "--target-api-url", cfg.gh_api_url,
            ]
            if args.dry_run:
                row.update(status="dry-run", detail="gh ado2gh " + " ".join(cmd))
            else:
                jobs.setdefault(target.casefold(), deque()).append((row, cmd))
                continue
        log.info("[%s] %s %s", row["status"], target, row["detail"])

    stop = Event()
    ready = deque(jobs.values())
    launch_lock = Lock()
    next_start = monotonic()

    def migrate_ready_targets() -> None:
        nonlocal next_start
        while True:
            with launch_lock:
                if not ready or stop.wait(max(0.0, next_start - monotonic())):
                    return
                group = ready.popleft()
                row, cmd = group.popleft()
                next_start = monotonic() + MIGRATION_START_INTERVAL_SECONDS
            if migrate_target(cfg, row, cmd):
                for duplicate, _ in group:
                    duplicate.update(status="skipped", detail="GitHub repo already submitted in this wave")
                    log.info("[skipped] %s %s", duplicate["gh_repo"], duplicate["detail"])
            elif group:
                with launch_lock:
                    ready.append(group)

    executor = ThreadPoolExecutor(max_workers=MIGRATION_WORKERS, thread_name_prefix="migration")
    try:
        futures = [executor.submit(migrate_ready_targets) for _ in range(min(MIGRATION_WORKERS, len(jobs)))]
        for future in as_completed(futures):
            future.result()
    except KeyboardInterrupt:
        # The terminal sends Ctrl+C to the foreground gh processes as well.
        log.warning("Migration interrupted. Cancelling queued commands.")
        return 130
    finally:
        stop.set()
        executor.shutdown(wait=True, cancel_futures=True)

    if any(row["status"] == "verifying" for row in report):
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
    if not args.dry_run:
        status_rows = load_status()
        by_source = {status_key(row): row for row in status_rows}
        for item in report:
            status = by_source.get(status_key(item))
            if status is None:
                continue
            if item["status"] == "migrated" or (
                    item["status"] == "skipped" and "already exists" in item["detail"]):
                status["migrated"] = "true"
            elif item["status"] == "failed":
                status["migrated"] = "false"
        save_status(status_rows)
    write_report(output.step_report(2), report, ["ado_project", "ado_repo", "gh_repo", "status", "detail"])
    log.info("Done: %d targets, %d failed%s", len(report), failures, " (dry run)" if args.dry_run else "")
    return 1 if failures else 0
