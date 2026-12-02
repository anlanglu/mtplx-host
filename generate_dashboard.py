#!/usr/bin/env python3
"""
Analyze MTPLX router logs and write the Usage Stats DATA to
~/repos/timeshare-website/stats.json.

Design note: this script no longer generates HTML. The dashboard's
formatting lives in the committed, hand-edited `stats.html` (which loads
`stats.json` and renders it), so formatting can be changed from any
computer via git — while the actual usage numbers keep coming from this
machine's logs. `stats.json` is generated output: it stays untracked and
gets refreshed in place; never edit it by hand.
"""
import json, glob, os, math
from datetime import datetime, timezone
from collections import defaultdict

HOME = os.path.expanduser("~")
LOG_DIR = f"{HOME}/.mtplx/logs"
SITE_DIR = f"{HOME}/repos/timeshare-website"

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

def disp_name(name):
    """Public abbreviation for a user/key name (word initials, first 2)."""
    parts = name.split()
    return "".join(p[0].upper() for p in parts)[:2] if parts else name

def hist(values, buckets, max_val):
    """Fixed-range histogram for the static chart builder:
    bucket i collects values in [i*step, (i+1)*step), the last bucket
    catches everything above. Labels are whole bucket edges, so a chart
    with fewer buckets than labels just has short bars on the right."""
    step = max_val / buckets
    counts = [0] * buckets
    for v in values:
        if v is None:
            continue
        counts[min(math.floor(v / step), buckets - 1)] += 1
    labels = [str(int(step * i)) for i in range(buckets)]
    return {"labels": labels, "values": counts}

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

ttft_times = []
for r in usage_records:
    if r.get("status") == "ttft":
        rs = safe_float(r, "request_start")
        ttft = safe_float(r, "ttft_time")
        if rs > 0 and ttft > 0:
            ttft_times.append(ttft - rs)

durations = [safe_float(r, "duration_s") for r in done_records if safe_float(r, "duration_s") > 0]
output_tokens = [safe_int(r, "output_tokens") for r in done_records if safe_int(r, "output_tokens") > 0]
prompt_tokens_list = [safe_int(r, "prompt_tokens") for r in done_records if safe_int(r, "prompt_tokens") > 0]
throughputs = [safe_float(r, "throughput") for r in done_records if safe_float(r, "throughput") > 0]

# ── load request logs (per-model daemons) ──────────────────────────────────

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

all_req_records = []
for recs in port_records.values():
    all_req_records.extend(recs)

req_durations = [safe_float(r, "request_elapsed_s") for r in all_req_records if safe_float(r, "request_elapsed_s") > 0]
req_ttft = [safe_float(r, "ttft_s") for r in all_req_records if safe_float(r, "ttft_s") > 0]
req_prompt_tps = [safe_float(r, "prompt_tps") for r in all_req_records if safe_float(r, "prompt_tps") > 0]
req_decode_tps = [safe_float(r, "decode_tok_s") for r in all_req_records if safe_float(r, "decode_tok_s") > 0]

# ── time range ───────────────────────────────────────────────────────────────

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
# One count per request: usage.jsonl has several lines per request (queued,
# admitted, ttft, done), so count only the final "done" line, the same basis
# as total_requests.
for r in done_records:
    rs = safe_float(r, "request_start")
    if rs > 0:
        dt = datetime.fromtimestamp(rs, tz=timezone.utc)
        hour_key = dt.strftime("%Y-%m-%d %H:00")
        hourly_requests[hour_key] += 1

sorted_hours = sorted(hourly_requests.keys())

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
        "models_used": dict(u_models),
    }

# ── per-provider stats (from router "done" records) ─────────────────────────

model_stats = defaultdict(lambda: {
    "count": 0, "durations": [], "output_tokens": [],
})
for r in done_records:
    m = record_provider(r)
    model_stats[m]["count"] += 1
    model_stats[m]["durations"].append(safe_float(r, "duration_s"))
    model_stats[m]["output_tokens"].append(safe_int(r, "output_tokens"))

