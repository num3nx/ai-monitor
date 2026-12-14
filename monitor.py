#!/usr/bin/env python3
"""
ai-monitor - realtime local AI dashboard + Ollama metrics proxy.

 * Dashboard:  http://127.0.0.1:8090        (live page, Server-Sent Events, 1 s updates)
 * Proxy:      127.0.0.1:11434 -> Ollama on 127.0.0.1:11435
               Every request passes through unchanged; generate/chat/embed stats are recorded.

Data sources: NVIDIA NVML (GPU), /proc (CPU, RAM), Intel RAPL (CPU package power),
/sys/class/hwmon (temperatures), Ollama /api/ps (loaded models).

Settings come from environment variables (see /etc/ai-monitor.env).
"""

import asyncio
import collections
import glob
import hashlib
import json
import os
import re
import socket
import subprocess
import time
from pathlib import Path

from aiohttp import ClientSession, ClientTimeout, TCPConnector, web

# ----------------------------------------------------------------------------- config

def env(name, default):
    return os.environ.get(name, default)


UPSTREAM = env("AIMON_UPSTREAM", "http://127.0.0.1:11435").rstrip("/")
PROXY_ENABLED = env("AIMON_PROXY", "1") == "1"
PROXY_HOST = env("AIMON_PROXY_HOST", "127.0.0.1")
PROXY_PORT = int(env("AIMON_PROXY_PORT", "11434"))
DASH_HOST = env("AIMON_DASH_HOST", "127.0.0.1")
DASH_PORT = int(env("AIMON_DASH_PORT", "8090"))
HISTORY_SECONDS = int(env("AIMON_HISTORY_SECONDS", "900"))
STATIC_DIR = Path(env("AIMON_STATIC", str(Path(__file__).with_name("static"))))
OLLAMA_UNIT = env("AIMON_OLLAMA_UNIT", "ollama")
JOURNAL_WATCH = env("AIMON_JOURNAL", "1") == "1"
CONTROLS_ENABLED = env("AIMON_CONTROLS", "1") == "1"
# "ip=Name,ip=Name" - label requests by source address (e.g. the Home Assistant box)
CLIENT_MAP = {
    k.strip(): v.strip()
    for k, v in (p.split("=", 1) for p in env("AIMON_CLIENTS", "192.168.1.120=Home Assistant").split(",") if "=" in p)
}

HOP_HEADERS = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te",
               "trailers", "transfer-encoding", "upgrade", "host", "content-length"}
TRACKED_PATHS = ("/api/generate", "/api/chat", "/api/embed", "/api/embeddings",
                 "/v1/chat/completions", "/v1/completions", "/v1/embeddings")

# ----------------------------------------------------------------------------- helpers

def read_text(path, default=None):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def read_int(path, default=None):
    v = read_text(path)
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def r1(x):
    return None if x is None else round(x, 1)


# ----------------------------------------------------------------------------- GPU

try:
    import pynvml  # provided by the nvidia-ml-py package
    pynvml.nvmlInit()
    NVML = True
except Exception:  # noqa: BLE001
    NVML = False


def _s(v):
    return v.decode() if isinstance(v, bytes) else v


def _try(fn, *a, default=None):
    try:
        return fn(*a)
    except Exception:  # noqa: BLE001
        return default


def proc_name(pid):
    return read_text(f"/proc/{pid}/comm", str(pid))


# comm (process name, max 15 chars) prefix -> (friendly name, category)
KNOWN_PROCS = [
    ("ollama", "Ollama (AI models)", "ai"), ("llama-server", "Ollama (AI models)", "ai"),
    ("ollama_llama_se", "Ollama (AI models)", "ai"), ("comfyui", "ComfyUI (images)", "ai"),
    ("kwin_wayland", "KDE window manager", "desktop"), ("kwin_x11", "KDE window manager", "desktop"),
    ("plasmashell", "KDE desktop and panel", "desktop"), ("plasma-keyboard", "KDE on-screen keyboard", "desktop"),
    ("Xwayland", "XWayland (X11 apps)", "desktop"), ("Xorg", "X server", "desktop"),
    ("xdg-desktop-por", "Desktop portal", "desktop"), ("ksmserver", "KDE session", "desktop"),
    ("krunner", "KDE search", "desktop"), ("kded", "KDE services", "desktop"),
    ("systemsettings", "KDE System Settings", "app"), ("spectacle", "Spectacle (screenshots)", "app"),
    ("dolphin", "Dolphin (files)", "app"), ("konsole", "Konsole", "app"), ("kate", "Kate", "app"),
    ("chrome", "Google Chrome", "browser"), ("chromium", "Chromium", "browser"),
    ("firefox", "Firefox", "browser"), ("Isolated Web Co", "Firefox", "browser"), ("brave", "Brave", "browser"),
    ("code", "VS Code", "app"), ("electron", "Electron app", "app"), ("discord", "Discord", "app"),
    ("Discord", "Discord", "app"), ("obs", "OBS Studio", "app"), ("mpv", "mpv (video)", "app"),
    ("vlc", "VLC (video)", "app"),
    ("steamwebhelper", "Steam", "game"), ("steam", "Steam", "game"), ("gamescope", "Gamescope", "game"),
    ("recoil-main", "Beyond All Reason (engine)", "game"), ("spring", "Beyond All Reason (engine)", "game"),
    ("beyond-all-reas", "Beyond All Reason", "game"), ("lutris", "Lutris", "game"),
    ("heroic", "Heroic launcher", "game"),
]


