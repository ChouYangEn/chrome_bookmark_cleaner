// LLM 設定 page (/settings): edit the ordered list of LLM sources stored in data/llm_settings.json.
(function () {
  const $ = (s) => document.querySelector(s);
  let S = null;              // settings (public view: secrets masked)
  let META = null;           // types, defaults, sdk (profiles), stats, path
  let dirty = false;
  const expanded = new Set();   // source ids whose edit form is open
  const testState = {};         // id -> {send, running, result}
  const modelState = {};        // id -> {loading, models, error}
  const profilesByHome = {};    // llmop_home ("" = default) -> sdk info
  const linkMsgs = {};          // id -> {ok, text}
  let savedIds = new Set();     // ids that exist in the saved file

  // ------------------------------------------------------------------ helpers
  function h(tag, attrs = {}, ...children) {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === undefined || v === null || v === false) continue;
      if (k === "class") e.className = v;
      else if (k === "text") e.textContent = v;
      else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
      else if (k === "value") e.value = v;
      else if (k === "checked") e.checked = !!v;
      else e.setAttribute(k, v === true ? "" : v);
    }
    for (const c of children.flat()) {
      if (c === null || c === undefined || c === false) continue;
      e.appendChild(typeof c === "string" || typeof c === "number" ? document.createTextNode(String(c)) : c);
    }
    return e;
  }
  const rid = () => Math.random().toString(16).slice(2, 10);
  const isLocalUrl = (u) => /^https?:\/\/(localhost|127\.[0-9.]+|\[::1\])(:|\/|$)/i.test(u || "");
  const urlOk = (u) => /^https?:\/\/[^\s/]+(\/\S*)?$/i.test(u || "");
  const TYPE_LABEL = { llmop_profile: "LLMOP 設定檔", local_openai: "本機 OpenAI 相容", llmop_http: "LLMOP 閘道（明文）", fake: "測試用" };
  const URLS = () => (META && META.defaults.urls) || {};

  function setDirty(v = true) {
    dirty = v;
    const st = $("#save-status");
    st.textContent = v ? "有未儲存的變更" : "";
    st.style.color = v ? "var(--warn)" : "";
    $("#btn-save-settings").classList.toggle("pulse", v);
  }
  window.addEventListener("beforeunload", (e) => { if (dirty) { e.preventDefault(); e.returnValue = ""; } });

  function sdkFor(src) {
    return profilesByHome[src.llmop_home || ""] || (src.llmop_home ? null : META.sdk);
  }
  function profileInfo(src) {
    const sdk = sdkFor(src);
    return sdk && (sdk.profiles || []).find((p) => p.name === src.profile);
  }
  function transportOf(src) {
    const p = src.type === "llmop_profile" ? profileInfo(src) : null;
    return p ? p.transport : null;
  }
  function timeoutInfo(src) {
    const d = META.defaults.timeouts;
    if (src.type === "llmop_http") {
      if (isLocalUrl(src.base_url)) return { def: d.local, max: d.local_max, hint: `本機閘道不經通道：預設 ${d.local} 秒。` };
      return { def: d.plain_tunnel, max: d.plain_tunnel_max, plain: true,
        hint: `明文經 Cloudflare 通道：超過約 100 秒一定被切斷（524），設再長也沒有用，所以最多 ${d.plain_tunnel_max} 秒（預設 ${d.plain_tunnel}）。長回答請改用加密設定檔。` };
    }
    if (src.type === "llmop_profile") {
      const p = profileInfo(src);
      if (p && p.transport === "plain" && !p.local)
        return { def: d.plain_tunnel, max: d.plain_tunnel_max, plain: true,
          hint: `明文設定檔：經 Cloudflare 超過約 100 秒一定被切斷，最多 ${d.plain_tunnel_max} 秒（預設 ${d.plain_tunnel}）。長回答請改用加密設定檔。` };
      if (p && p.transport === "e2e")
        return { def: d.e2e, max: d.e2e_max, hint: `加密走輪詢，不受 100 秒限制：預設 ${d.e2e} 秒，最多 ${d.e2e_max} 秒。` };
      return { def: null, max: d.e2e_max, hint: `留空＝自動：明文 ${d.plain_tunnel} 秒、加密 ${d.e2e} 秒。` };
    }
    return { def: d.local, max: d.local_max, hint: `本機伺服器沒有中繼站：預設 ${d.local} 秒（大模型第一次載入會比較久）。` };
  }
  function effModel(src) {
    const slot = src.active_slot;
    if ((slot === "q6" || slot === "q8") && (src["model_" + slot] || "").trim()) return src["model_" + slot].trim();
    return (src.model || "").trim();
  }
  function whereText(src) {
    if (src.type === "llmop_profile") {
      const p = profileInfo(src);
      return src.profile ? `設定檔 ${src.profile}` + (p && p.api_link_host ? `（${p.api_link_host}）` : "") : "（還沒選設定檔）";
    }
    if (src.type === "fake") return "測試用假模型";
    return src.base_url || "（沒有網址）";
  }
  function uniqueName(base) {
    const names = new Set(S.sources.map((s) => s.name));
    if (!names.has(base)) return base;
    for (let i = 2; ; i++) if (!names.has(`${base} ${i}`)) return `${base} ${i}`;
  }
  function payloadSource(src) {
    const out = {};
    for (const [k, v] of Object.entries(src)) if (!k.startsWith("_")) out[k] = v;
    delete out.api_key_masked; delete out.api_key_set; delete out.api_key_env_present;
    delete out.effective_model; delete out.type_label;
    out.api_key = src._newKey || null;
    if (src._clearKey) out.api_key_clear = true;
    if (src._copyKeyFrom) out.copy_key_from = src._copyKeyFrom;
    return out;
  }

  function alerts(items) {
    const box = $("#settings-alerts");
    box.textContent = "";
    for (const it of items) {
      const close = h("button", { type: "button", class: "alert-close", "aria-label": "關閉", onclick: (e) => e.target.parentElement.remove() }, "×");
      box.appendChild(h("div", { class: `alert alert-${it.kind || "warn"}`, role: "status" },
        h("div", { class: "alert-body" }, it.title ? h("b", {}, it.title) : null, it.title ? " " : null,
          Array.isArray(it.list) ? h("ul", { class: "tight" }, it.list.map((x) => h("li", {}, x))) : (it.text || "")), close));
    }
  }

  // ------------------------------------------------------------------ load / save
  async function load() {
    const r = await api("/api/llm/settings");
    apply(r);
    const notes = [];
    if (S.load_error) notes.push({ kind: "danger", text: S.load_error });
    if (S.seeded) notes.push({ kind: "warn", title: "還沒存過設定。", text: "目前顯示的是從環境變數／.env 帶入的初始值；按「儲存設定」後就以這一頁為準（存在這台電腦，不進 repo）。" });
    alerts(notes);
  }
  function apply(r) {
    S = r.settings; META = r;
    savedIds = new Set(S.seeded ? [] : S.sources.map((x) => x.id));
    profilesByHome[""] = r.sdk;
    $("#opt-auto-fallback").checked = !!S.auto_fallback;
    $("#settings-path").textContent = `設定檔：${r.path}（只存在這台電腦；已列在 .gitignore）`;
    // expand sources that obviously need attention
    for (const s of S.sources) {
      if ((s.type === "llmop_profile" && !s.profile) || (s.type !== "fake" && s.type !== "llmop_profile" && !s.base_url)) expanded.add(s.id);
    }
    setDirty(false);
    render();
  }

  function clientValidate() {
    const errs = [];
    const names = S.sources.map((s) => s.name);
    S.sources.forEach((s) => {
      const label = `來源「${s.name || "(未命名)"}」`;
      if (!s.name) errs.push(`${label}：請填名稱`);
      if (names.filter((n) => n === s.name).length > 1) errs.push(`${label}：名稱重複`);
      if ((s.type === "local_openai" || s.type === "llmop_http") && !urlOk(s.base_url)) errs.push(`${label}：網址格式不對（要像 http://127.0.0.1:1234/v1）`);
      if (s.type === "llmop_profile" && !s.profile) errs.push(`${label}：請選擇 LLMOP 設定檔`);
      const ti = timeoutInfo(s);
      if (s.timeout !== null && s.timeout !== "" && s.timeout !== undefined) {
        const t = Number(s.timeout);
        if (!(t >= 5 && t <= ti.max)) errs.push(`${label}：逾時要在 5～${ti.max} 秒之間` + (ti.plain ? "（明文經 Cloudflare 超過約 100 秒一定被切斷）" : ""));
      }
      const mt = Number(s.max_tokens);
      if (!(mt >= 1 && mt <= 262144)) errs.push(`${label}：max_tokens 要在 1～262144 之間`);
    });
    return errs;
  }

  async function save() {
    const errs = clientValidate();
    if (errs.length) { alerts([{ kind: "danger", title: "還不能儲存：", list: errs }]); return false; }
    const body = { primary: S.primary, auto_fallback: $("#opt-auto-fallback").checked, sources: S.sources.map(payloadSource) };
    const btn = $("#btn-save-settings");
    btn.disabled = true;
    try {
      const r = await fetch("/api/llm/settings", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      const data = await r.json();
      if (!data.ok) { alerts([{ kind: "danger", title: "沒有儲存：", list: data.errors || ["未知錯誤"] }]); return false; }
      apply(data);
      alerts([{ kind: "ok", text: "已儲存，下一個工作就會用新設定。" }]);
      return true;
    } catch (e) {
      alerts([{ kind: "danger", text: "儲存失敗：" + e.message }]);
      return false;
    } finally { btn.disabled = false; }
  }
  $("#btn-save-settings").addEventListener("click", save);
  $("#opt-auto-fallback").addEventListener("change", () => setDirty());

  // ------------------------------------------------------------------ add / reorder
  function newSource(type) {
    const u = URLS();
    const base = { id: rid(), type, enabled: true, base_url: "", api_key_set: false, api_key_masked: "", api_key_env: "",
      profile: "", llmop_home: "", model: "", model_q6: "", model_q8: "", active_slot: "", timeout: META.defaults.timeouts.local,
      max_tokens: META.defaults.max_tokens, temperature: 0, allow_as_fallback: false };
    if (type === "local_openai") { base.name = uniqueName("LM Studio"); base.base_url = u.lmstudio; }
    if (type === "llmop_http") { base.name = uniqueName("LLMOP 閘道"); base.base_url = u.llmop_local; }
    if (type === "llmop_profile") {
      const profs = (META.sdk.profiles || []);
      base.profile = profs.length ? profs[0].name : "";
      base.name = uniqueName(base.profile ? `LLMOP（${base.profile}）` : "LLMOP");
      base.timeout = null;
    }
    return base;
  }
  document.querySelectorAll("[data-add]").forEach((b) => b.addEventListener("click", () => {
    const s = newSource(b.dataset.add);
    S.sources.push(s);
    if (!S.primary || !S.sources.some((x) => x.id === S.primary)) S.primary = s.id;
    expanded.add(s.id);
    testState[s.id] = { send: s.type === "local_openai" };
    setDirty(); render();
    document.getElementById("src-" + s.id).scrollIntoView({ behavior: "smooth", block: "start" });
  }));

  function move(idx, d) {
    const j = idx + d;
    if (j < 0 || j >= S.sources.length) return;
    [S.sources[idx], S.sources[j]] = [S.sources[j], S.sources[idx]];
    setDirty(); render();
  }
  function remove(idx) {
    const s = S.sources[idx];
    if (S.sources.length === 1) { alert("至少要留一個來源"); return; }
    if (!confirm(`刪除來源「${s.name}」？（存檔後生效）`)) return;
    S.sources.splice(idx, 1);
    if (S.primary === s.id) S.primary = (S.sources.find((x) => x.enabled) || S.sources[0]).id;
    setDirty(); render();
  }
  function duplicate(idx) {
    const s = S.sources[idx];
    const c = JSON.parse(JSON.stringify(s));
    c.id = rid(); c.name = uniqueName(s.name + "（複本）");
    if (s.api_key_set) c._copyKeyFrom = s.id;
    S.sources.splice(idx + 1, 0, c);
    expanded.add(c.id);
    setDirty(); render();
  }

  // ------------------------------------------------------------------ rendering
  function render() {
    const box = $("#sources");
    box.textContent = "";
    S.sources.forEach((src, idx) => box.appendChild(card(src, idx)));
  }

  function badge(text, cls = "", title) { return h("span", { class: "badge " + cls, title }, text); }

  function headBadges(src) {
    const out = [badge(TYPE_LABEL[src.type] || src.type)];
    if (src.id === S.primary) out.unshift(badge("主要", "badge-accent"));
    if (!src.enabled) out.push(badge("停用", "badge-danger"));
    if (src.allow_as_fallback) out.push(badge("可當備援", "badge-ok"));
    const tr = transportOf(src);
    if (tr) out.push(badge(tr === "e2e" ? "加密 e2e" : "明文 plain", tr === "e2e" ? "badge-ok" : "badge-warn"));
    return out;
  }

  function refreshHead(cardEl, src) {
    cardEl.querySelector(".src-name").textContent = src.name || "(未命名)";
    const b = cardEl.querySelector(".src-badges"); b.textContent = ""; headBadges(src).forEach((x) => b.appendChild(x));
    cardEl.querySelector(".src-where").textContent = whereText(src);
    const m = effModel(src);
    cardEl.querySelector(".src-model").textContent = m ? m : (src.type === "fake" ? "fake" : "未指定模型（由伺服器決定）");
    const seg = cardEl.querySelector(".slot-host");
    if (seg) { seg.textContent = ""; seg.appendChild(slotToggle(src)); }
  }

  function card(src, idx) {
    const isPrimary = src.id === S.primary;
    const open = expanded.has(src.id);
    const c = h("section", { class: "card src-card" + (isPrimary ? " is-primary" : "") + (src.enabled ? "" : " is-disabled"), id: "src-" + src.id });
    const actions = h("div", { class: "src-actions row gap-sm" },
      h("button", { type: "button", class: "btn-sm btn-ghost", title: "上移（備援順序）", "aria-label": "上移", disabled: idx === 0, onclick: () => move(idx, -1) }, "↑"),
      h("button", { type: "button", class: "btn-sm btn-ghost", title: "下移（備援順序）", "aria-label": "下移", disabled: idx === S.sources.length - 1, onclick: () => move(idx, 1) }, "↓"),
      isPrimary ? null : h("button", { type: "button", class: "btn-sm", onclick: () => { S.primary = src.id; src.enabled = true; setDirty(); render(); } }, "設為主要"),
      h("button", { type: "button", class: "btn-sm btn-ghost", onclick: () => duplicate(idx) }, "複製"),
      h("button", { type: "button", class: "btn-sm btn-ghost btn-outline-danger", onclick: () => remove(idx) }, "刪除"),
      h("button", { type: "button", class: "btn-sm" + (open ? " btn-primary" : ""), "aria-expanded": open ? "true" : "false",
        onclick: () => { open ? expanded.delete(src.id) : expanded.add(src.id); render(); } }, open ? "收合" : "編輯"));
    c.appendChild(h("div", { class: "src-head" },
      h("div", { class: "src-title" },
        h("div", { class: "row gap-sm" }, h("span", { class: "src-num muted num" }, `#${idx + 1}`), h("b", { class: "src-name" }, src.name || "(未命名)"), h("span", { class: "src-badges row gap-sm" }, headBadges(src))),
        h("div", { class: "src-sub small" }, h("code", { class: "src-where" }, whereText(src)), h("span", { class: "muted" }, " · "),
          h("span", { class: "src-model mono" }, effModel(src) || (src.type === "fake" ? "fake" : "未指定模型（由伺服器決定）")))),
      actions));
    if (src.type !== "fake") c.appendChild(h("div", { class: "row src-quick" }, h("span", { class: "slot-host" }, slotToggle(src)), h("span", { class: "spacer" }), statsLine(src)));
    if (open) c.appendChild(form(src, c));
    c.appendChild(testPanel(src));
    return c;
  }

  function slotToggle(src) {
    const opts = [["", "主要模型", src.model]];
    if ((src.model_q6 || "").trim()) opts.push(["q6", "Q6", src.model_q6]);
    if ((src.model_q8 || "").trim()) opts.push(["q8", "Q8", src.model_q8]);
    if (opts.length === 1) return h("span", { class: "muted small" }, "量化切換：在「編輯」填 Q6／Q8 模型後，這裡可以一鍵切換");
    const seg = h("span", { class: "seg", role: "radiogroup", "aria-label": "使用中的模型" });
    for (const [slot, label, model] of opts) {
      const active = (src.active_slot || "") === slot;
      seg.appendChild(h("button", { type: "button", role: "radio", "aria-checked": active ? "true" : "false", class: active ? "active" : "",
        title: model || "(空白)", onclick: () => switchSlot(src, slot) }, h("b", {}, label), " ", h("span", { class: "mono" }, model || "—")));
    }
    return seg;
  }
  async function switchSlot(src, slot) {
    if (!dirty && savedIds.has(src.id)) {
      try {
        const r = await api("/api/llm/slot", { method: "POST", body: { source: src.id, slot } });
        apply(r);
        return;
      } catch (e) { /* not saved yet: fall back to local edit */ }
    }
    src.active_slot = slot; setDirty();
    refreshHead(document.getElementById("src-" + src.id), src);
  }

  function statsLine(src) {
    const st = (META.stats || {})[src.name];
    if (!st) return h("span", { class: "muted small" }, "還沒有呼叫紀錄");
    const parts = [`呼叫 ${st.calls} 次`, `成功率 ${st.ok_rate == null ? "—" : Math.round(st.ok_rate * 100) + "%"}`,
      `平均 ${st.avg_seconds == null ? "—" : st.avg_seconds.toFixed(1) + " 秒"}`, `${st.tokens_per_second == null ? "—" : st.tokens_per_second} tok/s`];
    const line = h("span", { class: "muted small num" }, parts.join(" · "));
    if (st.last_error) {
      const e = st.last_error;
      line.appendChild(h("span", { class: "stats-err", title: e.ts }, ` · 最近錯誤：${e.kind_hint || "?"}${e.code ? "/" + e.code : ""}（${(e.ts || "").replace("T", " ").slice(0, 16)}）`));
    }
    return line;
  }

  // ------------------------------------------------------------------ form
  function field(label, control, hint, cls = "") {
    return h("label", { class: "field " + cls }, h("span", {}, label), control, hint ? h("span", { class: "hint" }, hint) : null);
  }
  function bindText(src, key, cardEl, attrs = {}) {
    const inp = h("input", Object.assign({ type: "text", value: src[key] ?? "", spellcheck: "false" }, attrs));
    inp.addEventListener("input", () => { src[key] = inp.value.trim(); setDirty(); refreshHead(cardEl, src); });
    return inp;
  }
  function bindNum(src, key, attrs = {}) {
    const inp = h("input", Object.assign({ type: "number", value: src[key] ?? "" }, attrs));
    inp.addEventListener("input", () => { src[key] = inp.value === "" ? null : Number(inp.value); setDirty(); });
    return inp;
  }
  function bindCheck(src, key, label, cardEl) {
    const inp = h("input", { type: "checkbox", checked: !!src[key] });
    inp.addEventListener("change", () => { src[key] = inp.checked; setDirty(); refreshHead(cardEl, src); cardEl.classList.toggle("is-disabled", !src.enabled); });
    return h("label", {}, inp, " " + label);
  }

  function form(src, cardEl) {
    const f = h("div", { class: "src-form" });
    // ---- type specific
    if (src.type === "local_openai") f.appendChild(localFields(src, cardEl));
    if (src.type === "llmop_http") f.appendChild(httpFields(src, cardEl));
    if (src.type === "llmop_profile") f.appendChild(profileFields(src, cardEl));
    // ---- model
    if (src.type !== "fake") f.appendChild(modelFields(src, cardEl));
    // ---- common
    const ti = timeoutInfo(src);
    const g = h("div", { class: "grid-3 form-grid" },
      field("名稱", bindText(src, "name", cardEl, { maxlength: 64 }), "工作失敗時按鈕上會顯示這個名稱"),
      field("逾時（秒）", bindNum(src, "timeout", { min: 5, max: ti.max, step: 1, placeholder: ti.def ? String(ti.def) : "自動" }), ti.hint),
      field("max_tokens（單次回覆上限）", bindNum(src, "max_tokens", { min: 1, max: 262144, step: 1 }),
        "預設 8192，不要設成 1024：會先思考的模型簡單問題也常先想 1500–3500 個 token。回空白時會自動用 16384、32768 重試。"),
      field("temperature", bindNum(src, "temperature", { min: 0, max: 2, step: 0.1 }), "分類建議 0（每次結果一致）"),
    );
    f.appendChild(g);
    f.appendChild(h("div", { class: "row gap-lg" },
      bindCheck(src, "enabled", "啟用", cardEl),
      bindCheck(src, "allow_as_fallback", "可當備援（主要來源失敗時可改用它重跑）", cardEl)));
    return f;
  }

  function presetBtn(src, cardEl, label, url, note) {
    return h("button", { type: "button", class: "btn-sm", title: note || url, onclick: () => {
      src.base_url = url; setDirty(); render();
    } }, label);
  }

  function keyFields(src, cardEl, optionalText) {
    const keyInp = h("input", { type: "password", autocomplete: "off", spellcheck: "false",
      placeholder: src.api_key_set ? `已設定：${src.api_key_masked}（留空＝不變）` : (optionalText || "sk-llop-...") });
    keyInp.addEventListener("input", () => { src._newKey = keyInp.value.trim(); src._clearKey = false; setDirty(); });
    const clear = src.api_key_set ? (() => {
      const cb = h("input", { type: "checkbox" });
      cb.addEventListener("change", () => { src._clearKey = cb.checked; if (cb.checked) { keyInp.value = ""; src._newKey = ""; } setDirty(); });
      return h("label", { class: "small" }, cb, " 清除已存的 key");
    })() : null;
    const envInp = bindText(src, "api_key_env", cardEl, { placeholder: "例如 LLMOP_API_KEY" });
    return [
      field("API key", h("div", { class: "stack gap-sm" }, keyInp, clear),
        "只存在這台電腦的設定檔（已 gitignore），畫面上只顯示遮罩。"),
      field("或從環境變數讀取", envInp,
        src.api_key_env ? (src.api_key_env_present ? `目前有設定 ${src.api_key_env}` : `注意：目前沒有 ${src.api_key_env} 這個環境變數`) : "上面的 key 留空時才用"),
    ];
  }

  function localFields(src, cardEl) {
    const u = URLS();
    const urlInp = bindText(src, "base_url", cardEl, { placeholder: u.lmstudio, type: "url" });
    return h("div", { class: "stack" },
      h("div", { class: "grid-2 form-grid" },
        field("伺服器網址（Base URL）", h("div", { class: "stack gap-sm" }, urlInp,
          h("div", { class: "row gap-sm" },
            presetBtn(src, cardEl, "LM Studio", u.lmstudio, "LM Studio 預設 1234；埠號以 LM Studio 畫面為準"),
            presetBtn(src, cardEl, "Ollama", u.ollama),
            h("span", { class: "hint" }, "LM Studio：埠號以 LM Studio 畫面為準（Developer → Server 顯示的埠）"))),
          "要以 /v1 結尾。LM Studio 要先按「Start Server」並載入模型。"),
        ...keyFields(src, cardEl, "（選填；本機伺服器通常不需要）").slice(0, 1)));
  }

  function httpFields(src, cardEl) {
    const u = URLS();
    const urlInp = bindText(src, "base_url", cardEl, { placeholder: u.llmop_local, type: "url" });
    return h("div", { class: "stack" },
      h("div", { class: "alert alert-warn small" }, h("div", { class: "alert-body" },
        "建議改用「LLMOP 設定檔」來源：key 存在使用者資料夾（不在本專案）、錯誤已分類好、也能走加密。這種明文 HTTP 來源適合沒裝 llmop 套件、或用本機閘道（127.0.0.1:8781）的時候。")),
      h("div", { class: "grid-2 form-grid" },
        field("閘道網址（Base URL）", h("div", { class: "stack gap-sm" }, urlInp,
          h("div", { class: "row gap-sm" },
            presetBtn(src, cardEl, "本機閘道 8781", u.llmop_local),
            h("button", { type: "button", class: "btn-sm", onclick: () => {
              const link = prompt("貼上服務提供者給的 API 連結（https://…/<秘密路徑>，不用加 /v1）");
              if (link) { src.base_url = link.trim().replace(/\/+$/, "") + "/v1"; setDirty(); render(); }
            } }, "通道：<API_LINK>/v1"))),
          isLocalUrl(src.base_url) ? "本機閘道（llmop serve 同一台電腦）通常免 key。" : "經通道時要填 key；明文內容閘道與 Cloudflare 看得到。"),
        ...keyFields(src, cardEl)));
  }

  function profileFields(src, cardEl) {
    const wrap = h("div", { class: "stack" });
    const sdk = sdkFor(src);
    if (META.sdk && !META.sdk.installed) {
      wrap.appendChild(h("div", { class: "alert alert-danger small" }, h("div", { class: "alert-body" },
        h("b", {}, "還沒安裝 llmop 套件。"), " ", META.sdk.install_hint)));
    }
    const sel = h("select", {});
    const profs = (sdk && sdk.profiles) || [];
    sel.appendChild(h("option", { value: "" }, profs.length ? "— 選擇設定檔 —" : "（找不到任何設定檔）"));
    for (const p of profs) {
      const tr = p.transport === "e2e" ? "加密" : p.transport === "plain" ? "明文" : "?";
      sel.appendChild(h("option", { value: p.name }, `${p.name}（${tr}${p.api_link_host ? "，" + p.api_link_host : ""}${p.status && p.status !== "ready" ? "，" + p.status : ""}）`));
    }
    if (src.profile && !profs.some((p) => p.name === src.profile)) sel.appendChild(h("option", { value: src.profile }, `${src.profile}（找不到這個設定檔）`));
    sel.value = src.profile || "";
    sel.addEventListener("change", () => {
      const old = src.profile;
      src.profile = sel.value;
      if (!src.name || src.name === "LLMOP" || src.name === `LLMOP（${old}）`) src.name = uniqueName(src.profile ? `LLMOP（${src.profile}）` : "LLMOP");
      src.timeout = null; // re-derive from the profile's transport
      setDirty(); render();
    });
    const refresh = h("button", { type: "button", class: "btn-sm", onclick: async () => {
      try {
        const r = await api("/api/llm/profiles" + (src.llmop_home ? "?home=" + encodeURIComponent(src.llmop_home) : ""));
        profilesByHome[src.llmop_home || ""] = r;
        if (!src.llmop_home) META.sdk = r;
        render();
      } catch (e) { alert("讀取設定檔失敗：" + e.message); }
    } }, "重新整理清單");
    const p = profileInfo(src);
    const trText = p ? (p.transport === "e2e" ? "加密（e2e）：內容只有解密端看得到；沒有 100 秒限制" : "明文（plain）：閘道與 Cloudflare 看得到內容；約 100 秒會被切斷") : "";
    wrap.appendChild(h("div", { class: "grid-2 form-grid" },
      field("SDK 設定檔名稱", h("div", { class: "row gap-sm nowrap-row" }, sel, refresh),
        h("span", {}, "本專案只存名稱；API 連結與 key 在 ", h("code", {}, "$LLMOP_HOME/client/<名稱>/"), "。", trText ? h("br") : null, trText)),
      field("LLMOP_HOME（選填）", bindText(src, "llmop_home", cardEl, { placeholder: "預設：家目錄下的 .llmop" }),
        "只有設定檔放在別的資料夾、或本程式用別的使用者執行時才要填；改完按「重新整理清單」")));
    if (sdk && sdk.error) wrap.appendChild(h("div", { class: "alert alert-danger small" }, h("div", { class: "alert-body" }, sdk.error)));
    if (META.sdk && META.sdk.installed && !profs.length) {
      wrap.appendChild(h("div", { class: "help-box" },
        h("b", {}, "還沒有設定檔：在終端機（用跑本程式的同一個使用者）建立一個，再按「重新整理清單」。"),
        h("div", { class: "small muted" }, "明文（服務提供者給你 API 連結＋key）："),
        h("pre", {}, "llmop client add-plain --profile home --api-link <API_LINK>"),
        h("div", { class: "small muted" }, "加密（建議；先把 public_key 交給服務提供者，拿回 API 連結、key 與解密端指紋）："),
        h("pre", {}, "llmop client prepare --profile home\nllmop client add --profile home --api-link <API_LINK> --fingerprint <指紋> --test"),
        h("div", { class: "small muted" }, "key 會在終端機提示輸入，不會出現在本專案裡。")));
    }
    // change link (guide 2.7)
    if (src.profile) {
      const linkInp = h("input", { type: "url", placeholder: "https://<新的主機>/<秘密路徑>（不用加 /v1）", spellcheck: "false" });
      const msg = linkMsgs[src.id];
      wrap.appendChild(field("更換 API 連結（服務提供者換了通道網址時）",
        h("div", { class: "stack gap-sm" },
          h("div", { class: "row gap-sm nowrap-row" }, linkInp, h("button", { type: "button", class: "btn-sm", onclick: async () => {
            const url = linkInp.value.trim();
            if (!url) { linkInp.focus(); return; }
            try {
              const r = await api("/api/llm/profiles/set_link", { method: "POST", body: { profile: src.profile, url, home: src.llmop_home || null } });
              linkMsgs[src.id] = { ok: r.link_ok, text: r.message };
            } catch (e) { linkMsgs[src.id] = { ok: false, text: e.message }; }
            render();
          } }, "更換連結")),
          msg ? h("span", { class: "small", style: `color: var(${msg.ok ? "--ok" : "--danger"})` }, msg.text) : null),
        `等同 llmop client set-link --profile ${src.profile} <新連結>；key、指紋、簽章金鑰都不用動。每個設定檔各換一次。`));
    }
    return wrap;
  }

  function modelFields(src, cardEl) {
    const ms = modelState[src.id] || {};
    const dlId = "dl-" + src.id;
    const dl = h("datalist", { id: dlId }, (ms.models || []).map((m) => h("option", { value: m.id })));
    const main = bindText(src, "model", cardEl, { list: dlId, placeholder: src.type === "llmop_profile" ? "留空＝伺服器決定（加密：第一個已釘選解密端的模型）" : (src.type === "local_openai" ? "留空＝LM Studio 目前載入的模型" : "留空＝閘道設定的模型") });
    const q6 = bindText(src, "model_q6", cardEl, { list: dlId, placeholder: "例如 qwen3-8b@q6_k" });
    const q8 = bindText(src, "model_q8", cardEl, { list: dlId, placeholder: "例如 qwen3-8b@q8_0" });
    const loadBtn = h("button", { type: "button", class: "btn-sm", disabled: ms.loading, onclick: () => loadModels(src) }, ms.loading ? "載入中…" : "從伺服器載入模型清單");
    const list = h("div", { class: "model-list" });
    if (ms.error) list.appendChild(h("span", { class: "small", style: "color: var(--danger)" }, ms.error));
    for (const m of ms.models || []) {
      const cur = effModel(src) === m.id;
      list.appendChild(h("button", { type: "button", class: "chip" + (cur ? " active" : ""), title: "設為主要模型", onclick: () => { src.model = m.id; src.active_slot = ""; setDirty(); render(); } },
        h("span", { class: "mono" }, m.id), m.context_length ? h("span", { class: "muted" }, ` · ctx ${m.context_length}`) : null));
    }
    if (ms.models && !ms.models.length) list.appendChild(h("span", { class: "muted small" }, "伺服器沒有列出模型"));
    return h("div", { class: "stack gap-sm" },
      h("div", { class: "grid-3 form-grid" },
        field("主要模型", main, "可以打字，也可以從清單點選"),
        field("Q6 模型（選填）", q6, "填了之後卡片上可以一鍵切換 Q6／Q8"),
        field("Q8 模型（選填）", q8, "LM Studio 同一個模型的不同量化通常是不同的 id，照清單填")),
      dl, h("div", { class: "row gap-sm" }, loadBtn, list));
  }

  async function loadModels(src) {
    modelState[src.id] = { loading: true };
    render();
    try {
      const r = await fetch("/api/llm/models", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ source: payloadSource(src) }) });
      const data = await r.json();
      modelState[src.id] = data.ok ? { models: data.models } : { error: "載入失敗：" + (data.error || r.statusText), models: null };
    } catch (e) { modelState[src.id] = { error: "載入失敗：" + e.message }; }
    render();
  }

  // ------------------------------------------------------------------ test
  function testPanel(src) {
    const ts = testState[src.id] || (testState[src.id] = { send: src.type === "local_openai" || src.type === "fake" });
    const cb = h("input", { type: "checkbox", checked: ts.send });
    cb.addEventListener("change", () => { ts.send = cb.checked; });
    const btn = h("button", { type: "button", class: "btn-sm", disabled: ts.running, onclick: () => runTest(src) }, ts.running ? "測試中…" : "測試連線");
    const panel = h("div", { class: "src-test" },
      h("div", { class: "row" }, btn, h("label", { class: "small" }, cb, " 包含實際送出測試"),
        h("span", { class: "muted small" }, src.type === "local_openai" ? "（送 1 個 token 的 ping）" : "（第 5 步會送 1 個 token 的 ping，花一點點額度）")));
    if (ts.result) panel.appendChild(stepList(ts.result));
    return panel;
  }
  function stepList(r) {
    const icon = { pass: "✓", fail: "✗", skip: "–", warn: "!" };
    const ol = h("ol", { class: "test-steps" });
    for (const s of r.steps) {
      ol.appendChild(h("li", { class: "step-" + s.status },
        h("span", { class: "step-icon", "aria-hidden": "true" }, icon[s.status] || "?"),
        h("span", { class: "step-name" }, `${s.n}. ${s.name}`),
        h("span", { class: "step-msg" }, s.message)));
    }
    const done = new Set(r.steps.map((s) => s.n));
    for (let n = 1; n <= 5; n++) if (!done.has(n) && !r.ok) {
      const names = { 1: "設定檔存在", 2: "連得到、連結沒換", 3: "key 有效", 4: "有模型", 5: "真的送得出去" };
      ol.appendChild(h("li", { class: "step-pending" }, h("span", { class: "step-icon" }, "·"), h("span", { class: "step-name" }, `${n}. ${names[n]}`), h("span", { class: "step-msg muted" }, "前一步沒過，沒有測")));
    }
    return h("div", { class: "stack gap-sm" },
      h("div", { class: "small " + (r.ok ? "test-ok" : "test-fail") }, r.ok ? "連線測試通過" : (r.error || "連線測試沒過")), ol);
  }
  async function runTest(src) {
    const ts = testState[src.id];
    ts.running = true; ts.result = null; render();
    try {
      const r = await fetch("/api/llm/test", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ source: payloadSource(src), send: ts.send }) });
      ts.result = await r.json();
      if (ts.result.models && ts.result.models.length) modelState[src.id] = { models: ts.result.models };
      try { META.stats = (await api("/api/llm/stats")).stats; } catch (e) { /* ignore */ }
    } catch (e) { ts.result = { ok: false, steps: [], error: "測試失敗：" + e.message }; }
    ts.running = false; render();
  }

  load().catch((e) => alerts([{ kind: "danger", text: "載入設定失敗：" + e.message }]));
})();
