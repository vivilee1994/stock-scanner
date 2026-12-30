# TW stock / US stock screener

零成本（GitHub Actions + yfinance + Telegram Bot）的技術面選股工具。
全部判斷條件都是**純 Boolean（數值）條件**，不使用任何 AI 做選股判斷，也不需要任何付費 API Key。
選股主軸採**朱家泓的均線＋K線＋成交量邏輯**（不使用布林通道）。

- **Streamlit 頁面**：自選股增刪、六大分類篩選、點選表格看 K 線圖與觸發條件明細。
- **GitHub Actions 每日定時任務**：台股收盤後（台北 14:30）、美股收盤後（台北隔日 05:30）自動掃描並推播 Telegram。
- **規則書**：`.clinerules/01-project-rules.md`（含「實作備註（門檻落地定義）」）。

> 本系統僅供技術面研究參考，不構成任何投資建議。

## 專案結構

| 檔案 | 說明 |
| --- | --- |
| `indicators.py` | 技術指標純函式：SMA、均線斜率、True Range、ADX(14)（Wilder）、布林通道、KD(5,3,3)、MACD(10,20,10)、5 日均線轉折波、量能倍數、`add_indicators` 一次補齊 |
| `fetcher.py` | yfinance 批次拉取、本機 pickle 快取（預設 6 小時）、過期快取備援、股票名稱查詢 |
| `screener.py` | 市場參數 `MarketConfig`、六大分類判斷、候選標籤、7 步門檻（`passes_pipeline_gate`）、排序、自選股讀寫、候選池整合、命令列入口 |
| `universe.py` | 候選池代號清單：美股用 NASDAQ Trader 公開代號目錄（`nasdaqlisted.txt`／`otherlisted.txt`，全市場普通股；抓不到時退回 `yf.screen` 熱門 screener）、台股用 TWSE／TPEx 公開清單（只取代號與名稱，不含價格）；另抓期交所個股期貨標的清單（`load_tw_stock_futures`） |
| `pipeline.py` | 朱家泓 7 步進場檢核（趨勢→位置→K 線→均線→量價→指標→決策彙總，純 Boolean 條件、無 AI，**是多方訊號的正式門檻**） |
| `notifier.py` | Telegram 推播（規則格式、4096 字元自動分段、重試、失敗只記 log） |
| `streamlit_app.py` | Streamlit 選股頁面（表格、K 線圖、明細、7 步進場檢核） |
| `tests/test_pipeline.py`、`tests/test_universe.py` | 單元測試（indicators 擴充、布林收斂突破、7 步檢核、美股均線適配、7 步門檻、推播格式、候選池解析與快取，不需網路） |
| `settings.yaml` | 台股／美股自選股清單＋候選池設定（頁面與 GitHub Actions 共用） |
| `.github/workflows/daily.yml` | 每日排程與手動觸發（`workflow_dispatch`） |
| `.env.example` | 環境變數範例（複製為 `.env` 使用） |
| `requirements.txt` | 套件需求（全部免費開源） |

## 快速開始（本機）

```bash
# 1. 安裝套件（建議使用虛擬環境）
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 2. 環境變數（推播用；不推播可略過）
cp .env.example .env
#   編輯 .env，填入 TELEGRAM_BOT_TOKEN 與 TELEGRAM_CHAT_ID
#   （或直接跑 python telegram_setup.py --token <BOT_TOKEN> 讓程式自動填好，見下方「環境變數」）

# 3. 啟動網頁
streamlit run streamlit_app.py

# 4. 命令列執行（等同 GitHub Actions 會做的事）
python screener.py --market both             # 台股＋美股都掃（自選股＋候選池），並推播 Telegram
python screener.py --market tw --no-push     # 只掃台股、不推播
python screener.py --market us --universe off --no-push   # 只掃自選股清單（不擴充候選池）
python screener.py --market us --tickers AAPL,MSFT,NVDA --no-push
python notifier.py --test                    # 測試 Telegram 設定是否正確
python telegram_setup.py --token <BOT_TOKEN> # 設定助手：驗證 Token、找 Chat ID、寫 .env、發測試訊息
python -m unittest discover -s tests -v      # 跑單元測試（不需網路）
```

