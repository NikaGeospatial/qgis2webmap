"""The normalized export model -- the boundary between QGIS and everything else.

This module is **pure Python**. It imports no PyQGIS and no Qt, which is what
lets the whole model be unit-tested in CI where neither is available, and what
keeps `Qgs*` objects from leaking into the writer and packaging layers.

Everything here is frozen and uses tuples rather than lists, so a model is
hashable, cannot be mutated behind a caller's back, and serialises to a
byte-stable snapshot. `snapshot()` on any node returns plain JSON-ready data with
deterministic key order -- that determinism is Task 2's acceptance criterion, and
it is also what makes `ArtifactResult` reproducible later.

Design rule inherited from issue #29: nothing a QGIS project expresses may vanish
silently. Anything we cannot translate becomes a `FidelityItem` with a named
reason rather than an omission.

Copyright (C) 2026 NIKA
SPDX-License-Identifier: GPL-2.0-or-later
"""

from __future__ import annotations

import functools
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from .read_only_json import read_only

# Bumped when the shape of a snapshot changes, so stored snapshots stay
# comparable and a stale fixture fails loudly instead of subtly.
SCHEMA_VERSION = 2


# --------------------------------------------------------------------------
# Enumerations
# --------------------------------------------------------------------------


class GeometryKind(str, Enum):
    """Geometry families we translate. Deliberately coarser than QGIS's WKB
    types -- the renderer cares about point/line/polygon, not about whether a
    polygon is multi-part or Z-aware."""

    POINT = "point"
    LINE = "line"
    POLYGON = "polygon"
    # Not a geometry family at all, and that is the point: a raster has no
    # vector geometry, which is a *known* fact about it rather than the failure
    # to determine one that `UNKNOWN` records for an attribute-only table. The
    # two have to stay distinguishable, because `layer_reader` rejects the
    # second and exports the first.
    RASTER = "raster"
    UNKNOWN = "unknown"


class SourceKind(str, Enum):
    """Where a layer's data comes from. Drives packaging decisions: only
    `FILE` and `MEMORY` can be fully embedded in a portable artifact."""

    FILE = "file"
    DATABASE = "database"
    SERVICE = "service"
    MEMORY = "memory"
    UNKNOWN = "unknown"


class RendererKind(str, Enum):
    """The symbology shapes 0.1.0 translates. `UNSUPPORTED` is a first-class
    outcome, not an error -- it carries a reason and lands in the report."""

    SINGLE = "single"
    CATEGORIZED = "categorized"
    GRADUATED = "graduated"
    UNSUPPORTED = "unsupported"


class ClassificationMethod(str, Enum):
    """How a graduated renderer split its range. Recorded because the class
    breaks alone do not tell a reader whether the classification was sensible,
    and because OnlyMap's `color-scale-type` needs a hint from it."""

    EQUAL_INTERVAL = "equal_interval"
    QUANTILE = "quantile"
    NATURAL_BREAKS = "natural_breaks"
    STANDARD_DEVIATION = "standard_deviation"
    PRETTY_BREAKS = "pretty_breaks"
    UNKNOWN = "unknown"


class FidelityStatus(str, Enum):
    """What happened to a property on its way out of QGIS.

    `BLOCKED` is distinct from `UNSUPPORTED`: unsupported means we cannot
    represent it and carried on; blocked means the export must not proceed.
    """

    PRESERVED = "preserved"
    APPROXIMATED = "approximated"
    RASTER_FALLBACK = "raster_fallback"
    UNSUPPORTED = "unsupported"
    BLOCKED = "blocked"


class PopupFieldMode(str, Enum):
    """How one attribute renders in a popup.

    Note the default used by `PopupFieldSpec` is `INLINE_WITH_DATA`, not
    `NO_LABEL`. qgis2web defaults to no label, which produces popups of bare
    values (`42 / 22 / 1,569 / NORTHWAY`) that read as broken -- see the
    evaluation's §5.6.
    """

    NO_LABEL = "no_label"
    INLINE_ALWAYS = "inline_always"
    INLINE_WITH_DATA = "inline_with_data"
    HEADER_ALWAYS = "header_always"
    HEADER_WITH_DATA = "header_with_data"
    HIDDEN = "hidden"


class OverlayCorner(str, Enum):
    """Where a title or abstract block sits over the map.

    Screen corners, not map coordinates: a caption pinned to a longitude would
    slide off as soon as the reader panned.

    The two centre positions exist because **all four corners are already
    occupied** by map chrome: the layer switcher top-left, the legend top-right,
    the zoom controls and scale bar bottom-left, and the credit component
    bottom-right. A caption in any corner therefore lands on top of something,
    which is precisely what testing found. The centres are the only free space.
    """

    TOP_LEFT = "top_left"
    TOP_CENTER = "top_center"
    TOP_RIGHT = "top_right"
    BOTTOM_LEFT = "bottom_left"
    BOTTOM_CENTER = "bottom_center"
    BOTTOM_RIGHT = "bottom_right"


class ExtentSource(str, Enum):
    """Which extent the exported map opens on.

    `DATA` stays the default: it is antimeridian-aware, which the canvas extent
    cannot be, and it guarantees every feature is visible. `CANVAS` matches what
    the author had on screen, which is what qgis2web does and the only thing it
    offers.
    """

    DATA = "data"
    CANVAS = "canvas"


class AssetDisposition(str, Enum):
    """What packaging can do with a dependency."""

    EMBEDDABLE = "embeddable"
    COPYABLE = "copyable"
    REMOTE = "remote"
    BLOCKING = "blocking"


class OutputMode(str, Enum):
    """The artifact tiers. `STANDALONE_HTML` is the default and the product
    promise; the others exist for data that genuinely will not fit one file, or
    for deliverability (some mail filters quarantine `.html` attachments)."""

    STANDALONE_HTML = "standalone_html"
    SHARE_ZIP = "share_zip"
    FOLDER = "folder"


# --------------------------------------------------------------------------
# Small value types
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Color:
    """RGBA with 0-255 channels and 0.0-1.0 alpha.

    Alpha is separated from the channels because QGIS carries symbol opacity and
    layer opacity independently, and both have to survive into CSS.
    """

    r: int
    g: int
    b: int
    a: float = 1.0

    def as_css(self) -> str:
        if self.a >= 1.0:
            return f"#{self.r:02x}{self.g:02x}{self.b:02x}"
        return f"rgba({self.r}, {self.g}, {self.b}, {self.a:.3f})"

    def snapshot(self) -> dict[str, Any]:
        return {"r": self.r, "g": self.g, "b": self.b, "a": round(self.a, 4)}


@dataclass(frozen=True)
class Extent:
    """A geographic bounding box in WGS84 degrees.

    `crosses_antimeridian` is the load-bearing field. A naive min/max box over
    dateline-crossing data spans ~360° of longitude, which is how the incumbent
    opens a regional dataset at 99.8% of the width of the world -- measured on the
    QGIS Alaska sample, which spans -179.13 to +179.78. When this flag is set,
    `west` is east of `east` and consumers must interpret the box as wrapping.
    """

    west: float
    south: float
    east: float
    north: float
    crosses_antimeridian: bool = False

    @property
    def width_degrees(self) -> float:
        if self.crosses_antimeridian:
            return (180.0 - self.west) + (self.east + 180.0)
        return self.east - self.west

    @property
    def center(self) -> tuple[float, float]:
        if self.crosses_antimeridian:
            lon = self.west + self.width_degrees / 2.0
            if lon > 180.0:
                lon -= 360.0
        else:
            lon = (self.west + self.east) / 2.0
        return (lon, (self.south + self.north) / 2.0)

    def snapshot(self) -> dict[str, Any]:
        return {
            "west": round(self.west, 9),
            "south": round(self.south, 9),
            "east": round(self.east, 9),
            "north": round(self.north, 9),
            "crossesAntimeridian": self.crosses_antimeridian,
        }


