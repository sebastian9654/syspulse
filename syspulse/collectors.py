"""SysPulse — real-time, non-blocking telemetry collectors.

Every collector is a plain object with a ``sample()`` method returning a
plain dict.  The Qt UI drives them from a background :class:`SamplerThread`
so the event loop never blocks on process enumeration or ``nvidia-smi``.

Zero extra dependencies: only the stdlib + psutil.
"""
from __future__ import annotations

import os
import queue
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from datetime import datetime

import psutil

HISTORY_LEN = 60
LINK_LOG_PATH = os.path.expanduser("~/Desktop/network-link-log.txt")

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def format_bytes(num: float, suffix: str = "B") -> str:
    """Human readable bytes, e.g. 1536 -> '1.5 KB', 1610612736 -> '1.5 GB'."""
    num = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if abs(num) < 1024.0 or unit == "PB":
            if unit == "B":
                return f"{int(num)} B"
            return f"{num:.1f} {unit}"
        num /= 1024.0
    return f"{num:.1f} PB"


def format_rate(bytes_per_sec: float) -> str:
    """Human readable transfer rate, e.g. '12.3 MB/s'."""
    return format_bytes(max(0.0, bytes_per_sec)) + "/s"


def format_freq(mhz: float | None) -> str:
    if mhz is None:
        return "--"
    if mhz >= 1000.0:
        return f"{mhz / 1000.0:.2f} GHz"
    return f"{mhz:.0f} MHz"


def format_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60:02d}s"
    return f"{seconds // 3600}h {(seconds % 3600) // 60:02d}m"


def classify_link_speed(speed_mbps, carrier=None) -> str:
    """Classify a negotiated link speed into a badge colour key.

    Returns one of:
      * ``"green"``  — 2.5 Gb/s and above
      * ``"blue"``   — 1 Gb/s and above
      * ``"orange"`` — anything below 1 Gb/s but still up
      * ``"red"``    — link down (speed missing / -1 / carrier lost)
    """
    if speed_mbps is None:
        return "red"
    try:
        speed = float(speed_mbps)
    except (TypeError, ValueError):
        return "red"
    if speed < 0:
        return "red"
    if carrier is not None and int(carrier) == 0 and speed > 0:
        # sysfs reports a cached speed but the carrier is gone.
        return "red"
    if speed >= 2500:
        return "green"
    if speed >= 1000:
        return "blue"
    if speed <= 0:
        return "red"
    return "orange"


LINK_BADGE_COLORS = {
    "green": "#4ade80",
    "blue": "#60a5fa",
    "orange": "#fb923c",
    "red": "#f87171",
}


# ---------------------------------------------------------------------------
# Ring buffer history for charts
# ---------------------------------------------------------------------------

class RingBuffer:
    """Fixed-capacity history buffer used by every chart."""

    def __init__(self, capacity: int = HISTORY_LEN):
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        self.capacity = capacity
        self._data: deque = deque(maxlen=capacity)

    def append(self, value) -> None:
        self._data.append(value)

    def extend(self, values) -> None:
        for v in values:
            self._data.append(v)

    def values(self) -> list:
        return list(self._data)

    def latest(self):
        return self._data[-1] if self._data else None

    def mean(self) -> float:
        return sum(self._data) / len(self._data) if self._data else 0.0

    def maximum(self):
        return max(self._data) if self._data else None

    def clear(self) -> None:
        self._data.clear()

    def __len__(self) -> int:
        return len(self._data)

    def __iter__(self):
        return iter(self._data)

    def __getitem__(self, idx):
        return self._data[idx]


# ---------------------------------------------------------------------------
# Process table (shared by CPU / RAM tabs)
# ---------------------------------------------------------------------------

