"""Review, edit and export extracted road lines."""
from __future__ import annotations

import math
import os
import sys
import traceback
import weakref
from typing import Any, Dict, List, Optional

from qgis.core import Qgis, QgsProject, QgsRasterLayer
from qgis.PyQt.QtCore import QEvent, QObject, QRectF, QSize, Qt, QTimer
from qgis.PyQt.QtGui import QColor, QGuiApplication, QIcon, QPainter, QPen, QPixmap, QTransform
from qgis.PyQt.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFileDialog, QFrame,
                                 QGraphicsOpacityEffect, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QProgressBar,
                                 QPushButton, QScrollArea, QSizePolicy, QStyle,
                                 QStyleOptionButton, QToolTip, QWidget)

from ...core import export as export_mod
from .. import icons, theme
from .overlay_hooks import MessageBarHook
from ..widgets import (FitScrollArea, SCROLLBAR_QSS, style_combo_popup, card_dialog, class_swatch, message_bar_inset, Meter, MonoNumberLabel, Screen, SectionHeading, Swatch, button, card, hairline, hbox, label,
                       name_combo, set_tip, track, vbox)
from . import registry
from .review_session import DEFAULT_OFF, DELETE_LINE_COMMAND, ReviewSession
from .review_source import SourceBackupError, is_exported_roads
from ...core.numbers import count, counted
from ...cloud.grid import km2_label

MONO = theme.FONT_MONO


FAINT = QColor(247, 245, 251, 36)
MID = QColor(247, 245, 251, 77)


def _fmt_km(v: float) -> str:
    """A length in km for a column headed km: ``1.2``, and ``32 m`` below 0.1 km."""
    if v <= 0:
        return "0"
    return f"{max(1, round(v * 1000))} m" if v < 0.1 else f"{v:.1f}"


def length_text(km: float) -> str:
    """``1.2 km``, and ``32 m`` below 0.1 km, so a short line never reads ``0.0 km``."""
    if km <= 0:
        return "0 km"
    return f"{max(1, round(km * 1000))} m" if km < 0.1 else f"{km:.1f} km"


def _tiles_caption(s) -> str:
    """``From 36 tiles``; after a stopped or failed run ``3 tiles charged`` (what the service billed).  When fewer
    tiles' lines are here than were charged, ``From 24 tiles`` (those tiles), and the note says the charge."""
    return f"From {s.tiles_words()}" if getattr(s, "partial", False) or not s.stopped else s.tiles_words()


def held_note(s) -> str:
    """Keep's note when the review holds the lines of fewer tiles than were charged."""
    from .extract import partial_text

    return partial_text(int(s.tiles_charged), int(s.tiles_held or 0))


def _plural(n: int, one: str, many: str) -> str:
    return counted(n, one, many)


def stopped_note(used: int, planned: int) -> str:
    """After a stopped or failed run, on Keep and the Recap: the service's charge of the tiles planned, never the
    plugin's own count."""
    return (f"The run stopped early: {count(used)} of {_plural(planned, 'tile', 'tiles')} charged." if planned >= used > 0
            else f"The run stopped early: {_plural(used, 'tile', 'tiles')} charged.")


def review_chip_text(sess) -> str:
    """The map chip on Keep: 'Area · 2.0 km² · 33 tiles'.  The area is the drawn one, as Draw, the run check and
    the map label gave it (the image's own area for "Use whole image", the drawn one for a rectangle), not the ground
    its tiles cover; a run reference without a drawn area gives the tiles' area."""
    km = sess.ref.drawn_km2 or sess.ref.area_km2
    return f"Area · {km2_label(km)} · {sess.tiles_words()}" if km else sess.tiles_words()


GAP_STEP_M, GAP_MAX_M = 0.5, 12.0
GAP_DEBOUNCE_MS = 150
NO_PLACE_TEXT = "Couldn't place this run's lines on the map. The details are in the Road Extractor message log."
SAVE_UNAVAILABLE = "This file can't be changed here. Use Save as new file…"


def teardown(ctx) -> None:
    """End the review for good: close the session (layers, highlight bands, map tool) and delete the map overlays
    with every hook they made.  Safe to call twice."""
    s = getattr(ctx, "review", None)
    ctx.review = None
    _unguard(ctx)
    if s is not None:
        try:
            s.close()
        except Exception:  # nosec B110
            pass
    ov = getattr(ctx, "_review_overlays", None)
    ctx._review_overlays = None
    if ov is not None:
        try:
            ov.delete()
        except Exception:  # nosec B110
            pass
    try:
        ctx.iface.mapCanvas().refresh()
    except Exception:  # nosec B110
        pass


def start_review(ctx, result: Dict[str, Any], summary: Optional[Dict[str, Any]] = None) -> None:
    """Show the run results with the review session ready for export."""
    teardown(ctx)
    try:
        sess = ReviewSession(ctx, result, summary)
    except ValueError as e:
        _log(f"Review: the run result could not be shown: {type(e).__name__}: {e}")
        bar = getattr(ctx.iface, "messageBar", None)
        if callable(bar):
            bar().pushMessage("Road Extractor", NO_PLACE_TEXT, Qgis.MessageLevel.Warning, 8)
        return
    if not sess.has_lines():
        try:
            sess.close()
        except Exception:  # nosec B110
            pass
        used = (summary or {}).get("tiles_used")
        run = getattr(ctx, "run", None)
        ctx.extras["nothing_tiles"] = int(used) if isinstance(used, (int, float)) and not isinstance(used, bool) \
            else int(getattr(run, "tiles_done", 0) or 0)
        ctx.go("EX-Failed", kind="nothing")
        return
    ctx.review = sess
    _guard(ctx)
    sess.lost.connect(lambda: review_lost(ctx, sess))
    ctx.go("RV-Keep", direct_export=True)


def can_start_edit(ctx) -> bool:
    if _session(ctx) is not None:
        return False
    guard = getattr(ctx, "leave_guard", None)
    if guard is not None:
        return not (guard.run_at_stake() or guard.card_at_stake())
    run = getattr(ctx, "run", None)
    return not (getattr(run, "running", False) or getattr(run, "checking", False)
                or getattr(run, "review_fetch", None) is not None)


def start_edit(ctx, layer) -> None:
    if not can_start_edit(ctx) or not is_exported_roads(layer) or QgsProject.instance().mapLayer(layer.id()) is None:
        return
    try:
        sess = ReviewSession.from_layer(ctx, layer)
    except (ValueError, RuntimeError) as e:
        _log(f"Editing {layer.name()}: {e}")
        ctx.iface.messageBar().pushMessage("Road Extractor", "Couldn't open this roads layer for editing.",
                                           Qgis.MessageLevel.Warning, 8)
        return
    from .extract import let_go_of_run

    let_go_of_run(ctx)
    ctx.after_leave = None
    ctx.review = sess
    _guard(ctx)
    sess.lost.connect(lambda: review_lost(ctx, sess))
    ctx.go("RV-Keep")


def ask_edit_exit(ctx, after=None):
    existing = ctx.dialogs.get("RV-Exit")
    if existing is not None:
        return existing
    ctx.after_leave = after
    return ctx.go("RV-Exit")


def _finish_edit_exit(ctx, board="EX-Start") -> None:
    after, ctx.after_leave = ctx.after_leave, None
    teardown(ctx)
    ctx.go(board)
    if after is not None:
        QTimer.singleShot(0, after)


def review_lost(ctx, sess) -> None:
    """The review layer or its group was removed by hand: the lines are gone.  End the review with a plain message
    and go to the start screen."""
    if getattr(ctx, "review", None) is not sess:
        return
    try:
        teardown(ctx)
    except Exception:
        ctx.review = None
    try:
        message = ("Editing ended because a layer was removed." if sess.edit_mode
                   else "The review layer was removed. The lines are gone.")
        ctx.iface.messageBar().pushMessage("Road Extractor", message, Qgis.MessageLevel.Warning, 10)
    except Exception:  # nosec B110
        pass
    if ctx.current_board.startswith("RV-") or ctx.dialogs.get("RV-Exit") is not None:
        ctx.close_dialog("RV-Exit")
        ctx.go("EX-Start")


_KEEP_BACK = ("EX-Start", "EX-NoImagery", "EX-DrawArea", "EX-Setup", "EX-OverBudget", "EX-Running", "EX-Failed")


def _guard(ctx) -> None:
    _unguard(ctx)
    ref = weakref.ref(ctx)

    def on_nav(board: str) -> None:
        c = ref()
        if c is None or board.startswith(("RV-", "ST-")):
            return
        QTimer.singleShot(0, lambda: _enforce(ref(), board))
    ctx._review_guard = on_nav
    ctx.navigated.connect(on_nav)
    lg = getattr(ctx, "leave_guard", None)
    if lg is not None:
        lg.hold("review")


def _unguard(ctx) -> None:
    lg = getattr(ctx, "leave_guard", None)
    if lg is not None:
        lg.release("review")
    g = getattr(ctx, "_review_guard", None)
    ctx._review_guard = None
    if g is not None:
        try:
            ctx.navigated.disconnect(g)
        except (RuntimeError, TypeError):
            pass


def _enforce(ctx, board: str) -> None:
    """Resolve navigation away from an open review by returning to it or closing it."""
    if ctx is None:
        return
    s = getattr(ctx, "review", None)
    if s is None or s.closed or ctx.current_board.startswith(("RV-", "ST-")):
        return
    if board in _KEEP_BACK and s.has_lines():
        ctx.go("RV-Keep", direct_export=True)
    else:
        teardown(ctx)


def _session(ctx) -> Optional[ReviewSession]:
    return getattr(ctx, "review", None)






def kbd(text: str, *, dark: bool = False, height: int = 20) -> QLabel:
    """The design's <kbd> chip: min 18 x 20 px, 4 px radius, mono 10 px (``dark``: on a lavender button)."""
    c = QLabel(text)
    c.setProperty("kbd", True)
    c.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    border = "rgba(22,13,36,0.35)" if dark else "rgba(247,245,251,0.18)"
    bg = "rgba(22,13,36,0.08)" if dark else "rgba(247,245,251,0.04)"
    col = "#160d24" if dark else theme.TEXT_2
    c.setStyleSheet(f"font-family:{MONO};font-size:10px;color:{col};border:1px solid {border};background:{bg};"
                    f"border-radius:4px;padding:0 5px;{'font-weight:500;' if dark else ''}")
    track(c, 0.4)
    c.setFixedHeight(height)
    c.setMinimumWidth(18)
    c.setAlignment(Qt.AlignmentFlag.AlignCenter)
    c.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
    return c


def _icon_label(name: str, size: int, colour: str, stroke: Optional[float] = None, width: Optional[int] = None) -> QLabel:
    lb = QLabel()
    lb.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    lb.setPixmap(icons.pixmap(name, size, colour, stroke, width=width, recolor=True))
    lb.setFixedSize(width or size, size)
    return lb


def chip_button(text: str, kbds: List[str] = (), *, primary: bool = False, name: str = "",
                tooltip: str = "", danger: bool = False, height: int = 34, stacked: bool = False,
                icon: Optional[str] = None, icon_size: int = 15, icon_stroke: Optional[float] = None,
                trailing_icon: Optional[str] = None, plain_row: bool = False) -> QPushButton:
    """Create a review button with an icon and keyboard shortcut labels."""
    from ..widgets import PillButton

    b = QPushButton(text) if (stacked or danger or plain_row) else PillButton(text)
    b.setObjectName(name)
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    b.setMinimumHeight(height)
    b.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
    if tooltip:
        set_tip(b, tooltip)
    fg = "#160d24" if primary else (theme.DANGER if danger else theme.TEXT)
    ic_col = fg if (primary or danger) else theme.TEXT
    if stacked:
        lay = hbox(b, margins=(10, 8, 10, 0), spacing=4)
        lay.setAlignment(Qt.AlignmentFlag.AlignTop)
        if icon:
            lay.addWidget(_icon_label(icon, icon_size, ic_col, icon_stroke or 1.6), 0, Qt.AlignmentFlag.AlignTop)
        lay.addStretch(1)
        for k in kbds:
            lay.addWidget(kbd(k, dark=primary), 0, Qt.AlignmentFlag.AlignTop)
        border = "1px solid rgba(239,68,68,0.4)" if danger else f"1px solid {theme.BORDER_STRONG}"
        bg = "rgba(239,68,68,0.06)" if danger else theme.CARD_BG
        b.setStyleSheet(f"QPushButton{{text-align:left;border-radius:10px;background:{bg};border:{border};color:{fg};"
                        f"min-height:{height - 2}px;padding:26px 10px 8px 10px;font-size:12px;font-weight:500;}}")
        return b
    left = 18 if primary else (12 if plain_row else 10)
    lay = hbox(b, margins=(left, 0, 9 if primary else 8, 0), spacing=8)
    pad_left = left
    if icon:
        lay.addWidget(_icon_label(icon, icon_size, ic_col, icon_stroke or (2.0 if primary else 1.8)))
        pad_left = left + icon_size + (10 if primary else 8)
    lay.addStretch(1)
    for k in kbds:
        lay.addWidget(kbd(k, dark=primary))
    if trailing_icon:
        lay.addWidget(_icon_label(trailing_icon, 14, theme.TEXT_2, 1.8))
    if primary:
        b.setStyleSheet(f"QPushButton{{background:{theme.ACCENT};color:#160d24;border:none;font-weight:500;font-size:14px;"
                        f"text-align:left;padding-left:{pad_left}px;min-height:{height}px;}}")
    elif plain_row:
        b.setStyleSheet(f"QPushButton{{text-align:left;padding-left:{pad_left}px;background:transparent;border:none;"
                        f"border-radius:0;min-height:{height}px;font-size:13px;font-weight:400;}}")
    else:
        b.setStyleSheet(f"QPushButton{{text-align:left;padding-left:{pad_left}px;background:{theme.CARD_BG};"
                        f"min-height:{height - 2}px;font-size:13px;font-weight:500;}}")
    return b


def primary_pill(text: str, name: str, tooltip: str = "", arrow: str = "arrow-up-right") -> QPushButton:
    """The design's primary pill: label left, a round dark chip with an icon on the right."""
    from ..widgets import ArrowButton

    b = ArrowButton(text, arrow=arrow)
    b.setObjectName(name)
    if tooltip:
        set_tip(b, tooltip)
    return b


def secondary_pill(text: str, name: str, icon: Optional[str] = None) -> QPushButton:
    """Outlined 48 px pill (Back / Exit): padding 0 20, 14 / 500."""
    b = button(text, name=name)
    b.setMinimumHeight(48)
    pad = "0 20px"
    if icon:
        lay = hbox(b, margins=(20, 0, 0, 0), spacing=0)
        lay.addWidget(_icon_label(icon, 14, theme.TEXT, 1.8))
        lay.addStretch(1)
        pad = "0 20px 0 42px"
    b.setStyleSheet(f"QPushButton{{min-height:46px;font-size:14px;font-weight:500;padding:{pad};"
                    f"background:{theme.CARD_BG};border:1px solid {theme.BORDER_STRONG};}}")
    return b


