// 變更紀錄 page: batch list, per-cell diffs, selective conflict-aware restore.
(function () {
  const $ = (s, root = document) => root.querySelector(s);
  const form = $("#hist-filters");
  const listEl = $("#batches");
  const moreBtn = $("#btn-more");
  const qs = new URLSearchParams(location.search);
  const onlyBatch = qs.get("batch");
  let page = 1;

  function el(tag, attrs = {}, ...children) {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "class") e.className = v;
      else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
      else if (v !== undefined && v !== null && v !== false) e.setAttribute(k, v === true ? "" : v);
    }
    for (const c of children.flat()) {
      if (c === null || c === undefined || c === false) continue;
      e.appendChild(typeof c === "string" || typeof c === "number" ? document.createTextNode(String(c)) : c);
    }
    return e;
  }
  function msg(text, ok = true) {
    const m = $("#msg");
    m.textContent = text || "";
    m.className = text ? (ok ? "ok" : "err") : "";
  }
  const fmtTs = (ts) => (ts || "").replace("T", " ").replace(/\+00:00$/, " UTC").slice(0, 23);
  const SRC = { ai: "AI", manual: "手動", rule: "規則", default: "預設" };
  const ACTOR_CLS = { manual: "badge-manual", ai_job: "badge-ai", rules: "badge-rule", restore: "badge-accent",
                      delete: "badge-danger", schema_apply: "badge-warn", reimport: "badge-ok" };

  function decode(v) {
    if (v == null || v === "") return [];
    if (typeof v === "string" && v.startsWith("[")) { try { return JSON.parse(v); } catch (e) { /* plain */ } }
    return [v];
  }
  function cellView(c) {
    if (!c) return el("span", { class: "muted" }, "（空）");
    const src = c.source || "";
    return el("span", { class: "chip " + src, title: `來源：${SRC[src] || src}` + (c.rule_id ? `（${c.rule_id}）` : "") +
                                                 (c.confidence != null ? ` · 信心 ${Number(c.confidence).toFixed(2)}` : "") +
                                                 (c.locked ? " · 已鎖定" : "") },
      decode(c.value).join("、"), (src === "ai" || src === "manual") ? null : el("span", { class: "chip-src" }, SRC[src] || src),
      c.locked ? " 🔒" : null);
  }

  function filterParams() {
    const fd = new FormData(form);
    const p = new URLSearchParams();
    for (const k of ["dim", "bookmark", "actor", "from", "to"]) { const v = (fd.get(k) || "").trim(); if (v) p.set(k, v); }
    p.set("show_reverted", fd.get("show_reverted") ? "1" : "0");
    return p;
  }

  async function loadBatches(reset = true) {
    if (reset) { page = 1; listEl.innerHTML = ""; }
    if (onlyBatch && reset) {
      try {
        const b = await api(`/api/history/batches/${encodeURIComponent(onlyBatch)}`);
        $("#hist-meta").textContent = "";
        $("#hist-meta").append("只顯示一批變更。", el("a", { href: "/history" }, "顯示全部紀錄"));
        b.count = b.entries.length;
        b.n_reverted = b.entries.filter((e) => e.reverted_by).length;
        b.status = b.count && b.n_reverted === b.count ? "reverted" : (b.n_reverted ? "partial" : "");
        const card = batchCard(b);
        listEl.appendChild(card);
        card.open = true;
      } catch (e) { msg("找不到這批變更：" + e.message, false); }
      moreBtn.hidden = true;
      return;
    }
    const p = filterParams();
    p.set("page", page);
    const data = await api("/api/history/batches?" + p.toString());
    $("#hist-meta").textContent = `共 ${data.total} 批變更（最新的在最上面）`;
    if (!data.batches.length && page === 1) {
      listEl.appendChild(el("div", { class: "empty-state" }, el("p", {}, "沒有符合條件的變更紀錄。")));
    }
    data.batches.forEach((b) => listEl.appendChild(batchCard(b)));
    moreBtn.hidden = page * data.limit >= data.total;
  }

  function statusBadge(b) {
    if (b.status === "reverted") return el("span", { class: "badge" }, "已還原");
    if (b.status === "partial") return el("span", { class: "badge badge-warn" }, `部分還原 ${b.n_reverted}/${b.count}`);
    return null;
  }

  function batchCard(b) {
    const body = el("div", { class: "batch-body" });
    const det = el("details", { class: "batch" + (b.status === "reverted" ? " is-reverted" : ""), "data-batch": b.id },
      el("summary", {},
        el("span", { class: "batch-ts num" }, fmtTs(b.ts)),
        el("span", { class: "badge no-icon " + (ACTOR_CLS[b.actor] || "") }, b.actor_label || b.actor),
        el("span", { class: "batch-title" }, b.title),
        el("span", { class: "spacer" }),
        statusBadge(b),
        el("span", { class: "badge" }, `${b.count} 項`)),
      body);
    let loaded = false;
    det.addEventListener("toggle", () => { if (det.open && !loaded) { loaded = true; loadEntries(b, body); } });
    return det;
  }

  async function loadEntries(b, body) {
    body.innerHTML = "";
    body.appendChild(el("p", { class: "muted small" }, "載入中…"));
    const p = new URLSearchParams();
    const bm = (new FormData(form).get("bookmark") || "").trim();
    if (/^\d+$/.test(bm)) p.set("bookmark", bm);
    const dim = new FormData(form).get("dim");
    if (dim) p.set("dim", dim);
    let data;
    try { data = await api(`/api/history/batches/${b.id}?` + p.toString()); }
    catch (e) { body.innerHTML = ""; body.appendChild(el("p", { class: "err" }, e.message)); return; }
    body.innerHTML = "";
    if (p.toString() && data.entries.length) body.appendChild(el("p", { class: "muted small" }, "（依篩選只列出相關的項目）"));
    const checks = [];
    const allChk = el("input", { type: "checkbox", title: "全選此批", onchange: () => checks.forEach((c) => { if (!c.disabled) c.checked = allChk.checked; }) });
    const rows = data.entries.map((e) => {
      const chk = el("input", { type: "checkbox", class: "entry-chk", value: e.id, disabled: !!e.reverted_by || e.kind === "schema" });
      checks.push(chk);
      let what, before, after, state;
      if (e.kind === "tag") {
        what = el("span", { class: "mono" }, e.dim_key);
        before = cellView(e.old); after = cellView(e.new);
      } else if (e.kind === "bookmark") {
        what = el("span", {}, e.action === "deleted" ? "刪除書籤" : "還原書籤");
        before = e.action === "deleted" ? el("span", {}, `書籤＋${e.n_tags} 個標籤`) : el("span", { class: "muted" }, "（不存在）");
        after = e.action === "deleted" ? el("span", { class: "muted" }, "（已刪除）") : el("span", {}, `書籤＋${e.n_tags} 個標籤`);
      } else {
        what = el("span", {}, "標籤定義");
        before = e.has_old ? el("a", { href: `/schema?from_history=${e.id}&which=old`, title: "在標籤定義頁載入，儲存時照常比對差異並詢問" }, "載入修改前版本")
                           : el("span", { class: "muted" }, "（無）");
        after = el("a", { href: `/schema?from_history=${e.id}&which=new` }, "載入修改後版本");
      }
      if (e.reverted_by) state = el("span", { class: "badge" }, "已還原");
      else if (e.kind === "schema") state = el("span", { class: "muted small" }, "到標籤定義頁還原");
      else if (e.kind === "tag" && !e.bookmark_exists) state = el("span", { class: "badge badge-danger" }, "書籤已刪除");
      else if (e.conflict) state = el("span", { class: "badge badge-warn", title: e.kind === "tag" ? "目前的值和這次改成的值不同：之後又被改過" : "" },
                                      e.kind === "tag" ? "之後又改過" : "無法還原");
      else state = el("span", { class: "badge badge-ok" }, "可還原");
      const cur = e.kind === "tag" && e.conflict && e.bookmark_exists ? cellView(e.current) : el("span", { class: "muted small" }, e.kind === "tag" ? "＝改成的值" : "");
      return el("tr", { class: e.reverted_by ? "is-reverted" : "" },
        el("td", {}, chk),
        el("td", { class: "truncate entry-title", title: e.url || "" },
          e.bookmark_id ? el("span", { class: "muted num" }, `#${e.bookmark_id} `) : null, e.title || (e.kind === "schema" ? "—" : "（已不存在）")),
        el("td", {}, what),
        el("td", {}, before), el("td", { class: "arrow" }, "→"), el("td", {}, after),
        el("td", {}, cur), el("td", {}, state));
    });
    body.appendChild(el("div", { class: "table-wrap entries-wrap" }, el("table", { class: "entries-table bare" },
      el("thead", {}, el("tr", {}, el("th", {}, allChk), el("th", {}, "書籤"), el("th", {}, "欄位"), el("th", {}, "原本"), el("th", {}, ""),
                                  el("th", {}, "改成"), el("th", {}, "目前"), el("th", {}, "狀態"))),
      el("tbody", {}, rows))));
    const plan = el("div", { class: "restore-plan" });
    const selected = () => checks.filter((c) => c.checked && !c.disabled).map((c) => Number(c.value));
    body.appendChild(el("div", { class: "row batch-actions" },
      el("button", { type: "button", onclick: () => {
        const ids = selected();
        if (!ids.length) { alert("請先勾選要還原的項目"); return; }
        preview({ entry_ids: ids }, plan, b, body);
      } }, "還原所選"),
      el("button", { type: "button", onclick: () => preview({ batch_id: b.id }, plan, b, body) }, "還原整批"),
      el("span", { class: "muted small" }, "會先顯示預覽，確認後才寫入。")));
    body.appendChild(plan);
  }

  async function preview(target, plan, b, body) {
    plan.innerHTML = "";
    let p;
    try { p = await api("/api/history/restore/preview", { method: "POST", body: target }); }
    catch (e) { plan.appendChild(el("p", { class: "err" }, e.message)); return; }
    const c = p.counts || {};
    const ok = c.ok || 0, conflict = c.conflict || 0;
    const force = el("input", { type: "checkbox", class: "force-chk" });
    const parts = [el("b", {}, `將還原 ${ok} 項`)];
    if (conflict) parts.push(`；${conflict} 項之後又被改過（衝突），預設略過`);
    if (c.reverted) parts.push(`；${c.reverted} 項已還原過`);
    if (c.missing) parts.push(`；${c.missing} 項無法還原（書籤已不存在或已重新建立）`);
    if (c.schema) parts.push(`；${c.schema} 項標籤定義變更請到標籤定義頁載入後儲存`);
    const go = el("button", { type: "button", class: "btn-primary", onclick: async () => {
      go.disabled = true;
      try {
        const r = await api("/api/history/restore", { method: "POST", body: Object.assign({}, target, { force_conflicts: force.checked }) });
        msg(r.restored ? `已還原 ${r.restored} 項 ✓（這次還原也記在最上面，可以再還原回去）` : "沒有任何項目被還原");
        await loadBatches(true);
        window.scrollTo({ top: 0, behavior: "smooth" });
      } catch (e) { plan.appendChild(el("p", { class: "err" }, "還原失敗：" + e.message)); go.disabled = false; }
    } }, "確認還原");
    const confl = conflict ? p.entries.filter((e) => e.status === "conflict").slice(0, 10) : [];
    plan.appendChild(el("div", { class: "alert alert-warn" }, el("div", { class: "alert-body" },
      el("div", {}, ...parts, "。"),
      confl.length ? el("ul", { class: "small conflict-list" }, confl.map((e) => el("li", {},
        `#${e.bookmark_id} ${e.title || ""}　${e.dim_key || ""}：目前 `, cellView(e.current), "，這次改成 ", cellView(e.new), "，還原會變回 ", cellView(e.old)))) : null,
      el("div", { class: "row" },
        conflict ? el("label", {}, force, " 仍要覆蓋（衝突的格子也還原）") : null,
        el("span", { class: "spacer" }),
        el("button", { type: "button", class: "btn-ghost", onclick: () => { plan.innerHTML = ""; } }, "取消"),
        go))));
    if (!ok && !conflict) go.disabled = true;
    force.addEventListener("change", () => { go.disabled = !ok && !force.checked; });
  }

  // ------------------------------------------------------------ wiring
  if (qs.get("bookmark")) form.elements.bookmark.value = qs.get("bookmark");
  for (const k of ["dim", "actor"]) if (qs.get(k)) form.elements[k].value = qs.get(k);
  form.addEventListener("submit", (ev) => {
    ev.preventDefault();
    if (onlyBatch) { const p = filterParams(); location.href = "/history?" + p.toString(); return; }
    loadBatches(true).catch((e) => msg(e.message, false));
  });
  $("#btn-clear-filters").addEventListener("click", () => {
    form.reset();
    if (onlyBatch || location.search) { location.href = "/history"; return; }
    loadBatches(true).catch((e) => msg(e.message, false));
  });
  moreBtn.addEventListener("click", () => { page += 1; loadBatches(false).catch((e) => msg(e.message, false)); });
  $("#btn-purge").addEventListener("click", async () => {
    if (!confirm("清除 90 天前的變更紀錄？清除後那些變更就不能再還原。")) return;
    try {
      const r = await api("/api/history/purge", { method: "POST", body: { days: 90 } });
      msg(`已清除 ${r.deleted_batches} 批舊紀錄`);
      loadBatches(true);
    } catch (e) { msg(e.message, false); }
  });
  loadBatches(true).catch((e) => msg("載入失敗：" + e.message, false));
})();
