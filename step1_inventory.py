"""Step 1 - Inventory: list every ADO repo and pipeline.

Writes:
  repos.csv      one row per ADO repo. Edit the 'wave', 'gh_repo' and 'gh_visibility' columns
                 to plan the migration. Re-running keeps your edits and adds new repos.
  pipelines.csv  one row per ADO pipeline (informational).

Usage:
    python step1_inventory.py
    python step1_inventory.py --project MyProject
"""

from __future__ import annotations

import os
import sys
from collections import Counter

from common import (AdoClient, GhClient, base_parser, gh_repo_name, load_config,
                    load_repos, log, save_repos, setup_logging, write_report)


def main() -> int:
    parser = base_parser(__doc__, selection=False, dry_run=False)
    parser.add_argument("--project", action="append", default=[],
                        help="only inventory this ADO project (repeatable)")
    args = parser.parse_args()
    setup_logging()
    cfg = load_config(args.env_file)
    ado = AdoClient(cfg.ado_org_url, cfg.ado_pat)
    gh = GhClient(cfg.gh_api_url, cfg.gh_org, cfg.gh_token)

    existing = {(r["ado_project"], r["ado_repo"]): r
                for r in (load_repos(cfg.repos_csv) if os.path.exists(cfg.repos_csv) else [])}
    rows, pipelines = [], []
    projects = [p["name"] for p in ado.projects()]
    if args.project:
        projects = [p for p in projects if p in args.project]

    for project in projects:
        log.info("Project: %s", project)
        definitions = ado.all_build_definitions(project)
        per_repo = Counter()
        for d in definitions:
            repo = d.get("repository") or {}
            per_repo[repo.get("id") or repo.get("name")] += 1
            pipelines.append({
                "ado_project": project, "pipeline_id": d["id"], "pipeline_name": d["name"],
                "folder": d.get("path", ""), "repo_type": repo.get("type", ""),
                "ado_repo": (repo.get("name") or "").split("/")[-1],
                "variables": len(d.get("variables") or {}),
                "variable_groups": len(d.get("variableGroups") or []),
                "disabled": d.get("queueStatus") == "disabled",
            })
        for r in ado.repositories(project):
            old = existing.pop((project, r["name"]), {})
            rows.append({
                "wave": old.get("wave", ""),
                "ado_project": project,
                "ado_repo": r["name"], # + args.repo_suffix,
                "gh_repo": old.get("gh_repo") or gh_repo_name(r["name"]),
                "gh_visibility": old.get("gh_visibility") or "private",
                "ado_repo_id": r["id"],
                "ado_default_branch": (r.get("defaultBranch") or "").removeprefix("refs/heads/"),
                "size_bytes": r.get("size", 0),
                "pipelines": per_repo.get(r["id"], 0) + per_repo.get(r["name"], 0),
                "notes": old.get("notes", ""),
            })
    # Keep rows of projects not scanned this time (e.g. with --project)
    rows.extend(existing.values())

    # Flag problems that would break later steps
    counts = Counter(r["gh_repo"].lower() for r in rows)
    for r in rows:
        flags = [f for f in r["notes"].split("; ") if f and not f.startswith("CHECK:")]
        if counts[r["gh_repo"].lower()] > 1:
            flags.append("CHECK: duplicate gh_repo name, rename one")
        if str(r["size_bytes"]) == "0" and not r["ado_default_branch"]:
            flags.append("CHECK: empty repo, GEI can't migrate it")
        if gh.repo(r["gh_repo"]) is not None:
            flags.append("CHECK: GitHub repo already exists")
        r["notes"] = "; ".join(flags)

    rows.sort(key=lambda r: (r["ado_project"].lower(), r["ado_repo"].lower()))
    save_repos(cfg.repos_csv, rows)
    write_report("pipelines.csv", pipelines, list(pipelines[0]) if pipelines else ["ado_project"])
    log.info("Wrote %s: %d repos (%d already have a wave), %d pipelines", cfg.repos_csv,
             len(rows), sum(1 for r in rows if r["wave"]), len(pipelines))
    for r in rows:
        if "CHECK:" in r["notes"]:
            log.warning("%s/%s: %s", r["ado_project"], r["ado_repo"], r["notes"])
    log.info("Next: fill in the 'wave' column in %s, then run step2_migrate_repos.py --wave 1",
             cfg.repos_csv)
    return 0


if __name__ == "__main__":
    sys.exit(main())