#!/usr/bin/env python3
"""
MATLAB Remote Dashboard
=======================
Launch, watch and stop MATLAB jobs on one or more remote Linux servers - with buttons.

    python3 mrdash.py            normal use (a second start just brings the open window forward)
    python3 mrdash.py --local    test mode: the "server" is this PC (nothing is saved)
                              (to keep this PC next to your servers: Settings -> Servers -> Add this PC)
    python3 mrdash.py --version  print the version
    python3 mrdash.py --askpass  (used by ssh itself: shows its yes/no or password question)

All server communication lives in backend.py; this file is only the window.
"""
from __future__ import annotations

import copy
import dataclasses
import getpass
import html
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import queue
import sys
import threading
import time
import traceback

from PySide6.QtCore import (QEvent, QEventLoop, QItemSelectionModel, QObject,
                            QSettings, QSize, QTimer, QUrl, Qt, Signal)
from PySide6.QtGui import (QAction, QColor, QCursor, QDesktopServices, QFont, QFontDatabase,
                           QFontMetrics, QGuiApplication, QIcon, QKeySequence, QPainter, QPalette, QShortcut,
                           QTextCharFormat, QTextCursor, QTextDocument)
from PySide6.QtNetwork import QLocalServer, QLocalSocket
import shiboken6
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog,
                               QDialogButtonBox, QFileDialog, QFormLayout, QFrame, QGridLayout,
                               QGroupBox, QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit,
                               QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox,
                               QPlainTextEdit, QProgressBar, QProgressDialog, QPushButton,
                               QRadioButton, QScrollArea, QSizePolicy, QSpinBox, QSplitter,
                               QStackedWidget, QStyle, QStyleOptionTabWidgetFrame, QTabBar, QTableWidget,
                               QTableWidgetItem, QTabWidget, QTextBrowser, QToolBar, QToolButton, QVBoxLayout, QWidget,
                               QKeySequenceEdit)

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import backend as B  # noqa: E402

ACTIVE = ("running", "stopping", "starting", "queued", "paused")
RERUNNABLE = ("failed", "killed", "lost")     # "Run again" on a sweep starts these
STATUS_STYLE = {          # colour, text shown in the table
    "queued":   ("#7c3aed", "⏸  queued"),
    "paused":   ("#a855f7", "⏸  paused"),
    "running":  ("#2563eb", "▶  running"),
    "starting": ("#2563eb", "…  starting"),
    "stopping": ("#d97706", "■  stopping…"),
    "finished": ("#16a34a", "✔  finished"),
    "failed":   ("#dc2626", "✖  failed"),
    "killed":   ("#d97706", "■  stopped"),
    "lost":     ("#6b7280", "?  lost"),
}
GREEN, RED, GREY = "#16a34a", "#dc2626", "#9ca3af"
OFFLINE_RETRY_S = 30
UPDATE_EVERY_S = 24 * 3600       # look for a new version once a day ...
UPDATE_TICK_MS = 3600 * 1000     # ... (every hour: is it time yet? also retries after being offline)
STATUS_ORDER = {s: i for i, s in enumerate(("running", "starting", "queued", "paused", "stopping", "failed",
                                             "lost", "killed", "finished"))}
STATUS_FILTERS = [("All jobs", None), ("Active (running / queued)", set(ACTIVE)),
                  ("Finished", {"finished"}), ("Failed", {"failed", "lost"}), ("Stopped", {"killed"})]
LOG_SUGGESTIONS = ["", "{script}_{date}.log", "{script}_{value}_{date}.log", "{script}_{sweep}.log",
                   "{label}_{id}.log"]
LOG_HELP = ("The log file's name. Empty = inside the job record folder (~/.mrdash_jobs/<id>/log).\n\n"
            "Placeholders:\n"
            "  {script}  script name without .m      {label}  the job label\n"
            "  {value}   the sweep value(s), e.g. 4 (several: 4_QPSK)\n"
            "  {sweep}   names and values, e.g. EbN0dB=4\n"
            "  {server}  server name                  {id}     the job id\n"
            "  {date}    start date-time (20261105-143000)\n\n"
            "In a sweep without {value}, {sweep} or {id}, each job gets its own log anyway\n"
            "(_<value> is added before .log).\n"
            "A log file you name yourself is kept when you Remove the job from the list.")
LOG_DIR_HELP = ("The folder the log file goes in. Empty = the working folder.\n"
                "A relative folder (e.g. logs) is inside the working folder. It is created if missing.")
ON_FINISH_HELP = ("Shell lines run ON THE SERVER when a job ends - even while this app is closed.\n"
                  "Variables: $MRDASH_MESSAGE (one-line summary), $MRDASH_STATUS (finished / failed / stopped),\n"
                  "$MRDASH_EXIT, $MRDASH_LABEL, $MRDASH_ID, $MRDASH_HOST, $MRDASH_FOLDER, $MRDASH_LOG, $MRDASH_RUNTIME (seconds).\n\n"
                  "Example (phone notification with the free ntfy app):\n"
                  "  curl -s -d \"$MRDASH_MESSAGE\" ntfy.sh/my-secret-topic-name")


# --------------------------------------------------------------------------
# Little helpers
# --------------------------------------------------------------------------
def fmt_bytes(n) -> str:
    if n is None:
        return ""
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def fmt_dur(sec) -> str:
    if sec is None or sec < 0:
        return ""
    s = int(sec)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if d:
        return f"{d}d {h:02d}h {m:02d}m"
    if h:
        return f"{h}h {m:02d}m"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def fmt_when(ts) -> str:
    if not ts:
        return ""
    lt, now = time.localtime(ts), time.localtime()
    if (lt.tm_year, lt.tm_yday) == (now.tm_year, now.tm_yday):
        return time.strftime("today %H:%M", lt)
    return time.strftime("%d %b %H:%M" if lt.tm_year == now.tm_year else "%d %b %Y", lt)


def clean_log(data: bytes) -> str:
    """MATLAB output as plain text: backspaces applied, -batch warning/error markers removed."""
    return B.clean_text(data.decode("utf-8", errors="replace"))


def update_steps() -> str:
    """How to install a new version, for the way this copy was installed (HTML)."""
    if HERE == "/usr/share/mrdash":           # from the .deb package
        return ("Download the <tt>.deb</tt> file, install it with a double-click or "
                "<tt>sudo apt install ./mrdash_…_all.deb</tt>, then restart this app.")
    return ("Download the <tt>.tar.gz</tt> file and unpack it, close this app, then run "
            "<tt>bash install.sh</tt> in its folder.")


def theme_icon(name: str, fallback: QStyle.StandardPixmap) -> QIcon:
    ic = QIcon.fromTheme(name)
    return ic if not ic.isNull() else QApplication.style().standardIcon(fallback)


def dot(color: str) -> str:
    return f"<span style='color:{color}'>●</span>"


def first_line(text: str, limit: int = 110) -> str:
    line = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    return line if len(line) <= limit else line[:limit - 1] + "…"


def job_name(j: dict) -> str:
    if j.get("label"):
        return j["label"]
    script = B.script_from_stmt(j.get("stmt", ""))
    if script:
        return posixpath.basename(script)
    s = j.get("stmt", "")
    return s if len(s) <= 50 else s[:47] + "…"


def split_command(text: str) -> list[str]:
    """'gnome-terminal --' -> ['gnome-terminal', '--'] (a forgotten quote is no error)"""
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def short_list(lines: list[str], most: int = 12) -> str:
    """The lines for a question - only the first ones, so that the window fits the screen."""
    more = [f"  … and {len(lines) - most} more"] if len(lines) > most else []
    return "\n".join(lines[:most] + more)


def find_terminal(custom: str) -> list[str] | None:
    if custom.strip():
        return split_command(custom)
    for name, prefix in (("ptyxis", ["ptyxis", "--"]), ("gnome-terminal", ["gnome-terminal", "--"]),
                         ("kgx", ["kgx", "--"]), ("konsole", ["konsole", "-e"]),
                         ("xfce4-terminal", ["xfce4-terminal", "-x"]), ("tilix", ["tilix", "-e"]),
                         ("x-terminal-emulator", ["x-terminal-emulator", "-e"]),
                         ("xterm", ["xterm", "-e"])):
        if shutil.which(name):
            return prefix
    return None


def find_file_manager(custom: str) -> list[str] | None:
    """A file manager that opens sftp:// folders itself (via GVfs or KIO).

    Started directly, because many desktops have no default app registered for
    sftp:// links, and then the system's "Open with" lookup finds nothing."""
    if custom.strip():
        return split_command(custom)
    for name, prefix in (("nautilus", ["nautilus", "--new-window"]), ("nemo", ["nemo"]),
                         ("caja", ["caja"]), ("dolphin", ["dolphin", "--new-window"]),
                         ("thunar", ["thunar"]), ("pcmanfm-qt", ["pcmanfm-qt"]),
                         ("pcmanfm", ["pcmanfm"])):
        if shutil.which(name):
            return prefix
    return None


def to_int(value, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def elide(text: str, limit: int) -> str:
    """'/usr/local/MATLAB/R2024b/bin/matlab' -> '…/R2024b/bin/matlab' (keeps the end)."""
    return text if len(text) <= limit else "…" + text[-(limit - 1):]


# --------------------------------------------------------------------------
# Windows: always fully on the screen
# --------------------------------------------------------------------------
def screen_of(w: QWidget):
    ref = w.parentWidget() or w
    scr = ref.screen() if ref.isVisible() else None
    return scr or QGuiApplication.primaryScreen()


def fit_to_screen(w: QWidget, width: int, height: int, frac: float = 0.9) -> None:
    """Resize to width x height, but at most `frac` of the screen (small laptop screens)."""
    scr = screen_of(w)
    if scr is None:
        w.resize(width, height)
        return
    a = scr.availableGeometry()
    w.resize(min(width, int(a.width() * frac)), min(height, int(a.height() * frac)))
    if w.isVisible():                      # grown while open: keep it on the screen
        g = w.frameGeometry()
        dx = min(0, a.right() - g.right()) or max(0, a.left() - g.left())
        dy = min(0, a.bottom() - g.bottom()) or max(0, a.top() - g.top())
        if dx or dy:
            w.move(w.x() + dx, w.y() + dy)


class Surface(QFrame):
    """The raised panel that a tab page sits on (as in Settings), drawn by the current style -
    so it matches in light and dark themes. Windows put their content on one, which makes the
    input fields stand out from the background."""

    MARGIN = 9

    def __init__(self, parent: QWidget | None = None, margin: int | None = None):
        super().__init__(parent)
        self.margin = self.MARGIN if margin is None else margin

    def paintEvent(self, ev):
        opt = QStyleOptionTabWidgetFrame()
        opt.initFrom(self)
        opt.lineWidth = self.style().pixelMetric(QStyle.PixelMetric.PM_DefaultFrameWidth, None, self)
        opt.shape = QTabBar.Shape.RoundedNorth
        opt.tabBarSize = QSize(0, 0)                 # no tabs: a closed frame all around
        p = QPainter(self)
        self.style().drawPrimitive(QStyle.PrimitiveElement.PE_FrameTabWidget, opt, p, self)

    def vbox(self) -> QVBoxLayout:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(self.margin, self.margin, self.margin, self.margin)
        return lay


def text_height(edit: QPlainTextEdit, lines: int) -> int:
    """Height of a text box that shows `lines` full lines in its own font (any font size)."""
    fm = QFontMetrics(edit.font())
    return int(fm.lineSpacing() * lines + 2 * edit.document().documentMargin()
               + 2 * edit.frameWidth() + 4)


def comfortable_size(avail, width: int = 1280, height: int = 820, frac: float = 0.8) -> tuple[int, int]:
    """A main-window size that leaves room around it: at most `frac` of the free screen area."""
    return min(width, int(avail.width() * frac)), min(height, int(avail.height() * frac))


def center_on(w: QWidget, avail) -> None:
    """Centre a window in a screen area. (On Wayland the compositor places windows itself;
    GNOME centres new ones anyway, so this only matters on X11.)"""
    g = w.frameGeometry()
    g.moveCenter(avail.center())
    w.move(g.topLeft())


# --------------------------------------------------------------------------
# Dialogs that can be moved on their own
# --------------------------------------------------------------------------
# GNOME (and others) glue a *modal* dialog to its parent window: it cannot be moved apart
# from the main window. exec_free() shows the big dialogs (New job, Settings, the server
# file browser) as ordinary windows instead - still kept above the main window, but free
# to move anywhere, also to another monitor - and keeps them modal inside the app: while
# one is open, clicks and keys meant for the app's other windows are ignored.
_GUARDED = frozenset({
    QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease, QEvent.Type.MouseButtonDblClick,
    QEvent.Type.Wheel, QEvent.Type.KeyPress, QEvent.Type.KeyRelease, QEvent.Type.ShortcutOverride,
    QEvent.Type.Shortcut, QEvent.Type.ContextMenu, QEvent.Type.DragEnter, QEvent.Type.DragMove,
    QEvent.Type.Drop, QEvent.Type.Close, QEvent.Type.TouchBegin, QEvent.Type.TabletPress})
_free_dialogs: list["_InputGuard"] = []          # open exec_free() dialogs, innermost last


class _InputGuard(QObject):
    def __init__(self, dlg: QDialog):
        super().__init__(dlg)
        self.dlg = dlg

    def allowed(self, obj) -> bool:
        """Input for the dialog itself, its child windows, menus/drop-downs and real modal
        message boxes goes through; everything else (the main window...) is held back."""
        o = obj
        while o is not None:
            if o is self.dlg:
                return True
            if isinstance(o, QWidget) and o.isWindow() and (
                    o.isModal() or o.windowType() in (Qt.WindowType.Popup, Qt.WindowType.ToolTip)):
                return True
            o = o.parent()
        return False

    def eventFilter(self, obj, ev):
        if ev.type() not in _GUARDED or not _free_dialogs or _free_dialogs[-1] is not self:
            return False
        if not isinstance(obj, (QWidget, QAction, QShortcut)):
            return False                   # e.g. the QWindow layer: its widget is checked next
        if not self.dlg.isVisible() or self.allowed(obj):
            return False
        if ev.type() == QEvent.Type.Close:
            ev.ignore()                    # the main window's [x] waits until the dialog is closed
        if ev.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.Close):
            QTimer.singleShot(0, self.wake)
        return True

    def wake(self):
        if self.dlg.isVisible():
            self.dlg.raise_()
            self.dlg.activateWindow()


def exec_free(dlg: QDialog) -> int:
    """Like dlg.exec(), but the dialog can be moved on its own (see above)."""
    app = QApplication.instance()
    dlg.setWindowModality(Qt.WindowModality.NonModal)
    dlg.setResult(0)
    guard = _InputGuard(dlg)
    loop = QEventLoop()
    dlg.finished.connect(loop.quit)
    _free_dialogs.append(guard)
    app.installEventFilter(guard)
    try:
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        if dlg.isVisible():
            loop.exec()
    finally:
        app.removeEventFilter(guard)
        _free_dialogs.remove(guard)
        dlg.finished.disconnect(loop.quit)
    return dlg.result()


def busy_dialog(parent: QWidget, title: str, text: str) -> QProgressDialog:
    """A small 'please wait' window (no cancel button) for uploads and downloads."""
    prog = QProgressDialog(text, None, 0, 0, parent)
    prog.setWindowTitle(title)
    prog.setWindowModality(Qt.WindowModality.WindowModal)
    prog.setMinimumDuration(0)
    prog.show()
    return prog


# --------------------------------------------------------------------------
# Run slow things (SSH calls) in background threads, results back in the GUI
# --------------------------------------------------------------------------
class _Signal(QObject):
    result = Signal(bool, object)


class _Task:
    def __init__(self, fn, args, kwargs, sig):
        self.fn, self.args, self.kwargs, self.sig = fn, args, kwargs, sig

    def run(self):
        try:
            res, ok = self.fn(*self.args, **self.kwargs), True
        except Exception as exc:          # handed to the error callback
            res, ok = exc, False
        try:
            self.sig.result.emit(ok, res)
        except RuntimeError:              # the app was closed while this was running
            pass


class WorkerPool:
    """Background threads for the slow work (ssh, bash). Plain Python daemon threads, not Qt's
    QThreadPool: when a QThreadPool is deleted (window closed, app quitting) it waits for its
    threads while holding Python's lock, and a thread still running Python then can never
    finish - the window froze (seen with PySide6 6.12.1). These need no waiting at all."""

    def __init__(self, n: int = 6):
        self._q: queue.SimpleQueue = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._max, self._threads = max(1, n), 0
        self._open = 0                    # tasks that wait or run

    def setMaxThreadCount(self, n: int):
        self._max = max(1, int(n))

    def maxThreadCount(self) -> int:
        return self._max

    def start(self, task: "_Task"):
        with self._lock:
            self._open += 1
            if self._threads < min(self._open, self._max):
                self._threads += 1
                threading.Thread(target=self._work, name="mrdash-worker", daemon=True).start()
        self._q.put(task)

    def _work(self):
        while True:
            task = self._q.get()
            try:
                task.run()
            except Exception:             # run() reports its own errors; never lose a thread
                B.log.exception("background task failed")
            with self._lock:
                self._open -= 1


class Async(QObject):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.pool = WorkerPool(6)
        self._alive = set()

    def run(self, fn, *args, done=None, error=None, **kwargs):
        sig = _Signal()                   # created in the GUI thread -> callbacks run there
        self._alive.add(sig)

        def finish(ok, payload, sig=sig):
            QTimer.singleShot(0, lambda: self._alive.discard(sig))
            if not shiboken6.isValid(self):   # its window was closed meanwhile: nothing to update
                return
            cb = done if ok else error
            if cb:
                cb(payload)

        sig.result.connect(finish, Qt.ConnectionType.QueuedConnection)
        self.pool.start(_Task(fn, args, kwargs, sig))


# --------------------------------------------------------------------------
# Small widgets
# --------------------------------------------------------------------------
class Meter(QProgressBar):
    """A slim bar that turns orange/red when the server is busy."""

    def __init__(self, width=150):
        super().__init__()
        self.setRange(0, 1000)
        self.setFixedWidth(width)
        self.setFixedHeight(20)
        self.setTextVisible(True)
        self._color = None
        self.set(None, "…")

    def set(self, frac, text, warn=0.70, alarm=0.90):
        self.setValue(int(max(0.0, min(1.0, frac or 0.0)) * 1000))
        self.setFormat(text)
        color = "#7fb77e" if (frac or 0) < warn else ("#f2b14c" if frac < alarm else "#ec7a6f")
        if color != self._color:
            self._color = color
            self.setStyleSheet(
                "QProgressBar{border:1px solid palette(mid);border-radius:4px;"
                "background:palette(base);text-align:center;color:palette(text);}"
                f"QProgressBar::chunk{{background:{color};border-radius:3px;}}")


def tool_button(text: str, icon: QIcon, slot, tip: str = "", menu_items=None) -> QToolButton:
    """A button; with menu_items it is a split button: click = slot, ▾ = the other choices."""
    b = QToolButton()
    b.setText(text)
    b.setIcon(icon)
    b.setToolTip(tip)
    b.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
    b.clicked.connect(slot)
    if menu_items:
        m = QMenu(b)
        for label, fn in menu_items:
            m.addAction(label, fn)
        b.setMenu(m)
        b.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
    return b


def set_cell(t: QTableWidget, r: int, c: int, text: str, *, tip: str = "", fg: QColor | None = None,
             right: bool = False, bold: bool = False, data=None) -> QTableWidgetItem:
    """Update a cell in place (Qt only repaints what really changed - no flicker)."""
    it = t.item(r, c)
    if it is None:
        it = QTableWidgetItem()
        t.setItem(r, c, it)
    it.setText(text)
    it.setToolTip(tip)
    it.setTextAlignment((Qt.AlignmentFlag.AlignRight if right else Qt.AlignmentFlag.AlignLeft)
                        | Qt.AlignmentFlag.AlignVCenter)
    if fg is not None:
        it.setForeground(fg)
    else:
        it.setData(Qt.ItemDataRole.ForegroundRole, None)
    f = it.font()
    if f.bold() != bold:
        f.setBold(bold)
        it.setFont(f)
    it.setData(Qt.ItemDataRole.UserRole, data)
    return it


def make_table(columns: list[str]) -> QTableWidget:
    t = QTableWidget(0, len(columns))
    t.setHorizontalHeaderLabels(columns)
    t.verticalHeader().setVisible(False)
    t.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    t.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
    t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    t.setAlternatingRowColors(True)
    t.setWordWrap(False)
    t.setShowGrid(False)
    t.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
    h = t.horizontalHeader()
    h.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
    h.setStretchLastSection(True)
    h.setHighlightSections(False)
    t.verticalHeader().setDefaultSectionSize(26)
    return t


class ReorderList(QListWidget):
    """A list whose rows can be dragged into a new order."""
    reordered = Signal()

    def __init__(self):
        super().__init__()
        self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)

    def dropEvent(self, event):
        super().dropEvent(event)
        self.reordered.emit()


# --------------------------------------------------------------------------
# Per-server state kept by the window
# --------------------------------------------------------------------------
class ServerState:
    def __init__(self, srv: B.Server, local: bool):
        self.remote = B.Remote(srv, local=local)
        self.data = None          # latest poll
        self.prev = None          # poll before that (for CPU %)
        self.polling = False
        self.online = None        # None = not known yet
        self.error = ""
        self.next_poll = 0.0      # monotonic time; used to slow down retries when offline
        self.first_poll = True
        self.last_status: dict[str, str] = {}
        self.scanning = False     # a read of the job logs (warnings, errors) is running

    @property
    def srv(self) -> B.Server:
        return self.remote.srv

    @property
    def home(self) -> str | None:
        return (self.data or {}).get("home") or None


# --------------------------------------------------------------------------
# Remote file browser
# --------------------------------------------------------------------------
class RemoteBrowser(QDialog):
    def __init__(self, parent, async_, remote, start: str, pick: str = "file", title: str = ""):
        super().__init__(parent)
        self.async_, self.remote, self.pick = async_, remote, pick
        self.cwd, self.selected = start or "~", None
        self._open = True
        where = remote.srv.label
        self.setWindowTitle(title or {"file": f"Choose a MATLAB file on {where}",
                                      "dir": f"Choose a folder on {where}"}.get(
                                          pick, f"Choose a file or folder on {where}"))
        self.setSizeGripEnabled(True)
        fit_to_screen(self, 680, 540)
        outer = QVBoxLayout(self)
        panel = Surface()
        outer.addWidget(panel, 1)
        lay = panel.vbox()

        row = QHBoxLayout()
        self.b_up = QToolButton(icon=theme_icon("go-up", QStyle.StandardPixmap.SP_FileDialogToParent))
        self.b_up.setToolTip("Parent folder")
        self.b_home = QToolButton(icon=theme_icon("go-home", QStyle.StandardPixmap.SP_DirHomeIcon))
        self.b_home.setToolTip("Home folder")
        self.path = QLineEdit()
        row.addWidget(self.b_up)
        row.addWidget(self.b_home)
        row.addWidget(self.path, 1)
        lay.addLayout(row)

        self.list = QListWidget()
        self.list.setAlternatingRowColors(True)
        lay.addWidget(self.list, 1)

        row2 = QHBoxLayout()
        self.show_all = QCheckBox("Show all files" if pick == "file" else "Show files")
        if pick == "any":
            self.show_all.setChecked(True)
        self.show_hidden = QCheckBox("Show hidden")
        self.status = QLabel()
        self.status.setStyleSheet("color: palette(placeholder-text);")
        row2.addWidget(self.show_all)
        row2.addWidget(self.show_hidden)
        row2.addStretch(1)
        row2.addWidget(self.status)
        lay.addLayout(row2)

        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.button(QDialogButtonBox.StandardButton.Ok).setText(
            {"file": "Select this file", "dir": "Use this folder"}.get(pick, "Download the selected item"))
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        outer.addWidget(bb)

        self.b_up.clicked.connect(lambda: self.load(posixpath.dirname(self.cwd.rstrip("/")) or "/"))
        self.b_home.clicked.connect(lambda: self.load("~"))
        self.path.returnPressed.connect(lambda: self.load(self.path.text().strip() or "~"))
        self.list.itemDoubleClicked.connect(self._activated)
        self.show_all.toggled.connect(self._fill)
        self.show_hidden.toggled.connect(self._fill)
        self.entries = []
        self.load(self.cwd)

    def done(self, r):
        self._open = False
        super().done(r)

    def load(self, path: str):
        self.status.setText("Loading…")
        self.list.setEnabled(False)
        self.async_.run(self.remote.listdir, path, done=self._loaded, error=self._failed)

    def _loaded(self, res):
        if not self._open:
            return
        self.cwd, self.entries = res
        self.path.setText(self.cwd)
        self.list.setEnabled(True)
        self._fill()

    def _failed(self, exc):
        if not self._open:
            return
        self.list.setEnabled(True)
        self.status.setText("")
        QMessageBox.warning(self, "Cannot open folder", str(exc))
        self.path.setText(self.cwd)

    def _fill(self):
        self.list.clear()
        dir_icon = theme_icon("folder", QStyle.StandardPixmap.SP_DirIcon)
        file_icon = theme_icon("text-x-generic", QStyle.StandardPixmap.SP_FileIcon)
        hidden = self.show_hidden.isChecked()
        dirs = sorted((e for e in self.entries if e["type"] == "d"), key=lambda e: e["name"].lower())
        files = sorted((e for e in self.entries if e["type"] != "d"), key=lambda e: e["name"].lower())
        n = 0
        for e in dirs:
            if e["name"].startswith(".") and not hidden:
                continue
            it = QListWidgetItem(dir_icon, e["name"] + "/")
            it.setData(Qt.ItemDataRole.UserRole, e)
            self.list.addItem(it)
            n += 1
        for e in files:
            if e["name"].startswith(".") and not hidden:
                continue
            is_m = e["name"].lower().endswith((".m", ".mlx"))
            if not self.show_all.isChecked() and (self.pick == "dir" or not is_m):
                continue
            it = QListWidgetItem(file_icon, f'{e["name"]}    ({fmt_bytes(e["size"])}, {fmt_when(e["mtime"])})')
            it.setData(Qt.ItemDataRole.UserRole, e)
            if is_m:
                f = it.font()
                f.setBold(True)
                it.setFont(f)
            self.list.addItem(it)
            n += 1
        self.status.setText(f"{n} items")

    def _activated(self, item):
        e = item.data(Qt.ItemDataRole.UserRole)
        full = posixpath.join(self.cwd, e["name"])
        if e["type"] == "d":
            self.load(full)
        elif self.pick == "file":
            self.selected = full
            self.accept()

    def _ok(self):
        item = self.list.currentItem()
        e = item.data(Qt.ItemDataRole.UserRole) if item else None
        if self.pick == "file":
            if not e or e["type"] == "d":
                if e:
                    self.load(posixpath.join(self.cwd, e["name"]))
                    return
                QMessageBox.information(self, "Choose a file", "Select a .m file first.")
                return
            self.selected = posixpath.join(self.cwd, e["name"])
        elif self.pick == "any":
            self.selected = posixpath.join(self.cwd, e["name"]) if e else self.cwd
        else:
            self.selected = posixpath.join(self.cwd, e["name"]) if e and e["type"] == "d" else self.cwd
        self.accept()

    @staticmethod
    def choose(parent, async_, remote, start, pick="file", title="") -> str | None:
        dlg = RemoteBrowser(parent, async_, remote, start, pick, title)
        ok = exec_free(dlg) == QDialog.DialogCode.Accepted
        dlg.deleteLater()
        return dlg.selected if ok else None


