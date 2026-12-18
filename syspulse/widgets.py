"""SysPulse — custom QPainter widgets: smooth glassmorphic dark UI.

Zero extra dependencies: every chart / bar / pill is hand-drawn with
QPainter for crisp anti-aliased rendering.
"""
from __future__ import annotations

from PyQt6.QtCore import QRectF, QPointF, Qt, QTimer
from PyQt6.QtGui import (QColor, QFont, QGradient, QLinearGradient, QPainter,
                         QPainterPath, QPen, QBrush)
from PyQt6.QtWidgets import (QFrame, QGraphicsScene, QGraphicsView, QHBoxLayout,
                             QLabel, QProgressBar, QSizePolicy, QVBoxLayout,
                             QWidget)

from .collectors import classify_link_speed, LINK_BADGE_COLORS

# ---------------------------------------------------------------------------
# Palette
# ---------------------------------------------------------------------------
BG = "#0f1117"
CARD = "#181c26"
CARD2 = "#1f2430"
BORDER = "#262c3a"
TEXT = "#e5e7eb"
MUTED = "#8b93a7"

CPU = "#f87171"
RAM = "#facc15"
GPU = "#4ade80"
VRAM = "#60a5fa"
DOWN = "#38bdf8"   # rx / down-arrow accent
UP = "#c084fc"     # tx / up-arrow accent
WARN = "#fb923c"
CACHE = "#2dd4bf"
FREE = "#34d399"
SWAP = "#a78bfa"

LINK_COLORS = LINK_BADGE_COLORS  # green/blue/orange/red


def _qcolor(hex_str: str, alpha: int = 255) -> QColor:
    c = QColor(hex_str)
    c.setAlpha(alpha)
    return c


# ---------------------------------------------------------------------------
# Smooth anti-aliased area/sparkline chart
# ---------------------------------------------------------------------------

class ChartSeries:
    def __init__(self, values, color: str, label: str = "",
                 fmt=None, fill: bool = True, width: float = 2.0):
        self.values = list(values)
        self.color = QColor(color)
        self.label = label
        self.fill = fill
        self.width = width
        self.fmt = fmt or (lambda v: f"{v:.1f}")


