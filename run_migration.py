"""Run the ADO -> GitHub migration (steps 1-7) for a wave, with a pause to fill in secrets.
Step 7 creates Azure Pipelines in each repo's source project for migrated GitHub repos.

    python run_migration.py --wave 1                  # all steps
    python run_migration.py --wave 1 --steps 3-5      # only steps 3, 4 and 5
    python run_migration.py --wave 1 --steps 2,4,6    # selected steps
    python run_migration.py --wave 1 --dry-run        # preview steps 2, 4, 5 and 7

Pauses:
  after step 1  if the selection matches no repos (edit 'wave' in repos.csv, type continue)
  before step 4 always: fill in the secret placeholders in secrets.json and type continue;
                the file is re-read and checked every time (placeholders are never pushed)
Stops when a step fails.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys

from common import (SECRET_PLACEHOLDER, AdoClient, Config, GhClient, load_config, load_repos,
                    select_repos)

STEPS = {
    1: ("Inventory", "step1_inventory.py"),
    2: ("Migrate repos (GEI)", "step2_migrate_repos.py"),
    3: ("Generate secrets.json", "step3_generate_secrets.py"),
    4: ("Migrate variables & secrets", "step4_migrate_variables.py"),
    5: ("Placeholder workflows", "step5_placeholder_workflows.py"),
    6: ("Validate", "step6_validate.py"),
    7: ("Create Azure Pipelines for GitHub repos", "step7_create_ado_pipelines.py"),
}
DRY_RUN_STEPS = {2, 4, 5, 7}
HERE = os.path.dirname(os.path.abspath(__file__))


def parse_steps(text: str) -> list[int]:
    steps: set[int] = set()
    for part in text.replace(" ", "").split(","):
        if not part:
            continue
        lo, _, hi = part.partition("-")
        steps.update(range(int(lo), int(hi or lo) + 1))
    if not steps or not steps <= set(STEPS):
        raise SystemExit(f"--steps must use step numbers 1-7, got '{text}'")
    return sorted(steps)


def banner(text: str) -> None:
    print(f"\n{'=' * 78}\n  {text}\n{'=' * 78}", flush=True)


def ask(prompt: str, choices: tuple[str, ...]) -> str:
    while True:
        try:
            answer = input(f"\n{prompt} [{'/'.join(choices)}]: ").strip().lower()
        except EOFError:
            raise SystemExit("\nNo input available (non-interactive shell) - aborted.")
        if answer in choices:
            return answer
        print(f"Please type one of: {', '.join(choices)}")


def selection_args(args) -> list[str]:
    out = [x for w in args.wave for x in ("--wave", w)]
    out += [x for r in args.repo for x in ("--repo", r)]
    return out + (["--all"] if args.all else [])


def run_step(n: int, args, extra: list[str]) -> int:
    name, script = STEPS[n]
    cmd = [sys.executable, os.path.join(HERE, script), "--env-file", args.env_file]
    if n != 1:
        cmd += selection_args(args)
    if args.dry_run and n in DRY_RUN_STEPS:
        cmd.append("--dry-run")
    cmd += extra
    banner(f"Step {n}: {name}{' (dry run)' if args.dry_run and n in DRY_RUN_STEPS else ''}")
    return subprocess.call(cmd)


def selected_repos(args) -> list[dict]:
    cfg = load_config(args.env_file)
    try:
        return select_repos(load_repos(cfg.repos_csv), args)
    except SystemExit:
        return []


def missing_secrets(args) -> list[tuple[str, str, str]]:
    """(section, key, name) of secrets step 4 would skip because secrets.json has no value yet.
    The file is re-read on every call."""
    from step4_migrate_variables import build_plan, plan_config

    cfg = load_config(args.env_file)
    rows = load_repos(cfg.repos_csv)
    logger = logging.getLogger("ado2gh")
    level = logger.level
    logger.setLevel(logging.WARNING)  # keep the plan quiet; we only need the missing secrets
    try:
        plan = build_plan(AdoClient(cfg.ado_org_url, cfg.ado_pat),
                          GhClient(cfg.gh_api_url, cfg.gh_org, cfg.gh_token, dry_run=True),
                          plan_config(cfg), rows, select_repos(rows, args))
    finally:
        logger.setLevel(level)
    section = {"group": "variableGroups", "pipeline": "pipelines"}
    return sorted({(section[r["source"].split(":", 1)[0]], r["source"].split(":", 1)[1],
                    r["ado_variable"]) for r in plan.report
                   if r["detail"].startswith("secret value missing")})


def write_placeholders(path: str, missing: list[tuple[str, str, str]]) -> int:
    """Make sure every missing secret is in secrets.json with the placeholder value."""
    from common import SECRET_PLACEHOLDER
    from step3_generate_secrets import to_split
    data = {}
    if os.path.exists(path) and os.path.getsize(path) > 0:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    added = 0
    for section, key, name in missing:
        entries = data.setdefault(section, {})
        entry = to_split(entries.get(key))
        if name not in entry["secrets"] and name not in entry["variables"]:
            entry["secrets"][name] = SECRET_PLACEHOLDER
            added += 1
        entries[key] = entry
    if added:
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
    return added


def placeholder_lines(path: str) -> list[str]:
    """'line N: NAME' for every placeholder in the file, to find them quickly in an editor."""
    from common import SECRET_PLACEHOLDER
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
    from common import SECRET_PLACEHOLDER
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return []
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return [f"{key} -> {name}"
            for section in ("variableGroups", "pipelines")
            for key, entry in (data.get(section) or {}).items() if isinstance(entry, dict)
            for name, value in (entry.get("secrets") or {}).items() if value == SECRET_PLACEHOLDER]


def secrets_pause(args) -> list[str]:
    """Pause before step 4 for secret review, unless SKIP_SECRETS_PROMPT is enabled."""
    path = os.path.abspath(os.getenv("SECRETS_FILE") or "secrets.json")
    first = True
    while True:
        try:
            missing = missing_secrets(args)          # placeholders this run needs
            added = write_placeholders(path, missing)
            needed = [f"{key} -> {name}" for _, key, name in missing]
            other = [p for p in placeholders_in_file(path) if p not in needed]
        except json.JSONDecodeError as e:
            print(f"\n{path} is not valid JSON: {e.msg} (line {e.lineno}, column {e.colno}). "
                  "Fix it, save, and type continue.")
            if ask("Ready?", ("continue", "abort")) == "abort":
                raise SystemExit("Aborted by user. Resume later with --steps 4-6.")
            continue
        if Config.flag("SKIP_SECRETS_PROMPT", False):
            log.info("SKIP_SECRETS_PROMPT is enabled; continuing without manual review. "
                     "Unfilled secrets will be skipped.")
            return ["--allow-missing-secrets"] if missing else []
        if not first and not missing:
            print("\nAll secrets needed for this run have a value - continuing with step 4.")
            return []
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
            return ["--allow-missing-secrets"] if missing else []
        # 'continue' -> loop: re-read the file and check again


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--steps", default="1-7", help="steps to run, e.g. 1-7 (default), 3-5, 2,4,7")
    parser.add_argument("--wave", action="append", default=[], help="wave(s) from repos.csv")
    parser.add_argument("--repo", action="append", default=[], help="repo or project/repo")
    parser.add_argument("--all", action="store_true", help="every repo in repos.csv")
    parser.add_argument("--dry-run", action="store_true", help="change nothing")
    parser.add_argument("--no-trigger", action="store_true",
                        help="don't run the placeholder workflows once (step 5)")
    parser.add_argument("--no-open", action="store_true",
                        help="don't open secrets.json in an editor at the secrets pause")
    parser.add_argument("--env-file", default=".env")
    args = parser.parse_args()
    os.chdir(HERE)
    steps = parse_steps(args.steps)
    if any(n > 1 for n in steps) and not (args.wave or args.repo or args.all):
        raise SystemExit("Select repos with --wave N, --repo NAME or --all")
    load_config(args.env_file)  # fail early on missing settings
    print(f"Running steps {', '.join(map(str, steps))}"
          f"{' (dry run)' if args.dry_run else ''} for: {' '.join(selection_args(args)) or '-'}")

    for n in steps:
        extra: list[str] = []
        if n > 1:
            while not selected_repos(args):
                banner("MANUAL STEP: plan the wave")
                print("The selection matches no repos in repos.csv. Fill in the 'wave' column "
                      "(or fix --repo), save, then type 'continue'.")
                if ask("Ready?", ("continue", "abort")) == "abort":
                    raise SystemExit("Aborted by user.")
        if n == 4:
            extra = secrets_pause(args)
        if n == 5 and not args.no_trigger:
            extra = ["--trigger"]
        code = run_step(n, args, extra)
        if n == 6 and code != 0:
            print("\nValidation found problems - see step6_report.csv.")
            continue
        if code != 0 and not (n == 3 and args.dry_run):
            raise SystemExit(f"\nStep {n} failed (exit code {code}) - stopped. "
                             f"Fix the problem and resume with --steps {n}-{max(steps)}.")
    banner("Done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
