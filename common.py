"""Shared building blocks for the ADO -> GitHub migration toolchain (steps 1-7)."""

from __future__ import annotations

import argparse
import base64
import csv
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from urllib.parse import quote, urlparse

import requests
from dotenv import load_dotenv
from nacl import encoding, public

log = logging.getLogger("ado2gh")

ADO_API = "7.1"
REPO_FIELDS = ["wave", "ado_project", "ado_repo", "gh_repo", "gh_visibility", "ado_repo_id",
               "ado_default_branch", "size_bytes", "pipelines", "notes"]


# --------------------------------------------------------------------------- HTTP helpers

def _request(session: requests.Session, method: str, url: str, **kwargs) -> requests.Response:
    """HTTP request with retries for rate limiting and transient errors."""
    for attempt in range(6):
        resp = session.request(method, url, timeout=60, **kwargs)
        if resp.status_code in (429, 500, 502, 503, 504) or (
            resp.status_code == 403 and "rate limit" in resp.text.lower()
        ):
            wait = int(resp.headers.get("Retry-After", 2 ** attempt))
            log.warning("HTTP %s from %s, retrying in %ss", resp.status_code, url, wait)
            time.sleep(wait)
            continue
        return resp
    return resp


class ApiError(RuntimeError):
    pass


def _check(resp: requests.Response) -> requests.Response:
    if not resp.ok:
        raise ApiError(f"{resp.request.method} {resp.url} -> {resp.status_code}: {resp.text[:500]}")
    return resp


# --------------------------------------------------------------------------- Naming

def gh_name(ado_name: str) -> str:
    """GitHub variable/secret names allow only [A-Z0-9_] and can't start with a digit."""
    name = re.sub(r"[^A-Za-z0-9_]", "_", ado_name).upper()
    return f"_{name}" if name[:1].isdigit() else name