class SmoothChart(QWidget):
    """Smooth cubic-bezier area chart with gridlines and hover crosshair."""

    def __init__(self, height: int = 120, fixed_max: float | None = 100.0,
                 capacity: int = 60, compact: bool = False, parent=None):
        super().__init__(parent)
        self._series: list[ChartSeries] = []
        self._fixed_max = fixed_max
        self._capacity = max(2, capacity)
        self._compact = compact
        self._hover_x: int | None = None
        self.setMinimumHeight(max(34, height))
        self.setSizePolicy(QSizePolicy.Policy.Expanding,
                           QSizePolicy.Policy.Fixed if compact else QSizePolicy.Policy.Preferred)
        self.setMouseTracking(True)
        if compact:
            self.setFixedHeight(height)

    # -- data ----------------------------------------------------------------
    def add_series(self, values, color: str, label: str = "", fmt=None,
                   fill: bool = True, width: float = 2.0) -> ChartSeries:
        s = ChartSeries(values, color, label, fmt, fill, width)
        self._series.append(s)
        self.update()
        return s

    def set_series(self, series: list[ChartSeries]) -> None:
        self._series = list(series)
        self.update()

    def clear_series(self) -> None:
        self._series = []
        self.update()

    # -- interaction -----------------------------------------------------------
    def mouseMoveEvent(self, event):
        self._hover_x = int(event.position().x())
        self.update()

    def leaveEvent(self, event):
        self._hover_x = None
        self.update()

    # -- painting --------------------------------------------------------------
    def _plot_rect(self) -> QRectF:
        left = 0 if self._compact else 34
        right = 6
        top = 6
        bottom = 4 if self._compact else 14
        return QRectF(left, top, max(1, self.width() - left - right),
                      max(1, self.height() - top - bottom))

    def _y_max(self) -> float:
        if self._fixed_max is not None:
            return float(self._fixed_max)
        peak = 1.0
        for s in self._series:
            if s.values:
                peak = max(peak, max(s.values) * 1.15)
        # round up to a friendly number
        for mult in (1, 2, 2.5, 5, 10):
            mag = 10 ** (len(str(int(peak))) - 1)
            cand = mult * mag
            if cand >= peak:
                return float(cand)
        return float(peak)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = self._plot_rect()
        y_max = self._y_max()

        # gridlines + labels
        grid_pen = QPen(_qcolor("#ffffff", 14), 1)
        p.setPen(grid_pen)
        if not self._compact:
            label_font = QFont(self.font())
            label_font.setPixelSize(9)
            p.setFont(label_font)
            p.setPen(QPen(_qcolor(MUTED, 160), 1))
            for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
                y = rect.bottom() - frac * rect.height()
                p.setPen(grid_pen)
                p.drawLine(QPointF(rect.left(), y), QPointF(rect.right(), y))
                p.setPen(QPen(_qcolor(MUTED, 170), 1))
                p.drawText(QRectF(0, y - 7, rect.left() - 4, 14),
                           Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                           f"{y_max * frac:g}")

        n_pts = max(len(s.values) for s in self._series) if self._series else 0
        if n_pts < 2:
            p.end()
            return

        def point_at(i: int, v: float) -> QPointF:
            x = rect.left() + rect.width() * (i / (self._capacity - 1))
            y = rect.bottom() - rect.height() * min(1.0, max(0.0, v / y_max))
            return QPointF(x, y)

        hover_idx = None
        if self._hover_x is not None and n_pts:
            frac = (self._hover_x - rect.left()) / max(1.0, rect.width())
            hover_idx = int(round(frac * (self._capacity - 1)))
            hover_idx = max(0, min(n_pts - 1, hover_idx))

        for s in self._series:
            if not s.values:
                continue
            pts = [point_at(i, v) for i, v in enumerate(s.values)]

            path = QPainterPath()
            path.moveTo(pts[0])
            for i in range(len(pts) - 1):
                p0 = pts[i - 1] if i > 0 else pts[0]
                p1, p2 = pts[i], pts[i + 1]
                p3 = pts[i + 2] if i + 2 < len(pts) else p2
                cp1 = QPointF(p1.x() + (p2.x() - p0.x()) / 6.0,
                              p1.y() + (p2.y() - p0.y()) / 6.0)
                cp2 = QPointF(p2.x() - (p3.x() - p1.x()) / 6.0,
                              p2.y() - (p3.y() - p1.y()) / 6.0)
                path.cubicTo(cp1, cp2, p2)

            if s.fill:
                fill_path = QPainterPath(path)
                fill_path.lineTo(pts[-1].x(), rect.bottom())
                fill_path.lineTo(pts[0].x(), rect.bottom())
                fill_path.closeSubpath()
                grad = QLinearGradient(0, rect.top(), 0, rect.bottom())
                grad.setColorAt(0.0, _qcolor(s.color.name(), 96))
                grad.setColorAt(1.0, _qcolor(s.color.name(), 8))
                p.fillPath(fill_path, QBrush(grad))

            pen = QPen(s.color, s.width if not self._compact else max(1.4, s.width - 0.6))
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            p.drawPath(path)

        # hover crosshair + dots + tooltip
        if hover_idx is not None:
            cx = point_at(hover_idx, self._series[0].values[hover_idx]).x()
            p.setPen(QPen(_qcolor("#ffffff", 70), 1, Qt.PenStyle.DashLine))
            p.drawLine(QPointF(cx, rect.top()), QPointF(cx, rect.bottom()))
            for s in self._series:
                if hover_idx < len(s.values):
                    pt = point_at(hover_idx, s.values[hover_idx])
                    p.setPen(QPen(_qcolor(BG), 3))
                    p.setBrush(s.color)
                    p.drawEllipse(pt, 3.4, 3.4)
                    p.setPen(QPen(s.color, 1.6))
                    p.setBrush(Qt.BrushStyle.NoBrush)
                    p.drawEllipse(pt, 3.4, 3.4)
            self._draw_tooltip(p, rect, hover_idx, cx)
        p.end()

    def _draw_tooltip(self, p: QPainter, rect: QRectF, idx: int, cx: float):
        lines = []
        for s in self._series:
            if idx < len(s.values):
                name = f"{s.label}: " if s.label else ""
                lines.append(f"{name}{s.fmt(s.values[idx])}")
        if not lines:
            return
        font = QFont(self.font())
        font.setPixelSize(11)
        p.setFont(font)
        fm = p.fontMetrics()
        tw = max(fm.horizontalAdvance(t) for t in lines) + 18
        th = len(lines) * (fm.height() + 2) + 10
        x = cx + 12
        if x + tw > self.width() - 4:
            x = cx - tw - 12
        y = rect.top() + 4
        box = QRectF(x, y, tw, th)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(QPen(_qcolor(BORDER), 1))
        p.setBrush(QColor("#0b0e14f0"))
        p.drawRoundedRect(box, 7, 7)
        p.setPen(QPen(_qcolor(TEXT), 1))
        for i, t in enumerate(lines):
            p.drawText(QRectF(x + 9, y + 5 + i * (fm.height() + 2), tw - 14,
                              fm.height()), Qt.AlignmentFlag.AlignLeft |
                       Qt.AlignmentFlag.AlignVCenter, t)


