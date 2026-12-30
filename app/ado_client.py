"""Azure DevOps REST API client."""

from __future__ import annotations

import threading
from copy import deepcopy
from itertools import batched
from urllib.parse import quote

import requests

from .http import ApiError, _check, _request

ADO_API = "7.1"


class AdoClient:
    def __init__(self, org_url: str, pat: str):
        self.base = org_url.rstrip("/")
        self.s = requests.Session()
        self.s.auth = ("", pat)
        self._thread_local = threading.local()
        self._cache_lock = threading.RLock()
        self._cache: dict[tuple, object] = {}

    def _thread_session(self) -> requests.Session:
        """Use a separate requests session for each concurrent worker thread."""
        session = getattr(self._thread_local, "session", None)
        if session is None:
            session = requests.Session()
            session.auth = self.s.auth
            session.headers.update(self.s.headers)
            self._thread_local.session = session
        return session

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
        key = ("variable-groups", project)
        with self._cache_lock:
            cached = self._cache.get(key)
        if cached is None:
            groups = self._paged(
                f"{self.base}/{quote(project)}/_apis/distributedtask/variablegroups",
                {"api-version": f"{ADO_API}-preview.2"},
            )
            with self._cache_lock:
                cached = self._cache.setdefault(key, groups)
        return deepcopy(cached)

    def environments(self, project: str) -> list[dict]:
        key = ("environments", project)
        with self._cache_lock:
            cached = self._cache.get(key)
        if cached is None:
            environments = self._paged(
                f"{self.base}/{quote(project)}/_apis/distributedtask/environments",
                {"api-version": ADO_API, "$top": 100},
            )
            with self._cache_lock:
                cached = self._cache.setdefault(key, environments)
        return deepcopy(cached)

    def service_endpoint_name(self, project: str, endpoint_id: str) -> str:
        """Return the cached display name of an Azure DevOps service endpoint."""
        key = ("service-endpoint-name", project, endpoint_id.casefold())
        with self._cache_lock:
            cached = self._cache.get(key)
        if cached is None:
            endpoint = self._get(
                f"{quote(project)}/_apis/serviceendpoint/endpoints/{quote(endpoint_id)}"
            )
            name = endpoint.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ApiError(
                    f"Service endpoint {endpoint_id} in project {project} has no name"
                )
            with self._cache_lock:
                cached = self._cache.setdefault(key, name)
        return str(cached)

    def pipeline_permissions(self, project: str, resource_type: str, resource_id: int,
                             api_version: str = f"{ADO_API}-preview.1") -> dict:
        key = ("pipeline-permissions", project, resource_type, int(resource_id), api_version)
        with self._cache_lock:
            cached = self._cache.get(key)
        if cached is None:
            url = (f"{self.base}/{quote(project)}/_apis/pipelines/pipelinePermissions/"
                   f"{resource_type}/{resource_id}")
            response = _check(_request(
                self._thread_session(), "GET", url, params={"api-version": api_version}
            ))
            permissions = response.json()
            with self._cache_lock:
                cached = self._cache.setdefault(key, permissions)
        return deepcopy(cached)

    def invalidate_pipeline_permissions(self, project: str, resource_type: str,
                                        resource_id: int) -> None:
        """Drop a cached permission read after changing that resource's grants."""
        prefix = ("pipeline-permissions", project, resource_type, int(resource_id))
        with self._cache_lock:
            for key in [key for key in self._cache if key[:4] == prefix]:
                del self._cache[key]

    def build_definitions(self, project: str, *, include_latest_builds: bool = False) -> list[dict]:
        params = {"api-version": ADO_API, "includeAllProperties": "true"}
        if include_latest_builds:
            params["includeLatestBuilds"] = "true"
        return self._paged(f"{self.base}/{quote(project)}/_apis/build/definitions", params)

    def latest_successful_builds(self, project: str, definition_ids: list[int]) -> dict[int, dict]:
        """Get the most recently finished successful build for each requested definition."""
        url = f"{self.base}/{quote(project)}/_apis/build/builds"
        successes = {}
        for batch in batched(definition_ids, 100):
            builds = self._paged(url, {
                "api-version": ADO_API, "definitions": ",".join(map(str, batch)),
                "statusFilter": "completed", "resultFilter": "succeeded",
                "queryOrder": "finishTimeDescending", "maxBuildsPerDefinition": 1,
                "$top": len(batch),
            })
            for build in builds:
                successes.setdefault(build["definition"]["id"], build)
        return successes

    def latest_builds(self, project: str, definition_ids: list[int]) -> dict[int, dict]:
        """Get the latest build, regardless of status or result, for each definition."""
        url = f"{self.base}/{quote(project)}/_apis/build/builds"
        latest = {}
        for batch in batched(definition_ids, 100):
            builds = self._paged(url, {
                "api-version": ADO_API, "definitions": ",".join(map(str, batch)),
                "queryOrder": "queueTimeDescending",
                "maxBuildsPerDefinition": 1, "$top": len(batch),
            })
            for build in builds:
                latest.setdefault(build["definition"]["id"], build)
        return latest

    def build_definition(self, project: str, definition_id: int,
                         revision: int | None = None) -> dict:
        params = {"api-version": ADO_API}
        if revision is not None:
            params["revision"] = revision
        url = f"{self.base}/{quote(project)}/_apis/build/definitions/{definition_id}"
        return _check(_request(self._thread_session(), "GET", url, params=params)).json()

    def build_timeline(self, project: str, build_id: int) -> dict:
        """Return the timeline (including task issue messages) for a build."""
        return self._get(f"{quote(project)}/_apis/build/builds/{build_id}/timeline")

    def build_definition_revisions(self, project: str, definition_id: int) -> list[dict]:
        url = f"{self.base}/{quote(project)}/_apis/build/definitions/{definition_id}/revisions"
        payload = _check(_request(self.s, "GET", url,
                                  params={"api-version": ADO_API})).json()
        return payload.get("value", payload) if isinstance(payload, dict) else payload

    def update_build_definition(self, project: str, definition_id: int,
                                definition: dict) -> dict:
        url = f"{self.base}/{quote(project)}/_apis/build/definitions/{definition_id}"
        response = _check(_request(
            self._thread_session(), "PUT", url, params={"api-version": ADO_API}, json=definition
        ))
        return response.json()

    def all_build_definitions(self, project: str) -> list[dict]:
        return self.build_definitions(project)

    def group_pipeline_permissions(self, project: str, group_id: int) -> dict:
        try:
            return self.pipeline_permissions(project, "variablegroup", group_id)
        except ApiError:
            return {}


