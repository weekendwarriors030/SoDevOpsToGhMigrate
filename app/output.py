"""Fixed local paths for migration outputs, relative to the working directory."""

from pathlib import Path


ROOT = Path("output")
ADO = ROOT / "ado"
INVENTORY = ADO / "inventory"
REPOS = ADO / "repos.csv"
REPO_STATUS = ROOT / "repo_status.csv"
SECRETS = ADO / "secrets.json"
GH_REPOS = ROOT / "gh" / "repos"
WORKFLOW_PREVIEWS = ROOT / "gh" / "workflows"
LOGS = ROOT / "logs"


def step_report(step: int) -> Path:
    return ROOT / "progress" / f"step{step}_report.csv"
