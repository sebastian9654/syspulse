"""SysPulse — main window: sidebar, top bar, tabs, single-instance switcher."""
from __future__ import annotations

import argparse
import os
import sys
import time

import psutil
from PyQt6.QtCore import Qt, QTimer, QSize
from PyQt6.QtGui import QColor, QFont, QAction, QKeySequence, QShortcut
from PyQt6.QtNetwork import QLocalServer, QLocalSocket
from PyQt6.QtWidgets import (QApplication, QComboBox, QFrame, QGridLayout,
                             QHBoxLayout, QHeaderView, QLabel, QLineEdit,
                             QMainWindow, QMessageBox, QPushButton,
                             QStackedWidget, QTableWidget, QTableWidgetItem,
                             QVBoxLayout, QWidget)

from . import widgets as W
from .collectors import (HISTORY_LEN, LINK_LOG_PATH, SamplerThread,
                         format_bytes, format_rate, format_freq,
                         classify_link_speed, LINK_BADGE_COLORS)

APP_ID = f"SysPulse-{os.getuid()}"
TABS = ["overview", "cpu", "ram", "gpu", "net", "link"]
TAB_ALIASES = {"vram": "gpu"}


def parse_args(argv=None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="syspulse",
                                 description="SysPulse system resource monitor")
    ap.add_argument("--tab", choices=TABS + list(TAB_ALIASES.keys()), default="overview",
                    help="Tab to open on startup (also used for quick-switch)")
    ap.add_argument("--fullscreen", action="store_true",
                    help="Start (or switch to) fullscreen mode")
    ap.add_argument("--interval", type=float, default=1.0,
                    help="Refresh interval in seconds (default 1.0)")
    return ap.parse_args(argv)


# ---------------------------------------------------------------------------
# Sidebar navigation item
# ---------------------------------------------------------------------------

class NavItem(QPushButton):
    def __init__(self, key: str, label: str, color: str, parent=None):
        super().__init__(parent)
        self.setObjectName("Nav")
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumHeight(38)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(4, 0, 4, 0)
        lay.setSpacing(8)
        dot = QLabel("●")
        dot.setStyleSheet(f"color: {color}; font-size: 10px;")
        name = QLabel(label)
        self._value = QLabel("")
        self._value.setObjectName("Muted")
        lay.addWidget(dot)
        lay.addWidget(name)
        lay.addStretch(1)
        lay.addWidget(self._value)

    def set_value(self, text: str) -> None:
        self._value.setText(text)

    def set_active_dot(self, color: str) -> None:
        # dot is the first child label
        self.findChild(QLabel).setStyleSheet(
            f"color: {color}; font-size: 10px;")


# ---------------------------------------------------------------------------
# Process table (CPU / RAM tabs)
# ---------------------------------------------------------------------------

