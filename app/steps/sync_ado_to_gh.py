"""Fetch the ADO default branch and push its latest commits to GitHub."""

from __future__ import annotations

import base64
import hashlib
import os
import subprocess
from pathlib import Path
from urllib.parse import quote, urlparse

from .. import output
from ..cli_helpers import write_report
from ..config import Config
from ..logging_config import log
from ..migration_context import MigrationContext


REPORT_FIELDS = [
    "ado_project", "ado_repo", "gh_repo", "ado_branch", "gh_branch", "status", "detail",
]


def github_web_base(api_url: str) -> str:
    base = api_url.rstrip("/")
    if base.endswith("/api/v3"):
        return base.removesuffix("/api/v3")
    if base == "https://api.github.com":
        return "https://github.com"
    return base


def git_environment(ado_username: str, ado_password: str, gh_token: str,
                    ado_url: str, gh_url: str) -> dict[str, str]:
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": "2",
    }
    credentials = (
        (ado_url, f"{ado_username}:{ado_password}"),
        (gh_url, f"x-access-token:{gh_token}"),
    )
    for index, (url, credential) in enumerate(credentials):
        parsed = urlparse(url)
        prefix = f"{parsed.scheme}://{parsed.netloc}/"
        encoded = base64.b64encode(credential.encode("utf-8")).decode("ascii")
        env[f"GIT_CONFIG_KEY_{index}"] = f"http.{prefix}.extraheader"
        env[f"GIT_CONFIG_VALUE_{index}"] = f"AUTHORIZATION: Basic {encoded}"
    return env


def git(args: list[str], env: dict[str, str], *, git_dir: Path | None = None) -> subprocess.CompletedProcess:
    command = ["git"]
    if git_dir is not None:
        command.extend(["--git-dir", str(git_dir)])
    return subprocess.run(command + args, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env)


def command_error(result: subprocess.CompletedProcess) -> str:
    return result.stderr.strip() or result.stdout.strip() or f"git exited with code {result.returncode}"


def source_branch(repo: dict, remote_branches: set[str]) -> str:
    configured = (repo.get("ado_default_branch") or "").removeprefix("refs/heads/")
    if configured in {"master", "main"} and configured in remote_branches:
        return configured
    for branch in ("master", "main"):
        if branch in remote_branches:
            return branch
    raise ValueError("ADO repository has neither a master nor a main branch")


def target_branch(gh_url: str, env: dict[str, str]) -> str:
    result = git(["ls-remote", "--symref", gh_url, "HEAD"], env)
    if result.returncode:
        raise RuntimeError(command_error(result))
    for line in result.stdout.splitlines():
        if line.startswith("ref: refs/heads/") and line.endswith("\tHEAD"):
            return line.removeprefix("ref: refs/heads/").removesuffix("\tHEAD")
    raise ValueError("Could not determine GitHub repository's default branch")


def sync_repo(cfg: Config, repo: dict, *, dry_run: bool) -> dict:
    project = repo["ado_project"]
    ado_repo = repo["ado_repo"]
    gh_repo = repo["gh_repo"]
    ado_url = (f"https://dev.azure.com/{quote(cfg.ado_org, safe='')}/"
               f"{quote(project, safe='')}/_git/{quote(ado_repo, safe='')}")
    gh_url = f"{github_web_base(cfg.gh_api_url)}/{cfg.gh_org}/{gh_repo}.git"
    env = git_environment(os.environ["ADO_USERNAME"], os.environ["ADO_PASSWORD"],
                          cfg.gh_token, ado_url, gh_url)
    report = {
        "ado_project": project, "ado_repo": ado_repo, "gh_repo": gh_repo,
        "ado_branch": "", "gh_branch": "", "status": "failed", "detail": "",
    }

    refs = git(["ls-remote", "--heads", ado_url, "refs/heads/master", "refs/heads/main"], env)
    if refs.returncode:
        report["detail"] = f"Could not list ADO branches: {command_error(refs)}"
        return report
    branches = {
        line.split("\t", 1)[1].removeprefix("refs/heads/")
        for line in refs.stdout.splitlines() if "\t" in line
    }
    try:
        source = source_branch(repo, branches)
        destination = target_branch(gh_url, env)
    except (RuntimeError, ValueError) as exc:
        report["detail"] = str(exc)
        return report
    report["ado_branch"] = source
    report["gh_branch"] = destination

    cache_key = hashlib.sha256(f"{project.casefold()}\0{ado_repo.casefold()}".encode()).hexdigest()[:20]
    git_dir = output.ROOT / "git_sync" / f"{cache_key}.git"
    git_dir.parent.mkdir(parents=True, exist_ok=True)
    if not git_dir.exists():
        initialized = git(["init", "--bare", str(git_dir)], env)
        if initialized.returncode:
            report["detail"] = f"Could not initialize local Git cache: {command_error(initialized)}"
            return report

    fetched = git(["fetch", "--no-tags", ado_url,
                   f"+refs/heads/{source}:refs/heads/source"], env, git_dir=git_dir)
    if fetched.returncode:
        report["detail"] = f"Could not fetch ADO {source}: {command_error(fetched)}"
        return report

    pushed = git(["push", *(["--dry-run"] if dry_run else []), gh_url,
                  f"refs/heads/source:refs/heads/{destination}"], env, git_dir=git_dir)
    if pushed.returncode:
        report["detail"] = f"Could not push to GitHub {destination}: {command_error(pushed)}"
        return report
    report["status"] = "dry-run" if dry_run else "synced"
    return report


def run(args, context: MigrationContext) -> int:
    missing = [name for name in ("ADO_USERNAME", "ADO_PASSWORD") if not os.getenv(name)]
    if missing:
        log.error("Set %s in the environment before running step 9", " and ".join(missing))
        return 1

    report = []
    for repo in context.selected:
        try:
            result = sync_repo(context.cfg, repo, dry_run=args.dry_run)
        except (OSError, KeyError, ValueError) as exc:
            result = {
                "ado_project": repo.get("ado_project", ""),
                "ado_repo": repo.get("ado_repo", ""),
                "gh_repo": repo.get("gh_repo", ""),
                "ado_branch": "", "gh_branch": "", "status": "failed", "detail": str(exc),
            }
        report.append(result)
        if result["status"] == "failed":
            log.error("[failed] %s/%s -> %s: %s", result["ado_project"], result["ado_repo"],
                      result["gh_repo"], result["detail"])
        else:
            log.info("[%s] %s/%s %s -> %s", result["status"], result["ado_project"],
                     result["ado_repo"], result["ado_branch"], result["gh_branch"])

    write_report(output.step_report(9), report, REPORT_FIELDS)
    failures = sum(item["status"] == "failed" for item in report)
    log.info("Done: %d repos, %d failed%s", len(report), failures,
             " (dry run)" if args.dry_run else "")
    return 1 if failures else 0