def friendly_proc(pid, comm):
    cmd = (read_text(f"/proc/{pid}/cmdline", "") or "").split("\0")
    exe = os.path.basename(cmd[0]) if cmd and cmd[0] else comm
    # Wine / Proton games: name them after the .exe they run
    for arg in cmd:
        a = arg.replace("\\", "/")
        if a.lower().endswith(".exe"):
            name = os.path.basename(a)[:-4]
            if name.lower() not in ("wine", "wine64", "wineserver", "explorer", "services", "winedevice", "steam"):
                return f"{name} (game)", "game"
    for prefix, label, cat in KNOWN_PROCS:
        if comm.startswith(prefix) or exe.startswith(prefix):
            return label, cat
    if comm.startswith("python") and len(cmd) > 1:
        script = next((os.path.basename(a) for a in cmd[1:] if a.endswith(".py")), None)
        return (f"Python: {script}" if script else "Python"), "app"
    return comm, "app"


def group_procs(procs):
    """{pid: bytes} -> list of {label, cat, mem, count, names} merged by friendly name."""
    groups = {}
    for pid, used in procs.items():
        comm = proc_name(pid)
        label, cat = friendly_proc(pid, comm)
        g = groups.setdefault(label, {"label": label, "cat": cat, "mem": 0, "count": 0, "names": set()})
        g["mem"] += used or 0
        g["count"] += 1
        g["names"].add(comm)
    out = sorted(groups.values(), key=lambda x: -x["mem"])
    for g in out:
        g["names"] = sorted(g["names"])
    return out


def read_gpus_nvml():
    gpus = []
    for i in range(pynvml.nvmlDeviceGetCount()):
        h = pynvml.nvmlDeviceGetHandleByIndex(i)
        util = _try(pynvml.nvmlDeviceGetUtilizationRates, h)
        mem = _try(pynvml.nvmlDeviceGetMemoryInfo, h)
        procs = {}
        for getter in ("nvmlDeviceGetComputeRunningProcesses", "nvmlDeviceGetGraphicsRunningProcesses"):
            for p in _try(getattr(pynvml, getter), h, default=[]) or []:
                used = getattr(p, "usedGpuMemory", None) or 0
                procs[p.pid] = max(procs.get(p.pid, 0), used)
        gpus.append({
            "index": i,
            "name": _s(_try(pynvml.nvmlDeviceGetName, h, default="GPU")),
            "util": getattr(util, "gpu", None),
            "mem_util": getattr(util, "memory", None),
            "vram_used": getattr(mem, "used", 0),
            "vram_total": getattr(mem, "total", 0),
            "power_w": r1((_try(pynvml.nvmlDeviceGetPowerUsage, h, default=0) or 0) / 1000),
            "power_limit_w": r1((_try(pynvml.nvmlDeviceGetEnforcedPowerLimit, h, default=0) or 0) / 1000),
            "temp": _try(pynvml.nvmlDeviceGetTemperature, h, pynvml.NVML_TEMPERATURE_GPU),
            "fan": _try(pynvml.nvmlDeviceGetFanSpeed, h),
            "sm_mhz": _try(pynvml.nvmlDeviceGetClockInfo, h, pynvml.NVML_CLOCK_SM),
            "mem_mhz": _try(pynvml.nvmlDeviceGetClockInfo, h, pynvml.NVML_CLOCK_MEM),
            "pcie_gen": _try(pynvml.nvmlDeviceGetCurrPcieLinkGeneration, h),
            "pcie_width": _try(pynvml.nvmlDeviceGetCurrPcieLinkWidth, h),
            "procs": group_procs(procs),
        })
    return gpus