命令列參數：

| 參數 | 說明 |
| --- | --- |
| `--market {tw,us,both}` | 要掃描的市場，預設 `both` |
| `--tickers AAPL,2330.TW` | 以逗號分隔的代碼，覆蓋 `settings.yaml` 的自選股清單（此時不擴充候選池） |
| `--universe {auto,off}` | 候選池：`auto`＝依 `settings.yaml` 的 `universe` 設定（預設開啟）、`off`＝只掃自選股清單 |
| `--top N` | 最多輸出幾筆（`0`＝讀 `settings.yaml` 的 `universe.top_n`，負數＝不限制） |
| `--settings settings.yaml` | 設定檔路徑 |
| `--period 1y` | yfinance 拉取期間（計算 MA200 至少需要約 1 年） |
| `--no-push` | 只印出結果，不推播 Telegram |
| `--no-cache` | 忽略本機快取重新拉取 |
| `--quiet` | 只顯示警告以上的 log |

## 選股規則（多空對等，全部 Boolean 純數值條件；六大分類不用布林通道）

> 註：舊版寫的「純布林條件」指的是 **Boolean（只有 true／false 的數值條件）**，不是布林通道。

均線體系：**台股 5/10/20/60**、**美股 5/10/20 排列＋MA50（季線）為多空分界＋MA200（年線）為年線濾網**（朱家泓邏輯的美股版）。

| 分類 | 方向 | 台股 | 美股 |
| --- | --- | --- | --- |
| 多頭排列 | 多方 | MA5>MA10>MA20、收盤>MA20、MA20 斜率正 | MA5>MA10>MA20、收盤>MA50、MA20 斜率正、收盤>MA200（年線濾網） |
| 低檔起漲 | 多方 | MA5/10/20/60 四線寬度 ≤ 6%、收盤站上全均線、量 > 20 日均量 1.5 倍 | MA20 走平轉上、MA5>MA10、收盤站上 MA50、量 > 20 日均量 1.5 倍 |
| 回後買上漲 | 多方 | 回檔守 MA20 且不破前低、縮量回檔、紅 K 收復 MA5、突破前日高、量 > 回檔均量 1.2 倍 | 回檔守 MA50 且不破前低、縮量回檔、收盤 > 前日高、漲幅 > 2%、收盤 > MA5、量 > 回檔均量 1.2 倍 |
| 空頭排列 | 空方 | MA5<MA10<MA20、收盤<MA20、MA20 斜率負 | MA5<MA10<MA20、收盤<MA50、MA20 斜率負、收盤<MA200（年線濾網） |
| 月線壓力 | 空方 | 反彈觸及 MA20 受阻、量 < 20 日均量 | 反彈觸及 MA50 受阻 |
| 高檔起跌 | 空方 | 創 20 日高後收盤跌破前日低、量 > 20 日均量 1.5 倍 | 創 20 日高後收盤跌破前日低、量 > 20 日均量 1.5 倍 |

**必備條件（不滿足則不輸出任何訊號）**

- `ADX(14) > 20`（多方與空方皆同）
- 流動性：台股 20 日均成交金額 ≥ 5000 萬台幣**且股價 > 10 元**；美股 20 日平均美元成交額 ≥ 2000 萬美元**且股價 > 5 美元**
- 多方分類需再通過「7 步進場檢核（朱家泓）」決策為 **GO 或 等待**（空方不套用；`MarketConfig.pipeline_gate=False` 可關閉）

**候選標籤（附加在表格與推播訊息）**

- 隔日沖候選：符合「回後買上漲」或「低檔起漲」或布林收斂突破或爆量突破（漲幅 > 3% 且量 > 20 日均量 2 倍）
- 當沖候選（做多）：符合「多頭排列」且當日漲幅 > 2% 且量 > 1.5 倍均量且收盤 > 前日高
- 當沖候選（做空）：符合「高檔起跌」或「月線壓力」且當日跌幅 > 2% 且量放大（今日量 > 前一日量 × 1.2）且收盤 < 前日低

