"""Round-trip parsing and migration helpers for Azure Pipelines YAML."""

from __future__ import annotations

import re
from io import StringIO

from ruamel.yaml import YAML
from ruamel.yaml.scalarstring import ScalarString


def yaml_parser() -> YAML:
    parser = YAML(typ="rt")
    parser.preserve_quotes = True
    return parser


def template_aliases(document) -> set[str]:
    """Return repository aliases used by `template: file.yml@alias` values."""
    aliases: set[str] = set()

    def walk(value) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                if str(key) == "template" and isinstance(child, str):
                    match = re.search(r"@([A-Za-z0-9_-]+)\s*$", child)
                    if match:
                        aliases.add(match.group(1))
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(document)
    return aliases


def inspect_template_repositories(document, project: str = "") -> list[dict]:
    """Describe template repository resources, marking when source name is inferred."""
    root = document if isinstance(document, dict) else {}
    aliases = template_aliases(root)
    resource_root = root.get("resources") or {}
    if not isinstance(resource_root, dict):
        return []
    repository_resources = resource_root.get("repositories") or []
    if not isinstance(repository_resources, list):
        return []
    found = []
    for resource in repository_resources:
        if not isinstance(resource, dict):
            continue
        alias = str(resource.get("repository") or "")
        source_name = str(resource.get("name") or "")
        inferred = not source_name
        if inferred:
            source_name = f"{project}/{alias}" if project else alias
        elif "/" not in source_name and project:
            source_name = f"{project}/{source_name}"
        found.append({
            "alias": alias,
            "type": str(resource.get("type") or ""),
            "name": str(resource.get("name") or ""),
            "source_candidate": source_name,
            "source_inferred": inferred,
            "template_reference": alias in aliases,
            "ref": str(resource.get("ref") or ""),
        })
    return found


def _styled_value(old, new: str):
    if isinstance(old, ScalarString):
        return type(old)(new)
    return new


def rewrite_template_repositories(document, project: str, resolver, github_org: str,
                                  endpoint: str) -> tuple[bool, list[dict]]:
    """Rewrite mapped ADO git template resources to their GitHub repositories.

    resolver(project, repo) returns the migration-plan row, or None when there is
    no unambiguous ADO-to-GitHub mapping.
    """
    records = inspect_template_repositories(document, project)
    if not records:
        return False, records

    root = document if isinstance(document, dict) else {}
    aliases = template_aliases(root)
    resource_root = root.get("resources") or {}
    if not isinstance(resource_root, dict):
        return False, records
    resources = resource_root.get("repositories") or []
    if not isinstance(resources, list):
        return False, records
    changed = False
    for resource in resources:
        if not isinstance(resource, dict):
            continue
        alias = str(resource.get("repository") or "")
        if alias not in aliases or str(resource.get("type") or "").casefold() != "git":
            if record := next((item for item in records if item["alias"] == alias), None):
                record["status"] = "not-template-resource"
            continue

        raw_name = str(resource.get("name") or alias)
        source_project, slash, source_repo = raw_name.partition("/")
        if not slash:
            source_project, source_repo = project, raw_name
        row = resolver(source_project, source_repo)
        record = next((item for item in records if item["alias"] == alias), None)
        if row is None or not row.get("gh_repo"):
            if record is not None:
                record["status"] = "unmapped"
            continue
        if not endpoint:
            if record is not None:
                record["status"] = "missing-endpoint"
            continue

        target_name = f"{github_org}/{row['gh_repo']}"
        resource["type"] = _styled_value(resource.get("type"), "github")
        resource["name"] = _styled_value(resource.get("name"), target_name)
        if endpoint:
            endpoint_value = _styled_value(resource.get("endpoint"), endpoint)
            if "endpoint" in resource:
                resource["endpoint"] = endpoint_value
            elif hasattr(resource, "insert"):
                # Keep the new field with the other repository settings. Appending it
                # after `ref` can place it below a preserved blank line before `jobs`.
                insert_at = list(resource).index("ref") if "ref" in resource else len(resource)
                resource.insert(insert_at, "endpoint", endpoint_value)
            else:
                resource["endpoint"] = endpoint_value
        ref = resource.get("ref")
        if isinstance(ref, str):
            normalized_ref = str(ref)
            if normalized_ref in {"master", "refs/heads/master"}:
                resource["ref"] = _styled_value(ref, "refs/heads/main")
        changed = True
        if record is not None:
            record.update(status="mapped", github_name=target_name,
                          ado_project=source_project, ado_repo=source_repo)
    return changed, records


def dump_yaml(document) -> str:
    output = StringIO()
    yaml_parser().dump(document, output)
    return output.getvalue()


def transform_yaml(text: str, project: str, resolver, github_org: str,
                   endpoint: str) -> tuple[str, bool, list[dict]]:
    parser = yaml_parser()
    document = parser.load(text)
    if document is None:
        return text, False, []
    changed, report = rewrite_template_repositories(
        document, project, resolver, github_org, endpoint
    )
    return (dump_yaml(document) if changed else text), changed, report
