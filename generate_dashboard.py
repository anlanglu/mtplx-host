#!/usr/bin/env python3
"""
Analyze Local AI router logs and write the Usage Stats DATA to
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
LOG_DIR = f"{HOME}/.local_ai/logs"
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

# The models on the host today, from their confs: provider, model id, port.
# A retired model is removed (its conf deleted), so every other provider in the
# logs belongs to a retired model. Those requests are left out of the stats
# altogether (owner, 2026-12-22: "stop tracking the usage of retired models. im
# ok with keeping the logs for future stats. but no need to show the data in the
# graphs anymore"); until then they were one "Retired" entry. Their lines stay in
# usage.jsonl. Requests that arrive without a provider prefix log the model id,
# sometimes in the provider field; those map back to their model.
import re as _re
RETIRED = "retired"
CURRENT_PROVIDERS = set()
MODEL_ID_TO_PROVIDER = {}
PORT_TO_MODEL = {}
for _p in sorted(glob.glob(os.path.join(os.path.dirname(os.path.abspath(__file__)), "model-config", "*.conf"))):
    _t = open(_p).read()
    _get = lambda k: (_re.search(r'(?m)^%s="?([^"\n]+)"?' % k, _t) or [None, None])[1]
    _pr, _mid, _port, _name = _get("PROVIDER"), _get("MODEL_ID"), _get("PORT"), _get("NAME")
    if _pr:
        CURRENT_PROVIDERS.add(_pr)
        if _mid:
            MODEL_ID_TO_PROVIDER[_mid] = _pr
        if _port:
            PORT_TO_MODEL[int(_port)] = f"{_pr} ({_name or _pr})"

def renamed(name):
    """A provider or model id as it is named now: until the rename (2026-12-22) they began with
    "mtplx-", so older usage lines name a current model that way."""
    return "local-ai-" + name[len("mtplx-"):] if name.startswith("mtplx-") else name

def record_provider(r):
    """The current model's provider for a usage record, else "retired": a model
    that is gone, or one of the few early records that name no model at all
    (both left out below)."""
    p = renamed(r.get("provider") or "")
    if p in CURRENT_PROVIDERS:
        return p
    return MODEL_ID_TO_PROVIDER.get(p) or MODEL_ID_TO_PROVIDER.get(renamed(r.get("model_id") or "")) or RETIRED

# ── load usage.jsonl ─────────────────────────────────────────────────────────

usage_records = []
with open(f"{LOG_DIR}/usage.jsonl") as f:
    for line in f:
        line = line.strip()
        if line:
            try:
                _r = json.loads(line)
                if record_provider(_r) != RETIRED:   # retired models are not shown (see above)
                    usage_records.append(_r)
            except json.JSONDecodeError:
                pass

# Purpose-tagged requests (x-local-ai-purpose; e.g. the image plugin's prompt
# enhancer) are machine-internal helper calls: keep them out of all human
# traffic numbers, report them as their own small line instead. Lines
# without the field (all pre-2026-12 ones) keep counting as before.
enhancer_records = [r for r in usage_records if r.get("purpose")]
enhancer_done = [r for r in enhancer_records if r.get("status") == "done"]
usage_records = [r for r in usage_records if not r.get("purpose")]

# One person, several key names, merged here so the website shows one bar;
# the router's key names stay as they are. People's names are not in this public
# repo: add future aliases to ~/.local_ai/merged-names.json on the host
# ({"old name": "name it counts as"}). local_ai_keys also never hands those names
# to a new key; the removed "test"/"testuser" keys count as admin.
from local_ai_keys import merged_names
MERGE_KEYS = merged_names()

def merge_key(name):
    return MERGE_KEYS.get(name, name)

users = defaultdict(list)
for r in usage_records:
    users[merge_key(r.get("key", "unknown"))].append(r)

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

# Per-model speed comes from each daemon's own request log, for the models on
# the host today. Ports of removed models are never reused, and their logs are
# kept as history but left out here (their speed says nothing about today).
port_to_model = PORT_TO_MODEL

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

# ── media jobs (video, 3D, ComfyUI, Studio) ──────────────────────────────────
# These never pass through the router as requests (they only take a memory
# lease), so usage.jsonl has none of them. Each service logs every job:
# "job <id> queued at position N (key=<name>[, seed=N | , upscale xN])" and
# "job <id>: running ..." (or "upscaling") and "job <id>: done (<path>, <secs>s)".
# A finished job counts once, for its key. Its time is running -> done (the
# logged secs count from the queue, so they include the wait).
# ComfyUI kit jobs come from comfy-usage.jsonl, which the wrapper
# (local-ai-comfy-mcp.py) writes per finished job since 2026-12-08; earlier ComfyUI
# jobs have no owner on record anywhere and are not counted.
# A video steps aside for a chat (2026-12-15): "job <id>: a chat needs the memory; pausing ..."
# until "job <id>: memory is back after pause N ...". Those minutes are not its running time, and
# the GPU spans (host_parts) leave them out.
# The image service (launchd-image.log) was retired on 2026-12-19: its jobs are left out like
# retired models' requests (2026-12-22), and its log is kept.
MEDIA_LOGS = (("media-video", "launchd-video.log"),
              ("media-3d", "launchd-3d.log"))
_JOB_QUEUED = _re.compile(r"^\S+ \S+ INFO job (\S+) queued at position \d+ "
                          r"\(key=(.*?)(?:, seed=\d+|, upscale x\S+)?\)\s*$")
_JOB_DONE = _re.compile(r"^(\S+ \S+,\d+) INFO job (\S+): done \(.*, ([0-9.]+)s\)\s*$")
_JOB_RUNNING = _re.compile(r"^(\S+ \S+,\d+) INFO job (\S+): (?:running|upscaling)")
_JOB_PAUSE = _re.compile(r"^(\S+ \S+,\d+) INFO job (\S+): a chat needs the memory; pausing")
_JOB_BACK = _re.compile(r"^(\S+ \S+,\d+) INFO job (\S+): memory is back after pause")
_log_ts = lambda s: datetime.strptime(s, "%Y-%m-%d %H:%M:%S,%f").timestamp()
media_jobs = []          # (entry, key name, finished epoch, seconds)
media_spans = []         # (start, end, entry) while a job ran, pauses left out
for _entry, _fname in MEDIA_LOGS:
    _owner, _start, _segs = {}, {}, {}
    try:
        _f = open(f"{LOG_DIR}/{_fname}", errors="replace")
    except OSError:
        continue
    with _f:
        for _line in _f:
            if " INFO job " not in _line:
                continue
            _m = _JOB_QUEUED.match(_line)
            if _m:
                _owner[_m.group(1)] = _m.group(2)
                continue
            _m = _JOB_RUNNING.match(_line)
            if _m:
                _start[_m.group(2)] = _log_ts(_m.group(1))
                _segs[_m.group(2)] = []
                continue
            _m = _JOB_PAUSE.match(_line)
            if _m:
                _t0 = _start.pop(_m.group(2), None)
                if _t0 is not None:
                    _segs.setdefault(_m.group(2), []).append((_t0, _log_ts(_m.group(1))))
                continue
            _m = _JOB_BACK.match(_line)
            if _m:
                _start[_m.group(2)] = _log_ts(_m.group(1))
                continue
            _m = _JOB_DONE.match(_line)
            if _m and _m.group(2) in _owner:
                _t = _log_ts(_m.group(1))
                _t0 = _start.pop(_m.group(2), None)
                _seg = _segs.pop(_m.group(2), [])
                if _t0 is not None:
                    _seg.append((_t0, _t))
                _secs = sum(b - a for a, b in _seg) if _seg else float(_m.group(3))
                media_jobs.append((_entry, merge_key(_owner.pop(_m.group(2))), _t, _secs))
                media_spans.extend((a, b, _entry) for a, b in (_seg or [(_t - _secs, _t)]))
try:
    with open(f"{LOG_DIR}/comfy-usage.jsonl") as _f:
        for _line in _f:
            try:
                _r = json.loads(_line)
            except json.JSONDecodeError:
                continue
            if _r.get("status") == "done" and _r.get("owner"):
                media_jobs.append(("media-comfy", merge_key(_r["owner"]),
                                   float(_r.get("ts") or 0),
                                   float(_r.get("run_s") or 0)))
                media_spans.append((media_jobs[-1][2] - media_jobs[-1][3], media_jobs[-1][2],
                                    "media-comfy"))
except OSError:
    pass
# Studio (local-ai-studio.py) writes one line per finished job the same way, since 2026-12-14.
try:
    with open(f"{LOG_DIR}/studio-usage.jsonl") as _f:
        for _line in _f:
            try:
                _r = json.loads(_line)
            except json.JSONDecodeError:
                continue
            if _r.get("status") == "done" and _r.get("owner"):
                media_jobs.append(("media-studio", merge_key(_r["owner"]),
                                   float(_r.get("ts") or 0), float(_r.get("run_s") or 0)))
                media_spans.append((media_jobs[-1][2] - media_jobs[-1][3], media_jobs[-1][2],
                                    "media-studio"))
except OSError:
    pass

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
        "media_jobs": 0,
    }
for _entry, _name, _t, _secs in media_jobs:
    us = user_stats.setdefault(_name, {
        "total_requests": 0, "total_output_tokens": 0, "total_prompt_tokens": 0,
        "total_tokens": 0, "avg_duration": 0, "queue_wait_p50": 0,
        "models_used": {}, "media_jobs": 0,
    })
    us["models_used"][_entry] = us["models_used"].get(_entry, 0) + 1
    us["media_jobs"] += 1
for us in user_stats.values():
    us["total_use"] = us["total_requests"] + us["media_jobs"]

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
for _entry in [e for e, _ in MEDIA_LOGS] + ["media-comfy", "media-studio"]:
    _secs = [x[3] for x in media_jobs if x[0] == _entry]
    if _secs:
        model_summary[_entry] = {
            "count": len(_secs), "avg_duration": sum(_secs) / len(_secs), "total_output": 0,
            "media": True, "job_p50": percentile(_secs, 50),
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
    "enhancer": {
        "calls": len(enhancer_done),
        "output_tokens": sum(safe_int(r, "output_tokens") for r in enhancer_done),
        "purposes": sorted({r.get("purpose", "") for r in enhancer_done}),
    },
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

user_alias = make_aliases(sorted(user_stats, key=lambda u: -user_stats[u]["total_use"]))

# Users, ordered by chat requests plus media jobs (the bar chart iterates in this order)
for uname in sorted(user_stats, key=lambda u: -user_stats[u]["total_use"]):
    us = user_stats[uname]
    data["users"][user_alias[uname]] = {
        "label": user_alias[uname],
        "requests": us["total_requests"],
        "jobs": us["media_jobs"],
        "total": us["total_use"],
        # chat requests per model and media jobs per service, for the bar's
        # colour segments
        "byModel": dict(sorted(us["models_used"].items(), key=lambda kv: -kv[1])),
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
        "by": {m: {"count": model_summary[m]["count"], "out": fmt_tokens(model_summary[m]["total_output"]),
                   "outN": model_summary[m]["total_output"],
                   **({"media": True, "jobP50": fmt_time(model_summary[m]["job_p50"])}
                      if model_summary[m].get("media") else {})}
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
# The same hours split by model, plus media jobs (counted when they finished), for
# the Usage tab's stacked "per day" and "by hour of day" charts.
_hourly_by = defaultdict(lambda: defaultdict(int))
_hour_of = lambda ts: datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:00")
for r in done_records:
    if safe_float(r, "request_start") > 0:
        _hourly_by[record_provider(r)][_hour_of(safe_float(r, "request_start"))] += 1
for _entry, _name, _t, _secs in media_jobs:
    _hourly_by[_entry][_hour_of(_t)] += 1
_all_hours = sorted(set(sorted_hours) | {h for _v in _hourly_by.values() for h in _v})
data["hourlyBy"] = {"labels": _all_hours,
                    "by": {k: [v.get(h, 0) for h in _all_hours] for k, v in _hourly_by.items()}}

# "How long answers take": per request, the router's duration_s (arrival to last word, so any wait
# in line is included), split by whether the request waited. The wait comes from the request's
# "admitted" line (same seq and request_start). "Started right away" means admitted within 1 s, the
# same line the "Waiting in line" card draws. The few done lines without an admitted line (older
# logs) have no known wait and are left out of the split.
_wait_of = {}
for r in usage_records:
    if r.get("status") == "admitted":
        rs, at = safe_float(r, "request_start"), safe_float(r, "admission_time")
        if rs > 0 and at > 0:
            _wait_of[(r.get("seq"), rs)] = at - rs
_dur_quick, _dur_waited = [], []
_dur_by = defaultdict(list)      # the same requests per model, for a stacked histogram
for r in done_records:
    _d = safe_float(r, "duration_s")
    _w = _wait_of.get((r.get("seq"), safe_float(r, "request_start")))
    if _d > 0 and _w is not None:
        (_dur_waited if _w >= 1 else _dur_quick).append(_d)
        _dur_by[record_provider(r)].append(_d)
_dq, _dw = hist(_dur_quick, 20, 40), hist(_dur_waited, 20, 40)
data["duration"] = {
    "hist": {"labels": _dq["labels"], "values": [a + b for a, b in zip(_dq["values"], _dw["values"])]},
    "quick": _dq["values"],      # started right away (admitted within 1 s)
    "waited": _dw["values"],     # waited 1 s or more before the model started
    "byModel": {m: hist(v, 20, 40)["values"] for m, v in _dur_by.items()},
}

# ── context sizes per request (router usage.jsonl "done" lines) ─────────────
# New lines carry real_prompt (engine-counted), est_prompt (router estimate),
# ctx_limit, cold_start and so on; lines from before that was added have none
# of them and are skipped here.

CTX_EDGES = [(0, 2000, "<2k"), (2000, 8000, "2–8k"), (8000, 32000, "8–32k"),
             (32000, 64000, "32–64k"), (64000, 128000, "64–128k"), (128000, 10**9, "128k+")]

def ctx_of(r):
    return safe_int(r, "real_prompt") or safe_int(r, "est_prompt")

ctx_recs = [r for r in done_records if ctx_of(r) > 0 and safe_int(r, "ctx_limit") > 0]
ctx_by_model = defaultdict(list)
for r in ctx_recs:
    ctx_by_model[record_provider(r)].append(r)

def ctx_buckets(recs):
    counts = [0] * len(CTX_EDGES)
    for r in recs:
        c = ctx_of(r)
        for i, (lo, hi, _) in enumerate(CTX_EDGES):
            if lo <= c < hi:
                counts[i] += 1
                break
    return counts

ctx_models = {}
for m, recs in ctx_by_model.items():
    sizes = [ctx_of(r) for r in recs]
    limit = max(safe_int(r, "ctx_limit") for r in recs)
    ratios = [safe_int(r, "real_prompt") / safe_int(r, "est_prompt") for r in recs
              if safe_int(r, "real_prompt") > 0 and safe_int(r, "est_prompt") > 0]
    cached = sum(safe_int(r, "real_cached") for r in recs)
    real_total = sum(safe_int(r, "real_prompt") for r in recs)
    ctx_models[m] = {
        "n": len(recs), "limit": limit,
        "p50": int(percentile(sizes, 50)), "p95": int(percentile(sizes, 95)), "max": max(sizes),
        "over80": sum(1 for c in sizes if c >= 0.8 * limit) if limit else None,
        "cachePct": round(100 * cached / real_total, 1) if real_total else None,
        "estRatio": round(percentile(ratios, 50), 2) if ratios else None,
        "buckets": ctx_buckets(recs),
    }

data["context"] = {
    "since": epoch_to_str(min((safe_float(r, "request_start") for r in ctx_recs), default=0)),
    "labels": [e[2] for e in CTX_EDGES],
    "count": len(ctx_recs),
    "buckets": ctx_buckets(ctx_recs),
    "models": ctx_models,
    "coldStarts": sum(1 for r in done_records if r.get("cold_start")),
    "evictions": sum(len([x for x in str(r.get("evicted", "")).split(",") if x]) for r in done_records),
    "withImages": sum(1 for r in done_records if safe_int(r, "images") > 0),
}

# ── host resource usage (local-ai-telemetry.py -> host-metrics.jsonl) ──────────

def load_host_samples(days=7):
    cutoff = datetime.now(timezone.utc).timestamp() - days * 86400
    out, meta = [], {}
    for fp in sorted(glob.glob(f"{LOG_DIR}/host-metrics.jsonl*")):
        with open(fp) as f:
            for line in f:
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if r.get("type") == "meta":
                    meta = r
                elif r.get("ts", 0) >= cutoff:
                    out.append(r)
    return out, meta

def dig(rec, path):
    for k in path.split("."):
        rec = rec.get(k) if isinstance(rec, dict) else None
    return rec

# ── what was using the memory and the GPU, per hour ──────────────────────────
# Memory: at each hour's peak sample, the router's ledger in that sample says
# which models were loaded (ready, starting or stopping) and which media jobs
# held memory (granted leases). Their sizes (conf BASE_GB, lease GB) colour that
# much of the bar, scaled down if they add up to more than was measured; the
# rest is "other" (macOS, file cache, conversation memory, other programs).
# Retired models and the retired image service's leases are not shown (2026-12-22):
# in samples from before their removal their memory and GPU time count as "other".
# GPU: each sample's busy % is shared equally among what was running at that
# moment: chat requests per model (usage.jsonl, admitted to finished) and media
# jobs (their logs, running to done). Nothing running counts as "other"
# (a model loading, the system). Keys match the Usage tab's model keys.
OTHER = "other"
LEASE_KEYS = {"video": "media-video", "3d": "media-3d", "comfy": "media-comfy", "studio": "media-studio"}
KEY_PROVIDER, KEY_BASE_GB = {}, {}
for _p in glob.glob(os.path.join(os.path.dirname(os.path.abspath(__file__)), "model-config", "*.conf")):
    _t = open(_p).read()
    _pr = _re.search(r'(?m)^PROVIDER="?([^"\n]+)"?', _t)
    _b = _re.search(r'(?m)^BASE_GB="?([0-9.]+)"?', _t)
    _k = os.path.basename(_p)[:-5]
    if _pr:
        KEY_PROVIDER[_k] = _pr.group(1)
        KEY_BASE_GB[_k] = float(_b.group(1)) if _b else 0.0

def host_parts(by_hour):
    # chat requests and media jobs as (start, end, key) intervals
    spans = []
    for r in done_records:
        rs, dur = safe_float(r, "request_start"), safe_float(r, "duration_s")
        if rs > 0 and dur > 0:
            w = _wait_of.get((r.get("seq"), rs)) or 0
            spans.append((rs + min(w, dur), rs + dur, record_provider(r)))
    spans.extend(media_spans)
    events = sorted([(a, 1, k) for a, b, k in spans] + [(b, -1, k) for a, b, k in spans])
    active, ei = defaultdict(int), 0
    gpu_sum = defaultdict(lambda: defaultdict(float))
    samples = sorted(((r["ts"], h, r) for h in by_hour for r in by_hour[h]), key=lambda x: x[0])
    for ts, h, r in samples:
        while ei < len(events) and events[ei][0] <= ts:
            active[events[ei][2]] += events[ei][1]
            ei += 1
        busy = dig(r, "gpu.device")
        if not isinstance(busy, (int, float)) or busy <= 0:
            continue
        now = [k for k, n in active.items() if n > 0]
        for k in (now or [OTHER]):
            gpu_sum[h][k] += busy / max(1, len(now))
    mem_parts, gpu_parts = [], []
    for h in sorted(by_hour):
        rs = by_hour[h]
        gpu_parts.append({k: round(v / len(rs), 1) for k, v in gpu_sum[h].items() if v / len(rs) >= 0.05})
        peak = max(rs, key=lambda x: dig(x, "mem.used") or 0)
        used = cap("mem.used", dig(peak, "mem.used") or 0)
        comp = defaultdict(float)
        rt = peak.get("router") or {}
        for k, st in (rt.get("models") or {}).items():
            if st in ("ready", "starting", "stopping") and k in KEY_PROVIDER:
                comp[KEY_PROVIDER[k]] += KEY_BASE_GB.get(k, 0)
        for l in rt.get("leases") or []:
            if l.get("status") == "granted":
                comp[LEASE_KEYS.get(l.get("name"), OTHER)] += float(l.get("gb") or 0)
        total = sum(comp.values())
        scale = min(1.0, used / total) if total else 0
        parts = {k: round(v * scale, 1) for k, v in comp.items() if v * scale >= 0.05}
        rest = round(used - sum(parts.values()), 1)
        if rest >= 0.05:
            parts[OTHER] = round(parts.get(OTHER, 0) + rest, 1)
        mem_parts.append(parts)
    return {"memParts": mem_parts, "gpuParts": gpu_parts}

host_samples, host_meta = load_host_samples(7)
if host_samples:
    by_hour = defaultdict(list)
    for r in host_samples:
        by_hour[datetime.fromtimestamp(r["ts"], tz=timezone.utc).strftime("%Y-%m-%d %H:00")].append(r)
    def series(path, fn):
        vals = []
        for h in sorted(by_hour):
            xs = [cap(path, x) for x in (dig(r, path) for r in by_hour[h]) if isinstance(x, (int, float))]
            vals.append(round(fn(xs), 1) if xs else 0)
        return vals
    busy_cpu = lambda rs: [100 - r["cpu"]["idle"] for r in rs if "idle" in r.get("cpu", {})]
    cpu_hour = []
    for h in sorted(by_hour):
        xs = busy_cpu(by_hour[h])
        cpu_hour.append(round(sum(xs) / len(xs), 1) if xs else 0)
    ram = host_meta.get("ram_gb") or 0
    # "used" (anonymous + wired + compressor, from one vm_stat call) can read a little above the
    # physical RAM while macOS is swapping hard: the counters move while vm_stat reads them (one
    # sample of 2,402 on 2026-12-22 read 130.3 GB, at pressure 4, its pages adding up to 135 of 128).
    # Memory in use can't pass the RAM, so readings are capped there (the chart's top is the RAM).
    cap = lambda path, x: min(x, ram) if ram and path.startswith("mem.used") else x
    allv = lambda path: [cap(path, x) for x in (dig(r, path) for r in host_samples) if isinstance(x, (int, float))]
    data["host"] = {
        "chip": host_meta.get("chip", ""), "ramGb": ram,
        "samples": len(host_samples),
        "since": epoch_to_str(host_samples[0]["ts"]),
        "hours": sorted(by_hour),
        "memUsedPeak": series("mem.used", max), "memUsedAvg": series("mem.used", lambda x: sum(x) / len(x)),
        "gpuAvg": series("gpu.device", lambda x: sum(x) / len(x)), "gpuPeak": series("gpu.device", max),
        "cpuAvg": cpu_hour,
        "reservedPeak": series("router.used_gb", max),
        **host_parts(by_hour),
        "summary": {
            "memUsedP95": round(percentile(allv("mem.used"), 95), 1),
            "memUsedMax": round(max(allv("mem.used") or [0]), 1),
            "gpuAllocMax": round(max(allv("gpu.alloc") or [0]), 1),
            "swapMax": round(max(allv("mem.swap_used") or [0]), 1),
            "reservedMax": round(max(allv("router.used_gb") or [0]), 1),
            "budget": next((r["router"]["budget_gb"] for r in reversed(host_samples)
                            if r.get("router", {}).get("budget_gb")), None),
            "pressureSamples": sum(1 for r in host_samples if r["mem"].get("pressure", 1) > 1),
            "swapoutSamples": sum(1 for r in host_samples if r["mem"].get("swapout_s", 0) > 0),
            "throttledSamples": sum(1 for r in host_samples
                                    if (r.get("therm") or {}).get("cpu_speed_limit", 100) < 100),
            "busyPct": round(100 * sum(1 for r in host_samples if (r.get("router") or {}).get("active"))
                             / len(host_samples), 1),
        },
    }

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
