# Bookmark Tagger — Architecture & Contracts

Python (Flask) web tool: import Google/Chrome bookmarks → one big table →
LLM-assisted tagging driven by an injected JSON schema → clustering view.
UI is plain server-rendered HTML + small vanilla JS. Function over looks.

## Run
```
pip install -r requirements.txt
python run.py            # http://127.0.0.1:5000
pytest -q
```

## Layout
```
run.py                     entry point
app/__init__.py            create_app(config=None): config, db init, blueprint registration
app/config.py              Config defaults (DB path, schema path, LLM settings via env)
app/db.py                  sqlite3 helpers: get_db(), init_db(), query helpers
app/schema_store.py        load_schema(), save_schema(), get_dimension(key)
app/blueprints/
    importer.py            /import            (Agent A)
    table.py               /  and /api/table*  (Agent A)
    schema.py              /schema, /api/schema*  (Agent B)
    jobs.py                /api/jobs*          (Agent B)
    clusters.py            /clusters, /api/clusters*  (Agent C)
app/services/
    bookmark_import.py     parse Netscape HTML + Chrome JSON  (A)
    tags.py                tag read/write/rename/delete helpers (A owns; B, C use)
    schema_diff.py         diff old/new schema → migration proposals (B)
    classifier.py          build prompt, call LLM, parse answer (B)
    job_runner.py          background thread jobs with progress (B)
    page_fetch.py          optional fetch of page title/description (B)
    vectorize.py           bookmark → feature vector (C)
    clustering.py          PCA + clustering + folder naming (C)
app/llm/
    base.py                LLMClient interface  (shared, defined below)
    openai_compat.py       default backend: OpenAI-compatible HTTP (Ollama / LM Studio / llama.cpp) (B)
    llmop_adapter.py       adapter for the user's LLMOP package (Agent D, later)
    __init__.py            get_llm_client(config) factory
app/templates/base.html    shared layout with nav: 表格 | 匯入 | 標籤定義 | 分群顯示
data/schema.json           the injected tag schema (editable on /schema)
data/app.db                sqlite (gitignored)
```

## Database (sqlite, created by app/db.py:init_db)
```sql
bookmarks(
  id INTEGER PK, url TEXT NOT NULL, title TEXT, folder TEXT,  -- folder path "Bar/Dev/Python"
  account TEXT,                                               -- which Google account / source label
  added_at TEXT NULL, modified_at TEXT NULL,                  -- ISO-8601 UTC, may be NULL
  page_summary TEXT NULL,                                     -- optional fetched title/description
  created_at TEXT NOT NULL,
  UNIQUE(url, account))
tags(
  bookmark_id INTEGER REFERENCES bookmarks(id) ON DELETE CASCADE,
  dim_key TEXT NOT NULL,
  value TEXT NOT NULL,          -- category name; multi-valued dims store a JSON list string
  source TEXT NOT NULL,         -- 'ai' | 'manual'
  confidence REAL NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY(bookmark_id, dim_key))
jobs(
  id TEXT PK, kind TEXT, params TEXT(JSON), status TEXT,  -- queued|running|done|failed|cancelled
  total INTEGER, done INTEGER, error TEXT, created_at TEXT, finished_at TEXT)
```
Fixed columns in the table: 網址 url, 名稱 title, 資料夾 folder, 帳號 account
(+ time shown if present). All further columns come from schema.json.

## Schema JSON (data injection) — data/schema.json
```json
{
  "version": 1,
  "dimensions": [
    {
      "key": "topic",                       // stable id, [a-z0-9_]
      "question": "這個書籤的主題是什麼？",    // column header / LLM question
      "description": "判斷標準說明 (給 AI 的整體準則)",
      "multi": false,                        // true → may pick several categories
      "weight": 1.0,                         // weight in clustering vectors
      "categories": [
        {"name": "程式開發", "criteria": "程式語言、框架、API 文件、GitHub 專案"},
        {"name": "其他", "criteria": "都不符合時"}
      ]
    }
  ]
}
```
Category identity = name (within a dimension). Dimension identity = key.

