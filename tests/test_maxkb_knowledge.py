"""Exercise the standalone CLI against HTTP doubles; no MaxKB credentials or services."""

from contextlib import redirect_stderr, redirect_stdout
from email import policy
from email.parser import BytesParser
from http.client import IncompleteRead
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError


SCRIPT = (
    Path(__file__).resolve().parents[1] / "skills" / "maxkb-knowledge-maintenance" / "scripts" / "maxkb_knowledge.py"
)
SPEC = importlib.util.spec_from_file_location("maxkb_knowledge", SCRIPT)
skill = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = skill
SPEC.loader.exec_module(skill)

TEST_KEY = "user-unit-test-key"
FILE_ID = "00000000-0000-0000-0000-000000000001"


class KnowledgeSkillTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.env = {
            "MAXKB_API_BASE": "https://maxkb.example/proxy/admin/api/",
            "MAXKB_USER_API_KEY": TEST_KEY,
            "MAXKB_WORKSPACE_ID": "workspace-1",
            "MAXKB_KNOWLEDGE_ID": "knowledge-1",
        }
        self.opener = Mock()
        for context in (
            patch.object(skill, "SKILL_DIR", self.directory),
            patch.dict(os.environ, self.env, clear=True),
            patch.object(skill, "build_opener", return_value=self.opener),
        ):
            context.start()
            self.addCleanup(context.stop)

    def invoke(self, argv, data=None, raw=None, error=None, stdin=""):
        self.opener.reset_mock()
        self.opener.open.side_effect = error
        self.opener.open.return_value = io.BytesIO(
            raw if raw is not None else json.dumps({"code": 200, "message": "Success", "data": data}).encode()
        )
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr), patch.object(sys, "stdin", io.StringIO(stdin)):
            code = skill.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def requested(self):
        return self.opener.open.call_args.args[0]

    def test_environment_overrides_skill_env_and_cli_overrides_defaults(self):
        (self.directory / ".env").write_text(
            'MAXKB_API_BASE="https://file.example/admin/api"\n'
            "MAXKB_USER_API_KEY='user-file-key'\n"
            "MAXKB_WORKSPACE_ID=file-workspace\n",
            encoding="utf-8",
        )
        os.environ.pop("MAXKB_USER_API_KEY")
        args = skill.parser().parse_args(["--workspace-id", "cli-workspace", "knowledge", "list"])
        config = skill.load_config(args)
        self.assertEqual(config.api_base, self.env["MAXKB_API_BASE"].rstrip("/"))
        self.assertEqual(config.api_key, "user-file-key")
        self.assertEqual(config.workspace_id, "cli-workspace")
        self.assertNotIn(config.api_key, repr(config))

    def test_list_preserves_pagination_filters_auth_and_deployment_prefix(self):
        data = {"total": 80, "current": 2, "size": 20, "records": [{"id": "doc-21"}]}
        code, output, error = self.invoke(
            ["--timeout", "12", "document", "list", "--page", "2", "--page-size", "20", "--name", "使用 A&B"], data
        )
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["data"], data)
        request = self.requested()
        self.assertEqual(request.method, "GET")
        self.assertEqual(
            request.full_url,
            "https://maxkb.example/proxy/admin/api/workspace/workspace-1/knowledge/knowledge-1/"
            "document/2/20?name=%E4%BD%BF%E7%94%A8+A%26B",
        )
        self.assertEqual(request.get_header("Authorization"), f"Bearer {TEST_KEY}")
        self.assertEqual(self.opener.open.call_args.kwargs["timeout"], 12)

    def test_models_lists_shared_and_workspace_embeddings_without_credentials(self):
        data = {
            "shared_model": [{"id": "a", "name": "shared", "meta": {"key": "sensitive"}}],
            "model": [{"id": "b", "name": "local", "credential": "sensitive"}],
        }
        code, output, error = self.invoke(["knowledge", "models"], data)
        self.assertEqual((code, error), (0, ""))
        self.assertTrue(self.requested().full_url.endswith("/workspace/workspace-1/model_list?model_type=EMBEDDING"))
        self.assertEqual(
            json.loads(output)["data"],
            [{"id": "a", "name": "shared", "source": "shared"}, {"id": "b", "name": "local", "source": "workspace"}],
        )
        self.assertNotIn("sensitive", output)

    def test_unexpected_model_response_fails_without_exposing_data(self):
        code, output, error = self.invoke(["knowledge", "models"], {"model": ["sensitive"], "shared_model": []})
        self.assertEqual((code, output), (1, ""))
        self.assertNotIn("sensitive", error)
        self.opener.open.assert_called_once()

    def test_document_creation_preserves_unicode_and_returns_created_id(self):
        payload = {"name": "登录说明", "paragraphs": [{"content": "账号与密码", "title": "登录"}]}
        code, output, error = self.invoke(
            ["document", "create", "--input", "-"], {"id": "created-document"}, stdin=json.dumps(payload)
        )
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["data"]["id"], "created-document")
        self.assertEqual(self.requested().method, "POST")
        self.assertEqual(json.loads(self.requested().data), payload)
        self.assertTrue(self.requested().full_url.endswith("/knowledge/knowledge-1/document"))

    def test_document_metadata_update_preserves_false_and_omitted_fields(self):
        self.invoke(["document", "update", "--id", "doc-1", "--input", "-"], stdin='{"is_active": false}')
        self.assertEqual(self.requested().method, "PUT")
        self.assertEqual(json.loads(self.requested().data), {"is_active": False})

    def test_paragraph_update_uses_nested_route_without_document_replacement(self):
        code, _, error = self.invoke(
            ["paragraph", "update", "--document-id", "doc-1", "--id", "para-1", "--input", "-"],
            stdin='{"content": "updated"}',
        )
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(self.requested().method, "PUT")
        self.assertTrue(self.requested().full_url.endswith("/document/doc-1/paragraph/para-1"))
        self.assertEqual(json.loads(self.requested().data), {"content": "updated"})

    def test_dry_run_deletion_needs_no_key_and_never_calls_network(self):
        os.environ.pop("MAXKB_USER_API_KEY")
        code, output, error = self.invoke(["--dry-run", "document", "delete", "--id", "doc-1"])
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["method"], "DELETE")
        self.assertTrue(json.loads(output)["dry_run"])
        self.assertNotIn("Authorization", output)
        self.opener.open.assert_not_called()

    def test_upload_multipart_preserves_file_bytes_and_extracts_reusable_id(self):
        path = self.directory / '说明".pdf'
        content = b"%PDF-test\x00\xff\r\n"
        path.write_bytes(content)
        os.environ.pop("MAXKB_WORKSPACE_ID")
        os.environ.pop("MAXKB_KNOWLEDGE_ID")
        code, output, error = self.invoke(["file", "upload", str(path)], f"./oss/file/{FILE_ID}")
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(output)["data"]["file_id"], FILE_ID)
        self.assertNotIn("image_commands", json.loads(output)["data"])
        request = self.requested()
        self.assertTrue(request.full_url.endswith("/admin/api/oss/file"))
        message = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {request.get_header('Content-type')}\r\n\r\n".encode() + request.data
        )
        part = next(message.iter_parts())
        self.assertEqual(part.get_param("name", header="content-disposition"), "file")
        self.assertEqual(part.get_payload(decode=True), content)
        self.assertEqual(part.get_filename(), "说明_.pdf")

    def test_image_upload_returns_runnable_commands_without_automatically_importing(self):
        path = self.directory / "照片 01.PNG"
        path.write_bytes(b"test")
        code, output, error = self.invoke(["file", "upload", str(path)], f"./oss/file/{FILE_ID}")
        self.assertEqual((code, error), (0, ""))
        self.opener.open.assert_called_once()
        commands = json.loads(output)["data"]["image_commands"]
        for action, method, endpoint in [("preview", "POST", "preview"), ("import", "PUT", "batch_create")]:
            code, _, error = self.invoke(["--knowledge-id", "chosen", *commands[action].split()], [])
            self.assertEqual((code, error), (0, ""))
            self.assertEqual(self.requested().method, method)
            self.assertTrue(self.requested().full_url.endswith(f"/knowledge/chosen/document/image/{endpoint}"))
            self.assertEqual(json.loads(self.requested().data), {"file_id_list": [FILE_ID]})
            self.opener.open.assert_called_once()

    def test_guessed_image_routes_fail_locally_with_cli_guidance(self):
        client = skill.Client(skill.Config("https://maxkb.example/admin/api", TEST_KEY))
        root = "/workspace/default/knowledge/knowledge-1"
        for suffix in ("/image/1/20", "/image", "/document/image"):
            with self.assertRaisesRegex(skill.SkillError, "image import --file-id"):
                client.execute(skill.Plan("GET", root + suffix))
        for suffix in (
            "/image",
            "/image/import",
            "/image/upload",
            "/document/image",
            "/material",
            "/pic",
            "/document/image/batch_create",
        ):
            with self.assertRaisesRegex(skill.SkillError, "image import --file-id"):
                client.execute(skill.Plan("POST", root + suffix, {"file_id_list": [FILE_ID]}))
        self.opener.open.assert_not_called()

    def test_text_document_split_still_uses_uploaded_files(self):
        payload = {"file_id_list": [FILE_ID]}
        code, _, error = self.invoke(["document", "split", "--input", "-"], [], stdin=json.dumps(payload))
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(self.requested().method, "POST")
        self.assertTrue(self.requested().full_url.endswith("/document/split_by_file_ids"))
        self.assertEqual(json.loads(self.requested().data), payload)

    def test_import_uses_existing_file_without_uploading_again(self):
        payload = {"file_id_list": [FILE_ID]}
        code, _, error = self.invoke(["document", "import", "--input", "-"], [], stdin=json.dumps(payload))
        self.assertEqual((code, error), (0, ""))
        self.assertTrue(self.requested().full_url.endswith("/document/import"))
        self.assertEqual(json.loads(self.requested().data), payload)
        self.opener.open.assert_called_once()

    def test_image_list_filters_images_without_changing_document_list(self):
        code, _, error = self.invoke(
            ["image", "list", "--name", "示例.png", "--page", "2", "--page-size", "10"], {"records": []}
        )
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(self.requested().method, "GET")
        self.assertTrue(
            self.requested().full_url.endswith("/document/2/10?resource_type=image&name=%E7%A4%BA%E4%BE%8B.png")
        )
        self.invoke(["document", "list"], {"records": []})
        self.assertTrue(self.requested().full_url.endswith("/document/1/50"))

    def test_image_preview_and_import_use_image_endpoints_without_reuploading(self):
        second = "00000000-0000-0000-0000-000000000002"
        for action, method, endpoint in [("preview", "POST", "preview"), ("import", "PUT", "batch_create")]:
            with self.subTest(action=action):
                result = [{"resource_type": "image", "source_file_id": FILE_ID}]
                code, output, error = self.invoke(["image", action, "--file-id", FILE_ID, "--file-id", second], result)
                self.assertEqual((code, error), (0, ""))
                self.assertEqual(json.loads(output)["data"], result)
                self.assertEqual(self.requested().method, method)
                self.assertTrue(self.requested().full_url.endswith(f"/knowledge/knowledge-1/document/image/{endpoint}"))
                self.assertEqual(json.loads(self.requested().data), {"file_id_list": [FILE_ID, second]})
                self.opener.open.assert_called_once()

    def test_image_import_preserves_edited_preview_and_strategy(self):
        payload = {
            "file_id_list": [FILE_ID],
            "doc_strategy": {"visual": {"enabled": False}},
            "preview_list": [{"source_file_id": FILE_ID, "content": [{"title": "登录", "content": "示例图"}]}],
        }
        code, _, error = self.invoke(["image", "import", "--input", "-"], [], stdin=json.dumps(payload))
        self.assertEqual((code, error), (0, ""))
        self.assertEqual(json.loads(self.requested().data), payload)

    def test_image_import_dry_run_has_no_side_effects(self):
        code, output, error = self.invoke(["--dry-run", "image", "import", "--file-id", FILE_ID])
        self.assertEqual((code, error), (0, ""))
        plan = json.loads(output)
        self.assertEqual(plan["method"], "PUT")
        self.assertTrue(plan["url"].endswith("/document/image/batch_create"))
        self.assertEqual(plan["body"], {"file_id_list": [FILE_ID]})
        self.opener.open.assert_not_called()

    def test_malformed_upload_response_reports_uncertain_result(self):
        path = self.directory / "sample.txt"
        path.write_text("sample", encoding="utf-8")
        code, output, error = self.invoke(["file", "upload", str(path)], "./oss/file/" + "-" * 36)
        self.assertEqual((code, output), (1, ""))
        self.assertIn("do not automatically upload again", json.loads(error)["error"])
        self.opener.open.assert_called_once()

    def test_refresh_matches_backend_state_values_and_filter(self):
        self.invoke(["document", "refresh", "--id", "doc-1"])
        self.assertEqual(json.loads(self.requested().data), {"state_list": ["0", "1", "2", "3", "4", "5", "n"]})
        self.assertEqual(self.requested().method, "PUT")
        self.invoke(["document", "refresh", "--id", "doc-1", "--state", "3"])
        self.assertEqual(json.loads(self.requested().data), {"state_list": ["3"]})

    def test_hit_test_sends_required_backend_fields(self):
        self.invoke(["knowledge", "hit-test", "--query", "登录", "--mode", "blend"], [])
        self.assertEqual(
            json.loads(self.requested().data),
            {"query_text": "登录", "top_number": 5, "similarity": 0, "search_mode": "blend"},
        )
        self.assertTrue(self.requested().full_url.endswith("/knowledge/knowledge-1/hit_test"))

    def test_hit_test_accepts_images_with_or_without_text(self):
        for options, text in [([], ""), (["--query", "示例", "--mode", "blend"], "示例")]:
            code, _, error = self.invoke(["knowledge", "hit-test", "--image-file-id", FILE_ID, *options], [])
            self.assertEqual((code, error), (0, ""))
            body = json.loads(self.requested().data)
            self.assertEqual(body["image_list"], [{"file_id": FILE_ID}])
            self.assertEqual(body["query_text"], text)
            self.opener.open.assert_called_once()

    def test_bad_inputs_fail_before_network(self):
        cases = [
            (["document", "update", "--id", "doc-1", "--input", "-"], '{"content": "wrong endpoint"}'),
            (["document", "create", "--input", "-"], "[]"),
            (["document", "create", "--input", "-"], '{"paragraphs": []}'),
            (["document", "create", "--input", "-"], "{bad json}"),
            (["document", "import", "--input", "-"], json.dumps({"file_id_list": [FILE_ID, FILE_ID]})),
            (["document", "import", "--input", "-"], '{"file_id_list": ["bad"]}'),
            (["image", "import", "--file-id", "photo.png"], ""),
            (["image", "preview", "--file-id", FILE_ID, "--file-id", FILE_ID], ""),
            (["image", "preview", "--input", "-"], '{"preview_list": []}'),
            (["image", "import", "--input", "-"], '{"file_id_list": []}'),
            (["image", "list", "--page-size", "0"], ""),
            (["document", "list", "--page", "0"], ""),
            (["--knowledge-id", "../other", "document", "list"], ""),
            (["--timeout", "nan", "knowledge", "list"], ""),
            (["knowledge", "hit-test", "--query", "q", "--similarity", "nan"], ""),
            (["knowledge", "hit-test"], ""),
            (["knowledge", "hit-test", "--image-file-id", "invalid"], ""),
            (["knowledge", "hit-test", "--image-file-id", FILE_ID, "--mode", "keywords"], ""),
            (["knowledge", "hit-test", *(["--image-file-id", FILE_ID] * 11)], ""),
        ]
        for argv, stdin in cases:
            with self.subTest(argv=argv, stdin=stdin):
                code, output, error = self.invoke(argv, stdin=stdin)
                self.assertEqual((code, output), (1, ""))
                self.assertFalse(json.loads(error)["ok"])
                self.opener.open.assert_not_called()

    def test_bad_config_does_not_leak_credentials_or_send_requests(self):
        cases = [
            ("MAXKB_API_BASE", "https://user:password@example.com/admin/api"),
            ("MAXKB_API_BASE", "https://maxkb.example/admin/api?secret=hidden"),
            ("MAXKB_API_BASE", "file:///etc/passwd"),
            ("MAXKB_USER_API_KEY", "chat-not-a-user-key"),
            ("MAXKB_USER_API_KEY", "user-secret\r\nInjected: value"),
            ("MAXKB_USER_API_KEY", ""),
        ]
        for key, value in cases:
            with self.subTest(key=key, value=value), patch.dict(os.environ, {key: value}):
                code, output, error = self.invoke(["knowledge", "list"])
                self.assertEqual((code, output), (1, ""))
                if value:
                    self.assertNotIn(value, error)
                self.opener.open.assert_not_called()

    def test_business_error_is_failure_even_with_http_success_and_redacts_key(self):
        raw = json.dumps({"code": 500, "message": f"invalid {TEST_KEY}", "data": None}).encode()
        code, output, error = self.invoke(["knowledge", "list"], raw=raw)
        self.assertEqual((code, output), (1, ""))
        self.assertIn("MaxKB code 500", json.loads(error)["error"])
        self.assertNotIn(TEST_KEY, error)

    def test_http_error_is_structured_and_redacted(self):
        exception = HTTPError(
            "https://maxkb.example",
            403,
            "Forbidden",
            {},
            io.BytesIO(json.dumps({"code": 403, "message": f"No permission: {TEST_KEY}"}).encode()),
        )
        code, output, error = self.invoke(["knowledge", "list"], error=exception)
        self.assertEqual((code, output), (1, ""))
        self.assertIn("HTTP 403", json.loads(error)["error"])
        self.assertNotIn(TEST_KEY, error)
        self.opener.open.assert_called_once()

    def test_redirect_is_refused_without_second_request(self):
        handler = skill.NoRedirect()
        self.assertIsNone(handler.redirect_request(None, None, 302, "Found", {}, "https://other.example"))
        error = HTTPError("https://maxkb.example", 302, "Found", {"Location": "https://other.example"}, io.BytesIO())
        code, _, stderr = self.invoke(["knowledge", "list"], error=error)
        self.assertEqual(code, 1)
        self.assertIn("Redirect refused", stderr)
        self.opener.open.assert_called_once()

    def test_uncertain_write_failure_is_not_retried(self):
        for error in [TimeoutError(), URLError("unavailable"), IncompleteRead(b"partial")]:
            with self.subTest(error=error):
                code, _, stderr = self.invoke(["document", "delete", "--id", "doc-1"], error=error)
                self.assertEqual(code, 1)
                self.assertIn("may have completed", json.loads(stderr)["error"])
                self.opener.open.assert_called_once()

    def test_invalid_response_is_not_reported_as_success(self):
        for raw in [b"<html>login</html>", b"[]", b'{"code": 200}', b'{"data": {}}']:
            with self.subTest(raw=raw):
                code, output, error = self.invoke(["knowledge", "list"], raw=raw)
                self.assertEqual((code, output), (1, ""))
                self.assertFalse(json.loads(error)["ok"])


if __name__ == "__main__":
    unittest.main()