model_summary = {}
for m, ms in model_stats.items():
    d = ms["durations"]
    model_summary[m] = {
        "count": ms["count"],
        "avg_duration": sum(d) / len(d) if d else 0,
        "total_output": sum(ms["output_tokens"]),
    }

# ── assemble the stats.json payload ─────────────────────────────────────────

def mean(xs):
    return sum(xs) / len(xs) if xs else 0

data = {
    "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    "data_start": epoch_to_str(time_start),
    "data_end": epoch_to_str(time_end),
    "span_days": round(time_span_days, 1),
    "total_requests": len(done_records),
    "total_log_entries": len(usage_records),
    "total_prompt": sum(prompt_tokens_list),
    "total_output": sum(output_tokens),
    "error_count": len([r for r in usage_records if r.get("error", "")]),
    "users": {},
    "ports": {},
}
data["total_tokens"] = data["total_prompt"] + data["total_output"]

# stats.json is public (the status page fetches it over Funnel), so people are
# published as initials, never by name. "admin" stays "Admin"; collisions get
# a number (A, A2). The same alias is used everywhere below.
def make_aliases(names):
    seen, out = {}, {}
    for n in names:
        if n == "admin":
            a = "Admin"
        else:
            a = "".join(w[0].upper() for w in n.replace("(", " ").replace(")", " ").split()) or "?"
        seen[a] = seen.get(a, 0) + 1
        out[n] = a if seen[a] == 1 else f"{a}{seen[a]}"
    return out

user_alias = make_aliases(sorted(user_stats, key=lambda u: -user_stats[u]["total_requests"]))

# Users, ordered by request volume (the table + bar charts iterate in this order)
for uname in sorted(user_stats, key=lambda u: -user_stats[u]["total_requests"]):
    us = user_stats[uname]
    data["users"][user_alias[uname]] = {
        "label": user_alias[uname],
        "requests": us["total_requests"],
        "out": fmt_tokens(us["total_output_tokens"]),
        "prompt": fmt_tokens(us["total_prompt_tokens"]),
        "avgDur": fmt_time(us["avg_duration"]),
        "waitP50": fmt_time(us["queue_wait_p50"]),
        "models": ", ".join(f"{k}: {v}" for k, v in us["models_used"].items()) or "—",
    }

# Port cards, ordered by port number
for port in sorted(port_metrics):
    pm = port_metrics[port]
    data["ports"][str(port)] = {
        "model": pm["model"],
        "count": pm["count"],
        "dur": f'{fmt_time(pm["duration_p50"])} / {fmt_time(pm["duration_p95"])} / {fmt_time(pm["duration_p99"])}',
        "ttft": f'{fmt_time(pm["ttft_p50"])} / {fmt_time(pm["ttft_p95"])} / {fmt_time(pm["ttft_p99"])}',
        "decode": f'{fmt_tps(pm["decode_tps_p50"])} / {fmt_tps(pm["decode_tps_p95"])}',
        "prefill": f'{fmt_tps(pm["prompt_tps_p50"])} / {fmt_tps(pm["prompt_tps_p95"])}',
        "tokens": f'{fmt_tokens(int(pm["avg_prompt_tokens"]))} / {fmt_tokens(int(pm["avg_completion_tokens"]))}',
        "cache": f'{pm["cache_hit_rate"]:.1f}%',
    }

# Provider bar charts, ordered by request count then by avg duration
data["modelSections"] = {
    "volume": {
        "order": sorted(model_summary, key=lambda m: -model_summary[m]["count"]),
        "by": {m: {"count": model_summary[m]["count"], "out": fmt_tokens(model_summary[m]["total_output"])}
               for m in model_summary},
    },
    "duration": {
        "order": sorted(model_summary, key=lambda m: -model_summary[m]["avg_duration"]),
        "by": {m: {"dur": fmt_time(model_summary[m]["avg_duration"]), "count": model_summary[m]["count"]}
               for m in model_summary},
    },
}