### 門檻落地定義（與 `.clinerules/01-project-rules.md` 同步）

| 項目 | 定義 |
| --- | --- |
| 均線斜率 | `(MA[t] - MA[t-5]) / MA[t-5] * 100 / 5`（%／日），>0 為正、<0 為負 |
| 均線壓縮（台股低檔起漲） | 四條均線 `(最大值 - 最小值) / 最小值 ≤ 6%` |
| 美股年線濾網 | 多頭排列加檢「收盤 > MA200」、空頭排列加檢「收盤 < MA200」（`MarketConfig.long_ma_filter=True`） |
| 股價下限（必備條件） | 台股收盤 > 10 元、美股收盤 > 5 美元（`MarketConfig.min_price`），不滿足不輸出 |
| 美股低檔起漲「MA5 > MA10」 | 短均線確認，掃掉只有 MA20 走平但短線仍弱的情形 |
| 美股回後買上漲「收盤 > MA5」 | 今日收盤 > 今日 MA5（短期轉強確認） |
| 爆量突破 | 當日漲幅 > 3% 且今日量 > 20 日均量 × 2（`volume_breakout_move_min`／`volume_breakout_vol_mult`） |
| confirmed pivot | 高點同時大於左 3 根與右 3 根、低點同時小於左 3 根與右 3 根，右側已有 3 根 K 棒才確認（`indicators.pivot_points`，7 步步驟 1 用） |
| RSI 過熱濾網 | RSI(14) < 70（`indicators.RSI_OVERBOUGHT`，7 步步驟 6 用） |
| 距近 60 日低點漲幅上限 | ≤ 45%（台股）／≤ 50%（美股）（`MarketConfig.max_rise_from_low`，7 步步驟 2 用） |
| 美股 MA20 走平轉上 | 今日 MA20 斜率 > 0 且 3 個交易日前 MA20 斜率 ≤ 0 |
| 回檔觀察期 | 5 個交易日 |
| 守均線容忍度 | 回檔期間最低價 ≥ 支撐均線 × 0.99 |
| 不破前低 | 回檔期前 20 日最低價為前低 |
| 縮量回檔 | 回檔期（不含今日）均量 < 20 日均量 |
| 量 > 回檔均量 1.2 倍 | 今日量 > 回檔期（不含今日）均量 × 1.2 |
| 月線壓力「觸及受阻」 | 近 5 日最高價曾 ≥ 支撐均線、未超過均線 3% 以上、今日收盤 < 支撐均線 |
| 月線壓力「量 < 20 日均量」 | 今日量 < `vol_ma20` |
| 高檔起跌「創 20 日高」 | 近 3 日（不含今日）最高價 = 近 20 日（不含今日）最高價 |
| 收盤跌破前日低 | 今日收盤 < 前日最低價 |
| 布林收斂突破 | 前一日布林寬度位於近 80 日低標 20% 分位、首根收盤突破上軌（前一日收盤仍在上軌內、近 5 日無其他收盤突破）、今日收盤 > 前日高、量 ≥ 前 20 日均量 1.5 倍、紅 K、收盤位置 ≥ 70% |

所有門檻都集中在 `screener.py` 的 `MarketConfig`（`TW_CONFIG` 與 `US_CONFIG`），調整時請同步更新規則書與本表。

### 7 步進場檢核（`pipeline.py`，**多方訊號的正式門檻**）

把朱家泓 7 步進場流程機械化為純 Boolean 檢核（**不使用 AI、不使用布林通道**）。
`screener.py` 的 `passes_pipeline_gate` 要求多方分類（多頭排列／低檔起漲／回後買上漲）的決策
必須是 **GO 或 等待** 才輸出；空方不套用（7 步是進場做多流程）。Telegram 多方區塊會多一行
「🎯 7 步檢核」，Streamlit 表格有「7步」欄、明細可展開逐步 ✅／⚠️／❌ 與逐項檢核。