def gh_repo_name(ado_repo: str) -> str:
    """GitHub repo names allow [A-Za-z0-9._-]."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", ado_repo).strip("-") or "repo"


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "pipeline"


def github_repo_key(value: str, default_org: str) -> str:
    """Normalize a GitHub repository URL or short name to a case-folded owner/repo key."""
    if not value:
        return ""
    path = urlparse(value).path if "://" in value else value
    parts = [part for part in path.strip("/").split("/") if part]
    if not parts:
        return ""
    parts[-1] = parts[-1].removesuffix(".git")
    if len(parts) == 1:
        parts.insert(0, default_org)
    return "/".join(parts[-2:]).casefold()


# --------------------------------------------------------------------------- Azure DevOps

class AdoClient:
    def __init__(self, org_url: str, pat: str):
        self.base = org_url.rstrip("/")
        self.s = requests.Session()
        self.s.auth = ("", pat)

    def _paged(self, url: str, params: dict) -> list[dict]:
        items, token = [], None
        while True:
            p = dict(params)
            if token:
                p["continuationToken"] = token
            resp = _check(_request(self.s, "GET", url, params=p))
            items.extend(resp.json().get("value", []))
            token = resp.headers.get("x-ms-continuationtoken")
            if not token:
                return items

    def _get(self, path: str, api: str = ADO_API, **params) -> dict:
        url = f"{self.base}/{path}"
        return _check(_request(self.s, "GET", url, params={"api-version": api, **params})).json()

    def projects(self) -> list[dict]:
        return self._paged(f"{self.base}/_apis/projects", {"api-version": ADO_API, "$top": 100})

    def repositories(self, project: str) -> list[dict]:
        return self._get(f"{quote(project)}/_apis/git/repositories").get("value", [])

    def branch_heads(self, project: str, repo_id: str) -> dict[str, str]:
        refs = self._paged(f"{self.base}/{quote(project)}/_apis/git/repositories/{repo_id}/refs",
                           {"api-version": ADO_API, "filter": "heads/"})
        return {r["name"].removeprefix("refs/heads/"): r["objectId"] for r in refs}

    def variable_groups(self, project: str) -> list[dict]:
        return self._paged(f"{self.base}/{quote(project)}/_apis/distributedtask/variablegroups",
                           {"api-version": f"{ADO_API}-preview.2"})

    def build_definitions(self, project: str) -> list[dict]:
        return self._paged(f"{self.base}/{quote(project)}/_apis/build/definitions",
                           {"api-version": ADO_API})

    def build_definition(self, project: str, definition_id: int) -> dict:
        return self._get(f"{quote(project)}/_apis/build/definitions/{definition_id}")

    def all_build_definitions(self, project: str) -> list[dict]:
        return [self.build_definition(project, d["id"]) for d in self.build_definitions(project)]

    def group_pipeline_permissions(self, project: str, group_id: int) -> dict:
        url = (f"{self.base}/{quote(project)}/_apis/pipelines/pipelinePermissions/"
               f"variablegroup/{group_id}")
        resp = _request(self.s, "GET", url, params={"api-version": f"{ADO_API}-preview.1"})
        return resp.json() if resp.ok else {}


# --------------------------------------------------------------------------- GitHub

class GhClient:
    def __init__(self, api_url: str, org: str, token: str, dry_run: bool = False):
        self.api = api_url.rstrip("/")
        self.org = org
        self.dry_run = dry_run
        self.s = requests.Session()
        self.s.headers.update({
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        self._repos: dict[str, dict | None] = {}
        self._keys: dict[str, tuple[str, str]] = {}
        self._envs: set[tuple[str, str]] = set()
        self._workflows: dict[str, list[dict]] = {}

    def _call(self, method: str, path: str, **kwargs) -> requests.Response:
        return _request(self.s, method, f"{self.api}{path}", **kwargs)

    def _repo_path(self, repo: str) -> str:
        return f"/repos/{self.org}/{quote(repo)}"

    def repo(self, repo: str, refresh: bool = False) -> dict | None:
        if refresh or repo not in self._repos:
            resp = self._call("GET", self._repo_path(repo))
            self._repos[repo] = None if resp.status_code == 404 else _check(resp).json()
        return self._repos[repo]

    def repo_id(self, repo: str) -> int | None:
        info = self.repo(repo)
        return info["id"] if info else None

    def branch_heads(self, repo: str) -> dict[str, str]:
        heads, page = {}, 1
        while True:
            resp = _check(self._call("GET", f"{self._repo_path(repo)}/branches",
                                     params={"per_page": 100, "page": page}))
            batch = resp.json()
            heads.update({b["name"]: b["commit"]["sha"] for b in batch})
            if len(batch) < 100:
                return heads
            page += 1

    def compare(self, repo: str, base: str, head: str) -> str:
        """'identical' / 'ahead' / 'behind' / 'diverged', or 'missing' if base isn't in GitHub."""
        resp = self._call("GET", f"{self._repo_path(repo)}/compare/{base}...{head}")
        return _check(resp).json()["status"] if resp.status_code != 404 else "missing"

    def environments(self, repo: str) -> list[str]:
        resp = self._call("GET", f"{self._repo_path(repo)}/environments", params={"per_page": 100})
        return [e["name"] for e in resp.json().get("environments", [])] if resp.ok else []

    def ensure_environment(self, repo: str, env: str) -> None:
        if (repo, env) in self._envs or self.dry_run:
            return
        _check(self._call("PUT", f"{self._repo_path(repo)}/environments/{quote(env, safe='')}",
                          json={}))
        self._envs.add((repo, env))

    def scope_path(self, kind: str, repo: str = "", environment: str = "") -> str:
        if kind == "org":
            return f"/orgs/{self.org}/actions"
        if kind == "repo":
            return f"{self._repo_path(repo)}/actions"
        return f"{self._repo_path(repo)}/environments/{quote(environment, safe='')}"

    def list_names(self, scope_path: str, what: str) -> dict[str, str | None]:
        """{NAME: value} for variables, {NAME: None} for secrets, in a scope."""
        out, page = {}, 1
        while True:
            resp = self._call("GET", f"{scope_path}/{what}", params={"per_page": 30, "page": page})
            if not resp.ok:
                return out
            batch = resp.json().get(what, [])
            out.update({i["name"]: i.get("value") for i in batch})
            if len(batch) < 30:
                return out
            page += 1

    def repo_visible_names(self, repo: str, environment: str | None = None) -> tuple[set, set]:
        """(variable names, secret names) a job in this repo/environment can use."""
        variables, secrets = set(), set()
        scopes = [self.scope_path("repo", repo)]
        if environment:
            scopes.append(self.scope_path("environment", repo, environment))
        for s in scopes:
            variables |= set(self.list_names(s, "variables"))
            secrets |= set(self.list_names(s, "secrets"))
        variables |= set(self.list_names(f"{self._repo_path(repo)}/actions/organization-variables",
                                         "variables"))
        secrets |= set(self.list_names(f"{self._repo_path(repo)}/actions/organization-secrets",
                                       "secrets"))
        return variables, secrets

    def visibility_fields(self, kind: str, visibility: str, repos: tuple[str, ...]) -> dict:
        if kind != "org":
            return {}
        body = {"visibility": visibility}
        if visibility == "selected":
            body["selected_repository_ids"] = [i for i in (self.repo_id(r) for r in repos) if i]
        return body

    def set_variable(self, scope: str, name: str, value: str, extra: dict) -> str:
        body = {"name": name, "value": value, **extra}
        resp = self._call("PATCH", f"{scope}/variables/{name}", json=body)
        if resp.status_code == 404:
            _check(self._call("POST", f"{scope}/variables", json=body))
            return "created"
        _check(resp)
        return "updated"

    def set_secret(self, scope: str, name: str, value: str, extra: dict) -> str:
        if scope not in self._keys:
            data = _check(self._call("GET", f"{scope}/secrets/public-key")).json()
            self._keys[scope] = (data["key_id"], data["key"])
        key_id, key = self._keys[scope]
        box = public.SealedBox(public.PublicKey(key.encode(), encoding.Base64Encoder()))
        encrypted = base64.b64encode(box.encrypt(value.encode())).decode()
        resp = _check(self._call("PUT", f"{scope}/secrets/{name}",
                                 json={"encrypted_value": encrypted, "key_id": key_id, **extra}))
        return "created" if resp.status_code == 201 else "updated"

    def workflows(self, repo: str, refresh: bool = False) -> list[dict]:
        if refresh or repo not in self._workflows:
            resp = self._call("GET", f"{self._repo_path(repo)}/actions/workflows",
                              params={"per_page": 100})
            self._workflows[repo] = resp.json().get("workflows", []) if resp.ok else []
        return self._workflows[repo]

    def has_workflow(self, repo: str, pipeline: str, refresh: bool = False) -> bool:
        """True if the repo has a workflow named like the pipeline (workflow name or file name)."""
        slug = slugify(pipeline)
        return any(w.get("name", "").lower() == pipeline.lower()
                   or os.path.splitext(os.path.basename(w.get("path", "")))[0] == slug
                   for w in self.workflows(repo, refresh))

    def dispatch_workflow(self, repo: str, path: str) -> None:
        """Start a workflow_dispatch run on the default branch (retries while GitHub indexes it)."""
        branch = self.repo(repo)["default_branch"]
        workflow = path.split("/")[-1]
        for _ in range(10):
            resp = self._call("POST", f"{self._repo_path(repo)}/actions/workflows/{workflow}/dispatches",
                              json={"ref": branch})
            if resp.status_code == 204:
                return
            time.sleep(3)
        _check(resp)

    def create_file(self, repo: str, path: str, content: str, message: str) -> str:
        body = {"message": message, "content": base64.b64encode(content.encode()).decode()}
        resp = self._call("PUT", f"{self._repo_path(repo)}/contents/{quote(path)}", json=body)
        if resp.status_code == 422 and "sha" in resp.text:
            return "exists"
        _check(resp)
        return "created"


