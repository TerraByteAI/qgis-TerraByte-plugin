"""Handle map selection, hover, the point and segment ring, vertex dragging, line drawing, panning and review keyboard
shortcuts."""
from __future__ import annotations

import sys
import time
import weakref
from typing import Dict, Optional

from qgis.core import QgsCsException, QgsPointXY
from qgis.gui import QgsMapTool
from qgis.PyQt.QtCore import QEvent, QObject, QPoint, Qt, pyqtSignal
from qgis.PyQt.QtWidgets import (QAbstractButton, QAbstractItemView, QAbstractSlider, QAbstractSpinBox, QApplication,
                                 QComboBox, QLineEdit, QPlainTextEdit, QTextEdit, QWidget)

KEY = Qt.Key
MOD = Qt.KeyboardModifier
_OTHER = {KEY.Key_Delete: "delete", KEY.Key_Backspace: "delete", KEY.Key_Escape: "deselect"}
_DRAW = {KEY.Key_Backspace: "draw_remove", KEY.Key_Enter: "draw_finish", KEY.Key_Return: "draw_finish"}
_RING = {KEY.Key_E: "ring_N", KEY.Key_D: "ring_E", KEY.Key_A: "ring_E", KEY.Key_Delete: "ring_S",
         KEY.Key_Backspace: "ring_S", KEY.Key_S: "ring_W", KEY.Key_Escape: "ring_close"}
_RING_PRESSES = set(_RING.values())
_RING_ACTIONS = _RING_PRESSES - {"ring_close"}
_NO_REPEAT = _RING_PRESSES | {"undo", "draw_finish"}
CLAIMED = set(_OTHER) | set(_DRAW) | set(_RING) | {KEY.Key_Z}
MAC = sys.platform == "darwin"
DRAG_PX = 4
PRESS_KEPT_S = 10.0
_SO, _KP, _KR = QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress, QEvent.Type.KeyRelease
LATE = {"delete", "undo", "draw_remove", "draw_finish"} | _RING_ACTIONS


def _plain(modifiers) -> bool:
    """True when no Ctrl, Alt or Meta is held (those stay with QGIS)."""
    mask = MOD.ControlModifier | MOD.AltModifier | MOD.MetaModifier
    return not (modifiers & mask)


def key_action(key: int, modifiers, drawing: bool = False, ring_kind: Optional[str] = None) -> Optional[str]:
    """The review action for a key press, or None when the key is not ours.

    Delete and Backspace delete, Esc deselects, Ctrl+Z (Cmd+Z on a Mac, which Qt reports as Control) undoes.  While
    drawing, Backspace removes the last point and Enter finishes the line.  While the ring is open (``ring_kind``),
    its keys run its actions and Esc closes it."""
    if key == KEY.Key_Z:
        only = modifiers & (MOD.ControlModifier | MOD.AltModifier | MOD.MetaModifier | MOD.ShiftModifier)
        return "undo" if only == MOD.ControlModifier else None
    if not _plain(modifiers) or modifiers & MOD.ShiftModifier:
        return None
    if drawing:
        return _DRAW.get(key, _OTHER.get(key))
    if ring_kind is not None and key in _RING:
        if (key == KEY.Key_D and ring_kind != "point") or (key == KEY.Key_A and ring_kind != "segment"):
            return None
        return _RING[key]
    return _OTHER.get(key)


def _is_text_entry(w) -> bool:
    if isinstance(w, (QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox)):
        return True
    if isinstance(w, QComboBox) and w.isEditable():
        return True
    return False


def _uses_keys(w) -> bool:
    """A widget that takes Delete / Backspace for itself (a text box, a list, a drop-down's type-to-find, a slider): a
    release seen without its press there is that widget's, never the review's."""
    return _is_text_entry(w) or isinstance(w, (QComboBox, QAbstractItemView, QAbstractSlider))


def nameless(ev) -> bool:
    """A key event Qt has no key for (Windows' unassigned virtual key 0xE8 and the like): key 0 or Key_unknown, no text."""
    try:
        return ev.key() in (0, KEY.Key_unknown) and not ev.text()
    except (RuntimeError, AttributeError):
        return False


