# 欄位規則（ruler）與決定順序

每一個標籤欄位（schema 的 dimension）都可以有自己的**規則**：用網址、網域、IP、資料夾、標題、
加入日期、其他欄位的值等條件，直接決定分類，不用問 AI。規則是純資料（JSON），由
`app/services/rules.py` 解讀執行，**不會 eval／exec 任何程式碼**。

在 **標籤定義** 頁（`/schema`）下方「欄位規則」區，每一欄一張卡片：規則清單（id、名稱、條件摘要、動作、
啟用開關、命中數）、規則 JSON 編輯框、「測試規則」（預覽會影響哪些書籤，不寫入資料）。按頁面上方「儲存」才生效；
儲存時會問「欄位『X』的規則已變更，將影響 N 筆（其中 M 筆已鎖定，不會更動）。是否立即套用規則？」——
按確定就立刻套用（只跑規則，不呼叫 AI，幾毫秒完成）。

## 決定順序（優先權）

```
          ┌──────────────────────────────┐
  一格 →  │ 🔒 已鎖定？（你的決定）         │── 是 ──→ 維持不動（除非勾「也覆蓋已鎖定的格子」）
          └──────────────┬───────────────┘
                         否
          ┌──────────────▼───────────────┐
          │ 規則（依欄位 rules 順序）       │── 有符合 ──→ 寫入，來源「規則」＋規則 id
          └──────────────┬───────────────┘
                     沒有符合（原本是「規則」的格子會被清掉）
          ┌──────────────▼───────────────┐
          │ AI（LLM）                      │── 有答案 ──→ 寫入，來源「AI」＋信心值
          └──────────────┬───────────────┘
                     沒答案
          ┌──────────────▼───────────────┐
          │ 預設值（欄位 default）          │──→ 寫入，來源「預設」（只填空格或取代規則／預設值）
          └──────────────────────────────┘
```

- **手動修改一定鎖定**：在表格下拉修改的格子 `source=manual, locked=1`。舊資料庫升級時，既有的手動標記也會變成鎖定。
- **鎖定不限來源**：AI 或規則的格子也可以鎖（表格格子右側的 🔓／🔒 小圖示一點即切換）。
- 一般執行（「重新執行此欄」、「AI 分類全部空白欄位」、標籤定義變更後的重跑、套用規則）**都會跳過鎖定的格子**，
  除非你明確勾選「也覆蓋已鎖定的格子」（舊參數 `overwrite_manual` 仍可用，等同 `overwrite_locked`）。
- 「只補空白」（only_missing）的意思不變：有值的格子一律不動。

### 讓 AI 覆蓋規則（你的決定凌駕規則）

表格勾選幾列 →「勾選列動作」→ 選欄位（或全部欄位）→
- **用 AI 重算並鎖定（覆蓋規則）**：只問 AI，結果寫成 `source=ai, locked=1`。之後再套用規則、重新執行此欄，都不會改回來。
- **只套用規則**：不呼叫 AI。
- **依預設流程重算**：規則 → AI → 預設值。
- **解除鎖定（交回規則／AI）**：解鎖後立即套用規則；沒有規則符合的格子維持原值，下次重算時再交給 AI。

每次動作都會記在 **變更紀錄**（`/history`，見 [HISTORY.md](HISTORY.md)），可以挑格子還原。

## Schema v2 欄位

```json
{
  "key": "place", "question": "在哪裡用的？", "multi": false, "weight": 1.0,
  "categories": [{"name": "實驗室內網"}, {"name": "學校"}, {"name": "其他"}],
  "type": "category",
  "resolvers": ["rules", "ai"],
  "rules": [ ... ],
  "rule_mode": "first",
  "default": null
}
```

| 欄位 | 預設 | 說明 |
|---|---|---|
| `type` | `"category"` | 目前只支援分類欄位 |
| `resolvers` | 有規則：`["rules","ai"]`；沒有：`["ai"]` | 依序嘗試的決定方式。只要規則、不要 AI：`["rules"]` |
| `rules` | `[]` | 規則陣列，最多 500 條 |
| `rule_mode` | `"first"` | `first`：第一條符合的規則決定（該規則寫 `"stop": false` 才繼續看下一條）。`all`：所有符合的規則都套用（`add` 會累加），遇到 `"stop": true` 才停 |
| `default` | `null` | 都沒決定時用的分類（必須是此欄位的分類） |

v1 的 schema.json 照常載入、行為完全不變（沒有規則 = 只有 AI）；存檔時補上預設值並把 `version` 改成 2。
在規則卡片第一次加入規則時，若 `resolvers` 沒有 `rules`，編輯器會自動把它加到最前面。

## 規則格式

```json
{"id": "r1", "name": "說明（選填）", "enabled": true, "when": 條件, "then": 動作, "stop": true}
```

