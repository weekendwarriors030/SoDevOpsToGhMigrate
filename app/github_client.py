"""GitHub REST API client."""

from __future__ import annotations

import base64
import os
import time
from urllib.parse import quote

import requests
from nacl import encoding, public

from .github_repos import OrganizationRepos
from .http import ApiError, _check, _request
from .naming import slugify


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
        self._repo_names: set[str] | None = None
        self._repo_ids: dict[str, int | None] = {}
        self._keys: dict[str, tuple[str, str]] = {}
        self._envs: set[tuple[str, str]] = set()
        self._workflows: dict[str, list[dict]] = {}

    def _call(self, method: str, path: str, **kwargs) -> requests.Response:
        return _request(self.s, method, f"{self.api}{path}", **kwargs)

    def _repo_path(self, repo: str) -> str:
        return f"/repos/{self.org}/{quote(repo)}"

    def repo_names(self, *, refresh: bool = False) -> set[str]:
        if self._repo_names is None or refresh:
            repositories = OrganizationRepos(self.api, self.org, self.s).load_repositories()
            self._repo_names = set(repositories)
            self._repo_ids = {}
            for name, repository in repositories.items():
                try:
                    self._repo_ids[name] = int(repository["repo_id"])
                except (KeyError, TypeError, ValueError):
                    self._repo_ids[name] = None
        return self._repo_names

    def repo_exists(self, repo: str) -> bool:
        return repo.casefold() in self.repo_names()

    def fetch_repository(self, repo: str) -> dict | None:
        resp = self._call("GET", self._repo_path(repo))
        return None if resp.status_code == 404 else _check(resp).json()

    def repo(self, repo: str, refresh: bool = False) -> dict | None:
        """Fetch full metadata for a repository present in the organization list."""
        if repo.casefold() not in self.repo_names(refresh=refresh):
            return None
        if refresh or repo not in self._repos:
            self._repos[repo] = self.fetch_repository(repo)
        return self._repos[repo]

    def repo_id(self, repo: str) -> int | None:
        self.repo_names()
        repo_key = repo.casefold()
        if repo_key not in self._repo_names:
            return None
        cached_id = self._repo_ids.get(repo_key)
        if cached_id is not None:
            return cached_id
        info = self.repo(repo)
        return info["id"] if info else None

    def rename_repository(self, old_name: str, new_name: str) -> None:
        """Rename an organization repository and keep the local lookup caches in sync."""
        _check(self._call("PATCH", self._repo_path(old_name), json={"name": new_name}))
        if self._repo_names is not None:
            self._repo_names.discard(old_name.casefold())
            self._repo_names.add(new_name.casefold())
        old_key, new_key = old_name.casefold(), new_name.casefold()
        repo_id = self._repo_ids.pop(old_key, None)
        self._repo_ids[new_key] = repo_id
        self._repos.pop(old_name, None)
        self._repos.pop(old_key, None)
        self._repos.pop(new_name, None)
        self._repos.pop(new_key, None)

    def rename_default_branch(self, repo: str, current: str, new_name: str) -> None:
        """Rename the default branch, or select the target if it already exists."""
        if current == new_name:
            return
        rp = self._repo_path(repo)
        target = self._call("GET", f"{rp}/git/ref/heads/{quote(new_name, safe='')}")
        if target.status_code == 404:
            _check(self._call(
                "POST", f"{rp}/branches/{quote(current, safe='')}/rename",
                json={"new_name": new_name},
            ))
            for _ in range(30):
                target = self._call("GET", f"{rp}/git/ref/heads/{quote(new_name, safe='')}")
                if target.ok:
                    break
                if target.status_code != 404:
                    _check(target)
                time.sleep(1)
            else:
                raise ApiError(f"Branch rename accepted, but {repo}/{new_name} is not available yet")
            _check(self._call("PATCH", rp, json={"default_branch": new_name}))
        else:
            _check(target)
            _check(self._call("PATCH", rp, json={"default_branch": new_name}))
        for cached_name in list(self._repos):
            if cached_name.casefold() == repo.casefold():
                self._repos.pop(cached_name, None)

    def teams(self) -> list[dict]:
        teams, page = [], 1
        while True:
            resp = _check(self._call("GET", f"/orgs/{self.org}/teams",
                                     params={"per_page": 100, "page": page}))
            teams.extend(resp.json())
            if "next" not in resp.links:
                return teams
            page += 1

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

    def migration_pull_request(self, repo: str, branch: str = "gh-migration") -> dict | None:
        """Return the newest PR whose head matches the requested branch."""
        response = _check(self._call(
            "GET",
            f"{self._repo_path(repo)}/pulls",
            params={
                "state": "all",
                "head": f"{self.org}:{branch}",
                "sort": "created",
                "direction": "desc",
                "per_page": 1,
            },
        ))
        pulls = response.json()
        return pulls[0] if pulls else None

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

    def disable_named_workflows(self, repo: str, names: dict[str, str]) -> dict[str, str]:
        """Disable active workflows whose display name or file stem matches a requested name."""
        workflows = []
        page = 1
        while True:
            response = _check(self._call(
                "GET", f"{self._repo_path(repo)}/actions/workflows",
                params={"per_page": 100, "page": page},
            ))
            workflows.extend(response.json().get("workflows", []))
            if "next" not in response.links:
                break
            page += 1

        results = {}
        for setting, expected_name in names.items():
            expected = slugify(expected_name)
            matching = [
                workflow for workflow in workflows
                if slugify(workflow.get("name", "")) == expected
                or slugify(os.path.splitext(os.path.basename(workflow.get("path", "")))[0]) == expected
            ]
            if not matching:
                results[setting] = "not-found"
                continue

            results[setting] = "already-disabled"
            for workflow in matching:
                if workflow.get("state") == "active":
                    _check(self._call(
                        "PUT",
                        f"{self._repo_path(repo)}/actions/workflows/{workflow['id']}/disable",
                    ))
                    results[setting] = "disabled"
        return results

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

    def create_codeowners(self, repo: str, owners: list[str]) -> str:
        """Create a default CODEOWNERS file unless one already exists in a valid location."""
        if self.dry_run:
            return "dry-run"
        for path in (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS"):
            existing = self._call("GET", f"{self._repo_path(repo)}/contents/{quote(path)}")
            if existing.ok:
                return "exists"
            if existing.status_code != 404:
                _check(existing)
        if not owners:
            raise ValueError("Set gh_teams in repos.csv or codeowners_owners_requested in repo_status.csv")
        content = "* " + " ".join(owners) + "\n"
        body = {
            "message": "Add CODEOWNERS",
            "content": base64.b64encode(content.encode()).decode(),
        }
        resp = self._call("PUT", f"{self._repo_path(repo)}/contents/.github/CODEOWNERS",
                          json=body)
        if resp.status_code == 422 and "sha" in resp.text.casefold():
            existing = self._call("GET", f"{self._repo_path(repo)}/contents/.github/CODEOWNERS")
            if existing.ok:
                return "exists"
        _check(resp)
        return "created"

    def ensure_default_branch_ruleset(self, repo: str) -> int:
        """Create or update the repository ruleset managed by step 8."""
        if self.dry_run:
            raise ValueError("Applying a ruleset requires a live run")
        path = f"{self._repo_path(repo)}/rulesets"
        body = {
            "name": "ado2gh default branch",
            "target": "branch",
            "enforcement": "active",
            "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
            "bypass_actors": [],
            "rules": [
                {"type": "deletion"},
                {"type": "non_fast_forward"},
                {"type": "pull_request", "parameters": {
                    "required_approving_review_count": 1,
                    "dismiss_stale_reviews_on_push": True,
                    "require_code_owner_review": True,
                    "require_last_push_approval": False,
                    "required_review_thread_resolution": True,
                }},
            ],
        }
        page = 1
        while True:
            response = _check(self._call("GET", path, params={
                "includes_parents": "false", "targets": "branch", "per_page": 100, "page": page,
            }))
            current = next((rule for rule in response.json() if rule["name"] == body["name"]), None)
            if current:
                response = self._call("PUT", f"{path}/{current['id']}", json=body)
                break
            if "next" not in response.links:
                response = self._call("POST", path, json=body)
                break
            page += 1

        ruleset = _check(response).json()
        if not ruleset.get("id") or ruleset.get("enforcement") != "active":
            raise ApiError(f"GitHub did not confirm an active default branch ruleset for {repo}")
        return ruleset["id"]

    def create_ado_autolink(self, repo: str, ado_org: str) -> None:
        """Create numeric AB#123 links to the matching Azure Boards work item."""
        if self.dry_run:
            return
        body = {
            "key_prefix": "AB#",
            "url_template": f"https://dev.azure.com/{quote(ado_org, safe='')}/_workitems/edit/<num>",
            "is_alphanumeric": False,
        }
        path = f"{self._repo_path(repo)}/autolinks"
        response = self._call("POST", path, json=body)
        if response.status_code == 422:
            existing = _check(self._call("GET", path)).json()
            if any(all(link.get(k) == v for k, v in body.items()) for link in existing):
                return
        _check(response)

    def enable_codeql_default_setup(self, repo: str) -> None:
        """Enable CodeQL's automatically configured code scanning setup."""
        if 0 and self.dry_run:
            return
        _check(self._call("PATCH", f"{self._repo_path(repo)}/code-scanning/default-setup",
                          json={"state": "configured"}))

    def disable_dependabot_security_updates(self, repo: str) -> None:
        """Disable Dependabot's automatic security update pull requests."""
        _check(self._call("DELETE", f"{self._repo_path(repo)}/automated-security-fixes"))

    def enable_auto_merge(self, repo: str) -> None:
        """Allow pull requests in a repository to be auto-merged."""
        response = _check(self._call(
            "PATCH", self._repo_path(repo), json={"allow_auto_merge": True}
        ))
        if response.json().get("allow_auto_merge") is not True:
            raise ApiError(f"GitHub did not enable auto-merge for {repo}")

