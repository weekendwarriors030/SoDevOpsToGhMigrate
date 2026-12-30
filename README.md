# SoDevOpsToGhMigrate

A toolchain that migrates repos, variables and secrets from Azure DevOps to GitHub, then creates Azure Pipelines backed by the migrated GitHub repos.

`run_migration.py` is the entry point for every migration step. Use `--steps` to run part of the migration and `--wave`, `--repo`, or `--all` to select repositories.

Application code lives under `app/`. Azure DevOps and GitHub clients, configuration, repository helpers, and migration steps are in separate modules.

## Status API

Set `API_KEY` in `.env`, then run the API from the repository root:

```sh
uvicorn app.api:app --host 0.0.0.0 --port 8000
```

`GET /status` returns `{"status":"ok"}`. `GET /repo_status` returns the rows from
`output/repo_status.csv` and accepts the configured key in the `X-API-Key` header or as
the `api_key` query parameter. Add `format=csv` to download a CSV instead of the default
JSON, for example `/repo_status?api_key=YOUR_KEY&format=csv`.
FastAPI's Swagger, ReDoc, and OpenAPI routes are disabled.

| Step | What it does |
|---|---|
| 1 | Runs `gh ado2gh inventory-report` and writes `output/ado/repos.csv`, `output/ado/pipelines.csv`, `output/ado/failed_pipelines_report.json`, and the GitHub team inventory (`output/ado/team_repos.csv`). |
| 2 | Migrates Git repos with `gh ado2gh migrate-repo`. |
| 3 | Exports variable groups and pipeline variables to `output/ado/secrets.json`, with placeholders for secrets. |
| 4 | Creates GitHub variables, secrets, and environments. |
| 5 | Prepares migration PRs, updates mapped Azure template resources, and proposes golden-path workflows. |
| 6 | Rewires, clones, or creates Azure Pipelines for the migrated GitHub repos. |
| 7 | Grants existing GitHub teams repo access with `gh ado2gh add-team-to-repo`. |
| 8 | Applies baseline GitHub repository settings and records status in `output/repo_status.csv`. |

## Quick start

```powershell
python run_migration.py --wave 1               # all steps (1-9) for wave 1
python run_migration.py --wave 1 --steps 3-5   # only steps 3, 4 and 5
python run_migration.py --wave 1 --steps 2,4,7 # selected steps
python run_migration.py --wave 1 --dry-run     # preview remote changes, including step 8 settings
```

`run_migration.py` runs the selected steps in order and **pauses** when it needs you:
- **Before step 4**, including dry runs, it stops so you can fill in `output/ado/secrets.json`. Pass `--allow-missing-secrets` to bypass the pause and skip unfilled secrets.
  - It lists the placeholders that this run needs, and the other placeholders in the file.
  - Edit and save the file, then type `continue`. The runner reads the file again and checks that it's valid JSON and that this run's secrets have a value. If not, it asks again.
  - `skip` migrates without the missing secrets; `abort` stops.
  - Placeholders are **never** pushed to GitHub: step 4 skips any secret that still has the placeholder value.
- **After step 1**, if your `--wave` or `--repo` selection matches no repos, it asks you to fill in the `wave` column in `output/ado/repos.csv`.

If a step fails, the runner stops and tells you which `--steps` to resume with. Other options:
- `--repo NAME` or `--all` instead of `--wave`
- `--no-trigger`: don't dispatch generated/existing golden-path workflows once

Run `python run_migration.py --help` for all options, including workflow settings, and Azure Pipelines overrides.

## Setup

```powershell
python -m venv .venv; .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
winget install GitHub.cli
gh extension install github/gh-ado2gh
# fill in .env (template: .env.example)
copy mapping.example.json mapping.json    # optional, see "Variable routing"
```

For step 6, set `ADO_GITHUB_SERVICE_CONNECTION_ID` in `.env`. The ADO PAT needs permission
to create and edit pipelines in the source project, use the shared GitHub service connection,
and grant clones access to the source pipeline's variable groups and environments.
Fresh YAML pipelines use `az pipelines create`, which requires the Azure CLI and its
`azure-devops` extension. Rewiring uses the GitHub CLI's `ado2gh` extension.

