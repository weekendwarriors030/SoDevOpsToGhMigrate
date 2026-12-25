"""Count-keyed snapshots of repositories visible in a GitHub organization."""

from __future__ import annotations

import csv
import json
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

import requests

from .http import ApiError, _check, _request
from .logging_config import log
from .output import GH_REPOS


PAGE_SIZE = 100
PAGE_TTL = 15 * 60
FIELDS = ("name", "repo_id", "visibility", "archived", "fork", "created_at")

COUNT_QUERY = """
query($org: String!) {
  organization(login: $org) {
    repositories(first: 1, ownerAffiliations: [OWNER]) { totalCount }
  }
}"""
PAGE_QUERY = """
query($org: String!, $size: Int!, $after: String) {
  organization(login: $org) {
    repositories(first: $size, after: $after, ownerAffiliations: [OWNER],
                 orderBy: {field: CREATED_AT, direction: ASC}) {
      totalCount
      nodes { name repo_id: fullDatabaseId visibility archived: isArchived fork: isFork created_at: createdAt }
      pageInfo { endCursor hasNextPage }
    }
  }
}"""


@contextmanager
def _atomic_writer(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        temp = Path(directory) / path.name
        with temp.open("w", encoding="utf-8", newline="") as stream:
            yield stream
        temp.replace(path)


def _snapshot_repositories(path: Path, count: int) -> dict[str, dict] | None:
    try:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream, strict=True)
            if not {"name", "repo_id"}.issubset(reader.fieldnames or []):
                return None
            rows = list(reader)
        names = [(row["name"] or "").casefold() for row in rows]
        unique = set(names)
        if "" not in unique and len(names) == len(unique) == count:
            return dict(zip(names, rows, strict=True))
    except (FileNotFoundError, UnicodeError, csv.Error):
        pass
    return None


def _cached_page(path: Path, after: str | None, count: int, size: int) -> dict | None:
    try:
        if 0 <= time.time() - path.stat().st_mtime < PAGE_TTL:
            with path.open(encoding="utf-8") as stream:
                saved = json.load(stream)
            page = saved["page"]
            # A deletion can shift every page. An append can change a partial last page.
            if (saved["after"] == after and page["totalCount"] <= count
                    and len(page["nodes"]) == size and page["pageInfo"]["endCursor"]
                    and all(all(field in node for field in FIELDS) for node in page["nodes"])):
                return page
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        pass
    return None


class OrganizationRepos:
    def __init__(self, api_url: str, org: str, session: requests.Session):
        self.org = org
        self.session = session
        self.url = api_url.removesuffix("/v3") + "/graphql"
        if org in {"", ".", ".."}:
            raise ValueError(f"Invalid GitHub organization: {org!r}")
        self.directory = GH_REPOS / quote(org.casefold(), safe="")

    def _query(self, query: str, **variables) -> dict:
        response = _check(_request(self.session, "POST", self.url, json={
            "query": query, "variables": {"org": self.org, **variables},
        })).json()
        if response.get("errors"):
            raise ApiError(f"Listing repositories in {self.org}: {response['errors'][0]['message']}")
        organization = (response.get("data") or {}).get("organization")
        if organization is None:
            raise ApiError(f"Cannot read GitHub organization {self.org}")
        return organization["repositories"]

    def _collect(self, count: int, *, use_cached_pages: bool) -> list[dict] | None:
        rows = []
        after = None
        for offset in range(0, count, PAGE_SIZE):
            size = min(PAGE_SIZE, count - offset)
            path = self.directory / "pages" / f"{offset // PAGE_SIZE + 1}.json"
            page = _cached_page(path, after, count, size) if use_cached_pages else None
            if page is None:
                page = self._query(PAGE_QUERY, size=PAGE_SIZE, after=after)
                for node in page["nodes"]:
                    node.setdefault("repo_id", "")
                more = offset + size < count
                info = page["pageInfo"]
                if (page["totalCount"] != count or len(page["nodes"]) != size
                        or info["hasNextPage"] != more or (more and not info["endCursor"])):
                    return None
                with _atomic_writer(path) as stream:
                    json.dump({"after": after, "page": page}, stream)
            rows.extend(page["nodes"])
            after = page["pageInfo"]["endCursor"]

        names = {row["name"].casefold() for row in rows}
        ordered = all(a["created_at"] <= b["created_at"] for a, b in zip(rows, rows[1:]))
        if len(names) == count and ordered:
            return rows
        return None

    def load_repositories(self) -> dict[str, dict]:
        for attempt in range(2):
            count = self._query(COUNT_QUERY)["totalCount"]
            path = self.directory / f"{count}.csv"
            repositories = _snapshot_repositories(path, count)
            if repositories is not None:
                log.info("Using %s for GitHub repository checks", path)
                return repositories
            log.info("Loading %d GitHub repositories for %s in creation order", count, self.org)
            rows = self._collect(count, use_cached_pages=(attempt == 0))
            if rows is not None:
                with _atomic_writer(path) as stream:
                    writer = csv.DictWriter(stream, fieldnames=FIELDS, extrasaction="ignore")
                    writer.writeheader()
                    writer.writerows(rows)
                log.info("Wrote %d GitHub repositories to %s", count, path)
                return {row["name"].casefold(): row for row in rows}
            log.warning("GitHub repository pages did not match the count or creation order for %s", self.org)
        raise ApiError(f"Could not build a consistent GitHub repository list for {self.org}")

    def load_names(self) -> set[str]:
        return set(self.load_repositories())
