"""The run record and the optional project layer behind a review."""
from __future__ import annotations

import math
from glob import escape
from operator import itemgetter
from pathlib import Path
from shutil import copyfile

from osgeo import ogr
from qgis.core import Qgis, QgsFeature, QgsProject, QgsProviderRegistry, QgsTransaction, QgsVectorLayer
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QMetaType

from ...core import export
from .. import theme

SOURCE_FID_FIELD = "_trb_source_fid"
INTEGER_TYPES = (QMetaType.Type.Int, QMetaType.Type.UInt, QMetaType.Type.LongLong, QMetaType.Type.ULongLong)
SHAPEFILE_PARTS = frozenset((
    ".shp", ".shx", ".dbf", ".prj", ".qpj", ".cpg", ".qix", ".sbn", ".sbx", ".fbn", ".fbx", ".ain", ".aih",
    ".ixs", ".mxs", ".idm", ".ind", ".shp.xml", ".qml", ".trb.json",
))


class SourceBackupError(export.ExportError):
    def __init__(self, backup_path: Path, error: Exception):
        self.backup_path = backup_path
        super().__init__(export.UNKNOWN, backup_path.parent, f"{error} Backup: {backup_path}")

    @property
    def user_text(self) -> str:
        return f"Couldn't save changes to this file. The backup is at {self.backup_path}."


def is_exported_roads(layer) -> bool:
    """A valid line layer with an integer ``class_id`` field, as Road Extractor exports it; older exports without a run
    record qualify too."""
    if (not isinstance(layer, QgsVectorLayer) or sip.isdeleted(layer) or not layer.isValid()
            or layer.geometryType() != Qgis.GeometryType.Line):
        return False
    idx = layer.fields().indexFromName("class_id")
    return idx >= 0 and layer.fields()[idx].type() in INTEGER_TYPES


def _class_id(feature):
    value = feature["class_id"]
    return value if isinstance(value, int) and value in theme.CLASS_NAMES else None