@dataclass(frozen=True)
class ScaleRange:
    """QGIS scale-dependent visibility, as denominators (1:`min`-1:`max`).

    QGIS uses scale denominators where smaller means more zoomed in; OnlyMap uses
    zoom levels where larger means more zoomed in. The inversion is the
    translator's job, not this model's -- we store what QGIS said.
    """

    min_scale: float | None = None
    max_scale: float | None = None

    @property
    def is_set(self) -> bool:
        return self.min_scale is not None or self.max_scale is not None

    def snapshot(self) -> dict[str, Any]:
        return {"minScale": self.min_scale, "maxScale": self.max_scale}


# --------------------------------------------------------------------------
# Symbology
# --------------------------------------------------------------------------


# QGIS reports symbol sizes, widths and offsets in millimetres by default. Web
# renderers work in pixels; 1 mm at 96 dpi is ~3.78 px. Approximate by nature --
# recorded in the report rather than presented as exact. It lives here, in the
# module with no PyQGIS import, so both translators can share it without
# dragging QGIS into a pure import path.
MM_TO_PIXELS = 96.0 / 25.4


@dataclass(frozen=True)
class GroundSize:
    """A size on the ground, which the web map scales with the zoom.

    `units` is a deck.gl unit name: `meters` (true metres, at the feature's
    latitude) or `common` (Web Mercator world units, which is what QGIS's map
    units are in EPSG:3857). The runtime reads them from `radius-units` and its
    siblings, one per attribute.
    """

    value: float
    units: str

    def snapshot(self) -> dict[str, Any]:
        return {"value": self.value, "units": self.units}


@dataclass(frozen=True)
class SymbolSpec:
    """One resolved symbol, flattened to what a web renderer can express.

    QGIS symbols are trees of symbol layers with blend modes, offsets, and
    data-defined overrides. We flatten to the common subset and record whatever
    was lost as a `FidelityItem` -- flattening silently is the failure mode we are
    trying to avoid.
    """

    fill_color: Color | None = None
    stroke_color: Color | None = None
    stroke_width: float = 0.0
    stroke_dash: tuple[float, ...] = ()
    radius: float | None = None
    opacity: float = 1.0
    icon_path: str | None = None
    marker_shape: str | None = None
    symbol_layer_count: int = 1
    # Qt pen styles, reduced to the two booleans deck.gl exposes. Measured
    # against QGIS rather than assumed: a default simple line is SquareCap (16)
    # and BevelJoin (64), NOT round -- so `False` is both QGIS's default and
    # deck.gl's, and an untouched line emits nothing. These earn their keep on
    # the lines a user deliberately rounded, which is most roads and rivers.
    cap_rounded: bool = False
    join_rounded: bool = False
    # Marker geometry. Meaningless for a plain circle, so these are read now and
    # emitted with the symbol atlas, where `get-icon-angle` and
    # `get-icon-pixel-offset` can carry them.
    rotation: float = 0.0
    offset_x: float = 0.0
    offset_y: float = 0.0
    # Filled in by the symbol atlas, not by the reader: `icon_name` is this
    # symbol's key in the layer's `IconAtlasSpec.mapping`, and `icon_size` the
    # height in screen pixels it must be drawn at. Both stay `None` for the
    # overwhelming majority of layers, which need no atlas at all.
    icon_name: str | None = None
    icon_size: float | None = None
    # The same sizes as true ground sizes, where the symbol gave them in map
    # units or metres on the ground and the runtime can express that exactly.
    # `radius` (the marker's), `stroke_width` and `icon_size` stay the pixel
    # approximation alongside: clustering and label offsets still need pixels,
    # and a layer whose classes disagree falls back to them.
    radius_ground: GroundSize | None = None
    stroke_width_ground: GroundSize | None = None
    icon_size_ground: GroundSize | None = None

    def snapshot(self) -> dict[str, Any]:
        return {
            "fillColor": self.fill_color.snapshot() if self.fill_color else None,
            "strokeColor": self.stroke_color.snapshot() if self.stroke_color else None,
            "strokeWidth": round(self.stroke_width, 6),
            "strokeDash": list(self.stroke_dash),
            "radius": self.radius,
            "opacity": round(self.opacity, 4),
            "iconPath": self.icon_path,
            "markerShape": self.marker_shape,
            "symbolLayerCount": self.symbol_layer_count,
            "capRounded": self.cap_rounded,
            "joinRounded": self.join_rounded,
            "rotation": round(self.rotation, 4),
            "offsetX": round(self.offset_x, 6),
            "offsetY": round(self.offset_y, 6),
            "iconName": self.icon_name,
            "iconSize": (None if self.icon_size is None else round(self.icon_size, 4)),
            "radiusGround": _ground_snapshot(self.radius_ground),
            "strokeWidthGround": _ground_snapshot(self.stroke_width_ground),
            "iconSizeGround": _ground_snapshot(self.icon_size_ground),
        }


def _ground_snapshot(size: GroundSize | None) -> dict[str, Any] | None:
    return None if size is None else size.snapshot()


def uniform_ground_units(
    symbols: Sequence[SymbolSpec], ground_field: str, pixel_field: str
) -> str | None:
    """The one deck.gl unit every symbol's `ground_field` is in, or `None`.

    A layer carries one `*-units` attribute per size, so its classes can share a
    ground size only if all of them have one in the same unit. A class whose
    pixel size is zero (no outline, say) is a zero in any unit and agrees with
    all of them.
    """
    units: set[str] = set()
    for symbol in symbols:
        size: GroundSize | None = getattr(symbol, ground_field)
        if size is not None:
            units.add(size.units)
        elif getattr(symbol, pixel_field) not in (0, 0.0):
            return None
    return units.pop() if len(units) == 1 else None


# Marker shapes a circle-based renderer draws correctly without an icon atlas.
# QGIS offers around forty; everything outside this set has to be either drawn as
# an icon or reported as approximated. qgis2web silently collapses all of them to
# circles - upstream qgis2web#1218, open since June 2026.
NATIVELY_ROUND_MARKER_SHAPES = frozenset({"circle"})


@dataclass(frozen=True)
class CategorySpec:
    """One class of a categorized renderer.

    QGIS lets one class own several values (a grouped category), carried in
    `extra_values` after the first, and gives the empty/NULL value the meaning
    "every other value". That catch-all is `is_default`: it is not matched by
    equality, it is what the expression falls back to.
    """

    value: str | int | float | None
    label: str
    symbol: SymbolSpec
    extra_values: tuple[str | int | float, ...] = ()
    is_default: bool = False

    @property
    def explicit_values(self) -> tuple[str | int | float, ...]:
        """Every value this class matches by equality, in QGIS order."""
        first = () if self.value is None else (self.value,)
        return first + self.extra_values

    def snapshot(self) -> dict[str, Any]:
        return {
            "value": self.value,
            "label": self.label,
            "symbol": self.symbol.snapshot(),
            "extraValues": list(self.extra_values),
            "isDefault": self.is_default,
        }


@dataclass(frozen=True)
class ValueRange:
    """One range of a graduated renderer as QGIS holds it, drawn or not.

    `GraduatedClassSpec` lists only the ranges that are drawn; this keeps all of
    them, in QGIS order, because a switched-off range still claims its values.
    """

    lower: float
    upper: float
    drawn: bool

    def snapshot(self) -> dict[str, Any]:
        return {"lower": self.lower, "upper": self.upper, "drawn": self.drawn}


@dataclass(frozen=True)
class GraduatedClassSpec:
    """One numeric range of a graduated renderer."""

    lower: float
    upper: float
    label: str
    symbol: SymbolSpec

    def snapshot(self) -> dict[str, Any]:
        return {
            "lower": self.lower,
            "upper": self.upper,
            "label": self.label,
            "symbol": self.symbol.snapshot(),
        }


