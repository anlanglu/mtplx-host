#!/usr/bin/env python3
"""
Analyze MTPLX router logs and generate an educational HTML dashboard.
"""
import json, glob, os, math
from datetime import datetime, timezone
from collections import defaultdict

HOME = os.path.expanduser("~")
LOG_DIR = f"{HOME}/.mtplx/logs"

# ── helpers ──────────────────────────────────────────────────────────────────

def percentile(data, p):
    if not data:
        return 0
    s = sorted(data)
    k = (len(s) - 1) * p / 100
    f = int(k)
    c = f + 1 if f + 1 < len(s) else f
    return s[f] + (s[c] - s[f]) * (k - f)

def fmt_time(seconds):
    if seconds < 1:
        return f"{seconds*1000:.0f} ms"
    elif seconds < 60:
        return f"{seconds:.1f} s"
    else:
        m, s = divmod(seconds, 60)
        return f"{int(m)}m {s:.0f}s"

def fmt_tps(t):
    if t < 1:
        return f"{t:.1f}"
    elif t < 100:
        return f"{t:.1f}"
    else:
        return f"{t:.0f}"

def fmt_tokens(n):
    if n >= 1_000_000:
        return f"{n/1_000_000:.1f}M"
    elif n >= 1_000:
        return f"{n/1_000:.1f}K"
    return str(n)

def epoch_to_str(ts):
    if not ts or ts == 0:
        return "—"
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except Exception:
        return "—"

def safe_float(d, key, default=0.0):
    v = d.get(key, default)
    try:
        return float(v)
    except (TypeError, ValueError):
        return default

def safe_int(d, key, default=0):
    v = d.get(key, default)
    try:
        return int(v)
    except (TypeError, ValueError):
        return default

# ── user-name abbreviations (public page shows initials only) ────────────────

USER_ABBR = {
    "admin": "A",
    "Anlang": "A",
    "Phil Thai": "PT",
    "Yumeng": "Y",
    "testuser": "T",
    "test": "T",
    "Brady": "B",
    "Grace": "G",
    "Lisa": "L",
    "Sean McGough": "SM",
}

def disp_name(name):
    """Short abbreviation for a user/key name; falls back to word initials."""
    if name in USER_ABBR:
        return USER_ABBR[name]
    parts = name.split()
    return "".join(p[0].upper() for p in parts)[:2] if parts else name

# Early router log records carry only model_id (no provider field).
# Map those to the provider name so they don't land in a bogus "unknown"
# bucket — they were really served by the mapped model.
MODEL_ID_TO_PROVIDER = {
    "mtplx-flash-next-bare-speed": "mtplx-flashnext",
}

def record_provider(r):
    """Provider name for a usage record, tolerant of early logs."""
    p = r.get("provider")
    if p:
        return p
    return MODEL_ID_TO_PROVIDER.get(r.get("model_id") or "", "unknown")

# ── load usage.jsonl ─────────────────────────────────────────────────────────

usage_records = []
with open(f"{LOG_DIR}/usage.jsonl") as f:
    for line in f:
        line = line.strip()
        if line:
            try:
                usage_records.append(json.loads(line))
            except json.JSONDecodeError:
                pass

users = defaultdict(list)
for r in usage_records:
    users[r.get("key", "unknown")].append(r)

done_records = [r for r in usage_records if r.get("status") == "done"]
queue_waits = []
for r in usage_records:
    if r.get("status") == "admitted":
        rs = safe_float(r, "request_start")
        at = safe_float(r, "admission_time")
        if rs > 0 and at > 0:
            wait = at - rs
            if wait > 0:
                queue_waits.append(wait)

ttft_records = [r for r in usage_records if r.get("status") == "ttft"]
ttft_times = []
for r in ttft_records:
    rs = safe_float(r, "request_start")
    ttft = safe_float(r, "ttft_time")
    if rs > 0 and ttft > 0:
        ttft_times.append(ttft - rs)

durations = [safe_float(r, "duration_s") for r in done_records if safe_float(r, "duration_s") > 0]
output_tokens = [safe_int(r, "output_tokens") for r in done_records if safe_int(r, "output_tokens") > 0]
prompt_tokens_list = [safe_int(r, "prompt_tokens") for r in done_records if safe_int(r, "prompt_tokens") > 0]
throughputs = [safe_float(r, "throughput") for r in done_records if safe_float(r, "throughput") > 0]

# ── load request logs ────────────────────────────────────────────────────────

port_to_model = {
    8000: "mtplx (9B)",
    8001: "mtplx-27b (27B)",
    8002: "mtplx-35b (35B)",
    8003: "mtplx-inkling (2 Mini)",
    8004: "mtplx-flashnext (125B)",
}

port_records = defaultdict(list)
for fpath in glob.glob(f"{LOG_DIR}/request-log-*.jsonl"):
    for p in port_to_model:
        if f"request-log-{p}.jsonl" in fpath:
            port = p
            break
    else:
        continue
    with open(fpath) as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    port_records[port].append(json.loads(line))
                except json.JSONDecodeError:
                    pass

