"""Step 4 - Migrate ADO variable groups and pipeline variables to GitHub variables/secrets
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
    python step4_migrate_variables.py --wave 1 --dry-run
    python step4_migrate_variables.py --wave 1
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field

from common import (AdoClient, ApiError, GhClient, RepoIndex, base_parser, gh_name,
                    is_placeholder, is_split_entry, load_config, load_repos, log, select_repos,
                    setup_logging, write_report)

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
                          "secret value missing; fill it in secrets.json")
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
        if gh.repo(repo) is None:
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
                selected_repos = tuple(sorted(r for r in repos if gh.repo(r) is not None)) \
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


def load_json(path: str, label: str) -> dict:
    if not path or not os.path.exists(path) or os.path.getsize(path) == 0:
        log.info("No %s found at '%s', continuing without it", label, path)
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def plan_config(cfg) -> dict:
    default_linked = cfg.setting("DEFAULT_LINKED_GROUP_TARGET", "repo")
    org_visibility = cfg.setting("GH_ORG_VARIABLE_VISIBILITY", "private")
    if default_linked not in ("repo", "environment", "org"):
        raise SystemExit("DEFAULT_LINKED_GROUP_TARGET must be repo, environment or org")
    if org_visibility not in ("all", "private", "selected"):
        raise SystemExit("GH_ORG_VARIABLE_VISIBILITY must be all, private or selected")
    return {
        "mapping": load_json(cfg.setting("MAPPING_FILE", "mapping.json"), "mapping file"),
        "secrets": load_json(cfg.setting("SECRETS_FILE", "secrets.json"), "secrets file"),
        "default_linked_target": default_linked,
        "org_visibility": org_visibility,
        "force_listed_secrets": cfg.flag("SECRETS_FILE_FORCES_SECRET", True),
    }


def main() -> int:
    parser = base_parser(__doc__)
    parser.add_argument("--report", default="step4_report.csv")
    parser.add_argument("--allow-missing-secrets", action="store_true",
                        help="run even if secrets.json still has unfilled placeholders "
                             "(those secrets are skipped)")
    args = parser.parse_args()
    setup_logging()
    cfg = load_config(args.env_file)
    ado = AdoClient(cfg.ado_org_url, cfg.ado_pat)
    gh = GhClient(cfg.gh_api_url, cfg.gh_org, cfg.gh_token, args.dry_run)
    all_rows = load_repos(cfg.repos_csv)
    selected = select_repos(all_rows, args)

    plan = build_plan(ado, gh, plan_config(cfg), all_rows, selected)
    missing = sorted({f"{r['source']} -> {r['ado_variable']}" for r in plan.report
                      if r["detail"].startswith("secret value missing")})
    if missing:
        log.warning("MANUAL STEP: %d secret(s) still need a value in secrets.json "
                    "(\"<SECRET - enter value manually>\"):", len(missing))
        for m in missing:
            log.warning("  %s", m)
        if not args.dry_run and not args.allow_missing_secrets:
            log.error("Stopped before changing anything. Fill in the secrets and run again, or use "
                      "--allow-missing-secrets to skip them.")
            write_report(args.report, plan.report, REPORT_FIELDS)
            return 2
    failures = execute(plan, gh)
    write_report(args.report, plan.report, REPORT_FIELDS)
    skipped = sum(1 for r in plan.report if r["status"] in ("skipped", "conflict"))
    log.info("Done: %d planned, %d skipped/conflicts, %d failed%s", len(plan.items), skipped,
             failures, " (dry run)" if args.dry_run else "")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())