class _Filter(QObject):
    def __init__(self, tool: "ReviewTool"):
        super().__init__()
        self.tool = tool
        self._down: Dict[int, tuple[float, str]] = {}
        self.late = 0

    def _ours(self, obj) -> bool:
        """The key is aimed at the map or at the panel (and not at a text box)."""
        if not isinstance(obj, QWidget) or _is_text_entry(obj):
            return False
        t = self.tool
        try:
            cv = t.canvas()
            if obj is cv or cv.isAncestorOf(obj):
                return True
            panel = getattr(t.session.ctx, "panel", None)
            return panel is not None and (obj is panel or panel.isAncestorOf(obj))
        except RuntimeError:
            return False

    def _focus(self, obj):
        """The widget the key went to first: the application's focus widget, or (QGIS not the active window) the
        focus widget of ``obj``'s window."""
        fw = QApplication.focusWidget()
        if fw is None and isinstance(obj, QWidget):
            try:
                fw = obj.window().focusWidget()
            except RuntimeError:
                fw = None
        return fw

    def eventFilter(self, obj, ev):
        typ = ev.type()
        if typ not in (_SO, _KP, _KR):
            return False
        try:
            sess = self.tool.session
            if sess.closed or not sess.keys_wanted:
                return False
            if typ != _KR and nameless(ev):
                if not self._ours(obj):
                    return False
                ev.accept()
                return True
            act = key_action(ev.key(), ev.modifiers(), self.tool.drawing, sess.ring_kind)
            key = int(ev.key())
            if ev.isAutoRepeat() and (seen := self._down.get(key)) is not None and seen[1] in _RING_PRESSES:
                act = seen[1]
            if typ == _KR:
                return self._released(obj, ev, act)
            if not act or not self._ours(obj):
                return False
            if typ == _SO:
                ev.accept()
                return True
            self._down[key] = time.monotonic(), act
            if ev.isAutoRepeat() and act in _NO_REPEAT:
                return True
            sess.rearm()
            self.tool.dispatch(act)
            ev.accept()
            return True
        except RuntimeError:
            return False

    def _released(self, obj, ev, act: Optional[str]) -> bool:
        """The release of a key whose press reached the review only clears it; a release without its press does
        what the press would have done (the press was eaten before any widget saw it)."""
        key = int(ev.key())
        if key not in CLAIMED or not self._ours(obj):
            return False
        if ev.isAutoRepeat():
            return act is not None
        seen = self._down.pop(key, None)
        if seen is not None and time.monotonic() - seen[0] < PRESS_KEPT_S:
            ev.accept()
            return True
        if act not in LATE:
            return False
        fw = self._focus(obj)
        if fw is None or _uses_keys(fw) or not self._ours(fw):
            return False
        if act == "draw_finish" and isinstance(fw, QAbstractButton):
            return False
        sess = self.tool.session
        if act == "undo" and not self.tool.drawing and not sess.undo_is_ours():
            ev.accept()
            return True
        self.late += 1
        sess.rearm()
        self.tool.dispatch(act)
        ev.accept()
        return True


