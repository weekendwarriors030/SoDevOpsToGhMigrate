"""Export error issues from the latest failed ADO pipeline runs to CSV."""

from __future__ import annotations

import argparse
import csv
import os
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from dotenv import load_dotenv
from requests.exceptions import RequestException

from app.ado_client import AdoClient
from app.http import ApiError


INPUT_CSV = Path("output/ado/pipelines.csv")
OUTPUT_CSV = Path("output/ado/failing_pipelines_with_errors.csv")
FIELDS = ["ado_project", "ado_repo", "pipeline_name", "pipeline_id", "build_id",
          "run_started_at", "run_finished_at", "failed_build_url", "error_message"]


def timeline_errors(timeline: dict) -> str:
    messages = []
    seen = set()
    for record in timeline.get("records") or []:
        step = record.get("name") or ""
        for issue in record.get("issues") or []:
            if (issue.get("type") or "").casefold() != "error":
                continue
            message = (issue.get("message") or "").strip()
            if not message:
                continue
            text = f"{step}: {message}" if step else message
            if text not in seen:
                messages.append(text)
                seen.add(text)
    return " | ".join(messages)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=INPUT_CSV)
    parser.add_argument("--output", type=Path, default=OUTPUT_CSV)
    parser.add_argument("--env-file", default=".env")
    args = parser.parse_args()
    if not args.input.is_file():
        parser.error(f"Pipeline CSV not found: {args.input}")

    load_dotenv(args.env_file)
    org_url = os.getenv("ADO_ORG_URL", "").rstrip("/")
    pat = os.getenv("ADO_PAT", "")
    if not org_url or not pat:
        parser.error("Set ADO_ORG_URL and ADO_PAT in the environment or --env-file")
    ado = AdoClient(org_url, pat)

    pipelines_by_project: dict[str, dict[int, dict]] = {}
    with args.input.open(encoding="utf-8-sig", newline="") as stream:
        for pipeline in csv.DictReader(stream):
            project = (pipeline.get("ado_project") or "").strip()
            try:
                pipeline_id = int(pipeline.get("pipeline_id") or "")
            except ValueError:
                continue
            if project:
                pipelines_by_project.setdefault(project, {}).setdefault(pipeline_id, pipeline)

    today = datetime.now().astimezone().date()
    rows = []
    failures = 0
    for project, pipelines in pipelines_by_project.items():
        try:
            latest_builds = ado.latest_builds(project, list(pipelines))
        except (ApiError, RequestException) as exc:
            print(f"[failed] {project}: could not list latest builds: {exc}", file=sys.stderr)
            failures += 1
            continue

        for pipeline_id, build in latest_builds.items():
            if (build.get("result") or "").casefold() != "failed":
                continue
            run_started = build.get("startTime") or build.get("queueTime") or ""
            try:
                run_date = datetime.fromisoformat(run_started.replace("Z", "+00:00"))
                run_date = run_date.astimezone().date()
            except ValueError:
                run_date = None
            if run_date != today:
                continue

            pipeline = pipelines[pipeline_id]
            build_id = str(build.get("id") or "")
            build_url = (((build.get("_links") or {}).get("web") or {}).get("href")
                         or f"{ado.base}/{quote(project, safe='')}/_build/results?buildId={build_id}")
            try:
                timeline = ado.build_timeline(project, int(build_id))
                error_message = timeline_errors(timeline)
                if not error_message:
                    error_message = "No error issues reported in the build timeline"
            except (ApiError, RequestException, ValueError, KeyError) as exc:
                error_message = f"Could not fetch build timeline: {exc}"
                failures += 1

            rows.append({
                "ado_project": project,
                "ado_repo": pipeline.get("ado_repo", ""),
                "pipeline_name": pipeline.get("pipeline_name", ""),
                "pipeline_id": pipeline_id,
                "build_id": build_id,
                "run_started_at": run_started,
                "run_finished_at": build.get("finishTime", ""),
                "failed_build_url": build_url,
                "error_message": error_message,
            })

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)

    print(f"Wrote {len(rows)} failed pipelines to {args.output}; {failures} lookups failed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