port_metrics = {}
for port, recs in port_records.items():
    durs = [safe_float(r, "request_elapsed_s") for r in recs if safe_float(r, "request_elapsed_s") > 0]
    ttfts = [safe_float(r, "ttft_s") for r in recs if safe_float(r, "ttft_s") > 0]
    pt = [safe_float(r, "prompt_tps") for r in recs if safe_float(r, "prompt_tps") > 0]
    dt = [safe_float(r, "decode_tok_s") for r in recs if safe_float(r, "decode_tok_s") > 0]
    ptok = [safe_int(r, "prompt_tokens") for r in recs if safe_int(r, "prompt_tokens") > 0]
    ctok = [safe_int(r, "completion_tokens") for r in recs if safe_int(r, "completion_tokens") > 0]
    cache_hits = sum(safe_int(r, "cached_tokens") for r in recs)
    cache_total = sum(safe_int(r, "prompt_tokens") for r in recs)
    cache_rate = (cache_hits / cache_total * 100) if cache_total > 0 else 0
    total_tok = sum(safe_int(r, "prompt_tokens") + safe_int(r, "completion_tokens") for r in recs)

    port_metrics[port] = {
        "model": port_to_model.get(port, f"port {port}"),
        "count": len(recs),
        "duration_p50": percentile(durs, 50) if durs else 0,
        "duration_p95": percentile(durs, 95) if durs else 0,
        "duration_p99": percentile(durs, 99) if durs else 0,
        "ttft_p50": percentile(ttfts, 50) if ttfts else 0,
        "ttft_p95": percentile(ttfts, 95) if ttfts else 0,
        "ttft_p99": percentile(ttfts, 99) if ttfts else 0,
        "prompt_tps_p50": percentile(pt, 50) if pt else 0,
        "prompt_tps_p95": percentile(pt, 95) if pt else 0,
        "decode_tps_p50": percentile(dt, 50) if dt else 0,
        "decode_tps_p95": percentile(dt, 95) if dt else 0,
        "avg_prompt_tokens": sum(ptok) / len(ptok) if ptok else 0,
        "avg_completion_tokens": sum(ctok) / len(ctok) if ctok else 0,
        "total_tokens": total_tok,
        "cache_hit_rate": cache_rate,
    }

# Collect all request log records
all_req_records = []
for recs in port_records.values():
    all_req_records.extend(recs)

req_durations = [safe_float(r, "request_elapsed_s") for r in all_req_records if safe_float(r, "request_elapsed_s") > 0]
req_ttft = [safe_float(r, "ttft_s") for r in all_req_records if safe_float(r, "ttft_s") > 0]
req_prompt_tps = [safe_float(r, "prompt_tps") for r in all_req_records if safe_float(r, "prompt_tps") > 0]
req_decode_tps = [safe_float(r, "decode_tok_s") for r in all_req_records if safe_float(r, "decode_tok_s") > 0]

# ── time range ────────────────────────────────────────────────────────────────

all_timestamps = []
for r in usage_records:
    rs = safe_float(r, "request_start")
    if rs > 0:
        all_timestamps.append(rs)
for r in all_req_records:
    ts = safe_float(r, "logged_at_s")
    if ts > 0:
        all_timestamps.append(ts)

time_start = min(all_timestamps) if all_timestamps else 0
time_end = max(all_timestamps) if all_timestamps else 0
time_span_hours = (time_end - time_start) / 3600 if time_end > time_start else 0
time_span_days = time_span_hours / 24

# ── hourly request volume ────────────────────────────────────────────────────

hourly_requests = defaultdict(int)
for r in usage_records:
    rs = safe_float(r, "request_start")
    if rs > 0:
        dt = datetime.fromtimestamp(rs, tz=timezone.utc)
        hour_key = dt.strftime("%Y-%m-%d %H:00")
        hourly_requests[hour_key] += 1

sorted_hours = sorted(hourly_requests.keys())
hourly_values = [hourly_requests.get(h, 0) for h in sorted_hours]

# ── per-user stats ───────────────────────────────────────────────────────────

user_stats = {}
for uname, urecs in users.items():
    udones = [r for r in urecs if r.get("status") == "done"]
    uqueue = [r for r in urecs if r.get("status") == "admitted"]
    u_durations = [safe_float(r, "duration_s") for r in udones if safe_float(r, "duration_s") > 0]
    u_output = sum(safe_int(r, "output_tokens") for r in udones)
    u_prompt = sum(safe_int(r, "prompt_tokens") for r in udones)
    u_total = sum(safe_int(r, "total_tokens") for r in udones)
    u_queue_waits = []
    for r in uqueue:
        rs = safe_float(r, "request_start")
        at = safe_float(r, "admission_time")
        if rs > 0 and at > 0:
            w = at - rs
            if w > 0:
                u_queue_waits.append(w)
    u_models = defaultdict(int)
    for r in udones:
        u_models[record_provider(r)] += 1

    user_stats[uname] = {
        "total_requests": len(udones),
        "total_output_tokens": u_output,
        "total_prompt_tokens": u_prompt,
        "total_tokens": u_total,
        "avg_duration": sum(u_durations) / len(u_durations) if u_durations else 0,
        "queue_wait_p50": percentile(u_queue_waits, 50) if u_queue_waits else 0,
        "queue_wait_p95": percentile(u_queue_waits, 95) if u_queue_waits else 0,
        "models_used": dict(u_models),
    }

