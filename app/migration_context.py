"""Shared migration configuration and API clients for a selected run."""

from __future__ import annotations

from dataclasses import dataclass

from .ado_client import AdoClient
from .config import Config
from .github_client import GhClient


@dataclass
class MigrationContext:
    """Configuration, clients and repository scope for a migration step."""

    cfg: Config
    all_rows: list[dict]
    selected: list[dict]
    ado: AdoClient
    gh: GhClient