def _own_mouse(w):
    """A map overlay keeps the mouse events it does not use: otherwise the viewport it sits on would hand them to
    the map tool."""
    w.setAttribute(Qt.WidgetAttribute.WA_NoMousePropagation, True)
    return w


def _delete_now(w) -> None:
    """Destroy a widget we own at once.  ``deleteLater`` leaves it alive until the event loop runs, and a widget
    still alive when QgsApplication goes away aborts the process at interpreter exit (segfault, exit 139)."""
    from qgis.PyQt import sip

    try:
        w.hide()
        w.setParent(None)
        sip.delete(w)
    except (RuntimeError, TypeError):
        pass


class _NoDoubleClick(QObject):
    """Swallows the second press of a double-click.  The first click changes the screen and the next screen's button
    sits under the cursor, so without this the second click presses it too (Next then Export, Export then New area)."""

    def eventFilter(self, o, ev):
        return ev.type() == QEvent.Type.MouseButtonDblClick


class _RingButton(QPushButton):
    """One button of the point and segment ring.  An action that is not available stays visible, dimmed, and its tooltip
    says why."""

    def __init__(self, overlays, direction):
        super().__init__(overlays.host)
        self.overlays, self.direction = weakref.ref(overlays), direction
        self.reason = ""
        self.setObjectName(f"vertexRing{direction}")
        self.setFixedSize(26, 26)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def set_slot(self, label, key, reason):
        self.reason = reason
        self.setAccessibleName(label)
        set_tip(self, reason or f"{label} · {key}")
        self.update()

    def _hover(self, showing):
        overlays = self.overlays()
        if overlays is not None:
            overlays._ring_hover(self.direction, showing)
        self.update()

    def enterEvent(self, event):
        self._hover(True)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hover(False)
        super().leaveEvent(event)

    def focusInEvent(self, event):
        self._hover(True)
        super().focusInEvent(event)

    def focusOutEvent(self, event):
        self._hover(False)
        super().focusOutEvent(event)

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setOpacity(0.35 if self.reason else 1.0)
        hover = self.underMouse() or self.hasFocus()
        p.setPen(QPen(QColor(theme.ACCENT) if hover else QColor(200, 173, 255, 115), 2 if hover else 1))
        p.setBrush(QColor(7, 8, 14, 230))
        p.drawEllipse(QRectF(1, 1, 24, 24))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(theme.WARNING if self.direction == "S" else theme.TEXT), 1.5,
                      Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        if self.direction == "N":
            p.drawLine(8, 15, 16, 7)
            p.drawLine(10, 17, 18, 9)
            p.drawLine(16, 7, 18, 9)
            p.drawLine(8, 15, 7, 18)
            p.drawLine(7, 18, 10, 17)
            p.drawLine(13, 19, 19, 19)
        elif self.direction == "E":
            if self.accessibleName() == "Add point":
                p.drawLine(7, 13, 19, 13)
                p.drawLine(13, 7, 13, 19)
            else:
                p.save()
                p.translate(13, 13)
                p.rotate(-35)
                p.drawRoundedRect(QRectF(-9, -3, 7, 6), 3, 3)
                p.drawRoundedRect(QRectF(2, -3, 7, 6), 3, 3)
                p.drawLine(0, -6, 0, -4)
                p.drawLine(0, 4, 0, 6)
                p.restore()
        elif self.direction == "S":
            p.drawLine(7, 9, 19, 9)
            p.drawLine(11, 6, 15, 6)
            p.drawRoundedRect(QRectF(9, 9, 8, 11), 1, 1)
            p.drawLine(12, 12, 12, 17)
            p.drawLine(14, 12, 14, 17)
        else:
            p.drawEllipse(QRectF(6, 6, 5, 5))
            p.drawEllipse(QRectF(6, 15, 5, 5))
            p.drawLine(10, 10, 19, 18)
            p.drawLine(10, 16, 19, 7)


class _DismissRing(QObject):
    """Dismiss the ring on presses handled by other map overlays."""

    def __init__(self, overlays):
        super().__init__()
        self._overlays = weakref.ref(overlays)

    def eventFilter(self, _widget, event):
        if event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick):
            overlays = self._overlays()
            if overlays is not None and (session := overlays._sess) is not None:
                try:
                    session.hide_ring()
                except RuntimeError:
                    pass
        return False


class _RearmFilter(QObject):
    """Coming back to the panel (mouse in, click, focus) or to the QGIS window puts the review tool back on the
    canvas, the way the draw screen does for its rectangle tool.  The filter sits on the screen and the panel only (the
    plugin's own widgets); the QGIS window coming back to the front is QGuiApplication's focusWindowChanged signal,
    not a filter on the main window."""

    def __init__(self, screen):
        super().__init__(screen)
        self._ref = weakref.ref(screen)

    def rearm(self, *, mouse_pressed: bool = False) -> None:
        scr = self._ref()
        if scr is None:
            return
        try:
            s = scr.sess
            if s is not None and not s.closed and scr.ctx.current_board == "RV-Keep":
                if mouse_pressed:
                    s.hide_ring()
                if s.rearm():
                    scr._sync_tool_hint()
        except RuntimeError:
            pass

    def window_focused(self, win) -> None:
        scr = self._ref()
        if scr is None or win is None:
            return
        try:
            main = scr.ctx.iface.mainWindow()
            if main is not None and win is main.windowHandle():
                self.rearm()
        except (RuntimeError, AttributeError):
            pass

    def eventFilter(self, o, ev):
        kind = ev.type()
        if kind in (QEvent.Type.Enter, QEvent.Type.MouseButtonPress, QEvent.Type.FocusIn):
            self.rearm(mouse_pressed=kind == QEvent.Type.MouseButtonPress)
        return False


REARM_MARK = "_trb_rearm"


def _remove_filters(refs, flt) -> None:
    for r in refs:
        w = r()
        if w is not None:
            try:
                w.removeEventFilter(flt)
                w.setProperty(REARM_MARK, None)
            except RuntimeError:
                pass
    slot = getattr(flt, "window_focused", None)
    app = QGuiApplication.instance()
    if slot is not None and app is not None:
        try:
            app.focusWindowChanged.disconnect(slot)
        except (RuntimeError, TypeError):
            pass


class _Legend(QFrame):
    """Show the line-class legend as an overlay on the map."""

    def __init__(self, canvas):
        super().__init__(canvas)
        self.setObjectName("mapLegend")
        self.setStyleSheet(f"QFrame#mapLegend{{background:rgba(7,8,14,0.82);border:1px solid {theme.HAIRLINE};"
                           f"border-radius:8px;}}")
        self._lay = vbox(self, margins=(12, 8, 12, 8), spacing=4)
        self.hide()

    def set_rows(self, rows) -> None:
        """rows: (icon file name, text) with the swatch width optional as a third item."""
        while self._lay.count():
            it = self._lay.takeAt(0)
            if it.widget() is not None:
                _delete_now(it.widget())
        for row in rows:
            name, text = row[0], row[1]
            w = row[2] if len(row) > 2 else None
            r = QWidget()
            hl = hbox(r, spacing=8)
            sw = QLabel()
            sw.setPixmap(icons.pixmap(name, 14 if w is None else 8, "#aaa4b5", None, width=w))
            sw.setFixedSize(w or 14, 14 if w is None else 8)
            tx = label(text, mono=True, wrap=False)
            tx.setStyleSheet(f"color:{theme.TEXT_2};font-family:{MONO};font-size:10px;")
            track(tx, 0.8, caps=True)
            hl.addWidget(sw)
            hl.addWidget(tx)
            r.setFixedHeight(18)
            self._lay.addWidget(r)
        self._lay.invalidate()
        self._lay.activate()
        self.resize(self.sizeHint())


UNDO_KEY = "⌘Z" if sys.platform == "darwin" else "Ctrl+Z"
DELETE_KEY = "⌫" if sys.platform == "darwin" else "Del"


def _fmt_len(m: float) -> str:
    return f"{m:.0f} m" if m < 1000 else f"{m / 1000.0:.2f} km"