class ProcessTable:
    """Maintains a persistent view of all processes with CPU% + RSS."""

    def __init__(self):
        self._cache: dict[int, psutil.Process] = {}
        self._names: dict[int, str] = {}
        self._users: dict[int, str] = {}
        self.rows: list[dict] = []
        self._ticks = 0

    def update(self) -> list[dict]:
        self._ticks += 1
        full_pass = (self._ticks % 10) == 1
        seen: set[int] = set()
        rows: list[dict] = []

        if full_pass:
            it = psutil.process_iter(attrs=["pid", "name", "username"])
        else:
            it = psutil.process_iter()

        for p in it:
            try:
                pid = p.pid
                seen.add(pid)
                proc = self._cache.get(pid)
                if proc is None:
                    proc = psutil.Process(pid)
                    self._cache[pid] = proc
                cpu = proc.cpu_percent(None)
                rss = proc.memory_info().rss
                if full_pass or pid not in self._names:
                    try:
                        self._names[pid] = p.info.get("name") or proc.name()
                        self._users[pid] = p.info.get("username") or ""
                    except Exception:
                        self._names.setdefault(pid, "?")
                        self._users.setdefault(pid, "")
                elif pid not in self._names:
                    try:
                        self._names[pid] = proc.name()
                    except Exception:
                        self._names[pid] = "?"
                rows.append({
                    "pid": pid,
                    "name": self._names.get(pid, "?"),
                    "user": self._users.get(pid, ""),
                    "cpu": cpu,
                    "mem": rss,
                })
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue

        # drop dead processes
        for pid in list(self._cache):
            if pid not in seen:
                self._cache.pop(pid, None)
                self._names.pop(pid, None)
                self._users.pop(pid, None)

        self.rows = rows
        return rows

    def top_by_cpu(self, n: int = 8) -> list[dict]:
        return sorted(self.rows, key=lambda r: r["cpu"], reverse=True)[:n]

    def top_by_memory(self, n: int = 8) -> list[dict]:
        return sorted(self.rows, key=lambda r: r["mem"], reverse=True)[:n]


# ---------------------------------------------------------------------------
# CPU
# ---------------------------------------------------------------------------

class CPUCollector:
    def __init__(self):
        # prime psutil's delta timers
        psutil.cpu_percent(interval=None)
        psutil.cpu_percent(interval=None, percpu=True)
        self.total = RingBuffer()
        self.per_core: list[RingBuffer] = []
        self.freq_mhz = RingBuffer()

    def sample(self) -> dict:
        per_core = psutil.cpu_percent(interval=None, percpu=True)
        total = sum(per_core) / len(per_core) if per_core else 0.0
        self.total.append(total)
        if not self.per_core or len(self.per_core) != len(per_core):
            self.per_core = [RingBuffer() for _ in per_core]
        for buf, val in zip(self.per_core, per_core):
            buf.append(val)

        freq = None
        try:
            f = psutil.cpu_freq()
            if f and f.current:
                freq = float(f.current)
        except Exception:
            freq = None
        if freq is not None:
            self.freq_mhz.append(freq)

        try:
            load = psutil.getloadavg()
        except (OSError, NotImplementedError):
            load = (0.0, 0.0, 0.0)

        return {
            "total": total,
            "per_core": per_core,
            "freq_mhz": freq,
            "load": load,
            "count": len(per_core),
            "total_history": self.total.values(),
            "per_core_history": [b.values() for b in self.per_core],
            "freq_history": self.freq_mhz.values(),
        }


# ---------------------------------------------------------------------------
# Memory
# ---------------------------------------------------------------------------

class MemoryCollector:
    def __init__(self):
        self.used_pct = RingBuffer()
        self.avail_pct = RingBuffer()

    def sample(self) -> dict:
        vm = psutil.virtual_memory()
        sw = psutil.swap_memory()
        used_pct = vm.percent
        avail_pct = 100.0 - used_pct
        self.used_pct.append(used_pct)
        self.avail_pct.append(avail_pct)
        return {
            "total": vm.total,
            "used": vm.used,
            "available": vm.available,
            "cached": getattr(vm, "cached", 0),
            "buffers": getattr(vm, "buffers", 0),
            "percent": used_pct,
            "swap_total": sw.total,
            "swap_used": sw.used,
            "swap_percent": sw.percent,
            "used_history": self.used_pct.values(),
            "avail_history": self.avail_pct.values(),
        }


# ---------------------------------------------------------------------------
# NVIDIA GPU (nvidia-smi)
# ---------------------------------------------------------------------------

def _smi(args: list[str], timeout: float = 3.0) -> str | None:
    try:
        out = subprocess.run(
            ["nvidia-smi", *args],
            capture_output=True, text=True, timeout=timeout,
        )
        if out.returncode != 0:
            return None
        return out.stdout
    except (subprocess.TimeoutExpired, OSError):
        return None


def _smi_num(text: str):
    """Parse a csv,noheader,nounits field; '[N/A]' becomes None."""
    text = (text or "").strip()
    if not text or text.upper().startswith("["):
        return None
    try:
        return float(text)
    except ValueError:
        return None