# --------------------------------------------------------------------------
# New job dialog
# --------------------------------------------------------------------------
class LaunchDialog(QDialog):
    """New job, and Edit & run.

    Every server has its own saved window (Apply): the script, folder, sweep, label and the
    "MATLAB & job options". Choosing another server in "Run on" shows what was saved for
    it (an empty window if nothing was); changes not yet applied are kept while the window
    is open, so switching back and forth loses nothing. Launch saves them too (unless you
    untick "Use these as the defaults")."""

    def __init__(self, win: "MainWindow", preset: dict | None = None, sid: str | None = None):
        super().__init__(win)
        self.win, self.cfg = win, win.cfg
        self.result_params = None
        self._open = True
        self.setWindowTitle("New MATLAB job" if not preset else "Edit and run again")
        self.setSizeGripEnabled(True)
        outer = QVBoxLayout(self)
        body = QWidget()
        lay = QVBoxLayout(body)
        lay.setContentsMargins(0, 0, 0, 0)

        # ---- which server
        top = QFormLayout()
        self.server = QComboBox()
        for st in win.visible_states():
            self.server.addItem(f"{st.srv.label}    ({st.remote.describe()})", st.srv.id)
        saved = self.cfg.launch_form if isinstance(self.cfg.launch_form, dict) else {}
        i = self.server.findData(sid) if sid else -1
        if i < 0 and not preset and saved.get("server"):
            i = self.server.findData(saved["server"])
        if i < 0:
            cur = win.current_state()
            i = self.server.findData(cur.srv.id) if cur else 0
        self.server.setCurrentIndex(max(0, i))
        top.addRow("<b>Run on:</b>", self.server)
        lay.addLayout(top)

        # ---- what to run
        g1 = QGroupBox("What to run")
        grid = QGridLayout(g1)
        self.rb_script = QRadioButton("A script on the server (.m or .mlx)")
        self.rb_cmd = QRadioButton("A MATLAB command or function call")
        self.rb_script.setChecked(True)
        self.script = QComboBox()
        self.script.setEditable(True)
        self.script.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.script.lineEdit().setPlaceholderText("/home/username/project/main.m   (▾ recent scripts)")
        self.script.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.b_browse = QPushButton(theme_icon("folder-open", QStyle.StandardPixmap.SP_DirOpenIcon),
                                    "Browse server…")
        self.b_upload = QToolButton()
        self.b_upload.setText("Upload from this PC")
        self.b_upload.setIcon(theme_icon("document-send", QStyle.StandardPixmap.SP_ArrowUp))
        self.b_upload.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.b_upload.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        m = QMenu(self.b_upload)
        m.addAction("A file…", lambda: self._upload(folder=False))
        m.addAction("A whole folder…", lambda: self._upload(folder=True))
        self.b_upload.setMenu(m)
        self.cmd = QPlainTextEdit()
        self.cmd.setPlaceholderText("e.g.   res = mc_ber(1e6, 'QPSK'); save('res.mat', 'res')")
        self.cmd.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.cmd.setFixedHeight(text_height(self.cmd, 2))
        grid.addWidget(self.rb_script, 0, 0, 1, 3)
        grid.addWidget(self.script, 1, 0)
        grid.addWidget(self.b_browse, 1, 1)
        grid.addWidget(self.b_upload, 1, 2)
        grid.addWidget(self.rb_cmd, 2, 0, 1, 3)
        grid.addWidget(self.cmd, 3, 0, 1, 3)
        srow = QHBoxLayout()
        self.sweep = QPlainTextEdit()
        self.sweep.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.sweep.setFixedHeight(text_height(self.sweep, 3))
        self.sweep.setTabChangesFocus(True)
        self.sweep.setPlaceholderText("optional, one variable per line → one job per combination, e.g.\n"
                                      "EbN0dB = 0:2:10\nmod = {'QPSK', '16APSK'}")
        self.sweep.setToolTip("Parameter sweep: starts one job per combination of the values. Each job "
                              "first sets its values, e.g.  EbN0dB = 4;  and then runs your "
                              "script/command.\nIn the script, keep a default for a normal run, e.g.\n"
                              "    if ~exist('EbN0dB', 'var'), EbN0dB = 4; end")
        lbl_sweep = QLabel("Sweep:")
        srow.addWidget(lbl_sweep, 0, Qt.AlignmentFlag.AlignTop)
        srow.addWidget(self.sweep, 1)
        self.sweep_info = QLabel()
        self.sweep_info.setWordWrap(True)
        self.sweep_info.setContentsMargins(lbl_sweep.sizeHint().width() + srow.spacing(), 0, 0, 0)
        grid.addLayout(srow, 4, 0, 1, 3)
        grid.addWidget(self.sweep_info, 5, 0, 1, 3)
        lay.addWidget(g1)

        # ---- where
        g2 = QGroupBox("Where")
        form = QFormLayout(g2)
        self.same_dir = QCheckBox("Run in the script's own folder")
        self.same_dir.setChecked(True)
        wrow = QHBoxLayout()
        self.workdir = QLineEdit()
        self.b_wd = QPushButton("Browse…")
        wrow.addWidget(self.workdir, 1)
        wrow.addWidget(self.b_wd)
        self.add_path = QCheckBox("Add the working folder and its subfolders to the MATLAB path "
                                  "(addpath(genpath(pwd)))")
        self.add_path.setChecked(self.cfg.add_path)
        self.label = QLineEdit()
        self.label.setPlaceholderText("optional, e.g.  BER sweep, Eb/N0 0-10 dB")
        lrow = QHBoxLayout()
        self.logdir = QLineEdit()
        self.logdir.setPlaceholderText("folder: the working folder")
        self.logdir.setToolTip(LOG_DIR_HELP)
        self.logdir.setClearButtonEnabled(True)
        self.b_logdir = QPushButton("Browse…")
        self.b_logdir.setToolTip("Choose the folder for the log file on the server")
        self.logname = QComboBox()
        self.logname.setEditable(True)
        self.logname.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.logname.addItems(LOG_SUGGESTIONS)
        self.logname.lineEdit().setPlaceholderText("file name: empty = in the job record (~/.mrdash_jobs/<id>/log)")
        self.logname.setToolTip(LOG_HELP)
        self.logname.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        lrow.addWidget(self.logdir, 1)
        lrow.addWidget(self.b_logdir)
        lrow.addSpacing(4)
        lrow.addWidget(QLabel("/"))
        lrow.addSpacing(4)
        lrow.addWidget(self.logname, 1)
        form.addRow("", self.same_dir)
        form.addRow("Working folder:", wrow)
        form.addRow("", self.add_path)
        form.addRow("Label:", self.label)
        form.addRow("Log file:", lrow)
        lay.addWidget(g2)

        # ---- MATLAB & job options (remembered per server)
        hrow = QHBoxLayout()
        self._opts_open = False
        self.b_opts = QToolButton()
        self.b_opts.setText("MATLAB && job options")
        self.b_opts.setToolTip("MATLAB release, flags, priority, tmux, queue, on-finish command")
        self.b_opts.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.b_opts.setArrowType(Qt.ArrowType.RightArrow)
        self.b_opts.setAutoRaise(True)
        bold = self.b_opts.font()
        bold.setBold(True)
        self.b_opts.setFont(bold)
        self.opts_summary = QLabel()
        self.opts_summary.setStyleSheet("color: palette(placeholder-text);")
        hrow.addWidget(self.b_opts)
        hrow.addWidget(self.opts_summary)
        hrow.addStretch(1)
        lay.addLayout(hrow)

        self.g3 = QGroupBox()
        f3 = QFormLayout(self.g3)
        mrow = QHBoxLayout()
        self.mbin = QComboBox()
        self.mbin.setEditable(True)
        self.mbin.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.mbin.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.mbin.setToolTip("The MATLAB program on the server. “matlab” = whatever is on the "
                             "server's PATH.\nDetect lists the MATLAB installations found on the server.")
        self.mrel = QLabel()
        self.mrel.setStyleSheet("color: palette(placeholder-text);")
        self.b_detect = QPushButton(theme_icon("edit-find", QStyle.StandardPixmap.SP_FileDialogContentsView),
                                    "Detect")
        self.b_detect.setToolTip("Look for MATLAB installations on the server")
        mrow.addWidget(self.mbin, 1)
        mrow.addWidget(self.mrel)
        mrow.addWidget(self.b_detect)
        self.flags = QLineEdit()
        self.flags.setPlaceholderText("e.g. -nodisplay -singleCompThread")
        self.nice = QSpinBox()
        self.nice.setRange(0, 19)
        self.nice.setToolTip("19 = lowest priority (polite on a shared server), 0 = normal")
        brow = QHBoxLayout()
        self.batch = QCheckBox("-batch  (R2019a+; an error gives exit code 1)")
        self.batch.setToolTip("Unticked: MATLAB is started with -r and a try/catch instead")
        self.tmux = QCheckBox("inside tmux  (attach from a terminal)")
        self.tmux.setToolTip("Unticked, or tmux missing on the server: the job runs detached "
                             "(setsid nohup). Both survive when you close the app.")
        brow.addWidget(self.batch)
        brow.addSpacing(18)
        brow.addWidget(self.tmux)
        brow.addStretch(1)
        self.env = QPlainTextEdit()
        self.env.setPlaceholderText("optional shell lines run first, e.g.  module load matlab   or   "
                                    "export OMP_NUM_THREADS=8")
        self.env.setFixedHeight(46)
        self.env.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.maxrun = QSpinBox()
        self.maxrun.setRange(0, 999)
        self.maxrun.setSpecialValueText("no limit")
        self.maxrun.setMinimumWidth(90)
        self.maxrun.setToolTip("If this many of your dashboard jobs already run on the server, the new "
                               "job waits in a queue (status 'queued') and starts by itself when one "
                               "ends - oldest first. Useful with sweeps.")
        self.nice.setMinimumWidth(70)
        self.onfinish = QPlainTextEdit()
        self.onfinish.setPlaceholderText('optional, runs on the server when the job ends, e.g.  '
                                         'curl -s -d "$MRDASH_MESSAGE" ntfy.sh/my-topic')
        self.onfinish.setToolTip(ON_FINISH_HELP)
        self.onfinish.setFixedHeight(46)
        self.onfinish.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        rrow = QHBoxLayout()
        self.remember = QCheckBox()
        self.remember.setChecked(True)
        self.remember.setToolTip("Ticked: Launch also saves this window, as Apply does - the next New job "
                                 "opens with it.\nUnticked: a one-off launch; what you saved with Apply stays.")
        rrow.addWidget(self.remember, 1)
        prow = QHBoxLayout()
        prow.addWidget(self.nice)
        prow.addSpacing(24)
        prow.addWidget(QLabel("Max jobs at once:"))
        prow.addWidget(self.maxrun)
        prow.addStretch(1)
        f3.addRow("MATLAB:", mrow)
        f3.addRow("Extra flags:", self.flags)
        f3.addRow("Priority (nice):", prow)
        f3.addRow("Run with:", brow)
        f3.addRow("Environment:", self.env)
        f3.addRow("When it ends, run:", self.onfinish)
        f3.addRow(rrow)
        self.g3.setVisible(False)
        lay.addWidget(self.g3)

        # ---- preview
        g4 = QGroupBox("This will run on the server")
        l4 = QVBoxLayout(g4)
        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setFixedHeight(112)
        self.preview.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.preview.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        l4.addWidget(self.preview)
        lay.addWidget(g4)
        lay.addStretch(1)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setWidget(body)
        body.setAutoFillBackground(False)            # let the panel below show through
        self.scroll.viewport().setAutoFillBackground(False)
        self.panel = Surface()
        self.panel.vbox().addWidget(self.scroll)
        outer.addWidget(self.panel, 1)

        # ---- bottom row: Reset to defaults on the left; Apply, Cancel, Launch on the right
        self.bb = QWidget()
        brow = QHBoxLayout(self.bb)
        brow.setContentsMargins(0, 0, 0, 0)
        SPm = QStyle.StandardPixmap
        self.b_defaults = QPushButton(theme_icon("edit-undo", SPm.SP_DialogResetButton), "Reset to defaults")
        self.b_defaults.setToolTip("Empty the window and use the default MATLAB & job options (MATLAB found "
                                   "by Detect, -nodisplay, nice 19, -batch, tmux, no queue limit).\n"
                                   "Nothing is saved until you press Apply or Launch.")
        self.b_apply = QPushButton(theme_icon("document-save", SPm.SP_DialogApplyButton), "Apply")
        self.b_apply.setToolTip("Save everything in this window. The next New job opens with it.")
        self.b_cancel = QPushButton(theme_icon("dialog-cancel", SPm.SP_DialogCancelButton), "Cancel")
        self.b_cancel.setToolTip("Close without saving the changes since the last Apply")
        self.ok = QPushButton(theme_icon("media-playback-start", SPm.SP_MediaPlay), "Launch")
        self.ok.setDefault(True)                     # Enter = Launch (see the end of __init__)
        brow.addWidget(self.b_defaults)
        brow.addStretch(1)
        brow.addWidget(self.b_apply)
        brow.addWidget(self.b_cancel)
        brow.addWidget(self.ok)
        self.b_defaults.clicked.connect(self._reset_all)
        self.b_apply.clicked.connect(self.apply)
        self.b_cancel.clicked.connect(self.reject)
        self.ok.clicked.connect(self.accept)
        outer.addWidget(self.bb)

        # ---- wiring
        for w in (self.rb_script, self.rb_cmd, self.same_dir, self.add_path, self.batch, self.tmux):
            w.toggled.connect(self._sync)
        for w in (self.workdir, self.label, self.flags, self.logdir):
            w.textChanged.connect(self._sync)
        for w in (self.script, self.logname, self.mbin):
            w.currentTextChanged.connect(self._sync)
        for w in (self.maxrun, self.nice):
            w.valueChanged.connect(self._sync)
        for w in (self.cmd, self.env, self.onfinish, self.sweep):
            w.textChanged.connect(self._sync)
        self.script.activated.connect(self._recent_chosen)
        self.b_browse.clicked.connect(self._browse_script)
        self.b_wd.clicked.connect(self._browse_workdir)
        self.b_logdir.clicked.connect(self._browse_logdir)
        self.b_detect.clicked.connect(lambda: self._detect(auto=False))
        self.b_opts.clicked.connect(lambda: self._toggle_opts(not self._opts_open))
        self.server.currentIndexChanged.connect(self._server_changed)

        self._cur_sid: str | None = None
        self._drafts: dict[str, tuple[dict, dict]] = {}   # server id -> (form, options) not applied yet
        self._server_changed()                    # shows the chosen server's saved window
        if preset:
            self._apply_preset(preset)
        self._sync()
        for b in self.findChildren(QPushButton):     # only Launch is the default (Enter) button,
            b.setAutoDefault(b is self.ok)           # not whichever button has the focus
        if QSettings(B.APP_ID, "window").value("launch/options_open", False, type=bool):
            self._toggle_opts(True)
        self._fit()

    # ---- helpers
    @property
    def st(self) -> ServerState:
        return self.win.states[self.server.currentData()]

    def done(self, r):
        self._open = False
        QSettings(B.APP_ID, "window").setValue("launch/options_open", self._opts_open)
        super().done(r)

    def _fit(self):
        """As tall as the content, but never taller than the screen (the content then scrolls)."""
        body = self.scroll.widget()
        hint = body.sizeHint()
        lay = self.layout()
        m = lay.contentsMargins()
        sb = self.style().pixelMetric(QStyle.PixelMetric.PM_ScrollBarExtent)
        self.scroll.setMinimumWidth(body.minimumSizeHint().width() + sb + 2)
        pad = 2 * self.panel.margin                  # the panel's own margins
        fit_to_screen(self, max(800, hint.width() + sb + m.left() + m.right() + pad + 4),
                      hint.height() + self.bb.sizeHint().height() + lay.spacing()
                      + m.top() + m.bottom() + pad + 6)

    def _server_changed(self, *_):
        srv = self.st.srv
        if self._cur_sid and self._cur_sid != srv.id and self._cur_sid in self.win.states:
            self._drafts[self._cur_sid] = (self._form(), self._options())   # back later: as you left it
        self._cur_sid = srv.id
        form, opts = self._drafts.pop(srv.id, None) or (self._saved_form(srv), srv.job_options())
        self._load_options(opts)
        self.remember.setText(f"Use these as the defaults for {srv.label}")
        self.b_apply.setToolTip(f"Save everything in this window for {srv.label}. "
                                f"The next New job on {srv.label} opens with it.")
        self.script.blockSignals(True)
        self.script.clear()
        for r in self.cfg.recent:          # recent scripts on THIS server
            if r.get("server") == srv.id and r.get("kind") == "script" and r.get("script"):
                self.script.addItem(r["script"], r)
        self.script.setCurrentIndex(-1)
        self.script.blockSignals(False)
        self._load_form(form)              # this server's own script, folder, sweep, label
        self.b_upload.setVisible(not srv.local)   # this PC: the files are already here
        self.b_browse.setText("Browse this PC…" if srv.local else "Browse server…")
        if not srv.matlab_found and srv.id not in self.win.detect_tried and self.st.online is not False:
            self._detect(auto=True)        # first job on this server: find MATLAB by itself
        self._sync()

    # ---- MATLAB & job options
    def _options(self) -> dict:
        return {"matlab_bin": self.mbin.currentText().strip() or "matlab",
                "matlab_flags": self.flags.text().strip(),
                "use_batch": self.batch.isChecked(),
                "nice": self.nice.value(),
                "env_setup": self.env.toPlainText().strip(),
                "launch_mode": "tmux" if self.tmux.isChecked() else "detached",
                "log_file": self._log_file(),
                "max_running": self.maxrun.value(),
                "on_finish": self.onfinish.toPlainText().strip()}

    def _load_options(self, o: dict):
        """Show these options (only the keys present are changed)."""
        if "matlab_bin" in o:
            self._fill_mbin(o["matlab_bin"] or "matlab")
        if "matlab_flags" in o:
            self.flags.setText(o["matlab_flags"])
        if "nice" in o:
            self.nice.setValue(to_int(o["nice"], 19))
        if "use_batch" in o:
            self.batch.setChecked(bool(o["use_batch"]))
        if "launch_mode" in o:
            self.tmux.setChecked(o["launch_mode"] == "tmux")
        if "env_setup" in o:
            self.env.setPlainText(o["env_setup"])
        if "max_running" in o:
            self.maxrun.setValue(to_int(o["max_running"], 0))
        if "on_finish" in o:
            self.onfinish.setPlainText(o["on_finish"])
        if "log_file" in o:
            self._set_log_file(o["log_file"])

    def _log_file(self) -> str:
        """Folder + file name -> the one log template the server gets, e.g. 'logs/{script}.log'.
        A folder without a name gives 'logs/' (Launch then asks for a name)."""
        folder = self.logdir.text().strip()
        name = self.logname.currentText().strip()
        if not folder:
            return name
        return posixpath.join(folder, name) if name else folder.rstrip("/") + "/"

    def _set_log_file(self, template: str):
        """'logs/{script}.log' -> folder 'logs', name '{script}.log' (the reverse of _log_file)."""
        t = (template or "").strip()
        i = t.rfind("/")
        folder, name = (t[:i] or "/", t[i + 1:]) if i >= 0 else ("", t)
        self.logdir.setText(folder)
        self.logname.setEditText(name)

    def _found_paths(self) -> list[str]:
        return [m["path"] for m in self.st.srv.matlab_found if isinstance(m, dict) and m.get("path")]

    def _fill_mbin(self, current: str):
        srv = self.st.srv
        self.mbin.blockSignals(True)
        self.mbin.clear()
        for p in self._found_paths() + ["matlab"]:
            if self.mbin.findText(p) < 0:
                self.mbin.addItem(p)
                rel = srv.release_of(p)
                self.mbin.setItemData(self.mbin.count() - 1,
                                      rel or "whatever 'matlab' is on the server's PATH",
                                      Qt.ItemDataRole.ToolTipRole)
        self.mbin.setEditText(current)
        self.mbin.blockSignals(False)

    def _reset_options(self):
        d = dict(B.JOB_OPTION_DEFAULTS)
        paths = self._found_paths()
        if paths:
            d["matlab_bin"] = paths[0]
        self._load_options(d)
        self._sync()

    def _detect(self, auto: bool = False):
        st = self.st
        self.win.detect_tried.add(st.srv.id)
        self.b_detect.setEnabled(False)
        self.mrel.setText("detecting…")

        def ok(info):
            st.srv.matlab_found = info.get("matlab") or []
            self.win.save_cfg()
            if not self._open:
                return
            self.b_detect.setEnabled(True)
            if self.st is not st:
                self._sync()
                return
            paths = self._found_paths()
            cur = self.mbin.currentText().strip()
            self._fill_mbin(cur)
            if paths and (cur in ("", "matlab") or (not auto and cur not in paths)):
                self.mbin.setEditText(paths[0])
            self._sync()
            if not auto and not paths:
                QMessageBox.information(
                    self, "Detect MATLAB",
                    f"No MATLAB was found automatically on {st.srv.label}.\n\nType the full path, e.g. "
                    "/usr/local/MATLAB/R2024b/bin/matlab, or keep “matlab” and add a line such as "
                    "“module load matlab” under Environment.")
            elif not auto and len(paths) > 1:
                self.mbin.showPopup()            # several releases: let the user pick

        def fail(exc):
            if not self._open:
                return
            self.b_detect.setEnabled(True)
            self._sync()
            if not auto:
                QMessageBox.warning(self, "Detect MATLAB", str(exc))

        self.win.async_.run(st.remote.detect, done=ok, error=fail)

    def _summary(self) -> str:
        o = self._options()
        mb = o["matlab_bin"]
        rel = self.st.srv.release_of(mb)
        parts = [rel or ("matlab on PATH" if mb == "matlab" else elide(mb, 34))]
        if o["matlab_flags"]:
            parts.append(o["matlab_flags"])
        parts.append(f"nice {o['nice']}")
        parts.append("-batch" if o["use_batch"] else "-r")
        parts.append("tmux" if o["launch_mode"] == "tmux" else "detached")
        if o["max_running"]:
            parts.append(f"max {o['max_running']} at once")
        if o["env_setup"]:
            parts.append("+ environment")
        if o["on_finish"]:
            parts.append("+ on-finish")
        return "   " + " · ".join(parts)

    def _toggle_opts(self, on: bool):
        self._opts_open = on
        self.g3.setVisible(on)
        self.opts_summary.setVisible(not on)
        self.b_opts.setArrowType(Qt.ArrowType.DownArrow if on else Qt.ArrowType.RightArrow)
        self._fit()

    # ---- Apply: the whole window is saved and comes back next time
    def _form(self) -> dict:
        """Everything in the window except the MATLAB & job options (saved per server)."""
        return {"server": self.server.currentData() or "",
                "kind": "script" if self.rb_script.isChecked() else "command",
                "script": self.script.currentText().strip(),
                "command": self.cmd.toPlainText().strip(),
                "sweep": self.sweep.toPlainText().strip(),
                "same_dir": self.same_dir.isChecked(),
                "workdir": self.workdir.text().strip(),
                "add_path": self.add_path.isChecked(),
                "label": self.label.text().strip()}

    def _saved_form(self, srv: B.Server) -> dict:
        """What Apply saved for this server; an empty window if nothing was saved yet."""
        if srv.launch_form:
            return srv.launch_form
        return {"kind": "script", "script": "", "command": "", "sweep": "", "same_dir": True,
                "workdir": srv.default_workdir or "~", "add_path": self.cfg.add_path, "label": ""}

    def _load_form(self, f: dict):
        if not isinstance(f, dict):
            f = {}
        (self.rb_cmd if f.get("kind") == "command" else self.rb_script).setChecked(True)
        self.script.setEditText(str(f.get("script") or ""))
        self.cmd.setPlainText(str(f.get("command") or ""))
        self.sweep.setPlainText(str(f.get("sweep") or ""))
        self.same_dir.setChecked(bool(f.get("same_dir", True)))
        self.workdir.setText(str(f.get("workdir") or self.st.srv.default_workdir or "~"))
        self.add_path.setChecked(bool(f.get("add_path", self.cfg.add_path)))
        self.label.setText(str(f.get("label") or ""))

    def _changed(self) -> bool:
        """Does the window differ from what was saved for this server (Apply / Launch)?"""
        srv = self.st.srv
        saved, opts = srv.job_options(), self._options()
        form, was = self._form(), self._saved_form(srv)
        return (any(form[k] != was.get(k) for k in form if k != "server")
                or any(opts[k] != saved.get(k) for k in opts))

    def _save(self):
        srv = self.st.srv
        srv.set_job_options(**self._options())
        form = self._form()
        srv.launch_form = {k: v for k, v in form.items() if k != "server"}
        self.cfg.launch_form = form              # the last one: the next New job opens on its server
        self.cfg.add_path = self.add_path.isChecked()

    def apply(self):
        """Save the window for this server; it stays open. The next New job there opens with it."""
        self._save()
        self.win.save_cfg()
        self._sync()
        self.win.statusBar().showMessage(f"New job settings saved for {self.st.srv.label} - "
                                         "the next New job there opens with them", 6000)

    def _reset_all(self):
        """Back to the defaults: an empty window and the default MATLAB & job options.
        Nothing is saved until Apply or Launch."""
        self.rb_script.setChecked(True)
        self.script.setEditText("")
        self.cmd.clear()
        self.sweep.clear()
        self.same_dir.setChecked(True)
        self.workdir.setText("~")
        self.add_path.setChecked(False)
        self.label.clear()
        self.remember.setChecked(True)
        self._reset_options()                    # MATLAB & job options, log file included

    # ---- presets
    def _apply_preset(self, j):
        stmt = j.get("stmt", "")
        script = B.script_from_stmt(stmt)
        add = stmt.startswith("addpath(genpath(pwd));")
        self.add_path.setChecked(add)
        assignments = B.sweep_assignments(stmt)
        self.sweep.setPlainText(B.sweep_from_stmt(stmt) if assignments else "")   # the job's own, or none
        if assignments:                     # the values it ran with - kept as a one-job sweep
            stmt = stmt.replace(B.sweep_prefix(assignments), "", 1)
        code = stmt.replace("addpath(genpath(pwd)); ", "", 1) if add else stmt
        if script and B.is_only_script(code):    # else a command with a run('...') in it: kept whole
            self.rb_script.setChecked(True)
            self.script.setEditText(script)
            self.cmd.clear()
            self.same_dir.setChecked(posixpath.dirname(script) == j.get("workdir"))
        else:
            self.rb_cmd.setChecked(True)
            self.script.setEditText("")
            self.cmd.setPlainText(code)
        self.workdir.setText(j.get("workdir", ""))
        self.label.setText(B.sweep_part(j.get("label", ""))[0])
        if j.get("sweep_text"):                  # Edit & run on a sweep: all of its values
            self.sweep.setPlainText(j["sweep_text"])
            self.label.setText(j.get("group_label") or self.label.text())
        # the job's own MATLAB & job options (read from the server by Edit & run)
        self._load_options({k: j[k] for k in B.JOB_OPTION_DEFAULTS if k in j})

    def _recent_chosen(self, idx):
        r = self.script.itemData(idx)
        if isinstance(r, dict):
            self.workdir.setText(r.get("workdir", self.workdir.text()))
            self.same_dir.setChecked(r.get("same_dir", True))
            if r.get("label"):
                self.label.setText(r["label"])
            self.sweep.setPlainText(r.get("sweep", ""))
            if "log" in r:
                self._set_log_file(r["log"])

    # ---- remote files
    def _expand(self, p: str) -> str:
        home = self.st.home
        if home and (p == "~" or p.startswith("~/")):
            return home.rstrip("/") + p[1:]
        return p

    def _start_dir(self) -> str:
        s = self.script.currentText().strip()
        if s.startswith(("/", "~")):
            return posixpath.dirname(s) or "/"
        return self.workdir.text().strip() or self.st.srv.default_workdir or "~"

    def _browse_script(self):
        p = RemoteBrowser.choose(self, self.win.async_, self.st.remote, self._start_dir(), "file")
        if p:
            self.rb_script.setChecked(True)
            self.script.setEditText(p)

    def _browse_workdir(self):
        p = RemoteBrowser.choose(self, self.win.async_, self.st.remote,
                                 self.workdir.text().strip() or "~", "dir")
        if p:
            self.same_dir.setChecked(False)
            self.workdir.setText(p)

    def _browse_logdir(self):
        start = self.logdir.text().strip()
        wd = self.workdir.text().strip() or self.st.srv.default_workdir or "~"
        if start and not start.startswith(("/", "~")):
            start = posixpath.join(wd, start)
        p = RemoteBrowser.choose(self, self.win.async_, self.st.remote, start or wd, "dir",
                                 "Folder for the log file")
        if p:
            self.logdir.setText(p)

    def _upload(self, folder: bool):
        if folder:
            local = QFileDialog.getExistingDirectory(self, "Folder to upload", os.path.expanduser("~"))
        else:
            local, _ = QFileDialog.getOpenFileName(self, "File to upload", os.path.expanduser("~"),
                                                   "MATLAB files (*.m *.mlx);;All files (*)")
        if not local:
            return
        st = self.st
        name = os.path.basename(local.rstrip("/"))
        dest = RemoteBrowser.choose(self, self.win.async_, st.remote, self._start_dir(), "dir",
                                    f"Upload “{name}” into which folder on {st.srv.label}?")
        if not dest:
            return
        prog = busy_dialog(self, "Uploading", f"Uploading {name} to {st.srv.label}…")

        def ok(remote_path):
            prog.close()
            if not self._open:
                return
            if folder:
                p = RemoteBrowser.choose(self, self.win.async_, st.remote, remote_path, "file",
                                         "Uploaded - now choose the script to run")
                if p:
                    self.script.setEditText(p)
            else:
                self.script.setEditText(remote_path)
            self.rb_script.setChecked(True)
            self.win.statusBar().showMessage(f"Uploaded {name} → {st.srv.label}:{remote_path}", 8000)

        def fail(exc):
            prog.close()
            QMessageBox.warning(self.win, "Upload failed", str(exc))

        self.win.async_.run(st.remote.upload, local, dest, done=ok, error=fail)

    # ---- preview and result
    def _sync(self):
        is_script = self.rb_script.isChecked()
        for w in (self.script, self.b_browse, self.b_upload, self.same_dir):
            w.setEnabled(is_script)
        self.cmd.setEnabled(not is_script)
        auto_wd = is_script and self.same_dir.isChecked()
        self.workdir.setEnabled(not auto_wd)
        self.b_wd.setEnabled(not auto_wd)
        if auto_wd:
            s = self.script.currentText().strip()
            if s.startswith(("/", "~")):
                self.workdir.blockSignals(True)
                self.workdir.setText(posixpath.dirname(s) or "/")
                self.workdir.blockSignals(False)
        srv = self.st.srv
        mb = self.mbin.currentText().strip() or "matlab"
        if self.b_detect.isEnabled():
            self.mrel.setText(srv.release_of(mb) or ("(server's PATH)" if mb == "matlab" else ""))
        self.opts_summary.setText(self._summary())
        try:
            specs = B.parse_sweeps(self.sweep.toPlainText())
            n = len(B.sweep_jobs(specs)) or 1
            swept = [(name, len(v)) for name, v in specs if len(v) > 1]
            if swept:
                self.sweep_info.setText("→ <b>%d jobs</b>: %s" % (n, " × ".join(
                    f"{html.escape(nm)} ({k})" for nm, k in swept)))
            elif specs:
                self.sweep_info.setText("→ 1 job with " + ", ".join(html.escape(nm) for nm, _ in specs) + " set")
            else:
                self.sweep_info.setText("")
            self.ok.setText(f"Launch {n} jobs" if n > 1 else "Launch")
        except ValueError as exc:
            self.sweep_info.setText(f"<span style='color:{RED}'>{html.escape(str(exc))}</span>")
            self.ok.setText("Launch")
        self.sweep_info.setVisible(bool(self.sweep_info.text()))
        self.b_apply.setEnabled(self._changed())
        try:
            _, jobs, _ = self.params()
            p = jobs[0]
            flags = (p["flags"] + " ") if p["flags"].strip() else ""
            how = (f'-batch "{p["stmt"]}"' if p["batch"]
                   else f'-nosplash -nodesktop -r "try, {p["stmt"]}, catch …, exit(1), end, exit(0)"')
            where = ("inside tmux session mrdash-<id>  (attach: tmux attach -t mrdash-<id>)"
                     if p["mode"] == "tmux" else "detached (setsid nohup)")
            env = "  [+ your environment lines]" if p["env"].strip() else ""
            lt = p["log_template"]
            logp = (lt if lt.startswith(("/", "~")) else posixpath.join(p["workdir"], lt)) if lt \
                else f"{srv.jobs_dir}/<id>/log"
            extra = []
            if len(jobs) > 1:
                extra.append(f"{len(jobs)} jobs, one per sweep combination (this is the first)")
            if p["max_running"]:
                extra.append(f"at most {p['max_running']} at once, the rest wait in a queue")
            if p["on_finish"].strip():
                extra.append("on-finish command runs at the end")
            self.preview.setPlainText(
                f'cd {p["workdir"]}{env}\n'
                f'nice -n {p["nice"]} {p["matlab_bin"]} {flags}{how}\n'
                f'→ on {srv.label}, {where}\n'
                f'→ log: {logp}' + ("".join(f"\n→ {e}" for e in extra)))
        except ValueError as exc:
            self.preview.setPlainText(f"({exc})")

    def params(self) -> tuple[str, list[dict], dict]:
        """(server id, one parameter dict per job to launch, entry for the recent list)."""
        srv = self.st.srv
        o = self._options()
        is_script = self.rb_script.isChecked()
        wd = self._expand(self.workdir.text().strip() or srv.default_workdir or "~")
        add = self.add_path.isChecked()
        if is_script:
            s = self.script.currentText().strip()
            if not s:
                raise ValueError("choose the script to run")
            if not s.startswith(("/", "~")):
                s = posixpath.join(wd, s)
            s = self._expand(s)
            if not s.lower().endswith((".m", ".mlx")):
                raise ValueError("the script should be a .m or .mlx file")
            if self.same_dir.isChecked():
                wd = posixpath.dirname(s) or "/"
            body = B.build_statement("script", script=s)
            recent = {"kind": "script", "script": s, "workdir": wd, "server": srv.id,
                      "same_dir": self.same_dir.isChecked(), "label": self.label.text().strip()}
        else:
            s = ""
            c = self.cmd.toPlainText().strip()
            body = B.build_statement("command", command=c)
            if not body:                                   # empty, or only comments
                raise ValueError("type the MATLAB command to run")
            recent = {"kind": "command", "command": c, "workdir": wd, "server": srv.id}
        # checksums taken at launch (no copy): the .m files next to the script (or the run('...')
        # in a command), else in the working folder; a queued job warns if one was edited
        inner = s or B.script_from_stmt(body)
        if inner and not inner.startswith(("/", "~")):
            inner = posixpath.join(wd, inner)
        code_dir = posixpath.dirname(self._expand(inner)) if inner else wd
        specs = B.parse_sweeps(self.sweep.toPlainText())
        combos = B.sweep_jobs(specs)
        varying = {name for name, values in specs if len(values) > 1}
        tmpl = o["log_file"]
        if tmpl.endswith("/"):
            raise ValueError("type the log file's name next to its folder, e.g. run_{date}.log")
        if len(combos) > 1 and tmpl and not any(k in tmpl for k in ("{value}", "{sweep}", "{id}")):
            stem, ext = posixpath.splitext(tmpl)       # sweep: one log per job
            tmpl = f"{stem}_{{{'value' if len(varying) == 1 else 'sweep'}}}{ext or '.log'}"
        recent.update(sweep=self.sweep.toPlainText().strip(), log=o["log_file"])
        label = self.label.text().strip()
        # several jobs = one sweep: they share a group id, shown as one row in the job list
        group = ("g" + B.new_id()) if len(combos) > 1 else ""
        group_label = label or (posixpath.splitext(posixpath.basename(s))[0] if s else "") or "sweep"
        jobs = []
        for combo in combos or [[]]:
            stmt = B.sweep_prefix(combo) + body
            if add:
                stmt = "addpath(genpath(pwd)); " + stmt
            shown = [(n, v) for n, v in combo if n in varying]
            lbl = label
            if shown and len(combos) > 1:
                lbl = f"{label + ' ' if label else ''}[{', '.join(f'{n}={v}' for n, v in shown)}]"
            jobs.append(dict(
                workdir=wd, stmt=stmt, label=lbl, matlab_bin=o["matlab_bin"], flags=o["matlab_flags"],
                nice=o["nice"], env=o["env_setup"], batch=o["use_batch"], mode=o["launch_mode"],
                log_template=B.expand_log_template(
                    tmpl, script=s, label=lbl or label, server=srv.label,
                    value="_".join(v for _, v in (shown or combo)),
                    sweep="_".join(f"{n}={v}" for n, v in (shown or combo))),
                max_running=o["max_running"], on_finish=o["on_finish"],
                group=group, group_label=group_label if group else "", code_dir=code_dir))
        return srv.id, jobs, recent

    def accept(self):
        try:
            self.result_params = self.params()
        except ValueError as exc:
            QMessageBox.information(self, "Almost there", str(exc)[:1].upper() + str(exc)[1:] + ".")
            return
        srv = self.st.srv
        if self.remember.isChecked():          # the next New job opens with these (as Apply)
            self._save()
        srv.default_workdir = self.result_params[1][0]["workdir"]
        self.cfg.add_path = self.add_path.isChecked()
        super().accept()