## Schema change → migration flow (Agent B)
1. /schema page edits JSON (textarea + per-dimension form is optional).
2. On save, frontend POSTs `/api/schema/diff` {new_schema} → server returns
   `{"dimensions_added":[k], "dimensions_removed":[k],
     "categories": {dim_key: {"added":[n], "removed":[n],
                              "renamed":[[old,new]], "criteria_changed":[n]}},
     "question_changed":[k]}`
   Renames are guessed when a removed and an added category sit at the same
   index; the user can also declare them explicitly via `"renamed_from": "舊名"`
   on a category (then removed from saved JSON).
3. Frontend asks with `window.confirm()` one question per proposal, e.g.
   「是否把現有資料中的『好貓咪圖片』全部換成『小貓咪圖片』？」 → yes/no;
   removed category → 「是否清除資料中已標記為『X』的標籤？」;
   criteria/question changed or categories added → 「是否對欄位『Q』重新執行 AI 分類？」
4. POST `/api/schema/apply` {new_schema, actions:[{type:"rename",dim,old,new} |
   {type:"clear_value",dim,value} | {type:"drop_dim",dim} | {type:"rerun",dim}]}
   → saves schema, applies tag migrations in one transaction, starts rerun jobs.

## Jobs API (Agent B)
- POST `/api/jobs/classify` {dim_key?: str|null, bookmark_ids?: [int]|null,
  only_missing: bool=true, fetch_pages: bool=false} → {job_id}
  (dim_key null = all dimensions; this is what “重新執行此欄位” calls with only_missing=false)
- GET `/api/jobs/<id>` → job row; GET `/api/jobs` → recent jobs
- POST `/api/jobs/<id>/cancel`
Manual tags (source='manual') are never overwritten by AI unless `overwrite_manual: true`.

## LLM interface (app/llm/base.py)
```python
class LLMClient(Protocol):
    def complete(self, prompt: str, *, system: str | None = None,
                 temperature: float = 0.0, max_tokens: int = 512) -> str: ...
    def embed(self, texts: list[str]) -> list[list[float]] | None: ...  # None if unsupported
get_llm_client(config) -> LLMClient     # chooses backend by config LLM_BACKEND
```
Config via env: `LLM_BACKEND` (openai_compat|llmop|fake), `LLM_BASE_URL`
(resolved from `LLM_PROVIDER` preset: lmstudio → http://localhost:1234/v1 (default), ollama → http://localhost:11434/v1),
`LLM_QUANT` (q6|q8) + `LLM_MODEL_Q6`/`LLM_MODEL_Q8`, `LLM_MODEL` (overrides), `LLM_API_KEY`. See docs/LLM_SETUP.md.
`fake` backend returns the first category deterministically — used by tests.

## Tag helpers (app/services/tags.py — Agent A)
```python
get_tags(db, bookmark_ids=None) -> dict[int, dict[str, dict]]   # {bid: {dim: {value, source, confidence}}}
set_tag(db, bookmark_id, dim_key, value, source='manual', confidence=None)
clear_tag(db, bookmark_id, dim_key)
rename_value(db, dim_key, old, new) -> int     # handles JSON-list values too
clear_value(db, dim_key, value) -> int
drop_dimension(db, dim_key) -> int
```

## Clustering view (Agent C) — /clusters
- Vector per bookmark: multi-hot over (dim, category) × dim weight; optional
  LLM embedding of title+url concatenated (if client.embed works).
- Untagged dims → zero block. Standardize → PCA (n_components ≤ min(10, …)) →
  Agglomerative/KMeans; k = user input or auto (silhouette over 2..min(15,n-1)).
- Each cluster = a "folder"; name = most frequent category per dimension that
  covers ≥ 50% of members (e.g. "程式開發 · 教學"), fallback "群組 N".
- Optional second level: sub-clusters inside a large folder.
- Folder view: 20 items/page, sorted by added_at desc (fallback modified_at),
  alphabetical by title when no time. Query params: k, page, sort.
- Also show a small 2D PCA scatter (inline SVG, no JS libs needed).
- Optional export of clusters as Netscape bookmark HTML (nice-to-have).

## Conventions
- UI language: Traditional Chinese labels. Code/comments in English.
- No external CDN required; vanilla JS only.
- Every blueprint registered in app/__init__.py (already pre-registered with
  try/except-free imports — each agent owns its file).
- Tests in tests/ with pytest; use `create_app({"TESTING": True, "DATABASE": tmp, "SCHEMA_PATH": tmp, "LLM_BACKEND": "fake"})`.
