"""Azure DevOps REST API client."""

from __future__ import annotations

from urllib.parse import quote

import requests

from .http import ApiError, _check, _request

ADO_API = "7.1"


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
                           {"api-version": ADO_API, "includeAllProperties": "true"})

    def build_definition(self, project: str, definition_id: int) -> dict:
        return self._get(f"{quote(project)}/_apis/build/definitions/{definition_id}")

    def all_build_definitions(self, project: str) -> list[dict]:
        return self.build_definitions(project)

    def group_pipeline_permissions(self, project: str, group_id: int) -> dict:
        url = (f"{self.base}/{quote(project)}/_apis/pipelines/pipelinePermissions/"
               f"variablegroup/{group_id}")
        resp = _request(self.s, "GET", url, params={"api-version": f"{ADO_API}-preview.1"})
        return resp.json() if resp.ok else {}


