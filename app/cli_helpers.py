"""Shared command line, logging, reporting, and GitHub CLI helpers."""

from __future__ import annotations

import csv
import logging
import os
import shutil
import subprocess
from pathlib import Path

from .config import Config
from .logging_config import log
from .output import LOGS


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


def setup_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)-7s %(message)s")


def write_report(path: str | Path, rows: list[dict], fields: list[str]) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    log.info("Report: %s", path)


def gh_cli() -> str:
    """Path to the gh CLI (GH_CLI_PATH in .env, PATH, or the default winget location)."""
    candidates = [os.getenv("GH_CLI_PATH"), shutil.which("gh"),
                  os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WinGet\Packages"
                                     r"\GitHub.cli_Microsoft.Winget.Source_8wekyb3d8bbwe\bin\gh.exe"),
                  os.path.expandvars(r"%ProgramFiles%\GitHub CLI\gh.exe")]
    for c in candidates:
        if c and os.path.exists(c):
            return c
    raise SystemExit("gh CLI not found. Install it (winget install GitHub.cli) or set GH_CLI_PATH")


def run_ado2gh(cfg: Config, args: list[str], *, cwd: str | Path = LOGS) -> subprocess.CompletedProcess:
    """Run 'gh ado2gh <args>' with tokens passed through the environment (never on the cmdline)."""
    env = {**os.environ, "ADO_PAT": cfg.ado_pat, "GH_PAT": cfg.gh_token, "GH_TOKEN": cfg.gh_token}
    os.makedirs(cwd, exist_ok=True)  # GEI writes its *.octoshift.log files to the cwd
    return subprocess.run([os.path.abspath(gh_cli()), "ado2gh", *args], env=env,
                          capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=cwd)


