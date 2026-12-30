"""Indexes source Azure Repos for their migration plan rows."""


class RepoIndex:
    """Maps ADO repos (by id or project/name) to GitHub repo names from repos.csv."""

    def __init__(self, rows: list[dict]):
        self.by_id = {r["ado_repo_id"]: r for r in rows if r["ado_repo_id"]}
        self.by_name = {(r["ado_project"].lower(), r["ado_repo"].lower()): r for r in rows}
        self.by_target = {}
        for row in rows:
            for name in (row.get("gh_repo"), row.get("gh_repo_base"),
                         row.get("gh_repo_override")):
                if name:
                    target = name.casefold()
                    self.by_target.setdefault(target, row)
                    self.by_target.setdefault(target.rsplit("/", 1)[-1], row)

    def for_definition(self, project: str, definition: dict) -> dict | None:
        repo = definition.get("repository") or {}
        if repo.get("type") == "TfsGit" and repo.get("id") in self.by_id:
            return self.by_id[repo["id"]]
        name = (repo.get("name") or "").split("/")[-1].lower()
        return self.by_target.get(name) or self.by_name.get((project.lower(), name))

    def for_name(self, project: str, name: str) -> dict | None:
        target = name.casefold()
        return (self.by_name.get((project.lower(), target))
                or self.by_target.get(target)
                or self.by_target.get(target.rsplit("/", 1)[-1]))