# ---------------------------------------------------------------------------
# Stat card (glass card with accent stripe + embedded mini chart)
# ---------------------------------------------------------------------------

class StatCard(QFrame):
    def __init__(self, title: str, accent: str = CPU, subtitle: str = "",
                 chart_height: int = 46, parent=None):
        super().__init__(parent)
        self.setObjectName("StatCard")
        self._accent = accent
        self.setMinimumHeight(118)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 10)
        lay.setSpacing(4)

        head = QHBoxLayout()
        head.setSpacing(6)
        self._dot = QLabel("●")
        self._dot.setStyleSheet(f"color: {accent}; font-size: 9px;")
        self._title = QLabel(title.upper())
        self._title.setObjectName("CardTitle")
        head.addWidget(self._dot)
        head.addWidget(self._title)
        head.addStretch(1)
        self._badge = QLabel("")
        self._badge.setObjectName("Muted")
        head.addWidget(self._badge)
        lay.addLayout(head)

        self._value = QLabel("--")
        self._value.setObjectName("CardValue")
        lay.addWidget(self._value)

        self._subtitle = QLabel(subtitle)
        self._subtitle.setObjectName("Muted")
        self._subtitle.setWordWrap(False)
        lay.addWidget(self._subtitle)

        self._chart = SmoothChart(height=chart_height, compact=True)
        lay.addWidget(self._chart)

        self._progress = QProgressBar()
        self._progress.setObjectName("CardProgress")
        self._progress.setTextVisible(False)
        self._progress.setFixedHeight(8)
        self._progress.setRange(0, 1000)
        self._progress.setVisible(False)
        lay.addWidget(self._progress)
        lay.addStretch(1)

    # -- api ------------------------------------------------------------------
    def set_value(self, text: str) -> None:
        self._value.setText(text)

    def set_subtitle(self, text: str) -> None:
        self._subtitle.setText(text)

    def set_badge(self, text: str) -> None:
        self._badge.setText(text)

    def use_chart(self, on: bool = True) -> None:
        self._chart.setVisible(on)
        self._progress.setVisible(not on)

    def set_progress(self, fraction: float, color: str | None = None) -> None:
        self.use_chart(False)
        c = color or self._accent
        self._progress.setStyleSheet(
            f"QProgressBar#CardProgress {{ border: none; border-radius: 4px;"
            f" background: #ffffff14; }}"
            f"QProgressBar#CardProgress::chunk {{ border-radius: 4px;"
            f" background: {c}; }}")
        self._progress.setValue(int(max(0.0, min(1.0, fraction)) * 1000))

    def add_series(self, values, color: str | None = None, label: str = "",
                   fmt=None, fill: bool = True, width: float = 2.0):
        return self._chart.add_series(values, color or self._accent, label,
                                      fmt, fill, width)

    def set_series(self, values, color: str | None = None, label: str = "",
                   fmt=None, fill: bool = True, width: float = 2.0):
        """Replace all chart series with a single one."""
        self._chart.clear_series()
        return self.add_series(values, color, label, fmt, fill, width)

    def paintEvent(self, event):
        super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        r = self.rect()
        # accent stripe along the top edge (inside the rounded border)
        stripe = QRectF(r.left() + 14, r.top() + 1, r.width() - 28, 3)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(_qcolor(self._accent, 210))
        p.drawRoundedRect(stripe, 1.5, 1.5)
        # subtle glass highlight
        p.setPen(QPen(_qcolor("#ffffff", 10), 1))
        p.drawLine(r.left() + 14, r.top() + 1, r.right() - 14, r.top() + 1)
        p.end()


