"""The zoom each label has room from, and where points stop merging.

QGIS hides a label that would collide with another; the web map has no such
step and draws them all, so a dense layer zoomed out is a pile of text. The
runtime has no collision setting either. What it does have is a per-feature
minimum zoom (`min-zoom-field`) and point clustering, so this works out the
zoom from which each label has room - placed zoom by zoom, the way a labeller
places them, so a label once shown stays shown - and the zoom at which a dense
point layer's markers have room, clustering them into count bubbles until
then.

Pure, so it is measured rather than guessed: positions go through the same
Web Mercator the map uses, and a label's size is estimated from its text, font
size and box. Estimated, not measured - the browser's font is not known here -
so the widths are a common sans-serif's.

Copyright (C) 2026 NIKA
SPDX-License-Identifier: GPL-2.0-or-later
"""

from __future__ import annotations

import dataclasses
import math
import unicodedata
from collections.abc import Sequence

from .export_ir import ExportLayer, GeometryKind
from .label_points import (
    LABEL_PROPERTY,
    RepeatedLabels,
    build_label_collection_noting_repeats,
    label_box_padding,
)
from .zoom_range import WORLD_PIXELS_AT_ZOOM_0

# A layer this small reads fine unclustered at any zoom.
CLUSTER_MIN_POINTS = 100

# The share of labels (or markers) that must have room before the layer shows
# them. Not 100%: one stubborn pair in a dense corner should not hide every
# other label until street level.
FIT_SHARE = 0.9

# Past this nothing is gained: the runtime's own zoom range tops out near here.
MAX_ZOOM = 18

_PADDING_PX = 4.0

# Labels are placed a tenth of a zoom at a time: whole zooms hid labels that
# had room at x.1 to x.9 of the zoom below. The runtime gates on the exact
# fractional zoom, so a label placed at 12.8 shows from 12.8.
STEPS_PER_ZOOM = 10

# The last zoom a label is placed by: deck.gl's own deepest zoom. A label that
# has no room by then sits on another one (most often at the very same spot),
# and is left out.
LABEL_MAX_ZOOM = 20.0

# The clear space kept between two labels, in pixels.
_LABEL_GAP_PX = 2.0

# Advance widths of Helvetica (Arial and Liberation Sans share them), in
# thousandths of the font size, for printable ASCII from the space on. Measured
# fonts differ - a browser without the label's font falls back to its own - so
# this is a middle: narrower than a monospace, wider than Times.
_ASCII_WIDTHS = (
    278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278,
    556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556,
    1015, 667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667, 556, 833, 722, 778,
    667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469, 556,
    333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556,
    556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584,
)  # fmt: skip
# Anything else: a wide (CJK) character is a full em, the rest an average one.
_WIDE_GLYPH = 1.0
_OTHER_GLYPH = 0.6
# Bold widens a sans-serif by about this much.
_BOLD = 1.08


def _unit(lon: float, lat: float) -> tuple[float, float]:
    """Web Mercator position on a 1 x 1 world; times `256 * 2**zoom` it is the
    pixel position at `zoom`, 256-px tiles.

    The sine and logarithm do not depend on the zoom, so a layer pays for them
    once rather than once per zoom tried. Scaling afterwards is the same
    arithmetic in the same order as working each zoom out from scratch, so
    the pixels are exactly the ones that would give.
    """
    lat = max(-85.05112878, min(85.05112878, lat))
    x = (lon + 180.0) / 360.0
    sin = math.sin(math.radians(lat))
    y = 0.5 - math.log((1 + sin) / (1 - sin)) / (4 * math.pi)
    return x, y


def _clashes_allowed(count: int) -> int:
    """The most of `count` boxes that may be left out with `FIT_SHARE` still kept.

    Found with the very comparison the share is judged by, so stopping one
    clash past it can never disagree with placing every box and dividing.
    """
    allowed = min(count, int(count * (1 - FIT_SHARE)) + 1)
    while allowed > 0 and (count - allowed) / count < FIT_SHARE:
        allowed -= 1
    return allowed


# Cell (gx, gy) is filed under one integer, gx * _ROW + gy, and its eight
# neighbours are fixed offsets from it - no key tuple to build per lookup. Two
# cells could share a key only far beyond any map's pixel range, and even then
# only extra boxes would be looked at: a box overlapping another always lies
# in a neighbouring cell, so a far one never clashes.
_ROW = 1 << 32
_NEIGHBOURS = tuple(dx * _ROW + dy for dx in (-1, 0, 1) for dy in (-1, 0, 1))


