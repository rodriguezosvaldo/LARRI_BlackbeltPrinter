"""Job report: one HTML file per finished job in logs/reports/, written by twin_server.py from the
ESP32's job log (/api/spools printer.job_log: start, end, result, filament, pauses with belt Z and %)
and the job's piece (outer-wall toolpath, see gcode.py). Standard library only.

The image is an SVG side view of the piece in the part frame (like the twin's Part tab):
horizontal = d along the belt, vertical = h above it, with h = y·sin(A), d = z − y·cos(A).
Only what was printed is drawn (printed_z): a job below 99.5% (rawExtrusion / G-code filament) is cut
at the layer where the outer-wall length reaches that share (within ~1% of the extrusion on a real
job); the job's last belt Z is not used for that, since it includes belt moves after a cancel. Each pause is drawn as the
gantry plane seen from the side (a line tilted at A through belt Z) with its distance from the first
printed end and the job %.
"""

import html
import json
import math
import time
from pathlib import Path

BINS = 700            # silhouette resolution along the belt
W, PAD_L, PAD_R = 960, 40, 40
PAD_T = 30            # room for the pause lines above the piece
ROW = 22              # one dimension row per pause below the belt
COL = {"printed": "#ff8a3d", "pause": "#e03131", "dim": "#6b7785",
       "belt": "#20262d", "text": "#20262d"}


def fmt_dur(s) -> str:
    if s is None:
        return "—"
    t = round(s / 60)
    d, h, m = t // 1440, t % 1440 // 60, t % 60
    return f"{d}d {h}h {m:02d}min" if d else f"{h}h {m:02d}min" if h else f"{m}min"


def pct_txt(v) -> str:
    return f"{v:.1f}%" if v is not None else "—"


def fmt_dt(t) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else "—"


def silhouette(piece: dict) -> tuple[list, float, float, float, float]:
    """Highest point (h) per belt bin: ([(d, h) or None per bin], d0, d1, h_max, cot A)."""
    a = math.radians(piece.get("gantry_angle") or 35)
    sin, cos = math.sin(a), math.cos(a)
    d0, d1 = float("inf"), float("-inf")
    for z, p in piece["runs"]:
        for i in range(1, len(p), 2):
            d = z - p[i] * cos
            d0, d1 = min(d0, d), max(d1, d)
    if d1 <= d0:
        return [], 0, 0, 0, cos / sin
    top = [None] * BINS
    k = (BINS - 1) / (d1 - d0)
    for z, p in piece["runs"]:  # every segment, not only its ends: a long wall has just 2 points
        for i in range(1, len(p), 2):
            ya = p[i]
            yb = p[i + 2] if i + 2 < len(p) else ya
            ba, bb = (z - ya * cos - d0) * k, (z - yb * cos - d0) * k
            lo, hi = sorted((ba, bb))
            for b in range(int(lo), int(hi) + 1):
                t = (b - ba) / (bb - ba) if bb != ba else 0
                h = (ya + (yb - ya) * min(max(t, 0), 1)) * sin
                if top[b] is None or h > top[b]:
                    top[b] = h
    h_max = max((h for h in top if h is not None), default=0)
    return top, d0, d1, h_max, cos / sin


def printed_z(piece: dict, percent, z_end, finished: bool):
    """G-code Z of the last printed layer, None = the whole piece. By job % (outer-wall length as a
    proxy for the extrusion); without a % and not finished, by the last belt Z."""
    if percent is not None:
        if percent >= 99.5:
            return None
        lens = [(z, sum(math.dist(p[i:i + 2], p[i + 2:i + 4]) for i in range(0, len(p) - 2, 2)))
                for z, p in piece["runs"]]
        goal, acc = sum(n for _, n in lens) * percent / 100, 0.0
        for z, n in sorted(lens):
            acc += n
            if acc >= goal:
                return z
        return None
    if not finished and z_end is not None and z_end < (piece.get("z_max") or float("inf")):
        return z_end
    return None



def job_cut_z(piece: dict, job: dict):
    """printed_z for an ESP32 job block (also used by twin_server for the finished view), raised to
    the last pause's belt Z: a pause past the cut was printed up to there."""
    z_cut = printed_z(piece, job.get("percent"), job.get("z"), job.get("result") == "finished")
    pz = [q["z"] for q in job.get("pauses") or [] if q.get("z") is not None]
    if z_cut is not None and pz:
        z_cut = max(z_cut, max(pz))
    return z_cut