# --------------------------------------------------------------------------
# Settings: one server's connection
# --------------------------------------------------------------------------
class ServerEditor(QWidget):
    """How to reach one server. Its MATLAB and job options are not here: they are set in
    the New job window and remembered for each server."""
    edited = Signal()        # something shown in the server list changed
    SSH_TITLE = "SSH connection   (what you would type:  ssh -p PORT USER@HOST)"
    NAME_HINT = "label shown on the dashboard (default: the host)"

    def __init__(self, win: "MainWindow"):
        super().__init__()
        self.win = win
        self._srv: B.Server | None = None
        self._loading = False
        self._name_auto = True
        self.alive = True        # False once the Settings window is closed
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 4, 0)

        g1 = QGroupBox(self.SSH_TITLE)
        f1 = QFormLayout(g1)
        self.group, self.form = g1, f1
        self.name = QLineEdit()
        self.name.setPlaceholderText(self.NAME_HINT)
        self.host = QComboBox()
        self.host.setEditable(True)
        self.host.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.host.addItems(B.ssh_config_hosts())
        self.host.lineEdit().setPlaceholderText("server.example.org, an IP, or an alias from ~/.ssh/config")
        self.host.setToolTip("The ▾ list shows the Host aliases found in your ~/.ssh/config")
        self.user = QLineEdit()
        self.user.setPlaceholderText("your login on the server")
        self.user.setToolTip("Your login name on the server. Leave it empty to use the User set in "
                             "~/.ssh/config, or else your login name on this PC.")
        self.port = QSpinBox()
        self.port.setRange(1, 65535)
        idrow = QHBoxLayout()
        self.ident = QLineEdit()
        self.ident.setPlaceholderText("optional - default keys / ssh-agent are used")
        b_id = QPushButton("…")
        b_id.setFixedWidth(32)
        b_id.setToolTip("Choose a private key file")
        b_id.clicked.connect(self._pick_key)
        idrow.addWidget(self.ident, 1)
        idrow.addWidget(b_id)
        self.enabled = QCheckBox("Show this server on the dashboard")
        # this PC only: the folder that Files opens
        self.files_row = QWidget()
        fr = QHBoxLayout(self.files_row)
        fr.setContentsMargins(0, 0, 0, 0)
        self.files_dir = QLineEdit()
        self.files_dir.setPlaceholderText(B.LOCAL_FILES_DIR)
        self.files_dir.setToolTip("Files (toolbar) opens this folder in your file manager. "
                                  "If it does not exist, your home folder is opened.")
        b_fd = QPushButton("Browse…")
        b_fd.clicked.connect(self._pick_files_dir)
        fr.addWidget(self.files_dir, 1)
        fr.addWidget(b_fd)
        # the ssh command these settings correspond to, updated while typing
        self.cmd_label = QLabel("Command:")
        self.cmd_label.setStyleSheet("color: palette(placeholder-text);")
        self.cmd_preview = QLabel()
        self.cmd_preview.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.cmd_preview.setToolTip("What you would type in a terminal to log in with these settings")
        self.name_label = QLabel("Name:")
        self.enabled_label = QLabel()
        f1.addRow("Host:", self.host)
        f1.addRow("User:", self.user)
        f1.addRow("Port:", self.port)
        f1.addRow("SSH key:", idrow)
        f1.addRow(self.cmd_label, self.cmd_preview)
        f1.addRow("Files opens:", self.files_row)
        self._ssh_rows = (self.host, self.user, self.port, idrow, self.cmd_preview)
        # SSH servers: Name and Show are in the Dashboard box; this PC: in the box above
        self.dash = QGroupBox("Dashboard")
        self.dash_form = QFormLayout(self.dash)
        self.dash_form.addRow(self.name_label, self.name)
        self.dash_form.addRow(self.enabled_label, self.enabled)
        self.local_note = QLabel(
            "Jobs run on <b>this computer</b> with bash - no SSH, no host, no key. "
            "Their records are in <tt>~/.mrdash_jobs</tt> on this PC, and they keep running when "
            "you close the dashboard. MATLAB opened by hand is not counted by <i>Max jobs at once</i>.")
        self.local_note.setWordWrap(True)
        f1.addRow(self.local_note)
        lay.addWidget(g1)

        trow = QHBoxLayout()
        self.b_test = QPushButton(theme_icon("network-server", QStyle.StandardPixmap.SP_DriveNetIcon),
                                  "Test connection && detect MATLAB")
        self.b_test.setToolTip("Logs in, detects MATLAB and tmux. The first time, you are shown the "
                               "server's identity (host key) and asked whether to trust it.")
        self.b_test.clicked.connect(self._test)
        self.b_key = QPushButton(theme_icon("dialog-password", QStyle.StandardPixmap.SP_DialogApplyButton),
                                 "Set up key login…")
        self.b_key.setToolTip("Lets the dashboard log in without a password: creates an SSH key on this "
                              "PC if you have none, and copies its public half to the server. "
                              "You type your server password once.")
        self.b_key.clicked.connect(self._setup_key)
        trow.addWidget(self.b_test)
        trow.addWidget(self.b_key)
        trow.addStretch(1)
        lay.addLayout(trow)
        self.result = QLabel()
        self.result.setWordWrap(True)
        self.result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self.result)
        lay.addWidget(self.dash)
        lay.addStretch(1)
        note = QLabel("MATLAB version, flags, priority, tmux, queue and on-finish command are chosen "
                      "in the <b>New job</b> window, and remembered for each server.")
        note.setWordWrap(True)
        note.setStyleSheet("color: palette(placeholder-text);")
        lay.addWidget(note)

        self.name.textEdited.connect(self._name_edited)
        self.host.editTextChanged.connect(self._host_changed)
        self.user.textChanged.connect(self._changed)
        self.enabled.toggled.connect(self._changed)
        self.files_dir.textChanged.connect(self._changed)
        self.host.editTextChanged.connect(self._update_cmd)
        self.user.textChanged.connect(self._update_cmd)
        self.port.valueChanged.connect(self._update_cmd)
        self.ident.textChanged.connect(self._update_cmd)
        self._update_cmd()

    # ---- load / store
    def load(self, srv: B.Server):
        self._loading = True
        self._srv = srv
        self.name.setText(srv.name)
        self.host.setEditText(srv.host)
        self.user.setText(srv.user)
        self.port.setValue(int(srv.port or 22))
        self.ident.setText(srv.identity_file)
        self.files_dir.setText(srv.files_dir)
        self.enabled.setChecked(srv.enabled)
        self.result.clear()
        self._name_auto = not srv.local and (not srv.name or srv.name == B.short_name(srv.host))
        self._show_kind(srv.local)
        self._loading = False

    def _show_kind(self, local: bool):
        """This PC has no connection settings: only a name and the folder Files opens."""
        self._place_name_rows(local)
        for w in self._ssh_rows:
            self.form.setRowVisible(w, not local)
        self.form.setRowVisible(self.files_row, local)
        self.form.setRowVisible(self.local_note, local)
        self.dash.setVisible(not local)
        self.group.setTitle("This PC (no SSH)" if local else self.SSH_TITLE)
        self.name.setPlaceholderText(B.LOCAL_NAME if local else self.NAME_HINT)
        self.b_key.setVisible(not local)
        self.b_test.setText("Detect MATLAB" if local else "Test connection && detect MATLAB")
        self.b_test.setToolTip("Looks for MATLAB and tmux on this computer." if local else
                               "Logs in, detects MATLAB and tmux. The first time, you are shown the "
                               "server's identity (host key) and asked whether to trust it.")

    def _place_name_rows(self, local: bool):
        """Name and Show: for this PC in its own box (Name first, Show after Files opens);
        for an SSH server in the Dashboard box below the connection."""
        in_main = self.form.indexOf(self.name) >= 0
        if local == in_main:
            return
        src, dst = (self.dash_form, self.form) if local else (self.form, self.dash_form)
        for w in (self.name, self.enabled):
            src.takeRow(w)
        if local:
            self.form.insertRow(1, self.name_label, self.name)          # after the (hidden) Host row
            row, _ = self.form.getWidgetPosition(self.files_row)
            self.form.insertRow(row + 1, self.enabled_label, self.enabled)
        else:
            dst.addRow(self.name_label, self.name)
            dst.addRow(self.enabled_label, self.enabled)
        for w in (self.name_label, self.name, self.enabled_label, self.enabled):
            w.show()

    def _update_cmd(self, *_):
        """The ssh command for these settings, e.g. ssh -p 22 username@server.example.org."""
        host = self.host.currentText().strip()
        if not host:
            self.cmd_preview.setText("ssh -p 22 username@server.example.org")
            self.cmd_preview.setStyleSheet("font-family: monospace; color: palette(placeholder-text);")
            return
        user = self.user.text().strip()
        parts = ["ssh"]
        if self.ident.text().strip():
            parts += ["-i", shlex.quote(self.ident.text().strip())]
        parts += ["-p", str(self.port.value()), f"{user}@{host}" if user else host]
        self.cmd_preview.setText(" ".join(parts))
        dark = self.palette().color(QPalette.ColorRole.Window).lightness() < 128
        self.cmd_preview.setStyleSheet(f"font-family: monospace; color: {'#7fbf7f' if dark else '#2e7d32'};")

    def store(self, srv: B.Server | None = None) -> B.Server:
        srv = srv or self._srv
        srv.name = self.name.text().strip()
        srv.enabled = self.enabled.isChecked()
        if srv.local:                       # no connection settings: they stay empty
            srv.files_dir = self.files_dir.text().strip() or B.LOCAL_FILES_DIR
            return srv
        srv.host = self.host.currentText().strip()
        srv.user = self.user.text().strip()
        srv.port = self.port.value()
        srv.identity_file = self.ident.text().strip()
        return srv

    # ---- reactions
    def _name_edited(self, text):
        self._name_auto = not text.strip()
        self._changed()

    def _host_changed(self, text):
        if self._loading:
            return
        if self._name_auto:
            self.name.setText(B.short_name(text))
        self._changed()

    def _changed(self, *_):
        if not self._loading and self._srv is not None:
            self.store()
            self.edited.emit()

    def _pick_files_dir(self):
        start = os.path.expanduser(self.files_dir.text().strip() or B.LOCAL_FILES_DIR)
        p = QFileDialog.getExistingDirectory(self, "Folder that Files opens",
                                             start if os.path.isdir(start) else os.path.expanduser("~"))
        if p:
            home = os.path.expanduser("~")
            self.files_dir.setText("~" + p[len(home):] if p == home or p.startswith(home + "/") else p)

    def _pick_key(self):
        p, _ = QFileDialog.getOpenFileName(self, "SSH private key", os.path.expanduser("~/.ssh"))
        if p:
            self.ident.setText(p)
            self._changed()

    def _test(self):
        tmp = self.store(dataclasses.replace(self._srv))
        if not tmp.host and not tmp.local and not self.win.local:
            self.result.setText("Enter a host first.")
            return
        r = B.Remote(tmp, local=self.win.local)
        self.b_test.setEnabled(False)
        self.result.setText(f"Connecting to {html.escape(r.describe())}…")
        tested = self._srv

        def probe():
            r.ensure_master(force=True, interactive=True)    # host key question -> dialog
            return r.detect()

        def ok(info):
            tested.matlab_found = info["matlab"]             # offered in the New job window
            paths = [m["path"] for m in info["matlab"]]
            if paths and tested.matlab_bin in ("", "matlab"):
                tested.matlab_bin = paths[0]
            if not self.alive:
                return
            self.b_test.setEnabled(True)
            if tested is not self._srv:        # the user switched to another server meanwhile
                return
            lines = [f"<span style='color:{GREEN}'>✔ {'This PC' if tested.local else 'Connected'}</span>"
                     f"{':' if tested.local else ' to'} <b>{html.escape(info['host'])}</b> "
                     f"({info['ncpu']} cores, {html.escape(info['kernel'])})."]
            lines.append("tmux: available." if info["tmux"] else
                         "<span style='color:#d97706'>tmux not found</span> - jobs will run detached.")
            if info["matlab"]:
                lines.append("MATLAB found: " + ", ".join(
                    f"<tt>{html.escape(m['path'])}</tt> ({html.escape(m['release'] or '?')})"
                    for m in info["matlab"]))
                lines.append(f"New jobs use <tt>{html.escape(tested.matlab_bin)}</tt> "
                             "(change it in New job → MATLAB &amp; job options).")
            else:
                lines.append(f"<span style='color:{RED}'>No MATLAB found automatically</span> - in New job "
                             "→ MATLAB &amp; job options, type the full path, e.g. "
                             "/usr/local/MATLAB/R2024b/bin/matlab")
            self.result.setText("<br>".join(lines))

        def fail(exc):
            if not self.alive:
                return
            self.b_test.setEnabled(True)
            if tested is self._srv:
                self.result.setText(f"<span style='color:{RED}'>✖ {html.escape(str(exc))}</span>"
                                    .replace("\n", "<br>"))

        self.win.async_.run(probe, done=ok, error=fail)

    def _setup_key(self):
        tmp = self.store(dataclasses.replace(self._srv))
        if self.win.local or tmp.local:
            self.result.setText("This PC: nothing to set up.")
            return
        if not tmp.host:
            self.result.setText("Enter a host first.")
            return
        pub = B.find_public_key(tmp.identity_file)
        if not pub:
            if tmp.identity_file.strip():
                QMessageBox.warning(self, "Key not found",
                                    f"The public key {tmp.identity_file}.pub does not exist.")
                return
            if QMessageBox.question(
                    self, "Create an SSH key",
                    "You have no SSH key on this PC yet.\n\nCreate one now?\n\n"
                    "It is saved as ~/.ssh/id_ed25519 (private - never share it) and "
                    "~/.ssh/id_ed25519.pub (public - this is what gets copied to the server). "
                    "It has no passphrase, so keep your PC account protected by its own password."
                    ) != QMessageBox.StandardButton.Yes:
                return
            try:
                pub = B.create_key()
            except B.RemoteError as exc:
                QMessageBox.warning(self, "Could not create the key", str(exc))
                return
        if QMessageBox.question(
                self, "Set up key login",
                f"Copy your public key\n    {pub}\nto {tmp.target}?\n\n"
                "You will be asked for your password on the server once (and, the first time, "
                "whether to trust the server's identity). After that the dashboard logs in "
                "with the key, without a password.") != QMessageBox.StandardButton.Yes:
            return
        r = B.Remote(tmp)
        tested = self._srv
        self.b_key.setEnabled(False)
        self.b_test.setEnabled(False)
        self.result.setText(f"Copying the key to {html.escape(tmp.target)}…")

        def ok(res):
            if not self.alive:
                return
            self.b_key.setEnabled(True)
            self.b_test.setEnabled(True)
            if tested is not self._srv:
                return
            what = "was already there" if res == "present" else "was added"
            self.result.setText(f"<span style='color:{GREEN}'>✔ Your key {what}</span> on "
                                f"{html.escape(tmp.target)}. Testing the connection…")
            self._test()

        def fail(exc):
            if not self.alive:
                return
            self.b_key.setEnabled(True)
            self.b_test.setEnabled(True)
            if tested is self._srv:
                self.result.setText(f"<span style='color:{RED}'>✖ {html.escape(str(exc))}</span>"
                                    .replace("\n", "<br>"))

        self.win.async_.run(r.install_key, pub, done=ok, error=fail)


# --------------------------------------------------------------------------
# Settings: Notifications (desktop pop-up, and the message the servers send)
# --------------------------------------------------------------------------
NOTIFY_LABELS = {          # setting -> its name in the window (for "missing: ..." messages)
    "telegram_token": "Bot token", "telegram_chat": "Chat id",
    "ntfy_server": "Server", "ntfy_topic": "Topic",
    "pushover_user": "User key", "pushover_token": "API token",
    "webhook_url": "Webhook URL",
    "smtp_url": "SMTP server", "smtp_user": "User", "smtp_pass": "Password", "mail_to": "To",
    "custom": "Command",
}


class PageStack(QWidget):
    """Like QStackedWidget, but only as tall as the page shown (hidden pages take no room)."""

    def __init__(self):
        super().__init__()
        self._lay = QVBoxLayout(self)
        self._lay.setContentsMargins(0, 0, 0, 0)
        self._pages: list[QWidget] = []
        self._cur = -1

    def addWidget(self, w: QWidget):
        self._pages.append(w)
        self._lay.addWidget(w)
        w.setVisible(len(self._pages) == 1)
        if self._cur < 0:
            self._cur = 0

    def count(self) -> int:
        return len(self._pages)

    def widget(self, i: int) -> QWidget:
        return self._pages[i]

    def currentIndex(self) -> int:
        return self._cur

    def setCurrentIndex(self, i: int):
        self._cur = i
        for k, w in enumerate(self._pages):
            w.setVisible(k == i)


