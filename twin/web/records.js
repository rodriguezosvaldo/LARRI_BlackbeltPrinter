// Records tab: jobs from logs/jobs.db (GET /api/records, read only). Filters and sorting are
// client side (a few hundred rows at most). Times from the API are unix seconds, sizes in mm.

const REFRESH_MS = 60000;
const PRINTER = { p1: "P1", p2: "P2" };
const $ = (id) => document.getElementById(id);

let jobs = [];
let partNames = {};  // code -> name, from the parts table (jobs_view.part_name)
let serverNow = Date.now() / 1000;
let sort = { key: "start", asc: false };

// ---------------------------------------------------------------- formatting
const pad = (n) => String(n).padStart(2, "0");
function fmtTime(t) {
  if (t == null) return "—";
  const d = new Date(t * 1000);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}
function fmtDur(s) {
  if (s == null || isNaN(s)) return "—";
  s = Math.max(0, Math.round(s));
  const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
  return d ? `${d}d ${pad(h)}h ${pad(m)}m` : `${h}h ${pad(m)}m`;
}
const fmtM = (mm) => (mm == null ? "—" : (mm / 1000).toLocaleString(undefined, { maximumFractionDigits: 0 }));
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
const state = (j) => j.result || "running";

// Running jobs: duration so far
function duration(j) {
  if (j.job_duration_s != null) return j.job_duration_s;
  return j.result == null && j.start != null ? serverNow - j.start : null;
}
function printing(j) {
  const d = duration(j);
  return d == null ? null : d - (j.paused_s || 0);
}

// ---------------------------------------------------------------- columns
const COLS = [
  { key: "part_number", label: "Part No.", num: true,
    val: (j) => j.part_number,
    html: (j) => (j.part_number == null ? '<span class="muted">—</span>' : j.part_number) },
  { key: "printer", label: "Printer", val: (j) => j.printer, html: (j) => PRINTER[j.printer] || esc(j.printer) },
  { key: "part", label: "Part", val: (j) => j.part,
    html: (j) => `<span title="${esc(j.part_name || "")}${j.job_name ? "\n" + esc(j.job_name) : ""}">${esc(j.part || "?")}</span>` },
  { key: "start", label: "Start", val: (j) => j.start ?? j.end, html: (j) => fmtTime(j.start) },
  { key: "end", label: "End", val: (j) => j.end, html: (j) => fmtTime(j.end) },
  { key: "duration", label: "Job duration", num: true, val: duration, html: (j) => fmtDur(duration(j)) },
  { key: "printing", label: "Printing time", num: true, val: printing, html: (j) => fmtDur(printing(j)) },
  { key: "paused_s", label: "Pause time", num: true, val: (j) => j.paused_s,
    html: (j) => {
      const n = (j.pauses || []).length;
      const tip = (j.pauses || []).map((p) =>
        `${fmtTime(p.t)}  ${fmtDur(p.secs)}${p.pct != null ? `  ${p.pct.toFixed(1)}%` : ""}${p.z != null ? `  Z ${p.z.toFixed(0)} mm` : ""}${p.reason ? "  " + p.reason : ""}`).join("\n");
      return `<span title="${esc(tip)}">${fmtDur(j.paused_s)}${n ? ` <span class="muted">(${n})</span>` : ""}</span>`;
    } },
  { key: "extruded_mm", label: "Filament (m)", num: true, val: (j) => j.extruded_mm, html: (j) => fmtM(j.extruded_mm) },
  { key: "percent", label: "Progress", num: true, val: (j) => j.percent,
    html: (j) => (j.percent == null ? "—" : `${j.percent.toFixed(1)}%`) },
  { key: "result", label: "Result", val: state,
    html: (j) => {
      const s = state(j);
      const tip = j.duet_result ? `Duet: ${j.duet_result}` : "";
      return `<span class="pill r-${s}" title="${esc(tip)}">${s === "review" ? "to review" : s}</span>` +
        (j.mid_print ? ' <span class="warn" title="Tracked from mid-print (ESP32 restarted during the job): pauses and filament before that are missing">⚠</span>' : "");
    } },
  { key: "report", label: "Report", val: (j) => (j.report ? 1 : 0),
    html: (j) => (j.report ? `<a href="${esc(j.report)}" target="_blank">open</a>` : '<span class="muted">—</span>') },
  { key: "notes", label: "Notes", val: (j) => j.notes || "",
    html: (j) => (j.notes ? `<div class="note" title="${esc(j.notes)}">${esc(j.notes.split("\n")[0])}</div>` : "") },
];

// ---------------------------------------------------------------- filters
function dayStart(v) { return v ? new Date(v + "T00:00").getTime() / 1000 : null; }

