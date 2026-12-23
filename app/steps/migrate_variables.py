"""Migrate ADO variable groups and pipeline variables to GitHub variables/secrets
for the selected repos. Values come from ADO and secrets.json (made by step 3).

Routing:
  pipeline variables        -> repo-level on the pipeline's GitHub repo (from repos.csv)
  variable group linked to pipeline(s) -> DEFAULT_LINKED_GROUP_TARGET on those repos
  unlinked group, ADO repo named like the group/project -> that repo
  other unlinked groups     -> org level (GH_ORG_VARIABLE_VISIBILITY)
  mapping.json              -> overrides per group (repo / environment / org / skip)
Conflicting values on a repo go to a GitHub environment named after the pipeline/group.
Conflicting values at org level keep the first value and are reported as 'conflict'.

Usage:
    python run_migration.py --steps 4 --wave 1 --dry-run
    python run_migration.py --steps 4 --wave 1
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from collections import defaultdict
from dataclasses import dataclass, field

from .. import output
from ..ado_client import AdoClient
from ..cli_helpers import ask, banner, write_report
from ..github_client import GhClient
from ..http import ApiError
from ..logging_config import log
from ..migration_context import MigrationContext
from ..naming import gh_name
from ..repo_index import RepoIndex
from ..secret_files import (SECRET_PLACEHOLDER, is_placeholder, is_split_entry,
                            placeholder_secret_entries, read_json_file, split_secret_entry,
                            write_json_file)

VALID_TARGETS = {"repo", "environment", "org", "skip"}
REPORT_FIELDS = ["source", "ado_variable", "target", "gh_name", "type", "status", "detail"]


@dataclass(frozen=True)
class Target:
    kind: str  # org | repo | environment
    repo: str = ""
    environment: str = ""
    visibility: str = "private"
    repos: tuple[str, ...] = ()

    def label(self) -> str:
        if self.kind == "org":
            extra = f" -> {','.join(self.repos)}" if self.visibility == "selected" else ""
            return f"org ({self.visibility}{extra})"
        if self.kind == "repo":
            return f"repo:{self.repo}"
        return f"env:{self.repo}/{self.environment}"


@dataclass
class Item:
    target: Target
    gh_name: str
    ado_name: str
    value: str
    is_secret: bool
    source: str


@dataclass
class Plan:
    items: dict[tuple[Target, str, bool], Item] = field(default_factory=dict)
    report: list[dict] = field(default_factory=list)

    def note(self, source, ado_name, target, gh_name_, kind, status, detail="") -> None:
        self.report.append({"source": source, "ado_variable": ado_name, "target": target,
                            "gh_name": gh_name_, "type": kind, "status": status,
                            "detail": detail})

    def conflicts(self, item: Item) -> Item | None:
        existing = self.items.get((item.target, item.gh_name, item.is_secret))
        return existing if existing and existing.value != item.value else None

    def add(self, item: Item) -> None:
        self.items[(item.target, item.gh_name, item.is_secret)] = item


def secrets_by_name(secrets: dict) -> dict[str, str]:
    """Filled-in secret values by normalized name (top-level entries first)."""
    by_name: dict[str, str] = {}
    for k, v in secrets.items():
        if isinstance(v, str) and not is_placeholder(v):
            by_name.setdefault(gh_name(k), v)
    for section in ("pipelines", "variableGroups"):
        for entry in (secrets.get(section) or {}).values():
            values = (entry.get("secrets") or {}) if is_split_entry(entry) else (entry or {})
            for k, v in values.items():
                if not is_placeholder(v):
                    by_name.setdefault(gh_name(k), v)
    return by_name


def add_variables(plan: Plan, source: str, variables: dict, targets: list[Target],
                  file_entry: dict | None, by_name: dict[str, str], force_secret: bool = False,
                  conflict_env: str | None = None, force_names: set[str] | None = None) -> None:
    file_entry = file_entry or {}
    split = is_split_entry(file_entry)
    file_vars = (file_entry.get("variables") or {}) if split else {}
    file_secrets = (file_entry.get("secrets") or {}) if split else {}
    legacy = {} if split else file_entry  # legacy format: {"NAME": "value"}

    names = dict(variables or {})
    for extra in (*file_vars, *file_secrets):  # names only in secrets.json are added too
        names.setdefault(extra, {})

    for ado_name, meta in names.items():
        meta = meta or {}
        name = gh_name(ado_name)
        if ado_name in file_secrets:
            is_secret, value = True, file_secrets[ado_name]
            if is_placeholder(value):  # fall back to a filled-in secret with the same name
                value = by_name.get(name)
        elif ado_name in file_vars:
            is_secret, value = False, file_vars[ado_name]
        else:
            listed = force_names is not None and (ado_name in legacy or name in force_names)
            is_secret = force_secret or listed or bool(meta.get("isSecret"))
            value = legacy.get(ado_name, by_name.get(name)) if is_secret else meta.get("value")
            if is_secret and is_placeholder(value):
                value = None
        kind = "secret" if is_secret else "variable"
        for t in targets:
            if name.startswith("GITHUB_"):
                plan.note(source, ado_name, t.label(), name, kind, "skipped",
                          "GITHUB_ prefix is reserved")
                continue
            if is_secret and value is None:
                plan.note(source, ado_name, t.label(), name, kind, "skipped",
                          f"secret value missing; fill it in {output.SECRETS}")
                continue
            if value in (None, ""):
                plan.note(source, ado_name, t.label(), name, kind, "skipped",
                          "empty value not allowed in GitHub")
                continue
            item = Item(t, name, ado_name, value, is_secret, source)
            other = plan.conflicts(item)
            if other and t.kind == "repo" and conflict_env:
                # Keep both values: this source's value goes to its own environment
                item = Item(Target("environment", repo=t.repo, environment=conflict_env),
                            name, ado_name, value, is_secret, source)
                log.info("%s %s differs on %s; using environment '%s' for %s", kind, name,
                         t.label(), conflict_env, source)
            elif other:
                plan.note(source, ado_name, t.label(), name, kind, "conflict",
                          f"different value already set by {other.source}; kept that one - "
                          "map this group in mapping.json")
                log.warning("Conflict: %s %s on %s (%s vs %s)", kind, name, t.label(),
                            other.source, source)
                continue
            plan.add(item)


def build_plan(ado: AdoClient, gh: GhClient, cfg: dict, all_rows: list[dict],
               selected: list[dict]) -> Plan:
    plan = Plan()
    mapping = cfg["mapping"].get("variableGroups", {})
    secrets = cfg["secrets"]
    by_name = secrets_by_name(secrets)
    force_names = ({gh_name(k) for k, v in secrets.items()
                    if isinstance(v, str) and not is_placeholder(v)}
                   if cfg["force_listed_secrets"] else None)
    index = RepoIndex(all_rows)
    wave_repos = {r["gh_repo"] for r in selected}

    def usable(repo: str, source: str) -> bool:
        if repo not in wave_repos:
            return False  # handled when its own wave runs
        if not gh.repo_exists(repo):
            plan.note(source, "*", f"repo:{repo}", "", "", "skipped",
                      f"GitHub repo {gh.org}/{repo} not found - run step 2 first")
            return False
        return True

    for project in sorted({r["ado_project"] for r in selected}):
        log.info("Project: %s", project)
        definitions = ado.all_build_definitions(project)
        def_repo = {}
        for d in definitions:
            row = index.for_definition(project, d)
            def_repo[d["id"]] = row["gh_repo"] if row else None

        group_repos: dict[int, set[str]] = {}
        for d in definitions:
            for g in d.get("variableGroups") or []:
                if def_repo.get(d["id"]):
                    group_repos.setdefault(g["id"], set()).add(def_repo[d["id"]])

        # Variable groups first; conflicting pipeline values then go to the pipeline's environment
        for group in ado.variable_groups(project):
            key = f"{project}/{group['name']}"
            source = f"group:{key}"
            linked = set(group_repos.get(group["id"], set()))
            perms = ado.group_pipeline_permissions(project, group["id"])
            if not (perms.get("allPipelines") or {}).get("authorized"):
                for p in perms.get("pipelines") or []:
                    if p.get("authorized") and def_repo.get(p["id"]):
                        linked.add(def_repo[p["id"]])

            # mapping.json > linked pipelines > ADO repo named like group/project > org
            m = mapping.get(key, {})
            kind = m.get("target")
            repos = set(m.get("repos") or linked)
            if not kind:
                if not repos:
                    row = index.for_name(project, group["name"]) or index.for_name(project, project)
                    if row:
                        repos = {row["gh_repo"]}
                        log.info("Group '%s' matched repo '%s' by name", key, row["gh_repo"])
                kind = cfg["default_linked_target"] if repos else "org"
            if kind not in VALID_TARGETS:
                raise SystemExit(f"Invalid target '{kind}' for '{key}' in mapping file")
            if kind == "skip":
                plan.note(source, "*", "", "", "", "skipped", "skipped by mapping file")
                continue

            if kind == "org":
                visibility = m.get("visibility") or cfg["org_visibility"]
                selected_repos = tuple(sorted(r for r in repos if gh.repo_exists(r))) \
                    if visibility == "selected" else ()
                targets = [Target("org", visibility=visibility, repos=selected_repos)]
            else:
                env = (m.get("environment") or group["name"]) if kind == "environment" else ""
                targets = [Target(kind, repo=r, environment=env)
                           for r in sorted(repos) if usable(r, source)]
                if not targets:
                    continue
            add_variables(plan, source, group.get("variables"), targets,
                          (secrets.get("variableGroups") or {}).get(key, {}), by_name,
                          force_secret=group.get("type") == "AzureKeyVault",
                          conflict_env=group["name"], force_names=force_names)

        # Pipeline variables -> repo-level on the pipeline's GitHub repo
        for d in definitions:
            source = f"pipeline:{project}/{d['name']}"
            repo = def_repo.get(d["id"])
            if not repo or not usable(repo, source):
                continue
            file_entry = (secrets.get("pipelines") or {}).get(f"{project}/{d['name']}", {})
            if d.get("variables") or file_entry:
                add_variables(plan, source, d.get("variables"), [Target("repo", repo=repo)],
                              file_entry, by_name, conflict_env=d["name"],
                              force_names=force_names)
    return plan


def execute(plan: Plan, gh: GhClient) -> int:
    failures = 0
    for item in plan.items.values():
        t = item.target
        kind = "secret" if item.is_secret else "variable"
        status, detail = "dry-run", ""
        if not gh.dry_run:
            try:
                if t.kind == "environment":
                    gh.ensure_environment(t.repo, t.environment)
                scope = gh.scope_path(t.kind, t.repo, t.environment)
                extra = gh.visibility_fields(t.kind, t.visibility, t.repos)
                fn = gh.set_secret if item.is_secret else gh.set_variable
                status = fn(scope, item.gh_name, item.value, extra)
            except ApiError as e:
                status, detail = "failed", str(e)
                failures += 1
                log.error("%s %s on %s: %s", kind, item.gh_name, t.label(), e)
        log.info("[%s] %-8s %-32s -> %s (from %s)", status, kind, item.gh_name, t.label(),
                 item.source)
        plan.note(item.source, item.ado_name, t.label(), item.gh_name, kind, status, detail)
    return failures


def plan_config(context: MigrationContext, args) -> dict:
    cfg = context.cfg
    default_linked = cfg.setting("DEFAULT_LINKED_GROUP_TARGET", "repo")
    org_visibility = cfg.setting("GH_ORG_VARIABLE_VISIBILITY", "private")
    if default_linked not in ("repo", "environment", "org"):
        raise SystemExit("DEFAULT_LINKED_GROUP_TARGET must be repo, environment or org")
    if org_visibility not in ("all", "private", "selected"):
        raise SystemExit("GH_ORG_VARIABLE_VISIBILITY must be all, private or selected")
    mapping = read_json_file(cfg.setting("MAPPING_FILE", "mapping.json"), "mapping file")
    if (cfg.gh_repo_org_prefix or args.repo_suffix
            or any(row.get("gh_repo_base", row["gh_repo"]) != row["gh_repo"]
                   for row in context.all_rows)):
        targets_by_base = defaultdict(set)
        for row in context.all_rows:
            if row["gh_repo"]:
                targets_by_base[row.get("gh_repo_base", row["gh_repo"])].add(row["gh_repo"])
        for name, group in mapping.get("variableGroups", {}).items():
            repos = group.get("repos")
            if not repos:
                continue
            for i, repo in enumerate(repos):
                targets = targets_by_base.get(repo)
                if targets and len(targets) > 1:
                    raise SystemExit(f"Repo {repo!r} in mapping group {name!r} is ambiguous. "
                                     f"Use a full GitHub target name: {', '.join(sorted(targets))}")
                if targets:
                    repos[i] = next(iter(targets))
    return {
        "mapping": mapping,
        "secrets": read_json_file(output.SECRETS, "secrets file"),
        "default_linked_target": default_linked,
        "org_visibility": org_visibility,
        "force_listed_secrets": cfg.flag("SECRETS_FILE_FORCES_SECRET", True),
    }


def missing_secrets(args, context: MigrationContext) -> list[tuple[str, str, str]]:
    """(section, key, name) of secrets step 4 would skip because secrets.json has no value yet.
    The file is re-read on every call."""
    logger = logging.getLogger("ado2gh")
    level = logger.level
    logger.setLevel(logging.WARNING)  # keep the plan quiet; we only need the missing secrets
    try:
        plan = build_plan(
            context.ado, context.gh, plan_config(context, args),
            context.all_rows, context.selected,
        )
    finally:
        logger.setLevel(level)
    section = {"group": "variableGroups", "pipeline": "pipelines"}
    return sorted({(section[r["source"].split(":", 1)[0]], r["source"].split(":", 1)[1],
                    r["ado_variable"]) for r in plan.report
                   if r["detail"].startswith("secret value missing")})


def write_placeholders(path: str, missing: list[tuple[str, str, str]]) -> int:
    """Make sure every missing secret is in secrets.json with the placeholder value."""
    data = read_json_file(path)
    added = 0
    for section, key, name in missing:
        entries = data.setdefault(section, {})
        entry = split_secret_entry(entries.get(key))
        if name not in entry["secrets"] and name not in entry["variables"]:
            entry["secrets"][name] = SECRET_PLACEHOLDER
            added += 1
        entries[key] = entry
    if added:
        write_json_file(path, data)
    return added


def placeholder_lines(path: str) -> list[str]:
    """'line N: NAME' for every placeholder in the file, to find them quickly in an editor."""
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [f"line {i}: {line.split(':', 1)[0].strip().strip('\"')}"
                for i, line in enumerate(f, 1) if SECRET_PLACEHOLDER in line]


def open_in_editor(path: str) -> None:
    code = shutil.which("code") or shutil.which("code.cmd")
    try:
        if code:
            subprocess.Popen([code, path], shell=code.lower().endswith(".cmd"))
        elif hasattr(os, "startfile"):
            os.startfile(path)
    except OSError:
        pass


def placeholders_in_file(path: str) -> list[str]:
    """Every entry in secrets.json that still has the placeholder value."""
    return [f"{key} -> {name}"
            for _, key, name in placeholder_secret_entries(read_json_file(path))]


def secrets_pause(args, context: MigrationContext) -> None:
    """Always stop before step 4 so secrets.json can be edited; re-read and check it on every
    'continue'."""
    path = os.path.abspath(output.SECRETS)
    first = True
    while True:
        try:
            missing = missing_secrets(args, context)  # placeholders this run needs
            added = write_placeholders(path, missing)
            needed = [f"{key} -> {name}" for _, key, name in missing]
            other = [p for p in placeholders_in_file(path) if p not in needed]
        except json.JSONDecodeError as e:
            print(f"\n{path} is not valid JSON: {e.msg} (line {e.lineno}, column {e.colno}). "
                  "Fix it, save, and type continue.")
            if ask("Ready?", ("continue", "abort")) == "abort":
                raise SystemExit("Aborted by user. Resume later with --steps 4-6.")
            continue
        if not first and not missing:
            print("\nAll secrets needed for this run have a value - continuing with step 4.")
            return
        banner("MANUAL STEP: fill in the secrets before they are pushed to GitHub")
        print(f"File: {path}")
        if added:
            print(f"({added} missing placeholder(s) were just added to the file.)")
        if missing:
            print(f"\nNeeded for this run ({len(missing)}):")
            for m in needed:
                print(f"  - {m}")
        else:
            print("\nNo placeholders left for the repos in this run.")
        if other:
            print(f"\nOther placeholders in the file, not used by this run ({len(other)}):")
            for m in other:
                print(f"  - {m}")
        lines = placeholder_lines(path)
        if lines:
            print(f"\nReplace \"{SECRET_PLACEHOLDER}\" with the real value at:")
            for line in lines:
                print(f"  {line}")
        if first and not args.no_open:
            open_in_editor(path)
            print("\nOpened the file in your editor. If it was already open, reload it first "
                  "(it may have just been rewritten) so you don't save an older version.")
        print("\nSave the file, then type 'continue' (the file is re-read and checked), 'skip' to "
              "migrate without the missing secrets, or 'abort'. Placeholders are never pushed.")
        answer = ask("Ready?", ("continue", "skip", "abort"))
        first = False
        if answer == "abort":
            raise SystemExit("Aborted by user. Resume later with --steps 4-6.")
        if answer == "skip":
            args.allow_missing_secrets = bool(missing)
            return
        # 'continue' -> loop: re-read the file and check again


def run(args, context: MigrationContext) -> int:
    ado, gh = context.ado, context.gh

    plan = build_plan(ado, gh, plan_config(context, args), context.all_rows, context.selected)
    missing = sorted({f"{r['source']} -> {r['ado_variable']}" for r in plan.report
                      if r["detail"].startswith("secret value missing")})
    if missing:
        log.warning("MANUAL STEP: %d secret(s) still need a value in %s "
                    "(\"<SECRET - enter value manually>\"):", len(missing), output.SECRETS)
        for m in missing:
            log.warning("  %s", m)
        if not args.dry_run and not args.allow_missing_secrets:
            log.error("Stopped before changing anything. Fill in the secrets and run again, or use "
                      "--allow-missing-secrets to skip them.")
            write_report(output.step_report(4), plan.report, REPORT_FIELDS)
            return 2
    failures = execute(plan, gh)
    write_report(output.step_report(4), plan.report, REPORT_FIELDS)
    skipped = sum(1 for r in plan.report if r["status"] in ("skipped", "conflict"))
    log.info("Done: %d planned, %d skipped/conflicts, %d failed%s", len(plan.items), skipped,
             failures, " (dry run)" if args.dry_run else "")
    return 1 if failures else 0