- `id`：同一欄位內唯一，會寫進格子的 `rule_id`（表格滑鼠停留可看到）。
- `enabled: false` 暫停這條規則。
- `then`：`{"set": "分類"}`；可複選欄位也可以 `{"add": ["分類A", "分類B"]}`。分類名稱必須存在。

### 條件

葉節點：`{"field": 欄位, "op": 運算子, "value": 值, "case": false}`

組合：`{"all": [條件…]}`（全部成立）、`{"any": [條件…]}`（任一成立）、`{"not": 條件}`（不成立）。最多巢狀 8 層。

### 可用欄位（field）

| field | 內容 |
|---|---|
| `url` | 完整網址 |
| `scheme` | `https`、`http`… |
| `host` | 主機名稱（小寫），例如 `www.csie.ntu.edu.tw`、`140.112.180.152` |
| `domain` | 主網域：最後兩段；常見二級網域（`.edu.tw` `.com.tw` `.co.jp` `.ac.uk`…）取最後三段，例如 `ntu.edu.tw` |
| `port` | 埠號（沒寫則為空字串） |
| `path` / `query` | 路徑 / 查詢字串 |
| `title` / `folder` / `account` | 名稱 / 資料夾路徑（`Bar/Dev/Python`）/ 帳號 |
| `added_at` | 加入時間（ISO-8601） |
| `page_summary` | 抓取的網頁摘要（若有） |
| `col:<key>` | 另一欄**目前**的值（清單）。被引用的欄位會先算；互相引用形成循環時存檔會失敗並列出循環路徑 |

### 運算子（op）

| op | 說明 |
|---|---|
| `contains` `startswith` `endswith` `equals` | 字串比對，預設不分大小寫（`"case": true` 區分）。value 可給清單（任一符合） |
| `in` | 欄位值等於清單中任一項 |
| `regex` | 正規表示式搜尋（長度 ≤ 500，存檔時編譯檢查）；比對內容截到 4KB |
| `domain_is` | host 等於該網域或是它的子網域（`github.com` 符合 `gist.github.com`，不符合 `github.com.evil.io`） |
| `ip_in` | host 是 IP，且在清單中任一 IP／CIDR 內（IPv4、IPv6 皆可）。**不查 DNS**，主機名稱一律不符合 |
| `folder_under` | 資料夾路徑以這些段落開頭（`Bar/Dev` 符合 `Bar/Dev/Python`，不符合 `Bar/Devops`） |
| `has` | `col:<key>` 含有某分類（可複選欄位） |
| `empty` / `not_empty` | 沒有值 / 有值（不需 value） |
| `before` / `after` | 日期比較（用在 `added_at`），value 為 ISO 日期，例如 `2024-01-31` |

### 安全限制

純資料直譯；正規表示式預先編譯並快取。若安裝了 `regex` 套件（requirements 中為選用），每次比對有 0.1 秒逾時；
沒有安裝時，會拒絕典型的「災難性回溯」寫法（重複的群組裡又有重複或「|」，例如 `(a+)+`、`(a|aa)*`）。

## 範例

```json
{"id": "lab-ip", "when": {"field": "url", "op": "contains", "value": "140.112.180.152"},
 "then": {"set": "實驗室內網"}}

{"id": "ntu", "when": {"any": [
    {"field": "host", "op": "ip_in", "value": ["140.112.0.0/16"]},
    {"field": "host", "op": "domain_is", "value": "ntu.edu.tw"}]},
 "then": {"set": "學校"}}

{"id": "gh", "when": {"all": [
    {"field": "host", "op": "domain_is", "value": "github.com"},
    {"field": "col:topic", "op": "equals", "value": "程式開發"},
    {"not": {"field": "folder", "op": "folder_under", "value": "Archive"}}]},
 "then": {"add": ["開源專案"]}, "stop": false}
```

第三條用在可複選欄位：主題欄是「程式開發」、網域是 GitHub、且不在 Archive 資料夾下時，加上「開源專案」，並繼續看下一條規則。
規則順序很重要：`lab-ip` 放在 `ntu` 前面，實驗室那台機器才不會被當成一般「學校」。

## API

- `POST /api/rules/preview` `{dim_key, rules?, rule_mode?, schema?, bookmark_ids?}` →
  `{matched, by_rule: {id: n}, would_change, blocked_by_lock, cleared, total, samples: [{id, title, url, old, old_source, new, rule_id}]}`（最多 20 筆，不寫入資料）。
  `rules` 可傳編輯器中尚未儲存的規則。
- `POST /api/jobs/classify` 新增 `resolvers`（例如 `["rules"]`、`["ai"]`）、`lock`、`overwrite_locked`。
  不含 `"ai"` 的執行不建立 LLM client、同步執行。
- `POST /api/schema/apply` 的 action 可帶 `{"type": "rerun", "dim": k, "resolvers": ["rules"]}`（同步完成，回傳結果與變更批次）。
- `POST /api/table/lock` `{bookmark_ids | bookmark_id, dim_key|null, locked}` 鎖定／解鎖既有格子。
