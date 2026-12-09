// Big table interactions (Agent A)
(function () {
  const statusEl = document.getElementById("job-status");
  const setStatus = (t) => { if (statusEl) statusEl.textContent = t; };
  const progEl = document.getElementById("job-progress");
  const setProgress = (j) => {
    if (!progEl) return;
    if (!j) { progEl.hidden = true; return; }
    progEl.hidden = false;
    progEl.max = Math.max(j.total || 0, 1);
    progEl.value = j.done || 0;
  };

  const SOURCES = ["ai", "manual", "rule", "default"];
  const SRC_LABEL = { ai: "AI", manual: "手動", rule: "規則", default: "預設值" };
  function tipOf(tag) {
    if (!tag) return "未標記";
    return "來源：" + (SRC_LABEL[tag.source] || tag.source) +
      (tag.source === "rule" && tag.rule_id ? `（${tag.rule_id}）` : "") +
      (tag.confidence != null ? " · 信心 " + Number(tag.confidence).toFixed(2) : "") +
      (tag.locked ? " · 🔒 已鎖定（一般重算不會更動）" : " · 未鎖定");
  }
  function applySource(td, tag) {
    td.classList.remove(...SOURCES, "locked");
    const sel = td.querySelector("select, summary");
    if (sel) sel.classList.remove(...SOURCES);
    const lock = td.querySelector(".lock-btn");
    if (tag) {
      td.classList.add(tag.source);
      if (tag.locked) td.classList.add("locked");
      if (sel) sel.classList.add(tag.source);
    }
    td.title = tipOf(tag);
    if (lock) {
      lock.hidden = !tag;
      lock.textContent = tag && tag.locked ? "🔒" : "🔓";
      lock.title = tag && tag.locked ? "已鎖定：點一下解除鎖定" : "點一下鎖定（之後的重算不會更動）";
    }
  }

  // per-cell lock toggle
  document.querySelectorAll("td.tag-cell .lock-btn").forEach((btn) => {
    btn.addEventListener("click", async (ev) => {
      ev.preventDefault();
      const td = btn.closest("td");
      const locked = !td.classList.contains("locked");
      try {
        const r = await api("/api/table/lock", { method: "POST",
          body: { bookmark_id: Number(td.closest("tr").dataset.id), dim_key: td.dataset.dim, locked } });
        applySource(td, r.tag);
      } catch (e) { alert("無法變更鎖定：" + e.message); }
    });
  });

  async function saveTag(td, value) {
    const tr = td.closest("tr");
    try {
      const res = await api("/api/table/tag", {
        method: "POST",
        body: { bookmark_id: Number(tr.dataset.id), dim_key: td.dataset.dim, value: value },
      });
      applySource(td, res.tag);
      return res.tag;
    } catch (e) {
      alert("儲存失敗：" + e.message);
    }
  }

  // single-valued dims
  document.querySelectorAll("select.tag-select").forEach((sel) => {
    sel.addEventListener("change", () => saveTag(sel.closest("td"), sel.value || null));
  });

  // multi-valued dims
  document.querySelectorAll("details.multi-edit").forEach((det) => {
    det.addEventListener("change", async (ev) => {
      if (!ev.target.classList.contains("multi-chk")) return;
      const vals = [...det.querySelectorAll("input.multi-chk:checked:not(:disabled)")].map((c) => c.value);
      const tag = await saveTag(det.closest("td"), vals.length ? vals : null);
      det.querySelector("summary").textContent = vals.length ? vals.join("、") : "—";
      if (tag === undefined) return;
    });
  });

  // selection
  const chkAll = document.getElementById("chk-all");
  const rowChecks = () => [...document.querySelectorAll("input.row-chk")];
  const selectedIds = () => rowChecks().filter((c) => c.checked).map((c) => Number(c.value));
  const selCount = document.getElementById("sel-count");
  const updateCount = () => { if (selCount) selCount.textContent = String(selectedIds().length); };
  if (chkAll) chkAll.addEventListener("change", () => { rowChecks().forEach((c) => (c.checked = chkAll.checked)); updateCount(); });
  rowChecks().forEach((c) => c.addEventListener("change", updateCount));

  // jobs
  const fetchPages = () => !!(document.getElementById("opt-fetch-pages") || {}).checked;
  let running = false;
  const failHost = document.getElementById("job-failure");
  async function startJob(body, label) {
    if (running) { alert("已有工作在執行中"); return; }
    running = true;
    body.fetch_pages = fetchPages();
    setStatus(label + "：送出中…");
    let job_id;
    try {
      ({ job_id } = await api("/api/jobs/classify", { method: "POST", body }));
    } catch (e) {
      setStatus(`${label}：失敗 ${e.message}`);
      setProgress(null);
      running = false;
      return;
    }
    await watch(job_id, label);
  }
  async function watch(job_id, label) {
    running = true;
    if (failHost) failHost.textContent = "";
    try {
      const j = await pollJob(job_id, (j) => {
        setStatus(`${label}：${j.status} ${j.done || 0}/${j.total || 0}` + (j.note ? `（${j.note}）` : ""));
        setProgress(j);
      });
      if (j.status === "done") {
        setStatus(`${label}：完成 ${j.done || 0}/${j.total || 0}，重新整理中…`);
        rememberToast(label, j.batch);
        location.reload();
      } else if (j.status === "failed" && j.failure && failHost) {
        setStatus(`${label}：失敗`);
        failHost.appendChild(jobFailureBox(j, (newId, how) => watch(newId, `${label}（${how}）`)));
      } else {
        setStatus(`${label}：${j.status}${j.error ? "（" + j.error + "）" : ""}`);
      }
    } catch (e) {
      setStatus(`${label}：失敗 ${e.message}`);
      setProgress(null);
    } finally {
      running = false;
    }
  }

  document.querySelectorAll(".btn-rerun").forEach((b) =>
    b.addEventListener("click", () => {
      if (!confirm(`對所有書籤重新執行欄位「${b.dataset.dim}」（規則 → AI）？（已鎖定的格子，例如手動標記，不會被覆寫）`)) return;
      startJob({ dim_key: b.dataset.dim, only_missing: false }, `重新執行 ${b.dataset.dim}`);
    }));
  document.querySelectorAll(".btn-rules").forEach((b) =>
    b.addEventListener("click", () =>
      startJob({ dim_key: b.dataset.dim, only_missing: false, resolvers: ["rules"] }, `套用規則 ${b.dataset.dim}`)));
  document.querySelectorAll(".btn-fill").forEach((b) =>
    b.addEventListener("click", () =>
      startJob({ dim_key: b.dataset.dim, only_missing: true }, `補齊 ${b.dataset.dim}`)));

  const btnMissing = document.getElementById("btn-ai-missing");
  if (btnMissing) btnMissing.addEventListener("click", () =>
    startJob({ dim_key: null, only_missing: true }, "AI 分類空白欄位"));

  const btnSel = document.getElementById("btn-ai-selected");
  if (btnSel) btnSel.addEventListener("click", () => {
    const ids = selectedIds();
    if (!ids.length) { alert("請先勾選書籤"); return; }
    startJob({ dim_key: null, bookmark_ids: ids, only_missing: false }, `AI 分類 ${ids.length} 筆`);
  });

  // selection action menu (user-directed override)
  const menu = document.getElementById("sel-menu");
  if (menu) {
    document.addEventListener("click", (ev) => { if (menu.open && !menu.contains(ev.target)) menu.open = false; });
    menu.querySelectorAll(".menu-item").forEach((b) => b.addEventListener("click", async () => {
      const ids = selectedIds();
      if (!ids.length) { alert("請先勾選書籤"); return; }
      const dim = document.getElementById("sel-dim").value || null;
      const overwriteLocked = document.getElementById("opt-overwrite-locked").checked;
      const where = dim ? `欄位「${dim}」` : "全部欄位";
      menu.open = false;
      const base = { dim_key: dim, bookmark_ids: ids, only_missing: false, overwrite_locked: overwriteLocked };
      const act = b.dataset.action;
      if (act === "ai-lock") {
        if (!confirm(`用 AI 重算 ${ids.length} 筆的${where}，並鎖定結果（覆蓋規則）？` +
                     (overwriteLocked ? "\n已勾選「也覆蓋已鎖定的格子」：手動標記也會被改掉。" : "\n已鎖定的格子（例如手動標記）不會更動。"))) return;
        startJob(Object.assign(base, { resolvers: ["ai"], lock: true }), `AI 重算並鎖定 ${ids.length} 筆`);
      } else if (act === "rules") {
        startJob(Object.assign(base, { resolvers: ["rules"] }), `套用規則 ${ids.length} 筆`);
      } else if (act === "default") {
        startJob(base, `依預設流程重算 ${ids.length} 筆`);
      } else if (act === "unlock") {
        if (!confirm(`解除 ${ids.length} 筆在${where}的鎖定，並立即套用規則？（沒有規則符合的格子維持原值）`)) return;
        try {
          const r = await api("/api/table/lock", { method: "POST", body: { bookmark_ids: ids, dim_key: dim, locked: false } });
          setStatus(`已解除 ${r.changed} 格的鎖定，套用規則中…`);
          startJob({ dim_key: dim, bookmark_ids: ids, only_missing: false, resolvers: ["rules"] }, `解除鎖定並套用規則 ${ids.length} 筆`);
        } catch (e) { alert("解除鎖定失敗：" + e.message); }
      }
    }));
  }

  // "查看這次的變更 / 還原" toast after a run (survives the reload)
  function rememberToast(label, batch) {
    if (!batch) return;
    try { sessionStorage.setItem("bt_toast", JSON.stringify({ label, batch })); } catch (e) { /* ignore */ }
  }
  (function showToast() {
    let t = null;
    try { t = JSON.parse(sessionStorage.getItem("bt_toast") || "null"); sessionStorage.removeItem("bt_toast"); } catch (e) { t = null; }
    if (!t || !t.batch) return;
    const box = document.createElement("div");
    box.className = "toast";
    box.setAttribute("role", "status");
    const text = document.createElement("span");
    text.textContent = `${t.label}：完成，共 ${t.batch.count} 項變更。`;
    const a = document.createElement("a");
    a.href = `/history?batch=${t.batch.id}`;
    a.textContent = "查看這次的變更 / 還原";
    const close = document.createElement("button");
    close.type = "button"; close.className = "alert-close"; close.setAttribute("aria-label", "關閉"); close.textContent = "×";
    close.addEventListener("click", () => box.remove());
    box.append(text, " ", a, close);
    document.body.appendChild(box);
    setTimeout(() => box.classList.add("fade"), 15000);
  })();

  const btnDel = document.getElementById("btn-delete");
  if (btnDel) btnDel.addEventListener("click", async () => {
    const ids = selectedIds();
    if (!ids.length) { alert("請先勾選書籤"); return; }
    if (!confirm(`確定刪除 ${ids.length} 筆書籤（含其標籤）？`)) return;
    try {
      const r = await api("/api/table/delete", { method: "POST", body: { ids } });
      setStatus(`已刪除 ${r.deleted} 筆`);
      if (r.batch_id) rememberToast(`已刪除 ${r.deleted} 筆書籤`, { id: r.batch_id, count: r.deleted });
      location.reload();
    } catch (e) {
      alert("刪除失敗：" + e.message);
    }
  });
})();
