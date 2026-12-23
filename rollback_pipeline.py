"""Restore an Azure Pipeline's repository connection from GitHub to Azure Repos.

Usage:
    python rollback_pipeline.py --project ProjectName --pipeline-id 123 --dry-run
    python rollback_pipeline.py --project ProjectName --pipeline-id 123

By default, the source repository is read from the most recent earlier TfsGit
revision of the definition. Use --source-revision to select a specific revision.
"""

from __future__ import annotations

import argparse
import json
import sys
from copy import deepcopy

from dotenv import load_dotenv
from requests.exceptions import RequestException

from app.ado_client import AdoClient
from app.config import require_env
from app.http import ApiError


def original_tfsgit_definition(ado: AdoClient, project: str, pipeline_id: int,
                               current_revision: int,
                               source_revision: int | None) -> tuple[int, dict]:
    """Find the requested historical TfsGit definition (latest one by default)."""
    if source_revision is not None:
        if source_revision >= current_revision:
            raise ApiError(
                f"Source revision {source_revision} must be older than current revision "
                f"{current_revision}"
            )
        candidates = [source_revision]
    else:
        revisions = ado.build_definition_revisions(project, pipeline_id)
        candidates = sorted(
            (int(item["revision"]) for item in revisions
             if int(item["revision"]) < current_revision),
            reverse=True,
        )

    for revision in candidates:
        previous = ado.build_definition(project, pipeline_id, revision)
        repository = previous.get("repository") or {}
        if (repository.get("type") or "").casefold() == "tfsgit":
            return revision, previous

    if source_revision is not None:
        raise ApiError(
            f"Pipeline {pipeline_id} revision {source_revision} is not a TfsGit definition"
        )
    raise ApiError(
        f"No earlier TfsGit revision found for pipeline {pipeline_id}; "
        "specify --source-revision or restore the repository manually"
    )


def rollback(ado: AdoClient, project: str, pipeline_id: int,
            source_revision: int | None, dry_run: bool) -> dict:
    current = ado.build_definition(project, pipeline_id)
    current_repository = current.get("repository") or {}
    current_type = current_repository.get("type") or ""
    if current_type.casefold() == "tfsgit":
        return {
            "status": "already-restored",
            "pipeline_id": pipeline_id,
            "pipeline_name": current.get("name", ""),
            "repository": current_repository.get("name", ""),
            "detail": "Pipeline is already connected to TfsGit",
        }
    if current_type.casefold() not in {"github", "githubenterprise"}:
        raise ApiError(
            f"Pipeline {pipeline_id} currently uses {current_type or 'an unknown repository type'}, "
            "not GitHub; refusing to change it"
        )

    current_revision = int(current["revision"])
    original_revision, original = original_tfsgit_definition(
        ado, project, pipeline_id, current_revision, source_revision
    )
    original_repository = original.get("repository") or {}
    result = {
        "status": "dry-run" if dry_run else "updating",
        "pipeline_id": pipeline_id,
        "pipeline_name": current.get("name", ""),
        "current_revision": current_revision,
        "source_revision": original_revision,
        "from_repository": current_repository.get("name", ""),
        "to_repository": original_repository.get("name", ""),
        "repository_type": original_repository.get("type", ""),
    }
    if dry_run:
        return result

    # Keep the current definition (YAML path, variables, permissions references,
    # and other settings) and restore just the repository block from history.
    body = deepcopy(current)
    body["repository"] = deepcopy(original_repository)
    updated = ado.update_build_definition(project, pipeline_id, body)
    if ((updated.get("repository") or {}).get("type") or "").casefold() != "tfsgit":
        raise ApiError(
            f"Azure DevOps accepted the update but pipeline {pipeline_id} is not reporting TfsGit"
        )
    result["status"] = "restored"
    result["new_revision"] = updated.get("revision")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--project", required=True, help="Azure DevOps project name")
    parser.add_argument("--pipeline-id", required=True, type=int,
                        help="build definition ID (not the pipeline name)")
    parser.add_argument("--source-revision", type=int,
                        help="historical TfsGit definition revision; defaults to latest prior revision")
    parser.add_argument("--dry-run", action="store_true",
                        help="show the target without updating Azure DevOps")
    parser.add_argument("--env-file", default=".env", help="configuration file (default: .env)")
    args = parser.parse_args()

    try:
        load_dotenv(args.env_file)
        ado = AdoClient(require_env("ADO_ORG_URL"), require_env("ADO_PAT"))
        result = rollback(ado, args.project, args.pipeline_id,
                          args.source_revision, args.dry_run)
    except (ApiError, KeyError, ValueError, RequestException) as exc:
        print(json.dumps({"status": "failed", "detail": str(exc)}, indent=2), file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
