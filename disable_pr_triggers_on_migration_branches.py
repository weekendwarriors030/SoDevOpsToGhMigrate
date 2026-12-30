"""Add `pr: none` to migrated pipeline YAMLs on gh-migration PR branches."""

from __future__ import annotations

import argparse
import base64
import csv
import os
import re
from pathlib import Path
from urllib.parse import quote

from dotenv import load_dotenv
from requests.exceptions import RequestException

from app.github_client import GhClient
from app.http import ApiError, _check
from app.output import REPO_STATUS
from app.repo_status import key as status_key, load as load_status


PIPELINES_CSV = Path("output/ado/pipelines.csv")


def add_pr_none_before_trigger(content: str) -> tuple[str, str]:
    """Insert or move only the top-level pr setting, preserving all other file text."""
    lines = content.splitlines(keepends=True)
    newline = "\r\n" if "\r\n" in content else "\n"

    def matching_lines(key: str) -> list[int]:
        pattern = re.compile(rf"^(?:\ufeff)?{key}[ \t]*:")
        return [index for index, line in enumerate(lines) if pattern.match(line)]

    triggers = matching_lines("trigger")
    prs = matching_lines("pr")
    if len(triggers) > 1 or len(prs) > 1:
        raise ValueError("multiple top-level trigger or pr keys found")

    trigger_index = triggers[0] if triggers else None
    if not triggers:
        trigger_index = 1 if lines and lines[0].lstrip("\ufeff").strip() == "---" else 0

    pr_line = "pr: none" + newline
    if prs:
        pr_index = prs[0]
        original = lines[pr_index]
        body = original.rstrip("\r\n")
        bom = "\ufeff" if body.startswith("\ufeff") else ""
        body = body.removeprefix(bom)
        rest = body.split(":", 1)[1]
        value, marker, comment = rest.partition("#")
        if not value.strip():
            for child in lines[pr_index + 1:]:
                if not child.strip() or child.lstrip().startswith("#"):
                    continue
                if child[:1].isspace():
                    raise ValueError("existing pr setting uses a YAML block; left unchanged")
                break
        if value.strip().strip("'\"").casefold() == "none":
            pr_line = original if original.endswith(("\n", "\r")) else original + newline
        else:
            ending = "\r\n" if original.endswith("\r\n") else (
                "\n" if original.endswith("\n") else ""
            )
            ending = ending or newline
            suffix = f" #{comment}" if marker else ""
            pr_line = f"{bom}pr: none{suffix}{ending}"

        if trigger_index == pr_index + 1 and value.strip().strip("'\"").casefold() == "none":
            return content, "already has pr: none before trigger"
        del lines[pr_index]
        if trigger_index is not None and pr_index < trigger_index:
            trigger_index -= 1

    assert trigger_index is not None
    if not prs and trigger_index == 0 and lines and lines[0].startswith("\ufeff"):
        lines[0] = lines[0][1:]
        pr_line = "\ufeff" + pr_line
    lines.insert(trigger_index, pr_line)
    return "".join(lines), "added pr: none before trigger"


def pipeline_files(path: Path) -> dict[tuple[str, str], set[str]]:
    """Map each ADO repo to YAML paths for pipelines whose names do not contain ci."""
    selected: dict[tuple[str, str], set[str]] = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            name = (row.get("pipeline_name") or "").casefold()
            yaml_path = (row.get("yaml_file") or "").strip().lstrip("/")
            if "ci" in name or not yaml_path or yaml_path.casefold() == "classic":
                continue
            selected.setdefault(status_key(row), set()).add(yaml_path)
    return selected


def add_no_pr_trigger(gh: GhClient, repo: str, branch: str, path: str,
                      dry_run: bool) -> str:
    response = gh._call(
        "GET", f"{gh._repo_path(repo)}/contents/{quote(path)}",
        params={"ref": branch},
    )
    file_data = _check(response).json()
    content = base64.b64decode(file_data["content"]).decode("utf-8")
    output, result = add_pr_none_before_trigger(content)
    if output == content:
        return result
    if dry_run:
        return result.replace("added", "would add")

    _check(gh._call(
        "PUT", f"{gh._repo_path(repo)}/contents/{quote(path)}",
        json={
            "message": f"Disable PR trigger in {path}",
            "content": base64.b64encode(output.encode("utf-8")).decode("ascii"),
            "sha": file_data["sha"],
            "branch": branch,
        },
    ))
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--status-file", type=Path, default=REPO_STATUS)
    parser.add_argument("--pipelines-file", type=Path, default=PIPELINES_CSV)
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--dry-run", action="store_true",
                        help="show files that would change without committing")
    args = parser.parse_args()

    if not args.status_file.is_file():
        parser.error(f"Repo status CSV not found: {args.status_file}")
    if not args.pipelines_file.is_file():
        parser.error(f"Pipeline CSV not found: {args.pipelines_file}")

    load_dotenv(args.env_file)
    org = os.getenv("GH_ORG", "").rstrip("/").split("/")[-1]
    token = os.getenv("GH_TOKEN", "")
    api_url = os.getenv("GH_API_URL") or "https://api.github.com"
    if not org or not token:
        parser.error("Set GH_ORG and GH_TOKEN in the environment or --env-file")

    files_by_source = pipeline_files(args.pipelines_file)
    gh = GhClient(api_url, org, token)
    failures = updated = 0
    paths_by_repo: dict[str, set[str]] = {}
    for status in load_status(args.status_file):
        repo = (status.get("gh_repo") or "").strip()
        if repo:
            paths_by_repo.setdefault(repo, set()).update(
                files_by_source.get(status_key(status), set()))

    for repo, paths in paths_by_repo.items():
        if not paths:
            continue

        try:
            pull = gh.migration_pull_request(repo, branch="gh-migration")
            if pull is None:
                print(f"[no PR] {org}/{repo}: no gh-migration PR")
                continue
            branch = pull["head"]["ref"]
        except (ApiError, RequestException, KeyError) as exc:
            print(f"[failed] {org}/{repo}: {exc}")
            failures += 1
            continue

        for path in sorted(paths):
            try:
                result = add_no_pr_trigger(gh, repo, branch, path, args.dry_run)
                print(f"[{result}] {org}/{repo} PR #{pull['number']} {path}")
                if result.startswith(("added pr: none", "would add pr: none")):
                    updated += 1
            except (ApiError, RequestException, KeyError, ValueError) as exc:
                print(f"[failed] {org}/{repo} PR #{pull['number']} {path}: {exc}")
                failures += 1

    if args.dry_run:
        print(f"Previewed: {updated} files would change, {failures} failed")
    else:
        print(f"Done: {updated} files updated, {failures} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