# --------------------------------------------------------------------------- Config

@dataclass
class Config:
    ado_org_url: str
    ado_org: str
    ado_pat: str
    gh_org: str
    gh_token: str
    gh_api_url: str
    repos_csv: str

    @staticmethod
    def setting(name: str, default: str = "") -> str:
        return os.getenv(name) or default

    @staticmethod
    def flag(name: str, default: bool) -> bool:
        return (os.getenv(name) or str(default)).lower() in ("1", "true", "yes")


def require_env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise SystemExit(f"Missing required setting {name} in .env")
    return value


def load_config(env_file: str = ".env") -> Config:
    load_dotenv(env_file)
    org_url = require_env("ADO_ORG_URL").rstrip("/")
    return Config(
        ado_org_url=org_url,
        ado_org=urlparse(org_url).path.strip("/").split("/")[0] or urlparse(org_url).netloc.split(".")[0],
        ado_pat=require_env("ADO_PAT"),
        gh_org=require_env("GH_ORG").rstrip("/").split("/")[-1],
        gh_token=require_env("GH_TOKEN"),
        gh_api_url=os.getenv("GH_API_URL") or "https://api.github.com",
        repos_csv=os.getenv("REPOS_CSV") or "repos.csv",
    )


# --------------------------------------------------------------------------- repos.csv / waves