class NotifyEditor(QWidget):
    """Settings -> Notifications. The desktop pop-up comes from this app (while it is open);
    the phone / chat / e-mail message is sent by the server itself when a job ends, so it
    also arrives while this app or the PC is off."""

    def __init__(self, win: "MainWindow", cfg: B.Config):
        super().__init__()
        self.win = win
        self.cfg = cfg                      # the Settings window's copy (its server list)
        self.alive = True                   # False once the Settings window is closed
        n = B.notify_settings(cfg.remote_notify)
        self.fields: dict[str, QLineEdit | QPlainTextEdit] = {}
        self.secrets: list[QLineEdit] = []
        self.labels: list[QLabel] = []
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 4, 0)

        g1 = QGroupBox("On this computer")
        v1 = QVBoxLayout(g1)
        self.desktop = QCheckBox("Desktop notification when a job ends")
        self.desktop.setChecked(cfg.notify)
        v1.addWidget(self.desktop)
        v1.addWidget(self._hint("Shown while this app is open (it may be minimised)."))
        lay.addWidget(g1)

        g2 = QGroupBox("On your phone or by e-mail - sent by the server")
        f = QFormLayout(g2)
        f.addRow(self._hint("When a job ends, the server sends this message itself, so it also "
                            "arrives while this app or your PC is off."))
        self.service = QComboBox()
        for key, name in B.NOTIFY_SERVICES:
            self.service.addItem(name, key)
        f.addRow(self._lab("Send with:"), self.service)

        self.pages = PageStack()
        for key, _ in B.NOTIFY_SERVICES:
            self.pages.addWidget(self._page(key))
        f.addRow(self.pages)
        self.show_secrets = QCheckBox("Show tokens and passwords")
        self.show_secrets.toggled.connect(self._echo)
        f.addRow("", self.show_secrets)

        wrow = QHBoxLayout()
        self.on_finished = QCheckBox("finishes")
        self.on_failed = QCheckBox("fails")
        self.on_stopped = QCheckBox("is stopped")
        for w in (self.on_finished, self.on_failed, self.on_stopped):
            wrow.addWidget(w)
        wrow.addStretch(1)
        f.addRow(self._lab("Send when a job:"), wrow)
        lrow = QHBoxLayout()
        self.log_lines = QSpinBox()
        self.log_lines.setRange(0, 50)
        self.log_lines.setSpecialValueText("no")
        self.log_lines.setSuffix(" lines")
        lrow.addWidget(self.log_lines)
        lrow.addWidget(QLabel("from the end of its log (shows the MATLAB error)"))
        lrow.addStretch(1)
        f.addRow(self._lab("If it fails, add:"), lrow)
        self.show_folder = QCheckBox("Add the job's folder")
        f.addRow("", self.show_folder)

        trow = QHBoxLayout()
        self.test_srv = QComboBox()
        self.test_srv.setMinimumWidth(160)
        self.b_test = QPushButton(theme_icon("mail-send", QStyle.StandardPixmap.SP_ArrowRight),
                                  "Send a test message")
        self.b_test.setToolTip("The server sends a test message with the settings shown here "
                               "(also before you Save).")
        self.b_test.clicked.connect(self._test)
        trow.addWidget(self.test_srv)
        trow.addWidget(self.b_test)
        trow.addStretch(1)
        f.addRow(self._lab("Test from:"), trow)
        self.result = QLabel()
        self.result.setWordWrap(True)
        self.result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        f.addRow("", self.result)
        lay.addWidget(g2)
        lay.addWidget(self._hint(
            "Tokens and passwords are kept in your settings file and, on each server, in "
            "<tt>~/.mrdash_jobs/.notify/</tt> - both readable only by you. The servers get these settings "
            "when you press Save and with every launch. The New job window's "
            "<i>When it ends, run</i> still works as well, for one job."))
        lay.addStretch(1)

        # values
        self.service.setCurrentIndex(max(0, self.service.findData(n["service"])))
        for k, w in self.fields.items():
            if isinstance(w, QPlainTextEdit):
                w.setPlainText(n[k])
            else:
                w.setText(n[k])
        self.on_finished.setChecked(n["on_finished"])
        self.on_failed.setChecked(n["on_failed"])
        self.on_stopped.setChecked(n["on_stopped"])
        self.log_lines.setValue(n["log_lines"])
        self.show_folder.setChecked(n["show_folder"])
        # the labels of the service pages line up with "Send with:" and the others
        width = max(lab.sizeHint().width() for lab in self.labels)
        for lab in self.labels:
            lab.setMinimumWidth(width)
        self.service.currentIndexChanged.connect(self._service_changed)
        self._service_changed()
        self.fill_servers()

    # ---- building
    @staticmethod
    def _hint(text: str) -> QLabel:
        lab = QLabel(text)
        lab.setWordWrap(True)
        lab.setOpenExternalLinks(True)
        lab.setStyleSheet("color: palette(placeholder-text);")
        return lab

    def _lab(self, text: str) -> QLabel:
        lab = QLabel(text)
        self.labels.append(lab)
        return lab

    def _line(self, key: str, placeholder: str = "", secret: bool = False) -> QLineEdit:
        e = QLineEdit()
        e.setPlaceholderText(placeholder)
        if secret:
            e.setEchoMode(QLineEdit.EchoMode.Password)
            self.secrets.append(e)
        self.fields[key] = e
        return e

    def _page(self, key: str) -> QWidget:
        w = QWidget()
        f = QFormLayout(w)
        f.setContentsMargins(0, 0, 0, 0)
        if key == "none":
            f.addRow(self._hint("No message is sent from the servers. (The desktop notification "
                                "above does not depend on this.)"))
        elif key == "telegram":
            f.addRow(self._lab("Bot token:"), self._line("telegram_token", "123456789:AAH… from @BotFather", True))
            row = QHBoxLayout()
            row.addWidget(self._line("telegram_chat", "your chat with the bot, e.g. 123456789"), 1)
            self.b_chat = QPushButton("Find my chat id")
            self.b_chat.setToolTip("Asks Telegram (from this PC) who wrote to your bot")
            self.b_chat.clicked.connect(self._find_chat)
            row.addWidget(self.b_chat)
            f.addRow(self._lab("Chat id:"), row)
            f.addRow(self._hint(
                "1. In Telegram open <b>@BotFather</b>, send <tt>/newbot</tt> and choose a name; "
                "it gives you the bot token.<br>2. Open your new bot, press <b>Start</b> and send it "
                "any message.<br>3. Press <b>Find my chat id</b>."))
        elif key == "ntfy":
            f.addRow(self._lab("Server:"), self._line("ntfy_server", "https://ntfy.sh"))
            row = QHBoxLayout()
            row.addWidget(self._line("ntfy_topic", "a long name nobody can guess"), 1)
            b = QPushButton("New random topic")
            b.clicked.connect(self._random_topic)
            row.addWidget(b)
            f.addRow(self._lab("Topic:"), row)
            f.addRow(self._lab("Access token:"), self._line(
                "ntfy_token", "optional - only for a protected topic or your own server", True))
            f.addRow(self._hint(
                "Install the free <a href='https://ntfy.sh'>ntfy</a> app (Android, iOS), tap + and "
                "subscribe to the same topic. On ntfy.sh anyone who knows the topic can read the "
                "messages, so keep it long and random."))
        elif key == "pushover":
            f.addRow(self._lab("User key:"), self._line("pushover_user", "from your Pushover account page", True))
            f.addRow(self._lab("API token:"), self._line("pushover_token", "of an application you create there", True))
            f.addRow(self._hint(
                "<a href='https://pushover.net'>Pushover</a> (app for Android, iOS, desktop): your "
                "user key is on its web page after you log in; <i>Create an Application</i> there "
                "gives the API token."))
        elif key == "webhook":
            f.addRow(self._lab("Webhook URL:"), self._line("webhook_url", "https://discord.com/api/webhooks/…", True))
            f.addRow(self._hint(
                "Discord: channel settings → Integrations → Webhooks → New Webhook → Copy URL.<br>"
                "Slack: add the <i>Incoming Webhooks</i> app to a channel. "
                "Mattermost: Integrations → Incoming Webhooks."))
        elif key == "email":
            f.addRow(self._lab("SMTP server:"), self._line("smtp_url", "smtps://smtp.gmail.com:465"))
            f.addRow(self._lab("User:"), self._line("smtp_user", "username@gmail.com"))
            f.addRow(self._lab("Password:"), self._line("smtp_pass", "for Gmail: an app password", True))
            f.addRow(self._lab("From:"), self._line("mail_from", "empty = the user above"))
            f.addRow(self._lab("To:"), self._line("mail_to", "username@example.org (several: separate with commas)"))
            f.addRow(self._hint(
                "Gmail: turn on 2-step verification, then create an <i>app password</i> "
                "(Google account → Security → App passwords) and use it here, not your normal "
                "password. Other providers: <tt>smtps://host:465</tt>, or <tt>smtp://host:587</tt> "
                "(STARTTLS)."))
        elif key == "custom":
            e = QPlainTextEdit()
            e.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
            e.setPlaceholderText('e.g.  echo "$MRDASH_TEXT" | mail -s "$MRDASH_TITLE" username@example.org')
            e.setFixedHeight(58)
            self.fields["custom"] = e
            f.addRow(self._lab("Command:"), e)
            f.addRow(self._hint(
                "Shell lines run on the server. Variables: <tt>$MRDASH_TEXT</tt> (the whole message), "
                "<tt>$MRDASH_TITLE</tt>, <tt>$MRDASH_STATUS</tt>, <tt>$MRDASH_MESSAGE</tt>, <tt>$MRDASH_LABEL</tt>, "
                "<tt>$MRDASH_EXIT</tt>, <tt>$MRDASH_HOST</tt>, <tt>$MRDASH_FOLDER</tt>, <tt>$MRDASH_LOG</tt>, "
                "<tt>$MRDASH_RUNTIME</tt>."))
        return w

    # ---- behaviour
    def _echo(self, show: bool):
        for e in self.secrets:
            e.setEchoMode(QLineEdit.EchoMode.Normal if show else QLineEdit.EchoMode.Password)

    def _service_changed(self, *_):
        self.pages.setCurrentIndex(self.service.currentIndex())
        on = self.service.currentData() != "none"
        for w in (self.show_secrets, self.on_finished, self.on_failed, self.on_stopped,
                  self.log_lines, self.show_folder, self.test_srv, self.b_test):
            w.setEnabled(on)
        self.show_secrets.setVisible(self.service.currentData() in
                                     ("telegram", "ntfy", "pushover", "webhook", "email"))
        self.result.clear()

    def fill_servers(self):
        """The servers to test from (the Servers tab may have changed)."""
        cur = self.test_srv.currentData()
        self.test_srv.clear()
        for s in self.cfg.servers:
            if s.enabled and (s.host or s.local or self.win.local):
                self.test_srv.addItem(s.label, s.id)
        i = self.test_srv.findData(cur)
        self.test_srv.setCurrentIndex(i if i >= 0 else 0)

    def values(self) -> dict:
        n = {k: (w.toPlainText() if isinstance(w, QPlainTextEdit) else w.text().strip())
             for k, w in self.fields.items()}
        n.update(service=self.service.currentData(), on_finished=self.on_finished.isChecked(),
                 on_failed=self.on_failed.isChecked(), on_stopped=self.on_stopped.isChecked(),
                 log_lines=self.log_lines.value(), show_folder=self.show_folder.isChecked())
        return B.notify_settings(n)

    def missing_text(self) -> str:
        """'' when the chosen service has everything it needs, else what is missing."""
        miss = B.notify_missing(self.values())
        return ", ".join(NOTIFY_LABELS.get(k, k) for k in miss)

    def _say(self, text: str, colour: str = ""):
        if colour:
            text = f"<span style='color:{colour}'>{text}</span>"
        self.result.setText(text.replace("\n", "<br>"))

    def _random_topic(self):
        import secrets
        self.fields["ntfy_topic"].setText("mrdash-" + secrets.token_hex(10))

    def _find_chat(self):
        token = self.fields["telegram_token"].text().strip()
        if not token:
            self._say("Enter the bot token first.", RED)
            return
        self.b_chat.setEnabled(False)
        self._say("Asking Telegram…")

        def ok(chats):
            if not self.alive:
                return
            self.b_chat.setEnabled(True)
            if not chats:
                self._say("✖ Nobody wrote to this bot yet. Open your bot in Telegram, press Start, "
                          "send it a message, then try again.", RED)
                return
            cid, name = chats[-1]
            self.fields["telegram_chat"].setText(cid)
            others = f" ({len(chats) - 1} other chat(s) found too; the newest is used)" if len(chats) > 1 else ""
            self._say(f"✔ Chat id {html.escape(cid)} - {html.escape(name or 'your chat')}{others}. "
                      f"Now send a test message.", GREEN)

        def fail(exc):
            if self.alive:
                self.b_chat.setEnabled(True)
                self._say("✖ " + html.escape(str(exc)), RED)

        self.win.async_.run(B.telegram_chats, token, done=ok, error=fail)

    def _remote_for(self, sid: str) -> B.Remote | None:
        srv = next((s for s in self.cfg.servers if s.id == sid), None)
        if srv is None:
            return None
        st = self.win.states.get(sid)
        if st and st.srv.connection_key() == srv.connection_key():
            return st.remote                 # reuse the open connection
        return B.Remote(srv, self.win.local)

    def _test(self):
        missing = self.missing_text()
        if missing:
            self._say(f"✖ Fill in first: {html.escape(missing)}", RED)
            return
        r = self._remote_for(self.test_srv.currentData())
        if r is None:
            self._say("✖ Add a server first (Servers tab).", RED)
            return
        where = r.srv.label
        self.b_test.setEnabled(False)
        self._say(f"Sending a test message from {html.escape(where)}…")

        def ok(msg):
            if self.alive:
                self.b_test.setEnabled(True)
                self._say(f"✔ {html.escape(msg)} from {html.escape(where)} - check your phone or mailbox.",
                          GREEN)

        def fail(exc):
            if self.alive:
                self.b_test.setEnabled(True)
                self._say(f"✖ {html.escape(str(exc))}", RED)

        self.win.async_.run(r.test_notify, self.values(), done=ok, error=fail)


# --------------------------------------------------------------------------
# Settings dialog: Servers (+ − ↑ ↓ ⧉), General and Notifications
# --------------------------------------------------------------------------
class SettingsDialog(QDialog):
    def __init__(self, win: "MainWindow", select_id: str | None = None, add_new: bool = False,
                 add_pc: bool = False):
        super().__init__(win)
        self.win = win
        self.cfg = copy.deepcopy(win.cfg)       # edit a copy; Save hands it back
        self._cur_id: str | None = None
        self.setWindowTitle("Settings")
        self.setSizeGripEnabled(True)
        lay = QVBoxLayout(self)
        self.tabs = QTabWidget()
        lay.addWidget(self.tabs, 1)

        # ---- Servers tab
        st = QWidget()
        h = QHBoxLayout(st)
        left = QVBoxLayout()
        hint = QLabel("Top to bottom = order on the dashboard.\nDrag to reorder.")
        hint.setStyleSheet("color: palette(placeholder-text);")
        self.list = ReorderList()
        self.list.setMinimumWidth(220)
        self.list.setMaximumWidth(290)
        self.list.setSpacing(2)
        brow = QHBoxLayout()
        brow.setSpacing(4)

        def tbtn(text, tip, slot):
            b = QToolButton()
            b.setText(text)
            b.setToolTip(tip)
            b.setMinimumSize(34, 30)
            f = b.font()
            f.setPointSizeF(f.pointSizeF() * 1.25)
            f.setBold(True)
            b.setFont(f)
            b.clicked.connect(slot)
            brow.addWidget(b)
            return b

        self.b_add = tbtn("+", "Add a server", self.add_server)
        self.b_del = tbtn("−", "Remove the selected server", self.remove_server)
        self.b_up = tbtn("↑", "Move up", lambda: self.move(-1))
        self.b_down = tbtn("↓", "Move down", lambda: self.move(+1))
        self.b_dup = tbtn("⧉", "Duplicate the selected server (same user, key and job options; new host)",
                          self.duplicate_server)
        # its own row, with a name: easy to find
        self.b_pc = QPushButton(theme_icon("computer", QStyle.StandardPixmap.SP_ComputerIcon),
                                "Add this PC (no SSH)")
        self.b_pc.setToolTip("Add this PC: run MATLAB jobs on this computer, without SSH")
        self.b_pc.clicked.connect(self.add_this_pc)
        brow.addStretch(1)
        left.addWidget(hint)
        left.addWidget(self.list, 1)
        left.addLayout(brow)
        left.addWidget(self.b_pc)

        self.editor = ServerEditor(win)
        empty = QWidget()
        el = QVBoxLayout(empty)
        el.addStretch(1)
        msg = QLabel("<h3>No servers yet</h3>Click <b>+</b> to add the first one.<br>"
                     "You need to be able to log in with <tt>ssh</tt>; <b>Set up key login…</b> "
                     "helps with the SSH key.")
        msg.setAlignment(Qt.AlignmentFlag.AlignCenter)
        el.addWidget(msg)
        b_first = QPushButton("+  Add a server")
        b_first.clicked.connect(self.add_server)
        el.addWidget(b_first, 0, Qt.AlignmentFlag.AlignCenter)
        b_first_pc = QPushButton(theme_icon("computer", QStyle.StandardPixmap.SP_ComputerIcon),
                                 "Add this PC (no SSH)")
        b_first_pc.clicked.connect(self.add_this_pc)
        el.addWidget(b_first_pc, 0, Qt.AlignmentFlag.AlignCenter)
        el.addStretch(2)
        self.stack = QStackedWidget()
        self.stack.addWidget(self.editor)
        self.stack.addWidget(empty)
        h.addLayout(left)
        h.addWidget(self.stack, 1)
        self.tabs.addTab(st, "Servers")

        # ---- General tab
        gt = QWidget()
        f = QFormLayout(gt)
        c = self.cfg
        self.refresh = QSpinBox()
        self.refresh.setRange(2, 600)
        self.refresh.setSuffix(" s")
        self.refresh.setValue(int(c.refresh_s))
        self.tail = QSpinBox()
        self.tail.setRange(8, 8192)
        self.tail.setSuffix(" KB")
        self.tail.setValue(int(c.log_tail_kb))
        self.term = QLineEdit(c.terminal_cmd)
        found = find_terminal("")
        self.term.setPlaceholderText(f"auto ({' '.join(found)})" if found else "auto - none found")
        self.term.setToolTip("Used by Terminal and Watch in terminal; the ssh command is appended")
        self.files = QLineEdit(c.files_cmd)
        found_fm = find_file_manager("")
        self.files.setPlaceholderText(f"auto ({' '.join(found_fm)})" if found_fm
                                      else "auto - none found, the desktop default is used")
        self.files.setToolTip("Used by Files; it receives an sftp://user@host/path address")
        self.unmount = QCheckBox("Unmount the server folders opened with Files when the dashboard closes")
        self.unmount.setToolTip("Files and Nautilus keep an sftp:// folder mounted (in their sidebar) "
                                "until it is unmounted. Files ▾ also has an Unmount entry per server.")
        self.unmount.setChecked(c.unmount_on_exit)
        f.addRow("Refresh every:", self.refresh)
        f.addRow("Log shown on open:", self.tail)
        f.addRow("Terminal command:", self.term)
        f.addRow("File manager command:", self.files)
        f.addRow("", self.unmount)
        self.updates = QCheckBox("Check for updates (once a day, on GitHub)")
        self.updates.setToolTip("Only asks GitHub for the newest version number. Nothing about you, your "
                                "servers or your jobs is sent. Nothing is installed by itself.")
        self.updates.setChecked(c.check_updates)
        f.addRow("", self.updates)
        note = QLabel(f"Settings file: <tt>{html.escape(B.CONFIG_FILE)}</tt>")
        note.setStyleSheet("color: palette(placeholder-text);")
        note.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        f.addRow("", note)
        self.tabs.addTab(gt, "General")

        # ---- Notifications tab (scrolls on a small screen)
        self.notifier = NotifyEditor(win, self.cfg)
        ns = QScrollArea()
        ns.setWidgetResizable(True)
        ns.setFrameShape(QFrame.Shape.NoFrame)
        ns.setWidget(self.notifier)
        ns.viewport().setAutoFillBackground(False)
        self.notifier.setAutoFillBackground(False)
        self.notify_tab = ns
        self.tabs.addTab(ns, "Notifications")
        self.tabs.currentChanged.connect(lambda _i: self.notifier.fill_servers())

        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)

        self.list.currentRowChanged.connect(self._row_changed)
        self.list.reordered.connect(self._dropped)
        self.editor.edited.connect(self._refresh_current_item)
        self._fill(select_id)
        fit_to_screen(self, 860, max(520, self.sizeHint().height(),
                                     self.notifier.sizeHint().height() + 110))
        if add_new:
            QTimer.singleShot(0, self.add_server)
        elif add_pc:
            QTimer.singleShot(0, self.add_this_pc)

    def done(self, r):
        self.editor.alive = False
        self.notifier.alive = False
        super().done(r)

    # ---- list handling
    def _find(self, sid) -> B.Server | None:
        return next((s for s in self.cfg.servers if s.id == sid), None)

    @staticmethod
    def _item_text(s: B.Server) -> str:
        hidden = "" if s.enabled else "   (hidden)"
        where = "this computer - no SSH" if s.local else (s.target or "no host yet")
        return f"{s.label}{hidden}\n   {where}"

    def _commit(self):
        """Copy the form into the server it shows (before switching, moving or saving)."""
        srv = self._find(self._cur_id)
        if srv:
            self.editor.store(srv)

    def _fill(self, select_id=None):
        self._commit()
        self.list.blockSignals(True)
        self.list.clear()
        for s in self.cfg.servers:
            it = QListWidgetItem(self._item_text(s))
            it.setData(Qt.ItemDataRole.UserRole, s.id)
            self.list.addItem(it)
        self.list.blockSignals(False)
        ids = [s.id for s in self.cfg.servers]
        self._cur_id = None
        if ids:
            self.list.setCurrentRow(ids.index(select_id) if select_id in ids else 0)
        self._sync()

    def _row_changed(self, row):
        self._commit()
        it = self.list.item(row) if row >= 0 else None
        srv = self._find(it.data(Qt.ItemDataRole.UserRole)) if it else None
        self._cur_id = srv.id if srv else None
        if srv:
            self.editor.load(srv)
        self._sync()

    def _refresh_current_item(self):
        srv = self._find(self._cur_id)
        it = self.list.currentItem()
        if srv and it:
            it.setText(self._item_text(srv))

    def _dropped(self):
        order = [self.list.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.list.count())]
        self.cfg.servers.sort(key=lambda s: order.index(s.id))
        self._sync()

    def _sync(self):
        n, row = self.list.count(), self.list.currentRow()
        self.stack.setCurrentIndex(0 if n else 1)
        cur = self._find(self._cur_id)
        self.b_del.setEnabled(row >= 0)
        self.b_dup.setEnabled(row >= 0 and not (cur and cur.local))     # one "this PC" is enough
        self.b_pc.setEnabled(not any(s.local for s in self.cfg.servers))
        self.b_pc.setToolTip("Add this PC: run MATLAB jobs on this computer, without SSH"
                             if self.b_pc.isEnabled() else "This PC is already in the list")
        self.b_up.setEnabled(row > 0)
        self.b_down.setEnabled(0 <= row < n - 1)

    # ---- buttons
    def add_server(self):
        srv = B.Server()
        self.cfg.servers.append(srv)
        self._fill(srv.id)
        self.tabs.setCurrentIndex(0)
        self.editor.host.setFocus()

    def add_this_pc(self):
        """This computer as a server: jobs run here with bash, no SSH (at most one)."""
        have = next((s for s in self.cfg.servers if s.local), None)
        if have is None:
            have = B.Server.this_pc()
            self.cfg.servers.append(have)
        self._fill(have.id)
        self.tabs.setCurrentIndex(0)
        self.editor.name.setFocus()

    def duplicate_server(self):
        self._commit()
        cur = self._find(self._cur_id)
        if not cur:
            return
        new = dataclasses.replace(cur, id=B.new_id(), name="", host="", matlab_found=[])
        self.cfg.servers.insert(self.cfg.servers.index(cur) + 1, new)
        self._fill(new.id)
        self.editor.host.setFocus()

    def remove_server(self):
        cur = self._find(self._cur_id)
        if not cur:
            return
        where = "this PC" if cur.local else "the server"
        if (cur.host or cur.local) and QMessageBox.question(
                self, "Remove server",
                f"Remove “{cur.label}” from the dashboard?\n\nJobs and files on {where} are not "
                f"touched; you can add it again any time.") != QMessageBox.StandardButton.Yes:
            return
        i = self.cfg.servers.index(cur)
        self.cfg.servers.remove(cur)
        nxt = self.cfg.servers[min(i, len(self.cfg.servers) - 1)].id if self.cfg.servers else None
        self._fill(nxt)

    def move(self, delta: int):
        row = self.list.currentRow()
        new = row + delta
        if row < 0 or not 0 <= new < len(self.cfg.servers):
            return
        srv = self.cfg.servers.pop(row)
        self.cfg.servers.insert(new, srv)
        self._fill(srv.id)

    # ---- save
    def accept(self):
        self._commit()
        seen = {}
        for s in self.cfg.servers:
            s.host = s.host.strip()
            s.name = s.name.strip() or (B.LOCAL_NAME if s.local else B.short_name(s.host))
            if not s.host and not s.local and not self.win.local:
                self._fill(s.id)
                self.tabs.setCurrentIndex(0)
                QMessageBox.information(self, "Host missing",
                                        f"Enter a host for “{s.label}”, or remove it with −.")
                return
            key = s.label.lower()
            if key in seen:
                self._fill(s.id)
                self.tabs.setCurrentIndex(0)
                QMessageBox.information(self, "Same name twice",
                                        f"Two servers are called “{s.label}”. Give one of them another name.")
                return
            seen[key] = s.id
        c = self.cfg
        c.refresh_s = self.refresh.value()
        c.log_tail_kb = self.tail.value()
        missing = self.notifier.missing_text()
        if missing and QMessageBox.question(
                self, "Notifications not complete",
                f"{self.notifier.service.currentText()} still needs: {missing}.\n\n"
                f"Save anyway? Until it is complete, the servers send no message.") \
                != QMessageBox.StandardButton.Yes:
            self.tabs.setCurrentWidget(self.notify_tab)
            return
        c.notify = self.notifier.desktop.isChecked()
        c.remote_notify = self.notifier.values()
        c.terminal_cmd = self.term.text().strip()
        c.files_cmd = self.files.text().strip()
        c.unmount_on_exit = self.unmount.isChecked()
        c.check_updates = self.updates.isChecked()
        super().accept()


# --------------------------------------------------------------------------
# Keyboard shortcuts window (toolbar: Shortcuts)
# --------------------------------------------------------------------------
SHORTCUT_ROWS = [      # (id, where, what) - the keys you can change; defaults: B.SHORTCUT_DEFAULTS
    ("new_job", "Main window", "New job"),
    ("refresh", "Main window", "Refresh all servers now"),
    ("terminal", "Main window", "Terminal on the selected server"),
    ("files", "Main window", "Files: the selected server in your file manager"),
    ("filter", "Main window", "Jump to the job filter box (switches to the My jobs tab)"),
    ("remove", "Main window → job list", "Remove the selected finished jobs (only while the job list has focus)"),
    ("stop", "Main window → job list", "Stop the selected jobs (SIGTERM)"),
    ("run_again", "Main window → job list", "Run the selected job again"),
    ("edit_run", "Main window → job list", "Edit & run the selected job"),
    ("watch", "Main window → job list", "Watch the selected job in a terminal"),
    ("download", "Main window → job list", "Download results of the selected job"),
    ("settings", "Main window", "Settings"),
    ("shortcuts", "Main window", "This window (Shortcuts)"),
    ("help", "Main window", "Quick help (press again to bring it to the front)"),
]
FIXED_KEY_ROWS = [
    ("Enter", "New job", "Launch, whichever field has focus"),
    ("Esc", "New job, Settings, Shortcuts, Help, file browser", "Close without saving"),
    ("Tab", "New job → Sweep box", "Moves to the next field instead of typing a tab"),
]
MOUSE_ROWS = [
    ("Double-click a job", "Main window", "Jumps to its log"),
    ("Click a server row", "Main window", "Shows only that server's jobs; click again to show all"),
    ("Double-click a folder", "Browse server… / Browse this PC…", "Opens it"),
    ("Click a column header", "Job list", "Sorts the job list"),
]
RESERVED_KEYS = {"Return", "Enter", "Esc", "Tab", "Backtab"}


def key_problem(key: str) -> str:
    """Why this key cannot be a main-window shortcut ('' = it can)."""
    if not key:
        return ""
    if key in RESERVED_KEYS:
        return f"{key} is used inside the windows"
    mods = ("Ctrl+", "Alt+", "Meta+")
    base = key
    for m in ("Ctrl+", "Alt+", "Meta+", "Shift+"):
        base = base.replace(m, "")
    if not any(m in key for m in mods) and (len(base) == 1 or base in ("Space", "Backspace")):
        return f"{key} alone would stop you typing (add Ctrl or Alt)"
    return ""


class ShortcutsDialog(QDialog):
    """The shortcut list as a table (Key | Where | Action). The main-window keys can be changed."""

    def __init__(self, win: "MainWindow"):
        super().__init__(win)
        self.win = win
        self.setWindowTitle("Keyboard shortcuts")
        self.setSizeGripEnabled(True)
        lay = QVBoxLayout(self)
        intro = QLabel("Click a key in the <b>Key</b> column and press the new one; ✕ removes it. "
                       "Hover over a key to see its default. The other sections are fixed.")
        intro.setWordWrap(True)
        lay.addWidget(intro)
        t = self.table = QTableWidget(0, 3)
        t.setHorizontalHeaderLabels(["Key", "Where", "Action"])
        t.verticalHeader().setVisible(False)
        t.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        t.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        t.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        t.setAlternatingRowColors(True)
        t.setShowGrid(False)
        t.setWordWrap(False)
        h = t.horizontalHeader()
        h.setStretchLastSection(True)
        h.setHighlightSections(False)
        h.setSectionsClickable(False)
        t.verticalHeader().setDefaultSectionSize(32)
        lay.addWidget(t, 1)
        keys = B.shortcut_keys(win.cfg.shortcuts)
        self.edits: dict[str, QKeySequenceEdit] = {}
        self._section("Main window - you can change these")
        for sid, where, what in SHORTCUT_ROWS:
            ed = QKeySequenceEdit(QKeySequence(keys[sid]))
            ed.setClearButtonEnabled(True)
            ed.setMaximumSequenceLength(1)
            default = B.SHORTCUT_DEFAULTS[sid]
            ed.setToolTip(f"Default: {default or 'none'}")
            ed.keySequenceChanged.connect(self._check)
            r = self._row("", where, what)
            t.setCellWidget(r, 0, ed)
            self.edits[sid] = ed
        self._section("In windows")
        for key, where, what in FIXED_KEY_ROWS:
            self._row(key, where, what)
        self._section("Mouse")
        for key, where, what in MOUSE_ROWS:
            self._row(key, where, what)
        t.setColumnWidth(0, 200)
        t.setColumnWidth(1, 230)
        self.msg = QLabel()
        self.msg.setWordWrap(True)
        lay.addWidget(self.msg)
        row = QHBoxLayout()
        self.b_defaults = QPushButton(theme_icon("edit-undo", QStyle.StandardPixmap.SP_DialogResetButton),
                                      "Reset to defaults")
        self.b_defaults.setToolTip("Put back the keys the app comes with (saved only with Save)")
        self.b_defaults.clicked.connect(self.reset_defaults)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        self.b_save = bb.button(QDialogButtonBox.StandardButton.Save)
        row.addWidget(self.b_defaults)
        row.addStretch(1)
        row.addWidget(bb)
        lay.addLayout(row)
        self._check()
        fit_to_screen(self, 980, 34 * t.rowCount() + 170)

    def _row(self, key: str, where: str, what: str) -> int:
        t = self.table
        r = t.rowCount()
        t.insertRow(r)
        for c, text in enumerate((key, where, what)):
            it = QTableWidgetItem(text)
            it.setFlags(Qt.ItemFlag.ItemIsEnabled)
            it.setToolTip(text)                       # the full text when the column is narrow
            if c == 0 and text:
                f = it.font()
                f.setBold(True)
                it.setFont(f)
            t.setItem(r, c, it)
        return r

    def _section(self, title: str):
        t = self.table
        r = t.rowCount()
        t.insertRow(r)
        it = QTableWidgetItem(title)
        it.setFlags(Qt.ItemFlag.ItemIsEnabled)
        f = it.font()
        f.setBold(True)
        f.setPointSizeF(f.pointSizeF() * 1.08)
        it.setFont(f)
        it.setBackground(self.palette().mid())
        it.setForeground(self.palette().brightText())
        t.setItem(r, 0, it)
        t.setSpan(r, 0, 1, 3)

    def values(self) -> dict:
        return {sid: ed.keySequence().toString(QKeySequence.SequenceFormat.PortableText)
                for sid, ed in self.edits.items()}

    def problems(self) -> dict[str, str]:
        """id -> what is wrong with its key (used twice, reserved, ...)."""
        vals = self.values()
        out = {}
        for sid, key in vals.items():
            why = key_problem(key)
            if why:
                out[sid] = why
        names = {sid: what for sid, _, what in SHORTCUT_ROWS}
        for sid, key in vals.items():
            others = [names[o] for o, k in vals.items() if k and k == key and o != sid]
            if key and others and sid not in out:
                out[sid] = f"{key} is also used for: {', '.join(others)}"
        return out

    def _check(self, *_):
        bad = self.problems()
        for sid, ed in self.edits.items():
            ed.setStyleSheet(f"QLineEdit {{ border: 2px solid {RED}; }}" if sid in bad else "")
        self.b_save.setEnabled(not bad)
        if bad:
            self.msg.setText(f"<span style='color:{RED}'>✖ " + "<br>✖ ".join(
                html.escape(v) for v in dict.fromkeys(bad.values())) + "</span>")
        else:
            self.msg.setText("")

    def reset_defaults(self):
        for sid, ed in self.edits.items():
            ed.setKeySequence(QKeySequence(B.SHORTCUT_DEFAULTS[sid]))
        self._check()

    def accept(self):
        if self.problems():
            return
        super().accept()


