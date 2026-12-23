"""Grant existing GitHub teams access to the repos assigned in repos.csv."""

from __future__ import annotations

from collections import Counter

from ..cli_helpers import run_ado2gh, write_report
from ..http import ApiError
from ..logging_config import log
from ..migration_context import MigrationContext
from ..naming import github_team_role
from ..output import REPOS, step_report
from ..repo_status import key as status_key, load as load_status, save as save_status

REPORT_FIELDS = ["team_slug", "team_name", "role", "ado_project", "ado_repo", "gh_repo",
                 "status", "detail"]


def plan_grants(context: MigrationContext) -> list[dict]:
    assigned = [repo for repo in context.selected if repo.get("gh_teams")]
    if not assigned:
        return []

    teams = {team["slug"].casefold(): team for team in context.gh.teams()}
    target_counts = Counter(repo["gh_repo"].casefold() for repo in context.all_rows)
    grants = []
    for repo in assigned:
        source = f"{repo['ado_project']}/{repo['ado_repo']}"
        target = repo["gh_repo"]
        if not target or target_counts[target.casefold()] > 1:
            raise ValueError(f"{source} needs a unique GitHub repo name in {REPOS}")

        slugs = (value.strip().casefold() for value in repo["gh_teams"].split(";"))
        for slug in dict.fromkeys(filter(None, slugs)):
            team = teams.get(slug)
            if team is None:
                raise ValueError(f"{source} has an unknown GitHub team slug: {slug!r}")
            grants.append({"team_slug": team["slug"], "team_name": team["name"],
                           "role": github_team_role(team["name"]), "ado_project": repo["ado_project"],
                           "ado_repo": repo["ado_repo"], "gh_repo": target})
    return grants


def run(args, context: MigrationContext) -> int:
    cfg = context.cfg
    try:
        grants = plan_grants(context)
    except (ApiError, ValueError) as exc:
        log.error("%s", exc)
        return 1

    if not grants:
        log.info("No team grants for the selected repos. Enter team slugs under gh_teams in %s.",
                 REPOS)
    failures = 0
    for grant in grants:
        repo, team, role = grant["gh_repo"], grant["team_name"], grant["role"]
        status, detail = "dry-run", ""
        if not args.dry_run:
            cmd = ["add-team-to-repo", "--github-org", cfg.gh_org, "--github-repo", repo,
                   "--team", team, "--role", role, "--target-api-url", cfg.gh_api_url]
            result = run_ado2gh(cfg, cmd)
            status = "applied" if result.returncode == 0 else "failed"
            if result.returncode:
                lines = [line for line in (result.stdout + "\n" + result.stderr).splitlines()
                         if line.strip()]
                detail = lines[-1] if lines else f"exit code {result.returncode}"
                failures += 1
        (log.error if status == "failed" else log.info)("[%s] %s -> %s/%s (%s) %s",
                                                       status, team, cfg.gh_org, repo, role, detail)
        grant.update(status=status, detail=detail)

    write_report(step_report(7), grants, REPORT_FIELDS)
    if not args.dry_run and grants:
        status_rows = load_status()
        by_source = {status_key(row): row for row in status_rows}
        for grant in grants:
            if grant["status"] != "applied":
                continue
            status = by_source.get(status_key(grant))
            if status is None:
                continue
            assigned = [slug for slug in status.get("teams_assigned", "").split(";") if slug]
            if grant["team_slug"] not in assigned:
                assigned.append(grant["team_slug"])
            status["teams_assigned"] = ";".join(assigned)
        save_status(status_rows)
    log.info("Done: %d team/repo grants, %d failed", len(grants), failures)
    return 1 if failures else 0
