"""Online imagery layers (WMTS, WMS, XYZ): what Road Extractor needs to run one like a raster file.

QGIS reads all three with its ``wms`` provider, so one path covers them.  The run never reads the service tile by
tile: the area is first saved to a local GeoTIFF (``Snapshot``, QGIS's own raster writer over a clone of the layer's
provider, in a worker thread), and the run then reads that file like any other raster.

Resolution: an online layer has no image resolution of its own.  The snapshot is taken at the coarsest native level
whose ground pixel is at most the Run at resolution, measured at a reference point (in EPSG:3857 a map unit is
``cos(lat)`` ground metres).  Plain WMS has no native levels and is fetched at exactly Run at.

Terms: hosts on ``BLOCKED`` can't be used; any other host is confirmed once by the user (``confirm_terms``).

This module is the interface the imagery picker and the run controller share.
"""
from __future__ import annotations

import math
import threading
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Optional, Tuple
from urllib.parse import parse_qsl, unquote, urlsplit

from .grid import AreaChoice, ImageryInfo

WEB_PROVIDERS = ("wms",)
SNAPSHOT_MAX_PIXELS = 268_435_456
SNAPSHOT_KEEP_DAYS = 7
TERMS_SETTINGS_KEY = "TerraByteRoads/web_terms"

BLOCKED: Tuple[Tuple[str, str, str], ...] = (
    ("Google Maps", "google.com", ""),
    ("Google Maps", "googleapis.com", ""),
    ("Google Maps", "gstatic.com", ""),
    ("Bing Maps", "virtualearth.net", ""),
    ("Bing Maps", "bing.com", ""),
    ("Esri World Imagery", "arcgisonline.com", ""),
    ("Esri World Imagery", "arcgis.com", "World_Imagery"),
    ("OpenStreetMap", "openstreetmap.org", ""),
    ("Mapbox", "mapbox.com", ""),
    ("Apple Maps", "apple.com", ""),
)


@dataclass
class WebSource:
    kind: str
    host: str
    service: str = ""
    blocked: str = ""
    levels: Tuple[float, ...] = ()


@dataclass
class SnapshotPlan:
    extent: Tuple[float, float, float, float]
    pixel_size: float
    cols: int
    rows: int

    @property
    def pixels(self) -> int:
        return self.cols * self.rows

    @property
    def too_large(self) -> bool:
        return self.pixels > SNAPSHOT_MAX_PIXELS


def is_web_layer(layer: Any) -> bool:
    """True for a raster layer read by QGIS's ``wms`` provider (WMTS, WMS or XYZ), valid or not."""
    return layer is not None and layer.providerType() in WEB_PROVIDERS


def _url_parts(url: str):
    try:
        return urlsplit(url)
    except ValueError:
        return urlsplit("")