# ── per-model stats ──────────────────────────────────────────────────────────

model_stats = defaultdict(lambda: {
    "count": 0, "durations": [], "output_tokens": [], "prompt_tokens": [],
    "throughputs": []
})
for r in done_records:
    m = record_provider(r)
    model_stats[m]["count"] += 1
    model_stats[m]["durations"].append(safe_float(r, "duration_s"))
    model_stats[m]["output_tokens"].append(safe_int(r, "output_tokens"))
    model_stats[m]["prompt_tokens"].append(safe_int(r, "prompt_tokens"))
    model_stats[m]["throughputs"].append(safe_float(r, "throughput"))

model_summary = {}
for m, ms in model_stats.items():
    d = ms["durations"]
    model_summary[m] = {
        "count": ms["count"],
        "avg_duration": sum(d) / len(d) if d else 0,
        "p50_duration": percentile(d, 50) if d else 0,
        "p95_duration": percentile(d, 95) if d else 0,
        "total_output_tokens": sum(ms["output_tokens"]),
        "total_prompt_tokens": sum(ms["prompt_tokens"]),
        "avg_throughput": sum(ms["throughputs"]) / len(ms["throughputs"]) if ms["throughputs"] else 0,
    }

total_requests = len(done_records)
total_output = sum(output_tokens)
total_prompt = sum(prompt_tokens_list)
total_all = total_output + total_prompt
error_count = len([r for r in usage_records if r.get("error", "")])

# Top user
top_user_key = sorted(user_stats.keys(), key=lambda u: -user_stats[u]["total_requests"])[0] if user_stats else None
top_user_name = disp_name(top_user_key) if top_user_key else "—"
top_user_reqs = user_stats[top_user_key]["total_requests"] if top_user_key else 0
top_user_output = user_stats[top_user_key]["total_output_tokens"] if top_user_key else 0

# ── Build HTML ───────────────────────────────────────────────────────────────

# JSON-serialize large arrays for JS
queue_waits_json = json.dumps(queue_waits)
hourly_vals_json = json.dumps(hourly_values)
duration_data_json = json.dumps(req_durations)
throughput_data_json = json.dumps(throughputs)

# Build per-model bars
model_colors = {
    "mtplx": "#60a5fa",
    "mtplx-27b": "#818cf8",
    "mtplx-35b": "#c084fc",
    "mtplx-inkling": "#f472b6",
    "mtplx-flashnext": "#fbbf24",
}

max_model_count = max((v["count"] for v in model_summary.values()), default=1)
model_bars = ""
for m, ms in sorted(model_summary.items(), key=lambda x: -x[1]["count"]):
    color = model_colors.get(m, "#6366f1")
    pct = ms["count"] / max(max_model_count, 1) * 100
    model_bars += f'''
    <div class="bar-row">
      <div class="bar-label">{m}</div>
      <div class="bar-track">
        <div class="bar-fill" style="width:{pct}%;background:{color}"></div>
        <span class="bar-text">{ms["count"]}</span>
      </div>
      <div class="bar-value">{fmt_tokens(ms["total_output_tokens"])} out</div>
    </div>'''

max_dur = max((v["avg_duration"] for v in model_summary.values()), default=1)
dur_bars = ""
for m, ms in sorted(model_summary.items(), key=lambda x: -x[1]["avg_duration"]):
    color = model_colors.get(m, "#6366f1")
    pct = ms["avg_duration"] / max(max_dur, 0.001) * 100
    dur_bars += f'''
    <div class="bar-row">
      <div class="bar-label">{m}</div>
      <div class="bar-track">
        <div class="bar-fill" style="width:{pct}%;background:{color}"></div>
        <span class="bar-text">{fmt_time(ms["avg_duration"])}</span>
      </div>
      <div class="bar-value">{ms["count"]} requests</div>
    </div>'''

