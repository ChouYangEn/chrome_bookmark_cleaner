# Bookmark Tagger

把 Google / Chrome 書籤匯入一張大表格，用「注入式」JSON 標籤定義 + 本地 LLM 自動分類，
再用向量化 + PCA + 分群把書籤整理成少量資料夾。Python (Flask) + SQLite，介面簡單、功能到位。

## 快速開始
```bash
pip install -r requirements.txt
cp .env.example .env        # 設定 LLM_PROVIDER (lmstudio/ollama)、LLM_QUANT (q6/q8)、模型名稱
python run.py               # http://127.0.0.1:5000
```
先在 LM Studio（預設 :1234）或 Ollama（預設 :11434）載入 Qwen 模型。
詳細設定（含 LLMOP 閘道）見 [docs/LLM_SETUP.md](docs/LLM_SETUP.md)。

## 四個頁面
| 頁面 | 功能 |
|---|---|
| **匯入** `/import` | 上傳 Chrome「匯出書籤」HTML 或 Chrome 設定檔的 `Bookmarks` JSON（可多檔），填入帳號標籤。試用：`data/sample_bookmarks.html` |
| **表格** `/` | 固定欄：名稱、網址、資料夾、帳號、加入時間；其後每一欄來自標籤定義。下拉手動修改（綠＝手動，藍＝AI）、篩選、排序、分頁；每欄「重新執行此欄」「補齊空白」，全部空白/勾選列執行 AI |
| **標籤定義** `/schema` | 編輯 `data/schema.json`（每欄：key、question 問句、description 準則、multi、weight、categories[name, criteria]）。儲存時自動比對差異並以確認視窗詢問：分類改名 → 是否替換既有標籤；刪除分類/欄位 → 是否清除；準則變更/新增 → 是否重跑 AI。也可測試 LLM 連線、列出伺服器模型 |
| **匯出 / 回匯** `/export` | 表格匯出 CSV（Excel 不亂碼）/ XLSX / JSON（可帶篩選）；統計歸納與交叉表；依標籤組成資料夾樹的書籤檔；給外部 AI 的待分類檔 + 提示詞；回匯修改後的檔案（先預覽再確認，預設不覆蓋手動標籤）；完整備份 / 還原 |
| **分群顯示** `/clusters` | 每筆書籤 → 標籤 multi-hot 向量（依權重，可加原始資料夾 / LLM embedding）→ PCA → 階層式或 KMeans 分群（自動以輪廓係數選 k）→ 依多數標籤自動命名資料夾，大群再分子資料夾。每頁 20 筆，依時間（無時間則字母）排序；2D 散佈圖；可勾選全部或部分群組匯出成書籤 HTML，直接匯入 Chrome / Firefox |

## 開發
```bash
pytest -q          # 使用 LLM_BACKEND=fake，不需模型
```
架構與模組合約見 [ARCHITECTURE.md](ARCHITECTURE.md)。