@dataclass(frozen=True)
class RendererSpec:
    """Normalized symbology for one layer.

    Exactly one of `symbol` / `categories` / `classes` is populated, selected by
    `kind`. `UNSUPPORTED` populates none of them and sets `unsupported_reason`.
    """

    kind: RendererKind
    field_name: str | None = None
    symbol: SymbolSpec | None = None
    categories: tuple[CategorySpec, ...] = ()
    classes: tuple[GraduatedClassSpec, ...] = ()
    classification: ClassificationMethod = ClassificationMethod.UNKNOWN
    ramp_name: str | None = None
    unsupported_reason: str | None = None
    # Category values whose class is switched off in QGIS. Carried here rather
    # than resolved at translation time because the reader needs it to drop the
    # matching features from the exported data - an expression alone cannot hide
    # them, and leaving them in draws them in the "other" fallback colour.
    hidden_values: tuple[str | int | float | None, ...] = ()
    # Whether a categorized layer's features that match no class are undrawn.
    # True unless an enabled catch-all class exists: QGIS draws nothing for a
    # value outside every class, and the expression's trailing colour would
    # otherwise draw it grey.
    unmatched_hidden: bool = False
    # Every range of a graduated layer, switched off or not, in QGIS order. The
    # reader needs them to drop what QGIS leaves undrawn - NULLs, values in a gap,
    # values in a switched-off range - because a threshold scale colours them all.
    value_ranges: tuple[ValueRange, ...] = ()
    # Whether `field_name` is not a field of the layer but a property the reader
    # writes into each feature: the rule of a rule-based renderer that draws it,
    # by that rule's legend label (see `renderer_translator.RuleMatcher`).
    field_generated: bool = False

    @property
    def representative_symbol(self) -> SymbolSpec | None:
        """A symbol carrying this renderer's non-colour geometry.

        Colour varies per class and is expressed as an accessor, but stroke
        width and marker radius are single values on the layer. A categorized or
        graduated renderer has no top-level `symbol`, so reading that directly
        loses the width and radius entirely - the layer draws at defaults and
        nothing says why.

        The first class is the representative. If classes differ in width or
        size, that difference is reported by the translator rather than guessed
        at here.
        """
        if self.symbol is not None:
            return self.symbol
        if self.categories:
            return self.categories[0].symbol
        if self.classes:
            return self.classes[0].symbol
        return None

    def snapshot(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "fieldName": self.field_name,
            "symbol": self.symbol.snapshot() if self.symbol else None,
            "categories": [c.snapshot() for c in self.categories],
            "classes": [c.snapshot() for c in self.classes],
            "classification": self.classification.value,
            "rampName": self.ramp_name,
            "unsupportedReason": self.unsupported_reason,
            "hiddenValues": list(self.hidden_values),
            "unmatchedHidden": self.unmatched_hidden,
            "valueRanges": [r.snapshot() for r in self.value_ranges],
            "fieldGenerated": self.field_generated,
        }


@dataclass(frozen=True)
class IconAtlasSpec:
    """A layer's rasterised markers, packed into one image.

    QGIS marker symbols that a circle cannot express - an SVG file, a star, a
    stack of symbol layers - are drawn *by QGIS itself* into a sprite sheet and
    referenced from the map by name. Nothing about the symbol is re-implemented,
    so parametrised SVG fills, stacked layers and sizing are correct by
    construction rather than by translation. qgis2web collapses every one of
    these to a circle (upstream qgis2web#1218).

    `data_uri` is a `data:image/png;base64,...` sheet. `mapping` is deck.gl's
    `iconMapping`: name -> `{x, y, width, height, anchorX, anchorY, mask}`, in
    sheet pixels. `swatches` holds the same icons again as individual images at
    legend size - a legend swatch is an `<img>`, which cannot crop a sprite
    sheet, so it needs its own picture.
    """

    data_uri: str
    mapping: dict[str, dict[str, Any]] = field(default_factory=dict)
    swatches: dict[str, str] = field(default_factory=dict)
    # Supersampling used when rasterising, kept for the report and for tests
    # that need to reason about the sheet's pixel dimensions.
    supersample: int = 1

    def snapshot(self) -> dict[str, Any]:
        """Snapshot the atlas *without* its pixels.

        The base64 sheet is the single largest thing an icon layer carries, and
        a fixture snapshot exists to detect drift in interpretation - the same
        reason `ExportLayer.snapshot` leaves geometry out by default. The
        mapping is the interpretation, so that is what is recorded.
        """
        return {
            "iconCount": len(self.mapping),
            "mapping": {
                name: dict(cell) for name, cell in sorted(self.mapping.items())
            },
            "supersample": self.supersample,
        }


@dataclass(frozen=True)
class ElevationSpec:
    """How far a layer's features stand up off the map.

    QGIS expresses this twice, in two unrelated places, and a project may use
    either: the **3D view properties** (`QgsVectorLayer3DRenderer`, a real 3D
    scene) and the **2.5D renderer** (a 2D symbology trick that draws fake walls
    with geometry generators). Both reduce to the same three questions a web
    renderer can answer - how tall, driven by which attribute, and is the mesh
    outlined - so both land here and `source` records which one it came from.

    `height` and `height_field` are mutually exclusive: a constant applies to
    every feature, a field varies per feature. QGIS heights are metres above the
    base, which is what deck.gl's `getElevation` wants, so no conversion applies
    - unlike symbol sizes, which are millimetres on paper.

    There is no base elevation. deck.gl extrudes from zero, so a QGIS symbol
    with a non-zero offset is reported rather than silently flattened.
    """

    extruded: bool = False
    height: float | None = None
    height_field: str | None = None
    wireframe: bool = False
    source: str | None = None

    @property
    def is_set(self) -> bool:
        """Whether this would actually draw anything raised."""
        return self.extruded and (
            self.height is not None or self.height_field is not None
        )

    def snapshot(self) -> dict[str, Any]:
        return {
            "extruded": self.extruded,
            "height": self.height,
            "heightField": self.height_field,
            "wireframe": self.wireframe,
            "source": self.source,
        }


@dataclass(frozen=True)
class LineLabelRepeat:
    """How far apart a line's labels repeat along it.

    `distance` and `units_per_pixel` are in the units of the plane the
    layer's lines are measured in (`LabelingSpec.measure_plane`), fixed at the
    layer's reference scale (`renderer_translator.reference_scale`): a repeat
    distance in millimetres or pixels is the one QGIS would draw there.

    `from_qgis` marks the layer's own "Repeat" setting, placed as QGIS places
    it; otherwise the distance is the web map's default, which adds labels
    either side of the one QGIS draws at the middle (`label_points`).
    """

    distance: float
    units_per_pixel: float
    from_qgis: bool = False

    def snapshot(self) -> dict[str, Any]:
        return {
            "distance": self.distance,
            "unitsPerPixel": self.units_per_pixel,
            "fromQgis": self.from_qgis,
        }


@dataclass(frozen=True)
class NumberFormat:
    """QGIS's "Formatted numbers": a label that reads as a number is drawn
    with `decimals` places, and a plus sign on a positive one with
    `plus_sign`, in QGIS's own number format for its language."""

    decimals: int = 3
    plus_sign: bool = False

    def snapshot(self) -> dict[str, Any]:
        return {"decimals": self.decimals, "plusSign": self.plus_sign}


