"""Exercise both entry points with fake MaxKB responses and isolated configuration."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = Path("skills/maxkb-agents/scripts/main.py")
LEGACY = Path("scripts/main.py")
AGENT = {"id": "a-1", "name": "客服助手", "desc": "日常问题", "is_publish": True}


def reply(data, code=200):
    return io.BytesIO(json.dumps({"code": code, "data": data}).encode())


def events(*items):
    data = [json.dumps(item) if isinstance(item, dict) else item for item in items]
    return io.BytesIO((": ping\n" + "".join(f"data: {item}\n\n" for item in data)).encode())


class AgentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for script in (SCRIPT, LEGACY):
            (self.root / script.parent).mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / script, self.root / script)
        self.env = self.root / SCRIPT.parents[1] / ".env"
        self.env.write_text('MAXKB_DOMAIN="https://agent.example/"\nMAXKB_TOKEN=admin-token\n', encoding="utf-8")
        self.opener = Mock()
        for context in (
            patch.dict(os.environ, {}, clear=True),
            patch("urllib.request.build_opener", return_value=self.opener),
        ):
            context.start()
            self.addCleanup(context.stop)
        self.agent = runpy.run_path(str(self.root / SCRIPT))

    def invoke(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = self.agent["main"](list(args))
        if code:
            self.assertEqual(out.getvalue(), "")
            return json.loads(err.getvalue())["error"]
        self.assertEqual(err.getvalue(), "")
        return json.loads(out.getvalue())

    @property
    def requests(self):
        return [call.args[0] for call in self.opener.open.call_args_list]

    def test_config_is_local_and_environment_wins(self):
        (self.root / ".env").write_text("MAXKB_DOMAIN=https://legacy.example\nMAXKB_TOKEN=original\n")
        legacy = runpy.run_path(str(self.root / LEGACY))
        os.environ["MAXKB_WORKSPACE_ID"] = "another"
        self.opener.open.side_effect = [reply({"records": [AGENT]}) for _ in range(2)]
        self.assertEqual(json.loads(legacy["list_agents"]()), [{"name": "客服助手", "desc": "日常问题"}])
        self.invoke()
        self.assertEqual(
            self.requests[0].full_url, "https://legacy.example/admin/api/workspace/another/application/1/10000"
        )
        self.assertEqual(self.requests[0].get_header("Authorization"), "Bearer original")
        self.assertEqual(
            self.requests[1].full_url, "https://agent.example/admin/api/workspace/another/application/1/10000"
        )
        self.assertEqual(self.requests[1].get_header("Authorization"), "Bearer admin-token")
        self.assertNotIn("MAXKB_TOKEN", os.environ)

    def test_paginated_list_only_exposes_published_names_and_descriptions(self):
        os.environ.update(MAXKB_API_PREFIX="", MAXKB_TOKEN="env-token")
        self.opener.open.side_effect = [
            reply({"records": [dict(AGENT, is_publish=False)], "total": 2}),
            reply({"records": [AGENT], "total": 2}),
        ]
        self.assertEqual(self.invoke(), [{"name": "客服助手", "desc": "日常问题"}])
        self.assertEqual(self.requests[1].full_url, "https://agent.example/api/workspace/default/application/2/10000")
        self.assertEqual(self.requests[0].get_header("Authorization"), "Bearer env-token")

    def test_counted_preview_includes_duplicate_names_and_excludes_unpublished(self):
        self.opener.open.side_effect = [
            reply({"records": [AGENT, dict(AGENT, is_publish=False)], "total": 4}),
            reply({"records": [dict(AGENT, id="a-2"), dict(AGENT, id="a-3", name="售后")], "total": 4}),
        ]
        self.assertEqual(self.invoke("--limit", "2"), {"total": 3, "names": ["客服助手", "客服助手"]})
        self.assertEqual(len(self.requests), 2)

    def test_count_only_and_empty_list(self):
        self.opener.open.side_effect = [reply({"records": [AGENT]}), reply({"records": []})]
        self.assertEqual(self.invoke("--limit", "0"), {"total": 1, "names": []})
        self.assertEqual(self.invoke("--limit", "3"), {"total": 0, "names": []})

    def test_invalid_limit_never_starts_a_chat(self):
        self.assertIn("--limit", self.invoke("--limit", "-1"))
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.invoke("--limit", "3", "question", "客服助手")
        self.opener.open.assert_not_called()

    def test_password_precedence_subpath_and_separate_credentials(self):
        os.environ.update(MAXKB_API_PREFIX="/team/manage/", MAXKB_USERNAME="test", MAXKB_PASSWORD="example-password")
        self.opener.open.side_effect = [
            reply({"token": "login-token"}),
            reply({"records": [AGENT]}),
            reply({"access_token": "public-token"}),
            reply("chat-token"),
            reply("session-1"),
            events(
                {"operate": False, "content": "hidden"},
                {"operate": True, "content": "你"},
                {"operate": True, "content": "好", "is_end": True},
            ),
        ]
        self.assertEqual(self.invoke("--", "如何登录？", "客服助手"), {"agent_name": "客服助手", "answer": "你好"})
        login, listing, access, anonymous, opened, chat = self.requests
        self.assertEqual(login.full_url, "https://agent.example/team/manage/api/user/login")
        self.assertIsNone(login.get_header("Authorization"))
        self.assertEqual(json.loads(login.data), {"username": "test", "password": "example-password"})
        for req in (listing, access):
            self.assertEqual(req.get_header("Authorization"), "Bearer login-token")
        self.assertTrue(access.full_url.endswith("/application/a-1/access_token"))
        self.assertEqual(anonymous.full_url, "https://agent.example/chat/api/auth/anonymous")
        self.assertIsNone(anonymous.get_header("Authorization"))
        self.assertEqual(json.loads(anonymous.data), {"access_token": "public-token"})
        for req in (opened, chat):
            self.assertEqual(req.get_header("Authorization"), "Bearer chat-token")
        self.assertEqual(chat.full_url, "https://agent.example/chat/api/chat_message/session-1")
        self.assertEqual(json.loads(chat.data), {"message": "如何登录？", "re_chat": False, "stream": True})

    def test_block_stream_shows_only_visible_text_through_legacy_api(self):
        (self.root / ".env").write_text("MAXKB_DOMAIN=https://legacy.example\nMAXKB_TOKEN=original\n")
        legacy = runpy.run_path(str(self.root / LEGACY))
        self.opener.open.side_effect = [
            reply({"records": [AGENT]}),
            reply({"access_token": "public-token"}),
            reply("chat-token"),
            reply("session-1"),
            events(
                {"content": [{"type": "REASONING", "content": "hidden"}, {"type": "TEXT", "content": "答"}]},
                {"content": [{"type": "TOOL", "content": "hidden"}, {"type": "HTML", "content": "<b>案</b>"}]},
                "[DONE]",
            ),
        ]
        result = json.loads(legacy["chat_to_agent"]("你好", "客服助手"))
        self.assertEqual(result, {"agent_name": "客服助手", "answer": "答<b>案</b>"})

    def test_no_silent_rerouting(self):
        for records, name, expected in [
            ([], "客服助手", "没有已发布"),
            ([AGENT], "客服", "未找到"),
            ([AGENT, dict(AGENT, id="a-2")], "客服助手", "同名"),
        ]:
            with self.subTest(expected=expected):
                self.opener.reset_mock()
                self.opener.open.return_value = reply({"records": records})
                self.assertIn(expected, self.invoke("hello", name))
                self.assertEqual(len(self.requests), 1)

    def test_broken_stream_never_claims_success(self):
        for response in (
            events({"operate": True, "content": "partial"}),
            events({"content": [{"type": "FAILURE", "content": "private"}]}, "[DONE]"),
            events("[DONE]"),
            events("not-json", "[DONE]"),
        ):
            self.opener.reset_mock()
            self.opener.open.side_effect = [
                reply({"records": [AGENT]}),
                reply({"access_token": "access"}),
                reply("chat"),
                reply("session"),
                response,
            ]
            error = self.invoke("question", "客服助手")
            self.assertIsInstance(error, str)
            self.assertNotIn("private", error)
            self.assertNotIn("partial", error)
            self.assertEqual(len(self.requests), 5)

    def test_missing_or_bad_settings_do_not_send_credentials(self):
        for values in (
            {"MAXKB_DOMAIN": "not-a-url"},
            {"MAXKB_DOMAIN": "https://bad:secret@host.example/"},
            {"MAXKB_WORKSPACE_ID": "../../other"},
            {"MAXKB_TOKEN": ""},
        ):
            with self.subTest(values=values), patch.dict(os.environ, values):
                self.assertIsInstance(self.invoke(), str)
                self.opener.open.assert_not_called()

    def test_http_and_business_errors_do_not_echo_private_data(self):
        for response in (
            HTTPError("https://agent.example/", 403, "denied", {}, io.BytesIO(b"admin-token")),
            reply({"token": "admin-token"}, code=500),
            io.BytesIO(b"<html>admin-token</html>"),
        ):
            self.opener.open.side_effect = [response]
            error = self.invoke()
            self.assertIsInstance(error, str)
            self.assertNotIn("admin-token", error)
