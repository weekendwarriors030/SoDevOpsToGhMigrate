# SoDevOpsToGhMigrate

A toolchain that migrates repos, variables and secrets from Azure DevOps to GitHub, then creates Azure Pipelines backed by the migrated GitHub repos.

Seven separate runners manage the migration, **wave by wave**. Steps 1-6 read Azure DevOps and prepare GitHub; step 7 creates missing Azure Pipelines in each repo's source project. Steps 2, 4, 5 and 7 have `--dry-run`, every step except 1 and 3 writes a `stepN_report.csv`, and step 7 skips pipelines already connected to the GitHub repo.

| Step | Runner | What it does |
|---|---|---|
| 1 | `step1_inventory.py` | Runs `gh ado2gh inventory-report` and writes **`repos.csv`** (the migration plan) and `pipelines.csv` |
| 2 | `step2_migrate_repos.py` | Migrates the git repos with **GEI** (`gh ado2gh migrate-repo`) |
| 3 | `step3_generate_secrets.py` | Exports all variable groups and pipeline variables, with their values, into **`secrets.json`**; secrets get a placeholder |
| 4 | `step4_migrate_variables.py` | Creates the GitHub variables, secrets and environments |
| 5 | `step5_placeholder_workflows.py` | Creates an empty placeholder workflow per ADO pipeline (same name, using its variables and secrets) |
| 6 | `step6_validate.py` | Checks repos, branches/commits, variables, secrets and workflows |
| 7 | `step7_create_ado_pipelines.py` | Finds or creates an Azure Pipeline for each migrated GitHub repo |

## Quick start: one runner

```powershell
python run_migration.py --wave 1               # all steps (1-7) for wave 1
python run_migration.py --wave 1 --steps 3-5   # only steps 3, 4 and 5
python run_migration.py --wave 1 --steps 2,4,7 # selected steps
python run_migration.py --wave 1 --dry-run     # change nothing
```

`run_migration.py` runs the selected steps in order and **pauses** when it needs you:
- **Always before step 4**, including dry runs, it stops so you can fill in `secrets.json`.
  - It lists the placeholders that this run needs, and the other placeholders in the file.
  - Edit and save the file, then type `continue`. The runner reads the file again and checks that it's valid JSON and that this run's secrets have a value. If not, it asks again.
  - `skip` migrates without the missing secrets; `abort` stops.
  - Placeholders are **never** pushed to GitHub: step 4 skips any secret that still has the placeholder value.
- **After step 1**, if your `--wave` or `--repo` selection matches no repos, it asks you to fill in the `wave` column in `repos.csv`.

If a step fails, the runner stops and tells you which `--steps` to resume with. Other options:
- `--repo NAME` or `--all` instead of `--wave`
- `--no-trigger`: don't run the placeholder workflows once

The individual step runners below still work on their own.

## Setup

```powershell
python -m venv .venv; .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
winget install GitHub.cli                 # needed for steps 1 and 2
gh extension install github/gh-ado2gh
# fill in .env (template: .env.example)
copy mapping.example.json mapping.json    # optional, see "Variable routing"
```

For step 7, set `ADO_GITHUB_SERVICE_CONNECTION_ID` in `.env`. Pipelines are always created in
each repo's source ADO project. The branch defaults to `master`; the YAML path defaults to
`azure-pipelines.yml` at the repo root. Set `ADO_PIPELINE_BRANCH` or `ADO_PIPELINE_YAML_PATH`
if your repos use different values. The ADO PAT needs permission to create pipelines and use
the shared GitHub service connection.

## Running a wave

```powershell
python step1_inventory.py                       # then fill in the 'wave' column in repos.csv

python step2_migrate_repos.py --wave 1 --dry-run
python step2_migrate_repos.py --wave 1

python step3_generate_secrets.py --wave 1

# MANUAL STEP: open secrets.json and replace every "<SECRET - enter value manually>"
#              with the real value (step 3 lists them). Step 4 refuses to run until you do.

python step4_migrate_variables.py --wave 1 --dry-run
python step4_migrate_variables.py --wave 1

python step5_placeholder_workflows.py --wave 1 --dry-run   # previews in logs/
python step5_placeholder_workflows.py --wave 1 --trigger  # --trigger: run once so it shows in the Actions tab

python step6_validate.py --wave 1               # exit code 1 if anything fails

python step7_create_ado_pipelines.py --wave 1 --dry-run
python step7_create_ado_pipelines.py --wave 1
```