# Per-port cards
port_cards = ""
for port in sorted(port_metrics.keys()):
    pm = port_metrics[port]
    port_cards += f'''
  <div class="chart-container">
    <div class="chart-title">{pm["model"]} (port {port}) — {pm["count"]} requests</div>
    <div class="card-grid" style="margin-bottom:1rem">
      <div class="card" style="padding:0.75rem">
        <div class="card-label">Duration P50 / P95 / P99</div>
        <div style="font-size:1.1rem;font-weight:600">{fmt_time(pm["duration_p50"])} / {fmt_time(pm["duration_p95"])} / {fmt_time(pm["duration_p99"])}</div>
      </div>
      <div class="card" style="padding:0.75rem">
        <div class="card-label">TTFT P50 / P95 / P99</div>
        <div style="font-size:1.1rem;font-weight:600">{fmt_time(pm["ttft_p50"])} / {fmt_time(pm["ttft_p95"])} / {fmt_time(pm["ttft_p99"])}</div>
      </div>
      <div class="card" style="padding:0.75rem">
        <div class="card-label">Decode TPS P50 / P95</div>
        <div style="font-size:1.1rem;font-weight:600">{fmt_tps(pm["decode_tps_p50"])} / {fmt_tps(pm["decode_tps_p95"])} tok/s</div>
      </div>
      <div class="card" style="padding:0.75rem">
        <div class="card-label">Prefill TPS P50 / P95</div>
        <div style="font-size:1.1rem;font-weight:600">{fmt_tps(pm["prompt_tps_p50"])} / {fmt_tps(pm["prompt_tps_p95"])} tok/s</div>
      </div>
      <div class="card" style="padding:0.75rem">
        <div class="card-label">Avg Prompt / Output Tokens</div>
        <div style="font-size:1.1rem;font-weight:600">{fmt_tokens(int(pm["avg_prompt_tokens"]))} / {fmt_tokens(int(pm["avg_completion_tokens"]))}</div>
      </div>
      <div class="card" style="padding:0.75rem">
        <div class="card-label">Cache Hit Rate</div>
        <div style="font-size:1.1rem;font-weight:600">{pm["cache_hit_rate"]:.1f}%</div>
        <div class="card-sub">Cached tokens / total prompt tokens</div>
      </div>
    </div>
  </div>'''

# User table rows + user bars
user_rows = ""
user_bars = ""
max_user_reqs = max((v["total_requests"] for v in user_stats.values()), default=1)
user_colors = ["#60a5fa", "#818cf8", "#34d399", "#f472b6", "#fbbf24"]

for i, uname in enumerate(sorted(user_stats.keys(), key=lambda u: -user_stats[u]["total_requests"])):
    us = user_stats[uname]
    label = disp_name(uname)
    models_str = ", ".join(f"{k}: {v}" for k, v in us["models_used"].items())
    color = user_colors[i % len(user_colors)]
    pct = us["total_requests"] / max(max_user_reqs, 1) * 100
    user_bars += f'''
    <div class="bar-row">
      <div class="bar-label">{label}</div>
      <div class="bar-track">
        <div class="bar-fill" style="width:{pct}%;background:{color}"></div>
        <span class="bar-text">{us["total_requests"]}</span>
      </div>
      <div class="bar-value">{fmt_tokens(us["total_output_tokens"])} out</div>
    </div>'''
    user_rows += f'''
        <tr>
          <td><strong>{label}</strong></td>
          <td>{us["total_requests"]}</td>
          <td>{fmt_tokens(us["total_output_tokens"])}</td>
          <td>{fmt_tokens(us["total_prompt_tokens"])}</td>
          <td>{fmt_time(us["avg_duration"])}</td>
          <td>{fmt_time(us["queue_wait_p50"])}</td>
          <td>{models_str}</td>
        </tr>'''

# Output-token bars per user
token_bars = ""
max_user_tokens = max((v["total_output_tokens"] for v in user_stats.values()), default=1)
for i, uname in enumerate(sorted(user_stats.keys(), key=lambda u: -user_stats[u]["total_output_tokens"])):
    us = user_stats[uname]
    color = user_colors[i % len(user_colors)]
    pct = us["total_output_tokens"] / max(max_user_tokens, 1) * 100
    token_bars += f'''
    <div class="bar-row">
      <div class="bar-label">{disp_name(uname)}</div>
      <div class="bar-track">
        <div class="bar-fill" style="width:{pct}%;background:{color}"></div>
        <span class="bar-text">{fmt_tokens(us["total_output_tokens"])}</span>
      </div>
      <div class="bar-value">{us["total_requests"]} requests</div>
    </div>'''