Configure [team access](#step-7-team-access) in `output/ado/repos.csv` before running step 7. The GitHub token needs to see the teams and administer the target repositories. Step 8 also needs repository administration access; CodeQL on private repos requires GitHub Code Security to be enabled.

## Running a wave

```powershell
python run_migration.py --steps 1
# Fill in the wave and gh_teams columns in output/ado/repos.csv.

python run_migration.py --wave 1 --steps 2 --dry-run
python run_migration.py --wave 1 --steps 2-6
python run_migration.py --wave 1 --steps 7 --dry-run
# Review output/progress/step7_report.csv before applying.
python run_migration.py --wave 1 --steps 7-8
```

Instead of `--wave N` you can select repos with `--repo name` or `--repo project/name` (both repeatable), or `--all`.
Pass `--project NAME` (repeatable) to scope inventory and every later step to repos in those ADO projects;
it can be used by itself, or combined with `--wave`, `--repo`, or `--all` to further limit that selection.

## Local outputs

| Directory | Files |
|---|---|
| `output/ado/` | Editable repository plan, pipeline and team inventories, failed pipeline details, and the secrets export and its backups |
| `output/repo_status.csv` | ADO repo metrics, migration and team status, and GitHub settings applied by step 8 |
| `output/ado/inventory/` | Raw CSVs and the completion marker for each inventory export |
| `output/ado/pipelines/` | Rewritten Azure Pipelines YAML previews from step 5 dry runs; these files remain Azure Pipelines files in the migration PR |
| `output/gh/repos/{org-slug}/` | Repository count snapshots and cached responses in `pages/` |
| `output/gh/workflows/` | Golden-path workflow and basic GitHub Actions workflow previews from step 5 dry runs |
| `output/gh/migration/` | Other GitHub migration file previews, such as `CODEOWNERS` |
| `output/progress/` | Per-step CSV reports |
| `output/logs/` | CLI logs, grouped by run for inventory exports |

When upgrading another checkout, move its edited `repos.csv` and `secrets.json` into `output/ado/`
and `repo_status.csv` into `output/` before resuming a wave.

## Migration plan

Step 1 creates `output/ado/repos.csv` for you to edit. Re-running step 1 keeps your edits and adds new repos.
Step 1 reuses a successful `gh ado2gh inventory-report` for two hours after it finishes.
Organization-wide reports and each `--project` have separate entries under `output/ado/inventory/inventory-*`.
Step 1 refreshes ADO pipeline statuses and repository data for the scanned projects. It checks
GitHub target names for those projects and checks for duplicate targets across the full plan.
`output/ado/pipelines.csv` includes a `yaml_file` column with the configured YAML path, or `classic` for
designer pipelines. Step 6 writes the resulting or intended path to `output/progress/step6_report.csv` as well.

For each pipeline, `latest_run_status` shows its latest run across all branches. Once that run
completes, `latest_run_result` and `latest_run_finished_at` show its outcome and finish time.
`last_completed_result` stays visible while a new run is queued or running.

If the latest run failed, `failed_build_url` opens that build in Azure DevOps. Inventory looks up
the most recent successful finish time for those pipelines in batches of up to 100 per project.
`last_succeeded_at` is blank if Azure DevOps has no retained success for a failed pipeline.
It is also populated directly when the latest completed build succeeded.
`output/ado/failed_pipelines_report.json` contains the inventory row, full definition (including its build
details and YAML path), and last successful build for each failure in the scanned projects.

| Column | Meaning |
|---|---|
| `wave` | Wave number or name you assign; empty means not planned yet |
| `ado_repo` | Original Azure Repos name used for repo selection and source pipeline lookup |
| `gh_repo` | Base GitHub repo name. Defaults to the GitHub-safe ADO repo name and can be edited |
| `gh_repo_override` | Exact GitHub destination recorded by the optional step 2 name override |
| `gh_visibility` | `private` (default), `internal` or `public` |
| `gh_teams` | GitHub team slugs to grant access to this repo, separated by pipes. |
| `pipelines` | Pipeline count from the inventory; also included in `repo_status.csv`. |
| `notes` | `CHECK:` warnings, e.g. duplicate GitHub names, empty repos, or the repo already existing in GitHub |

All steps use this file to map ADO repos and pipelines to GitHub repos.

Step 1 also creates or refreshes `output/repo_status.csv` for the ADO repositories. It copies
`pipeline-count`, `pr-count`, and `last-push-date` from the raw `repos.csv` generated by
`gh ado2gh inventory-report`. These metrics require no extra per-repo API calls. Missing PR counts
are recorded in `inventory_errors`. Re-running inventory refreshes the metrics while preserving
GitHub settings flags and your `codeowners_owners_requested` edits.

GitHub repository existence checks share `output/gh/repos/{org-slug}/{count}.csv`. Each step that
needs the list requests the current count of organization-owned repositories visible to its token.
A matching CSV supplies case-insensitive name lookups. If the count is new, GitHub returns
pages of 100 repositories ordered by creation time, oldest first. Each page is cached for
15 minutes. When a repository is created, full earlier pages can be reused while the growing tail is fetched.
Step 2 verifies newly migrated repositories together against a fresh count.

The CSV records the repository name, GitHub repository ID, visibility, archive and fork flags,
and creation time.
Team memberships and Actions run results require separate lookups and are omitted. The snapshot
is reused while the count matches, so renames and metadata changes can remain stale.

## Step details

**Step 2 (GEI)** skips repos that already exist in GitHub, and empty ADO repos. Each repo's GEI log is saved in `output/logs/step2_<repo>.log`. Tokens are passed through the environment, never on the command line. You must be an org owner or have the migrator role.

After migration, you can explicitly override repository names to lowercase with dots replaced
by hyphens. This is not part of the normal migration run. Run
`python run_migration.py --steps 2 --wave 1 --repair-repo-names` (or select repos with
`--repo`, `--project`, or `--all`). Add `--dry-run` to preview changes. The repair writes
`output/progress/step2_repo_name_repair.csv`; check for conflicts there before continuing
other steps. Successful repairs are saved as exact destination overrides in
`output/ado/repos.csv`, so later steps keep using the renamed repositories.

Step 2 runs up to 10 repository migrations concurrently. The first starts immediately, and
subsequent launches are spaced at least one second apart. As each worker finishes, it takes
the next repository in the queue. The step records each destination in `output/progress/step2_report.csv`.

Set `GH_REPO_ORG_PREFIX=true` in `.env` to prefix every GitHub target with the GitHub-safe ADO organization name. Duplicate `gh_repo` names also get their ADO project as a prefix, so the longest target is `ado_org.ado_project.ado_repo.suffix`. Components are joined with dots. Use `--repo-suffix=test` to add a suffix for the run; for example, `ado_org.api.test`, or `ado_org.Billing-Services.api.test` when the repo name is duplicated. Use the same settings when resuming a run. Inventory checks the resolved targets and saves the editable base names in `output/ado/repos.csv`.

**Step 3 (`output/ado/secrets.json`)** exports the pipelines of the selected repos and the variable groups of their projects. Each `Project/Group` and `Project/Pipeline` gets two blocks (see `secrets.example.json`):
- `variables`: plain ADO variables with their real value.
- `secrets`: ADO secrets with the value `<SECRET - enter value manually>`. The ADO API never returns secret values, and that includes Key Vault-linked groups.

It also works like this:
- Moving an entry between the two blocks changes whether it becomes a GitHub variable or a secret.
- Values in the file override ADO values, and names that only exist in the file are added too.
- Re-running keeps your edits, and waves accumulate in one file. Each run saves a backup as `output/ado/secrets.json.<timestamp>.bak`.
- **Keep this file safe:** it's in `.gitignore`. Delete it when the migration is finished.

**Step 4 (variables and secrets)** only writes to repos in the selected wave. It **stops without changing anything** while secrets for the selected repos still have the placeholder value; use `--allow-missing-secrets` to skip those secrets and continue anyway. Values go to repo **Settings → Secrets and variables → Actions**, or to **Settings → Environments** when a conflict needs an environment.

| ADO source | GitHub destination |
|---|---|
| Pipeline variables | Repo level, on the pipeline's GitHub repo |
| Variable group linked to pipelines (classic reference or pipeline authorization) | `DEFAULT_LINKED_GROUP_TARGET` on those repos |
| Unlinked group, with an ADO repo named like the group (or the project) | That repo |
| Other unlinked groups | Org level (`GH_ORG_VARIABLE_VISIBILITY`) |
| Group listed in `mapping.json` | `repo`, `environment`, `org` or `skip`, as configured |

- **No values lost:** if a group and a pipeline, or two pipelines, set the same name to different values on a repo, the second value goes to a **GitHub environment named after its pipeline or group**.
- **Org-level clashes** keep the first value and are reported as `conflict`. Add the group to `mapping.json` to resolve them.
- Variables and secrets with the same name are kept separately (`vars.X` and `secrets.X`).
- Names are converted to GitHub's format, so `Build.Config` becomes `BUILD_CONFIG`. Names starting with `GITHUB_` and empty values are skipped.
- A secret placeholder that isn't filled in uses a filled-in secret with the same name; if there is none, it's skipped and reported.
- Existing values are overwritten, and missing ones are created.
- Groups referenced only inside YAML (`- group: x`) aren't detected as linked; add them to `mapping.json`.

**Step 5 (migration PRs and golden-path workflows)** scans every `.yml` and `.yaml` file in each selected GitHub repo, including pipeline paths configured by ADO. It reports repository resources and rewrites mapped `git` repository resources as GitHub resources, whether or not a resource is used by a template include. It patches changed scalar values and added endpoint lines in place, preserving the surrounding YAML text and formatting. The source mapping comes from `output/ado/repos.csv`; unrecognized references and files that cannot be parsed are recorded in `output/progress/step5_template_refs.csv`.

Step 5 also proposes a root `CODEOWNERS` file using the repo's `gh_teams` and a basic PR validation workflow, when those files do not already exist. These files and the YAML updates go into one PR per repo on a date-stamped `gh-migration-*` branch. Run step 5 with `--dry-run` first to inspect the proposed YAML and the source mapping report. Placeholder workflows for ADO pipelines without a golden path are currently disabled. Golden-path workflows continue to use their separate PR flow.

Step 5 also adds `pr-work-item-reference.yml` from `templates/step5` when it is missing. It
requires an `AB#<number>` reference or an Azure Boards Epic work item URL in the PR title,
description, conversation comments, or review comments.

To rename each selected GitHub repository's default branch and update common branch filters,
`ref` values, and `refs/heads/master` or `refs/heads/main` references in YAML `condition` expressions
in its `.github/workflows/*.yml` and `*.yaml` files and ADO pipeline YAML paths, pass
`--rewrite-default-branch main` with `--steps 5`. This is optional; without the flag, Step 5
leaves repository default branches and those references as they are. Add `--dry-run` to preview
the branch change and file rewrites without changing the GitHub branch.
When `repo_status.csv` already records the requested ADO default branch, Step 5 skips the
GitHub default-branch lookup and uses that branch directly.

**Step 6 (Azure Pipelines)** lists build definitions once per selected ADO project.
Before listing definitions or calling `gh ado2gh rewire-pipeline`, step 6 checks each GitHub
target against the repository snapshot CSV produced by earlier steps. Missing targets are reported
as skipped. The report includes the GitHub repository ID from that snapshot.

| Setting | Existing pipeline in the source project | Action |
|---|---|---|
| `OVERWRITE_PIPELINE=true` (default) | Azure Repos pipeline | Rewire each matching source definition by ID with `gh ado2gh rewire-pipeline`. |
| `true` | Pipeline already connected to the target GitHub repo | Reuse the definition if its service connection matches. Rewire it if the connection differs. |
| `false` | Azure Repos pipeline | Create a new clone of each source definition on every invocation and copy its variable-group and environment grants. |
| Either | No pipeline eligible for the selected action | Create one fresh YAML pipeline for the GitHub repo. |

Rewiring keeps the pipeline ID and existing YAML path. Clones use the source branch and YAML
path unless you pass `--branch` or `--yaml-path`. Fresh pipelines use `ADO_PIPELINE_BRANCH`
(default `master`) and `ADO_PIPELINE_YAML_PATH` (default `azure-pipelines.yml`), with the same
CLI overrides. Fresh creation can queue a first build. Step 6 writes definition IDs and YAML
paths to `output/progress/step6_report.csv`. Its `pr_trigger` column gives one status for
the repository. It shows `enabled` when all YAML pipelines have PR triggers, `pending`
when work remains, `failed` when an operation failed, and `not-applicable` for classic
pipelines.

In overwrite mode, step 6 processes up to four definitions concurrently across the selected
repositories in a project.
After each successful connection it saves the ID in `pipelines_connected_ids` in
`output/repo_status.csv`. It then checks the PR trigger on YAML pipelines and saves
confirmed IDs in `pr_trigger_ensured_ids`. Classic pipelines show `not-applicable` in the
report. Rerun the same step after an interruption or a trigger failure. Step 6 checks the
project listing for new definitions and changes, reuses completed work for the configured
destination and service connection, and retries pending operations. A dry run previews
pending changes and leaves the checkpoints intact.

To preview one repo directly, supply its source name and its final GitHub target name.
Use `--overwrite` to test rewiring or `--no-overwrite` to test cloning. Omit `--ado-repo`
and the overwrite flag to call the fresh creation function directly.

```sh
python test_create_pipeline.py --project Software --ado-repo billing --gh-repo software-billing --no-overwrite --dry-run
python test_create_pipeline.py --project Software --gh-repo software-billing --dry-run
```

Remove `--dry-run` to apply the operation. The standalone script prints its result as JSON.

### Roll back a rewired pipeline

Use the build definition ID reported by step 6. The rollback command reads the current
definition, finds its latest earlier revision whose repository type is `TfsGit`, then
updates the current definition with that revision's repository block. It keeps the current
YAML path and other definition settings.

```sh
python rollback_pipeline.py --project Software --pipeline-id 123 --dry-run
python rollback_pipeline.py --project Software --pipeline-id 123
```

If a pipeline has several historical `TfsGit` revisions, choose one explicitly with
`--source-revision REVISION`. The command uses these Azure DevOps Build REST API calls:

```text
GET  /{project}/_apis/build/definitions/{pipelineId}?api-version=7.1
GET  /{project}/_apis/build/definitions/{pipelineId}/revisions?api-version=7.1
GET  /{project}/_apis/build/definitions/{pipelineId}?revision={sourceRevision}&api-version=7.1
PUT  /{project}/_apis/build/definitions/{pipelineId}?api-version=7.1
```

The `PUT` body is the current definition with `repository` replaced by the historical
`TfsGit` repository object. The ADO PAT needs permission to read and edit build pipelines.
Azure DevOps recommends getting the existing definition, modifying it, and submitting it
with `PUT`; see [Definitions - Get](https://learn.microsoft.com/en-us/rest/api/azure/devops/build/definitions/get?view=azure-devops-rest-7.1),
[Get Definition Revisions](https://learn.microsoft.com/en-us/rest/api/azure/devops/build/definitions/get-definition-revisions?view=azure-devops-rest-7.1),
and [Definitions - Update](https://learn.microsoft.com/en-us/rest/api/azure/devops/build/definitions/update?view=azure-devops-rest-7.1).

### Step 7 team access

After your separate script creates the GitHub teams, run inventory.

```powershell
python run_migration.py --steps 1
```

This runs step 1 and refreshes `output/ado/team_repos.csv` with one row per GitHub team and its role.

In `output/ado/repos.csv`, enter the team slugs for each repo in `gh_teams`. For example, `payments|platform-star` grants two teams access to that repo. Team names containing `STAR` (case-insensitive) get `admin`. Other teams get `push` for read and write access. Step 7 uses the current GitHub team names to assign roles and applies grants to the selected repos. Blank cells add no grants. Inventory preserves edits to `gh_teams` when rerun.

GitHub grants access directly to each team on each repo. The same team can appear on repo rows from different ADO projects. Manage any revocations separately in GitHub.

### Step 8: GitHub repository settings

Step 8 selects repos marked `migrated` in `output/repo_status.csv` and uses the GitHub
destination resolved from the migration plan. It saves each successful setting for that
destination so an interrupted run can resume. The GitHub token needs repository
administration access and Actions write permission to disable workflows.

- Uses an existing CODEOWNERS file or creates `.github/CODEOWNERS` using
  `codeowners_owners_requested`. Enter team slugs or `@handles` separated by pipes.
  A blank field uses the current `gh_teams` from `output/ado/repos.csv`.
- Once CODEOWNERS is in place, creates or updates the repository ruleset named
  `ado2gh default branch`. It follows the GitHub default branch, requires a pull request
  with one approval and code owner review, dismisses stale approvals, and blocks force pushes
  and deletions. It also requires all review conversations to be resolved. The ruleset has no
  bypass actors. Step 8 records its GitHub `ruleset_id`
  after GitHub confirms active enforcement. Repos with an older classic protection
  checkpoint receive the ruleset on the next run.
- Creates the numeric `AB#123` autolink to
  `https://dev.azure.com/{ado_org}/_workitems/edit/123`.
- Skips CodeQL default setup because the API call currently returns 403.
- Disables Dependabot security update pull requests for each selected repository.
  The `dynamic/dependabot/dependabot-updates` workflow is generated by GitHub and cannot
  be disabled through the Actions workflow API. Dependabot version updates are controlled
  by `.github/dependabot.yml`; deleting that file disables version updates.
- Enables GitHub auto-merge for pull requests in each selected repository.
- Disables active GitHub Actions workflows named `Quality Gate` and `Format Check`.
  The managed default-branch ruleset requires pull requests and review approval, but no
  CI status checks, so failed or absent pipeline checks do not block merges under this ruleset.

Review `output/progress/step8_report.csv` and the `settings_errors` column for failures. Edit
`codeowners_owners_requested` if needed, then rerun step 8; successful settings are skipped.
With `--dry-run`, the step previews pending settings without changing GitHub or the status flags.

The status file also has `teams_requested` and `teams_assigned` (successful team grants), a count
of successfully rewired pipelines, `settings_updated_at`, and separate inventory and settings
error details. The main settings flags are `codeowners`, `protected`, `autolink`,
`dependabot_security_updates_disabled`, `allow_auto_merge`, `ruleset_checks_disabled`,
`ruleset_conversation_resolution_required`, `quality_gate_disabled`, and `format_check_disabled`. The legacy
`codeql` status field remains in the CSV, but step 8 no longer attempts to enable CodeQL.

### Step 9: Sync ADO changes to GitHub

Step 9 fetches the ADO `master` or `main` branch and pushes its commits to the GitHub
repository's default branch. It uses `ADO_USERNAME` and `ADO_PASSWORD` for ADO HTTPS
authentication and `GH_TOKEN` for GitHub HTTPS authentication. For Azure DevOps, use a PAT
as `ADO_PASSWORD` if account-password authentication is not enabled for your organization.
The step caches fetched Git objects under `output/git_sync/` so later runs fetch only new
objects. It never force-pushes and records each result in `output/progress/step9_report.csv`.

Run a preview first with `--steps 9 --wave 1 --dry-run`, then apply with
`--steps 9 --wave 1`. The report identifies the source and destination branches. GitHub
default-branch rules that require pull requests will reject direct pushes. Run this step
before enabling those rules, or update the branch through a pull request.

## Not migrated
Cutover (disabling pipelines, locking source repos) is deliberately left out.

Classic release pipelines, ADO environments (approvals and checks), service connections (use OIDC with `azure/login`), secure files, and the pipeline logic itself (use GitHub Actions Importer, or convert by hand).
