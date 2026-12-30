"""Telegram 推播模組。

依 ``.clinerules/01-project-rules.md`` 的「輸出格式」組訊息：

    【分類標籤】代碼 名稱 | 收盤 X | 漲幅 X% | ADX X
    觸發：條件1 + 條件2 + 條件3
    🎯 7 步檢核：GO（82/100）　← 僅多方訊號（朱家泓 7 步進場檢核）
    🏷️ 候選標籤（若無則不顯示此行）

特性：
- 超過 4096 字元自動分段（優先依「每檔區塊」切分，不切斷單檔資訊）。
- 發送失敗只記 log、不中斷主程式，並自動重試。
- 憑證只從環境變數讀取（``TELEGRAM_BOT_TOKEN``、``TELEGRAM_CHAT_ID``）；
  ``TELEGRAM_CHAT_ID`` 可用逗號分隔多個聊天室（例如自己私訊＋分享頻道），會逐一發送。

命令列測試：
    python notifier.py --test          # 發送一則測試訊息
    python notifier.py --text "訊息"   # 發送指定文字
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Sequence

import requests

if TYPE_CHECKING:  # 避免與 screener.py 循環匯入
    from screener import Signal

logger = logging.getLogger(__name__)

#: Telegram Bot API 端點（免費）
TELEGRAM_API_TEMPLATE = "https://api.telegram.org/bot{token}/sendMessage"
#: Telegram 單則訊息長度上限
MAX_MESSAGE_LEN = 4096
#: 發送失敗的重試次數
MAX_RETRIES = 2
#: 市場代碼 → 推播標題使用的名稱（不從 screener 匯入，避免循環匯入）
TITLE_LABELS: dict[str, str] = {"TW": "TW stock screener", "US": "US stock screener"}
#: 測試訊息文字（notifier.py 與 telegram_setup.py 共用）
TEST_MESSAGE: str = "✅ 測試訊息：Telegram 推播設定成功（TW stock / US stock screener）"
#: 六大分類顯示順序（與 ``screener.CATEGORIES`` 相同；不從 screener 匯入，避免循環匯入）
CATEGORY_ORDER: tuple[str, ...] = ("多頭排列", "低檔起漲", "回後買上漲", "空頭排列", "月線壓力", "高檔起跌")
#: 候選標籤顯示順序（與 ``screener.TAG_*`` 相同；精簡版會各自獨立成一區）
TAG_ORDER: tuple[str, ...] = ("隔日沖候選", "當沖候選（做多）", "當沖候選（做空）")
#: 個股期貨（期交所股票期貨標的）的標記文字
FUTURES_MARK = "📜期貨"
#: 精簡版推播的預設每類筆數（``settings.yaml`` 的 ``push.per_category`` 未設定時使用）
DEFAULT_PER_CATEGORY: int = 5
#: 推播顯示風格：``compact`` = 一檔一行＋分類分區；``full`` = 完整版（含觸發條件）
STYLE_COMPACT: str = "compact"
STYLE_FULL: str = "full"


def load_dotenv(path: str | Path = ".env") -> None:
    """極簡 ``.env`` 讀取器（不覆蓋已存在的環境變數）。

    GitHub Actions 會直接注入 secrets，本機執行時則可用 ``.env`` 檔。

    Args:
        path: ``.env`` 檔案路徑。
    """
    env_path = Path(path)
    if not env_path.exists():
        return
    try:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value
    except Exception as exc:
        logger.warning("讀取 .env 失敗：%s", exc)


def format_signal(signal: "Signal") -> str:
    """把單一 Signal 轉成規則定義的推播區塊（最多四行）。

    多方訊號會多一行「🎯 7 步檢核」（朱家泓 7 步進場檢核的決策與評分），
    空方訊號不適用該流程，因此不顯示此行。

    Args:
        signal: 選股結果。

    Returns:
        繁體中文訊息文字（不含結尾換行）。
    """
    lines = [
        f"【{signal.category}】{signal.symbol} {signal.name} | 收盤 {signal.close:.2f} "
        f"| 漲幅 {signal.change_pct:+.2f}% | ADX {signal.adx:.1f}",
        f"觸發：{' + '.join(signal.triggers)}",
    ]
    if signal.pipeline_decision:
        lines.append(
            f"🎯 7 步檢核：{signal.pipeline_decision}（{signal.pipeline_score}/100）"
        )
    if signal.tags:
        lines.append(f"🏷️ 候選標籤：{'、'.join(signal.tags)}")
    if getattr(signal, "has_futures", False):
        lines.append(f"{FUTURES_MARK}：有（期交所股票期貨標的）")
    return "\n".join(lines)


def format_signal_compact(signal: "Signal", rank: int = 0, with_category: bool = False) -> str:
    """把單一 Signal 轉成精簡版的一行文字（不含觸發條件、收盤價、漲幅與 ADX）。

    只留「代碼 名稱」＋🎯分數（多方）＋📜期貨標記，讓 Telegram 訊息最短。

    Args:
        signal: 選股結果。
        rank: 在該區塊中的名次（1 起算；0 代表不顯示名次）。
        with_category: 是否在代碼前加上【分類】（候選標籤區塊需要，分類區塊不需要）。

    Returns:
        例如 ``1. 2330.TW 台積電 🎯GO 82``（空方沒有 7 步分數，只有 ``1. 2330.TW 台積電``）；
        ``with_category=True`` 時為 ``1. 【多頭排列】2330.TW 台積電 …``。
    """
    prefix = f"{rank}. " if rank else ""
    category = f"【{signal.category}】" if with_category else ""
    parts = [f"{prefix}{category}{signal.symbol} {signal.name}"]
    if signal.pipeline_decision:
        parts.append(f"🎯{signal.pipeline_decision} {signal.pipeline_score}")
    if getattr(signal, "has_futures", False):
        parts.append(FUTURES_MARK)
    return " ".join(parts)


def sort_for_push(signals: Sequence["Signal"]) -> list["Signal"]:
    """精簡版推播在單一分類內的排序：多方依 7 步分數、空方依 ADX，皆由高到低。

    分數相同（或空方沒有分數）時，以漲跌幅絕對值較大者優先。

    Args:
        signals: 同一分類的訊號清單。

    Returns:
        排序後的新清單。
    """
    def key(item: "Signal") -> tuple[int, float]:
        strength = item.pipeline_score if item.direction == "多方" else item.adx
        return (-int(strength or 0), -abs(item.change_pct))

    return sorted(signals, key=key)


def format_signals_compact(
    signals: Sequence["Signal"],
    market: str,
    trading_date: str | None = None,
    total: int | None = None,
    per_category: int = DEFAULT_PER_CATEGORY,
    show_empty: bool = False,
    show_tags: bool = True,
    show_futures: bool = True,
) -> str:
    """精簡版推播：一檔一行，六大分類各自一區，候選標籤與個股期貨再各自獨立一區。

    Args:
        signals: 要列出的選股結果（不需先截取，本函式會依分類／標籤各自排序與截取）。
        market: ``TW`` 或 ``US``。
        trading_date: 交易日字串，None 代表使用今天。
        total: 截取前的總筆數（僅用於標頭統計）。
        per_category: 每個分類（與每個候選標籤／個股期貨區）最多列幾筆；0 或負數代表不限制。
        show_empty: 沒有訊號的分類是否也列出「無符合個股」。
        show_tags: 是否在分類區塊之後，為每個候選標籤（隔日沖／當沖）各列一區。
        show_futures: 是否在最後為「有個股期貨」的個股另列一區（台股才有資料）。

    Returns:
        完整訊息文字；沒有訊號時回傳「今日無符合條件的個股」。
    """
    key = str(market).strip().upper()
    label = TITLE_LABELS.get(key, f"{key} stock screener")
    date_text = trading_date or datetime.now().strftime("%Y-%m-%d")
    title = f"📊 {label}｜{date_text}"

    if not signals:
        return f"{title}\n今日無符合條件的個股。"

    total_count = max(int(total or 0), len(signals))
    bull = sum(1 for signal in signals if signal.direction == "多方")
    bear = len(signals) - bull
    limit = max(int(per_category or 0), 0)

    header_lines = [title, f"符合 {total_count} 檔（多方 {bull}｜空方 {bear}）"]
    if limit:
        header_lines.append(f"每類最多列 {limit} 筆")
    blocks = ["\n".join(header_lines)]

    grouped: dict[str, list["Signal"]] = {}
    for signal in signals:
        grouped.setdefault(signal.category, []).append(signal)
    ordered = list(CATEGORY_ORDER) + [name for name in grouped if name not in CATEGORY_ORDER]

    for category in ordered:
        items = grouped.get(category, [])
        if not items:
            if show_empty:
                blocks.append(f"・{category}（0 檔）\n無符合個股")
            continue
        icon = "🟢" if items[0].direction == "多方" else "🔴"
        ranked = sort_for_push(items)
        shown = ranked[:limit] if limit else ranked
        count_text = f"{len(items)} 檔" if len(shown) == len(items) else f"{len(items)} 檔，列前 {len(shown)}"
        lines = [f"{icon} {category}（{count_text}）"]
        lines.extend(format_signal_compact(signal, index) for index, signal in enumerate(shown, 1))
        blocks.append("\n".join(lines))

    if show_tags:
        tagged: dict[str, list["Signal"]] = {}
        for signal in signals:
            for tag in signal.tags or []:
                tagged.setdefault(tag, []).append(signal)
        tag_names = list(TAG_ORDER) + [name for name in tagged if name not in TAG_ORDER]
        for tag in tag_names:
            items = tagged.get(tag, [])
            if not items:
                continue
            ranked = sort_for_push(items)
            shown = ranked[:limit] if limit else ranked
            count_text = f"{len(items)} 檔" if len(shown) == len(items) else f"{len(items)} 檔，列前 {len(shown)}"
            lines = [f"⚡ {tag}（{count_text}）"]
            lines.extend(
                format_signal_compact(signal, index, with_category=True)
                for index, signal in enumerate(shown, 1)
            )
            blocks.append("\n".join(lines))

    if show_futures:
        futures = [signal for signal in signals if getattr(signal, "has_futures", False)]
        if futures:
            ranked = sort_for_push(futures)
            shown = ranked[:limit] if limit else ranked
            count_text = f"{len(futures)} 檔" if len(shown) == len(futures) else f"{len(futures)} 檔，列前 {len(shown)}"
            lines = [f"{FUTURES_MARK} 有個股期貨（{count_text}）"]
            lines.extend(
                format_signal_compact(signal, index, with_category=True)
                for index, signal in enumerate(shown, 1)
            )
            blocks.append("\n".join(lines))

    return "\n\n".join(blocks)


def format_signals(
    signals: Sequence["Signal"],
    market: str,
    trading_date: str | None = None,
    total: int | None = None,
    style: str = STYLE_FULL,
    per_category: int = DEFAULT_PER_CATEGORY,
    show_empty: bool = False,
    show_tags: bool = True,
    show_futures: bool = True,
) -> str:
    """把一個市場的選股結果組成完整推播訊息。

    Args:
        signals: 要列出的選股結果清單（已排序，可能已被 ``top_n`` 截取）。
        market: ``TW`` 或 ``US``。
        trading_date: 交易日字串，None 代表使用今天。
        total: 截取前的總筆數（大於 ``len(signals)`` 時訊息會註明僅列出前幾筆）。
        style: ``compact`` = 精簡版（一檔一行、分類分區）；``full`` = 完整版（含觸發條件）。
        per_category: 精簡版每個分類最多列幾筆（僅 ``style="compact"`` 使用）。
        show_empty: 精簡版是否列出沒有訊號的分類。
        show_tags: 精簡版是否為候選標籤（隔日沖／當沖）各自列一區。
        show_futures: 精簡版是否為有個股期貨的個股另列一區。

    Returns:
        完整訊息文字；沒有訊號時回傳「今日無符合條件的個股」。
    """
    if str(style).strip().lower() == STYLE_COMPACT:
        return format_signals_compact(
            signals,
            market,
            trading_date,
            total=total,
            per_category=per_category,
            show_empty=show_empty,
            show_tags=show_tags,
            show_futures=show_futures,
        )

    key = str(market).strip().upper()
    label = TITLE_LABELS.get(key, f"{key} stock screener")
    date_text = trading_date or datetime.now().strftime("%Y-%m-%d")
    title = f"📊 {label}｜{date_text}"

    if not signals:
        return f"{title}\n今日無符合條件的個股。"

    total_count = max(int(total or 0), len(signals))
    bull = sum(1 for signal in signals if signal.direction == "多方")
    bear = len(signals) - bull
    if total_count > len(signals):
        header = (
            f"{title}\n符合條件 {total_count} 檔"
            f"\n以下列出排序前 {len(signals)} 筆（多方 {bull}｜空方 {bear}）"
        )
    else:
        header = f"{title}\n符合條件 {total_count} 檔（多方 {bull}｜空方 {bear}）"
    blocks = [header]
    blocks.extend(format_signal(signal) for signal in signals)
    return "\n\n".join(blocks)


def split_message(text: str, limit: int = MAX_MESSAGE_LEN) -> list[str]:
    """把過長的訊息切成多段，優先依「每檔區塊」切分。

    Args:
        text: 完整訊息文字。
        limit: 單段長度上限（Telegram 為 4096 字元）。

    Returns:
        分段後的訊息清單。
    """
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    current = ""
    for block in text.split("\n\n"):
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
        while len(block) > limit:  # 單一區塊本身就超過上限時硬切
            chunks.append(block[:limit])
            block = block[limit:]
        current = block
    if current:
        chunks.append(current)
    return chunks


def get_credentials(token: str | None = None, chat_id: str | None = None) -> tuple[str, str]:
    """取得 Telegram 憑證（參數優先，其次環境變數）。

    Args:
        token: Bot Token。
        chat_id: 接收訊息的 Chat ID（可為逗號分隔的多個 ID）。

    Returns:
        ``(token, chat_id)``，缺少時為空字串。
    """
    return (
        str(token or os.environ.get("TELEGRAM_BOT_TOKEN", "")).strip(),
        str(chat_id or os.environ.get("TELEGRAM_CHAT_ID", "")).strip(),
    )


def parse_chat_ids(value: str | None) -> list[str]:
    """把 ``TELEGRAM_CHAT_ID``（可含多個聊天室）拆成清單。

    支援逗號、分號、頓號、空白與換行等分隔；重複的 ID 只保留第一個。

    Args:
        value: 原始字串，例如 ``"1027123456,-1001234567890"``。

    Returns:
        去重後、保留原順序的 Chat ID 清單；空字串回傳空清單。
    """
    raw = str(value or "")
    for separator in (",", "，", ";", "；", "、", "\n", "\r", "\t"):
        raw = raw.replace(separator, " ")
    ids: list[str] = []
    for part in raw.split():
        token = part.strip()
        if token and token not in ids:
            ids.append(token)
    return ids


def mask_chat_id(chat_id: str) -> str:
    """把 Chat ID 遮罩成適合放進 log 的短字串。

    Args:
        chat_id: 原始 Chat ID。

    Returns:
        例如 ``-1001234567890`` → ``-100…890``；太短的字串原樣回傳。
    """
    text = str(chat_id or "").strip()
    if len(text) <= 8:
        return text
    return f"{text[:4]}…{text[-3:]}"


def send_text(
    text: str,
    token: str | None = None,
    chat_id: str | None = None,
    retries: int = MAX_RETRIES,
) -> bool:
    """發送文字訊息到 Telegram，自動分段與重試。

    ``chat_id`` 可同時帶多個聊天室（以逗號分隔，例如 ``"1027xxxx,-100xxxxxxxxxx"``），
    會把同一份訊息逐一送給每個聊天室；其中一個失敗只記 log，不影響其他聊天室。

    Args:
        text: 要發送的文字。
        token: Bot Token，None 代表讀取環境變數。
        chat_id: Chat ID（可為逗號分隔的多個 ID），None 代表讀取環境變數。
        retries: 每段訊息的失敗重試次數。

    Returns:
        所有聊天室、所有段落都成功發送時為 True；憑證缺失或任一發送失敗為 False。
    """
    bot_token, chat_id_value = get_credentials(token, chat_id)
    chat_ids = parse_chat_ids(chat_id_value)
    if not bot_token or not chat_ids:
        logger.error("缺少 TELEGRAM_BOT_TOKEN 或 TELEGRAM_CHAT_ID，略過推播")
        return False

    url = TELEGRAM_API_TEMPLATE.format(token=bot_token)
    chunks = split_message(text)
    failed: list[str] = []

    for target in chat_ids:
        target_ok = True
        for index, chunk in enumerate(chunks, start=1):
            payload: dict[str, Any] = {
                "chat_id": target,
                "text": chunk,
                "disable_web_page_preview": True,
            }
            sent = False
            for attempt in range(retries + 1):
                try:
                    response = requests.post(url, json=payload, timeout=20)
                    body: dict[str, Any] = {}
                    try:
                        body = response.json()
                    except ValueError:
                        body = {}
                    if response.status_code == 200 and body.get("ok"):
                        sent = True
                        break
                    logger.error(
                        "Telegram 推播失敗（%s 第 %d 段，HTTP %s）：%s",
                        mask_chat_id(target),
                        index,
                        response.status_code,
                        str(body or response.text)[:200],
                    )
                except requests.RequestException as exc:
                    logger.error(
                        "Telegram 推播例外（%s 第 %d 段，第 %d 次）：%s",
                        mask_chat_id(target),
                        index,
                        attempt + 1,
                        exc,
                    )
                except Exception as exc:  # 非預期錯誤也不中斷主程式
                    logger.error(
                        "Telegram 推播未預期錯誤（%s 第 %d 段）：%s",
                        mask_chat_id(target),
                        index,
                        exc,
                    )
                if attempt < retries:
                    time.sleep(1.5 * (attempt + 1))
            if not sent:
                target_ok = False
            time.sleep(0.8)  # 避免觸發 Telegram 的每秒發送限制
        if not target_ok:
            failed.append(mask_chat_id(target))

    if failed:
        logger.error("Telegram 推播失敗的聊天室：%s", "、".join(failed))
        return False
    if len(chat_ids) > 1:
        logger.info("Telegram 推播成功（%d 個聊天室）", len(chat_ids))
    else:
        logger.info("Telegram 推播成功")
    return True


def push_signals(
    signals: Sequence["Signal"],
    market: str,
    trading_date: str | None = None,
    token: str | None = None,
    chat_id: str | None = None,
    total: int | None = None,
    style: str = STYLE_FULL,
    per_category: int = DEFAULT_PER_CATEGORY,
    show_empty: bool = False,
    show_tags: bool = True,
    show_futures: bool = True,
) -> bool:
    """組出推播訊息並發送（任何錯誤都只記 log，不中斷主程式）。

    Args:
        signals: 要列出的選股結果清單（可能已被 ``top_n`` 截取）。
        market: ``TW`` 或 ``US``。
        trading_date: 交易日字串，None 代表今天。
        token: Bot Token，None 代表讀取環境變數。
        chat_id: Chat ID（可為逗號分隔的多個 ID），None 代表讀取環境變數。
        total: 截取前的總筆數。
        style: ``compact``（精簡版）或 ``full``（完整版）。
        per_category: 精簡版每個分類最多列幾筆。
        show_empty: 精簡版是否列出沒有訊號的分類。
        show_tags: 精簡版是否為候選標籤各自列一區。
        show_futures: 精簡版是否為有個股期貨的個股另列一區。

    Returns:
        發送成功為 True。
    """
    try:
        text = format_signals(
            signals,
            market,
            trading_date,
            total=total,
            style=style,
            per_category=per_category,
            show_empty=show_empty,
            show_tags=show_tags,
            show_futures=show_futures,
        )
        return send_text(text, token=token, chat_id=chat_id)
    except Exception as exc:
        logger.error("推播訊息組成或發送失敗：%s", exc)
        return False


def main(argv: Sequence[str] | None = None) -> int:
    """命令列入口：發送測試訊息或指定文字。

    Args:
        argv: 參數清單，None 代表讀取 ``sys.argv``。

    Returns:
        成功為 0、失敗為 1。
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s：%(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )
    parser = argparse.ArgumentParser(prog="notifier.py", description="Telegram 推播測試工具")
    parser.add_argument("--test", action="store_true", help="發送一則測試訊息")
    parser.add_argument("--text", default="", help="要發送的指定文字")
    args = parser.parse_args(argv)

    load_dotenv()
    text = args.text.strip()
    if not text:
        if not args.test:
            parser.error("請使用 --test 或 --text 指定要發送的內容")
        text = TEST_MESSAGE

    return 0 if send_text(text) else 1


if __name__ == "__main__":
    raise SystemExit(main())