# --------------------------------------------------------------------------
# Banner: one row per server
# --------------------------------------------------------------------------
class ServerRow(QFrame):
    clicked = Signal(str)

    def __init__(self, sid: str):
        super().__init__()
        self.sid = sid
        self.setObjectName("serverRow")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        h = QHBoxLayout(self)
        h.setContentsMargins(8, 3, 10, 3)
        h.setSpacing(14)
        self.dot = QLabel(dot(GREY))
        self.name = QLabel()
        self.cores = QLabel()
        self.cpu = Meter(130)
        self.load = QLabel()
        self.mem = Meter(180)
        self.disk = Meter(180)
        self.gpu = QLabel()
        self.msg = QLabel()
        self.mine = QLabel()
        for w in (self.dot, self.name, self.cores, self.cpu, self.load, self.mem, self.disk,
                  self.gpu, self.msg):
            h.addWidget(w)
        h.addStretch(1)
        h.addWidget(self.mine)
        self.cpu.setToolTip("Total CPU use of the whole server (all users)")
        self.mem.setToolTip("Memory in use on the server (all users)")
        self.disk.setToolTip("Space used on the disk holding your home folder")
        self._metrics = (self.cores, self.cpu, self.load, self.mem, self.disk, self.gpu, self.mine)
        # same height whether it shows meters or a "connecting…/offline" message
        self.setFixedHeight(max(self.cpu.height(), self.fontMetrics().height() + 4) + 8)
        self.set_selected(False)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.sid)
        super().mousePressEvent(event)

    def set_selected(self, on: bool):
        self.setStyleSheet(
            "#serverRow{border-radius:6px;border-left:3px solid %s;background:%s;}"
            % (("palette(highlight)", "palette(alternate-base)") if on else ("transparent", "transparent")))

    def show_state(self, st: ServerState, selected: bool):
        srv = st.srv
        self.set_selected(selected)
        self.name.setText(f"<b>{html.escape(srv.label)}</b>")
        tip = (f"{srv.label}  -  {st.remote.describe()}\n"
               f"Click to show only this server's jobs; click again to show all.")
        d, prev = st.data, st.prev
        if st.online is False or d is None:
            for w in self._metrics:
                w.setVisible(False)
            self.msg.setVisible(True)
            if st.online is False:
                self.dot.setText(dot(RED))
                self.msg.setText(f"<span style='color:{RED}'>offline</span> - "
                                 f"{html.escape(first_line(st.error) or 'no answer')}")
                tip = (f"{st.error}\n\nRetrying every {OFFLINE_RETRY_S} s. "
                       f"Jobs already running on the server are not affected.\n\n{tip}")
            else:
                self.dot.setText(dot(GREY))
                self.msg.setText("<span style='color:gray'>connecting…</span>")
            self.setToolTip(tip)
            return
        for w in self._metrics:
            w.setVisible(True)
        self.gpu.setVisible(bool(d["gpus"]))
        self.msg.setVisible(False)
        self.dot.setText(dot(GREEN))
        ncpu = d["ncpu"]
        self.cores.setText(f"{ncpu} cores")
        if prev and prev.get("cpu") and d.get("cpu"):
            dt = d["cpu"][0] - prev["cpu"][0]
            di = d["cpu"][1] - prev["cpu"][1]
            busy = max(0.0, min(1.0, 1 - di / dt)) if dt > 0 else 0.0
            self.cpu.set(busy, f"CPU {busy * 100:.0f} %")
        else:
            self.cpu.set(None, "CPU …")
        l1, l5, l15 = d["load"]
        self.load.setText(f"load <b>{l1:.1f}</b> / {ncpu}")
        self.load.setToolTip(f"Load average 1 / 5 / 15 min: {l1:.1f} / {l5:.1f} / {l15:.1f}\n"
                             f"({ncpu} cores; load ≈ number of busy cores)")
        tot, avail = d["mem"]
        if tot:
            self.mem.set((tot - avail) / tot, f"RAM {fmt_bytes(tot - avail)} / {fmt_bytes(tot)}")
        if d.get("disk") and d["disk"][0]:
            dt_, du, _ = d["disk"]
            self.disk.set(du / dt_, f"Disk {fmt_bytes(du)} / {fmt_bytes(dt_)}", 0.85, 0.95)
        if d["gpus"]:
            self.gpu.setText("  ".join(
                f"GPU{g['index']} <b>{g['util']:.0f}%</b> {g['mem_used'] / 1024:.1f}/"
                f"{g['mem_total'] / 1024:.0f} GB" for g in d["gpus"]))
            self.gpu.setToolTip("\n".join(g["name"] for g in d["gpus"]))
        running = sum(1 for j in d["jobs"] if j["status"] in ACTIVE and j["status"] not in ("queued", "paused"))
        queued = sum(1 for j in d["jobs"] if j["status"] in ("queued", "paused"))
        self.mine.setText(f"my jobs: <b>{running}</b> running" + (f" · {queued} queued" if queued else "")
                          + f" · {len(d['procs'])} MATLAB")
        other = d.get("other_hosts") or {}
        self.mine.setToolTip(
            "This server shares your home folder with " + ", ".join(sorted(other)) + ".\n"
            + "Their jobs (" + ", ".join(f"{h}: {n}" for h, n in sorted(other.items()))
            + ") are listed under their own server, not here." if other else "")
        self.setToolTip(tip)


# --------------------------------------------------------------------------
# Main window
# --------------------------------------------------------------------------
JOB_COLS = ["Status", "Server", "Job", "Issues", "PID", "CPU", "Memory", "Threads",
            "Run time", "Started", "Exit", "Mode", "MATLAB command"]
JOB_COL_WIDTHS = (115, 100, 220, 70, 65, 65, 80, 60, 85, 105, 40, 65)
JOB_TEXT_COLS = {"Status", "Server", "Job", "Mode", "MATLAB command"}   # first click sorts A→Z
PROC_COLS = ["Server", "PID", "Job", "CPU", "Memory", "Threads", "Run time", "Command line"]
JOB_SERVER_COL, PROC_SERVER_COL = 1, 0
WARN_COLOR, ERROR_COLOR, MRDASH_COLOR = "#d97706", "#e5484d", "#8a8f98"
SCAN_CHUNK = 1 << 20          # read at most 1 MB of one log per scan
SCAN_JOBS = 40                # logs per scan request
SCAN_FULL_LIMIT = 16 << 20    # a longer log seen for the first time: only its last part is read


def key_of(sid: str, ident) -> str:
    return f"{sid}|{ident}"


class JobScan:
    """What the job list knows about one job's log: its warnings and errors."""

    def __init__(self):
        self.scanner = B.LogScanner()
        self.offset = 0               # bytes of the log read so far
        self.partial = False          # a very long log: only its end was read
        self.flushed = False