now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>MTPLX Host — Performance Dashboard</title>
<style>
  :root {{
    --bg: #0f172a;
    --card: #1e293b;
    --border: #334155;
    --text: #e2e8f0;
    --muted: #94a3b8;
    --accent: #818cf8;
    --green: #34d399;
    --yellow: #fbbf24;
    --red: #f87171;
    --blue: #60a5fa;
    --purple: #c084fc;
  }}
  * {{ margin:0; padding:0; box-sizing:border-box; }}
  body {{
    font-family: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.6;
    padding: 2rem;
    max-width: 1400px;
    margin: 0 auto;
  }}
  h1 {{
    font-size: 2.2rem;
    font-weight: 700;
    margin-bottom: 0.25rem;
    background: linear-gradient(135deg, var(--accent), var(--blue));
    -webkit-background-clip: text;
    -webkit-text-fill-color: transparent;
  }}
  .subtitle {{ color: var(--muted); margin-bottom: 2rem; font-size: 1.05rem; }}
  .section {{ margin-bottom: 2.5rem; }}
  .section-title {{
    font-size: 1.35rem;
    font-weight: 600;
    margin-bottom: 1rem;
    padding-bottom: 0.5rem;
    border-bottom: 2px solid var(--border);
    display: flex;
    align-items: center;
    gap: 0.5rem;
  }}
  .section-title .icon {{ font-size: 1.4rem; }}
  .card-grid {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
    gap: 1rem;
    margin-bottom: 1.5rem;
  }}
  .card {{
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 1.25rem;
    transition: transform 0.2s, box-shadow 0.2s;
  }}
  .card:hover {{
    transform: translateY(-2px);
    box-shadow: 0 8px 25px rgba(0,0,0,0.3);
  }}
  .card-label {{ font-size: 0.85rem; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; margin-bottom: 0.25rem; }}
  .card-value {{ font-size: 2rem; font-weight: 700; }}
  .card-unit {{ font-size: 0.9rem; color: var(--muted); font-weight: 400; }}
  .card-sub {{ font-size: 0.8rem; color: var(--muted); margin-top: 0.35rem; }}
  .chart-container {{
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 1.5rem;
    margin-bottom: 1.5rem;
  }}
  .chart-title {{ font-size: 1.05rem; font-weight: 600; margin-bottom: 1rem; }}
  .bar-row {{
    display: flex;
    align-items: center;
    gap: 0.75rem;
    margin-bottom: 0.6rem;
  }}
  .bar-label {{
    min-width: 140px;
    font-size: 0.85rem;
    color: var(--muted);
    text-align: right;
    flex-shrink: 0;
  }}
  .bar-track {{
    flex: 1;
    background: #1a2332;
    border-radius: 6px;
    height: 28px;
    overflow: hidden;
    position: relative;
  }}
  .bar-fill {{
    height: 100%;
    border-radius: 6px;
    transition: width 0.8s ease;
    min-width: 2px;
  }}
  .bar-text {{
    position: absolute;
    left: 8px;
    top: 50%;
    transform: translateY(-50%);
    font-size: 0.8rem;
    font-weight: 600;
    color: #fff;
    pointer-events: none;
  }}
  .bar-value {{
    min-width: 80px;
    font-size: 0.85rem;
    color: var(--muted);
    text-align: right;
    flex-shrink: 0;
  }}
  table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 0.9rem;
  }}
  th, td {{
    padding: 0.65rem 0.75rem;
    text-align: left;
    border-bottom: 1px solid var(--border);
  }}
  th {{
    color: var(--muted);
    font-weight: 600;
    font-size: 0.8rem;
    text-transform: uppercase;
    letter-spacing: 0.05em;
  }}
  td {{ color: var(--text); }}
  tr:hover td {{ background: rgba(129,140,248,0.05); }}
  .learn {{
    background: rgba(129,140,248,0.08);
    border-left: 3px solid var(--accent);
    padding: 1rem 1.25rem;
    border-radius: 0 8px 8px 0;
    margin: 1rem 0;
    font-size: 0.9rem;
    color: var(--muted);
    line-height: 1.7;
  }}
  .learn strong {{ color: var(--text); }}
  .histogram {{
    display: flex;
    align-items: flex-end;
    gap: 2px;
    height: 120px;
    padding: 0.5rem 0;
  }}
  .hist-bar {{
    flex: 1;
    border-radius: 3px 3px 0 0;
    min-width: 4px;
    position: relative;
    transition: height 0.5s;
    opacity: 0.8;
  }}
  .hist-bar:hover {{ opacity: 1; }}
  .hist-bar:hover::after {{
    content: attr(data-val);
    position: absolute;
    bottom: 100%;
    left: 50%;
    transform: translateX(-50%);
    background: #0f172a;
    border: 1px solid var(--border);
    padding: 2px 6px;
    border-radius: 4px;
    font-size: 0.7rem;
    white-space: nowrap;
    color: var(--text);
  }}
  .hist-labels {{
    display: flex;
    justify-content: space-between;
    font-size: 0.7rem;
    color: var(--muted);
    margin-top: 0.25rem;
  }}
  .footer {{
    text-align: center;
    color: var(--muted);
    font-size: 0.8rem;
    margin-top: 3rem;
    padding-top: 1.5rem;
    border-top: 1px solid var(--border);
  }}
</style>
</head>
<body>

<h1>MTPLX Host Performance Dashboard</h1>
<p class="subtitle">
  Shared AI model server &mdash; 5 models on a 128 GB MacBook via FIFO queue router (port 8100)
  &middot; Data from {epoch_to_str(time_start)} to {epoch_to_str(time_end)}
  &middot; {time_span_days:.1f} days of activity
</p>

