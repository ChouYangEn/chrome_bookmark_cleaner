# LLM 設定

AI 分類要一個 LLM。**請直接在網頁上設定：導覽列「LLM 設定」（`/settings`）**。存檔後立刻生效，下一個工作就用新設定，不用重開程式。

設定存在 `data/llm_settings.json`（可用 `LLM_SETTINGS_PATH` 改位置）。這個檔是**這台電腦自己的狀態**，已列在 `.gitignore`，不會進 repo。
第一次執行、這個檔還不存在時，頁面會用舊的環境變數／`.env`（`LLM_BACKEND`、`LLM_*`、`LLMOP_*`）帶入初始值，按一次「儲存設定」之後就以網頁為準。

---

## 1. 來源（sources）

「來源」是一組有名字的連線設定。可以有好幾個，排成一張清單：

- 一個是**主要來源**（卡片上標「主要」），AI 分類預設用它。
- **清單順序＝備援順序**（↑↓ 調整）。勾「可當備援」的來源，才會出現在失敗時的「改用＜來源＞重跑」按鈕上，也才會被自動備援使用。
- 「失敗時自動改用備援來源」預設**關閉（問過才換）**。見第 6 節。

三種來源：

| 類型 | 用在 | 本專案存什麼 |
|---|---|---|
| **LLMOP 設定檔**（建議用於 LLMOP） | 用 `llmop` SDK 設定檔連 LLMOP（明文或加密） | 只有**設定檔名稱**（key 在 `$LLMOP_HOME/client/<名稱>/`） |
| **本機 LM Studio／Ollama** | 同一台電腦上的 OpenAI 相容伺服器（LM Studio、Ollama、llama.cpp） | 網址（＋選填 key） |
| **LLMOP 閘道（明文 HTTP）** | 沒裝 `llmop` 套件、或用本機閘道 `127.0.0.1:8781` | 網址＋key（key 只存在本機設定檔，畫面只顯示遮罩；也可改從環境變數讀） |

每個來源共通的欄位：

| 欄位 | 說明 |
|---|---|
| 主要模型 | 可以打字，或按「從伺服器載入模型清單」點選（有 `context_length` 會一起顯示）。留空＝由伺服器決定（LM Studio 用目前載入的模型） |
| Q6 模型／Q8 模型 | 選填。填了之後卡片上出現「主要模型｜Q6｜Q8」切換鈕，一鍵換量化（立刻存檔）。名稱照伺服器清單上的 id 填 |
| 逾時（秒） | 每個來源各一個值，見第 4 節 |
| max_tokens | 預設 **8192**，見第 5 節 |
| temperature | 分類建議 0 |
| 啟用／可當備援 | |

---

## 2. LM Studio（本機）

1. LM Studio 載入模型（例如 Qwen3 的 Q6_K 或 Q8_0），到 **Developer → Server** 按 Start Server。
2. 「LLM 設定」→「＋ 本機 LM Studio／Ollama」→ 按「LM Studio」預設（`http://127.0.0.1:1234/v1`）。
   **埠號以 LM Studio 畫面為準**：畫面上不是 1234 就改成畫面上的數字（網址要以 `/v1` 結尾）。
3. 按「從伺服器載入模型清單」，點你要的模型；Q6、Q8 各填一個 id，之後就能在卡片上切換。
4. 按「測試連線」→「儲存設定」。

測試第 2 步顯示「連不到 http://127.0.0.1:1234/v1。請確認 LM Studio／Ollama 已啟動並開啟 Server，且埠號與畫面上顯示的一致」
就是 Server 沒開或埠號不對。

Ollama：按「Ollama」預設（`http://127.0.0.1:11434/v1`），模型填 `ollama list` 的名稱（例如 `qwen3:8b-q8_0`）。
Ollama 預設 context 很小，超過會**靜默截掉前面的內容**；書籤分類的提示很短，通常沒影響。

---

## 3. LLMOP（LocalLLMOutsiderProvider）

照 LLMOP 的整合指南（`docs/INTEGRATION_GUIDE.md` 2.1），**建議用 SDK 設定檔**：key 不進本專案、錯誤已分類好、也能走加密。

### 3.1 LLMOP 設定檔（建議）

需要 `llmop` 套件（不在 PyPI）：

```bash
pip install "localllm-outsider-provider[sdk] @ https://github.com/ChouYangEn/LocalLLMOutsiderProvider/releases/download/v0.4.0a4/localllm_outsider_provider-0.4.0a4-py3-none-any.whl"
```

用**跑本程式的同一個使用者**，在終端機建立設定檔（key 在終端機提示輸入，不會出現在本專案裡）：

```bash
# 明文（服務提供者給你 API 連結＋key）
llmop client add-plain --profile home --api-link <API_LINK>

# 加密（建議）：先 prepare，把印出的 public_key 交給服務提供者，拿回 API 連結、key 與解密端指紋
llmop client prepare --profile home
llmop client add --profile home --api-link <API_LINK> --fingerprint <指紋> --test
```

