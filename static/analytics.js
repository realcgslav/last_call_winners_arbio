const out = document.getElementById("out");
const titles = { data_pack: "Data pack (data/)", live_mia: "Live Mia events" };
const label = s => s.replace(/_/g, " ").replace(/^\w/, c => c.toUpperCase());
const esc = v => String(v ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function table(rows) {
  if (rows && rows.error) return `<div class="err">${esc(rows.error)}</div>`;
  if (!rows || !rows.length) return `<div class="muted">No rows yet.</div>`;
  const cols = Object.keys(rows[0]);
  const head = cols.map(c => `<th>${esc(label(c))}</th>`).join("");
  const body = rows.map(r => "<tr>" + cols.map(c => {
    const v = r[c];
    return typeof v === "number" ? `<td class="num">${v.toLocaleString()}</td>` : `<td>${esc(v)}</td>`;
  }).join("") + "</tr>").join("");
  return `<table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;
}

async function load() {
  const res = await fetch("/api/analytics");
  const data = await res.json();
  if (!data.enabled) { out.innerHTML = `<p>ClickHouse is off. ${esc(data.hint || "")}</p>`; return; }
  document.getElementById("db").textContent = `· database ${data.database}`;
  out.innerHTML = Object.entries(data.sections).map(([sec, queries]) =>
    `<h2>${esc(titles[sec] || label(sec))}</h2><div class="grid">` +
    Object.entries(queries).map(([name, rows]) => `<div class="card"><h3>${esc(label(name))}</h3>${table(rows)}</div>`).join("") +
    `</div>`).join("");
}

document.getElementById("refresh").onclick = load;
document.getElementById("reload").onclick = async () => {
  const res = await fetch("/api/analytics/reload", { method: "POST" });
  if (!res.ok) alert((await res.json()).detail || "Reload failed");
  load();
};
load();
setInterval(load, 15000);