# Overview + stat-card scalars (pre-formatted; the page just prints them)
data["overview"] = {
    "totalReqs": f"{len(done_records):,}",
    "logEntries": len(usage_records),
    "totalTokens": fmt_tokens(data["total_tokens"]),
    "promptTokens": fmt_tokens(data["total_prompt"]),
    "outputTokens": fmt_tokens(data["total_output"]),
    "uniqueUsers": len(users),
    "avgDur": fmt_time(mean(durations)),
    "durP50": fmt_time(percentile(durations, 50)),
    "durP95": fmt_time(percentile(durations, 95)),
    "avgTps": fmt_tps(mean(throughputs)),
    "tpsP50": fmt_tps(percentile(throughputs, 50)),
    "tpsP95": fmt_tps(percentile(throughputs, 95)),
    "errorPct": f"{data['error_count'] / len(usage_records) * 100:.1f}" if usage_records else "0.0",
}

# Top user (most requests)
top_user_key = max(user_stats, key=lambda u: user_stats[u]["total_requests"]) if user_stats else None

data["who"] = {
    "topUser": user_alias[top_user_key] if top_user_key else "—",
    "topReqs": user_stats[top_user_key]["total_requests"] if top_user_key else 0,
    "topOut": fmt_tokens(user_stats[top_user_key]["total_output_tokens"]) if top_user_key else "0",
    "topPct": f"{user_stats[top_user_key]['total_requests'] / len(done_records) * 100:.0f}"
              if top_user_key and done_records else "0",
}

data["queue"] = {
    "avg": fmt_time(mean(queue_waits)),
    "count": len(queue_waits),
    "p50": fmt_time(percentile(queue_waits, 50)),
    "p95": fmt_time(percentile(queue_waits, 95)),
    "max": fmt_time(max(queue_waits) if queue_waits else 0),
    "hist": hist(queue_waits, 10, 10),
}

data["ttft"] = {
    "avg": fmt_time(mean(ttft_times)),
    "count": len(ttft_times),
    "p50": fmt_time(percentile(ttft_times, 50)),
    "p95": fmt_time(percentile(ttft_times, 95)),
    "daemonP50": fmt_time(percentile(req_ttft, 50)),
}

data["throughput"] = {
    "avg": fmt_tps(mean(throughputs)),
    "p50": fmt_tps(percentile(throughputs, 50)),
    "p95": fmt_tps(percentile(throughputs, 95)),
    "decodeP50": fmt_tps(percentile(req_decode_tps, 50)),
    "prefillP50": fmt_tps(percentile(req_prompt_tps, 50)),
    "avgOut": fmt_tokens(int(mean([float(x) for x in output_tokens])) if output_tokens else 0),
    "hist": hist(throughputs, 16, 80),
}

data["hourly"] = {"labels": sorted_hours, "values": [hourly_requests.get(h, 0) for h in sorted_hours]}

data["duration"] = {"hist": hist(req_durations, 20, 40)}

# ── write stats.json into the served site directory ─────────────────────────

os.makedirs(SITE_DIR, exist_ok=True)
output_path = f"{SITE_DIR}/stats.json"
tmp_path = output_path + ".tmp"
with open(tmp_path, "w") as f:
    json.dump(data, f)
os.replace(tmp_path, output_path)

print(f"Stats data written to: {output_path}")
print(f"  Total requests: {data['total_requests']}")
print(f"  Total tokens: {data['overview']['totalTokens']}")
print(f"  Unique users: {data['overview']['uniqueUsers']}")
print(f"  Queue waits: {data['queue']['count']}")
print(f"  TTFT measurements: {data['ttft']['count']}")
print(f"  Request log entries: {len(all_req_records)}")
print(f"  Time span: {data['span_days']} days")
