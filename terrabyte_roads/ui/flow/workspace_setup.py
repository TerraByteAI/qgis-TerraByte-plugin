"""Raster, area and estimate controls for the extraction workspace."""
from __future__ import annotations

import weakref

from qgis.core import QgsGeometry, QgsProject, QgsRectangle
from qgis.PyQt.QtCore import QTimer, Qt
from qgis.PyQt.QtGui import QKeySequence, QShortcut
from qgis.PyQt.QtWidgets import QComboBox, QSizePolicy

from ...cloud import estimate
from ...cloud.grid import RUN_TILE_LIMIT, area_tiles_label, compute_grid, inspect_layer, km2_label, tile_cost_label
from ...core.numbers import count
from .. import icons, theme
from ..widgets import ArrowButton, Screen, button, card, hbox, label, name_combo, set_tip, style_combo_popup, vbox
from . import crs_util, extract, resolution
from .map_tools import AreaPreview, DrawAreaTool, DrawKeys, drawn_km2, outside_text


class WorkspaceSetup(Screen):
    """Keep the raster, area and extraction controls together in the dock."""

    def __init__(self, ctx):
        super().__init__(ctx)
        self.setObjectName("workspaceSetup")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"QWidget#workspaceSetup{{background:{theme.BG_COVER};}}")
        self.tool = None
        self._previous_tool = None
        self._preview = None
        self._preview_keys = DrawKeys(ctx.iface.mapCanvas(), ctx.panel)
        self._preview_keys.setParent(self)
        self.destroyed.connect(self._preview_keys.detach)
        self._active = False
        self._resume_drawing = False
        self._layer_key = None
        self._resolution_key = None
        self._binding_resolution = False
        self._starting_area = None
        self._draw_note = ""

        lay = vbox(self, margins=(20, 20, 20, 20), spacing=18)
        image_card = card(name="workspaceImageCard")
        image_layout = vbox(image_card, margins=(16, 14, 16, 16), spacing=12)
        lay.addWidget(image_card)
        imagery_label = label("Imagery", wrap=False, name="imageryLabel")
        imagery_label.setStyleSheet("font-size:16px; font-weight:600;")
        imagery_row = hbox(spacing=8)
        imagery_row.addWidget(imagery_label)
        imagery_row.addStretch(1)
        self.zoom_btn = button("Zoom to imagery", link=True, name="zoomToImagery",
                               on_click=lambda: extract.zoom_to_imagery(ctx))
        imagery_row.addWidget(self.zoom_btn)
        image_layout.addLayout(imagery_row)

        picker_row = hbox(spacing=8)
        self.combo = QComboBox()
        self.combo.setObjectName("imageryCombo")
        self.combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.combo.setMinimumHeight(42)
        name_combo(self.combo, "Imagery", "Pick a raster layer from the project")
        style_combo_popup(self.combo)
        self.combo.activated.connect(lambda _index: self.pick_layer(self.combo.currentData()))
        picker_row.addWidget(self.combo, 1)
        self.add_btn = button("Add raster…", name="addRasterButton", on_click=lambda: extract.add_raster(ctx))
        self.add_btn.setMinimumHeight(42)
        picker_row.addWidget(self.add_btn)
        image_layout.addLayout(picker_row)
        self.imagery_error = label("", danger=True, name="imageryError")
        image_layout.addWidget(self.imagery_error)

        self.res_card = extract.ResolutionCard(on_change=self._resolution_changed, compact=True)
        lay.addWidget(self.res_card)

        area_card = card(name="workspaceAreaCard")
        area_layout = vbox(area_card, margins=(16, 14, 16, 16), spacing=12)
        lay.addWidget(area_card)
        area_title = hbox(spacing=8)
        heading = label("Region", wrap=False)
        heading.setStyleSheet("font-size:16px; font-weight:600;")
        area_title.addWidget(heading)
        self.area_lb = label("", muted=True, name="selectedArea")
        self.area_lb.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        area_title.addWidget(self.area_lb, 1)
        area_layout.addLayout(area_title)
        area_actions = hbox(spacing=8)
        self.draw_btn = button("Draw area", name="drawAreaButton", on_click=self._toggle_draw)
        self.whole_btn = button("Use whole image", name="wholeImageButton", on_click=self.use_whole_image)
        self.draw_btn.setIcon(icons.icon("map-polygon", 14, theme.ACCENT))
        self.whole_btn.setIcon(icons.icon("image", 14, theme.TEXT_2))
        self.draw_btn.setMinimumHeight(42)
        self.whole_btn.setMinimumHeight(42)
        area_actions.addWidget(self.draw_btn, 1)
        area_actions.addWidget(self.whole_btn, 1)
        area_layout.addLayout(area_actions)

        summary = vbox(spacing=6)
        lay.addLayout(summary)
        self.estimate_lb = label("", name="runEstimate")
        self.estimate_lb.setStyleSheet("font-size:18px; font-weight:600;")
        summary.addWidget(self.estimate_lb)
        self.note_lb = label("", muted=True, name="runNote")
        summary.addWidget(self.note_lb)
        self.request_quota = button("Request quota increase", link=True, name="requestQuotaButton",
                                    on_click=lambda: ctx.open_url(extract.QUOTA_MAILTO))
        lay.addWidget(self.request_quota, 0, Qt.AlignmentFlag.AlignLeft)

        self.extract_btn = ArrowButton("Extract lines")
        self.extract_btn.setObjectName("extractButton")
        self.extract_btn.clicked.connect(self.extract)
        self.extract_btn.setMinimumHeight(52)
        lay.addWidget(self.extract_btn)
        lay.addStretch(1)

        self._esc = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._esc.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._esc.setEnabled(False)
        self._esc.activated.connect(self._cancel_drawing)
        self._balance_poll = QTimer(self)
        self._balance_poll.setInterval(extract.OVER_BUDGET_POLL_MS)
        self._balance_poll.timeout.connect(self._read_balance)
        self._project_refresh = QTimer(self)
        self._project_refresh.setSingleShot(True)
        self._project_refresh.timeout.connect(self._refresh_layers)

        ctx.account_changed.connect(self.refresh)
        ctx.meta_changed.connect(self.refresh)
        project = QgsProject.instance()
        project.layersAdded.connect(self._layers_changed)
        project.layersRemoved.connect(self._layers_changed)
        self.refresh()

    @property
    def pending(self):
        return self.ctx.area

    def on_show(self, board=None, **_kw) -> None:
        self._active = True
        self._draw_note = self.ctx.extras.pop("draw_note", "")
        self._refresh_layers()
        if (board or self.ctx.current_board) == "EX-DrawArea" and self.tool is None:
            self.begin_drawing()
        self._read_balance()

    def on_hide(self) -> None:
        self._active = False
        self._starting_area = None
        self._balance_poll.stop()
        self._project_refresh.stop()
        self._release_tool()
        self._clear_preview()

    def on_panel_hidden(self) -> None:
        if self._active:
            self._resume_drawing = self.tool is not None
        self.on_hide()

    def on_panel_shown(self) -> None:
        self._active = True
        resume, self._resume_drawing = self._resume_drawing, False
        self._refresh_layers()
        if resume:
            self.begin_drawing()
        self._read_balance()

    def _read_balance(self) -> None:
        if self._active and not self.ctx.account_loading:
            self.ctx.read_balance()

    def _layers_changed(self, *_args) -> None:
        if self._active:
            self._project_refresh.start(0)

    def _refresh_layers(self) -> None:
        rasters = extract.file_rasters()
        chosen = self.ctx.extras.get("layer_id")
        layer = next((raster for raster in rasters if raster.id() == chosen), None)
        if layer is None and rasters:
            layer = extract.selected_layer(self.ctx)
        self.combo.blockSignals(True)
        try:
            self.combo.clear()
            for raster in rasters:
                self.combo.addItem(raster.name(), raster.id())
            if layer is None:
                self.combo.addItem("No raster in this project")
            else:
                self.combo.setCurrentIndex(self.combo.findData(layer.id()))
        finally:
            self.combo.blockSignals(False)
        self.combo.setEnabled(bool(rasters))
        info = inspect_layer(layer) if layer is not None else None
        key = (info.layer_id, info.source) if info is not None and info.usable else None
        if key != self._layer_key and self._layer_key is not None:
            self._discard_area()
        self._layer_key = key
        if layer is None:
            self.ctx.extras.pop("layer_id", None)
            self.ctx.extras.pop("imagery_check", None)
        else:
            self.ctx.extras["layer_id"] = layer.id()
            self.ctx.extras["imagery_check"] = info
        self.ctx.imagery = info if key is not None else None

        choice = resolution.choice_for(self.ctx, self.ctx.imagery)
        self.res_card.setVisible(choice is not None)
        self.zoom_btn.setVisible(self.ctx.imagery is not None)
        message = info.message if info is not None and not info.usable else ""
        self._show_text(self.imagery_error, message)
        if choice is not None:
            self._binding_resolution = True
            try:
                self.res_card.bind(choice, info)
            finally:
                self._binding_resolution = False
        self._resolution_changed()

    def pick_layer(self, layer_id) -> None:
        """Select a project raster and bring it into view."""
        if layer_id is None or layer_id == self.ctx.extras.get("layer_id"):
            return
        self.ctx.extras["layer_id"] = layer_id
        self._refresh_layers()
        extract.zoom_to_imagery(self.ctx)

    def _resolution_changed(self) -> None:
        if self._binding_resolution:
            return
        ctx = self.ctx
        info = resolution.run_imagery(ctx)
        key = (info.image_gsd_m, info.gsd_m, info.image_from, info.target_choice) if info is not None else None
        if key != self._resolution_key:
            self._release_tool()
        self._resolution_key = key
        area = ctx.area
        if info is not None and area is not None:
            area_key = (area.image_m, area.gsd_m, area.image_from, area.target_choice)
            if area.crs != info.crs:
                self._discard_area()
            elif key != area_key or not extract.area_matches_imagery(area, ctx.imagery, info):
                grid = compute_grid(info, QgsGeometry.fromWkt(area.geometry_wkt), source=area.source)
                if grid is not None and grid.tile_count:
                    ctx.area = grid
                    self._read_balance()
                else:
                    self._discard_area()
                    self._draw_note = "The selected area has no tiles at this resolution."
        if info is None:
            self._clear_preview()
        else:
            self._show_preview()
        self.refresh()

    def _discard_area(self) -> None:
        self.ctx.area = None
        self._starting_area = None
        self._draw_note = ""
        self._resume_drawing = False
        self._release_tool()
        self._clear_preview()

    def _toggle_draw(self) -> None:
        if self.tool is None:
            self.begin_drawing()
        else:
            self._cancel_drawing()

    def begin_drawing(self) -> bool:
        info = resolution.run_imagery(self.ctx)
        if not self._active or info is None or not extract.imagery_in_project(self.ctx):
            return False
        if self.tool is not None:
            return True
        canvas = self.ctx.iface.mapCanvas()
        self._clear_preview()
        self._previous_tool = canvas.mapTool()
        self.tool = DrawAreaTool(canvas, info, self.ctx.tiles_left, panel=self.ctx.panel)
        self.tool.changed.connect(self.refresh)
        self.tool.drawn.connect(self._area_drawn)
        self.tool.cancelled.connect(self._cancel_drawing)
        self.tool.deactivated.connect(self._draw_tool_deactivated)
        self._esc.setEnabled(True)
        extract.zoom_to_imagery(self.ctx, only_if_out_of_view=True)
        canvas.setMapTool(self.tool)
        self.refresh()
        return True

    def use_whole_image(self) -> bool:
        if not self.begin_drawing():
            return False
        tool = self.tool
        canvas = self.ctx.iface.mapCanvas()
        info = tool.info
        bounds = crs_util.to_canvas_rect(canvas, QgsRectangle(*info.extent), info.crs)
        if not bounds.isNull() and not canvas.extent().contains(bounds):
            extract.zoom_to_imagery(self.ctx)
        return tool.use_whole_image()

    def _area_drawn(self, _geom) -> None:
        self.ctx.area = self.tool.area
        self._draw_note = ""
        self._release_tool(keep_preview=True)
        self._show_preview()
        self.refresh()
        self._read_balance()

    def _draw_tool_deactivated(self) -> None:
        if self.tool is not None:
            QTimer.singleShot(0, self._cancel_inactive_tool)

    def _cancel_inactive_tool(self) -> None:
        if self.tool is not None and self.ctx.iface.mapCanvas().mapTool() is not self.tool:
            self._cancel_drawing()

    def _cancel_drawing(self) -> None:
        self._release_tool()
        self._show_preview()
        self.refresh()

    def _release_tool(self, keep_preview=False) -> None:
        tool, self.tool = self.tool, None
        previous, self._previous_tool = self._previous_tool, None
        self._esc.setEnabled(False)
        if tool is None:
            return
        canvas = self.ctx.iface.mapCanvas()
        if canvas.mapTool() is tool:
            try:
                if previous is not None:
                    canvas.setMapTool(previous)
                else:
                    canvas.unsetMapTool(tool)
            except RuntimeError:
                canvas.unsetMapTool(tool)
        if keep_preview:
            self._preview = tool.detach_preview()
            self.ctx.extras["overlay"] = self._preview
        else:
            tool.clear()
        tool.deleteLater()

    def _clear_preview(self) -> None:
        self._preview_keys.detach()
        if self._preview is not None and self.ctx.extras.get("overlay") is self._preview:
            extract.clear_overlay(self.ctx)
        self._preview = None

    def _show_preview(self) -> None:
        if not self._active or self.tool is not None or self.ctx.area is None:
            return
        if self.ctx.area.whole_image:
            self._preview_keys.detach()
        else:
            self._preview_keys.attach()
        overlay = self.ctx.extras.get("overlay")
        if self._preview is not None and overlay is self._preview:
            if self._preview.area is not self.ctx.area:
                self._preview.set_area(self.ctx.area)
            return
        extract.clear_overlay(self.ctx)
        self._preview = AreaPreview(self.ctx.iface.mapCanvas())
        self._preview.set_area(self.ctx.area)
        self.ctx.extras["overlay"] = self._preview

    @staticmethod
    def _show_text(widget, text) -> None:
        if widget.text() != text:
            widget.setText(text)
        widget.setVisible(bool(text))

    def refresh(self) -> None:
        """Update the area and estimate as map or balance state changes."""
        ctx = self.ctx
        drawing = self.tool is not None
        area = self.tool.area if drawing else ctx.area
        priced_area = area if self._resolution_key is not None else None
        left = ctx.tiles_left()
        over_run = priced_area is not None and extract.over_run_limit(priced_area.tile_count)
        over_balance = (priced_area is not None and not priced_area.upper_bound and left is not None
                        and priced_area.tile_count > left)
        starting = self._starting_area is not None
        ready = self._active and self._resolution_key is not None and not starting
        self.draw_btn.setEnabled(ready)
        self.whole_btn.setEnabled(ready)
        self.draw_btn.setText("Cancel drawing" if drawing else "Redraw area" if ctx.area is not None else "Draw area")
        if area is not None and area.tile_count:
            kind = "Whole image" if area.whole_image else "Drawn area"
            self.area_lb.setText(f"{kind} · {km2_label(drawn_km2(area))}")
        else:
            self.area_lb.setText("Drag a rectangle on the map" if drawing else "No area selected")

        caption = self._estimate_text(priced_area) if priced_area is not None and priced_area.tile_count else ""
        self._show_text(self.estimate_lb, caption)
        self._show_text(self.note_lb, self._status_text(priced_area, left, over_run, over_balance))
        self.note_lb.setStyleSheet(f"color:{theme.DANGER if over_run or over_balance else theme.TEXT_2};")
        self.request_quota.setVisible(bool(over_balance))
        can_start = ready and not drawing and bool(ctx.area and ctx.area.tile_count) and not (over_run or over_balance)
        self.extract_btn.setEnabled(can_start)
        set_tip(self.extract_btn, caption if can_start else self.note_lb.text())
        if self._active and over_balance and not drawing:
            if not self._balance_poll.isActive():
                self._balance_poll.start()
        else:
            self._balance_poll.stop()

    def _estimate_text(self, area) -> str:
        caption = area_tiles_label(area)
        caption = caption[:1].upper() + caption[1:]
        takes = estimate.takes_for_area(self.ctx.settings, area, self.ctx.meta)
        return f"{caption} · {estimate.fmt(takes)}" if takes is not None else caption

    def _status_text(self, area, left, over_run, over_balance) -> str:
        if self.tool is not None and area is not None and not area.tile_count:
            return outside_text(self.tool.info.name)
        if self._draw_note and (area is None or not area.tile_count):
            return self._draw_note
        if area is None or not area.tile_count:
            return ""
        if over_run:
            return f"One run can use up to {count(RUN_TILE_LIMIT)} tiles. Draw a smaller area or change the resolution."
        if over_balance:
            return f"You have {tile_cost_label(left)} left. Draw a smaller area or change the resolution."
        if area.upper_bound:
            if left is not None and area.tile_count > left:
                return f"{extract.NOT_SENT_TEXT} The run can use up to your {tile_cost_label(left)} remaining."
            return extract.NOT_SENT_TEXT
        if left is None:
            return "Tile balance unknown."
        return f"{tile_cost_label(left - area.tile_count)} left after this run."

    def extract(self) -> None:
        if not self.extract_btn.isEnabled() or self._starting_area is not None:
            return
        area = self.ctx.area
        self._starting_area = area
        self.refresh()
        ref = weakref.ref(self)

        def finish(start=False):
            setup = ref()
            if setup is None or setup._starting_area is not area:
                return
            setup._starting_area = None
            setup.refresh()
            if start and setup.ctx.area is area and setup.extract_btn.isEnabled():
                extract.start_run(setup.ctx)

        extract.request_run(self.ctx, on_start=lambda: finish(True), on_decline=finish)