然後「LLM 設定」→「＋ LLMOP 設定檔（建議）」→ 下拉選 `home`（旁邊會標明文／加密）→ 測試連線 → 儲存。

- 設定檔放在 `$LLMOP_HOME/client/<名稱>/`（沒設 `LLMOP_HOME` 時是家目錄下的 `.llmop`）。本程式用別的使用者執行（例如 Windows 服務）會找不到設定檔
  （`profile_not_found`），這時在來源的「LLMOP_HOME」欄填設定檔所在的資料夾。
- 本程式**不會**替你呼叫 `forget()`，也不會碰簽章私鑰。
- 每個工作都重新 `Client.from_profile(...)`，所以別的程式或指令改了設定檔（例如 `set-link`），下一個工作就讀得到。

### 3.2 API 連結換了

快速通道的網址每次重開都會換。收到 `link_changed`（工作停下來，訊息寫「API 連結已更換」）時：

- **設定檔來源**：在來源卡片的「更換 API 連結」貼上新連結（不用加 `/v1`）→「更換連結」。等同 `llmop client set-link --profile <名稱> <新連結>`，
  key、指紋、簽章金鑰都不用動。**每個設定檔各換一次**（明文一個、加密一個就換兩次）。
- **閘道（明文 HTTP）來源**：把網址改成 `<新連結>/v1` 再儲存。不用重開程式。

本程式收到 `link_changed` 時會先丟掉舊的 SDK Client、重讀設定檔再試一次，還是一樣才停下來告訴你。

### 3.3 LLMOP 閘道（明文 HTTP）

- 同一台電腦的閘道：按「本機閘道 8781」（`http://127.0.0.1:8781/v1`），`server.local_keyless: true` 時免 key。
- 經通道：按「通道：<API_LINK>/v1」貼上 API 連結，填 key（`sk-llop-...`）。key 只存在 `data/llm_settings.json`（gitignore），
  畫面只顯示遮罩；不想存檔就在「或從環境變數讀取」填環境變數名稱（例如 `LLMOP_API_KEY`）。
- 明文內容閘道與 Cloudflare 都看得到；只能加密的 key 會回 403 `encryption_required`（**表示 key 是有效的**），請改用加密設定檔。

---

## 4. 逾時

每個來源各一個值：

| 來源 | 預設 | 上限 | 為什麼 |
|---|---|---|---|
| 本機 LM Studio／Ollama、本機閘道 8781 | 600 秒 | 3600 | 沒有中繼站 |
| 明文經通道（閘道 HTTP 非本機、明文設定檔） | **95 秒** | **100** | 非串流請求超過約 100 秒 Cloudflare 一定回 524，設再長也沒有用 |
| 加密設定檔 | 600 秒 | 1800 | 加密走輪詢，不受 100 秒限制 |

設定檔來源的逾時留空＝自動（依設定檔是明文或加密）。

錯誤訊息分得出三種「太久」：

- **被中繼站切斷**（HTTP 524）：「回答太久，被中繼站（Cloudflare）在約 100 秒切斷…調長逾時沒有用」→ 改用加密來源或縮短回答。
- **本程式的逾時到了**：「等了 N 秒還沒好（這是本程式的逾時設定，可以在 LLM 設定裡調長）」。
- **伺服器那邊沒回**（504 `backend_timeout`、502）：「服務提供者那邊的模型沒有回應，請通知他」。

---

## 5. 會先思考的模型（Qwen3 等）

- 每次呼叫都明確送 `max_tokens`（來源設定，預設 **8192**；不要設成 1024）。思考型模型簡單問題也常先想 1500–3500 個 token，
  上限太小時 `content` 是空的、`finish_reason` 是 `length`，不會有錯誤。
- 回空白（去掉 `<think>…</think>` 後是空的）或 `finish_reason=length` 時，自動用 **16384、32768** 再試，最多 2 次；
  工作列會顯示「模型沒回出字，正在用更大的上限重試（第 N 次）」。
- 明文經通道：重試前先用量到的速度（每個來源的 token／秒滾動平均，還沒量到時當 35）估時間，超過約 95 秒就不重試，
  直接說「請改用加密來源」。
- 加大上限後輸出 token 數沒有變多 → 停止並說「服務提供者限制了單次輸出」。

---

## 6. 失敗時

工作照錯誤種類（LLMOP 的 `kind_hint`）處理：