# ---------------------------------------------------------------------------
# Link status pill
# ---------------------------------------------------------------------------

class LinkStatusPill(QFrame):
    def __init__(self, parent=None, big: bool = False):
        super().__init__(parent)
        self.setObjectName("LinkPill")
        self._level = "red"
        self._speed = None
        self._duplex = None
        self._iface = ""
        self._big = big

        lay = QHBoxLayout(self)
        lay.setContentsMargins(16, 8, 18, 8)
        lay.setSpacing(10)
        self._dot = QLabel("●")
        self._dot.setStyleSheet("color: #f87171; font-size: 12px;")
        self._text = QLabel("LINK DOWN")
        self._text.setObjectName("PillText")
        f = QFont(self._text.font())
        f.setBold(True)
        f.setPixelSize(15 if big else 12)
        self._text.setFont(f)
        lay.addWidget(self._dot)
        lay.addWidget(self._text)
        lay.addStretch(1)
        self._meta = QLabel("")
        self._meta.setObjectName("Muted")
        lay.addWidget(self._meta)

        self._apply_style()

    def _apply_style(self):
        color = LINK_COLORS[self._level]
        radius = "18px" if self._big else "14px"
        self.setStyleSheet(
            f"QFrame#LinkPill {{ background: {_rgba(color, 26)};"
            f" border: 1px solid {_rgba(color, 120)};"
            f" border-radius: {radius};}}")
        self._dot.setStyleSheet(f"color: {color}; font-size: {'13px' if self._big else '11px'};")

    def set_state(self, speed_mbps, duplex=None, iface: str = "",
                  carrier=None) -> None:
        self._speed = speed_mbps
        self._duplex = duplex
        self._iface = iface or ""
        self._level = classify_link_speed(speed_mbps, carrier)
        self._apply_style()

        if self._level == "red":
            self._text.setText("LINK DOWN")
        else:
            try:
                s = float(speed_mbps)
            except (TypeError, ValueError):
                s = 0.0
            if s >= 1000:
                self._text.setText(f"{s / 1000.0:.2f} Gb/s".replace(".00 ", " "))
                if s == 2500:
                    self._text.setText("2.5 Gb/s")
                elif s == 1000:
                    self._text.setText("1.0 Gb/s")
            else:
                self._text.setText(f"{s:.0f} Mb/s")
        meta_bits = []
        if self._iface:
            meta_bits.append(self._iface)
        if self._duplex:
            meta_bits.append(f"{self._duplex} duplex")
        self._meta.setText(" · ".join(meta_bits))

    def level(self) -> str:
        return self._level


def _hex_rgb(hex_str: str) -> str:
    c = QColor(hex_str)
    return f"{c.red()},{c.green()},{c.blue()}"


def _rgba(hex_str: str, alpha: int) -> str:
    c = QColor(hex_str)
    return f"rgba({c.red()},{c.green()},{c.blue()},{alpha})"


# ---------------------------------------------------------------------------
# Per-core utilization grid
# ---------------------------------------------------------------------------

