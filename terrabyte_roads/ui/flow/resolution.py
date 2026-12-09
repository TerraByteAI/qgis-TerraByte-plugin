"""Choose a valid extraction resolution for a raster file or online imagery and estimate its effects on tile dimensions
and count."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Optional

from ...cloud import webimagery
from ...cloud.grid import (RUN_TILE_LIMIT, TILE_PX, AreaChoice, ImageryInfo, area_tiles_label, at_resolution,
                           compute_grid, number_text, res_label, side_label, whole_image_geometry)
from ...core.numbers import count

KEY = "resolution"
PRESETS = (0.6, 0.3)
RECOMMENDED_M = 0.6
CUSTOM_MIN_M, CUSTOM_MAX_M = 0.01, 1.0
IMAGE_MIN_M = 0.01
TOL = 1e-9

HINT = "Works best at 30 to 60 cm per pixel."
WEB_NOTE = "The imagery inside your area is saved at this resolution when the run starts."
UNKNOWN_TEXT = "This file does not include its resolution. Enter it to go on."
RANGE_TEXT = "Enter 1 cm to 1 m."
CUSTOM_RANGE = "1 cm to 1 m"
FINER_OPTION = "Finer than the image"
SAME = "same as the image"
CHANGE_TIP = "Back to the Resolution card. Clears the drawn area."
CLEARS_TEXT = "Changing resolution clears the area."
START_TIP = "Check the resolution to go on"
FROM_FILE, NOT_IN_FILE, EDITED = "From the file", "Not in the file", "Edited"
USE_FILE = "Use the file's value"
IMAGE_MIN_TEXT = "Enter 1 cm or more."


def finer_text(image_m: float) -> str:
    r = res_label(image_m)
    return f"This image is {r} per pixel. Enter {r} or coarser."


def coarse_note(image_m: float) -> str:
    return f"Results are best at 30 to 60 cm per pixel. This image runs at its own {res_label(image_m)}."


def file_says(file_m: float) -> str:
    return f"The file says {res_label(file_m)}."


def parse_number(text: str) -> Optional[float]:
    """A positive number typed in a field ('10', '15.5', '15,5'); None for anything else."""
    t = (text or "").strip().replace(",", ".")
    if not t:
        return None
    try:
        v = float(t)
    except ValueError:
        return None
    return v if math.isfinite(v) and v > 0 else None


def _same(a: float, b: float) -> bool:
    return abs(a - b) <= TOL * max(abs(a), abs(b), 1e-300)


def field_text(m: float, unit: str) -> str:
    """The image resolution as the field shows it: '10' (cm), '15.5' (cm), '2' (m)."""
    return number_text(m, 2) if unit == "m" else number_text(m * 100.0, 1)


@dataclass
class Choice:
    """The Resolution card's state for one raster layer (see the module notes)."""
    layer_id: str = ""
    source: str = ""
    file_m: float = 0.0
    unit: str = "cm"
    image_text: str = ""
    pick: str = "own"
    custom_text: str = ""
    is_web: bool = False

    @classmethod
    def for_image(cls, info: ImageryInfo) -> "Choice":
        if info.is_web:
            return cls(layer_id=info.layer_id, source=info.source, pick="0.6", is_web=True)
        file_m = float(info.gsd_m) if getattr(info, "gsd_in_file", True) and info.gsd_m > 0 else 0.0
        unit = "m" if file_m >= 1.0 - TOL else "cm"
        choice = cls(layer_id=info.layer_id, source=info.source, file_m=file_m, unit=unit,
                     image_text=field_text(file_m, unit) if file_m else "", pick="0.6")
        choice.settle_pick()
        return choice

    def belongs_to(self, info: ImageryInfo) -> bool:
        """The same layer and source, with the same resolution for a file."""
        if self.layer_id != info.layer_id or self.source != info.source or self.is_web != info.is_web:
            return False
        if self.is_web:
            return True
        file_m = float(info.gsd_m) if getattr(info, "gsd_in_file", True) and info.gsd_m > 0 else 0.0
        return _same(self.file_m, file_m) if (file_m and self.file_m) else self.file_m == file_m

    @property
    def edited(self) -> bool:
        """The user changed the file's value (typing it back is not an edit)."""
        return bool(self.file_m) and self.image_text.strip() != field_text(self.file_m, self.unit)

    def state_label(self) -> str:
        if not self.file_m:
            return NOT_IN_FILE
        return EDITED if self.edited else FROM_FILE

    def image_m(self) -> Optional[float]:
        """The image's own resolution the run takes (metres): the file's exact value unless the user changed it."""
        if self.is_web:
            return None
        if self.file_m and not self.edited:
            return self.file_m
        v = parse_number(self.image_text)
        if v is None:
            return None
        m = v if self.unit == "m" else v / 100.0
        return m if m >= IMAGE_MIN_M - TOL else None

    def image_problem(self) -> str:
        """What the image field says under it when it holds no usable value ('' when it does)."""
        if self.is_web or self.image_m() is not None:
            return ""
        if not self.image_text.strip():
            return UNKNOWN_TEXT if not self.file_m else ""
        return IMAGE_MIN_TEXT

    def finer(self, m: float) -> bool:
        """``m`` is finer than the image (such an option is off; the image's own is never)."""
        im = self.image_m()
        return im is not None and m < im and not _same(m, im)

    def custom_m(self) -> Optional[float]:
        v = parse_number(self.custom_text)
        return None if v is None else v / 100.0

    def custom_problem(self) -> str:
        if self.pick != "custom":
            return ""
        m, im = self.custom_m(), self.image_m()
        if m is None or m < CUSTOM_MIN_M - TOL or m > CUSTOM_MAX_M + TOL:
            return RANGE_TEXT
        if im is not None and self.finer(m):
            return finer_text(im)
        return ""

    def target_m(self) -> Optional[float]:
        """The resolution the run runs at (metres), None while the card is not settled."""
        im = self.image_m()
        if im is None and not self.is_web:
            return None
        if self.pick == "own":
            return im
        if self.pick == "custom":
            m = self.custom_m()
            if self.custom_problem() or m is None:
                return None
            return im if im is not None and _same(m, im) else m
        m = float(self.pick)
        return None if self.finer(m) else m

    @property
    def valid(self) -> bool:
        return self.target_m() is not None

    def custom_off(self) -> bool:
        """Custom is off when every value it takes (1 cm to 1 m) is finer than the image."""
        return self.finer(CUSTOM_MAX_M)

    def preset_listed(self, m: float) -> bool:
        """A preset that reads the same as the image's own ('60 cm · same as the image') is not listed a second time:
        the image's own stands for it."""
        im = self.image_m()
        return im is None or res_label(im) != res_label(m)

    def run_at_keys(self) -> list:
        """The Run at options, in order: the image's own, the presets still listed, Custom."""
        own = [] if self.is_web else ["own"]
        return own + [k for k in ("0.6", "0.3") if self.preset_listed(float(k))] + ["custom"]

    def settle_pick(self) -> None:
        """A preset that became finer than the image (the image resolution was changed) gives way to the image's own;
        so does one no longer listed because the image's own reads the same."""
        if self.pick in ("0.6", "0.3") and (self.finer(float(self.pick)) or not self.preset_listed(float(self.pick))):
            self.pick = "own"
        if self.pick == "custom" and self.custom_off():
            self.pick = "own"

    def own_text(self) -> str:
        im = self.image_m()
        return f"{res_label(im)} · {SAME}" if im is not None else "Same as the image"

    def hint(self, info: Optional[ImageryInfo] = None) -> str:
        """The line under the card: the tile at the run's resolution (east-west by north-south: they differ in
        degrees), then the advice (not for a coarse image, whose note says it; only the advice while the card is not
        settled)."""
        t, im = self.target_m(), self.image_m()
        if t is None or im is None:
            return HINT
        w = h = 512 * t
        if info is not None:
            try:
                ri = at_resolution(info, im, t)
                w, h = ri.tile_side_m, ri.tile_h_m
            except ValueError:
                pass
        tile = f"A tile covers {side_label(w)} × {side_label(h)} m."
        return tile if im > 1.0 + TOL else f"{tile} {HINT}"

    def note(self, web_run=None) -> str:
        """The resolution note for a web layer or a file coarser than 1 m."""
        if self.is_web:
            if web_run is not None and web_run.target_choice == "image":
                label = res_label(web_run.gsd_m)
                return f"This service's sharpest imagery here is {label}, so the run uses {label}."
            return WEB_NOTE
        im = self.image_m()
        return coarse_note(im) if (im is not None and im > 1.0 + TOL) else ""


