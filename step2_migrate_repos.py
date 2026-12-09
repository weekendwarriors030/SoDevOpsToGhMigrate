"""Step 2 - Migrate the git repos of a wave to GitHub with GEI (gh ado2gh migrate-repo).

Repos that already exist in GitHub are skipped, so re-running a wave is safe.
Each migration's log is saved in logs/step2_<repo>.log.
Up to five migrations run concurrently; Ctrl+C stops active commands and records pending repos.

Usage:
    python step2_migrate_repos.py --wave 1 --dry-run
    python step2_migrate_repos.py --wave 1
    python step2_migrate_repos.py --repo my-repo
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed

from common import (base_parser, gh_cli, load_migration_context, log, setup_logging,
                    write_report)


MAX_WORKERS = 5
STOP = threading.Event()
ACTIVE_PROCESSES: dict[int, subprocess.Popen[str]] = {}
ACTIVE_PROCESSES_LOCK = threading.Lock()
REPORT_FIELDS = ["ado_project", "ado_repo", "gh_repo", "status", "detail"]


def interrupt_process(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    try:
        if os.name == "nt":
            process.send_signal(signal.CTRL_BREAK_EVENT)
        else:
            os.killpg(process.pid, signal.SIGINT)
    except (ProcessLookupError, OSError):
        pass


def stop_active_processes() -> None:
    STOP.set()
    with ACTIVE_PROCESSES_LOCK:
        processes = list(ACTIVE_PROCESSES.values())
    for process in processes:
        interrupt_process(process)


def migrate_repo(cli: str, env: dict[str, str], index: int,
                 row: dict[str, str], cmd: list[str]) -> subprocess.CompletedProcess[str] | None:
    if STOP.is_set():
        return None

    work_dir = os.path.join("logs", "gei", f"{index:04d}_{row['gh_repo']}")
    os.makedirs(work_dir, exist_ok=True)
    popen_options = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
                     if os.name == "nt" else {"start_new_session": True})
    process = subprocess.Popen(
        [cli, "ado2gh", *cmd],
        env=env,
        cwd=work_dir,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        **popen_options,
    )
    with ACTIVE_PROCESSES_LOCK:
        ACTIVE_PROCESSES[process.pid] = process
        if STOP.is_set():
            interrupt_process(process)

    try:
        stdout, stderr = process.communicate()
    finally:
        with ACTIVE_PROCESSES_LOCK:
            ACTIVE_PROCESSES.pop(process.pid, None)

    result = subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)
    with open(os.path.join("logs", f"step2_{row['gh_repo']}.log"), "w",
              encoding="utf-8") as f:
        f.write(stdout + stderr)
    return result


def make_record(row: dict[str, str], status: str, detail: str = "") -> dict[str, str]:
    record = {key: row[key] for key in ("ado_project", "ado_repo", "gh_repo")}
    record.update(status=status, detail=detail)
    (log.error if status == "failed" else log.info)(
        "[%s] %s/%s -> %s %s", status, row["ado_project"], row["ado_repo"],
        row["gh_repo"], detail,
    )
    return record


def record_future(future, index: int, row: dict[str, str], gh,
                  records: dict[int, dict[str, str]]) -> None:
    try:
        result = future.result()
    except Exception as error:
        records[index] = make_record(row, "failed", str(error))
        return

    if result is None:
        records[index] = make_record(row, "cancelled", "Not started because Ctrl+C was received")
        return

    output = result.stdout + result.stderr
    lines = [line for line in output.splitlines() if line.strip()]
    if result.returncode != 0:
        if STOP.is_set():
            records[index] = make_record(row, "interrupted", "Stopped after Ctrl+C")
        else:
            detail = lines[-1] if lines else f"exit code {result.returncode}"
            records[index] = make_record(row, "failed", detail)
        return

    # Preserve the report entry if Ctrl+C interrupts the GitHub verification request.
    records[index] = {
        "ado_project": row["ado_project"],
        "ado_repo": row["ado_repo"],
        "gh_repo": row["gh_repo"],
        "status": "verifying",
        "detail": "",
    }
    try:
        exists = gh.repo(row["gh_repo"], refresh=True) is not None
    except KeyboardInterrupt:
        records[index] = make_record(row, "interrupted", "Stopped during GitHub verification")
        raise
    except Exception as error:
        records[index] = make_record(row, "failed", f"GitHub verification failed: {error}")
        return

    if exists:
        records[index] = make_record(row, "migrated")
    else:
        detail = lines[-1] if lines else "gh ado2gh returned success, but the repo was not found"
        records[index] = make_record(row, "failed", detail)


def main() -> int:
    parser = base_parser(__doc__)
    parser.add_argument("--report", default="step2_report.csv")
    args = parser.parse_args()
    setup_logging()
    context = load_migration_context(args)
    cfg, gh, rows = context.cfg, context.gh, context.selected
    assert gh is not None
    os.makedirs("logs", exist_ok=True)

    records: dict[int, dict[str, str]] = {}
    tasks: list[tuple[int, dict[str, str], list[str]]] = []
    futures = {}
    executor = None
    interrupted = False

    try:
        for index, row in enumerate(rows):
            name = f"{row['ado_project']}/{row['ado_repo']} -> {cfg.gh_org}/{row['gh_repo']}"
            cmd = [
                "migrate-repo",
                "--ado-org", cfg.ado_org,
                "--ado-team-project", row["ado_project"],
                "--ado-repo", row["ado_repo"],
                "--github-org", cfg.gh_org,
                "--github-repo", row["gh_repo"],
                "--target-repo-visibility", row["gh_visibility"] or "private",
                "--target-api-url", cfg.gh_api_url,
            ]
            try:
                if gh.repo(row["gh_repo"]) is not None:
                    records[index] = make_record(row, "skipped", "GitHub repo already exists")
                elif str(row["size_bytes"]) == "0" and not row["ado_default_branch"]:
                    records[index] = make_record(
                        row, "skipped", "empty ADO repo; create it in GitHub manually if needed"
                    )
                elif args.dry_run:
                    records[index] = make_record(row, "dry-run", "gh ado2gh " + " ".join(cmd))
                else:
                    log.info("Queued migration %s", name)
                    tasks.append((index, row, cmd))
            except Exception as error:
                records[index] = make_record(row, "failed", f"Pre-check failed: {error}")

        if tasks:
            cli = os.path.abspath(gh_cli())
            env = {
                **os.environ,
                "ADO_PAT": cfg.ado_pat,
                "GH_PAT": cfg.gh_token,
                "GH_TOKEN": cfg.gh_token,
            }
            executor = ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="worker")
            futures = {
                executor.submit(migrate_repo, cli, env, index, row, cmd): (index, row)
                for index, row, cmd in tasks
            }
            for future in as_completed(futures):
                index, row = futures[future]
                record_future(future, index, row, gh, records)
    except KeyboardInterrupt:
        interrupted = True
        log.warning("Ctrl+C received; stopping queued and active migrations...")
        stop_active_processes()
        for future in futures:
            future.cancel()
    finally:
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)

    if interrupted:
        for future, (index, row) in futures.items():
            if index not in records:
                if future.cancelled():
                    records[index] = make_record(row, "cancelled", "Not started because Ctrl+C was received")
                else:
                    record_future(future, index, row, gh, records)

    for index, row in enumerate(rows):
        if index not in records:
            records[index] = make_record(row, "cancelled", "Not started because Ctrl+C was received")

    report = [records[index] for index in range(len(rows))]
    write_report(args.report, report, REPORT_FIELDS)
    failures = sum(record["status"] == "failed" for record in report)
    interrupted_count = sum(record["status"] in ("interrupted", "cancelled") for record in report)
    log.info("Done: %d repos, %d failed, %d interrupted/cancelled%s",
             len(rows), failures, interrupted_count, " (dry run)" if args.dry_run else "")
    return 130 if interrupted else 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