def load_repos(path: str) -> list[dict]:
    if not os.path.exists(path):
        raise SystemExit(f"{path} not found - run step1_inventory.py first")
    with open(path, encoding="utf-8-sig", newline="") as f:
        return [{k: (v or "").strip() for k, v in row.items()} for row in csv.DictReader(f)]


def save_repos(path: str, rows: list[dict]) -> None:
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=REPO_FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def select_repos(rows: list[dict], args: argparse.Namespace) -> list[dict]:
    """Rows matching --wave / --repo (repo or project/repo), or all rows with --all."""
    if not (args.wave or args.repo or args.all):
        raise SystemExit("Select repos with --wave N, --repo NAME (repeatable) or --all")
    if args.all:
        return rows
    wanted = {r.lower() for r in args.repo}
    return [r for r in rows
            if (args.wave and r["wave"] in args.wave)
            or r["ado_repo"].lower() in wanted
            or f"{r['ado_project']}/{r['ado_repo']}".lower() in wanted]


@dataclass
class RepoSelection:
    """Configuration and the full/selected repo rows shared by step runners."""

    cfg: Config
    all_rows: list[dict]
    selected: list[dict]


def load_repo_selection(args: argparse.Namespace) -> RepoSelection:
    cfg = load_config(args.env_file)
    all_rows = load_repos(cfg.repos_csv)
    return RepoSelection(cfg, all_rows, select_repos(all_rows, args))


@dataclass
class MigrationContext(RepoSelection):
    """Repo selection plus API clients used by a migration step."""

    ado: AdoClient
    gh: GhClient | None


def load_migration_context(args: argparse.Namespace, *, include_github: bool = True,
                           gh_dry_run: bool | None = None) -> MigrationContext:
    selection = load_repo_selection(args)
    ado = AdoClient(selection.cfg.ado_org_url, selection.cfg.ado_pat)
    gh = None
    if include_github:
        dry_run = getattr(args, "dry_run", False) if gh_dry_run is None else gh_dry_run
        gh = GhClient(selection.cfg.gh_api_url, selection.cfg.gh_org, selection.cfg.gh_token,
                      dry_run=dry_run)
    return MigrationContext(selection.cfg, selection.all_rows, selection.selected, ado, gh)


