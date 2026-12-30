"""Telegram 推播設定助手（TW stock / US stock screener）。

一次做完「驗證 Token → 找出 Chat ID → 寫入 .env → 發送測試訊息」四件事：

    python telegram_setup.py --token 1234567890:AAHxxxxxxxxxxxxxxxx   # 最常用
    python telegram_setup.py --token ... --chat-id 123456789          # 想自己指定 Chat ID
    python telegram_setup.py --token ... --all-chats                  # 自動偵測到的聊天室全部寫入（逗號分隔）
    python telegram_setup.py                                          # 用 .env 現有設定重驗一次

取得 Token：Telegram 搜尋 ``@BotFather`` → ``/newbot`` → 取得 ``1234567890:AAH...``。
取得 Chat ID：用手機／電腦 Telegram 對你的 Bot 說一句話（例如 ``hi``），
本程式會自動呼叫 ``getUpdates`` 找出該聊天室。

想同時推給「自己私訊＋分享用的頻道／群組」：先把 Bot 加入頻道（設為管理員）或群組，
並在裡面發一則訊息，再執行 ``--all-chats``（或 ``--chat-id "私訊ID,頻道ID"``），
``TELEGRAM_CHAT_ID`` 就會以逗號分隔多個聊天室寫入，推播時兩邊都會收到。
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path
from typing import Any, Sequence

import requests

import notifier

logger = logging.getLogger(__name__)

#: Bot API 端點（method = getMe／getUpdates／sendMessage）
API_TEMPLATE: str = "https://api.telegram.org/bot{token}/{method}"
#: .env 檔案路徑（與 notifier.py 讀的是同一份）
ENV_PATH: Path = Path(__file__).resolve().parent / ".env"
#: 範例值特徵（.env.example 的占位字串，用來提醒使用者尚未替換）
PLACEHOLDER_MARKERS: tuple[str, ...] = ("123456789:AAx", "AAxxxxxxxx", "xxxxx")
#: 範例值本身（例如 .env.example 的 ``TELEGRAM_CHAT_ID=123456789``）
PLACEHOLDER_VALUES: frozenset[str] = frozenset({"123456789", "1234567890", "-123456789"})


def looks_like_placeholder(value: str) -> bool:
    """判斷字串是否仍是範例占位值。

    Args:
        value: 要檢查的 Token 或 Chat ID。

    Returns:
        True 代表看起來還是範例值、不是真的憑證。
    """
    text = str(value or "").strip()
    if not text:
        return True
    if text in PLACEHOLDER_VALUES:
        return True
    return any(marker in text for marker in PLACEHOLDER_MARKERS)


def api_call(token: str, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """呼叫 Telegram Bot API 的 GET 端點。

    Args:
        token: Bot Token。
        method: API 方法名稱（``getMe``／``getUpdates``）。
        params: 查詢參數。

    Returns:
        API 回應的 JSON；發生例外時回傳 ``{"ok": False, "description": "..."}``。
    """
    url = API_TEMPLATE.format(token=token, method=method)
    try:
        response = requests.get(url, params=params or {}, timeout=20)
        body = response.json()
    except Exception as exc:  # 網路錯誤或非 JSON 回應都視為失敗
        logger.warning("呼叫 Telegram API（%s）失敗：%s", method, exc)
        return {"ok": False, "description": str(exc)}
    return body if isinstance(body, dict) else {"ok": False, "description": "回應格式錯誤"}


def describe_chat(chat: dict[str, Any]) -> str:
    """把 getUpdates 的 chat 物件轉成易讀名稱。

    Args:
        chat: Telegram 的 chat 物件。

    Returns:
        例如「陳小明的私人聊天」「@mychannel（頻道）」。
    """
    title = str(chat.get("title") or "").strip()
    if title:
        kind = "頻道" if str(chat.get("type")) == "channel" else "群組"
        return f"{title}（{kind}）"
    full_name = " ".join(
        part for part in (str(chat.get("first_name") or ""), str(chat.get("last_name") or "")) if part
    ).strip()
    username = str(chat.get("username") or "").strip()
    if username:
        return f"@{username}"
    return full_name or "私人聊天"


def pick_chats(updates: Sequence[dict[str, Any]]) -> list[dict[str, str]]:
    """從 getUpdates 回應中整理出「有傳過訊息」的聊天室清單（去重）。

    Args:
        updates: ``getUpdates`` 的 ``result`` 陣列。

    Returns:
        ``[{"id": "123456789", "label": "私人聊天"}...]``，依出現順序、已去重。
    """
    chats: list[dict[str, str]] = []
    seen: set[str] = set()
    for update in updates or []:
        if not isinstance(update, dict):
            continue
        payload: dict[str, Any] | None = None
        for key in ("message", "edited_message", "channel_post", "my_chat_member"):
            candidate = update.get(key)
            if isinstance(candidate, dict) and isinstance(candidate.get("chat"), dict):
                payload = candidate
                break
        if payload is None:
            continue
        chat = payload["chat"]
        chat_id = str(chat.get("id") or "").strip()
        if not chat_id or chat_id in seen:
            continue
        seen.add(chat_id)
        chats.append({"id": chat_id, "label": describe_chat(chat)})
    return chats


def upsert_env(path: Path, values: dict[str, str]) -> bool:
    """把鍵值寫入（或更新）``.env``，其他行與註解原樣保留。

    Args:
        path: ``.env`` 檔案路徑。
        values: 要設定的 ``{鍵: 值}``。

    Returns:
        寫入成功為 True。
    """
    try:
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    except Exception as exc:
        logger.error("讀取 .env 失敗：%s", exc)
        return False

    output: list[str] = []
    replaced: set[str] = set()
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in line:
            key = line.split("=", 1)[0].strip()
            if key in values:
                output.append(f"{key}={values[key]}")
                replaced.add(key)
                continue
        output.append(line)
    for key, value in values.items():
        if key not in replaced:
            output.append(f"{key}={value}")

    try:
        path.write_text("\n".join(output) + "\n", encoding="utf-8")
    except Exception as exc:
        logger.error("寫入 .env 失敗：%s", exc)
        return False
    return True


def main(argv: Sequence[str] | None = None) -> int:
    """命令列入口。

    Args:
        argv: 參數清單，None 代表讀取 ``sys.argv``。

    Returns:
        全部成功為 0，否則為 1。
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s：%(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    parser = argparse.ArgumentParser(
        prog="telegram_setup.py",
        description="Telegram 推播設定助手：驗證 Token、找 Chat ID、寫入 .env、發測試訊息",
    )
    parser.add_argument("--token", default="", help="Bot Token（@BotFather 發的 1234567890:AAH...）")
    parser.add_argument(
        "--chat-id",
        default="",
        help="接收訊息的 Chat ID（多個用逗號分隔；省略＝自動從 getUpdates 找）",
    )
    parser.add_argument(
        "--all-chats",
        action="store_true",
        help="把 getUpdates 找到的聊天室全部寫入（逗號分隔，適合自己私訊＋分享頻道／群組）",
    )
    parser.add_argument("--env", default=str(ENV_PATH), help=".env 檔案路徑（預設專案根目錄的 .env）")
    args = parser.parse_args(argv)

    env_path = Path(args.env)
    notifier.load_dotenv(env_path)
    token = str(args.token or os.environ.get("TELEGRAM_BOT_TOKEN", "")).strip()
    if looks_like_placeholder(token):
        print("❌ 還沒有可用的 Bot Token。")
        print("   1. 打開 Telegram 搜尋 @BotFather → 送出 /newbot → 取得 1234567890:AAH... 這串")
        print("   2. 再執行：python telegram_setup.py --token <你的TOKEN>")
        return 1

    me = api_call(token, "getMe")
    if not me.get("ok"):
        print(f"❌ Token 驗證失敗：{me.get('description')}")
        print("   請確認整串（含冒號前後的數字與英文字母）都複製正確，且沒有多餘空白。")
        return 1
    username = str((me.get("result") or {}).get("username") or "").strip()
    print(f"✅ Token 正確，Bot：@{username}")

    chat_id = str(args.chat_id or "").strip()
    if not chat_id and not args.all_chats:
        existing = str(os.environ.get("TELEGRAM_CHAT_ID", "")).strip()
        if existing and not looks_like_placeholder(existing):
            chat_id = existing
    if not chat_id:
        updates = api_call(token, "getUpdates", {"limit": 100})
        chats = pick_chats(updates.get("result") or [])
        if not chats:
            print("❌ 找不到聊天室：Bot 還沒收到任何訊息。")
            print(f"   私人聊天：在 Telegram 搜尋 @{username} → 按 Start → 傳一句話（例如 hi）")
            print("   群組／頻道：把 Bot 加進去（頻道要設為管理員），再在群組或頻道發一則訊息")
            print("   然後再執行一次本指令。")
            return 1
        joined = ",".join(chat["id"] for chat in chats)
        if len(chats) > 1 and not args.all_chats:
            print("找到多個聊天室，請用 --chat-id 指定（可同時多個）：")
            for chat in chats:
                print(f"   --chat-id {chat['id']}　（{chat['label']}）")
            print(f'   例如自己私訊＋分享頻道全都要：--chat-id "{joined}"')
            print("   或加 --all-chats 直接全部寫入。")
            return 1
        chat_id = joined
        if len(chats) == 1:
            print(f"✅ 找到聊天室：{chats[0]['label']}（{chat_id}）")
        else:
            print(f"✅ 找到 {len(chats)} 個聊天室，全部寫入：")
            for chat in chats:
                print(f"   {chat['id']}（{chat['label']}）")

    if not upsert_env(env_path, {"TELEGRAM_BOT_TOKEN": token, "TELEGRAM_CHAT_ID": chat_id}):
        print("⚠️ 無法寫入 .env，請手動把 TELEGRAM_BOT_TOKEN／TELEGRAM_CHAT_ID 填進去。")
    else:
        print(f"✅ 已寫入 {env_path}")

    if notifier.send_text(notifier.TEST_MESSAGE, token=token, chat_id=chat_id):
        destinations = notifier.parse_chat_ids(chat_id)
        if len(destinations) > 1:
            print(f"✅ 測試訊息已發送到 {len(destinations)} 個聊天室，請打開 Telegram 確認收到：")
        else:
            print("✅ 測試訊息已發送，請打開 Telegram 確認收到：")
        print(f"   {notifier.TEST_MESSAGE}")
        print("下一步：python screener.py --market us --no-push（先看結果）")
        print("　　　　python screener.py --market us（真的推播到 Telegram）")
        return 0

    print("❌ 測試訊息發送失敗，請看上面的錯誤訊息"
          "（常見：chat id 錯誤、Bot 沒被加入頻道／群組、或還沒對 Bot 按 Start）。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
