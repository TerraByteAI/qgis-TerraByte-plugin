"""Show export confirmation and actions for the saved results."""
from __future__ import annotations

from qgis.core import QgsProject
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import QLabel, QSizePolicy

from ...core.numbers import counted
from ..widgets import Screen, button, card, hbox, label, vbox
from . import crs_util, extract, registry, review
from .review_source import is_exported_roads


@registry.screen("RV-Results")
class WorkspaceResults(Screen):
    def __init__(self, ctx):
        super().__init__(ctx)
        root = vbox(self, margins=(20, 20, 20, 20), spacing=18)
        result = card(name="resultsCard")
        body = vbox(result, margins=(16, 16, 16, 16), spacing=12)
        self.heading = label("Export saved", h2=True, name="resultsHeading")
        self.summary = label(name="resultsSummary")
        self.tiles = label(muted=True, name="resultsTiles")
        self.saved_path = QLabel()
        self.saved_path.setObjectName("resultsSavedPath")
        self.saved_path.setTextFormat(Qt.TextFormat.PlainText)
        self.saved_path.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse
                                                | Qt.TextInteractionFlag.TextSelectableByKeyboard)
        self.saved_path.setWordWrap(True)
        path_policy = self.saved_path.sizePolicy()
        path_policy.setHorizontalPolicy(QSizePolicy.Policy.Ignored)
        self.saved_path.setSizePolicy(path_policy)
        for field in (self.heading, self.summary, self.tiles, self.saved_path):
            body.addWidget(field)
        root.addWidget(result)

        self.new_btn = review.primary_pill("New area", "newAreaButton", arrow="map-polygon")
        self.new_btn.clicked.connect(self._new_area)
        root.addWidget(self.new_btn)

        actions = hbox(spacing=12)
        self.zoom_btn = button("Zoom to exported layer", name="zoomToExportButton")
        self.zoom_btn.clicked.connect(self._zoom_to_export)
        self.zoom_btn.setMinimumHeight(42)
        actions.addWidget(self.zoom_btn)
        self.edit_again_btn = button("Edit again", name="editAgainButton")
        self.edit_again_btn.clicked.connect(self._edit_again)
        self.edit_again_btn.setMinimumHeight(42)
        actions.addWidget(self.edit_again_btn)
        actions.addStretch(1)
        root.addLayout(actions)
        root.addStretch(1)
        QgsProject.instance().layersRemoved.connect(self._refresh_export_layer)

    def on_show(self, **kw) -> None:
        saved = self.ctx.extras.get("last_export") or {}
        tiles = saved.get("tiles_used", 0)
        edited = saved.get("edited", False)
        self.heading.setText("Saved" if edited else "Export saved")
        lines = counted(saved.get("lines", 0), "line", "lines")
        self.summary.setText(f"{lines} · {review.length_text(saved.get('length_km', 0))}")
        if edited:
            tile_note = ""
        elif saved.get("tiles_held") is not None:
            tile_note = extract.partial_text(tiles, saved["tiles_held"])
        elif saved.get("stopped"):
            tile_note = review.stopped_note(tiles, saved.get("tiles_planned", 0))
        else:
            tile_note = f"{counted(tiles, 'tile', 'tiles')} charged"
        self.tiles.setText(tile_note)
        self.tiles.setVisible(bool(tile_note))
        self.saved_path.setText(saved.get("path", ""))
        self.saved_path.setToolTip(self.saved_path.text())
        self._refresh_export_layer()

    def _new_area(self) -> None:
        extract.let_go_of_run(self.ctx)
        self.ctx.area = None
        self.go("EX-DrawArea" if extract.imagery_in_project(self.ctx) else "EX-Start")

    def _exported_layer(self):
        layer_id = (self.ctx.extras.get("last_export") or {}).get("layer_id", "")
        return QgsProject.instance().mapLayer(layer_id) if layer_id else None

    def _refresh_export_layer(self, *_args) -> None:
        layer = self._exported_layer()
        self.zoom_btn.setVisible(self.ctx.review is None and layer is not None)
        self.edit_again_btn.setVisible(review.can_start_edit(self.ctx) and is_exported_roads(layer))

    def _zoom_to_export(self) -> None:
        layer = self._exported_layer()
        if layer is not None:
            crs_util.zoom_to_rect(self.ctx.iface.mapCanvas(), layer.extent(), layer.crs())

    def _edit_again(self) -> None:
        review.start_edit(self.ctx, self._exported_layer())
