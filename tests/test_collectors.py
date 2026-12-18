"""Unit tests for SysPulse collectors, formatting, badges and log parsing."""
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import psutil  # noqa: E402

from syspulse.collectors import (  # noqa: E402
    CPUCollector, GPUCollector,
    LinkLogCollector, MemoryCollector, NetworkCollector, ProcessTable,
    RingBuffer,
    classify_link_speed, format_bytes, format_duration, format_freq,
    format_rate, parse_link_log, LINK_LOG_PATH,
)


class TestRingBuffer(unittest.TestCase):
    def test_append_and_latest(self):
        rb = RingBuffer(capacity=5)
        for i in range(3):
            rb.append(i)
        self.assertEqual(rb.values(), [0, 1, 2])
        self.assertEqual(rb.latest(), 2)
        self.assertEqual(len(rb), 3)

    def test_capacity_overflow_drops_oldest(self):
        rb = RingBuffer(capacity=60)
        rb.extend(range(100))
        self.assertEqual(len(rb), 60)
        self.assertEqual(rb.values()[0], 40)
        self.assertEqual(rb.latest(), 99)

    def test_mean_and_max(self):
        rb = RingBuffer(capacity=10)
        rb.extend([10, 20, 30])
        self.assertAlmostEqual(rb.mean(), 20.0)
        self.assertEqual(rb.maximum(), 30)

    def test_empty(self):
        rb = RingBuffer()
        self.assertEqual(rb.values(), [])
        self.assertIsNone(rb.latest())
        self.assertEqual(rb.mean(), 0.0)

    def test_default_capacity_60(self):
        rb = RingBuffer()
        self.assertEqual(rb.capacity, 60)
        rb.extend(range(200))
        self.assertEqual(len(rb), 60)


class TestFormatting(unittest.TestCase):
    def test_format_bytes(self):
        self.assertEqual(format_bytes(0), "0 B")
        self.assertEqual(format_bytes(512), "512 B")
        self.assertEqual(format_bytes(1024), "1.0 KB")
        self.assertEqual(format_bytes(1536), "1.5 KB")
        self.assertEqual(format_bytes(1024 ** 2), "1.0 MB")
        self.assertEqual(format_bytes(int(1.5 * 1024 ** 3)), "1.5 GB")
        self.assertEqual(format_bytes(int(2.0 * 1024 ** 4)), "2.0 TB")

    def test_format_rate(self):
        self.assertEqual(format_rate(0), "0 B/s")
        self.assertEqual(format_rate(1024), "1.0 KB/s")
        self.assertEqual(format_rate(1048576), "1.0 MB/s")
        self.assertTrue(format_rate(-5).endswith("/s"))  # clamped

    def test_format_freq(self):
        self.assertEqual(format_freq(None), "--")
        self.assertEqual(format_freq(3720.0), "3.72 GHz")
        self.assertEqual(format_freq(800.0), "800 MHz")

    def test_format_duration(self):
        self.assertEqual(format_duration(45), "45s")
        self.assertEqual(format_duration(125), "2m 05s")
        self.assertEqual(format_duration(3700), "1h 01m")


class TestLinkBadgeClassification(unittest.TestCase):
    def test_green_2500(self):
        self.assertEqual(classify_link_speed(2500), "green")
        self.assertEqual(classify_link_speed(5000), "green")

    def test_blue_1000(self):
        self.assertEqual(classify_link_speed(1000), "blue")
        self.assertEqual(classify_link_speed(2499), "blue")
        self.assertEqual(classify_link_speed(1500), "blue")

    def test_orange_below_1000(self):
        self.assertEqual(classify_link_speed(999), "orange")
        self.assertEqual(classify_link_speed(100), "orange")
        self.assertEqual(classify_link_speed(10), "orange")

    def test_red_down(self):
        self.assertEqual(classify_link_speed(-1), "red")
        self.assertEqual(classify_link_speed(None), "red")
        self.assertEqual(classify_link_speed(0), "red")
        self.assertEqual(classify_link_speed("garbage"), "red")
        # carrier lost even though a cached speed exists
        self.assertEqual(classify_link_speed(2500, carrier=0), "red")
        self.assertEqual(classify_link_speed(2500, carrier=1), "green")


