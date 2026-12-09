"""Raster, area and estimate controls for the extraction workspace."""
from __future__ import annotations

import weakref

from qgis.core import QgsGeometry, QgsProject, QgsRectangle
from qgis.PyQt.QtCore import QSize, QTimer, Qt
from qgis.PyQt.QtGui import QAction, QKeySequence, QShortcut
from qgis.PyQt.QtWidgets import QComboBox, QMenu, QSizePolicy

from ...cloud import estimate, webimagery
from ...cloud.grid import _ground_km2, area_tiles_label, compute_grid, inspect_layer, km2_label, tile_cost_label
from ...core.numbers import counted
from .. import icons, theme
from ..widgets import ArrowButton, Screen, button, card, hbox, label, name_combo, set_tip, style_combo_popup, vbox
from . import crs_util, extract, resolution
from .map_tools import AreaPreview, DrawAreaTool, DrawKeys, drawn_km2, outside_text
from .review_source import is_exported_roads
from .web_terms import TermsDialog


class _ImageryCombo(QComboBox):
    def showPopup(self):
        super().showPopup()
        view = self.view()
        if not view.isVisible():
            return
        popup = view.window()
        frame_width = popup.width() - view.viewport().width()
        width = max(popup.width(), view.sizeHintForColumn(0) + frame_width)
        available = self.screen().availableGeometry()
        geometry = popup.geometry()
        geometry.setWidth(min(width, available.width()))
        geometry.moveLeft(max(available.left(), min(geometry.left(), available.right() - geometry.width() + 1)))
        popup.setGeometry(geometry)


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
        self._oversized_geometry = None
        self._area_warning = ""
        self.terms_dialog = None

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
        self.combo = _ImageryCombo()
        self.combo.setObjectName("imageryCombo")
        self.combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.combo.setMinimumHeight(42)
        self.combo.setIconSize(QSize(16, 16))
        name_combo(self.combo, "Imagery", "Pick a raster layer from the project")
        style_combo_popup(self.combo)
        self.combo.setStyleSheet("QComboBox{font-size:13px;padding-left:8px;padding-right:4px;}")
        view = self.combo.view()
        view.setUniformItemSizes(False)
        view.setIconSize(self.combo.iconSize())
        view.setStyleSheet(view.styleSheet() + f"QListView::item:disabled{{color:{theme.TEXT_2};background:transparent;}}")
        self.combo.activated.connect(lambda _index: self.pick_layer(self.combo.currentData()))
        picker_row.addWidget(self.combo, 1)
        self.add_btn = button("Add imagery…", name="addRasterButton")
        self.add_btn.setMinimumHeight(42)
        chevron = icons.png_url("chevron-down", 12, theme.TEXT_2)
        self.add_btn.setStyleSheet(
            "QPushButton#addRasterButton {padding-left:11px;padding-right:21px;}"
            f"QPushButton#addRasterButton::menu-indicator{{image:url({chevron});"
            "subcontrol-origin:padding;subcontrol-position:right center;right:7px;}")
        from ...plugin import no_menu_role

        self.add_menu = QMenu(self.add_btn)
        no_menu_role(self.add_menu.menuAction())
        self.add_menu.setStyleSheet(f"QMenu{{background:{theme.BG_DIALOG};color:{theme.TEXT};"
                                    f"border:1px solid {theme.BORDER_STRONG};border-radius:8px;padding:4px;}}"
                                    "QMenu::item{padding:6px 12px;border-radius:5px;}"
                                    f"QMenu::item:selected{{background:{theme.VIOLET};color:{theme.TEXT};}}")
        raster = no_menu_role(QAction("Raster file…", self.add_menu))
        raster.triggered.connect(lambda: extract.add_raster(ctx))
        self.add_menu.addAction(raster)
        online = no_menu_role(QAction("Online imagery…", self.add_menu))
        online.triggered.connect(lambda: extract.add_online_imagery(ctx))
        self.add_menu.addAction(online)
        self.add_btn.setMenu(self.add_menu)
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
        self.edit_roads_btn = button("Edit a roads layer…", link=True, name="editRoadsLayerLink")
        self.edit_roads_btn.setStyleSheet("QPushButton::menu-indicator{image:none;}")
        self.edit_roads_menu = QMenu(self.edit_roads_btn)
        self.edit_roads_menu.setStyleSheet(self.add_menu.styleSheet())
        no_menu_role(self.edit_roads_menu.menuAction())
        self.edit_roads_menu.aboutToShow.connect(self._fill_edit_menu)
        self.edit_roads_menu.triggered.connect(self._edit_roads_layer)
        self.edit_roads_btn.setMenu(self.edit_roads_menu)
        lay.addWidget(self.edit_roads_btn, 0, Qt.AlignmentFlag.AlignLeft)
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
        ctx.iface.mapCanvas().extentsChanged.connect(self._view_changed)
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
        self.edit_roads_btn.hide()
        self._starting_area = None
        if self.terms_dialog is not None:
            self.terms_dialog.reject()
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

    def _edit_layers(self):
        from .review import can_start_edit

        if not self._active or self._starting_area is not None or not can_start_edit(self.ctx):
            return []
        return [layer for layer in QgsProject.instance().mapLayers().values() if is_exported_roads(layer)]

    def _fill_edit_menu(self) -> None:
        from ...plugin import no_menu_role

        self.edit_roads_menu.clear()
        for layer in sorted(self._edit_layers(), key=lambda item: item.name().casefold()):
            lines = counted(layer.featureCount(), "line", "lines")
            action = no_menu_role(QAction(f"{layer.name()} · {lines}", self.edit_roads_menu))
            action.setData(layer.id())
            self.edit_roads_menu.addAction(action)

    def _edit_roads_layer(self, action) -> None:
        from .review import start_edit

        layer = QgsProject.instance().mapLayer(action.data())
        if self._active and self._starting_area is None:
            start_edit(self.ctx, layer)

    def _view_changed(self) -> None:
        ctx = self.ctx
        if (self._active and ctx.imagery is not None and ctx.imagery.is_web and ctx.area is None
                and self._oversized_geometry is None
                and (self.tool is None or (self.tool.area is None and not self.tool.area_warning))):
            self.res_card.set_web_run(resolution.run_imagery(ctx))

    def _refresh_layers(self) -> None:
        rasters = extract.file_rasters()
        chosen = self.ctx.extras.get("layer_id")
        layer = next((raster for raster in rasters if raster.id() == chosen), None)
        if layer is None and rasters:
            layer = extract.selected_layer(self.ctx)
        self.combo.blockSignals(True)
        try:
            self.combo.clear()
            extract.fill_imagery_combo(self.combo)
            if layer is None:
                self.combo.insertItem(0, "No imagery in this project")
                self.combo.setCurrentIndex(0)
                if self.combo.count() > 1:
                    self.combo.model().item(0).setEnabled(False)
            else:
                self.combo.setCurrentIndex(self.combo.findData(layer.id()))
        finally:
            self.combo.blockSignals(False)
        self.combo.setEnabled(layer is not None or self.combo.count() > 1)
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
        self.zoom_btn.setVisible(self.ctx.imagery is not None and not self.ctx.imagery.is_web)
        self.whole_btn.setVisible(self.ctx.imagery is None or not self.ctx.imagery.is_web)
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
        if not extract.usable_layer(QgsProject.instance().mapLayer(layer_id)):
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
        if info is not None and info.is_web and self._oversized_geometry is not None:
            self._settle_web_area(self._oversized_geometry)
        elif info is not None and area is not None:
            area_key = (area.image_m, area.gsd_m, area.image_from, area.target_choice)
            if area.crs != info.crs:
                self._discard_area()
            elif key != area_key or not extract.area_matches_imagery(area, ctx.imagery, info):
                geom = QgsGeometry.fromWkt(area.geometry_wkt)
                if info.is_web:
                    self._settle_web_area(geom)
                else:
                    ctx.area = compute_grid(info, geom, source=area.source)
                if ctx.area is not None and ctx.area.tile_count:
                    self._read_balance()
                elif not self._area_warning:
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
        self._oversized_geometry = None
        self._area_warning = ""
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
        self.tool = DrawAreaTool(canvas, info, self.ctx.tiles_left, panel=self.ctx.panel,
                                 web_area=self._web_area if info.is_web else None)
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
        if self.ctx.imagery is not None and self.ctx.imagery.is_web:
            return False
        if not self.begin_drawing():
            return False
        tool = self.tool
        canvas = self.ctx.iface.mapCanvas()
        info = tool.info
        bounds = crs_util.to_canvas_rect(canvas, QgsRectangle(*info.extent), info.crs)
        if not bounds.isNull() and not canvas.extent().contains(bounds):
            extract.zoom_to_imagery(self.ctx)
        return tool.use_whole_image()

    def _web_area(self, geom):
        return resolution.web_area(self.ctx, geom)

    def _settle_web_area(self, geom) -> None:
        self.ctx.area, self._area_warning = self._web_area(geom)
        self._oversized_geometry = geom if self._area_warning else None

    def _area_drawn(self, geom) -> None:
        self.ctx.area = self.tool.area
        self._area_warning = self.tool.area_warning
        self._oversized_geometry = geom if self._area_warning else None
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
        area = self.ctx.area
        geom = self._oversized_geometry
        if not self._active or self.tool is not None or (area is None and geom is None):
            return
        if area is None or area.whole_image:
            self._preview_keys.detach()
        else:
            self._preview_keys.attach()
        crs = area.crs if area is not None else self.ctx.imagery.crs
        overlay = self.ctx.extras.get("overlay")
        if self._preview is not None and overlay is self._preview:
            if self._preview.area is not area or (area is None and self._preview.geom is not geom):
                self._preview.set_area(area, geom, crs=crs)
            return
        extract.clear_overlay(self.ctx)
        self._preview = AreaPreview(self.ctx.iface.mapCanvas())
        self._preview.set_area(area, geom, crs=crs)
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
        warning = self.tool.area_warning if drawing else self._area_warning
        if self._resolution_key is None:
            warning = ""
        starting = self._starting_area is not None
        ready = self._active and self._resolution_key is not None and not starting
        self.draw_btn.setEnabled(ready)
        self.whole_btn.setEnabled(ready)
        have_region = ctx.area is not None or self._oversized_geometry is not None
        self.draw_btn.setText("Cancel drawing" if drawing else "Redraw area" if have_region else "Draw area")
        web_run = priced_area
        if area is not None and area.tile_count:
            kind = "Whole image" if area.whole_image else "Drawn area"
            self.area_lb.setText(f"{kind} · {km2_label(drawn_km2(area))}")
        elif warning:
            geom = self.tool.geometry() if drawing else self._oversized_geometry
            web_run = resolution.run_imagery(ctx, geom)
            self.area_lb.setText(f"Drawn area · {km2_label(_ground_km2(web_run, geom))}")
        else:
            self.area_lb.setText("Drag a rectangle on the map" if drawing else "No area selected")
        if ctx.imagery is not None and ctx.imagery.is_web:
            if web_run is None:
                web_run = resolution.run_imagery(ctx, self._oversized_geometry)
            self.res_card.set_web_run(web_run)

        caption = self._estimate_text(priced_area) if priced_area is not None and priced_area.tile_count else ""
        self._show_text(self.estimate_lb, caption)
        self._show_text(self.note_lb, warning or self._status_text(priced_area, left, over_run, over_balance))
        self.note_lb.setStyleSheet(f"color:{theme.DANGER if warning or over_run or over_balance else theme.TEXT_2};")
        self.request_quota.setVisible(bool(over_balance))
        can_start = ready and not drawing and bool(ctx.area and ctx.area.tile_count)
        can_start = can_start and not (warning or over_run or over_balance)
        self.extract_btn.setEnabled(can_start)
        set_tip(self.extract_btn, caption if can_start else self.note_lb.text())
        self.edit_roads_btn.setVisible(bool(self._edit_layers()))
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
            return resolution.run_limit_text()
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
        if not self.extract_btn.isEnabled() or self._starting_area is not None or self.terms_dialog is not None:
            return
        info = self.ctx.imagery
        if info.is_web and not webimagery.terms_confirmed(info.web.host):
            self._confirm_web_terms(info.web.host)
            return
        self._request_run()

    def _confirm_web_terms(self, host: str) -> None:
        area = self.ctx.area
        dialog = TermsDialog(host, self)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.terms_dialog = dialog

        def finished(result):
            self.terms_dialog = None
            if result != TermsDialog.DialogCode.Accepted:
                return
            webimagery.confirm_terms(host)
            if self.ctx.area is area and self.extract_btn.isEnabled() and extract.imagery_in_project(self.ctx):
                self._request_run()

        dialog.finished.connect(finished)
        dialog.open()

    def _request_run(self) -> None:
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