class MapOverlays:
    """Manage map overlays for review controls, area, line classes and status."""

    def __init__(self, canvas, iface=None):
        self.canvas = canvas
        vp = canvas.viewport() if callable(getattr(canvas, "viewport", None)) else None
        self.host = vp if vp is not None else canvas
        self.iface = iface
        self._dead = False
        self._sess: Optional[ReviewSession] = None
        self.pill = self._mk("mapPill")
        self.chip = self._mk("mapChip")
        self.chip.setTextFormat(Qt.TextFormat.PlainText)
        self.legend = _own_mouse(_Legend(self.host))
        self.tag = self._mk("mapTag")
        self.tag.setStyleSheet(f"background:rgba(7,8,14,0.82);color:{theme.WARNING};border:1px solid {theme.WARNING};"
                               f"border-radius:2px;font-family:{MONO};font-size:10px;padding:3px 8px;")
        self._tag_pt = None
        self.callout: Optional[QWidget] = None
        self.line_tag = self._mk("mapLineTag")
        self.line_tag.setStyleSheet(f"background:rgba(7,8,14,0.82);color:{theme.ACCENT};border-radius:2px;"
                                    f"border:1px solid rgba(200,173,255,0.45);font-family:{MONO};font-size:10px;"
                                    f"padding:4px 10px;")
        self.delete_chip = self._mk_delete_chip()
        self.ring_buttons = {direction: self._mk_ring_button(direction) for direction in "NESW"}
        self.toast = self._mk_toast()
        self._dismiss_ring = _DismissRing(self)
        for w in (self.pill, self.chip, self.legend, self.tag, self.line_tag, self.delete_chip, self.toast,
                  self.toast_undo):
            w.installEventFilter(self._dismiss_ring)
        try:
            QWidget.setTabOrder(canvas, self.delete_chip)
            previous = self.delete_chip
            for b in self.ring_buttons.values():
                QWidget.setTabOrder(previous, b)
                previous = b
            QWidget.setTabOrder(previous, self.toast_undo)
        except (RuntimeError, TypeError):
            pass
        self._toast_timer = QTimer()
        self._toast_timer.setSingleShot(True)
        self._toast_timer.setInterval(7000)
        self._toast_timer.timeout.connect(self.hide_toast)
        self._refusal_timer = QTimer()
        self._refusal_timer.setSingleShot(True)
        self._refusal_timer.setInterval(2500)
        self._refusal_timer.timeout.connect(self._sync_selection)
        self._hooks = []
        self._hook(canvas.extentsChanged, self.place)
        self._bar = MessageBarHook(self._on_message_bar, iface)

    def _hook(self, signal, slot) -> None:
        try:
            signal.connect(slot)
            self._hooks.append((signal, slot))
        except Exception:  # nosec B110
            pass

    def _on_message_bar(self) -> None:
        if not self._dead:
            self.place()

    def _mk(self, name: str) -> QLabel:
        lb = _own_mouse(QLabel(self.host))
        lb.setObjectName(name)
        lb.setTextFormat(Qt.TextFormat.RichText)
        lb.setStyleSheet(f"background:rgba(7,8,14,0.82);color:{theme.TEXT};border:1px solid {theme.BORDER_STRONG};"
                         f"font-family:{MONO};font-size:10px;letter-spacing:1px;padding:4px 10px;")
        lb.hide()
        return caps(lb)

    def _mk_delete_chip(self) -> QPushButton:
        """Create the map button and shortcut label for deleting a line."""
        b = _own_mouse(QPushButton("Delete line", self.host))
        b.setObjectName("deleteLineChip")
        set_tip(b, "Delete the whole line. Undo brings it back.")
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        b.setFixedHeight(34)
        b.setStyleSheet("QPushButton{background:rgba(7,8,14,0.9);color:#f87171;border:1px solid rgba(239,68,68,0.4);"
                        "border-radius:17px;font-size:13px;font-weight:500;text-align:left;"
                        "padding:0 8px 0 35px;}")
        lay = hbox(b, margins=(12, 0, 8, 0), spacing=8)
        lay.addWidget(_icon_label("trash", 15, "#f87171", 1.6))
        lay.addStretch(1)
        key = kbd(DELETE_KEY)
        lay.addWidget(key)
        from qgis.PyQt.QtGui import QFont, QFontMetrics

        f = QFont(b.font())
        f.setPixelSize(13)
        f.setWeight(QFont.Weight.Medium)
        b.setFont(f)
        metrics = QFontMetrics(f)
        text_w = max(metrics.horizontalAdvance(text) for text in ("Delete line", "Delete segment"))
        b.setFixedWidth(35 + text_w + 14 + max(key.sizeHint().width(), 38) + 8)
        b.clicked.connect(self._on_delete_clicked)
        b.hide()
        return b

    def _mk_ring_button(self, direction) -> QPushButton:
        b = _own_mouse(_RingButton(self, direction))
        b.clicked.connect(lambda: self._on_ring_clicked(direction))
        b.hide()
        return b

    def _ring_hover(self, direction, showing) -> None:
        s = self._sess
        if s is None or s.ring_kind is None:
            return
        label, key, reason = s.ring_slot(direction)
        text = reason or f"{label} · {key}"
        if showing:
            s.ring_hint = text
        elif s.ring_hint == text:
            s.ring_hint = ""
        s.vertex_state_changed.emit()

    def _mk_toast(self) -> QFrame:
        t = _own_mouse(QFrame(self.host))
        t.setObjectName("deleteToast")
        t.setStyleSheet(f"QFrame#deleteToast{{background:rgba(7,8,14,0.82);border:1px solid rgba(247,245,251,0.18);"
                        f"border-radius:16px;}}")
        lay = hbox(t, margins=(14, 6, 8, 6), spacing=12)
        self.toast_text = QLabel("1 line deleted")
        self.toast_text.setObjectName("toastText")
        self.toast_text.setStyleSheet(f"font-family:{MONO};font-size:11px;color:{theme.TEXT};background:transparent;"
                                      f"border:none;")
        track(self.toast_text, 0.9, caps=True)
        self.toast_undo = QPushButton("Undo")
        self.toast_undo.setObjectName("toastUndo")
        self.toast_undo.setAccessibleName("Undo delete")
        self.toast_undo.setAccessibleDescription("Bring back the line just deleted")
        self.toast_undo.setCursor(Qt.CursorShape.PointingHandCursor)
        self.toast_undo.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.toast_undo.setStyleSheet(f"QPushButton{{background:transparent;border:none;padding:0;color:{theme.ACCENT};"
                                      f"font-family:{MONO};font-size:11px;text-decoration:underline;}}")
        track(self.toast_undo, 0.9, caps=True)
        self.toast_undo.clicked.connect(self._on_undo_clicked)
        lay.addWidget(self.toast_text)
        lay.addWidget(self.toast_undo)
        lay.addWidget(kbd(UNDO_KEY))
        t.hide()
        return t

    def bind(self, sess: ReviewSession) -> None:
        self.unbind()
        self._sess = sess
        for sig, slot in ((sess.selection_changed, self._on_selection), (sess.line_deleted, self._on_deleted),
                          (sess.line_restored, self._on_restored), (sess.closing, self._on_closing),
                          (sess.changed, self._on_session_changed), (sess.vertex_refused, self._on_vertex_refused),
                          (sess.vertex_state_changed, self._sync_selection)):
            try:
                sig.connect(slot)
            except RuntimeError:
                pass
        if sess.tool is not None:
            sess.tool.drawing_changed.connect(self._sync_selection)
        self._sync_selection()

    def unbind(self) -> None:
        s, self._sess = self._sess, None
        if s is None:
            return
        for sig, slot in ((s.selection_changed, self._on_selection), (s.line_deleted, self._on_deleted),
                          (s.line_restored, self._on_restored), (s.closing, self._on_closing),
                          (s.changed, self._on_session_changed), (s.vertex_refused, self._on_vertex_refused),
                          (s.vertex_state_changed, self._sync_selection)):
            try:
                sig.disconnect(slot)
            except (RuntimeError, TypeError):
                pass
        if s.tool is not None:
            try:
                s.tool.drawing_changed.disconnect(self._sync_selection)
            except (RuntimeError, TypeError):
                pass
        self._refusal_timer.stop()
        self._hide_selection()
        self.hide_toast()

    def _on_closing(self) -> None:
        self.unbind()

    def _on_session_changed(self) -> None:
        if self._sess is not None and self._sess.layer.undoStack().undoText() != DELETE_LINE_COMMAND:
            self.hide_toast()
        self._sync_selection()

    def _on_selection(self, _lid: int) -> None:
        self._refusal_timer.stop()
        self._sync_selection()

    def _on_vertex_refused(self) -> None:
        self._refusal_timer.start()
        self._sync_selection()

    def _sync_selection(self) -> None:
        if self._dead:
            return
        s = self._sess
        ln = s.selected_line() if s is not None else None
        drawing = s is not None and s.tool is not None and s.tool.drawing
        if ln is None or drawing:
            self._hide_selection()
            if self._refusal_timer.isActive():
                self.line_tag.setText("Points stay inside your area")
                self.line_tag.show()
                self.line_tag.raise_()
            self.place()
            return
        segment = s.selected_segment()
        if self._refusal_timer.isActive():
            text = "Points stay inside your area"
        elif s.ring_hint:
            text = s.ring_hint
        elif (junction_count := s.junction_count()) > 1:
            text = f"Junction · {_plural(junction_count, 'line', 'lines')}"
        else:
            class_name = theme.CLASS_NAMES.get(ln["class_id"], "Line")
            if segment is None:
                text = f"{class_name} · {_fmt_len(ln['length_m'])}"
            else:
                length = s.px_len_m(s.to_px(segment.asPolyline()))
                text = f"{class_name} · segment · {_fmt_len(length)}"
        self.line_tag.setText(text)
        self.line_tag.show()
        self.delete_chip.setText("Delete segment" if segment is not None else "Delete line")
        set_tip(self.delete_chip, "Delete the selected segment. Undo brings it back." if segment is not None
                else "Delete the whole line. Undo brings it back.")
        self.delete_chip.setVisible(s.can_delete_selected_line())
        self.line_tag.raise_()
        self.delete_chip.raise_()
        self.place()

    def _hide_selection(self) -> None:
        self._focus_back_to_map(self.delete_chip)
        for b in self.ring_buttons.values():
            self._focus_back_to_map(b)
        for w in (self.line_tag, self.delete_chip, *self.ring_buttons.values()):
            try:
                w.hide()
            except RuntimeError:
                pass

    def _focus_back_to_map(self, w) -> None:
        """A keyboard user on a map control (it has the focus: only Tab gives it) goes back to the map when the
        control goes away, where Delete and Ctrl+Z work, not wherever Qt's focus chain leads next."""
        try:
            fw = w.window().focusWidget()
            if fw is not None and (fw is w or w.isAncestorOf(fw)):
                self.canvas.setFocus()
        except RuntimeError:
            pass

    def _on_deleted(self, _lid: int) -> None:
        if self._dead:
            return
        self.toast_text.setText("1 line deleted")
        self.toast.adjustSize()
        self.toast.show()
        self.toast.raise_()
        self._toast_timer.start()
        self.place()

    def _on_restored(self) -> None:
        self.hide_toast()

    def hide_toast(self) -> None:
        if self._dead:
            return
        self._toast_timer.stop()
        self._focus_back_to_map(self.toast)
        try:
            self.toast.hide()
        except RuntimeError:
            pass

    def _on_delete_clicked(self) -> None:
        if self._sess is not None:
            self._sess.handle_action("delete")

    def _on_ring_clicked(self, direction) -> None:
        if self._sess is not None:
            self._sess.activate_ring(direction)

    def _on_undo_clicked(self) -> None:
        if self._sess is not None:
            self._sess.handle_action("undo")

    def set(self, pill: str = "", chip: str = "", legend: List[tuple] = ()) -> None:
        self.tag.hide()
        self._tag_pt = None
        for lb, text in ((self.pill, pill), (self.chip, chip)):
            lb.setVisible(bool(text))
            lb.setText(text)
        if legend:
            self.legend.set_rows(legend)
            self.legend.show()
        else:
            self.legend.hide()
        self.pill.setStyleSheet(self.pill.styleSheet().replace("border-radius:0px;", "") +
                                "border-radius:12px;font-size:11px;")
        self.place()
        QTimer.singleShot(0, self._place_later)

    def _place_later(self) -> None:
        if self._dead:
            return
        try:
            self.legend.resize(self.legend.sizeHint())
            self.place()
        except RuntimeError:
            pass

    def set_tag(self, text: str, map_pt=None) -> None:
        self._tag_pt = map_pt
        self.tag.setVisible(bool(text) and map_pt is not None)
        self.tag.setText(text.upper() if text else "")
        self.place()

    def set_callout(self, w: Optional[QWidget]) -> None:
        if self.callout is not None:
            _delete_now(self.callout)
        self.callout = w
        if w is not None:
            w.setParent(self.host)
            _own_mouse(w)
            for child in (w, *w.findChildren(QWidget)):
                child.installEventFilter(self._dismiss_ring)
            w.show()
        self.place()

    def place(self) -> None:
        if self._dead:
            return
        try:
            self._place()
        except RuntimeError:
            pass

    def _move(self, w, x, y) -> None:
        """Put ``w`` at (x, y), given in the canvas's coordinates, on the canvas's viewport (the overlays'
        parent)."""
        if self.host is not self.canvas:
            o = self.host.pos()
            x, y = x - o.x(), y - o.y()
        w.move(int(x), int(y))

    def _place(self) -> None:
        cw, ch = self.canvas.width(), self.canvas.height()
        mv = self._move
        for w in (self.pill, self.chip):
            w.adjustSize()
        self.legend.resize(self.legend.sizeHint())
        top = 16 + message_bar_inset(self.canvas)
        mv(self.pill, max(0, (cw - self.pill.width()) // 2), top)
        mv(self.chip, 16, top)
        mv(self.legend, 16, max(0, ch - self.legend.height() - 16))
        if self._tag_pt is not None and self.tag.isVisibleTo(self.canvas):
            self.tag.adjustSize()
            pt = self.canvas.getCoordinateTransform().transform(self._tag_pt)
            mv(self.tag, int(pt.x()), max(0, int(pt.y()) - self.tag.height()))
        if self.callout is not None:
            mv(self.callout, max(0, cw - self.callout.width() - 16), max(0, ch - self.callout.height() - 16))
        s = self._sess
        sel = s.selected_id() if s is not None else None
        if self.line_tag.isVisibleTo(self.canvas):
            self.line_tag.adjustSize()
            if sel is None or (s.tool is not None and s.tool.drawing):
                mv(self.line_tag, 16, top + self.chip.height() + 8)
            elif (a := s.line_anchor_canvas_px(sel)) is not None:
                bw = max(self.delete_chip.width(), self.line_tag.width())
                bh = self.delete_chip.height() if self.delete_chip.isVisibleTo(self.canvas) else 0
                x = min(max(8, a[0]), max(8, cw - bw - 8))
                y = a[1] - 12 - bh
                ty = y - 4 - self.line_tag.height()
                if ty < 8:
                    y = a[1] + 14
                    ty = y + bh + 4
                mv(self.delete_chip, x, y)
                mv(self.line_tag, x, ty)
        a = s.ring_anchor_canvas_px() if sel is not None else None
        if a is not None:
            offset = self.host.pos() if self.host is not self.canvas else None
            left, top_edge = (offset.x(), offset.y()) if offset is not None else (0, 0)
            cx = min(max(left + 47, a[0]), left + self.host.width() - 47)
            cy = min(max(top_edge + 47, a[1]), top_edge + self.host.height() - 47)
            offsets = ((0, -34), (34, 0), (0, 34), (-34, 0))
            if any(math.hypot(cx + dx - a[0], cy + dy - a[1]) < 21 for dx, dy in offsets):
                for sx, sy in ((0, 26), (0, -26), (26, 0), (-26, 0)):
                    x, y = cx + sx, cy + sy
                    if (left + 47 <= x <= left + self.host.width() - 47
                            and top_edge + 47 <= y <= top_edge + self.host.height() - 47
                            and all(math.hypot(x + dx - a[0], y + dy - a[1]) >= 21 for dx, dy in offsets)):
                        cx, cy = x, y
                        break
            for direction, (dx, dy) in zip("NESW", offsets):
                button = self.ring_buttons[direction]
                button.set_slot(*s.ring_slot(direction))
                mv(button, cx + dx - 13, cy + dy - 13)
                button.show()
                button.raise_()
            tag_height = self.line_tag.height()
            bh = self.delete_chip.height() if self.delete_chip.isVisibleTo(self.canvas) else 0
            y = cy - 55 - tag_height - bh - 4
            if y < 8:
                y = cy + 55
            x = min(max(8, cx - 47), max(8, cw - max(self.line_tag.width(), self.delete_chip.width()) - 8))
            mv(self.line_tag, x, y)
            mv(self.delete_chip, x, y + tag_height + 4)
        else:
            for button in self.ring_buttons.values():
                if not button.isHidden():
                    self._focus_back_to_map(button)
                    button.hide()
        if self.toast.isVisibleTo(self.canvas):
            self.toast.adjustSize()
            mv(self.toast, max(0, (cw - self.toast.width()) // 2), max(0, ch - self.toast.height() - 16))

    def clear(self) -> None:
        for w in (self.pill, self.chip, self.legend, self.tag):
            w.hide()
        self._tag_pt = None
        self.set_callout(None)
        self.unbind()

    def delete(self) -> None:
        """Take every widget and every hook back out (idempotent)."""
        if self._dead:
            return
        self.clear()
        self._dead = True
        self._toast_timer.stop()
        self._bar.dispose()
        for sig, slot in self._hooks:
            try:
                sig.disconnect(slot)
            except (RuntimeError, TypeError):
                pass
        self._hooks = []
        for w in (self.pill, self.chip, self.legend, self.tag, self.line_tag, self.delete_chip, *self.ring_buttons.values(),
                  self.toast):
            _delete_now(w)


class _StepBadge(QWidget):
    """The 20 px step circle: solid lavender with a dark number (current), outlined green tick (done), outlined
    grey number (to do), as in the design's CSS."""

    def __init__(self, n: int, state: str):
        super().__init__()
        self.n, self.state = n, state
        self.setFixedSize(20, 20)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def paintEvent(self, _e):
        from qgis.PyQt.QtGui import QFont

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(0.5, 0.5, 19, 19)
        if self.state == "current":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(theme.ACCENT))
            p.drawEllipse(QRectF(0, 0, 20, 20))
            col = QColor("#160d24")
        else:
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(112, 223, 173, 115) if self.state == "done" else QColor(247, 245, 251, 77), 1))
            p.drawEllipse(r)
            col = QColor(theme.TEXT_2)
        if self.state == "done":
            p.drawPixmap(4, 4, icons.pixmap("check-tight", 11, theme.SUCCESS, 2.6))
            return
        f = QFont("IBM Plex Mono")
        f.setPixelSize(11)
        f.setWeight(QFont.Weight.Medium if self.state == "current" else QFont.Weight.Normal)
        p.setFont(f)
        p.setPen(col)
        p.drawText(QRectF(0, 0, 20, 20), int(Qt.AlignmentFlag.AlignCenter), str(self.n))


class StepNav(QWidget):
    """Keep / Export ladder: 40 px pills, radius 10, 20 px badge + 13 / 500 label."""

    def __init__(self, ctx, current: str):
        super().__init__()
        self.setObjectName("stepNav")
        lay = hbox(self, spacing=6)
        order = ["keep", "export"]
        names = {"keep": ("Keep", "RV-Keep", "stepKeep"), "export": ("Export", "RV-Export", "stepExport")}
        idx = order.index(current)
        for i, k in enumerate(order):
            text, board, name = names[k]
            state = "done" if i < idx else ("current" if i == idx else "todo")
            b = QPushButton(text)
            b.setObjectName(name)
            b.setAccessibleName(f"{text} step")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setFixedHeight(40)
            b.setProperty("stepState", state)
            if state == "done":
                set_tip(b, "Done. Open this step again.")
            else:
                b.setAccessibleDescription("Current step" if state == "current" else "")
            hb = hbox(b, margins=(10, 0, 0, 0), spacing=0)
            hb.addWidget(_StepBadge(i + 1, state), 0, Qt.AlignmentFlag.AlignVCenter)
            hb.addStretch(1)
            if state == "current":
                look = f"border:1px solid rgba(200,173,255,0.45);background:rgba(139,92,246,0.12);color:{theme.TEXT};"
            else:
                look = f"border:1px solid {theme.HAIRLINE};background:rgba(247,245,251,0.03);color:{theme.TEXT_2};"
            b.setStyleSheet(f"QPushButton{{{look}border-radius:10px;min-height:38px;font-size:13px;font-weight:500;"
                            f"padding:0 8px 0 38px;text-align:left;}}")
            b.clicked.connect(lambda _=False, bd=board: ctx.go(bd))
            lay.addWidget(b, 1)


_CONTROLS_QSS = f"""
QCheckBox, QLineEdit, QComboBox, QPushButton, QLabel {{ font-size: 13px; }}
QLabel[mono="true"] {{ font-size: 10px; }}
QComboBox::drop-down {{ border: none; width: 26px; }}
QComboBox::down-arrow {{ image: url({icons.png_url("chevron-down", 14, theme.TEXT, 1.8)}); width: 14px; height: 14px; }}
QCheckBox {{ spacing: 0; }}
QCheckBox::indicator {{ width: 16px; height: 16px; border: 1px solid rgba(247,245,251,0.5); border-radius: 3px;
    background: #f7f5fb; }}
QCheckBox::indicator:checked {{ background: {theme.ACCENT}; border-color: {theme.ACCENT}; image: url({icons.checkmark_url()}); }}
QCheckBox[reviewMark="true"]::indicator:checked {{ image: none; }}
"""


class _ReviewCheckBox(QCheckBox):
    """Draw the review checkbox's checked state with the bundled close icon."""

    def __init__(self, text: str = ""):
        super().__init__(text)
        self.setProperty("reviewMark", True)
        self._mark = icons.icon("close", 16, "#160d24", 3)

    def hitButton(self, pos):
        return self.rect().contains(pos)

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.isChecked():
            option = QStyleOptionButton()
            self.initStyleOption(option)
            indicator = self.style().subElementRect(QStyle.SubElement.SE_CheckBoxIndicator, option, self)
            painter = QPainter(self)
            self._mark.paint(painter, indicator)
            painter.end()


class ReviewScreen(Screen):
    """Scrollable body + pinned footer.  Subclasses fill ``self.body`` and ``self.footer``."""

    step = "keep"
    overlays_wanted = True

    def __init__(self, ctx, parent=None):
        super().__init__(ctx, parent)
        self._overlay: Optional[MapOverlays] = None
        root = vbox(self, spacing=0)
        sc = FitScrollArea()
        sc.setWidgetResizable(True)
        sc.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        inner = QWidget()
        inner.setObjectName("reviewBody")
        sc.setStyleSheet(f"QScrollArea{{background:{theme.BG_COVER};border:none;}}"
                         f"QWidget#reviewBody{{background:{theme.BG_COVER};}}" + _CONTROLS_QSS + SCROLLBAR_QSS)
        self.body = vbox(inner, margins=(14, 14, 14, 8), spacing=10)
        sc.setWidget(inner)
        sc.viewport().setObjectName("reviewViewport")
        sc.viewport().setStyleSheet(f"QWidget#reviewViewport{{background:{theme.BG_COVER};}}")
        root.addWidget(sc, 1)
        foot = QWidget()
        foot.setObjectName("reviewFooter")
        foot.setStyleSheet(f"QWidget#reviewFooter{{background:{theme.BG_COVER};}}")
        self.footer_column = vbox(foot, margins=(14, 4, 14, 16), spacing=8)
        self.footer = hbox(spacing=8)
        self.footer_column.addLayout(self.footer)
        root.addWidget(foot)
        self.steps_holder = vbox(spacing=0)
        self.nav: Optional[StepNav] = None

    def add_nav(self) -> None:
        if self.nav is not None:
            self.nav.deleteLater()
        self.nav = StepNav(self.ctx, self.step)
        self.body.insertWidget(0, self.nav)

    @property
    def sess(self) -> Optional[ReviewSession]:
        return _session(self.ctx)

    def overlays(self) -> MapOverlays:
        cv = self.ctx.iface.mapCanvas()
        ov = getattr(self.ctx, "_review_overlays", None)
        if ov is None or ov.canvas is not cv:
            if ov is not None:
                ov.delete()
            ov = MapOverlays(cv, self.ctx.iface)
            self.ctx._review_overlays = ov
        return ov

    def before_close(self) -> bool:
        """Close x on any review step: ask RV-Exit when lines exist, else drop the review and close."""
        s = self.sess
        if s is not None and s.edit_mode:
            if s.has_unsaved_edits():
                ask_edit_exit(self.ctx, self.ctx.panel.close_panel)
                return False
            _finish_edit_exit(self.ctx)
            return True
        if s is None or not s.has_lines():
            self.drop_review()
            return True
        self.ctx.go("RV-Exit")
        return False

    def drop_review(self) -> None:
        teardown(self.ctx)

    def on_hide(self) -> None:
        pass

    def exit_to_dialog(self) -> None:
        self.ctx.go("RV-Exit")


def caps(w: QLabel) -> QLabel:
    """Render in capitals like the design's CSS text-transform, keeping the real copy in the widget."""
    from qgis.PyQt.QtGui import QFont
    f = w.font()
    f.setCapitalization(QFont.Capitalization.AllUppercase)
    w.setFont(f)
    return w


def _card_title(text: str, name: str = "") -> SectionHeading:
    h = SectionHeading(text)
    h.text.setText(text)
    caps(h.text)
    if name:
        h.setObjectName(name)
    return h


class _ReviewHelpButton(QPushButton):
    def __init__(self, title: str, name: str, text: str):
        super().__init__()
        self.setObjectName(name)
        self.setAccessibleName(f"About {title.lower()}")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setIcon(QIcon(icons.pixmap("info-circle", 16, theme.TEXT_2, recolor=True)))
        self.setIconSize(QSize(16, 16))
        self.setFixedSize(24, 24)
        self.setStyleSheet(
            "QPushButton{background:transparent;border:1px solid transparent;border-radius:6px;padding:0;}"
            f"QPushButton:hover,QPushButton:focus{{border-color:{theme.ACCENT};}}"
        )
        set_tip(self, text)
        self.clicked.connect(self._show_tip)

    def _show_tip(self) -> None:
        if self.hasFocus():
            QToolTip.showText(self.mapToGlobal(self.rect().bottomRight()), self.toolTip(), self)

    def focusInEvent(self, event):
        super().focusInEvent(event)
        QTimer.singleShot(0, self._show_tip)

    def focusOutEvent(self, event):
        QToolTip.hideText()
        super().focusOutEvent(event)


def _review_help_heading(title: str, name: str, text: str) -> QHBoxLayout:
    row = hbox(spacing=6)
    row.addWidget(_card_title(title, name + "Heading"), 1)
    row.addWidget(_ReviewHelpButton(title, name + "Info", text))
    return row


class LengthByClass(QFrame):
    """The "Length by class · km" card: one row per line type that has lines, a bar and the km.  Used on RV-Export
    and RV-Recap."""

    def __init__(self, name: str = "lengthCard"):
        super().__init__()
        self.setProperty("card", True)
        self.setObjectName(name)
        self._lay = vbox(self, margins=(14, 14, 14, 14), spacing=6)
        self._lay.addWidget(_card_title("Length by class · km"))
        self._rows = QWidget()
        self._rows_lay = vbox(self._rows, spacing=6)
        self._lay.addWidget(self._rows)

    def set_values(self, by_km: Dict[int, float]) -> None:
        while self._rows_lay.count():
            it = self._rows_lay.takeAt(0)
            if it.widget() is not None:
                _delete_now(it.widget())
        shown = [(cid, colour, name) for cid, _k, name, colour in theme.CLASSES if by_km.get(cid, 0.0) > 0]
        mx = max([by_km[c] for c, _c, _n in shown] + [0.0]) or 1.0
        for cid, colour, name in shown:
            v = float(by_km[cid])
            r = QWidget()
            r.setObjectName(f"lenRow_{cid}")
            r.setFixedHeight(24)
            rl = hbox(r, spacing=0)
            rl.addWidget(class_swatch(cid, 10, 3))
            rl.addSpacing(8 - Swatch.PAD)
            nm = label(name, wrap=False)
            nm.setStyleSheet("font-size:12px;")
            nm.setFixedWidth(84)
            rl.addWidget(nm)
            rl.addSpacing(8)
            bar = Meter(4)
            bar.setObjectName(f"lenBar_{cid}")
            bar.set_segments([(v / mx, colour)])
            rl.addWidget(bar, 1)
            rl.addSpacing(8)
            km = label(_fmt_km(v), wrap=False, name=f"lenKm_{cid}")
            km.setFixedWidth(52)
            km.setAlignment(Qt.AlignmentFlag.AlignRight)
            km.setStyleSheet(f"font-family:{MONO};font-size:12px;")
            rl.addWidget(km)
            self._rows_lay.addWidget(r)


@registry.screen("RV-Keep")
class RvKeep(ReviewScreen):
    step = "keep"

    def __init__(self, ctx):
        super().__init__(ctx)
        self.add_nav()
        self.edit_heading = label(h2=True, name="editLayerHeading")
        self.edit_heading.setTextFormat(Qt.TextFormat.PlainText)
        self.edit_heading.hide()
        self.body.addWidget(self.edit_heading)
        display = card(name="mapDisplayCard")
        display_col = vbox(display, margins=(14, 12, 14, 12), spacing=8)
        display_header = hbox(spacing=8)
        display_header.addWidget(_card_title("Map display", "mapDisplayHeading"), 1)
        self.summary_tiles = label("", muted=True, name="summaryTiles", wrap=False)
        display_header.addWidget(self.summary_tiles)
        display_col.addLayout(display_header)
        self.summary_note = label("", warn=True, name="summaryNote")
        self.summary_note.hide()
        display_col.addWidget(self.summary_note)

        display_row = hbox(spacing=16)
        self.vertices_check = _ReviewCheckBox("Show vertices")
        self.vertices_check.setObjectName("showVerticesCheck")
        set_tip(self.vertices_check, "Show the vertices of visible lines.")
        self.tile_grid_check = _ReviewCheckBox("Show tile grid")
        self.tile_grid_check.setObjectName("showTileGridCheck")
        set_tip(self.tile_grid_check, "Show the tile boundaries for this run.")
        for check in (self.vertices_check, self.tile_grid_check):
            check.setStyleSheet("QCheckBox{spacing:8px;}")
            check.setMinimumHeight(30)
            display_row.addWidget(check)
        display_row.addStretch(1)
        display_col.addLayout(display_row)
        self.vertices_check.toggled.connect(self._toggle_vertices)
        self.tile_grid_check.toggled.connect(self._toggle_tile_grid)
        display_col.addWidget(hairline())
        display_col.addWidget(label("Lines to keep", muted=True, wrap=False))
        class_grid = QGridLayout()
        class_grid.setHorizontalSpacing(10)
        class_grid.setVerticalSpacing(2)
        class_grid.setColumnStretch(0, 1)
        class_grid.setColumnStretch(1, 1)
        self.class_checks: Dict[int, QCheckBox] = {}
        self.class_labels: Dict[int, QLabel] = {}
        self.class_fx: Dict[int, QGraphicsOpacityEffect] = {}
        for index, (cid, _k, name, _colour) in enumerate(theme.CLASSES):
            r = QWidget()
            r.setObjectName(f"classRow_{cid}")
            cb = _ReviewCheckBox()
            cb.setObjectName(f"classCheck_{cid}")
            cb.setAccessibleName(f"Keep {name} lines")
            cb.setChecked(cid not in DEFAULT_OFF)
            cb.setMinimumHeight(30)
            cb.setCursor(Qt.CursorShape.PointingHandCursor)
            cb.setStyleSheet(
                "QCheckBox{border:1px solid transparent;border-radius:6px;padding:0 4px;}"
                f"QCheckBox:hover{{background:{theme.ACCENT_BG};}}"
                f"QCheckBox:focus{{border-color:{theme.ACCENT};}}"
            )
            cb.toggled.connect(lambda on, c_=cid: self._class_toggled(c_, on))
            hbox(r, spacing=0).addWidget(cb)
            contents = hbox(cb, margins=(32, 0, 6, 0), spacing=9 - Swatch.PAD)
            sw = class_swatch(cid, 18, 3)
            nm = label(name, wrap=False, name=f"className_{cid}")
            for child in (sw, nm):
                child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
                contents.addWidget(child)
            contents.addStretch(1)
            eff = QGraphicsOpacityEffect(sw)
            sw.setGraphicsEffect(eff)
            self.class_fx[cid] = eff
            row, column = divmod(index, 2)
            class_grid.addWidget(r, row, column)
            self.class_checks[cid], self.class_labels[cid] = cb, nm
        display_col.addLayout(class_grid)
        self.body.addWidget(display)

        self.cleanup_card = card(name="boundaryCleanupCard")
        col = vbox(self.cleanup_card, margins=(14, 14, 14, 14), spacing=14)
        col.addLayout(_review_help_heading(
            "Boundary stitching", "boundaryStitching",
            "Joins line ends that meet across a tile edge.\n"
            "Export keeps the joins you apply.",
        ))
        budget = hbox(spacing=6)
        budget.addWidget(label("Stitching gap", wrap=False, name="cleanupGapCaption"))
        budget.addSpacing(2)
        self._cleanup_gap_m: Optional[float] = None
        self.cleanup_gap = QDoubleSpinBox()
        self.cleanup_gap.setObjectName("cleanupGapSpin")
        self.cleanup_gap.setAccessibleName("Maximum gap in metres")
        self.cleanup_gap.setRange(0.01, GAP_MAX_M)
        self.cleanup_gap.setDecimals(2)
        self.cleanup_gap.setSingleStep(GAP_STEP_M)
        self.cleanup_gap.setButtonSymbols(QDoubleSpinBox.ButtonSymbols.NoButtons)
        self.cleanup_gap.setFixedSize(52, 34)
        self.cleanup_gap.setStyleSheet(
            f"QDoubleSpinBox{{background:{theme.BG_DIALOG};color:{theme.TEXT};"
            f"border:1px solid {theme.BORDER_STRONG};border-top-left-radius:6px;border-bottom-left-radius:6px;"
            f"border-right:none;padding:5px 4px 5px 7px;}}"
            f"QDoubleSpinBox:disabled{{color:{theme.TEXT_2};}}"
        )
        self.cleanup_gap.setKeyboardTracking(False)
        set_tip(self.cleanup_gap, "Default: 12 inference pixels, up to 4 m. Use the arrows to change it.")
        gap_input = hbox(spacing=0)
        gap_input.addWidget(self.cleanup_gap)
        arrows = vbox(spacing=0)
        down = icons.icon("chevron-down", 12, theme.TEXT)
        up = QIcon(down.pixmap(QSize(12, 12)).transformed(QTransform().rotate(180)))
        self.cleanup_gap_up = QPushButton()
        self.cleanup_gap_down = QPushButton()
        for control, name, icon, tip, corner, direction in (
            (self.cleanup_gap_up, "cleanupGapUp", up, "Widen the gap", "top", 1),
            (self.cleanup_gap_down, "cleanupGapDown", down, "Narrow the gap", "bottom", -1),
        ):
            control.setObjectName(name)
            control.setIcon(icon)
            control.setIconSize(QSize(12, 12))
            control.setFixedSize(22, 17)
            control.setAutoRepeat(True)
            control.setCursor(Qt.CursorShape.PointingHandCursor)
            control.setAccessibleName(tip)
            control.setStyleSheet(
                f"QPushButton{{background:{theme.BG_DIALOG};border:1px solid {theme.BORDER_STRONG};"
                f"border-{corner}-right-radius:6px;{'border-bottom:none;' if corner == 'top' else ''}}}"
                f"QPushButton:hover{{background:{theme.ACCENT_BG_STRONG};}}"
                f"QPushButton:disabled{{background:{theme.BG_DIALOG};}}"
            )
            set_tip(control, tip)
            control.clicked.connect(lambda _=False, d=direction: self._step_gap(d))
            arrows.addWidget(control)
        gap_input.addLayout(arrows)
        gap_input.addSpacing(5)
        gap_input.addWidget(label("m", muted=True, wrap=False, name="cleanupGapUnit"))
        budget.addLayout(gap_input)
        budget.addStretch(1)
        self.cleanup_undo = button("Undo", name="cleanupUndoButton")
        self.cleanup_undo.setAccessibleName("Undo stitching")
        self.cleanup_undo.setMinimumHeight(34)
        self.cleanup_undo.clicked.connect(self._undo)
        self.cleanup_undo.setEnabled(False)
        budget.addWidget(self.cleanup_undo)
        self.cleanup_apply = button("Stitch", name="cleanupApplyButton")
        self.cleanup_apply.setMinimumHeight(34)
        self.cleanup_apply.clicked.connect(self._apply_cleanup)
        budget.addWidget(self.cleanup_apply)
        col.addLayout(budget)
        views = hbox(spacing=0)
        self.cleanup_views = QButtonGroup(self)
        self.cleanup_original = QPushButton("Original")
        self.cleanup_stitched = QPushButton("Stitched")
        for control, name, corners, tip in (
            (self.cleanup_original, "cleanupOriginalButton", "left", "View the lines before stitching. Export keeps any joins you applied."),
            (self.cleanup_stitched, "cleanupStitchedButton", "right", "View the lines with the joins in place."),
        ):
            control.setObjectName(name)
            control.setCheckable(True)
            control.setCursor(Qt.CursorShape.PointingHandCursor)
            control.setMinimumHeight(32)
            control.setStyleSheet(
                f"QPushButton{{background:{theme.BG_DIALOG};color:{theme.TEXT_2};"
                f"border:1px solid {theme.BORDER_STRONG};border-top-{corners}-radius:8px;"
                f"border-bottom-{corners}-radius:8px;padding:4px 12px;}}"
                f"QPushButton:checked{{background:{theme.ACCENT_BG_STRONG};color:{theme.TEXT};"
                f"border-color:{theme.ACCENT};font-weight:600;}}"
                f"QPushButton:focus{{border-color:{theme.TEXT};}}"
            )
            set_tip(control, tip)
            self.cleanup_views.addButton(control)
            views.addWidget(control, 1)
        self.cleanup_stitched.setChecked(True)
        col.addLayout(views)
        self.cleanup_status = label("", muted=True, name="cleanupStatusLabel")
        col.addWidget(self.cleanup_status)
        self.cleanup_gap.valueChanged.connect(self._set_gap)
        self._gap_timer = QTimer(self)
        self._gap_timer.setSingleShot(True)
        self._gap_timer.setInterval(GAP_DEBOUNCE_MS)
        self._gap_timer.timeout.connect(self._refresh_cleanup)
        self.cleanup_stitched.toggled.connect(self._refresh_cleanup)
        self.body.addWidget(self.cleanup_card)
        c4 = card(name="removeCard")
        l4 = vbox(c4, margins=(14, 14, 14, 14), spacing=8)
        l4.addLayout(_review_help_heading(
            "Edit lines", "removeLines",
            "Click a line to select it. Drag a white point to move it; it snaps to nearby lines "
            "(hold Shift to place it freely). Press Delete to remove the line. Undo takes back the last edit. "
            "Right-click on the map also starts a line. "
            "Click a point or a segment of the selected line for its tools: draw from here, detach, "
            "delete, split, add a point.",
        ))
        self.kept_unclassified_note = label(muted=True, name="unclassifiedLinesNote")
        self.kept_unclassified_note.hide()
        l4.addWidget(self.kept_unclassified_note)
        draw_row = hbox(spacing=8)
        self.draw_btn = button("Draw line", name="drawLineButton", on_click=self._toggle_drawing)
        self.draw_btn.setMinimumHeight(34)
        draw_row.addWidget(self.draw_btn)
        self.draw_class_combo = QComboBox()
        self.draw_class_combo.setObjectName("drawClassCombo")
        name_combo(self.draw_class_combo, "Line class")
        self.draw_class_combo.setMinimumHeight(34)
        self.draw_class_combo.setIconSize(QSize(20, 10))
        self.draw_class_combo.setStyleSheet(
            f"QComboBox{{padding:0 8px; font-size:13px;}}"
            f"QComboBox:focus{{border-color:{theme.ACCENT};}}"
            f"QComboBox:disabled{{color:{theme.TEXT_2};}}"
        )
        style_combo_popup(self.draw_class_combo)
        self._draw_class_items = []
        for cid, _key, name, _colour in theme.CLASSES:
            swatch = class_swatch(cid)
            pixmap = QPixmap(swatch.size())
            pixmap.fill(Qt.GlobalColor.transparent)
            swatch.render(pixmap, flags=QWidget.RenderFlag.DrawChildren)
            self.draw_class_combo.addItem(QIcon(pixmap), name, cid)
            self._draw_class_items.append((QIcon(pixmap), name, cid))
        self.draw_class_combo.setCurrentIndex(self.draw_class_combo.findData(2))
        self.draw_class_combo.currentIndexChanged.connect(self._pick_draw_class)
        draw_row.addWidget(self.draw_class_combo, 1)
        self.draw_cancel = button("Cancel", link=True, name="cancelDrawButton", on_click=self._cancel_drawing)
        self.draw_cancel.hide()
        draw_row.addWidget(self.draw_cancel)
        l4.addLayout(draw_row)
        self.draw_extension_hint = label("", muted=True, name="drawExtensionHint")
        self.draw_extension_hint.hide()
        l4.addWidget(self.draw_extension_hint)
        self.draw_hint = label("Click to add points. Enter finishes, Backspace removes the last point, Esc cancels.",
                               muted=True, name="drawHint")
        self.draw_hint.hide()
        l4.addWidget(self.draw_hint)
        self.remove_hint = label("", muted=True, name="removeHint")
        self.remove_hint.hide()
        l4.addWidget(self.remove_hint)
        self.delete_row = QWidget()
        self.delete_row.setObjectName("deleteSelectedRow")
        dsr = hbox(self.delete_row, spacing=10)
        self.delete_btn = QPushButton("Delete selected line")
        self.delete_btn.setObjectName("deleteSelectedButton")
        self.delete_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        set_tip(self.delete_btn, "Delete the line selected on the map. Undo brings it back.")
        self.delete_btn.setStyleSheet(f"QPushButton{{border:none;background:transparent;padding:0;color:{theme.ACCENT};"
                                      f"font-size:13px;font-weight:500;text-decoration:underline;}}"
                                      f"QPushButton:disabled{{color:{theme.TEXT_MUTED};text-decoration:none;}}")
        self.delete_btn.setEnabled(False)
        self.delete_btn.clicked.connect(self._delete_selected)
        dsr.addWidget(self.delete_btn)
        dsr.addWidget(kbd(DELETE_KEY))
        dsr.addStretch(1)
        l4.addWidget(self.delete_row)
        self.tool_off = QWidget()
        self.tool_off.setObjectName("toolOffRow")
        tr = hbox(self.tool_off, spacing=10)
        off_lb = label("Line selection is off.", muted=True, name="toolOffHint", wrap=False)
        off_lb.setStyleSheet(f"font-size:13px;color:{theme.WARNING};")
        self.select_btn = QPushButton("Select lines")
        self.select_btn.setObjectName("selectLinesButton")
        self.select_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.select_btn.setStyleSheet(f"QPushButton{{border:none;background:transparent;padding:0;color:{theme.ACCENT};"
                                      f"font-size:13px;font-weight:500;text-decoration:underline;}}")
        self.select_btn.clicked.connect(self._select_lines)
        tr.addWidget(off_lb)
        tr.addWidget(self.select_btn)
        tr.addStretch(1)
        l4.addWidget(self.tool_off)
        self.tool_off.hide()
        self.deleted_row = QWidget()
        self.deleted_row.setObjectName("deletedRow")
        dr = hbox(self.deleted_row, spacing=10)
        self.deleted_label = MonoNumberLabel(wrap=True)
        self.deleted_label.setObjectName("deletedCount")
        self.deleted_label.setStyleSheet("font-size:13px;font-weight:500;")
        self.undo_link = QPushButton("Undo")
        self.undo_link.setObjectName("undoLink")
        self.undo_link.setCursor(Qt.CursorShape.PointingHandCursor)
        set_tip(self.undo_link, "Undo the last line edit")
        self.undo_link.setStyleSheet(f"QPushButton{{border:none;background:transparent;padding:0;color:{theme.ACCENT};"
                                     f"font-size:13px;font-weight:500;text-decoration:underline;}}")
        self.undo_link.clicked.connect(self._undo)
        dr.addWidget(self.deleted_label, 1)
        dr.addWidget(self.undo_link)
        dr.addWidget(kbd(UNDO_KEY))
        l4.addWidget(self.deleted_row)
        self.deleted_row.hide()
        self.body.addWidget(c4)
        self.body.addStretch(1)
        self.exit_btn = secondary_pill("Exit", "exitButton")
        self.exit_btn.clicked.connect(lambda: ctx.go("RV-Exit"))
        self.next_btn = primary_pill("Next", "nextButton")
        self.next_btn.installEventFilter(_NoDoubleClick(self.next_btn))
        self.next_btn.clicked.connect(self._open_export)
        self.footer.addWidget(self.exit_btn)
        self.footer.addWidget(self.next_btn, 1)
        self.save_btn = primary_pill("Save", "saveButton", arrow="download")
        self.save_btn.clicked.connect(lambda: self.save_in_place())
        self.save_btn.hide()
        self.footer.addWidget(self.save_btn, 1)
        self.edit_footer = QWidget()
        edit_actions = vbox(self.edit_footer, spacing=6)
        self.save_error = label(danger=True, name="saveError")
        self.save_error.hide()
        edit_actions.addWidget(self.save_error)
        self.save_hint = label(SAVE_UNAVAILABLE, muted=True, name="saveHint")
        self.save_hint.hide()
        edit_actions.addWidget(self.save_hint)
        self.save_as_link = button("Save as new file…", link=True, name="saveAsNewFileLink",
                                   on_click=lambda: ctx.go("RV-Export"))
        edit_actions.addWidget(self.save_as_link, 0, Qt.AlignmentFlag.AlignLeft)
        self.edit_footer.hide()
        self.footer_column.addWidget(self.edit_footer)
        self.direct_export = False
        self._bound = None
        self._replace_confirmed = False
        self._saving = False
        self._rearm = _RearmFilter(self)
        self._rearm_on: List[Any] = []
        for w in (self, getattr(ctx, "panel", None)):
            if w is not None:
                w.installEventFilter(self._rearm)
                self._rearm_on.append(weakref.ref(w))
        app = QGuiApplication.instance()
        if app is not None:
            app.focusWindowChanged.connect(self._rearm.window_focused)
        self.destroyed.connect(lambda *_a, refs=self._rearm_on, f=self._rearm: _remove_filters(refs, f))

    def _watch_panel_presses(self) -> None:
        """A press anywhere in the panel takes the review tool back.  A control keeps its own press (a button, a
        tick, the minimum-length field), so the filter on the screen and the panel never sees it: the same filter goes
        on every control of the panel too (the plugin's own widgets only; taken off when this screen goes)."""
        from .panel import _takes_input

        for root in (self, getattr(self.ctx, "panel", None)):
            if root is None:
                continue
            try:
                kids = root.findChildren(QWidget)
            except RuntimeError:
                continue
            for w in kids:
                try:
                    if w.property(REARM_MARK) or not _takes_input(w):
                        continue
                    w.installEventFilter(self._rearm)
                    w.setProperty(REARM_MARK, True)
                    self._rearm_on.append(weakref.ref(w))
                except RuntimeError:
                    pass

    def _select_lines(self) -> None:
        s = self.sess
        if s is not None and not s.closed:
            s.rearm(force=True)
            self._sync_tool_hint()

    def _sync_tool_hint(self, active: Optional[bool] = None) -> None:
        s = self.sess
        if s is None or s.closed:
            self.tool_off.hide()
            return
        if active is None:
            active = s.tool_active()
        self.tool_off.setVisible(not active)

    def showEvent(self, e) -> None:
        """The panel was closed and reopened (or Settings closed) with Keep on screen: take the map tool back."""
        super().showEvent(e)
        s = self.sess
        if s is not None and not s.closed and self.ctx.current_board == "RV-Keep":
            s.rearm()
            self._sync_tool_hint()

    def on_panel_hidden(self) -> None:
        s = self.sess
        if s is not None and not s.closed:
            s.set_display_active(False)

    def on_panel_shown(self) -> None:
        s = self.sess
        if s is not None and not s.closed:
            s.set_display_active(True)
            self._refresh_cleanup()

    def _unbind(self) -> None:
        old, self._bound = self._bound, None
        if old is not None:
            for signal, slot in ((old.changed, self.refresh), (old.tool_state, self._sync_tool_hint),
                                 (old.selection_changed, self._sync_selection_controls),
                                 (old.stitch_undone, self._show_original)):
                try:
                    signal.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
            if old.tool is not None:
                try:
                    old.tool.drawing_changed.disconnect(self._sync_selection_controls)
                except (RuntimeError, TypeError):
                    pass

    def _show_original(self) -> None:
        self.cleanup_original.setChecked(True)

    def _refresh_cleanup(self, *_args) -> None:
        s = self._bound
        if s is None or s.closed or s.edit_mode or s.step != "keep":
            return
        gap = self._cleanup_gap_m
        if gap is None:
            self.cleanup_gap.blockSignals(True)
            self.cleanup_gap.setValue(s.boundary_auto_gap_m)
            self.cleanup_gap.blockSignals(False)
        self._sync_gap_arrows()
        joins = s.preview_boundary_cleanup(gap, show=self.cleanup_stitched.isChecked())
        can_undo = s.can_undo_boundary_cleanup()
        if joins:
            status = ""
        elif can_undo:
            status = ("Joins applied. No further matches within this gap." if self.cleanup_stitched.isChecked()
                      else "Showing the original lines. Export uses the applied joins.")
        else:
            status = "No matches within this gap."
        self.cleanup_status.setText(status)
        self.cleanup_status.setVisible(bool(status))
        self.cleanup_apply.setEnabled(joins > 0)
        self.cleanup_undo.setEnabled(can_undo)

    def _set_gap(self, value: float) -> None:
        """Update the stitching distance and schedule a new preview."""
        s = self._bound
        if s is None or s.closed:
            return
        self._cleanup_gap_m = None if abs(value - s.boundary_auto_gap_m) < 0.005 else value
        self._sync_gap_arrows()
        self._gap_timer.start()

    def _sync_gap_arrows(self) -> None:
        self.cleanup_gap_up.setEnabled(self.cleanup_gap.value() < GAP_MAX_M - 1e-6)
        self.cleanup_gap_down.setEnabled(self.cleanup_gap.value() > GAP_STEP_M + 1e-6)

    def _flush_gap(self) -> None:
        """Update the stitching preview for the current gap before applying it."""
        if self._gap_timer.isActive():
            self._gap_timer.stop()
            self._refresh_cleanup()

    def _step_gap(self, direction: int) -> None:
        """Move the stitching gap to the next half-metre increment in the given direction."""
        value = self.cleanup_gap.value()
        steps = math.floor(value / GAP_STEP_M + 1e-6) + 1 if direction > 0 else math.ceil(value / GAP_STEP_M - 1e-6) - 1
        self.cleanup_gap.setValue(min(max(steps * GAP_STEP_M, GAP_STEP_M), GAP_MAX_M))

    def _apply_cleanup(self) -> None:
        self._flush_gap()
        if self._bound is not None and not self._bound.closed:
            applied = self._bound.apply_boundary_cleanup()
            if applied:
                self.cleanup_stitched.setChecked(True)
                self.overlays().hide_toast()
            else:
                self._refresh_cleanup()
                if self.cleanup_apply.isEnabled():
                    self.cleanup_status.setText("Could not apply these joins to the review layer.")
                    self.cleanup_status.setVisible(True)

    def _toggle_vertices(self, on: bool) -> None:
        s = self.sess
        if s is not None and not s.closed:
            s.set_show_vertices(on)

    def _toggle_tile_grid(self, on: bool) -> None:
        s = self.sess
        if s is not None and not s.closed:
            s.set_show_tile_grid(on)

    def _toggle_drawing(self) -> None:
        s = self._bound
        if s is None or s.closed or s.tool is None:
            return
        if s.tool.drawing:
            s.tool.finish_drawing()
        else:
            s.tool.start_drawing(self.draw_class_combo.currentData())

    def _cancel_drawing(self) -> None:
        s = self._bound
        if s is not None and not s.closed and s.tool is not None:
            s.tool.cancel_drawing()

    def _pick_draw_class(self, _index: int) -> None:
        s = self._bound
        if s is not None and not s.closed and s.tool is not None:
            s.tool.set_draw_class(self.draw_class_combo.currentData())

    def _sync_selection_controls(self, *_args) -> None:
        s = self._bound
        if s is not None and not s.closed and s.tool is not None:
            selection = (s, s.selected_id())
            if not s.tool.drawing and (selection != getattr(self, "_draw_selection", None)
                                       or getattr(self, "_was_drawing", False)):
                s.tool.set_draw_class(s.tool.default_draw_class())
            self._draw_selection, self._was_drawing = selection, s.tool.drawing
        self._sync_delete()
        self._sync_drawing()

    def _sync_drawing(self) -> None:
        s = self._bound
        tool = s.tool if s is not None and not s.closed else None
        drawing = tool is not None and tool.drawing
        extending = drawing and tool.extension is not None
        available = [item for item in self._draw_class_items if s is not None and s.class_on[item[2]]]
        self.draw_class_combo.blockSignals(True)
        if [self.draw_class_combo.itemData(i) for i in range(self.draw_class_combo.count())] != [i[2] for i in available]:
            self.draw_class_combo.clear()
            for icon, name, cid in available:
                self.draw_class_combo.addItem(icon, name, cid)
        if tool is not None and not s.class_on.get(tool.draw_class, False):
            if drawing:
                tool.cancel_drawing()
                drawing = extending = False
            tool.set_draw_class(tool.default_draw_class())
        self.draw_class_combo.blockSignals(False)
        self.draw_btn.setText("Finish" if drawing else "Draw line")
        self.draw_btn.setEnabled(tool is not None and bool(available))
        set_tip(self.draw_btn, "" if available else "Switch on a class under Lines to keep first.")
        self.draw_cancel.setVisible(drawing)
        self.draw_hint.setVisible(drawing)
        self.draw_class_combo.setEnabled(tool is not None and bool(available) and not extending)
        if tool is not None:
            self.draw_class_combo.blockSignals(True)
            self.draw_class_combo.setCurrentIndex(self.draw_class_combo.findData(tool.draw_class))
            self.draw_class_combo.blockSignals(False)
        self.draw_extension_hint.setText(f"Extending {theme.CLASS_NAMES[tool.draw_class]}" if extending else "")
        self.draw_extension_hint.setVisible(extending)
        self.undo_link.setEnabled(s is not None and not s.closed and not drawing and s.can_undo())

    def _sync_delete(self, *_a) -> None:
        """Keep the delete control in sync with the selection (which emits no ``changed``)."""
        s = self.sess
        selected = s is not None and not s.closed and s.selected_id() is not None
        editable = selected and s.can_delete_selected_line()
        drawing = s is not None and s.tool is not None and s.tool.drawing
        target = "segment" if selected and s.selected_segment() is not None else "line"
        self.delete_btn.setText(f"Delete selected {target}")
        set_tip(self.delete_btn, f"Delete the {target} selected on the map. Undo brings it back.")
        self.delete_btn.setEnabled(editable)
        self.delete_row.setVisible(not drawing)
        hint = "Choose Stitched to edit the applied line." if selected and not editable else ""
        self.remove_hint.setText(hint)
        self.remove_hint.setVisible(bool(hint) and not drawing)

    def _delete_selected(self) -> None:
        s = self.sess
        if s is None or s.closed or not s.can_delete_selected_line():
            return
        had_focus = self.delete_btn.hasFocus()
        s.handle_action("delete")
        if had_focus and self.undo_link.isVisibleTo(self) and self.undo_link.isEnabled():
            self.undo_link.setFocus()

    def _open_export(self) -> None:
        self._flush_gap()
        self.ctx.go("RV-ExportDialog" if self.direct_export else "RV-Export")

    def save_in_place(self, error_label=None) -> None:
        """Confirm the replacement, then save the edits to the source file; the edit stays open if the write fails."""
        s = self.sess
        if s is None or not s.edit_mode or self._saving or not s.can_save_in_place():
            return
        self.save_error.hide()
        if error_label is not None:
            error_label.hide()

        def write():
            if self.sess is not s or self._saving:
                return
            self._replace_confirmed = True
            self._saving = True
            try:
                info = s.save_in_place()
            except Exception as e:
                _log(f"Save to {s.source.path} failed: {type(e).__name__}: {e}")
                message = (e.user_text if isinstance(e, SourceBackupError) else
                           "Couldn't save changes to this file. Try again or use Save as new file…")
                for target in (self.save_error, error_label):
                    if target is not None:
                        target.setText(message)
                        target.show()
                return
            finally:
                self._saving = False
            _record_edit_save(self.ctx, info)
            _finish_edit_exit(self.ctx, "RV-Results")

        if not self._replace_confirmed:
            self.ctx.go("RV-Replace", on_confirm=write)
        elif s.hidden_line_count:
            self.ctx.go("RV-SaveHidden", on_confirm=write)
        else:
            write()

    def _configure_mode(self, s: ReviewSession, direct_export: bool) -> None:
        editing = s.edit_mode
        self.direct_export = direct_export and not editing
        margins = (20, 16, 20, 12) if direct_export else (14, 14, 14, 8)
        self.body.setContentsMargins(*margins)
        self.body.setSpacing(16 if direct_export else 10)
        self.nav.setVisible(not (editing or direct_export))
        self.edit_heading.setText(f"Editing {s.source.layer.name()}" if editing else "")
        self.edit_heading.setVisible(editing)
        inferred = None if editing else s.tiles_inferred
        self.summary_tiles.setText(f"{_plural(inferred, 'tile', 'tiles')} inferred" if inferred is not None else "")
        self.summary_tiles.setVisible(inferred is not None)
        note = ""
        if not editing:
            note = held_note(s) if s.partial else (stopped_note(s.tiles_charged, s.tiles_planned) if s.stopped else "")
        self.summary_note.setText(note)
        self.summary_note.setVisible(bool(note))
        self.cleanup_card.setVisible(not editing)
        self.tile_grid_check.setVisible(not editing or s.has_tile_grid)
        unclassified = s.kept_unclassified_count if editing else 0
        kept = _plural(unclassified, "line without a road class is kept as it is",
                       "lines without a road class are kept as they are")
        self.kept_unclassified_note.setText(f"{kept}.")
        self.kept_unclassified_note.setVisible(unclassified > 0)
        self.exit_btn.setText("Discard…" if self.direct_export else "Exit")
        self.next_btn.setText("Export…" if self.direct_export else "Next")
        self.next_btn.setVisible(not editing)
        self.save_btn.setVisible(editing)
        self.edit_footer.setVisible(editing)

    def on_show(self, direct_export: bool = False, **kw) -> None:
        s = self.sess
        if s is None:
            return
        self._configure_mode(s, direct_export)
        s.step = "keep"
        for check, on in ((self.vertices_check, s.show_vertices), (self.tile_grid_check, s.show_tile_grid)):
            check.blockSignals(True)
            check.setChecked(on)
            check.blockSignals(False)
        s.set_display_active(True)
        binding = self._bound is not s
        if binding:
            self._unbind()
            self._replace_confirmed = False
            self.save_error.hide()
            self._cleanup_gap_m = None
            self.cleanup_stitched.setChecked(True)
            self._bound = s
            s.changed.connect(self.refresh)
            s.tool_state.connect(self._sync_tool_hint)
            s.selection_changed.connect(self._sync_selection_controls)
            s.stitch_undone.connect(self._show_original)
            s.refresh_display()
        s.zoom_to_area()
        ov = self.overlays()
        ov.set(chip="" if s.edit_mode else review_chip_text(s))
        s.activate_tool()
        if binding:
            s.tool.drawing_changed.connect(self._sync_selection_controls)
            self._sync_selection_controls()
        ov.bind(s)
        self._watch_panel_presses()
        self._sync_tool_hint()
        self.refresh()

    def on_hide(self) -> None:
        s = self.sess
        if s is not None and not s.closed:
            s.set_display_active(False)
            s.deselect()
            s.release_tool()
        self.tool_off.hide()

    def refresh(self) -> None:
        s = self.sess
        if s is None or s.closed:
            return
        if s.edit_mode:
            can_save = s.can_save_in_place()
            self.save_btn.setEnabled(can_save)
            self.save_hint.setVisible(not can_save)
            hint = (f"Stop editing {s.source.layer.name()} in QGIS first."
                    if s.source.layer.isEditable() else SAVE_UNAVAILABLE)
            self.save_hint.setText(hint)
            set_tip(self.save_btn, "" if can_save else hint)
        else:
            self.next_btn.setEnabled(not self.direct_export or any(s.visible(line) for line in s.lines.values()))
        for cid, class_label in self.class_labels.items():
            on = s.class_on[cid]
            check = self.class_checks[cid]
            if check.isChecked() != on:
                check.blockSignals(True)
                check.setChecked(on)
                check.blockSignals(False)
            colour = theme.TEXT if on else theme.TEXT_2
            class_label.setStyleSheet(f"font-size:14px;color:{colour};")
            self.class_fx[cid].setOpacity(1.0 if on else 0.45)
        self._sync_tool_hint()
        self._sync_delete()
        self._sync_drawing()
        self._refresh_cleanup()
        edits = []
        for n, one, many in ((s.deleted_count, "line deleted", "lines deleted"),
                             (s.segments_deleted_count, "segment deleted", "segments deleted"),
                             (s.added_count, "line added", "lines added"),
                             (s.extended_count, "line extended", "lines extended"),
                             (s.split_count, "line split", "lines split"),
                             (s.moved_count, "point moved", "points moved"),
                             (s.points_added_count, "point added", "points added"),
                             (s.points_deleted_count, "point deleted", "points deleted")):
            if n:
                edits.append(_plural(n, one, many))
        self.deleted_label.setText(" · ".join(edits))
        self.deleted_row.setVisible(bool(edits))

    def _undo(self) -> None:
        if self.sess:
            self.sess.undo()

    def _class_toggled(self, cid: int, on: bool) -> None:
        if self.sess:
            self.sess.set_class_on(cid, on)
            self.refresh()

@registry.screen("RV-Export")
class RvExport(ReviewScreen):
    step = "export"

    def __init__(self, ctx, dialog: Optional[QDialog] = None):
        super().__init__(ctx, dialog)
        self.dialog = dialog
        if dialog is None:
            self.add_nav()
        row = hbox()
        self.summary = label("", name="summaryLines", wrap=False)
        self.summary.setStyleSheet("font-size:15px;font-weight:500;")
        self.summary_tiles = caps(label("", mono=True, name="summaryTiles", wrap=False))
        row.addWidget(self.summary, 1)
        row.addWidget(self.summary_tiles)
        self.body.addLayout(row)
        e = card(name="exportCard")
        el = vbox(e, margins=(14, 14, 14, 14))
        if dialog is None:
            self.export_heading = _card_title("Export")
            el.addWidget(self.export_heading)
        g = hbox(spacing=10)
        col1 = vbox(spacing=5)
        col1.addWidget(caps(label("Layer name", mono=True, wrap=False)))
        self.name_in = QLineEdit()
        self.name_in.setObjectName("layerNameInput")
        self.name_in.setAccessibleName("Layer name")
        self.name_in.setFixedHeight(40)
        self.name_in.textEdited.connect(self._name_edited)
        col1.addWidget(self.name_in)
        col2 = vbox(spacing=5)
        col2.addWidget(caps(label("Format", mono=True, wrap=False)))
        self.fmt = QComboBox()
        self.fmt.setObjectName("formatCombo")
        name_combo(self.fmt, "Format")
        self.fmt.addItems(list(export_mod.FORMATS))
        self.fmt.setFixedSize(132, 40)
        style_combo_popup(self.fmt)
        self.fmt.currentTextChanged.connect(self._fmt_changed)
        col2.addWidget(self.fmt)
        g.addLayout(col1, 1)
        g.addLayout(col2)
        el.addLayout(g)
        self.name_note = label("", muted=True, name="nameNote")
        self.name_note.setStyleSheet(f"font-size:12px;color:{theme.TEXT_2};")
        self.name_note.hide()
        el.addWidget(self.name_note)
        self.crs_note = label("", muted=True, name="crsNote")
        self.crs_note.setStyleSheet(f"font-size:12px;color:{theme.TEXT_2};")
        self.crs_note.hide()
        el.addWidget(self.crs_note)
        el.addWidget(caps(label("Save to", mono=True, wrap=False)))
        sr = hbox(spacing=8)
        self.folder_in = QLineEdit()
        self.folder_in.setObjectName("saveToInput")
        self.folder_in.setAccessibleName("Save to")
        self.folder_in.setReadOnly(True)
        self.folder_in.setFixedHeight(40)
        self.folder_in.textChanged.connect(self._folder_shown)
        self.browse_btn = button("Browse…", name="browseButton")
        self.browse_btn.setAccessibleName("Browse for a folder")
        self.browse_btn.setMinimumHeight(40)
        self.browse_btn.setStyleSheet(f"QPushButton{{min-height:38px;padding:0 16px;font-size:13px;font-weight:500;"
                                      f"background:{theme.CARD_BG};border:1px solid {theme.BORDER_STRONG};}}")
        self.browse_btn.clicked.connect(self.browse)
        sr.addWidget(self.folder_in, 1)
        sr.addWidget(self.browse_btn)
        el.addLayout(sr)
        self.add_map = QCheckBox("Add to map")
        self.add_map.setStyleSheet("QCheckBox{font-size:14px;font-weight:400;spacing:8px;}")
        self.add_map.setObjectName("addToMapCheck")
        self.add_map.setChecked(True)
        self.add_map.toggled.connect(self._add_toggled)
        el.addWidget(self.add_map)
        self.stitch_first = QCheckBox("")
        self.stitch_first.setStyleSheet("QCheckBox{font-size:14px;font-weight:400;spacing:8px;}")
        self.stitch_first.setObjectName("stitchFirstCheck")
        set_tip(self.stitch_first, "The map previews these joins at tile edges. Leave this on to export what you see.")
        self.stitch_first.toggled.connect(self._refresh_counts)
        self.stitch_first.hide()
        el.addWidget(self.stitch_first)
        self.export_err = label("", danger=True, name="exportError")
        self.export_err.hide()
        el.addWidget(self.export_err)
        self.body.addWidget(e)
        if dialog is None:
            self.lengths = LengthByClass("lengthCard")
            self.body.addWidget(self.lengths)
        self.body.addStretch(1)
        if dialog is None:
            self.back_btn = secondary_pill("Back", "backButton", icon="arrow-left")
            self.back_btn.clicked.connect(lambda: ctx.go("RV-Keep"))
        else:
            self.back_btn = secondary_pill("Cancel", "cancelExportButton")
            self.back_btn.clicked.connect(dialog.reject)
        self.export_btn = primary_pill("Export", "exportButton", arrow="download")
        if dialog is not None:
            self.export_btn.setDefault(True)
            self.browse_btn.setAutoDefault(False)
        self.export_btn.installEventFilter(_NoDoubleClick(self.export_btn))
        self.export_btn.clicked.connect(self.do_export)
        self.footer.addWidget(self.back_btn)
        self.footer.addWidget(self.export_btn, 1)
        self._loading = False

    def _name_edited(self, text: str) -> None:
        s = self.sess
        if s is None or self._loading:
            return
        s.export_name, s.export_name_edited = text, True
        self._refresh_target()

    def _fmt_changed(self, *a) -> None:
        s = self.sess
        if s is None or self._loading:
            return
        s.export_format = self.fmt.currentText()
        self._refresh_target()

    def _folder_shown(self, text: str) -> None:
        """Whatever puts a folder into "Save to" (Browse…, or an accessibility tool setting the field's text): the export
        goes where the field says, when that is an existing folder."""
        s = self.sess
        if s is None or self._loading or text == getattr(self, "_shown_folder", None):
            return
        d = os.path.expanduser((text or "").strip())
        if d and d != s.export_folder and os.path.isdir(d):
            s.export_folder, s.export_folder_edited = d, True
            self._shown_folder = text
            self._refresh_note()

    def _add_toggled(self, on: bool) -> None:
        if self.sess is not None and not self._loading:
            self.sess.export_add_to_map = bool(on)

    def _refresh_target(self) -> None:
        """The full folder path, and a note when the typed name is taken (the export then adds a number)."""
        s = self.sess
        if s is None:
            return
        self._shown_folder = s.export_folder
        self.folder_in.setText(s.export_folder)
        self._refresh_note()

    def _refresh_note(self) -> None:
        """The notes under the card and the hover texts, from the folder, name and format the export will use."""
        s = self.sess
        if s is None:
            return
        set_tip(self.folder_in, s.export_folder)
        if s.export_format == "GeoJSON":
            self.crs_note.setText("GeoJSON is saved as longitude and latitude (EPSG:4326).")
            self.crs_note.show()
        else:
            self.crs_note.hide()
        typed = (s.export_name or "").strip() or export_mod.default_layer_name()
        try:
            final, path = s.resolve_target(typed, s.export_format)
        except Exception:
            self.name_note.hide()
            return
        if final != typed:
            self.name_note.setText(f"{typed} already exists. This one is saved as {final}.")
            self.name_note.show()
        else:
            self.name_note.hide()
        set_tip(self.export_btn, f"Writes {path}")

    def browse(self) -> None:
        s = self.sess
        if s is None:
            return
        d = QFileDialog.getExistingDirectory(self.ctx.iface.mainWindow(), "Save to", s.export_folder)
        if d:
            s.export_folder, s.export_folder_edited = d, True
            self.export_err.hide()
            self._refresh_target()

    def on_show(self, **kw) -> None:
        ov = getattr(self.ctx, "_review_overlays", None)
        if ov is not None:
            try:
                ov.hide_toast()
            except Exception:  # nosec B110
                pass
        s = self.sess
        if s is None:
            return
        if self.dialog is None:
            s.step = "export"
            s.handler = None
        s.refresh_export_defaults()
        self._loading = True
        self.name_in.setText(s.export_name)
        self.fmt.setCurrentText(s.export_format)
        self.add_map.setChecked(s.export_add_to_map)
        self._loading = False
        self.export_err.hide()
        self.summary_tiles.setText("" if s.edit_mode else _tiles_caption(s))
        self.summary_tiles.setVisible(not s.edit_mode)
        if self.dialog is None:
            self.nav.setVisible(not s.edit_mode)
            self.export_heading.text.setText("Save as new file" if s.edit_mode else "Export")
            self.overlays().set()
            s.zoom_to_area()
        self._sync_stitch_first(checked=True)
        self._refresh_target()

    def _sync_stitch_first(self, checked: bool) -> None:
        pending = self.sess.pending_boundary_joins() if self.sess is not None else 0
        self.stitch_first.setText(f"Stitch the {_plural(pending, 'previewed join', 'previewed joins')} first")
        self.stitch_first.setVisible(pending > 0)
        self.stitch_first.blockSignals(True)
        self.stitch_first.setChecked(checked and pending > 0)
        self.stitch_first.blockSignals(False)
        self._refresh_counts()

    def _refresh_counts(self) -> None:
        s = self.sess
        if s is None:
            return
        counts = s.export_counts(self.stitch_first.isChecked())
        lines = _plural(counts["lines"], "line", "lines")
        self.summary.setText(f"{lines} · {length_text(counts['km'])}")
        action = "Save" if s.edit_mode else "Export"
        self.export_btn.setText(f"{action} {lines}")
        self.export_btn.setEnabled(counts["lines"] > 0)
        if self.dialog is None:
            self.lengths.set_values(counts["km_by_class"])

    def do_export(self) -> None:
        s = self.sess
        if s is None or getattr(self, "_exporting", False):
            return
        if s.edit_mode and s.hidden_line_count:
            self.ctx.go("RV-SaveHidden", on_confirm=lambda: self._write_export(s))
            return
        self._write_export(s)

    def _write_export(self, s: ReviewSession) -> None:
        if self.sess is not s:
            return
        s.export_name = self.name_in.text().strip() or s.export_name
        s.export_format = self.fmt.currentText()
        s.export_add_to_map = self.add_map.isChecked()
        self._folder_shown(self.folder_in.text())
        self.export_err.hide()
        if (self.stitch_first.isVisibleTo(self) and self.stitch_first.isChecked()
                and s.pending_boundary_joins() and not s.apply_boundary_cleanup()):
            self._export_failed("Could not stitch the previewed joins. Nothing was exported.",
                                "apply_boundary_cleanup returned 0 before export")
            return
        self._exporting = True
        try:
            info = finish_review(self.ctx, s)
        except export_mod.ExportError as e:
            self._export_failed(e.user_text, f"{e.kind}: {e.detail}")
            return
        except Exception as e:
            self._export_failed(export_mod.user_text(export_mod.UNKNOWN, s.export_folder),
                                f"{type(e).__name__}: {e}\n{traceback.format_exc()}")
            return
        finally:
            self._exporting = False
        if info is not None:
            if s.edit_mode:
                self.ctx.go("RV-Results")
            elif self.dialog is None:
                self.ctx.go("RV-Recap")
            else:
                self.dialog.accept()
                self.ctx.go("RV-Results")

    def _export_failed(self, text: str, detail: str) -> None:
        """Show the user-facing export error and log the underlying detail."""
        _log(f"Export to {self.sess.export_folder if self.sess else ''} failed: {detail}")
        self._sync_stitch_first(checked=self.stitch_first.isChecked())
        self.export_err.setText(text)
        self.export_err.show()


@registry.dialog("RV-ExportDialog")
def open_export_dialog(ctx, **kw):
    if _session(ctx) is None:
        return None
    dlg = QDialog(ctx.panel)
    dlg.setModal(True)
    dlg.setObjectName("resultsExportDialog")
    dlg.setWindowTitle("Export road lines")
    dlg.setStyleSheet(theme.base_qss())
    dlg.resize(480, 390)
    dlg.form = RvExport(ctx, dlg)
    vbox(dlg, spacing=0).addWidget(dlg.form)
    dlg.form.on_show()
    return dlg


def _log(msg: str) -> None:
    from .controller import log

    log(msg, Qgis.MessageLevel.Warning)


def _record_edit_save(ctx, info: Dict[str, Any]) -> None:
    info.pop("layer", None)
    info["edited"] = True
    ctx.extras["last_export"] = info


def finish_review(ctx, s: ReviewSession) -> Dict[str, Any]:
    """Export the review lines, close the session and record the saved result."""
    info = s.export()
    if s.edit_mode:
        _record_edit_save(ctx, info)
        teardown(ctx)
        return info
    try:
        run = getattr(ctx, "run", None)
        info["tiles_used"] = s.tiles_charged
        info["tiles_held"] = s.tiles_held if getattr(s, "partial", False) else None
        info["tiles_planned"] = s.tiles_planned
        info["tiles_ran"] = s.tiles_ran
        info["stopped"] = s.stopped
        info["run_id"] = s.run_id
        info["imagery"] = (s.summary.get("imagery") or {}).get("name") or (s.ref.layer_name or "")
        img = getattr(run, "imagery", None) if run is not None else None
        info["imagery_id"] = getattr(img, "layer_id", "") or ""
        info["imagery_source"] = getattr(img, "source", "") or ""
        if getattr(img, "name", ""):
            info["imagery"] = img.name
    except Exception:
        _log(f"Export: the recap details were not all read: {traceback.format_exc()}")
    info.pop("layer", None)
    ctx.extras["last_export"] = info
    for step in (lambda: teardown(ctx), ctx.refresh_account):
        try:
            step()
        except Exception:
            _log(f"Export: after the file was written: {traceback.format_exc()}")
    return info


def _save_confirmation(ctx, on_confirm, replacing: bool):
    s = _session(ctx)
    if s is None or not s.edit_mode:
        return None
    dlg = QDialog(ctx.dialogs.get("RV-Exit") or ctx.panel)
    dlg.setModal(True)
    dlg.setObjectName("flowDialog")
    dlg.setStyleSheet(theme.base_qss())
    card_dialog(dlg)
    dlg.setFixedWidth(420)
    layout = vbox(dlg, margins=(22, 20, 22, 18), spacing=10)
    if replacing:
        file_name = os.path.basename(s.source.path) or s.source.layer.name()
        title = f"Replace the lines in {file_name}?"
    else:
        title = "Save only visible lines?"
    dlg.setWindowTitle(title)
    heading = label(title, h2=True, name="replaceHeading" if replacing else "saveHiddenHeading")
    heading.setTextFormat(Qt.TextFormat.PlainText)
    layout.addWidget(heading)
    if replacing:
        layout.addWidget(label("This can't be undone.", muted=True))
    hidden = s.hidden_line_count
    if hidden:
        lines = _plural(hidden, "line", "lines")
        layout.addWidget(label(f"{lines} in hidden classes will be removed from the file.", warn=True,
                               name="hiddenClassesWarning"))
    row = hbox(spacing=8)
    row.addStretch(1)
    dlg.cancel_btn = button("Cancel", name="cancelReplaceButton" if replacing else "cancelSaveHiddenButton")
    dlg.cancel_btn.setAutoDefault(False)
    dlg.cancel_btn.clicked.connect(dlg.reject)
    dlg.ok_btn = button("Replace" if replacing else "Save", primary=True,
                        name="replaceButton" if replacing else "saveHiddenButton")
    dlg.ok_btn.setDefault(True)
    dlg.ok_btn.setFocus()
    dlg.ok_btn.clicked.connect(lambda: (dlg.accept(), on_confirm()))
    row.addWidget(dlg.cancel_btn)
    row.addWidget(dlg.ok_btn)
    layout.addLayout(row)
    return dlg


@registry.dialog("RV-Replace")
def open_replace(ctx, on_confirm, **kw):
    return _save_confirmation(ctx, on_confirm, replacing=True)


@registry.dialog("RV-SaveHidden")
def open_save_hidden(ctx, on_confirm, **kw):
    return _save_confirmation(ctx, on_confirm, replacing=False)


@registry.dialog("RV-Exit")
def open_exit(ctx, **kw):
    s = _session(ctx)
    if s is None:
        return None
    if s.edit_mode and not s.has_unsaved_edits():
        _finish_edit_exit(ctx)
        return None
    return ExitDialog(ctx, s, ctx.panel)


class ExitDialog(QDialog):
    def __init__(self, ctx, s: ReviewSession, parent=None):
        super().__init__(parent)
        self.ctx, self.s = ctx, s
        editing = s.edit_mode
        self.direct_export = ctx.current_board == "RV-Results" or (
            ctx.current_board == "RV-Keep" and ctx.panel.screen("RV-Keep").direct_export
        )
        self.setWindowTitle("Road Extractor")
        self.setObjectName("flowDialog")
        card_dialog(self)
        self.setStyleSheet(theme.base_qss() + f"QDialog#flowDialog{{background:{theme.BG_DIALOG};"
                                              f"border:1px solid {theme.HAIRLINE};border-radius:14px;}}")
        self.setWindowFlag(Qt.WindowType.FramelessWindowHint, True)
        self.setModal(True)
        self.setMinimumSize(520, 360)
        lay = vbox(self, margins=(0, 0, 0, 0), spacing=0)
        head = hbox(margins=(24, 20, 20, 0), spacing=10)
        col = vbox(spacing=6)
        col.addWidget(caps(label("Editing · Exit" if editing else "Review · Exit", mono=True, name="exitEyebrow",
                                 wrap=False)))
        h = label("Leave without saving?" if editing else "Leave without exporting?", name="exitHeading", wrap=False)
        h.setStyleSheet("font-size:20px;font-weight:400;")
        col.addWidget(h)
        head.addLayout(col, 1)
        self.x_btn = button("", name="closeButton")
        self.x_btn.setProperty("icon", True)
        self.x_btn.setIcon(icons.icon("close", 16, theme.TEXT_2, 1.6))
        self.x_btn.setIconSize(QSize(16, 16))
        self.x_btn.setStyleSheet("QPushButton{border:none;background:transparent;border-radius:8px;}")
        self.x_btn.setAccessibleName("Close")
        self.x_btn.clicked.connect(self.cancel)
        head.addWidget(self.x_btn, 0, Qt.AlignmentFlag.AlignTop)
        lay.addLayout(head)
        body = vbox(margins=(24, 16, 24, 0), spacing=12)
        if editing:
            summary = "You have unsaved line edits."
        else:
            c = s.counts()
            mono = "<span style=\"font-family:'IBM Plex Mono'\">{}</span>"
            km_txt = length_text(c["km"])
            summary = (f"You have {mono.format(count(c['lines']))} {'line' if c['lines'] == 1 else 'lines'} · "
                       f"{mono.format(km_txt)} that {'is' if c['lines'] == 1 else 'are'} not exported yet.")
        self.summary = QLabel(summary)
        self.summary.setObjectName("exitSummary")
        self.summary.setTextFormat(Qt.TextFormat.RichText)
        self.summary.setWordWrap(True)
        self.summary.setStyleSheet(f"font-size:14px;color:{theme.TEXT};")
        body.addWidget(self.summary)
        warn = QFrame()
        warn.setObjectName("exitLostBox")
        warn.setStyleSheet("QFrame#exitLostBox{background:rgba(245,158,11,0.10);border:1px solid rgba(245,158,11,0.3);"
                           "border-radius:10px;}")
        wl = hbox(warn, margins=(12, 10, 12, 10), spacing=10)
        wl.addWidget(_icon_label("warning-triangle", 15, theme.WARNING), 0, Qt.AlignmentFlag.AlignTop)
        lost_text = ("Edits you do not save are lost. They cannot be brought back." if editing
                     else "Lines you do not export are lost. They cannot be brought back.")
        lost = label(lost_text, name="exitLost")
        lost.setStyleSheet(f"font-size:13px;color:{theme.WARNING};background:transparent;border:none;")
        wl.addWidget(lost, 1)
        body.addWidget(warn)
        lay.addLayout(body)
        lay.addStretch(1)
        self.error = label("", danger=True, name="exitError")
        self.error.hide()
        eb = vbox(margins=(24, 8, 24, 0))
        eb.addWidget(self.error)
        lay.addLayout(eb)
        lay.addWidget(hairline())
        foot = hbox(margins=(24, 16, 24, 20), spacing=10)
        keep_text = "Keep results" if self.direct_export else "Keep reviewing"
        self.discard_btn = button("Discard" if editing else "Discard and exit", outline_danger=True, name="discardButton")
        self.keep_btn = button("Cancel" if editing else keep_text, name="keepButton")
        self.export_btn = button("Save" if editing else "Export first", primary=True, name="exportFirstButton")
        self.discard_btn.setStyleSheet("QPushButton{min-height:38px;padding:0 18px;font-size:14px;font-weight:500;}")
        self.keep_btn.setStyleSheet(f"QPushButton{{min-height:38px;padding:0 18px;font-size:14px;font-weight:500;"
                                    f"background:{theme.CARD_BG};border:1px solid {theme.BORDER_STRONG};}}")
        self.export_btn.setStyleSheet("QPushButton{min-height:40px;padding:0 22px;font-size:14px;font-weight:500;}")
        can_save = not editing or s.can_save_in_place()
        self.export_btn.setEnabled(can_save)
        self.export_btn.setDefault(can_save)
        if not can_save:
            set_tip(self.export_btn, f"Stop editing {s.source.layer.name()} in QGIS first."
                    if s.source.layer.isEditable() else SAVE_UNAVAILABLE)
            self.keep_btn.setDefault(True)
        self.discard_btn.clicked.connect(self.discard)
        self.keep_btn.clicked.connect(self.cancel)
        self.export_btn.clicked.connect(self.export_first)
        foot.addWidget(self.discard_btn)
        foot.addStretch(1)
        foot.addWidget(self.keep_btn)
        foot.addWidget(self.export_btn)
        lay.addLayout(foot)

    def reject(self) -> None:
        self.cancel()

    def cancel(self) -> None:
        """Keep reviewing: close the dialog, the review stays where it was (a quit, New or Open asked for is dropped)."""
        self.ctx.after_leave = None
        self.ctx.close_dialog("RV-Exit")

    def export_first(self) -> None:
        if self.s.edit_mode:
            self.ctx.panel.screen("RV-Keep").save_in_place(self.error)
            return
        self.ctx.after_leave = None
        self.ctx.close_dialog("RV-Exit")
        if self.ctx.review is not None:
            self.ctx.go("RV-ExportDialog" if self.direct_export else "RV-Export")

    def discard(self) -> None:
        if self.s.edit_mode:
            _finish_edit_exit(self.ctx)
            return
        from .extract import let_go_of_run

        after, self.ctx.after_leave = getattr(self.ctx, "after_leave", None), None
        self.ctx.close_dialog("RV-Exit")
        teardown(self.ctx)
        let_go_of_run(self.ctx)
        self.ctx.go("EX-Start")
        if after is not None:
            QTimer.singleShot(0, after)


class _TilesLine(QWidget):
    """The Recap tiles card body: "This run: 36 tiles" left, "176 left this month" right (figures in mono), and
    the 6 px bar of this run's share of the month's tiles.  ``text()`` is the whole line."""

    def __init__(self):
        super().__init__()
        self.setObjectName("tilesLine")
        self._text = ""
        self.note = QLabel()
        self.note.setObjectName("tilesNote")
        self.note.setWordWrap(True)
        self.note.setStyleSheet(f"font-size:12px;color:{theme.WARNING};")
        self.note.hide()
        col = vbox(self, spacing=6)
        row = hbox(spacing=8)
        self.run_lb = MonoNumberLabel("", wrap=False)
        self.left_lb = MonoNumberLabel("", wrap=False)
        for lb in (self.run_lb, self.left_lb):
            lb.setStyleSheet(f"font-size:12px;color:{theme.TEXT_2};")
        row.addWidget(self.run_lb, 1)
        row.addWidget(self.left_lb)
        col.addLayout(row)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setRange(0, 1000)
        self.bar.setStyleSheet(f"QProgressBar{{background:rgba(247,245,251,0.08);border:none;border-radius:3px;"
                               f"min-height:6px;max-height:6px;}}QProgressBar::chunk{{background:{theme.ACCENT};"
                               f"border-radius:3px;}}")
        col.addWidget(self.bar)
        col.addWidget(self.note)

    def text(self) -> str:
        return self._text

    def set_values(self, used: int, left: Optional[int], note: str = "") -> None:
        self.note.setText(note)
        self.note.setVisible(bool(note))
        run = f"This run: {_plural(used, 'tile', 'tiles')} charged"
        self.run_lb.setText(run)
        self.left_lb.setText("" if left is None else f"{count(left)} left this month")
        self._text = run if left is None else f"{run} · {count(left)} left this month"
        total = used + (left or 0)
        self.bar.setValue(int(1000 * used / total) if total else 0)
        self.bar.setVisible(left is not None)
        self.left_lb.setStyleSheet(f"font-size:12px;color:{theme.WARNING if left == 0 else theme.TEXT_2};")


@registry.screen("RV-Recap")
class RvRecap(Screen):
    def __init__(self, ctx):
        super().__init__(ctx)
        sc = FitScrollArea()
        sc.setWidgetResizable(True)
        inner = QWidget()
        inner.setObjectName("recapBody")
        sc.setStyleSheet(f"QScrollArea{{background:{theme.BG_COVER};border:none;}}"
                         f"QWidget#recapBody{{background:{theme.BG_COVER};}}" + _CONTROLS_QSS + SCROLLBAR_QSS)
        sc.viewport().setObjectName("reviewViewport")
        sc.viewport().setStyleSheet(f"QWidget#reviewViewport{{background:{theme.BG_COVER};}}")
        sc.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.body = vbox(inner, margins=(14, 14, 14, 16), spacing=10)
        sc.setWidget(inner)
        vbox(self, spacing=0).addWidget(sc)
        col = vbox(spacing=6)
        col.addWidget(caps(label("Imagery", mono=True, wrap=False, name="imageryLabel")))
        self.imagery = QComboBox()
        self.imagery.setObjectName("imageryCombo")
        name_combo(self.imagery, "Imagery")
        self.imagery.setFixedHeight(40)
        self.imagery.setStyleSheet(f"QComboBox{{background:#1a1b20;border:1px solid {theme.BORDER_STRONG};"
                                   f"border-radius:8px;padding:0 12px;font-size:13px;font-weight:{theme.LIGHT};}}")
        style_combo_popup(self.imagery)
        col.addWidget(self.imagery)
        self.imagery.activated.connect(self._pick_imagery)
        self.body.addLayout(col)
        self.new_btn = primary_pill("New area", "newAreaButton")
        self.new_btn.installEventFilter(_NoDoubleClick(self.new_btn))
        self.new_btn.clicked.connect(self._new_area)
        self._watching = False
        self.body.addWidget(self.new_btn)
        self.banner = QFrame()
        self.banner.setObjectName("savedBanner")
        self.banner.setStyleSheet("QFrame#savedBanner{background:rgba(112,223,173,0.10);border:1px solid rgba(112,223,173,0.3);"
                                  "border-radius:10px;}")
        bl = hbox(self.banner, margins=(12, 10, 12, 10), spacing=8)
        tick = _icon_label("check-tight", 15, theme.SUCCESS, 2.0)
        bl.addWidget(tick, 0, Qt.AlignmentFlag.AlignTop)
        txt = vbox(spacing=3)
        self.saved_text = label("", name="savedText")
        self.saved_text.setStyleSheet(f"color:{theme.SUCCESS};font-weight:500;")
        self.saved_text.setWordWrap(True)
        self.saved_path = label("", name="savedPath")
        self.saved_path.setStyleSheet(f"color:{theme.TEXT};font-family:{theme.FONT_MONO};font-size:11px;")
        self.saved_path.setWordWrap(True)
        self.saved_path.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layer_row = hbox(spacing=4)
        self.layer_prefix = label("Layer", name="layerPrefix", wrap=False)
        self.layer_link = button("", link=True, name="layerLink")
        self.layer_link.setStyleSheet(f"QPushButton{{border:none;color:{theme.SUCCESS};text-decoration:underline;"
                                      "font-weight:500;padding:0;}")
        set_tip(self.layer_link, "Zoom the map to this layer")
        self.layer_link.clicked.connect(self._zoom)
        self.layer_tail = label("added to map", name="layerTail", wrap=False)
        for w in (self.layer_prefix, self.layer_tail):
            w.setStyleSheet(f"color:{theme.TEXT};font-size:13px;font-weight:400;")
        layer_row.addWidget(self.layer_prefix)
        layer_row.addWidget(self.layer_link)
        layer_row.addWidget(self.layer_tail)
        layer_row.addStretch(1)
        self.layer_row = QWidget()
        self.layer_row.setObjectName("layerRow")
        self.layer_row.setLayout(layer_row)
        txt.addWidget(self.saved_text)
        txt.addWidget(self.saved_path)
        txt.addWidget(self.layer_row)
        bl.addLayout(txt, 1)
        self.body.addWidget(self.banner)
        self.lengths = LengthByClass("lengthCard")
        self.body.addWidget(self.lengths)
        t = card(name="tilesCard")
        tl = vbox(t, margins=(14, 14, 14, 14), spacing=8)
        tl.addWidget(_card_title("Tiles"))
        self.tiles_line = _TilesLine()
        tl.addWidget(self.tiles_line)
        self.body.addWidget(t)
        self.body.addStretch(1)
        ctx.account_changed.connect(self._tiles)

    def _new_area(self) -> None:
        self.ctx.area = None
        lid = self.imagery.currentData()
        lyr = QgsProject.instance().mapLayer(lid) if lid else None
        if not isinstance(lyr, QgsRasterLayer):
            from . import extract

            extract.refuse_stale_imagery(self.ctx)
            return
        self._pick_imagery()
        if getattr(self.ctx.imagery, "layer_id", None) != lyr.id():
            from . import extract

            extract.refuse_stale_imagery(self.ctx)
            return
        self.ctx.go("EX-DrawArea")

    def _layers_changed(self, *_a) -> None:
        """Rasters were added to or removed from the project while the recap is open."""
        if self.ctx.current_board == "RV-Recap":
            self._fill_imagery()
            self._fill_saved(self.ctx.extras.get("last_export") or {})

    def on_show(self, **kw) -> None:
        info = self.ctx.extras.get("last_export") or {}
        from . import extract

        if self.ctx.imagery is not None and not extract.imagery_in_project(self.ctx):
            self.ctx.imagery = self.ctx.area = None
        ov = getattr(self.ctx, "_review_overlays", None)
        if ov is not None:
            ov.clear()
        if not self._watching:
            self._watching = True
            prj = QgsProject.instance()
            prj.layersAdded.connect(self._layers_changed)
            prj.layersRemoved.connect(self._layers_changed)
            self.destroyed.connect(lambda *_: self._unwatch(prj))
        self._fill_imagery()
        self._fill_saved(info)

    def _unwatch(self, prj) -> None:
        for sig in (prj.layersAdded, prj.layersRemoved):
            try:
                sig.disconnect(self._layers_changed)
            except (TypeError, RuntimeError):
                pass

    def _fill_imagery(self) -> None:
        info = self.ctx.extras.get("last_export") or {}
        self.imagery.blockSignals(True)
        self.imagery.clear()
        want = info.get("imagery", "")
        from . import extract

        extract.fill_imagery_combo(self.imagery)
        cur = getattr(self.ctx, "imagery", None)
        pick = -1
        for j in range(self.imagery.count()):
            lyr = QgsProject.instance().mapLayer(self.imagery.itemData(j))
            if lyr is None:
                continue
            if (cur is not None and self.imagery.itemData(j) == getattr(cur, "layer_id", None)) or \
                    (cur is None and info.get("imagery_id") and self.imagery.itemData(j) == info["imagery_id"]):
                pick = j
                break
        if pick < 0:
            src = (getattr(cur, "source", "") or info.get("imagery_source", "")).split("|")[0]
            nm = getattr(cur, "name", "") or want
            for j in range(self.imagery.count()):
                lyr = QgsProject.instance().mapLayer(self.imagery.itemData(j))
                if lyr is not None and ((src and lyr.source().split("|")[0] == src) or lyr.name() == nm):
                    pick = j
                    break
        if pick >= 0:
            self.imagery.setCurrentIndex(pick)
        if self.imagery.count() == 0:
            self.imagery.addItem("No raster in this project")
            self.imagery.setCurrentIndex(0)
        self.imagery.blockSignals(False)

    def _fill_saved(self, info) -> None:
        n = info.get("lines", 0)
        self.saved_text.setText(f"{_plural(n, 'line', 'lines')} · {length_text(info.get('length_km', 0))} exported")
        self.saved_path.setText(info.get("path", ""))
        self.saved_path.setToolTip(info.get("path", ""))
        added = bool(info.get("layer_added", info.get("layer_id")))
        self.layer_row.setVisible(added)
        here = QgsProject.instance().mapLayer(info.get("layer_id", "") or "") is not None or not info.get("layer_id")
        self.layer_link.setText(info.get("name", ""))
        self.layer_link.setEnabled(here)
        self.layer_link.setStyleSheet(
            f"QPushButton{{border:none;color:{theme.SUCCESS if here else theme.TEXT};"
            f"text-decoration:{'underline' if here else 'none'};font-weight:{500 if here else 400};padding:0;}}")
        self.layer_tail.setText("added to map" if here else "removed from the map")
        self.lengths.set_values(info.get("by_class_km") or {})
        self._tiles()

    def _pick_imagery(self, _i: int = 0) -> None:
        """A different raster picked here is the one New area uses."""
        lid = self.imagery.currentData()
        lyr = QgsProject.instance().mapLayer(lid) if lid else None
        if not isinstance(lyr, QgsRasterLayer):
            return
        from . import extract

        info = extract.inspect_layer(lyr)
        if info.usable:
            if self.ctx.extras.get("layer_id") != lyr.id():
                self.ctx.area = None
            self.ctx.extras["layer_id"] = lyr.id()
            self.ctx.imagery = info
            from .extract import zoom_to_imagery

            zoom_to_imagery(self.ctx, info)

    def _tiles(self) -> None:
        info = self.ctx.extras.get("last_export") or {}
        used = int(info.get("tiles_used", 0))
        left = self.ctx.tiles_left()
        note = ""
        if info.get("tiles_held") is not None:
            from .extract import partial_text

            note = partial_text(used, int(info["tiles_held"]))
        elif info.get("stopped"):
            note = stopped_note(used, int(info.get("tiles_planned", 0) or 0))
        self.tiles_line.set_values(used, left, note)

    def _zoom(self) -> None:
        from . import crs_util

        info = self.ctx.extras.get("last_export") or {}
        lyr = QgsProject.instance().mapLayer(info.get("layer_id", ""))
        if lyr is None:
            return
        crs_util.zoom_to_rect(self.ctx.iface.mapCanvas(), lyr.extent(), lyr.crs(), 1.1)