SAMPLE_LOG = """=== Ethernet Link Stability Log ===
Interface: enp8s0 | Driver: r8169 | Hardware: Realtek RTL8125 2.5GbE (r8169)
Purpose: Detect if Windows intermittent disconnects also happen on Linux.
Service: systemctl --user status link-watch.service
Useful debug cmds:
  journalctl -k -g 'r8169|enp8s0|Link is' --no-pager
  ethtool enp8s0
====================================

[2026-12-18 15:21:28] START state=up speed=2500Mb/s duplex=full carrier=1 changes=1 err(rx/tx)=0/0 drop(rx/tx)=1/0
[2026-12-18 15:22:01] INFO state=up speed=2500Mb/s duplex=full carrier=1 changes=1 err(rx/tx)=0/0 drop(rx/tx)=1/0
[2026-12-18 15:23:44] WARN negotiated 1000Mb/s (was 2500Mb/s) speed=1000Mb/s duplex=full carrier=1 changes=2 err(rx/tx)=0/0 drop(rx/tx)=1/0
[2026-12-18 15:24:02] ALERT link down state=down speed=-1 duplex=unknown carrier=0 changes=3 err(rx/tx)=0/0 drop(rx/tx)=5/0
this line should be ignored entirely
[2026-12-18 15:25:10] INFO state=up speed=2500Mb/s duplex=full carrier=1 changes=4 err(rx/tx)=0/0 drop(rx/tx)=5/0
"""


class TestLinkLogParser(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".txt")
        with os.fdopen(fd, "w") as fh:
            fh.write(SAMPLE_LOG)

    def tearDown(self):
        os.unlink(self.path)

    def test_parses_only_events(self):
        events = parse_link_log(self.path)
        self.assertEqual(len(events), 5)
        self.assertEqual([e.level for e in events],
                         ["START", "INFO", "WARN", "ALERT", "INFO"])

    def test_timestamps(self):
        events = parse_link_log(self.path)
        self.assertEqual(events[0].timestamp.year, 2026)
        self.assertEqual(events[0].timestamp.hour, 15)
        self.assertEqual(events[0].timestamp.minute, 21)
        self.assertEqual(events[0].time_str, "15:21:28")

    def test_key_value_fields(self):
        events = parse_link_log(self.path)
        start = events[0]
        self.assertEqual(start.fields["state"], "up")
        self.assertEqual(start.fields["speed"], "2500Mb/s")
        self.assertEqual(start.fields["duplex"], "full")
        self.assertEqual(start.fields["carrier"], "1")
        self.assertEqual(start.fields["changes"], "1")
        alert = events[3]
        self.assertEqual(alert.fields["state"], "down")
        self.assertEqual(alert.fields["speed"], "-1")
        self.assertEqual(classify_link_speed(int(alert.fields["speed"])), "red")

    def test_summary_contains_key_bits(self):
        events = parse_link_log(self.path)
        summary = events[2].summary()
        self.assertIn("speed=1000Mb/s", summary)
        self.assertIn("duplex=full", summary)

    def test_missing_file_returns_empty(self):
        self.assertEqual(parse_link_log("/nonexistent/nope.txt"), [])

    def test_link_log_collector_mtime_caching(self):
        coll = LinkLogCollector(self.path)
        first = coll.sample()
        self.assertEqual(len(first), 5)
        # no change -> same cached list
        self.assertEqual(coll.sample(), first)
        # append a new event -> re-read
        with open(self.path, "a") as fh:
            fh.write("\n[2026-12-18 16:00:00] WARN speed=100Mb/s state=up\n")
        time.sleep(0.01)
        second = coll.sample()
        self.assertEqual(len(second), 6)
        stats = LinkLogCollector.stats(second)
        self.assertEqual(stats["counts"]["WARN"], 2)
        self.assertEqual(stats["total"], 6)
        self.assertIsNotNone(stats["last"])


class TestCPUCollector(unittest.TestCase):
    def test_sample_shape(self):
        c = CPUCollector()
        time.sleep(0.15)
        snap = c.sample()
        self.assertGreaterEqual(snap["total"], 0.0)
        self.assertLessEqual(snap["total"], 100.0)
        self.assertEqual(len(snap["per_core"]), snap["count"])
        self.assertEqual(snap["count"], psutil.cpu_count(logical=True))
        self.assertEqual(len(snap["load"]), 3)
        if snap["freq_mhz"] is not None:
            self.assertGreater(snap["freq_mhz"], 0)

    def test_history_grows(self):
        c = CPUCollector()
        for _ in range(3):
            snap = c.sample()
            time.sleep(0.05)
        self.assertGreaterEqual(len(snap["total_history"]), 3)
        self.assertEqual(len(snap["total_history"]),
                         len(snap["per_core_history"][0]))


class TestMemoryCollector(unittest.TestCase):
    def test_sample_shape(self):
        m = MemoryCollector().sample()
        self.assertGreater(m["total"], 0)
        self.assertLessEqual(m["used"], m["total"])
        self.assertGreaterEqual(m["available"], 0)
        self.assertGreaterEqual(m["percent"], 0.0)
        self.assertLessEqual(m["percent"], 100.0)
        self.assertGreaterEqual(m["swap_total"], 0)
        self.assertEqual(len(m["used_history"]), 1)