def choice_for(ctx, info: Optional[ImageryInfo]) -> Optional[Choice]:
    """The card's state for ``info``: the one kept for this raster, else its own values (kept from now on)."""
    if info is None:
        return None
    ch = ctx.extras.get(KEY)
    if isinstance(ch, Choice) and ch.belongs_to(info):
        return ch
    ch = Choice.for_image(info)
    ctx.extras[KEY] = ch
    return ch


def _web_level_at_target(ctx, info: ImageryInfo, target_m: float, geometry=None) -> ImageryInfo:
    """The imagery at its snapshot level, using an area or the map view for the ground resolution."""
    from qgis.core import QgsGeometry

    from . import crs_util

    area = getattr(ctx, "area", None)
    if geometry is None and area is not None and area.crs == info.crs:
        geometry = QgsGeometry.fromWkt(area.geometry_wkt)
    if geometry is not None and not geometry.isEmpty():
        covered = geometry.intersection(whole_image_geometry(info))
        centre = (covered if covered.area() > 0 else geometry).centroid().asPoint()
    else:
        canvas = ctx.iface.mapCanvas()
        centre = crs_util.from_canvas_point(canvas, canvas.extent().center(), info.crs)
    ref_xy = (centre.x(), centre.y())
    return webimagery.at_level(info, webimagery.level_for(info, target_m, ref_xy), ref_xy)