| 步驟 | 內容 | 主要門檻 |
| --- | --- | --- |
| 1 趨勢研判 | 頭頭高＋底底高＝多頭，頭頭低＋底底低＝空頭，其餘盤整 | `indicators.pivot_points` 的 **confirmed pivot**（左 3 右 3、只採已確認轉折）；`swing_points`（5 日均線轉折波）仍用於步驟 2 的回檔 1/2 法則 |
| 2 當下位置 | 回檔 1/2 法則、破前低、追高與高檔 | 回檔 < 前波漲幅 1/2 為弱勢回檔；連漲 ≥ 3 日或距近 60 日低點漲幅 > 45%（台股）／50%（美股）降為警戒 |
| 3 K 線轉折 | 關鍵進場 K 線「價漲、量增、線實、突破」 | 漲幅 > 2%、攻擊量、上影線 ≤ 實體、收盤 > MA5 且 > 前日高；價漲黑 K 降為警戒 |
| 4 均線架構 | 均線排列、斜率、站上關鍵均線、扣低抵高 | 台股／美股皆 MA5>MA10>MA20；收盤 > MA20（美股 MA50） |
| 5 量價關係 | 攻擊量、價漲量增、避開出貨量 | 攻擊量＝今量 > 昨量 1.3 倍 **或** > 5 日均量 1.2 倍；爆量 2 倍均量且收跌＝警戒 |
| 6 指標 | KD、MACD、RSI 過熱濾網（朱家泓不用布林通道） | KD(5,3,3) 三擇一；MACD(10,20,10) 柱狀體走強；**RSI(14) < 70 未過熱**（ADX > 20 已是必備條件，不重複列為步驟） |
| 7 決策彙總 | GO／等待／NO-GO＋停損雙軌 | 6 步全數 ✅＝GO；趨勢多頭且 ≥ 4 步 ✅＝等待；其餘 NO-GO。停損雙軌＝進場價 −5% 或收盤跌破關鍵均線（擇一為主防守） |

## Telegram 推播格式

預設是**精簡版**（`settings.yaml` 的 `push.style: compact`）：**一檔一行（只留代碼、名稱、🎯分數、📜期貨標記，
不含收盤價／漲幅／ADX）、六個分類各自一區，候選標籤（隔日沖候選／當沖候選）再各自獨立一區，
有個股期貨的個股最後再獨立一區**，
每個區塊內部依「多方＝7 步分數、空方＝ADX」由高到低排序（同分再比漲跌幅絕對值；排序仍用得到 ADX／漲跌幅，只是不印出來），
只列前 `push.per_category` 筆：

```text
📊 TW stock screener｜2026-12-30
符合 192 檔（多方 18｜空方 174）
每類最多列 5 筆

🟢 多頭排列（18 檔，列前 5）
1. 6146.TWO 耕興 🎯GO 100
2. 5353.TWO 台林 🎯等待 95

🔴 空頭排列（155 檔，列前 5）
1. 8932.TWO 智通* 📜期貨
2. 2845.TW 遠東銀

🔴 月線壓力（19 檔，列前 5）
1. 3376.TW 新日興 📜期貨

⚡ 當沖候選（做多）（12 檔，列前 5）
1. 【多頭排列】6146.TWO 耕興 🎯GO 100
2. 【多頭排列】5353.TWO 台林 🎯等待 95

⚡ 當沖候選（做空）（1 檔）
1. 【月線壓力】2476.TW 鉅祥

📜期貨 有個股期貨（72 檔，列前 5）
1. 【多頭排列】2006.TW 東和鋼鐵 🎯等待 95 📜期貨
2. 【多頭排列】6285.TW 啟碁 🎯等待 89 📜期貨
3. 【空頭排列】8932.TWO 智通* 📜期貨
```

- 🟢 ＝ 多方分類（多頭排列／低檔起漲／回後買上漲）；🔴 ＝ 空方分類（空頭排列／月線壓力／高檔起跌）
- ⚡ ＝ 候選標籤區塊（放在所有分類之後，順序：隔日沖候選 → 當沖候選（做多）→ 當沖候選（做空））；
  因為標籤區塊不隸屬單一分類，每行會多一個【分類】標示