def _enough_fit(
    units: Sequence[tuple[float, float]],
    halves: Sequence[tuple[float, float]],
    scale: float,
    cell: float,
) -> bool:
    """Greedy placement, as a labeller does it: each box in turn, kept unless it
    overlaps one already kept. Whether `FIT_SHARE` of them are kept. Spatially
    hashed so a 25,000-point layer is still quick, and stopped at the first
    clash too many: the boxes after it cannot bring the share back.

    `halves` is each box's half width and half height, worked out once for
    every zoom tried."""
    if not units:
        return True
    allowed = _clashes_allowed(len(units))
    grid: dict[int, list[tuple[float, float, float, float]]] = {}
    filed = grid.get
    clashes = 0
    for (ux, uy), (half_w, half_h) in zip(units, halves):
        x, y = ux * scale, uy * scale
        left, top, right, bottom = x - half_w, y - half_h, x + half_w, y + half_h
        key = int(x // cell) * _ROW + int(y // cell)
        for neighbour in _NEIGHBOURS:
            for ol, ot, orr, ob in filed(key + neighbour, ()):
                if left < orr and right > ol and top < ob and bottom > ot:
                    break
            else:
                continue
            break
        else:
            kept = filed(key)
            if kept is None:
                grid[key] = [(left, top, right, bottom)]
            else:
                kept.append((left, top, right, bottom))
            continue
        clashes += 1
        if clashes > allowed:
            return False
    return True


def _distinct(
    points: Sequence[tuple[float, float]], sizes: Sequence[tuple[float, float]]
) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    """One box per position, as large as the largest there.

    For labels only. Points at the same spot never separate at any zoom, so
    counting each one let a layer of repeat samples at a few sites hold its
    labels back to the last zoom; they are one pile on screen, counted as one.
    Clustering counts every point: a stack is exactly what a count bubble is
    for, and collapsing it would draw thousands of markers on top of each
    other with nothing saying how many.
    """
    boxes: dict[tuple[float, float], tuple[float, float]] = {}
    for key, (w, h) in zip(_spots(points), sizes):
        kept = boxes.get(key)
        boxes[key] = (w, h) if kept is None else (max(kept[0], w), max(kept[1], h))
    return list(boxes), list(boxes.values())


def _first_zoom_that_fits(
    points: Sequence[tuple[float, float]], sizes: Sequence[tuple[float, float]]
) -> int | None:
    """The lowest zoom where `FIT_SHARE` of the boxes have room; `None` at zoom 0.

    A binary search: zooming in only moves points apart, so once they fit they
    keep fitting. Five placements instead of up to nineteen, which is what keeps
    a 25,000-point layer under a second on a live-preview rebuild.
    """

    units = [_unit(lon, lat) for lon, lat in points]
    halves = [(w / 2, h / 2) for w, h in sizes]
    cell = max(
        max((w for w, _ in sizes), default=0.0),
        max((h for _, h in sizes), default=0.0),
        1.0,
    )

    def fits(zoom: int) -> bool:
        return _enough_fit(units, halves, 256.0 * (2**zoom), cell)

    if fits(0):
        return None
    low, high = 0, MAX_ZOOM  # `low` never fits; `high` is the answer if none does.
    while high - low > 1:
        middle = (low + high) // 2
        if fits(middle):
            high = middle
        else:
            low = middle
    return high


def _glyph_width(char: str) -> float:
    """One character's advance as a share of the font size."""
    code = ord(char)
    if 32 <= code < 127:
        return _ASCII_WIDTHS[code - 32] / 1000
    base = unicodedata.normalize("NFD", char)[0]  # "é" is as wide as "e"
    if 32 <= ord(base) < 127:
        return _ASCII_WIDTHS[ord(base) - 32] / 1000
    if unicodedata.east_asian_width(char) in ("W", "F"):
        return _WIDE_GLYPH
    return _OTHER_GLYPH


def label_extent(
    text: str,
    font_px: float,
    bold: bool = False,
    padding: tuple[float, float] = (0.0, 0.0),
    anchor: str = "middle",
    baseline: str = "center",
) -> tuple[float, float, float, float]:
    """A label's box around its point, in pixels: left, top, right, bottom,
    with y down, the gap kept from other labels included.

    The runtime's text box: as wide as the longest line plus the box's
    padding, a font size tall per line plus padding. `anchor` and
    `baseline` are where the point sits on it, as the label layer places it.
    A shared offset moves every label alike, so it changes no overlap and is
    left out.
    """
    lines = text.split("\n")
    width = max(sum(_glyph_width(char) for char in line) for line in lines)
    width = width * font_px * (_BOLD if bold else 1.0) + 2 * padding[0] + _LABEL_GAP_PX
    height = len(lines) * font_px + 2 * padding[1] + _LABEL_GAP_PX
    left = {"start": 0.0, "end": -width}.get(anchor, -width / 2)
    top = {"top": 0.0, "bottom": -height}.get(baseline, -height / 2)
    return left, top, left + width, top + height


# A label kept on the map: its unit-world position and its box around it.
_Kept = tuple[float, float, float, float, float, float]


def stage_labels(
    points: Sequence[tuple[float, float]],
    extents: Sequence[tuple[float, float, float, float]],
    first: float = 0.0,
    last: float = LABEL_MAX_ZOOM,
    order: Sequence[int] | None = None,
    firsts: Sequence[float] | None = None,
    lasts: Sequence[float] | None = None,
) -> list[float | None]:
    """The zoom from which each label shows, or `None` for one never shown.

    `points` are the labels' (lon, lat), `extents` their boxes
    (`label_extent`). Placed as a labeller places them, at every tenth of a
    zoom from `first` up to (not including) `last`: the labels already shown
    first, then each other one in `order` (default: as given), kept if it
    overlaps none kept before it. So a label once shown stays shown as the map
    zooms in, and where two collide the one earlier in `order` wins.

    Rather than every label at every step, a label that does not fit waits
    for the step its blockers part from: until then it cannot fit, as labels
    once kept stay kept. A grid of cells one box wide and one box tall,
    rebuilt at each whole zoom, finds the labels near each one.

    `firsts` and `lasts`, when given, are each label's own range in place of
    `first` and `last`: labels of several layers staged together, each
    layer showing over its own zooms. A label is tried only within its range
    and keeps others off only within it; when a kept one stops showing, every
    label still waiting is tried again. The result is exactly the step-by-step
    placement's
    (`tests/unit/test_declutter_oracle.py`).
    """
    count = len(points)
    zooms: list[float | None] = [None] * count
    if not count:
        return zooms
    units = [_unit(lon, lat) for lon, lat in points]
    xs = [x for x, _ in units]
    ys = [y for _, y in units]
    lefts = [extent[0] for extent in extents]
    tops = [extent[1] for extent in extents]
    rights = [extent[2] for extent in extents]
    bottoms = [extent[3] for extent in extents]
    width = max(right - left for left, right in zip(lefts, rights))
    height = max(bottom - top for top, bottom in zip(tops, bottoms))
    rank_of = [0] * count
    for rank, index in enumerate(range(count) if order is None else order):
        rank_of[index] = rank
    # Each label's own first step and the step it stops showing at.
    begins = [
        math.ceil(zoom * STEPS_PER_ZOOM - 1e-9)
        for zoom in (firsts if firsts is not None else [first] * count)
    ]
    ends = [
        math.ceil(zoom * STEPS_PER_ZOOM - 1e-9)
        for zoom in (lasts if lasts is not None else [last] * count)
    ]
    start = min(begins)
    stop = max(ends)
    if stop <= start:
        return zooms
    # The labels to try at each step, each from its own first one.
    waiting: list[list[int]] = [[] for _ in range(stop - start)]
    for index in sorted(range(count), key=rank_of.__getitem__):
        if begins[index] < ends[index]:
            waiting[begins[index] - start].append(index)
    # The step each label is next tried at: an entry left in another step's
    # list is stale.
    next_try = list(begins)
    # Each kept label as its position and box, filed by grid cell, with the
    # step it stops showing at.
    placed: list[_Kept] = []
    placed_ends: list[int] = []
    grid: dict[int, list[_Kept]] = {}
    filed = grid.get
    level = -1
    cell_x = cell_y = 0.0
    # The steps at which a kept label stops showing, once a layer's zoom
    # range ends: it stops blocking, so every label waiting is tried again.
    expiring: set[int] = set()
    for step in range(start, stop):
        if step in expiring:
            kept = [i for i, end in enumerate(placed_ends) if end > step]
            placed = [placed[i] for i in kept]
            placed_ends = [placed_ends[i] for i in kept]
            level = -1
            again = waiting[step - start]
            for index in range(count):
                if (
                    zooms[index] is None
                    and begins[index] <= step < ends[index]
                    and next_try[index] > step
                ):
                    next_try[index] = step
                    again.append(index)
        trying = waiting[step - start]
        if not trying:
            continue
        if step // STEPS_PER_ZOOM != level:
            # Within a whole zoom the world at most doubles, so a cell one box
            # across (and one tall) at its start is one to two throughout, and
            # every box a label overlaps is in its own cell or a neighbouring
            # one.
            level = step // STEPS_PER_ZOOM
            cell_x = width / (WORLD_PIXELS_AT_ZOOM_0 * 2**level)
            cell_y = height / (WORLD_PIXELS_AT_ZOOM_0 * 2**level)
            grid.clear()
            for kept_entry in placed:
                kept_key = int(kept_entry[0] // cell_x) * _ROW + int(
                    kept_entry[1] // cell_y
                )
                grid.setdefault(kept_key, []).append(kept_entry)
        trying.sort(key=rank_of.__getitem__)
        scale = WORLD_PIXELS_AT_ZOOM_0 * 2 ** (step / STEPS_PER_ZOOM)
        zoom = step / STEPS_PER_ZOOM
        log2 = math.log2
        for index in trying:
            if next_try[index] != step or zooms[index] is not None:
                continue
            ux, uy = xs[index], ys[index]
            left, top = lefts[index], tops[index]
            right, bottom = rights[index], bottoms[index]
            key = int(ux // cell_x) * _ROW + int(uy // cell_y)
            wait = -1.0
            for neighbour in _NEIGHBOURS:
                for kx, ky, k_left, k_top, k_right, k_bottom in filed(
                    key + neighbour, ()
                ):
                    du, dv = kx - ux, ky - uy
                    if (
                        left - k_right < du * scale < right - k_left
                        and top - k_bottom < dv * scale < bottom - k_top
                    ):
                        # They part once the gap along one axis, times the
                        # world's width, covers what the boxes reach towards
                        # each other along it.
                        needed = (
                            (right - k_left) / du
                            if du > 0
                            else (k_right - left) / -du
                            if du < 0
                            else math.inf
                        )
                        if dv > 0:
                            needed = min(needed, (bottom - k_top) / dv)
                        elif dv < 0:
                            needed = min(needed, (k_bottom - top) / -dv)
                        if needed == math.inf:
                            wait = math.inf
                        else:
                            parts = math.ceil(
                                STEPS_PER_ZOOM * log2(needed / WORLD_PIXELS_AT_ZOOM_0)
                            )
                            if parts > wait:
                                wait = parts
            if wait < 0:
                zooms[index] = zoom
                entry = (ux, uy, left, top, right, bottom)
                placed.append(entry)
                placed_ends.append(ends[index])
                if ends[index] < stop:
                    expiring.add(ends[index])
                kept_list = filed(key)
                if kept_list is None:
                    grid[key] = [entry]
                else:
                    kept_list.append(entry)
            else:
                # Never this step again: a float a hair short of parting would
                # otherwise loop. Past its own last step it waits only for a
                # kept label to stop showing.
                retry = max(wait, step + 1)
                next_try[index] = int(retry) if retry < ends[index] else stop
                if retry < ends[index]:
                    waiting[int(retry) - start].append(index)
        waiting[step - start] = []
    return zooms


def cluster_max_zoom(
    points: Sequence[tuple[float, float]], radius_px: float
) -> int | None:
    """The last zoom at which a dense point layer should still cluster.

    `None` - draw every point - for a layer under `CLUSTER_MIN_POINTS`, or one
    whose markers have room even zoomed right out.
    """
    if len(points) < CLUSTER_MIN_POINTS:
        return None
    side = 2 * radius_px + _PADDING_PX
    zoom = _first_zoom_that_fits(points, [(side, side)] * len(points))
    return None if zoom is None else max(0, zoom - 1)


def sites_part_zoom(
    points: Sequence[tuple[float, float]], radius_px: float
) -> int | None:
    """The last zoom at which separate sites still merge, stacks counted once.

    What labels wait for. A stack of samples at one spot stays a single bubble
    at every zoom, so waiting for it to split held a layer's labels back to the
    last zoom; a bubble at one spot wearing that spot's name is not the mix-up
    the wait exists to prevent.
    """
    if len(points) < CLUSTER_MIN_POINTS:
        return None
    side = 2 * radius_px + _PADDING_PX
    sites, sizes = _distinct(points, [(side, side)] * len(points))
    zoom = _first_zoom_that_fits(sites, sizes)
    return None if zoom is None else max(0, zoom - 1)


def _spots(points: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    """Each point's spot: its position as finely as stacks are told apart."""
    return [(round(lon, 7), round(lat, 7)) for lon, lat in points]


def _point_positions(
    geojson: dict[str, object] | None,
) -> list[tuple[float, float]] | None:
    """Every feature's position, or `None` unless every feature is a Point.

    The runtime clusters Point features only, so a layer mixing in a MultiPoint
    is left unclustered rather than half-clustered.
    """
    if not geojson:
        return None
    positions: list[tuple[float, float]] = []
    for feature in geojson.get("features", ()):  # type: ignore[attr-defined]
        geometry = (feature or {}).get("geometry") or {}
        if geometry.get("type") != "Point":
            return None
        lon, lat = geometry["coordinates"][:2]
        positions.append((float(lon), float(lat)))
    return positions


def declutter_layer(layer: ExportLayer, default_font_px: float) -> ExportLayer:
    """`layer` with its `cluster_max_zoom`, `label_min_zoom` and `label_zooms`
    filled in.

    See `declutter_noting_stacks`, which also says whether the clustered
    points include stacks, and what repeating the labels came to.
    """
    return declutter_noting_stacks(layer, default_font_px)[0]


@dataclasses.dataclass(frozen=True)
class LabelStaging:
    """One layer's labels, set aside to be staged with every other layer's
    (`stage_together`): their positions and boxes, the zooms the layer's
    labels show between, and the order they are placed in - each line's
    middle label first, its repeats in `repeats`."""

    layer_id: str
    points: tuple[tuple[float, float], ...]
    extents: tuple[tuple[float, float, float, float], ...]
    first: float
    last: float
    order: tuple[int, ...]
    repeats: tuple[int, ...]


def declutter_noting_stacks(
    layer: ExportLayer,
    default_font_px: float,
    together: list[LabelStaging] | None = None,
) -> tuple[ExportLayer, bool, RepeatedLabels]:
    """`layer` with its `cluster_max_zoom`, `label_min_zoom` and `label_zooms`
    filled in, whether it clusters points of which some share one spot, from the
    positions already read rather than a second pass over them, and what
    repeating its line labels came to.

    Each label shows from the zoom it has room (`stage_labels`), in
    `label_zooms`; a repeat along a line yields to every other label.
    Labels of a clustered layer wait until bubbles stop merging separate
    sites: a count bubble over several places wearing one place's name would
    be wrong. A stack at one spot never splits, and does not hold them back.

    A label limit at or below the layer's own minimum zoom changes nothing on
    the map, so it is left out rather than reported.

    Given `together`, the labels are not staged here but added to it, to be
    staged with the other layers' by `stage_together`: QGIS keeps labels
    apart across layers, not only within one.
    """
    repeated = RepeatedLabels()
    if layer.raster is not None or layer.tiles is not None or not layer.geojson:
        return layer, False, repeated

    clusters: int | None = None
    sites: int | None = None
    stacked = False
    if layer.geometry_kind is GeometryKind.POINT and layer.cluster_allowed:
        positions = _point_positions(layer.geojson)
        if positions is not None:
            symbol = layer.renderer.representative_symbol
            if layer.icon_atlas is not None and symbol is not None and symbol.icon_size:
                radius = symbol.icon_size / 2
            else:
                radius = (symbol.radius if symbol is not None else 0.0) or 4.0
            clusters = cluster_max_zoom(positions, radius)
            if clusters is not None:
                spots = _spots(positions)
                stacked = len(set(spots)) < len(positions)
                if not stacked and spots == positions:
                    # Every point is its own site, at exactly its own position:
                    # the search over the sites is the one just made.
                    sites = clusters
                else:
                    sites = sites_part_zoom(positions, radius)

    labels: int | None = None
    zooms: tuple[float | None, ...] | None = None
    labeling = layer.labeling
    if labeling.enabled and labeling.field_name:
        font_px = labeling.font_size or default_font_px
        collection, repeated = build_label_collection_noting_repeats(
            layer.geojson,
            labeling.field_name,
            capitalization=labeling.capitalization,
            wrap_char=labeling.wrap_char,
            auto_wrap_length=labeling.auto_wrap_length,
            per_part=labeling.per_part,
            plane=labeling.measure_plane,
            repeat=labeling.repeat,
            font_px=font_px,
        )
        if collection is not None:
            low, high = layer.visible_zoom_range or (0.0, LABEL_MAX_ZOOM)
            if sites is not None:
                labels = sites + 1
            if labels is not None and labels <= low:
                labels = None
            features = collection["features"]
            padding = label_box_padding(labeling) or (0.0, 0.0)
            # Each line's middle label first, its repeats after every other
            # label: a repeat never keeps another feature's name off the map.
            order = [i for i in range(len(features)) if i not in repeated.extras]
            points = [
                (
                    float(f["geometry"]["coordinates"][0]),
                    float(f["geometry"]["coordinates"][1]),
                )
                for f in features
            ]
            extents = [
                label_extent(
                    str(f["properties"][LABEL_PROPERTY]),
                    font_px,
                    labeling.bold,
                    padding,
                    labeling.anchor,
                    labeling.baseline,
                )
                for f in features
            ]
            first = max(low, float(labels or 0))
            last = min(high, LABEL_MAX_ZOOM)
            if together is not None:
                together.append(
                    LabelStaging(
                        layer.layer_id,
                        tuple(points),
                        tuple(extents),
                        first,
                        last,
                        tuple(order),
                        tuple(sorted(repeated.extras)),
                    )
                )
            else:
                zooms = _staged_zooms(
                    stage_labels(
                        points,
                        extents,
                        first=first,
                        last=last,
                        order=order + sorted(repeated.extras),
                    ),
                    first,
                )

    if clusters is None and labels is None and zooms is None:
        return layer, stacked, repeated
    return (
        dataclasses.replace(
            layer, cluster_max_zoom=clusters, label_min_zoom=labels, label_zooms=zooms
        ),
        stacked,
        repeated,
    )


def _staged_zooms(
    staged: list[float | None], first: float
) -> tuple[float | None, ...] | None:
    """`staged`, or `None` when every label shows from `first`, wherever the
    layer's labels show: then there is nothing to stage."""
    if all(zoom == first for zoom in staged):
        return None
    return tuple(staged)


def stage_together(
    layers: list[ExportLayer], stagings: Sequence[LabelStaging]
) -> list[ExportLayer]:
    """`layers` (bottom first, as drawn) with `label_zooms` staged across all
    of them at once, so a label on one layer never sits on another layer's.

    As QGIS places them: the top layer's labels first, and every line's
    repeats after every other label on the map.
    """
    if not stagings:
        return layers
    by_id = {staging.layer_id: staging for staging in stagings}
    top_first = [
        by_id[layer.layer_id] for layer in reversed(layers) if layer.layer_id in by_id
    ]
    offsets: dict[str, int] = {}
    points: list[tuple[float, float]] = []
    extents: list[tuple[float, float, float, float]] = []
    firsts: list[float] = []
    lasts: list[float] = []
    for staging in top_first:
        offsets[staging.layer_id] = len(points)
        points += staging.points
        extents += staging.extents
        firsts += [staging.first] * len(staging.points)
        lasts += [staging.last] * len(staging.points)
    order = [offsets[s.layer_id] + i for s in top_first for i in s.order]
    order += [offsets[s.layer_id] + i for s in top_first for i in s.repeats]
    staged = stage_labels(points, extents, order=order, firsts=firsts, lasts=lasts)
    result = []
    for layer in layers:
        own = by_id.get(layer.layer_id)
        if own is not None:
            start = offsets[own.layer_id]
            end = start + len(own.points)
            zooms = _staged_zooms(staged[start:end], own.first)
            if zooms is not None:
                layer = dataclasses.replace(layer, label_zooms=zooms)
        result.append(layer)
    return result
