"""Indexes source Azure Repos for their migration plan rows."""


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


