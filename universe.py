"""掃描候選池（universe）：自動擴充每日掃描範圍。

兩種來源，**價格資料一律仍由** :mod:`fetcher` **（yfinance）取得**：

- **美股**：NASDAQ Trader 公開代號目錄（``nasdaqlisted.txt``／``otherlisted.txt``），
  **只取代號與名稱（完全不含價格資料）**，涵蓋 NYSE／NASDAQ／NYSE American 等
  全市場普通股，自動排除 ETF、權證、單位、權利、特別股、公司債等非普通股。
  另保留 ``yfinance`` 內建 screener（``yf.screen``）熱門股清單當備援
  （``us_source: screeners`` 時改回只用 screener）。
- **台股**：TWSE／TPEx 公開 OpenAPI 的「上市公司基本資料」與「上櫃公司基本資料」，
  **只取公司代號與簡稱（完全不含價格資料）**，再組出 ``.TW``／``.TWO`` 代碼。

兩者都會寫入 ``.cache/universe/<market>.json``（預設快取 24 小時），
任何錯誤都只記 log 並回傳空字典，呼叫端會退回自選股清單，不中斷每日排程。
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

import requests
import yfinance as yf

import fetcher

logger = logging.getLogger(__name__)

#: 候選池快取目錄
UNIVERSE_DIR: Path = fetcher.CACHE_DIR / "universe"
#: 候選池快取有效時數（清單一天更新一次就夠）
CACHE_TTL_HOURS: float = 24.0
#: 公開資料端點逾時秒數
REQUEST_TIMEOUT_SECONDS: float = 30.0
#: TWSE 上市公司基本資料（只含代號與名稱，不含價格）
TWSE_LISTED_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap03_L"
#: TPEx 上櫃公司基本資料（只含代號與名稱，不含價格）
TPEX_OTC_URL = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O"
#: 期交所「股票期貨/股票選擇權 交易標的」頁面（HTML 表格，含證券代號與是否為股票期貨標的）
TW_FUTURES_URL = "https://www.taifex.com.tw/cht/2/stockLists"
#: 個股期貨標的清單的快取鍵（``.cache/universe/tw_futures.json``）
TW_FUTURES_CACHE_KEY = "tw_futures"
#: 美股預設使用的 yfinance screener
US_SCREENERS: tuple[str, ...] = (
    "most_actives",
    "day_gainers",
    "growth_technology_stocks",
    "undervalued_large_caps",
    "small_cap_gainers",
)
#: 每個美股 screener 取幾檔（Yahoo 端上限約 250）
US_SCREEN_COUNT: int = 250
#: 美股全市場代號目錄：NASDAQ 上市（只含代號與名稱，不含價格）
US_NASDAQ_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/symdir/nasdaqlisted.txt"
#: 美股全市場代號目錄：其他交易所（NYSE／NYSE American／Arca／BZX 等，只含代號與名稱）
US_OTHER_LISTED_URL = "https://www.nasdaqtrader.com/dynamic/symdir/otherlisted.txt"
#: 美股全市場代號清單的快取鍵（``.cache/universe/us_all.json``）
US_ALL_CACHE_KEY = "us_all"
#: 美股候選池來源下拉選項：``all``＝全市場代號目錄、``screeners``＝yfinance 熱門 screener
US_SOURCE_ALL = "all"
US_SOURCE_SCREENERS = "screeners"
US_SOURCES: tuple[str, ...] = (US_SOURCE_ALL, US_SOURCE_SCREENERS)
#: 美股候選池預設來源（全市場，不再只掃熱門股）
US_SOURCE: str = US_SOURCE_ALL
#: 美股非普通股名稱關鍵字（權證、單位、權利、特別股、公司債、ETF／封閉型基金…）
US_EXCLUDED_NAME_PATTERN = re.compile(
    r"(warrant|\brights?\b|\bunits?\b|preferred|%|\bnotes?\b|\bbonds?\b|"
    r"subordinat|senior\s+(?:notes?|secured|unsecured|debt|bonds?|debentures?)|"
    r"debenture|\bETNs?\b|exchange[- ]traded|closed[- ]end|\bfunds?\b|"
    r"contingent value|when[- ]issued|synthetic\s+fixed[- ]income|structured\s+repackaged|"
    r"\bstrats\b|\bcertificates?\b)",
    re.I,
)
#: 美國存託憑證（ADR／ADS）是普通股的一種，要保留（不能因含 depositary shares 被排除）
US_ADR_PATTERN = re.compile(r"american deposi(?:tary|tory) shares?", re.I)
#: 名稱裡的 ADR／ADS 尾巴（含後面的「each representing …」說明）
US_ADR_TAIL_PATTERN = re.compile(r"american\s+deposi(?:tary|tory)\b.*$", re.I)
#: 美股名稱尾巴（「- Common Stock」「Class A Ordinary Shares」等）清理用
US_NAME_TAIL_PATTERN = re.compile(
    r"(?:\s*-\s*|\s+)(?:class\s+[a-z]\s+)?(?:common\s+(?:stock|shares?)|ordinary\s+shares?|"
    r"shares?|stock|american\s+deposi(?:tary|tory)\s+shares?|ads|adss|"
    r"new\s+york\s+registry\s+shares|registered\s+shares|limited\s+voting\s+shares?|"
    r"shares\s+of\s+beneficial\s+(?:interest|ownership)|capital\s+stock|"
    r"class\s+[a-z]\s+(?:shares?|common|capital\s+stock))(?:\s+new)?\s*$",
    re.I,
)
#: 美股名稱裡的「, $0.0001 par value」「, no par value」尾巴
US_NAME_PAR_VALUE_PATTERN = re.compile(
    r",?\s*(?:no|\$\s?[\d.]+|\d[\d.]*)\s+par\s+value.*$", re.I
)
#: 美股名稱裡的「Class A」單獨尾巴（「Common Stock Class A」）
US_NAME_CLASS_PATTERN = re.compile(r"\s+class\s+[a-z]\.?$", re.I)
#: 美股名稱裡的「Sponsored ADR representing 10」尾巴
US_NAME_ADR_WORD_PATTERN = re.compile(
    r"\s+(?:sponsored\s+)?(?:ADR|ADS|ADSs?)\.?(?:\s+representing\b.*)?$", re.I
)
#: 美股名稱括號補充說明（「(Each representing 1 Common Share)」等）
US_NAME_PAREN_PATTERN = re.compile(r"\s*\([^)]*\)\s*")
#: 台股預設抓哪些市場
TW_MARKETS: tuple[str, ...] = ("listed", "otc")
#: 台股股票代號（4 碼數字，ETF 為 6 碼含英文字母，會被排除）
TW_CODE_PATTERN = re.compile(r"^\d{4}$")
#: 美股代碼（允許 BRK-B 這類寫法）
US_SYMBOL_PATTERN = re.compile(r"^[A-Z][A-Z0-9.\-]{0,6}$")
#: 請求公開資料端點時使用的 User-Agent
REQUEST_HEADERS: dict[str, str] = {
    "User-Agent": "Mozilla/5.0 (compatible; stock-scanner/1.0)",
    "Accept": "application/json",
}
#: 抓 HTML 頁面（期交所標的清單）時使用的標頭
HTML_HEADERS: dict[str, str] = {
    "User-Agent": "Mozilla/5.0 (compatible; stock-scanner/1.0)",
    "Accept": "text/html,application/xhtml+xml",
}
#: 抓純文字清單（NASDAQ Trader 代號目錄）時使用的標頭
TEXT_HEADERS: dict[str, str] = {
    "User-Agent": "Mozilla/5.0 (compatible; stock-scanner/1.0)",
    "Accept": "text/plain,*/*",
}
#: 期交所表格的列與儲存格樣式
_TABLE_ROW_PATTERN = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S | re.I)
_TABLE_CELL_PATTERN = re.compile(r"<td[^>]*>(.*?)</td>", re.S | re.I)
_HTML_TAG_PATTERN = re.compile(r"<[^>]+>")


# ---------------------------------------------------------------------------
# 快取
# ---------------------------------------------------------------------------


def _cache_path(market: str) -> Path:
    """取得候選池快取檔路徑。

    Args:
        market: ``TW`` 或 ``US``。

    Returns:
        快取檔案的完整路徑。
    """
    return UNIVERSE_DIR / f"{str(market).strip().lower()}.json"


def load_cache(market: str, ttl_hours: float = CACHE_TTL_HOURS) -> dict[str, str] | None:
    """讀取候選池快取。

    Args:
        market: ``TW`` 或 ``US``。
        ttl_hours: 快取有效時數。

    Returns:
        仍在有效期內的 ``{代碼: 名稱}``；沒有快取或已過期時回傳 None。
    """
    path = _cache_path(market)
    try:
        if not path.exists():
            return None
        age_hours = (time.time() - path.stat().st_mtime) / 3600.0
        if age_hours > ttl_hours:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # 快取壞掉就當作沒有快取
        logger.warning("讀取候選池快取失敗：%s", exc)
        return None
    if not isinstance(data, dict):
        return None
    return {str(key): str(value) for key, value in data.items() if key}


def _resolve_cache_key(market: str) -> str:
    """把市場代碼轉成實際使用的快取鍵。

    美股全市場清單的快取鍵是 ``us_all``（``us`` 是 yfinance screener 的清單）；
    全市場快取存在時優先回報它，沒有時才退回 ``us``。

    Args:
        market: ``TW`` 或 ``US``。

    Returns:
        實際的快取鍵。
    """
    key = str(market).strip().lower()
    if key == "us":
        if _cache_path(US_ALL_CACHE_KEY).exists() or not _cache_path("us").exists():
            return US_ALL_CACHE_KEY
    return key


def cache_status(market: str, ttl_hours: float = CACHE_TTL_HOURS) -> dict[str, Any] | None:
    """回傳候選池快取摘要（供 UI 與 log 顯示「目前幾檔、何時更新」）。

    只看快取檔本身，不會觸發網路下載。

    Args:
        market: ``TW`` 或 ``US``。
        ttl_hours: 快取有效時數（用來判斷是否已過期）。

    Returns:
        ``{"count": 檔數, "updated": "YYYY-MM-DD HH:MM", "stale": 是否已過期}``；
        沒有快取檔或讀取失敗時回傳 None。
    """
    path = _cache_path(_resolve_cache_key(market))
    try:
        if not path.exists():
            return None
        mtime = path.stat().st_mtime
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # 快取壞掉就當作沒有快取
        logger.warning("讀取候選池快取摘要失敗：%s", exc)
        return None
    count = len(data) if isinstance(data, dict) else 0
    if not count:
        return None
    age_hours = (time.time() - mtime) / 3600.0
    return {
        "count": count,
        "updated": datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M"),
        "stale": age_hours > ttl_hours,
    }


def save_cache(market: str, items: dict[str, str]) -> bool:
    """寫入候選池快取（失敗僅記 log）。

    Args:
        market: ``TW`` 或 ``US``。
        items: ``{代碼: 名稱}``。

    Returns:
        寫入成功為 True。
    """
    if not items:
        return False
    try:
        UNIVERSE_DIR.mkdir(parents=True, exist_ok=True)
        _cache_path(market).write_text(
            json.dumps(items, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        return True
    except Exception as exc:
        logger.warning("寫入候選池快取失敗：%s", exc)
        return False


# ---------------------------------------------------------------------------
# 解析（純函式，可單元測試）
# ---------------------------------------------------------------------------


def parse_tw_listed(rows: Iterable[dict[str, Any]]) -> dict[str, str]:
    """解析 TWSE「上市公司基本資料」。

    Args:
        rows: OpenAPI 回傳的列（每列含 ``公司代號`` 與 ``公司簡稱``）。

    Returns:
        ``{代號.TW: 簡稱}``，只保留 4 碼股票代號。
    """
    result: dict[str, str] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        code = str(row.get("公司代號", "")).strip()
        if not TW_CODE_PATTERN.match(code):
            continue
        name = str(row.get("公司簡稱", "")).strip() or code
        result[f"{code}.TW"] = name
    return result


def parse_tw_otc(rows: Iterable[dict[str, Any]]) -> dict[str, str]:
    """解析 TPEx「上櫃公司基本資料」。

    Args:
        rows: OpenAPI 回傳的列（每列含 ``SecuritiesCompanyCode`` 與 ``CompanyAbbreviation``）。

    Returns:
        ``{代號.TWO: 簡稱}``，只保留 4 碼股票代號。
    """
    result: dict[str, str] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        code = str(row.get("SecuritiesCompanyCode", "")).strip()
        if not TW_CODE_PATTERN.match(code):
            continue
        name = str(row.get("CompanyAbbreviation", "")).strip() or str(
            row.get("CompanyName", "")
        ).strip() or code
        result[f"{code}.TWO"] = name
    return result


def parse_us_quotes(quotes: Iterable[dict[str, Any]]) -> dict[str, str]:
    """解析 ``yf.screen`` 回傳的 quotes。

    Args:
        quotes: ``screen`` 結果的 ``quotes`` 清單。

    Returns:
        ``{代碼: 名稱}``，只保留 ``quoteType == "EQUITY"`` 且代碼格式合理的標的。
    """
    result: dict[str, str] = {}
    for quote in quotes or []:
        if not isinstance(quote, dict):
            continue
        symbol = str(quote.get("symbol", "")).strip().upper()
        if not US_SYMBOL_PATTERN.match(symbol):
            continue
        quote_type = str(quote.get("quoteType", "EQUITY")).strip().upper()
        if quote_type != "EQUITY":
            continue
        name = str(quote.get("shortName") or quote.get("longName") or "").strip() or symbol
        result.setdefault(symbol, name)
    return result


def clean_us_name(name: str) -> str:
    """把美股代號目錄的名稱清乾淨（只影響顯示，不改代號）。

    例：``"Apple Inc. - Common Stock"`` → ``"Apple Inc."``、
    ``"Alphabet Inc. - Class C Capital Stock"`` → ``"Alphabet Inc."``、
    ``"Ambev S.A. American Depositary Shares (Each representing 1 Common Share)"``
    → ``"Ambev S.A."``；沒有可清理的尾巴時原樣保留。

    Args:
        name: 代號目錄的原始證券名稱。

    Returns:
        清理後的名稱；原始名稱為空時回傳空字串。
    """
    text = re.sub(r"\s+", " ", str(name or "")).strip()
    if not text:
        return ""
    text = US_NAME_PAREN_PATTERN.sub(" ", text).strip()
    if " - " in text:  # NASDAQ 格式：「公司名 - 證券類別」
        text = text.rsplit(" - ", 1)[0].strip()
    adr = US_ADR_TAIL_PATTERN.search(text)
    if adr and adr.start() > 0:  # 切掉「American Depositary Shares each representing …」
        text = text[: adr.start()].strip(" -,;")
    text = US_NAME_ADR_WORD_PATTERN.sub("", text).strip(" -,;")
    text = re.sub(r"\s+representing\b.*$", "", text, flags=re.I).strip(" -,;")
    text = US_NAME_PAR_VALUE_PATTERN.sub("", text).strip(" -,;")
    for _ in range(3):  # 有些名稱尾巴會疊兩層（Class A Common Stock）
        cleaned = US_NAME_TAIL_PATTERN.sub("", text).strip(" -,;")
        if cleaned == text:
            break
        text = cleaned
    text = US_NAME_CLASS_PATTERN.sub("", text).strip(" -,;")
    text = US_NAME_TAIL_PATTERN.sub("", text).strip(" -,;")
    return text.strip(" -,;") or str(name).strip()


def _parse_directory_rows(text: str) -> list[dict[str, str]]:
    """解析 NASDAQ Trader 代號目錄（``|`` 分隔、首列為表頭、末列為建立時間）。

    Args:
        text: 目錄檔全文。

    Returns:
        每列一個 dict（鍵為表頭欄位名稱、值已去除前後空白）。
    """
    lines = str(text or "").splitlines()
    if not lines:
        return []
    header = [cell.strip() for cell in lines[0].split("|")]
    if "Security Name" not in header:
        return []
    rows: list[dict[str, str]] = []
    for line in lines[1:]:
        if not line.strip() or line.startswith("File Creation Time"):
            continue
        cells = line.split("|")
        if len(cells) < len(header):
            cells = cells + [""] * (len(header) - len(cells))
        rows.append({header[index]: cells[index].strip() for index in range(len(header))})
    return rows


def parse_us_symbol_directory(text: str) -> dict[str, str]:
    """解析 NASDAQ Trader 的美股代號目錄（``nasdaqlisted.txt``／``otherlisted.txt``）。

    只取代號與名稱，**完全不含價格資料**；排除 ETF、測試代碼與非普通股
    （權證／單位／權利／特別股／公司債／封閉型基金…），並把 NYSE 類別股寫法
    （``BRK.B``）轉成 yfinance 使用的 ``BRK-B``。

    Args:
        text: 目錄檔全文（兩種格式靠表頭自動辨識）。

    Returns:
        ``{代碼: 名稱}``；空白或格式不符時回傳空字典。
    """
    result: dict[str, str] = {}
    for row in _parse_directory_rows(text):
        symbol = str(row.get("Symbol") or row.get("ACT Symbol") or "").strip().upper()
        if not symbol or "$" in symbol:  # 含 $ 為特別股／債券等非普通股代碼
            continue
        symbol = symbol.replace(".", "-")
        if not US_SYMBOL_PATTERN.match(symbol):
            continue
        if str(row.get("Test Issue", "")).strip().upper() == "Y":
            continue
        if str(row.get("ETF", "")).strip().upper() == "Y":
            continue
        name = str(row.get("Security Name", "")).strip()
        if US_EXCLUDED_NAME_PATTERN.search(name):
            continue
        if "depositary shares" in name.lower() and not US_ADR_PATTERN.search(name):
            continue  # 特別股的信託憑證，不是普通股；ADR／ADS 則保留
        result.setdefault(symbol, clean_us_name(name) or symbol)
    return result


def _cell_text(html: str) -> str:
    """把表格儲存格內的 HTML 去掉標籤與多餘空白。"""
    return re.sub(r"\s+", "", _HTML_TAG_PATTERN.sub("", html or ""))


def parse_tw_stock_futures(html: str) -> dict[str, str]:
    """解析期交所「股票期貨/股票選擇權 交易標的」頁面。

    表格欄位（依頁面順序）：商品代碼、標的公司、證券代號、標的證券簡稱、
    是否為股票期貨標的、是否為股票選擇權標的、是否為股票選擇權週契約標的、
    上市普通股標的證券、上櫃普通股標的證券、上市ETF標的證券、上櫃ETF標的證券、…

    只保留「是股票期貨標的」且為上市／上櫃普通股或 ETF 標的的 4 碼證券代號，
    並依上市／上櫃欄位組出 ``.TW``／``.TWO`` 代碼（代號在兩邊可能重複，不能只用 4 碼比對）。

    Args:
        html: 期交所標的清單頁面的 HTML。

    Returns:
        ``{代碼: 標的證券簡稱}``，例如 ``{"2330.TW": "台積電", "6488.TWO": "環球晶"}``。
    """
    result: dict[str, str] = {}
    if not html:
        return result
    for row in _TABLE_ROW_PATTERN.findall(html):
        cells = [_cell_text(cell) for cell in _TABLE_CELL_PATTERN.findall(row)]
        if len(cells) < 11:
            continue
        code = cells[2]
        if not TW_CODE_PATTERN.match(code):
            continue
        if "是股票期貨標的" not in cells[4]:
            continue
        suffix = ""
        if "是上市普通股標的證券" in cells[7] or "是上市ETF標的證券" in cells[9]:
            suffix = ".TW"
        elif "是上櫃普通股標的證券" in cells[8] or "是上櫃ETF標的證券" in cells[10]:
            suffix = ".TWO"
        if not suffix:
            continue
        result.setdefault(f"{code}{suffix}", cells[3] or code)
    return result


# ---------------------------------------------------------------------------
# 抓取
# ---------------------------------------------------------------------------


def _get_json(url: str) -> Any:
    """向公開資料端點取得 JSON。

    Args:
        url: 資料端點網址。

    Returns:
        解析後的 JSON；任何錯誤回傳 None。
    """
    try:
        response = requests.get(url, timeout=REQUEST_TIMEOUT_SECONDS, headers=REQUEST_HEADERS)
        response.raise_for_status()
        return response.json()
    except Exception as exc:
        logger.warning("取得 %s 失敗：%s", url, exc)
        return None


def _get_text(url: str) -> str | None:
    """向公開資料端點取得純文字（NASDAQ Trader 代號目錄）。

    Args:
        url: 資料端點網址。

    Returns:
        回應內容文字；任何錯誤回傳 None。
    """
    try:
        response = requests.get(url, timeout=REQUEST_TIMEOUT_SECONDS, headers=TEXT_HEADERS)
        response.raise_for_status()
        return response.text
    except Exception as exc:
        logger.warning("取得 %s 失敗：%s", url, exc)
        return None


def fetch_tw_universe(
    markets: Iterable[str] = TW_MARKETS,
    use_cache: bool = True,
    ttl_hours: float = CACHE_TTL_HOURS,
) -> dict[str, str]:
    """取得台股全市場代號清單（上市＋上櫃 4 碼股票）。

    Args:
        markets: 要抓的市場，``listed``（上市）／``otc``（上櫃）。
        use_cache: 是否使用候選池快取。
        ttl_hours: 快取有效時數。

    Returns:
        ``{代碼: 名稱}``；全部失敗時回傳空字典。
    """
    if use_cache:
        cached = load_cache("tw", ttl_hours)
        if cached:
            logger.info("台股候選池：使用快取 %d 檔", len(cached))
            return cached

    items: dict[str, str] = {}
    for market in (str(item).strip().lower() for item in markets):
        if market == "listed":
            parsed = parse_tw_listed(_get_json(TWSE_LISTED_URL) or [])
        elif market == "otc":
            parsed = parse_tw_otc(_get_json(TPEX_OTC_URL) or [])
        else:
            logger.warning("未知的台股候選池市場：%s", market)
            continue
        logger.info("台股候選池（%s）：%d 檔", market, len(parsed))
        for symbol, name in parsed.items():
            items.setdefault(symbol, name)

    if items:
        save_cache("tw", items)
    return items


def fetch_us_all_universe(
    use_cache: bool = True,
    ttl_hours: float = CACHE_TTL_HOURS,
) -> dict[str, str]:
    """取得美股全市場代號清單（NASDAQ Trader 公開代號目錄，不含任何價格資料）。

    下載 ``nasdaqlisted.txt``（NASDAQ）與 ``otherlisted.txt``（NYSE／NYSE American 等）
    兩個公開目錄，只取代號與名稱；成功後寫入 ``.cache/universe/us_all.json``
    （預設快取 24 小時）。下載失敗時退回舊快取，完全沒有資料時回傳空字典，
    呼叫端會改用 :func:`fetch_us_universe`（yfinance 熱門 screener）。

    Args:
        use_cache: 是否使用候選池快取。
        ttl_hours: 快取有效時數。

    Returns:
        ``{代碼: 名稱}``；全部失敗且無舊快取時回傳空字典。
    """
    if use_cache:
        cached = load_cache(US_ALL_CACHE_KEY, ttl_hours)
        if cached:
            logger.info("美股候選池（全市場）：使用快取 %d 檔", len(cached))
            return cached

    items: dict[str, str] = {}
    failed = 0
    for url in (US_NASDAQ_LISTED_URL, US_OTHER_LISTED_URL):
        parsed = parse_us_symbol_directory(_get_text(url) or "")
        logger.info("美股代號目錄「%s」：%d 檔", url.rsplit("/", 1)[-1], len(parsed))
        if not parsed:
            failed += 1
        for symbol, name in parsed.items():
            items.setdefault(symbol, name)

    stale = load_cache(US_ALL_CACHE_KEY, ttl_hours=1e9)
    if failed and stale:  # 有一份目錄抓不到時，先用舊快取補齊，避免只掃到半個市場
        logger.warning("美股代號目錄有 %d 份抓不到，用過期快取補齊", failed)
        for symbol, name in stale.items():
            items.setdefault(symbol, name)

    if items:
        save_cache(US_ALL_CACHE_KEY, items)
        return items

    if stale:
        logger.warning("美股全市場代號清單下載失敗，改用過期快取 %d 檔", len(stale))
    return stale or {}


def fetch_us_universe(
    screeners: Iterable[str] = US_SCREENERS,
    count: int = US_SCREEN_COUNT,
    use_cache: bool = True,
    ttl_hours: float = CACHE_TTL_HOURS,
) -> dict[str, str]:
    """取得美股熱門／強勢候選池（使用 yfinance 內建 screener）。

    全市場代號目錄（:func:`fetch_us_all_universe`）抓不到時的備援；
    ``us_source: screeners`` 時也會走這條路徑。

    Args:
        screeners: 要查詢的 screener 名稱清單（見 ``yfinance.screener``）。
        count: 每個 screener 取幾檔（Yahoo 端上限約 250）。
        use_cache: 是否使用候選池快取。
        ttl_hours: 快取有效時數。

    Returns:
        ``{代碼: 名稱}``；全部失敗時回傳空字典。
    """
    if use_cache:
        cached = load_cache("us", ttl_hours)
        if cached:
            logger.info("美股候選池：使用快取 %d 檔", len(cached))
            return cached

    items: dict[str, str] = {}
    for name in screeners:
        try:
            result = yf.screen(name, count=int(count)) or {}
        except Exception as exc:  # 單一 screener 失敗不影響其他 screener
            logger.warning("yfinance screener「%s」失敗：%s", name, exc)
            continue
        found = parse_us_quotes(result.get("quotes") or [])
        logger.info("yfinance screener「%s」：%d 檔", name, len(found))
        for symbol, label in found.items():
            items.setdefault(symbol, label)

    if items:
        save_cache("us", items)
    return items


def load_tw_stock_futures(
    use_cache: bool = True,
    ttl_hours: float = CACHE_TTL_HOURS,
) -> dict[str, str]:
    """取得台股個股期貨標的清單（期交所股票期貨標的）。

    只抓「標的清單」本身（代號與簡稱），不含任何價格資料；成功後寫入
    ``.cache/universe/tw_futures.json``（預設快取 24 小時）。
    下載或解析失敗時會退回舊快取；完全沒有資料時回傳空字典，不中斷選股流程。

    Args:
        use_cache: 是否使用快取。
        ttl_hours: 快取有效時數。

    Returns:
        ``{代碼: 標的證券簡稱}``（代碼含 ``.TW``／``.TWO``）；失敗時回傳空字典。
    """
    if use_cache:
        cached = load_cache(TW_FUTURES_CACHE_KEY, ttl_hours)
        if cached:
            logger.info("個股期貨標的：使用快取 %d 檔", len(cached))
            return cached

    try:
        response = requests.get(
            TW_FUTURES_URL,
            timeout=REQUEST_TIMEOUT_SECONDS,
            headers=HTML_HEADERS,
        )
        response.raise_for_status()
        items = parse_tw_stock_futures(response.content.decode("utf-8", errors="replace"))
        if items:
            save_cache(TW_FUTURES_CACHE_KEY, items)
            logger.info("個股期貨標的：期交所清單 %d 檔", len(items))
            return items
        logger.warning("期交所個股期貨標的清單解析結果為空")
    except Exception as exc:  # 外部資料失敗不影響選股
        logger.warning("取得期交所個股期貨標的清單失敗：%s", exc)

    stale = load_cache(TW_FUTURES_CACHE_KEY, ttl_hours=1e9)
    return stale or {}


def get_universe(
    market: str,
    config: dict[str, Any] | None = None,
    force: bool = False,
) -> dict[str, str]:
    """依設定取得指定市場的候選池清單。

    美股預設走全市場代號目錄（``us_source: all``），抓不到時自動退回
    yfinance 熱門 screener；``us_source: screeners`` 則直接只用 screener。

    Args:
        market: ``TW`` 或 ``US``。
        config: 設定檔 ``universe`` 區塊（可省略，全部使用預設值）。
        force: True 時忽略（未過期的）快取，強制重新下載清單。

    Returns:
        ``{代碼: 名稱}``；不支援或失敗時回傳空字典。
    """
    settings = config if isinstance(config, dict) else {}
    ttl_hours = float(settings.get("cache_hours", CACHE_TTL_HOURS) or CACHE_TTL_HOURS)
    key = str(market).strip().upper()

    if key == "US":
        source = str(settings.get("us_source") or US_SOURCE).strip().lower()
        if source not in US_SOURCES:
            logger.warning("未知的美股候選池來源：%s，改用 %s", source, US_SOURCE)
            source = US_SOURCE
        if source == US_SOURCE_ALL:
            items = fetch_us_all_universe(use_cache=not force, ttl_hours=ttl_hours)
            if items:
                return items
            logger.warning("美股全市場代號清單取得失敗，退回 yfinance screener 熱門股清單")
        screeners = tuple(settings.get("us_screeners") or US_SCREENERS)
        count = int(settings.get("us_screen_count") or US_SCREEN_COUNT)
        return fetch_us_universe(screeners, count, use_cache=not force, ttl_hours=ttl_hours)
    if key == "TW":
        markets = tuple(settings.get("tw_markets") or TW_MARKETS)
        return fetch_tw_universe(markets, use_cache=not force, ttl_hours=ttl_hours)

    logger.warning("不支援的候選池市場：%s", market)
    return {}