def snapshot_imagery(ctx, geometry=None) -> Optional[ImageryInfo]:
    """The native imagery to save for a web run. ``geometry`` is in the layer CRS when provided."""
    info = getattr(ctx, "imagery", None)
    if info is None or not info.is_web:
        return None
    target_m = choice_for(ctx, info).target_m()
    return _web_level_at_target(ctx, info, target_m, geometry) if target_m is not None else None


def run_imagery(ctx, geometry=None) -> Optional[ImageryInfo]:
    """The imagery that Draw tiles, at the effective run resolution. ``geometry`` is in the layer CRS when provided."""
    info = getattr(ctx, "imagery", None)
    ch = choice_for(ctx, info)
    target_m = ch.target_m() if ch is not None else None
    if target_m is None:
        return None
    if ch.is_web:
        return _web_run_imagery(_web_level_at_target(ctx, info, target_m, geometry), target_m,
                                _web_target_choice(ch))
    ri = at_resolution(info, ch.image_m(), target_m)
    ri.image_from = "user" if (ch.edited or not ch.file_m) else "file"
    ri.target_choice = {"own": "image", "0.6": "60cm", "0.3": "30cm"}.get(ch.pick, "custom")
    return ri


def _web_target_choice(choice):
    return {"0.6": "60cm", "0.3": "30cm"}.get(choice.pick, "custom")


def _web_run_imagery(level_info, target_m, target_choice):
    if level_info.gsd_m > target_m and not math.isclose(level_info.gsd_m, target_m, rel_tol=TOL):
        target_m, target_choice = level_info.gsd_m, "image"
    ri = at_resolution(level_info, level_info.gsd_m, target_m)
    ri.image_gsd_m = level_info.gsd_m
    ri.image_from = "file"
    ri.may_hold_empty = True
    ri.target_choice = target_choice
    return ri