@dataclass(frozen=True)
class LabelingSpec:
    """Layer labelling, when enabled.

    `character_set` exists because OnlyMap's `TextLayer` ships an ASCII-only font
    atlas by default; glyphs outside it render blank unless declared. The reader
    collects the distinct characters actually present in the label field; for
    labels from an expression it stays `None` and the page collects them from
    the label text once it is worked out.
    """

    enabled: bool = False
    field_name: str | None = None
    # The QGIS label expression, when the labels come from one rather than a
    # field. It is worked out per feature at export into the generated property
    # `field_name` names, so everything downstream labels from that as from a
    # field.
    expression: str | None = None
    font_family: str | None = None
    font_size: float | None = None
    color: Color | None = None
    halo_color: Color | None = None
    halo_width: float = 0.0
    character_set: str | None = None
    bold: bool = False
    # QGIS's placement quadrant, already reduced to the two axes deck.gl takes.
    # "middle"/"center" is the neutral pair, matching QGIS's "over point".
    anchor: str = "middle"
    baseline: str = "center"
    offset_x: float = 0.0
    offset_y: float = 0.0
    rotation: float = 0.0
    background_color: Color | None = None
    background_padding: tuple[float, float] = (0.0, 0.0)
    # QGIS text case, applied to the label *text* rather than emitted as a
    # style: the web renderer has no text-transform, and changing the string is
    # what QGIS itself does. One of "none", "upper", "lower", "capitalize",
    # "title".
    capitalization: str = "none"
    # A character QGIS breaks lines on (often "|"), and its automatic wrap
    # length in characters. Both reach the label text, not an attribute -
    # `wrap_char` becomes a real newline, which deck.gl honours.
    wrap_char: str = ""
    auto_wrap_length: int = 0
    # QGIS's "Label every part of multi-part features": a label on each line
    # or polygon part rather than one on the longest or largest. A MultiPoint
    # is labelled at every point either way (see `label_points.label_anchors`).
    per_part: bool = False
    # The plane a line's length is measured in, as QGIS measures it in its map
    # CRS: "mercator" (Web Mercator, the web map's own) or "degrees" for a
    # geographic one (see `label_points.MEASURE_PLANES`).
    measure_plane: str = "mercator"
    # Where labels repeat along a line layer's lines; `None` labels each line
    # (or part) once, at half its length.
    repeat: LineLabelRepeat | None = None
    # QGIS's "Formatted numbers", applied as the label text is worked out at
    # export (`layer_reader.LabelExpression`), which a formatted layer's
    # labels always are.
    number_format: NumberFormat | None = None

    def snapshot(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "fieldName": self.field_name,
            "expression": self.expression,
            "fontFamily": self.font_family,
            "fontSize": self.font_size,
            "color": self.color.snapshot() if self.color else None,
            "haloColor": self.halo_color.snapshot() if self.halo_color else None,
            "haloWidth": round(self.halo_width, 4),
            "characterSet": self.character_set,
            "bold": self.bold,
            "anchor": self.anchor,
            "baseline": self.baseline,
            "offsetX": round(self.offset_x, 4),
            "offsetY": round(self.offset_y, 4),
            "rotation": round(self.rotation, 4),
            "backgroundColor": (
                self.background_color.snapshot() if self.background_color else None
            ),
            "backgroundPadding": [round(p, 4) for p in self.background_padding],
            "capitalization": self.capitalization,
            "wrapChar": self.wrap_char,
            "autoWrapLength": self.auto_wrap_length,
            "perPart": self.per_part,
            "measurePlane": self.measure_plane,
            "repeat": self.repeat.snapshot() if self.repeat else None,
            "numberFormat": (
                self.number_format.snapshot() if self.number_format else None
            ),
        }


# --------------------------------------------------------------------------
# Rasters
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class NoDataRule:
    """How QGIS masks one band of a raster, where that departs from the file.

    A layer's no-data settings live on the layer, not in its style, so they do
    not travel in `RasterSpec.style_qml`; the bake restates them. Ranges are
    inclusive at both ends, QGIS's default for the "from / to" fields.
    """

    band: int
    #: False when the author switched the file's own no-data value off.
    use_source: bool = True
    ranges: tuple[tuple[float, float], ...] = ()


@dataclass(frozen=True)
class RasterSpec:
    """A raster layer's pixels and the few facts needed to draw them.

    Hung off `ExportLayer` as its own spec rather than folded into the vector
    fields, for the same reason `IconAtlasSpec` and `ElevationSpec` are: the
    alternative is a layer whose `renderer`, `labeling`, `popup` and `geojson`
    all sit at their defaults and whose reader has to remember that those
    defaults mean "not applicable" rather than "nothing was set". `raster is not
    None` is the single discriminator - `ExportLayer.is_raster` reads it - so
    there is exactly one place a consumer has to look, and every existing vector
    path keeps working untouched because a vector layer leaves it `None`.

    A separate `ExportRasterLayer` class was the other candidate and is worse
    here: `ExportProject.layers` would become a union, and every consumer that
    only wants a name, an opacity or a group path - the layer switcher, the
    licence policy, the dependency scanner - would have to narrow the type
    before touching fields both kinds genuinely share.

    **`path` versus `src`.** `path` is the file QGIS reads, on this machine.
    `src` is what the artifact's `<om-layer>` will point at, which is not the
    same thing: a standalone HTML has to carry the pixels as a `data:` URI, and
    a folder export a relative name. Only packaging knows which, so the reader
    leaves `src` as `None` and packaging fills it in with
    `dataclasses.replace`. The manifest falls back to `path` so that a
    half-wired pipeline produces a *visibly* wrong reference rather than an
    `<om-layer>` with no source at all, which would draw nothing and say
    nothing.

    **`is_cog` is deliberately tri-state.** `None` means "nobody has looked
    yet": deciding it needs GDAL, which `layer_reader` does not have and must
    not acquire. `packaging.raster_cog.is_cog(path).is_web_ready` answers it,
    and packaging records the answer here on its way to `to_cog`. A plain
    `False` default would have claimed knowledge the reader does not have.

    `rescale_min` / `rescale_max` come from the QGIS renderer's contrast
    stretch, not from the band statistics, because the stretch is what the
    author was actually looking at. Both `None` means the layer had no stretch
    we could read and the runtime picks its own - stated in the fidelity report
    rather than guessed at.
    """

    path: str
    src: str | None = None
    band_count: int = 1
    source_crs: str | None = None
    #: The CRS (WKT) the author assigned in QGIS when it differs from the one
    #: the file declares - none, or a wrong one. Packaging reopens the file,
    #: so without this it would place the raster by its own header and not
    #: where QGIS draws it. `None` when the file's CRS stands.
    assigned_crs_wkt: str | None = None
    # WGS84, so it can join the project extent union without a second
    # reprojection. `None` when the source CRS could not be transformed.
    extent: Extent | None = None
    pixel_width: int = 0
    pixel_height: int = 0
    # Source-CRS units per pixel - degrees for a geographic raster, metres for a
    # projected one. Kept unconverted because the unit is only meaningful next
    # to `source_crs`, and reporting "0.0002 units" is honest where reporting
    # "0.0002 metres" would not be.
    resolution_x: float | None = None
    resolution_y: float | None = None
    nodata: float | None = None
    rescale_min: float | None = None
    rescale_max: float | None = None
    is_cog: bool | None = None
    #: 1-based band selection, GDAL convention, as `COGLayer` takes it: exactly
    #: three bands for an RGB composite. `None` leaves the runtime's default
    #: (the first three). Only ever set for a multiband composite - a
    #: single-band raster carries its colours in its pixels instead, see
    #: `style_qml`.
    bands: tuple[int, ...] | None = None
    #: The QGIS style to BAKE INTO THE PIXELS before conversion, as a QML
    #: document. `None` means the raster is carried as measured data and drawn
    #: by the runtime's own defaults.
    #:
    #: This exists because a single-band raster has no colours of its own. The
    #: ramp is something QGIS invents at draw time from an arbitrary list of
    #: stops, and `COGLayer` takes a `colormap` from a fixed vocabulary of
    #: fourteen names - so most ramps have no name to send. Worse, QGIS does not
    #: keep the name of the ramp a user picked: choosing "Viridis" copies its
    #: stops into an anonymous gradient, and a project reloaded from disk offers
    #: no ramp object at all. An exporter that reads the renderer for a name
    #: therefore finds nothing for almost every real project, which is exactly
    #: what happened: every styled DEM published grey.
    #:
    #: A QML string rather than a handle on the QGIS layer, so this stays plain
    #: data the way the rest of the IR is, and so the cost of rendering lands in
    #: packaging - where the user has already committed to the export - rather
    #: than in the reader, which also runs for the preview.
    #:
    #: A multiband composite is deliberately NOT baked: those pixels are already
    #: the file's own colours, and re-encoding an orthophoto to RGBA would cost
    #: size and quality to reproduce what the runtime draws correctly anyway.
    style_qml: str | None = None
    #: No-data masking the author set in QGIS that the file does not say, per
    #: band; empty when the file's own values stand. Applied by the bake, which
    #: is why a layer with any is baked even when it is an RGB composite.
    nodata_rules: tuple[NoDataRule, ...] = ()
    #: Read over the web (`src` is its https address) rather than from a file:
    #: nothing is converted or carried, and packaging leaves it alone. Set by
    #: `layer_reader` for a remote COG it can draw from the file's own pixels.
    remote: bool = False

    @property
    def reference(self) -> str:
        """What the manifest should point at. See the class docstring."""
        return self.src if self.src is not None else self.path

    @property
    def has_rescale(self) -> bool:
        """Whether a stretch was read. Both ends or neither: deck.gl's
        `rescaleMin`/`rescaleMax` are a pair, and supplying one leaves the other
        at a default that has nothing to do with this raster's range."""
        return self.rescale_min is not None and self.rescale_max is not None

    def snapshot(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "src": self.src,
            "bandCount": self.band_count,
            "sourceCrs": self.source_crs,
            "crsAssigned": self.assigned_crs_wkt is not None,
            "nodataRules": len(self.nodata_rules),
            "remote": self.remote,
            "bands": list(self.bands) if self.bands else None,
            # The QML itself is thousands of bytes of XML and would swamp a
            # snapshot meant to be read in a diff. Whether the colours are baked
            # is the fact that changes the map; the stops are in the project.
            "styleBaked": self.style_qml is not None,
            "extent": self.extent.snapshot() if self.extent else None,
            "pixelWidth": self.pixel_width,
            "pixelHeight": self.pixel_height,
            "resolutionX": (
                None if self.resolution_x is None else round(self.resolution_x, 12)
            ),
            "resolutionY": (
                None if self.resolution_y is None else round(self.resolution_y, 12)
            ),
            "nodata": self.nodata,
            "rescaleMin": self.rescale_min,
            "rescaleMax": self.rescale_max,
            "isCog": self.is_cog,
        }


