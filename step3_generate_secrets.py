"""Step 3 - Generate secrets.json from Azure DevOps for the selected repos.

Exports every variable of the pipelines that build the selected repos, plus the variable
groups of their projects, with their values. ADO secret values can't be read through the API,
so they get the placeholder "<SECRET - enter value manually>" for you to fill in.

Re-running is safe: values you already filled in, and entries you moved between "variables"
and "secrets", are kept; only new ADO variables are added. Waves accumulate in the same file.
The previous file is saved as <file>.<timestamp>.bak.

Usage:
    python step3_generate_secrets.py --wave 1
    python step3_generate_secrets.py --all --output other.json
"""

from __future__ import annotations

import os
import shutil
import sys
from datetime import datetime

from common import (SECRET_PLACEHOLDER, RepoIndex, base_parser, load_migration_context, log,
                    placeholder_secret_entries, read_json_file, setup_logging,
                    split_secret_entry, write_json_file)


def merge(existing: dict, key: str, ado_vars: dict, all_secret: bool, stats: dict) -> None:
    entry = split_secret_entry(existing.get(key))
    for name, meta in (ado_vars or {}).items():
        meta = meta or {}
        if name in entry["variables"] or name in entry["secrets"]:
            stats["kept"] += 1
            continue
        if all_secret or meta.get("isSecret"):
            entry["secrets"][name] = SECRET_PLACEHOLDER
            stats["secrets"] += 1
        else:
            entry["variables"][name] = meta.get("value") or ""
            stats["variables"] += 1
    if entry["variables"] or entry["secrets"]:
        existing[key] = entry


def main() -> int:
    parser = base_parser(__doc__, dry_run=False)
    parser.add_argument("--output", help="output file (default: SECRETS_FILE from .env)")
    args = parser.parse_args()
    setup_logging()
    context = load_migration_context(args, include_github=False)
    output = args.output or os.getenv("SECRETS_FILE") or "secrets.json"
    index = RepoIndex(context.selected)

    data = read_json_file(output)
    if os.path.exists(output) and os.path.getsize(output) > 0:
        backup = f"{output}.{datetime.now():%Y%m%d-%H%M%S}.bak"
        shutil.copyfile(output, backup)
        log.info("Existing %s backed up to %s; filled-in values are kept", output, backup)
    groups = data.setdefault("variableGroups", {})
    pipelines = data.setdefault("pipelines", {})
    for section in (groups, pipelines):
        for key in list(section):
            section[key] = split_secret_entry(section[key])

    stats = {"variables": 0, "secrets": 0, "kept": 0}
    for project in sorted({r["ado_project"] for r in context.selected}):
        log.info("Project: %s", project)
        for group in context.ado.variable_groups(project):
            merge(groups, f"{project}/{group['name']}", group.get("variables"),
                  group.get("type") == "AzureKeyVault", stats)
        for defn in context.ado.all_build_definitions(project):
            if index.for_definition(project, defn):
                merge(pipelines, f"{project}/{defn['name']}", defn.get("variables"), False, stats)

    write_json_file(output, data)

    todo = [f"{section}: {key} -> {name}"
            for section, key, name in placeholder_secret_entries(data)]
    log.info("Wrote %s: %d new variables, %d new secrets, %d existing entries kept",
             output, stats["variables"], stats["secrets"], stats["kept"])
    if todo:
        log.warning("MANUAL STEP before step 4: open %s and replace every \"%s\" with the real "
                    "value (%d):", output, SECRET_PLACEHOLDER, len(todo))
        for t in todo:
            log.warning("  %s", t)
        log.warning("Step 4 refuses to run until these are filled in (or use "
                    "--allow-missing-secrets).")
    else:
        log.info("All secrets have a value.")
    log.info("Next: run step4_migrate_variables.py with the same selection")
    return 0


if __name__ == "__main__":
    sys.exit(main())
