"""Run the ADO -> GitHub migration (steps 1-9) for a wave, with a pause to fill in secrets.
Step 6 rewires or creates Azure Pipelines in each repo's source project.
Step 7 applies repository access for existing GitHub teams from output/ado/repos.csv.
Step 8 applies baseline GitHub repository settings and records them in output/repo_status.csv.
Step 9 syncs ADO master or main to the GitHub default branch.

    python run_migration.py --wave 1                  # all steps
    python run_migration.py --wave 1 --steps 3-5      # only steps 3, 4 and 5
    python run_migration.py --wave 1 --steps 2,4,6    # selected steps
    python run_migration.py --wave 1 --dry-run        # preview steps 2, 4, 5, 6, 7, 8 and 9

Pauses:
  after step 1  if the selection matches no repos (edit 'wave' in output/ado/repos.csv, type continue)
  before step 4: fill in the secret placeholders in output/ado/secrets.json and type continue;
                the file is re-read and checked every time (placeholders are never pushed)
Stops when a step fails.
"""

from __future__ import annotations

import argparse
import sys
from argparse import ArgumentParser, Namespace

from app.cli_helpers import ask, banner, setup_logging
from app.config import load_config
from app.naming import github_repo_target
from app.output import REPOS
from app.repositories import load_repos, select_repos
from app.steps import DEFAULT_STEPS, parse_steps, steps


def selection_args(args) -> list[str]:
    out = [x for w in args.wave for x in ("--wave", w)]
    out += [x for r in args.repo for x in ("--repo", r)]
    out += [x for p in args.project for x in ("--project", p)]
    return out + (["--all"] if args.all else [])


def parse_args() -> tuple[Namespace, ArgumentParser]:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--steps", type=parse_steps, default=DEFAULT_STEPS,
                        help="steps to run, e.g. %(default)s (default), 3-5, 2,7,8")
    parser.add_argument("--wave", action="append", default=[], help=f"wave(s) from {REPOS}")
    parser.add_argument("--repo", action="append", default=[], help="repo or project/repo")
    parser.add_argument("--all", action="store_true", help=f"every repo in {REPOS}")
    parser.add_argument("--dry-run", action="store_true", help="preview remote changes and write local reports")
    parser.add_argument("--trigger", action=argparse.BooleanOptionalAction, default=True,
                        help="dispatch workflows once (step 5)")
    parser.add_argument("--no-open", action="store_true",
                        help="skip opening the secrets file in an editor at the secrets pause")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--repo-suffix", default="",
                        help="append this suffix to GitHub target repo names for this run")
    parser.add_argument("--override-repo-names", action="store_true",
                        help="run only step 2's post-migration repository name repair")
    parser.add_argument("--project", action="append", default=[],
                        help="scope inventory and selected repos to this ADO project (repeatable)")
    parser.add_argument("--allow-missing-secrets", action="store_true",
                        help="skip the step 4 pause and any unfilled secrets")
    parser.add_argument("--direct", action="store_true",
                        help="commit golden-path workflows to the default branch without a pull request")
    parser.add_argument("--rewrite-default-branch", metavar="BRANCH",
                        help="in step 5, set each selected GitHub repo's default branch and "
                             "common workflow/pipeline YAML branch refs to BRANCH")
    parser.add_argument("--branch", help="branch override when creating or cloning Azure Pipelines")
    parser.add_argument("--yaml-path", help="YAML path override when creating or cloning YAML pipelines")
    args = parser.parse_args()
    return args, parser


def main() -> int:
    args, parser = parse_args()
    selected_steps = args.steps
    setup_logging()
    cfg = load_config(args.env_file)

    if any(n > 1 for n in selected_steps) and not (args.wave or args.repo or args.all or args.project):
        parser.error("Select repos with --wave N, --repo NAME, --project NAME or --all")
    if 6 in selected_steps and not cfg.ado_github_service_connection_id:
        parser.error("Set ADO_GITHUB_SERVICE_CONNECTION_ID in .env")

    print(f"Running steps {', '.join(map(str, selected_steps))}"
          f"{' (dry run)' if args.dry_run else ''} for: {' '.join(selection_args(args)) or '-'}")

    all_rows, selected = [], []
    for n in selected_steps:
        if n > 1 and not selected:
            while True:
                all_rows = load_repos(REPOS)
                for row in all_rows:
                    row["gh_repo_base"] = row["gh_repo"]
                    row["gh_repo"] = github_repo_target(row, cfg.ado_org,
                                                        cfg.gh_repo_org_prefix, args.repo_suffix)
                selected = select_repos(all_rows, args)
                if selected:
                    break
                if args.project and (args.all or not (args.wave or args.repo)):
                    projects = ", ".join(args.project)
                    raise SystemExit(f"No repos in {REPOS} match --project {projects!r}")
                banner("MANUAL STEP: plan the wave")
                print(f"The selection matches no repos in {REPOS}. Check --project/--repo or fill "
                      "in the 'wave' column, save, then type 'continue'.")
                if ask("Ready?", ("continue", "abort")) == "abort":
                    raise SystemExit("Aborted by user.")

        steps(n, args, cfg, all_rows, selected)
    banner("Done")
    return 0



if __name__ == "__main__":
    sys.exit(main())
