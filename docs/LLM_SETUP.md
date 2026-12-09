# LLM 設定（LLM setup）

The bookmark tagger needs an LLM for auto-tagging and, optionally, embeddings for the
cluster view. Choose the backend with `LLM_BACKEND`:

| `LLM_BACKEND` | What it talks to | Extra install |
|---|---|---|
| `openai_compat` (default) | Any OpenAI-compatible server directly (Ollama, LM Studio, llama.cpp, vLLM, OpenAI) | none |
| `llmop` | An LLMOP gateway (`llmop serve`, the LocalLLMOutsiderProvider package) in front of your local model | none for http mode; `llmop` SDK for profile mode |
| `fake` | Deterministic stub for tests | none |

All settings are environment variables (read in `app/config.py`; `python run.py` also loads
a `.env` file, see `.env.example`); they can also be passed to `create_app({...})`.

---

## 0. Quick start: local Qwen presets (LM Studio / Ollama, Q6 / Q8)

Copy `.env.example` to `.env` and start with `python run.py` — `run.py` loads `.env`
(no extra dependency; variables already set in the real environment win, empty values mean
"use the default"). `python run.py` does **not** read `.env`; use `python run.py` or
export the variables yourself.

Two settings pick the server and the model; they apply to both `openai_compat` and `llmop`:

| Variable | Default | Values |
|---|---|---|
| `LLM_PROVIDER` | `lmstudio` | `lmstudio` → `http://localhost:1234/v1`; `ollama` → `http://localhost:11434/v1` |
| `LLM_QUANT` | `q6` | `q6` → uses `LLM_MODEL_Q6`; `q8` → uses `LLM_MODEL_Q8` |
| `LLM_MODEL_Q6` / `LLM_MODEL_Q8` | placeholder per provider (below) | exact model id on your server |
| `LLM_BASE_URL` | (from `LLM_PROVIDER`) | set only to override the preset |
| `LLM_MODEL` | (from `LLM_QUANT`) | set only to override everything |

Resolution: base URL = `LLM_BASE_URL` if set, else the provider preset. Model = `LLM_MODEL`
if set, else `LLM_MODEL_Q6`/`LLM_MODEL_Q8` (by `LLM_QUANT`), else the placeholder default.

**Placeholder defaults — to be confirmed** (the exact Qwen version is not decided yet):

| Provider | q6 | q8 |
|---|---|---|
| lmstudio | `qwen/qwen3-8b` | `qwen/qwen3-8b` |
| ollama | `qwen3:8b-q6_K` | `qwen3:8b-q8_0` |

- **LM Studio** exposes one id per model; the quantization is whichever GGUF file you
  loaded. Copy the exact id from `GET http://localhost:1234/v1/models` (or from the
  /schema page, see below). If you download both Q6_K and Q8_0 files, LM Studio may list
  them under different ids (e.g. with an `@q8_0` suffix) — put each into `LLM_MODEL_Q6` /
  `LLM_MODEL_Q8`.
- **Ollama** library tags are lowercase, e.g. `qwen3:8b-q8_0`. A `q6_K` tag may not exist
  in the official library; then pull a GGUF from Hugging Face and use that name:
  `ollama pull hf.co/<user>/<Qwen3-8B-GGUF repo>:Q6_K` → `LLM_MODEL_Q6=hf.co/<user>/<repo>:Q6_K`.
  Check names with `ollama list`.

**See the exact ids:** on the **/schema** page (LLM 設定 box) press **「列出伺服器上的模型」**.
It calls `GET /api/llm/models`, which asks the configured server for `{base}/models` and
returns `{ok, ids, models, base_url, model, model_source, provider, quant,
configured_model_found, llmop_init}`. A red note means the configured model is not on the
server.

### Recipe 1 — LM Studio + Qwen Q6 (default)

1. In LM Studio download a Qwen GGUF in **Q6_K**, load it, and start the server
   (Developer tab, or `lms server start --port 1234`).
2. `.env`:
   ```ini
   LLM_BACKEND=openai_compat
   LLM_PROVIDER=lmstudio
   LLM_QUANT=q6
   LLM_MODEL_Q6=qwen/qwen3-8b     # replace with the id from /v1/models
   ```
3. `python run.py`, open http://127.0.0.1:5000/schema → 「列出伺服器上的模型」, then
   「測試 LLM 連線」.

### Recipe 2 — Ollama + Qwen Q6

1. `ollama pull hf.co/<user>/<Qwen3-8B-GGUF repo>:Q6_K` (or a library tag if one exists),
   `ollama serve`.
2. `.env`:
   ```ini
   LLM_BACKEND=openai_compat
   LLM_PROVIDER=ollama
   LLM_QUANT=q6
   LLM_MODEL_Q6=hf.co/<user>/<repo>:Q6_K   # exactly as `ollama list` shows it
   ```
