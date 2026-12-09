# 變更紀錄與選擇性還原（/history）

不是 Ctrl+Z 一鍵全部復原，而是：**看得到改過什麼，再自己挑要還原哪些。**

## 記錄什麼

所有標籤寫入都經過 `app/services/tags.py` 的寫入函式（`set_tag` / `clear_tag` / `write_cell` / `set_locked` /
`rename_value` / `clear_value` / `drop_dimension`），每一次**真正的改變**（值、來源、鎖定、規則 id 有變）都記一筆；
沒有改變的寫入不記。紀錄依「批次」分組：

| 動作來源（actor） | 例子 |
|---|---|
| `manual` | 表格手動修改（同一段操作 60 秒內合併成一批「手動修改」） |
| `ai_job` / `rules` | AI 分類工作、套用規則（標題含工作代號，例如「套用規則 content_type（工作 ab12）」） |
| `lock` / `unlock` | 鎖定 / 解除鎖定 |
| `schema_apply` | 儲存標籤定義：分類改名、清除、刪除欄位資料，並保存**修改前後的 schema.json 快照** |
| `reimport` | 匯出頁的回匯 / 合併還原備份 |
| `delete` | 刪除書籤、清空所有資料、以備份取代（書籤整列＋所有標籤以 JSON 保存，可還原） |
| `restore` | 還原動作本身（也可以再還原回去） |

資料表：`change_batches(id, ts, actor, title, job_id, count, note)`、
`change_log(id, batch_id, ts, kind tag|bookmark|schema, bookmark_id, dim_key, old_value, old_source, old_locked, old_rule_id,
old_confidence, new_value, new_source, new_locked, new_rule_id, new_confidence, reverted_by)`。

## 怎麼還原

1. 打開 **變更紀錄**，用欄位、書籤（#id 或名稱 / 網址）、動作來源、日期篩選；可隱藏已全部還原的批次。
   表格每列的「歷史」連結會直接篩選那筆書籤；工作完成後表格右下角也有「查看這次的變更 / 還原」。
2. 展開一批：每一格「原本 → 改成」、目前的值與狀態（可還原 / 之後又改過 / 已還原 / 書籤已刪除）。
3. 勾選項目按「還原所選」，或「還原整批」。會先顯示預覽（幾項會還原、幾項衝突、幾項已還原過），確認後才寫入。
4. **衝突**：那一格現在的值和這次「改成」的值不同（之後又被改過），預設略過；要蓋過去請勾「仍要覆蓋」。
5. 還原會把舊的值、來源、鎖定狀態、規則 id、信心值**原樣**寫回，並成為新的一批「還原：＜原標題＞」，被還原的項目標記為已還原。

標籤定義的快照不在這裡直接覆蓋：按「載入修改前版本」會在標籤定義頁載入那個版本，按「儲存」時照常比對差異、逐項詢問。

保留：預設全部保留；「清除 90 天前的紀錄」會刪掉較舊的批次（之後就不能還原它們）。

## API

- `GET /api/history/batches?dim=&bookmark=&actor=&from=&to=&show_reverted=1&page=&limit=`
- `GET /api/history/batches/<id>?bookmark=&dim=` → 批次與每一項（含 `current`、`conflict`）
- `GET /api/history/schema/<entry_id>` → `{old, new}` schema 快照
- `POST /api/history/restore/preview` `{entry_ids | batch_id}` → `{counts: {ok, conflict, reverted, missing, schema}, entries}`
- `POST /api/history/restore` `{entry_ids | batch_id, force_conflicts}` → `{restored, skipped, batch_id}`
- `POST /api/history/purge` `{days: 90}`

限制：以備份「取代」時，新建立的書籤不會逐筆記錄（被取代掉的舊書籤有完整快照可還原，但若同一 id 已被新書籤佔用，會顯示無法還原）。
匯入書籤（新增列）本身不記錄，只記錄標籤與刪除。