function filtered() {
  const pr = $("f-printer").value, part = $("f-part").value, res = $("f-result").value;
  const from = dayStart($("f-from").value), to = dayStart($("f-to").value);
  const text = $("f-text").value.trim().toLowerCase();
  return jobs.filter((j) => {
    if (pr && j.printer !== pr) return false;
    if (part && j.part !== part) return false;
    if (res && state(j) !== res) return false;
    const t = j.start ?? j.end;
    if (from != null && (t == null || t < from)) return false;
    if (to != null && (t == null || t >= to + 86400)) return false;
    if (text) {
      const hay = `${j.job_name || ""} ${j.notes || ""} ${j.part_number ?? ""} ${j.part || ""}`.toLowerCase();
      if (!hay.includes(text)) return false;
    }
    return true;
  });
}

function sorted(list) {
  const col = COLS.find((c) => c.key === sort.key) || COLS[3];
  const dir = sort.asc ? 1 : -1;
  return [...list].sort((a, b) => {
    const x = col.val(a), y = col.val(b);
    if (x == null && y == null) return 0;
    if (x == null) return 1;  // empty values always last
    if (y == null) return -1;
    return (x < y ? -1 : x > y ? 1 : 0) * dir;
  });
}

// ---------------------------------------------------------------- rendering
function renderHead() {
  $("head").innerHTML = COLS.map((c) =>
    `<th data-k="${c.key}" class="${c.num ? "num" : ""} ${sort.key === c.key ? "sorted" + (sort.asc ? " asc" : "") : ""}">${c.label}</th>`).join("");
}

// Averages per part over the completed jobs of the selection (printing time = pauses removed)
function renderTiles(list) {
  const done = list.filter((j) => j.result === "completed");
  const by = {};
  for (const j of done) (by[j.part || "?"] ||= []).push(j);
  const avg = (xs) => (xs.length ? xs.reduce((a, b) => a + b, 0) / xs.length : null);
  const parts = Object.keys(by).sort();
  $("tiles").innerHTML = parts.length ? parts.map((p) => {
    const js = by[p];
    const pt = avg(js.map(printing).filter((v) => v != null && v > 0));
    const pa = avg(js.map((j) => j.paused_s).filter((v) => v != null));
    const fil = avg(js.map((j) => j.extruded_mm).filter((v) => v != null));
    return `<div class="tile"><div class="k">${esc(p)} <small>${esc(partNames[p] || "")}</small></div>
      <div class="v">${js.length} completed</div>
      <div class="v">avg printing ${fmtDur(pt)}</div>
      <div class="v">avg pauses ${fmtDur(pa)}</div>
      <div class="v">avg filament ${fil == null ? "—" : fmtM(fil) + " m"}</div></div>`;
  }).join("") : '<span class="muted">No completed jobs in the selection.</span>';
}

function render() {
  const list = sorted(filtered());
  renderHead();
  renderTiles(list);
  $("rows").innerHTML = list.map((j) =>
    `<tr>${COLS.map((c) => `<td class="${c.num ? "num" : ""}">${c.html(j)}</td>`).join("")}</tr>`).join("");
  const counts = {};
  for (const j of list) counts[state(j)] = (counts[state(j)] || 0) + 1;
  $("count").textContent = `${list.length} of ${jobs.length} jobs` +
    (list.length ? " · " + Object.entries(counts).map(([k, n]) => `${n} ${k}`).join(", ") : "");
}

function fillParts() {
  const sel = $("f-part"), cur = sel.value;
  const parts = [...new Set(jobs.map((j) => j.part).filter(Boolean))].sort();
  sel.innerHTML = '<option value="">all</option>' +
    parts.map((p) => `<option value="${esc(p)}">${esc(p)}${partNames[p] ? " · " + partNames[p] : ""}</option>`).join("");
  sel.value = parts.includes(cur) ? cur : "";
}

async function load() {
  try {
    const r = await fetch("/api/records", { cache: "no-store" });
    if (!r.ok) throw new Error(await r.text());
    const data = await r.json();
    jobs = data.jobs;
    partNames = Object.fromEntries(jobs.filter((j) => j.part).map((j) => [j.part, j.part_name]));
    serverNow = data.now;
    fillParts();
    render();
    $("updated").textContent = `updated ${new Date().toLocaleTimeString()}` +
      (jobs.length ? "" : " · no jobs yet (logs/jobs.db is filled by log_server.py)");
    $("updated").classList.remove("err");
  } catch (e) {
    $("updated").textContent = `can't load records: ${e.message}`;
    $("updated").classList.add("err");
  }
}

// ---------------------------------------------------------------- events
$("head").addEventListener("click", (e) => {
  const k = e.target.closest("th")?.dataset.k;
  if (!k) return;
  sort = sort.key === k ? { key: k, asc: !sort.asc } : { key: k, asc: k === "printer" || k === "part" };
  render();
});
for (const id of ["f-printer", "f-part", "f-result", "f-from", "f-to", "f-text"])
  $(id).addEventListener("input", render);

load();
setInterval(load, REFRESH_MS);