- 📜期貨 ＝ **個股期貨標的**（期交所有掛股票期貨）：**每一行**只要是個股期貨標的就會在行尾標 `📜期貨`，
  並在最後另列「📜期貨 有個股期貨」一區（同樣排序、同樣受 `per_category` 上限）；美股沒有個股期貨，不會有這個標記
- 想看收盤價／漲幅／ADX 就改 `push.style: full`（舊版完整格式，含觸發條件）或直接看 Streamlit 表格
- 只有多方有「🎯 7 步檢核」分數（`GO`／`等待`）；空方沒有該流程，所以不顯示
- 沒有訊號的分類預設不列出；想看「無符合個股」就設 `push.show_empty: true`
- 同一檔股票可能同時符合多個分類／標籤／個股期貨，因此會出現在不同區塊
- 候選標籤規則（`build_tags()`）：隔日沖候選＝回後買上漲／低檔起漲／布林收斂突破／爆量突破（漲幅 > 3%＋量 > 20 日均量 2 倍）；
  當沖候選（做多）＝多頭排列＋漲幅 > 2%＋量 > 1.5 倍均量＋收盤 > 前日高；
  當沖候選（做空）＝高檔起跌／月線壓力＋跌幅 > 2%＋量放大＋收盤 < 前日低

`settings.yaml` 的推播設定：

```yaml
push:
  style: compact        # compact（預設）＝一檔一行分類分區｜full＝舊版完整格式
  per_category: 5       # 精簡版每個分類／候選標籤／個股期貨區最多列幾筆（0 = 不限制）
  show_empty: false     # 沒有訊號的分類是否也列出來
  show_tags: true       # 候選標籤（隔日沖／當沖）是否各自獨立成一區；false = 不出現
  show_futures: true    # 個股期貨是否額外獨立成一區；false = 只保留行尾 📜期貨 標記
```


指令列的 `--top N`：精簡版代表「每類最多 N 筆」，完整版代表「總筆數」（`--top -1` 不限制）。

沒有訊號時會推播「今日無符合條件的個股。」；訊息超過 4096 字元會自動分段發送；
推播失敗只記 log，不會讓排程失敗。

## 自選股清單（settings.yaml）

```yaml
watchlist:
  tw:
    "2330.TW": 台積電      # 上市
    "6488.TWO": 環球晶      # 上櫃
  us:
    AAPL: 蘋果
```

- 台股只寫 `2330` 會自動補 `.TW`（上市）；上櫃請寫 `.TWO`。
- 推播／終端機顯示的代碼結尾就是市場：`.TW` ＝ 上市（台灣證券交易所，掃 `tw_markets: listed`）、
  `.TWO` ＝ 上櫃（櫃買中心 TPEx，掃 `tw_markets: otc`）；這是 Yahoo Finance 的代碼慣例，
  兩邊代號可能重複（例如上市 6488 與上櫃 6488 是不同公司），所以一定要帶結尾。
- 可直接在 Streamlit 左側表格編輯，按「💾 儲存清單」即寫回 `settings.yaml`，
  GitHub Actions 下次排程就會使用新清單（記得把改動 commit 回倉庫）。
- 檔案不存在時，程式會退回 `screener.py` 內建的 `DEFAULT_WATCHLIST`。

## 掃描範圍：自選股 ＋ 候選池（universe）

每日排程（`screener.py`）掃的是 **自選股清單 ∪ 候選池**，兩者都會掃；自選股永遠排前面、
名稱以自選股為準，候選池只補進自選股沒有的代碼。

Streamlit 頁面的掃描範圍在左側「**掃描範圍**」可選：

- `自選股清單`：只掃 `settings.yaml` 的 24 檔，最快（數十秒）。
- `自選股清單＋全市場候選池`：和每日排程一樣掃全市場（台股約 2,000 檔、美股約 5,500 檔），
  預設選這個（跟 `universe.enabled` 連動）。下方會顯示「台股候選池：2,002 檔｜清單更新時間 …」，
  按「🔄 更新候選池清單」可立刻重抓，不必等 24 小時快取過期。
- 掃完後結果上方的說明列會寫明「掃描範圍：…｜共掃 N 檔」，可據此確認這次到底是掃了全市場還是只有自選股。

