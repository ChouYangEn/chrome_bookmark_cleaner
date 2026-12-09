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
    renderRules(current);
    await renderSummary();
    const qs = new URLSearchParams(location.search);
    const hid = qs.get("from_history");
    if (hid) {
      try {
        const snap = await api(`/api/history/schema/${encodeURIComponent(hid)}`);
        const which = qs.get("which") === "new" ? "new" : "old";
        const s = snap[which];
        if (!s) throw new Error("這個版本沒有內容");
        setTA(s); renderForm(s); renderRules(s);
        msg(`已載入 ${snap.ts.replace("T", " ").slice(0, 19)} ${which === "old" ? "修改前" : "修改後"}的標籤定義版本。檢查後按「儲存」，會照常比對差異並逐項詢問。`);
      } catch (e) { msg("無法載入歷史版本：" + e.message, false); }
    }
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
    card._origKey = d.key || "";
    card.addEventListener("input", formToJSON);
    card.addEventListener("change", formToJSON);
    return card;
  }

  function formToJSON() {
    let base = {};
    try { base = parseTA(); } catch (e) { base = { version: (current && current.version) || 1 }; }
    const dims = [];
    const baseDims = base.dimensions || [];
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
      // non-form fields (rules, resolvers, default…) come fresh from the JSON: the rule editor may have changed them
      const prev = baseDims.find((x) => x.key && x.key === card._origKey);
      const fresh = prev ? Object.fromEntries(Object.entries(prev).filter(([k]) =>
        !["key", "question", "description", "multi", "weight", "categories"].includes(k))) : card._extra;
      dims.push(Object.assign({}, fresh, {
        key: card.querySelector(".d-key").value.trim(),
        question: card.querySelector(".d-question").value.trim(),
        description: card.querySelector(".d-description").value.trim(),
        multi: card.querySelector(".d-multi").checked,
        weight: isNaN(w) ? 1.0 : w,
        categories: cats,
      }));
      card._origKey = card.querySelector(".d-key").value.trim();
    });
    base.dimensions = dims;
    setTA(base);
  }

  // ------------------------------------------------------------ rules editor (per column)
  function describe(c) {
    if (!c || typeof c !== "object") return "?";
    if (Array.isArray(c.all)) return "（" + c.all.map(describe).join(" 且 ") + "）";
    if (Array.isArray(c.any)) return "（" + c.any.map(describe).join(" 或 ") + "）";
    if (c.not) return "非 " + describe(c.not);
    const v = Array.isArray(c.value) ? c.value.join("、") : (c.value ?? "");
    return `${c.field} ${c.op} ${v}${c.case ? "（分大小寫）" : ""}`.trim();
  }
  function actionText(t) {
    if (!t) return "?";
    if (t.set !== undefined) return `設為「${t.set}」`;
    if (Array.isArray(t.add)) return `加上「${t.add.join("、")}」`;
    return "?";
  }
  function effResolvers(d) {
    return Array.isArray(d.resolvers) && d.resolvers.length ? d.resolvers : ((d.rules || []).length ? ["rules", "ai"] : ["ai"]);
  }
  // write one column's field back into the main JSON textarea (the source of truth)
  function updateDim(key, mutate) {
    let s;
    try { s = parseTA(); } catch (e) { msg(e.message, false); return null; }
    const d = (s.dimensions || []).find((x) => x.key === key);
    if (!d) return null;
    mutate(d);
    setTA(s);
    return d;
  }

  function renderRules(schema) {
    const box = $("#rules-editor");
    box.innerHTML = "";
    (schema.dimensions || []).forEach((d) => { if (d.key) box.appendChild(ruleCard(d)); });
  }

  function ruleCard(d) {
    const key = d.key;
    const cats = (d.categories || []).map((c) => c.name).filter(Boolean);
    const list = el("tbody");
    const hitsById = {};
    const pipe = el("span", { class: "row gap-sm pipeline" });
    const note = el("div", { class: "small rules-note" });
    const ta2 = el("textarea", { class: "rules-json mono", spellcheck: "false", rows: 8, "aria-label": `欄位 ${key} 的規則 JSON` });
    const result = el("div", { class: "rules-result" });
    let rules = Array.isArray(d.rules) ? d.rules : [];
    ta2.value = JSON.stringify(rules, null, 2);

    function drawPipe(dim) {
      pipe.innerHTML = "";
      const label = { rules: "規則", ai: "AI" };
      effResolvers(dim).forEach((r, i) => {
        if (i) pipe.appendChild(el("span", { class: "muted" }, "→"));
        pipe.appendChild(el("span", { class: "badge no-icon " + (r === "rules" ? "badge-rule" : "badge-ai") }, label[r] || r));
      });
      if (dim.default) { pipe.appendChild(el("span", { class: "muted" }, "→")); pipe.appendChild(el("span", { class: "badge" }, `預設：${dim.default}`)); }
    }
    function drawList() {
      list.innerHTML = "";
      if (!rules.length) {
        list.appendChild(el("tr", {}, el("td", { colspan: 6, class: "muted" }, "還沒有規則。在下方 JSON 貼上或按「插入範例」。")));
        return;
      }
      rules.forEach((r, i) => {
        const chk = el("input", { type: "checkbox", checked: r.enabled !== false, title: "啟用 / 停用",
          onchange: () => { rules[i].enabled = chk.checked; syncFromList(); } });
        const hits = hitsById[r.id];
        list.appendChild(el("tr", { class: r.enabled === false ? "muted" : "" },
          el("td", {}, chk),
          el("td", { class: "mono nowrap" }, String(r.id ?? "")),
          el("td", {}, r.name || ""),
          el("td", { class: "cond" }, describe(r.when)),
          el("td", { class: "nowrap" }, actionText(r.then), r.stop === false ? el("span", { class: "muted small" }, "（繼續）") : null),
          el("td", { class: "num" }, hits === undefined ? "—" : String(hits))));
      });
    }
    function syncFromList() {
      ta2.value = JSON.stringify(rules, null, 2);
      writeBack();
      drawList();
    }
    function writeBack() {
      const dim = updateDim(key, (x) => {
        const had = (x.rules || []).length;
        x.rules = rules;
        const res = effResolvers(x);
        if (rules.length && !had && !res.includes("rules")) {
          x.resolvers = ["rules", ...res];
          note.textContent = "已自動把「規則」加到此欄位的 resolvers 最前面。";
        }
      });
      if (dim) drawPipe(dim);
    }
    ta2.addEventListener("input", () => {
      try {
        const v = JSON.parse(ta2.value);
        if (!Array.isArray(v)) throw new Error("規則 JSON 必須是陣列 [ … ]");
        rules = v;
        ta2.classList.remove("invalid");
        note.textContent = "";
        writeBack();
        drawList();
      } catch (e) {
        ta2.classList.add("invalid");
        note.textContent = "JSON 尚未完成：" + e.message;
      }
    });

    const modeSel = el("select", { class: "rule-mode", title: "rule_mode", onchange: () => updateDim(key, (x) => { x.rule_mode = modeSel.value; }) },
      el("option", { value: "first" }, "first：第一條符合的規則決定"),
      el("option", { value: "all" }, "all：所有符合的規則都套用"));
    modeSel.value = d.rule_mode || "first";
    const defSel = el("select", { class: "rule-default", onchange: () => {
      const dim = updateDim(key, (x) => { x.default = defSel.value || null; });
      if (dim) drawPipe(dim);
    } }, el("option", { value: "" }, "（無預設值）"), cats.map((c) => el("option", { value: c }, c)));
    defSel.value = d.default || "";

    async function test() {
      if (ta2.classList.contains("invalid")) { msg("規則 JSON 有錯誤，請先修正", false); return; }
      let s;
      try { s = parseTA(); } catch (e) { msg(e.message, false); return; }
      result.innerHTML = "";
      result.appendChild(el("p", { class: "muted small" }, "測試中…"));
      try {
        const r = await api("/api/rules/preview", { method: "POST", body: { dim_key: key, rules, rule_mode: modeSel.value, schema: s } });
        Object.keys(hitsById).forEach((k) => delete hitsById[k]);
        Object.assign(hitsById, r.by_rule || {});
        drawList();
        result.innerHTML = "";
        result.appendChild(el("div", { class: "row gap-lg preview-stats" },
          el("span", {}, "符合 ", el("b", {}, String(r.matched)), ` / ${r.total} 筆`),
          el("span", {}, "會變更 ", el("b", {}, String(r.would_change))),
          el("span", {}, "🔒 已鎖定不會更動 ", el("b", {}, String(r.blocked_by_lock))),
          r.cleared ? el("span", {}, "規則不再符合、會清空 ", el("b", {}, String(r.cleared))) : null));
        if (r.samples.length) {
          result.appendChild(el("div", { class: "table-wrap preview-wrap" }, el("table", { class: "data-table" },
            el("thead", {}, el("tr", {}, el("th", {}, "#"), el("th", {}, "書籤"), el("th", {}, "目前"), el("th", {}, "套用後"), el("th", {}, "規則"))),
            el("tbody", {}, r.samples.map((x) => el("tr", {},
              el("td", { class: "num" }, String(x.id)),
              el("td", { class: "truncate sample-title", title: x.url }, x.title),
              el("td", {}, x.old ? el("span", { class: "chip " + (x.old_source || "") }, x.old) : el("span", { class: "muted" }, "—")),
              el("td", {}, x.new ? el("span", { class: "chip rule" }, x.new) : el("span", { class: "muted" }, "（清空）")),
              el("td", { class: "mono small" }, x.rule_id || "")))))));
          if (r.would_change > r.samples.length) result.appendChild(el("p", { class: "muted small" }, `只列出前 ${r.samples.length} 筆。`));
        } else {
          result.appendChild(el("p", { class: "muted small" }, "沒有任何書籤會因此改變。"));
        }
      } catch (e) {
        result.innerHTML = "";
        result.appendChild(el("div", { class: "alert alert-danger" }, el("div", { class: "alert-body" }, "規則有誤：" + e.message)));
      }
    }
    let jsonBox = null;
    function insertExample() {
      if (jsonBox) jsonBox.open = true;
      const n = rules.length + 1;
      const ex = { id: `r${n}`, name: "範例：GitHub", enabled: true,
        when: { field: "host", op: "domain_is", value: "github.com" },
        then: d.multi ? { add: [cats[0] || ""] } : { set: cats[0] || "" } };
      while (rules.some((r) => r.id === ex.id)) ex.id += "_";
      rules = rules.concat([ex]);
      syncFromList();
    }

    drawPipe(d);
    drawList();
    return el("section", { class: "card rule-card", "data-dim": key },
      el("div", { class: "row rule-card-head" },
        el("h4", { class: "card-title", style: "margin:0" }, d.question || key, " ", el("span", { class: "badge mono" }, key), d.multi ? el("span", { class: "badge" }, "可複選") : null),
        el("span", { class: "spacer" }),
        el("span", { class: "muted small" }, "流程"), pipe),
      el("div", { class: "row rule-opts" },
        el("label", { class: "field" }, "規則模式", modeSel),
        el("label", { class: "field" }, "預設值（都沒決定時）", defSel)),
      el("table", { class: "data-table rules-table" },
        el("thead", {}, el("tr", {}, el("th", {}, "啟用"), el("th", {}, "id"), el("th", {}, "名稱"), el("th", {}, "條件"), el("th", {}, "動作"), el("th", { class: "num" }, "命中"))),
        list),
      jsonBox = el("details", { class: "rules-json-box" },
        el("summary", {}, "編輯規則 JSON"),
        ta2),
      note,
      el("div", { class: "row" },
        el("button", { type: "button", class: "btn-primary btn-test-rules", onclick: test }, "測試規則"),
        el("button", { type: "button", onclick: insertExample }, "插入範例"),
        el("span", { class: "muted small" }, "測試不會寫入資料；按頁面上方「儲存」才生效。")),
      result);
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
      text.textContent = ` ${statusName[j.status] || j.status} ${j.done || 0}/${j.total || 0}` +
        (j.note ? `（${j.note}）` : (j.error && !j.failure ? `（${j.error.split("\n")[0]}）` : ""));
      text.title = j.error || "";
    });
    cancelBtn.remove();
    if (j.status === "failed" && j.failure) {
      row.after(jobFailureBox(j, (newId, how) => watchJob(newId, `${label}（${how}）`)));
    }
    await renderSummary();
    return j;
  }

  async function runDim(d, onlyMissing) {
    const q = onlyMissing ? `對欄位「${d.question}」中尚未分類的書籤執行分類（規則 → AI）？`
                          : `重新執行欄位「${d.question}」（規則 → AI）？（已鎖定的格子，例如手動標記，不會被覆蓋）`;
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

  async function buildActions(diff, newSchema) {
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
    // rules / default changed: apply rules only (no LLM, runs at once)
    const ruleDims = new Set([...(diff.rules_changed || []), ...(diff.default_changed || []), ...(diff.resolvers_changed || [])]);
    for (const dim of ruleDims) {
      if (rerun.has(dim)) continue; // a full rerun runs the rules first anyway
      const nd = (newSchema.dimensions || []).find((x) => x.key === dim);
      if (!nd) continue;
      let n = "?", m = "?";
      try {
        const p = await api("/api/rules/preview", { method: "POST", body: { dim_key: dim, schema: newSchema } });
        n = p.would_change + p.blocked_by_lock; m = p.blocked_by_lock;
        if (!p.would_change && !p.matched && !(nd.default)) continue;
      } catch (e) { /* the apply call will report invalid rules */ }
      if (confirm(`欄位『${nd.question || dim}』的規則已變更，將影響 ${n} 筆（其中 ${m} 筆已鎖定，不會更動）。是否立即套用規則？`))
        actions.push({ type: "rerun", dim, resolvers: ["rules"] });
    }
    return actions;
  }

  async function save() {
    let s;
    try { s = parseTA(); } catch (e) { msg(e.message, false); return; }
    try {
      const diff = await api("/api/schema/diff", { method: "POST", body: { new_schema: s } });
      const actions = await buildActions(diff, s);
      const r = await api("/api/schema/apply", { method: "POST", body: { new_schema: s, actions } });
      current = r.schema;
      setTA(current);
      renderForm(current);
      renderRules(current);
      const res = r.result;
      const inline = r.jobs.filter((j) => j.status);
      const queued = r.jobs.filter((j) => !j.status);
      msg(`已儲存 ✓ 改名 ${res.renamed} 筆、清除 ${res.cleared} 筆、刪除欄位資料 ${res.dropped} 筆` +
          inline.map((j) => `；已套用「${qOf(current, j.dim)}」的規則（${j.batch ? j.batch.count + " 格變更" : "沒有變更"}）`).join("") +
          (queued.length ? `，已啟動 ${queued.length} 個 AI 分類工作` : ""));
      const links = inline.filter((j) => j.batch);
      if (links.length) {
        const m = $("#msg");
        m.appendChild(document.createTextNode(" "));
        links.forEach((j) => m.appendChild(el("a", { href: `/history?batch=${j.batch.id}`, class: "btn btn-sm btn-ghost" }, "查看這次的變更 / 還原")));
      }
      await renderSummary();
      queued.forEach((j) => watchJob(j.job_id, `AI 分類：${qOf(current, j.dim)}`));
    } catch (e) { msg("儲存失敗：" + e.message, false); }
  }

  // ------------------------------------------------------------ wiring
  $("#btn-validate").addEventListener("click", validate);
  $("#btn-save").addEventListener("click", save);
  $("#btn-format").addEventListener("click", () => { try { setTA(parseTA()); msg(""); } catch (e) { msg(e.message, false); } });
  $("#btn-reload").addEventListener("click", () => { if (confirm("放棄未儲存的修改並重新載入？")) load().then(() => msg("已重新載入")); });
  $("#btn-form-from-json").addEventListener("click", () => { try { const s = parseTA(); renderForm(s); renderRules(s); msg(""); } catch (e) { msg(e.message, false); } });
  ta.addEventListener("change", () => { try { const s = parseTA(); renderForm(s); renderRules(s); } catch (e) { /* keep form; user still typing */ } });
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
        setTA(s); renderForm(s); renderRules(s);
        msg("已載入檔案，請檢查後按「儲存」。");
      } catch (e) { msg("檔案不是有效的 JSON：" + e.message, false); }
      ev.target.value = "";
    };
    rd.readAsText(f, "utf-8");
  });
  load().catch((e) => msg("載入失敗：" + e.message, false));
})();