class ProcessTable(QWidget):
    COLUMNS = ["PID", "Name", "User", "CPU %", "Memory", "Mem %"]

    def __init__(self, mode: str = "cpu", parent=None):
        super().__init__(parent)
        self._mode = mode
        self._manual_sort = False
        self._filter = ""

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)

        head = QHBoxLayout()
        title = QLabel("Processes sorted by " +
                       ("CPU usage" if mode == "cpu" else "memory (RSS)"))
        title.setObjectName("SectionTitle")
        head.addWidget(title)
        head.addStretch(1)
        self._kill_btn = QPushButton("Terminate selected")
        self._kill_btn.setObjectName("Danger")
        self._kill_btn.setEnabled(False)
        self._kill_btn.clicked.connect(self._kill_selected)
        head.addWidget(self._kill_btn)
        lay.addLayout(head)

        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setObjectName("ProcTable")
        self._last_rows: list[dict] = []
        self.table.setColumnCount(len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.setSelectionBehavior(
            QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(
            QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.setSortingEnabled(True)
        hdr = self.table.horizontalHeader()
        # NOTE: ResizeToContents is unusable here — Qt re-measures every cell
        # of the column on each model change (seconds for 450+ rows).
        # Interactive columns with sane initial widths stay cheap.
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        for c in (3, 4, 5):
            hdr.setSectionResizeMode(c, QHeaderView.ResizeMode.Interactive)
        self.table.setColumnWidth(0, 64)
        self.table.setColumnWidth(2, 96)
        self.table.setColumnWidth(3, 72)
        self.table.setColumnWidth(4, 104)
        self.table.setColumnWidth(5, 72)
        hdr.sortIndicatorChanged.connect(self._on_sort_clicked)
        self.table.itemSelectionChanged.connect(
            lambda: self._kill_btn.setEnabled(bool(self.table.selectedItems())))
        lay.addWidget(self.table)

        self._total_mem = 1
        self._default_key = "cpu" if mode == "cpu" else "mem"

    # -- data -----------------------------------------------------------------
    def update_rows(self, rows: list[dict], total_mem: int = 1) -> None:
        self._last_rows = rows
        self._total_mem = max(1, total_mem)
        rows = sorted(rows, key=lambda r: r[self._default_key], reverse=True)
        if self._filter:
            rows = [r for r in rows if self._matches(r)]
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(rows))
        for i, r in enumerate(rows):
            mem_pct = 100.0 * r["mem"] / self._total_mem
            vals = [str(r["pid"]), r["name"], r["user"],
                    f"{r['cpu']:.1f}", format_bytes(r["mem"]),
                    f"{mem_pct:.1f}%"]
            for c, v in enumerate(vals):
                item = QTableWidgetItem(v)
                if c == 3:
                    item.setForeground(QColor(W.CPU))
                elif c in (4, 5):
                    item.setForeground(QColor(W.VRAM))
                self.table.setItem(i, c, item)
        self.table.setSortingEnabled(True)
        if not self._manual_sort:
            col = 3 if self._default_key == "cpu" else 4
            hdr = self.table.horizontalHeader()
            hdr.blockSignals(True)  # don't mistake our own sort for a user click
            self.table.sortItems(col, Qt.SortOrder.DescendingOrder)
            hdr.blockSignals(False)

    def _matches(self, row: dict) -> bool:
        f = self._filter.lower()
        return f in row["name"].lower() or f in str(row["pid"]) \
            or f in row.get("user", "").lower()

    def apply_filter(self, text: str) -> None:
        self._filter = text.strip()
        # re-render with filter (cheap enough at UI refresh rate)
        self.update_rows(self._last_rows, self._total_mem)

    def _on_sort_clicked(self, *_args) -> None:
        self._manual_sort = True

    # -- kill ------------------------------------------------------------------
    def _kill_selected(self) -> None:
        items = self.table.selectedItems()
        if not items:
            return
        row = items[0].row()
        pid_item = self.table.item(row, 0)
        name_item = self.table.item(row, 1)
        if pid_item is None:
            return
        try:
            pid = int(pid_item.text())
            name = name_item.text() if name_item else str(pid)
            proc = psutil.Process(pid)
        except (ValueError, psutil.Error):
            return
        resp = QMessageBox.question(
            self, "Terminate process",
            f"Send SIGTERM to “{name}” (PID {pid})?\n\n"
            "The process gets 1.5 s to exit gracefully, then SIGKILL.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if resp != QMessageBox.StandardButton.Yes:
            return
        try:
            proc.terminate()
        except psutil.Error:
            return

        def _force():
            try:
                if proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE:
                    proc.kill()
            except psutil.Error:
                pass

        QTimer.singleShot(1500, _force)


# ---------------------------------------------------------------------------
# GPU process table
# ---------------------------------------------------------------------------

class GpuProcTable(QWidget):
    COLUMNS = ["PID", "Name", "VRAM (MiB)", "% of total"]

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        title = QLabel("Processes using the GPU (sorted by VRAM)")
        title.setObjectName("SectionTitle")
        lay.addWidget(title)
        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setColumnCount(len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(
            QTableWidget.SelectionBehavior.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.setSortingEnabled(True)
        hdr = self.table.horizontalHeader()
        for c in range(len(self.COLUMNS)):
            hdr.setSectionResizeMode(c, QHeaderView.ResizeMode.Stretch)
        lay.addWidget(self.table)

    def update_rows(self, procs: list[dict], vram_total_mib: float = 0.0) -> None:
        procs = sorted(procs, key=lambda p: p.get("vram_mib", 0), reverse=True)
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(procs))
        for i, p in enumerate(procs):
            mib = p.get("vram_mib", 0.0) or 0.0
            pct = (100.0 * mib / vram_total_mib) if vram_total_mib else 0.0
            vals = [str(p.get("pid", "")), p.get("name", "?"),
                    f"{mib:,.0f}", f"{pct:.1f}%"]
            for c, v in enumerate(vals):
                item = QTableWidgetItem(v)
                if c == 2:
                    item.setForeground(QColor(W.VRAM))
                self.table.setItem(i, c, item)
        self.table.setSortingEnabled(True)
        self.table.sortItems(2, Qt.SortOrder.DescendingOrder)


# ---------------------------------------------------------------------------
# Overview tab
# ---------------------------------------------------------------------------

class OverviewTab(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(14)

        top = QHBoxLayout()
        self.pill = W.LinkStatusPill(big=False)
        top.addWidget(self.pill)
        top.addStretch(1)
        self._stamp = QLabel("")
        self._stamp.setObjectName("Muted")
        top.addWidget(self._stamp)
        lay.addLayout(top)

        grid = QGridLayout()
        grid.setSpacing(12)
        self.card_cpu = W.StatCard("CPU", W.CPU)
        self.card_ram = W.StatCard("Memory", W.RAM)
        self.card_gpu = W.StatCard("GPU", W.GPU)
        self.card_vram = W.StatCard("VRAM", W.VRAM)
        self.card_rx = W.StatCard("Network ↓ RX", W.DOWN)
        self.card_tx = W.StatCard("Network ↑ TX", W.UP)
        for i, card in enumerate((self.card_cpu, self.card_ram, self.card_gpu,
                                  self.card_vram, self.card_rx, self.card_tx)):
            grid.addWidget(card, i // 3, i % 3)
        lay.addLayout(grid)

        panel = QFrame()
        panel.setObjectName("Panel")
        pl = QVBoxLayout(panel)
        pl.setContentsMargins(14, 12, 14, 12)
        t = QLabel("Top processes")
        t.setObjectName("SectionTitle")
        pl.addWidget(t)
        self.table = QTableWidget(0, 5)
        self.table.setColumnCount(5)
        self.table.setHorizontalHeaderLabels(
            ["PID", "Name", "User", "CPU %", "Memory"])
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(
            QTableWidget.SelectionBehavior.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeMode.Interactive)
        self.table.setColumnWidth(0, 64)
        self.table.setColumnWidth(2, 96)
        self.table.setColumnWidth(3, 72)
        self.table.setColumnWidth(4, 104)
        pl.addWidget(self.table)
        lay.addWidget(panel, 1)

    def update(self, snap: dict) -> None:
        cpu, mem, gpu, net = snap["cpu"], snap["mem"], snap["gpu"], snap["net"]
        self._stamp.setText(time.strftime("%H:%M:%S"))

        # link pill
        iface = net.get("default_iface")
        info = net["ifaces"].get(iface, {}) if iface else {}
        self.pill.set_state(info.get("speed"), info.get("duplex"), iface or "")

        # CPU
        load = cpu["load"]
        self.card_cpu.set_value(f"{cpu['total']:.0f}%")
        self.card_cpu.set_subtitle(
            f"{format_freq(cpu['freq_mhz'])} · load "
            f"{load[0]:.2f} {load[1]:.2f} {load[2]:.2f} · {cpu['count']} cores")
        self.card_cpu.set_series(cpu["total_history"], W.CPU, "CPU",
                                 fmt=lambda v: f"{v:.1f}%")

        # RAM
        self.card_ram.set_value(
            f"{mem['used'] / 1024**3:.1f} / {mem['total'] / 1024**3:.0f} GB")
        self.card_ram.set_subtitle(
            f"{mem['percent']:.0f}% used · {format_bytes(mem['available'])} available")
        self.card_ram.set_series(mem["used_history"], W.RAM, "Used",
                                 fmt=lambda v: f"{v:.1f}%")

        # GPU
        if gpu:
            self.card_gpu.set_value(
                f"{gpu['util']:.0f}%" if gpu["util"] is not None else "--")
            self.card_gpu.set_subtitle(
                f"{gpu['temp_c']:.0f}°C · {gpu['power_w']:.0f} W"
                if gpu["temp_c"] is not None and gpu["power_w"] is not None
                else gpu.get("name") or "GPU")
            self.card_gpu.set_series(gpu["util_history"], W.GPU, "Util",
                                     fmt=lambda v: f"{v:.0f}%")
            vt = gpu["vram_total_mib"] or 0
            vu = gpu["vram_used_mib"] or 0
            self.card_vram.set_value(
                f"{vu / 1024:.1f} / {vt / 1024:.1f} GB" if vt else "--")
            self.card_vram.set_subtitle(
                f"{100.0 * vu / vt:.0f}% used" if vt else "no GPU data")
            self.card_vram.set_series(gpu["vram_history"], W.VRAM, "VRAM",
                                      fmt=lambda v: f"{v / 1024:.1f} GB")
        else:
            self.card_gpu.set_value("N/A")
            self.card_gpu.set_subtitle("no NVIDIA GPU detected")
            self.card_vram.set_value("N/A")
            self.card_vram.set_subtitle("no NVIDIA GPU detected")

        # network
        info = net["ifaces"].get(iface, {}) if iface else {}
        rx_rate = info.get("rx_rate") or 0.0
        tx_rate = info.get("tx_rate") or 0.0
        self.card_rx.set_value(format_rate(rx_rate))
        self.card_rx.set_subtitle(f"total {format_bytes(info.get('rx_total', 0))} · {iface or '--'}")
        rx_hist = net["rx_history"].get(iface, [])
        self.card_rx.set_series(rx_hist, W.DOWN, "RX", fmt=format_rate)
        self.card_tx.set_value(format_rate(tx_rate))
        self.card_tx.set_subtitle(f"total {format_bytes(info.get('tx_total', 0))}")
        tx_hist = net["tx_history"].get(iface, [])
        self.card_tx.set_series(tx_hist, W.UP, "TX", fmt=format_rate)

        # top processes
        rows = snap["procs_cpu"][:8]
        self.table.setRowCount(len(rows))
        for i, r in enumerate(rows):
            vals = [str(r["pid"]), r["name"], r["user"],
                    f"{r['cpu']:.1f}", format_bytes(r["mem"])]
            for c, v in enumerate(vals):
                item = QTableWidgetItem(v)
                if c == 3:
                    item.setForeground(QColor(W.CPU))
                self.table.setItem(i, c, item)

    def apply_filter(self, text: str) -> None:  # no-op; search targets tables
        pass


# ---------------------------------------------------------------------------
# CPU tab
# ---------------------------------------------------------------------------

class CpuTab(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._cores = 0
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(14)

        panel1 = QFrame()
        panel1.setObjectName("Panel")
        p1 = QVBoxLayout(panel1)
        p1.setContentsMargins(14, 12, 14, 12)
        head = QHBoxLayout()
        t = QLabel("CPU utilization")
        t.setObjectName("SectionTitle")
        head.addWidget(t)
        head.addStretch(1)
        self._meta = QLabel("")
        self._meta.setObjectName("Muted")
        head.addWidget(self._meta)
        p1.addLayout(head)
        self.chart = W.SmoothChart(height=180, fixed_max=100.0)
        self.chart.add_series([], W.CPU, "CPU", fmt=lambda v: f"{v:.1f}%")
        p1.addWidget(self.chart)
        lay.addWidget(panel1)

        panel2 = QFrame()
        panel2.setObjectName("Panel")
        p2 = QVBoxLayout(panel2)
        p2.setContentsMargins(14, 12, 14, 12)
        t2 = QLabel("Per-core utilization")
        t2.setObjectName("SectionTitle")
        p2.addWidget(t2)
        self._core_layout = p2
        self.cores = W.CoreGrid(16)
        p2.addWidget(self.cores)
        lay.addWidget(panel2)

        self.procs = ProcessTable(mode="cpu")
        lay.addWidget(self.procs, 1)

    def update(self, snap: dict) -> None:
        cpu = snap["cpu"]
        self._meta.setText(
            f"{format_freq(cpu['freq_mhz'])} · load average "
            f"{cpu['load'][0]:.2f} / {cpu['load'][1]:.2f} / {cpu['load'][2]:.2f}")
        s = self.chart._series[0]
        s.values = cpu["total_history"]
        self.chart.update()
        if cpu["count"] != self._cores and cpu["count"] > 0:
            self._cores = cpu["count"]
            self._core_layout.removeWidget(self.cores)
            self.cores.deleteLater()
            self.cores = W.CoreGrid(self._cores)
            self._core_layout.insertWidget(self._core_layout.count() - 1,
                                           self.cores)
        self.cores.set_values(cpu["per_core"])
        rows = snap["all_procs"]
        self.procs.update_rows(rows)

    def apply_filter(self, text: str) -> None:
        self.procs.apply_filter(text)


# ---------------------------------------------------------------------------
# RAM tab
# ---------------------------------------------------------------------------

class RamTab(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(14)

        panel1 = QFrame()
        panel1.setObjectName("Panel")
        p1 = QVBoxLayout(panel1)
        p1.setContentsMargins(14, 12, 14, 12)
        head = QHBoxLayout()
        t = QLabel("Memory breakdown")
        t.setObjectName("SectionTitle")
        head.addWidget(t)
        head.addStretch(1)
        self._meta = QLabel("")
        self._meta.setObjectName("Muted")
        head.addWidget(self._meta)
        p1.addLayout(head)
        self.bar = W.StackedBar()
        p1.addWidget(self.bar)
        self.swap_label = QLabel("")
        self.swap_label.setObjectName("Muted")
        p1.addWidget(self.swap_label)
        lay.addWidget(panel1)

        panel2 = QFrame()
        panel2.setObjectName("Panel")
        p2 = QVBoxLayout(panel2)
        p2.setContentsMargins(14, 12, 14, 12)
        t2 = QLabel("Memory history")
        t2.setObjectName("SectionTitle")
        p2.addWidget(t2)
        self.chart = W.SmoothChart(height=150, fixed_max=100.0)
        self.chart.add_series([], W.RAM, "Used", fmt=lambda v: f"{v:.1f}%")
        self.chart.add_series([], W.FREE, "Available", fill=False,
                              fmt=lambda v: f"{v:.1f}%")
        p2.addWidget(self.chart)
        lay.addWidget(panel2)

        self.procs = ProcessTable(mode="ram")
        lay.addWidget(self.procs, 1)

    def update(self, snap: dict) -> None:
        mem = snap["mem"]
        self._meta.setText(
            f"{format_bytes(mem['total'])} total · {mem['percent']:.0f}% used")
        cache = mem["cached"] + mem["buffers"]
        free = max(0.0, mem["total"] - mem["used"] - cache)
        segs = [("Used", mem["used"], W.RAM), ("Cache", cache, W.CACHE),
                ("Free", free, W.FREE)]
        if mem["swap_total"] > 0:
            segs.append(("Swap used", mem["swap_used"], W.SWAP))
        self.bar.set_segments(segs)
        if mem["swap_total"] > 0:
            self.swap_label.setText(
                f"Swap: {format_bytes(mem['swap_used'])} of "
                f"{format_bytes(mem['swap_total'])} ({mem['swap_percent']:.0f}%)")
            self.swap_label.show()
        else:
            self.swap_label.setText("Swap: none configured")
            self.swap_label.show()

        self.chart._series[0].values = mem["used_history"]
        self.chart._series[1].values = mem["avail_history"]
        self.chart.update()

        rows = snap["all_procs"]
        self.procs.update_rows(rows, total_mem=mem["total"])

    def apply_filter(self, text: str) -> None:
        self.procs.apply_filter(text)


# ---------------------------------------------------------------------------
# GPU / VRAM tab
# ---------------------------------------------------------------------------

class GpuTab(QWidget):
    def __init__(self, mode: str = "gpu", parent=None):
        super().__init__(parent)
        self._mode = mode
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(14)

        # hero card
        hero = QFrame()
        hero.setObjectName("Panel")
        hl = QGridLayout(hero)
        hl.setContentsMargins(18, 16, 18, 16)
        hl.setSpacing(18)

        self._temp = QLabel("--")
        self._temp.setObjectName("Huge")
        self._temp.setStyleSheet(f"color: {W.GPU};")
        temp_cap = QLabel("Temperature °C")
        temp_cap.setObjectName("Muted")
        self._util = QLabel("--")
        self._util.setObjectName("Huge")
        self._util.setStyleSheet(f"color: {W.VRAM};")
        util_cap = QLabel("GPU utilization %")
        util_cap.setObjectName("Muted")
        hl.addWidget(self._temp, 0, 0)
        hl.addWidget(temp_cap, 1, 0)
        hl.addWidget(self._util, 0, 1)
        hl.addWidget(util_cap, 1, 1)

        bars = QVBoxLayout()
        bars.setSpacing(10)
        self._power = self._make_bar_row("Power", hl, bars, W.UP)
        self._vram = self._make_bar_row("VRAM", hl, bars, W.VRAM)
        self._fan = self._make_bar_row("Fan", hl, bars, W.DOWN)
        self._clocks = QLabel("Clocks -- · P-state --")
        self._clocks.setObjectName("Muted")
        bars.addWidget(self._clocks)
        hl.addLayout(bars, 0, 2, 2, 1)
        hl.setColumnStretch(2, 1)
        lay.addWidget(hero)

        # charts (unified GPU utilization/temp + VRAM/power side-by-side)
        charts_row = QHBoxLayout()
        charts_row.setSpacing(14)

        util_panel = QFrame()
        util_panel.setObjectName("Panel")
        upl = QVBoxLayout(util_panel)
        upl.setContentsMargins(14, 12, 14, 12)
        upl.addWidget(QLabel("Utilization & temperature history"))
        self.util_chart = W.SmoothChart(height=160, fixed_max=100.0)
        self.util_chart.add_series([], W.GPU, "Util", fmt=lambda v: f"{v:.0f}%")
        self.util_chart.add_series([], W.WARN, "Temp", fill=False,
                                   fmt=lambda v: f"{v:.0f}°C")
        upl.addWidget(self.util_chart)
        charts_row.addWidget(util_panel, 1)

        vram_panel = QFrame()
        vram_panel.setObjectName("Panel")
        vpl = QVBoxLayout(vram_panel)
        vpl.setContentsMargins(14, 12, 14, 12)
        vpl.addWidget(QLabel("VRAM & power history"))
        self.vram_chart = W.SmoothChart(height=160, fixed_max=None)
        self.vram_chart.add_series([], W.VRAM, "VRAM used",
                                   fmt=lambda v: f"{v / 1024:.2f} GB")
        self.vram_chart.add_series([], W.UP, "Power", fill=False,
                                   fmt=lambda v: f"{v:.0f} W")
        vpl.addWidget(self.vram_chart)
        charts_row.addWidget(vram_panel, 1)

        lay.addLayout(charts_row)

        self.procs = GpuProcTable()
        lay.addWidget(self.procs, 1)

        self._name_label = QLabel("")
        self._name_label.setObjectName("Muted")
        hl.addWidget(self._name_label, 2, 0, 1, 3)

    def _make_bar_row(self, title, grid, bars_layout, color):
        row = QHBoxLayout()
        lbl = QLabel(title)
        lbl.setObjectName("Muted")
        lbl.setFixedWidth(52)
        val = QLabel("--")
        val.setStyleSheet(f"color: {color}; font-weight: 700;")
        val.setFixedWidth(110)
        row.addWidget(lbl)
        row.addWidget(val)
        bars_layout.addLayout(row)
        return val

    def update(self, snap: dict) -> None:
        gpu = snap.get("gpu")
        if not gpu:
            self._temp.setText("N/A")
            self._util.setText("N/A")
            self._name_label.setText("No NVIDIA GPU detected (nvidia-smi unavailable)")
            self.procs.update_rows([])
            return
        self._name_label.setText(gpu.get("name") or "NVIDIA GPU")
        self._temp.setText(f"{gpu['temp_c']:.0f}" if gpu["temp_c"] is not None else "--")
        self._util.setText(f"{gpu['util']:.0f}" if gpu["util"] is not None else "--")
        pw = gpu["power_w"]
        cap = gpu["power_cap_w"]
        self._power.setText(
            f"{pw:.0f} / {cap:.0f} W" if pw is not None and cap else
            (f"{pw:.0f} W" if pw is not None else "--"))
        vu, vt = gpu["vram_used_mib"], gpu["vram_total_mib"]
        self._vram.setText(
            f"{vu / 1024:.1f} / {vt / 1024:.1f} GB" if vu is not None and vt else "--")
        fan = gpu["fan_pct"]
        self._fan.setText(f"{fan:.0f}%" if fan is not None else
                          ("0% (fan stop)" if fan == 0 else "--"))
        clk = gpu["clock_mhz"]
        clocks_text = (f"SM clock {clk:.0f} MHz" if clk else "Clocks --")
        if gpu.get("pstate"):
            clocks_text += f" · P-state {gpu['pstate']}"
        self._clocks.setText(clocks_text)

        self.util_chart._series[0].values = gpu["util_history"]
        self.util_chart._series[1].values = gpu["temp_history"]
        self.util_chart.update()
        self.vram_chart._series[0].values = gpu["vram_history"]
        self.vram_chart._series[1].values = gpu["power_history"]
        self.vram_chart.update()
        self.procs.update_rows(gpu.get("procs", []), vt or 0)

    def apply_filter(self, text: str) -> None:
        pass


# ---------------------------------------------------------------------------
# Network tab
# ---------------------------------------------------------------------------

class NetTab(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._iface: str | None = None
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(14)

        top = QHBoxLayout()
        self.pill = W.LinkStatusPill(big=True)
        top.addWidget(self.pill)
        top.addStretch(1)
        sel = QLabel("Interface")
        sel.setObjectName("Muted")
        top.addWidget(sel)
        self.combo = QComboBox()
        self.combo.setMinimumWidth(160)
        self.combo.currentTextChanged.connect(self._on_iface_changed)
        top.addWidget(self.combo)
        lay.addLayout(top)

        panel = QFrame()
        panel.setObjectName("Panel")
        pl = QVBoxLayout(panel)
        pl.setContentsMargins(14, 12, 14, 12)
        head = QHBoxLayout()
        t = QLabel("Throughput")
        t.setObjectName("SectionTitle")
        head.addWidget(t)
        head.addStretch(1)
        self._rates = QLabel("")
        self._rates.setObjectName("Muted")
        head.addWidget(self._rates)
        pl.addLayout(head)
        self.chart = W.SmoothChart(height=190, fixed_max=None)
        self.chart.add_series([], W.DOWN, "RX ↓", fmt=format_rate)
        self.chart.add_series([], W.UP, "TX ↑", fmt=format_rate)
        pl.addWidget(self.chart)
        lay.addWidget(panel)

        grid = QGridLayout()
        grid.setSpacing(12)
        self.card_err_rx = W.StatCard("Rx errors", W.WARN, chart_height=8)
        self.card_err_tx = W.StatCard("Tx errors", W.WARN, chart_height=8)
        self.card_drop_rx = W.StatCard("Rx drops", W.WARN, chart_height=8)
        self.card_drop_tx = W.StatCard("Tx drops", W.WARN, chart_height=8)
        self.card_carrier = W.StatCard("Carrier changes", W.VRAM, chart_height=8)
        self.card_totals = W.StatCard("Totals RX / TX", W.DOWN, chart_height=8)
        for i, card in enumerate((self.card_err_rx, self.card_err_tx,
                                  self.card_drop_rx, self.card_drop_tx,
                                  self.card_carrier, self.card_totals)):
            card.use_chart(False)
            grid.addWidget(card, i // 3, i % 3)
        lay.addLayout(grid)
        lay.addStretch(1)

    def _on_iface_changed(self, name: str) -> None:
        if name and name != self._iface:
            self._iface = name

    def update(self, snap: dict) -> None:
        net = snap["net"]
        ifaces = net["ifaces"]
        if not ifaces:
            return
        current = self._iface if self._iface in ifaces else \
            (net.get("default_iface") if net.get("default_iface") in ifaces
             else next(iter(ifaces)))
        if self.combo.currentText() != current:
            self.combo.blockSignals(True)
            self.combo.clear()
            self.combo.addItems(sorted(ifaces))
            self.combo.setCurrentText(current)
            self.combo.blockSignals(False)
        self._iface = current
        info = ifaces[current]

        self.pill.set_state(info.get("speed"), info.get("duplex"), current)
        rx_rate = info.get("rx_rate") or 0.0
        tx_rate = info.get("tx_rate") or 0.0
        self._rates.setText(f"↓ {format_rate(rx_rate)}   ↑ {format_rate(tx_rate)}")
        self.chart._series[0].values = net["rx_history"].get(current, [])
        self.chart._series[1].values = net["tx_history"].get(current, [])
        self.chart.update()

        def card(c: W.StatCard, value: str, subtitle: str = ""):
            c.set_value(value)
            c.set_subtitle(subtitle)

        card(self.card_err_rx, str(info.get("rx_errors") if
                                 info.get("rx_errors") is not None else "--"),
             "received packet errors")
        card(self.card_err_tx, str(info.get("tx_errors") if
                                 info.get("tx_errors") is not None else "--"),
             "transmitted packet errors")
        card(self.card_drop_rx, str(info.get("rx_dropped") if
                                 info.get("rx_dropped") is not None else "--"),
             "received packets dropped")
        card(self.card_drop_tx, str(info.get("tx_dropped") if
                                 info.get("tx_dropped") is not None else "--"),
             "transmitted packets dropped")
        card(self.card_carrier, str(info.get("carrier_changes") if
                                 info.get("carrier_changes") is not None else "--"),
             "physical link up/down transitions")
        card(self.card_totals,
             f"{format_bytes(info.get('rx_total', 0))} / "
             f"{format_bytes(info.get('tx_total', 0))}",
             "since boot on this interface")

    def apply_filter(self, text: str) -> None:
        pass


# ---------------------------------------------------------------------------
# Link stability log tab
# ---------------------------------------------------------------------------

LEVEL_COLORS = {"START": W.VRAM, "INFO": W.MUTED, "WARN": W.WARN,
                "ALERT": W.CPU}


class LinkTab(QWidget):
    COLUMNS = ["Time", "Level", "Details"]

    def __init__(self, parent=None):
        super().__init__(parent)
        self._events = []
        self._filter = ""
        self._force = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(14)

        panel = QFrame()
        panel.setObjectName("Panel")
        pl = QHBoxLayout(panel)
        pl.setContentsMargins(14, 10, 14, 10)
        pl.setSpacing(18)
        t = QLabel("Link stability log")
        t.setObjectName("SectionTitle")
        pl.addWidget(t)
        self._chips = {}
        for level in ("START", "INFO", "WARN", "ALERT"):
            chip = QLabel(f"{level} 0")
            chip.setStyleSheet(
                f"color: {LEVEL_COLORS[level]}; font-weight: 700;")
            self._chips[level] = chip
            pl.addWidget(chip)
        pl.addStretch(1)
        self._last = QLabel("")
        self._last.setObjectName("Muted")
        pl.addWidget(self._last)
        lay.addWidget(panel)

        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setColumnCount(len(self.COLUMNS))
        self.table.setHorizontalHeaderLabels(self.COLUMNS)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        hdr = self.table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.setColumnWidth(0, 150)
        self.table.setColumnWidth(1, 76)
        lay.addWidget(self.table, 1)

        self._path_label = QLabel(LINK_LOG_PATH)
        self._path_label.setObjectName("Muted")
        lay.addWidget(self._path_label)

    def update(self, snap: dict) -> None:
        events = snap.get("link_events", [])
        # The collector returns the *same list object* until the log file
        # changes, so identity is a cheap and correct change detector.
        if events is self._events and not self._force:
            return
        self._force = False
        self._events = events
        counts = {"START": 0, "INFO": 0, "WARN": 0, "ALERT": 0}
        for e in events:
            counts[e.level] = counts.get(e.level, 0) + 1
        for level, chip in self._chips.items():
            chip.setText(f"{level} {counts.get(level, 0)}")
        self._last.setText(
            f"last event {events[-1].timestamp.strftime('%Y-%m-%d %H:%M:%S')}"
            if events else "no events yet")

        rows = list(reversed(events))
        if self._filter:
            f = self._filter.lower()
            rows = [e for e in rows
                    if f in e.raw.lower() or f in e.level.lower()
                    or f in e.date_str]
        self.table.setRowCount(len(rows))
        for i, e in enumerate(rows):
            color = QColor(LEVEL_COLORS.get(e.level, W.TEXT))
            items = [
                QTableWidgetItem(f"{e.date_str} {e.time_str}"),
                QTableWidgetItem(e.level),
                QTableWidgetItem(e.summary()),
            ]
            items[1].setForeground(color)
            items[1].setFont(QFont(items[1].font()).bold()
                             if e.level in ("WARN", "ALERT") else items[1].font())
            if e.level == "ALERT":
                items[2].setForeground(QColor(W.CPU))
            elif e.level == "WARN":
                items[2].setForeground(QColor(W.WARN))
            for c, item in enumerate(items):
                self.table.setItem(i, c, item)

    def apply_filter(self, text: str) -> None:
        self._filter = text.strip()
        self._force = True
        self.update({"link_events": self._events})


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------

class MainWindow(QMainWindow):
    def __init__(self, args=None, server: QLocalServer | None = None):
        super().__init__()
        self.args = args or parse_args([])
        self._server = server
        self._last_snap: dict | None = None
        self._paused = False

        self.setWindowTitle("SysPulse — System Monitor")
        self.resize(1360, 860)
        self.setMinimumSize(980, 620)

        central = QWidget()
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # sidebar
        sidebar = QWidget()
        sidebar.setObjectName("Sidebar")
        sidebar.setFixedWidth(216)
        sl = QVBoxLayout(sidebar)
        sl.setContentsMargins(14, 16, 14, 14)
        sl.setSpacing(6)

        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        logo = QLabel()
        logo.setFixedSize(28, 28)
        icon_path = os.path.expanduser("~/.local/share/icons/hicolor/scalable/apps/syspulse.svg")
        if os.path.exists(icon_path):
            from PyQt6.QtGui import QIcon
            logo.setPixmap(QIcon(icon_path).pixmap(28, 28))
        else:
            logo.setText("●")
            logo.setStyleSheet(f"color: {W.GPU}; font-size: 14px;")
        title = QLabel("SysPulse")
        title.setObjectName("AppTitle")
        title_row.addWidget(logo)
        title_row.addWidget(title)
        title_row.addStretch(1)
        sl.addLayout(title_row)
        sub = QLabel("real-time system monitor")
        sub.setObjectName("AppSub")
        sl.addWidget(sub)
        sl.addSpacing(10)

        self._nav: dict[str, NavItem] = {}
        nav_defs = [
            ("overview", "Overview", W.GPU),
            ("cpu", "CPU", W.CPU),
            ("ram", "RAM", W.RAM),
            ("gpu", "GPU & VRAM", W.VRAM),
            ("net", "Network", W.DOWN),
            ("link", "Link log", W.UP),
        ]
        for key, label, color in nav_defs:
            item = NavItem(key, label, color)
            item.clicked.connect(lambda _=False, k=key: self.open_tab(k))
            self._nav[key] = item
            sl.addWidget(item)
        sl.addStretch(1)
        ver = QLabel("SysPulse v1.0")
        ver.setObjectName("Muted")
        sl.addWidget(ver)
        root.addWidget(sidebar)

        # right column: top bar + stacked tabs
        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(0)

        topbar = QWidget()
        topbar.setObjectName("TopBar")
        tb = QHBoxLayout(topbar)
        tb.setContentsMargins(18, 12, 18, 6)
        tb.setSpacing(10)
        self.search = QLineEdit()
        self.search.setObjectName("Search")
        self.search.setPlaceholderText(
            "Search processes / link log…  (filters the current tab)")
        self.search.setFixedWidth(340)
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._on_search)
        tb.addWidget(self.search)
        tb.addStretch(1)

        rate_lbl = QLabel("Refresh")
        rate_lbl.setObjectName("Muted")
        tb.addWidget(rate_lbl)
        self.rate = QComboBox()
        for label, val in (("0.5 s", 0.5), ("1 s", 1.0), ("2 s", 2.0), ("5 s", 5.0)):
            self.rate.addItem(label, val)
        self.rate.setCurrentIndex(1)
        self.rate.currentIndexChanged.connect(self._on_rate_changed)
        tb.addWidget(self.rate)

        self.pause_btn = QPushButton("⏸ Pause")
        self.pause_btn.setObjectName("ToolButton")
        self.pause_btn.setCheckable(True)
        self.pause_btn.clicked.connect(self._toggle_pause)
        tb.addWidget(self.pause_btn)

        self.fs_btn = QPushButton("⛶ Fullscreen")
        self.fs_btn.setObjectName("ToolButton")
        self.fs_btn.setCheckable(True)
        self.fs_btn.setToolTip("Toggle fullscreen (F11)")
        self.fs_btn.clicked.connect(self._toggle_fullscreen)
        tb.addWidget(self.fs_btn)
        rl.addWidget(topbar)

        self.stack = QStackedWidget()
        self.stack.setObjectName("TabHost")
        self.tabs = {
            "overview": OverviewTab(),
            "cpu": CpuTab(),
            "ram": RamTab(),
            "gpu": GpuTab(),
            "net": NetTab(),
            "link": LinkTab(),
        }
        for key in TABS:
            self.stack.addWidget(self.tabs[key])
        rl.addWidget(self.stack, 1)
        root.addWidget(right, 1)

        self.setCentralWidget(central)

        # F11 shortcut
        shortcut = QShortcut(QKeySequence(Qt.Key.Key_F11), self)
        shortcut.activated.connect(self._toggle_fullscreen)

        # sampler + polling
        self.sampler = SamplerThread(interval=getattr(self.args, "interval", 1.0))
        self.sampler.start()
        self._poll = QTimer(self)
        self._poll.setInterval(220)
        self._poll.timeout.connect(self._on_tick)
        self._poll.start()

        # initial tab
        self.open_tab(self.args.tab)
        if self.args.fullscreen:
            self.showFullScreen()
            self.fs_btn.setChecked(True)

    # -- navigation -----------------------------------------------------------
    def open_tab(self, name: str) -> None:
        name = TAB_ALIASES.get(name, name)
        if name not in TABS:
            name = "overview"
        for key, item in self._nav.items():
            item.setChecked(key == name)
        self.stack.setCurrentWidget(self.tabs[name])
        self._current_tab_name = name
        if self._last_snap is not None:
            self.tabs[name].update(self._last_snap)

    # -- data flow --------------------------------------------------------------
    def _on_tick(self) -> None:
        snap = self.sampler.get_latest()
        if snap is None or (self._last_snap is not None
                            and snap["ts"] == self._last_snap["ts"]):
            return
        self._last_snap = snap
        self._update_sidebar(snap)
        try:
            self.tabs[self._current_tab_name].update(snap)
        except Exception as exc:  # keep the UI alive on tab errors
            print(f"syspulse: tab update error: {exc}", file=sys.stderr)

    def _update_sidebar(self, snap: dict) -> None:
        cpu, mem, gpu, net = snap["cpu"], snap["mem"], snap["gpu"], snap["net"]
        self._nav["cpu"].set_value(f"{cpu['total']:.0f}%")
        self._nav["ram"].set_value(f"{mem['percent']:.0f}%")
        iface = net.get("default_iface")
        info = net["ifaces"].get(iface, {}) if iface else {}
        rx = info.get("rx_rate") or 0.0
        tx = info.get("tx_rate") or 0.0
        self._nav["net"].set_value(f"↓{rx / 1024 ** 2:.1f} ↑{tx / 1024 ** 2:.1f}")
        if gpu:
            u_str = f"{gpu['util']:.0f}%" if gpu["util"] is not None else "--"
            vu, vt = gpu["vram_used_mib"], gpu["vram_total_mib"]
            v_str = f"{vu / 1024:.1f}G" if vu is not None and vt else "--"
            self._nav["gpu"].set_value(f"{u_str} · {v_str}")
        else:
            self._nav["gpu"].set_value("--")
        level = classify_link_speed(info.get("speed"), info.get("carrier", 1)
                                    if iface else None)
        self._nav["link"].set_value({"green": "2.5G", "blue": "1G",
                                     "orange": "slow", "red": "down"}[level])

    # -- top bar ------------------------------------------------------------------
    def _on_search(self, text: str) -> None:
        tab = self.tabs.get(self._current_tab_name)
        if tab is not None:
            tab.apply_filter(text)

    def _on_rate_changed(self, _index: int) -> None:
        self.sampler.set_interval(self.rate.currentData())

    def _toggle_pause(self) -> None:
        self._paused = not self._paused
        if self._paused:
            self.sampler.pause()
            self.pause_btn.setText("▶ Resume")
        else:
            self.sampler.resume()
            self.pause_btn.setText("⏸ Pause")

    def _toggle_fullscreen(self) -> None:
        if self.isFullScreen():
            self.showNormal()
            self.fs_btn.setChecked(False)
        else:
            self.showFullScreen()
            self.fs_btn.setChecked(True)

    # -- single instance ------------------------------------------------------------
    def bring_to_front(self, payload: str) -> None:
        """Handle a quick-switch request from another syspulse launch."""
        tab = "overview"
        fullscreen = False
        for token in payload.replace("\n", " ").split():
            if token.startswith("tab="):
                tab = token.split("=", 1)[1]
            elif token == "fullscreen" or token.startswith("fullscreen="):
                fullscreen = token.split("=", 1)[-1] not in ("0", "false", "")
        self.open_tab(tab)
        if self.isMinimized():
            self.showNormal()
        self.raise_()
        self.activateWindow()
        if fullscreen and not self.isFullScreen():
            self.showFullScreen()
            self.fs_btn.setChecked(True)
        elif not fullscreen and self.isFullScreen():
            self.showNormal()
            self.fs_btn.setChecked(False)

    def closeEvent(self, event):
        try:
            self.sampler.stop()
        except Exception:
            pass
        if self._server is not None:
            try:
                self._server.close()
                QLocalServer.removeServer(APP_ID)
            except Exception:
                pass
        super().closeEvent(event)


# ---------------------------------------------------------------------------
# entrypoint
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    args = parse_args(argv)
    app = QApplication(sys.argv[:1])
    app.setApplicationName("SysPulse")
    app.setApplicationDisplayName("SysPulse")
    app.setOrganizationName("SysPulse")
    app.setDesktopFileName("syspulse")
    icon_path = os.path.expanduser("~/.local/share/icons/hicolor/scalable/apps/syspulse.svg")
    if os.path.exists(icon_path):
        from PyQt6.QtGui import QIcon
        app.setWindowIcon(QIcon(icon_path))
    app.setQuitOnLastWindowClosed(True)
    app.setStyleSheet(W.build_qss())

    # quick-switch: talk to an already-running instance instead of spawning
    probe = QLocalSocket()
    probe.connectToServer(APP_ID)
    if probe.waitForConnected(500):
        payload = f"tab={args.tab}"
        if args.fullscreen:
            payload += " fullscreen=1"
        try:
            probe.write(payload.encode())
            probe.waitForBytesWritten(500)
        finally:
            probe.disconnectFromServer()
        return 0

    server = QLocalServer()
    QLocalServer.removeServer(APP_ID)  # clear stale socket from crashed runs
    if not server.listen(APP_ID):
        print("syspulse: could not bind local server", file=sys.stderr)
        return 1
    server.newConnection.connect(lambda: _on_connection(server))

    win = MainWindow(args, server=server)
    win.show()
    _pending_win = [win]

    def _on_connection(srv: QLocalServer):
        conn = srv.nextPendingConnection()
        if conn is None:
            return
        buf = bytearray()

        def _read():
            buf.extend(conn.readAll())

        conn.readyRead.connect(_read)
        QTimer.singleShot(120, lambda: _deliver(conn, bytes(buf)))

    def _deliver(conn, data: bytes):
        try:
            payload = data.decode(errors="replace")
        except Exception:
            payload = ""
        conn.disconnectFromServer()
        if _pending_win:
            _pending_win[0].bring_to_front(payload)

    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())