class FilterKind(str, Enum):
    """What a layer's filter panel offers, from its field's type.

    A number or a date is a range slider; text is a tick box per value. A date
    and a date and time differ only in how the slider labels its ends.
    """

    NUMBER = "number"
    DATE = "date"
    DATETIME = "datetime"
    TEXT = "text"


@dataclass(frozen=True)
class LayerFilterSpec:
    """A panel on the web map that filters one layer by one of its fields.

    `field_name` is the property the runtime filters on: the field itself, or
    for a date its time in milliseconds, the only form the runtime's slider
    reads (`core.attribute_filter`). `title` is the field's alias, the panel's
    heading. A slider spans `value_range`, every feature's value; tick boxes
    list `categories`, every value, all ticked, so the map opens showing what
    QGIS shows.
    """

    field_name: str
    title: str
    kind: FilterKind
    value_range: tuple[float, float] | None = None
    categories: tuple[str, ...] = ()

    def snapshot(self) -> dict[str, Any]:
        return {
            "field": self.field_name,
            "title": self.title,
            "kind": self.kind.value,
            "range": list(self.value_range) if self.value_range else None,
            "categories": list(self.categories),
        }


@dataclass(frozen=True)
class LayerTimeSpec:
    """A time slider over a vector layer that follows QGIS's time.

    `field_name` is the property the slider filters on: each feature's time
    in milliseconds since 1970, worked out at export and shifted so that a
    slider at `start` shows exactly what QGIS draws for the frame beginning
    there (`core.vector_time`). The slider shows the features whose value
    lies within `window` milliseconds before its own time, or, with no
    `window`, every one up to it (QGIS's "Accumulate features"). It opens at
    `start` with the layer filtered to `low` up to `start`. `duration` is one
    sweep's playing time in milliseconds; `date_style` labels the slider's
    time as QGIS's temporal controller shows it. Every time is a date and
    time of day counted as UTC, the clock QGIS compares times on, so the
    slider labels it in UTC.
    """

    field_name: str
    start: int
    low: int
    window: int | None
    duration: int
    date_style: str

    def snapshot(self) -> dict[str, Any]:
        return {
            "field": self.field_name,
            "start": self.start,
            "low": self.low,
            "window": self.window,
            "duration": self.duration,
            "dateStyle": self.date_style,
        }


@dataclass(frozen=True)
class LegendImage:
    """A legend picture a map service draws, loaded by the viewer's browser.

    `url` is free of any access key, like a tile template. `label` names the
    sublayer it is for when the layer has several, and is `""` otherwise.
    """

    url: str
    label: str = ""

    def snapshot(self) -> dict[str, Any]:
        return {"url": self.url, "label": self.label}


@dataclass(frozen=True)
class TileSpec:
    """A live XYZ tile service, drawn from the same server on the web map.

    Kept as a reference, never embedded: the tiles are somebody else's and
    there are millions of them. `url` is the `{z}/{x}/{y}` template exactly as
    the runtime's `TileLayer` takes it, already free of any access key -
    `layer_reader` refuses a keyed URL rather than shipping it. A WMS or WMTS
    layer is one too, its template filled by `{bbox-epsg-3857}` (or the
    extent in the service's own CRS), `{width}` and `{height}`, by
    `{z}`/`{x}`/`{y}`, or by a WMTS grid's `{TileMatrix}`/`{TileRow}`/
    `{TileCol}` (`core.map_services`).
    """

    url: str
    min_zoom: int = 0
    max_zoom: int = 19
    # The tiles' size in pixels, when it is known and matters: a WMTS grid's,
    # or the size a WMS template asks for (`{width}`/`{height}`). `None` is
    # an XYZ layer's 256 (`manifest_builder.XYZ_TILE_SIZE`), or on a national
    # WMTS grid the grid's own.
    tile_size: int | None = None
    # The legend pictures the service draws for a WMS or WMTS layer, as
    # QGIS's legend shows them; empty for XYZ tiles, which have none.
    legend: tuple[LegendImage, ...] = ()
    # Whether QGIS's legend for the layer shows only what is in view (a WMS
    # "contextual legend"), which a picture loaded once cannot follow.
    contextual_legend: bool = False
    # A WMTS on a grid other than Web Mercator's: the grid as its capabilities
    # state it (JSON), which the `{TileMatrix}`/`{TileRow}`/`{TileCol}`
    # template addresses.
    tile_matrix_set: str | None = None
    # A WMS-T with a time slider: the `{time}` the map opens at, the time QGIS
    # draws, and the times the slider steps through, as the service lists
    # them (a comma list or `start/end/period`).
    time: str | None = None
    times: str | None = None
    # A WMS layer that answers clicks: the GetFeatureInfo a click sends, as
    # a template the page fills from it (`map_services.
    # wms_feature_info_template`).
    feature_info: str | None = None

    def snapshot(self) -> dict[str, Any]:
        snapshot: dict[str, Any] = {
            "url": self.url,
            "minZoom": self.min_zoom,
            "maxZoom": self.max_zoom,
        }
        if self.tile_size is not None:
            snapshot["tileSize"] = self.tile_size
        if self.legend:
            snapshot["legend"] = [image.snapshot() for image in self.legend]
        if self.contextual_legend:
            snapshot["contextualLegend"] = True
        if self.tile_matrix_set is not None:
            snapshot["tileMatrixSet"] = self.tile_matrix_set
        if self.times is not None:
            snapshot["time"] = self.time
            snapshot["times"] = self.times
        if self.feature_info is not None:
            snapshot["featureInfo"] = self.feature_info
        return snapshot


class LiveMode(str, Enum):
    """Where a web feature service layer's features come from in the map.

    `LIVE_FIRST` loads them from the service in the reader's browser and
    switches to the copy embedded at export when that fails; `LIVE_ONLY` has
    no copy to switch to; `EMBEDDED` is the copy alone, as every service layer
    was before 0.3.3.
    """

    LIVE_FIRST = "live-first"
    EMBEDDED = "embedded"
    LIVE_ONLY = "live-only"