class CoreGrid(QWidget):
    def __init__(self, cores: int = 16, columns: int = 2, parent=None):
        super().__init__(parent)
        self._values: list[float] = [0.0] * cores
        self._columns = columns
        self.setMinimumHeight(24 * ((cores + columns - 1) // columns) + 8)

    def set_values(self, values: list[float]) -> None:
        self._values = list(values)
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        n = len(self._values)
        if n == 0:
            p.end()
            return
        rows = (n + self._columns - 1) // self._columns
        col_w = self.width() / self._columns
        row_h = self.height() / rows
        font = QFont(self.font())
        font.setPixelSize(10)
        p.setFont(font)
        fm = p.fontMetrics()

        for i, v in enumerate(self._values):
            col, row = i % self._columns, i // self._columns
            x0 = col * col_w + 4
            y0 = row * row_h + 2
            w = col_w - 12
            h = row_h - 6
            # label
            p.setPen(QPen(_qcolor(MUTED), 1))
            p.drawText(QRectF(x0, y0, 26, h),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       f"C{i}")
            bar_x = x0 + 28
            bar_w = w - 28 - 40
            bar = QRectF(bar_x, y0 + h / 2 - 4, bar_w, 8)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(_qcolor("#ffffff", 16))
            p.drawRoundedRect(bar, 4, 4)
            frac = max(0.0, min(1.0, v / 100.0))
            color = CPU if v < 70 else (WARN if v < 88 else "#ef4444")
            if frac > 0.005:
                fill = QRectF(bar.left(), bar.top(), max(8, bar_w * frac), bar.height())
                p.setBrush(QColor(color))
                p.drawRoundedRect(fill, 4, 4)
            p.setPen(QPen(_qcolor(TEXT), 1))
            p.drawText(QRectF(bar_x + bar_w + 6, y0, 36, h),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       f"{v:.0f}%")
        p.end()


# ---------------------------------------------------------------------------
# Stacked memory breakdown bar
# ---------------------------------------------------------------------------

class StackedBar(QWidget):
    """Used / cached / free / swap segmented bar with legend."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._segments: list[tuple[str, float, str]] = []  # label, value(bytes), color
        self.setMinimumHeight(64)

    def set_segments(self, segments: list[tuple[str, float, str]]) -> None:
        self._segments = segments
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        total = sum(v for _, v, _ in self._segments) or 1.0
        legend_font = QFont(self.font())
        legend_font.setPixelSize(11)
        p.setFont(legend_font)
        fm = p.fontMetrics()

        # bar occupies top ~26px, legend below
        bar_h = 18
        bar = QRectF(0, 2, self.width(), bar_h)
        p.setPen(Qt.PenStyle.NoPen)
        x = bar.left()
        radius = 9
        # rounded background clip via path
        clip = QPainterPath()
        clip.addRoundedRect(bar, radius, radius)
        p.setClipPath(clip)
        for label, value, color in self._segments:
            if value <= 0:
                continue
            seg_w = bar.width() * (value / total)
            p.setBrush(QColor(color))
            p.drawRect(QRectF(x, bar.top(), seg_w + 0.5, bar.height()))
            x += seg_w
        p.setClipping(False)

        # legend
        ly = bar_h + 10
        lx = 0
        for label, value, color in self._segments:
            dot = QRectF(lx, ly + fm.height() / 2 - 4, 8, 8)
            p.setBrush(QColor(color))
            p.drawEllipse(dot)
            text = f"{label}  {value / 1024 ** 3:.1f} GB"
            p.setPen(QPen(_qcolor(TEXT), 1))
            p.drawText(QRectF(lx + 13, ly, 400, fm.height() + 4),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, text)
            lx += 13 + fm.horizontalAdvance(text) + 22
        p.end()


# ---------------------------------------------------------------------------
# Stylesheet
# ---------------------------------------------------------------------------

def build_qss() -> str:
    return f"""
    QWidget {{
        background: {BG};
        color: {TEXT};
        font-family: 'Inter', 'Cantarell', 'Noto Sans', 'Segoe UI', sans-serif;
        font-size: 13px;
    }}
    QWidget#TabHost {{ background: transparent; }}
    QFrame#StatCard, QFrame#Panel {{
        background: {CARD};
        border: 1px solid {BORDER};
        border-radius: 14px;
    }}
    QFrame#Panel {{ border-radius: 14px; }}
    QLabel {{ background: transparent; border: none; }}
    QLabel#CardTitle {{ color: {MUTED}; font-size: 11px; font-weight: 700;
                        letter-spacing: 1.2px; }}
    QLabel#CardValue {{ font-size: 25px; font-weight: 800; }}
    QLabel#Muted {{ color: {MUTED}; font-size: 11px; }}
    QLabel#SectionTitle {{ font-size: 15px; font-weight: 700; }}
    QLabel#PillText {{ color: {TEXT}; }}
    QLabel#Huge {{ font-size: 34px; font-weight: 800; }}

    QWidget#Sidebar {{
        background: {CARD};
        border-right: 1px solid {BORDER};
    }}
    QLabel#AppTitle {{ font-size: 17px; font-weight: 800; }}
    QLabel#AppSub {{ color: {MUTED}; font-size: 10px; }}

    QPushButton#Nav {{
        background: transparent;
        border: 1px solid transparent;
        border-radius: 10px;
        padding: 7px 10px;
        text-align: left;
        color: {TEXT};
        font-size: 13px;
    }}
    QPushButton#Nav:hover {{ background: rgba(255,255,255,0.05); }}
    QPushButton#Nav:checked {{
        background: {CARD2};
        border: 1px solid {BORDER};
    }}

    QWidget#TopBar {{ background: {BG}; }}
    QLineEdit#Search {{
        background: {CARD};
        border: 1px solid {BORDER};
        border-radius: 10px;
        padding: 6px 12px;
        color: {TEXT};
        selection-background-color: {VRAM};
        selection-color: #0b0e14;
    }}
    QLineEdit#Search:focus {{ border: 1px solid {VRAM}; }}

    QComboBox {{
        background: {CARD};
        border: 1px solid {BORDER};
        border-radius: 10px;
        padding: 5px 10px;
        color: {TEXT};
    }}
    QComboBox:hover {{ border-color: #3a4356; }}
    QComboBox::drop-down {{ border: none; width: 22px; }}
    QComboBox QAbstractItemView {{
        background: {CARD};
        border: 1px solid {BORDER};
        border-radius: 8px;
        color: {TEXT};
        selection-background-color: {CARD2};
        outline: none;
    }}

    QPushButton#ToolButton {{
        background: {CARD};
        border: 1px solid {BORDER};
        border-radius: 10px;
        padding: 6px 14px;
        color: {TEXT};
        font-weight: 600;
    }}
    QPushButton#ToolButton:hover {{ background: {CARD2}; border-color: #3a4356; }}
    QPushButton#ToolButton:checked {{
        background: {_rgba(VRAM, 40)};
        border-color: {_rgba(VRAM, 140)};
        color: {TEXT};
    }}
    QPushButton#Danger {{
        background: {_rgba(CPU, 30)};
        border: 1px solid {_rgba(CPU, 110)};
        border-radius: 10px;
        padding: 6px 14px;
        color: {TEXT};
        font-weight: 700;
    }}
    QPushButton#Danger:hover {{ background: {_rgba(CPU, 60)}; }}
    QPushButton#Danger:disabled {{ color: {MUTED};
        background: {CARD}; border-color: {BORDER}; }}

    QTableWidget {{
        background: {CARD};
        alternate-background-color: #1b2029;
        border: 1px solid {BORDER};
        border-radius: 12px;
        gridline-color: #202634;
        color: {TEXT};
        selection-background-color: {_rgba(VRAM, 60)};
        selection-color: {TEXT};
    }}
    QTableWidget::item {{ padding: 3px 8px; border: none; }}
    QHeaderView::section {{
        background: {CARD2};
        color: {MUTED};
        padding: 7px 8px;
        border: none;
        border-bottom: 1px solid {BORDER};
        font-weight: 700;
        font-size: 11px;
    }}
    QTableWidget::separator {{ width: 0px; height: 0px; }}

    QScrollBar:vertical {{
        background: transparent; width: 10px; margin: 2px;
    }}
    QScrollBar::handle:vertical {{
        background: #333b4d; border-radius: 5px; min-height: 30px;
    }}
    QScrollBar::handle:vertical:hover {{ background: #414b61; }}
    QScrollBar::add-line, QScrollBar::sub-line {{ height: 0px; width: 0px; }}
    QScrollBar::add-page, QScrollBar::sub-page {{ background: none; }}
    QScrollBar:horizontal {{
        background: transparent; height: 10px; margin: 2px;
    }}
    QScrollBar::handle:horizontal {{
        background: #333b4d; border-radius: 5px; min-width: 30px;
    }}

    QProgressBar#CardProgress {{
        border: none; border-radius: 4px; background: rgba(255,255,255,0.08);
    }}
    QProgressBar#CardProgress::chunk {{ border-radius: 4px; }}

    QMenu {{
        background: {CARD};
        border: 1px solid {BORDER};
        border-radius: 8px;
        padding: 4px;
    }}
    QMenu::item {{ padding: 5px 18px; border-radius: 6px; }}
    QMenu::item:selected {{ background: {CARD2}; }}
    """