class RepoIndex:
    """Maps ADO repos (by id or project/name) to GitHub repo names from repos.csv."""

    def __init__(self, rows: list[dict]):
        self.by_id = {r["ado_repo_id"]: r for r in rows if r["ado_repo_id"]}
        self.by_name = {(r["ado_project"].lower(), r["ado_repo"].lower()): r for r in rows}

    def for_definition(self, project: str, definition: dict) -> dict | None:
        repo = definition.get("repository") or {}
        if repo.get("type") == "TfsGit" and repo.get("id") in self.by_id:
            return self.by_id[repo["id"]]
        name = (repo.get("name") or "").split("/")[-1].lower()
        return self.by_name.get((project.lower(), name))

    def for_name(self, project: str, name: str) -> dict | None:
        return self.by_name.get((project.lower(), name.lower()))


# --------------------------------------------------------------------------- CLI helpers

def base_parser(description: str, selection: bool = True,
                dry_run: bool = True) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=description,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    if dry_run:
        parser.add_argument("--dry-run", action="store_true", help="plan only, change nothing")
    if selection:
        parser.add_argument("--wave", action="append", default=[],
                            help="process repos of this wave in repos.csv (repeatable)")
        parser.add_argument("--repo", action="append", default=[],
                            help="process this ADO repo, 'repo' or 'project/repo' (repeatable)")
        parser.add_argument("--all", action="store_true", help="process every repo in repos.csv")
    parser.add_argument("--env-file", default=".env", help="path to .env file")
    return parser


def setup_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)-7s %(message)s")


def write_report(path: str, rows: list[dict], fields: list[str]) -> None:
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


def run_ado2gh(cfg: Config, args: list[str], *, cwd: str = "logs") -> subprocess.CompletedProcess:
    """Run 'gh ado2gh <args>' with tokens passed through the environment (never on the cmdline)."""
    env = {**os.environ, "ADO_PAT": cfg.ado_pat, "GH_PAT": cfg.gh_token, "GH_TOKEN": cfg.gh_token}
    os.makedirs(cwd, exist_ok=True)  # GEI writes its *.octoshift.log files to the cwd
    return subprocess.run([os.path.abspath(gh_cli()), "ado2gh", *args], env=env,
                          capture_output=True, text=True, encoding="utf-8", errors="replace", cwd=cwd)


# --------------------------------------------------------------------------- secrets.json format

SECRET_PLACEHOLDER = "<SECRET - enter value manually>"


def is_placeholder(value) -> bool:
    return not isinstance(value, str) or value.startswith("<SECRET")


def is_split_entry(entry) -> bool:
    """secrets.json entry format: {"variables": {...}, "secrets": {...}} per group/pipeline."""
    return isinstance(entry, dict) and bool(entry) and set(entry) <= {"variables", "secrets"}


def split_secret_entry(entry) -> dict[str, dict]:
    """Normalize a secrets.json group/pipeline entry to the variables/secrets format."""
    if is_split_entry(entry):
        return {"variables": dict(entry.get("variables") or {}),
                "secrets": dict(entry.get("secrets") or {})}
    return {"variables": {}, "secrets": dict(entry or {})}


def placeholder_secret_entries(data: dict) -> list[tuple[str, str, str]]:
    """Return (section, entry key, variable name) tuples for secrets still needing a value."""
    missing = []
    for section in ("variableGroups", "pipelines"):
        for key, entry in (data.get(section) or {}).items():
            for name, value in split_secret_entry(entry)["secrets"].items():
                if is_placeholder(value):
                    missing.append((section, key, name))
    return missing


def read_json_file(path: str, label: str = "") -> dict:
    """Read a JSON object; absent or empty optional files resolve to an empty object."""
    if not path or not os.path.exists(path) or os.path.getsize(path) == 0:
        if label:
            log.info("No %s found at '%s', continuing without it", label, path)
        return {}
    with open(path, encoding="utf-8") as f:
        text = f.read()
    return json.loads(text) if text.strip() else {}


def write_json_file(path: str, data: dict) -> None:
    """Write formatted UTF-8 JSON with a final newline."""
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
