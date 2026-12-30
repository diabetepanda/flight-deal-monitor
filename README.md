# 特價機票監控

給從台灣出發、想搶便宜機票的人用的價格監控網站。繁體中文、電腦網頁版優先。
網站：https://diabetepanda.github.io/flight-deal-monitor/

## 架構（第二階段）

GitHub Pages 是純靜態網站、repo 是公開的，所以網頁不能即時查價：
瀏覽器即時查就必須拿到 SerpApi key，或呼叫持有 key 的後端，
兩者都會讓 key 暴露或需要額外後端。因此採用排程查價：

1. GitHub Actions 每天定時查價（cron `30 0 * * *` UTC = 台灣時間每天 08:30）。
2. SerpApi key 只放在 GitHub Actions secret，名稱 `SERPAPI_KEY`，由 repo 擁有者親自填入。
   key 不出現在程式碼、網頁、資料檔、log 或 commit 裡。
3. 查價結果寫入 `data/prices.json`（最新價格＋歷史價格）並 commit 回 repo。
4. GitHub Pages 只讀 `data/prices.json` 顯示，不直接呼叫 SerpApi。
5. 訂票按鈕連到 Google Flights，不查 booking options、不花額度。
6. 新增航線：改 `config/routes.json` 並 push，隔天排程生效。網頁上的表單只產生設定片段。
7. 航線日期過期自動停查該航線，網頁標示「已過期停查」。

即時點查不在本架構內；若未來要做，需改用有登入保護的後端（例如 Cloudflare Worker），另行確認。

## 你要做的一步：填 secret

1. 到 repo 的 Settings → Secrets and variables → Actions。
2. 按 New repository secret，Name 填 `SERPAPI_KEY`，Secret 貼上你的 SerpApi key。
3. 不要把 key 貼在對話、程式碼或任何檔案裡。

填好後，到 Actions 分頁手動執行一次「Fetch flight prices」做第一次驗證查詢
（查全部航線與市場，目前 2 航線 × 3 市場 = 6 次查詢，算進當月預算）。

## 額度預算（每月上限 250 次）

- 186 是「每月」不是「每天」：固定排程 2 航線 × 3 市場 × 31 天 = 186 次/月（每天 6 次）。
- 硬上限 230 次：可用餘額 44 次 = 重試 12 次 + 手動查詢 24 次 + 緩衝 8 次。
  手動觸發一次 = 查全部 6 次，以查詢次數計，不以觸發次數計。
- 用量以 SerpApi 帳戶實際用量為準：每次執行前先查 Account API（免費、不計額度），
  查不到用量就停止本次查詢，不用資料檔的數字猜。
- 額度依 SerpApi 帳單週期重置，重置日以帳戶回報的 `plan_renewal_date` 為準，不是每月 1 號。
- 接近硬上限自動停查並在網頁顯示狀態；不超支、不自動升級付費方案。
- 重試最多 1 次，只重試網路錯誤或伺服器錯誤；認證失敗、額度不足、查無航班不重試。
- 回程明細（departure_token）與訂票選項（booking_token）各多花 1 次查詢，目前都不查，省額度。

## 幣別與比價規則

三市場（gl=tw/jp/th）統一以 `currency=TWD` 查詢，只變換市場。
網頁顯示的是「各市場最低價」，不同市場可能是不同航班，不是同一班機比價。

## 通知

目前只有網頁顯示狀態（低於目標價亮綠光＋「可以買了」、到硬上限顯示停查、資料過期顯示過期）。
沒有推播通知；Actions 執行失敗是否寄信取決於你的 GitHub 通知設定，不保證收到。
推播通知留到第三階段再定。

## 檔案

- `index.html`：靜態頁面，讀 `data/prices.json` 顯示。
- `config/routes.json`：航線與額度設定。
- `scripts/fetch_prices.py`：查價程式（只用 Python 標準函式庫）。
- `.github/workflows/fetch-prices.yml`：每日排程＋手動觸發，先跑假資料測試再查價。
- `data/prices.json`：查價結果（由排程更新，不要手改價格）。
- `tests/test_fetch_prices.py`：假資料與額度守門測試，不呼叫真實 API。

## 誠實原則

- 查不到就顯示錯誤或資料過期，不編造價格、不用範例價格充數。
- 顯示價格是查詢當下來回票總價（1 位成人、經濟艙），不保證最低價、鎖價或一定買得到；
  結帳金額可能因匯率、稅費、行李與付款方式不同。
- 只用 API 查價，不爬訂票網站。