| 市場 | 候選池來源 | 實測檔數 | 實測時間 |
| --- | --- | --- | --- |
| 美股 | NASDAQ Trader 公開代號目錄 `nasdaqlisted.txt`（NASDAQ）＋ `otherlisted.txt`（NYSE／NYSE American 等）的全市場普通股（自動排除 ETF、權證、單位、特別股、公司債） | 約 5,500 檔 | 抓清單約 2 秒＋下載約 6～10 分鐘（本機實測 200 檔 13 秒） |
| 台股 | TWSE「上市公司基本資料」（`t187ap03_L`）＋ TPEx「上櫃公司基本資料」（`mopsfin_t187ap03_O`）的 4 碼股票代號 | 約 2,000 檔（上市 1,096＋上櫃 906） | 抓清單 0.3 秒＋下載約 4.5 分鐘 |

- 美股備援：`us_source: all` 抓不到代號目錄時，會自動退回 `yfinance` 內建 screener
  （`yf.screen("most_actives")`、`day_gainers`、`growth_technology_stocks`、
  `undervalued_large_caps`、`small_cap_gainers`，約 460 檔）；想固定用熱門股模式就把
  `us_source` 改成 `screeners`（下載約 1 分鐘）。
- **資料源合規**：台股那兩個 OpenAPI 與 NASDAQ Trader 代號目錄都只取「代號＋名稱」的靜態名單，
  **完全不含價格**；K 線、成交量、成交金額全部仍由 `fetcher.py`（yfinance）取得。
- 候選池名單會快取在 `.cache/universe/`（預設 24 小時，`cache_hours` 可調；美股全市場是
  `us_all.json`、熱門 screener 是 `us.json`），抓不到時自動退回自選股清單，不會讓每日排程失敗。
- **怎麼確認有沒有掃到全市場**：① 終端機 log 會印「美股候選池加入 5,515 檔（自選股 24 檔 → 合計 5,539 檔）」
  ／「台股候選池加入 1,978 檔（自選股 24 檔 → 合計 2,002 檔）」；
  ② `.cache/universe/us_all.json`、`.cache/universe/tw.json` 的筆數、`.cache/ohlcv/` 內對應數量的 `.pkl`；
  ③ Streamlit 結果上方的「掃描範圍：…｜共掃 N 檔」；④ GitHub Actions 執行 log 同 ①。
- GitHub Actions 的 `timeout-minutes` 已加大到 45 分鐘，足夠台股＋美股全市場全掃。

### 個股期貨標記（📜期貨，台股限定）