Instead of `--wave N` you can select repos with `--repo name` or `--repo project/name` (both repeatable), or `--all`.

## repos.csv (the migration plan)

Step 1 creates it and you edit it. Re-running step 1 keeps your edits and adds new repos.
The CSVs from `gh ado2gh inventory-report` are saved under `logs/inventory-*` for each run.

| Column | Meaning |
|---|---|
| `wave` | Wave number or name you assign; empty means not planned yet |
| `gh_repo` | GitHub repo name. Defaults to the ADO repo name, made GitHub-safe; you can rename it |
| `gh_visibility` | `private` (default), `internal` or `public` |
| `notes` | `CHECK:` warnings, e.g. duplicate GitHub names, empty repos, or the repo already existing in GitHub |

All steps use this file to map ADO repos and pipelines to GitHub repos.

## Step details

**Step 2 (GEI)** skips repos that already exist in GitHub, and empty ADO repos. Each repo's GEI log is saved in `logs/step2_<repo>.log`. Tokens are passed through the environment, never on the command line. You must be an org owner or have the migrator role.

Use `--repo-suffix` to append a suffix to each GitHub target name in steps 2 and 7. For example, `python run_migration.py --wave 1 --steps 2,7 --repo-suffix=-test` migrates to and creates Azure Pipelines for the suffixed GitHub repos. When running either step directly, pass the same option to `step2_migrate_repos.py` or `step7_create_ado_pipelines.py`. The suffix does not update `repos.csv`; before running steps 3-6, update the `gh_repo` values there. After that, run step 7 without the suffix to avoid appending it twice.

**Step 3 (`secrets.json`)** exports the pipelines of the selected repos and the variable groups of their projects. Each `Project/Group` and `Project/Pipeline` gets two blocks (see `secrets.example.json`):
- `variables`: plain ADO variables with their real value.
- `secrets`: ADO secrets with the value `<SECRET - enter value manually>`. The ADO API never returns secret values, and that includes Key Vault-linked groups.

It also works like this:
- Moving an entry between the two blocks changes whether it becomes a GitHub variable or a secret.
- Values in the file override ADO values, and names that only exist in the file are added too.
- Re-running keeps your edits, and waves accumulate in one file. Each run saves a backup as `secrets.json.<timestamp>.bak`.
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

**Step 5 (placeholder workflows)** commits `.github/workflows/<pipeline-name>.yml` to the default branch for every ADO pipeline of the selected repos that has no workflow with the same name yet. Each placeholder:
- has the exact ADO pipeline name;
- runs only manually (`workflow_dispatch`);
- uses the pipeline's GitHub environment if step 4 created one;
- has an `env:` block referencing every variable and secret the pipeline uses (`vars.X` / `secrets.X`), based on what exists in GitHub.

With `--trigger`, each placeholder runs once (it only echoes a message), so it shows up with a run in the **Actions** tab; this also works for placeholders that already exist. Replace the job steps with the real pipeline later. Pipelines that build repos outside Azure Repos (e.g. GitHub-hosted) aren't in `repos.csv` and are skipped.

**Step 6 (validation)** checks per repo:
- the GitHub repo exists;
- every ADO branch is in GitHub at the same commit (GitHub may be ahead, e.g. because of the step 5 commit);
- every variable step 4 plans exists with the same value, and every secret exists (secret values can't be read back);
- every pipeline has a workflow.

**Step 7 (Azure Pipelines)** gets the existing build definitions once per ADO project and
skips a repo if its source project already has a pipeline connected to the GitHub repo. With
`OVERWRITE_PIPELINE=true` (the default), it runs `az pipelines create` with the configured
service connection, branch, and YAML path. With `OVERWRITE_PIPELINE=false`, it clones each
matching TfsGit pipeline, points the clone at the migrated GitHub repo, and copies the source
pipeline's variable-group and environment pipeline permissions. Environment approvals and
checks remain attached to the existing environments. The source pipeline remains in place.
An explicit `--yaml-path` overrides the cloned definition's YAML path; otherwise the source path is kept.
The first pipeline creation can queue a run, so make sure its referenced variable groups and
other protected resources are present and authorized.

## Not migrated
Cutover (disabling pipelines, locking source repos) is deliberately left out.

Classic release pipelines, ADO environments (approvals and checks), service connections (use OIDC with `azure/login`), secure files, and the pipeline logic itself (use GitHub Actions Importer, or convert by hand).