<!-- OVERVIEW -->
<div class="section">
  <div class="section-title"><span class="icon">📊</span> Overview</div>
  <div class="card-grid">
    <div class="card">
      <div class="card-label">Total Requests (completed)</div>
      <div class="card-value">{total_requests:,}</div>
      <div class="card-sub">{len(usage_records)} total log entries (incl. queued/admitted/ttft)</div>
    </div>
    <div class="card">
      <div class="card-label">Total Tokens Processed</div>
      <div class="card-value">{fmt_tokens(total_all)}</div>
      <div class="card-sub">{fmt_tokens(total_prompt)} prompt &middot; {fmt_tokens(total_output)} output</div>
    </div>
    <div class="card">
      <div class="card-label">Unique Users</div>
      <div class="card-value">{len(users)}</div>
      <div class="card-sub">Active across 5 models</div>
    </div>
    <div class="card">
      <div class="card-label">Avg Duration (completed)</div>
      <div class="card-value">{fmt_time(sum(durations)/len(durations) if durations else 0)}</div>
      <div class="card-sub">
        P50: {fmt_time(percentile(durations, 50) if durations else 0)} &middot;
        P95: {fmt_time(percentile(durations, 95) if durations else 0)}
      </div>
    </div>
    <div class="card">
      <div class="card-label">Avg Throughput</div>
      <div class="card-value">{fmt_tps(sum(throughputs)/len(throughputs) if throughputs else 0)} <span class="card-unit">tok/s</span></div>
      <div class="card-sub">
        P50: {fmt_tps(percentile(throughputs, 50) if throughputs else 0)} &middot;
        P95: {fmt_tps(percentile(throughputs, 95) if throughputs else 0)} tok/s
      </div>
    </div>
    <div class="card">
      <div class="card-label">Errors</div>
      <div class="card-value">{error_count}</div>
      <div class="card-sub">{error_count/len(usage_records)*100:.1f}% of all entries</div>
    </div>
    <div class="card" style="border-left: 3px solid var(--green)">
      <div class="card-label">Top User</div>
      <div class="card-value" style="font-size:1.4rem">{top_user_name}</div>
      <div class="card-sub">{top_user_reqs} requests · {fmt_tokens(top_user_output)} output tokens</div>
    </div>
  </div>
</div>

<!-- WHO'S USING THE MACHINE -->
<div class="section">
  <div class="section-title"><span class="icon">👥</span> Who's Using the Machine</div>
  <div class="learn">
    <strong>Usage breakdown by user.</strong> The router tracks every request by the API key used.
    <em>{top_user_name}</em> is the heaviest user with {top_user_reqs:,} requests ({top_user_reqs/total_requests*100:.0f}% of all traffic),
    consuming {fmt_tokens(top_user_output)} output tokens.
    The FIFO queue ensures no user can jump ahead — but heavy users naturally occupy more time on the machine.
  </div>
  <div class="chart-container">
    <div class="chart-title">Requests by User (ranked by volume)</div>
    {user_bars}
  </div>

  <div class="chart-container">
    <div class="chart-title">Output Tokens by User</div>
    {token_bars}
  </div>
</div>

<!-- QUEUE WAIT TIMES -->
<div class="section">
  <div class="section-title"><span class="icon">⏳</span> Queue Wait Times</div>
  <div class="learn">
    <strong>How the queue works:</strong> When a request arrives, the router checks if there's enough memory
    for the model. If not, the request joins a strict FIFO queue. The router evicts idle models to free
    memory until the waiting request can be admitted. <em>Queue wait = admission_time minus request_start</em>.
    Flash-Next (125B, ~99 GB) often causes other models to wait while it loads.
  </div>
  <div class="card-grid">
    <div class="card">
      <div class="card-label">Avg Queue Wait</div>
      <div class="card-value">{fmt_time(sum(queue_waits)/len(queue_waits) if queue_waits else 0)}</div>
      <div class="card-sub">{len(queue_waits)} requests waited in queue</div>
    </div>
    <div class="card">
      <div class="card-label">P50 Queue Wait</div>
      <div class="card-value">{fmt_time(percentile(queue_waits, 50) if queue_waits else 0)}</div>
      <div class="card-sub">Half of waits were shorter</div>
    </div>
    <div class="card">
      <div class="card-label">P95 Queue Wait</div>
      <div class="card-value">{fmt_time(percentile(queue_waits, 95) if queue_waits else 0)}</div>
      <div class="card-sub">95% of waits were shorter</div>
    </div>
    <div class="card">
      <div class="card-label">Max Queue Wait</div>
      <div class="card-value">{fmt_time(max(queue_waits) if queue_waits else 0)}</div>
      <div class="card-sub">Longest single wait</div>
    </div>
  </div>

  <div class="chart-container">
    <div class="chart-title">Queue Wait Distribution</div>
    <div class="histogram" id="queue-hist"></div>
    <div class="hist-labels">
      <span>0s</span><span>2s</span><span>4s</span><span>6s</span><span>8s+</span>
    </div>
  </div>
</div>

<!-- TTFT -->
<div class="section">
  <div class="section-title"><span class="icon">⚡</span> Time to First Token (TTFT)</div>
  <div class="learn">
    <strong>TTFT = Time to First Token</strong> &mdash; the time from when a request is submitted to when the
    first token appears on screen. This is dominated by <em>prefill</em>: the model reading and encoding
    your entire prompt. Shorter prompts = faster TTFT. Cached prompts (from previous conversations)
    can be much faster. Users perceive TTFT as "how long until the AI starts responding."
  </div>
  <div class="card-grid">
    <div class="card">
      <div class="card-label">Avg TTFT (router)</div>
      <div class="card-value">{fmt_time(sum(ttft_times)/len(ttft_times) if ttft_times else 0)}</div>
      <div class="card-sub">{len(ttft_times)} ttft measurements</div>
    </div>
    <div class="card">
      <div class="card-label">P50 TTFT</div>
      <div class="card-value">{fmt_time(percentile(ttft_times, 50) if ttft_times else 0)}</div>
      <div class="card-sub">Median first-token delay</div>
    </div>
    <div class="card">
      <div class="card-label">P95 TTFT</div>
      <div class="card-value">{fmt_time(percentile(ttft_times, 95) if ttft_times else 0)}</div>
      <div class="card-sub">95% of first tokens arrived faster</div>
    </div>
    <div class="card">
      <div class="card-label">Avg TTFT (model daemon)</div>
      <div class="card-value">{fmt_time(percentile(req_ttft, 50) if req_ttft else 0)}</div>
      <div class="card-sub">From raw model logs (P50)</div>
    </div>
  </div>