def side_view_svg(piece: dict, pauses: list, z_cut) -> str:
    cut = z_cut is not None
    if cut:
        piece = dict(piece, runs=[r for r in piece["runs"] if r[0] <= z_cut + 0.01])
    top, d0, d1, h_max, cot = silhouette(piece)
    if not top:
        return ""
    plot_w = W - PAD_L - PAD_R
    s = plot_w / (d1 - d0)
    h_px = h_max * s
    if h_px > 260:  # very tall piece: limit the height, keep the aspect ratio
        s = 260 / h_max
        h_px = 260
    belt_y = PAD_T + h_px
    marked = [p for p in pauses if p.get("z") is not None]
    height = belt_y + 40 + ROW * (len(marked) + 1)
    X = lambda d: PAD_L + (d - d0) * s  # noqa: E731
    Y = lambda h: belt_y - h * s        # noqa: E731

    # silhouette polygon(s): top contour, closed on the belt; bins without points split it
    polys, cur = [], []
    step = (d1 - d0) / (BINS - 1)
    for i, h in enumerate(top):
        if h is None:
            if cur:
                polys.append(cur)
                cur = []
            continue
        cur.append((X(d0 + i * step), Y(h)))
    if cur:
        polys.append(cur)
    shape = "".join(
        f'M{c[0][0]:.1f},{belt_y:.1f}' + "".join(f'L{x:.1f},{y:.1f}' for x, y in c) +
        f'L{c[-1][0]:.1f},{belt_y:.1f}Z' for c in polys)

    out = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {height:.0f}" '
           f'width="{W}" font-family="system-ui, Segoe UI, sans-serif" font-size="12">']
    out.append(f'<path d="{shape}" fill="{COL["printed"]}"/>')
    out.append(f'<line x1="{PAD_L - 20}" y1="{belt_y:.1f}" x2="{W - PAD_R + 20}" y2="{belt_y:.1f}" '
               f'stroke="{COL["belt"]}" stroke-width="3"/>')

    def dim(row, d_to, color, text):
        y = belt_y + 26 + row * ROW
        x0, x1 = X(d0), X(d_to)
        out.append(f'<g stroke="{color}" stroke-width="1.5"><line x1="{x0:.1f}" y1="{y}" x2="{x1:.1f}" y2="{y}"/>'
                   f'<line x1="{x0:.1f}" y1="{y - 5}" x2="{x0:.1f}" y2="{y + 5}"/>'
                   f'<line x1="{x1:.1f}" y1="{y - 5}" x2="{x1:.1f}" y2="{y + 5}"/></g>')
        anchor, tx = ("start", x1 + 6) if x1 < W - 220 else ("end", x0 + (x1 - x0) - 6)
        dy = 4 if anchor == "start" else -4
        out.append(f'<text x="{tx:.1f}" y="{y + dy}" fill="{color}" text-anchor="{anchor}" '
                   f'font-weight="600">{html.escape(text)}</text>')

    dim(0, d1, COL["dim"], f"{'printed' if cut else 'total'} {d1 - d0:.0f} mm")
    for i, p in enumerate(marked, 1):
        z = p["z"]
        hh = h_max * 1.1
        xa, ya, xb, yb = X(z), Y(0), X(z - hh * cot), Y(hh)
        out.append(f'<line x1="{xa:.1f}" y1="{ya:.1f}" x2="{xb:.1f}" y2="{yb:.1f}" '
                   f'stroke="{COL["pause"]}" stroke-width="2"/>')
        pct = f" · {p['pct']:.1f}%" if p.get("pct") is not None else ""
        dim(i, max(z, d0), COL["pause"], f"P{i}: {z - d0:.0f} mm{pct}")
    out.append("</svg>")
    return "".join(out)