def web_area(ctx, geometry):
    """``(area, warning)`` for online imagery: the area at the snapshot level for its own centre and "", or None and the
    warning when the snapshot or the run would be too large, checked before any tiles are allocated."""
    choice = choice_for(ctx, ctx.imagery)
    target = choice.target_m()
    if target is None or geometry.isEmpty():
        return None, ""
    covered = geometry.intersection(whole_image_geometry(ctx.imagery))
    native = snapshot_imagery(ctx, geometry)
    info = _web_run_imagery(native, target, _web_target_choice(choice))
    if covered.area() > 0:
        bb = covered.boundingBox()
        px = info.pixel_size
        x0 = info.extent[0] + math.floor((bb.xMinimum() - info.extent[0]) / px + 1e-9) * px
        y0 = info.extent[3] - math.floor((info.extent[3] - bb.yMaximum()) / px + 1e-9) * px
        side = TILE_PX * px
        cols = max(1, math.ceil((bb.xMaximum() - x0) / side - 1e-9))
        rows = max(1, math.ceil((y0 - bb.yMinimum()) / side - 1e-9))
        bounds = AreaChoice("", info.crs, (x0, y0), px, rows, cols, [(0, 0), (rows - 1, cols - 1)], 0, info.gsd_m)
        if webimagery.snapshot_plan(native, bounds).too_large:
            return None, _snapshot_limit_text(native, info.gsd_m)
        if rows * cols > 4 * RUN_TILE_LIMIT and max(rows, cols, covered.area() / side**2) > RUN_TILE_LIMIT:
            return None, run_limit_text()
    return compute_grid(info, geometry), ""


def run_limit_text() -> str:
    return f"One run can use up to {count(RUN_TILE_LIMIT)} tiles. Draw a smaller area or change the resolution."


def _snapshot_limit_text(info, target):
    km2 = webimagery.SNAPSHOT_MAX_PIXELS * info.gsd_m * (info.gsd_y_m or info.gsd_m) / 1e6
    step = 10 ** (math.floor(math.log10(km2)) - 1)
    limit = math.floor(km2 / step) * step
    return f"Too large for an online layer. Draw an area under {limit:g} km² at {res_label(target)}."


def summary(gsd_m: float, image_m: float, *, is_web: bool = False) -> str:
    """'Runs at 60 cm · image is 10 cm', 'Runs at 20 cm · same as the image' (Draw, the run check, not enough tiles)."""
    if is_web:
        return f"Runs at {res_label(gsd_m)} · online layer"
    if _same(gsd_m, image_m):
        return f"Runs at {res_label(gsd_m)} · {SAME}"
    return f"Runs at {res_label(gsd_m)} · image is {res_label(image_m)}"


def area_summary(area: AreaChoice, info: Optional[ImageryInfo] = None) -> str:
    return summary(area.gsd_m, area.image_m, is_web=info is not None and info.is_web)


def recommended(ctx, area: Optional[AreaChoice]) -> Optional[AreaChoice]:
    """The same area at 60 cm, when the run runs finer than that (the comparison line); None otherwise."""
    info = getattr(ctx, "imagery", None)
    if area is None or info is None or not area.tile_count or area.gsd_m >= RECOMMENDED_M - TOL:
        return None
    key = (round(area.gsd_m, 12), round(area.image_m, 12), area.geometry_wkt, area.source)
    hit: Any = getattr(area, "_recommended", None)
    if hit is not None and hit[0] == key:
        return hit[1]
    try:
        from qgis.core import QgsGeometry

        g = whole_image_geometry(info) if area.whole_image else QgsGeometry.fromWkt(area.geometry_wkt)
        if info.is_web:
            level_info = _web_level_at_target(ctx, info, RECOMMENDED_M, g)
            ri = _web_run_imagery(level_info, RECOMMENDED_M, "60cm")
        else:
            ri = at_resolution(info, area.image_m, RECOMMENDED_M)
        a60 = compute_grid(ri, g, source=area.source)
    except Exception:
        a60 = None
    try:
        area._recommended = (key, a60)
    except AttributeError:
        pass
    return a60 if (a60 is not None and a60.tile_count) else None


def recommended_count(a60: AreaChoice) -> str:
    """'36 tiles at 60 cm' ('up to 36 tiles at 60 cm' while some may hold no imagery)."""
    return f"{area_tiles_label(a60)} at {res_label(a60.gsd_m)}"