</div>

<!-- THROUGHPUT -->
<div class="section">
  <div class="section-title"><span class="icon">🚀</span> Throughput &mdash; How Fast the Server Runs</div>
  <div class="learn">
    <strong>Throughput</strong> is measured in tokens per second (tok/s). Think of a token as roughly
    3/4 of an English word. A fast coding model streams at 30&ndash;80 tok/s on Apple Silicon &mdash; fast enough
    to feel instantaneous to a human. The router measures throughput on <em>completed</em> requests.
    The model daemons measure <em>decode</em> throughput (token generation only, excluding prefill).
  </div>
  <div class="card-grid">
    <div class="card">
      <div class="card-label">Router Throughput (avg)</div>
      <div class="card-value">{fmt_tps(sum(throughputs)/len(throughputs) if throughputs else 0)} <span class="card-unit">tok/s</span></div>
      <div class="card-sub">P50: {fmt_tps(percentile(throughputs, 50) if throughputs else 0)} &middot; P95: {fmt_tps(percentile(throughputs, 95) if throughputs else 0)}</div>
    </div>
    <div class="card">
      <div class="card-label">Decode TPS (P50, model)</div>
      <div class="card-value">{fmt_tps(percentile(req_decode_tps, 50) if req_decode_tps else 0)} <span class="card-unit">tok/s</span></div>
      <div class="card-sub">Pure generation speed, excluding prefill</div>
    </div>
    <div class="card">
      <div class="card-label">Prefill TPS (P50, model)</div>
      <div class="card-value">{fmt_tps(percentile(req_prompt_tps, 50) if req_prompt_tps else 0)} <span class="card-unit">tok/s</span></div>
      <div class="card-sub">How fast the model reads your prompt</div>
    </div>
    <div class="card">
      <div class="card-label">Avg Output per Request</div>
      <div class="card-value">{fmt_tokens(sum(output_tokens)/len(output_tokens) if output_tokens else 0)}</div>
      <div class="card-sub">Avg completion tokens per request</div>
    </div>
  </div>
</div>

<!-- PER-MODEL BREAKDOWN -->
<div class="section">
  <div class="section-title"><span class="icon">🤖</span> Per-Model Performance</div>
  <div class="learn">
    Each model has a different size and speed profile. Smaller models (9B) are faster but less capable;
    larger models (125B) are slower but produce higher-quality code. The router uses a FIFO queue to
    manage memory &mdash; only one model runs at a time, and switching between them requires loading/unloading
    weights from RAM.
  </div>
  <div class="chart-container">
    <div class="chart-title">Requests by Model (router &ldquo;done&rdquo; records)</div>
    {model_bars}
  </div>

  <div class="chart-container">
    <div class="chart-title">Avg Duration per Model</div>
    {dur_bars}
  </div>
</div>

<!-- PER-PORT MODEL DAEMON METRICS -->
<div class="section">
  <div class="section-title"><span class="icon">📈</span> Per-Model Daemon Metrics (from request logs)</div>
  <div class="learn">
    Each model runs as a separate daemon on its own port. The <em>request logs</em> capture low-level
    MLX metrics: prefill throughput (how fast the model reads your prompt), decode throughput (how fast
    it generates tokens), and cache hit rates (how often previous context was reused).
  </div>
  {port_cards}
</div>

<!-- HOURLY TRAFFIC -->
<div class="section">
  <div class="section-title"><span class="icon">📅</span> Hourly Request Volume</div>
  <div class="learn">
    This chart shows how many requests the router processed each hour. Spikes indicate active usage
    periods. The FIFO queue means that during busy periods, later requests wait for earlier ones to
    complete &mdash; this is by design to prevent large requests from being starved.
  </div>
  <div class="chart-container">
    <div class="chart-title">Requests per Hour</div>
    <div class="histogram" id="hourly-hist"></div>
    <div class="hist-labels">
      <span>{sorted_hours[0] if sorted_hours else "&mdash;"}</span>
      <span>{sorted_hours[-1] if sorted_hours else "&mdash;"}</span>
    </div>
  </div>
</div>

<!-- USER BREAKDOWN -->
<div class="section">
  <div class="section-title"><span class="icon">👥</span> User Breakdown</div>
  <div class="learn">
    Each user has their own API key and is tracked independently. The router enforces fair queuing &mdash;
    no single user can jump ahead of others in the FIFO line. Users who run multiple models (e.g.,
    both 27B and 35B) will see queue waits when switching between models.
  </div>
  <div class="chart-container">
    <table>
      <thead>
        <tr>
          <th>User</th>
          <th>Requests</th>
          <th>Output Tokens</th>
          <th>Prompt Tokens</th>
          <th>Avg Duration</th>
          <th>Queue Wait P50</th>
          <th>Models Used</th>
        </tr>
      </thead>
      <tbody>
{user_rows}
      </tbody>
    </table>
  </div>