| 種類 | 意思 | 工作怎麼做 |
|---|---|---|
| `auth` | key 過期／撤銷／暫停／打錯 | **立刻停**：「key 不能用，請聯絡服務提供者」 |
| `link_changed` | API 連結換了（秘密路徑回非 JSON 的 404） | **立刻停**：「API 連結已更換…到 LLM 設定更換連結」 |
| `trust` | 簽章／指紋不符（加密） | **立刻停**，而且**不會自動換來源** |
| `bad_request` | 模型不存在、key 只能加密（`encryption_required`，key 其實有效）、設定檔找不到、電腦時間不準… | **立刻停**，照錯誤碼說明怎麼修（`context_length_exceeded` 只跳過那一筆） |
| `rate`／`quota` | 額度暫時用完 | `Retry-After` ≤ 60 秒就等完自動重試；更久就停：「額度暫時用完，約 N 分鐘後恢復」 |
| `offline`／`server` | 連不上、伺服器出錯 | 隔幾秒重試 2 次，還不行就停 |
| `timeout`／`unknown` | 單筆太久、模型一直沒回字… | 記成那一筆的錯誤、繼續；連續 3 筆失敗才停 |

停下來時，表格頁與標籤定義頁的工作列會顯示「＜來源＞沒有完成這個工作」＋真正的原因＋按鈕：

- **重試**：同一個來源再跑。
- **改用＜備援來源＞重跑**：只列出勾了「可當備援」的來源；你按了才會把書籤送過去。

未完成的項目都還在：重跑會從停下的地方接著做（「補齊空白」本來就只做沒標的；「重新執行此欄」會跳過已完成的那幾筆）。
「失敗時自動改用備援來源」打開時會自動換（工作列寫明換成哪一個、為什麼），**`trust` 錯誤除外**。

API：`POST /api/jobs/classify {"source": "<來源名稱>"}` 指定來源；`POST /api/jobs/<id>/retry {"source": ...}` 重跑。

---

## 7. 連線測試

每張來源卡片的「測試連線」照順序做五步，前一步沒過就停，並說是哪一步：

1. **設定檔存在**（只有設定檔來源）
2. **連得到、連結沒換**（`/v1/models` 或 `client.models()`）
3. **key 有效**（`/v1/me` 或 `client.me()`，不花額度；本機伺服器跳過）
4. **有模型**（清單是空的就失敗；設定的模型不在清單裡會警告）
5. **真的送得出去**：送一筆 `max_tokens=1` 的 `ping`，**回空白也算通過**。這一步會花一點點額度，所以 LLMOP 來源預設不勾「包含實際送出測試」，本機來源預設勾。

---

## 8. 紀錄與統計

每次呼叫記一筆到資料庫的 `llm_calls`：時間、來源、秒數、prompt／completion token 數、`finish_reason`、失敗時的 `kind_hint` 與 `code`。
**不記對話內容、不記 key。** 設定頁每張卡片顯示：呼叫次數、成功率、平均秒數、token／秒、最近一次錯誤。

---

## 9. 環境變數（只當初始值）

`data/llm_settings.json` 不存在時，用下面的值產生初始設定（見 `.env.example`）。存過一次之後就不再讀它們。

| 變數 | 用途 |
|---|---|
| `LLM_SETTINGS_PATH` | 設定檔位置（預設 `DATABASE` 同資料夾的 `llm_settings.json`） |
| `LLM_BACKEND` | `openai_compat`（本機來源）／`llmop`／`fake`（測試） |
| `LLM_PROVIDER`、`LLM_QUANT`、`LLM_MODEL_Q6`、`LLM_MODEL_Q8`、`LLM_BASE_URL`、`LLM_MODEL`、`LLM_API_KEY`、`LLM_TIMEOUT` | 本機來源的初始值 |
| `LLMOP_PROFILE`、`LLMOP_HOME` | 有 `LLMOP_PROFILE` → 初始來源是 LLMOP 設定檔 |
| `LLMOP_BASE_URL`、`LLMOP_API_KEY`、`LLMOP_MODEL`、`LLMOP_TIMEOUT` | 否則 → LLMOP 閘道（明文 HTTP）；key 若來自環境變數，只記變數名稱（`api_key_env`），不抄進檔案 |
| `LLM_RETRY_DELAY` | 連不上／伺服器錯誤時重試的間隔秒數（預設 3） |

`data/llm_settings.json` 的格式：

```json
{
  "version": 1, "revision": 3, "primary": "773ce473", "auto_fallback": false,
  "sources": [
    {"id": "773ce473", "name": "LM Studio", "type": "local_openai", "enabled": true,
     "base_url": "http://127.0.0.1:1234/v1", "api_key": "", "api_key_env": "",
     "profile": "", "llmop_home": "",
     "model": "qwen3-8b", "model_q6": "qwen3-8b@q6_k", "model_q8": "qwen3-8b@q8_0", "active_slot": "q6",
     "timeout": 600, "max_tokens": 8192, "temperature": 0.0, "allow_as_fallback": false},
    {"id": "a1b2c3d4", "name": "LLMOP（home）", "type": "llmop_profile", "profile": "home", "timeout": null,
     "max_tokens": 8192, "allow_as_fallback": true, "...": "..."}
  ]
}
```

`type`：`local_openai`｜`llmop_profile`｜`llmop_http`（`fake` 只給測試用）。`active_slot`：`""`（用 `model`）｜`q6`｜`q8`。
