"""Manage the review layer for a run or an exported roads layer: line filters, editing, boundary stitching, export and
saving back to the source."""
from __future__ import annotations

import json
import math
import time
import weakref

from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
from qgis.core import (Qgis, QgsCoordinateReferenceSystem, QgsCsException, QgsExpressionContextUtils, QgsFeature,
                       QgsFeatureRequest, QgsField, QgsFillSymbol,
                       QgsGeometry, QgsInvertedPolygonRenderer, QgsMapLayer, QgsMarkerLineSymbolLayer,
                       QgsMarkerSymbol, QgsPointXY, QgsProject, QgsRectangle, QgsRuleBasedRenderer,
                       QgsSingleSymbolRenderer, QgsVectorLayer, QgsVectorSimplifyMethod)
from qgis.gui import QgsRubberBand
from qgis.PyQt.QtCore import QMetaType, QObject, QTimer, pyqtSignal
from qgis.PyQt.QtGui import QColor

from ...cloud.runref import RunRef
from ...core import export as export_mod
from ...core import paths as core_paths
from ...core.numbers import counted
from .. import theme
from . import boundary_cleanup, crs_util, ground
from .review_source import SOURCE_FID_FIELD, ReviewSource, is_exported_roads

GROUP_NAME = "TerraByte review"
DEBOUNCE_MS = 120
MIN_LINE_M = export_mod.MIN_LINE_M
FOREIGN_UNDO_S = 2.0
DEFAULT_OFF = (6,)
DRAW_LINE_COMMAND = "Draw line"
EXTEND_LINE_COMMAND = "Extend line"
DELETE_LINE_COMMAND = "Delete line"
DELETE_SEGMENT_COMMAND = "Delete segment"
DELETE_POINT_COMMAND = "Delete point"
ADD_POINT_COMMAND = "Add point"
SPLIT_LINE_COMMAND = "Split line"
CLEAN_BOUNDARIES_COMMAND = "Clean tile boundaries"
MOVE_VERTEX_COMMAND = "Move vertex"
MOVE_JUNCTION_COMMAND = "Move junction"
DETACH_JUNCTION_COMMAND = "Detach from junction"
POINT_COMMANDS = (MOVE_VERTEX_COMMAND, MOVE_JUNCTION_COMMAND, DETACH_JUNCTION_COMMAND)
RESELECT_ON_UNDO_COMMANDS = (*POINT_COMMANDS, DELETE_SEGMENT_COMMAND, EXTEND_LINE_COMMAND,
                            DELETE_POINT_COMMAND, ADD_POINT_COMMAND, SPLIT_LINE_COMMAND)
JUNCTION_TOLERANCE_M = 0.001
TILE_SOURCES_FIELD = "tile_sources"


def default_layer_name() -> str:
    """``Roads YYYY-MM-DD HH-MM`` in local time."""
    return export_mod.default_layer_name()


def _log(msg: str) -> None:
    """A warning in the QGIS message log (Road Extractor tab) and the plugin's own log buffer."""
    from .controller import log

    log(msg, Qgis.MessageLevel.Warning)


def _crs(s: str) -> QgsCoordinateReferenceSystem:
    c = QgsCoordinateReferenceSystem(s)
    if not c.isValid():
        c = QgsCoordinateReferenceSystem.fromWkt(s)
    return c


def _line_parts(geom: QgsGeometry) -> List[List[QgsPointXY]]:
    """Extract the polylines from a single-part or multipart line geometry."""
    if geom is None or geom.isNull() or geom.isEmpty():
        return []
    return geom.asMultiPolyline() if geom.isMultipart() else [geom.asPolyline()]


def _vertex_markers() -> QgsMarkerLineSymbolLayer:
    markers = QgsMarkerLineSymbolLayer(False)
    markers.setPlacements(Qgis.MarkerLinePlacement.Vertex)
    dot = QgsMarkerSymbol.createSimple({"name": "circle", "color": theme.TEXT,
                                        "outline_color": theme.LINE_CASING, "size": "6", "outline_width": "1"})
    dot.setOutputUnit(Qgis.RenderUnit.Pixels)
    markers.setSubSymbol(dot)
    markers.setRenderingPass(len(theme.LINE_PALETTE) + 1)
    return markers