def read_gpus_smi():
    """Fallback when NVML python bindings are missing."""
    q = "index,name,utilization.gpu,memory.used,memory.total,power.draw,power.limit,temperature.gpu,fan.speed,clocks.sm,clocks.mem"
    try:
        out = subprocess.run(["nvidia-smi", f"--query-gpu={q}", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=5).stdout
    except Exception:  # noqa: BLE001
        return []
    gpus = []
    for line in out.strip().splitlines():
        f = [x.strip() for x in line.split(",")]
        num = lambda x: None if x in ("", "[N/A]", "N/A") else float(x)  # noqa: E731
        gpus.append({
            "index": int(f[0]), "name": f[1], "util": num(f[2]), "mem_util": None,
            "vram_used": (num(f[3]) or 0) * 1048576, "vram_total": (num(f[4]) or 0) * 1048576,
            "power_w": num(f[5]), "power_limit_w": num(f[6]), "temp": num(f[7]), "fan": num(f[8]),
            "sm_mhz": num(f[9]), "mem_mhz": num(f[10]), "pcie_gen": None, "pcie_width": None, "procs": [],
        })
    return gpus


def read_gpus():
    if NVML:
        try:
            return read_gpus_nvml()
        except Exception:  # noqa: BLE001
            pass
    return read_gpus_smi()


# ----------------------------------------------------------------------------- CPU / RAM

class CpuSampler:
    def __init__(self):
        self.prev = None

    @staticmethod
    def _read():
        rows = {}
        with open("/proc/stat") as f:
            for line in f:
                if not line.startswith("cpu"):
                    break
                p = line.split()
                vals = list(map(int, p[1:9]))
                idle = vals[3] + vals[4]
                rows[p[0]] = (sum(vals), idle)
        return rows

    def sample(self):
        cur = self._read()
        res = {"util": None, "per_core": []}
        if self.prev:
            def pct(k):
                t0, i0 = self.prev.get(k, (0, 0))
                t1, i1 = cur[k]
                dt = t1 - t0
                return round(100 * (1 - (i1 - i0) / dt), 1) if dt > 0 else 0.0
            res["util"] = pct("cpu")
            cores = sorted((k for k in cur if k != "cpu"), key=lambda k: int(k[3:]))
            res["per_core"] = [pct(k) for k in cores]
        self.prev = cur
        freqs = [read_int(p) for p in glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq")]
        freqs = [f for f in freqs if f]
        res["freq_mhz"] = round(sum(freqs) / len(freqs) / 1000) if freqs else None
        res["freq_max_mhz"] = round(max(freqs) / 1000) if freqs else None
        res["threads"] = os.cpu_count()
        res["load_avg"] = [round(x, 2) for x in os.getloadavg()]
        return res


def read_mem():
    info = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, v = line.split(":", 1)
            info[k] = int(v.split()[0]) * 1024
    total, avail = info.get("MemTotal", 0), info.get("MemAvailable", 0)
    st, sf = info.get("SwapTotal", 0), info.get("SwapFree", 0)
    return {"total": total, "used": total - avail, "available": avail,
            "cached": info.get("Cached", 0), "swap_total": st, "swap_used": st - sf}


class RaplSampler:
    """CPU package power from Intel RAPL energy counters (needs root)."""

    def __init__(self):
        self.path = None
        for d in sorted(glob.glob("/sys/class/powercap/intel-rapl:[0-9]")):
            if read_text(f"{d}/name", "").startswith("package"):
                self.path = d
                break
        self.max_range = read_int(f"{self.path}/max_energy_range_uj", 0) if self.path else 0
        self.prev = None

    def sample(self):
        if not self.path:
            return None
        e = read_int(f"{self.path}/energy_uj")
        if e is None:
            return None
        now = time.monotonic()
        watts = None
        if self.prev:
            e0, t0 = self.prev
            de = e - e0
            if de < 0:
                de += self.max_range
            dt = now - t0
            if dt > 0:
                watts = round(de / 1e6 / dt, 1)
        self.prev = (e, now)
        return watts


# ----------------------------------------------------------------------------- temperatures

def read_temps():
    """Return a list of {id,label,group,value,warn,hot}."""
    out = []
    core_vals = []
    for d in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        name = read_text(f"{d}/name", "")
        dev = os.path.basename(os.path.realpath(f"{d}/device")) if os.path.exists(f"{d}/device") else ""
        for inp in sorted(glob.glob(f"{d}/temp*_input")):
            base = inp[:-len("_input")]
            raw = read_int(inp)
            if raw is None:
                continue
            val = round(raw / 1000, 1)
            label = read_text(f"{base}_label", "")
            high = read_int(f"{base}_max")
            crit = read_int(f"{base}_crit")
            high = high / 1000 if high and high < 200000 else None
            crit = crit / 1000 if crit and crit < 200000 else None
            if name == "coretemp":
                if label.startswith("Package"):
                    out.append({"id": "cpu_pkg", "label": "CPU package", "group": "cpu", "value": val,
                                "warn": (high or 80) - 10, "hot": high or 80})
                elif label.startswith("Core"):
                    core_vals.append(val)
            elif name == "spd5118":
                n = sum(1 for t in out if t["group"] == "ram") + 1
                out.append({"id": f"ram{n}", "label": f"RAM stick {n}", "group": "ram", "value": val,
                            "warn": (high or 55) - 10, "hot": high or 55, "dev": dev})
            elif name == "nvme" and (label in ("Composite", "") or label is None):
                n = sum(1 for t in out if t["group"] == "nvme") + 1
                out.append({"id": f"nvme{n}", "label": "NVMe" if n == 1 else f"NVMe {n}", "group": "nvme",
                            "value": val, "warn": (high or 70) - 10, "hot": high or 70})
            elif name.startswith("r8169") or name.startswith("igc") or name.startswith("e1000"):
                out.append({"id": "nic", "label": "Network card", "group": "other", "value": val,
                            "warn": 80, "hot": 100})
    if core_vals:
        out.append({"id": "cpu_core_max", "label": "CPU hottest core", "group": "cpu",
                    "value": max(core_vals), "warn": 80, "hot": 90})
    order = {"cpu_pkg": 0, "cpu_core_max": 1}
    groups = {"cpu": 1, "ram": 2, "nvme": 3, "other": 4}
    out.sort(key=lambda t: (groups.get(t["group"], 5), order.get(t["id"], 9), t["id"]))
    return out


# ----------------------------------------------------------------------------- state

class State:
    def __init__(self):
        self.history = collections.deque(maxlen=HISTORY_SECONDS)
        self.requests = collections.deque(maxlen=50)
        self.active = {}
        self.maxes = {}
        self.snapshot = {}
        self.ollama = {"online": False, "version": None, "models": []}
        self.listeners = set()
        self.req_seq = 0
        self.started = time.time()
        self.convs = collections.OrderedDict()   # conversation key -> summary
        self.truncations = collections.deque(maxlen=200)  # timestamps of context truncations


STATE = State()


def identify_client(request):
    peer = request.remote or ""
    if peer in CLIENT_MAP:
        return CLIENT_MAP[peer]
    ua = request.headers.get("User-Agent", "")
    u = ua.lower()
    if u.startswith("ollama/"):
        return "Ollama CLI"
    if "ollama-python" in u:
        return "Python (ollama lib)"
    if "aiohttp" in u:
        return "Open WebUI"
    if "python-urllib" in u:
        return "Script"
    if u.startswith("curl"):
        return "curl"
    if "mozilla" in u:
        return "Browser"
    return (ua.split("/")[0] or peer)[:24] or "unknown"


# ----------------------------------------------------------------------------- proxy

def _text(content):
    """Message content can be a string or a list of parts (OpenAI style)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(p.get("text", "") for p in content if isinstance(p, dict))
    return ""


def describe_request(path, body):
    """Pull model, requested context size and a conversation identity out of a request body."""
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    opts = data.get("options") or {}
    num_ctx = opts.get("num_ctx") or data.get("num_ctx")
    first = ""
    if isinstance(data.get("messages"), list):
        users = [m for m in data["messages"] if isinstance(m, dict) and m.get("role") == "user"]
        first = _text(users[0].get("content")) if users else ""
    elif isinstance(data.get("prompt"), str):
        first = data["prompt"]
    first = " ".join(first.split())
    # Open WebUI background jobs (titles, tags, follow-ups, queries) are not real conversations
    is_task = first.startswith("### Task") or first.startswith("### Task:") or "### Task:" in first[:200]
    return {
        "model": data.get("model"),
        "num_ctx": int(num_ctx) if isinstance(num_ctx, (int, float, str)) and str(num_ctx).isdigit() else None,
        "snippet": first[:80],
        "first_hash": hashlib.sha1(first[:2000].encode()).hexdigest()[:10] if first else None,
        "is_task": is_task,
    }


class StatParser:
    """Watches a response stream and extracts Ollama / OpenAI timing stats."""

    def __init__(self, path, started):
        self.native = path.startswith("/api/")
        self.started = started
        self.buf = b""
        self.final = None
        self.first_token_at = None
        self.chunks = 0
        self.usage = None
        self.error = None

    def feed(self, chunk):
        self.buf += chunk
        if b"\n" not in self.buf:
            if len(self.buf) > 8_000_000:  # never hold huge bodies
                self.buf = self.buf[-1_000_000:]
            return
        *lines, self.buf = self.buf.split(b"\n")
        for line in lines:
            self._line(line.strip())

    def _line(self, line):
        if not line:
            return
        if line.startswith(b"data:"):
            line = line[5:].strip()
            if line == b"[DONE]":
                return
        if not line.startswith(b"{"):
            return
        try:
            obj = json.loads(line)
        except ValueError:
            return
        self._obj(obj)

    def _obj(self, obj):
        has_text = False
        if isinstance(obj.get("error"), (str, dict)):
            err = obj["error"]
            self.error = (err.get("message") if isinstance(err, dict) else err) or "error"
        if self.native:
            msg = obj.get("message") or {}
            has_text = bool(obj.get("response") or msg.get("content") or msg.get("thinking") or obj.get("thinking"))
            if obj.get("done") or "prompt_eval_count" in obj or "embeddings" in obj:
                self.final = obj
        else:
            for ch in obj.get("choices") or []:
                d = ch.get("delta") or ch.get("message") or {}
                if d.get("content") or d.get("reasoning_content") or d.get("reasoning") or ch.get("text"):
                    has_text = True
            if obj.get("usage"):
                self.usage = obj["usage"]
        if has_text:
            self.chunks += 1
            if self.first_token_at is None:
                self.first_token_at = time.monotonic()

    def finish(self):
        tail = self.buf.strip()
        if tail:
            self._line(tail)
        self.buf = b""


def build_record(info, parser, status):
    now = time.monotonic()
    rec = {
        "id": info["id"], "t": time.time(), "client": info["client"], "model": info["model"],
        "endpoint": info["path"], "status": status, "kind": info["kind"],
        "prompt_tokens": None, "gen_tokens": None, "prefill_tps": None, "decode_tps": None,
        "ttft": None, "total_s": round(now - info["mono"], 2), "approx": False,
    }
    f = parser.final
    if f:
        ns = 1e9
        pe_n, pe_d = f.get("prompt_eval_count"), (f.get("prompt_eval_duration") or 0) / ns
        ev_n, ev_d = f.get("eval_count"), (f.get("eval_duration") or 0) / ns
        load = (f.get("load_duration") or 0) / ns
        rec.update({
            "model": f.get("model") or rec["model"],
            "prompt_tokens": pe_n, "gen_tokens": ev_n,
            "prefill_tps": r1(pe_n / pe_d) if pe_n and pe_d else None,
            "decode_tps": r1(ev_n / ev_d) if ev_n and ev_d else None,
            "ttft": round(load + pe_d, 2) if (load or pe_d) else None,
            "load_s": round(load, 2) if load else None,
        })
        if f.get("total_duration"):
            rec["total_s"] = round(f["total_duration"] / ns, 2)
    elif not parser.native:
        u = parser.usage or {}
        gen = u.get("completion_tokens") or (parser.chunks or None)
        rec.update({"prompt_tokens": u.get("prompt_tokens"), "gen_tokens": gen, "approx": True})
        if parser.first_token_at:
            rec["ttft"] = round(parser.first_token_at - info["mono"], 2)
            gen_time = now - parser.first_token_at
            if gen and gen_time > 0.05:
                rec["decode_tps"] = r1(gen / gen_time)
    add_context(rec, info, parser)
    return rec


def model_ctx(name):
    for m in STATE.ollama.get("models", []):
        if m.get("name") == name and m.get("ctx"):
            return m["ctx"]
    return None


def add_context(rec, info, parser):
    """Context fill: prompt + generated tokens against the context window used for the request."""
    f = parser.final or {}
    limit = info.get("num_ctx") or model_ctx(rec["model"])
    used = None
    if rec["prompt_tokens"] is not None:
        used = (rec["prompt_tokens"] or 0) + (rec["gen_tokens"] or 0)
    err = parser.error
    reason = f.get("done_reason")
    truncated = False
    if err and re.search(r"context|exceed|too long|num_ctx|truncat", err, re.I):
        truncated = True
    if used and limit and used >= 0.98 * limit:
        truncated = truncated or reason == "length" or used >= limit
    rec.update({
        "ctx_limit": limit, "ctx_used": used,
        "ctx_pct": round(100 * used / limit, 1) if used and limit else None,
        "done_reason": reason, "error": (err or "")[:200] or None, "truncated": truncated,
        "conv": info.get("conv"),
    })


def update_conversation(rec, info):
    key = info.get("conv")
    if not key or rec["kind"] != "chat":
        return
    c = STATE.convs.pop(key, None) or {"key": key, "client": rec["client"], "model": rec["model"],
                                       "snippet": info.get("snippet") or "(no text)", "turns": 0,
                                       "first_t": rec["t"], "truncated": 0, "peak_pct": 0}
    c["turns"] += 1
    c["last_t"] = rec["t"]
    c["model"] = rec["model"] or c["model"]
    for k in ("ctx_used", "ctx_limit", "ctx_pct", "status", "error"):
        c[k] = rec.get(k)
    c["peak_pct"] = max(c["peak_pct"], rec.get("ctx_pct") or 0)
    if rec.get("truncated"):
        c["truncated"] += 1
    STATE.convs[key] = c
    while len(STATE.convs) > 40:
        STATE.convs.popitem(last=False)


def mark_truncated(n_tokens):
    """Called from the journal watcher when Ollama's runner reports 'truncated = 1'."""
    now = time.time()
    for rec in list(STATE.requests)[:5]:
        if rec["kind"] == "chat" and now - rec["t"] < 5:
            if rec.get("truncated"):
                return  # already counted from the response itself
            STATE.truncations.append(now)
            rec["truncated"] = True
            if n_tokens and not rec.get("ctx_used"):
                rec["ctx_used"] = n_tokens
            key = rec.get("conv")
            if key and key in STATE.convs:
                STATE.convs[key]["truncated"] += 1
            return
    # request still running: remember on the active entry (counted when it finishes)
    for a in STATE.active.values():
        if a["info"]["kind"] == "chat":
            a["info"]["truncated_live"] = True
            return
    STATE.truncations.append(now)


JOURNAL_RE = re.compile(r"n_tokens\s*=\s*(\d+),\s*truncated\s*=\s*(\d)")


async def journal_watcher():
    """Follow Ollama's log for llama-server 'truncated = 1' lines (context overflow)."""
    if not JOURNAL_WATCH:
        return
    while True:
        try:
            p = await asyncio.create_subprocess_exec(
                "journalctl", "-u", OLLAMA_UNIT, "-f", "-n", "0", "-o", "cat",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            async for line in p.stdout:
                m = JOURNAL_RE.search(line.decode(errors="replace"))
                if m and m.group(2) == "1":
                    mark_truncated(int(m.group(1)))
            await p.wait()
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(10)


async def proxy_handler(request):
    session = request.app["session"]
    path = request.rel_url.path
    url = UPSTREAM + str(request.rel_url)
    body = await request.read()
    headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP_HEADERS}

    tracked = request.method == "POST" and path.startswith(TRACKED_PATHS)
    info = None
    if tracked:
        d = describe_request(path, body)
        STATE.req_seq += 1
        kind = "embed" if "embed" in path else "chat"
        client = identify_client(request)
        if d["is_task"] and client == "Open WebUI":
            client = "Open WebUI (task)"
        conv = None
        if kind == "chat" and d["first_hash"] and not d["is_task"]:
            conv = hashlib.sha1(f"{client}|{d['model']}|{d['first_hash']}".encode()).hexdigest()[:12]
        info = {"id": STATE.req_seq, "client": client, "model": d["model"], "path": path,
                "kind": kind, "mono": time.monotonic(), "t": time.time(),
                "num_ctx": d["num_ctx"], "snippet": d["snippet"], "conv": conv}
        parser = StatParser(path, info["mono"])
        STATE.active[info["id"]] = {"info": info, "parser": parser}

    status = 502
    try:
        async with session.request(request.method, url, data=body or None, headers=headers,
                                   allow_redirects=False) as up:
            status = up.status
            resp = web.StreamResponse(status=up.status, reason=up.reason)
            for k, v in up.headers.items():
                if k.lower() not in HOP_HEADERS:
                    resp.headers[k] = v
            encoded = "content-encoding" in {k.lower() for k in up.headers}
            await resp.prepare(request)
            async for chunk in up.content.iter_any():
                if info and not encoded:
                    parser.feed(chunk)
                await resp.write(chunk)
            await resp.write_eof()
            return resp
    except (ConnectionResetError, asyncio.CancelledError):
        status = 499  # client went away
        raise
    except Exception as e:  # noqa: BLE001
        status = 502
        return web.json_response({"error": f"ai-monitor proxy: upstream Ollama unreachable ({e})"}, status=502)
    finally:
        if info:
            parser.finish()
            STATE.active.pop(info["id"], None)
            rec = build_record(info, parser, status)
            if info.get("truncated_live"):
                rec["truncated"] = True
            if rec["truncated"]:
                STATE.truncations.append(time.time())
            STATE.requests.appendleft(rec)
            update_conversation(rec, info)


# ----------------------------------------------------------------------------- pollers

async def systemctl(*args):
    try:
        p = await asyncio.create_subprocess_exec("systemctl", *args, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(p.communicate(), timeout=30)
        return p.returncode, out.decode().strip(), err.decode().strip()
    except Exception as e:  # noqa: BLE001
        return 1, "", str(e)


async def ollama_poller(app):
    session = app["session"]
    while True:
        rc, out, _ = await systemctl("is-active", OLLAMA_UNIT)
        STATE.ollama["service"] = out or "unknown"
        try:
            async with session.get(UPSTREAM + "/api/ps", timeout=ClientTimeout(total=3)) as r:
                data = await r.json()
            if not STATE.ollama.get("version"):
                async with session.get(UPSTREAM + "/api/version", timeout=ClientTimeout(total=3)) as r2:
                    STATE.ollama["version"] = (await r2.json()).get("version")
            models = []
            for m in data.get("models", []):
                size, vram = m.get("size") or 0, m.get("size_vram") or 0
                det = m.get("details") or {}
                models.append({
                    "name": m.get("name") or m.get("model"), "size": size, "size_vram": vram,
                    "gpu_pct": round(100 * vram / size) if size else None,
                    "expires_at": m.get("expires_at"), "ctx": m.get("context_length"),
                    "params": det.get("parameter_size"), "quant": det.get("quantization_level"),
                })
            STATE.ollama.update({"online": True, "models": models})
        except Exception:  # noqa: BLE001
            STATE.ollama.update({"online": False, "models": [], "version": None})
        await asyncio.sleep(2)


# ----------------------------------------------------------------------------- controls

def guard(request):
    """Only accept control calls from the dashboard page itself.

    The custom header forces a CORS preflight, which this server never approves,
    so other websites open in the browser cannot trigger these actions."""
    if not CONTROLS_ENABLED:
        raise web.HTTPForbidden(text="controls disabled (AIMON_CONTROLS=0)")
    if request.headers.get("X-AIMON") != "1":
        raise web.HTTPForbidden(text="missing X-AIMON header")
    origin = request.headers.get("Origin")
    if origin and origin.split("://", 1)[-1] != request.host:
        raise web.HTTPForbidden(text="cross-origin request refused")


async def unload_model(session, name):
    attempts = (("/api/generate", {"model": name, "keep_alive": 0}),
                ("/api/chat", {"model": name, "messages": [], "keep_alive": 0}),
                ("/api/embed", {"model": name, "input": "", "keep_alive": 0}))
    for path, payload in attempts:
        try:
            async with session.post(UPSTREAM + path, json=payload, timeout=ClientTimeout(total=60)) as r:
                await r.read()
                if r.status < 400:
                    return True
        except Exception:  # noqa: BLE001
            pass
    return False


async def vram_used_now():
    gpus = await asyncio.get_running_loop().run_in_executor(None, read_gpus)
    return sum(g.get("vram_used") or 0 for g in gpus) if gpus else None


async def api_unload(request):
    guard(request)
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001
        data = {}
    session = request.app["session"]
    try:
        async with session.get(UPSTREAM + "/api/ps", timeout=ClientTimeout(total=5)) as r:
            names = [m.get("name") or m.get("model") for m in (await r.json()).get("models", [])]
    except Exception as e:  # noqa: BLE001
        return web.json_response({"ok": False, "error": f"Ollama is not reachable ({e})"}, status=502)
    if data.get("model"):
        names = [n for n in names if n == data["model"]]
    before = await vram_used_now()
    results = {n: await unload_model(session, n) for n in names}
    await asyncio.sleep(1.5)  # give the runners time to exit and release VRAM
    after = await vram_used_now()
    print(f"unload requested: {results}", flush=True)
    return web.json_response({"ok": all(results.values()), "unloaded": results,
                              "vram_before": before, "vram_after": after})


async def api_service(request):
    guard(request)
    action = request.match_info["action"]
    if action not in ("start", "stop"):
        raise web.HTTPNotFound()
    before = await vram_used_now()
    rc, out, err = await systemctl(action, OLLAMA_UNIT)
    await asyncio.sleep(2)
    _, state, _ = await systemctl("is-active", OLLAMA_UNIT)
    STATE.ollama["service"] = state or "unknown"
    print(f"systemctl {action} {OLLAMA_UNIT}: rc={rc} {err}", flush=True)
    return web.json_response({"ok": rc == 0, "service": state, "error": err or None,
                              "vram_before": before, "vram_after": await vram_used_now()},
                             status=200 if rc == 0 else 500)


async def sampler(app):
    cpu, rapl = CpuSampler(), RaplSampler()
    cpu.sample()
    rapl.sample()
    loop = asyncio.get_running_loop()
    while True:
        await asyncio.sleep(1)
        t = time.time()
        gpus = await loop.run_in_executor(None, read_gpus)
        c = cpu.sample()
        mem = read_mem()
        cpu_w = rapl.sample()
        temps = read_temps()
        for g in gpus:
            if g.get("temp") is not None:
                temps.insert(0, {"id": f"gpu{g['index']}", "label": "GPU core" if len(gpus) == 1 else f"GPU {g['index']} core",
                                 "group": "gpu", "value": g["temp"], "warn": 75, "hot": 83})
        for tmp in temps:
            STATE.maxes[tmp["id"]] = max(STATE.maxes.get(tmp["id"], tmp["value"]), tmp["value"])
            tmp["max"] = STATE.maxes[tmp["id"]]

        gpu_w = sum(g.get("power_w") or 0 for g in gpus) if gpus else None
        active = []
        live_tps = 0.0
        for a in list(STATE.active.values()):
            info, p = a["info"], a["parser"]
            el = time.monotonic() - info["mono"]
            gen_el = time.monotonic() - p.first_token_at if p.first_token_at else 0
            tps = r1(p.chunks / gen_el) if gen_el > 0.5 and p.chunks else None
            live_tps += tps or 0
            active.append({"id": info["id"], "client": info["client"], "model": info["model"],
                           "kind": info["kind"], "elapsed": round(el, 1), "tokens": p.chunks,
                           "tps": tps, "phase": "generating" if p.first_token_at else "reading prompt",
                           "ctx_limit": info.get("num_ctx") or model_ctx(info["model"]),
                           "snippet": info.get("snippet"), "truncated": bool(info.get("truncated_live"))})

        def tmp(i):
            return next((x["value"] for x in temps if x["id"] == i), None)

        ram_temps = [x["value"] for x in temps if x["group"] == "ram"]
        sample = {
            "t": round(t, 1),
            "gpu_util": gpus[0]["util"] if gpus else None,
            "vram_used": sum(g["vram_used"] for g in gpus) if gpus else None,
            "gpu_w": r1(gpu_w), "cpu_w": cpu_w,
            "cpu_util": c["util"], "ram_used": mem["used"],
            "t_gpu": tmp("gpu0"), "t_cpu": tmp("cpu_pkg"), "t_nvme": tmp("nvme1"),
            "t_ram": max(ram_temps) if ram_temps else None,
            "tps": r1(live_tps) if active else 0,
        }
        STATE.history.append(sample)
        STATE.snapshot = {
            "t": t, "host": socket.gethostname(), "uptime_s": round(t - STATE.started),
            "gpus": gpus, "cpu": c, "mem": mem,
            "power": {"gpu_w": r1(gpu_w), "cpu_w": cpu_w,
                      "total_w": r1((gpu_w or 0) + (cpu_w or 0)) if (gpu_w is not None or cpu_w is not None) else None,
                      "gpu_limit_w": sum(g.get("power_limit_w") or 0 for g in gpus) if gpus else None},
            "temps": temps, "ollama": STATE.ollama, "active": active,
            "requests": list(STATE.requests)[:15],
            "convs": sorted(STATE.convs.values(), key=lambda c: -c["last_t"])[:6],
            "trunc_15m": sum(1 for x in STATE.truncations if t - x < 900),
            "proxy": {"enabled": PROXY_ENABLED, "listen": f"{PROXY_HOST}:{PROXY_PORT}", "upstream": UPSTREAM},
            "sources": {"nvml": NVML, "rapl": rapl.path is not None},
            "controls": CONTROLS_ENABLED,
            "sample": sample,
        }
        payload = "data: " + json.dumps(STATE.snapshot, separators=(",", ":")) + "\n\n"
        for q in list(STATE.listeners):
            if q.qsize() < 5:
                q.put_nowait(payload)


# ----------------------------------------------------------------------------- dashboard

async def index(request):
    return web.FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


async def api_state(request):
    return web.json_response(STATE.snapshot)


async def api_history(request):
    return web.json_response(list(STATE.history))


async def events(request):
    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache",
                                       "X-Accel-Buffering": "no"})
    await resp.prepare(request)
    q = asyncio.Queue()
    STATE.listeners.add(q)
    try:
        await resp.write(b": connected\n\n")
        while True:
            try:
                msg = await asyncio.wait_for(q.get(), timeout=15)
                await resp.write(msg.encode())
            except asyncio.TimeoutError:
                await resp.write(b": ping\n\n")
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        STATE.listeners.discard(q)
    return resp


# ----------------------------------------------------------------------------- main

async def main():
    session = ClientSession(timeout=ClientTimeout(total=None, sock_connect=10, sock_read=None),
                            connector=TCPConnector(limit=0), auto_decompress=False)

    dash = web.Application()
    dash["session"] = session
    dash.router.add_get("/", index)
    dash.router.add_get("/api/state", api_state)
    dash.router.add_get("/api/history", api_history)
    dash.router.add_get("/events", events)
    dash.router.add_post("/api/unload", api_unload)
    dash.router.add_post("/api/ollama/{action}", api_service)
    dash.router.add_static("/static", STATIC_DIR)

    runners = []
    r = web.AppRunner(dash, access_log=None)
    await r.setup()
    await web.TCPSite(r, DASH_HOST, DASH_PORT).start()
    runners.append(r)
    print(f"dashboard: http://{DASH_HOST}:{DASH_PORT}", flush=True)

    if PROXY_ENABLED:
        proxy = web.Application(client_max_size=1024 ** 3)
        proxy["session"] = session
        proxy.router.add_route("*", "/{tail:.*}", proxy_handler)
        pr = web.AppRunner(proxy, access_log=None)
        await pr.setup()
        await web.TCPSite(pr, PROXY_HOST, PROXY_PORT).start()
        runners.append(pr)
        print(f"proxy: {PROXY_HOST}:{PROXY_PORT} -> {UPSTREAM}", flush=True)
    else:
        print("proxy disabled (AIMON_PROXY=0): per-request stats unavailable", flush=True)

    print(f"NVML: {'yes' if NVML else 'no (nvidia-smi fallback)'}", flush=True)
    tasks = [asyncio.create_task(sampler(dash)), asyncio.create_task(ollama_poller(dash)),
             asyncio.create_task(journal_watcher())]
    try:
        await asyncio.gather(*tasks)
    finally:
        for rr in runners:
            await rr.cleanup()
        await session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
