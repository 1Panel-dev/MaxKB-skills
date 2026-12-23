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


class AgentCase(unittest.TestCase):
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


class AgentTests(AgentCase):
    def setUp(self):
        super().setUp()
        os.environ["MAXKB_VERSION"] = "v2"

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
        result = json.loads(legacy["chat_to_agent"]("你好", "客服助手", maxkb_version="v3"))
        self.assertEqual(result, {"agent_name": "客服助手", "answer": "答<b>案</b>"})
        self.assertEqual(
            self.requests[-1].full_url, "https://legacy.example/chat/api/v3/application/a-1/chat/session-1/chat_message"
        )
        self.assertEqual(json.loads(self.requests[-1].data)["message"], {"content": "你好"})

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


class AgentVersionTests(AgentCase):
    def test_version_command_never_logs_in_or_sends_a_management_token(self):
        os.environ.update(MAXKB_USERNAME="demo", MAXKB_PASSWORD="secret", MAXKB_API_PREFIX="/team/mk/")
        for raw, expected in [
            ("v2.10.11-lts (build at 2026-01-01, commit: example)", "v2"),
            ("2.9.2", "v2"),
            (" v3.0.1-dev ", "v3"),
            ("V3.0.0+ee", "v3"),
            ("v3", "v3"),
        ]:
            with self.subTest(raw=raw):
                self.opener.reset_mock()
                self.opener.open.return_value = reply({"version": raw, "other": "private"})
                self.assertEqual(
                    self.invoke("version"), {"ok": True, "data": {"version": expected, "source": "profile"}}
                )
                self.opener.open.assert_called_once()
                probe = self.requests[0]
                self.assertEqual(probe.full_url, "https://agent.example/team/mk/api/profile")
                self.assertEqual(probe.get_method(), "GET")
                self.assertIsNone(probe.data)
                self.assertIsNone(probe.get_header("Authorization"))

    def test_override_priority_and_profile_without_credentials(self):
        self.env.write_text("MAXKB_DOMAIN=https://agent.example\nMAXKB_VERSION=v2\n")
        self.assertEqual(self.invoke("version")["data"], {"version": "v2", "source": "override"})
        os.environ["MAXKB_VERSION"] = "V3"
        self.assertEqual(self.invoke("version")["data"], {"version": "v3", "source": "override"})
        self.assertEqual(self.invoke("--maxkb-version", "v2", "version")["data"]["version"], "v2")
        self.opener.open.assert_not_called()
        self.opener.open.return_value = reply({"version": "3.0.0"})
        self.assertEqual(self.invoke("--version", "auto", "version")["data"], {"version": "v3", "source": "profile"})
        self.opener.open.assert_called_once()
        self.opener.reset_mock()
        os.environ["MAXKB_VERSION"] = "v4"
        self.assertIn("MAXKB_VERSION", self.invoke("version"))
        self.opener.open.assert_not_called()

    def test_unknown_versions_and_profile_errors_stop_before_login(self):
        os.environ.update(MAXKB_USERNAME="demo", MAXKB_PASSWORD="secret")
        for response in [
            reply({"version": "v20.0.1"}),
            reply({"version": "v4.0.0"}),
            reply({"version": "latest"}),
            reply({"version": 2}),
            reply(None),
            reply({}),
            reply({"version": "v3"}, code=500),
            io.BytesIO(b"<html>private</html>"),
            HTTPError("https://agent.example/", 403, "private", {}, io.BytesIO(b"secret")),
            TimeoutError(),
        ]:
            with self.subTest(response=response):
                self.opener.reset_mock()
                self.opener.open.side_effect = [response]
                error = self.invoke("question", "客服助手")
                self.assertIn("MAXKB_VERSION", error)
                self.assertNotIn("private", error)
                self.assertNotIn("secret", error)
                self.opener.open.assert_called_once()
                self.assertEqual(self.requests[0].full_url, "https://agent.example/admin/api/profile")
                self.assertIsNone(self.requests[0].get_header("Authorization"))

    def test_count_on_both_versions_probes_only_once_for_multiple_pages(self):
        os.environ.update(MAXKB_API_PREFIX="")
        for version in ["v2.10.11-lts", "v3.0.0"]:
            with self.subTest(version=version):
                self.opener.reset_mock()
                self.opener.open.side_effect = [
                    reply({"version": version}),
                    reply({"records": [dict(AGENT, is_publish=False)], "total": 2}),
                    reply({"records": [AGENT], "total": 2}),
                ]
                self.assertEqual(self.invoke("--limit", "1"), {"total": 1, "names": ["客服助手"]})
                probe, first, second = self.requests
                self.assertEqual(probe.full_url, "https://agent.example/api/profile")
                for i, req in enumerate([first, second], 1):
                    self.assertEqual(req.full_url, f"https://agent.example/api/workspace/default/application/{i}/10000")
                    self.assertEqual(req.get_header("Authorization"), "Bearer admin-token")

    @staticmethod
    def chat_responses(stream):
        return [
            reply({"records": [AGENT]}),
            reply({"access_token": "public-token"}),
            reply("chat-token"),
            reply("session-1"),
            stream,
        ]

    def test_native_chat_routes_message_bodies_and_authentication(self):
        os.environ.update(MAXKB_API_PREFIX="team/manage", MAXKB_WORKSPACE_ID="team")
        question = '你好，"如何使用"？\n第二行'
        for v3 in (False, True):
            with self.subTest(v3=v3):
                self.opener.reset_mock()
                if v3:
                    stream = events({"content": [{"type": "TEXT", "content": "回复"}]}, "[DONE]")
                    version = "v3.0.1-dev"
                else:
                    stream = events({"operate": True, "content": "回复", "is_end": True})
                    version = "v2.10.11-lts"
                self.opener.open.side_effect = [reply({"version": version}), *self.chat_responses(stream)]
                self.assertEqual(self.invoke("--", question, "客服助手"), {"agent_name": "客服助手", "answer": "回复"})
                probe, listing, access, auth, opened, chat = self.requests
                admin = "https://agent.example/team/manage/api"
                app = admin + "/workspace/team/application"
                chat_base = "https://agent.example/chat/api"
                prefix = chat_base + "/v3/application/a-1" if v3 else chat_base
                self.assertEqual(probe.full_url, admin + "/profile")
                self.assertEqual(listing.full_url, app + "/1/10000")
                self.assertEqual(access.full_url, app + "/a-1/access_token")
                self.assertEqual(auth.full_url, chat_base + ("/v3/auth/anonymous" if v3 else "/auth/anonymous"))
                self.assertEqual(json.loads(auth.data), {"access_token": "public-token"})
                self.assertEqual(opened.full_url, prefix + "/open")
                self.assertEqual(
                    chat.full_url, prefix + ("/chat/session-1/chat_message" if v3 else "/chat_message/session-1")
                )
                self.assertEqual([r.get_method() for r in self.requests], ["GET", "GET", "GET", "POST", "GET", "POST"])
                self.assertEqual(
                    [r.get_header("Authorization") for r in self.requests],
                    [None, "Bearer admin-token", "Bearer admin-token", None, "Bearer chat-token", "Bearer chat-token"],
                )
                self.assertEqual(
                    json.loads(chat.data),
                    {"message": {"content": question} if v3 else question, "re_chat": False, "stream": True},
                )
                self.assertEqual(chat.get_header("Accept"), "text/event-stream")

    def test_legacy_auto_detection_and_literal_version_question(self):
        (self.root / ".env").write_text("MAXKB_DOMAIN=https://legacy.example\nMAXKB_TOKEN=original\n")
        legacy = runpy.run_path(str(self.root / LEGACY))
        self.opener.open.side_effect = [reply({"version": "v3.0.0"}), reply({"records": [AGENT]})]
        self.assertEqual(json.loads(legacy["list_agents"](limit=0)), {"total": 1, "names": []})
        self.assertEqual(self.requests[0].full_url, "https://legacy.example/admin/api/profile")
        self.opener.reset_mock()
        self.opener.open.side_effect = self.chat_responses(
            events({"content": [{"type": "TEXT", "content": "回答"}]}, "[DONE]")
        )
        self.assertEqual(self.invoke("--maxkb-version", "v3", "--", "version", "客服助手")["answer"], "回答")
        self.assertEqual(len(self.requests), 5)
        self.assertEqual(json.loads(self.requests[-1].data)["message"], {"content": "version"})

    def test_auto_probe_before_password_login(self):
        os.environ.update(MAXKB_USERNAME="demo", MAXKB_PASSWORD="secret")
        self.opener.open.side_effect = [
            reply({"version": "v3.0.0"}),
            reply({"token": "login-token"}),
            reply({"records": [AGENT]}),
        ]
        self.assertEqual(self.invoke(), [{"name": "客服助手", "desc": "日常问题"}])
        probe, login, listing = self.requests
        self.assertEqual(probe.full_url, "https://agent.example/admin/api/profile")
        self.assertIsNone(probe.data)
        self.assertEqual(login.full_url, "https://agent.example/admin/api/user/login")
        self.assertEqual(json.loads(login.data), {"username": "demo", "password": "secret"})
        self.assertEqual(listing.get_header("Authorization"), "Bearer login-token")

    def test_uncertain_chat_never_switches_version_or_repeats_question(self):
        for version in ("v2.10.11-lts", "v3.0.0"):
            for last in (
                TimeoutError(),
                events({"content": [{"type": "TEXT", "content": "partial"}]}),
                HTTPError("https://agent.example/", 404, "", {}, io.BytesIO()),
            ):
                with self.subTest(version=version, last=last):
                    self.opener.reset_mock()
                    self.opener.open.side_effect = [reply({"version": version}), *self.chat_responses(last)]
                    error = self.invoke("问题", "客服助手")
                    self.assertIsInstance(error, str)
                    self.assertNotIn("partial", error)
                    self.assertEqual(len(self.requests), 6)
                    self.assertEqual(sum("chat_message" in r.full_url for r in self.requests), 1)