class ReviewSession(QObject):
    changed = pyqtSignal()
    tool_state = pyqtSignal(bool)
    selection_changed = pyqtSignal(int)
    line_deleted = pyqtSignal(int)
    line_restored = pyqtSignal()
    stitch_undone = pyqtSignal()
    vertex_refused = pyqtSignal()
    vertex_state_changed = pyqtSignal()
    closing = pyqtSignal()
    lost = pyqtSignal()

    @classmethod
    def from_layer(cls, ctx, layer: QgsVectorLayer):
        if not is_exported_roads(layer):
            raise ValueError("Choose a roads layer with an integer class_id field.")
        return cls(ctx, {}, source=ReviewSource(layer))

    def __init__(self, ctx, result: Dict[str, Any], summary: Optional[Dict[str, Any]] = None, *, source=None):
        super().__init__()
        self.ctx = ctx
        self.source = source or ReviewSource()
        self.edit_mode = self.source.layer is not None
        self.result = result
        self.summary = dict(summary or {})
        if self.edit_mode:
            record = self.source.run_record or {}
            self.run_id = record.get("run_id") or ""
            try:
                ref = RunRef.from_client_ref(record.get("client_ref"))
            except (TypeError, ValueError):
                ref = None
        else:
            self.run_id = result.get("run_id") or self.summary.get("run_id") or ""
            ref = RunRef.from_client_ref(result.get("client_ref"))
            if ref is None:
                raise ValueError("This run has no map reference (client_ref), so its lines can't be placed on the map.")
            self.source.run_record = {"client_ref": ref.to_client_ref(), "run_id": self.run_id}
        self._run_crs = _crs(ref.crs) if ref else None
        if self.edit_mode and self._run_crs is not None and not self._run_crs.isValid():
            ref = self._run_crs = None
        self.ref = ref
        self.crs = self.source.layer.crs() if self.edit_mode else self._run_crs
        self._run_to_layer = crs_util.transformer(self._run_crs, self.crs)
        self._layer_to_run = crs_util.transformer(self.crs, self._run_crs)
        self.gsd = float(ref.gsd_m or 0.5) if ref else 0.5
        result_summary = result.get("summary") or {}
        used = result_summary.get("tiles_used", self.summary.get("tiles_used"))
        self.tiles_used = int(used or 0)
        self.n_tiles = ref.rows * ref.cols if ref else 0
        run = getattr(ctx, "run", None)
        mine = not self.edit_mode and run is not None and bool(self.run_id) and getattr(run, "run_id", None) == self.run_id
        self.run_state = str(getattr(run, "state", "done")) if mine else "done"
        self.stopped = self.run_state in ("stopped", "failed")
        self.tiles_charged = int(run.tiles_charged) if mine else (self.tiles_used or self.n_tiles)
        self.tiles_planned = int(getattr(run, "tiles_total", 0) or 0) if mine else 0
        self.tiles_ran = int(getattr(run, "tiles_done", 0) or 0) if mine else 0
        tiles = getattr(getattr(run, "area", None), "tiles", None) if mine else None
        self._tile_cells = tuple(tiles) if tiles is not None else None
        self._boundary_cells = {cell for line in result.get("lines") or []
                                for cell in self._line_tiles(line.get("tiles"))}
        if self._tile_cells is not None:
            self._boundary_cells.intersection_update(self._tile_cells)
        if mine:
            self._boundary_cells.difference_update(getattr(run, "empty_tiles", ()))
        self._tile_grid_geom: Optional[QgsGeometry] = None
        self._boundary_edits: Optional[List[boundary_cleanup.BoundaryEdit]] = None
        self._boundary_gap_m: Optional[float] = None
        self._boundary_originals: Dict[int, Dict[tuple, Dict[int, Dict[str, Any]]]] = {}
        self._boundary_view: Optional[Dict[int, Dict[str, Any]]] = None
        self._boundary_cached_view: Optional[Dict[int, Dict[str, Any]]] = None
        self._boundary_cached_source = None
        self.show_vertices = True
        self.show_tile_grid = self.has_tile_grid
        self._display_active = True
        held = self.summary.get("tiles_held", result_summary.get("tiles_held"))
        self.tiles_held: Optional[int] = int(held) if isinstance(held, int) and not isinstance(held, bool) else None
        self.partial = self.tiles_held is not None and self.tiles_held < self.tiles_charged
        self.tiles_inferred = self.tiles_used if used is not None else self.tiles_held
        if self.tiles_inferred is None and mine:
            self.tiles_inferred = getattr(run, "tiles_decoded", self.tiles_ran)
        self.layer_name = self.source.layer.name() if self.edit_mode else default_layer_name()
        self.class_on: Dict[int, bool] = {c: self.edit_mode or c not in DEFAULT_OFF for c in range(1, 8)}
        self._saved_class_on = dict(self.class_on)
        self.export_name = default_layer_name()
        self.export_name_edited = False
        self.export_format = "GeoPackage"
        self.export_add_to_map = True
        self.export_folder = str(export_mod.default_folder(QgsProject.instance().fileName()))
        self.export_folder_edited = False
        self.last_draw_class: Optional[int] = None
        self._selected: Optional[int] = None
        self._selected_segment: Optional[int] = None
        self._hover: Optional[int] = None
        self._bands: Dict[str, List[QgsRubberBand]] = {}
        self._vertex_hover: Optional[int] = None
        self._drag_geometry: Optional[QgsGeometry] = None
        self._drag_geometries: Dict[int, QgsGeometry] = {}
        self.ring_kind: Optional[str] = None
        self.ring_index: Optional[int] = None
        self.ring_point: Optional[QgsPointXY] = None
        self.ring_hint = ""
        self._drag_inside = True
        self._snap_point: Optional[QgsPointXY] = None
        self._vertex_area = self._vertex_area_engine = None
        self._boundary_show_stitched = True
        self._rolling_back_stitch = False
        self._stack_index = 0
        self._move_lines: Dict[int, int] = {}
        self._move_selection: Optional[int] = None
        self._canvas_hooked = False
        self.step = "keep"
        self.handler = None
        self.closed = False
        self._dirty = True
        self._unsaved_edits = False
        self._lines: Dict[int, Dict[str, Any]] = {}
        self.tool = None
        self.prev_tool = None
        self.keys_wanted = False
        self._own_edit = False
        self._foreign_undo_at = -1e9
        self.group = None
        self.layers: Dict[str, QgsVectorLayer] = {}
        self._deb = QTimer(self)
        self._deb.setSingleShot(True)
        self._deb.setInterval(DEBOUNCE_MS)
        self._deb.timeout.connect(self._apply_filters)
        self._clip = self._area_clip()
        self._build_layers()
        self._line_simplification = self.layer.simplifyMethod()
        self._review_node.visibilityChanged.connect(self._sync_boundary_visibility)
        if self._boundary_node is not None:
            self._boundary_node.visibilityChanged.connect(self._sync_boundary_visibility)
        self._layer_ids = [layer.id() for layer in list(self.layers.values()) + [self.layer]]
        self._watch_removal()
        if self.edit_mode:
            self._load_layer_lines()
            self.source.remember_lines(self.lines.values())
        else:
            self._load_lines(self._clip_lines(result.get("lines") or []))
        self._begin_editing()
        if self.edit_mode:
            self.source.layer.editingStarted.connect(self._layer_changed)
            self.source.layer.editingStopped.connect(self._layer_changed)
        self._apply_filters()
        self._hook_canvas()
        self.source.set_visible(False)

    def _area_clip(self) -> Optional[QgsGeometry]:
        """The drawn area (inside the raster), widened by one pixel.  Lines can also come back over the black
        padding that fills the grid beyond the raster edge; everything outside this area is dropped."""
        wkt = self.ref.area_wkt if self.ref else ""
        if not wkt:
            return None
        g = QgsGeometry.fromWkt(wkt)
        if g.isNull() or g.isEmpty():
            return None
        self._area_exact = g
        return self._in_layer_crs(g.buffer(abs(self.ref.pixel_size), 4))


    def _clip_lines(self, lines: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Clip every line to the drawn area; a line cut into pieces keeps its id on the first piece."""
        clip = self._clip
        if clip is None:
            return lines
        out: List[Dict[str, Any]] = []
        next_id = max([int(line["id"]) for line in lines] + [0]) + 1
        for ln in lines:
            pts = ln["points"]
            g = QgsGeometry.fromPolylineXY(self.to_map(pts))
            if clip.contains(g):
                out.append(ln)
                continue
            inter = g.intersection(clip)
            if inter.isNull() or inter.isEmpty():
                continue
            parts = []
            for sub in inter.asGeometryCollection():
                if sub.type() != Qgis.GeometryType.Line:
                    continue
                if sub.isMultipart():
                    parts.extend(sub.asMultiPolyline())
                else:
                    parts.append(sub.asPolyline())
            first = True
            for part in parts:
                if len(part) < 2:
                    continue
                px = [list(self.ref.map_to_pixel(p.x(), p.y())) for p in part]
                new = dict(ln)
                new["points"] = px
                if not first:
                    new["id"] = next_id
                    next_id += 1
                out.append(new)
                first = False
        return out

    def to_map(self, pts) -> List[QgsPointXY]:
        coords = (self.ref.pixel_to_map(x, y) for x, y in pts) if self.ref else pts
        points = [QgsPointXY(x, y) for x, y in coords]
        return [self._run_to_layer.transform(p) for p in points] if self._run_to_layer else points

    def to_px(self, pts) -> np.ndarray:
        coords = self._measurement_coords(pts)
        return np.array([self.ref.map_to_pixel(x, y) for x, y in coords] if self.ref else coords, float)

    def px_len_m(self, px: np.ndarray) -> float:
        """True ground metres of a pixel path: measured on the ellipsoid for a geographic or Web Mercator run CRS
        (pixel sizes differ east-west and north-south there), planar in metres otherwise."""
        coords = (self.ref.pixel_to_map(x, y) for x, y in px) if self.ref else px
        return ground.line_length_m(coords, self._run_crs or self.crs)

    def _measurement_coords(self, points):
        if self._layer_to_run:
            points = (self._layer_to_run.transform(p) for p in points)
        return [(p.x(), p.y()) for p in points]

    def line_length_m(self, points) -> float:
        return ground.line_length_m(self._measurement_coords(points), self._run_crs or self.crs)

    def _in_layer_crs(self, geometry: QgsGeometry) -> QgsGeometry:
        if self._run_to_layer:
            geometry.transform(self._run_to_layer)
        return geometry

    def _uri(self, geom: str, fields: str) -> str:
        return f"{geom}?crs={self.crs.authid() or self.crs.toWkt()}&{fields}"

    def _register_transform(self) -> None:
        """When the run's coordinate system differs from the project's, record QGIS's default transformation
        between them in the project, so that reopening a project saved during the review never asks
        "Select Transformation" about a plugin layer.  Only when none is recorded yet; best effort."""
        try:
            from qgis.core import QgsCoordinateTransform, QgsDatumTransform

            prj = QgsProject.instance()
            src, dst = self.crs, prj.crs()
            if not src.isValid() or not dst.isValid() or src == dst:
                return
            tc = prj.transformContext()
            if tc.hasTransform(src, dst):
                return
            ops = [o for o in QgsDatumTransform.operations(src, dst) if o.isAvailable]
            if not ops:
                return
            tc.addCoordinateOperation(src, dst, ops[0].proj)
            prj.setTransformContext(tc)
        except Exception:  # nosec B110
            pass

    def _build_layers(self) -> None:
        prj = QgsProject.instance()
        self._register_transform()
        fields = ("field=line_id:integer&field=class:string&field=class_id:integer&field=length_m:double"
                  f"&field={TILE_SOURCES_FIELD}:string")
        self.layer = QgsVectorLayer(self._uri("LineString", fields), self.layer_name + " (review)", "memory")
        if self.edit_mode:
            self.layer.dataProvider().addAttributes([QgsField(SOURCE_FID_FIELD, QMetaType.Type.LongLong)])
            self.layer.updateFields()
        self.layer.setCustomProperty("terrabyte_roads/review", True)
        prj.addMapLayer(self.layer, False)
        root = prj.layerTreeRoot()
        self._review_node = root.insertLayer(0, self.layer)
        self._boundary_node = None
        self._line_layers = [self.layer]
        if not self.edit_mode:
            comparison = QgsVectorLayer(self._uri("LineString", fields), "Road boundary comparison", "memory")
            comparison.setReadOnly(True)
            comparison.setCustomProperty("terrabyte_roads/review", True)
            prj.addMapLayer(comparison, False)
            self._boundary_node = root.insertLayer(1, comparison)
            self._boundary_node.setItemVisibilityChecked(False)
            self.layers["boundary_comparison"] = comparison
            self._line_layers.append(comparison)
        for layer in self._line_layers:
            self._style_lines(layer)
        self.area_geom = QgsGeometry()
        if self.ref is None:
            return
        self.group = root.insertGroup(0, GROUP_NAME)
        area = getattr(self, "_area_exact", None)
        if area is None:
            x0, y0, _, _ = self.ref.tile_rect_map(self.ref.rows - 1, 0)
            _, _, x1, y1 = self.ref.tile_rect_map(0, self.ref.cols - 1)
            area = QgsGeometry.fromRect(QgsRectangle(x0, y0, x1, y1))
        self._run_area = area
        area = self._in_layer_crs(QgsGeometry(area))
        self.area_geom = area
        edge = QgsVectorLayer(self._uri("Polygon", "field=id:integer"), "Area edge", "memory")
        f = QgsFeature(edge.fields())
        f.setGeometry(area)
        edge.dataProvider().addFeatures([f])
        edge.setRenderer(QgsSingleSymbolRenderer(QgsFillSymbol.createSimple(
            {"color": "0,0,0,0", "outline_color": "247,245,251,102", "outline_width": "0.26"})))
        dim = QgsVectorLayer(self._uri("Polygon", "field=id:integer"), "Outside dimmed", "memory")
        f = QgsFeature(dim.fields())
        f.setGeometry(area)
        dim.dataProvider().addFeatures([f])
        inner = QgsSingleSymbolRenderer(QgsFillSymbol.createSimple({"color": "7,8,10,128", "outline_style": "no"}))
        dim.setRenderer(QgsInvertedPolygonRenderer(inner))
        self.layers.update(edge=edge, dim=dim)
        for lyr in (edge, dim):
            prj.addMapLayer(lyr, False)
            self.group.addLayer(lyr)
            lyr.setCustomProperty("terrabyte_roads/review", True)
        self.group.setCustomProperty("terrabyte_roads/review", True)

    def _watch_removal(self) -> None:
        prj = QgsProject.instance()
        prj.layersWillBeRemoved.connect(self._on_layers_removed)
        prj.layerTreeRoot().removedChildren.connect(self._on_children_removed)

    def _unwatch_removal(self) -> None:
        prj = QgsProject.instance()
        for sig, slot in ((prj.layersWillBeRemoved, self._on_layers_removed),
                          (prj.layerTreeRoot().removedChildren, self._on_children_removed)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass

    def _ours_leaving(self) -> bool:
        return self.closed

    def _on_layers_removed(self, ids) -> None:
        if self._ours_leaving() or not set(ids) & {*self._layer_ids, self.source.layer_id}:
            return
        self._announce_lost()

    def _on_children_removed(self, *_a) -> None:
        if self._ours_leaving() or self.group is None:
            return
        try:
            gone = self.group not in QgsProject.instance().layerTreeRoot().children()
        except RuntimeError:
            gone = True
        if gone:
            self._announce_lost()

    def _announce_lost(self) -> None:
        if getattr(self, "_lost_sent", False):
            return
        self._lost_sent = True
        self.clear_boundary_preview()
        QTimer.singleShot(0, lambda: None if self.closed else self.lost.emit())

    def _begin_editing(self) -> None:
        self._ensure_editing()
        for sig in (self.layer.attributeValueChanged, self.layer.featuresDeleted, self.layer.featureAdded,
                    self.layer.geometryChanged, self.layer.afterRollBack, self.layer.undoStack().indexChanged):
            sig.connect(self._mark_dirty)
            sig.connect(self._layer_changed)
        self.layer.undoStack().indexChanged.connect(self._stack_moved)
        for sig in (self.layer.attributeValueChanged, self.layer.featuresDeleted, self.layer.featureAdded,
                    self.layer.geometryChanged, self.layer.afterCommitChanges, self.layer.afterRollBack):
            sig.connect(self._set_unsaved)
        self.layer.editingStopped.connect(self._resume_editing)

    def _set_unsaved(self, *_args) -> None:
        if not self.closed:
            self._unsaved_edits = True

    def _resume_editing(self) -> None:
        if not self.closed:
            self._ensure_editing()

    def _ensure_editing(self) -> bool:
        return self.layer.isEditable() or self.layer.startEditing()

    def _stack_moved(self, *_a) -> None:
        self.hide_ring()
        stack = self.layer.undoStack()
        previous, self._stack_index = self._stack_index, stack.index()
        if not self._own_edit:
            self._foreign_undo_at = time.monotonic()
        if self._stack_index < previous:
            commands = [stack.command(i).text() for i in range(self._stack_index, min(previous, stack.count()))]
            if CLEAN_BOUNDARIES_COMMAND in commands:
                if not self._rolling_back_stitch:
                    self._boundary_show_stitched = False
                    self.stitch_undone.emit()
            elif len(commands) == 1 and commands[0] in RESELECT_ON_UNDO_COMMANDS:
                self._move_selection = self._move_lines.get(self._stack_index)
                self._select_moved_line(self._move_selection)

    def undo_is_ours(self) -> bool:
        """True when nothing but the review moved its layer's undo stack in the last ``FOREIGN_UNDO_S`` seconds.  A
        Ctrl+Z whose press QGIS's own Undo took (it then acts on this layer) must not be undone a second time on its
        release."""
        return time.monotonic() - self._foreign_undo_at > FOREIGN_UNDO_S

    def _layer_changed(self, *a) -> None:
        """Whatever changed the review layer (the plugin's delete, its Undo, QGIS's Edit > Undo): tell the panel one
        turn later, once, so its counts are read from the layer again."""
        if getattr(self, "_change_pending", False) or self.closed:
            return
        self._change_pending = True
        ref = weakref.ref(self)

        def fire():
            me = ref()
            if me is None:
                return
            me._change_pending = False
            try:
                if me.closed:
                    return
                me._dirty = True
                me._check_selection()
                me._refresh_bands()
                me.changed.emit()
                if me._move_selection is not None:
                    line_id, me._move_selection = me._move_selection, None
                    if me.ring_kind is None:
                        me._select_moved_line(line_id)
            except Exception:  # nosec B110
                pass
        QTimer.singleShot(0, fire)

    def _mark_dirty(self, *a) -> None:
        if self.closed:
            return
        if self._own_edit:
            self.hide_ring()
        else:
            self._cancel_drag()
        self._clear_segment()
        self._dirty = True
        self.clear_boundary_preview()
        self._deb.start()

    def _style_lines(self, layer: QgsVectorLayer, variables: bool = True) -> None:
        """One rule per class with the palette's symbol (theme.line_symbol: dark casing under the coloured line, in
        screen pixels).  The review layer filters through its layer variables; the exported layer (``variables``
        False) shows every line.  Symbol levels draw all casings before any line, so joins have no dark seam."""
        vis = (f"\"length_m\" >= {MIN_LINE_M} AND strpos(@trb_classes, '|' || \"class_id\" || '|') > 0"
               if variables else "TRUE")
        if variables:
            vis = f"@trb_review_visible AND {vis}"
        root = QgsRuleBasedRenderer.Rule(None)
        for cid, _k, name, _colour in theme.CLASSES:
            symbol = theme.line_symbol(cid)
            if variables and self.show_vertices and self._display_active:
                symbol.appendSymbolLayer(_vertex_markers())
                symbol.setClipFeaturesToExtent(False)
            rule = QgsRuleBasedRenderer.Rule(symbol, 0, 0, f"\"class_id\" = {cid} AND {vis}", name)
            root.appendChild(rule)
        renderer = QgsRuleBasedRenderer(root)
        renderer.setUsingSymbolLevels(True)
        layer.setRenderer(renderer)
        if variables:
            self._push_variables(layer)

    def _push_variables(self, layer: QgsVectorLayer) -> None:
        on = "|" + "|".join(str(c) for c, v in self.class_on.items() if v) + "|"
        QgsExpressionContextUtils.setLayerVariable(layer, "trb_classes", on)
        QgsExpressionContextUtils.setLayerVariable(layer, "trb_review_visible",
                                                   int((layer is self.layer) == (self._boundary_view is None)))


    @staticmethod
    def unique_lines(lines: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Deduplicate line geometry while retaining source tile provenance."""
        seen, ids, out, nxt = set(), set(), [], max([int(line["id"]) for line in lines] + [0]) + 1
        for ln in lines:
            pts = tuple((round(float(p[0]), 3), round(float(p[1]), 3)) for p in ln["points"])
            key = (int(ln["class_id"]), min(pts, pts[::-1]))
            if key in seen:
                continue
            seen.add(key)
            if int(ln["id"]) in ids:
                ln = dict(ln)
                ln["id"] = nxt
                nxt += 1
            ids.add(int(ln["id"]))
            out.append(ln)
        return out

    def _load_lines(self, lines: List[Dict[str, Any]]) -> None:
        lines = self.unique_lines(lines)
        feats = []
        for ln in lines:
            f = QgsFeature(self.layer.fields())
            pts = np.asarray(ln["points"], float)
            length = self.px_len_m(pts)
            if length < MIN_LINE_M:
                continue
            f.setGeometry(QgsGeometry.fromPolylineXY(self.to_map(pts)))
            cid = int(ln["class_id"])
            tiles = self._line_tiles(ln.get("tiles"))
            f.setAttributes([int(ln["id"]), theme.CLASS_NAMES.get(cid, f"class_{cid}"), cid, round(length, 2),
                             json.dumps(tiles)])
            feats.append(f)
        self.layer.dataProvider().addFeatures(feats)
        self._next_id = max([int(line["id"]) for line in lines] + [0]) + 1
        self._dirty = True

    def _load_layer_lines(self) -> None:
        """Load the source layer's classified features as review lines; each gets its own edit ID and keeps its source
        feature ID."""
        features = []
        for line_id, original in enumerate(self.source.loaded_features.values(), start=1):
            geom = original.geometry()
            if geom.isMultipart():
                parts = geom.asGeometryCollection()
                if len(parts) == 1:
                    geom = parts[0]
            length = sum(self.line_length_m(part) for part in _line_parts(geom))
            cid = int(original["class_id"])
            feature = QgsFeature(self.layer.fields())
            feature.setGeometry(geom)
            feature.setAttributes([line_id, theme.CLASS_NAMES[cid], cid, round(length, 2), "[]", original.id()])
            features.append(feature)
        self.layer.dataProvider().addFeatures(features)
        self.layer.updateExtents(force=True)
        self._next_id = len(features) + 1

    def _line_tiles(self, tiles) -> tuple[tuple[int, int], ...]:
        if self.ref is None or not isinstance(tiles, (list, tuple)):
            return ()
        cells = set()
        for cell in tiles:
            if not isinstance(cell, (list, tuple)) or len(cell) != 2:
                continue
            r, c = cell
            if type(r) is int and type(c) is int and 0 <= r < self.ref.rows and 0 <= c < self.ref.cols:
                cells.add((r, c))
        return tuple(sorted(cells))

    @property
    def lines(self) -> Dict[int, Dict[str, Any]]:
        if self._dirty:
            fresh = {}
            try:
                for f in self.layer.getFeatures():
                    try:
                        lid, cid, length = int(f["line_id"]), int(f["class_id"]), float(f["length_m"])
                    except (TypeError, ValueError):
                        continue
                    if cid not in theme.CLASS_NAMES or not math.isfinite(length):
                        continue
                    g = QgsGeometry(f.geometry())
                    sources = f[TILE_SOURCES_FIELD]
                    try:
                        tiles = self._line_tiles(json.loads(sources)) if isinstance(sources, str) else ()
                    except json.JSONDecodeError:
                        tiles = ()
                    fresh[lid] = {"fid": f.id(), "line_id": lid, "class_id": cid,
                                  "length_m": length, "geom": g, "bbox": g.boundingBox(), "tiles": tiles}
                    if self.edit_mode:
                        source_fid = f[SOURCE_FID_FIELD]
                        fresh[lid]["source_fid"] = source_fid if isinstance(source_fid, int) else None
            except RuntimeError:
                self._announce_lost()
                self._dirty = False
                return self._lines
            self._lines = fresh
            self._dirty = False
        return self._lines

    def set_class_on(self, cid: int, on: bool) -> None:
        self._clear_segment()
        self.class_on[int(cid)] = bool(on)
        self._boundary_edits = None
        self._cancel_drag()
        self._check_selection()
        self.changed.emit()
        self._deb.start()

    def _check_selection(self) -> None:
        """Clear selection and hover when their lines are no longer visible."""
        lines = self._displayed_lines()
        ln = lines.get(self._selected) if self._selected is not None else None
        if self._selected is not None and (ln is None or not self.visible(ln)):
            self.deselect()
        ln = lines.get(self._hover) if self._hover is not None else None
        if self._hover is not None and (ln is None or not self.visible(ln)):
            self.hover_line(None)

    def _apply_filters(self) -> None:
        """Push the filter state to the renderer (debounced: the map follows ~120 ms after the last change)."""
        if self.closed:
            return
        try:
            for layer in self._line_layers:
                self._push_variables(layer)
                layer.triggerRepaint()
        except RuntimeError:
            self._announce_lost()

    def visible(self, ln) -> bool:
        return ln["length_m"] >= MIN_LINE_M and self.class_on.get(ln["class_id"], True)

    def visible_lines(self) -> List[Dict[str, Any]]:
        return [line for line in self.lines.values() if self.visible(line)]

    @property
    def hidden_line_count(self) -> int:
        return sum(not self.class_on[line["class_id"]] for line in self.lines.values())

    @property
    def kept_unclassified_count(self) -> int:
        return self.source.kept_unclassified_count

    @property
    def has_tile_grid(self) -> bool:
        return self.ref is not None

    def set_show_vertices(self, on: bool) -> None:
        if self.show_vertices != on:
            self.show_vertices = on
            self._refresh_vertex_style()

    def set_show_tile_grid(self, on: bool) -> None:
        if self.show_tile_grid != on:
            self.show_tile_grid = on
            self._refresh_tile_grid()

    def refresh_display(self) -> None:
        """Refresh the map's vertex and tile-grid overlays."""
        self._refresh_vertex_style()
        self._refresh_tile_grid()

    def set_display_active(self, active: bool) -> None:
        if self._display_active != active:
            self._display_active = active
            if not active:
                self._cancel_drag()
                self.clear_boundary_preview()
            if self.show_vertices:
                self._refresh_vertex_style()
            if self.show_tile_grid:
                self._refresh_tile_grid()

    def _refresh_vertex_style(self) -> None:
        if self.closed:
            return
        simplify = QgsVectorSimplifyMethod(self._line_simplification)
        if self.show_vertices and self._display_active:
            simplify.setSimplifyHints(Qgis.VectorRenderingSimplificationFlag.NoSimplification)
        for layer in self._line_layers:
            layer.setSimplifyMethod(simplify)
            self._style_lines(layer)
            layer.triggerRepaint()
        self._refresh_bands()

    def _tile_grid(self) -> QgsGeometry:
        if self._tile_grid_geom is None:
            cells = self._tile_cells
            area = getattr(self, "_area_exact", None)
            if cells is None and area is not None:
                engine = QgsGeometry.createGeometryEngine(area.constGet())
                engine.prepareGeometry()
            else:
                engine = None
            if cells is None:
                cells = ((r, c) for r in range(self.ref.rows) for c in range(self.ref.cols))
            rects = []
            for r, c in cells:
                tile = QgsGeometry.fromRect(QgsRectangle(*self.ref.tile_rect_map(r, c)))
                if engine is None or engine.intersects(tile.constGet()):
                    rects.append(tile)
            self._tile_grid_geom = self._in_layer_crs(QgsGeometry.collectGeometry(rects))
        return self._tile_grid_geom

    def _refresh_tile_grid(self) -> None:
        if self.closed:
            return
        bands = self._bands.get("tile_grid")
        if not (self.show_tile_grid and self._display_active and self.has_tile_grid):
            if bands:
                bands[0].hide()
            return
        grid = self._tile_grid()
        if grid.isEmpty():
            return
        if bands:
            band = bands[0]
        else:
            band = QgsRubberBand(self.canvas(), Qgis.GeometryType.Polygon)
            colour = QColor(theme.ACCENT)
            colour.setAlpha(164)
            band.setStrokeColor(colour)
            band.setFillColor(QColor(0, 0, 0, 0))
            band.setWidth(1)
            band.setZValue(-1)
            self._bands["tile_grid"] = [band]
        band.setToGeometry(grid, self.crs)
        band.show()

    def counts(self) -> Dict[str, Any]:
        ls = list(self.lines.values())
        valid = [line for line in ls if line["length_m"] >= MIN_LINE_M]
        km_by = {c: 0.0 for c in range(1, 8)}
        n_by = {c: 0 for c in range(1, 8)}
        for line in valid:
            km_by[line["class_id"]] = km_by.get(line["class_id"], 0.0) + line["length_m"] / 1000.0
            n_by[line["class_id"]] = n_by.get(line["class_id"], 0) + 1
        vis = [line for line in valid if self.class_on.get(line["class_id"], True)]
        return {"total": len(ls),
                "km_by_class": km_by, "lines_by_class": n_by,
                "lines": len(vis), "km": sum(line["length_m"] for line in vis) / 1000.0,
                "all_by_class": {c: sum(1 for line in ls if line["class_id"] == c) for c in range(1, 8)}}

    @property
    def tiles_count(self) -> int:
        """Tiles this run was charged (the service's figure, also after a stop); the grid size when unknown."""
        return self.tiles_charged

    def tiles_words(self) -> str:
        """``3 tiles`` or, after a stopped or failed run, ``3 tiles charged``."""
        if self.partial:
            return counted(int(self.tiles_held), "tile", "tiles")
        n = self.tiles_charged
        return counted(n, "tile", "tiles") + (" charged" if self.stopped else "")

    @property
    def boundary_auto_gap_m(self) -> float:
        return boundary_cleanup.auto_gap_m(self.ref) if not self.edit_mode else 0.0

    def preview_boundary_cleanup(self, max_gap_m: Optional[float] = None, show: bool = True) -> int:
        """Show the original or stitched lines and return the proposed join count."""
        if self.closed or self.edit_mode or not self._display_active:
            return 0
        self._boundary_show_stitched = show
        if self._boundary_edits is None or max_gap_m != self._boundary_gap_m:
            lines = []
            for ln in self.lines.values():
                parts = [pts for pts in _line_parts(ln["geom"]) if len(pts) >= 2]
                eligible = self.visible(ln) and len(parts) == 1
                for pts in parts:
                    lines.append({"id": ln["line_id"], "class_id": ln["class_id"], "tiles": ln["tiles"],
                                  "eligible": eligible, "points": self.to_px(pts)})
            area = QgsGeometry.createGeometryEngine(self.area_geom.constGet())
            area.prepareGeometry()

            def contains(points):
                path = QgsGeometry.fromPolylineXY(self.to_map(points))
                return area.contains(path.constGet())

            self._boundary_edits = boundary_cleanup.plan_boundaries(lines, self.ref, max_gap_m=max_gap_m,
                                                                    contains=contains, tile_cells=self._boundary_cells)
            self._boundary_gap_m = max_gap_m
        source = self._boundary_edits if show else self._boundary_originals
        if source and source is not self._boundary_cached_source:
            view = None
            if show:
                view = self._stitched_lines()
            else:
                current = self.lines
                for lid in self._boundary_originals.keys() & current.keys():
                    originals = self._original_boundary_parts(current[lid], view if view is not None else current)
                    if originals:
                        if view is None:
                            view = current.copy()
                        view.update((old_id, dict(line, comparison=True)) for old_id, line in originals.items())
            if view is not None:
                self._load_boundary_view(view)
            self._boundary_cached_source = source
            self._boundary_cached_view = view
        self._set_boundary_view(self._boundary_cached_view if source else None)
        return sum(edit.joins for edit in self._boundary_edits)

    def _stitched_lines(self) -> Dict[int, Dict[str, Any]]:
        """Return the current lines with the previewed edits projected onto them."""
        if not self._boundary_edits:
            return self.lines
        if self._boundary_cached_source is self._boundary_edits:
            return self._boundary_cached_view
        view = self.lines.copy()
        for edit in self._boundary_edits:
            first, *joined = edit.line_ids
            geom = QgsGeometry.fromPolylineXY(self.to_map(edit.points))
            view[first] = dict(view[first], geom=geom, bbox=geom.boundingBox(), tiles=edit.tiles,
                               class_id=edit.class_id, length_m=round(self.px_len_m(edit.points), 2), comparison=True)
            for lid in joined:
                del view[lid]
        return view

    def _load_boundary_view(self, view: Dict[int, Dict[str, Any]]) -> None:
        layer = self.layers["boundary_comparison"]
        fields = layer.fields()
        features = []
        for line in view.values():
            cid = line["class_id"]
            feature = QgsFeature(fields)
            feature.setGeometry(line["geom"])
            feature.setAttributes([line["line_id"], theme.CLASS_NAMES.get(cid, f"class_{cid}"), cid,
                                   line["length_m"], json.dumps(line["tiles"])])
            features.append(feature)
        provider = layer.dataProvider()
        provider.truncate()
        provider.addFeatures(features)
        layer.updateExtents(force=True)

    def _sync_boundary_visibility(self, *_args) -> None:
        if self.closed or getattr(self, "_lost_sent", False):
            return
        visible = self._review_node.isVisible()
        if self._boundary_node is not None:
            self._boundary_node.setItemVisibilityChecked(visible and self._boundary_view is not None)
        if not visible:
            self._cancel_drag()
            self.deselect()

    def _set_boundary_view(self, view: Optional[Dict[int, Dict[str, Any]]]) -> None:
        if view is self._boundary_view:
            return
        self._clear_segment()
        selected = self.selected_line()
        self._boundary_view = view
        if self.closed or getattr(self, "_lost_sent", False):
            return
        self._cancel_drag()
        self.hover_vertex(None)
        self._sync_boundary_visibility()
        self._apply_filters()
        current = self.selected_line()
        if selected is not None and current is not None and selected["geom"].equals(current["geom"]):
            self._refresh_bands()
        else:
            self.deselect()

    def clear_boundary_preview(self) -> None:
        self._boundary_edits = None
        self._boundary_cached_source = None
        self._boundary_cached_view = None
        self._set_boundary_view(None)

    @staticmethod
    def _boundary_signature(line: Dict[str, Any]) -> tuple:
        return line["fid"], line["class_id"], line["length_m"], line["tiles"], bytes(line["geom"].asWkb())

    def _original_boundary_parts(self, line, current):
        lid = line["line_id"]
        saved = self._boundary_originals.get(lid)
        if saved:
            originals = saved.get(self._boundary_signature(line))
            if originals and not any(i != lid and i in current for i in originals):
                return originals
        return None

    def pending_boundary_joins(self) -> int:
        """Return the number of previewed joins awaiting application to the layer."""
        return sum(edit.joins for edit in self._boundary_edits or ())

    def apply_boundary_cleanup(self) -> int:
        """Apply the current preview as one undoable edit and return the join count."""
        edits = self._boundary_edits
        if self.closed or not edits or not self._ensure_editing():
            return 0
        selected_segment_line = self._selected if self._selected_segment is not None else None
        current = self.lines
        stitches = []
        length_field = self.layer.fields().indexFromName("length_m")
        tiles_field = self.layer.fields().indexFromName(TILE_SOURCES_FIELD)
        class_field = self.layer.fields().indexFromName("class")
        class_id_field = self.layer.fields().indexFromName("class_id")
        self._own_edit = True
        self.layer.beginEditCommand(CLEAN_BOUNDARIES_COMMAND)
        applied = False
        try:
            for edit in edits:
                first, *joined = edit.line_ids
                fid = current[first]["fid"]
                length = round(self.px_len_m(edit.points), 2)
                geom = QgsGeometry.fromPolylineXY(self.to_map(edit.points))
                originals = {}
                for lid in edit.line_ids:
                    originals.update(self._original_boundary_parts(current[lid], current) or {lid: current[lid]})
                stitched = dict(current[first], geom=geom, length_m=length, tiles=edit.tiles, class_id=edit.class_id)
                stitches.append((first, self._boundary_signature(stitched), originals))
                if not self.layer.changeGeometry(fid, geom):
                    return 0
                values = {length_field: length, tiles_field: json.dumps(edit.tiles), class_id_field: edit.class_id,
                          class_field: theme.CLASS_NAMES.get(edit.class_id, f"class_{edit.class_id}")}
                if not self.layer.changeAttributeValues(fid, values):
                    return 0
                if joined and not self.layer.deleteFeatures([current[i]["fid"] for i in joined]):
                    return 0
            applied = True
        except RuntimeError:
            return 0
        finally:
            if applied:
                self.layer.endEditCommand()
            else:
                self._rollback_boundary_cleanup(edit_open=True)
            self._own_edit = False
        self.clear_boundary_preview()
        for lid, signature, originals in stitches:
            self._boundary_originals.setdefault(lid, {})[signature] = originals
        self._dirty = True
        self.deselect()
        self.changed.emit()
        if selected_segment_line is not None:
            self._select_moved_line(selected_segment_line)
        return sum(edit.joins for edit in edits)

    def can_undo_boundary_cleanup(self) -> bool:
        return self.layer.undoStack().undoText() == CLEAN_BOUNDARIES_COMMAND

    def _rollback_boundary_cleanup(self, *, edit_open=False) -> None:
        stack = self.layer.undoStack()
        own_edit = self._own_edit
        self._own_edit = self._rolling_back_stitch = True
        try:
            if edit_open:
                self.layer.destroyEditCommand()
            else:
                stack.undo()
                stack.command(stack.index()).setObsolete(True)
                stack.redo()
        finally:
            self._rolling_back_stitch = False
            self._own_edit = own_edit
        self.preview_boundary_cleanup(self._boundary_gap_m, show=self._boundary_show_stitched)
        self.changed.emit()

    def canvas_point(self, point: QgsPointXY) -> QgsPointXY:
        return crs_util.from_canvas_point(self.canvas(), point, self.crs)

    @staticmethod
    def _layer_hit_box(canvas_pt, tolerance, transform):
        """Broad filter in layer units. The final distance is measured in canvas units."""
        point, span = canvas_pt, tolerance
        if transform is not None:
            reverse = Qgis.TransformDirection.Reverse
            point = transform.transform(canvas_pt, reverse)
            corners = (QgsPointXY(canvas_pt.x() + dx, canvas_pt.y() + dy)
                       for dx in (-tolerance, tolerance) for dy in (-tolerance, tolerance))
            span = max(point.distance(transform.transform(corner, reverse)) for corner in corners)
        box = QgsRectangle(point, point)
        box.grow(span)
        return box

    @staticmethod
    def _closest_on_segment(point, first, last):
        return point.sqrDistToSegment(first.x(), first.y(), last.x(), last.y(), 0)

    @staticmethod
    def _layer_segment_point(point, first, last, shown_first, shown_last):
        """Transfer the canvas position along a segment to the layer's own straight segment."""
        if point == shown_first:
            return first
        if point == shown_last:
            return last
        span = shown_first.distance(shown_last)
        fraction = shown_first.distance(point) / span if span else 0
        return QgsPointXY(first.x() + fraction * (last.x() - first.x()),
                          first.y() + fraction * (last.y() - first.y()))

    def _editable_vertices(self, line_id):
        line = self._displayed_lines().get(line_id)
        if line is None or not self.visible(line) or line["geom"].isMultipart():
            return None
        if line.get("comparison") and not self._boundary_show_stitched:
            return None
        return line["geom"].asPolyline()

    def vertex_at(self, canvas_pt: QgsPointXY, px: int = 10) -> Optional[int]:
        points = self._editable_vertices(self._selected)
        if not points or not self._display_active or not self._review_node.isVisible():
            return None
        try:
            cv = self.canvas()
            shown = crs_util.to_canvas_points(cv, points, self.crs)
            index = min(range(len(shown)), key=lambda i: canvas_pt.distance(shown[i]))
            neighbours = [i for i in (index - 1, index + 1) if 0 <= i < len(shown)]
            if self._closed_line(points) and index in (0, len(points) - 1):
                neighbours = [1, len(points) - 2]
            scale = cv.mapUnitsPerPixel()
            shortest = min(shown[index].distance(shown[i]) / scale for i in neighbours)
            radius = max(4, min(px, shortest / 3))
            return index if canvas_pt.distance(shown[index]) / scale <= radius else None
        except Exception:
            return None

    def _same_junction_point(self, first, second):
        distance = (ground.line_length_m([(first.x(), first.y()), (second.x(), second.y())], self.crs)
                    if self.crs.isGeographic() else first.distance(second) * ground.unit_factor(self.crs))
        return distance <= JUNCTION_TOLERANCE_M

    def _closed_line(self, points):
        return len(points) >= 2 and self._same_junction_point(points[0], points[-1])

    def _junction_at(self, point, lines):
        factor = ground.unit_factor(self.crs)
        geographic = self.crs.isGeographic()
        if geographic:
            sizes = ground.ground_pixel_size_m(self.crs, point.x(), point.y(), 1e-5)
            tolerance = JUNCTION_TOLERANCE_M * 1e-5 / min(sizes)
        else:
            tolerance = JUNCTION_TOLERANCE_M / factor
        members = {}
        for lid, line in lines.items():
            if not self.visible(line) or line["geom"].isMultipart():
                continue
            if line.get("comparison") and not self._boundary_show_stitched:
                continue
            box = QgsRectangle(line["bbox"])
            box.grow(tolerance)
            if not box.contains(point):
                continue
            points = line["geom"].asPolyline()
            indices = [i for i, vertex in enumerate(points) if self._same_junction_point(point, vertex)]
            if indices:
                if self._closed_line(points) and (0 in indices or len(points) - 1 in indices):
                    indices = sorted(set(indices) | {0, len(points) - 1})
                members[lid] = indices
        return members

    def junction_vertices(self, line_id, index):
        """Editable, displayed vertices coincident with this handle (near misses are separate)."""
        points = self._editable_vertices(line_id)
        if points is None or index is None or not 0 <= index < len(points):
            return {}
        members = self._junction_at(points[index], self._displayed_lines())
        if self._junction_size(members) > 1 or (self._closed_line(points) and index in (0, len(points) - 1)):
            return members
        return {line_id: [index]}

    def _junction_size(self, members):
        count = 0
        for lid, indices in members.items():
            points = self._editable_vertices(lid)
            passes = sum(i - 1 not in indices for i in indices)
            if self._closed_line(points) and 0 in indices and len(points) - 1 in indices:
                passes -= 1
            count += max(1, passes)
        return count

    def junction_count(self) -> int:
        return self._junction_size(self.junction_vertices(self._selected, self._vertex_hover))

    def show_point_ring(self, index: int) -> None:
        points = self._editable_vertices(self._selected)
        if (self.closed or not self._display_active or not self._review_node.isVisible()
                or not points or not 0 <= index < len(points)):
            self.hide_ring()
            return
        self._show_ring("point", index, points[index])

    def show_segment_ring(self, canvas_point: QgsPointXY) -> None:
        points = self._editable_vertices(self._selected) or []
        if (self.closed or not self._display_active or not self._review_node.isVisible()
                or len(points) < 2):
            self.hide_ring()
            return
        transform = crs_util.to_canvas_transform(self.canvas(), self.crs)
        try:
            shown = points if transform is None else [transform.transform(point) for point in points]
        except QgsCsException:
            self.hide_ring()
            return
        hits = [self._closest_on_segment(canvas_point, first, last) for first, last in zip(shown, shown[1:])]
        index = min(range(len(hits)), key=lambda i: hits[i][0])
        _, point = hits[index]
        if transform is not None:
            point = self._layer_segment_point(point, points[index], points[index + 1],
                                              shown[index], shown[index + 1])
        self._hover = None
        self._selected_segment = index if len(points) > 2 else None
        self._refresh_bands()
        self._show_ring("segment", index, point)
        if self._selected_segment is not None:
            self.selection_changed.emit(self._selected)

    def _show_ring(self, kind, index, point) -> None:
        self.ring_kind, self.ring_index, self.ring_point = kind, index, point
        self.ring_hint = ""
        self.vertex_state_changed.emit()

    def hide_ring(self) -> None:
        if self.ring_kind is not None or self.ring_hint:
            self.ring_kind = self.ring_index = self.ring_point = None
            self.ring_hint = ""
            self.vertex_state_changed.emit()

    def ring_anchor_canvas_px(self):
        if self.ring_point is None:
            return None
        cv = self.canvas()
        point = crs_util.to_canvas_point(cv, self.ring_point, self.crs)
        pixel = cv.getCoordinateTransform().transform(point)
        return round(pixel.x()), round(pixel.y())

    def _ring_vertex_index(self, points):
        if self.ring_kind == "point":
            return self.ring_index
        for index in (self.ring_index, self.ring_index + 1):
            if self.ring_point == points[index]:
                return index
        return None

    def _can_delete_point(self, points) -> bool:
        if not self._closed_line(points):
            return len(points) > 2
        distinct = []
        for point in points[:-1]:
            if all(not self._same_junction_point(point, vertex) for vertex in distinct):
                distinct.append(point)
                if len(distinct) > 3:
                    return True
        return False

    def ring_slot(self, direction: str) -> tuple[str, str, str]:
        """The label and shortcut of the ring action in ``direction``, and why it cannot be used ("" when it can)."""
        if self.ring_kind is None:
            return "", "", ""
        points = self._editable_vertices(self._selected)
        if direction == "N":
            return "Draw from here", "E", ""
        if direction == "E":
            if self.ring_kind == "point":
                members = self.junction_vertices(self._selected, self.ring_index)
                return "Detach", "D", "" if self._junction_size(members) > 1 else "Not a junction"
            return "Add point", "A", "A point is already here" if self._ring_vertex_index(points) is not None else ""
        if direction == "S":
            if self.ring_kind == "point":
                return "Delete point", "Del", "" if self._can_delete_point(points) else "A line needs two points"
            return ("Delete line" if len(points) == 2 else "Delete segment"), "Del", ""
        if direction == "W":
            if self._closed_line(points):
                return "Split here", "S", "Delete a segment to open a ring"
            at_end = self._ring_vertex_index(points) in (0, len(points) - 1)
            return "Split here", "S", "Already a line end" if at_end else ""
        return "", "", ""

    def _refuse_ring_edit(self, reason: str) -> bool:
        self.ring_hint = reason
        self.vertex_state_changed.emit()
        return False

    def activate_ring(self, direction: str) -> bool:
        if self.closed or self.ring_kind is None:
            return False
        label, _, reason = self.ring_slot(direction)
        if not label:
            return False
        if reason:
            return self._refuse_ring_edit(reason)
        line_id, index, point = self._selected, self.ring_index, self.ring_point
        points = self._editable_vertices(line_id)
        if direction == "N":
            vertex = self._ring_vertex_index(points)
            if vertex is None:
                snap = {"line_id": line_id, "index": index, "kind": "segment"}
            else:
                point = points[vertex]
                snap = {"line_id": line_id, "index": vertex, "kind": "vertex"}
            self.hide_ring()
            return self.tool is not None and self.tool.start_drawing_from_ring(point, snap)
        if direction == "E":
            if self.ring_kind == "point":
                return self.detach_vertex(line_id, index)
            points.insert(index + 1, point)
            return self._edit_ring_line(ADD_POINT_COMMAND, [points])
        closed = self._closed_line(points)
        if direction == "S":
            if self.ring_kind == "segment":
                return self.delete_line()
            if closed and index in (0, len(points) - 1):
                points = points[1:-1] + [points[1]]
            else:
                del points[index]
            return self._edit_ring_line(DELETE_POINT_COMMAND, [points])
        cut = self._ring_vertex_index(points)
        if cut is None:
            cut = index + 1
            points.insert(cut, point)
        return self._edit_ring_line(SPLIT_LINE_COMMAND, [points[:cut + 1], points[cut:]])

    def snap_target(self, canvas_pt: QgsPointXY, line_id: int, px: int = 10,
                    index: Optional[int] = None, *, placed=(), details=False):
        cv = self.canvas()
        tolerance = cv.mapUnitsPerPixel() * px
        transform = crs_util.to_canvas_transform(cv, self.crs)
        try:
            hit_box = self._layer_hit_box(canvas_pt, tolerance, transform)
        except QgsCsException:
            return None
        vertex, segment = None, None
        vertex_distance, segment_distance2 = tolerance, tolerance ** 2
        members = self.junction_vertices(line_id, index)
        targets = self.displayed_lines()
        if placed:
            geometry = QgsGeometry.fromPolylineXY(list(placed))
            targets.append({"line_id": None, "geom": geometry, "bbox": geometry.boundingBox()})
            members[None] = [len(placed) - 1]
        for line in targets:
            if not hit_box.intersects(line["bbox"]):
                continue
            moving = set(members.get(line["line_id"], ()))
            offset = 0
            for points in _line_parts(line["geom"]):
                try:
                    shown = points if transform is None else [transform.transform(point) for point in points]
                except QgsCsException:
                    offset += len(points)
                    continue
                for i, candidate in enumerate(shown):
                    if offset + i not in moving:
                        distance = canvas_pt.distance(candidate)
                        if distance <= vertex_distance:
                            vertex = (points[i], {"line_id": line["line_id"], "index": offset + i, "kind": "vertex"})
                            vertex_distance = distance
                    if i == 0 or offset + i - 1 in moving or offset + i in moving:
                        continue
                    previous = shown[i - 1]
                    distance2, nearest = self._closest_on_segment(canvas_pt, previous, candidate)
                    if 0 <= distance2 <= segment_distance2:
                        if transform is not None:
                            nearest = self._layer_segment_point(nearest, points[i - 1], points[i], previous, candidate)
                        segment = (nearest, {"line_id": line["line_id"], "index": offset + i - 1, "kind": "segment"})
                        segment_distance2 = distance2
                offset += len(points)
        target = vertex if vertex is not None else segment
        return target if details or target is None else target[0]

    def neighbor_target(self, canvas_pt, line_id, index, px=10) -> Optional[QgsPointXY]:
        """Make a drop onto a neighbouring handle exact despite screen-pixel rounding."""
        points = self._editable_vertices(line_id)
        if not points:
            return None
        moving = self.junction_vertices(line_id, index).get(line_id, ())
        neighbours = [points[i] for i in (index - 1, index + 1) if 0 <= i < len(points) and i not in moving]
        if not neighbours:
            return None
        cv = self.canvas()
        shown = crs_util.to_canvas_points(cv, neighbours, self.crs)
        best = min(range(len(shown)), key=lambda i: canvas_pt.distance(shown[i]))
        return neighbours[best] if canvas_pt.distance(shown[best]) <= cv.mapUnitsPerPixel() * px else None

    def _moved_geometry(self, line_id, index, point):
        points = self._editable_vertices(line_id)
        if points is None or not 0 <= index < len(points):
            return None
        return self._move_points(points, [index], point)

    def _move_points(self, points, indices, point):
        closed = self._closed_line(points)
        if closed:
            indices = {0 if i == len(points) - 1 else i for i in indices}
            points = points[:-1]
        for index in indices:
            points[index] = QgsPointXY(point)
        for index in sorted(indices, reverse=True):
            neighbours = ((index - 1) % len(points), (index + 1) % len(points)) if closed else (index - 1, index + 1)
            if any(points[index] == points[i] for i in neighbours if 0 <= i < len(points)):
                del points[index]
        if closed:
            if len(points) < 3:
                return None
            if 0 in indices and point in points:
                start = points.index(point)
                points = points[start:] + points[:start]
            points.append(QgsPointXY(points[0]))
        minimum = 4 if self._closed_line(points) else 2
        return QgsGeometry.fromPolylineXY(points) if len(points) >= minimum else None

    def _inside_vertex_area(self, geometry) -> bool:
        if geometry is None or self.ref is None:
            return geometry is not None
        if self._vertex_area_engine is None:
            self._vertex_area = (self._clip if self._clip is not None
                                 else self._in_layer_crs(self._run_area.buffer(abs(self.ref.pixel_size), 4)))
            self._vertex_area_engine = QgsGeometry.createGeometryEngine(self._vertex_area.constGet())
            self._vertex_area_engine.prepareGeometry()
        return self._vertex_area_engine.contains(geometry.constGet())

    def drag_preview(self, line_id: int, index: int, point: QgsPointXY) -> bool:
        members = self.junction_vertices(line_id, index)
        if not members:
            return False
        self.hide_ring()
        self._drag_geometries = {}
        for lid, indices in members.items():
            points = self._editable_vertices(lid)
            geometry = self._move_points(points, indices, point)
            if geometry is None:
                points = self._editable_vertices(lid)
                for i in indices:
                    points[i] = QgsPointXY(point)
                geometry = QgsGeometry.fromPolylineXY(points)
            self._drag_geometries[lid] = geometry
        self._drag_geometry = self._drag_geometries[line_id]
        self._drag_inside = all(self._inside_vertex_area(g) for g in self._drag_geometries.values())
        self._refresh_bands()
        return self._drag_inside

    def hover_vertex(self, index: Optional[int]) -> None:
        if index != self._vertex_hover:
            self._vertex_hover = index
            self._refresh_bands()
            self.vertex_state_changed.emit()

    def set_snap_point(self, point: Optional[QgsPointXY]) -> None:
        self._snap_point = point

    def clear_drag_preview(self) -> None:
        self._drag_geometry, self._snap_point, self._vertex_hover = None, None, None
        self._drag_geometries = {}
        self._drag_inside = True
        self._refresh_bands()
        self.vertex_state_changed.emit()

    def _cancel_drag(self) -> None:
        self.hide_ring()
        if self.tool is not None:
            self.tool.cancel_drag()
            self.tool.cancel_drawing()

    def vertex_drop_refused(self) -> None:
        self.vertex_refused.emit()

    def move_vertex(self, line_id: int, index: int, point: QgsPointXY, snap=None) -> bool:
        if self.closed:
            return False
        members = self.junction_vertices(line_id, index)
        command = MOVE_JUNCTION_COMMAND if self._junction_size(members) > 1 else MOVE_VERTEX_COMMAND
        if snap is not None and snap["kind"] == "segment":
            vertices = self._editable_vertices(snap["line_id"]) or ()
            point = next((p for p in vertices if self._same_junction_point(point, p)), point)
        return self._edit_vertex(line_id, index, point, members, command, snap)

    def detach_vertex(self, line_id: int, index: int) -> bool:
        """Pull one handle inward along its end segment or the inside bisector of its bend."""
        if self.closed or self._junction_size(self.junction_vertices(line_id, index)) < 2:
            return False
        points = self._editable_vertices(line_id)
        cv = self.canvas()
        indices = [index]
        if self._closed_line(points) and index in (0, len(points) - 1):
            indices = [0, len(points) - 1]
            neighbours = [points[-2], points[1]]
        else:
            neighbours = [points[i] for i in (index - 1, index + 1) if 0 <= i < len(points)]
        origin, *neighbours = crs_util.to_canvas_points(cv, [points[index], *neighbours], self.crs)
        distance = cv.mapUnitsPerPixel() * 3
        vectors = [(p.x() - origin.x(), p.y() - origin.y()) for p in neighbours]
        lengths = [math.hypot(x, y) for x, y in vectors]
        if any(length == 0 for length in lengths):
            return False
        units = [(x / length, y / length) for (x, y), length in zip(vectors, lengths)]
        if len(units) == 1:
            dx, dy = units[0]
            distance = min(distance, lengths[0] / 2)
        else:
            dx, dy = units[0][0] + units[1][0], units[0][1] + units[1][1]
            norm = math.hypot(dx, dy)
            if norm < 1e-12:
                dx, dy = -units[1][1], units[1][0]
            else:
                dx, dy = dx / norm, dy / norm
        point = self.canvas_point(QgsPointXY(origin.x() + dx * distance, origin.y() + dy * distance))
        return self._edit_vertex(line_id, index, point, {line_id: indices}, DETACH_JUNCTION_COMMAND)

    def _vertex_edits(self, members, point, lines, snap=None):
        paths = {lid: lines[lid]["geom"].asPolyline() for lid in members}
        members = {lid: list(indices) for lid, indices in members.items()}
        if snap is not None and snap["kind"] == "segment":
            lid = snap["line_id"]
            line = lines.get(lid)
            if (line is not None and self.visible(line) and not line["geom"].isMultipart()
                    and not (line.get("comparison") and not self._boundary_show_stitched)):
                vertices = paths.get(lid, line["geom"].asPolyline())
                if not any(self._same_junction_point(point, p) for p in vertices):
                    moving = set(members.get(lid, ()))
                    segment, best_distance = None, math.inf
                    for i in [snap["index"], *range(len(vertices) - 1)]:
                        if not 0 <= i < len(vertices) - 1 or i in moving or i + 1 in moving:
                            continue
                        distance, nearest = self._closest_on_segment(point, vertices[i], vertices[i + 1])
                        if distance < 0 or distance >= best_distance or not self._same_junction_point(point, nearest):
                            continue
                        segment, best_distance = i, distance
                        if i == snap["index"]:
                            break
                    if segment is None:
                        return None
                    after = segment + 1
                    vertices.insert(after, QgsPointXY(point))
                    paths[lid] = vertices
                    if lid in members:
                        members[lid] = [i + (i >= after) for i in members[lid]]
        geometries = {lid: QgsGeometry.fromPolylineXY(points) for lid, points in paths.items()}
        for lid, indices in members.items():
            geometries[lid] = self._move_points(paths[lid], indices, point)
        edits = {}
        for lid, geometry in geometries.items():
            if geometry is None or geometry.isNull() or not geometry.isGeosValid():
                return None
            if not self._inside_vertex_area(geometry):
                self.vertex_drop_refused()
                return None
            length = self.line_length_m(geometry.asPolyline())
            if not math.isfinite(length) or length < MIN_LINE_M:
                return None
            edits[lid] = geometry, round(length, 2)
        return edits

    def _edit_vertex(self, line_id, index, point, members, command, snap=None) -> bool:
        """Move a vertex or junction.  Every line is validated before previewed joins are applied or any part of the
        move is written."""
        if self.closed or not members:
            return False
        self.hide_ring()
        displayed = self._displayed_lines()
        origin = displayed[line_id]["geom"].asPolyline()[index]
        edits = self._vertex_edits(members, point, displayed, snap)
        if not edits or all(g.asWkb() == displayed[lid]["geom"].asWkb() for lid, (g, _) in edits.items()):
            return False
        if not self._ensure_editing():
            return False
        preview = any(displayed[lid].get("comparison") for lid in edits)
        if preview:
            ids = {lid: join.line_ids[0] for join in self._boundary_edits or () for lid in join.line_ids}
            selected_indices = members[line_id]
            line_id = ids.get(line_id, line_id)
            if not self.apply_boundary_cleanup():
                return False
            if snap is not None:
                snap = dict(snap, line_id=ids.get(snap["line_id"], snap["line_id"]))
            members = self._junction_at(origin, self.lines)
            if line_id not in members:
                self._rollback_boundary_cleanup()
                return False
            if command != MOVE_JUNCTION_COMMAND:
                members = {line_id: selected_indices}
            edits = self._vertex_edits(members, point, self.lines, snap)
            if not edits:
                self._rollback_boundary_cleanup()
                return False
        current = self.lines
        originals = {lid: self._original_boundary_parts(current[lid], current) for lid in edits}
        command_index = self.layer.undoStack().index()
        self._own_edit = True
        self.layer.beginEditCommand(command)
        ok = False
        try:
            length_field = self.layer.fields().indexFromName("length_m")
            for lid, (geometry, length) in edits.items():
                fid = current[lid]["fid"]
                if not (self.layer.changeGeometry(fid, geometry)
                        and self.layer.changeAttributeValue(fid, length_field, length)):
                    return False
            ok = True
        except RuntimeError:
            return False
        finally:
            if ok:
                self.layer.endEditCommand()
            else:
                self.layer.destroyEditCommand()
                if preview:
                    self._rollback_boundary_cleanup()
            self._own_edit = False
        self._move_lines = {i: lid for i, lid in self._move_lines.items() if i < command_index}
        self._move_lines[command_index] = line_id
        self._dirty = True
        for lid, parts in originals.items():
            if parts:
                self._boundary_originals[lid][self._boundary_signature(self.lines[lid])] = parts
        self._move_selection = line_id
        self.clear_drag_preview()
        self.changed.emit()
        self._select_moved_line(line_id)
        return True

    def _select_moved_line(self, line_id) -> None:
        """Select the moved line.  A moved endpoint can create a new preview join whose surviving id belongs to the
        other line."""
        if line_id not in self._displayed_lines() and self._boundary_show_stitched:
            for edit in self._boundary_edits or ():
                if line_id in edit.line_ids:
                    line_id = edit.line_ids[0]
                    break
        self.select_line(line_id)

    def _next_line_id(self) -> int:
        request = QgsFeatureRequest().setFlags(Qgis.FeatureRequestFlag.NoGeometry)
        request.setSubsetOfAttributes(["line_id"], self.layer.fields())
        next_id = self._next_id
        for feature in self.layer.getFeatures(request):
            try:
                next_id = max(next_id, int(feature["line_id"]) + 1)
            except (TypeError, ValueError):
                pass
        return next_id

    def draw_target(self, canvas_pt, points, free=False):
        target = None if free else self.snap_target(canvas_pt, None, placed=points, details=True)
        return target if target is not None else (self.canvas_point(canvas_pt), None)

    def can_place_draw_point(self, point) -> bool:
        if not self._inside_vertex_area(QgsGeometry.fromPointXY(point)):
            self.vertex_drop_refused()
            return False
        return True

    def draw_extension(self, point, snap):
        if snap is None or snap["kind"] != "vertex" or snap["line_id"] is None:
            return None
        lines = self._displayed_lines()
        ends = {}
        for lid, indices in self._junction_at(point, lines).items():
            points = lines[lid]["geom"].asPolyline()
            if not self._closed_line(points):
                if 0 in indices:
                    ends[lid] = True
                elif len(points) - 1 in indices:
                    ends[lid] = False
        lid = self._selected if self._selected in ends else next(iter(ends), None) if len(ends) == 1 else None
        return (lid, ends[lid]) if lid is not None else None

    def draw_preview(self, points, cursor, class_id, snapped=None):
        path = list(points)
        if cursor is not None:
            path.append(cursor)
        bands = self._bands.get("draw")
        band = bands[0] if bands else self._band("draw", 3, QColor(theme.class_colour(class_id)))
        band.setColor(QColor(theme.class_colour(class_id)))
        if len(path) >= 2:
            band.setToGeometry(QgsGeometry.fromPolylineXY(path), self.crs)
            band.show()
        else:
            band.hide()
        markers = self._bands.get("draw_points")
        if not markers:
            marker = QgsRubberBand(self.canvas(), Qgis.GeometryType.Point)
            marker.setIcon(QgsRubberBand.IconType.ICON_CIRCLE)
            marker.setIconSize(6)
            marker.setStrokeColor(QColor(theme.LINE_CASING))
            marker.setWidth(1)
            self._bands["draw_points"] = markers = [marker]
        marker = markers[0]
        marker.setFillColor(QColor(theme.class_colour(class_id)))
        if points:
            marker.setToGeometry(QgsGeometry.fromMultiPointXY(list(points)), self.crs)
            marker.show()
        else:
            marker.hide()
        self._snap_point = snapped
        self._refresh_vertex_target()

    def clear_draw_preview(self):
        for key in ("draw", "draw_points"):
            for band in self._bands.get(key, ()):
                band.hide()
        self._snap_point = None
        self._refresh_vertex_target()

    def _drawing_edits(self, points, extension, snaps, lines):
        """Build and validate the drawing and its segment junctions before writing anything."""
        lid = extension[0] if extension else None
        paths = {None: list(points)}
        if extension:
            line = lines.get(lid)
            if line is None or not self.visible(line) or (line.get("comparison") and not self._boundary_show_stitched):
                return None
            old = line["geom"].asPolyline()
            if not old or self._closed_line(old):
                return None
            if not self._same_junction_point(points[0], old[0 if extension[1] else -1]):
                return None
            paths[lid] = old

        insertions = {}
        for index, (point, snap) in enumerate(zip(points, snaps)):
            if snap is None or snap["kind"] != "segment":
                continue
            target_id = snap["line_id"]
            if target_id is None:
                vertices = points[:index]
            else:
                line = lines.get(target_id)
                if line is None or not self.visible(line) or line["geom"].isMultipart():
                    continue
                if line.get("comparison") and not self._boundary_show_stitched:
                    continue
                vertices = paths.get(target_id)
                if vertices is None:
                    vertices = line["geom"].asPolyline()
            if any(self._same_junction_point(point, p) for p in vertices):
                continue
            segment = snap["index"]
            if not 0 <= segment < len(vertices) - 1:
                return None
            distance, nearest = self._closest_on_segment(point, vertices[segment], vertices[segment + 1])
            if distance < 0 or not self._same_junction_point(point, nearest):
                return None
            paths.setdefault(target_id, vertices)
            pending = insertions.setdefault(target_id, {}).setdefault(segment, [])
            if not any(self._same_junction_point(point, p) for p in pending):
                pending.append(point)

        for target_id, segments in insertions.items():
            vertices = paths[target_id]
            for segment, pending in sorted(segments.items(), reverse=True):
                vertices[segment + 1:segment + 1] = sorted(pending, key=vertices[segment].distance)
        if extension:
            added = paths.pop(None)[1:]
            old = paths[lid]
            paths[lid] = list(reversed(added)) + old if extension[1] else old + added

        edits = {}
        for target_id, vertices in paths.items():
            geometry = QgsGeometry.fromPolylineXY(vertices)
            if geometry.isNull() or not geometry.isGeosValid():
                return None
            if not self._inside_vertex_area(geometry):
                self.vertex_drop_refused()
                return None
            length = self.line_length_m(vertices)
            if not math.isfinite(length) or length < MIN_LINE_M:
                return None
            edits[target_id] = geometry, round(length, 2)
        return edits

    def finish_drawing(self, points, class_id, extension=None, snaps=None) -> bool:
        if self.closed or not self.class_on.get(class_id, False) or len(points) < 2:
            return False
        if self.line_length_m(points) < MIN_LINE_M:
            return False
        snaps = list(snaps) if snaps is not None else [None] * len(points)
        displayed = self._displayed_lines()
        edits = self._drawing_edits(points, extension, snaps, displayed)
        if not edits or not self._ensure_editing():
            return False
        preview = any(displayed[lid].get("comparison") for lid in edits if lid is not None)
        if preview:
            ids = {lid: join.line_ids[0] for join in self._boundary_edits or () for lid in join.line_ids}
            if not self.apply_boundary_cleanup():
                return False
            if extension:
                extension = (ids.get(extension[0], extension[0]), extension[1])
            snaps = [dict(snap, line_id=ids.get(snap["line_id"], snap["line_id"])) if snap else None
                     for snap in snaps]
            edits = self._drawing_edits(points, extension, snaps, self.lines)
            if not edits:
                self._rollback_boundary_cleanup()
                return False
        current = self.lines
        originals = {lid: self._original_boundary_parts(current[lid], current)
                     for lid in edits if lid is not None}
        line_id = extension[0] if extension else self._next_line_id()
        command_index = self.layer.undoStack().index()
        self._own_edit = True
        self.layer.beginEditCommand(EXTEND_LINE_COMMAND if extension else DRAW_LINE_COMMAND)
        ok = False
        try:
            length_field = self.layer.fields().indexFromName("length_m")
            for lid, (geometry, length) in edits.items():
                if lid is None:
                    feature = QgsFeature(self.layer.fields())
                    attrs = [line_id, theme.CLASS_NAMES[class_id], class_id, length, "[]"]
                    if self.edit_mode:
                        attrs.append(None)
                    feature.setAttributes(attrs)
                    feature.setGeometry(geometry)
                    if not self.layer.addFeature(feature):
                        return False
                else:
                    fid = current[lid]["fid"]
                    if not (self.layer.changeGeometry(fid, geometry)
                            and self.layer.changeAttributeValue(fid, length_field, length)):
                        return False
            ok = True
        except RuntimeError:
            return False
        finally:
            if ok:
                self.layer.endEditCommand()
            else:
                self.layer.destroyEditCommand()
                if preview:
                    self._rollback_boundary_cleanup()
            self._own_edit = False
        if not extension:
            self._next_id = line_id + 1
            self.last_draw_class = class_id
        self._move_lines = {i: lid for i, lid in self._move_lines.items() if i < command_index}
        self._move_lines[command_index] = line_id
        self._dirty = True
        for lid, parts in originals.items():
            if parts:
                self._boundary_originals[lid][self._boundary_signature(self.lines[lid])] = parts
        self._move_selection = line_id
        self.changed.emit()
        self._select_moved_line(line_id)
        return True

    def _edit_ring_line(self, command, pieces) -> bool:
        """Replace the selected line with ``pieces``.  Every piece is validated before previewed joins are applied or
        anything is written."""
        edits = []
        for piece in pieces:
            length = self.line_length_m(piece)
            if not math.isfinite(length) or length < MIN_LINE_M:
                return self._refuse_ring_edit("The line would be too short")
            geometry = QgsGeometry.fromPolylineXY(piece)
            if geometry.isNull() or not geometry.isGeosValid():
                return self._refuse_ring_edit("The line would be invalid")
            if not self._inside_vertex_area(geometry):
                self.vertex_drop_refused()
                return False
            edits.append((geometry, round(length, 2)))
        return self._replace_line_with_pieces(self._selected, command, edits)

    def delete_segment(self) -> bool:
        line_id, index = self._selected, self._selected_segment
        if self.closed or index is None or not self.can_delete_selected_line():
            return False
        points = self._editable_vertices(line_id) or []
        if len(points) < 3 or index + 1 >= len(points):
            return False
        pieces = self._segment_remainder(points, index)
        remaining = []
        for piece in pieces:
            if len(piece) < 2:
                continue
            geometry = QgsGeometry.fromPolylineXY(piece)
            length = self.line_length_m(piece)
            if not math.isfinite(length):
                return False
            if length < MIN_LINE_M:
                continue
            if geometry.isNull() or not geometry.isGeosValid():
                return False
            remaining.append((geometry, round(length, 2)))
        return self._replace_line_with_pieces(line_id, DELETE_SEGMENT_COMMAND, remaining)

    def _replace_line_with_pieces(self, line_id, command, remaining) -> bool:
        """Keep the first piece's feature and write all pieces in one edit command."""
        if not self._ensure_editing():
            return False
        displayed = self._displayed_lines()[line_id]
        preview = displayed.get("comparison", False)
        self.hide_ring()
        if preview and not self.apply_boundary_cleanup():
            return False
        current = self.lines
        line = current.get(line_id)
        if line is None or (preview and not line["geom"].equals(displayed["geom"])):
            if preview:
                self._rollback_boundary_cleanup()
            return False
        original = self.layer.getFeature(line["fid"])
        originals = self._original_boundary_parts(line, current)
        next_id = self._next_line_id() if len(remaining) > 1 else self._next_id
        fields = self.layer.fields()
        length_field = fields.indexFromName("length_m")
        additions = []
        for geometry, length in remaining[1:]:
            feature = QgsFeature(fields)
            feature.setAttributes(original.attributes())
            feature.setAttribute("line_id", next_id)
            feature.setAttribute("length_m", length)
            feature.setGeometry(geometry)
            additions.append(feature)
            next_id += 1
        command_index = self.layer.undoStack().index()
        self._own_edit = True
        self.layer.beginEditCommand(command)
        ok = False
        try:
            if remaining:
                geometry, length = remaining[0]
                ok = (self.layer.changeGeometry(line["fid"], geometry)
                      and self.layer.changeAttributeValue(line["fid"], length_field, length))
                for feature in additions:
                    if not ok or not self.layer.addFeature(feature):
                        ok = False
                        break
            else:
                ok = self.layer.deleteFeature(line["fid"])
        except RuntimeError:
            ok = False
        finally:
            try:
                if ok:
                    self.layer.endEditCommand()
                else:
                    self.layer.destroyEditCommand()
                    if preview:
                        self._rollback_boundary_cleanup()
            finally:
                self._own_edit = False
        if not ok:
            return False
        self._next_id = next_id
        self._move_lines = {i: lid for i, lid in self._move_lines.items() if i < command_index}
        self._move_lines[command_index] = line_id
        self._dirty = True
        if remaining and originals:
            self._boundary_originals[line_id][self._boundary_signature(self.lines[line_id])] = originals
        self.changed.emit()
        self._select_moved_line(line_id if remaining else None)
        return True

    def delete_line(self, line_id: Optional[int] = None) -> bool:
        if self.closed:
            return False
        if line_id is None:
            if not self.can_delete_selected_line():
                return False
            if self._selected_segment is not None:
                return self.delete_segment()
            line_id = self._selected
        displayed = self._displayed_lines().get(line_id)
        preview = displayed is not None and displayed.get("comparison", False)
        if preview:
            if not self._boundary_show_stitched or not self.apply_boundary_cleanup():
                return False
        ln = self.lines.get(line_id) if line_id is not None else None
        if ln is None or not self._ensure_editing():
            if preview:
                self._rollback_boundary_cleanup()
            return False
        self._own_edit = True
        self.layer.beginEditCommand(DELETE_LINE_COMMAND)
        ok = False
        try:
            ok = self.layer.deleteFeature(ln["fid"])
        except RuntimeError:
            ok = False
        finally:
            if ok:
                self.layer.endEditCommand()
            else:
                self.layer.destroyEditCommand()
                if preview:
                    self._rollback_boundary_cleanup()
            self._own_edit = False
        if not ok:
            return False
        self._dirty = True
        self.hide_ring()
        self._selected = self._hover = None
        self._refresh_bands()
        self.selection_changed.emit(-1)
        self.line_deleted.emit(int(line_id))
        self.changed.emit()
        return True

    @property
    def deleted_count(self) -> int:
        """Lines deleted and not brought back."""
        stack = self.layer.undoStack()
        return sum(stack.command(i).text() == DELETE_LINE_COMMAND for i in range(stack.index()))

    @property
    def segments_deleted_count(self) -> int:
        stack = self.layer.undoStack()
        return sum(stack.command(i).text() == DELETE_SEGMENT_COMMAND for i in range(stack.index()))

    @property
    def added_count(self) -> int:
        stack = self.layer.undoStack()
        return sum(stack.command(i).text() == DRAW_LINE_COMMAND for i in range(stack.index()))

    @property
    def extended_count(self) -> int:
        stack = self.layer.undoStack()
        return sum(stack.command(i).text() == EXTEND_LINE_COMMAND for i in range(stack.index()))

    @property
    def split_count(self) -> int:
        stack = self.layer.undoStack()
        return sum(stack.command(i).text() == SPLIT_LINE_COMMAND for i in range(stack.index()))

    @property
    def moved_count(self) -> int:
        stack = self.layer.undoStack()
        return sum(stack.command(i).text() in POINT_COMMANDS for i in range(stack.index()))

    @property
    def points_added_count(self) -> int:
        stack = self.layer.undoStack()
        return sum(stack.command(i).text() == ADD_POINT_COMMAND for i in range(stack.index()))

    @property
    def points_deleted_count(self) -> int:
        stack = self.layer.undoStack()
        return sum(stack.command(i).text() == DELETE_POINT_COMMAND for i in range(stack.index()))

    def can_undo(self) -> bool:
        return self.layer.undoStack().canUndo()

    def undo(self) -> bool:
        self.hide_ring()
        if not self.can_undo():
            return False
        stack = self.layer.undoStack()
        restores_delete = stack.undoText() == DELETE_LINE_COMMAND
        moved_line = (self._move_lines.get(stack.index() - 1)
                      if stack.undoText() in RESELECT_ON_UNDO_COMMANDS else None)
        if moved_line is None and self._selected_segment is not None:
            moved_line = self._selected
        self._own_edit = True
        try:
            stack.undo()
        finally:
            self._own_edit = False
        self._dirty = True
        self._selected = self._hover = None
        self._refresh_bands()
        self.selection_changed.emit(-1)
        if restores_delete:
            self.line_restored.emit()
        self.changed.emit()
        if moved_line is not None:
            self._select_moved_line(moved_line)
        return True

    def handle_action(self, name: str) -> None:
        """What the review tool's keys and the on-map buttons do."""
        if self.closed:
            return
        if name == "delete":
            self.delete_line()
        elif name == "undo":
            self.undo()
        elif name == "deselect":
            self.deselect()
        h = self.handler
        if h is not None:
            h(name)

    def _displayed_lines(self) -> Dict[int, Dict[str, Any]]:
        return self.lines if self._boundary_view is None else self._boundary_view

    def displayed_lines(self) -> List[Dict[str, Any]]:
        """Return the line records visible in the current review, including the comparison view."""
        if self.closed or not self._review_node.isVisible():
            return []
        return [line for line in self._displayed_lines().values() if self.visible(line)]

    def selected_line(self) -> Optional[Dict[str, Any]]:
        return self._displayed_lines().get(self._selected)

    def selected_id(self) -> Optional[int]:
        return self._selected if self.selected_line() is not None else None

    def can_delete_selected_line(self) -> bool:
        line = self.selected_line()
        return line is not None and (not line.get("comparison", False) or self._boundary_show_stitched)

    def select_line(self, line_id: Optional[int]) -> None:
        self.hide_ring()
        self._clear_segment()
        ln = self._displayed_lines().get(line_id) if line_id is not None else None
        new = line_id if ln is not None and self.visible(ln) else None
        if new != self._selected:
            self._vertex_hover = None
            self._selected = new
            self._cancel_drag()
            self.selection_changed.emit(-1 if new is None else int(new))
        self._hover = None
        self._refresh_bands()

    def deselect(self) -> None:
        self.select_line(None)

    def _clear_segment(self) -> None:
        if self._selected_segment is not None:
            self._selected_segment = None
            self.selection_changed.emit(-1 if self._selected is None else self._selected)

    def line_segments(self, line_id):
        points = self._editable_vertices(line_id) or []
        return [points[i:i + 2] for i in range(len(points) - 1)]

    def selected_segment(self) -> Optional[QgsGeometry]:
        if self._selected_segment is None:
            return None
        points = self._editable_vertices(self._selected) or []
        index = self._selected_segment
        if index + 1 >= len(points):
            return None
        return QgsGeometry.fromPolylineXY(points[index:index + 2])

    def _segment_remainder(self, points, index):
        if self._closed_line(points):
            return [points[index + 1:] + points[1:index + 1]]
        return [piece for piece in (points[:index + 1], points[index + 1:]) if len(piece) >= 2]

    def select_at(self, canvas_pt: QgsPointXY) -> None:
        line_id = self.pick_at(canvas_pt)
        if line_id is None or line_id != self._selected:
            self.select_line(line_id)
            return
        self.show_segment_ring(canvas_pt)

    def hover_line(self, line_id: Optional[int]) -> None:
        if line_id != self._hover:
            self._hover = line_id
            self._refresh_bands()

    def pick(self, p: QgsPointXY, tolerance: float) -> Optional[int]:
        """Nearest visible line within ``tolerance`` (in the run's CRS; hidden lines can't be picked)."""
        best, bid = tolerance, None
        pt = QgsGeometry.fromPointXY(p)
        for line in self.displayed_lines():
            bb = QgsRectangle(line["bbox"])
            bb.grow(tolerance)
            if not bb.contains(p):
                continue
            d = line["geom"].distance(pt)
            if d <= best:
                best, bid = d, line["line_id"]
        return bid

    def pick_at(self, canvas_pt: QgsPointXY, px: int = 12) -> Optional[int]:
        """Find the closest displayed line within the given screen-pixel radius."""
        cv = self.canvas()
        best, line_id = cv.mapUnitsPerPixel() * px, None
        transform = crs_util.to_canvas_transform(cv, self.crs)
        try:
            hit_box = self._layer_hit_box(canvas_pt, best, transform)
        except QgsCsException:
            return None
        point = QgsGeometry.fromPointXY(canvas_pt)
        for line in self.displayed_lines():
            if not hit_box.intersects(line["bbox"]):
                continue
            geometry = line["geom"]
            if transform is not None:
                geometry = QgsGeometry(geometry)
                try:
                    geometry.transform(transform)
                except QgsCsException:
                    continue
            distance = geometry.distance(point)
            if 0 <= distance <= best:
                best, line_id = distance, line["line_id"]
        return line_id

    def line_anchor_canvas_px(self, line_id: int):
        """Pixel position (in the canvas widget) of the middle of a line, or None."""
        ln = self._displayed_lines().get(line_id)
        if ln is None:
            return None
        g = (self.selected_segment() if line_id == self._selected else None) or ln["geom"]
        mid = g.interpolate(g.length() / 2.0)
        if mid.isNull():
            return None
        cv = self.canvas()
        p = crs_util.to_canvas_point(cv, mid.asPoint(), self.crs)
        q = cv.getCoordinateTransform().transform(p)
        return int(q.x()), int(q.y())

    def selection_widths(self):
        """``(hover, edge, halo, core)`` pixel widths of the highlight.  Bands are drawn in screen pixels, so the look
        does not change with the map scale.  They are sized from 1 mm at the screen's DPI, so a short selected line is
        always clearly thicker and brighter than its neighbours, the widest of which is the highway with its casing
        (6 px).  The dark edge is the halo plus ``SELECT_EDGE_PX`` each side, so the near-white halo reads on a pale
        yellow street."""
        try:
            nb = 1.0 * self.canvas().logicalDpiX() / 25.4
        except (RuntimeError, AttributeError):
            nb = 3.8
        hover, halo, core = max(7, round(nb * 2.2)), max(14, round(nb * 3.6)), max(7, round(nb * 1.8))
        return hover, halo + round(2 * theme.SELECT_EDGE_PX), halo, core

    @staticmethod
    def hover_widths(class_id: int, hover: int):
        """``(halo, casing, line)`` pixel widths of the hover look of a line of ``class_id``: the line a little wider
        than on the map (0.5 to 1 px), over its dark casing, over a lighter halo that shows at least 2 px each side."""
        line = int(theme.line_width_px(class_id)) + 1
        casing = line + round(2 * theme.LINE_CASING_PX)
        return max(hover, casing + 4), casing, line

    def _dress(self, key: str, line_id: Optional[int]) -> None:
        """Give the ``key`` bands the class colour (and, for hover, the widths) of the line they are about to show."""
        ln = self._displayed_lines().get(line_id) if line_id is not None else None
        if ln is None:
            return
        cid = int(ln["class_id"])
        bands = self._bands[key]
        bands[-1].setColor(QColor(theme.class_colour(cid)))
        if key in ("hover", "segment_rest"):
            for rb, w in zip(bands, self.hover_widths(cid, self.selection_widths()[0])):
                rb.setWidth(w)

    def _band(self, key: str, width: int, colour: QColor) -> QgsRubberBand:
        bands = self._bands.setdefault(key, [])
        rb = QgsRubberBand(self.canvas(), Qgis.GeometryType.Line)
        rb.setColor(colour)
        rb.setWidth(width)
        bands.append(rb)
        return rb

    def _set_band(self, bands: List[QgsRubberBand], line_id: Optional[int], geometry=None) -> None:
        ln = self._displayed_lines().get(line_id) if line_id is not None else None
        for rb in bands:
            if ln is None:
                rb.reset(Qgis.GeometryType.Line)
            else:
                cv = self.canvas()
                geom = geometry if geometry is not None else ln["geom"]
                rb.setToGeometry(crs_util.to_canvas_geometry(cv, geom, self.crs), crs_util.canvas_crs(cv))

    def _refresh_bands(self) -> None:
        if self.closed:
            return
        try:
            if "sel" not in self._bands:
                hover, edge, halo, core = self.selection_widths()
                casing = core + round(2 * theme.LINE_CASING_PX)
                self._band("hover", hover, QColor(247, 245, 251, 190))
                self._band("hover", hover, QColor(theme.LINE_CASING))
                self._band("hover", hover, QColor(theme.TEXT_2))
                self._band("segment_rest", hover, QColor(247, 245, 251, 190))
                self._band("segment_rest", hover, QColor(theme.LINE_CASING))
                self._band("segment_rest", hover, QColor(theme.TEXT_2))
                self._band("sel", edge, QColor(theme.SELECT_EDGE))
                self._band("sel", halo, QColor(theme.SELECT_HALO))
                self._band("sel", casing, QColor(theme.LINE_CASING))
                self._band("sel", core, QColor(theme.TEXT_2))
            hv = self._hover if self._hover != self._selected else None
            self._dress("hover", hv)
            self._dress("sel", self._selected)
            if self._drag_geometry is not None and not self._drag_inside:
                self._bands["sel"][-1].setColor(QColor(theme.WARNING))
            self._set_band(self._bands["hover"], hv)
            segment = self.selected_segment() if self._drag_geometry is None else None
            rest = None
            if segment is not None:
                points = self._editable_vertices(self._selected)
                rest = QgsGeometry.fromMultiPolylineXY(self._segment_remainder(points, self._selected_segment))
            self._dress("segment_rest", self._selected)
            self._set_band(self._bands["segment_rest"], self._selected if rest is not None else None, rest)
            self._set_band(self._bands["sel"], self._selected,
                           self._drag_geometry if self._drag_geometry is not None else segment)
            self._refresh_junction_bands()
            self._refresh_highlight_vertices(hv)
            self._refresh_vertex_target()
        except RuntimeError:
            pass

    def _refresh_junction_bands(self) -> None:
        geometries = [g for lid, g in self._drag_geometries.items() if lid != self._selected]
        bands = self._bands.setdefault("junction", [])
        while len(bands) < len(geometries):
            self._band("junction", 3, QColor(theme.SELECT_HALO))
        for i, band in enumerate(bands):
            if i >= len(geometries) or not self._display_active:
                band.hide()
                continue
            band.setColor(QColor(theme.SELECT_HALO if self._drag_inside else theme.WARNING))
            band.setToGeometry(geometries[i], self.crs)
            band.show()

    def _refresh_highlight_vertices(self, hover: Optional[int]) -> None:
        bands = self._bands.get("vertices")
        if not self._display_active or (not self.show_vertices and self._selected is None):
            if bands:
                bands[0].hide()
            return
        if bands:
            band = bands[0]
        else:
            band = QgsRubberBand(self.canvas(), Qgis.GeometryType.Point)
            band.setIcon(QgsRubberBand.IconType.ICON_CIRCLE)
            band.setIconSize(6)
            band.setFillColor(QColor(theme.TEXT))
            band.setStrokeColor(QColor(theme.LINE_CASING))
            band.setWidth(1)
            band.setZValue(1)
            self._bands["vertices"] = [band]
        points = []
        for line_id in (self._selected, hover if self.show_vertices else None):
            line = self._displayed_lines().get(line_id)
            if line is not None and self.visible(line):
                geom = self._drag_geometry if line_id == self._selected and self._drag_geometry is not None else line["geom"]
                points.extend(QgsPointXY(p) for p in geom.vertices())
        band.reset(Qgis.GeometryType.Point)
        if points:
            band.setToGeometry(QgsGeometry.fromMultiPointXY(points), self.crs)
            band.show()

    def _refresh_vertex_target(self) -> None:
        points = self._editable_vertices(self._selected)
        target = None
        if points and self._vertex_hover is not None and self._vertex_hover < len(points):
            target = points[self._vertex_hover]
        if self._drag_geometry is not None:
            target = None
        for key, point, size, fill in (("vertex_hover", target, 10, QColor(theme.TEXT)),
                                        ("vertex_snap", self._snap_point, 12, QColor(0, 0, 0, 0))):
            bands = self._bands.get(key)
            if point is None or not self._display_active:
                if bands:
                    bands[0].hide()
                continue
            if bands:
                band = bands[0]
            else:
                band = QgsRubberBand(self.canvas(), Qgis.GeometryType.Point)
                band.setIcon(QgsRubberBand.IconType.ICON_CIRCLE)
                band.setIconSize(size)
                band.setWidth(2)
                band.setStrokeColor(QColor(theme.ACCENT))
                band.setFillColor(fill)
                band.setZValue(2)
                self._bands[key] = [band]
            band.setToGeometry(QgsGeometry.fromPointXY(point), self.crs)
            band.show()

    def _clear_bands(self) -> None:
        from qgis.PyQt import sip

        for bands in self._bands.values():
            for rb in bands:
                try:
                    rb.reset(Qgis.GeometryType.Line)
                    sc = rb.scene()
                    if sc is not None:
                        sc.removeItem(rb)
                    sip.delete(rb)
                except (RuntimeError, TypeError):
                    pass
        self._bands = {}

    def canvas(self):
        return self.ctx.iface.mapCanvas()

    def zoom_to_area(self) -> None:
        rect = self.area_geom.boundingBox() if self.ref else self.layer.extent()
        if self.ref is None and not rect.isNull() and rect.isEmpty():
            rect.grow(max(rect.width(), rect.height()) * 0.05)
        crs_util.zoom_to_rect(self.canvas(), rect, self.crs, 1.15)

    def _hook_canvas(self) -> None:
        try:
            self.canvas().destinationCrsChanged.connect(self._on_canvas_crs)
            self._canvas_hooked = True
        except (RuntimeError, AttributeError):
            pass

    def _unhook_canvas(self) -> None:
        if self._canvas_hooked:
            try:
                self.canvas().destinationCrsChanged.disconnect(self._on_canvas_crs)
            except (RuntimeError, TypeError):
                pass
            self._canvas_hooked = False

    def _on_canvas_crs(self) -> None:
        if not self.closed:
            self._cancel_drag()
            self._refresh_bands()
            self._refresh_tile_grid()

    def refresh_export_defaults(self) -> None:
        """Called when RV-Export opens: a fresh timestamp name and the folder for where the project is now."""
        if not self.export_name_edited:
            self.export_name = default_layer_name()
        if not self.export_folder_edited:
            self.export_folder = str(export_mod.default_folder(QgsProject.instance().fileName()))

    def resolve_target(self, name: Optional[str] = None, fmt: Optional[str] = None,
                       folder: Optional[str] = None):
        """``(name, path)`` the export would use: the typed name, or a numbered one when a file in the folder or a
        layer in the project already has it.  Nothing is ever replaced."""
        name = (name or self.export_name or default_layer_name()).strip() or default_layer_name()
        fmt = fmt or self.export_format
        folder = folder or self.export_folder
        taken = [layer.name() for layer in QgsProject.instance().mapLayers().values()]
        return export_mod.unique_target(folder, name, fmt, taken)

    def output_path(self, name: str, fmt: str) -> Path:
        return self.resolve_target(name, fmt)[1]

    def _export_parts(self, stitch_first=False):
        lines = self._stitched_lines() if stitch_first else self.lines
        for line in lines.values():
            if not self.visible(line):
                continue
            parts = [pts for pts in _line_parts(line["geom"]) if len(pts) >= 2]
            for pts in parts:
                length = line["length_m"] if len(parts) == 1 else round(self.line_length_m(pts), 2)
                if length >= MIN_LINE_M:
                    yield line["class_id"], length, pts

    def export_counts(self, stitch_first: bool) -> Dict[str, Any]:
        by_class = {c: 0.0 for c in range(1, 8)}
        lines = 0
        for cid, length, _pts in self._export_parts(stitch_first):
            by_class[cid] = by_class.get(cid, 0.0) + length / 1000.0
            lines += 1
        return {"lines": lines, "km": sum(by_class.values()), "km_by_class": by_class}

    def export(self, name: Optional[str] = None, fmt: Optional[str] = None,
               add_to_map: Optional[bool] = None, folder: Optional[str] = None) -> Dict[str, Any]:
        """Write the lines that are shown.

        Returns {path, folder, name, layer_name, format, feature_count, lines, length_km, by_class_km, layer,
        layer_id, layer_added, add_to_map}.  ``name`` is the final layer name (suffixed when the typed one was
        taken).  "Add to map" adds an OGR layer with ``QgsProject.addMapLayer`` directly: nothing here goes
        through the bridge registry, so it works whether or not the handlers were ever loaded."""
        fmt = fmt or self.export_format
        add = self.export_add_to_map if add_to_map is None else add_to_map
        rows, by = [], {c: 0.0 for c in range(1, 8)}
        for cid, length, pts in self._export_parts():
            by[cid] = by.get(cid, 0.0) + length / 1000.0
            rows.append({"coords": [(p.x(), p.y()) for p in pts], "class_id": cid,
                         "class_name": theme.CLASS_NAMES.get(cid, f"class_{cid}"), "length_m": length})
        try:
            final_name, path = self.resolve_target(name, fmt, folder)
        except Exception as e:
            raise export_mod.explain(e, Path(folder or self.export_folder) / f"x{export_mod.extension(fmt)}") from e
        res = export_mod.write_lines(path, fmt, rows, self.crs.toWkt(), final_name, run_record=self.source.run_record)
        uri = f"{res['path']}|layername={res['layer_name']}" if fmt == "GeoPackage" else res["path"]
        res["style_saved"] = self._store_default_style(uri, fmt)
        layer = None
        if add:
            layer = QgsVectorLayer(uri, final_name, "ogr")
            if layer.isValid():
                self._style_lines(layer, variables=False)
                prj = QgsProject.instance()
                prj.addMapLayer(layer, False)
                prj.layerTreeRoot().insertLayer(0, layer)
            else:
                layer = None
        res.update(lines=len(rows), length_km=sum(by.values()), by_class_km=by, layer=layer,
                   layer_id=layer.id() if layer else "", layer_added=layer is not None, name=final_name,
                   folder=str(path.parent), add_to_map=add)
        self._unsaved_edits = False
        self._saved_class_on = dict(self.class_on)
        return res

    def has_unsaved_edits(self) -> bool:
        return not self.closed and (self._unsaved_edits
                                    or self.edit_mode and any(self.class_on[line["class_id"]]
                                        != self._saved_class_on[line["class_id"]] for line in self.lines.values()))

    def can_save_in_place(self) -> bool:
        return not self.closed and self.source.can_replace(
            line for line in self.lines.values() if self.class_on[line["class_id"]])

    def save_in_place(self) -> Dict[str, Any]:
        """Save the shown classes through the source provider and return the results card data."""
        source = self.source
        path = Path(source.path) if source.path else Path(self.export_folder) / self.layer_name
        if not self.can_save_in_place():
            raise export_mod.ExportError(export_mod.NOT_WRITABLE, path.parent)
        rows = [line for line in self.lines.values() if self.class_on[line["class_id"]]]
        try:
            source.replace_lines(rows)
        except (OSError, RuntimeError, ValueError) as e:
            raise export_mod.explain(e, path) from e

        layer = source.layer
        layer.reload()
        layer.updateExtents(force=True)
        layer.triggerRepaint()
        style_saved = bool(source.format and self._store_default_style(layer.source(), source.format))
        source.set_visible(True)
        self._unsaved_edits = False
        self._saved_class_on = dict(self.class_on)
        by = {cid: 0.0 for cid in self.class_on}
        for line in rows:
            by[line["class_id"]] += line["length_m"] / 1000.0
        return {"path": source.path, "folder": str(path.parent), "name": layer.name(),
                "layer_name": source.layer_name or layer.name(), "format": source.format, "crs": self.crs.authid(),
                "feature_count": layer.featureCount(), "lines": len(rows), "length_km": sum(by.values()),
                "by_class_km": by, "layer": layer, "layer_id": source.layer_id, "layer_added": True,
                "add_to_map": True, "style_saved": style_saved}

    def _store_default_style(self, uri: str, fmt: str) -> bool:
        """The exported file carries the line palette as its default style, so it looks the same when it is
        opened later or elsewhere: inside a GeoPackage (its layer_styles table), as a .qml beside a GeoJSON or a
        Shapefile.  Never fails the export: the lines are written by then, and taking them back after QGIS opened the
        file could itself fail on Windows and leave a partial file.  A failure goes to the message log only (QGIS's
        own text is never shown); an empty .qml it left is removed.  True when the style was saved."""
        qml = export_mod.style_file(uri.split("|", 1)[0])
        why = ""
        try:
            lyr = QgsVectorLayer(uri, "style", "ogr")
            if not lyr.isValid():
                why = "the exported file could not be opened again"
            else:
                self._style_lines(lyr, variables=False)
                cat = QgsMapLayer.StyleCategory.AllStyleCategories
                if fmt == "GeoPackage":
                    save = getattr(lyr, "saveStyleToDatabaseV2", None) or lyr.saveStyleToDatabase
                    r = save("Road Extractor", "Road Extractor line palette", True, "", cat)
                    why = (r[-1] if isinstance(r, tuple) else r) or ""
                else:
                    msg, ok = lyr.saveDefaultStyle(cat)
                    why = "" if ok else (msg or "not saved")
            del lyr
        except Exception as e:
            why = f"{type(e).__name__}: {e}"
        if why:
            _log(f"Export: the line style was not saved with {uri}: {why}")
            try:
                if qml is not None and qml.exists() and qml.stat().st_size == 0:
                    qml.unlink()
            except OSError:
                pass
        return not why

    def activate_tool(self) -> None:
        """Make the review tool (hover, click, keys, pan) the canvas tool."""
        from .review_tool import ReviewTool

        cv = self.canvas()
        if self.tool is None:
            self.tool = ReviewTool(cv, self)
        cur = cv.mapTool()
        if cur is not self.tool and not getattr(cur, "_trb", False):
            self.prev_tool = cur
        self.keys_wanted = True
        cv.setMapTool(self.tool)

    def rearm(self, force: bool = False) -> bool:
        """Put the review tool back on the canvas after another QGIS map tool (Pan, Identify, Zoom In) took over.
        Called when the pointer or focus comes back to the panel, on window activation and by "Select lines".
        True when the tool was put back."""
        if self.closed or self.step != "keep" or not (self.keys_wanted or force) or self.tool_active():
            return False
        self.activate_tool()
        return True

    def release_tool(self) -> None:
        cv = self.canvas()
        self.keys_wanted = False
        self.hide_ring()
        self._hover = None
        self._refresh_bands()
        if self.tool is not None:
            self.tool.release()
        if self.tool is not None and cv.mapTool() is self.tool:
            cv.unsetMapTool(self.tool)
            if self.prev_tool is not None:
                try:
                    cv.setMapTool(self.prev_tool)
                except RuntimeError:
                    pass

    def tool_active(self) -> bool:
        return self.tool is not None and self.canvas().mapTool() is self.tool

    def has_lines(self) -> bool:
        return bool(self.lines)

    def close(self) -> None:
        """Remove every review layer, band and hook, and restore the map tool.  Raw lines are not kept."""
        if self.closed:
            return
        self._cancel_drag()
        self.closed = True
        if self.edit_mode:
            try:
                self.source.layer.editingStarted.disconnect(self._layer_changed)
                self.source.layer.editingStopped.disconnect(self._layer_changed)
            except RuntimeError:
                pass
        self.keys_wanted = False
        self._deb.stop()
        try:
            self.closing.emit()
        except RuntimeError:
            pass
        self._unhook_canvas()
        self._clear_bands()
        self.clear_boundary_preview()
        self._boundary_originals.clear()
        self._tile_grid_geom = None
        self._tile_cells = None
        self._boundary_cells = None
        self.handler = None
        tool, self.tool = self.tool, None
        if tool is not None:
            try:
                cv = self.canvas()
                if cv.mapTool() is tool:
                    cv.unsetMapTool(tool)
                    if self.prev_tool is not None and not getattr(self.prev_tool, "_trb", False):
                        try:
                            cv.setMapTool(self.prev_tool)
                        except RuntimeError:
                            pass
                tool.release()
                from qgis.PyQt import sip
                sip.delete(tool)
            except RuntimeError:
                pass
        self.prev_tool = None
        self._unwatch_removal()
        prj = QgsProject.instance()
        try:
            self.layer.rollBack()
        except Exception:  # nosec B110
            pass
        root = prj.layerTreeRoot()
        if self.group is not None:
            try:
                root.removeChildNode(self.group)
            except Exception:  # nosec B110
                pass
        prj.removeMapLayers([i for i in self._layer_ids if prj.mapLayer(i) is not None])
        self.layers.clear()
        self.source.set_visible(True)