@dataclass(frozen=True)
class LiveFeaturesSpec:
    """A WFS, OGC API Features or ArcGIS FeatureServer layer, loaded live.

    `url` is the request the runtime fills with the area in view
    (`{bbox-crs84}` or `{bbox-epsg-4326}`, `core.live_features`), free of any
    access key or login. Read with the user's per-layer `choice` (`None` is
    automatic) and the reasons the layer's look is worked out from its
    features at export (`embedded_only`); `core.live_features.resolve_live`
    then settles `mode`, or drops the spec when the layer stays embedded.
    """

    url: str
    host: str
    service: str
    mode: LiveMode = LiveMode.LIVE_FIRST
    choice: LiveMode | None = None
    embedded_only: tuple[str, ...] = ()

    def snapshot(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "host": self.host,
            "service": self.service,
            "mode": self.mode.value,
            "choice": None if self.choice is None else self.choice.value,
            "embeddedOnly": list(self.embedded_only),
        }


@dataclass(frozen=True)
class VectorTileSpec:
    """Vector tiles the web map reads itself: a PMTiles archive or a service.

    Kept as tiles, never as features: an archive holds every zoom of its data,
    and a service millions of tiles. `url` is what the layer's `data` names -
    a `{z}/{x}/{y}` template, a remote archive's address, or, once packaging
    has carried a local archive (`packaging.tile_archives`), the file's name
    beside the page. `path` is that local archive on this computer, and `""`
    for anything read over the web.

    `source_layer` is the one layer of the archive QGIS draws (it opens each
    as a vector layer of its own), and `""` for a service drawn whole.
    `style_url` is the publisher's MapLibre style the tiles are drawn with
    (`vector-style`), and `style_source` which of its sources they are when it
    is not the first; with no style the layer draws by its QGIS renderer.
    """

    url: str
    path: str = ""
    source_layer: str = ""
    style_url: str = ""
    style_source: str = ""
    min_zoom: int | None = None
    max_zoom: int | None = None
    # The archive's size, for what a single file can carry; 0 when remote.
    size_bytes: int = 0
    # Where the tiles are, in WGS84, as QGIS has the layer: what a map opening
    # on its data frames (`project_reader._data_extent`). `None` unknown.
    extent: Extent | None = None

    @property
    def is_archive(self) -> bool:
        """Whether the tiles are a local archive packaging has to carry."""
        return bool(self.path)

    def snapshot(self) -> dict[str, Any]:
        snapshot: dict[str, Any] = {"url": self.url, "archive": self.is_archive}
        if self.source_layer:
            snapshot["sourceLayer"] = self.source_layer
        if self.style_url:
            snapshot["styleUrl"] = self.style_url
        if self.style_source:
            snapshot["styleSource"] = self.style_source
        if self.min_zoom is not None:
            snapshot["minZoom"] = self.min_zoom
        if self.max_zoom is not None:
            snapshot["maxZoom"] = self.max_zoom
        return snapshot


# --------------------------------------------------------------------------
# Popups
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class PopupAttachment:
    """A field QGIS edits with its Attachment (External Resource) widget.

    Read from the widget's own configuration, never guessed from the values:
    `picture` is its document viewer set to Image, `base_dir` the folder QGIS
    resolves a relative path against (`None` when QGIS would resolve it against
    the folder it happened to be started from, which no export can rely on),
    and `file_name_label` a link shown by its file name, as the widget shows it
    with "Display resource path as link" on and "Display full path" off.

    `roots` are the folders a picture on this computer may be carried from:
    the project's folder and home folder, and the widget's default path. A
    value that leads anywhere else - an absolute path, `..`, or a link to a
    file elsewhere - is not carried, so no attribute value can publish a file
    from another part of the computer.
    """

    picture: bool = False
    base_dir: str | None = None
    file_name_label: bool = False
    roots: tuple[str, ...] = ()

    def snapshot(self) -> dict[str, Any]:
        # The folder is the author's own path, so only whether there is one.
        return {
            "picture": self.picture,
            "relative": self.base_dir is not None,
            "fileNameLabel": self.file_name_label,
        }


@dataclass(frozen=True)
class PopupFieldSpec:
    """One attribute's presentation in a popup."""

    name: str
    alias: str | None = None
    mode: PopupFieldMode = PopupFieldMode.INLINE_WITH_DATA
    attachment: PopupAttachment | None = None
    # `name` is a property holding markup the exporter built and escaped
    # itself - a link, a picture or plain text - so the template inserts it
    # as it is (see `popup_media`). Never set for a property holding data.
    markup: bool = False

    @property
    def display_name(self) -> str:
        return self.alias or self.name

    def snapshot(self) -> dict[str, Any]:
        snapshot: dict[str, Any] = {
            "name": self.name,
            "alias": self.alias,
            "mode": self.mode.value,
        }
        # Only when set, so the snapshot of an ordinary field is unchanged.
        if self.attachment is not None:
            snapshot["attachment"] = self.attachment.snapshot()
        if self.markup:
            snapshot["markup"] = True
        return snapshot


@dataclass(frozen=True)
class PopupPicture:
    """A picture a popup shows, carried with the map.

    `name` is the file name the popup's markup refers to: the hash of the
    bytes, so the same picture referenced twice is carried once, and a name
    can never collide with another file of the export. The writer either
    writes the bytes beside the page under it or carries them inside the
    page, once (`packaging.popup_pictures`).
    """

    name: str
    data: bytes
    media_type: str


@dataclass(frozen=True)
class PopupSpec:
    """A layer's popup configuration."""

    enabled: bool = True
    fields: tuple[PopupFieldSpec, ...] = ()
    # Resolved per layer, not read from `ExportSettings`: qgis2web#133 has asked
    # for exactly this since 2015 and it is still open there.
    on_hover: bool = False

    @property
    def visible_fields(self) -> tuple[PopupFieldSpec, ...]:
        return tuple(f for f in self.fields if f.mode is not PopupFieldMode.HIDDEN)

    def snapshot(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "fields": [f.snapshot() for f in self.fields],
            "onHover": self.on_hover,
        }


# --------------------------------------------------------------------------
# Assets and fidelity
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class AssetDependency:
    """Something the artifact needs that is not the layer's own geometry.

    `credentials_detected` is deliberately a flag rather than the credential:
    knowing a source carries a password is enough to block or warn, and the
    secret itself must never enter the model, a snapshot, or an artifact.
    """

    identifier: str
    disposition: AssetDisposition
    size_bytes: int | None = None
    licence: str | None = None
    attribution: str | None = None
    credentials_detected: bool = False
    note: str | None = None

    @property
    def is_portable(self) -> bool:
        return self.disposition in (
            AssetDisposition.EMBEDDABLE,
            AssetDisposition.COPYABLE,
        )

    def snapshot(self) -> dict[str, Any]:
        return {
            "identifier": self.identifier,
            "disposition": self.disposition.value,
            "sizeBytes": self.size_bytes,
            "licence": self.licence,
            "attribution": self.attribution,
            "credentialsDetected": self.credentials_detected,
            "note": self.note,
        }


@dataclass(frozen=True)
class FidelityItem:
    """One thing that happened to one property during translation.

    `subject` names what it was about (a layer name, `"project.extent"`, a
    setting key). `detail` explains it in a sentence a user can act on -- these
    strings surface directly in the Fidelity tab and the exported report, so they
    are user-facing copy, not debug output.
    """

    subject: str
    status: FidelityStatus
    detail: str
    layer_id: str | None = None
    # The layout item this is about (a map frame's uuid), where the subject's
    # name could be shared with a layer or another item: counting what
    # concerns one frame goes by this, never by finding its name in `subject`.
    item_id: str | None = None

    def snapshot(self) -> dict[str, Any]:
        return {
            "subject": self.subject,
            "status": self.status.value,
            "detail": self.detail,
            "layerId": self.layer_id,
        }


