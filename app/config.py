"""Application configuration loaded from the environment."""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import urlparse

from dotenv import load_dotenv


def require_env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise SystemExit(f"Missing required setting {name} in .env")
    return value


@dataclass
class Config:
    ado_org_url: str
    ado_org: str
    ado_pat: str
    gh_org: str
    gh_token: str
    gh_api_url: str
    repos_csv: str
    ado_github_service_connection_id: str
    gh_repo_project_prefix: bool = False

    @staticmethod
    def setting(name: str, default: str = "") -> str:
        return os.getenv(name) or default

    @staticmethod
    def flag(name: str, default: bool) -> bool:
        return (os.getenv(name) or str(default)).lower() in ("1", "true", "yes")


def load_config(env_file: str = ".env") -> Config:
    load_dotenv(env_file)
    org_url = require_env("ADO_ORG_URL").rstrip("/")
    return Config(
        ado_org_url=org_url,
        ado_org=urlparse(org_url).path.strip("/").split("/")[0] or urlparse(org_url).netloc.split(".")[0],
        ado_pat=require_env("ADO_PAT"),
        gh_org=require_env("GH_ORG").rstrip("/").split("/")[-1],
        gh_token=require_env("GH_TOKEN"),
        gh_api_url=os.getenv("GH_API_URL") or "https://api.github.com",
        repos_csv=os.getenv("REPOS_CSV") or "repos.csv",
        ado_github_service_connection_id=os.getenv("ADO_GITHUB_SERVICE_CONNECTION_ID", "").strip(),
        gh_repo_project_prefix=Config.flag("GH_REPO_PROJECT_PREFIX", False),
    )


