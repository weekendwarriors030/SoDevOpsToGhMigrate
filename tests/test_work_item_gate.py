import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from app.steps import migrate_repos, work_item_gate as gate


class PolicyTests(unittest.TestCase):
    def test_only_matching_blocking_policy_scopes_are_translated(self):
        policies = [
            {"isEnabled": True, "isBlocking": True, "settings": {"scope": [
                {"repositoryId": "REPO-ID", "matchKind": "Exact", "refName": "refs/heads/main"},
                {"repositoryId": None, "matchKind": "Prefix", "refName": "refs/heads/release"},
                {"repositoryId": None, "matchKind": "DefaultBranch", "refName": None},
                {"repositoryId": "other", "matchKind": "Exact", "refName": "refs/heads/other"},
            ]}},
            {"isEnabled": True, "isBlocking": False, "settings": {"scope": [
                {"matchKind": "Exact", "refName": "refs/heads/optional"},
            ]}},
        ]
        self.assertEqual(gate.policy_patterns(policies, {"ado_repo_id": "repo-id", "ado_repo": "repo"}), [
            "refs/heads/main", "refs/heads/release*", "refs/heads/release*/**/*", "~DEFAULT_BRANCH",
        ])

    def test_unknown_scope_fails_instead_of_skipping_a_policy(self):
        policies = [{"isEnabled": True, "isBlocking": True, "settings": {"scope": [
            {"matchKind": "unexpected", "refName": "refs/heads/main"},
        ]}}]
        with self.assertRaises(ValueError):
            gate.policy_patterns(policies, {"ado_repo_id": "id", "ado_repo": "repo"})
        with self.assertRaises(ValueError):
            gate.policy_patterns([{"isEnabled": True, "isBlocking": True}], {
                "ado_repo_id": "id", "ado_repo": "repo",
            })


class WorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        content = gate.TEMPLATE.read_text(encoding="utf-8")
        block = content.split("          python3 - <<'PY'\n", 1)[1].split("          PY\n", 1)[0]
        cls.script = "\n".join(line[10:] for line in block.splitlines())

    def check_description(self, description, responses):
        opener = MagicMock()

        def open_item(request, timeout):
            item_id = request.full_url.split("/workitems/")[1].split("?")[0]
            response = responses.get(item_id)
            if response is None:
                raise HTTPError(request.full_url, 404, "Not found", {}, None)
            if isinstance(response, int):
                raise HTTPError(request.full_url, response, "Error", {}, None)
            return contextlib.nullcontext(io.BytesIO(json.dumps(response).encode()))

        opener.open.side_effect = open_item
        with tempfile.TemporaryDirectory() as directory:
            event = Path(directory) / "event.json"
            event.write_text(json.dumps({"pull_request": {"body": description}}), encoding="utf-8")
            env = {"AZURE_BOARDS_ORG_URL": "https://dev.azure.com/example",
                   "AZURE_BOARDS_READ_TOKEN": "test-token", "GITHUB_EVENT_PATH": str(event)}
            with patch.dict(os.environ, env), patch("urllib.request.build_opener", return_value=opener):
                with contextlib.redirect_stdout(io.StringIO()):
                    exec(compile(self.script, "azure-boards-check", "exec"), {})
        return opener

    def test_reference_and_work_item_url_are_verified(self):
        self.check_description("Work item AB#123", {"123": {"id": 123}})
        self.check_description("See https://dev.azure.com/example/project/_workitems/edit/456",
                               {"456": {"id": 456}})
        self.check_description("https://example.visualstudio.com/project/_workitems/edit/456",
                               {"456": {"id": 456}})
        self.check_description("AB789", {"789": {"id": 789}})

    def test_missing_other_organization_and_inaccessible_items_fail(self):
        for description, responses in [
            ("No work item", {}),
            ("https://dev.azure.com/other/project/_workitems/edit/123", {"123": {"id": 123}}),
            ("AB#123", {}),
            ("AB#123", {"123": 403}),
        ]:
            with self.subTest(description=description, responses=responses):
                with self.assertRaises(SystemExit):
                    self.check_description(description, responses)


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.row = {"ado_project": "Project", "ado_repo": "source", "ado_repo_id": "id",
                    "gh_repo": "target"}
        self.policy = {"isEnabled": True, "isBlocking": True, "settings": {"scope": [
            {"matchKind": "Exact", "refName": "refs/heads/main", "repositoryId": "id"},
        ]}}
        self.ado = MagicMock()
        self.ado.base = "https://dev.azure.com/example"
        self.ado._paged.return_value = [self.policy]
        self.gh = MagicMock()
        self.gh.repo.return_value = {"default_branch": "main", "html_url": "https://github.com/org/target"}
        self.gh._repo_path.return_value = "/repos/org/target"
        self.gh.scope_path.return_value = "/repos/org/target/actions"
        self.gh.create_file.return_value = "created"
        response = MagicMock(ok=True)
        response.json.return_value = {"id": 15368}
        ruleset_response = MagicMock(ok=True)
        ruleset_response.json.return_value = gate._ruleset_body(["refs/heads/main"], 15368)
        self.gh._call.side_effect = lambda method, *args, **kwargs: (
            ruleset_response if method == "POST" else response)
        self.context = SimpleNamespace(
            cfg=SimpleNamespace(ado_org_url=self.ado.base, ado_pat="migration-token"),
            ado=self.ado, gh=self.gh,
        )

    def test_creates_gate_for_repository_even_without_pipelines(self):
        with patch.dict(os.environ, {"AZURE_BOARDS_READ_TOKEN": "read-only-token"}), \
                patch.object(gate, "_verify_token"), \
                patch.object(gate, "_connection", side_effect=[("connection", False), ("connection", True)]), \
                patch.object(gate, "_add_connection") as connect, \
                patch.object(gate, "_check_actions"), \
                patch.object(gate, "_check_merge_queues"), \
                patch.object(gate, "_existing_workflow", side_effect=[False, True]), \
                patch.object(gate, "_existing_ruleset", return_value=None), \
                patch.object(gate, "write_report") as report:
            self.assertEqual(gate.run(self.context, False, [self.row]), 0)
        connect.assert_called_once()
        self.gh.set_secret.assert_called_once()
        self.gh.create_file.assert_called_once()
        post = [call for call in self.gh._call.call_args_list if call.args[0] == "POST"]
        self.assertEqual(len(post), 1)
        self.assertEqual(post[0].kwargs["json"]["conditions"]["ref_name"]["include"], ["refs/heads/main"])
        self.assertEqual(report.call_args.args[1][0]["status"], "created")

    def test_failure_does_not_create_ruleset(self):
        with patch.dict(os.environ, {"AZURE_BOARDS_READ_TOKEN": "read-only-token"}), \
                patch.object(gate, "_verify_token"), \
                patch.object(gate, "_connection", return_value=("connection", True)), \
                patch.object(gate, "_check_actions"), \
                patch.object(gate, "_check_merge_queues", side_effect=ValueError("merge queue")), \
                patch.object(gate, "write_report"):
            self.assertEqual(gate.run(self.context, False, [self.row]), 1)
        self.gh.set_secret.assert_not_called()
        self.gh.create_file.assert_not_called()
        self.assertFalse(any(call.args[0] == "POST" for call in self.gh._call.call_args_list))

    def test_duplicate_targets_fail_before_any_remote_changes(self):
        with patch.object(gate, "write_report"):
            self.assertEqual(gate.run(self.context, False, [self.row, self.row]), 2)
        self.ado._paged.assert_not_called()
        self.gh._call.assert_not_called()
        self.gh.set_secret.assert_not_called()

    def test_dry_run_previews_new_repository_without_remote_changes(self):
        self.gh.repo.return_value = None
        with tempfile.TemporaryDirectory() as directory, \
                patch.dict(os.environ, {"AZURE_BOARDS_READ_TOKEN": "read-only-token"}), \
                patch.object(gate, "_verify_token"), \
                patch.object(gate.output, "WORKFLOW_PREVIEWS", Path(directory)), \
                patch.object(gate, "write_report"):
            self.assertEqual(gate.run(self.context, True, [self.row]), 0)
            self.assertTrue((Path(directory) / "step2_target_azure-boards-work-item.yml").exists())
        self.gh.set_secret.assert_not_called()
        self.gh.create_file.assert_not_called()
        self.gh._call.assert_not_called()

    def test_token_verification_rejects_redirects(self):
        response = MagicMock(status_code=302)
        with patch.object(gate, "_request", return_value=response):
            with self.assertRaisesRegex(ValueError, "HTTP 302"):
                gate._verify_token(self.ado.base, "invalid")

    def test_existing_repository_is_included_in_step_two_gate_migration(self):
        self.gh.repo_exists.return_value = True
        self.context.selected = [self.row]
        args = SimpleNamespace(dry_run=False)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(migrate_repos.output, "LOGS", Path(directory)), \
                patch.object(migrate_repos, "write_report"), \
                patch.object(gate, "run", return_value=0) as run_gate:
            self.assertEqual(migrate_repos.run(args, self.context), 0)
        run_gate.assert_called_once_with(self.context, False, [self.row])


if __name__ == "__main__":
    unittest.main()
