// 標籤定義 page: JSON editor (source of truth) + form editor + save/migrate flow.
(function () {
  const $ = (s) => document.querySelector(s);
  const ta = $("#schema-json");
  let current = null; // schema as saved on server

  function el(tag, attrs = {}, ...children) {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "class") e.className = v;
      else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
      else if (v !== undefined && v !== null && v !== false) e.setAttribute(k, v === true ? "" : v);
    }
    for (const c of children.flat()) {
      if (c === null || c === undefined) continue;
      e.appendChild(typeof c === "string" || typeof c === "number" ? document.createTextNode(String(c)) : c);
    }
    return e;
  }

  function msg(text, ok = true) {
    const m = $("#msg");
    m.textContent = text || "";
    m.className = text ? (ok ? "ok" : "err") : "";
  }

  function parseTA() {
    try {
      return JSON.parse(ta.value);
    } catch (e) {
      throw new Error("JSON 格式錯誤：" + e.message);
    }
  }

  function setTA(schema) {
    ta.value = JSON.stringify(schema, null, 2);
  }

  // ------------------------------------------------------------ load
  async function load() {
    current = await api("/api/schema");
    setTA(current);
    renderForm(current);
    await renderSummary();
  }

  // ------------------------------------------------------------ form editor
  function renderForm(schema) {
    const box = $("#form-editor");
    box.innerHTML = "";
    (schema.dimensions || []).forEach((d) => box.appendChild(dimCard(d)));
  }

  function catRow(c = {}) {
    const orig = c.renamed_from || c.name || "";
    return el("tr", { "data-orig": orig },
      el("td", {}, el("input", { type: "text", class: "c-name", value: c.name || "", placeholder: "分類名稱" })),
      el("td", {}, el("input", { type: "text", class: "c-criteria", value: c.criteria || "", placeholder: "判斷標準" })),
      el("td", {}, el("button", { type: "button", title: "刪除分類", onclick: (ev) => { ev.target.closest("tr").remove(); formToJSON(); } }, "✕")));
  }

  function dimCard(d = {}) {
    const tbody = el("tbody", {}, (d.categories || []).map(catRow));
    const card = el("div", { class: "dim-card" },
      el("div", { class: "row" },
        el("label", {}, "key"),
        el("input", { type: "text", class: "d-key", value: d.key || "", placeholder: "小寫英數或底線，例如 topic" }),
        el("label", {}, el("input", { type: "checkbox", class: "d-multi", checked: !!d.multi }), " 可複選"),
        el("label", {}, "權重"),
        el("input", { type: "number", step: "0.1", class: "d-weight", value: d.weight ?? 1.0, style: "width:70px" }),
        el("button", { type: "button", class: "btn-sm btn-outline-danger", title: "刪除此欄位", onclick: () => {
          if (confirm(`確定要從定義中移除欄位「${d.question || d.key || ""}」嗎？（儲存時會再詢問是否刪除資料）`)) { card.remove(); formToJSON(); }
        } }, "刪除欄位")),
      el("div", { class: "row" }, el("label", {}, "問句"),
        el("input", { type: "text", class: "d-question", value: d.question || "", placeholder: "例如：這個書籤的主題是什麼？" })),
      el("div", { class: "row" }, el("label", {}, "判斷準則"),
        el("input", { type: "text", class: "d-description", value: d.description || "", placeholder: "給 AI 的整體說明" })),
      el("table", { class: "cat-table", style: "width:100%" },
        el("thead", {}, el("tr", {}, el("th", { style: "width:35%" }, "分類"), el("th", {}, "判斷標準"), el("th", {}, ""))),
        tbody),
      el("button", { type: "button", class: "btn-sm", onclick: () => { tbody.appendChild(catRow()); } }, "＋ 新增分類"));
    // keep unknown fields of the dimension
    card._extra = Object.fromEntries(Object.entries(d).filter(([k]) =>
      !["key", "question", "description", "multi", "weight", "categories"].includes(k)));
    card.addEventListener("input", formToJSON);
    card.addEventListener("change", formToJSON);
    return card;
  }

  function formToJSON() {
    let base = {};
    try { base = parseTA(); } catch (e) { base = { version: (current && current.version) || 1 }; }
    const dims = [];
    document.querySelectorAll("#form-editor .dim-card").forEach((card) => {
      const cats = [];
      card.querySelectorAll("tbody tr").forEach((tr) => {
        const name = tr.querySelector(".c-name").value.trim();
        const criteria = tr.querySelector(".c-criteria").value.trim();
        if (!name && !criteria) return;
        const c = { name, criteria };
        const orig = tr.getAttribute("data-orig");
        if (orig && name && orig !== name) c.renamed_from = orig;
        cats.push(c);
      });
      const w = parseFloat(card.querySelector(".d-weight").value);
      dims.push(Object.assign({}, card._extra, {
        key: card.querySelector(".d-key").value.trim(),
        question: card.querySelector(".d-question").value.trim(),
        description: card.querySelector(".d-description").value.trim(),
        multi: card.querySelector(".d-multi").checked,
        weight: isNaN(w) ? 1.0 : w,
        categories: cats,
      }));
    });
    base.dimensions = dims;
    setTA(base);
  }

  // ------------------------------------------------------------ summary
  async function renderSummary() {
    const box = $("#summary");
    let stats = { counts: {}, total_bookmarks: 0 };
    try { stats = await api("/api/schema/stats"); } catch (e) { /* ignore */ }
    box.innerHTML = "";
    box.appendChild(el("p", { class: "muted" }, `書籤總數：${stats.total_bookmarks}`));
    (current.dimensions || []).forEach((d) => {
      const counts = stats.counts[d.key] || {};
      const known = new Set(d.categories.map((c) => c.name));
      const tagged = Object.values(counts).reduce((a, b) => a + b, 0);
      const rows = d.categories.map((c) => el("tr", {},
        el("td", {}, c.name), el("td", {}, c.criteria || ""), el("td", { class: "count" }, counts[c.name] || 0)));
      Object.entries(counts).filter(([n]) => !known.has(n)).forEach(([n, v]) => rows.push(
        el("tr", { class: "muted" }, el("td", {}, n), el("td", {}, "（不在目前定義中）"), el("td", { class: "count" }, v))));
      box.appendChild(el("div", { class: "summary-dim" },
        el("h4", {}, `${d.question} `, el("span", { class: "muted" }, `[${d.key}]${d.multi ? " 可複選" : ""} 權重 ${d.weight ?? 1}`), " ",
          el("button", { type: "button", onclick: () => runDim(d, false) }, "重新執行此欄"), " ",
          el("button", { type: "button", onclick: () => runDim(d, true) }, "只補未分類")),
        d.description ? el("div", { class: "muted" }, `判斷準則：${d.description}`) : null,
        el("table", {},
          el("thead", {}, el("tr", {}, el("th", {}, "分類"), el("th", {}, "判斷標準"), el("th", {}, "書籤數"))),
          el("tbody", {}, rows)),
        el("div", { class: "muted" }, `已標記 ${tagged} 筆`)));
    });
  }

  // ------------------------------------------------------------ jobs
  async function watchJob(jobId, label) {
    const prog = el("progress", { max: 1, value: 0 });
    const text = el("span", {}, " 排隊中…");
    const cancelBtn = el("button", { type: "button", class: "btn-sm", onclick: async () => {
      try { await api(`/api/jobs/${jobId}/cancel`, { method: "POST" }); } catch (e) { msg(e.message, false); }
    } }, "取消");
    const row = el("div", { class: "job" }, el("b", {}, label), prog, text, " ", cancelBtn);
    $("#jobs").appendChild(row);
    const statusName = { queued: "排隊中", running: "執行中", done: "完成", failed: "失敗", cancelled: "已取消" };
    const j = await pollJob(jobId, (j) => {
      prog.max = Math.max(j.total || 0, 1);
      prog.value = j.done || 0;
      text.textContent = ` ${statusName[j.status] || j.status} ${j.done || 0}/${j.total || 0}` + (j.error ? `（${j.error.split("\n")[0]}）` : "");
      text.title = j.error || "";
    });
    cancelBtn.remove();
    await renderSummary();
    return j;
  }

  async function runDim(d, onlyMissing) {
    const q = onlyMissing ? `對欄位「${d.question}」中尚未分類的書籤執行 AI 分類？`
                          : `重新執行欄位「${d.question}」的 AI 分類？（手動標記的資料不會被覆蓋）`;
    if (!confirm(q)) return;
    try {
      const r = await api("/api/jobs/classify", { method: "POST", body: { dim_key: d.key, only_missing: onlyMissing } });
      watchJob(r.job_id, `AI 分類：${d.question}`);
    } catch (e) { msg(e.message, false); }
  }

  // ------------------------------------------------------------ validate / save
  async function validate() {
    try {
      const s = parseTA();
      await api("/api/schema/validate", { method: "POST", body: { new_schema: s } });
      msg("驗證通過 ✓");
      return s;
    } catch (e) { msg(e.message, false); return null; }
  }

  function qOf(schema, key) {
    const d = (schema.dimensions || []).find((x) => x.key === key);
    return d ? d.question : key;
  }

  function buildActions(diff, newSchema) {
    const actions = [];
    const rerun = new Set();
    for (const [dim, c] of Object.entries(diff.categories || {})) {
      for (const [o, n] of c.renamed) {
        if (confirm(`欄位「${qOf(newSchema, dim)}」：是否把現有資料中的『${o}』全部換成『${n}』？`))
          actions.push({ type: "rename", dim, old: o, new: n });
      }
      for (const v of c.removed) {
        if (confirm(`欄位「${qOf(newSchema, dim)}」：分類『${v}』已刪除，是否清除資料中已標記為『${v}』的標籤？`))
          actions.push({ type: "clear_value", dim, value: v });
      }
    }
    for (const dim of diff.dimensions_removed || []) {
      if (confirm(`欄位『${qOf(current, dim)}』已刪除，是否刪除此欄位所有標籤資料？`))
        actions.push({ type: "drop_dim", dim });
    }
    const changedDims = new Set([...(diff.question_changed || []), ...Object.keys(diff.categories || {})]);
    for (const dim of changedDims) {
      const c = (diff.categories || {})[dim] || { added: [], removed: [], renamed: [], criteria_changed: [] };
      const parts = [];
      if ((diff.question_changed || []).includes(dim)) parts.push("問句");
      if (c.criteria_changed.length) parts.push("判斷標準");
      if (c.added.length || c.removed.length) parts.push("分類");
      if (!parts.length) continue; // only renames: no need to re-classify
      if (confirm(`欄位『${qOf(newSchema, dim)}』的${parts.join("/")}有變更，是否立即重新執行此欄位的 AI 分類？`))
        rerun.add(dim);
    }
    for (const dim of diff.dimensions_added || []) {
      if (confirm(`新欄位『${qOf(newSchema, dim)}』，是否立即執行 AI 分類？`)) rerun.add(dim);
    }
    rerun.forEach((dim) => actions.push({ type: "rerun", dim }));
    return actions;
  }

  async function save() {
    let s;
    try { s = parseTA(); } catch (e) { msg(e.message, false); return; }
    try {
      const diff = await api("/api/schema/diff", { method: "POST", body: { new_schema: s } });
      const actions = buildActions(diff, s);
      const r = await api("/api/schema/apply", { method: "POST", body: { new_schema: s, actions } });
      current = r.schema;
      setTA(current);
      renderForm(current);
      const res = r.result;
      msg(`已儲存 ✓ 改名 ${res.renamed} 筆、清除 ${res.cleared} 筆、刪除欄位資料 ${res.dropped} 筆` +
          (r.jobs.length ? `，已啟動 ${r.jobs.length} 個 AI 分類工作` : ""));
      await renderSummary();
      r.jobs.forEach((j) => watchJob(j.job_id, `AI 分類：${qOf(current, j.dim)}`));
    } catch (e) { msg("儲存失敗：" + e.message, false); }
  }

  // ------------------------------------------------------------ wiring
  $("#btn-validate").addEventListener("click", validate);
  $("#btn-save").addEventListener("click", save);
  $("#btn-format").addEventListener("click", () => { try { setTA(parseTA()); msg(""); } catch (e) { msg(e.message, false); } });
  $("#btn-reload").addEventListener("click", () => { if (confirm("放棄未儲存的修改並重新載入？")) load().then(() => msg("已重新載入")); });
  $("#btn-form-from-json").addEventListener("click", () => { try { renderForm(parseTA()); msg(""); } catch (e) { msg(e.message, false); } });
  ta.addEventListener("change", () => { try { renderForm(parseTA()); } catch (e) { /* keep form; user still typing */ } });
  $("#btn-add-dim").addEventListener("click", () => {
    const card = dimCard({ key: "", question: "", description: "", multi: false, weight: 1.0,
                           categories: [{ name: "", criteria: "" }] });
    $("#form-editor").appendChild(card);
    card.querySelector(".d-key").focus();
  });
  $("#file-upload").addEventListener("change", (ev) => {
    const f = ev.target.files[0];
    if (!f) return;
    const rd = new FileReader();
    rd.onload = () => {
      try {
        const s = JSON.parse(rd.result);
        setTA(s); renderForm(s);
        msg("已載入檔案，請檢查後按「儲存」。");
      } catch (e) { msg("檔案不是有效的 JSON：" + e.message, false); }
      ev.target.value = "";
    };
    rd.readAsText(f, "utf-8");
  });
  $("#btn-llm-test").addEventListener("click", async () => {
    const out = $("#llm-result");
    out.textContent = "測試中…";
    try {
      const r = await api("/api/llm/test");
      out.textContent = r.ok ? `連線成功 ✓ 回覆：${r.reply}` : `失敗：${r.error}`;
      out.style.color = r.ok ? "var(--ok)" : "var(--danger)";
    } catch (e) { out.textContent = "失敗：" + e.message; out.style.color = "var(--danger)"; }
  });

  load().catch((e) => msg("載入失敗：" + e.message, false));
})();