- 來源：期交所「[股票期貨/股票選擇權 交易標的](https://www.taifex.com.tw/cht/2/stockLists)」頁面的 HTML 表格
  （`universe.parse_tw_stock_futures()`），只取「證券代號＋是否為股票期貨標的＋上市／上櫃」，
  **不含任何價格資料**；依上市／上櫃欄位組出 `.TW`／`.TWO`（避免同代號撞號），6 碼 ETF 代號不納入。
- 實測 253 檔個股期貨標的（2026-12-30；上市普通股＋上櫃普通股＋4 碼 ETF）。
- 快取在 `.cache/universe/tw_futures.json`（預設 24 小時）；抓不到時退回舊快取，完全沒有資料就全部不標記，
  不影響選股與推播。`screener.mark_stock_futures()` 會在推播前把台股訊號的 `has_futures` 打上。
- 呈現：精簡版每行行尾 `📜期貨` ＋最後一區「📜期貨 有個股期貨（N 檔，列前 M）」；完整版多一行
  `📜期貨：有（期交所股票期貨標的）`；Streamlit 的明細也會帶 `has_futures` 欄位。

`settings.yaml` 的對應設定：

```yaml
universe:
  enabled: true             # false = 只掃自選股清單
  us_source: all            # all = 美股全市場代號目錄（約 5,500 檔）；screeners = yfinance 熱門 screener（約 460 檔）
  us_screeners: [most_actives, day_gainers, growth_technology_stocks, undervalued_large_caps, small_cap_gainers]
  us_screen_count: 250      # 每個 screener 取幾檔（Yahoo 上限約 250）
  tw_markets: [listed, otc] # 上市＋上櫃；只想要上市就改成 [listed]
  cache_hours: 24
  top_n: 20                 # 完整版（push.style: full）與終端機輸出上限（0 = 不限制）
```

候選池模式下訊號會變多（全市場一天可能數十到上百筆），所以輸出會截取：
**精簡版**用 `push.per_category`（每個分類各自排序、各自取前 N 筆，預設 5）；
**完整版**才用 `universe.top_n`（總筆數，預設 20），例如：

```text
📊 US stock screener｜2026-12-30
符合條件 41 檔
以下列出排序前 20 筆（多方 17｜空方 3）
```

完整版排序是「六大分類順序 → 漲跌幅絕對值」；精簡版是「分類分區 → 多方比 7 步分數、空方比 ADX」。
要嘛看全部就加 `--top -1`，要嘛只掃自選股就加 `--universe off`。

## 環境變數（.env／GitHub Secrets）

| 變數 | 說明 |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | Telegram Bot Token（向 @BotFather 申請，免費） |
| `TELEGRAM_CHAT_ID` | 接收訊息的 Chat ID（個人、群組或頻道；群組／頻道為負數；可多個並以逗號分隔，例如自己私訊＋分享頻道 `1027123456,-1001234567890`） |
| `STOCK_SCANNER_CACHE_DIR` | 選填，快取資料夾，預設 `.cache` |
| `STOCK_SCANNER_AUTO_ADJUST` | 選填，`1` 代表使用除權息還原價，預設 `0`（與看盤軟體收盤價一致） |

取得 Telegram 憑證最快的方式（一行搞定，會自動驗證 Token、找出 Chat ID、寫入 `.env`、發測試訊息）：

```bash
python telegram_setup.py --token 1234567890:AAHxxxxxxxxxxxxxxxx
```

前置步驟：Telegram 搜尋 `@BotFather` → 送出 `/newbot` 取得 Token；再搜尋你的 Bot → 按 `Start`
→ 傳一句話（例如 `hi`），這樣程式才找得到你的 Chat ID。若同時找到多個聊天室，程式會列出清單，
請改用 `python telegram_setup.py --token <TOKEN> --chat-id <ID>` 指定。

手動做法（不想用助手時）：對自己的 Bot 說任意訊息後，開啟
`https://api.telegram.org/bot<你的TOKEN>/getUpdates`，其中的 `chat.id` 就是 `TELEGRAM_CHAT_ID`。

### 零成本分享推播給朋友（Telegram 頻道／群組）

推播是 Bot 發的訊息，只要把接收對象換成「私人頻道」或「群組」，朋友點邀請連結加入就會看到同一份推播，
他們不用安裝任何東西、也不需要 Token（Telegram Bot API、頻道／群組都免費；頻道可無限訂閱且只有管理員能發文）。

1. Telegram → 建立**頻道**（或群組）→ 設為**私人** → 建立邀請連結給朋友。
2. 把 Bot 加進頻道並設為**管理員**（要有「發佈訊息」權限）；群組則直接把 Bot 拉進去。
3. 在頻道發一則貼文（或用群組身分傳一句話），讓 Bot 的 `getUpdates` 看得到這個聊天室。
4. 跑一次設定助手，把「自己私訊＋新頻道」都寫進 `.env` 並各發一則測試訊息：

```bash
python telegram_setup.py --token <你的TOKEN> --all-chats
# 或自己指定多個（逗號分隔）：--chat-id "1027123456,-1001234567890"
```

5. 之後 `python screener.py --market both` 會同時推給自己私訊與頻道；GitHub Actions 的
   Repository secret `TELEGRAM_CHAT_ID` 也填同一個逗號分隔字串（例如 `1027123456,-1001234567890`）。

注意：

- `TELEGRAM_CHAT_ID` 可放多個 ID（逗號／分號／空白分隔皆可），程式會逐一發送；其中一個聊天室失敗只記 log，
  不影響其他聊天室（log 中的 Chat ID 會遮罩成 `-100…890` 這種形式）。
- 推播內容會包含 `settings.yaml` 的 `watchlist` 名單；想分享又不想露出自選股，可把 `watchlist` 清空或另開一份設定。
- Bot Token 等於這個 Bot 的最高權限：不要貼進群組、不要提交進 Git（`.env` 已被 `.gitignore` 排除，GitHub 用 Secrets）。

## 部署到 GitHub Actions（免費）

1. 在 GitHub 建立**公開倉庫**，把本資料夾的內容 push 上去。
2. 進入 `Settings → Secrets and variables → Actions`，新增兩個 Repository secrets：
   `TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`。
3. `Settings → Actions → General` 確認 Actions 已啟用；`Workflow permissions` 用預設即可。
4. 到 `Actions → 每日選股推播 → Run workflow` 手動跑一次（可選 `market=both`、勾選 `no_push` 先測試）確認 log 正常。
5. 之後即可等排程自動執行。

排程時間（`.github/workflows/daily.yml`，cron 為 UTC）：

| 市場 | cron（UTC） | 台北時間 | 說明 |
| --- | --- | --- | --- |
| 台股 | `30 6 * * 1-5` | 週一～週五 14:30 | 台股收盤後 |
| 美股 | `30 21 * * 1-5` | 週二～週六 05:30 | 美股收盤後（UTC 週五 21:30＝台北週六 05:30，對應美股週五收盤） |

> GitHub Actions 的排程偶爾會延遲數分鐘到十數分鐘，屬平台正常現象；公開倉庫若 60 天沒有 commit，GitHub 會自動停用排程，收到通知時到 Actions 頁面重新啟用即可。

## 常見問題

- **yfinance 抓不到資料（HTTP 429／無有效資料）**：Yahoo 端點偶爾限流。程式會先重試、再退回本機快取；
  GitHub Actions 每次都是全新環境，遇到限流時該檔會被略過（log 會標示），隔天再看即可。
- **台股上櫃股票沒有訊號**：請確認代碼結尾是 `.TWO`，寫成 `.TW` 會查不到資料。
- **美股 MA200 來不及算**：`--period` 預設 `1y`，約 250 根 K 棒足夠計算 MA200；縮短期間會讓美股多數分類無法成立。
- **Streamlit 表格點選列沒反應**：請升級 `streamlit`（`pip install -U -r requirements.txt`）；舊版會自動退回使用下拉選單選股。
- **推播沒有出現**：先在 Actions log 搜尋「Telegram」關鍵字，或本機執行 `python notifier.py --test` 確認 Token 與 Chat ID。

## 參考專案（規則與架構來源）

本專案只借用**技術面 Boolean 條件（均線／K 線／量能）與流程結構**，沒有引入任何外部程式碼、API Key 服務或 AI 判斷：

| 專案 | 取用內容 |
| --- | --- |
| [`b9007082-cell/tw-stock-radar`](https://github.com/b9007082-cell/tw-stock-radar) | 布林收斂突破的完整布林條件（前一日寬度分位、首根突破、主力攻擊量、收盤位置） |
| [`jason850802/Taiwan-and-USA-Stock-AI-Analyst-V4`](https://github.com/jason850802/Taiwan-and-USA-Stock-AI-Analyst-V4) | 朱家泓 7 步進場 pipeline（趨勢→位置→K 線→均線→量價→指標→決策彙總）與攻擊量、KD(5,3,3)、MACD(10,20,10) 參數 |
| [`kerr20801/taiwan-stock-ai-analyzer`](https://github.com/kerr20801/taiwan-stock-ai-analyzer) | Telegram 通知分頁概念（本專案依規則書自訂 4096 字元分段） |

未採用的部分：AI／LLM 選股與報告、籌碼資料、FinMind 等需 token 的資料源（違反本專案規則）。

## 合規聲明

- 資料來源僅使用 yfinance，無任何付費或需 API Key 的數據源。
- 定時任務僅使用 GitHub Actions，推播僅使用 Telegram Bot API。
- 不含籌碼資料（法人買賣超、大戶持股），不使用 AI 做選股判斷。
- 全專案（程式碼、註解、頁面文字、推播訊息）一律使用繁體中文。