class TestGPUCollector(unittest.TestCase):
    def test_sample_or_unavailable(self):
        g = GPUCollector(min_interval=0.0)
        snap = g.sample()
        if not g.available:
            self.assertIsNone(snap)
            return
        self.assertIsNotNone(snap)
        for key in ("util", "vram_used_mib", "vram_total_mib", "temp_c"):
            self.assertIn(key, snap)
        if snap["vram_total_mib"]:
            self.assertGreater(snap["vram_total_mib"], 0)
            self.assertGreaterEqual(snap["vram_used_mib"], 0)
        if snap["util"] is not None:
            self.assertGreaterEqual(snap["util"], 0)
            self.assertLessEqual(snap["util"], 100)
        self.assertIsInstance(snap["procs"], list)

    def test_throttle(self):
        g = GPUCollector(min_interval=60.0)
        first = g.sample()
        if first is None:
            self.skipTest("no nvidia-smi")
        second = g.sample()  # within min_interval -> cached
        self.assertIs(second, first)


class TestNetworkCollector(unittest.TestCase):
    def test_sample_shape(self):
        n = NetworkCollector()
        first = n.sample()
        time.sleep(0.12)
        snap = n.sample()
        self.assertIsInstance(snap["ifaces"], dict)
        self.assertNotIn("lo", snap["ifaces"])
        for name, info in snap["ifaces"].items():
            self.assertGreaterEqual(info["rx_total"], 0)
            self.assertGreaterEqual(info["tx_total"], 0)
            for key in ("speed", "duplex", "carrier_changes", "rx_errors",
                        "tx_errors", "rx_dropped", "tx_dropped"):
                self.assertIn(key, info)
        # rates only defined from the second sample on
        self.assertIn("rx_rate", first["ifaces"].get(next(iter(first["ifaces"])), {})
                      if first["ifaces"] else {})

    def test_rates_nonnegative(self):
        n = NetworkCollector()
        n.sample()
        time.sleep(0.1)
        snap = n.sample()
        for info in snap["ifaces"].values():
            if info["rx_rate"] is not None:
                self.assertGreaterEqual(info["rx_rate"], 0)
            if info["tx_rate"] is not None:
                self.assertGreaterEqual(info["tx_rate"], 0)

    def test_default_iface_detection(self):
        from syspulse.collectors import _default_interface
        iface = _default_interface()
        # this machine has a default route; be lenient on odd environments
        if iface is not None:
            self.assertIn(iface, os.listdir("/sys/class/net"))


class TestProcessTable(unittest.TestCase):
    def test_rows_and_sorting(self):
        pt = ProcessTable()
        rows = pt.update()
        self.assertGreater(len(rows), 0)
        for r in rows:
            self.assertIn("pid", r)
            self.assertIn("cpu", r)
            self.assertGreaterEqual(r["cpu"], 0.0)
            self.assertGreaterEqual(r["mem"], 0)
        top = pt.top_by_cpu(5)
        self.assertEqual(len(top), min(5, len(rows)))
        cpus = [r["cpu"] for r in top]
        self.assertEqual(cpus, sorted(cpus, reverse=True))
        top_mem = pt.top_by_memory(5)
        mems = [r["mem"] for r in top_mem]
        self.assertEqual(mems, sorted(mems, reverse=True))

    def test_dead_pids_dropped(self):
        import subprocess
        proc = subprocess.Popen(["sleep", "0.05"])
        pt = ProcessTable()
        pt.update()
        proc.wait()
        time.sleep(0.15)
        rows = pt.update()
        pids = {r["pid"] for r in rows}
        self.assertNotIn(proc.pid, pids)


class TestSamplerThread(unittest.TestCase):
    def test_snapshot_and_pause(self):
        from syspulse.collectors import SamplerThread
        s = SamplerThread(interval=0.2,
                          link_log_path="/nonexistent/link-log.txt")
        s.start()
        try:
            snap = None
            deadline = time.time() + 5
            while time.time() < deadline:
                snap = s.get_latest()
                if snap:
                    break
                time.sleep(0.05)
            self.assertIsNotNone(snap, "sampler produced no snapshot")
            for key in ("ts", "cpu", "mem", "gpu", "net", "procs_cpu",
                        "procs_mem", "all_procs", "link_events"):
                self.assertIn(key, snap)
            s.pause()
            self.assertTrue(s.paused)
            ts_paused = s.get_latest()["ts"]
            time.sleep(0.4)
            self.assertEqual(s.get_latest()["ts"], ts_paused)
            s.resume()
            self.assertFalse(s.paused)
        finally:
            s.stop()
            s.join(timeout=3)


if __name__ == "__main__":
    unittest.main(verbosity=2)