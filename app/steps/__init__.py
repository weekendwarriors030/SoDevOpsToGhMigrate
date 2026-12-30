"""Select and dispatch migration steps."""

from __future__ import annotations

from argparse import ArgumentTypeError, Namespace

from ..ado_client import AdoClient
from ..cli_helpers import banner
from ..config import Config
from ..github_client import GhClient
from ..migration_context import MigrationContext
from . import (add_teams_to_repos, create_ado_pipelines, generate_secrets, inventory,
               migrate_repos, migrate_variables, placeholder_workflows, repo_settings,
               sync_ado_to_gh)

STEPS = {
    1: ("Inventory", inventory.run),
    2: ("Migrate repos (GEI)", migrate_repos.run),
    3: ("Generate secrets.json", generate_secrets.run),
    4: ("Migrate variables & secrets", migrate_variables.run),
    5: ("Create GitHub workflows", placeholder_workflows.run),
    6: ("Rewire or create Azure Pipelines for GitHub repos", create_ado_pipelines.run),
    7: ("Grant GitHub teams repository access", add_teams_to_repos.run),
    8: ("Configure GitHub repository settings", repo_settings.run),
    9: ("Sync latest ADO default branch changes to GitHub", sync_ado_to_gh.run),
}
DEFAULT_STEPS = f"1-{max(STEPS)}"
DRY_RUN_STEPS = {2, 4, 5, 6, 7, 8, 9}


def parse_steps(text: str) -> list[int]:
    text = text or DEFAULT_STEPS
    selected = set()
    try:
        for part in text.replace(" ", "").split(","):
            if not part:
                continue
            lo, _, hi = part.partition("-")
            first, last = int(lo), int(hi or lo)
            if not 1 <= first <= last <= max(STEPS):
                raise ValueError
            selected.update(range(first, last + 1))
        if not selected:
            raise ValueError
    except ValueError:
        raise ArgumentTypeError(f"must use step numbers {DEFAULT_STEPS}, got {text!r}") from None
    return sorted(selected)


def steps(n: int, args: Namespace, cfg: Config, all_rows: list[dict], selected: list[dict]) -> None:
    name, run_step = STEPS[n]
    context = MigrationContext(
        cfg, all_rows, selected, AdoClient(cfg.ado_org_url, cfg.ado_pat),
        GhClient(cfg.gh_api_url, cfg.gh_org, cfg.gh_token, dry_run=args.dry_run),
    )
    if n == 4 and not args.allow_missing_secrets:
        migrate_variables.secrets_pause(args, context)
    preview = " (dry run)" if args.dry_run and n in DRY_RUN_STEPS else ""
    banner(f"Step {n}: {name}{preview}")
    code = run_step(args, context)
    if not code or (n == 3 and args.dry_run):
        return
    remaining = ",".join(str(step) for step in args.steps if step >= n)
    raise SystemExit(f"\nStep {n} failed (exit code {code}) - stopped. "
                     f"Fix the problem and resume with --steps {remaining}.")