def blocked_reason(url: str) -> Tuple[str, str]:
    """(service, reason) for a URL on ``BLOCKED``, else ("", "").  The reason is the picker's tooltip:
    ``<Service>'s terms don't allow its imagery to be downloaded for this.``"""
    parsed = _url_parts(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    path = unquote(parsed.path).lower()
    for service, suffix, fragment in BLOCKED:
        if (host == suffix or host.endswith("." + suffix)) and fragment.lower() in path:
            return service, f"{service}'s terms don't allow its imagery to be downloaded for this."
    return "", ""


def web_source(layer: Any) -> WebSource:
    """What the layer's data source URI says (kind, host, blocked) and the provider's native levels."""
    params = dict(parse_qsl(layer.source(), keep_blank_values=True))
    url = params.get("url", "")
    host = (_url_parts(url).hostname or "").lower().rstrip(".")
    service, reason = blocked_reason(url)
    kind = "xyz" if params.get("type") == "xyz" else "wmts" if "tileMatrixSet" in params else "wms"
    provider = layer.dataProvider()
    levels = provider.nativeResolutions() if provider is not None and kind != "wms" else ()
    if not levels and kind == "xyz":
        try:
            zmin, zmax = int(params.get("zmin", 0)), int(params.get("zmax", 18))
            tile_size = float(params.get("tileWidth", 256)) * (float(params.get("tilePixelRatio", 1)) or 1)
            levels = [2 * math.pi * 6378137 / (tile_size * 2 ** z) for z in range(zmin, zmax + 1)]
        except (ValueError, ZeroDivisionError, OverflowError):
            levels = ()
    levels = tuple(sorted({float(px) for px in levels if math.isfinite(px) and px > 0}))
    return WebSource(kind, host, service, reason, levels)


def inspect_web_layer(layer: Any) -> ImageryInfo:
    """``grid.inspect_layer`` for a web layer: provider "wms", ``web`` set, kind OK, BLOCKED or INVALID; ``source`` is
    the layer's data source URI (never a file and never logged); crs and extent from the layer; ``gsd_m`` 0 until a
    level is chosen (``at_level``)."""
    from .grid import BLOCKED as BLOCKED_KIND, INVALID, OK

    web = web_source(layer)
    ext, crs = layer.extent(), layer.crs()
    kind = BLOCKED_KIND if web.blocked else OK if layer.isValid() and crs.isValid() and web.host else INVALID
    return ImageryInfo(layer.id(), layer.name(), layer.source(), "wms", kind,
                       web.blocked or ("This layer could not be read." if kind == INVALID else ""),
                       crs=crs.authid() or crs.toWkt(),
                       extent=(ext.xMinimum(), ext.yMinimum(), ext.xMaximum(), ext.yMaximum()),
                       bands=layer.bandCount(), may_hold_empty=True, gsd_in_file=False, web=web)


def level_for(info: ImageryInfo, target_m: float, ref_xy: Tuple[float, float]) -> float:
    """Map units per pixel of the coarsest native level whose ground pixel at ``ref_xy`` (layer CRS) is at most
    ``target_m``; the finest level when none is; ``target_m`` in map units at ``ref_xy`` for plain WMS."""
    if not math.isfinite(target_m) or target_m <= 0:
        raise ValueError("a resolution must be a positive number of metres")
    mx, _ = _ground_units(info, ref_xy)
    limit = target_m / mx
    levels = info.web.levels if info.web else ()
    eligible = [px for px in levels if px <= limit * (1 + 1e-12)]
    return max(eligible) if eligible else min(levels) if levels else limit


def at_level(info: ImageryInfo, level_px: float, ref_xy: Tuple[float, float]) -> ImageryInfo:
    """The web layer seen as an image at ``level_px`` map units per pixel: ``pixel_size``, ``gsd_m`` / ``gsd_y_m`` at
    ``ref_xy``, ``geotransform`` (0, px, 0, 0, 0, -px), ``gsd_in_file`` True, ``web`` kept, so that
    ``grid.at_resolution`` and ``grid.compute_grid`` work on it unchanged."""
    if not math.isfinite(level_px) or level_px <= 0:
        raise ValueError("a level must have a positive pixel size")
    mx, my = _ground_units(info, ref_xy)
    return replace(info, pixel_size=level_px, gsd_m=level_px * mx, gsd_y_m=level_px * my,
                   geotransform=(0, level_px, 0, 0, 0, -level_px), gsd_in_file=True,
                   image_gsd_m=0.0, scale=1.0, image_from="file", may_hold_empty=True)


def _ground_units(info: ImageryInfo, ref_xy: Tuple[float, float]) -> Tuple[float, float]:
    from qgis.core import QgsCoordinateReferenceSystem
    from .grid import _metres_per_unit_xy

    return _metres_per_unit_xy(QgsCoordinateReferenceSystem(info.crs), (*ref_xy, *ref_xy))


def snapshot_plan(info: ImageryInfo, area: AreaChoice) -> SnapshotPlan:
    """The pixels a snapshot of ``area`` fetches at ``info``'s level (``info`` from ``at_level``): the area's tiles'
    bounding box snapped outwards to the level's pixel grid."""
    px = info.pixel_size
    if not math.isfinite(px) or px <= 0:
        raise ValueError("choose a snapshot level first")
    if not area.tiles:
        return SnapshotPlan((0, 0, 0, 0), px, 0, 0)
    rects = [area.tile_rect(r, c) for r, c in area.tiles]
    x0 = math.floor(min(r[0] for r in rects) / px + 1e-6)
    y0 = math.floor(min(r[1] for r in rects) / px + 1e-6)
    x1 = math.ceil(max(r[2] for r in rects) / px - 1e-6)
    y1 = math.ceil(max(r[3] for r in rects) / px - 1e-6)
    return SnapshotPlan((x0 * px, y0 * px, x1 * px, y1 * px), px, x1 - x0, y1 - y0)


def _local_write_results() -> tuple:
    try:
        from qgis.core import Qgis

        r = Qgis.RasterFileWriterResult
        return (r.DestinationProviderError, r.CreateDatasourceError, r.WriteError)
    except Exception:
        return ()


_LOCAL_WRITE_RESULTS = _local_write_results()


def local_failure_text(kind: str, folder: str) -> str:
    """The failure message when the snapshot could not be saved on this computer (worded as for an export)."""
    from ..core import export

    f = export.shown_folder(folder) or "the plugin's data folder"
    if kind == export.DISK_FULL:
        return f"The disk with {f} is full. Free some space, then try again. No tiles were used."
    return f"Can't save the imagery to {f}. Check that this folder can be written to, then try again. No tiles were used."


class Snapshot:
    """Saves ``plan`` of ``layer`` to ``<snapshot_dir()>/<uuid>.tif`` in a worker thread.

    Written as ``.part`` and renamed when complete; on cancel or failure nothing is left.  ``done(path)`` and
    ``failed(message)`` are called on the main thread (``message`` names the host, never the URL or a token).
    ``progress`` is 0-100.  ``cancel`` returns at once; the thread leaves within about a second."""

    def __init__(self, layer: Any, plan: SnapshotPlan, done: Callable[[str], None],
                 failed: Callable[[str], None]):
        self.plan = plan
        self.path: Optional[str] = None
        self.progress: float = 0.0
        from qgis.PyQt.QtCore import QTimer, QUrl
        from qgis.core import QgsProject, QgsRasterBlockFeedback

        self._layer = layer
        self._host = web_source(layer).host
        params = dict(parse_qsl(layer.source()))
        self._url = QUrl(params.get("url", ""))
        names = (params.get("layers", ""), params.get("tileMatrixSet", ""))
        self._tile_names = tuple(n.lower() for n in names) if all(names) else ()
        self._done, self._failed = done, failed
        self._crs = layer.crs()
        self._context = QgsProject.instance().transformContext()
        self._feedback = QgsRasterBlockFeedback()
        self._cancelled = threading.Event()
        self._lock = threading.Lock()
        self._thread = None
        self._started = False
        self._error = False
        self._listening = False
        self._network_errors = set()
        self.local_failure = ""
        self._part = None
        self._timer = QTimer()
        self._timer.setInterval(30)
        self._timer.timeout.connect(self._drain)

    def start(self) -> None:
        if self._started or self._cancelled.is_set():
            return
        self._started = True
        try:
            from qgis.core import QgsRasterPipe

            if self.plan.too_large or self.plan.pixels <= 0:
                raise ValueError("invalid snapshot size")
            self._pipe = QgsRasterPipe()
            if not self._pipe.set(self._layer.dataProvider().clone()):
                raise ValueError("could not clone imagery")
            try:
                folder = snapshot_dir()
            except OSError as e:
                self._local(e, Path(e.filename) / "snapshot.tif" if e.filename else None)
                raise
            self._output = folder / f"{uuid.uuid4().hex}.tif"
            self._part = self._output.with_suffix(".tif.part")
            self._pipe.moveToThread(None)
            self._thread = threading.Thread(target=self._work, daemon=True)
            self._listen(True)
            self._thread.start()
        except Exception:
            self._error = True
        self._timer.start()

    def cancel(self) -> None:
        self._cancelled.set()
        self._feedback.cancel()
        self._timer.stop()
        self._listen(False)
        with self._lock:
            if self.path:
                self._remove(Path(self.path))
                self.path = None
            if not self.running and self._part:
                self._remove(self._part)

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @staticmethod
    def _remove(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    def _local(self, exc: BaseException, path: Optional[Path]) -> None:
        """The snapshot failed on this computer (its folder, the disk), not at the service."""
        from ..core import export

        try:
            if path is None:
                kind, folder = export.UNKNOWN, ""
            else:
                why = export.explain(exc, path)
                kind, folder = why.kind, why.folder
        except Exception:
            kind, folder = export.UNKNOWN, str(path.parent) if path is not None else ""
        self.local_failure = local_failure_text(kind, folder)
        self._error = True

    def _work(self) -> None:
        from qgis.core import Qgis, QgsRasterFileWriter, QgsRectangle
        from qgis.PyQt.QtCore import QThread

        try:
            self._pipe.moveToThread(QThread.currentThread())
            writer = QgsRasterFileWriter(str(self._part))
            writer.setOutputFormat("GTiff")
            writer.setCreationOptions(["COMPRESS=DEFLATE", "TILED=YES"])
            result = writer.writeRaster(self._pipe, self.plan.cols, self.plan.rows,
                                        QgsRectangle(*self.plan.extent), self._crs, self._context, self._feedback)
            if result != Qgis.RasterFileWriterResult.Success:
                self._error = True
            if result in _LOCAL_WRITE_RESULTS and not self._cancelled.is_set():
                self._local(RuntimeError(f"raster writer result {result}"), self._part)
            with self._lock:
                if not self._cancelled.is_set() and not self._error:
                    try:
                        self._part.replace(self._output)
                    except OSError as e:
                        self._local(e, self._output)
                        raise
                    self.path = str(self._output)
        except Exception:
            self._error = True
        finally:
            self._remove(self._part)
            self._pipe = None

    def _watches(self, url) -> bool:
        if url.host() == self._url.host() and url.port() == self._url.port():
            return True
        if not self._tile_names:
            return False
        text = unquote(f"{url.path()}?{url.query()}").lower()
        return all(name in text for name in self._tile_names)

    def _listen(self, on: bool) -> None:
        """Follow the tile replies through QGIS's main-thread network manager (``finished(QgsNetworkReplyContent)``),
        which receives every finished request from any of QGIS's threads.  The replies are read there, on the main
        thread, so no Python code of the plugin runs on QGIS's network threads."""
        from qgis.core import QgsNetworkAccessManager, QgsNetworkReplyContent

        if on == self._listening:
            return
        self._listening = on
        signal = QgsNetworkAccessManager.instance().finished[QgsNetworkReplyContent]
        try:
            if on:
                signal.connect(self._reply_finished)
            else:
                signal.disconnect(self._reply_finished)
        except (TypeError, RuntimeError):
            self._listening = False

    def _reply_finished(self, content) -> None:
        from qgis.PyQt.QtNetwork import QNetworkReply

        url = content.request().url()
        if not self._listening or not self._watches(url):
            return
        e = QNetworkReply.NetworkError
        if content.error() in (e.NoError, e.ContentNotFoundError, e.OperationCanceledError):
            self._network_errors.discard(url.toString())
        else:
            self._network_errors.add(url.toString())

    def _drain(self) -> None:
        self.progress = max(0.0, min(100.0, self._feedback.progress()))
        if self.running:
            return
        self._timer.stop()
        from qgis.core import QgsNetworkAccessManager
        from qgis.PyQt.QtCore import QCoreApplication, QEvent

        QCoreApplication.sendPostedEvents(QgsNetworkAccessManager.instance(), QEvent.Type.MetaCall)
        self._listen(False)
        if self._cancelled.is_set():
            return
        if self._network_errors:
            self._error = True
            with self._lock:
                if self.path:
                    self._remove(Path(self.path))
                    self.path = None
        if self._error or not self.path:
            self._failed(self.local_failure or f"{self._host} didn't send the imagery inside your area. Check your "
                         "connection, or try again later. No tiles were used.")
        else:
            self.progress = 100.0
            self._done(self.path)


def snapshot_dir() -> Path:
    """``<plugin data dir>/web_imagery`` (created when missing)."""
    from ..core.paths import data_dir

    path = data_dir() / "web_imagery"
    path.mkdir(parents=True, exist_ok=True)
    return path


def cleanup_snapshots(max_age_days: float = SNAPSHOT_KEEP_DAYS) -> int:
    """Remove snapshots and ``.part`` files older than ``max_age_days``; the number removed.  Never raises."""
    removed = 0
    try:
        cutoff = time.time() - max_age_days * 86400
        for path in snapshot_dir().iterdir():
            try:
                if path.name.endswith((".tif", ".tif.part")) and not path.is_symlink() and path.is_file() \
                        and path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                pass
    except Exception as e:
        _log(f"Old online imagery was not cleaned up: {getattr(e, 'strerror', None) or e}")
    return removed


def _log(msg: str) -> bool:
    """A warning in QGIS's message log (Road Extractor tab) and the plugin's own log buffer; callable from any thread.
    False when it could not be logged (outside QGIS): logging never breaks the cleanup."""
    try:
        from qgis.core import Qgis, QgsMessageLog

        from ..core import logbuffer

        logbuffer.record(msg)
        QgsMessageLog.logMessage(str(msg), "Road Extractor", Qgis.MessageLevel.Warning)
    except Exception:
        return False
    return True


def terms_confirmed(host: str) -> bool:
    from qgis.PyQt.QtCore import QSettings

    return QSettings().value(f"{TERMS_SETTINGS_KEY}/{host.lower().rstrip('.')}", False, type=bool)


def confirm_terms(host: str) -> None:
    from qgis.PyQt.QtCore import QSettings

    QSettings().setValue(f"{TERMS_SETTINGS_KEY}/{host.lower().rstrip('.')}", True)
