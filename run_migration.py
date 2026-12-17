"""Run the ADO -> GitHub migration (steps 1-8) for a wave, with a pause to fill in secrets.
Step 7 creates Azure Pipelines in each repo's source project for migrated GitHub repos.
Step 8 applies repository access for existing GitHub teams from repos.csv.

    python run_migration.py --wave 1                  # all steps
    python run_migration.py --wave 1 --steps 3-5      # only steps 3, 4 and 5
    python run_migration.py --wave 1 --steps 2,4,6    # selected steps
    python run_migration.py --wave 1 --dry-run        # preview steps 2, 4, 5, 7 and 8

Pauses:
  after step 1  if the selection matches no repos (edit 'wave' in repos.csv, type continue)
  before step 4: fill in the secret placeholders in secrets.json and type continue;
                the file is re-read and checked every time (placeholders are never pushed)
Stops when a step fails.
"""

from __future__ import annotations

import argparse
import os
import sys

from common import ask, banner, load_config, load_repos, select_repos, setup_logging
from steps.steps import DEFAULT_STEPS, parse_steps, steps

HERE = os.path.dirname(os.path.abspath(__file__))


def selection_args(args) -> list[str]:
    out = [x for w in args.wave for x in ("--wave", w)]
    out += [x for r in args.repo for x in ("--repo", r)]
    return out + (["--all"] if args.all else [])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--steps", type=parse_steps, default=DEFAULT_STEPS,
                        help="steps to run, e.g. %(default)s (default), 3-5, 2,7,8")
    parser.add_argument("--wave", action="append", default=[], help="wave(s) from repos.csv")
    parser.add_argument("--repo", action="append", default=[], help="repo or project/repo")
    parser.add_argument("--all", action="store_true", help="every repo in repos.csv")
    parser.add_argument("--dry-run", action="store_true", help="preview remote changes and write local reports")
    parser.add_argument("--trigger", action=argparse.BooleanOptionalAction, default=True,
                        help="run the placeholder workflows once (step 5, default: enabled)")
    parser.add_argument("--no-open", action="store_true",
                        help="don't open secrets.json in an editor at the secrets pause")
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--repo-suffix", default="",
                        help="append this suffix to GitHub target repo names for this run")
    parser.add_argument("--project", action="append", default=[],
                        help="scope ADO inventory to this project (repeatable)")
    parser.add_argument("--team-map", help="team inventory CSV (default: team_repos.csv)")
    parser.add_argument("--secrets-file", "--output",
                        help="shared secrets file (default: SECRETS_FILE or secrets.json)")
    parser.add_argument("--allow-missing-secrets", action="store_true",
                        help="skip the step 4 pause and any unfilled secrets")
    parser.add_argument("--direct", action="store_true",
                        help="commit golden-path workflows to the default branch without a pull request")
    parser.add_argument("--service-connection-id", help="Azure Pipelines GitHub service connection ID")
    parser.add_argument("--branch", help="branch for Azure Pipelines (default: ADO_PIPELINE_BRANCH or master)")
    parser.add_argument("--yaml-path", help="override the Azure Pipelines YAML path for selected repos")
    parser.add_argument("--report", help="output path when running a single report-writing step")
    args = parser.parse_args()
    os.chdir(HERE)
    selected_steps = args.steps
    if any(n > 1 for n in selected_steps) and not (args.wave or args.repo or args.all):
        parser.error("Select repos with --wave N, --repo NAME or --all")
    if args.report and len(set(selected_steps) - {1, 3}) != 1:
        parser.error("--report requires a single report-writing step")

    setup_logging()
    cfg = load_config(args.env_file)
    args.secrets_file = args.secrets_file or cfg.setting("SECRETS_FILE", "secrets.json")
    args.team_map = args.team_map or cfg.setting("TEAM_REPO_MAP_CSV", "team_repos.csv")
    args.service_connection_id = (args.service_connection_id
                                  or cfg.setting("ADO_GITHUB_SERVICE_CONNECTION_ID").strip())
    if 7 in selected_steps and not args.service_connection_id:
        parser.error("Set ADO_GITHUB_SERVICE_CONNECTION_ID in .env or pass --service-connection-id")

    print(f"Running steps {', '.join(map(str, selected_steps))}"
          f"{' (dry run)' if args.dry_run else ''} for: {' '.join(selection_args(args)) or '-'}")

    all_rows, selected = [], []
    for n in selected_steps:
        if n > 1 and not selected:
            while True:
                all_rows = load_repos(cfg.repos_csv)
                for row in all_rows:
                    if row["gh_repo"]:
                        row["gh_repo"] += args.repo_suffix
                selected = select_repos(all_rows, args)
                if selected:
                    break
                banner("MANUAL STEP: plan the wave")
                print("The selection matches no repos in repos.csv. Fill in the 'wave' column "
                      "(or fix --repo), save, then type 'continue'.")
                if ask("Ready?", ("continue", "abort")) == "abort":
                    raise SystemExit("Aborted by user.")

        steps(n, args, cfg, all_rows, selected)
    banner("Done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