class MainWindow(QMainWindow):
    def __init__(self, cfg: B.Config, local: bool = False):
        super().__init__()
        self.cfg = cfg
        self.local = local
        self._screen_watch = False     # showEvent: shrink if it lands on a smaller screen
        self.persist = not local          # test mode never touches the real settings file
        self.async_ = Async(self)
        self.states: dict[str, ServerState] = {}
        self.rows: dict[str, ServerRow] = {}
        self.filter_id: str | None = None
        self._log_key = None
        self._log_group = None
        self._log_off = -1
        self._log_gen = 0
        self._log_busy = False
        self._log_mstate = ""                     # inside a MATLAB warning/error (log colours)
        self.scans: dict[str, JobScan] = {}       # job key -> warnings and errors
        self._select_after = None
        self._jobs_total = 0
        self._editing = False
        self.detect_tried: set[str] = set()       # servers where MATLAB was looked for this session
        self.opened_mounts: dict[str, str] = {}   # server id -> sftp:// root opened with Files
        self._expanded: set[str] = set()           # sweep rows shown open (▾) in the job list
        self._group_members: dict[str, list[str]] = {}   # sweep row key -> its job keys (as shown)
        self._group_names: dict[str, str] = {}

        self.setWindowTitle(B.APP_TITLE)
        icon_path = os.path.join(HERE, "mrdash_icon.svg")
        if os.path.exists(icon_path):
            self.setWindowIcon(QIcon(icon_path))
        self._build_toolbar()
        self._build_body()
        self.status_right = QLabel()
        self.statusBar().addPermanentWidget(self.status_right)

        self._restore_layout()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.apply_config(cfg, save=False)
        if B.LOAD_WARNING and not local:
            QTimer.singleShot(300, lambda: QMessageBox.warning(self, "Settings could not be read",
                                                               B.LOAD_WARNING))

    # ---------------------------------------------------------------- UI build
    def _restore_layout(self):
        """Open centred on the screen the app starts on (the one under the mouse), at a size
        that leaves room around it. The last size is reused only if it still fits that screen
        - not after a switch to a smaller monitor or a bigger scaling."""
        st = QSettings(B.APP_ID, "window")
        scr = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        geo = st.value("geometry")
        restored = bool(geo) and self.restoreGeometry(geo)
        if scr is not None:
            a = scr.availableGeometry()
            if self.isMaximized() or self.isFullScreen():
                pass                                   # restoreGeometry handled it
            else:
                if not (restored and self.width() <= a.width() * 0.95 and self.height() <= a.height() * 0.92):
                    self.resize(*comfortable_size(a))
                center_on(self, a)
        elif not restored:
            self.resize(1280, 820)
        if st.value("jobs_columns") == "|".join(JOB_COLS):      # same columns as when it was saved
            if st.value("jobs_header"):
                self.jobs.horizontalHeader().restoreState(st.value("jobs_header"))
        if st.value("splitter"):
            self.splitter.restoreState(st.value("splitter"))
        self.jobs.horizontalHeader().setSortIndicator(self.job_sort[0], Qt.SortOrder.DescendingOrder)

    def _fit_current_screen(self, *_):
        """Moved to (or opened by the compositor on) a smaller screen: shrink to fit it."""
        if self.isMaximized() or self.isFullScreen() or not self.isVisible():
            return
        scr = self.screen()
        if scr is None:
            return
        a = scr.availableGeometry()
        if self.width() > a.width() or self.height() > a.height():
            self.resize(*comfortable_size(a))
            center_on(self, a)

    def showEvent(self, ev):
        super().showEvent(ev)
        if not self._screen_watch and self.windowHandle() is not None:
            self._screen_watch = True
            self.windowHandle().screenChanged.connect(self._fit_current_screen)
            QTimer.singleShot(0, self._fit_current_screen)

    def _save_layout(self):
        st = QSettings(B.APP_ID, "window")
        st.setValue("geometry", self.saveGeometry())
        st.setValue("splitter", self.splitter.saveState())
        st.setValue("jobs_header", self.jobs.horizontalHeader().saveState())
        st.setValue("jobs_columns", "|".join(JOB_COLS))

    # ---------------------------------------------------------------- UI build
    def _build_toolbar(self):
        tb = QToolBar("Main")
        tb.setMovable(False)
        tb.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.addToolBar(tb)
        self.tb = tb
        SP = QStyle.StandardPixmap

        def act(text, icon, fallback, slot, shortcut=None, tip=None, menu=None):
            a = QAction(theme_icon(icon, fallback), text, self)
            a.triggered.connect(slot)
            if shortcut:
                a.setShortcut(QKeySequence(shortcut))
            a.setToolTip(tip or text)
            tb.addAction(a)
            if menu is not None:           # split button: click = action, ▾ = menu
                a.setMenu(menu)
                w = tb.widgetForAction(a)
                if isinstance(w, QToolButton):
                    w.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
            return a

        self.a_new = act("New job", "media-playback-start", SP.SP_MediaPlay, lambda: self.new_job(),
                         None, "Launch a MATLAB script or command on a server")
        self.a_auto = QAction("Refresh automatically", self)
        self.a_auto.setCheckable(True)
        self.a_auto.setChecked(True)
        self.a_auto.toggled.connect(self._auto_toggled)
        m_refresh = QMenu(self)
        m_refresh.addAction(self.a_auto)
        self.a_refresh = act("Refresh", "view-refresh", SP.SP_BrowserReload, lambda: self.refresh(force=True),
                             None, "Check all servers now - ▾ to pause the automatic refresh", m_refresh)
        tb.addSeparator()
        self.m_term, self.m_files = QMenu(self), QMenu(self)
        self.m_term.aboutToShow.connect(self._fill_term_menu)
        self.m_files.aboutToShow.connect(self._fill_files_menu)
        self.a_term = act("Terminal", "utilities-terminal", SP.SP_ComputerIcon,
                          lambda: self._on_current(self.server_terminal), None,
                          "SSH terminal on the selected server (▾ other servers, the job's folder)", self.m_term)
        self.a_files = act("Files", "folder-remote", SP.SP_DirIcon,
                           lambda: self._on_current(self.server_files), None,
                           "The selected server in your file manager; this PC: your MATLAB folder (▾ other servers, unmount)",
                           self.m_files)
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        tb.addWidget(spacer)
        self.a_settings = act("Settings", "preferences-system", SP.SP_FileDialogDetailedView,
                              lambda: self.open_settings(), None, "Servers and general settings")
        self.a_shortcuts = act("Shortcuts", "preferences-desktop-keyboard-shortcuts",
                               SP.SP_FileDialogListView, self.open_shortcuts, None,
                               "Keyboard shortcuts: see them all, and change the main window's keys")
        m_help = QMenu(self)
        m_help.addAction("About and quick help", self.show_help)
        m_help.addAction("User guide", self.open_guide)
        m_help.addAction("Check for updates…", lambda: self.check_for_updates(manual=True))
        m_help.addSeparator()
        m_help.addAction("Open the app's log file", self.open_app_log)
        m_help.addAction("Copy diagnostics (for a bug report)", self.copy_diagnostics)
        self.a_help = act("Help", "help-about", SP.SP_DialogHelpButton, self.show_help, None, "Quick help", m_help)

    def _auto_toggled(self, on: bool):
        if on:
            self.timer.start()
            self.status_right.setText("")
            self.refresh(force=True)
        else:
            self.timer.stop()
            self.status_right.setText("auto-refresh paused (Refresh ▾) ")

    def _build_body(self):
        central = QWidget()
        v = QVBoxLayout(central)
        v.setContentsMargins(6, 6, 6, 0)
        v.addWidget(self._build_update_bar())

        # ---- banner (one row per server)
        self.banner = QScrollArea()
        self.banner.setWidgetResizable(True)
        self.banner.setFrameShape(QFrame.Shape.NoFrame)
        self.banner.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.banner_inner = QWidget()
        self.banner_lay = QVBoxLayout(self.banner_inner)
        self.banner_lay.setContentsMargins(4, 4, 4, 4)
        self.banner_lay.setSpacing(2)
        self.banner.setWidget(self.banner_inner)
        self.banner_inner.setAutoFillBackground(False)     # on the raised panel, as the tabs below
        self.banner.viewport().setAutoFillBackground(False)
        banner_panel = Surface(margin=2)
        banner_panel.vbox().addWidget(self.banner)
        v.addWidget(banner_panel)

        self.tabs = QTabWidget()
        SP = QStyle.StandardPixmap

        # ---- jobs tab
        jt = QWidget()
        jl = QVBoxLayout(jt)
        jl.setContentsMargins(4, 6, 4, 4)
        row = QHBoxLayout()
        self.b_stop = tool_button("Stop", theme_icon("media-playback-stop", SP.SP_MediaStop),
                                  lambda: self.stop_jobs("TERM"),
                                  "Ask MATLAB to stop: SIGTERM to the whole job (▾ Force kill)",
                                  [("Force kill (SIGKILL)", lambda: self.stop_jobs("KILL"))])
        row.addWidget(self.b_stop)
        self.m_queue = QMenu(self)
        for text, how in (("Move to the front", "top"), ("Move up", "up"), ("Move down", "down"),
                          ("Move to the back", "bottom")):
            self.m_queue.addAction(text, lambda how=how: self.queue_move(how))
        self.m_queue.addSeparator()
        self.m_queue.addAction("Pause (let the others pass)", lambda: self.queue_pause(True))
        self.m_queue.addAction("Resume", lambda: self.queue_pause(False))
        self.m_queue.addSeparator()
        self.m_queue.addAction("Max jobs at once…", self.queue_limit)
        self.b_queue = QToolButton()
        self.b_queue.setText("Queue")
        self.b_queue.setIcon(theme_icon("view-sort-ascending", SP.SP_ArrowUp))
        self.b_queue.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.b_queue.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.b_queue.setMenu(self.m_queue)
        self.b_queue.setToolTip("Waiting jobs: change their order, pause or resume them, or their "
                                "Max jobs at once")
        row.addWidget(self.b_queue)
        row.addSpacing(12)
        self.b_again = tool_button("Run again", theme_icon("view-refresh", SP.SP_BrowserReload),
                                   self.run_again, "Start the same job again with the same settings, "
                                   "on the same server")
        self.b_edit = tool_button("Edit && run…", theme_icon("document-edit", SP.SP_FileDialogContentsView),
                                  self.edit_and_run, "The New job window, filled in with this job and its "
                                  "options (you can change anything, also the server)")
        row.addWidget(self.b_again)
        row.addWidget(self.b_edit)
        row.addSpacing(12)
        self.b_watch = tool_button("Watch", theme_icon("utilities-terminal", SP.SP_ComputerIcon),
                                   self.watch_job, "Watch in a terminal - tmux jobs: attach to the session "
                                   "(detach with Ctrl+B then D).\nDetached jobs: follow the log with tail -f.")
        self.b_download = tool_button("Download…", theme_icon("document-save", SP.SP_DialogSaveButton),
                                      self.download_results,
                                      "Copy result files or folders from the job's working folder to this PC")
        row.addWidget(self.b_watch)
        row.addWidget(self.b_download)
        row.addStretch(1)
        self.b_remove = tool_button("Remove", theme_icon("edit-delete", SP.SP_TrashIcon), self.remove_jobs,
                                    "Remove the selected finished jobs from the list (deletes their "
                                    "record; a log file you named yourself is kept)")
        self.b_clean = tool_button("Clean up…", theme_icon("edit-clear", SP.SP_DialogResetButton),
                                   self.clean_up, "Remove all finished jobs older than a number of days")
        row.addWidget(self.b_remove)
        row.addWidget(self.b_clean)
        jl.addLayout(row)

        frow = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Filter jobs: label, script, command, folder, server, id…")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(lambda _: self._rebuild_tables())
        self.status_filter = QComboBox()
        for text, _ in STATUS_FILTERS:
            self.status_filter.addItem(text)
        self.status_filter.currentIndexChanged.connect(lambda _: self._rebuild_tables())
        self.filter_lbl = QLabel()
        self.filter_lbl.linkActivated.connect(lambda _: self.set_filter(None))
        frow.addWidget(self.search, 1)
        frow.addWidget(self.status_filter)
        frow.addSpacing(8)
        frow.addWidget(self.filter_lbl)
        jl.addLayout(frow)
        find = self.a_find = QAction("Filter jobs", self)
        find.triggered.connect(lambda: (self.tabs.setCurrentIndex(0), self.search.setFocus()))
        self.addAction(find)

        self.empty = QWidget()
        el = QVBoxLayout(self.empty)
        el.setContentsMargins(0, 14, 0, 14)
        self.empty_lbl = QLabel()
        self.empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_lbl.setStyleSheet("color: palette(placeholder-text);")
        self.b_empty = QPushButton("+  Add a server")
        self.b_empty.clicked.connect(lambda: self.open_settings(add_new=True))
        el.addWidget(self.empty_lbl)
        self.b_empty_pc = QPushButton(theme_icon("computer", SP.SP_ComputerIcon), "Add this PC (no SSH)")
        self.b_empty_pc.setToolTip("MATLAB is installed on this computer: run jobs here, without a server")
        self.b_empty_pc.clicked.connect(lambda: self.open_settings(add_pc=True))
        erow = QHBoxLayout()
        erow.addStretch(1)
        erow.addWidget(self.b_empty)
        erow.addWidget(self.b_empty_pc)
        erow.addStretch(1)
        el.addLayout(erow)
        jl.addWidget(self.empty)

        self.jobs = make_table(JOB_COLS)
        for i, w in enumerate(JOB_COL_WIDTHS):
            self.jobs.setColumnWidth(i, w)
        self.job_sort = (JOB_COLS.index("Started"), True)     # (column, descending)
        hh = self.jobs.horizontalHeader()
        hh.setSortIndicatorShown(True)
        hh.setSortIndicator(self.job_sort[0], Qt.SortOrder.DescendingOrder)
        hh.setSectionsClickable(True)
        hh.sectionClicked.connect(self._sort_jobs)
        self.jobs.itemSelectionChanged.connect(self._job_selected)
        self.jobs.customContextMenuRequested.connect(self._jobs_menu)
        self.jobs.doubleClicked.connect(lambda _: self.log.setFocus())
        self.jobs.cellClicked.connect(self._cell_clicked)
        jl.addWidget(self.jobs, 1)
        self.tabs.addTab(jt, "My jobs")

        # ---- processes tab
        pt = QWidget()
        pl = QVBoxLayout(pt)
        pl.setContentsMargins(4, 6, 4, 4)
        prow = QHBoxLayout()
        info = QLabel("Every MATLAB process running under your user on the servers - "
                      "including ones you started yourself from a terminal.")
        info.setStyleSheet("color: palette(placeholder-text);")
        self.b_pstop = tool_button("Stop", theme_icon("media-playback-stop", SP.SP_MediaStop),
                                   lambda: self.kill_procs("TERM"),
                                   "SIGTERM to the selected MATLAB processes and their children (▾ Force kill)",
                                   [("Force kill (SIGKILL)", lambda: self.kill_procs("KILL"))])
        prow.addWidget(self.b_pstop)
        prow.addSpacing(12)
        prow.addWidget(info, 1)
        pl.addLayout(prow)
        self.procs = make_table(PROC_COLS)
        for i, w in enumerate((110, 80, 200, 80, 85, 65, 90)):
            self.procs.setColumnWidth(i, w)
        self.procs.itemSelectionChanged.connect(self._update_buttons)
        self.procs.customContextMenuRequested.connect(self._procs_menu)
        pl.addWidget(self.procs, 1)
        self.tabs.addTab(pt, "All my MATLAB processes")

        # ---- log panel
        lw = Surface(margin=6)                       # same raised panel as the job tabs above
        ll = lw.vbox()
        lrow = QHBoxLayout()
        self.lbl_log = QLabel("<b>Log</b> - select a job above")
        self.b_warn = QToolButton()
        self.b_err = QToolButton()
        for b, color, tip, state in ((self.b_warn, WARN_COLOR, "warning", 1), (self.b_err, ERROR_COLOR, "error", 2)):
            b.setAutoRaise(True)
            b.setStyleSheet(f"QToolButton {{ color: {color}; font-weight: bold; padding: 2px 6px; }}")
            b.setToolTip(f"Number of MATLAB {tip}s in the whole log - click to jump to the next one shown here")
            b.clicked.connect(lambda _=False, s=state: self._jump_issue(s))
            b.setVisible(False)
        self.log_find = QLineEdit()
        self.log_find.setPlaceholderText("Find in log…")
        self.log_find.setClearButtonEnabled(True)
        self.log_find.setMaximumWidth(220)
        self.log_find.setToolTip("Enter: next match · Shift+Enter: previous match")
        self.log_find.returnPressed.connect(lambda: self._find_in_log(backward=bool(
            QApplication.keyboardModifiers() & Qt.KeyboardModifier.ShiftModifier)))
        self.chk_follow = QCheckBox("Follow")
        self.chk_follow.setChecked(True)
        self.chk_follow.setToolTip("Keep scrolling to the newest output")
        self.chk_wrap = QCheckBox("Wrap lines")
        b_reload = QPushButton(theme_icon("view-refresh", SP.SP_BrowserReload), "Reload")
        b_reload.clicked.connect(self._reload_log)
        lrow.addWidget(self.lbl_log, 1)
        lrow.addWidget(self.b_warn)
        lrow.addWidget(self.b_err)
        lrow.addSpacing(6)
        lrow.addWidget(self.log_find)
        lrow.addWidget(self.chk_follow)
        lrow.addWidget(self.chk_wrap)
        lrow.addWidget(b_reload)
        ll.addLayout(lrow)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(100000)
        self.log.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.log.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.log_formats = {"": QTextCharFormat()}
        for kind, color in (("w", WARN_COLOR), ("e", ERROR_COLOR), ("m", MRDASH_COLOR)):
            f = QTextCharFormat()
            f.setForeground(QColor(color))
            self.log_formats[kind] = f
        self.chk_wrap.toggled.connect(lambda on: self.log.setLineWrapMode(
            QPlainTextEdit.LineWrapMode.WidgetWidth if on else QPlainTextEdit.LineWrapMode.NoWrap))
        ll.addWidget(self.log, 1)

        self.splitter = QSplitter(Qt.Orientation.Vertical)
        self.splitter.addWidget(self.tabs)
        self.splitter.addWidget(lw)
        self.splitter.setStretchFactor(0, 3)
        self.splitter.setStretchFactor(1, 2)
        v.addWidget(self.splitter, 1)
        self.setCentralWidget(central)

        delete = self.a_delete = QAction("Remove", self)
        delete.triggered.connect(lambda: self.remove_jobs() if self.jobs.hasFocus() else None)
        self.addAction(delete)

        # keyboard shortcuts (Shortcuts window): one action each; job buttons only when enabled
        self.key_actions: dict[str, QAction] = {
            "new_job": self.a_new, "refresh": self.a_refresh, "terminal": self.a_term,
            "files": self.a_files, "filter": self.a_find, "remove": self.a_delete,
            "settings": self.a_settings, "shortcuts": self.a_shortcuts, "help": self.a_help}
        self.key_buttons: dict[str, QToolButton] = {
            "stop": self.b_stop, "run_again": self.b_again, "edit_run": self.b_edit,
            "watch": self.b_watch, "download": self.b_download, "remove": self.b_remove}
        for sid in ("stop", "run_again", "edit_run", "watch", "download"):
            b = self.key_buttons[sid]
            a = QAction(b.text().replace("&&", "&"), self)
            a.triggered.connect(lambda _=False, b=b: b.click() if b.isEnabled() else None)
            self.addAction(a)
            self.key_actions[sid] = a
        self._key_tips = {sid: a.toolTip() for sid, a in self.key_actions.items() if sid not in self.key_buttons}
        self._key_tips.update({sid: b.toolTip() for sid, b in self.key_buttons.items()})

    # ---------------------------------------------------------------- updates
    def _build_update_bar(self) -> QWidget:
        """'Version x is available', above the servers; hidden until there is one."""
        self.update_version = ""
        self.update_timer = QTimer(self)
        self.update_timer.timeout.connect(self.check_for_updates)
        self._update_busy = False
        self.update_bar = Surface(margin=6)
        h = QHBoxLayout()
        self.update_lbl = QLabel()
        self.update_lbl.setWordWrap(True)
        b_get = QPushButton("What's new and download…")
        b_get.setToolTip("Opens the page of the new version in your browser")
        b_get.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(B.release_page(self.update_version))))
        b_later = QPushButton("Later")
        b_later.setToolTip("Remind me tomorrow")
        b_later.clicked.connect(self._update_later)
        b_skip = QPushButton("Skip this version")
        b_skip.setToolTip("Say nothing until there is an even newer version")
        b_skip.clicked.connect(self._update_skip)
        self.b_update_get, self.b_update_later, self.b_update_skip = b_get, b_later, b_skip
        h.addWidget(self.update_lbl, 1)
        for b in (b_get, b_later, b_skip):
            h.addWidget(b)
        self.update_bar.vbox().addLayout(h)
        self.update_bar.setVisible(False)
        return self.update_bar

    @staticmethod
    def _update_store() -> QSettings:
        return QSettings(B.APP_ID, "window")

    def start_update_checks(self):
        """Called once by main(): show what is already known, then look now and then."""
        if self.cfg.check_updates:
            self._show_update(str(self._update_store().value("update/found") or ""))
        self.update_timer.start(UPDATE_TICK_MS)
        QTimer.singleShot(5000, self, self.check_for_updates)       # the servers come first

    def check_for_updates(self, manual: bool = False):
        """Ask GitHub for the newest version, in the background. By itself: once a day, and silent
        when it fails. From the Help menu: always, with an answer."""
        if self._update_busy:
            return
        if not manual:
            if not self.cfg.check_updates:
                return
            last = to_int(self._update_store().value("update/checked"))
            if 0 <= time.time() - last < UPDATE_EVERY_S:
                self._show_update(str(self._update_store().value("update/found") or ""))   # "Later" is over?
                return
        self._update_busy = True
        self.async_.run(B.latest_version, done=lambda v: self._update_answer(v, manual),
                        error=lambda exc: self._update_failed(exc, manual))

    def _update_answer(self, version: str, manual: bool):
        self._update_busy = False
        s = self._update_store()
        s.setValue("update/checked", int(time.time()))
        s.setValue("update/found", version)
        if manual:                                  # asked for: forget Later and Skip
            s.remove("update/later")
            s.remove("update/skip")
        if self.cfg.check_updates or manual:
            self._show_update(version)
        if manual and not B.is_newer(version):
            QMessageBox.information(self, "Check for updates",
                                    f"You have the newest version ({B.APP_VERSION}).")

    def _update_failed(self, exc, manual: bool):
        self._update_busy = False
        B.log.info("update check failed: %s", first_line(str(exc), 200))
        if manual:
            QMessageBox.information(self, "Check for updates", str(exc))

    def _show_update(self, version: str):
        s = self._update_store()
        later = to_int(s.value("update/later")) - time.time()
        show = (B.is_newer(version) and str(s.value("update/skip") or "") != version
                and not 0 < later <= UPDATE_EVERY_S)
        self.update_version = version if show else ""
        if show:
            self.update_lbl.setText(
                f"<b>Version {html.escape(version)} is available</b> (you have {B.APP_VERSION}). "
                f"{update_steps()} Your settings and jobs are kept.")
        self.update_bar.setVisible(show)

    def _update_later(self):
        self._update_store().setValue("update/later", int(time.time()) + UPDATE_EVERY_S)
        self.update_bar.setVisible(False)

    def _update_skip(self):
        self._update_store().setValue("update/skip", self.update_version)
        self.update_bar.setVisible(False)

    # ---------------------------------------------------------------- servers
    def visible_states(self) -> list[ServerState]:
        return [st for st in self.states.values() if st.srv.enabled]

    def shown_states(self) -> list[ServerState]:
        return [st for st in self.visible_states() if self.filter_id in (None, st.srv.id)]

    def current_state(self) -> ServerState | None:
        """The server the toolbar's Terminal / Files / New job act on."""
        if self.filter_id in self.states:
            return self.states[self.filter_id]
        pair = self.job(self.current_job_key())
        if pair:
            return pair[0]
        vis = self.visible_states()
        return vis[0] if vis else None

    def apply_config(self, new: B.Config, save: bool = True):
        old = self.states
        self.cfg = new
        if save:
            self.save_cfg()
        self.states = {}
        for srv in new.servers:
            st = old.pop(srv.id, None)
            if st and st.srv.connection_key() == srv.connection_key():
                st.remote.srv = srv              # same connection: keep its data
            else:
                if st:
                    st.remote.close()
                st = ServerState(srv, self.local)
            self.states[srv.id] = st
        for st in old.values():
            st.remote.close()
        # a server folder opened with Files whose server is gone, hidden or moved: unmount it
        for sid, root in list(self.opened_mounts.items()):
            srv = new.server(sid)
            if srv is None or not srv.enabled or B.sftp_root(srv) != root:
                del self.opened_mounts[sid]
                self._unmount_now([root])
        if self.filter_id and (self.filter_id not in self.states
                               or not self.states[self.filter_id].srv.enabled):
            self.filter_id = None
        self.async_.pool.setMaxThreadCount(max(6, 2 * len(self.states) + 2))
        if not new.check_updates:
            self.update_bar.setVisible(False)
        self.timer.start(max(2, int(new.refresh_s)) * 1000)
        if not self.a_auto.isChecked():
            self.timer.stop()
        self._build_banner()
        has = bool(self.visible_states())
        for a in (self.a_new, self.a_term, self.a_files, self.a_refresh):
            a.setEnabled(has)
        self.apply_shortcuts()
        self._rebuild_tables()
        self._update_buttons()

    # ---------------------------------------------------------------- shortcuts
    def key_text(self, sid: str) -> str:
        """The key of a shortcut as shown, e.g. 'Ctrl+N' ('' = none)."""
        return QKeySequence(B.shortcut_keys(self.cfg.shortcuts)[sid]).toString(
            QKeySequence.SequenceFormat.NativeText)

    def key_tip(self, sid: str, base: str | None = None) -> str:
        """A tooltip with the shortcut's current key, e.g. 'New job  (Ctrl+N)'."""
        key = self.key_text(sid)
        return (self._key_tips[sid] if base is None else base) + (f"  ({key})" if key else "")

    def apply_shortcuts(self):
        """Give every action its key (Shortcuts window) and show the key in its tooltip."""
        keys = B.shortcut_keys(self.cfg.shortcuts)
        for sid, a in self.key_actions.items():
            a.setShortcut(QKeySequence(keys[sid]))
            tip = self.key_tip(sid)
            if sid in self.key_buttons:
                self.key_buttons[sid].setToolTip(tip)
            if sid not in self.key_buttons or sid == "remove":
                a.setToolTip(tip)

    def open_shortcuts(self):
        dlg = ShortcutsDialog(self)
        accepted = exec_free(dlg) == QDialog.DialogCode.Accepted
        values = dlg.values()
        dlg.deleteLater()
        if accepted:
            self.cfg.shortcuts = values
            self.save_cfg()
            self.apply_shortcuts()
            self.statusBar().showMessage("Keyboard shortcuts saved", 6000)

    def save_cfg(self):
        if self.persist:
            try:
                self.cfg.save()
            except OSError as exc:
                QMessageBox.warning(self, "Settings not saved", f"Could not write {B.CONFIG_FILE}:\n{exc}")

    def _build_banner(self):
        while self.banner_lay.count():
            w = self.banner_lay.takeAt(0).widget()
            if w:
                w.hide()               # disappear now, not at the next event-loop turn
                w.setParent(None)
                w.deleteLater()
        self.rows = {}
        vis = self.visible_states()
        if not vis:
            row = QWidget()
            h = QHBoxLayout(row)
            h.setContentsMargins(8, 4, 8, 4)
            hidden = len(self.states) - len(vis)
            txt = ("All servers are hidden - show them again in Settings." if hidden
                   else "No servers yet - add the machines you run MATLAB on.")
            lbl = QLabel(f"{dot(GREY)}  {txt}")
            b = QPushButton("Settings…" if hidden else "+  Add a server")
            b.clicked.connect(lambda: self.open_settings(add_new=not hidden))
            h.addWidget(lbl)
            h.addStretch(1)
            h.addWidget(b)
            self.banner_lay.addWidget(row)
            m = self.banner_lay.contentsMargins()
            self.banner.setFixedHeight(row.sizeHint().height() + m.top() + m.bottom()
                                       + 2 * self.banner.frameWidth() + 2)
            return
        bold = QFont(self.font())
        bold.setBold(True)
        fm, fmb = QFontMetrics(self.font()), QFontMetrics(bold)
        name_w = max(fmb.horizontalAdvance(st.srv.label) for st in vis) + 6
        for st in vis:
            r = ServerRow(st.srv.id)
            r.name.setFixedWidth(name_w)
            r.cores.setFixedWidth(fm.horizontalAdvance("9999 cores") + 4)
            r.load.setMinimumWidth(fmb.horizontalAdvance("load 999.9 / 9999") + 4)
            r.clicked.connect(self.set_filter)
            self.banner_lay.addWidget(r)
            self.rows[st.srv.id] = r
            r.show_state(st, st.srv.id == self.filter_id)
        self.banner_lay.activate()
        rh = max(r.minimumHeight() for r in self.rows.values())     # rows have a fixed height
        n = min(len(vis), 8)               # more than 8 servers: the banner scrolls
        m = self.banner_lay.contentsMargins()
        self.banner.setFixedHeight(n * rh + (n - 1) * self.banner_lay.spacing()
                                   + m.top() + m.bottom() + 2 * self.banner.frameWidth() + 2)

    def _job_entry(self) -> tuple[ServerState, dict, str] | None:
        """The selected job, for the Terminal ▾ / Files ▾ menus."""
        pair = self.job(self.current_job_key())
        if not pair:
            return None
        st, j = pair
        return st, j, f"{elide(job_name(j), 40)} on {st.srv.label}"

    def _fill_term_menu(self):
        m = self.m_term
        m.clear()
        e = self._job_entry()
        if e:
            m.addAction(theme_icon("folder", QStyle.StandardPixmap.SP_DirIcon),
                        f"In the job's folder - {e[2]}", self.terminal_here)
            m.addSeparator()
        for st in self.visible_states():
            m.addAction(f"{st.srv.label}    ({st.remote.describe()})", lambda st=st: self.server_terminal(st))

    def _fill_files_menu(self):
        m = self.m_files
        m.clear()
        e = self._job_entry()
        if e:
            m.addAction(theme_icon("folder", QStyle.StandardPixmap.SP_DirIcon),
                        f"The job's folder - {e[2]}", self.open_job_folder)
            m.addSeparator()
        for st in self.visible_states():
            where = st.srv.files_dir if st.srv.local else st.remote.describe()
            m.addAction(f"{st.srv.label}    ({where})", lambda st=st: self.server_files(st))
        if self.local:
            return
        mounts = B.sftp_mounts()
        mounted = [(st, uri) for st in self.states.values() if (uri := B.mount_of(st.srv, mounts))]
        if mounted:
            m.addSeparator()
            eject = theme_icon("media-eject", QStyle.StandardPixmap.SP_ArrowUp)
            for st, uri in mounted:
                m.addAction(eject, f"Unmount {st.srv.label}", lambda st=st, uri=uri: self.unmount([(st, uri)]))
            if len(mounted) > 1:
                m.addAction(eject, "Unmount all", lambda: self.unmount(mounted))

    def set_filter(self, sid: str | None):
        self.filter_id = None if sid in (None, self.filter_id) else sid
        for rid, r in self.rows.items():
            r.set_selected(rid == self.filter_id)
        self._rebuild_tables()
        self._update_buttons()

    def _on_current(self, fn):
        st = self.current_state()
        if st:
            fn(st)

    # ------------------------------------------------------------- polling
    def refresh(self, force: bool = False):
        now = time.monotonic()
        for st in self.visible_states():
            if st.polling or (not force and now < st.next_poll):
                continue
            self._poll(st)

    def _poll(self, st: ServerState):
        if st.polling or self.states.get(st.srv.id) is not st:
            return
        st.polling = True
        t0 = time.monotonic()
        self.async_.run(st.remote.poll,
                        done=lambda d, st=st, t0=t0: self._poll_done(st, d, t0),
                        error=lambda exc, st=st: self._poll_failed(st, exc))

    def _poll_done(self, st: ServerState, d: dict, t0: float):
        st.polling = False
        if self.states.get(st.srv.id) is not st:       # removed or replaced meanwhile
            return
        was_offline = st.online is False
        st.prev, st.data = st.data, d
        st.online, st.error, st.next_poll = True, "", 0.0
        if was_offline:
            self.statusBar().showMessage(f"{st.srv.label} is back online", 8000)
            B.log.info("%s is back online", st.srv.label)
        self._notify_changes(st, d)
        if st.srv.id in self.rows:
            self.rows[st.srv.id].show_state(st, st.srv.id == self.filter_id)
        self._prune_job_data(st, d)
        self._rebuild_tables()
        self._update_buttons()
        self._log_after_poll()
        self._scan(st)
        self.status_right.setText(f"updated {time.strftime('%H:%M:%S')} · "
                                  f"{st.srv.label} {(time.monotonic() - t0) * 1000:.0f} ms ")
        if st.prev is None:          # a CPU % needs two samples: take the second one soon
            QTimer.singleShot(1500, self, lambda st=st: self._poll(st))   # (not after close)

    def _poll_failed(self, st: ServerState, exc):
        st.polling = False
        if self.states.get(st.srv.id) is not st:
            return
        if st.online is not False:
            B.log.warning("%s offline: %s", st.srv.label, first_line(str(exc), 300))
        st.online, st.error = False, str(exc) or type(exc).__name__
        st.prev = None
        st.next_poll = time.monotonic() + max(OFFLINE_RETRY_S, self.cfg.refresh_s)
        if st.srv.id in self.rows:
            self.rows[st.srv.id].show_state(st, st.srv.id == self.filter_id)
        self.statusBar().showMessage(f"{st.srv.label}: {first_line(st.error)}", 10000)
        self._rebuild_tables()

    def _cpu_rate(self, ticks_now, ticks_prev, d, prev):
        if ticks_prev is None or prev is None:
            return None
        dt = d["now"] - prev["now"]
        if dt <= 0:
            return None
        return max(0.0, (ticks_now - ticks_prev) / d["clk"] / dt * 100)

    def _rebuild_tables(self):
        self._fill_jobs()
        self._fill_procs()
        vis = self.visible_states()
        multi = len(vis) > 1
        self.jobs.setColumnHidden(JOB_SERVER_COL, not multi)
        self.procs.setColumnHidden(PROC_SERVER_COL, not multi)
        if self.filter_id in self.states:
            self.filter_lbl.setText(f"Showing <b>{html.escape(self.states[self.filter_id].srv.label)}</b> "
                                    f"only · <a href='all'>show all servers</a>")
            self.filter_lbl.setVisible(True)
            self.tabs.setTabText(0, f"My jobs - {self.states[self.filter_id].srv.label}")
        else:
            self.filter_lbl.setVisible(False)
            self.tabs.setTabText(0, "My jobs")
        if not vis:
            self.empty_lbl.setText("No servers yet. Add the machines you run MATLAB on - "
                                   "anything you can reach with ssh and an SSH key, or this PC."
                                   if not self.states else "All servers are hidden (Settings → Servers).")
            self.b_empty.setVisible(not self.states)
            self.b_empty_pc.setVisible(not self.states)
            self.empty.setVisible(True)
        else:
            self.b_empty.setVisible(False)
            self.b_empty_pc.setVisible(False)
            filtered = self.jobs.rowCount() == 0 and self._jobs_total > 0
            self.empty_lbl.setText("No jobs match the filter." if filtered else
                                   "No jobs yet.  Click <b>New job</b>"
                                   + (f" ({self.key_text('new_job')})" if self.key_text("new_job") else "")
                                   + " to launch a MATLAB script.")
            self.empty.setVisible(self.jobs.rowCount() == 0
                                  and all(st.data is not None for st in self.shown_states()))

    def _sort_jobs(self, col: int):
        cur, desc = self.job_sort
        # first click: newest / biggest first for numbers and times, A→Z for text
        desc = (not desc) if col == cur else JOB_COLS[col] not in JOB_TEXT_COLS
        self.job_sort = (col, desc)
        self.jobs.horizontalHeader().setSortIndicator(
            col, Qt.SortOrder.DescendingOrder if desc else Qt.SortOrder.AscendingOrder)
        self._fill_jobs()

    def _job_matches(self, st: ServerState, j: dict) -> bool:
        wanted = STATUS_FILTERS[max(0, self.status_filter.currentIndex())][1]
        if wanted is not None and j["status"] not in wanted:
            return False
        q = self.search.text().strip().lower()
        if not q:
            return True
        hay = " ".join((job_name(j), j["label"], j["stmt"], j["workdir"], j["id"], st.srv.label,
                        j["status"], j.get("logpath", ""))).lower()
        return all(word in hay for word in q.split())

    def _fill_jobs(self):
        t = self.jobs
        keep_sel = set(self._selected_row_keys())
        cur = self._current_row_key()
        all_rows = [(st, j) for st in self.shown_states() if st.data for j in st.data["jobs"]]
        if self._select_after and any(key_of(st.srv.id, j["id"]) == self._select_after for st, j in all_rows):
            keep_sel, cur, self._select_after = {self._select_after}, self._select_after, None
        self._jobs_total = len(all_rows)
        rows = []
        for st, j in all_rows:
            if not self._job_matches(st, j):
                continue
            d, prev = st.data, st.prev
            offline = st.online is False
            sess = d["sess"].get(j["sid"]) if (j["alive"] and not offline) else None
            psess = prev["sess"].get(j["sid"]) if (prev and sess) else None
            rate = mem_b = thr = None
            if sess:
                rate = self._cpu_rate(sess["ticks"], psess["ticks"] if psess else None, d, prev)
                mem_b = sess["rss"] * d["page"]
                thr = sess["threads"]
            start = j["start"] or j["created"]
            end = j["end"] if not j["alive"] else d["now"]
            run_s = (end - j["start"]) if (j["start"] and end) else None
            info = self._scan_info(key_of(st.srv.id, j["id"]))
            rows.append((st, j, dict(rate=rate, mem=mem_b, thr=thr, start=start, run=run_s,
                                     offline=offline, sess=sess, **info)))
        col, desc = self.job_sort
        keys = {
            "Status": lambda p: STATUS_ORDER.get(p[1]["status"], 99),
            "Server": lambda p: p[0].srv.label.lower(),
            "Job": lambda p: job_name(p[1]).lower(),
            "Issues": lambda p: (p[2]["errors"], p[2]["warnings"]),
            "PID": lambda p: p[1]["pid"] or 0,
            "CPU": lambda p: p[2]["rate"] or -1,
            "Memory": lambda p: p[2]["mem"] or -1,
            "Threads": lambda p: p[2]["thr"] or -1,
            "Run time": lambda p: p[2]["run"] or -1,
            "Started": lambda p: p[2]["start"] or 0,
            "Exit": lambda p: -1 if p[1]["exit"] is None else p[1]["exit"],
            "Mode": lambda p: p[1]["mode"],
            "MATLAB command": lambda p: p[1]["stmt"].lower(),
        }
        sort_key = keys.get(JOB_COLS[col] if 0 <= col < len(JOB_COLS) else "", keys["Started"])
        rows.sort(key=lambda p: (sort_key(p), p[2]["start"] or 0, p[1]["id"]), reverse=desc)

        # each server's queue: place of every waiting job (1 = starts next)
        place: dict[str, int] = {}
        for st in self.shown_states():
            waiting = sorted((j for j in (st.data or {}).get("jobs", []) if j["status"] == "queued"),
                             key=B.queue_key)
            for n, j in enumerate(waiting, 1):
                place[key_of(st.srv.id, j["id"])] = n
        # sweeps: one row each (▸), its jobs below it when opened (▾)
        gmap: dict[str, tuple[str, str]] = {}
        for st in self.shown_states():
            if st.data:
                for jid, (gid, name) in B.sweep_groups(st.data["jobs"]).items():
                    gmap[key_of(st.srv.id, jid)] = (f"grp|{st.srv.id}|{gid}", name)
        members: dict[str, list] = {}
        for p in rows:
            g = gmap.get(key_of(p[0].srv.id, p[1]["id"]))
            if g:
                members.setdefault(g[0], []).append(p)
        members = {g: m for g, m in members.items() if len(m) >= 2}
        self._group_members = {g: [key_of(p[0].srv.id, p[1]["id"]) for p in m] for g, m in members.items()}
        self._group_names = {g: n for g, n in gmap.values() if g in members}
        job_group = {k: g for g, ks in self._group_members.items() for k in ks}
        # a job selected inside a closed sweep: select the sweep row instead
        keep_sel = {job_group[k] if k in job_group and job_group[k] not in self._expanded else k
                    for k in keep_sel}
        if cur in job_group and job_group[cur] not in self._expanded:
            cur = job_group[cur]
        shown, done = [], set()
        for p in rows:
            k = key_of(p[0].srv.id, p[1]["id"])
            g = job_group.get(k)
            if g is None:
                shown.append(("job", k, p))
            elif g not in done:
                done.add(g)
                shown.append(("group", g, members[g]))
                if g in self._expanded:
                    shown += [("member", key_of(q[0].srv.id, q[1]["id"]), q) for q in members[g]]

        t.blockSignals(True)
        t.setUpdatesEnabled(False)
        t.clearSelection()
        t.setRowCount(len(shown))
        cur_row = -1
        for r, (kind, k, p) in enumerate(shown):
            if kind == "group":
                self._fill_group_row(r, k, p)
            else:
                self._fill_job_row(r, k, p, place.get(k), member=kind == "member")
            if k in keep_sel:
                t.selectionModel().select(
                    t.model().index(r, 0),
                    QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows)
            if k == cur:
                cur_row = r
        if cur_row >= 0:
            t.selectionModel().setCurrentIndex(t.model().index(cur_row, 0),
                                               QItemSelectionModel.SelectionFlag.NoUpdate)
        elif shown and not keep_sel and self._log_key is None:
            t.selectRow(0)
        t.setUpdatesEnabled(True)
        t.blockSignals(False)
        self._job_selected()

    def _fill_job_row(self, r: int, k: str, p: tuple, place: int | None, member: bool = False):
        t = self.jobs
        st, j, x = p
        offline = x["offline"]
        color, text = STATUS_STYLE.get(j["status"], ("#6b7280", j["status"]))
        if j["status"] == "queued" and place:
            text += f"  #{place}"
        cpu = cpu_tip = ""
        if x["sess"]:
            cpu = "…" if x["rate"] is None else f"{x['rate']:.0f} %"
            if x["rate"] is not None:
                cpu_tip = f"≈ {x['rate'] / 100:.1f} of {st.data['ncpu']} cores"
        log_where = j.get("logpath") or (j["dir"] + "/log")
        extra = ""
        if j["status"] in ("queued", "paused"):
            extra += (f"\nqueue: place {place}, " if place else "\nqueue: ") + \
                f"starts when fewer than {j.get('maxrun') or '?'} of your jobs run here"
        if j.get("codechanged"):
            extra += f"\n⚠ code changed while queued: {j['codechanged']}"
        tip = (f"{job_name(j)}  on {st.srv.label}\nstatus: {j['status']}"
               f"{' (last known - server offline)' if offline else ''}\n"
               f"working folder: {j['workdir']}\njob record: {j['dir']}\n"
               f"log: {log_where} ({fmt_bytes(j['logsize'])})\nnice: {j['nice']}{extra}"
               + (f"\n{x['issues_tip']}" if x["issues_tip"] else ""))
        issues, icolor = x["issues"], x["icolor"]
        if j.get("codechanged") and not issues:
            issues, icolor = "⚠ code", WARN_COLOR
        name = job_name(j)
        if member:
            part = B.sweep_part(j.get("label", ""))[1]
            name = "      ↳ " + (part or name)
        fg = QColor("#8a8f98") if offline else None
        cells = [
            (text, dict(fg=QColor(color), bold=True, data=k)),
            (st.srv.label + ("  (offline)" if offline else ""), {}),
            (name, {}),
            (issues, dict(fg=QColor(icolor) if icolor else None, bold=True,
                          tip=(x["issues_tip"] + "\n" if x["issues_tip"] else "") + tip)),
            (str(j["pid"] or ""), dict(right=True)),
            (cpu, dict(right=True, tip=cpu_tip or tip)),
            (fmt_bytes(x["mem"]) if x["mem"] is not None else "", dict(right=True)),
            (str(x["thr"]) if x["thr"] is not None else "", dict(right=True)),
            ("" if x["run"] is None else fmt_dur(x["run"]), dict(right=True)),
            (fmt_when(x["start"]), {}),
            ("" if j["exit"] is None else str(j["exit"]), dict(right=True)),
            (j["mode"], {}),
            (j["stmt"], {}),
        ]
        for c, (txt, kw) in enumerate(cells):
            kw.setdefault("tip", tip)
            if c and fg is not None:
                kw["fg"] = fg
            set_cell(t, r, c, txt, **kw)

    def _fill_group_row(self, r: int, g: str, ps: list):
        """One row for a whole sweep: how many jobs are in each state, and their totals."""
        t = self.jobs
        st = ps[0][0]
        name = self._group_names.get(g, "sweep")
        counts: dict[str, int] = {}
        for _, j, _x in ps:
            counts[j["status"]] = counts.get(j["status"], 0) + 1
        n = len(ps)
        icons = (("running", "▶"), ("starting", "…"), ("queued", "⏸"), ("paused", "⏸p"),
                 ("stopping", "■…"), ("failed", "✖"), ("lost", "?"), ("killed", "■"))
        parts = [f"{ic} {counts[s_]}" for s_, ic in icons if counts.get(s_)]
        parts.append(f"✔ {counts.get('finished', 0)}/{n}")
        lead = next((s_ for s_ in ("running", "starting", "queued", "paused", "stopping", "failed",
                                   "lost", "killed", "finished") if counts.get(s_)), "finished")
        color = STATUS_STYLE.get(lead, ("#6b7280", ""))[0]
        summary = ", ".join(f"{c} {s_ if s_ != 'killed' else 'stopped'}" for s_, c in counts.items())
        tip = (f"Sweep “{name}” on {st.srv.label}: {n} jobs ({summary}).\n"
               f"Click the name to show or hide its jobs. Selecting this row selects all of them:\n"
               f"Stop stops them all, Run again starts the failed / stopped ones again, "
               f"Edit & run opens the whole sweep.")
        w = e = 0
        rate = mem = thr = None
        starts, ends, alive = [], [], False
        for _, j, x in ps:
            w, e = w + x["warnings"], e + x["errors"]
            if x["rate"] is not None:
                rate = (rate or 0) + x["rate"]
            if x["mem"] is not None:
                mem = (mem or 0) + x["mem"]
            if x["thr"] is not None:
                thr = (thr or 0) + x["thr"]
            if j["start"]:
                starts.append(j["start"])
            if j["end"]:
                ends.append(j["end"])
            alive = alive or j["alive"]
        coded = sum(1 for _, j, _x in ps if j.get("codechanged"))
        issues = "  ".join(q for q in (f"⚠ {w}" if w else "", f"✖ {e}" if e else "",
                                       f"⚠ code {coded}" if coded else "") if q)
        icolor = ERROR_COLOR if e else (WARN_COLOR if (w or coded) else "")
        run_s = None
        if starts:
            last = st.data["now"] if alive else max(ends or starts)
            run_s = last - min(starts)
        modes = {j["mode"] for _, j, _x in ps}
        first = ps[0][1]["stmt"]
        a = B.sweep_assignments(first)
        core = first.replace(B.sweep_prefix(a), "", 1) if a else first
        nfail = sum(counts.get(s_, 0) for s_ in RERUNNABLE)
        arrow = "▾" if g in self._expanded else "▸"
        cells = [
            ("  ".join(parts), dict(fg=QColor(color), bold=True, data=g)),
            (st.srv.label, {}),
            (f"{arrow} {name}  ·  {n} jobs", dict(bold=True)),
            (issues, dict(fg=QColor(icolor) if icolor else None, bold=True)),
            ("", {}),
            (f"{rate:.0f} %" if rate is not None else "", dict(right=True)),
            (fmt_bytes(mem) if mem is not None else "", dict(right=True)),
            (str(thr) if thr is not None else "", dict(right=True)),
            ("" if run_s is None else fmt_dur(run_s), dict(right=True)),
            (fmt_when(min(starts)) if starts else "", {}),
            (f"{nfail} failed" if nfail else "", dict(right=True)),
            (modes.pop() if len(modes) == 1 else "mixed", {}),
            (core, {}),
        ]
        for c, (txt, kw) in enumerate(cells):
            kw.setdefault("tip", tip)
            set_cell(t, r, c, txt, **kw)

    def _cell_clicked(self, row: int, col: int):
        it = self.jobs.item(row, 0)
        k = it.data(Qt.ItemDataRole.UserRole) if it else None
        if k and k.startswith("grp|") and col == 2:       # the sweep's name: open / close it
            self.toggle_group(k)

    def toggle_group(self, g: str, show: bool | None = None):
        show = (g not in self._expanded) if show is None else show
        (self._expanded.add if show else self._expanded.discard)(g)
        self._fill_jobs()

    def _fill_procs(self):
        t = self.procs
        keep = set(self.selected_proc_keys())
        rows = [(st, p) for st in self.shown_states() if st.data and st.online is not False
                for p in st.data["procs"]]
        t.blockSignals(True)
        t.setUpdatesEnabled(False)
        t.clearSelection()
        t.setRowCount(len(rows))
        for r, (st, p) in enumerate(rows):
            d, prev = st.data, st.prev
            by_sid = {j["sid"]: j for j in d["jobs"] if j["alive"] and j["sid"]}
            j = by_sid.get(p["sid"])
            tk = d["pticks"].get(p["pid"])
            ptk = prev["pticks"].get(p["pid"]) if prev else None
            rate = self._cpu_rate(tk, ptk, d, prev) if tk is not None else None
            cpu = f"{rate:.0f} %" if rate is not None else f"{p['pcpu']:.0f} % avg"
            k = key_of(st.srv.id, p["pid"])
            tip = p["args"]
            set_cell(t, r, 0, st.srv.label, tip=tip, data=k)
            set_cell(t, r, 1, str(p["pid"]), tip=tip, right=True)
            set_cell(t, r, 2, job_name(j) if j else "— started outside the dashboard", tip=tip,
                     fg=None if j else QColor("#6b7280"))
            set_cell(t, r, 3, cpu, tip=tip, right=True)
            set_cell(t, r, 4, fmt_bytes(p["rss"]), tip=tip, right=True)
            set_cell(t, r, 5, str(p["threads"]), tip=tip, right=True)
            set_cell(t, r, 6, fmt_dur(p["etime"]), tip=tip, right=True)
            set_cell(t, r, 7, p["args"], tip=tip)
            if k in keep:
                t.selectionModel().select(
                    t.model().index(r, 0),
                    QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows)
        t.setUpdatesEnabled(True)
        t.blockSignals(False)
        self.tabs.setTabText(1, f"All my MATLAB processes ({len(rows)})")

    def _notify_changes(self, st: ServerState, d: dict):
        new = {j["id"]: j["status"] for j in d["jobs"]}
        if not st.first_poll and self.cfg.notify:
            for j in d["jobs"]:
                old = st.last_status.get(j["id"])
                if old in ACTIVE and j["status"] not in ACTIVE:
                    self._notify(st, j)
        st.last_status = new
        st.first_poll = False

    def _notify(self, st: ServerState, j: dict):
        runtime = fmt_dur((j["end"] or time.time()) - j["start"]) if j["start"] else ""
        where = st.srv.label
        title = {"finished": f"MATLAB job finished on {where} ✔",
                 "failed": f"MATLAB job failed on {where} ✖ (exit {j['exit']})",
                 "killed": f"MATLAB job stopped on {where}",
                 "lost": f"MATLAB job disappeared on {where}"}.get(j["status"], f"MATLAB job ended on {where}")
        body = f"{job_name(j)}" + (f"  ·  {runtime}" if runtime else "")
        self.statusBar().showMessage(f"{title}: {body}", 30000)
        QApplication.alert(self)
        if shutil.which("notify-send"):
            subprocess.Popen(["notify-send", "-a", B.APP_TITLE, "-i", "dialog-information", title, body],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # ------------------------------------------------------------- selection
    def _selected_row_keys(self) -> list[str]:
        """The selected rows: job keys and sweep rows ("grp|...")."""
        rows = sorted({i.row() for i in self.jobs.selectionModel().selectedRows()})
        return [self.jobs.item(r, 0).data(Qt.ItemDataRole.UserRole) for r in rows if self.jobs.item(r, 0)]

    def _current_row_key(self) -> str | None:
        keys = self._selected_row_keys()
        if not keys:
            return None
        idx = self.jobs.currentIndex()
        if idx.isValid():
            it = self.jobs.item(idx.row(), 0)
            if it and it.data(Qt.ItemDataRole.UserRole) in keys:
                return it.data(Qt.ItemDataRole.UserRole)
        return keys[0]

    def selected_job_keys(self) -> list[str]:
        """The selected jobs; a selected sweep row stands for all of its jobs."""
        out: list[str] = []
        for k in self._selected_row_keys():
            for jk in self._group_members.get(k, [k]) if k.startswith("grp|") else [k]:
                if jk not in out:
                    out.append(jk)
        return out

    def current_group(self) -> str | None:
        """The sweep row that is the current row, if it is one."""
        k = self._current_row_key()
        return k if k and k.startswith("grp|") and k in self._group_members else None

    def current_job_key(self) -> str | None:
        """The current job; on a sweep row, the job of the sweep that matters most now
        (running, else waiting, else failed, else the newest) - its log is shown."""
        k = self._current_row_key()
        if not k or not k.startswith("grp|"):
            return k
        pairs = [p for p in (self.job(m) for m in self._group_members.get(k, [])) if p]
        for want in (("running", "stopping", "starting"), ("queued", "paused"), RERUNNABLE):
            for st, j in pairs:
                if j["status"] in want:
                    return key_of(st.srv.id, j["id"])
        return key_of(pairs[0][0].srv.id, pairs[0][1]["id"]) if pairs else None

    def _to_run_again(self, grp: str) -> list[tuple[ServerState, dict]]:
        """The failed, stopped and lost jobs of a sweep, without those that were started again."""
        pairs = [p for p in (self.job(k) for k in self._group_members.get(grp, [])) if p]
        newest: dict[tuple, str] = {}
        for _, j in pairs:
            what = (j["label"], j["stmt"])
            newest[what] = max(newest.get(what, ""), j["id"])       # an id begins with the date and time
        return [(st, j) for st, j in pairs
                if j["status"] in RERUNNABLE and newest[(j["label"], j["stmt"])] == j["id"]]

    def selected_proc_keys(self) -> list[str]:
        rows = sorted({i.row() for i in self.procs.selectionModel().selectedRows()})
        return [self.procs.item(r, PROC_SERVER_COL).data(Qt.ItemDataRole.UserRole)
                for r in rows if self.procs.item(r, PROC_SERVER_COL)]

    def job(self, key) -> tuple[ServerState, dict] | None:
        if not key:
            return None
        sid, _, jid = key.partition("|")
        st = self.states.get(sid)
        if not st or not st.data:
            return None
        j = next((j for j in st.data["jobs"] if j["id"] == jid), None)
        return (st, j) if j else None

    def selected_jobs(self) -> list[tuple[ServerState, dict]]:
        return [p for p in (self.job(k) for k in self.selected_job_keys()) if p]

    def _update_buttons(self):
        pairs = self.selected_jobs()
        cur = self.job(self.current_job_key())
        any_active = any(j["status"] in ACTIVE for _, j in pairs)
        self.b_stop.setEnabled(any_active)
        for b in (self.b_again, self.b_edit, self.b_watch, self.b_download):
            b.setEnabled(cur is not None)
        self.b_edit.setEnabled(cur is not None and not self._editing)
        grp = self.current_group()
        if grp:
            self.b_again.setEnabled(bool(self._to_run_again(grp)))
        self.b_again.setToolTip(self.key_tip("run_again", None if not grp else
                                "Start the failed, stopped and not-started jobs of this sweep again"))
        self.b_queue.setEnabled(bool(self._queue_jobs()))
        self.b_clean.setEnabled(any(st.data for st in self.shown_states()))
        self.b_remove.setEnabled(bool(pairs) and not any_active)
        self.b_pstop.setEnabled(bool(self.selected_proc_keys()))

    def _job_selected(self):
        k = self.current_job_key()
        if k != self._log_key or self._log_group != self.current_group():
            self._log_group = self.current_group()
            self._log_key = k
            self._log_off = -1
            self._log_gen += 1
            self._log_mstate = ""
            self.log.clear()
            self._update_log_badges()
            pair = self.job(k)
            if pair:
                st, j = pair
                grp = self.current_group()
                where = (f" - one job of the sweep “{html.escape(self._group_names.get(grp, ''))}” "
                         f"(open it with ▸ to choose another)" if grp else "")
                self.lbl_log.setText(f"<b>Log</b> - {html.escape(job_name(j))} on {html.escape(st.srv.label)}  "
                                     f"<span style='color:gray'>({j['id']}){where}</span>")
                self._fetch_log()
            else:
                self.lbl_log.setText("<b>Log</b> - select a job above")
        self._update_buttons()

    def _jobs_menu(self, pos):
        if not self.selected_job_keys():
            return
        SP = QStyle.StandardPixmap
        m = QMenu(self)

        def add(text, icon, fallback, slot, enabled=True):
            a = m.addAction(theme_icon(icon, fallback), text, slot)
            a.setEnabled(enabled)

        active = self.b_stop.isEnabled()
        one = self.b_watch.isEnabled()
        grp = self.current_group()
        if grp:
            opened = grp in self._expanded
            m.addAction(("Hide" if opened else "Show") + " the jobs of this sweep",
                        lambda: self.toggle_group(grp, not opened))
            m.addSeparator()
        add("Stop", "media-playback-stop", SP.SP_MediaStop, lambda: self.stop_jobs("TERM"), active)
        add("Force kill", "process-stop", SP.SP_BrowserStop, lambda: self.stop_jobs("KILL"), active)
        q = m.addMenu(theme_icon("view-sort-ascending", SP.SP_ArrowUp), "Queue")
        for a in self.m_queue.actions():
            q.addAction(a)
        q.setEnabled(self.b_queue.isEnabled())
        m.addSeparator()
        add("Run the failed ones again" if grp else "Run again", "view-refresh", SP.SP_BrowserReload,
            self.run_again, self.b_again.isEnabled())
        add("Edit and run…", "document-edit", SP.SP_FileDialogContentsView, self.edit_and_run,
            self.b_edit.isEnabled())
        m.addSeparator()
        add("Watch in terminal", "utilities-terminal", SP.SP_ComputerIcon, self.watch_job, one)
        add("Terminal in the job's folder", "utilities-terminal", SP.SP_ComputerIcon, self.terminal_here, one)
        add("Open the job's folder", "folder-remote", SP.SP_DirOpenIcon, self.open_job_folder, one)
        add("Download…", "document-save", SP.SP_DialogSaveButton, self.download_results, one)
        m.addSeparator()
        pair = self.job(self.current_job_key())
        m.addAction("Copy MATLAB command", self.copy_command)
        m.addAction("Copy log file path",
                    lambda: QApplication.clipboard().setText(
                        (pair[1].get("logpath") or pair[1]["dir"] + "/log") if pair else ""))
        m.addSeparator()
        add("Remove from the list", "edit-delete", SP.SP_TrashIcon, self.remove_jobs, self.b_remove.isEnabled())
        m.exec(self.jobs.viewport().mapToGlobal(pos))

    def copy_command(self):
        """Asked from the server: the job list has only the start of a long command."""
        pair = self.job(self.current_job_key())
        if not pair:
            return
        st, j = pair

        def done(info):
            QApplication.clipboard().setText(info.get("stmt") or j["stmt"])
            self.statusBar().showMessage("MATLAB command copied", 4000)
        self.async_.run(st.remote.job_settings, j["id"], done=done,
                        error=self._error("Could not read the job's command"))

    def _procs_menu(self, pos):
        if not self.selected_proc_keys():
            return
        m = QMenu(self)
        m.addAction(theme_icon("media-playback-stop", QStyle.StandardPixmap.SP_MediaStop), "Stop",
                    lambda: self.kill_procs("TERM"))
        m.addAction(theme_icon("process-stop", QStyle.StandardPixmap.SP_BrowserStop), "Force kill",
                    lambda: self.kill_procs("KILL"))
        m.exec(self.procs.viewport().mapToGlobal(pos))

    # ------------------------------------------------------------- log
    def _reload_log(self):
        self._log_off = -1
        self._log_gen += 1
        self.log.clear()
        self._fetch_log()

    def _fetch_log(self):
        pair = self.job(self._log_key)
        if not pair or self._log_busy:
            return
        st, j = pair
        self._log_busy = True
        gen, off = self._log_gen, self._log_off
        maxb = int(self.cfg.log_tail_kb) * 1024 if off < 0 else 4 * 1024 * 1024
        self.async_.run(st.remote.read_log, j["id"], off, maxb,
                        done=lambda res: self._log_done(gen, off, res),
                        error=lambda exc: self._log_failed(gen, exc))

    def _log_failed(self, gen, exc):
        self._log_busy = False
        if gen == self._log_gen:
            self.statusBar().showMessage(f"Could not read the log: {first_line(str(exc))}", 8000)

    def _log_done(self, gen, off, res):
        self._log_busy = False
        if gen != self._log_gen:          # selection changed meanwhile
            self._fetch_log()
            return
        size, start, data = res
        pair = self.job(self._log_key)
        active = bool(pair and pair[1]["status"] in ACTIVE)
        prefix = ""
        if off < 0 and start > 0:
            prefix = (f"[… showing the last {fmt_bytes(size - start)} of {fmt_bytes(size)} - "
                      f"increase 'Log shown on open' in Settings for more …]\n")
        used = len(data)
        if active and data and not data.endswith(b"\n"):
            cut = data.rfind(b"\n")         # wait for the rest of an unfinished line
            used = cut + 1 if cut >= 0 else (used if used > 65536 else 0)
        segs, self._log_mstate = B.split_log(data[:used].decode("utf-8", errors="replace"),
                                             self._log_mstate if off >= 0 else "")
        if prefix:
            segs.insert(0, ("m", prefix))
        if not any(t for _, t in segs) and off < 0 and size == 0:
            segs = [("m", "(no output yet)\n" if active else "(the log is empty)\n")]
        if off < 0:
            self.log.clear()
        self._append_log(segs)
        self._log_off = start + used
        if used and self._log_off < size:
            QTimer.singleShot(0, self._fetch_log)

    def _append_log(self, segs):
        """Add text to the log view: [(kind, text)] with kind "" / "w" warning / "e" error /
        "m" dashboard line. Warning and error lines are coloured and marked for the ⚠ ✖ jumps."""
        if isinstance(segs, str):
            segs = [("", segs)]
        segs = [(k, t) for k, t in segs if t]
        if not segs:
            return
        if self.log.document().blockCount() <= 2 and self.log.toPlainText().strip() in ("(no output yet)", "(the log is empty)"):
            self.log.clear()
        sb = self.log.verticalScrollBar()
        doc = self.log.document()
        cur = QTextCursor(doc)
        cur.movePosition(QTextCursor.MoveOperation.End)
        for kind, text in segs:
            start = cur.position()
            cur.insertText(text, self.log_formats.get(kind, self.log_formats[""]))
            if kind in ("w", "e"):
                state = 1 if kind == "w" else 2
                b, last = doc.findBlock(start), doc.findBlock(max(start, cur.position() - 1))
                while b.isValid():
                    b.setUserState(state)
                    if b == last:
                        break
                    b = b.next()
        if self.chk_follow.isChecked():
            sb.setValue(sb.maximum())

    def _update_log_badges(self):
        """⚠ n / ✖ n next to the log title: counted over the whole log of the selected job."""
        sc = self.scans.get(self._log_key) if self._log_key else None
        w, e = (sc.scanner.warnings, sc.scanner.errors) if sc else (0, 0)
        self.b_warn.setText(f"⚠ {w}")
        self.b_err.setText(f"✖ {e}")
        self.b_warn.setVisible(w > 0)
        self.b_err.setVisible(e > 0)

    def _jump_issue(self, state: int):
        """Select the next warning (1) or error (2) in the log view, from the cursor on."""
        doc = self.log.document()
        starts, b = [], doc.firstBlock()
        while b.isValid():
            if b.userState() == state and b.previous().userState() != state:
                starts.append(b.blockNumber())
            b = b.next()
        if not starts:
            self.statusBar().showMessage(
                f"No {'warning' if state == 1 else 'error'} in the part of the log shown here - the count "
                "covers the whole log (Settings → 'Log shown on open' shows more).", 8000)
            return
        at = self.log.textCursor()
        here = -1 if at.atStart() and not at.hasSelection() else at.blockNumber()
        n = next((x for x in starts if x > here), starts[0])
        c = QTextCursor(doc.findBlockByNumber(n))
        c.movePosition(QTextCursor.MoveOperation.EndOfBlock, QTextCursor.MoveMode.KeepAnchor)
        self.chk_follow.setChecked(False)
        self.log.setTextCursor(c)
        self.log.centerCursor()

    def _find_in_log(self, backward: bool = False):
        text = self.log_find.text()
        if not text:
            return
        self.chk_follow.setChecked(False)
        find = (lambda: self.log.find(text, QTextDocument.FindFlag.FindBackward)) if backward \
            else (lambda: self.log.find(text))
        if not find():                      # wrap around
            c = self.log.textCursor()
            c.movePosition(QTextCursor.MoveOperation.End if backward else QTextCursor.MoveOperation.Start)
            self.log.setTextCursor(c)
            if not find():
                self.statusBar().showMessage(f"“{text}” is not in the log shown here", 5000)
                return
        self.log.centerCursor()

    # ------------------------------------------------------------- log scan (job list)
    def _scan_info(self, k: str) -> dict:
        """Issues cell of one job (⚠ warnings ✖ errors), from what was read of its log."""
        out = dict(issues="", icolor="", issues_tip="", warnings=0, errors=0)
        sc = self.scans.get(k)
        if sc is None:
            return out
        s = sc.scanner
        w, e = s.warnings, s.errors
        out.update(warnings=w, errors=e)
        if w or e:
            out["issues"] = "  ".join(p for p in (f"⚠ {w}" if w else "", f"✖ {e}" if e else "") if p) \
                + ("+" if sc.partial else "")
            out["icolor"] = ERROR_COLOR if e else WARN_COLOR
            out["issues_tip"] = (f"{w} warning{'s' * (w != 1)} and {e} error{'s' * (e != 1)} in the log"
                                 + (" (only the end of this very long log was read)" if sc.partial else ""))
        return out

    def _prune_job_data(self, st: ServerState, d: dict):
        """Forget what was read of the logs of jobs that are gone from the server."""
        ids = {j["id"] for j in d["jobs"]}
        pre = st.srv.id + "|"
        for k in [k for k in self.scans if k.startswith(pre) and k[len(pre):] not in ids]:
            del self.scans[k]

    def _scan(self, st: ServerState):
        """Read the new part of the job logs (read only, one request) - for the warning and
        error counts in the job list."""
        if st.scanning or not st.data or st.online is False:
            return
        jobs = sorted(st.data["jobs"], key=lambda j: j["id"], reverse=True)
        jobs.sort(key=lambda j: j["status"] not in ACTIVE)       # running ones first
        reqs = []
        for j in jobs:
            k = key_of(st.srv.id, j["id"])
            sc = self.scans.get(k)
            size = j.get("logsize") or 0
            if sc is None or size < sc.offset:   # new / replaced log
                sc = self.scans[k] = JobScan()
            if sc.offset == 0 and size > SCAN_FULL_LIMIT:
                sc.offset, sc.partial = size - SCAN_CHUNK, True
            if size > sc.offset:
                reqs.append((j["id"], sc.offset, SCAN_CHUNK))
            elif not j["alive"] and j["status"] not in ACTIVE and not sc.flushed:
                sc.scanner.flush()
                sc.flushed = True
            if len(reqs) >= SCAN_JOBS:
                break
        if not reqs:
            return
        st.scanning = True
        self.async_.run(st.remote.scan_logs, reqs,
                        done=lambda res, st=st: self._scan_done(st, res),
                        error=lambda exc, st=st: self._scan_failed(st, exc))

    def _scan_failed(self, st: ServerState, exc):
        st.scanning = False
        B.log.debug("log scan on %s failed: %s", st.srv.label, exc)

    def _scan_done(self, st: ServerState, res: dict):
        st.scanning = False
        if self.states.get(st.srv.id) is not st:
            return
        more = False
        for jid, (size, start, data) in res.items():
            k = key_of(st.srv.id, jid)
            sc = self.scans.get(k)
            if sc is None:
                continue
            if start != sc.offset:              # replaced on the server: count again
                sc = self.scans[k] = JobScan()
                if start != 0:
                    continue
            sc.scanner.feed(data)
            sc.offset = start + len(data)
            more = more or sc.offset < size
        self._fill_jobs()
        self._update_log_badges()
        if more:                                # a long log: keep reading it in pieces
            QTimer.singleShot(300, self, lambda st=st: self._scan(st))

    def _log_after_poll(self):
        pair = self.job(self._log_key)
        if not pair:
            return
        st, j = pair
        self.lbl_log.setText(f"<b>Log</b> - {html.escape(job_name(j))} on {html.escape(st.srv.label)}  "
                             f"<span style='color:gray'>({j['id']} · {fmt_bytes(j['logsize'])})</span>")
        if self._log_off >= 0 and j["logsize"] < self._log_off:
            self._reload_log()               # log was truncated / replaced
        elif self._log_off >= 0 and j["logsize"] > self._log_off:
            self._fetch_log()

    # ------------------------------------------------------------- actions
    def _after_action(self, st: ServerState, msg=None):
        if msg:
            self.statusBar().showMessage(msg, 8000)
        QTimer.singleShot(600, self, lambda: self._poll(st))

    def _error(self, title):
        return lambda exc: QMessageBox.warning(self, title, str(exc))

    def new_job(self, preset=None, sid=None):
        if not self.visible_states():
            self.open_settings(add_new=not self.states)
            return
        dlg = LaunchDialog(self, preset, sid)
        accepted = exec_free(dlg) == QDialog.DialogCode.Accepted and dlg.result_params
        dlg.deleteLater()
        if not accepted:
            return
        sid, jobs, recent = dlg.result_params
        self.save_cfg()                  # the dialog stored its options in the server (remembered)
        st = self.states[sid]
        if len(jobs) > 1 and QMessageBox.question(
                self, "Parameter sweep", f"Launch {len(jobs)} jobs on {st.srv.label}, one per sweep "
                                         f"combination?"
                + (f"\n\nAt most {jobs[0]['max_running']} run at once; the others wait in a queue."
                   if jobs[0]["max_running"] else "")) != QMessageBox.StandardButton.Yes:
            return
        self.statusBar().showMessage(f"Launching {len(jobs)} job(s) on {st.srv.label}…" if len(jobs) > 1
                                     else f"Launching on {st.srv.label}…")
        self.cfg.add_recent(recent)
        self.save_cfg()
        self._launch_queue(st, list(jobs), first=True)

    def _launch_queue(self, st: ServerState, jobs: list, first: bool = False, overwrite: bool = False):
        """Launch the jobs one after the other (a sweep), asking about existing log files."""
        def launch(params, overwrite):
            return st.remote.launch(**params, overwrite=overwrite, notify=self.cfg.remote_notify)

        def started(res):
            log = f", log {res.get('LOG')}" if res.get("LOG") else ""
            return (f"Launched job {res.get('ID')} on {st.srv.label} "
                    f"(PID {res.get('PID') or '-'}, {res.get('MODE')}{log})")
        self._start_jobs([(st, p) for p in jobs], launch, started, "Could not launch the job",
                         select=first, overwrite=overwrite)

    def _start_jobs(self, todo: list, start, started, title: str, select: bool = False,
                    overwrite: bool = False, always: bool = False):
        """Start the jobs in todo [(server, what)] one after the other. always: overwrite every
        existing log file. If one fails, you are asked whether to go on with the others."""
        if not todo:
            return
        (st, what), rest = todo[0], todo[1:]

        def next_ones(always=always):
            self._start_jobs(rest, start, started, title, always=always)

        def ok(res):
            if select:
                self._select_after = key_of(st.srv.id, res.get("ID"))
            self._after_action(st, started(res))
            next_ones()

        def fail(exc):
            if isinstance(exc, B.LogExists):
                answer = self._ask_overwrite(exc.path, len(rest))
                if answer in ("yes", "all"):
                    self._start_jobs(todo, start, started, title, select, True, always or answer == "all")
                elif answer == "no":
                    next_ones()
            elif not rest:
                QMessageBox.warning(self, title, str(exc))
            elif QMessageBox.question(self, title, f"{exc}\n\nTry the other {len(rest)} job(s) too?",
                                      QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                      QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
                next_ones()

        self.async_.run(start, what, overwrite or always, done=ok, error=fail)

    def _ask_overwrite(self, path: str, more: int = 0) -> str:
        """"yes", "all" (the next ones too), "no" (skip this job) or "stop" (and all the others)."""
        SB = QMessageBox.StandardButton
        buttons = SB.Yes | SB.No | ((SB.YesToAll | SB.Cancel) if more else SB.NoButton)
        answer = QMessageBox.question(
            self, "Log file exists",
            f"The log file already exists on the server:\n\n{path}\n\nOverwrite it?\n\n"
            + (f"No skips this job, Cancel also the {more} after it.\n\n" if more else "")
            + "(Tip: put {date} or {id} in the log file name to get a new file for every run.)",
            buttons, SB.No)
        return {SB.Yes: "yes", SB.YesToAll: "all", SB.No: "no"}.get(answer, "stop")

    def stop_jobs(self, sig):
        pairs = [(st, j) for st, j in self.selected_jobs() if j["status"] in ACTIVE]
        if not pairs:
            return
        names = short_list([f"  • {job_name(j)}  on {st.srv.label}  (PID {j['pid']})" for st, j in pairs])
        if sig == "TERM":
            q = f"Stop {len(pairs)} job(s)?\n\n{names}\n\nMATLAB receives SIGTERM and exits; unsaved results are lost."
        else:
            q = f"Force-kill {len(pairs)} job(s) immediately (SIGKILL)?\n\n{names}"
        if QMessageBox.question(self, "Stop jobs", q) != QMessageBox.StandardButton.Yes:
            return
        for st, j in pairs:
            self.async_.run(st.remote.kill_job, j["id"], sig,
                            done=lambda r, st=st, n=job_name(j): self._after_action(
                                st, f"{n}: {'signal sent' if r == 'signalled' else 'was not running'}"),
                            error=self._error("Could not stop the job"))

    def kill_procs(self, sig):
        keys = self.selected_proc_keys()
        if not keys:
            return
        targets = []
        for k in keys:
            sid, _, pid = k.partition("|")
            if sid in self.states:
                targets.append((self.states[sid], int(pid)))
        word = "Stop (SIGTERM)" if sig == "TERM" else "Force-kill (SIGKILL)"
        listing = ", ".join(f"{pid} on {st.srv.label}" for st, pid in targets)
        if QMessageBox.question(self, "MATLAB processes",
                                f"{word} MATLAB process(es) {listing} and their child processes?"
                                ) != QMessageBox.StandardButton.Yes:
            return
        for st, pid in targets:
            self.async_.run(st.remote.kill_pid, pid, sig,
                            done=lambda r, st=st, pid=pid: self._after_action(st, f"PID {pid}: {r}"),
                            error=self._error("Could not stop the process"))

    def run_again(self):
        grp = self.current_group()
        if grp:
            pairs = self._to_run_again(grp)
            if not pairs:
                return
            names = short_list([f"  • {job_name(j)}  ({j['status'] if j['status'] != 'killed' else 'stopped'})"
                                for _, j in pairs])
            if QMessageBox.question(self, "Run again",
                                    f"Start these {len(pairs)} job(s) of the sweep "
                                    f"“{self._group_names.get(grp, '')}” again?\n\n{names}\n\n"
                                    "They keep their settings and stay in the sweep.") \
                    != QMessageBox.StandardButton.Yes:
                return

            def again(job, overwrite):
                st, j = job
                return st.remote.relaunch(j["id"], j["mode"] or st.srv.launch_mode, overwrite,
                                          notify=self.cfg.remote_notify)
            self._start_jobs([(st, (st, j)) for st, j in pairs], again,
                             lambda res: f"Started again as {res.get('ID')}", "Could not start the job again")
            return
        pair = self.job(self.current_job_key())
        if not pair:
            return
        st, j = pair

        def ok(res):
            self._select_after = key_of(st.srv.id, res.get("ID"))
            self._after_action(st, f"Started {job_name(j)} again on {st.srv.label} as {res.get('ID')}")

        def fail(exc):
            if isinstance(exc, B.LogExists):
                if self._ask_overwrite(exc.path) == "yes":
                    start(True)
                return
            QMessageBox.warning(self, "Could not start the job again", str(exc))

        def start(overwrite=False):
            # same mode as the original job (tmux / detached), not the server's current default
            self.async_.run(st.remote.relaunch, j["id"], j["mode"] or st.srv.launch_mode, overwrite,
                            notify=self.cfg.remote_notify, done=ok, error=fail)

        start()

    def edit_and_run(self):
        """New job window filled in with this job - including its own MATLAB & job options,
        read from the job's record on the server."""
        pair = self.job(self.current_job_key())
        if not pair or self._editing:
            return
        st, j = pair
        preset = dict(j, launch_mode=j.get("mode") or st.srv.launch_mode)
        preset.pop("nice", None)                 # the table's copy is text; the server's is exact
        grp = self.current_group()
        if grp:                                  # the whole sweep: all of its values
            pairs = [p for p in (self.job(k) for k in self._group_members.get(grp, [])) if p]
            pairs.sort(key=lambda p: (p[1]["created"] or 0, B.queue_key(p[1])))   # launch order
            stmts = [p[1]["stmt"] for p in pairs]
            preset.update(sweep_text=B.sweep_text(stmts), group_label=self._group_names.get(grp, ""))
        self._editing = True
        self._update_buttons()

        def show(opts):
            self._editing = False
            self._update_buttons()
            self.new_job(preset=dict(preset, **opts), sid=st.srv.id)

        def fail(exc):
            self.statusBar().showMessage(f"Could not read the job's options ({first_line(str(exc), 80)}) - "
                                         f"using the last ones used on {st.srv.label}", 10000)
            show({})

        self.async_.run(st.remote.job_settings, j["id"], done=show, error=fail)

    # ------------------------------------------------------------- queue
    def _queue_jobs(self, statuses=("queued", "paused")) -> list[tuple[ServerState, dict]]:
        """The selected jobs that wait in a queue."""
        return [(st, j) for st, j in self.selected_jobs() if j["status"] in statuses]

    def _queue_send(self, st: ServerState, changes: list, what: str):
        def ok(res):
            skipped = res.get("skipped") or []
            msg = f"{what}: {res.get('changed', 0)} job(s) on {st.srv.label}"
            if skipped:
                msg += f" - {len(skipped)} skipped ({skipped[0][1]})"
            self._after_action(st, msg)
        self.async_.run(st.remote.queue_change, changes, done=ok, error=self._error("Could not change the queue"))

    def queue_move(self, how: str):
        """Queue -> Move to the front / up / down / to the back (per server, as a block)."""
        sel = self._queue_jobs()
        for st in {id(st): st for st, _ in sel}.values():
            mine = {j["id"] for s_, j in sel if s_ is st}
            waiting = sorted((j for j in st.data["jobs"] if j["status"] in ("queued", "paused")),
                             key=B.queue_key)
            moves = B.queue_reorder([(j["id"], B.queue_key(j)) for j in waiting], mine, how)
            if moves:
                self._queue_send(st, [("order", i, k) for i, k in moves], "Queue order changed")

    def queue_pause(self, pause: bool):
        sel = self._queue_jobs(("queued",) if pause else ("paused",))
        for st in {id(st): st for st, _ in sel}.values():
            ids = [j["id"] for s_, j in sel if s_ is st]
            self._queue_send(st, [("pause" if pause else "resume", i) for i in ids],
                             "Paused" if pause else "Resumed")

    def queue_limit(self):
        sel = self._queue_jobs()
        if not sel:
            return
        n, ok = QInputDialog.getInt(
            self, "Max jobs at once",
            f"For the {len(sel)} selected waiting job(s): start when fewer than this many of your "
            f"dashboard jobs run on the server.\n0 = no limit (they start now).",
            sel[0][1].get("maxrun") or 1, 0, 999)
        if not ok:
            return
        for st in {id(st): st for st, _ in sel}.values():
            self._queue_send(st, [("maxrun", j["id"], n) for s_, j in sel if s_ is st],
                             f"Max jobs at once set to {n}")

    def remove_jobs(self):
        pairs = self.selected_jobs()
        if not pairs or any(j["status"] in ACTIVE for _, j in pairs):
            return
        q = (f"Remove {len(pairs)} job(s) from the list?\n\nThis deletes their record on the server "
             f"(<job records folder>/<id>), including the log if it is stored there. A log file you "
             f"named yourself, your scripts and your results are not touched.")
        if QMessageBox.question(self, "Remove jobs", q) != QMessageBox.StandardButton.Yes:
            return
        self._remove(pairs)

    def _remove(self, pairs):
        for st, j in pairs:
            self.async_.run(st.remote.remove_job, j["id"], done=lambda r, st=st: self._after_action(st),
                            error=self._error("Could not remove the job"))

    def clean_up(self):
        days, ok = QInputDialog.getInt(self, "Clean up old jobs",
                                       "Remove finished, failed, stopped and lost jobs that ended "
                                       "more than this many days ago:", 30, 0, 3650)
        if not ok:
            return
        cutoff = time.time() - days * 86400
        pairs = [(st, j) for st in self.shown_states() if st.data for j in st.data["jobs"]
                 if j["status"] not in ACTIVE and (j["end"] or j["created"] or 0) < cutoff]
        if not pairs:
            QMessageBox.information(self, "Clean up", "No jobs are that old.")
            return
        where = ", ".join(sorted({st.srv.label for st, _ in pairs}))
        if QMessageBox.question(
                self, "Clean up", f"Remove {len(pairs)} old job(s) on {where}?\n\nOnly the job records "
                "(and logs stored in them) are deleted; logs you named yourself and your results are kept."
                ) == QMessageBox.StandardButton.Yes:
            self._remove(pairs)

    def download_results(self):
        pair = self.job(self.current_job_key())
        if not pair:
            return
        st, j = pair
        src = RemoteBrowser.choose(self, self.async_, st.remote, j["workdir"] or "~", "any",
                                   f"Download from {st.srv.label} - choose a file or folder")
        if not src:
            return
        dest = QFileDialog.getExistingDirectory(self, "Save into which folder on this PC?",
                                                os.path.expanduser("~/Downloads")
                                                if os.path.isdir(os.path.expanduser("~/Downloads"))
                                                else os.path.expanduser("~"))
        if not dest:
            return
        name = posixpath.basename(src.rstrip("/")) or src
        target = os.path.join(dest, name)
        if os.path.exists(target) and QMessageBox.question(
                self, "Download", f"{target} already exists. Replace files with the same names?"
                ) != QMessageBox.StandardButton.Yes:
            return
        prog = busy_dialog(self, "Downloading", f"Downloading {name} from {st.srv.label}…")

        def ok(path):
            prog.close()
            box = QMessageBox(QMessageBox.Icon.Information, "Downloaded",
                              f"Saved to\n{path}", QMessageBox.StandardButton.Ok, self)
            b_open = box.addButton("Open folder", QMessageBox.ButtonRole.ActionRole)
            box.exec()
            if box.clickedButton() is b_open:
                QDesktopServices.openUrl(QUrl.fromLocalFile(dest))

        def fail(exc):
            prog.close()
            QMessageBox.warning(self, "Download failed", str(exc))

        self.async_.run(st.remote.download, src, dest, done=ok, error=fail)

    def watch_job(self):
        pair = self.job(self.current_job_key())
        if not pair:
            return
        st, j = pair
        if j["mode"] == "tmux" and j["status"] in ACTIVE:
            self.open_terminal(st, f"tmux attach -t mrdash-{j['id']}")
        else:
            self.open_terminal(st, f"tail -n 200 -f {shlex.quote(j['dir'] + '/log')}")

    def terminal_here(self):
        pair = self.job(self.current_job_key())
        if pair:
            self.open_terminal(pair[0], f'cd {shlex.quote(pair[1]["workdir"])} && exec "$SHELL" -l')

    def open_job_folder(self):
        pair = self.job(self.current_job_key())
        if pair:
            self.open_folder(pair[0], pair[1]["workdir"])

    def server_terminal(self, st: ServerState):
        self.open_terminal(st, 'cd && exec "$SHELL" -l')

    def server_files(self, st: ServerState):
        if st.srv.local:                   # this PC: its MATLAB folder, straight from the disk
            self.open_folder(st, st.srv.files_folder())
        else:
            self.open_folder(st, st.home or "/")

    def open_terminal(self, st: ServerState, remote_cmd: str):
        argv = st.remote.interactive_ssh(remote_cmd)
        term = find_terminal(self.cfg.terminal_cmd)
        if not term:
            QMessageBox.information(self, "No terminal found",
                                    "Set a terminal command in Settings → General, or run this yourself:\n\n"
                                    + shlex.join(argv))
            return
        try:
            subprocess.Popen(term + argv, start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            QMessageBox.warning(self, "Could not open a terminal", f"{exc}\n\n{shlex.join(term + argv)}")

    def open_folder(self, st: ServerState, path: str):
        if self.local or st.srv.local:     # this PC: a normal folder, nothing is mounted
            target = os.path.expanduser(path)
            url = QUrl.fromLocalFile(target)
        else:
            target = B.sftp_url(st.srv, path)
            url = QUrl(target)
            # Files / Nautilus mount the server (GVfs) and keep it mounted after the window is
            # closed; remember it, so that we can unmount it (Files ▾, and when quitting)
            self.opened_mounts[st.srv.id] = B.sftp_root(st.srv)
        fm = find_file_manager(self.cfg.files_cmd)
        if fm:
            try:
                subprocess.Popen(fm + [target], start_new_session=True,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return
            except OSError:
                pass                       # fall back to the desktop's default handler
        if not QDesktopServices.openUrl(url):
            QMessageBox.information(self, "Open folder",
                                    f"Could not open {target}\n\nSet a file manager in Settings → General, "
                                    f"e.g.  nautilus --new-window")

    def unmount(self, items: list[tuple[ServerState, str]]):
        """Unmount server folders from the file manager (Files ▾ → Unmount)."""
        for st, uri in items:
            label = st.srv.label
            self.statusBar().showMessage(f"Unmounting {label}…")

            def ok(_, sid=st.srv.id, label=label):
                self.opened_mounts.pop(sid, None)
                self.statusBar().showMessage(f"{label} is no longer mounted in the file manager", 8000)

            def fail(exc, label=label):
                self.statusBar().clearMessage()
                QMessageBox.warning(self, "Unmount", f"Could not unmount {label}:\n\n{exc}\n\n"
                                    "Close the files and file-manager windows that use it, then try again.")

            self.async_.run(B.unmount, uri, done=ok, error=fail)

    def _unmount_now(self, roots: list[str]):
        """Unmount without waiting (quitting, server removed): only what is really mounted."""
        if self.local or not roots:
            return
        mounts = B.sftp_mounts()
        for root in roots:
            uri = B.find_mount(root, mounts)
            if uri:
                try:
                    B.unmount(uri, wait=False)
                except B.RemoteError as exc:
                    B.log.warning("cannot unmount %s: %s", uri, exc)

    def open_settings(self, add_new: bool = False, add_pc: bool = False):
        cur = self.current_state()
        dlg = SettingsDialog(self, cur.srv.id if cur else None, add_new, add_pc)
        accepted = exec_free(dlg) == QDialog.DialogCode.Accepted
        dlg.deleteLater()
        if accepted:
            changed = B.notify_conf(dlg.cfg.remote_notify) != B.notify_conf(self.cfg.remote_notify)
            self.apply_config(dlg.cfg)
            self.refresh(force=True)
            if changed:
                self.send_notify_settings()

    def send_notify_settings(self):
        """Settings -> Notifications changed: write them to every server shown (they are
        also sent with every launch, so a server that is offline now gets them later)."""
        values = self.cfg.remote_notify
        targets = [st for st in self.states.values()
                   if st.srv.enabled and (st.srv.host or st.srv.local or self.local)]
        if not targets:
            return
        done_on, failed_on = [], []

        def report():
            if len(done_on) + len(failed_on) < len(targets):
                return
            msg = (f"Notification settings saved on {', '.join(done_on)}." if done_on else "")
            if failed_on:
                msg += (f" Not saved on {', '.join(failed_on)} (it gets them with the next launch).")
            self.statusBar().showMessage(msg.strip(), 15000)

        for st in targets:
            def ok(_res, st=st):
                done_on.append(st.srv.label)
                report()

            def fail(exc, st=st):
                failed_on.append(st.srv.label)
                B.log.warning("notification settings not saved on %s: %s", st.srv.label, exc)
                report()

            self.async_.run(st.remote.sync_notify, values, done=ok, error=fail)

    def show_help(self):
        """Quick help: an ordinary window (not modal), so it moves freely and can stay open
        while you work. F1 again brings the open one to the front."""
        box = getattr(self, "_help_box", None)
        if box is not None and box.isVisible():
            box.raise_()
            box.activateWindow()
            return
        keys_line = html.escape(" · ".join(
            f"{self.key_text(sid)} {name}" for sid, name in (
                ("new_job", "new job"), ("refresh", "refresh"), ("terminal", "terminal"),
                ("filter", "filter jobs"), ("remove", "remove"), ("settings", "settings"),
                ("help", "this help")) if self.key_text(sid)) + ".")
        servers = "".join(f"<li><b>{html.escape(st.srv.label)}</b> - {html.escape(st.remote.describe())}</li>"
                          for st in self.states.values()) or "<li>none yet</li>"
        text = f"""<h3>{B.APP_TITLE} {B.APP_VERSION}</h3>
<p>Launch, watch and stop MATLAB jobs on your servers over SSH.</p>
<ul>
<li><b>Servers</b>: add, remove and reorder them in <b>Settings → Servers</b> (+ − ↑ ↓).
    That is only how to connect. Each server is one row at the top; click a row to show only its jobs.
    Servers that share your home folder (NFS) each show only the jobs they run.</li>
<li><b>New job</b>: choose the server, pick a .m file there (or upload one), press Launch.
    MATLAB runs with <tt>-batch</tt> and <tt>nice</tt>, detached from your session:
    you can close this window or your laptop and the job keeps running.</li>
<li><b>Sweep</b> (in New job): one variable per line, e.g. <tt>EbN0dB = 0:2:10</tt> and
    <tt>mod = {{'QPSK', '16APSK'}}</tt>;
    every combination is one job (here 12). In the script keep a default:
    <tt>if ~exist('EbN0dB','var'), EbN0dB = 4; end</tt></li>
<li><b>Log file</b> (in New job): a folder (empty = the working folder; <i>Browse…</i> on the server)
    and a file name, e.g. <tt>{{script}}_{{sweep}}.log</tt>. An empty name keeps the log in the job record
    <tt>~/.mrdash_jobs/&lt;id&gt;/log</tt>.</li>
<li><b>MATLAB &amp; job options</b> (in New job): MATLAB release, flags, priority, tmux,
    <b>Max jobs at once</b> (the rest wait on the server), on-finish command.
    Each server remembers the ones you last used.</li>
<li><b>Notifications</b> (Settings → Notifications): a desktop pop-up while this app is open, and a message
    the server sends itself when a job ends - Telegram, ntfy, Pushover, Discord / Slack, e-mail or your own
    command - so it reaches your phone even when this app is closed. <i>Send a test message</i> checks it.</li>
<li><b>Apply</b> (in New job) saves the whole window for the chosen server, without launching. Each server
    keeps its own: choosing another server in <i>Run on</i> shows what was saved for it.
    <b>Reset to defaults</b> empties it and restores the default options (saved only with Apply or Launch).</li>
<li><b>Issues</b> column: MATLAB warnings ⚠ and errors ✖ in the log. In the log view they are coloured;
    the ⚠ / ✖ buttons jump to them and <i>Find in log…</i> searches it.</li>
<li><b>Stop</b> sends SIGTERM to the whole job (MATLAB and its workers); <b>Stop ▾ Force kill</b> sends SIGKILL.</li>
<li><b>Sweeps</b> are one row each: click ▸ to show their jobs. On the sweep row, Stop stops all of them,
    Run again starts the failed ones again and Edit &amp; run opens the whole sweep.</li>
<li><b>Queue ▾</b> (waiting jobs): move them up or down, pause / resume, change <i>Max jobs at once</i>.
    If you edit a <tt>.m</tt> file while a job waits, it starts with a warning in its log and <b>⚠ code</b> in Issues
    (only checksums are kept, not your code).</li>
<li><b>Watch in terminal</b> attaches to the tmux session
    (<tt>tmux attach -t mrdash-&lt;id&gt;</tt>; detach with Ctrl+B then D).</li>
<li><b>This PC</b>: <b>Add this PC</b> (under the list in <b>Settings → Servers</b>) adds your own computer as a server.
    Its jobs run here with bash, without SSH, and are listed, queued, logged and stopped like the others.
    It starts with <i>Max jobs at once</i> 1 and <tt>-singleCompThread</tt>.</li>
<li><b>Files</b> opens the server in your file manager; <b>Files ▾ → Unmount</b> removes it from there
    (also done when you quit, see Settings → General). For <b>this PC</b> it opens your MATLAB folder
    (Settings → Servers → <i>Files opens</i>), nothing is mounted.</li>
<li>New server? <b>Settings → Servers → Set up key login</b>, then <b>Test connection</b>.</li>
<li>{keys_line} <b>Shortcuts</b> (toolbar) lists them all and lets you change them.</li>
</ul>
<p>Your servers:</p><ul>{servers}</ul>
<p>Settings file: <tt>{html.escape(B.CONFIG_FILE)}</tt><br>
Full guide: the <i>User guide</i> button below, or <i>Help ▾ → User guide</i>.</p>
<p><small>MATLAB is a registered trademark of The MathWorks, Inc. This app is an independent project,
not affiliated with or endorsed by MathWorks.</small></p>"""
        box = QDialog(self)
        box.setWindowTitle(f"Help - {B.APP_TITLE}")
        box.setSizeGripEnabled(True)
        outer = QVBoxLayout(box)
        panel = Surface()
        outer.addWidget(panel, 1)
        v = panel.vbox()
        view = QTextBrowser()
        view.setOpenExternalLinks(True)
        view.setFrameShape(QFrame.Shape.NoFrame)
        view.setStyleSheet("QTextBrowser { background: transparent; }")   # like an About box
        view.setHtml(text)
        row = QHBoxLayout()                      # the app icon on the left, as in an About box
        icon = self.windowIcon()
        if not icon.isNull():
            logo = QLabel()
            logo.setObjectName("help_icon")
            logo.setPixmap(icon.pixmap(64, 64))
            logo.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)
            logo.setContentsMargins(4, 10, 4, 0)
            row.addWidget(logo, 0, Qt.AlignmentFlag.AlignTop)
        row.addWidget(view, 1)
        v.addLayout(row, 1)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        b_guide = bb.addButton("User guide", QDialogButtonBox.ButtonRole.HelpRole)
        b_guide.clicked.connect(self.open_guide)
        bb.rejected.connect(box.reject)              # Close / Esc (deletes it)
        outer.addWidget(bb)
        box.setWindowModality(Qt.WindowModality.NonModal)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        fit_to_screen(box, 640, 720, frac=0.85)       # scrolls on a small screen
        self._help_box = box
        box.destroyed.connect(lambda *_: setattr(self, "_help_box", None))
        box.show()

    def open_guide(self):
        guide = os.path.join(HERE, "GUIDE.md")
        if not os.path.exists(guide) or not QDesktopServices.openUrl(QUrl.fromLocalFile(guide)):
            QMessageBox.information(self, "User guide", f"The guide is the file\n{guide}")

    def open_app_log(self):
        if not os.path.exists(B.LOG_FILE) or not QDesktopServices.openUrl(QUrl.fromLocalFile(B.LOG_FILE)):
            QMessageBox.information(self, "App log", f"The app's log file is\n{B.LOG_FILE}")

    def diagnostics(self) -> str:
        import platform
        from PySide6 import __version__ as pyside_version
        ssh = ".".join(map(str, B.ssh_version()))
        lines = [f"{B.APP_TITLE} {B.APP_VERSION}", f"installed in {HERE}",
                 f"Python {platform.python_version()} · PySide6 {pyside_version} · OpenSSH {ssh}",
                 f"OS: {platform.platform()} · session: {os.environ.get('XDG_SESSION_TYPE', '?')}",
                 f"settings: {B.CONFIG_FILE}", f"app log: {B.LOG_FILE}", "", "Servers:"]
        for st in self.states.values():
            state = {True: "online", False: "OFFLINE", None: "unknown"}[st.online]
            port = "" if st.remote.local else f" port {st.srv.port}"
            lines.append(f"  {st.srv.label}: {st.remote.describe()}{port} - {state}"
                         + (f" - {first_line(st.error, 200)}" if st.error else ""))
        try:
            with open(B.LOG_FILE, encoding="utf-8", errors="replace") as f:
                tail = f.readlines()[-40:]
            lines += ["", "Last lines of the app log:"] + [ln.rstrip() for ln in tail]
        except OSError:
            pass
        return "\n".join(lines)

    def copy_diagnostics(self):
        QApplication.clipboard().setText(self.diagnostics())
        self.statusBar().showMessage("Diagnostics copied to the clipboard - paste them into your bug report",
                                     8000)

    def bring_to_front(self):
        """Another start of the app asked to show this window."""
        if self.isMinimized():
            self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, ev):
        self._save_layout()
        self.timer.stop()
        if self.cfg.unmount_on_exit:
            self._unmount_now(list(self.opened_mounts.values()))
        for s in self.states.values():
            s.remote.close()      # closes the shared SSH connections; jobs keep running
        super().closeEvent(ev)


# --------------------------------------------------------------------------
# ssh asks its questions here (SSH_ASKPASS): host key yes/no, password, passphrase
# --------------------------------------------------------------------------
def askpass_main(prompt: str) -> int:
    """Run by ssh, not by you. Prints the answer on stdout; exit code 1 = cancelled."""
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName(B.APP_TITLE)
    icon_path = os.path.join(HERE, "mrdash_icon.svg")
    if os.path.exists(icon_path):
        app.setWindowIcon(QIcon(icon_path))
    low = prompt.lower()
    if os.environ.get("SSH_ASKPASS_PROMPT") == "confirm":
        box = QMessageBox(QMessageBox.Icon.Question, "SSH", prompt,
                          QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        box.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
        return 0 if box.exec() == QMessageBox.StandardButton.Yes else 1
    if "(yes/no" in low:                                    # unknown host key
        changed = "changed" in low
        text = ("<b>First connection to this server.</b><br><br>"
                "ssh cannot confirm the server's identity yet. Its fingerprint is shown below. "
                "If you want to be sure, compare it with the one your server admin gives you "
                "(they can see it with <tt>ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub</tt>).<br><br>"
                "If you trust it, it is saved in <tt>~/.ssh/known_hosts</tt> and you are not asked again.")
        if changed:
            text = "<b>Warning: read carefully.</b>"
        box = QMessageBox(QMessageBox.Icon.Warning if changed else QMessageBox.Icon.Question,
                          "Trust this server?", text)
        box.setInformativeText(html.escape(prompt).replace("\n", "<br>"))
        trust = box.addButton("Trust and connect", QMessageBox.ButtonRole.AcceptRole)
        box.setDefaultButton(box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole))
        box.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
        box.exec()
        if box.clickedButton() is trust:
            print("yes")
            return 0
        print("no")
        return 1
    secret = any(w in low for w in ("password", "passphrase", "pin"))
    dlg = QInputDialog()
    dlg.setWindowTitle("SSH" if not secret else "SSH password")
    dlg.setLabelText(prompt.strip() + ("\n\n(asked by ssh; it is not stored by the dashboard)" if secret else ""))
    dlg.setTextEchoMode(QLineEdit.EchoMode.Password if secret else QLineEdit.EchoMode.Normal)
    dlg.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
    if dlg.exec() != QDialog.DialogCode.Accepted:
        return 1
    print(dlg.textValue())
    return 0


def make_askpass_helper() -> str:
    """ssh needs a program without arguments: write a tiny wrapper that calls us with --askpass."""
    path = os.path.join(B.CACHE_DIR, "askpass")
    text = ("#!/bin/sh\n# MATLAB Remote Dashboard: shows ssh's question in a window\n"
            f"exec {shlex.quote(sys.executable)} {shlex.quote(os.path.abspath(__file__))} --askpass \"$@\"\n")
    try:
        os.makedirs(B.CACHE_DIR, exist_ok=True)
        old = open(path, encoding="utf-8").read() if os.path.exists(path) else ""
        if old != text:
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
        os.chmod(path, 0o700)
        return path
    except OSError as exc:
        B.log.warning("cannot write the askpass helper: %s", exc)
        return ""


def install_excepthook(app: QApplication):
    """An unexpected error shows a dialog and goes to the app log instead of vanishing."""
    last = [0.0]

    def hook(etype, value, tb):
        text = "".join(traceback.format_exception(etype, value, tb))
        B.log.error("unexpected error:\n%s", text)
        sys.__stderr__.write(text)
        if time.monotonic() - last[0] < 10:          # no avalanche of dialogs
            return
        last[0] = time.monotonic()
        box = QMessageBox(QMessageBox.Icon.Critical, "Unexpected error",
                          f"Something went wrong inside the dashboard:\n\n{value}\n\n"
                          "Your jobs on the servers are not affected. The app keeps running; if "
                          "something looks wrong, restart it.\n\nDetails were saved to\n" + B.LOG_FILE)
        box.setDetailedText(text)
        box.exec()

    sys.excepthook = hook


# --------------------------------------------------------------------------
# One window per user: a second start shows the open window instead
# --------------------------------------------------------------------------
def _instance_name() -> str:
    return f"{B.APP_ID}-{getpass.getuser()}"


def already_running() -> bool:
    """True if the app is already open (it is then asked to come to the front)."""
    sock = QLocalSocket()
    sock.connectToServer(_instance_name())
    if not sock.waitForConnected(500):
        return False
    sock.write(b"show\n")
    sock.flush()
    if sock.state() == QLocalSocket.LocalSocketState.ConnectedState:
        sock.waitForBytesWritten(500)
        sock.disconnectFromServer()
    return True


def listen_for_second_start(app: QApplication, win: "MainWindow") -> None:
    QLocalServer.removeServer(_instance_name())     # left over after a crash
    server = QLocalServer(app)
    server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
    if not server.listen(_instance_name()):
        B.log.warning("single-instance listener failed: %s", server.errorString())
        return

    def on_connection():
        conn = server.nextPendingConnection()
        if conn:
            conn.disconnected.connect(conn.deleteLater)
            conn.disconnectFromServer()
        win.bring_to_front()

    server.newConnection.connect(on_connection)


def main():
    if len(sys.argv) >= 2 and sys.argv[1] == "--askpass":
        sys.exit(askpass_main(" ".join(sys.argv[2:])))
    if "--version" in sys.argv:
        print(f"{B.APP_ID} {B.APP_VERSION}")
        return
    B.setup_logging()
    local = "--local" in sys.argv
    app = QApplication([a for a in sys.argv if a != "--local"])
    app.setApplicationName(B.APP_TITLE)
    app.setDesktopFileName(B.APP_ID)   # matches mrdash.desktop
    if not local and already_running():
        print(f"{B.APP_TITLE} is already running - its window was brought to the front.")
        return
    install_excepthook(app)
    B.ASKPASS = make_askpass_helper()
    B.log.info("start %s %s from %s%s", B.APP_TITLE, B.APP_VERSION, HERE, " (test mode)" if local else "")
    if local:
        cfg = B.Config(servers=[B.Server(name="this PC", host="localhost")])
    else:
        cfg = B.Config.load()
    win = MainWindow(cfg, local=local)
    if not local:
        listen_for_second_start(app, win)
    win.show()                      # always the dashboard first - no settings pop-up
    QTimer.singleShot(100, lambda: win.refresh(force=True))
    if not local:
        win.start_update_checks()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
