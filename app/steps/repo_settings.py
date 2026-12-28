"""Apply baseline GitHub repository settings and track them in repo_status.csv."""

from __future__ import annotations

import csv
from datetime import datetime, timezone

from requests.exceptions import RequestException

from .. import output
from ..cli_helpers import write_report
from ..http import ApiError
from ..logging_config import log
from ..migration_context import MigrationContext
from ..repo_status import (add_error, clear_error, key as status_key, load as load_status,
                           save as save_status, set_settings_target, truth)


REPORT_FIELDS = ["ado_project", "ado_repo", "gh_repo", "setting", "status", "detail"]


def requested_owners(value: str, org: str) -> list[str]:
    owners = []
    for item in (part.strip() for part in (value or "").replace(";", "|").split("|")):
        if not item:
            continue
        if not item.startswith("@"):
            item = f"@{org}/{item}"
        owners.append(item)
    return owners


def rewired_counts() -> dict[tuple[str, str], int] | None:
    path = output.step_report(6)
    if not path.is_file():
        return None
    counts: dict[tuple[str, str], int] = {}
    try:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            for item in csv.DictReader(stream):
                item_status = (item.get("status") or "").casefold()
                if item_status == "dry-run":
                    return None
                key = status_key(item)
                if item.get("pipelines_rewired_count") not in (None, ""):
                    try:
                        counts[key] = counts.get(key, 0) + int(item["pipelines_rewired_count"])
                    except ValueError:
                        log.warning("Invalid rewired pipeline count in %s", path)
                    continue
                if item_status != "rewired":
                    continue
                pipeline_ids = [part for part in (item.get("pipeline_id") or "").split(";") if part]
                counts[key] = counts.get(key, 0) + max(1, len(pipeline_ids))
    except (OSError, csv.Error, UnicodeError) as exc:
        log.warning("Could not read pipeline rewiring report %s: %s", path, exc)
        return None
    return counts


def run(args, context: MigrationContext) -> int:
    status_rows = load_status()
    by_source = {status_key(row): row for row in status_rows}
    if not status_rows:
        log.error("Missing %s. Run step 1 to build the ADO repo inventory first.", output.REPO_STATUS)
        return 1

    rewired = rewired_counts()
    report = []
    failures = 0

    def record(source: dict, setting: str, status: str, detail: str = "") -> None:
        nonlocal failures
        report.append({"ado_project": source["ado_project"], "ado_repo": source["ado_repo"],
                       "gh_repo": source["gh_repo"], "setting": setting,
                       "status": status, "detail": detail})
        if status in {"failed", "blocked"}:
            failures += 1
            log.error("[%s] %s/%s %s: %s", status, source["ado_project"],
                      source["ado_repo"], setting, detail)
        else:
            log.info("[%s] %s/%s %s%s", status, source["ado_project"], source["ado_repo"],
                     setting, f": {detail}" if detail else "")

    for source in context.selected:
        status = by_source.get(status_key(source))
        if status is None:
            record(source, "settings", "blocked", "repo is missing from repo_status.csv; rerun step 1")
            continue

        if rewired is not None:
            status["pipelines_rewired_count"] = str(rewired.get(status_key(source), 0))
        if not truth(status.get("migrated")):
            record(source, "settings", "skipped", "repo is not marked as migrated in repo_status.csv")
            continue

        target = source["gh_repo"]
        if not args.dry_run and status["gh_repo"].casefold() != target.casefold():
            try:
                if context.gh.fetch_repository(target) is None:
                    raise ValueError(f"Migration destination {context.cfg.gh_org}/{target} is missing or inaccessible")
            except (ApiError, RequestException, ValueError) as exc:
                record(source, "settings", "blocked", str(exc))
                continue
        set_settings_target(status, target)
        if not status.get("ruleset_id"):
            status["protected"] = "false"  # Older checkpoints tracked classic branch protection.
        owner_override = (status.get("codeowners_owners_requested") or "").strip()
        owners = requested_owners(owner_override or source.get("gh_teams", ""), context.cfg.gh_org)
        if args.dry_run:
            details = {
                "codeowners": (f"check existing file, create with {' '.join(owners)}" if owners
                               else "check for existing CODEOWNERS (no owners configured)"),
                "protected": "apply active ruleset to the GitHub default branch",
            }
            for field in ("codeowners", "protected", "autolink", "codeql"):
                record(source, field, "already-applied" if truth(status.get(field)) else "dry-run",
                       "" if truth(status.get(field)) else details.get(field, "would apply"))
            continue

        # Create CODEOWNERS before enabling its required-review rule. The default owners come
        # from the assigned repo teams and can be edited in repo_status.csv.
        if truth(status.get("codeowners")):
            record(source, "codeowners", "already-applied")
        else:
            try:
                result = context.gh.create_codeowners(source["gh_repo"], owners)
                status["codeowners"] = "true"
                clear_error(status, "codeowners")
                if result == "exists":
                    detail = "CODEOWNERS already exists; left unchanged"
                    record(source, "codeowners", "already-exists", detail)
                else:
                    record(source, "codeowners", "applied", "owners: " + ";".join(owners))
                status["settings_updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                save_status(status_rows)
            except (ApiError, RequestException, ValueError) as exc:
                add_error(status, "codeowners", str(exc))
                save_status(status_rows)
                record(source, "codeowners", "failed", str(exc))

        if truth(status.get("protected")):
            record(source, "protected", "already-applied")
        elif not truth(status.get("codeowners")):
            message = "Resolve the CODEOWNERS failure above and rerun step 8"
            add_error(status, "protected", message)
            save_status(status_rows)
            record(source, "protected", "blocked", message)
        else:
            try:
                ruleset_id = context.gh.ensure_default_branch_ruleset(target)
                status["ruleset_id"] = str(ruleset_id)
                status["protected"] = "true"
                clear_error(status, "protected")
                status["settings_updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                save_status(status_rows)
                record(source, "protected", "applied", f"default branch ruleset {ruleset_id}")
            except (ApiError, RequestException, ValueError) as exc:
                add_error(status, "protected", str(exc))
                save_status(status_rows)
                record(source, "protected", "failed", str(exc))

        if truth(status.get("autolink")):
            record(source, "autolink", "already-applied")
        else:
            try:
                context.gh.create_ado_autolink(source["gh_repo"], context.cfg.ado_org)
                status["autolink"] = "true"
                clear_error(status, "autolink")
                status["settings_updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                save_status(status_rows)
                record(source, "autolink", "applied", "AB#<number> to Azure Boards")
            except (ApiError, RequestException, ValueError) as exc:
                add_error(status, "autolink", str(exc))
                save_status(status_rows)
                record(source, "autolink", "failed", str(exc))

        if truth(status.get("codeql")):
            record(source, "codeql", "already-applied")
        else:
            try:
                context.gh.enable_codeql_default_setup(source["gh_repo"])
                status["codeql"] = "true"
                clear_error(status, "codeql")
                status["settings_updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
                save_status(status_rows)
                record(source, "codeql", "applied", "default setup")
            except (ApiError, RequestException, ValueError) as exc:
                add_error(status, "codeql", str(exc))
                save_status(status_rows)
                record(source, "codeql", "failed", str(exc))

    if not args.dry_run:
        save_status(status_rows)
    write_report(output.step_report(8), report, REPORT_FIELDS)
    log.info("Done: %d settings, %d failed or blocked", len(report), failures)
    return 1 if failures else 0