class ReviewTool(QgsMapTool):
    """Review keys, hover, click-to-pick, vertex drag, drawing and pan."""

    action = pyqtSignal(str)
    drawing_changed = pyqtSignal()

    _trb = True

    def __init__(self, canvas, session):
        super().__init__(canvas)
        self.session = session
        self._filter = _Filter(self)
        self._installed = False
        self._targets = []
        self._right_press: Optional[QPoint] = None
        self._right_dragged = False
        self._press: Optional[QPoint] = None
        self._vertex_press: Optional[tuple[int, int]] = None
        self._dragging = False
        self.drawing = False
        self._draw_class = 2
        self._extension_class: Optional[int] = None
        self.draw_points: list[QgsPointXY] = []
        self._draw_snaps = []
        self.extension: Optional[tuple[int, bool]] = None
        self._draw_cursor: Optional[tuple[QPoint, bool]] = None
        self._draw_last_click: Optional[QPoint] = None

    def activate(self) -> None:
        super().activate()
        if not self._installed:
            app = QApplication.instance()
            if app is not None:
                app.focusChanged.connect(self._focus_changed)
                self._installed = True
        self._watch(self.canvas())
        panel = getattr(self.session.ctx, "panel", None)
        self._watch(panel)
        fw = QApplication.focusWidget()
        if not (panel is not None and isinstance(fw, QWidget) and (fw is panel or panel.isAncestorOf(fw))):
            self.canvas().setFocus()
        self._watch(QApplication.focusWidget())
        self._emit_state(True)

    def deactivate(self) -> None:
        self.cancel_drag()
        self.cancel_drawing()
        super().deactivate()
        try:
            wanted = self.session.keys_wanted and not self.session.closed
        except RuntimeError:
            wanted = False
        if not wanted:
            self.release()
        else:
            try:
                self.session.deselect()
                self.session.hover_line(None)
            except RuntimeError:
                pass
        self._press, self._dragging = None, False
        self._emit_state(False)

    def _emit_state(self, active: bool) -> None:
        """The session can already be gone when QGIS deactivates the tool (panel or project closed mid-review)."""
        try:
            self.session.tool_state.emit(active)
        except RuntimeError:
            pass

    def _focus_changed(self, _old, new) -> None:
        self._watch(new)
        try:
            panel = getattr(self.session.ctx, "panel", None)
            if panel is not None and isinstance(new, QWidget) and (new is panel or panel.isAncestorOf(new)):
                self.session.rearm()
        except RuntimeError:
            pass

    def _watch(self, w) -> None:
        """Put the filter on ``w`` (the canvas, the panel, the focus widget) when it is the map or in the panel, and
        leave the others."""
        if w is None or not isinstance(w, QWidget):
            return
        try:
            if any(r() is w for r in self._targets):
                return
            if not self._filter._ours(w):
                return
            w.installEventFilter(self._filter)
            w.setProperty("_trb_key_watched", True)
            self._targets.append(weakref.ref(w))
        except RuntimeError:
            pass

    def release(self) -> None:
        self._right_press = None
        self.cancel_drawing()
        if self._installed:
            app = QApplication.instance()
            try:
                if app is not None:
                    app.focusChanged.disconnect(self._focus_changed)
            except (RuntimeError, TypeError):
                pass
            self._installed = False
        targets, self._targets = self._targets, []
        for ref in targets:
            w = ref()
            if w is None:
                continue
            try:
                w.removeEventFilter(self._filter)
                w.setProperty("_trb_key_watched", None)
            except RuntimeError:
                pass

    def is_active(self) -> bool:
        return self.canvas().mapTool() is self

    def dispatch(self, name: str) -> None:
        try:
            if self.drawing:
                if name == "deselect":
                    self.cancel_drawing()
                elif name in ("draw_remove", "undo"):
                    self._remove_draw_point()
                elif name == "draw_finish":
                    self.finish_drawing()
                return
            if self._vertex_press is not None and self._dragging:
                if name in ("deselect", "undo"):
                    self.cancel_drag()
                    return
                if name == "delete":
                    return
            if name == "ring_close":
                self.session.hide_ring()
                return
            if name in _RING_ACTIONS:
                self.session.activate_ring(name[-1])
                return
            self.action.emit(name)
            self.session.handle_action(name)
        except RuntimeError:
            return

    def keyPressEvent(self, e) -> None:
        act = key_action(e.key(), e.modifiers(), self.drawing, self.session.ring_kind)
        if act is None:
            e.ignore()
            return
        e.accept()
        self.dispatch(act)

    @property
    def draw_class(self) -> int:
        return self._extension_class or self._draw_class

    def default_draw_class(self) -> Optional[int]:
        selected = self.session.selected_line()
        preferred = [selected["class_id"] if selected is not None else None, self.session.last_draw_class, 2]
        return next((cid for cid in preferred + list(self.session.class_on)
                     if self.session.class_on.get(cid, False)), None)

    def start_drawing(self, class_id: Optional[int] = None) -> None:
        if self.drawing or self.session.closed:
            return
        class_id = class_id if self.session.class_on.get(class_id, False) else self.default_draw_class()
        if class_id is None:
            return
        if not self.is_active():
            self.session.rearm(force=True)
            if not self.is_active():
                return
        self.cancel_drag()
        self.session.hide_ring()
        self.session.hover_vertex(None)
        self.session.hover_line(None)
        self._press, self._dragging = None, False
        self._draw_class = class_id
        self.drawing = True
        self.canvas().setCursor(Qt.CursorShape.CrossCursor)
        self.drawing_changed.emit()

    def start_drawing_from_ring(self, point: QgsPointXY, snap) -> bool:
        """Start drawing at the ring's exact point; ``snap`` names the vertex or segment it lies on."""
        if self.drawing or not self.session.can_place_draw_point(point):
            return False
        self.start_drawing(self.draw_class)
        if not self.drawing:
            return False
        self._record_draw_point(point, snap)
        return True

    def set_draw_class(self, class_id: int) -> None:
        if self.extension is None and self.session.class_on.get(class_id, False):
            self._draw_class = class_id
            if self.drawing:
                self._refresh_drawing()

    def cancel_drawing(self) -> None:
        if not self.drawing:
            return
        self.drawing = False
        self.draw_points, self._draw_snaps = [], []
        self.extension = None
        self._extension_class = None
        self._draw_cursor, self._draw_last_click = None, None
        self._press, self._dragging = None, False
        try:
            self.session.clear_draw_preview()
            self.canvas().setCursor(Qt.CursorShape.ArrowCursor)
            self.drawing_changed.emit()
        except RuntimeError:
            pass

    def finish_drawing(self) -> bool:
        if not self.drawing:
            return False
        points, snaps = self.draw_points, self._draw_snaps
        class_id, extension = self.draw_class, self.extension
        self.cancel_drawing()
        return self.session.finish_drawing(points, class_id, extension=extension, snaps=snaps)

    def _drawing_target(self):
        if self._draw_cursor is None:
            return None, None
        position, free = self._draw_cursor
        try:
            return self.session.draw_target(self.toMapCoordinates(position), self.draw_points, free=free)
        except QgsCsException:
            return None, None

    def _refresh_drawing(self) -> None:
        point, snap = self._drawing_target()
        self.session.draw_preview(self.draw_points, point, self.draw_class, snapped=point if snap else None)

    def _add_draw_point(self, e, start=False) -> None:
        position, free = QPoint(e.pos()), bool(e.modifiers() & MOD.ShiftModifier)
        try:
            point, snap = self.session.draw_target(self.toMapCoordinates(position), self.draw_points, free=free)
        except QgsCsException:
            return
        if not self.session.can_place_draw_point(point):
            return
        if start:
            self.start_drawing(self.draw_class)
            if not self.drawing:
                return
        self._draw_last_click = position
        self._draw_cursor = position, free
        self._record_draw_point(point, snap)

    def _record_draw_point(self, point: QgsPointXY, snap) -> None:
        if self.draw_points and point == self.draw_points[-1]:
            return
        if not self.draw_points:
            self.extension = self.session.draw_extension(point, snap)
            if self.extension is not None:
                line_id, _ = self.extension
                self._extension_class = self.session._displayed_lines()[line_id]["class_id"]
                self.drawing_changed.emit()
        self.draw_points.append(point)
        self._draw_snaps.append(snap)
        self.session.draw_preview(self.draw_points, None, self.draw_class, snapped=point if snap else None)

    def _remove_draw_point(self) -> None:
        if not self.draw_points:
            return
        self.draw_points.pop()
        self._draw_snaps.pop()
        self._draw_last_click = None
        if not self.draw_points and self.extension is not None:
            self.extension = None
            self._extension_class = None
            self.drawing_changed.emit()
        self._refresh_drawing()

    def cancel_drag(self) -> None:
        """Forget the handle press and any preview so its eventual release does nothing."""
        self._right_press = None
        if self._vertex_press is None:
            return
        self._press, self._vertex_press, self._dragging = None, None, False
        try:
            self.session.clear_drag_preview()
            self.session.hover_vertex(None)
            self.canvas().setCursor(Qt.CursorShape.ArrowCursor)
        except RuntimeError:
            pass

    def _hover_at(self, canvas_pt: QgsPointXY) -> None:
        index = self.session.vertex_at(canvas_pt)
        self.session.hover_vertex(index)
        if index is not None:
            self.session.hover_line(None)
            cursor = Qt.CursorShape.SizeAllCursor
        else:
            lid = self.session.pick_at(canvas_pt)
            self.session.hover_line(lid)
            cursor = Qt.CursorShape.PointingHandCursor if lid is not None else Qt.CursorShape.ArrowCursor
        self.canvas().setCursor(cursor)

    def _vertex_point(self, e, line_id: int, index: int) -> tuple[Optional[QgsPointXY], Optional[dict]]:
        """The drop position in the run CRS and the details of the vertex or segment it snapped to, if any."""
        canvas_pt = self.toMapCoordinates(e.pos())
        try:
            if not (e.modifiers() & MOD.ShiftModifier):
                snapped = self.session.snap_target(canvas_pt, line_id, index=index, details=True)
                if snapped is not None:
                    return snapped
                neighbour = self.session.neighbor_target(canvas_pt, line_id, index)
                if neighbour is not None:
                    return neighbour, None
            return self.session.canvas_point(canvas_pt), None
        except QgsCsException:
            return None, None

    def canvasPressEvent(self, e) -> None:
        if self.drawing:
            if e.button() == Qt.MouseButton.LeftButton:
                self._press, self._dragging = QPoint(e.pos()), False
            return
        if e.button() == Qt.MouseButton.RightButton:
            self._right_press, self._right_dragged = QPoint(e.pos()), False
            return
        if e.button() == Qt.MouseButton.LeftButton:
            self.cancel_drag()
            self._press, self._dragging = QPoint(e.pos()), False
            lid = self.session.selected_id()
            if lid is not None:
                index = self.session.vertex_at(self.toMapCoordinates(e.pos()))
                if index is not None:
                    self._vertex_press = lid, index

    def canvasDoubleClickEvent(self, e) -> None:
        if self.drawing:
            if e.button() == Qt.MouseButton.LeftButton:
                if self._draw_last_click is None or (e.pos() - self._draw_last_click).manhattanLength() >= DRAG_PX:
                    self._add_draw_point(e)
                self.finish_drawing()
            return
        self.session.hide_ring()
        super().canvasDoubleClickEvent(e)

    def canvasMoveEvent(self, e) -> None:
        try:
            if self._right_press is not None and e.buttons() & Qt.MouseButton.RightButton:
                if not self._right_dragged and (e.pos() - self._right_press).manhattanLength() >= DRAG_PX:
                    self._right_dragged = True
                    self.session.hide_ring()
                return
            if e.buttons() & Qt.MouseButton.LeftButton:
                if self._press is None:
                    return
                if not self._dragging:
                    if (e.pos() - self._press).manhattanLength() < DRAG_PX:
                        return
                    self._dragging = True
                    if self.drawing:
                        self._draw_cursor = None
                        self._refresh_drawing()
                    else:
                        self.session.hide_ring()
                        self.session.hover_vertex(None)
                if self._vertex_press is None:
                    self.canvas().panAction(e)
                    return
                lid, index = self._vertex_press
                point, snapped = self._vertex_point(e, lid, index)
                self.session.set_snap_point(point if snapped is not None else None)
                if point is None:
                    self.session.clear_drag_preview()
                    valid = False
                else:
                    valid = self.session.drag_preview(lid, index, point)
                self.canvas().setCursor(Qt.CursorShape.SizeAllCursor if valid else Qt.CursorShape.ForbiddenCursor)
                return
            if self.drawing:
                self._draw_cursor = QPoint(e.pos()), bool(e.modifiers() & MOD.ShiftModifier)
                self._refresh_drawing()
            else:
                self._hover_at(self.toMapCoordinates(e.pos()))
        except RuntimeError:
            return

    def canvasReleaseEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.RightButton:
            press, self._right_press = self._right_press, None
            try:
                if self.drawing:
                    self.finish_drawing()
                elif press is not None:
                    self.session.hide_ring()
                    if (not self._right_dragged and (e.pos() - press).manhattanLength() < DRAG_PX
                            and self.session.pick_at(self.toMapCoordinates(e.pos())) is None):
                        self._add_draw_point(e, start=True)
                        self.canvas().setFocus()
            except RuntimeError:
                pass
            return
        if e.button() != Qt.MouseButton.LeftButton or self._press is None:
            return
        press, was_drag, vertex_press = self._press, self._dragging, self._vertex_press
        self._press, self._vertex_press, self._dragging = None, None, False
        try:
            if not was_drag and (e.pos() - press).manhattanLength() >= DRAG_PX:
                self.session.hide_ring()
                if vertex_press is None:
                    return
                was_drag = True
            if self.drawing:
                if was_drag:
                    self.canvas().panActionEnd(e.pos())
                    self.canvas().setCursor(Qt.CursorShape.CrossCursor)
                    return
                self._add_draw_point(e)
            elif vertex_press is not None:
                lid, index = vertex_press
                if self.session.selected_id() == lid:
                    if was_drag:
                        point, snapped = self._vertex_point(e, lid, index)
                        self.session.clear_drag_preview()
                        if point is not None:
                            self.session.move_vertex(lid, index, point, snap=snapped)
                    else:
                        self.session.show_point_ring(index)
                self._hover_at(self.toMapCoordinates(e.pos()))
            elif was_drag:
                self.canvas().panActionEnd(e.pos())
                return
            else:
                self.session.select_at(self.toMapCoordinates(e.pos()))
        except RuntimeError:
            return
        self.canvas().setFocus()