class GPUCollector:
    FIELDS = (
        "utilization.gpu,memory.used,memory.total,temperature.gpu,"
        "power.draw,power.limit,fan.speed,clocks.sm,pstate"
    )

    def __init__(self, min_interval: float = 1.0):
        self.available = shutil.which("nvidia-smi") is not None
        self.name: str | None = None
        self.min_interval = min_interval
        self._last = 0.0
        self._cache: dict | None = None
        self.util = RingBuffer()
        self.vram_used = RingBuffer()
        self.temp = RingBuffer()
        self.power = RingBuffer()
        if self.available:
            out = _smi(["--query-gpu=name", "--format=csv,noheader"])
            if out:
                self.name = out.strip().splitlines()[0]

    def sample(self) -> dict | None:
        if not self.available:
            return None
        now = time.monotonic()
        if self._cache is not None and (now - self._last) < self.min_interval:
            return self._cache  # throttled: reuse last good sample

        out = _smi([f"--query-gpu={self.FIELDS}", "--format=csv,noheader,nounits"])
        if not out:
            return self._cache
        line = out.strip().splitlines()[0]
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 9:
            return self._cache

        util = _smi_num(parts[0])
        vram_used = _smi_num(parts[1])
        vram_total = _smi_num(parts[2])
        temp = _smi_num(parts[3])
        power = _smi_num(parts[4])
        power_cap = _smi_num(parts[5])
        fan = _smi_num(parts[6])
        clock = _smi_num(parts[7])
        pstate = parts[8] or None

        if util is not None:
            self.util.append(util)
        if vram_used is not None:
            self.vram_used.append(vram_used)
        if temp is not None:
            self.temp.append(temp)
        if power is not None:
            self.power.append(power)

        procs = self._sample_processes()
        snap = {
            "name": self.name,
            "util": util,
            "vram_used_mib": vram_used,
            "vram_total_mib": vram_total,
            "temp_c": temp,
            "power_w": power,
            "power_cap_w": power_cap,
            "fan_pct": fan,
            "clock_mhz": clock,
            "pstate": pstate,
            "procs": procs,
            "util_history": self.util.values(),
            "vram_history": self.vram_used.values(),
            "temp_history": self.temp.values(),
            "power_history": self.power.values(),
        }
        self._cache = snap
        self._last = now
        return snap

    def _sample_processes(self) -> list[dict]:
        per_proc: list[dict] = []
        out = _smi(["--query-compute-apps=pid,process_name,used_gpu_memory",
                    "--format=csv,noheader,nounits"])
        fields_ok = out is not None and out.strip() != "" and "process_name" not in (out or "")
        if out is None or not out.strip():
            # older drivers: pid + memory only, resolve names via psutil
            out = _smi(["--query-compute-apps=pid,used_gpu_memory",
                        "--format=csv,noheader,nounits"])
            if not out:
                return []
            for line in out.strip().splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) < 2:
                    continue
                try:
                    pid = int(parts[0])
                    mib = _smi_num(parts[1]) or 0.0
                except ValueError:
                    continue
                per_proc.append({"pid": pid, "name": self._proc_name(pid),
                                 "vram_mib": mib})
            return per_proc

        for line in out.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 3:
                pid_s, name, mib_s = parts[0], parts[1], parts[2]
            elif len(parts) == 2:
                pid_s, name, mib_s = parts[0], "", parts[1]
            else:
                continue
            try:
                pid = int(pid_s)
            except ValueError:
                continue
            if not name:
                name = self._proc_name(pid)
            per_proc.append({"pid": pid, "name": name,
                             "vram_mib": _smi_num(mib_s) or 0.0})
        return per_proc

    @staticmethod
    def _proc_name(pid: int) -> str:
        try:
            return psutil.Process(pid).name()
        except Exception:
            return f"pid {pid}"


# ---------------------------------------------------------------------------
# Network
# ---------------------------------------------------------------------------

def _default_interface() -> str | None:
    """Parse /proc/net/route for the default route (lowest metric)."""
    best: tuple[str, int] | None = None
    try:
        with open("/proc/net/route") as fh:
            next(fh, None)  # header
            for line in fh:
                parts = line.split()
                if len(parts) < 8:
                    continue
                iface, dest, flags = parts[0], parts[1], parts[3]
                if dest == "00000000" and (int(flags, 16) & 0x2):  # RTF_UP
                    metric = int(parts[6])
                    if best is None or metric < best[1]:
                        best = (iface, metric)
    except OSError:
        return None
    return best[0] if best else None