3. `python run.py` and check /schema as above.

### Switching to Q8

Download/pull the Q8_0 variant (LM Studio: load the Q8_0 file; Ollama:
`ollama pull qwen3:8b-q8_0`), set `LLM_MODEL_Q8` to its id once, then switch with a
single line: `LLM_QUANT=q8` (back with `LLM_QUANT=q6`) and restart the app. With LM Studio,
if both quants share one id, switching is just loading the other file in LM Studio.

### Same presets through LLMOP

With `LLM_BACKEND=llmop` the app talks to the LLMOP gateway, and LLMOP talks to LM Studio /
Ollama. `LLMOP_MODEL` defaults to the model resolved above, so both paths agree. Create
the gateway config with the matching backend — `GET /api/llm/models` returns the exact
line in `llmop_init`, e.g.:

```bash
llmop init --backend-type lmstudio --backend-url http://127.0.0.1:1234 --model qwen/qwen3-8b
llmop init --backend-type ollama   --backend-url http://127.0.0.1:11434 --model qwen3:8b-q8_0
```

(LLMOP's own defaults for these backends are the same ports, `http://127.0.0.1:1234` and
`http://127.0.0.1:11434`, without `/v1`.) After switching quant, change the model in the
LLMOP admin page (settings → list models → save; no restart) or set `model: ""` in its
`config.yaml` so the request's model is passed through.

---

## A. Using LLMOP with a local model

LLMOP (`llmop`) is a small gateway that runs on the machine with the GPU. It sits in front
of Ollama / LM Studio / vLLM / llama.cpp and exposes an **OpenAI-compatible API** with API
keys, per-key limits and a queue:

- local endpoint (this computer only): `http://127.0.0.1:8781/v1` — no key needed while
  `server.local_keyless: true` (the default);
- public endpoint through its Cloudflare tunnel: `<API link>/v1`, always with an
  `sk-llop-...` key; or end-to-end encrypted through the `llmop.sdk` profile.

The bookmark tagger can use it in two ways:

| Mode | When | What the app stores |
|---|---|---|
| **http** (default) | Tagger runs on the same machine as `llmop serve`, or you have a plain (“加密：可選”) key and API link | `LLMOP_BASE_URL` (+ `LLMOP_API_KEY`) |
| **sdk** | Encrypted keys (`encryption: required`), or you prefer keys stored in the LLMOP profile instead of env vars | only `LLMOP_PROFILE` |

### Step 1 — run the local model

Ollama example:

```bash
ollama pull qwen3.5:9b          # any instruct model works; 7B-9B is fine for tagging
ollama serve                    # listens on http://127.0.0.1:11434
```

(LM Studio: load a model and start its local server; note the port it shows, default 1234.)

### Step 2 — install and start LLMOP (server side)

The package is not on PyPI. Install the release wheel (or from a local checkout):

```bash
pip install "localllm-outsider-provider[server,secure] @ https://github.com/ChouYangEn/LocalLLMOutsiderProvider/releases/download/v0.4.0a4/localllm_outsider_provider-0.4.0a4-py3-none-any.whl"
# or:  pip install "/path/to/localllmoutsiderprovider[server,secure]"
llmop init --backend-type ollama --model qwen3.5:9b
# LM Studio:  llmop init --backend-type lmstudio --backend-url http://localhost:1234 --model <name>
llmop check                     # verifies config.yaml and that the model server answers
llmop serve --open              # admin page: http://127.0.0.1:8781/
```

(Windows portable build: unzip and double-click `Start.bat` instead.)

Relevant parts of the LLMOP `config.yaml` that `llmop init` writes:

```yaml
server:
  local_keyless: true          # local /v1 works without a key
model: "qwen3.5:9b"            # one model for every request ("" = pass the request's model through)
backends:
  - name: ollama
    type: ollama
    base_url: http://127.0.0.1:11434
    models: ["*"]
    max_concurrency: 6         # = OLLAMA_NUM_PARALLEL
queue:
  slots: 6
```

### Step 3a — point the tagger at the local gateway (http mode)

```bash
export LLM_BACKEND=llmop
export LLMOP_BASE_URL=http://127.0.0.1:8781/v1   # default, can be omitted
export LLMOP_MODEL=qwen3.5:9b                    # ignored if config.yaml sets a single `model:`
python run.py
```

From another machine, through the tunnel, with a plain key created on the LLMOP admin page
(“API 金鑰”, encryption “可選”); see the full link with `llmop tunnel show-api`:

```bash
export LLM_BACKEND=llmop
export LLMOP_BASE_URL=https://<api host>/<secret path>/v1
export LLMOP_API_KEY=sk-llop-...
export LLMOP_TIMEOUT=95          # Cloudflare cuts plain requests at ~100 s (HTTP 524)
```