# --------------------------------------------------------------------------
# Layers and project
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ExportLayer:
    """One QGIS layer, normalized.

    `geojson` holds WGS84 GeoJSON as a plain dict -- 0.1.0 normalises everything
    to it, so the writer never has to know what the source format was.
    `feature_count` is stored separately because it is needed for licence-cap
    evaluation before any geometry is read.
    """

    layer_id: str
    name: str
    geometry_kind: GeometryKind
    source_kind: SourceKind
    visible: bool = True
    opacity: float = 1.0
    scale_range: ScaleRange = field(default_factory=ScaleRange)
    # `scale_range` translated into the runtime's `[min, max)` zoom range by
    # `core.zoom_range`. Computed by the reader, which is the only place that
    # knows the map's latitude and can ask QGIS what its scale readout means for
    # this project's CRS. `None` means the layer shows at every zoom.
    visible_zoom_range: tuple[float, float] | None = None
    # Worked out by the reader through `core.declutter`, because the web map
    # has no label collision step of its own. The zoom from which this layer's
    # labels show, and the last zoom at which its points still merge into
    # count bubbles. `None` - the common case - means no limit and no clusters.
    label_min_zoom: int | None = None
    cluster_max_zoom: int | None = None
    # The zoom each label shows from, in the order of the layer's label points
    # (`label_points.build_label_collection`); `None` for a label that never
    # has room, which is left out. `None` as a whole - the common case - means
    # every label shows wherever the layer's labels do.
    label_zooms: tuple[float | None, ...] | None = None
    # The dialog's per-layer "Cluster dense points". Off, `declutter` leaves the
    # layer's points as they are however crowded.
    cluster_allowed: bool = True
    # The dialog's per-layer "Filter by"; `None` - the default - is no filter.
    filter: LayerFilterSpec | None = None
    # A time slider for a layer that follows QGIS's time; `None` for every
    # other layer, and for one exported as a snapshot of the time QGIS draws.
    time: LayerTimeSpec | None = None
    renderer: RendererSpec = field(
        default_factory=lambda: RendererSpec(kind=RendererKind.UNSUPPORTED)
    )
    labeling: LabelingSpec = field(default_factory=LabelingSpec)
    elevation: ElevationSpec = field(default_factory=ElevationSpec)
    # Present only when this layer's markers had to be rasterised. `None` - the
    # common case - means the layer draws as circles exactly as it always has.
    icon_atlas: IconAtlasSpec | None = None
    popup: PopupSpec = field(default_factory=PopupSpec)
    # Present only on raster layers, and the one thing that makes a layer one.
    # `None` - every vector layer - means every field above is meaningful; set,
    # it means the vector fields are inapplicable rather than merely empty. See
    # `RasterSpec` for why this is a field here instead of a second layer class.
    raster: RasterSpec | None = None
    # A live tile service in place of pixels or features; see `TileSpec`.
    tiles: TileSpec | None = None
    # Vector tiles in place of features: a PMTiles archive or a vector tile
    # service, drawn by the runtime tile by tile; see `VectorTileSpec`.
    vector_tiles: VectorTileSpec | None = None
    attribution: str | None = None
    feature_count: int = 0
    geojson: dict[str, Any] | None = None
    # `(QGIS feature id, exported id)` pairs, set only when the exported ids
    # were replaced because the id would have disclosed a field the user kept
    # out of the file (see `layer_reader.renumber_feature_ids`). Whatever is
    # keyed by QGIS's feature id - the atlas cameras - is looked up here.
    feature_ids: tuple[tuple[int, int], ...] = ()
    group_path: tuple[str, ...] = ()
    dependencies: tuple[AssetDependency, ...] = ()
    # None keeps the manifest's own default. Per layer for the same reason as
    # `PopupSpec.on_hover` - qgis2web#132, open since 2015.
    highlight_color: Color | None = None
    # The pictures this layer's popups show from files on this computer, ready
    # to carry; see `PopupPicture`. Empty - almost always - carries nothing.
    popup_pictures: tuple[PopupPicture, ...] = ()
    # Every file the popups looked for, by path, as it was then (see
    # `popup_media.file_version`), so a read kept for reuse is known to be
    # stale once one of them changes.
    popup_files: tuple[tuple[str, tuple[str, int, int] | None], ...] = ()
    # The web addresses this layer's popups show pictures from, which the
    # recipient's browser fetches when a popup opens: network dependencies.
    popup_remote_pictures: tuple[str, ...] = ()
    # A web feature service layer's live source (`LiveFeaturesSpec`); `None`
    # for every other layer, and for one whose features stay embedded.
    live: LiveFeaturesSpec | None = None

    def __post_init__(self) -> None:
        # Read-only all the way down (`core.read_only_json`), so the text kept
        # by `geojson_text`, and a cached read handed to a later build, can
        # never fall behind the data.
        object.__setattr__(self, "geojson", read_only(self.geojson))

    @property
    def is_raster(self) -> bool:
        """The discriminator. Preferred over `geometry_kind is RASTER` at call
        sites, because it is the field that actually carries the pixels."""
        return self.raster is not None

    @functools.cached_property
    def geojson_text(self) -> str:
        """`geojson` as the compact JSON the page carries, serialised once.

        A layer is measured for the size warnings, the compression choice and
        the Fidelity tab, then written into the page; serialising a large one
        takes most of a second, and each of those used to pay it again. They
        all read this instead. Safe to keep because `geojson` cannot be changed
        in place once a layer is built (it is read-only, see `__post_init__`):
        a changed layer is a new one, through `dataclasses.replace`, and
        starts without it.
        """
        return json.dumps(self.geojson, separators=(",", ":"), ensure_ascii=False)

    def snapshot(self, include_geometry: bool = False) -> dict[str, Any]:
        """Snapshot the layer.

        Geometry is excluded by default: a fixture snapshot exists to detect
        drift in *interpretation*, and embedding megabytes of coordinates would
        make the diffs unreadable while adding nothing.
        """
        data: dict[str, Any] = {
            "layerId": self.layer_id,
            "name": self.name,
            "geometryKind": self.geometry_kind.value,
            "sourceKind": self.source_kind.value,
            "visible": self.visible,
            "opacity": round(self.opacity, 4),
            "scaleRange": self.scale_range.snapshot(),
            "visibleZoomRange": (
                list(self.visible_zoom_range) if self.visible_zoom_range else None
            ),
            "renderer": self.renderer.snapshot(),
            "labeling": self.labeling.snapshot(),
            "elevation": self.elevation.snapshot(),
            "iconAtlas": self.icon_atlas.snapshot() if self.icon_atlas else None,
            "popup": self.popup.snapshot(),
            "raster": self.raster.snapshot() if self.raster else None,
            "tiles": self.tiles.snapshot() if self.tiles else None,
            "attribution": self.attribution,
            "featureCount": self.feature_count,
            "groupPath": list(self.group_path),
            "dependencies": [d.snapshot() for d in self.dependencies],
            "highlightColor": (
                self.highlight_color.snapshot() if self.highlight_color else None
            ),
        }
        if self.filter is not None:
            data["filter"] = self.filter.snapshot()
        if self.time is not None:
            data["time"] = self.time.snapshot()
        if self.live is not None:
            data["live"] = self.live.snapshot()
        if self.vector_tiles is not None:
            data["vectorTiles"] = self.vector_tiles.snapshot()
        if self.popup_pictures:
            data["popupPictures"] = [
                {"name": p.name, "sizeBytes": len(p.data)} for p in self.popup_pictures
            ]
        if include_geometry:
            data["geojson"] = self.geojson
        return data


# The measure tool's and scale bar's unit systems, as the runtime's `units`
# attribute names them (`UnitSystem` in OnlyMap's `units.d.ts`). Metric first: it is the
# runtime's own default, and so what every map before the choice existed used.
MEASURE_UNITS = ("metric", "imperial", "nautical")


