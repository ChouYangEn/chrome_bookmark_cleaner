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

  function applySource(td, tag) {
    td.classList.remove("ai", "manual");
    const sel = td.querySelector("select, summary");
    if (sel) sel.classList.remove("ai", "manual");
    if (tag) {
      td.classList.add(tag.source);
      if (sel) sel.classList.add(tag.source);
      td.title = "來源：" + (tag.source === "ai" ? "AI" : "手動") +
        (tag.confidence != null ? " · 信心 " + Number(tag.confidence).toFixed(2) : "");
    } else {
      td.title = "未標記";
    }
  }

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
  if (chkAll) chkAll.addEventListener("change", () => rowChecks().forEach((c) => (c.checked = chkAll.checked)));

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
      if (!confirm(`對所有書籤重新執行欄位「${b.dataset.dim}」的 AI 分類？（手動標記不會被覆寫）`)) return;
      startJob({ dim_key: b.dataset.dim, only_missing: false }, `重新執行 ${b.dataset.dim}`);
    }));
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

  const btnDel = document.getElementById("btn-delete");
  if (btnDel) btnDel.addEventListener("click", async () => {
    const ids = selectedIds();
    if (!ids.length) { alert("請先勾選書籤"); return; }
    if (!confirm(`確定刪除 ${ids.length} 筆書籤（含其標籤）？`)) return;
    try {
      const r = await api("/api/table/delete", { method: "POST", body: { ids } });
      setStatus(`已刪除 ${r.deleted} 筆`);
      location.reload();
    } catch (e) {
      alert("刪除失敗：" + e.message);
    }
  });
})();
