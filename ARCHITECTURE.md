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
app/config.py              Config defaults (DB path, schema path; LLM env vars only seed llm_settings.json)
app/db.py                  sqlite3 helpers: get_db(), init_db(), query helpers
app/schema_store.py        load_schema(), save_schema(), get_dimension(key)
app/blueprints/
    importer.py            /import            (Agent A)
    table.py               /  and /api/table*  (Agent A)
    schema.py              /schema, /api/schema*  (Agent B)
    jobs.py                /api/jobs*  (classify, retry, cancel)
    settings.py            /settings (LLM 設定) and /api/llm/* (settings, test, models, profiles, slot, stats)
    clusters.py            /clusters, /api/clusters*  (Agent C)
    rules.py               /api/rules/preview (dry-run of a column's rules)
    history.py             /history 變更紀錄 and /api/history/* (batches, restore preview/apply, purge)
app/services/
    bookmark_import.py     parse Netscape HTML + Chrome JSON  (A)
    tags.py                tag read/write/rename/delete/lock helpers; every change is logged to history
    rules.py               declarative rule engine (pure, no Flask): fields, ops, validation, col: topo order
    resolve.py             per-cell pipeline: locked > rules > ai > default (resolve_cell, decide_write)
    history.py             change_batches/change_log: batch context, logging, conflict-aware restore
    schema_diff.py         diff old/new schema → migration proposals (B)
    classifier.py          build prompt, call LLM, parse answer (B)
    job_runner.py          background thread jobs with progress + LLM failure policy (kind_hint)
    llm_settings.py        data/llm_settings.json store: sources list, primary, auto_fallback (seeded from env)
    llm_runtime.py         build a client per job/request, llm_calls logging, stats, 5-step connection test
    page_fetch.py          optional fetch of page title/description (B)
    vectorize.py           bookmark → feature vector (C)
    clustering.py          PCA + clustering + folder naming (C)
app/llm/
    base.py                LLMClient interface, LLMError(kind_hint…), empty-reply ladder for thinking models
    errors.py              HTTP / requests / llmop SdkError -> LLMError with kind_hint (INTEGRATION_GUIDE 2.5)
    sources.py             source dict schema, defaults (timeouts per kind), validation, legacy env conversion
    openai_compat.py       local_openai + llmop_http: OpenAI-compatible HTTP
    llmop_adapter.py       llmop_profile: llmop.sdk Client.from_profile (per job; re-create on link_changed)
    presets.py             legacy LM Studio / Ollama presets (seeding)
    __init__.py            get_llm_client(source_dict | legacy_config) factory
app/templates/base.html    shared layout with nav: 表格 | 匯入 | 標籤定義 | LLM 設定 | 分群顯示 | 匯出 | 變更紀錄
data/schema.json           the injected tag schema (editable on /schema)
data/app.db                sqlite (gitignored; tables bookmarks, tags, jobs, llm_calls)
data/llm_settings.json     per-user LLM sources (gitignored; may hold an API key typed in the UI)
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
  source TEXT NOT NULL,         -- 'manual' | 'rule' | 'ai' | 'default'
  confidence REAL NULL,
  updated_at TEXT NOT NULL,
  rule_id TEXT NULL,            -- rule id(s) behind a 'rule' value
  locked INTEGER NOT NULL DEFAULT 0,  -- 1 = user decision; normal runs skip it (manual edits are always locked)
  PRIMARY KEY(bookmark_id, dim_key))
change_batches(id, ts, actor, title, job_id, count, note)          -- see docs/HISTORY.md
change_log(id, batch_id, ts, kind tag|bookmark|schema, bookmark_id, dim_key,
           old_value/old_source/old_locked/old_rule_id/old_confidence,
           new_value/new_source/new_locked/new_rule_id/new_confidence, reverted_by)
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

Schema v2 (backward compatible; validate_schema fills defaults and sets version 2) adds per dimension:
`type` ("category"), `resolvers` (default ["rules","ai"] if rules else ["ai"]), `rules` (≤500),
`rule_mode` ("first" | "all"), `default` (category name or null). Rules are validated on save
(unique ids, existing categories, depth ≤ 8, regex ≤ 500 chars and compiles, no col: cycles).
Syntax, fields, ops and precedence: docs/RULES.md.

## Precedence & locks
locked cell (any source) > rules > ai > default. Manual edits are locked. Jobs, schema reruns and
rule applies skip locked cells unless `overwrite_locked` (old name `overwrite_manual`). A `rule` cell whose
rule no longer matches is cleared and falls through. User-directed override: classify with
`resolvers:["ai"], lock:true` (table 「勾選列動作」) writes ai+locked, so later rule runs keep it.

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
  only_missing: bool=true, fetch_pages: bool=false, source?: LLM source name,
  resolvers?: ["rules"|"ai"], lock?: bool, overwrite_locked?: bool} → {job_id}
  (no "ai" in resolvers → no LLM client, runs inline; GET job adds `batch` = its history batch)
  (dim_key null = all dimensions; this is what “重新執行此欄位” calls with only_missing=false)
- GET `/api/jobs/<id>` → job row (+ `source`, `note`, `failure` {kind_hint, code, message, source, retry_after},
  and when failed: `fallback_options` [source names], `can_retry`); GET `/api/jobs` → recent jobs
- POST `/api/jobs/<id>/retry` {source?} → {job_id}: resume a stopped job (same or explicitly chosen source)
- POST `/api/jobs/<id>/cancel`
Locked cells (all manual tags) are never overwritten unless `overwrite_locked: true` (`overwrite_manual` still accepted).
- POST `/api/rules/preview`, POST `/api/table/lock`, `/api/history/*`: see docs/RULES.md and docs/HISTORY.md.

## LLM interface (app/llm/base.py)
```python
class LLMClient(Protocol):
    def complete(self, prompt: str, *, system: str | None = None,
                 temperature: float | None = None, max_tokens: int | None = None) -> str: ...
    def embed(self, texts: list[str]) -> list[list[float]] | None: ...  # None if unsupported (e2e)
    # real clients also: list_models() -> [{"id", "context_length"}], me()
get_llm_client(source_dict) -> LLMClient       # by source["type"]
get_llm_client(legacy_config) -> LLMClient     # LLM_BACKEND=fake|openai_compat|llmop (tests / back-compat)
llm_runtime.build_client(app.config, source_name_or_id=None) -> (client, source)  # what the app uses
```
Sources are edited on `/settings` and stored in `data/llm_settings.json` (see docs/LLM_SETUP.md for the
format). Types: `local_openai`, `llmop_profile`, `llmop_http`, `fake`. max_tokens defaults to 8192 per source;
empty replies are retried with 16384 / 32768. Errors are `LLMError` with `kind_hint` (auth, rate, quota,
timeout, offline, server, link_changed, trust, bad_request, unknown); `LLMConnectionError` = offline.
The job runner stops on auth/link_changed/trust/bad_request, waits on short rate limits, retries
offline/server twice, and never switches source unless the user clicks 「改用＜來源＞重跑」 or enabled
auto_fallback (never for trust). Every chat attempt is logged to `llm_calls` (no content, no keys).
`fake` returns the first category deterministically — used by tests (conftest: LLM_BACKEND=fake).

## Tag helpers (app/services/tags.py — Agent A)
```python
get_tags(db, bookmark_ids=None) -> dict[int, dict[str, dict]]   # {bid: {dim: {value, source, confidence}}}
set_tag(db, bookmark_id, dim_key, value, source='manual', confidence=None, *, locked=None, rule_id=None)
write_cell(db, bookmark_id, dim_key, state|None)   # exact state (used by restore)
set_locked(db, bookmark_id, dim_key, locked) -> bool
# wrap writes in `with history.batch(db, actor, title): ...` to group them in 變更紀錄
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