</div>

<!-- REQUEST DURATION DISTRIBUTION -->
<div class="section">
  <div class="section-title"><span class="icon">📉</span> Request Duration Distribution</div>
  <div class="learn">
    This histogram shows how request durations are distributed. Most requests are short (a few seconds),
    but a tail of longer requests pulls the average up. Long requests are typically those with large
    prompts (the model spends more time reading) or those that request many output tokens.
  </div>
  <div class="chart-container">
    <div class="chart-title">Request Duration (seconds)</div>
    <div class="histogram" id="duration-hist"></div>
    <div class="hist-labels">
      <span>0s</span><span>5s</span><span>10s</span><span>15s</span><span>20s+</span>
    </div>
  </div>
</div>

<!-- THROUGHPUT DISTRIBUTION -->
<div class="section">
  <div class="section-title"><span class="icon">🔥</span> Throughput Distribution</div>
  <div class="learn">
    Throughput varies based on model size, prompt length, and system load. Smaller models and shorter
    prompts tend to have higher throughput. The P95 value is more representative of typical experience
    than the average, which can be pulled down by edge cases.
  </div>
  <div class="chart-container">
    <div class="chart-title">Throughput (tokens/second)</div>
    <div class="histogram" id="throughput-hist"></div>
    <div class="hist-labels">
      <span>0</span><span>20</span><span>40</span><span>60</span><span>80+</span>
    </div>
  </div>
</div>

<div class="footer">
  Generated on {now_str} &middot;
  MTPLX Shared Model Server &middot; 128 GB MacBook &middot; 5 Models &middot; FIFO Queue Router
</div>

<!-- CHARTS (JavaScript) -->
<script>
function buildHistogram(containerId, data, bins, maxVal, color) {{
  var container = document.getElementById(containerId);
  if (!container || !data.length) return;
  var binWidth = maxVal / bins;
  var histogram = new Array(bins).fill(0);
  data.forEach(function(v) {{
    var idx = Math.min(Math.floor(v / binWidth), bins - 1);
    histogram[idx]++;
  }});
  var maxCount = Math.max.apply(null, histogram);
  if (maxCount === 0) maxCount = 1;
  histogram.forEach(function(count, i) {{
    var bar = document.createElement('div');
    bar.className = 'hist-bar';
    var pct = (count / maxCount) * 100;
    bar.style.height = Math.max(pct, 2) + '%';
    bar.style.background = color;
    var lo = (i * binWidth).toFixed(1);
    var hi = ((i + 1) * binWidth).toFixed(1);
    bar.setAttribute('data-val', lo + '&ndash;' + hi + 's: ' + count);
    container.appendChild(bar);
  }});
}}

buildHistogram('queue-hist', """ + queue_waits_json + """, 10, 10, '#818cf8');
buildHistogram('hourly-hist', """ + hourly_vals_json + """, 24, 24, '#60a5fa');
buildHistogram('duration-hist', """ + duration_data_json + """, 20, 40, '#34d399');
buildHistogram('throughput-hist', """ + throughput_data_json + """, 16, 80, '#fbbf24');
</script>

<script>
// Auto-height: report our real content height to the embedding page so the
// dashboard scrolls with the host page instead of in a fixed-height window.
(function() {
  function contentHeight() {
    var b = document.body;
    if (!b) return 0;
    // Use the <body> box: it tracks the real content height and shrinks
    // when content shrinks. documentElement (the <html> root) stretches to
    // the viewport, so including it lets the height ratchet up past the
    // content and never come back down, leaving empty space below.
    var h = Math.ceil(b.getBoundingClientRect().height);
    if (!h || h < 1) h = b.scrollHeight || 0;
    return h;
  }
  function postHeight() {
    var h = contentHeight();
    if (window.parent !== window && h > 0) {
      parent.postMessage({ mtplxStatsHeight: h }, '*');
    }
  }
  postHeight();
  window.addEventListener('load', function() {
    postHeight();
    setTimeout(postHeight, 300);
    setTimeout(postHeight, 1200);
  });
  window.addEventListener('resize', postHeight);
})();
</script>

</body>
</html>"""

output_path = f"{HOME}/repos/timeshare-website/stats.html"
os.makedirs(os.path.dirname(output_path), exist_ok=True)
with open(output_path, "w") as f:
    f.write(html)

print(f"Dashboard written to: {output_path}")
print(f"  Total requests: {total_requests}")
print(f"  Total tokens: {fmt_tokens(total_all)}")
print(f"  Unique users: {len(users)}")
print(f"  Queue waits: {len(queue_waits)}")
print(f"  TTFT measurements: {len(ttft_times)}")
print(f"  Request log entries: {len(all_req_records)}")
print(f"  Time span: {time_span_days:.1f} days")