def _sysfs_read(iface: str, key: str):
    try:
        with open(f"/sys/class/net/{iface}/{key}") as fh:
            return fh.read().strip()
    except OSError:
        return None


class NetworkCollector:
    def __init__(self):
        self._prev: dict[str, tuple[float, int, int]] = {}  # iface -> (ts, rx, tx)
        self._prev_ts: float | None = None
        self.rx_rates: dict[str, RingBuffer] = {}
        self.tx_rates: dict[str, RingBuffer] = {}
        self.rx_totals: dict[str, int] = {}
        self.tx_totals: dict[str, int] = {}

    def interfaces(self) -> list[str]:
        try:
            names = list(psutil.net_io_counters(pernic=True).keys())
        except Exception:
            names = []
        return [n for n in names if n != "lo"]

    def sample(self) -> dict:
        now = time.monotonic()
        dt = None
        if self._prev_ts is not None:
            dt = max(1e-6, now - self._prev_ts)
        self._prev_ts = now

        counters = psutil.net_io_counters(pernic=True)
        default_iface = _default_interface()
        ifaces: dict[str, dict] = {}

        for name, c in counters.items():
            rx, tx = int(c.bytes_recv), int(c.bytes_sent)
            entry = {
                "rx_rate": None,
                "tx_rate": None,
                "rx_total": rx,
                "tx_total": tx,
                "speed": None,
                "duplex": None,
                "carrier_changes": None,
                "rx_errors": None,
                "tx_errors": None,
                "rx_dropped": None,
                "tx_dropped": None,
                "is_default": name == default_iface,
                "is_loopback": name == "lo",
            }

            prev = self._prev.get(name)
            if prev is not None and dt:
                p_ts, p_rx, p_tx = prev
                span = max(1e-6, now - p_ts)
                entry["rx_rate"] = max(0.0, (rx - p_rx) / span)
                entry["tx_rate"] = max(0.0, (tx - p_tx) / span)
            self._prev[name] = (now, rx, tx)

            self.rx_totals[name] = self.rx_totals.get(name, 0) + 0  # keep key
            self.tx_totals[name] = self.tx_totals.get(name, 0) + 0

            if name not in self.rx_rates:
                self.rx_rates[name] = RingBuffer()
                self.tx_rates[name] = RingBuffer()
            if entry["rx_rate"] is not None:
                self.rx_rates[name].append(entry["rx_rate"])
                self.tx_rates[name].append(entry["tx_rate"])

            entry["speed"] = _int_or_none(_sysfs_read(name, "speed"))
            entry["duplex"] = _sysfs_read(name, "duplex")
            entry["carrier_changes"] = _int_or_none(_sysfs_read(name, "carrier_changes"))
            stats = f"/sys/class/net/{name}/statistics/"
            entry["rx_errors"] = _read_stat(stats, "rx_errors")
            entry["tx_errors"] = _read_stat(stats, "tx_errors")
            entry["rx_dropped"] = _read_stat(stats, "rx_dropped")
            entry["tx_dropped"] = _read_stat(stats, "tx_dropped")

            if not entry["is_loopback"]:
                ifaces[name] = entry

        # fallback default interface: busiest by traffic
        if default_iface not in ifaces and ifaces:
            busiest = max(ifaces, key=lambda n: ifaces[n]["rx_total"] + ifaces[n]["tx_total"])
            default_iface = busiest
            ifaces[busiest]["is_default"] = True

        return {
            "ifaces": ifaces,
            "default_iface": default_iface,
            "rx_history": {n: b.values() for n, b in self.rx_rates.items()},
            "tx_history": {n: b.values() for n, b in self.tx_rates.items()},
        }


