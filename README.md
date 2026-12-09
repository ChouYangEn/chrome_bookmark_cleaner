# Bookmark Tagger

> 📖 **專案說明頁（含介面截圖與使用教學）**：https://claude.ai/artifact/18SubzXYSUBfFbkJSwWEj9
> 說明頁原始檔在 [docs/showcase/](docs/showcase/)。


把 Google / Chrome 書籤匯入一張大表格，用「注入式」JSON 標籤定義 + 本地 LLM 自動分類，
再用向量化 + PCA + 分群把書籤整理成少量資料夾。Python (Flask) + SQLite，介面簡單、功能到位。

## 快速開始
```bash
pip install -r requirements.txt
python run.py               # http://127.0.0.1:5000
```

## LLM 設定
打開導覽列 **「LLM 設定」**（`/settings`）在網頁上設定，存檔立刻生效，不用改環境變數、不用重開：
- **本機 LM Studio／Ollama**：按「LM Studio」預設後把埠號改成 LM Studio 畫面上顯示的（Developer → Server），
  「從伺服器載入模型清單」點選模型；Q6／Q8 各填一個 id，卡片上可一鍵切換量化。
- **LLMOP**（建議用 SDK 設定檔）：`llmop client add-plain` / `llmop client add` 建好設定檔後，在頁面上選設定檔名稱即可；
  key 留在 `$LLMOP_HOME`，不進本專案。也支援直接連 LLMOP 閘道的明文 `/v1`。
- 「測試連線」逐步檢查（設定檔 → 連得到 → key → 模型 → 實際送出）；工作失敗時顯示真正原因，並提供「重試」「改用＜備援來源＞重跑」，預設不會自己換來源。

設定存在 `data/llm_settings.json`（gitignore）。第一次執行會用 `.env` / 環境變數（見 `.env.example`）當初始值。
細節（逾時、思考型模型的 max_tokens、錯誤意思、API 連結換了怎麼辦）見 [docs/LLM_SETUP.md](docs/LLM_SETUP.md)。

## 頁面
| 頁面 | 功能 |
|---|---|
| **匯入** `/import` | 上傳 Chrome「匯出書籤」HTML 或 Chrome 設定檔的 `Bookmarks` JSON（可多檔），填入帳號標籤。試用：`data/sample_bookmarks.html` |
| **表格** `/` | 固定欄：名稱、網址、資料夾、帳號、加入時間；其後每一欄來自標籤定義。下拉手動修改（綠＝手動，藍＝AI，橘＝規則；🔒＝已鎖定，手動修改一定鎖定）、篩選（含來源）、排序、分頁；每欄「重新執行此欄」「補齊空白」「套用規則」；「勾選列動作」可「用 AI 重算並鎖定（覆蓋規則）」、只套用規則、解除鎖定 |
| **變更紀錄** `/history` | 每次手動修改、AI 工作、套用規則、定義遷移、回匯、刪除都分批記錄；展開看每格原本 → 改成，勾選要的項目還原（之後又改過的格子視為衝突，預設略過）。見 [docs/HISTORY.md](docs/HISTORY.md) |
| **LLM 設定** `/settings` | 來源清單（主要＋備援順序）、本機 LM Studio／Ollama、LLMOP 設定檔／閘道、模型清單與 Q6/Q8 切換、逾時與 max_tokens、五步連線測試、各來源呼叫統計 |
| **標籤定義** `/schema` | 編輯 `data/schema.json`（每欄：key、question 問句、description 準則、multi、weight、categories[name, criteria]）。儲存時自動比對差異並以確認視窗詢問：分類改名 → 是否替換既有標籤；刪除分類/欄位 → 是否清除；準則變更/新增 → 是否重跑 AI。上方顯示目前的主要 LLM 來源。另有每欄「規則」卡片：用網址／網域／IP／資料夾等條件直接決定分類（規則先於 AI），「測試規則」先預覽影響哪些書籤，見 [docs/RULES.md](docs/RULES.md) |
| **匯出 / 回匯** `/export` | 表格匯出 CSV（Excel 不亂碼）/ XLSX / JSON（可帶篩選）；統計歸納與交叉表；依標籤組成資料夾樹的書籤檔；給外部 AI 的待分類檔 + 提示詞；回匯修改後的檔案（先預覽再確認，預設不覆蓋手動標籤）；完整備份 / 還原 |
| **分群顯示** `/clusters` | 每筆書籤 → 標籤 multi-hot 向量（依權重，可加原始資料夾 / LLM embedding）→ PCA → 階層式或 KMeans 分群（自動以輪廓係數選 k）→ 依多數標籤自動命名資料夾，大群再分子資料夾。每頁 20 筆，依時間（無時間則字母）排序；2D 散佈圖；可勾選全部或部分群組匯出成書籤 HTML，直接匯入 Chrome / Firefox |

## 開發
```bash
pytest -q          # 使用 LLM_BACKEND=fake，不需模型
```
架構與模組合約見 [ARCHITECTURE.md](ARCHITECTURE.md)。
