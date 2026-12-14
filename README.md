# ai-monitor

A realtime dashboard for local AI on one machine: GPU, CPU, RAM, power,
temperatures, loaded Ollama models and per-request token speed.

```
Open WebUI / Home Assistant / ollama CLI
              |
              v
   127.0.0.1:11434  ai-monitor proxy  --records tokens, tok/s, TTFT-->  dashboard :8090
              |
              v
   127.0.0.1:11435  Ollama
```

## Install (as root)

```bash
tar xzf ai-monitor.tar.gz
cd ai-monitor
sudo bash install.sh              # dashboard + proxy (recommended)
# or: sudo bash install.sh --no-proxy   (no port change, no per-request stats)
```

Then open **http://127.0.0.1:8090** in your browser, bookmark it, drag the
window to the second monitor and press F11 (or Chrome menu -> Cast, save and
share -> Install page as app, so the window remembers its position).

Installed size is about 40 MB in `/opt/ai-monitor`.

## What it reads

| Data | Source |
|---|---|
| GPU load, VRAM, power, temp, fan, clocks, PCIe link, GPU processes | NVIDIA NVML (`nvidia-ml-py`), falls back to `nvidia-smi` |
| CPU load per thread, frequency, load average | `/proc/stat`, `/sys/devices/system/cpu` |
| RAM and swap | `/proc/meminfo` |
| CPU package power | Intel RAPL `/sys/class/powercap/intel-rapl:0` (needs root) |
| Temperatures | `/sys/class/hwmon`: coretemp, spd5118 (DDR5), nvme, network card |
| Loaded models, GPU/CPU split, unload timer | Ollama `/api/ps` |
| Per-request tokens, tok/s, prompt speed, TTFT, client | the proxy reads Ollama's final stats from each response |

Total power = GPU + CPU package. It does not include the PSU, drives and fans.
OpenAI-style `/v1/...` requests have no timing stats from Ollama, so their
tok/s is measured by the proxy and marked with `*`.

## Context monitor

For each chat request the proxy reads Ollama's token counts and compares
prompt + answer with the context window (`num_ctx` sent by Open WebUI / Home
Assistant, or the loaded model's window).

- **Context card**: one row per conversation, recognised by its first user
  message, with fill level: ok, filling up (75%), near the limit (90%),
  truncated. Open WebUI background tasks (titles, tags) are left out.
- **Ctx column** in Recent requests.
- **Overflow warning** in the header when a request was cut or rejected in the
  last 15 minutes. Sources: Ollama errors ("input length exceeds the context
  length"), done_reason "length" at a full window, and `truncated = 1` lines
  in `journalctl -u ollama` (set `AIMON_JOURNAL=0` to stop reading the log).

## Buttons

| Button | What it does |
|---|---|
| Free VRAM | Unloads every loaded model (same as `ollama stop <model>`). Ollama keeps running; the next request reloads its model. |
| Unload (per model) | Unloads only that model. |
| Pause AI / Resume AI | `systemctl stop/start ollama`. Nothing can load a model while paused, which is what you want before gaming. |

The buttons only accept requests from the dashboard page itself (custom header +
origin check), so other websites open in your browser cannot trigger them.
Set `AIMON_CONTROLS=0` to hide and disable them.

## Settings

Edit `/etc/ai-monitor.env`, then `sudo systemctl restart ai-monitor`.

| Variable | Default | Meaning |
|---|---|---|
| `AIMON_PROXY` | `1` | `0` turns the proxy off |
| `AIMON_PROXY_HOST` | `127.0.0.1` | set `0.0.0.0` when Home Assistant on another box must reach Ollama (and open the firewall only for that IP) |
| `AIMON_DASH_PORT` | `8090` | dashboard port |
| `AIMON_HISTORY_SECONDS` | `900` | chart history (in memory only) |
| `AIMON_CLIENTS` | `192.168.1.120=Home Assistant` | label requests by source IP |
| `AIMON_CONTROLS` | `1` | `0` disables the Free VRAM / Unload / Pause AI buttons |
| `AIMON_JOURNAL` | `1` | `0` stops reading Ollama's log for truncation lines |
| `AIMON_OLLAMA_UNIT` | `ollama` | systemd unit that Pause/Resume controls |

## Useful commands

```bash
systemctl status ai-monitor
journalctl -u ai-monitor -f
curl -s http://127.0.0.1:8090/api/state | python3 -m json.tool | less
```

## Uninstall

```bash
sudo bash uninstall.sh   # removes everything and puts Ollama back on 11434
```