class ReviewSource:
    def __init__(self, layer=None):
        self.layer = layer
        self.layer_id = ""
        self.path = ""
        self.format = ""
        self.layer_name = None
        self.run_record = None
        self.loaded_features = {}
        self.initial_lines = {}
        self.kept_unclassified_count = 0
        if layer is None:
            return
        self.layer_id = layer.id()
        uri = QgsProviderRegistry.instance().decodeUri(layer.providerType(), layer.source())
        self.path = uri.get("path") or ""
        self.layer_name = uri.get("layerName") or None
        suffix = Path(self.path).suffix.lower()
        self.format = next((name for name, (_, ext) in export.FORMATS.items() if ext == suffix), "")
        if self.format == "GeoPackage" and self.layer_name is None and uri.get("layerId") is not None:
            dataset = ogr.Open(self.path)
            if dataset is not None:
                sublayer = dataset.GetLayer(int(uri["layerId"]))
                if sublayer is not None:
                    self.layer_name = sublayer.GetName()
        if self.format:
            self.run_record = export.read_run_record(self.path, self.layer_name)
        for feature in layer.getFeatures():
            if _class_id(feature) is None:
                self.kept_unclassified_count += 1
            else:
                self.loaded_features[feature.id()] = feature

    def remember_lines(self, lines) -> None:
        """Record what the review loaded, where geometry wrappers and measured lengths can differ from the file."""
        self.initial_lines = {line["source_fid"]: (line["geom"].asWkb(), line["class_id"], line["length_m"])
                              for line in lines}

    def set_visible(self, visible: bool) -> None:
        if self.layer_id:
            node = QgsProject.instance().layerTreeRoot().findLayer(self.layer_id)
            if node is not None:
                node.setItemVisibilityChecked(visible)

    def can_replace(self, lines) -> bool:
        layer = self.layer
        if layer is None or sip.isdeleted(layer) or not layer.isValid() or layer.readOnly() or layer.isEditable():
            return False
        provider = layer.dataProvider()
        if provider is None or provider.fields().indexFromName("class_id") < 0:
            return False
        edits = self._edits(lines, provider.fields(), self.loaded_features)
        return _can_apply(provider, edits)

    def _edits(self, lines, fields, originals, *, validate=False):
        public_fields = {name: fields.indexFromName(name) for name, _ in export.FIELDS}
        geometries, attributes, additions = {}, {}, []
        retained = set()
        for line in sorted(lines, key=itemgetter("line_id")):
            fid = line["source_fid"]
            initial = self.initial_lines.get(fid)
            if initial is None or fid in retained:
                if validate:
                    _validate(line)
                additions.append(line)
                continue
            retained.add(fid)
            original_geometry, original_class, original_length = initial
            geometry_changed = line["geom"].asWkb() != original_geometry
            if not geometry_changed and line["class_id"] == original_class and line["length_m"] == original_length:
                continue
            if validate:
                _validate(line)
            if geometry_changed:
                geometries[fid] = line["geom"]
            values = {public_fields[name]: value for name, value in _public_values(line).items()
                      if public_fields[name] >= 0 and originals[fid][name] != value}
            if values:
                attributes[fid] = values
        return geometries, attributes, additions, self.initial_lines.keys() - retained

    def replace_lines(self, lines) -> None:
        """Update existing rows by ID, and only add or remove rows whose review lines were added or removed."""
        provider = self.layer.dataProvider()
        if self.format == "GeoPackage":
            provider.reloadData()
        fields = provider.fields()
        originals = {feature.id(): feature for feature in provider.getFeatures()}
        for fid, initial in self.loaded_features.items():
            current = originals.get(fid)
            if (current is None or _class_id(current) != _class_id(initial)
                    or current.geometry().asWkb() != initial.geometry().asWkb()):
                raise RuntimeError("The source lines changed while this layer was open for editing.")

        edits = self._edits(lines, fields, originals, validate=True)
        if not _can_apply(provider, edits):
            raise RuntimeError("The source provider does not support the required changes.")
        geometries, attributes, additions, removed = edits
        inserted = []
        for line in additions:
            feature = QgsFeature(fields)
            feature.setGeometry(line["geom"])
            if line["source_fid"] in self.loaded_features:
                feature.setAttributes(originals[line["source_fid"]].attributes())
            for i in provider.pkAttributeIndexes():
                feature.setAttribute(i, None)
            for name, value in _public_values(line).items():
                if fields.indexFromName(name) >= 0:
                    feature.setAttribute(name, value)
            inserted.append(feature)

        if not any(edits):
            return

        transactional = self.format == "GeoPackage" or QgsTransaction.supportsTransaction(self.layer)
        backups = _make_backups(Path(self.path)) if not transactional and self.format in ("GeoJSON", "Shapefile") else []
        try:
            self._write(provider, geometries, attributes, inserted, removed, transactional)
        except Exception as error:
            if backups:
                raise SourceBackupError(backups[0], error) from error
            raise
        for backup in backups:
            backup.unlink()

    def _write(self, provider, geometries, attributes, inserted, removed, transactional) -> None:
        if not provider.enterUpdateMode():
            raise RuntimeError("The source provider could not enter update mode.")
        transaction = None
        try:
            try:
                if transactional:
                    transaction = QgsTransaction.create([self.layer])
                    if transaction is None:
                        raise RuntimeError("The source transaction could not be created.")
                    ok, error = transaction.begin()
                    if not ok:
                        raise RuntimeError(error or "The source transaction could not start.")
                if geometries and not provider.changeGeometryValues(geometries):
                    raise RuntimeError("The source provider could not update the edited geometries.")
                if attributes and not provider.changeAttributeValues(attributes):
                    raise RuntimeError("The source provider could not update the edited attributes.")
                if inserted and not provider.addFeatures(inserted)[0]:
                    raise RuntimeError("The source provider could not add the edited lines.")
                if removed and not provider.deleteFeatures(list(removed)):
                    raise RuntimeError("The source provider could not remove the deleted lines.")
            finally:
                if not provider.leaveUpdateMode():
                    raise RuntimeError("The source provider could not leave update mode.")
            if transaction is not None:
                ok, error = transaction.commit()
                if not ok:
                    raise RuntimeError(error or "The source transaction could not commit.")
        except Exception:
            if transaction is not None and transaction.isActive():
                transaction.rollback()
            raise


def _public_values(line):
    cid = line["class_id"]
    return {"class": theme.CLASS_NAMES[cid], "class_id": cid, "length_m": line["length_m"]}


def _validate(line) -> None:
    geom, length = line["geom"], line["length_m"]
    if geom.isNull() or geom.isEmpty() or geom.type() != Qgis.GeometryType.Line or not geom.isGeosValid():
        raise ValueError("An edited line has invalid geometry.")
    if not math.isfinite(length) or length < 0:
        raise ValueError("An edited line has invalid length.")


def _can_apply(provider, edits) -> bool:
    caps = Qgis.VectorProviderCapability
    required = caps(0)
    for values, capability in zip(edits, (caps.ChangeGeometries, caps.ChangeAttributeValues,
                                          caps.AddFeatures, caps.DeleteFeatures)):
        if values:
            required |= capability
    return (provider.capabilities() & required) == required


def _make_backups(path: Path) -> list[Path]:
    parts = [path]
    if path.suffix.lower() == ".shp":
        for part in path.parent.glob(f"{escape(path.stem)}.*"):
            suffix = part.name[len(path.stem):].lower()
            if part != path and not suffix.startswith(".trb-backup.") and (
                    suffix in SHAPEFILE_PARTS or part.suffix.lower() == ".atx"):
                parts.append(part)
    backups = []
    created = []
    try:
        for part in parts:
            backup = part.with_name(f"{path.stem}.trb-backup{part.name[len(path.stem):]}")
            if not backup.exists():
                created.append(backup)
                copyfile(part, backup)
            backups.append(backup)
    except OSError:
        for backup in created:
            backup.unlink(missing_ok=True)
        raise
    return backups
