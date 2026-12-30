"""Round-trip parsing and migration helpers for Azure Pipelines YAML."""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from io import StringIO

from ruamel.yaml import YAML
from ruamel.yaml.scalarstring import ScalarString
from ruamel.yaml.tokens import ScalarToken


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


def _scalar_source_span(tokens, line: int, column: int) -> tuple[int, int]:
    """Find the source span of the scalar at a ruamel line/column location."""
    for token in tokens:
        if (isinstance(token, ScalarToken)
                and token.start_mark.line == line
                and token.start_mark.column == column):
            return token.start_mark.index, token.end_mark.index
    raise ValueError(f"could not locate YAML scalar at line {line + 1}, column {column + 1}")


def _serialize_scalar(value) -> str:
    output = StringIO()
    yaml_parser().dump(value, output)
    rendered = output.getvalue()
    rendered = re.sub(r"\r?\n\.\.\.\r?\n$", "\n", rendered)
    return rendered[:-1] if rendered.endswith("\n") else rendered


def _line_offsets(text: str) -> list[int]:
    offsets = [0]
    offsets.extend(match.end() for match in re.finditer("\\n", text))
    return offsets


def _changed_yaml_text(text: str, original, modified) -> str:
    """Apply YAML value edits to the source without reformatting other text."""
    tokens = list(yaml_parser().scan(text))
    offsets = _line_offsets(text)
    newline = "\r\n" if "\r\n" in text else "\n"
    edits: list[tuple[int, int, str]] = []

    def scalar_edit(location, value) -> None:
        line, column = location
        start, end = _scalar_source_span(tokens, line, column)
        edits.append((start, end, _serialize_scalar(value)))

    def map_additions(old_map, new_map) -> None:
        old_keys = list(old_map)
        new_keys = list(new_map)
        added = [key for key in new_keys if key not in old_map]
        if not added:
            return

        # Group fields by the existing key they precede. This also preserves the
        # order ruamel chose when it inserted fields into its in-memory mapping.
        groups: dict[object | None, list[object]] = {}
        for key in added:
            index = new_keys.index(key)
            next_key = next((candidate for candidate in new_keys[index + 1:]
                             if candidate in old_map), None)
            groups.setdefault(next_key, []).append(key)

        for next_key, keys in groups.items():
            flow_style = getattr(getattr(old_map, "fa", None), "flow_style", None)
            if flow_style and flow_style():
                raise ValueError("cannot add a field to a flow-style YAML mapping without reformatting it")
            if next_key is not None:
                line, column = old_map.lc.key(next_key)
                insert_at = offsets[line]
                indent = " " * column
                prefix = ""
            elif old_keys:
                last_key = old_keys[-1]
                line, column = old_map.lc.key(last_key)
                value_line, _ = old_map.lc.value(last_key)
                # Resource fields are scalar in Azure Pipelines YAML. If the
                # final value spans lines, insert after the scalar's source span.
                try:
                    _, end = _scalar_source_span(tokens, *old_map.lc.value(last_key))
                    end_line = text.count("\n", 0, end)
                except ValueError:
                    # Empty/null values have no ScalarToken of their own.
                    end_line = value_line
                line = max(value_line, end_line)
                line_end = text.find("\n", offsets[line])
                insert_at = len(text) if line_end < 0 else line_end + 1
                indent = " " * column
                prefix = "" if insert_at == 0 or text[:insert_at].endswith("\n") else newline
            else:
                raise ValueError("cannot add a YAML field to an empty mapping without changing layout")

            inserted = "".join(f"{indent}{key}: {_serialize_scalar(new_map[key])}{newline}"
                               for key in keys)
            edits.append((insert_at, insert_at, prefix + inserted))

    def compare(old, new) -> None:
        if isinstance(old, Mapping) and isinstance(new, Mapping):
            for key in old:
                if key not in new:
                    raise ValueError("YAML migration removed a mapping field")
                old_value, new_value = old[key], new[key]
                if isinstance(old_value, str) and isinstance(new_value, str):
                    if old_value != new_value:
                        scalar_edit(old.lc.value(key), new_value)
                else:
                    compare(old_value, new_value)
            map_additions(old, new)
        elif isinstance(old, list) and isinstance(new, list):
            if len(old) != len(new):
                raise ValueError("YAML migration changed a sequence length")
            for index, (old_value, new_value) in enumerate(zip(old, new)):
                if isinstance(old_value, str) and isinstance(new_value, str):
                    if old_value != new_value:
                        scalar_edit(old.lc.item(index), new_value)
                else:
                    compare(old_value, new_value)

    compare(original, modified)
    for start, end, replacement in sorted(edits, reverse=True):
        text = text[:start] + replacement + text[end:]
    return text