### Step 3b — or use an LLMOP profile (sdk mode)

On the computer that runs the tagger:

```bash
pip install "localllm-outsider-provider[sdk] @ https://github.com/ChouYangEn/LocalLLMOutsiderProvider/releases/download/v0.4.0a4/localllm_outsider_provider-0.4.0a4-py3-none-any.whl"

# plain key:
llmop client add-plain --profile tagger --api-link https://<api host>/<secret path>
# encrypted key:
llmop client prepare --profile tagger     # give the printed public_key to the LLMOP admin
llmop client add --profile tagger --api-link https://<api host>/<secret path> \
                 --fingerprint <decryptor fingerprint> --test
```

The key is typed at a prompt and stored in `~/.llmop/client/tagger/` (not in this project).
Then:

```bash
export LLM_BACKEND=llmop
export LLMOP_PROFILE=tagger
export LLMOP_TIMEOUT=600          # encrypted requests poll, so the 100 s limit does not apply
python run.py
```

Run the tagger as the same OS user that created the profile, or set `LLMOP_HOME`.

### LLMOP settings reference

| Variable | Default | Meaning |
|---|---|---|
| `LLM_BACKEND` | `openai_compat` | set to `llmop` |
| `LLMOP_MODE` | `auto` | `auto` (sdk if `LLMOP_PROFILE` is set, else http), `http`, `sdk` |
| `LLMOP_BASE_URL` | `http://127.0.0.1:8781/v1` | http mode endpoint (must end in `/v1`) |
| `LLMOP_API_KEY` | empty | http mode `sk-llop-...` key; empty = keyless local endpoint |
| `LLMOP_MODEL` | empty → resolved model (section 0) | model name sent; replaced by the gateway when its `model:` is set |
| `LLMOP_PROFILE` | empty | sdk mode profile name |
| `LLMOP_HOME` | package default (`~/.llmop`) | sdk mode profile directory |
| `LLMOP_TIMEOUT` | empty → `LLM_TIMEOUT` (120) | seconds per request (sdk: overall deadline) |
| `LLMOP_EMBED` | `1` | `0` disables embedding calls |
| `LLMOP_EMPTY_RETRIES` | `1` | thinking models may return empty text with `finish_reason=length`; retry with 4x `max_tokens` (cap 8192) |

### Notes and limits

- **Embeddings**: http mode and plain profiles call `POST /v1/embeddings`. With a single
  `model:` in LLMOP's config, the gateway sends the *chat* model to the embeddings endpoint
  (Ollama accepts this, quality is mediocre). Encrypted profiles have no embeddings:
  `embed()` returns `None` and the cluster view simply skips the embedding block.
- **Thinking models** (e.g. Qwen3 with thinking on) spend output tokens on reasoning; prefer
  a non-thinking instruct model for tagging, or raise `LLMOP_EMPTY_RETRIES`.
- **Limits**: each LLMOP key has requests/minute, concurrency and token-per-5h limits
  (tier `standard`: 30 req/min, 2 concurrent). HTTP 429 errors show the `Retry-After` time.
  Use the keyless local endpoint or an `unlimited` key for big tagging batches.
- **Ollama context** is small by default and silently truncates long prompts; set
  `OLLAMA_CONTEXT_LENGTH` on the Ollama side if you send long page text.
- “無法連線到 LLMOP …” → `llmop serve` is not running or `LLMOP_BASE_URL` is wrong.
  404 that is not JSON → the API link was rotated (`llmop tunnel show-api`).

---

## B. Alternative: talk to the model server directly (`openai_compat`)

No gateway, no keys — the simplest setup when the tagger and the model run on one machine.
This is the default backend; with the presets in section 0 you normally only set
`LLM_PROVIDER`, `LLM_QUANT` and `LLM_MODEL_Q6`/`LLM_MODEL_Q8`. Fully manual:

```bash
export LLM_BACKEND=openai_compat           # default
export LLM_BASE_URL=http://localhost:1234/v1    # LM Studio; Ollama: http://localhost:11434/v1
export LLM_MODEL=qwen/qwen3-8b             # must exist on the server (/v1/models, ollama list)
export LLM_API_KEY=                        # only for servers that need one (e.g. OpenAI)
export LLM_TIMEOUT=120
export LLM_EMBED_MODEL=nomic-embed-text    # optional: separate embedding model
python run.py
```

The same backend also works against LLMOP's endpoints (`LLM_BASE_URL=http://127.0.0.1:8781/v1`,
`LLM_API_KEY=sk-llop-...`); the `llmop` backend just adds LLMOP-specific error messages,
profile (SDK / encrypted) support and the empty-reply retry.
