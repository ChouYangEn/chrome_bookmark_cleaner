// Shared helpers
async function api(url, opts = {}) {
  const o = Object.assign({ headers: { "Content-Type": "application/json" } }, opts);
  if (o.body && typeof o.body !== "string") o.body = JSON.stringify(o.body);
  const r = await fetch(url, o);
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || r.statusText);
  return data;
}
async function pollJob(jobId, onUpdate) {
  while (true) {
    const j = await api(`/api/jobs/${jobId}`);
    onUpdate && onUpdate(j);
    if (["done", "failed", "cancelled"].includes(j.status)) return j;
    await new Promise(r => setTimeout(r, 1000));
  }
}