def _int_or_none(text):
    if text is None:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _read_stat(stats_dir: str, key: str):
    try:
        with open(stats_dir + key) as fh:
            return int(fh.read().strip())
    except (OSError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Link stability log parser (~/Desktop/network-link-log.txt)
# ---------------------------------------------------------------------------

_LINK_EVENT_RE = re.compile(
    r"\[(?P<ts>\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})\]\s+"
    r"(?P<level>START|INFO|WARN|ALERT)\s*(?P<body>.*)"
)
_KV_RE = re.compile(r"([A-Za-z_][\w./-]*)=(\S+)")


class LinkEvent:
    __slots__ = ("timestamp", "level", "fields", "raw")

    def __init__(self, timestamp: datetime, level: str, fields: dict, raw: str):
        self.timestamp = timestamp
        self.level = level
        self.fields = fields
        self.raw = raw

    @property
    def time_str(self) -> str:
        return self.timestamp.strftime("%H:%M:%S")

    @property
    def date_str(self) -> str:
        return self.timestamp.strftime("%Y-%m-%d")

    def summary(self) -> str:
        keys = ("state", "speed", "duplex", "carrier", "changes",
                "err(rx/tx)", "drop(rx/tx)")
        bits = []
        for k in keys:
            if k in self.fields:
                bits.append(f"{k}={self.fields[k]}")
        return "  ".join(bits) if bits else self.raw.strip()

    def __repr__(self):
        return f"LinkEvent({self.timestamp}, {self.level}, {self.fields})"


def parse_link_log(path: str = LINK_LOG_PATH) -> list[LinkEvent]:
    """Parse START/INFO/WARN/ALERT events from the link stability log.

    Unknown lines (headers, debug hints) are skipped silently.  Returns
    events in file order; callers usually render newest-first.
    """
    events: list[LinkEvent] = []
    try:
        with open(path, "r", errors="replace") as fh:
            for line in fh:
                m = _LINK_EVENT_RE.match(line.strip())
                if not m:
                    continue
                try:
                    ts = datetime.strptime(m.group("ts").replace("T", " "),
                                           "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    continue
                fields = {k.lower(): v for k, v in _KV_RE.findall(m.group("body"))}
                events.append(LinkEvent(ts, m.group("level"), fields, line.strip()))
    except OSError:
        return []
    return events


class LinkLogCollector:
    """Only re-reads the log file when its mtime changes."""

    def __init__(self, path: str = LINK_LOG_PATH):
        self.path = path
        self._mtime: float | None = None
        self._events: list[LinkEvent] = []

    def sample(self) -> list[LinkEvent]:
        try:
            mtime = os.path.getmtime(self.path)
        except OSError:
            return self._events
        if mtime != self._mtime:
            self._mtime = mtime
            self._events = parse_link_log(self.path)
        return self._events

    @staticmethod
    def stats(events: list[LinkEvent]) -> dict:
        counts = {"START": 0, "INFO": 0, "WARN": 0, "ALERT": 0}
        for e in events:
            counts[e.level] = counts.get(e.level, 0) + 1
        last = events[-1] if events else None
        return {"counts": counts, "total": len(events), "last": last}


# ---------------------------------------------------------------------------
# Background sampler thread (keeps the UI thread free)
# ---------------------------------------------------------------------------

class SamplerThread(threading.Thread):
    """Builds snapshots in a worker thread; the UI polls ``get_latest()``."""

    def __init__(self, interval: float = 1.0,
                 link_log_path: str = LINK_LOG_PATH):
        super().__init__(daemon=True, name="syspulse-sampler")
        self.cpu = CPUCollector()
        self.mem = MemoryCollector()
        self.gpu = GPUCollector()
        self.net = NetworkCollector()
        self.procs = ProcessTable()
        self.link_log = LinkLogCollector(link_log_path)

        self._interval = max(0.2, float(interval))
        self._stop = threading.Event()
        self._pause = threading.Event()
        self._lock = threading.Lock()
        self._latest: dict | None = None

    # -- lifecycle ---------------------------------------------------------
    def run(self) -> None:
        while not self._stop.is_set():
            if not self._pause.is_set():
                try:
                    snap = self._build()
                except Exception:
                    snap = None
                if snap is not None:
                    with self._lock:
                        self._latest = snap
            self._stop.wait(self._interval)

    def stop(self) -> None:
        self._stop.set()

    def set_interval(self, seconds: float) -> None:
        self._interval = max(0.2, float(seconds))

    @property
    def interval(self) -> float:
        return self._interval

    def pause(self) -> None:
        self._pause.set()

    def resume(self) -> None:
        self._pause.clear()

    @property
    def paused(self) -> bool:
        return self._pause.is_set()

    def get_latest(self) -> dict | None:
        with self._lock:
            return self._latest

    # -- snapshot ------------------------------------------------------------
    def _build(self) -> dict:
        cpu = self.cpu.sample()
        mem = self.mem.sample()
        gpu = self.gpu.sample()
        net = self.net.sample()
        self.procs.update()
        events = self.link_log.sample()
        return {
            "ts": time.time(),
            "cpu": cpu,
            "mem": mem,
            "gpu": gpu,
            "net": net,
            "procs_cpu": self.procs.top_by_cpu(16),
            "procs_mem": self.procs.top_by_memory(16),
            "all_procs": list(self.procs.rows),
            "link_events": events,
        }