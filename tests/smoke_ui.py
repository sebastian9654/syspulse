"""Offscreen Qt smoke test: instantiate MainWindow, switch through every tab,
verify charts render without exceptions, and exit cleanly."""
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from PyQt6.QtCore import QTimer  # noqa: E402
from PyQt6.QtWidgets import QApplication, QWidget  # noqa: E402

from syspulse.app import TABS, MainWindow  # noqa: E402
from syspulse import widgets as W  # noqa: E402


def render_widget(widget: QWidget) -> None:
    """Force a paint of the widget (and its chart children) offscreen."""
    widget.grab()  # renders to a pixmap -> triggers paintEvent
    for child in widget.findChildren(W.SmoothChart):
        child.grab()


def main() -> int:
    app = QApplication(sys.argv[:1])
    app.setStyleSheet(W.build_qss())

    win = MainWindow()
    win.show()

    state = {"done": False, "ok": False}

    def finish(ok: bool):
        if state["done"]:
            return
        state["done"] = True
        state["ok"] = ok
        win.close()
        app.quit()

    steps = [(name,) for name in TABS]

    def steps_iter():
        if not steps:
            finish(True)
            return
        (name,) = steps.pop(0)
        try:
            win.open_tab(name)
            app.processEvents()
            current = win.stack.currentWidget()
            assert current is win.tabs[name], f"stack did not switch to {name}"
            render_widget(current)
            # exercise the search-filter path too
            win.search.setText("chr")
            app.processEvents()
            win.search.clear()
            app.processEvents()
        except Exception as exc:  # noqa: BLE001
            print(f"SMOKE FAIL on tab '{name}': {exc!r}", file=sys.stderr)
            import traceback
            traceback.print_exc()
            finish(False)
            return
        QTimer.singleShot(30, steps_iter)

    # standalone widget sanity + badge classification
    try:
        card = W.StatCard("Test", W.CPU)
        card.set_value("42%")
        card.add_series(list(range(30)), W.CPU, "x")
        card.grab()
        pill = W.LinkStatusPill(big=True)
        for speed, expected in ((2500, "green"), (1000, "blue"),
                                (100, "orange"), (-1, "red")):
            pill.set_state(speed, "full", "enp8s0")
            assert pill.level() == expected, \
                f"pill({speed}) -> {pill.level()} != {expected}"
        pill.grab()
    except Exception as exc:  # noqa: BLE001
        print(f"SMOKE FAIL (widgets): {exc!r}", file=sys.stderr)
        import traceback
        traceback.print_exc()
        return 1

    # give the sampler thread time for a first snapshot, then walk all tabs
    QTimer.singleShot(1200, steps_iter)
    QTimer.singleShot(30000, lambda: finish(False))  # safety net

    app.exec()
    if not state["ok"]:
        print("SMOKE FAIL: did not complete cleanly", file=sys.stderr)
        return 1
    print("SMOKE OK: all tabs rendered offscreen, exit clean")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())