BRANCH_KEYS = {"branch", "branch-ignore", "branches", "branches-ignore",
               "defaultbranch", "default_branch", "ref"}
TRIGGER_KEYS = {"pr", "trigger"}
BRANCH_VALUES = {"master", "main", "refs/heads/master", "refs/heads/main"}
CONDITION_BRANCH_REF = re.compile(
    r"(?i)(?<![A-Za-z0-9_./-])refs/heads/(?:master|main)(?![A-Za-z0-9_./-])"
)


def rewrite_branch_references(document, default_branch: str) -> bool:
    """Rewrite common branch selectors and refs in a workflow or pipeline YAML document."""
    changed = False

    def visit(value, branch_context: bool = False, ref_context: bool = False) -> None:
        nonlocal changed
        if isinstance(value, dict):
            for key, child in list(value.items()):
                key_name = str(key).casefold()
                child_branch_context = (
                    key_name in BRANCH_KEYS
                    or (branch_context and key_name in {"include", "exclude"})
                    or (key_name in TRIGGER_KEYS and not isinstance(child, dict))
                )
                child_ref_context = key_name == "ref"
                if isinstance(child, str):
                    if key_name == "condition":
                        rewritten = CONDITION_BRANCH_REF.sub(
                            f"refs/heads/{default_branch}", child
                        )
                        if rewritten != child:
                            value[key] = _styled_value(child, rewritten)
                            changed = True
                        continue
                    is_full_ref = child.casefold() in {
                        "refs/heads/master", "refs/heads/main"
                    }
                    if ((child_branch_context or child_ref_context or is_full_ref)
                            and child.casefold() in BRANCH_VALUES):
                        new_value = (f"refs/heads/{default_branch}"
                                     if child_ref_context or (is_full_ref and not child_branch_context)
                                     else default_branch)
                        if child != new_value:
                            value[key] = _styled_value(child, new_value)
                            changed = True
                        continue
                visit(child, child_branch_context, child_ref_context)
        elif isinstance(value, list):
            for index, child in enumerate(value):
                if isinstance(child, str):
                    is_full_ref = child.casefold() in {
                        "refs/heads/master", "refs/heads/main"
                    }
                    if ((branch_context or ref_context or is_full_ref)
                            and child.casefold() in BRANCH_VALUES):
                        new_value = (f"refs/heads/{default_branch}"
                                     if ref_context or (is_full_ref and not branch_context)
                                     else default_branch)
                        if child != new_value:
                            value[index] = _styled_value(child, new_value)
                            changed = True
                        continue
                visit(child, branch_context, ref_context)

    visit(document)
    return changed


def rewrite_branch_references_yaml(text: str, default_branch: str) -> tuple[str, bool]:
    """Rewrite branch references in one common workflow or pipeline YAML file."""
    parser = yaml_parser()
    document = parser.load(text)
    if document is None:
        return text, False
    original = copy.deepcopy(document)
    if not rewrite_branch_references(document, default_branch):
        return text, False
    return _changed_yaml_text(text, original, document), True


def rewrite_template_repositories(document, project: str, resolver, github_org: str,
                                  endpoint: str) -> tuple[bool, list[dict]]:
    """Rewrite mapped ADO git repository resources to their GitHub repositories.

    resolver(project, repo) returns the migration-plan row, or None when there is
    no unambiguous ADO-to-GitHub mapping.
    """
    records = inspect_template_repositories(document, project)
    if not records:
        return False, records

    root = document if isinstance(document, dict) else {}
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
        if str(resource.get("type") or "").casefold() != "git":
            if record := next((item for item in records if item["alias"] == alias), None):
                record["status"] = "not-git-resource"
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
                   endpoint: str, default_branch: str | None = None) -> tuple[str, bool, list[dict]]:
    parser = yaml_parser()
    document = parser.load(text)
    if document is None:
        return text, False, []
    original = copy.deepcopy(document)
    changed, report = rewrite_template_repositories(
        document, project, resolver, github_org, endpoint
    )
    if default_branch:
        changed = rewrite_branch_references(document, default_branch) or changed
    return (_changed_yaml_text(text, original, document) if changed else text), changed, report