@dataclass(frozen=True)
class ExportSettings:
    """Per-export choices the user made in the dialog.

    `quantize_precision` and `simplify_tolerance` are the only lossy options and
    both default to off. Compression is lossless and unconditional, so it is not
    a setting -- see the readiness assessment §4.2.
    """

    output_mode: OutputMode = OutputMode.STANDALONE_HTML
    show_legend: bool = True
    show_layer_switcher: bool = True
    show_zoom_controls: bool = True
    show_scale_bar: bool = True
    show_measure: bool = True
    # The label search, under the legend (`manifest_builder.build_search_widget`);
    # on a map with no labels there is nothing to search and it is left out.
    show_search: bool = True
    # Off by default: a picked label is flown to. On, the camera jumps there.
    reduce_motion: bool = False
    # One of `MEASURE_UNITS`: what the measure tool reads distances and areas
    # in, and the scale bar its length. The reader no longer picks it on the
    # map.
    measure_units: str = "metric"
    quantize_precision: int | None = None
    simplify_tolerance: float | None = None
    popup_on_hover: bool = False
    # Kept in step with `DialogState`: a Processing run and a dialog export of
    # the same project must produce the same map, and these are the defaults a
    # headless caller gets when it passes no settings at all.
    show_title: bool = True
    show_abstract: bool = False
    title_corner: OverlayCorner = OverlayCorner.TOP_CENTER
    # "none" keeps the export self-contained and silent. Any other value makes
    # the map fetch tiles from a third party every time a recipient opens it,
    # which is a privacy and longevity trade rather than a size one - tiles are
    # streamed, so the file does not grow at all.
    basemap: str = "none"
    # A panel on the map that lets the reader switch the basemap to another of
    # the keyless presets. Off by default: every preset it offers is one more
    # third party the reader's browser can be sent to
    # (`manifest_builder.switcher_basemaps`).
    basemap_switcher: bool = False
    # A relief surface under the map, off by default and carrying the same cost
    # as a basemap: DEM tiles streamed from a third party on every open. It is
    # NOT read from the project, because it cannot be - a QGIS terrain is a local
    # DEM raster and OnlyMap needs a remote XYZ tileset, so this is an offer of
    # global relief rather than a translation of theirs.
    terrain: str = "none"
    # A multiplier on the map chrome's text and controls: 1.0 is the runtime's
    # own sizing. Applies to the caption, legend, layer switcher, zoom controls
    # and scale bar - not the credit component, which stays fixed so attribution
    # cannot be shrunk out of legibility.
    chrome_scale: float = 1.0
    # The legend's and layer switcher's size in CSS pixels, before
    # `chrome_scale`; None is Auto, the runtime's own sizing.
    legend_width: int | None = None
    legend_height: int | None = None
    layer_switcher_width: int | None = None
    layer_switcher_height: int | None = None
    widget_background: Color | None = None
    widget_foreground: Color | None = None
    # None leaves the runtime's own highlight alone. qgis2web has no equivalent:
    # it reuses `mapSettings.selectionColor()`, the QGIS *editing selection*
    # colour, as a web hover cue - opaque yellow out of the box, overridable
    # only from Project Properties, outside the plugin entirely.
    highlight_color: Color | None = None
    extent_source: ExtentSource = ExtentSource.DATA
    # Off by default: exporting fewer features than the project contains must
    # always be something the user asked for.
    clip_to_extent: bool = False
    # The projection `<om-map crs>` draws in; None is the runtime's Web
    # Mercator. Only a cartograph's live frame in a projected CRS sets it
    # (`core/cartograph_export.py`) - the web-map dialog never does, because a
    # projected map can have no basemap. `map_crs_def` is the proj4 string, so
    # the map resolves its CRS offline rather than asking epsg.io.
    map_crs: str | None = None
    map_crs_def: str | None = None

    @property
    def has_lossy_transform(self) -> bool:
        return (
            self.quantize_precision is not None or self.simplify_tolerance is not None
        )

    @property
    def has_widget_colors(self) -> bool:
        return self.widget_background is not None or self.widget_foreground is not None

    def snapshot(self) -> dict[str, Any]:
        return {
            "outputMode": self.output_mode.value,
            "showLegend": self.show_legend,
            "showLayerSwitcher": self.show_layer_switcher,
            "showZoomControls": self.show_zoom_controls,
            "showScaleBar": self.show_scale_bar,
            "showMeasure": self.show_measure,
            "showSearch": self.show_search,
            "reduceMotion": self.reduce_motion,
            "measureUnits": self.measure_units,
            "quantizePrecision": self.quantize_precision,
            "simplifyTolerance": self.simplify_tolerance,
            "popupOnHover": self.popup_on_hover,
            "showTitle": self.show_title,
            "showAbstract": self.show_abstract,
            "titleCorner": self.title_corner.value,
            "basemap": self.basemap,
            "basemapSwitcher": self.basemap_switcher,
            "terrain": self.terrain,
            "chromeScale": self.chrome_scale,
            "legendSize": [self.legend_width, self.legend_height],
            "layerSwitcherSize": [
                self.layer_switcher_width,
                self.layer_switcher_height,
            ],
            "widgetBackground": (
                self.widget_background.snapshot() if self.widget_background else None
            ),
            "widgetForeground": (
                self.widget_foreground.snapshot() if self.widget_foreground else None
            ),
            "highlightColor": (
                self.highlight_color.snapshot() if self.highlight_color else None
            ),
            "extentSource": self.extent_source.value,
            "clipToExtent": self.clip_to_extent,
            "mapCrs": self.map_crs,
            "mapCrsDef": self.map_crs_def,
        }


@dataclass(frozen=True)
class ExportProject:
    """A whole QGIS project, normalized and ready to write.

    `layers` is in **draw order, bottom first** -- the same order the writer emits
    as document order, since OnlyMap stacks `<om-layer>` children in document
    order. Reversing this is the classic way to get an upside-down map.
    """

    title: str
    layers: tuple[ExportLayer, ...] = ()
    abstract: str | None = None
    extent: Extent | None = None
    background_color: Color | None = None
    source_crs: str | None = None
    settings: ExportSettings = field(default_factory=ExportSettings)
    fidelity: tuple[FidelityItem, ...] = ()

    @property
    def total_features(self) -> int:
        return sum(layer.feature_count for layer in self.layers)

    @property
    def exportable_layers(self) -> tuple[ExportLayer, ...]:
        """Every layer that will produce an `<om-layer>`, in draw order.

        Four ways a layer qualifies, because there are four kinds of payload:
        a vector layer carries `geojson`, a raster carries a `RasterSpec`, a
        live tile service a `TileSpec`, and vector tiles a `VectorTileSpec`.
        It has
        to stay one list rather than two, because **document order is draw
        order** - splitting rasters into their own pass would silently move
        every one of them above or below the vectors regardless of where the
        author put it in the QGIS tree.

        Consumers that specifically want coordinates - the data-size estimate,
        the extent union - still test `geojson is not None` themselves.
        """
        return tuple(
            layer
            for layer in self.layers
            if layer.geojson is not None
            or layer.raster is not None
            or layer.tiles is not None
            or layer.vector_tiles is not None
        )

    @property
    def blocking_items(self) -> tuple[FidelityItem, ...]:
        return tuple(i for i in self.fidelity if i.status is FidelityStatus.BLOCKED)

    @property
    def is_exportable(self) -> bool:
        return bool(self.exportable_layers) and not self.blocking_items

    def snapshot(self, include_geometry: bool = False) -> dict[str, Any]:
        return {
            "schemaVersion": SCHEMA_VERSION,
            "title": self.title,
            "abstract": self.abstract,
            "extent": self.extent.snapshot() if self.extent else None,
            "backgroundColor": (
                self.background_color.snapshot() if self.background_color else None
            ),
            "sourceCrs": self.source_crs,
            "settings": self.settings.snapshot(),
            "layers": [
                layer.snapshot(include_geometry=include_geometry)
                for layer in self.layers
            ],
            "fidelity": [item.snapshot() for item in self.fidelity],
        }