def report_html(label: str, job: dict, svg: str) -> str:
    """job = the ESP32 job block (+ "file" as the file name)."""
    e = html.escape
    name = job["file"].rsplit("/", 1)[-1]  # without the 0:/gcodes/... folders
    start, end = job.get("start"), job.get("end")
    total = end - start if start and end else None
    paused = job.get("paused_s") or 0
    ext = job.get("extruded_mm")
    pauses = job.get("pauses") or []
    rows = [
        ("Start", fmt_dt(start)),
        ("End", fmt_dt(end)),
        ("Job duration", fmt_dur(total)),
        ("Printing time", fmt_dur(total - paused) if total is not None else "—"),
        ("Total pause time", f"{fmt_dur(paused)} ({len(pauses)} pause{'s' * (len(pauses) != 1)})"),
        ("Filament consumed", f"{ext / 1000:.2f} m" if ext is not None else "—"),
        ("Job progress", pct_txt(job.get("percent"))),
    ]
    table = "".join(f"<tr><th>{e(k)}</th><td>{e(v)}</td></tr>" for k, v in rows)
    prow = "".join(
        f"<tr><td>P{i}</td><td>{e(fmt_dt(p.get('t')))}</td>"
        f"<td>{e(fmt_dur(p.get('secs')) if p.get('secs') is not None else '—')}</td>"
        f"<td>{e(pct_txt(p.get('pct')))}</td>"
        f"<td>{e(p.get('reason') or '')}</td></tr>"
        for i, p in enumerate(pauses, 1))
    ptable = ("<h2>Pauses</h2><table class='p'><tr><th>#</th><th>At</th><th>Lasted</th><th>Job %</th>"
              f"<th>Duet message</th></tr>{prow}</table>") if pauses else ""
    image = f"<h2>Part</h2><figure>{svg}</figure>" if svg else "<p><i>Part image not available.</i></p>"
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="job-key" content="{e(job.get('key') or '')}">
<title>Report · {e(name)}</title>
<style>
  body {{ font: 14px/1.45 system-ui, "Segoe UI", sans-serif; color: #20262d; max-width: 980px; margin: 24px auto; padding: 0 16px; }}
  h1 {{ font-size: 1.3rem; margin: 0; word-break: break-word; }}
  .sub {{ color: #6b7785; margin: 2px 0 16px; }}
  h2 {{ font-size: 1rem; margin: 22px 0 8px; }}
  table {{ border-collapse: collapse; }}
  th, td {{ text-align: left; padding: 5px 14px 5px 0; border-bottom: 1px solid #e3e6ea; vertical-align: top; }}
  th {{ color: #6b7785; font-weight: 600; }}
  table.p td:first-child {{ color: #e03131; font-weight: 700; }}
  figure {{ margin: 0; }} svg {{ max-width: 100%; height: auto; }}
</style></head><body>
<h1>{e(name)}</h1>
<div class="sub">{e(label)}</div>
<table>{table}</table>
{image}
{ptable}
</body></html>
"""


def write_report(reports: Path, label: str, job: dict, piece: dict | None) -> Path:
    """Writes reports/<date>_<job>_<p1|p2>.html (_2, _3... if taken by another job); returns the
    path. Name from the job-log base "p1_243_<date>_<job>"."""
    svg = ""
    if piece:
        svg = side_view_svg(piece, job.get("pauses") or [], job_cut_z(piece, job))
    reports.mkdir(parents=True, exist_ok=True)
    parts = job["base"].split("_", 2)  # ["p1", "243", "<date>_<job>"]
    base = f"{parts[2]}_{parts[0]}" if len(parts) == 3 else job["base"]
    path, n = reports / f"{base}.html", 1
    while path.exists():
        n += 1
        path = reports / f"{base}_{n}.html"
    path.write_text(report_html(label, job, svg), encoding="utf-8")
    return path


if __name__ == "__main__":  # python twin/report.py <cache.json.gz>: test report with fake pauses
    import gzip
    import sys
    piece = json.loads(gzip.decompress(Path(sys.argv[1]).read_bytes()))
    zmax = piece["z_max"]
    now = int(time.time())
    job = {"file": "Test part.gcode", "base": "test_report", "key": "test", "start": now - 90000,
           "end": now, "result": "cancelled", "extruded_mm": 2.1e6, "percent": 70.0, "paused_s": 3000,
           "z": zmax * 0.7, "pauses": [
               {"t": now - 60000, "z": zmax * 0.2, "pct": 20.0, "secs": 1200, "reason": "filament error"},
               {"t": now - 30000, "z": zmax * 0.45, "pct": 45.1, "secs": 1800, "reason": ""}]}
    print(write_report(Path(sys.argv[2] if len(sys.argv) > 2 else "."), "Printer 1 (243)", job, piece))
