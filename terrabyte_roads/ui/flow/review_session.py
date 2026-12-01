"""Manage the review layer, line filters, editing, boundary stitching and export in QGIS."""
from __future__ import annotations

import json
import time
import weakref

from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
from qgis.core import (Qgis, QgsCoordinateReferenceSystem, QgsExpressionContextUtils, QgsFeature, QgsFillSymbol,
                       QgsGeometry, QgsInvertedPolygonRenderer, QgsMapLayer, QgsMarkerLineSymbolLayer,
                       QgsMarkerSymbol, QgsPointXY, QgsProject, QgsRectangle, QgsRuleBasedRenderer,
                       QgsSingleSymbolRenderer, QgsVectorLayer, QgsVectorSimplifyMethod)
from qgis.gui import QgsRubberBand
from qgis.PyQt.QtCore import QObject, QTimer, pyqtSignal
from qgis.PyQt.QtGui import QColor

from ...cloud.runref import RunRef
from ...core import export as export_mod
from ...core import paths as core_paths
from ...core.numbers import counted
from .. import theme
from . import boundary_cleanup, crs_util, ground

GROUP_NAME = "TerraByte review"
DEBOUNCE_MS = 120
MIN_LINE_M = export_mod.MIN_LINE_M
FOREIGN_UNDO_S = 2.0
DEFAULT_OFF = (6,)
DELETE_LINE_COMMAND = "Delete line"
CLEAN_BOUNDARIES_COMMAND = "Clean tile boundaries"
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
    closing = pyqtSignal()
    lost = pyqtSignal()

    def __init__(self, ctx, result: Dict[str, Any], summary: Optional[Dict[str, Any]] = None):
        super().__init__()
        self.ctx = ctx
        self.result = result
        self.summary = dict(summary or {})
        self.run_id = result.get("run_id") or self.summary.get("run_id") or ""
        ref = RunRef.from_client_ref(result.get("client_ref"))
        if ref is None:
            raise ValueError("This run has no map reference (client_ref), so its lines can't be placed on the map.")
        self.ref = ref
        self.crs = _crs(ref.crs)
        self.gsd = float(ref.gsd_m or 0.5)
        result_summary = result.get("summary") or {}
        used = result_summary.get("tiles_used", self.summary.get("tiles_used"))
        self.tiles_used = int(used or 0)
        self.n_tiles = ref.rows * ref.cols
        run = getattr(ctx, "run", None)
        mine = run is not None and bool(self.run_id) and getattr(run, "run_id", None) == self.run_id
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
        self.show_tile_grid = True
        self._display_active = True
        held = self.summary.get("tiles_held", result_summary.get("tiles_held"))
        self.tiles_held: Optional[int] = int(held) if isinstance(held, int) and not isinstance(held, bool) else None
        self.partial = self.tiles_held is not None and self.tiles_held < self.tiles_charged
        self.tiles_inferred = self.tiles_used if used is not None else self.tiles_held
        if self.tiles_inferred is None and mine:
            self.tiles_inferred = getattr(run, "tiles_decoded", self.tiles_ran)
        self.layer_name = default_layer_name()
        self.class_on: Dict[int, bool] = {c: c not in DEFAULT_OFF for c in range(1, 8)}
        self.export_name = default_layer_name()
        self.export_name_edited = False
        self.export_format = "GeoPackage"
        self.export_add_to_map = True
        self.export_folder = str(export_mod.default_folder(QgsProject.instance().fileName()))
        self.export_folder_edited = False
        self._selected: Optional[int] = None
        self._hover: Optional[int] = None
        self._bands: Dict[str, List[QgsRubberBand]] = {}
        self._canvas_hooked = False
        self.step = "keep"
        self.handler = None
        self.closed = False
        self._dirty = True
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
        self._boundary_node.visibilityChanged.connect(self._sync_boundary_visibility)
        self._layer_ids = [layer.id() for layer in list(self.layers.values()) + [self.layer]]
        self._watch_removal()
        self._load_lines(self._clip_lines(result.get("lines") or []))
        self._begin_editing()
        self._apply_filters()
        self._hook_canvas()

    def _area_clip(self) -> Optional[QgsGeometry]:
        """The drawn area (inside the raster), widened by one pixel.  Lines can also come back over the black
        padding that fills the grid beyond the raster edge; everything outside this area is dropped."""
        wkt = self.ref.area_wkt
        if not wkt:
            return None
        g = QgsGeometry.fromWkt(wkt)
        if g.isNull() or g.isEmpty():
            return None
        self._area_exact = g
        return g.buffer(abs(self.ref.pixel_size), 4)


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
        return [QgsPointXY(*self.ref.pixel_to_map(x, y)) for x, y in pts]

    def to_px(self, pts) -> np.ndarray:
        return np.array([self.ref.map_to_pixel(p.x(), p.y()) for p in pts], float)

    def px_len_m(self, px: np.ndarray) -> float:
        """True ground metres of a pixel path: measured on the ellipsoid for a geographic or Web Mercator run CRS
        (pixel sizes differ east-west and north-south there), planar in metres otherwise."""
        pts = np.asarray(px, float)
        if len(pts) < 2:
            return 0.0
        return ground.line_length_m([(p.x(), p.y()) for p in self.to_map(pts)], self.crs)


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
        self.layer.setCustomProperty("terrabyte_roads/review", True)
        prj.addMapLayer(self.layer, False)
        root = prj.layerTreeRoot()
        self._review_node = root.insertLayer(0, self.layer)
        comparison = QgsVectorLayer(self._uri("LineString", fields), "Road boundary comparison", "memory")
        comparison.setReadOnly(True)
        comparison.setCustomProperty("terrabyte_roads/review", True)
        prj.addMapLayer(comparison, False)
        self._boundary_node = root.insertLayer(1, comparison)
        self._boundary_node.setItemVisibilityChecked(False)
        self.layers["boundary_comparison"] = comparison
        self.group = root.insertGroup(0, GROUP_NAME)
        area = QgsGeometry.fromWkt(self.ref.area_wkt) if self.ref.area_wkt else QgsGeometry()
        if area.isNull() or area.isEmpty():
            x0, y0, _, _ = self.ref.tile_rect_map(self.ref.rows - 1, 0)
            _, _, x1, y1 = self.ref.tile_rect_map(0, self.ref.cols - 1)
            area = QgsGeometry.fromRect(QgsRectangle(x0, y0, x1, y1))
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
        self._style_lines(self.layer)
        self._style_lines(comparison)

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
        if self._ours_leaving() or not set(ids) & set(self._layer_ids):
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
        self.layer.startEditing()
        for sig in (self.layer.attributeValueChanged, self.layer.featuresDeleted, self.layer.featureAdded,
                    self.layer.geometryChanged, self.layer.afterRollBack, self.layer.undoStack().indexChanged):
            sig.connect(self._mark_dirty)
            sig.connect(self._layer_changed)
        self.layer.undoStack().indexChanged.connect(self._stack_moved)

    def _stack_moved(self, *_a) -> None:
        if not self._own_edit:
            self._foreign_undo_at = time.monotonic()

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
            except Exception:  # nosec B110
                pass
        QTimer.singleShot(0, fire)

    def _mark_dirty(self, *a) -> None:
        if self.closed:
            return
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

    def _line_tiles(self, tiles) -> tuple[tuple[int, int], ...]:
        if not isinstance(tiles, (list, tuple)):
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
                    lid = int(f["line_id"])
                    g = QgsGeometry(f.geometry())
                    sources = f[TILE_SOURCES_FIELD]
                    try:
                        tiles = self._line_tiles(json.loads(sources)) if isinstance(sources, str) else ()
                    except json.JSONDecodeError:
                        tiles = ()
                    fresh[lid] = {"fid": f.id(), "line_id": lid, "class_id": int(f["class_id"]),
                                  "length_m": float(f["length_m"]), "geom": g, "bbox": g.boundingBox(), "tiles": tiles}
            except RuntimeError:
                self._announce_lost()
                self._dirty = False
                return self._lines
            self._lines = fresh
            self._dirty = False
        return self._lines

    def set_class_on(self, cid: int, on: bool) -> None:
        self.class_on[int(cid)] = bool(on)
        self._boundary_edits = None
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
            for layer in (self.layer, self.layers["boundary_comparison"]):
                self._push_variables(layer)
                layer.triggerRepaint()
        except RuntimeError:
            self._announce_lost()

    def visible(self, ln) -> bool:
        return ln["length_m"] >= MIN_LINE_M and self.class_on.get(ln["class_id"], True)

    def visible_lines(self) -> List[Dict[str, Any]]:
        return [line for line in self.lines.values() if self.visible(line)]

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
        for layer in (self.layer, self.layers["boundary_comparison"]):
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
            self._tile_grid_geom = QgsGeometry.collectGeometry(rects)
        return self._tile_grid_geom

    def _refresh_tile_grid(self) -> None:
        if self.closed:
            return
        bands = self._bands.get("tile_grid")
        if not (self.show_tile_grid and self._display_active):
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
        return boundary_cleanup.auto_gap_m(self.ref)

    def preview_boundary_cleanup(self, max_gap_m: Optional[float] = None, show: bool = True) -> int:
        """Show the original or stitched lines and return the proposed join count."""
        if self.closed or not self._display_active:
            return 0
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
        self._boundary_node.setItemVisibilityChecked(visible and self._boundary_view is not None)
        if not visible:
            self.deselect()

    def _set_boundary_view(self, view: Optional[Dict[int, Dict[str, Any]]]) -> None:
        if view is self._boundary_view:
            return
        self._boundary_view = view
        if self.closed or getattr(self, "_lost_sent", False):
            return
        self._sync_boundary_visibility()
        self._apply_filters()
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
        if self.closed or not edits:
            return 0
        current = self.lines
        stitches = []
        length_field = self.layer.fields().indexFromName("length_m")
        tiles_field = self.layer.fields().indexFromName(TILE_SOURCES_FIELD)
        class_field = self.layer.fields().indexFromName("class")
        class_id_field = self.layer.fields().indexFromName("class_id")
        if not self.layer.isEditable() and not self.layer.startEditing():
            return 0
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
        finally:
            if applied:
                self.layer.endEditCommand()
            else:
                self.layer.destroyEditCommand()
            self._own_edit = False
        self.clear_boundary_preview()
        for lid, signature, originals in stitches:
            self._boundary_originals.setdefault(lid, {})[signature] = originals
        self._dirty = True
        self.deselect()
        self.changed.emit()
        return sum(edit.joins for edit in edits)

    def can_undo_boundary_cleanup(self) -> bool:
        return self.layer.undoStack().undoText() == CLEAN_BOUNDARIES_COMMAND

    def delete_line(self, line_id: Optional[int] = None) -> bool:
        if line_id is None:
            if not self.can_delete_selected_line():
                return False
            line_id = self._selected
        ln = self.lines.get(line_id) if line_id is not None else None
        if ln is None:
            return False
        if not self.layer.isEditable():
            self.layer.startEditing()
        self._own_edit = True
        try:
            self.layer.beginEditCommand(DELETE_LINE_COMMAND)
            ok = self.layer.deleteFeature(ln["fid"])
            if ok:
                self.layer.endEditCommand()
            else:
                self.layer.destroyEditCommand()
        finally:
            self._own_edit = False
        if not ok:
            return False
        self._dirty = True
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

    def can_undo(self) -> bool:
        return self.layer.undoStack().canUndo()

    def undo(self) -> bool:
        if not self.can_undo():
            return False
        stack = self.layer.undoStack()
        restores_delete = stack.undoText() == DELETE_LINE_COMMAND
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
        return line is not None and not line.get("comparison", False)

    def select_line(self, line_id: Optional[int]) -> None:
        ln = self._displayed_lines().get(line_id) if line_id is not None else None
        new = line_id if ln is not None and self.visible(ln) else None
        if new != self._selected:
            self._selected = new
            self.selection_changed.emit(-1 if new is None else int(new))
        self._hover = None
        self._refresh_bands()

    def deselect(self) -> None:
        self.select_line(None)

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
        """Hit-test a click or hover given in the MAP CRS (what the canvas hands a map tool).  Both the point and
        the pixel tolerance are carried into the run's CRS, so it works when the two differ."""
        cv = self.canvas()
        try:
            p = crs_util.from_canvas_point(cv, canvas_pt, self.crs)
            m = cv.mapUnitsPerPixel() * px
            tol = max(p.distance(crs_util.from_canvas_point(cv, QgsPointXY(canvas_pt.x() + m, canvas_pt.y()), self.crs)),
                      p.distance(crs_util.from_canvas_point(cv, QgsPointXY(canvas_pt.x(), canvas_pt.y() + m), self.crs)))
        except Exception:
            return None
        return self.pick(p, tol)

    def line_anchor_canvas_px(self, line_id: int):
        """Pixel position (in the canvas widget) of the middle of a line, or None."""
        ln = self._displayed_lines().get(line_id)
        if ln is None:
            return None
        g = ln["geom"]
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
        if key == "hover":
            for rb, w in zip(bands, self.hover_widths(cid, self.selection_widths()[0])):
                rb.setWidth(w)

    def _band(self, key: str, width: int, colour: QColor) -> QgsRubberBand:
        bands = self._bands.setdefault(key, [])
        rb = QgsRubberBand(self.canvas(), Qgis.GeometryType.Line)
        rb.setColor(colour)
        rb.setWidth(width)
        bands.append(rb)
        return rb

    def _set_band(self, bands: List[QgsRubberBand], line_id: Optional[int]) -> None:
        ln = self._displayed_lines().get(line_id) if line_id is not None else None
        for rb in bands:
            if ln is None:
                rb.reset(Qgis.GeometryType.Line)
            else:
                cv = self.canvas()
                rb.setToGeometry(crs_util.to_canvas_geometry(cv, ln["geom"], self.crs), crs_util.canvas_crs(cv))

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
                self._band("sel", edge, QColor(theme.SELECT_EDGE))
                self._band("sel", halo, QColor(theme.SELECT_HALO))
                self._band("sel", casing, QColor(theme.LINE_CASING))
                self._band("sel", core, QColor(theme.TEXT_2))
            hv = self._hover if self._hover != self._selected else None
            self._dress("hover", hv)
            self._dress("sel", self._selected)
            self._set_band(self._bands["hover"], hv)
            self._set_band(self._bands["sel"], self._selected)
            self._refresh_highlight_vertices(hv)
        except RuntimeError:
            pass

    def _refresh_highlight_vertices(self, hover: Optional[int]) -> None:
        bands = self._bands.get("vertices")
        if not (self.show_vertices and self._display_active):
            if bands:
                bands[0].hide()
            return
        if bands:
            band = bands[0]
        else:
            band = QgsRubberBand(self.canvas(), Qgis.GeometryType.Point)
            band.setIcon(QgsRubberBand.ICON_CIRCLE)
            band.setIconSize(6)
            band.setFillColor(QColor(theme.TEXT))
            band.setStrokeColor(QColor(theme.LINE_CASING))
            band.setWidth(1)
            band.setZValue(1)
            self._bands["vertices"] = [band]
        points = []
        for line_id in (self._selected, hover):
            line = self._displayed_lines().get(line_id)
            if line is not None and self.visible(line):
                points.extend(QgsPointXY(p) for p in line["geom"].vertices())
        band.reset(Qgis.GeometryType.Point)
        if points:
            band.setToGeometry(QgsGeometry.fromMultiPointXY(points), self.crs)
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
        crs_util.zoom_to_rect(self.canvas(), self.area_geom.boundingBox(), self.crs, 1.15)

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
                length = line["length_m"] if len(parts) == 1 else round(self.px_len_m(self.to_px(pts)), 2)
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
        res = export_mod.write_lines(path, fmt, rows, self.crs.toWkt(), final_name)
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
        return res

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
        self.closed = True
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
