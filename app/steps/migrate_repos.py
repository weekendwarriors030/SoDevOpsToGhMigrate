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
from ..repositories import load_repos, save_repos
from ..repo_status import key as status_key, load as load_status, save as save_status


MIGRATION_WORKERS = 10
MIGRATION_START_INTERVAL_SECONDS = 1.0
REPAIR_REPORT = output.ROOT / "progress" / "step2_repo_name_repair.csv"


def normalized_repository_name(name: str) -> str:
    """Apply the post-migration repository naming convention."""
    return name.replace(".", "-").lower()


def override_repository_names(context: MigrationContext, *, dry_run: bool = False) -> int:
    """Rename selected migrated repositories to lowercase, hyphen-separated names."""
    gh = context.gh
    try:
        existing = gh.repo_names(refresh=True)
    except (ApiError, RequestException) as exc:
        log.error("Could not list GitHub repositories for name repair: %s", exc)
        return 1

    # A plan may contain duplicate destinations. Repair each GitHub repo once.
    sources: dict[str, list[dict]] = {}
    spellings: dict[str, str] = {}
    for row in context.selected:
        old_name = row["gh_repo"]
        key = old_name.casefold()
        sources.setdefault(key, []).append(row)
        spellings.setdefault(key, old_name)

    desired_sources: dict[str, list[str]] = {}
    desired_by_source = {}
    for key, old_name in spellings.items():
        desired = normalized_repository_name(old_name)
        desired_by_source[key] = desired
        desired_sources.setdefault(desired.casefold(), []).append(key)

    report = []
    failures = 0
    repaired = {}
    for key, old_name in spellings.items():
        desired = desired_by_source[key]
        detail = ""
        if key not in existing:
            status, detail = "missing", "source repository not found in GitHub"
        elif desired == old_name:
            status, detail = "unchanged", "already follows the repository naming convention"
        elif len(desired_sources[desired.casefold()]) > 1:
            status, detail = "conflict", "multiple selected repositories normalize to this name"
        elif desired.casefold() in existing and desired.casefold() != key:
            status, detail = "conflict", "target repository name already exists"
        elif dry_run:
            status = "would rename"
        else:
            try:
                gh.rename_repository(old_name, desired)
                existing.discard(key)
                existing.add(desired.casefold())
                status = "renamed"
                log.info("[renamed] %s -> %s", old_name, desired)
            except (ApiError, RequestException) as exc:
                status, detail = "failed", str(exc)

        if status in {"conflict", "failed"}:
            failures += 1
            log.error("[%s] %s -> %s: %s", status, old_name, desired, detail)
        elif status == "missing":
            failures += 1
            log.error("[%s] %s -> %s: %s", status, old_name, desired, detail)
        elif status not in {"renamed"}:
            log.info("[%s] %s -> %s %s", status, old_name, desired, detail)
        for row in sources[key]:
            if status in {"renamed", "unchanged"}:
                repaired[(row["ado_project"].casefold(), row["ado_repo"].casefold())] = desired
            report.append({"ado_project": row["ado_project"], "ado_repo": row["ado_repo"],
                           "old_gh_repo": old_name, "new_gh_repo": desired,
                           "status": status, "detail": detail})

    write_report(REPAIR_REPORT, report,
                 ["ado_project", "ado_repo", "old_gh_repo", "new_gh_repo", "status", "detail"])
    if repaired and not dry_run:
        plan = load_repos(output.REPOS)
        for row in plan:
            key = row["ado_project"].casefold(), row["ado_repo"].casefold()
            if key in repaired:
                row["gh_repo_override"] = repaired[key]
        save_repos(output.REPOS, plan)
        log.info("Saved repaired destination names in %s", output.REPOS)
    log.info("Repository name repair complete: %d repositories, %d issues%s",
             len(report), failures, " (dry run)" if dry_run else "")
    return 1 if failures else 0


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
    if getattr(args, "override_repo_names", False):
        return override_repository_names(context, dry_run=args.dry_run)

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
