"""Telegram 設定助手（telegram_setup）的單元測試。

執行方式（不需網路、不需 API Key）::

    python -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import telegram_setup  # noqa: E402


class PlaceholderTests(unittest.TestCase):
    """判斷範例占位值的測試。"""

    def test_detects_placeholder_and_empty(self) -> None:
        self.assertTrue(telegram_setup.looks_like_placeholder(""))
        self.assertTrue(telegram_setup.looks_like_placeholder("123456789:AAxxxxxxxxxxxxxxxxxxxxxx"))
        self.assertTrue(telegram_setup.looks_like_placeholder("123456789"))  # .env.example 的 Chat ID
        self.assertFalse(telegram_setup.looks_like_placeholder("9876543210:AAF-real-token-value"))
        self.assertFalse(telegram_setup.looks_like_placeholder("654321098"))

    def test_placeholder_chat_id_triggers_getupdates_lookup(self) -> None:
        responses = [
            {"ok": True, "result": {"username": "dntfilterbot"}},
            {"ok": True, "result": [{"message": {"chat": {"id": 777, "first_name": "小明"}}}]},
        ]
        with mock.patch.object(telegram_setup, "api_call", side_effect=responses):
            with mock.patch.dict("os.environ", {"TELEGRAM_CHAT_ID": "123456789"}, clear=True):
                with mock.patch.object(telegram_setup.notifier, "send_text", return_value=True) as send:
                    with tempfile.TemporaryDirectory() as tmp:
                        env_path = Path(tmp) / ".env"
                        env_path.write_text("TELEGRAM_CHAT_ID=123456789\n", encoding="utf-8")
                        code = telegram_setup.main(
                            ["--token", "987654:AAF-real", "--env", str(env_path)]
                        )
                        content = env_path.read_text(encoding="utf-8")
        self.assertEqual(code, 0)
        self.assertIn("TELEGRAM_CHAT_ID=777", content)
        send.assert_called_once()


class PickChatsTests(unittest.TestCase):
    """getUpdates 解析的測試。"""

    def test_dedupes_and_keeps_first_seen_order(self) -> None:
        updates = [
            {"message": {"chat": {"id": 111, "first_name": "小明"}}},
            {"message": {"chat": {"id": 111, "first_name": "小明"}}},
            {"channel_post": {"chat": {"id": -222, "title": "我的頻道", "type": "channel"}}},
            {"callback_query": {"id": "no-chat"}},
        ]
        chats = telegram_setup.pick_chats(updates)
        self.assertEqual([c["id"] for c in chats], ["111", "-222"])
        self.assertEqual(chats[0]["label"], "小明")
        self.assertEqual(chats[1]["label"], "我的頻道（頻道）")

    def test_empty_updates_returns_empty_list(self) -> None:
        self.assertEqual(telegram_setup.pick_chats([]), [])


class UpsertEnvTests(unittest.TestCase):
    """寫入 .env 的測試。"""

    def test_updates_existing_keys_and_keeps_comments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text(
                "# 標題\nTELEGRAM_BOT_TOKEN=old\nTELEGRAM_CHAT_ID=123\nOTHER=keep\n",
                encoding="utf-8",
            )
            ok = telegram_setup.upsert_env(
                env_path, {"TELEGRAM_BOT_TOKEN": "new-token", "TELEGRAM_CHAT_ID": "999"}
            )
            self.assertTrue(ok)
            content = env_path.read_text(encoding="utf-8")
            self.assertIn("# 標題", content)
            self.assertIn("TELEGRAM_BOT_TOKEN=new-token", content)
            self.assertIn("TELEGRAM_CHAT_ID=999", content)
            self.assertIn("OTHER=keep", content)
            self.assertEqual(content.count("TELEGRAM_BOT_TOKEN="), 1)

    def test_appends_missing_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            telegram_setup.upsert_env(env_path, {"TELEGRAM_CHAT_ID": "555"})
            self.assertEqual(env_path.read_text(encoding="utf-8"), "TELEGRAM_CHAT_ID=555\n")


class MainFlowTests(unittest.TestCase):
    """命令列流程（API 全部 mock，不連網）的測試。"""

    def test_placeholder_token_exits_with_hint(self) -> None:
        with mock.patch.dict("os.environ", {}, clear=True):
            with tempfile.TemporaryDirectory() as tmp:
                code = telegram_setup.main(["--env", str(Path(tmp) / ".env")])
        self.assertEqual(code, 1)

    def test_invalid_token_exits_one(self) -> None:
        with mock.patch.object(
            telegram_setup, "api_call", return_value={"ok": False, "description": "Unauthorized"}
        ):
            with tempfile.TemporaryDirectory() as tmp:
                code = telegram_setup.main(
                    ["--token", "987654:AAF-real", "--env", str(Path(tmp) / ".env")]
                )
        self.assertEqual(code, 1)

    def test_successful_setup_writes_env_and_sends_test(self) -> None:
        responses = [
            {"ok": True, "result": {"username": "my_screener_bot"}},
            {"ok": True, "result": [{"message": {"chat": {"id": 4242, "first_name": "小明"}}}]},
        ]
        with mock.patch.object(telegram_setup, "api_call", side_effect=responses):
            with mock.patch.object(telegram_setup.notifier, "send_text", return_value=True) as send:
                with tempfile.TemporaryDirectory() as tmp:
                    env_path = Path(tmp) / ".env"
                    code = telegram_setup.main(["--token", "987654:AAF-real", "--env", str(env_path)])
                    content = env_path.read_text(encoding="utf-8")
        self.assertEqual(code, 0)
        self.assertIn("TELEGRAM_BOT_TOKEN=987654:AAF-real", content)
        self.assertIn("TELEGRAM_CHAT_ID=4242", content)
        send.assert_called_once()


class MultiChatSetupTests(unittest.TestCase):
    """多聊天室（--all-chats／逗號分隔 Chat ID）的測試。"""

    RESPONSES = [
        {"ok": True, "result": {"username": "my_screener_bot"}},
        {
            "ok": True,
            "result": [
                {"message": {"chat": {"id": 111, "first_name": "小明"}}},
                {"channel_post": {"chat": {"id": -100222, "title": "選股推播", "type": "channel"}}},
            ],
        },
    ]

    def test_all_chats_writes_every_found_chat(self) -> None:
        with mock.patch.object(telegram_setup, "api_call", side_effect=list(self.RESPONSES)):
            with mock.patch.object(telegram_setup.notifier, "send_text", return_value=True) as send:
                with mock.patch.dict("os.environ", {}, clear=True):
                    with tempfile.TemporaryDirectory() as tmp:
                        env_path = Path(tmp) / ".env"
                        code = telegram_setup.main(
                            ["--token", "987654:AAF-real", "--all-chats", "--env", str(env_path)]
                        )
                        content = env_path.read_text(encoding="utf-8")
        self.assertEqual(code, 0)
        self.assertIn("TELEGRAM_CHAT_ID=111,-100222", content)
        self.assertEqual(send.call_args.kwargs["chat_id"], "111,-100222")

    def test_comma_separated_chat_id_is_written(self) -> None:
        with mock.patch.object(
            telegram_setup, "api_call", return_value={"ok": True, "result": {"username": "b"}}
        ):
            with mock.patch.object(telegram_setup.notifier, "send_text", return_value=True) as send:
                with mock.patch.dict("os.environ", {}, clear=True):
                    with tempfile.TemporaryDirectory() as tmp:
                        env_path = Path(tmp) / ".env"
                        code = telegram_setup.main(
                            [
                                "--token", "987654:AAF-real",
                                "--chat-id", "111,-100222",
                                "--env", str(env_path),
                            ]
                        )
                        content = env_path.read_text(encoding="utf-8")
        self.assertEqual(code, 0)
        self.assertIn("TELEGRAM_CHAT_ID=111,-100222", content)
        self.assertEqual(send.call_args.kwargs["chat_id"], "111,-100222")

    def test_multiple_chats_without_all_chats_exits_with_hint(self) -> None:
        with mock.patch.object(telegram_setup, "api_call", side_effect=list(self.RESPONSES)):
            with mock.patch.dict("os.environ", {}, clear=True):
                with tempfile.TemporaryDirectory() as tmp:
                    env_path = Path(tmp) / ".env"
                    code = telegram_setup.main(["--token", "987654:AAF-real", "--env", str(env_path)])
                    existed = env_path.exists()
        self.assertEqual(code, 1)
        self.assertFalse(existed)


if __name__ == "__main__":
    unittest.main()
