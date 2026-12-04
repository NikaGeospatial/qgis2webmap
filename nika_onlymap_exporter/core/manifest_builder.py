"""The normalized model to OnlyMap manifest markup.

Pure Python - no PyQGIS, no Qt - so the entire writer is unit-tested in CI. That
is possible only because `export_ir` is pure too; keep it that way.

**Markup, never code.** Every styling decision becomes an *attribute*. qgis2web
generates JavaScript, twice, in two renderer-specific families totalling ~7,500
lines that have measurably diverged. There is no equivalent here because there is
nothing to generate.

**Write the canonical expression shapes.** OnlyMap's legend widget parses
`get-fill-color` and recognises three forms:

* an equality ternary chain -> a category palette, with an "other" row for
  a fallback colour (none for an empty one);
* a `threshold` scale -> discrete class ranges (`< b1`, `b1 - b2`, `>= bN`);
* a `sequential`/`diverging` scale -> a gradient ramp.

Anything else falls back to a single swatch. So QGIS categorized maps to the
ternary chain and QGIS graduated to the threshold scale, and the legend comes out
correct without us building one. Deviating from these shapes silently costs the
legend.

Copyright (C) 2026 NIKA
SPDX-License-Identifier: GPL-2.0-or-later
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Literal

from .export_ir import (
    MEASURE_UNITS,
    CategorySpec,
    Color,
    ElevationSpec,
    ExportLayer,
    ExportProject,
    ExportSettings,
    FilterKind,
    GeometryKind,
    GraduatedClassSpec,
    LayerFilterSpec,
    LiveFeaturesSpec,
    LiveMode,
    OutputMode,
    PopupFieldMode,
    PopupFieldSpec,
    RasterSpec,
    RendererKind,
    RendererSpec,
    SourceKind,
    SymbolSpec,
    TileSpec,
    VectorTileSpec,
    uniform_ground_units,
)
from .label_points import (
    LABEL_PROPERTY,
    RepeatedLabels,
    build_label_collection_noting_repeats,
    collect_character_set,
    label_box_padding,
)
from .zoom_range import ZOOM_CEILING, ZOOM_FLOOR

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .license_policy import CapVerdict

MAX_WEB_ZOOM = 24

# One deck.gl layer class covers points, lines and polygons, including mixed
# geometry in one file. Using a different class per geometry kind would fragment
# the styling attributes for no benefit.
LAYER_CLASS = "GeoJsonLayer"

# Georeferenced rasters. Four runtime classes could plausibly draw pixels and
# only one of them is right here; the schema settles it (`onlymapjs.html-data.
# json`, attribute `type`, and each attribute's own "Valid on:" list):
#
# * **`COGLayer`** takes `src` - a single URL to a Cloud Optimized GeoTIFF -
#   and reads the georeferencing out of the file's own header. Nothing about
#   the placement has to be restated, so there is no way for our idea of the
#   extent and the file's to disagree. It also exposes `min`/`max`
#   (`rescaleMin`/`rescaleMax`) and `nodata` (`nodataOverride`), which is
#   exactly what a QGIS contrast stretch and a source nodata value are.
# * **`BitmapLayer`** takes `image` plus `bounds`. It is a picture pinned to a
#   rectangle: no CRS, no overviews, and the whole thing decoded at once, so a
#   large DEM becomes a browser-sized memory problem. It is also the class that
#   makes the extent restatable, and therefore wrong.
# * **`ImageOverlay`** is `BitmapLayer` plus `georeference`, `focal-length-mm`,
#   `sensor-width-mm` and `metadata` - a photograph projected from a camera
#   pose. That is drone/oblique imagery, not a map-projected raster.
# * **`TerrainLayer`** takes `elevation-data` and an `elevation-decoder`: it
#   turns a raster into a *surface*, not into imagery. QGIS terrain is a
#   separate concern and `ExportSettings.terrain` already covers it.
#
# `TileLayer` is a fifth possibility and needs a pre-cut `{z}/{x}/{y}` pyramid
# on a server, which is the opposite of a self-contained artifact.
#
# Note what COGLayer does NOT offer: no band selection, and no documented set
# of `colormap` names. Neither is guessed at - see `layer_reader`, which
# reports both as untranslated.
RASTER_LAYER_CLASS = "COGLayer"

# Labels are a second layer, not a property of the first: `GeoJsonLayer` cannot
# draw text, so QGIS labelling becomes a companion `TextLayer` fed by computed
# label points. See `label_points.py` for why it carries its own reduced data.
TEXT_LAYER_CLASS = "TextLayer"

# The count bubbles of a clustered layer whose points are coloured by class.
CLUSTER_MIXED_COLOR = Color(r=71, g=85, b=105)

# Bubble radius in pixels, smallest cluster to the whole layer. Narrower than
# the runtime's [12, 36]: its default sizes by share of the largest bubble on
# screen, so zoomed out one bubble swallowed the map.
CLUSTER_RADIUS_PX = (8, 22)


def cluster_radius_expression(layer: ExportLayer) -> str:
    """Bubble size on a log scale of how many points it holds.

    Fixed to the layer's own count rather than to the largest bubble on
    screen, so a bubble of 500 is the same size at every zoom, and one of
    5,000 only a step bigger instead of ten times the area.
    """
    smallest, largest = CLUSTER_RADIUS_PX
    most = max(layer.feature_count, 3)
    return f"scale($count, log, [{smallest}, {largest}], domain=[2, {most}])"


# Fallbacks for a QGIS label whose text format carried no explicit value.
DEFAULT_LABEL_COLOR = Color(r=0, g=0, b=0, a=1.0)
DEFAULT_LABEL_SIZE = 12.0

# How opaque a label's halo box is. Solid would hide the map under every
# label; much less and dark imagery shows through enough to lose the text.
HALO_BOX_ALPHA = 0.8

# The narrowest a line may be drawn, in screen pixels. deck.gl has no separate
# hit width - it picks against the rendered geometry - so this is simultaneously
# the smallest clickable target. Two rather than one: a 1px line at a device
# pixel ratio of 1 is a coin-flip to hit, and the visual difference against a
# QGIS hairline is slight where the usability difference is not.
MIN_LINE_PICK_PIXELS = 2.0

DEFAULT_FILL = Color(r=136, g=136, b=136, a=0.8)
DEFAULT_STROKE = Color(r=51, g=51, b=51, a=1.0)
# What a tile layer draws a feature QGIS does not draw in: its features stay in
# the archive, so they cannot be left out of the data the way read features are.
UNDRAWN = Color(r=0, g=0, b=0, a=0.0)
# The most values the runtime's categorical filter keeps (deck.gl's
# `DataFilterExtension`, one 128-bit mask for a single field).
CATEGORY_FILTER_MAX = 128

# The default, and what keeps an export self-contained: no basemap means no
# network request at all, which is the promise the privacy release gate measures.
#
# It is a choice rather than a rule, because a map of a place with no context
# around it is often unreadable. The alternatives are the presets the runtime
# registers; each streams tiles from a third party, so the file does not grow but
# the export stops working offline. `basemap_note` states that in the fidelity
# report rather than leaving the user to discover it.
BASEMAP = "none"

# Presets the runtime accepts, from `onlymapjs.html-data.json`. The MapTiler
# entries are omitted deliberately: they need an API key the exported file would
# have to carry in plain text, where every recipient can read and spend it.
BASEMAP_PRESETS = (
    "none",
    "osm",
    "positron",
    "dark-matter",
    "voyager",
    "liberty",
    "bright",
)

# Where each preset's tiles come from, for the fidelity note. A user deciding
# whether to accept a network dependency should be told who they are depending on.
BASEMAP_HOSTS = {
    "osm": "openstreetmap.org",
    # positron moved with the vector styles: the pinned runtime resolves it
    # from tiles.openfreemap.org, not carto.com. Verified against 0.6.1 -
    # naming the wrong third party here makes the fidelity report's privacy
    # statement false.
    "positron": "openfreemap.org",
    # Dark Matter and Voyager stay CARTO's, served from its CDN: the pinned
    # runtime loads their styles from basemaps.cartocdn.com, and those load
    # their tiles, sprites and fonts from tiles.basemaps.cartocdn.com.
    # Verified against 0.13.3.
    "dark-matter": "cartocdn.com",
    "voyager": "cartocdn.com",
    "liberty": "openfreemap.org",
    "bright": "openfreemap.org",
}


# Relief presets the runtime registers, from `src/terrain.ts`. Only the keyless
# one: `maptiler-terrain` needs an API key the exported file would carry in plain
# text, which is the same reason the MapTiler basemaps are absent above.
TERRAIN_PRESETS = ("none", "terrarium")

TERRAIN_HOSTS = {"terrarium": "s3.amazonaws.com"}

# Zoom 12 - roughly a 1:2.5 km scale bar in the mid-latitudes - is the
# z14-capped elevation tiles, their draped imagery and the draped symbology
# all still render. There is currently NO schema-valid way to cap the camera
# there: `max-zoom` exists only per-layer (it would hide our layers, not stop
# the camera) and <om-map> has no clamp at all. Until the runtime grows one
# (requested), relief artifacts enforce this through the page hook - see
# `terrain_zoom_clamp` in `packaging/artifact_builder.py`.
TERRAIN_MAX_ZOOM = 12.0

# The raster twin of each basemap preset, draped over the relief surface as
# `terrain-texture`. The runtime replaces the basemap while terrain is on, so
# without this the mountains render as a plain grey shell. liberty and bright
# are deliberately absent: openfreemap serves vector styles only, and there is
# no raster edition to drape.
#
# "Raster twin" stopped being true for three of these on 2026-09-22, and the
# reason is worth recording because it will happen again. CARTO began requiring
# an API key on their raster tiles in late August 2026 and are retiring the
# product; the endpoints still answer 200, but the PNG they return is the real
# map greyed out under an "API KEY REQUIRED" watermark. Nothing in this
# repository changed - v0.1.4 shipped on 2026-08-26 and the tiles went bad days
# later - so relief broke on maps that had already been exported.
#
# A key is not the way out. An export is a self-contained file, so the key would
# ship in plain text in every copy a user ever hands out and could never be
# rotated; that is the same objection that keeps the MapTiler presets out of
# TERRAIN_PRESETS. CARTO's free tier is also explicitly non-commercial, and the
# raster product it covers is the one being retired.
#
# So the three CARTO drapes move to NASA's Global Imagery Browse Services.
# Keyless, and a work of the US government, so commercial use is unrestricted -
# the only free raster source tested that is all three of keyless, licence-clean
# and actually serving. Its ceiling is zoom 12, which is exactly TERRAIN_MAX_ZOOM
# above, so the clamp the camera already has is what makes this viable.
#
# The cost is honest and visible: ASTER is coloured shaded relief, so a relief
# map now carries no roads, borders or labels. Everything tested that *did* have
# them was either licence-restricted (OpenTopoMap and osm.de are non-commercial;
# EOX needs a paid licence) or keyless-but-unsanctioned - Esri's World_Topo_Map
# looks the best of the lot and is served from a legacy endpoint their terms say
# needs an account, which is precisely the shape of the thing that just broke.
#
# `osm` deliberately stays on openstreetmap.org. Its drape is the same provider
# as its basemap, it was never affected by CARTO's change, and moving a working
# preset onto a different provider's imagery would be a fidelity regression.
RASTER_TEXTURE_TEMPLATES = {
    "osm": "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
    # GIBS spells its REST tiles {z}/{y}/{x} - row before column, unlike the XYZ
    # order every other template here uses. The runtime substitutes by name, so
    # the order in the path is free; it is written this way because that is the
    # order GIBS serves, and swapping the two silently returns a tile from the
    # wrong place rather than a 404.
    "positron": (
        "https://gibs.earthdata.nasa.gov/wmts/epsg3857/best"
        "/ASTER_GDEM_Color_Shaded_Relief/default/default"
        "/GoogleMapsCompatible_Level12/{z}/{y}/{x}.jpeg"
    ),
    "dark-matter": (
        "https://gibs.earthdata.nasa.gov/wmts/epsg3857/best"
        "/ASTER_GDEM_Color_Shaded_Relief/default/default"
        "/GoogleMapsCompatible_Level12/{z}/{y}/{x}.jpeg"
    ),
    "voyager": (
        "https://gibs.earthdata.nasa.gov/wmts/epsg3857/best"
        "/ASTER_GDEM_Color_Shaded_Relief/default/default"
        "/GoogleMapsCompatible_Level12/{z}/{y}/{x}.jpeg"
    ),
}

# Who serves those textures - for the fidelity note. Positron's raster twin
# comes from carto.com even though its flat vector style is openfreemap.org,
# so relief genuinely adds a third party the flat map never contacted.
#
# That paragraph still describes the right *shape* of the problem but no longer
# names the right host: as of 2026-09-22 the three CARTO drapes are served by
# NASA GIBS (see RASTER_TEXTURE_TEMPLATES). Positron remains the sharpest case -
# its flat style comes from openfreemap.org and its drape now from
# earthdata.nasa.gov, so relief adds a third party the flat map never contacted,
# and it is a different third party again from the one the flat map uses.
#
# Registrable domain, not the tile host: `BASEMAP_HOSTS` above is read by a
# person in the fidelity report, and "earthdata.nasa.gov" is what tells them who
# they are depending on.
TEXTURE_HOSTS = {
    "osm": "openstreetmap.org",
    "positron": "earthdata.nasa.gov",
    "dark-matter": "earthdata.nasa.gov",
    "voyager": "earthdata.nasa.gov",
}

# The credit a drape's provider asks to be shown, keyed the way the tables above
# are. Only the GIBS presets have an entry, and the asymmetry is real rather
# than an omission: OpenStreetMap's credit is rendered by the runtime's own
# attribution control, because `basemap="osm"` tells it who to name. A drape is
# just a URL we hand the TerrainLayer, so nothing downstream knows whose imagery
# it is - if this file does not say it, the export credits nobody.
#
# NASA's acknowledgement wording, from their media-usage guidance. GIBS imagery
# is a work of the US government and so carries no licence condition to satisfy;
# this is a request, honoured because shipping someone's imagery uncredited in a
# file that gets handed around is not a thing to do on a technicality.
TEXTURE_CREDITS = {
    "positron": ("Imagery courtesy of NASA/GSFC Global Imagery Browse Services (GIBS)"),
    "dark-matter": (
        "Imagery courtesy of NASA/GSFC Global Imagery Browse Services (GIBS)"
    ),
    "voyager": ("Imagery courtesy of NASA/GSFC Global Imagery Browse Services (GIBS)"),
}


def texture_credit(terrain: str, basemap: str) -> str | None:
    """The imagery credit this export owes, or `None`.

    Both halves are required, the same way `should_warn_truncation` needs both:
    the drape is only fetched when relief is on, so a flat map owes nothing
    however its basemap is set.
    """
    if terrain == "none" or terrain not in TERRAIN_PRESETS:
        return None
    return TEXTURE_CREDITS.get(basemap)


# Looking straight down, an extruded map and a flat one are the same picture. So
# when anything stands up - the user's own buildings, or a relief surface - the
# map has to open at an angle or the feature is invisible and reads as broken.
# 45 degrees rather than something steeper: it shows the height clearly while
# still letting the reader see the ground plan they recognise from QGIS.
EXTRUDED_PITCH = 45.0


def terrain_note(terrain: str, basemap: str = "none") -> str | None:
    """What switching relief on costs the recipient.

    Deliberately parallel to `basemap_note`: the cost is the same shape - the
    file does not grow, but every recipient's browser fetches tiles from a third
    party - and a user should not have to learn it twice. Relief names more
    hosts than a flat basemap: the DEM tiles, the imagery draped over them,
    and unpkg.com, which the runtime's terrain-mesh decoder loads its worker
    scripts from (measured, not assumed).
    """
    host = TERRAIN_HOSTS.get(terrain)
    if host is None:
        return None
    texture_host = (
        TEXTURE_HOSTS.get(basemap) if basemap in RASTER_TEXTURE_TEMPLATES else None
    )
    if texture_host is not None:
        sources = f"{host} (elevation), {texture_host} (imagery) and unpkg.com"
    else:
        sources = f"{host} (elevation) and unpkg.com"
    note = (
        f"Terrain streams tiles from {sources} as the map is used. The file "
        "does not get any bigger, but the map needs a connection to show "
        "relief, and it opens tilted so the relief is visible."
    )
    if texture_host is None and basemap != "none":
        note += (
            " This basemap has no raster imagery to drape, so the relief "
            "surface renders plain grey - choose OpenStreetMap, Positron, "
            "Dark Matter or Voyager to see the map on the mountains."
        )
    return note


def settings_network_hosts(settings: ExportSettings) -> tuple[str, ...]:
    """Who the finished map contacts for the basemap or terrain chosen, if any.

    Follows what `build_map_element` actually emits, not what was selected: a
    projected map draws no basemap or terrain, a preset the runtime does not
    know is replaced by none, and while terrain is on the runtime swaps the
    basemap for its raster twin, so a vector basemap is not fetched at all.
    A basemap switcher adds the host of every basemap it offers, since a
    reader can pick any of them. This is the same set of hosts `basemap_note`
    and `terrain_note` name to the author, so the dependency scan and the
    Fidelity report cannot disagree.

    Telemetry is left out on purpose: the runtime's anonymous usage report is
    not something the map needs to draw, so it is no dependency, and the map
    works offline with it blocked. `docs/privacy.md` covers it.
    """
    if settings.map_crs is not None:
        return ()
    if settings.terrain != "none" and settings.terrain in TERRAIN_PRESETS:
        hosts = [TERRAIN_HOSTS[settings.terrain]]
        if settings.basemap in RASTER_TEXTURE_TEMPLATES:
            hosts.append(TEXTURE_HOSTS[settings.basemap])
        hosts.append("unpkg.com")
        return tuple(dict.fromkeys(hosts))
    if settings.basemap in BASEMAP_PRESETS and settings.basemap != BASEMAP:
        offered = switcher_basemaps(settings) or (settings.basemap,)
        return tuple(dict.fromkeys(BASEMAP_HOSTS[preset] for preset in offered))
    return ()


def switcher_basemaps(settings: ExportSettings) -> tuple[str, ...]:
    """The basemaps the map's basemap switcher offers, or `()` for none.

    Only on a map that has a basemap to switch from, is not projected (a
    projected map draws none) and has no relief (which replaces the basemap
    with a draped picture of it, so switching would not show). It offers the
    keyless presets in `BASEMAP_PRESETS` order, the chosen one included, less
    OpenStreetMap in the output types opened from a file, whose readers its
    servers refuse (`OSM_FILE_NOTE`) - unless it is the chosen one, which the
    author was already warned about and the switcher has to be able to show.
    """
    if not settings.basemap_switcher or settings.map_crs is not None:
        return ()
    if settings.basemap not in BASEMAP_PRESETS or settings.basemap == BASEMAP:
        return ()
    if settings.terrain != "none" and settings.terrain in TERRAIN_PRESETS:
        return ()
    return tuple(
        preset
        for preset in BASEMAP_PRESETS
        if preset != BASEMAP
        and (
            preset == settings.basemap
            or not osm_from_file(preset, settings.output_mode)
        )
    )


# The output types a recipient opens straight from disk. OpenStreetMap's tile
# servers refuse those maps: their policy wants a `Referer`, a page opened by
# double-click sends none, and a page cannot set its own `User-Agent` - so the
# tiles come back as "Access blocked", sporadically and more often over time.
# The basemap is kept as chosen and the author is warned, pointed at Liberty:
# OpenFreeMap's style of the same OpenStreetMap data, which serves a page
# opened from a file (measured: the Grand Canyon demo, Standalone HTML, opened
# by double-click). A folder goes on a website, whose pages send a `Referer`.
FILE_OPENED_MODES = frozenset({OutputMode.STANDALONE_HTML, OutputMode.SHARE_ZIP})
OSM_FILE_NOTE = (
    "OpenStreetMap's tile servers refuse maps opened straight from a file, so "
    "recipients who double-click this map may see 'Access blocked' tiles. "
    "Choose Liberty - the same OpenStreetMap data - or another basemap, or "
    "export as a Folder for a website."
)


def osm_from_file(basemap: str, mode: OutputMode) -> bool:
    """Whether this basemap and output type earn `OSM_FILE_NOTE`."""
    return basemap == "osm" and mode in FILE_OPENED_MODES


def basemap_note(basemap: str, offered: Sequence[str] = ()) -> str | None:
    """What choosing this basemap costs the recipient, in plain terms.

    `offered` is what a basemap switcher offers (`switcher_basemaps`), whose
    hosts a reader's browser contacts too when they switch. `None` when there
    is nothing to say, which is the default case.
    """
    if not basemap or basemap == "none":
        return None
    host = BASEMAP_HOSTS.get(basemap, "a third-party tile server")
    others = [
        other
        for other in dict.fromkeys(BASEMAP_HOSTS[preset] for preset in offered)
        if other != host
    ]
    if not offered:
        switch = ""
    elif others:
        switch = (
            " Its basemap switcher lets readers change it, and switching can "
            f"also contact {_or_list(others)}."
        )
    else:
        switch = (
            " Its basemap switcher lets readers change it, to basemaps from "
            "the same server."
        )
    return (
        f"The map loads basemap tiles from {host} every time it is opened. "
        "It will not work offline, and each recipient's browser will contact "
        f"{host} directly.{switch} The exported file itself is no larger."
    )


def _or_list(items: Sequence[str]) -> str:
    """`a`, `a or b`, `a, b or c`."""
    if len(items) <= 1:
        return "".join(items)
    return f"{', '.join(items[:-1])} or {items[-1]}"


def basemap_notes(settings: ExportSettings) -> tuple[str, ...]:
    """The Fidelity report's Basemap rows for `settings`, in order.

    OpenStreetMap from a file earns `OSM_FILE_NOTE` in place of the general
    note; with a switcher the general note follows it, because it is the one
    that names the other servers the switcher can reach.
    """
    offered = switcher_basemaps(settings)
    notes: list[str] = []
    if osm_from_file(settings.basemap, settings.output_mode):
        notes.append(OSM_FILE_NOTE)
        if not offered:
            return tuple(notes)
    note = basemap_note(settings.basemap, offered)
    if note is not None:
        notes.append(note)
    return tuple(notes)


def escape_attr(value: str) -> str:
    """Escape a value for an HTML attribute delimited by double quotes.

    Single quotes are left alone deliberately. `html.escape(quote=True)` turns
    them into `&#x27;`, which is functionally fine - browsers decode entities
    when reading an attribute - but the styling accessors are full of single
    quotes, and `$kind == &#x27;civil&#x27;` is far harder for a person or an AI
    assistant to read and edit than `$kind == 'civil'`. Since the attribute is
    delimited by double quotes, a single quote needs no escaping.
    """
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def json_for_script(data: object) -> str:
    """Serialise JSON safely for embedding inside a `<script>` element.

    `json.dumps` leaves `<` literal, so a feature attribute containing
    `</script>` closes the block early: the map breaks, and anything after the
    attribute becomes live markup. QGIS attributes hold arbitrary text - a
    description field, a scraped note - so this is reachable with ordinary data,
    not just malice.

    Escaping as `\u003c` keeps the JSON valid and decodes back to the original
    string. U+2028 and U+2029 are escaped too: they are valid in JSON strings but
    are line terminators in JavaScript source.
    """
    return script_safe(json.dumps(data, separators=(",", ":"), ensure_ascii=False))


def script_safe(payload: str) -> str:
    """`payload`, compact JSON text, escaped as `json_for_script` escapes it."""
    return (
        payload.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def color_literal(color: Color | None) -> str:
    """A colour as an expression-language literal.

    Quoted hex rather than an RGBA array: it is what the legend parser expects in
    the canonical shapes, and it reads far better in an artifact a person or an
    agent may later edit by hand.
    """
    if color is None:
        return "'#888888'"
    if color.a >= 1.0:
        return f"'#{color.r:02x}{color.g:02x}{color.b:02x}'"
    alpha = max(0, min(255, round(color.a * 255)))
    return f"'#{color.r:02x}{color.g:02x}{color.b:02x}{alpha:02x}'"


def color_hex(color: Color | None) -> str:
    """A colour as a bare `#rrggbb[aa]`, for a plain-valued attribute.

    `color_literal` quotes, because it produces a term for the expression
    language that `get-*` accessors are written in. A scalar attribute is not
    expression-valued, and the runtime hands its raw string to deck.gl untouched:
    quoted, `highlight-color` arrives as the literal 12-character string
    `'#ffffff55'`, deck's `Array.isArray` guard rejects it, and every highlight
    silently renders in deck's default navy. Verified in a browser against
    0.5.12 - bare hex and an RGBA array both resolve, the quoted form does not.
    """
    if color is None:
        return "#888888"
    if color.a >= 1.0:
        return f"#{color.r:02x}{color.g:02x}{color.b:02x}"
    alpha = max(0, min(255, round(color.a * 255)))
    return f"#{color.r:02x}{color.g:02x}{color.b:02x}{alpha:02x}"


def value_literal(value: object) -> str:
    """A category value as an expression-language literal."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    return "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"


# --------------------------------------------------------------------------
# Styling expressions
# --------------------------------------------------------------------------


def fill_expression(renderer: RendererSpec, geometry: GeometryKind) -> str:
    """Build `get-fill-color` in whichever canonical shape the legend understands."""
    if renderer.kind is RendererKind.CATEGORIZED and renderer.categories:
        return _categorized_expression(
            renderer, lambda symbol: _class_color(symbol, geometry), DEFAULT_FILL
        )
    if renderer.kind is RendererKind.GRADUATED and renderer.classes:
        return _graduated_expression(
            renderer, lambda symbol: _class_color(symbol, geometry)
        )

    symbol = renderer.representative_symbol or SymbolSpec()
    fill = symbol.fill_color or (
        symbol.stroke_color if geometry is GeometryKind.LINE else DEFAULT_FILL
    )
    return color_literal(fill)


def _class_color(symbol: SymbolSpec, geometry: GeometryKind) -> Color | None:
    """The colour a class symbol actually draws with.

    A line symbol's colour lives in `stroke_color` and its `fill_color` is
    `None` - the same split the single-symbol path already handles. Reading
    only the fill here exported every categorized or graduated line layer as
    the '#888888' placeholder.
    """
    if geometry is GeometryKind.LINE:
        return symbol.fill_color or symbol.stroke_color
    return symbol.fill_color


def _categorized_chain(
    renderer: RendererSpec, outputs: list[str], fallback: str
) -> str:
    """`$field == 'a' ? out : $field == 'b' ? out : <fallback>`

    `outputs[i]` is what `renderer.categories[i]` yields. There is one equality
    clause per value, so a grouped class repeats its output for each of its
    values. The class QGIS calls "all other values" has no clause: its output is
    the trailing fallback, which is what every unmatched feature gets. `fallback`
    is only used when there is no such class - and then the reader has already
    dropped the features that would reach it.
    """
    field = renderer.field_name or ""
    parts = [
        f"${field} == {value_literal(value)} ? {output}"
        for category, output in zip(renderer.categories, outputs)
        for value in category.explicit_values
    ]
    defaults = [o for c, o in zip(renderer.categories, outputs) if c.is_default]
    return " : ".join([*parts, defaults[0] if defaults else fallback])


def _categorized_expression(
    renderer: RendererSpec,
    class_color: Callable[[SymbolSpec], Color | None],
    fallback: Color,
) -> str:
    """`$field == 'a' ? '#c1' : $field == 'b' ? '#c2' : '#fallback'`

    The trailing fallback is what the runtime's legend lists as its "other"
    row. With an "all other values" class it is that class's colour; without
    one it is the empty `''`, which the legend lists no row for, because
    QGIS has none: no feature reaches it, since the reader drops them and a
    layer it cannot drop them from leaves them out by its filter
    (`undrawn_filter`) or ends in an undrawn class of its own
    (`_tile_renderer`). `fallback` is for a renderer whose unmatched features
    are drawn.
    """
    outputs = [color_literal(class_color(c.symbol)) for c in renderer.categories]
    if renderer.unmatched_hidden and not any(c.is_default for c in renderer.categories):
        return _categorized_chain(renderer, outputs, NO_OTHER)
    return _categorized_chain(renderer, outputs, color_literal(fallback))


# The fallback of a categorized layer whose unmatched features are not drawn:
# an empty colour, for which the runtime's legend adds no "other" row.
NO_OTHER = "''"


def _graduated_chain(renderer: RendererSpec, outputs: list[str]) -> str:
    """The expression picking `outputs[i]` for a value in `renderer.classes[i]`.

    QGIS tests the ranges in order, each as `lower <= value <= upper`, and the
    first to match wins. For ranges that ascend without overlapping that is a
    d3 threshold scale, whose breaks fall just above each upper bound so that a
    value equal to it stays in the lower class. Anything else is spelled out as
    the ordered tests QGIS runs. Values QGIS leaves undrawn (NULL, in a gap or
    outside every range) are dropped by the reader, so the scale never colours
    them.
    """
    field = renderer.field_name or ""
    classes = renderer.classes
    ascending = all(c.lower <= c.upper for c in classes) and all(
        later.lower >= earlier.upper for earlier, later in zip(classes, classes[1:])
    )
    if ascending:
        breaks = [math.nextafter(c.upper, math.inf) for c in classes[:-1]]
        outputs_literal = "[" + ", ".join(outputs) + "]"
        domain_literal = "[" + ", ".join(_data_number(b) for b in breaks) + "]"
        return f"scale(${field}, threshold, {outputs_literal}, domain={domain_literal})"

    parts = [
        f"${field} >= {_data_number(c.lower)} && ${field} <= {_data_number(c.upper)} "
        f"? {output}"
        for c, output in zip(classes[:-1], outputs)
    ]
    return " : ".join([*parts, outputs[-1]])


def _graduated_expression(
    renderer: RendererSpec,
    class_color: Callable[[SymbolSpec], Color | None],
) -> str:
    """`scale($field, threshold, [colours], domain=[breaks])`

    A threshold scale keeps QGIS's exact class breaks. A `sequential` scale would
    interpolate between the endpoint colours instead, producing a smooth ramp
    where QGIS drew discrete classes - a map that looks different from the one
    the author designed.

    A d3 threshold scale takes N colours and N-1 interior breaks, so the breaks
    are the upper bound of every class except the last.
    """
    return _graduated_chain(
        renderer, [color_literal(class_color(c.symbol)) for c in renderer.classes]
    )


def _number(value: float) -> str:
    """Render a number without a pointless trailing `.0`."""
    if value == int(value):
        return str(int(value))
    # Six decimals would round a ground size in deck.gl's `common` units (a
    # 10 m width is 0.000128 of them) to three digits.
    if 0 < abs(value) < 0.001:
        return repr(float(f"{value:.6g}"))
    return repr(round(value, 6))


def _data_number(value: float) -> str:
    """A data value or class break that parses back to exactly `value`.

    `_number` rounds to six decimals, which is fine for a size or a zoom but turns
    a threshold of 1e-7 into 0. A float's `repr` is the shortest text that
    round-trips; the `+` of a large exponent is dropped because the runtime's
    legend pattern does not take it.
    """
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    return repr(value).replace("e+", "e")


def _zoom_range_attribute(layer: ExportLayer) -> tuple[str, str] | None:
    """`visible-zoom-range` for a layer that has one, else nothing.

    Written as a JSON array because that is what the runtime parses: anything
    it cannot read as two finite numbers with `min < max` is ignored with a
    console warning and the layer shows at every zoom.
    """
    if layer.visible_zoom_range is None:
        return None
    low, high = layer.visible_zoom_range
    return ("visible-zoom-range", f"[{_number(low)}, {_number(high)}]")


def labels_never_fit(layer: ExportLayer) -> bool:
    """Whether none of a layer's labels has room before the last zoom it shows at.

    Drawn anyway they would pile up across the whole range - what waiting for
    `label_min_zoom` and `label_zooms` is there to prevent - so they are left
    out instead.
    """
    if layer.label_zooms is not None and all(
        zoom is None for zoom in layer.label_zooms
    ):
        return True
    if layer.label_min_zoom is None:
        return False
    high = layer.visible_zoom_range[1] if layer.visible_zoom_range else ZOOM_CEILING
    return layer.label_min_zoom >= high


def _label_zoom_range_attribute(layer: ExportLayer) -> tuple[str, str] | None:
    """The layer's zoom range, starting no earlier than its labels have room.

    Labels follow their layer's range, so a label can never outlive the
    geometry it names, and wait for `label_min_zoom` on top of that.
    """
    if layer.label_min_zoom is None:
        return _zoom_range_attribute(layer)
    low, high = layer.visible_zoom_range or (ZOOM_FLOOR, ZOOM_CEILING)
    low = max(low, float(layer.label_min_zoom))
    if low >= high:
        # Never reached: `declutter_layer` drops a limit at or past the floor,
        # and `build_label_element` leaves out labels that fit only past the
        # ceiling.
        return _zoom_range_attribute(layer)
    return ("visible-zoom-range", f"[{_number(low)}, {_number(high)}]")


# The label point property the label layer's `min-zoom-field` reads.
MIN_ZOOM_PROPERTY = "minzoom"

# The label point property that makes a label one the search widget lists
# (`templates/search-widget.html`): the bounds of the feature it labels, as
# [west, south, east, north]. One label point per feature carries it.
SEARCH_EXTENT_PROPERTY = "extent"
# Where the search centres a line it lists: the point halfway along it, which
# a line labelled again and again along its length may have no label on.
SEARCH_CENTRE_PROPERTY = "at"


def _extent(geometry: dict[str, Any] | None) -> list[float] | None:
    """A GeoJSON geometry's bounds as [west, south, east, north]."""
    if not geometry:
        return None
    xs: list[float] = []
    ys: list[float] = []

    def walk(node: Any) -> None:
        if isinstance(node, (list, tuple)) and node:
            if isinstance(node[0], (int, float)):
                xs.append(float(node[0]))
                ys.append(float(node[1]))
            else:
                for child in node:
                    walk(child)

    if geometry.get("type") == "GeometryCollection":
        for part in geometry.get("geometries") or ():
            walk((part or {}).get("coordinates"))
    else:
        walk(geometry.get("coordinates"))
    if not xs:
        return None
    return [round(min(xs), 7), round(min(ys), 7), round(max(xs), 7), round(max(ys), 7)]


def _middle(geometry: dict[str, Any] | None) -> list[float] | None:
    """The point halfway along a line (all its parts in turn), or `None` for
    anything else."""
    if not geometry or geometry.get("type") not in ("LineString", "MultiLineString"):
        return None
    coordinates = geometry.get("coordinates") or []
    parts = [coordinates] if geometry["type"] == "LineString" else coordinates
    segments = [
        ((float(a[0]), float(a[1])), (float(b[0]), float(b[1])))
        for part in parts
        for a, b in zip(part, part[1:])
    ]
    lengths = [math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in segments]
    remaining = sum(lengths) / 2
    for ((ax, ay), (bx, by)), length in zip(segments, lengths):
        if length and remaining <= length:
            share = remaining / length
            return [ax + (bx - ax) * share, ay + (by - ay) * share]
        remaining -= length
    return None


def _searchable(
    collection: dict[str, Any],
    repeats: RepeatedLabels,
    geojson: dict[str, Any] | None,
    zooms: tuple[float | None, ...] | None,
) -> dict[str, Any]:
    """`collection` with the bounds of each labelled feature on one of its
    label points, which the search lists it by.

    That point is the one a reader sees soonest - the one nearest the middle
    of a line labelled along its length, then the one with the lowest zoom -
    and never one left out for want of room: a feature whose every label is
    left out is not listed, as its name is nowhere on the map. A line's also
    carries the point halfway along it, which the search centres on.
    """
    features = collection["features"]
    sources = (geojson or {}).get("features") or []
    if len(repeats.owners) != len(features):
        raise ValueError(
            f"{len(repeats.owners)} label owners for {len(features)} label points"
        )
    chosen: dict[int, int] = {}
    for index, owner in enumerate(repeats.owners):
        zoom = zooms[index] if zooms is not None else 0.0
        if zoom is None:
            continue
        key = (index in repeats.extras, zoom, index)
        best = chosen.get(owner)
        if best is None:
            chosen[owner] = index
            continue
        best_zoom = zooms[best] if zooms is not None else 0.0
        if key < (best in repeats.extras, best_zoom, best):
            chosen[owner] = index
    marked = list(features)
    for owner, index in chosen.items():
        geometry = sources[owner].get("geometry") if owner < len(sources) else None
        extent = _extent(geometry)
        if extent is None:
            continue
        feature = marked[index]
        properties = {**feature["properties"], SEARCH_EXTENT_PROPERTY: extent}
        middle = _middle(geometry)
        if middle is not None:
            properties[SEARCH_CENTRE_PROPERTY] = middle
        marked[index] = {**feature, "properties": properties}
    return {**collection, "features": marked}


def _staged(
    collection: dict[str, Any], zooms: tuple[float | None, ...]
) -> dict[str, Any]:
    """`collection` with each label's zoom in `MIN_ZOOM_PROPERTY`, and the
    labels that never have room left out.

    `zooms` was worked out from the same label points (`core.declutter`), so
    a count that differs means the two were built differently - an error,
    not something to paper over by guessing which zoom is whose.
    """
    features = collection["features"]
    if len(features) != len(zooms):
        raise ValueError(f"{len(zooms)} label zooms for {len(features)} label points")
    return {
        **collection,
        "features": [
            {
                **feature,
                "properties": {**feature["properties"], MIN_ZOOM_PROPERTY: zoom},
            }
            for feature, zoom in zip(features, zooms)
            if zoom is not None
        ],
    }


def _class_symbols(renderer: RendererSpec) -> list[SymbolSpec]:
    """The per-class symbols, in the order their expression must list them."""
    if renderer.kind is RendererKind.CATEGORIZED:
        return [category.symbol for category in renderer.categories]
    if renderer.kind is RendererKind.GRADUATED:
        return [klass.symbol for klass in renderer.classes]
    return []


def _ground_view(
    renderer: RendererSpec, pixel_field: str, ground_field: str
) -> tuple[RendererSpec, str]:
    """`renderer` with `pixel_field` swapped for its ground size, and the unit.

    When every class has `ground_field` in one deck.gl unit the sizes are the
    ground values and the unit is that one; otherwise the renderer comes back
    unchanged, in `pixels`. Swapping the field lets the per-class expression
    builders below run on either without knowing the difference.
    """
    symbols = _class_symbols(renderer) or [
        s for s in (renderer.representative_symbol,) if s is not None
    ]
    units = uniform_ground_units(symbols, ground_field, pixel_field)
    if units is None:
        return renderer, "pixels"

    def grounded(symbol: SymbolSpec) -> SymbolSpec:
        size = getattr(symbol, ground_field)
        changes: dict[str, Any] = {pixel_field: 0.0 if size is None else size.value}
        return replace(symbol, **changes)

    return (
        replace(
            renderer,
            symbol=grounded(renderer.symbol) if renderer.symbol else None,
            categories=tuple(
                replace(c, symbol=grounded(c.symbol)) for c in renderer.categories
            ),
            classes=tuple(
                replace(c, symbol=grounded(c.symbol)) for c in renderer.classes
            ),
        ),
        units,
    )


def numeric_expression(
    renderer: RendererSpec,
    attribute: str,
    fallback: float | None = None,
) -> str | None:
    """A per-class numeric accessor (`radius`, `stroke_width`), or `None`.

    Mirrors the colour expressions exactly - a ternary chain for categorized, a
    threshold scale for graduated - because sizes classify the same way colours
    do, and QGIS's class breaks must survive both.

    A **threshold** scale rather than `sqrt`/`log`/`pow`: a QGIS graduated
    renderer assigns each class one discrete size, so interpolating between them
    would draw sizes the author never chose. The continuous scales belong to
    QGIS's data-defined size *assistant*, which is a different feature and needs
    the data-defined override reader we do not have yet.

    Returns `None` when every class agrees, or when any class is missing the
    value: one constant is cheaper, reads better in the artifact, and an
    expression evaluating to the same number for every feature is pure noise.
    """
    symbols = _class_symbols(renderer)
    if len(symbols) < 2:
        return None

    values = [getattr(symbol, attribute, None) for symbol in symbols]
    if any(value is None for value in values):
        return None
    numbers = [float(value) for value in values if value is not None]
    if len(set(numbers)) < 2:
        return None

    if renderer.kind is RendererKind.CATEGORIZED:
        default = fallback if fallback is not None else numbers[-1]
        return _categorized_chain(
            renderer, [_number(n) for n in numbers], _number(default)
        )

    return _graduated_chain(renderer, [_number(n) for n in numbers])


def icon_expression(renderer: RendererSpec) -> str | None:
    """`get-icon`: which cell of the sprite sheet each feature draws.

    The same three canonical shapes the colour expressions use - a literal for a
    single symbol, an equality ternary chain for categorized, a `threshold`
    scale for graduated - so the accessor reads the same way whether it carries
    a colour or an icon name, and so a reader editing the artifact by hand meets
    one pattern rather than three.

    `None` when any class is missing its icon, which means the atlas was not
    built and the caller must emit nothing.
    """
    symbols = _class_symbols(renderer) or (
        [renderer.symbol] if renderer.symbol is not None else []
    )
    names = [symbol.icon_name for symbol in symbols if symbol is not None]
    if not names or any(name is None for name in names):
        return None

    if renderer.kind is RendererKind.CATEGORIZED:
        # The trailing fallback is the first class's icon rather than a blank:
        # deck.gl draws nothing at all for an icon name it cannot resolve, so a
        # feature outside every class would silently vanish from the map.
        return _categorized_chain(
            renderer,
            [value_literal(name) for name in names],
            value_literal(names[0]),
        )

    if renderer.kind is RendererKind.GRADUATED:
        return _graduated_chain(renderer, [value_literal(name) for name in names])

    return value_literal(names[0])


def elevation_expression(elevation: ElevationSpec) -> str | None:
    """`get-elevation` for a raised layer, or `None` if it is not raised.

    Metres straight through, with no `MM_TO_PIXELS` in sight: a QGIS extrusion
    height is a real-world distance, unlike a symbol size, and deck.gl's
    `getElevation` is metres too.
    """
    if not elevation.is_set:
        return None
    if elevation.height_field:
        return f"${elevation.height_field}"
    return _number(elevation.height or 0.0)


def line_color_expression(renderer: RendererSpec, geometry: GeometryKind) -> str:
    if geometry is GeometryKind.LINE:
        return fill_expression(renderer, geometry)

    # Markers and fills whose classes differ in STROKE colour need the same
    # per-class expression the fill gets. Emitting only the representative
    # symbol's stroke - which this did until 0.1.3 - drew every class's
    # outline in the first class's colour: a categorized layer of white
    # station dots ringed in each line's colour came out ringed all-red.
    if renderer.kind is RendererKind.CATEGORIZED and renderer.categories:
        strokes = {c.symbol.stroke_color for c in renderer.categories}
        if len(strokes) > 1:
            return _categorized_expression(
                renderer,
                lambda symbol: symbol.stroke_color or DEFAULT_STROKE,
                DEFAULT_STROKE,
            )
    if renderer.kind is RendererKind.GRADUATED and renderer.classes:
        strokes = {c.symbol.stroke_color for c in renderer.classes}
        if len(strokes) > 1:
            return _graduated_expression(
                renderer, lambda symbol: symbol.stroke_color or DEFAULT_STROKE
            )

    symbol = renderer.representative_symbol or SymbolSpec()
    return color_literal(symbol.stroke_color or DEFAULT_STROKE)


# --------------------------------------------------------------------------
# Element construction
# --------------------------------------------------------------------------


def _attrs_to_string(attributes: list[tuple[str, str | None]], indent: str) -> str:
    rendered = [
        f'{indent}{name}="{escape_attr(value)}"'
        for name, value in attributes
        if value is not None
    ]
    return "\n".join(rendered)


# White at a third opacity. Deliberately translucent and deliberately *ours*:
# qgis2web reuses `mapSettings.selectionColor()` - the QGIS editing-selection
# colour, opaque yellow by default - as a web hover cue, which fills the map and
# hides everything under it (evaluation 5.7). Overridable on the Appearance tab,
# which qgis2web has never offered: its only workaround is Project Properties.
# Bare, not quoted: `highlight-color` is a plain attribute, not an expression.
# See `color_hex` for what quoting it cost.
DEFAULT_HIGHLIGHT = "#ffffff55"


def dash_attribute(symbol: SymbolSpec) -> str | None:
    """A `dash="[on, off]"` value for a dashed line, or `None` for a solid one.

    Two conversions happen here rather than in the reader, because both are
    facts about this renderer rather than about QGIS:

    * **Units.** The model carries the pattern in pixels; deck.gl's
      `dashArray` is in *line-width units*, so a 2px line dashed 8px-on becomes
      `4`. Emitting pixels would make every dash scale wrongly with width - and
      silently, since both are plain numbers.
    * **Length.** deck.gl takes exactly one on/off pair. QGIS dash-dot patterns
      have four or six entries, so anything longer is cut to its first pair,
      which keeps the line dashed at the right rhythm and loses the dots.

    Returns `None` rather than a solid-looking pattern when the numbers cannot
    produce a visible dash: the runtime rejects a zero dash length outright.
    """
    if not symbol.stroke_dash or symbol.stroke_width <= 0:
        return None

    units = [value / symbol.stroke_width for value in symbol.stroke_dash[:2]]
    if len(units) < 2 or units[0] <= 0:
        return None

    on, off = round(units[0], 3), round(max(units[1], 0.0), 3)
    return f"[{_number(on)}, {_number(off)}]"


def build_raster_layer_element(
    layer: ExportLayer, raster: RasterSpec, indent: str = "    "
) -> str:
    """One `<om-layer type="COGLayer">`.

    See `RASTER_LAYER_CLASS` for why that class and not one of the other four
    the runtime offers.

    Unlike a vector layer this element has **no child** at all: a COG is
    referenced by `src`, not fed a JSON payload, so the pixels reach the
    artifact through packaging (a `data:` URI for a standalone file) and this
    function only has to name them. That is also why `src` falls back to the
    layer's own path - a manifest built before packaging has resolved the
    reference should point somewhere obviously wrong rather than nowhere.

    Only the attributes the schema marks valid on `COGLayer` are emitted:
    `src`, `bands`, `min`, `max`, `nodata`, plus the universal `id`, `type`,
    `label`, `opacity` and `visible`. In particular there is no `color`
    shorthand - a raster has no single colour to put in a legend swatch - and
    no `pickable`, because a raster has no attributes to show in a popup.

    **`colormap` is deliberately never emitted.** It was, briefly, and it never
    fired: the runtime takes a colormap from a fixed vocabulary of fourteen
    names, and QGIS does not record which named ramp a user picked - choosing
    "Viridis" copies its stops into an anonymous gradient. Single-band colour
    now reaches the map baked into the pixels instead, and a colormap on top of
    already-coloured pixels would recolour them. See `RasterSpec.style_qml`.

    A baked raster also emits no `min`/`max`: a stretch is a statement about
    measured values, and after baking the bands are red, green, blue and alpha.
    Applying the elevation range of a DEM to its own colour channels would
    restretch the picture into something nobody chose.

    `raster` is passed alongside the layer rather than read off it, so this
    element cannot be built for a layer that has none: the signature states
    what the dispatcher in `build_layer_element` already guarantees.
    """
    inner = indent + "  "

    attributes: list[tuple[str, str | None]] = [
        ("id", layer.layer_id),
        ("type", RASTER_LAYER_CLASS),
        ("label", layer.name),
        ("src", raster.reference),
    ]

    # Baked pixels are red, green, blue and alpha, whatever the source held.
    # Everything below describes the SOURCE's bands and its measured range, so
    # none of it survives the bake - and each attribute would actively break the
    # picture rather than merely be ignored.
    baked = raster.style_qml is not None

    # Band selection, 1-based as GDAL and `COGLayer` both count. Only ever an
    # RGB composite: a single-band raster is baked instead, so it has no band
    # to select by the time the runtime sees it.
    if raster.bands and not baked:
        attributes.append(
            (
                "bands",
                str(raster.bands[0])
                if len(raster.bands) == 1
                else "[" + ",".join(str(band) for band in raster.bands) + "]",
            )
        )

    # deck.gl's rescaleMin/rescaleMax, carrying whatever contrast stretch the
    # QGIS renderer was showing. Emitted as a pair or not at all: supplying one
    # end leaves the other at a default unrelated to this raster's range, which
    # would restretch the image to something the author never saw.
    low, high = raster.rescale_min, raster.rescale_max
    if low is not None and high is not None and not baked:
        attributes.append(("min", _number(low)))
        attributes.append(("max", _number(high)))

    # nodataOverride. The COG usually declares its own nodata and the runtime
    # honours it; this restates the value QGIS was masking with, which matters
    # when the file's header lost it in translation.
    #
    # Dropped for a baked raster, and this one is not merely redundant: QGIS
    # renders its nodata pixels transparent, so the bake carries the mask in
    # the alpha channel already. Restating a source value here - -9999 on a
    # DEM, say - would tell the runtime to treat the colour -9999 as nodata,
    # which matches nothing in an RGBA file.
    if raster.nodata is not None and not baked:
        attributes.append(("nodata", _number(raster.nodata)))

    # Same two attributes, in the same order and with the same meaning, as the
    # vector path below - layer opacity and the QGIS tree's checkbox are
    # universal in the schema rather than per-class.
    if layer.opacity < 1.0:
        attributes.append(("opacity", _number(layer.opacity)))

    if not layer.visible:
        attributes.append(("visible", "false"))

    # Scale visibility, the same attribute as on vectors - see the note in
    # `build_layer_element`.
    zoom_range = _zoom_range_attribute(layer)
    if zoom_range is not None:
        attributes.append(zoom_range)

    return "\n".join(
        [
            f"{indent}<om-layer",
            _attrs_to_string(attributes, inner),
            f"{indent}></om-layer>",
        ]
    )


def build_tile_layer_element(
    layer: ExportLayer, tiles: TileSpec, indent: str = "    "
) -> str:
    """One `<om-layer type="TileLayer">` on a live XYZ, WMS or WMTS template.

    The runtime draws image tiles from a `{z}/{x}/{y}` `data` template itself
    (or a WMS's `{bbox-epsg-3857}` one),
    so the element is all attributes: where to ask, between which zooms, and
    the universal opacity, visibility and zoom range - and for a national
    WMTS grid, a WMS-T or a WMS that answers clicks, `_tile_service_attributes`.
    """
    inner = indent + "  "
    attributes: list[tuple[str, str | None]] = [
        ("id", layer.layer_id),
        ("type", "TileLayer"),
        ("label", layer.name),
        ("data", tiles.url),
        ("min-zoom", str(tiles.min_zoom)),
        ("max-zoom", str(tiles.max_zoom)),
    ]
    if tiles.tile_size is not None:
        attributes.append(("tile-size", str(tiles.tile_size)))
    elif tiles.tile_matrix_set is None:
        # An XYZ layer: drawn by the runtime's own default (512) instead, its
        # 256-pixel tiles came a zoom level too coarse, at half resolution.
        attributes.append(("tile-size", str(XYZ_TILE_SIZE)))
    attributes.extend(_tile_service_attributes(tiles))
    if layer.opacity < 1.0:
        attributes.append(("opacity", _number(layer.opacity)))
    if not layer.visible:
        attributes.append(("visible", "false"))
    zoom_range = _zoom_range_attribute(layer)
    if zoom_range is not None:
        attributes.append(zoom_range)
    return "\n".join(
        [
            f"{indent}<om-layer",
            _attrs_to_string(attributes, inner),
            f"{indent}></om-layer>",
        ]
    )


def _tile_service_attributes(tiles: TileSpec) -> list[tuple[str, str | None]]:
    """What a national WMTS grid, a WMS-T or a WMS that answers clicks adds
    to its tile layer: the grid its `{TileMatrix}` template addresses, the
    `{time}` the map opens at, and the GetFeatureInfo a click sends, which
    the page's click script fills (`templates/feature-info.html`). Nothing
    for any other tile layer, whose element stays as it was."""
    attributes: list[tuple[str, str | None]] = []
    if tiles.tile_matrix_set is not None:
        attributes.append(("tile-matrix-set", tiles.tile_matrix_set))
    if tiles.times is not None and tiles.time is not None:
        attributes.append(("time", tiles.time))
    if tiles.feature_info is not None:
        attributes.append((FEATURE_INFO_ATTRIBUTE, tiles.feature_info))
    return attributes


# The size of the tiles QGIS draws an XYZ layer from. A source QGIS is told
# serves high resolution tiles (`tilePixelRatio=2`) gives 512-pixel tiles of
# the same ground, which QGIS draws at 192 dpi: 256 pixels of the map still.
XYZ_TILE_SIZE = 256


# The attribute a WMS layer that answers clicks carries its GetFeatureInfo
# template in. The runtime reads no `data-` attribute; the page's click
# script reads this one.
FEATURE_INFO_ATTRIBUTE = "data-q2w-feature-info"


# The runtime's vector tile layer, for a PMTiles archive and for a vector tile
# service drawn in its publisher's style.
VECTOR_TILE_LAYER_CLASS = "MVTLayer"


def build_vector_tile_layer_element(
    layer: ExportLayer,
    tiles: VectorTileSpec,
    indent: str = "    ",
    highlight_color: Color | None = None,
) -> str:
    """One `<om-layer type="MVTLayer">` on a PMTiles archive or a tile service.

    The runtime reads the tiles itself, so the element is all attributes. A
    service is drawn by its publisher's style (`vector-style`); an archive by
    the layer's QGIS renderer, with the colours, widths and sizes a vector
    layer gets, from its own layer of the archive alone (`load-options`
    selects it: QGIS opens each layer of an archive as a layer of its own).
    The archive's zoom range is the runtime's to read; a service's is the
    one QGIS keeps for it.
    """
    inner = indent + "  "
    attributes: list[tuple[str, str | None]] = [
        ("id", layer.layer_id),
        ("type", VECTOR_TILE_LAYER_CLASS),
        ("label", layer.name),
        ("data", tiles.url),
    ]
    if tiles.source_layer:
        attributes.append(
            (
                "load-options",
                json.dumps({"mvt": {"layers": [tiles.source_layer]}}),
            )
        )
    if not tiles.is_archive and tiles.min_zoom is not None:
        attributes.append(("min-zoom", str(tiles.min_zoom)))
    if not tiles.is_archive and tiles.max_zoom is not None:
        attributes.append(("max-zoom", str(tiles.max_zoom)))
    if tiles.style_url:
        attributes.append(("vector-style", tiles.style_url))
        if tiles.style_source:
            attributes.append(("vector-style-source", tiles.style_source))
    else:
        attributes.extend(_vector_tile_symbology(layer))
    if layer.opacity < 1.0:
        attributes.append(("opacity", _number(layer.opacity)))
    if not layer.visible:
        attributes.append(("visible", "false"))
    zoom_range = _zoom_range_attribute(layer)
    if zoom_range is not None:
        attributes.append(zoom_range)
    if layer.popup.enabled and layer.popup.visible_fields:
        attributes.append(("pickable", "true"))
        attributes.append(("auto-highlight", "true"))
        attributes.append(
            (
                "highlight-color",
                DEFAULT_HIGHLIGHT
                if highlight_color is None
                else color_hex(highlight_color),
            )
        )
    return "\n".join(
        [
            f"{indent}<om-layer",
            _attrs_to_string(attributes, inner),
            f"{indent}></om-layer>",
        ]
    )


def undrawn_filter(renderer: RendererSpec) -> list[tuple[str, str]]:
    """The runtime's filter leaving out the features QGIS does not draw from
    a layer the map does not get to drop them from - one drawn from a tile
    archive or loaded live - which no colour can do alone: an undrawn
    feature would still answer a click and light up under the pointer.

    A categorized layer without an "all other values" class keeps its classes'
    values, so switched-off classes and values no class claims go; a graduated
    one keeps the span from its lowest drawn range to its highest, so values
    outside every range, in switched-off ranges at either end, and in a tile
    NULL (which leaves the field out) go. Nothing for the rest
    (`undrawn_left`).
    """
    field = renderer.field_name
    if not field or renderer.field_generated:
        return []
    if renderer.kind is RendererKind.CATEGORIZED and renderer.unmatched_hidden:
        values = [v for c in renderer.categories for v in c.explicit_values]
        if 0 < len(values) <= CATEGORY_FILTER_MAX:
            return [
                ("filter-category", field),
                ("filter-categories", json.dumps(values, ensure_ascii=False)),
            ]
    if renderer.kind is RendererKind.GRADUATED and renderer.classes:
        low = min(c.lower for c in renderer.classes)
        high = max(c.upper for c in renderer.classes)
        # QGIS tests the ranges in order: one switched off ahead of the
        # lowest drawn range, ending where it starts, claims that value.
        for value_range in renderer.value_ranges:
            if value_range.drawn and value_range.lower == low:
                break
            if not value_range.drawn and value_range.lower <= low <= value_range.upper:
                low = _float32_above(low)
                break
        span = [low, high]
        return [("filter-field", field), ("filter-range", json.dumps(span))]
    return []


def _float32_above(value: float) -> float:
    """The next number above `value` that the GPU, comparing in 32 bits, tells
    apart from it."""
    import struct

    (bits,) = struct.unpack("<i", struct.pack("<f", value))
    if value == 0:
        bits = 1
    else:
        bits += 1 if value > 0 else -1
    (above,) = struct.unpack("<f", struct.pack("<i", bits))
    return float(above) if above > value else _float32_above(above)


def undrawn_left(
    renderer: RendererSpec,
) -> Literal["clickable", "neighbour colour"] | None:
    """What a tile layer's map still finds that QGIS does not draw, beyond
    `undrawn_filter`'s reach, or `None` when it finds nothing of the sort.

    Switched-off classes of a layer with an "all other values" class, values
    no class claims past the filter's limit, and a graduated layer's values
    in a range switched off between drawn ones or between two ranges, are
    drawn invisible (`_tile_renderer`) and answer a click. Ranges that
    overlap are tested in QGIS's order, so there such values are drawn in
    the colour of the range that claims them next.
    """
    if renderer.field_generated:
        return None
    if renderer.kind is RendererKind.CATEGORIZED:
        hidden = bool(renderer.hidden_values or renderer.unmatched_hidden)
        return "clickable" if hidden and not undrawn_filter(renderer) else None
    if renderer.kind is RendererKind.GRADUATED and renderer.classes:
        if not _inner_gaps(renderer.classes):
            return None
        return "clickable" if _ascending(renderer.classes) else "neighbour colour"
    return None


def _ascending(classes: Sequence[GraduatedClassSpec]) -> bool:
    """Whether graduated ranges ascend without overlapping, in QGIS order:
    the ranges a threshold scale draws (`_graduated_chain`)."""
    return all(c.lower <= c.upper for c in classes) and all(
        later.lower >= earlier.upper for earlier, later in zip(classes, classes[1:])
    )


def _inner_gaps(classes: Sequence[GraduatedClassSpec]) -> list[tuple[float, float]]:
    """The spans between drawn ranges that no drawn range claims: a range
    switched off, or a gap between two."""
    ordered = sorted(classes, key=lambda c: c.lower)
    return [
        (earlier.upper, later.lower)
        for earlier, later in zip(ordered, ordered[1:])
        if later.lower > earlier.upper
    ]


def _tile_renderer(renderer: RendererSpec) -> RendererSpec:
    """`renderer` with the classes QGIS does not draw made undrawn.

    A switched-off class's values get a clause of their own, ahead of an "all
    other values" class that would otherwise colour them, and with no such
    class the trailing colour, which every value no class claims gets, is
    undrawn rather than the grey that read features never reach. A graduated
    layer's span between two drawn ranges (a range switched off, or a gap)
    becomes an undrawn class of its own, rather than a threshold scale's
    colour of the range above it.
    """
    undrawn = SymbolSpec(fill_color=UNDRAWN, stroke_color=UNDRAWN)
    if renderer.kind is RendererKind.GRADUATED and renderer.classes:
        if not _ascending(renderer.classes) or not _inner_gaps(renderer.classes):
            return renderer
        switched_off = {
            (r.lower, r.upper) for r in renderer.value_ranges if not r.drawn
        }
        classes: list[GraduatedClassSpec] = [renderer.classes[0]]
        for later in renderer.classes[1:]:
            low = classes[-1].upper
            if later.lower > low:
                # A value on the boundary is the next range's, unless a
                # switched-off range ending there claims it first, as QGIS
                # tests the ranges in order.
                claimed = any(high == later.lower for _, high in switched_off)
                high = (
                    later.lower if claimed else math.nextafter(later.lower, -math.inf)
                )
                classes.append(GraduatedClassSpec(low, high, "", undrawn))
            classes.append(later)
        return replace(renderer, classes=tuple(classes))
    if renderer.kind is not RendererKind.CATEGORIZED or not renderer.categories:
        return renderer
    extra = [
        CategorySpec(value=value, label="", symbol=undrawn)
        for value in renderer.hidden_values
        if value is not None and not renderer.unmatched_hidden
    ]
    if renderer.unmatched_hidden and not undrawn_filter(renderer):
        # Past the filter's reach, so drawn, and invisible.
        extra.append(
            CategorySpec(value=None, label="", symbol=undrawn, is_default=True)
        )
    if not extra:
        return renderer
    return replace(renderer, categories=(*renderer.categories, *extra))


def _vector_tile_symbology(layer: ExportLayer) -> list[tuple[str, str | None]]:
    """The QGIS renderer of a layer drawn from tiles: its colours, line widths
    and point sizes, as `build_layer_element` writes them for features, and
    what leaves out the features QGIS does not draw (`undrawn_filter`)."""
    renderer = layer.renderer
    symbol = renderer.representative_symbol or SymbolSpec()
    drawn = _tile_renderer(renderer)
    attributes: list[tuple[str, str | None]] = [
        ("get-fill-color", fill_expression(drawn, layer.geometry_kind)),
        ("get-line-color", line_color_expression(drawn, layer.geometry_kind)),
        *undrawn_filter(renderer),
    ]
    if renderer.kind is RendererKind.SINGLE:
        swatch = symbol.fill_color or symbol.stroke_color
        if swatch is not None:
            attributes.append(("color", color_literal(swatch).strip("'")))
    if symbol.stroke_width:
        width_renderer, width_units = _ground_view(
            renderer, "stroke_width", "stroke_width_ground"
        )
        width_symbol = width_renderer.representative_symbol or symbol
        width = numeric_expression(
            width_renderer, "stroke_width", fallback=width_symbol.stroke_width
        )
        attributes.append(
            ("get-line-width", width or _number(width_symbol.stroke_width))
        )
        attributes.append(("line-width-units", width_units))
        if layer.geometry_kind is GeometryKind.LINE:
            attributes.append(("line-width-min-pixels", _number(MIN_LINE_PICK_PIXELS)))
            if symbol.cap_rounded:
                attributes.append(("line-cap-rounded", "true"))
            if symbol.join_rounded:
                attributes.append(("line-joint-rounded", "true"))
    if layer.geometry_kind is GeometryKind.POINT and symbol.radius:
        radius_renderer, radius_units = _ground_view(
            renderer, "radius", "radius_ground"
        )
        radius_symbol = radius_renderer.representative_symbol or symbol
        radius = numeric_expression(
            radius_renderer, "radius", fallback=radius_symbol.radius
        )
        attributes.append(
            ("get-point-radius", radius or _number(radius_symbol.radius or 0.0))
        )
        attributes.append(("point-radius-units", radius_units))
    return attributes


def build_layer_element(
    layer: ExportLayer,
    indent: str = "    ",
    compress_data: bool = False,
    highlight_color: Color | None = None,
) -> str:
    """One `<om-layer>`, with its data inline as a direct child.

    Inline JSON is what makes a single-file artifact possible: `file://` blocks
    `fetch` of sibling files, so a `data="./x.geojson"` URL cannot work from
    disk. The JSON must be a *direct* child of the layer element.

    With `compress_data`, the block is gzipped base64 under a distinct script
    type, which the artifact's bootstrap converts back to JSON before the runtime
    defines the custom elements. Off by default: readable data is what lets a
    person or an agent edit the map afterwards.
    """
    # A raster carries no geometry, no symbology and no popup, so none of what
    # follows applies to it. Dispatching here rather than at every call site
    # keeps every caller - the manifest, the tests, the preview - able to hand
    # over any layer and get the right element back.
    if layer.raster is not None:
        return build_raster_layer_element(layer, layer.raster, indent)
    if layer.tiles is not None:
        return build_tile_layer_element(layer, layer.tiles, indent)
    if layer.vector_tiles is not None:
        return build_vector_tile_layer_element(
            layer, layer.vector_tiles, indent, highlight_color
        )

    renderer = layer.renderer
    # Not `renderer.symbol`: categorized and graduated renderers have none, and
    # reading it directly silently drops stroke width and marker radius.
    symbol = renderer.representative_symbol or SymbolSpec()
    inner = indent + "  "

    attributes: list[tuple[str, str | None]] = [
        ("id", layer.layer_id),
        ("type", LAYER_CLASS),
        ("label", layer.name),
        ("get-fill-color", fill_expression(renderer, layer.geometry_kind)),
        ("get-line-color", line_color_expression(renderer, layer.geometry_kind)),
    ]

    # `color` is the legend's swatch source. The legend derives its own swatches
    # from a ternary chain or a `scale()`, but a *single* symbol is a bare colour
    # literal it cannot read structure out of, so it fell back to a grey `#999`
    # and every single-symbol layer sat behind the wrong swatch. Emitted only for
    # single symbols: for categorized and graduated layers the derived entries
    # are richer than one colour, and this would override them.
    if renderer.kind is RendererKind.SINGLE:
        swatch = symbol.fill_color or symbol.stroke_color
        if swatch is not None:
            attributes.append(("color", color_literal(swatch).strip("'")))

    if symbol.stroke_width:
        # A per-class width when the classes disagree, the representative
        # symbol's constant when they do not.
        # A width given on the ground (map units, metres) is emitted as that
        # distance, so it zooms with the map as in QGIS.
        width_renderer, width_units = _ground_view(
            renderer, "stroke_width", "stroke_width_ground"
        )
        width_symbol = width_renderer.representative_symbol or symbol
        width = numeric_expression(
            width_renderer, "stroke_width", fallback=width_symbol.stroke_width
        )
        attributes.append(
            ("get-line-width", width or _number(width_symbol.stroke_width))
        )
        # Without this deck.gl treats the width as metres and lines vanish at
        # most zoom levels.
        attributes.append(("line-width-units", width_units))
        # A floor on the drawn width, because deck.gl hit-tests against what it
        # drew: a QGIS hairline exports as a sub-pixel line that is technically
        # visible and practically impossible to click, so its popup may as well
        # not exist. Testing found exactly that.
        #
        # It applies to lines only. On a polygon this is the outline, and
        # thickening that would eat into the fill of small features for no
        # benefit - a polygon is picked by its interior.
        if layer.geometry_kind is GeometryKind.LINE:
            attributes.append(("line-width-min-pixels", _number(MIN_LINE_PICK_PIXELS)))
            # deck.gl defaults both to false, and so does a default QGIS line
            # (square cap, bevel join), so these are emitted only for lines the
            # user deliberately rounded.
            if symbol.cap_rounded:
                attributes.append(("line-cap-rounded", "true"))
            if symbol.join_rounded:
                attributes.append(("line-joint-rounded", "true"))

        dash = dash_attribute(symbol)
        if dash is not None:
            attributes.append(("dash", dash))

    # Markers QGIS had to draw itself. **Still a `GeoJsonLayer`** - deck.gl's
    # `pointType="icon"` swaps the internal circle sublayer for an icon one,
    # leaving geometry handling, picking, popups and draw order exactly as they
    # were. Switching the whole layer to an `IconLayer` was the obvious-looking
    # alternative and is much worse: an `IconLayer` takes rows with a position
    # accessor, not GeoJSON, so it would mean shipping the point coordinates a
    # second time and would drop any non-point geometry in the same file.
    icons = icon_expression(layer.renderer) if layer.icon_atlas else None
    if layer.icon_atlas is not None and icons is not None:
        attributes.append(("point-type", "icon"))
        attributes.append(("icon-atlas", layer.icon_atlas.data_uri))
        attributes.append(
            ("icon-mapping", json.dumps(layer.icon_atlas.mapping, sort_keys=True))
        )
        attributes.append(("get-icon", icons))
        # The size each cell was measured at, so a marker comes out the size
        # QGIS drew it. Per class when the classes disagree, which is what makes
        # a graduated-by-size layer of icons work.
        icon_renderer, icon_units = _ground_view(
            layer.renderer, "icon_size", "icon_size_ground"
        )
        size = numeric_expression(icon_renderer, "icon_size", fallback=None)
        if size is None:
            first = next(
                (s.icon_size for s in _class_symbols(icon_renderer) if s.icon_size),
                (icon_renderer.representative_symbol or symbol).icon_size,
            )
            size = _number(first or 0.0)
        attributes.append(("get-icon-size", size))
        # Without this deck.gl reads the size as metres and the markers balloon
        # on zoom in and vanish on zoom out - the same trap as line widths.
        attributes.append(("icon-size-units", icon_units))
        if symbol.offset_x or symbol.offset_y:
            attributes.append(
                (
                    "get-icon-pixel-offset",
                    f"[{_number(symbol.offset_x)}, {_number(symbol.offset_y)}]",
                )
            )
    elif layer.geometry_kind is GeometryKind.POINT and symbol.radius:
        # QGIS graduated-by-size is the common case this rescues: every class
        # used to export at the representative symbol's radius, so a map whose
        # whole point was "bigger dot means more" came out uniform.
        radius_renderer, radius_units = _ground_view(
            renderer, "radius", "radius_ground"
        )
        radius_symbol = radius_renderer.representative_symbol or symbol
        radius = numeric_expression(
            radius_renderer, "radius", fallback=radius_symbol.radius
        )
        attributes.append(
            ("get-point-radius", radius or _number(radius_symbol.radius or 0.0))
        )
        attributes.append(("point-radius-units", radius_units))

    # Raised polygons, from either the layer's 3D view properties or a 2.5D
    # renderer. `extruded` is a `GeoJsonLayer` prop, so this needs no separate
    # layer class - it reaches the `PolygonLayer` sublayer that draws the fill.
    elevation = elevation_expression(layer.elevation)
    if elevation is not None:
        attributes.append(("extruded", "true"))
        attributes.append(("get-elevation", elevation))
        # QGIS's 3D edges, which read as a building outline rather than a
        # rendering artefact, so they are worth carrying.
        if layer.elevation.wireframe:
            attributes.append(("wireframe", "true"))

    # Dense points merge into count bubbles until they have room; see
    # `core.declutter`. The bubbles take the layer's colour by default, and a
    # point standing alone keeps every `get-*` above.
    #
    # The bubble colour is set rather than left to the runtime, which falls
    # back to its own blue when the fill is per class - while its legend shows
    # the first class's colour for the bubble, so the two disagreed. A bubble
    # holds points of every class, so it takes a neutral colour then.
    if layer.cluster_max_zoom is not None:
        attributes.append(("cluster", "true"))
        attributes.append(("cluster-max-zoom", str(layer.cluster_max_zoom)))
        bubble = (
            symbol.fill_color or symbol.stroke_color
            if renderer.kind is RendererKind.SINGLE
            else None
        )
        attributes.append(
            ("get-cluster-fill-color", color_literal(bubble or CLUSTER_MIXED_COLOR))
        )
        attributes.append(("get-cluster-radius", cluster_radius_expression(layer)))

    attributes.extend(_layer_filter_attributes(layer))

    if layer.opacity < 1.0:
        attributes.append(("opacity", _number(layer.opacity)))

    if not layer.visible:
        attributes.append(("visible", "false"))

    # QGIS scale visibility, as `visible-zoom-range` - the runtime's per-layer
    # zoom range for any layer type, `[min, max)`.
    #
    # Not `visible-min-zoom`/`visible-max-zoom`. Those are declared in the
    # runtime's `onlymapjs.html-data.json` but map to deck.gl's
    # `visibleMinZoom` / `visibleMaxZoom`, which are TileLayer props: on the
    # GeoJsonLayer we emit, every affected export once logged `Unknown
    # attribute "visible-min-zoom" ... likely a typo` in the recipient's
    # console and the layer stayed visible at every zoom. A flat schema keyed
    # only on `om-layer` cannot express "valid on TileLayer, not on this one",
    # which is why nothing caught it.
    #
    # The range itself is worked out by the reader through `core.zoom_range`,
    # which also minds the inversion the old code got wrong: QGIS's *minimum*
    # scale is its most zoomed-out limit and becomes the *minimum* zoom.
    zoom_range = _zoom_range_attribute(layer)
    if zoom_range is not None:
        attributes.append(zoom_range)

    if layer.popup.enabled and layer.popup.visible_fields:
        attributes.append(("pickable", "true"))
        # Hover feedback stays in z-order and is explicitly coloured, unlike the
        # incumbent's opaque overlay drawn above every layer.
        attributes.append(("auto-highlight", "true"))
        attributes.append(
            (
                "highlight-color",
                DEFAULT_HIGHLIGHT
                if highlight_color is None
                else color_hex(highlight_color),
            )
        )

    if layer.live is not None:
        return _live_layer_element(layer, layer.live, attributes, indent, compress_data)

    payload = script_safe(layer.geojson_text)

    lines = [f"{indent}<om-layer"]
    lines.append(_attrs_to_string(attributes, inner))
    lines.append(f"{indent}>")
    if compress_data:
        from ..packaging.asset_embedder import GZIP_SCRIPT_TYPE, gzip_base64

        lines.append(f'{inner}<script type="{GZIP_SCRIPT_TYPE}">')
        lines.append(gzip_base64(payload.encode("utf-8")))
    else:
        lines.append(f'{inner}<script type="application/json">')
        lines.append(payload)
    lines.append(f"{inner}</script>")
    lines.append(f"{indent}</om-layer>")
    return "\n".join(lines)


# The type of a live-first layer's embedded copy, which the runtime does not
# read (it reads a `<script type="application/json">` child, and then ignores
# `data`): the page's `templates/layer-notice.html` turns it into one when the
# live features fail. Kept in the layer so it travels, and is edited, with it.
FALLBACK_SCRIPT_TYPE = "application/x-q2w-fallback+json"


def _live_layer_element(
    layer: ExportLayer,
    live: LiveFeaturesSpec,
    attributes: list[tuple[str, str | None]],
    indent: str,
    compress_data: bool,
) -> str:
    """A web feature service layer's `<om-layer>`, loading live from `data`.

    `data` is the request the runtime fills with the area in view
    (`core.live_features`); `data-q2w-live` says which mode, for the page's
    script. Live first carries the copy embedded at export under
    `FALLBACK_SCRIPT_TYPE`; live only carries none.
    """
    inner = indent + "  "
    attributes = [
        *attributes,
        ("data", live.url),
        ("data-q2w-live", live.mode.value),
    ]
    # Live features arrive with what QGIS does not draw among them: the
    # runtime's filter leaves those out, as the export drops them from a copy.
    if not any(name.startswith("filter-") for name, _ in attributes):
        attributes += undrawn_filter(layer.renderer)
    lines = [f"{indent}<om-layer", _attrs_to_string(attributes, inner), f"{indent}>"]
    if live.mode is LiveMode.LIVE_FIRST:
        payload = script_safe(layer.geojson_text)
        if compress_data:
            from ..packaging.asset_embedder import GZIP_SCRIPT_TYPE, gzip_base64

            lines.append(f'{inner}<script type="{GZIP_SCRIPT_TYPE}" data-q2w-fallback>')
            lines.append(gzip_base64(payload.encode("utf-8")))
        else:
            lines.append(f'{inner}<script type="{FALLBACK_SCRIPT_TYPE}">')
            lines.append(payload)
        lines.append(f"{inner}</script>")
    lines.append(f"{indent}</om-layer>")
    return "\n".join(lines)


def build_label_element(
    layer: ExportLayer,
    indent: str = "    ",
    compress_data: bool = False,
    searchable: bool = False,
) -> str:
    """The companion `<om-layer type="TextLayer">` carrying a layer's labels.

    Returns `""` when the layer is not labelled, or when no feature produced a
    usable label point -- an empty TextLayer is pure cost.

    `searchable` marks one label point per feature for the search widget
    (`_searchable`).

    The label layer is deliberately NOT pickable: labels sit on top of their
    features, and a pickable text layer would swallow the clicks meant for the
    geometry underneath, silently breaking popups on exactly the layers a user
    cared enough about to label.
    """
    labeling = layer.labeling
    if not (labeling.enabled and labeling.field_name) or labels_never_fit(layer):
        return ""

    collection, repeats = build_label_collection_noting_repeats(
        layer.geojson,
        labeling.field_name,
        capitalization=labeling.capitalization,
        wrap_char=labeling.wrap_char,
        auto_wrap_length=labeling.auto_wrap_length,
        per_part=labeling.per_part,
        plane=labeling.measure_plane,
        repeat=labeling.repeat,
        font_px=labeling.font_size or DEFAULT_LABEL_SIZE,
    )
    if collection is None:
        return ""
    if searchable:
        collection = _searchable(collection, repeats, layer.geojson, layer.label_zooms)
    if layer.label_zooms is not None:
        collection = _staged(collection, layer.label_zooms)

    inner = indent + "  "
    color = labeling.color or DEFAULT_LABEL_COLOR
    size = labeling.font_size or DEFAULT_LABEL_SIZE

    attributes: list[tuple[str, str | None]] = [
        ("id", f"{layer.layer_id}-labels"),
        ("type", TEXT_LAYER_CLASS),
        # Parenthesised rather than "Peaks labels", which reads as a layer
        # called that rather than as the labels belonging to "Peaks". The two
        # sit next to each other in the switcher, so the relationship between
        # them has to be legible at a glance.
        ("label", f"{layer.name} (labels)"),
        # ---------------------------------------------------------------
        # These are deck.gl's OWN TextLayer prop names, unprefixed.
        #
        # They used to be written `get-text-color`, `text-font-family`,
        # `text-outline-width` and so on, which look right and are not: that
        # spelling belongs to a *composite* layer. A GeoJsonLayer draws its
        # labels through an internal TextLayer, so it prefixes them to keep
        # them apart from its own fill and line props, and the runtime carries
        # a map (`getTextColor -> getColor`, `textFontFamily -> fontFamily`)
        # to unwrap them again. A standalone TextLayer - which is what this
        # function emits - never goes through that map and takes the plain
        # names directly.
        #
        # Nothing failed loudly, which is why it survived. Unknown attributes
        # are dropped with a console warning nobody sees, so every label came
        # out in deck.gl's defaults: black, 32px, no halo, and sized in METRES
        # rather than pixels, which is the "labels balloon as you zoom in"
        # behaviour the size-units line below exists to prevent.
        #
        # `get-text` and `get-text-anchor` are spelled the same either way -
        # deck.gl really does call them `getText` and `getTextAnchor` - so
        # they are not mistakes despite matching the old pattern.
        # ---------------------------------------------------------------
        ("get-text", f"${LABEL_PROPERTY}"),
        # Without this every label renders NOTHING, silently.
        #
        # A GeoJsonLayer knows how to find a feature's coordinates; a bare
        # TextLayer does not. deck.gl's TextLayer reads `getPosition` off each
        # row, and a row here is a GeoJSON Feature - so unless it is pointed at
        # the geometry it reads `undefined`, positions every label at nowhere,
        # and draws an empty layer. No error, no warning: the layer is present
        # in the switcher and the legend, and the map simply has no text on it.
        #
        # That is why this went unnoticed through 0.1.0-0.1.3 while the prop
        # names below were being fixed. Getting the styling right does nothing
        # for a label that was never given a place to be.
        ("get-position", "$geometry.coordinates"),
        ("get-color", color_literal(color)),
        ("get-size", _number(size)),
        # Without this deck.gl scales text in metres, so labels balloon as the
        # user zooms in and vanish as they zoom out.
        ("size-units", "pixels"),
    ]

    if labeling.font_family:
        attributes.append(("font-family", labeling.font_family))

    if labeling.bold:
        attributes.append(("font-weight", "bold"))

    # Decided before the placement, which it can move - see below.
    halo_box = (
        labeling.background_color is None
        and bool(labeling.halo_width)
        and labeling.halo_color is not None
    )
    baseline = labeling.baseline
    offset_x, offset_y = labeling.offset_x, labeling.offset_y
    # A box centred on a point hides the marker it names, where QGIS's halo
    # only covered it letter by letter. So a boxed label QGIS centres on its
    # point sits just above the marker instead.
    if (
        halo_box
        and layer.geometry_kind is GeometryKind.POINT
        and labeling.anchor == "middle"
        and baseline == "center"
        and not (offset_x or offset_y)
    ):
        symbol = layer.renderer.representative_symbol
        radius = (symbol.radius if symbol is not None else None) or 4.0
        baseline = "bottom"
        offset_y = -(radius + 2.0)

    # QGIS's placement quadrant. Emitted only when it differs from the neutral
    # centre, so an ordinary over-point label stays free of noise.
    if labeling.anchor != "middle":
        attributes.append(("get-text-anchor", f"'{labeling.anchor}'"))
    if baseline != "center":
        attributes.append(("get-alignment-baseline", f"'{baseline}'"))

    if offset_x or offset_y:
        attributes.append(
            ("get-pixel-offset", f"[{_number(offset_x)}, {_number(offset_y)}]")
        )

    if labeling.rotation:
        attributes.append(("get-angle", _number(labeling.rotation)))

    # A QGIS label background is deck.gl's text background: a filled box behind
    # the glyphs. Without the flag the colour and padding are ignored silently.
    #
    # A QGIS buffer (halo) becomes the same box, in the buffer's colour and a
    # little see-through, when there is no background to use. deck.gl's own
    # halo - `outline-width` on an SDF atlas - is what this used to emit, and
    # at label sizes the runtime draws it with the colours swapped inside the
    # glyphs: pale letters with a dark fringe, unreadable on imagery. The box
    # is not the same shape as a halo, but it is legible on anything, and the
    # Fidelity tab says which one the map got.
    box_color = labeling.background_color
    pad_x, pad_y = label_box_padding(labeling) or (0.0, 0.0)
    if halo_box and labeling.halo_color is not None:
        box_color = replace(labeling.halo_color, a=HALO_BOX_ALPHA)
    if box_color is not None:
        attributes.append(("background", "true"))
        attributes.append(("get-background-color", color_literal(box_color)))
        if pad_x or pad_y:
            attributes.append(
                ("background-padding", f"[{_number(pad_x)}, {_number(pad_y)}]")
            )

    # The reader's set is authoritative -- it saw the QGIS field values. The
    # fallback covers label collections built outside a project read.
    character_set = labeling.character_set or collect_character_set(collection)
    if character_set:
        attributes.append(("character-set", character_set))

    if not layer.visible:
        attributes.append(("visible", "false"))

    # Labels follow their layer's zoom range, so a label can never outlive the
    # geometry it names.
    zoom_range = _label_zoom_range_attribute(layer)
    if zoom_range is not None:
        attributes.append(zoom_range)

    # Each label from the zoom it has room (`core.declutter.stage_labels`),
    # gated by the runtime on the live zoom: nothing is rewritten as the map
    # zooms, and labels appear during a zoom rather than after it.
    if layer.label_zooms is not None:
        attributes.append(("min-zoom-field", MIN_ZOOM_PROPERTY))

    payload = json_for_script(collection)

    lines = [f"{indent}<om-layer"]
    lines.append(_attrs_to_string(attributes, inner))
    lines.append(f"{indent}>")
    if compress_data:
        from ..packaging.asset_embedder import GZIP_SCRIPT_TYPE, gzip_base64

        lines.append(f'{inner}<script type="{GZIP_SCRIPT_TYPE}">')
        lines.append(gzip_base64(payload.encode("utf-8")))
    else:
        lines.append(f'{inner}<script type="application/json">')
        lines.append(payload)
    lines.append(f"{inner}</script>")
    lines.append(f"{indent}</om-layer>")
    return "\n".join(lines)


def collect_attributions(project: ExportProject) -> tuple[str, ...]:
    """Every distinct data credit the exported layers carry.

    OnlyMap has no layer-level attribution: its attribution control renders the
    *basemap provider's* credit, and 0.1.0 ships no basemap. So a credit a user
    set in QGIS reaches the recipient only if the artifact renders it itself --
    which is what the template's credit component does with this list.

    Order follows the layers, deduplicated, because that is the draw order the
    user arranged and any other order would look arbitrary.
    """
    return tuple(
        dict.fromkeys(
            layer.attribution.strip()
            for layer in project.exportable_layers
            if layer.attribution and layer.attribution.strip()
        )
    )


# Modes whose row shows even when the feature's value is empty. The two absent
# from this set - `INLINE_WITH_DATA` and `HEADER_WITH_DATA` - are the ones the
# stylesheet hides; see `_popup_row`.
_ALWAYS_MODES = frozenset(
    {
        PopupFieldMode.NO_LABEL,
        PopupFieldMode.INLINE_ALWAYS,
        PopupFieldMode.HEADER_ALWAYS,
    }
)

# Label above the value rather than beside it.
_HEADER_MODES = frozenset(
    {PopupFieldMode.HEADER_ALWAYS, PopupFieldMode.HEADER_WITH_DATA}
)

# **This has to travel inside the overlay, not in the document's stylesheet.**
# `om-overlay` clones its children into a shadow root and renders the popup
# there, and a shadow root does not see document rules - so popup CSS written in
# `map.html` never applies to anything. A `<style>` among those children lands in
# the shadow root with them, which is the only way to reach the rows.
#
# Selectors can stay this plain precisely because of that boundary: nothing else
# in the document can match them, and nothing here can leak out.
POPUP_STYLES = """.om-popup {
  font-family: system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
  font-size: 13px;
  line-height: 1.5;
  max-width: 22rem;
  padding: 0.5rem 0.7rem;
  border-radius: 6px;
  color: #111827;
  background: #ffffff;
  border: 1px solid #e5e7eb;
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.18);
}
.om-popup-title {
  font-weight: 600;
  margin-bottom: 0.35rem;
}
.om-popup-row {
  display: flex;
  gap: 0.75rem;
  justify-content: space-between;
}
.om-popup-label {
  color: #6b7280;
}
/* A value with no space to wrap at (a path, an address, an ID) breaks where it
   must rather than run past the popup's edge; text with spaces still wraps at
   them first. */
.om-popup-value {
  font-variant-numeric: tabular-nums;
  overflow-wrap: anywhere;
}
/* "Label above value": the name gets its own line. */
.om-popup-row-header {
  display: block;
}
.om-popup-row-header .om-popup-label {
  display: block;
  font-weight: 600;
}
/* "Only if it has data" rows hide themselves when this feature has no value.
   That is a per-feature question and this markup is one template shared by every
   feature, so it cannot be settled when the file is written - the runtime
   substitutes an empty string for the field and this rule does the rest. Rows
   that must always show carry .om-popup-always. Without :has() the row shows
   empty instead, which is the behaviour these modes replaced. */
.om-popup-row:not(.om-popup-always):has(.om-popup-value:empty) {
  display: none;
}
/* The runtime makes an overlay with nothing it knows to be interactive
   transparent to the pointer, so the map under it keeps its hover picks. A link
   takes the pointer back for itself alone. */
.om-popup-value a {
  pointer-events: auto;
  color: #1d4ed8;
  overflow-wrap: anywhere;
}
/* A picture fits the popup's width, its proportions kept. */
.om-popup-row:has(.om-popup-picture) .om-popup-value {
  min-width: 0;
}
.om-popup-picture {
  display: block;
  width: auto;
  height: auto;
  max-width: 100%;
  max-height: 15rem;
  border-radius: 4px;
}"""


# What a WMS layer's answer to a click adds to the popup's look, for the
# page's click script (`templates/feature-info.html`): an answer can hold
# many features and several layers, so the popup scrolls, and keeps the
# pointer for that; a page the service wrote shows in a frame of its own.
FEATURE_INFO_STYLES = """.q2w-info {
  max-height: 20rem;
  overflow: auto;
  pointer-events: auto;
}
.q2w-info-layer + .q2w-info-layer {
  margin-top: 0.6rem;
}
.q2w-info-feature + .q2w-info-feature {
  margin-top: 0.35rem;
  padding-top: 0.35rem;
  border-top: 1px solid #e5e7eb;
}
.q2w-info-text {
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.q2w-info-page {
  display: block;
  width: 20rem;
  max-width: 100%;
  height: 12rem;
  border: 0;
  background: #ffffff;
}"""


def _popup_style_element(indent: str) -> list[str]:
    return [
        f"{indent}  <style>",
        *(f"{indent}    {line}" if line else "" for line in POPUP_STYLES.splitlines()),
        f"{indent}  </style>",
    ]


def _popup_row(field: PopupFieldSpec, indent: str) -> str:
    """One attribute's row, its mode expressed entirely in class names.

    **The `*_WITH_DATA` modes are resolved by CSS, not here.** Whether a value is
    empty is a per-feature fact, and the popup is one template interpolated for
    whichever feature was clicked - so this function cannot know. The runtime's
    interpolator is a flat `{{name}}` substitution with no conditional syntax,
    which leaves the value span empty when the value is null. `map.html` hides
    those rows with `:has(.om-popup-value:empty)`.

    `INLINE_WITH_DATA` is the default and deliberately emits no extra class, so
    a default export's markup is byte-identical to what it was before modes
    existed.
    """
    classes = ["om-popup-row"]
    if field.mode in _HEADER_MODES:
        classes.append("om-popup-row-header")
    if field.mode in _ALWAYS_MODES:
        classes.append("om-popup-always")

    label = (
        ""
        if field.mode is PopupFieldMode.NO_LABEL
        else f'<span class="om-popup-label">{escape_attr(field.display_name)}</span>'
    )
    # Escaped: a field the map draws with keeps its original name (see
    # `rename_untemplatable_fields`), and that name is the user's text. A
    # markup field's property holds what `popup_media` built and escaped, so
    # it is inserted as it is - the runtime's triple braces.
    token = escape_attr(field.name)
    value = f"{{{{{{{token}}}}}}}" if field.markup else f"{{{{{token}}}}}"
    return (
        f'{indent}    <div class="{" ".join(classes)}">'
        f"{label}"
        f'<span class="om-popup-value">{value}</span></div>'
    )


def build_popup_elements(
    layer: ExportLayer, indent: str = "    ", hover: bool | None = None
) -> str:
    """An `<om-overlay>` plus the `<om-behavior>` that opens it.

    Field labels are emitted because they are the point: qgis2web defaults to no
    label and produces popups of bare values that read as broken. Authors who
    want that can still choose `NO_LABEL` per field.
    """
    if not (layer.popup.enabled and layer.popup.visible_fields):
        return ""

    overlay_id = f"{layer.layer_id}-popup"
    rows = [_popup_row(field, indent) for field in layer.popup.visible_fields]
    on_hover = layer.popup.on_hover if hover is None else hover
    # Scope the overlay to the pick type that opens it. Runtime 0.6.1 added
    # this, for exactly the bug we reported: `handleSelectionChange` writes hover
    # picks and click picks into one `ctx.selection`, and `updatePosition` used to
    # re-anchor *and re-interpolate the template* on any of them. So a popup
    # opened by clicking a river, then left alone while the pointer crossed an
    # airport, kept the river's title and redrew the airport's values into it -
    # blank wherever the two layers' fields differed.
    #
    # With `selection-type`, a pick whose type does not match is inert:
    # `z = !Y || (t ? t.type : i) === Y` in the bundle. A *click* on empty space
    # still dismisses a click popup, because the runtime keeps `lastPickType`
    # alongside the null selection precisely so it can tell that from a hover.
    # The trade is that hovering empty space no longer dismisses one - which is
    # right for a click popup, and for a hover popup the type still matches, so
    # unhover-to-close survives.
    selection_type = "hover" if on_hover else "click"

    return "\n".join(
        [
            f'{indent}<om-overlay id="{escape_attr(overlay_id)}" '
            f'anchor-from="selection" selection-type="{selection_type}" '
            f'visible="false">',
            *_popup_style_element(indent),
            f'{indent}  <div class="om-popup">',
            f'{indent}    <div class="om-popup-title">{escape_attr(layer.name)}</div>',
            *rows,
            f"{indent}  </div>",
            f"{indent}</om-overlay>",
            _popup_behavior(layer, overlay_id, on_hover, indent),
        ]
    )


def build_popup_reset_behaviors(project: ExportProject, indent: str = "    ") -> str:
    """Close every popup before any pick opens one.

    **`show-overlay` sets `visible="true"` and nothing ever sets it back.** The
    runtime dispatches behaviours only when there *is* a pick - there is no
    unhover event - so a popup opened once stayed open for the life of the page.
    Two visible symptoms, both reported from a real project:

    * Hovering a spot where three layers overlap left all three popups stacked
      on the same coordinate, so only the top one could be read.
    * A layer switched off in the layer switcher still showed its popup, because
      nothing had ever told that overlay to close.

    The reset is a `hide-overlay` per popup carrying **no `layer` attribute**, so
    it fires on every pick regardless of which layer was hit. Emitted *before*
    the layers, because `dispatchToBehaviors` walks `:scope > om-behavior` in
    document order and dispatches synchronously: every hide runs, then the one
    scoped `show-overlay` whose layer matched re-opens exactly one popup.

    Scoping each overlay with `layer="..."` is the fix that suggests itself and
    is wrong. An overlay hides when its anchor goes away, and an anchor goes away
    because an *unscoped* overlay follows a null selection. Scope it and it stops
    following, so hovering empty space would leave the last popup stranded on
    screen - trading a stacking bug for a stuck one.

    Only the triggers actually in use are emitted, so an all-click project never
    has a hover behaviour closing its popups, and vice versa.
    """
    targets = [
        f"{layer.layer_id}-popup"
        for layer in project.exportable_layers
        if layer.popup.enabled and layer.popup.visible_fields
    ]
    if not targets:
        return ""

    triggers = sorted(
        {
            "hover" if layer.popup.on_hover else "click"
            for layer in project.exportable_layers
            if layer.popup.enabled and layer.popup.visible_fields
        }
    )

    return "\n".join(
        f'{indent}<om-behavior on="{trigger}" action="hide-overlay" '
        f'target="{escape_attr(target)}"></om-behavior>'
        for trigger in triggers
        for target in targets
    )


def _popup_behavior(
    layer: ExportLayer, overlay_id: str, hover: bool, indent: str
) -> str:
    """What opens the popup.

    Hover and click are alternatives, not additions: bound together the popup
    opens under the cursor and then a click "does nothing", because the overlay
    is already open. qgis2web offers hover as a plain toggle for the same
    reason.
    """
    trigger = "hover" if hover else "click"
    # A count bubble has none of a feature's fields, so on a clustered layer
    # the popup is for points only; a click on a bubble zooms in instead.
    pick = ' pick="point"' if layer.cluster_max_zoom is not None else ""
    return (
        f'{indent}<om-behavior on="{trigger}" '
        f'layer="{escape_attr(layer.layer_id)}"{pick} '
        f'action="show-overlay" target="{escape_attr(overlay_id)}"></om-behavior>'
    )


# **Corner aliases, not the logical slot names.** The schema documents eight
# logical positions (`top-start`, `top-end`, ...) plus four legacy corner
# aliases, but the shipped runtime implements only the corners: it looks the
# attribute up in a four-entry table and falls back to `top-left` on a miss. A
# logical name therefore does not place a widget somewhere sensible - it places
# every widget in the same corner, stacked on top of each other, which is what
# an export looked like before this was found.
#
# `tests/unit/test_manifest_builder.py` pins these values for that reason. It is
# the one place we assert on an attribute's *value* rather than its name.
WIDGET_POSITIONS = {
    "legend": "top-right",
    "layer-switcher": "top-left",
    # Under the layer switcher: each narrows one layer the switcher lists.
    "filter": "top-left",
    # Under the filters, as each steps one layer the switcher lists: a WMS-T
    # through the times its service draws.
    "time-slider": "top-left",
    # With the other controls that work the map rather than list its layers.
    "basemap-switcher": "bottom-left",
    "zoom-controls": "bottom-left",
    "scale-bar": "bottom-left",
    "measure": "bottom-left",
    # The page's notice of a layer that could not load
    # (`templates/layer-notice.html`), added only when one fails.
    "layer-notice": "bottom-left",
    # Under the legend, in the corner a reader looks to for what is on the
    # map (`build_search_widget`).
    "search": "top-right",
}

# The bottom-left corner as a pyramid: the widest control at the bottom, each
# one above it narrower. The runtime stacks the corner's slot by `order`,
# lowest at the top, and its licence badge - the widest of all, 346px - stays
# under everything: it is mandated chrome, which the runtime always puts last.
# Widths measured at Normal size in chromium: measure tool 214px (compacted by
# `templates/measure-tool.html` to the runtime's own 200px minimum; its
# readout wraps rather than widen it), basemap switcher 164px (its panel's own
# minimum is 140px), scale bar 66-116px (it picks a round distance in the
# chosen units, so it changes as the map zooms, but stays under 140px; re-
# measured on OnlyMap 0.13.4, whose fix to the distance it reads left that
# range as it was), zoom controls 30px (44px on a touch screen).
# Every Size scales them alike, so the order holds at each one, and a control
# left off leaves the rest in order.
BOTTOM_LEFT_ORDER = {
    "zoom-controls": 1,
    "scale-bar": 2,
    "basemap-switcher": 3,
    "measure": 4,
    # Under the measure tool, right on the licence badge: a sentence, as wide
    # as the controls allow, and only there while a layer is missing.
    "layer-notice": 5,
}


# **This travels inside the widget, not in the document's stylesheet.**
# `om-widget` moves its children into a shadow root, which document rules never
# reach - the same boundary as the popup's styles, and the same fix.
#
# The class names and the `--om-widget-*` custom properties are the runtime's
# own, deliberately: a custom legend that looked different from the built-in one
# would make a map with SVG markers look like a different product from a map
# without them. Custom properties inherit *through* a shadow root, so a user
# theming the map still themes this.
LEGEND_STYLES = """:host { font-family: system-ui, sans-serif; font-size: 12px; }
.omni-panel {
  background: var(--om-widget-bg, #fff);
  color: var(--om-widget-fg, #1f2937);
  padding: 10px 12px;
  border-radius: 8px;
  box-shadow: 0 2px 10px rgba(0, 0, 0, 0.15);
  min-width: 140px;
}
.omni-panel h4 { margin: 0 0 8px; font-size: 12px; }
.omni-row { display: flex; align-items: center; gap: 6px; margin: 4px 0; }
.omni-swatch {
  width: 12px;
  height: 12px;
  border-radius: 3px;
  flex: none;
  display: inline-block;
}
.omni-legend-sub { margin: 2px 0 6px 18px; }
.omni-legend-field {
  font-size: 10px;
  color: var(--om-widget-muted, #6b7280);
  margin-bottom: 2px;
}
.omni-legend-entry {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 2px 0;
  font-size: 11px;
}
.omni-legend-entry .omni-swatch { width: 10px; height: 10px; }
/* A raster's swatch is a checkerboard rather than a colour chip - see
   `_swatch_markup` for why it must not be either a colour or nothing. Drawn in
   CSS rather than as an image so it costs no bytes and needs no `data:` grant
   in the Content Security Policy. */
.omni-swatch-raster {
  background-color: var(--om-widget-bg, #fff);
  background-image:
    linear-gradient(45deg, var(--om-widget-muted, #6b7280) 25%, transparent 25%),
    linear-gradient(-45deg, var(--om-widget-muted, #6b7280) 25%, transparent 25%),
    linear-gradient(45deg, transparent 75%, var(--om-widget-muted, #6b7280) 75%),
    linear-gradient(-45deg, transparent 75%, var(--om-widget-muted, #6b7280) 75%);
  background-size: 6px 6px;
  background-position: 0 0, 0 3px, 3px -3px, -3px 0;
  border: 1px solid var(--om-widget-muted, #6b7280);
  box-sizing: border-box;
}
/* An image swatch keeps its own shape, so it must not be squared off by the
   colour swatch's border-radius, and it must not be stretched: a star squashed
   into a 10x10 box is a different marker from the one on the map. */
.omni-legend-entry img.omni-swatch,
.omni-row img.omni-swatch {
  border-radius: 0;
  object-fit: contain;
  background: none;
}
/* A map service's own legend picture (`_legend_image_markup`). It keeps its
   size, so its text stays as legible as in QGIS, and a wide or tall one
   scrolls in its box. White behind it, as in QGIS: it is drawn for a white
   page. One that does not load takes no room, since its alt text is empty. */
.omni-legend-graphic { max-width: 240px; max-height: min(240px, 40vh); overflow: auto; }
.omni-legend-graphic img { display: block; max-width: none; background: #fff; }"""


def _legend_style_element(indent: str, settings: ExportSettings) -> list[str]:
    sized = [SIZED_PANEL_STYLES] if settings.legend_width is not None else []
    return [
        f"{indent}  <style>",
        *(f"{indent}    {line}" if line else "" for line in LEGEND_STYLES.splitlines()),
        *(f"{indent}    {line}" for line in [*_legend_graphic_size(settings), *sized]),
        f"{indent}  </style>",
    ]


# A legend or layer switcher given a width is that width
# (`writers/onlymap_writer._panel_size_block`), so its contents must not hold
# it wider: below the panels' own 140px minimum they scrolled sideways inside
# it. `:host` outranks the runtime's rule, which it adds after this one.
SIZED_PANEL_STYLES = ":host .omni-panel { min-width: 0; }"


def _sized_panel_style(width: int | None, indent: str) -> list[str]:
    """The `<style>` a runtime panel with a set `width` carries; none on Auto."""
    if width is None:
        return []
    return [
        f"{indent}  <style>",
        f"{indent}    {SIZED_PANEL_STYLES}",
        f"{indent}  </style>",
    ]


def _legend_graphic_size(settings: ExportSettings) -> list[str]:
    """A service's legend pictures sized by a legend whose size is set.

    Their own 240px caps keep an Auto legend from growing to a wide picture;
    a legend given a size has one, so a picture's box takes the panel's width
    and height. A picture is never scaled down (`.omni-legend-graphic img`):
    shrunk to a panel's width a service's legend text is unreadable, so a
    wider one scrolls sideways in its box. Nothing for Auto, so its legend
    is as it was.
    """
    caps = []
    if settings.legend_width is not None:
        caps.append("max-width: 100%;")
    if settings.legend_height is not None:
        caps.append("max-height: none;")
    if not caps:
        return []
    return [f".omni-legend-graphic {{ {' '.join(caps)} }}"]


def needs_image_legend(project: ExportProject) -> bool:
    """Whether any layer's legend entry has to be a picture rather than a colour.

    The built-in `type="legend"` widget derives its swatches from the styling
    accessors, which is richer than anything we could hand it - it stays
    interactive, it follows layer visibility, and it needs no markup from us. So
    it is kept for every project that does not need image swatches, which is
    almost all of them. Forking it unconditionally would mean maintaining a
    legend forever against a runtime that improves its own.
    """
    return any(layer.icon_atlas is not None for layer in project.exportable_layers)


def needs_static_legend(project: ExportProject) -> bool:
    """Whether the built-in legend widget has to be replaced by our own.

    Two reasons, and a raster is the second one. The built-in widget derives
    every swatch from the styling accessors on `<om-layer>`, and a `COGLayer`
    has none - no `color`, no `get-fill-color`, because a raster genuinely has
    no single colour. The widget's answer to that is its grey `#999` fallback,
    which is indistinguishable from the bug it exists to cover: a layer whose
    colour we failed to read. So a project containing a raster gets the static
    legend, where the swatch can say "image data" instead of guessing a colour.
    """
    return needs_image_legend(project) or any(
        layer.is_raster or layer.tiles is not None
        for layer in project.exportable_layers
    )


def _swatch_markup(
    symbol: SymbolSpec, layer: ExportLayer, fallback: Color | None
) -> str:
    """One legend swatch: the marker's own picture, or a colour chip.

    The picture comes from the same rasterisation the map draws from, so the
    legend and the map cannot disagree about what a class looks like - which is
    the entire reason this widget exists rather than a hand-drawn approximation.

    A raster gets a checkerboard chip, and the alternatives are all worse:

    * **A colour chip.** There is no colour to put in it. Whatever is chosen -
      grey, the fallback, an average - claims the layer draws in that colour,
      which is the very reading the built-in widget's grey `#999` produces and
      the reason this branch exists.
    * **A gradient chip.** It would imply a colour ramp, and the ramp is the one
      thing `read_raster` deliberately does *not* translate (see its docstring),
      so the legend would advertise colours the map may not draw.
    * **No swatch at all.** The row loses its 12px indent and sits out of line
      with every other entry, which reads as a swatch that failed to render
      rather than as a deliberate absence.

    The checkerboard is the established "image data" idiom, carries no colour
    claim, and keeps the row aligned.
    """
    if layer.raster is not None or layer.tiles is not None:
        return '<span class="omni-swatch omni-swatch-raster"></span>'

    if layer.icon_atlas is not None and symbol.icon_name:
        source = layer.icon_atlas.swatches.get(symbol.icon_name)
        if source:
            return f'<img class="omni-swatch" src="{escape_attr(source)}" alt="">'
    color = symbol.fill_color or symbol.stroke_color or fallback
    return (
        f'<span class="omni-swatch" style="background:'
        f'{escape_attr(color_literal(color).strip(chr(39)))}"></span>'
    )


def _legend_entries(layer: ExportLayer, indent: str) -> list[str]:
    """The per-class rows under a layer, or nothing for a single symbol."""
    renderer = layer.renderer
    rows: list[tuple[str, SymbolSpec]] = []

    if renderer.kind is RendererKind.CATEGORIZED:
        rows = [
            (c.label or ("" if c.value is None else str(c.value)), c.symbol)
            for c in renderer.categories
        ]
    elif renderer.kind is RendererKind.GRADUATED:
        rows = [(k.label, k.symbol) for k in renderer.classes]

    if not rows:
        return []

    lines = [f'{indent}    <div class="omni-legend-sub">']
    if renderer.field_name:
        lines.append(
            f'{indent}      <div class="omni-legend-field">'
            f"{escape_attr(renderer.field_name)}</div>"
        )
    for label, symbol in rows:
        lines.append(
            f'{indent}      <div class="omni-legend-entry">'
            f"{_swatch_markup(symbol, layer, DEFAULT_FILL)}"
            f"<span>{escape_attr(label)}</span></div>"
        )
    # No "other" row: an "all other values" class is a row of its own above,
    # and without one QGIS draws no feature outside the classes.
    lines.append(f"{indent}    </div>")
    return lines


def _legend_image_markup(layer: ExportLayer, indent: str) -> list[str]:
    """The legend pictures a WMS or WMTS layer's service draws, under its row.

    Plain `<img>`s the browser loads from the service when the page opens,
    as QGIS's legend loads them: no script, and no CORS needed for a picture
    that is only shown. Each sublayer's picture is under its name when there
    are several. A picture that cannot load - offline, a service that is
    down - leaves the layer's row as it would be without one.
    """
    images = layer.tiles.legend if layer.tiles is not None else ()
    if not images:
        return []
    lines = [f'{indent}    <div class="omni-legend-sub">']
    for image in images:
        if image.label:
            lines.append(
                f'{indent}      <div class="omni-legend-field">'
                f"{escape_attr(image.label)}</div>"
            )
        lines.append(
            f'{indent}      <div class="omni-legend-graphic">'
            f'<img src="{escape_attr(image.url)}" alt=""></div>'
        )
    lines.append(f"{indent}    </div>")
    return lines


def _layer_filter_attributes(layer: ExportLayer) -> list[tuple[str, str | None]]:
    """The filters a layer opens with: its filter panel's and its time
    slider's. A slider over a number or date beside a time slider are two
    ranges, which the runtime takes together as `filter-fields`; each
    control then moves its own."""
    attributes = _filter_attributes(layer.filter) if layer.filter is not None else []
    time = layer.time
    if time is None:
        return attributes
    panel = layer.filter
    if panel is not None and attributes and attributes[0][0] == "filter-field":
        low, high = panel.value_range or (0.0, 0.0)
        ranges = [
            {"field": panel.field_name, "range": [low, high]},
            {"field": time.field_name, "range": [time.low, time.start]},
        ]
        return [("filter-fields", json.dumps(ranges, ensure_ascii=False))]
    return [
        *attributes,
        ("filter-field", time.field_name),
        ("filter-range", f"[{time.low}, {time.start}]"),
    ]


def _filter_attributes(spec: LayerFilterSpec) -> list[tuple[str, str | None]]:
    """The filter a layer's filter panel drives, as the map opens: a range
    over every value, or every value kept. The panel reads its mode - slider
    or tick boxes - from which of the two the layer declares."""
    if spec.kind is FilterKind.TEXT:
        return [
            ("filter-category", spec.field_name),
            (
                "filter-categories",
                json.dumps(list(spec.categories), ensure_ascii=False),
            ),
        ]
    low, high = spec.value_range or (0.0, 0.0)
    return [
        ("filter-field", spec.field_name),
        ("filter-range", f"[{_number(low)}, {_number(high)}]"),
    ]


def build_filter_widget(layer: ExportLayer, indent: str) -> str:
    """The runtime's filter panel for `layer`, headed by its field's alias.

    A date's ends are labelled in UTC, the zone its milliseconds were counted
    in (`core.attribute_filter`), so they read as the dates QGIS shows.
    """
    spec = layer.filter
    if spec is None:
        return ""
    attributes = (
        f'layer="{escape_attr(layer.layer_id)}" '
        f'field="{escape_attr(spec.field_name)}" '
        f'title="{escape_attr(spec.title)}"'
    )
    if spec.kind in (FilterKind.DATE, FilterKind.DATETIME):
        style = "date" if spec.kind is FilterKind.DATE else "datetime"
        attributes += f' format="date" date-style="{style}" time-zone="UTC"'
    return (
        f'{indent}<om-widget type="filter" {attributes} '
        f'position="{WIDGET_POSITIONS["filter"]}"></om-widget>'
    )


def build_time_slider_widget(layer: ExportLayer, indent: str) -> str:
    """The runtime's time slider for a WMS-T `layer`: play and scrub through
    the times its service lists, headed by the layer's name. It opens where
    the layer's `time` is, the time QGIS draws. For a vector layer that
    follows QGIS's time, the slider over its features' times instead
    (`build_vector_time_slider`)."""
    if layer.time is not None:
        return build_vector_time_slider(layer, indent)
    tiles = layer.tiles
    if tiles is None or tiles.times is None:
        return ""
    return (
        f'{indent}<om-widget type="time-slider" '
        f'layer="{escape_attr(layer.layer_id)}" '
        f'times="{escape_attr(tiles.times)}" '
        f'position="{WIDGET_POSITIONS["time-slider"]}"></om-widget>'
    )


def build_vector_time_slider(layer: ExportLayer, indent: str) -> str:
    """The runtime's time slider over a vector `layer`'s carried times
    (`LayerTimeSpec`), headed by the layer's name as a WMS-T's is. It opens
    where the layer's filter ends, the time QGIS draws, and labels its time
    in UTC, the clock its times are counted on (`LayerTimeSpec`), so it
    reads as QGIS's temporal controller shows it."""
    time = layer.time
    if time is None:
        return ""
    window = f'window="{time.window}" ' if time.window is not None else ""
    return (
        f'{indent}<om-widget type="time-slider" '
        f'layer="{escape_attr(layer.layer_id)}" '
        f'field="{escape_attr(time.field_name)}" '
        f'title="{escape_attr(layer.name)}" '
        f'{window}duration="{time.duration}" format="date" '
        f'date-style="{time.date_style}" '
        'time-zone="UTC" '
        f'position="{WIDGET_POSITIONS["time-slider"]}"></om-widget>'
    )


def build_legend_widget(project: ExportProject, indent: str = "    ") -> str:
    """A static legend whose swatches are the map's own markers.

    **No script.** An `<om-widget>` with no `type` and no `<script
    type="om/widget">` is a purely static widget: its markup is moved into the
    shadow root and left alone. So this stays markup rather than becoming the
    generated JavaScript this project exists not to write, and it needs nothing
    from the Content Security Policy beyond the `data:` images.

    Top layer first, as QGIS's Layers panel lists them: the model is in draw
    order, bottom first (see `build_manifest`), so it is walked in reverse.

    What it gives up against the built-in widget is reactivity: it cannot grey
    a layer out when the layer switcher hides it. That is why it is used only
    when a layer needs a swatch the built-in widget cannot produce - an image
    swatch, or a raster's checkerboard. See `needs_static_legend`.
    """
    title = "" if project.settings.show_title else project.title
    lines = [f'{indent}<om-widget position="{WIDGET_POSITIONS["legend"]}">']
    lines.extend(_legend_style_element(indent, project.settings))
    lines.append(f'{indent}  <div class="omni-panel">')
    lines.append(f"{indent}    <h4>{escape_attr(title or 'Legend')}</h4>")

    for layer in reversed(project.exportable_layers):
        symbol = layer.renderer.representative_symbol or SymbolSpec()
        lines.append(
            f'{indent}    <div class="omni-row">'
            f"{_swatch_markup(symbol, layer, DEFAULT_FILL)}"
            f"<span>{escape_attr(layer.name)}</span></div>"
        )
        lines.extend(_legend_entries(layer, indent))
        lines.extend(_legend_image_markup(layer, indent))

    lines.append(f"{indent}  </div>")
    lines.append(f"{indent}</om-widget>")
    return "\n".join(lines)


# The built-in legend lists the map's layers in document order, which is draw
# order - the bottom layer first, the reverse of QGIS. The widget has no order
# of its own, and reordering the `<om-layer>`s would change what draws on top,
# so the rows are reordered where they are drawn: the widget moves its
# children into its shadow root, a `<style>` among them, and every row and
# class list it renders carries its layer's id in `data-layer`. A flex column
# takes an `order`; it does not collapse margins the way the panel's block
# flow did, so the rows' own margins are reset to the gaps they collapsed to -
# through `.omni-panel >`, because the widget's own stylesheet lands after this
# one and would win a tie.
LEGEND_ORDER_STYLES = """.omni-panel { display: flex; flex-direction: column; }
.omni-panel > .omni-row, .omni-panel > .omni-legend-sub { margin-top: 0; }
.omni-legend-sub > :first-child { margin-top: 0; }
.omni-legend-sub > :last-child { margin-bottom: 0; }"""


def _css_string(value: str) -> str:
    """A quoted CSS string for any text: everything but a plain identifier
    character goes in as a hex escape, so no id can close the string, the
    rule, or the `<style>` element."""
    return (
        '"'
        + "".join(
            char
            if char.isascii() and (char.isalnum() or char in "-_")
            else f"\\{ord(char):x} "
            for char in value
        )
        + '"'
    )


def _legend_order_style(project: ExportProject, indent: str) -> list[str]:
    """The built-in legend's rows top layer first, as QGIS lists them.

    A layer's labels share its place, and so sit right under it: they are
    emitted after every layer (`build_manifest`), and rows with the same
    `order` keep their document order. Nothing for a single layer, which has
    no order to change.
    """
    layers = project.exportable_layers
    if len(layers) < 2:
        return []
    rules = [
        f"[data-layer={_css_string(layer_id)}] {{ order: {place}; }}"
        for place, layer in enumerate(reversed(layers), start=1)
        for layer_id in (layer.layer_id, f"{layer.layer_id}-labels")
    ]
    return [
        f"{indent}  <style>",
        *(f"{indent}    {line}" for line in LEGEND_ORDER_STYLES.splitlines()),
        *(f"{indent}    {rule}" for rule in rules),
        f"{indent}  </style>",
    ]


def _switchable_layer_count(project: ExportProject) -> int:
    """How many rows the layer switcher would actually offer.

    Counts what reaches the map, not what is in the QGIS project, because those
    two numbers differ whenever labelling is on: a labelled layer emits a second
    `<om-layer type="TextLayer">` the runtime lists and toggles independently.
    Counting project layers hid the switcher on a one-layer labelled map whose
    reader could still usefully turn the labels off - and the legend, drawn from
    the same layers, listed both entries on the very same screen.

    An over-count is possible in one case: `build_label_element` also returns
    nothing when no feature yields a usable label point, which this cannot know
    without building the collection. The cost of being wrong there is a switcher
    with a single row, which is what every one-layer map had until now.
    """
    count = 0
    for layer in project.exportable_layers:
        count += 1
        labeling = layer.labeling
        if labeling.enabled and labeling.field_name:
            count += 1
    return count


# The label search: our own scripted widget, the one piece of the manifest
# that is code rather than markup, kept in its own file to be read whole.
SEARCH_WIDGET_PATH = (
    Path(__file__).resolve().parent.parent / "templates" / ("search-widget.html")
)


def searchable_label_layers(project: ExportProject) -> list[ExportLayer]:
    """The layers whose labels the search widget lists: every labelled layer
    when the widget is on, none when it is off.

    Over-counts as `_switchable_layer_count` does: a layer none of whose
    features has a usable label has no label layer, which this cannot know
    without building it. The widget reads such a layer as having no rows.
    """
    if not project.settings.show_search:
        return []
    return [
        layer
        for layer in project.exportable_layers
        if layer.labeling.enabled
        and layer.labeling.field_name
        and not labels_never_fit(layer)
    ]


def build_search_widget(project: ExportProject, indent: str = "    ") -> str:
    """The label search (`templates/search-widget.html`), or `""` on a map
    with nothing to search or with the search switched off.

    Each label layer goes in `data-layers` with the name of the layer it
    labels and the zooms it shows between, which the widget frames a picked
    label within. `data-motion` says whether the camera flies to a picked
    label or, with Reduce motion ticked, jumps there.
    """
    layers = []
    for layer in searchable_label_layers(project):
        low, high = layer.visible_zoom_range or (ZOOM_FLOOR, ZOOM_CEILING)
        if layer.label_min_zoom is not None:
            low = max(low, float(layer.label_min_zoom))
        layers.append(
            {
                "id": f"{layer.layer_id}-labels",
                "name": layer.name,
                "min": low,
                "max": high if high < ZOOM_CEILING else None,
            }
        )
    if not layers:
        return ""
    template = SEARCH_WIDGET_PATH.read_text(encoding="utf-8").rstrip()
    markup = (
        template.replace("@POSITION@", WIDGET_POSITIONS["search"])
        .replace("@LAYERS@", escape_attr(json.dumps(layers, separators=(",", ":"))))
        .replace("@MOTION@", "reduce" if project.settings.reduce_motion else "full")
    )
    return "\n".join(
        indent + line.removeprefix("    ") if line else line
        for line in markup.splitlines()
    )


def build_widget_elements(project: ExportProject, indent: str = "    ") -> str:
    """Widgets, on by default.

    qgis2web defaults seven Appearance options to "None", so a default export is
    a bare map with zoom controls and nothing else - which makes the tool look
    far more primitive than it is. Ours ship useful chrome unless asked not to.
    """
    settings = project.settings
    widgets: list[str] = []

    if settings.show_legend:
        if needs_static_legend(project):
            widgets.append(build_legend_widget(project, indent))
        else:
            # The legend carries the map title only when nothing else is showing
            # it. With the caption on - now the default - the title appeared
            # twice on one screen, once as the caption and once as the legend's
            # heading.
            legend_title = "" if settings.show_title else project.title
            title_attribute = (
                f'title="{escape_attr(legend_title)}" ' if legend_title else ""
            )
            opening = (
                f'{indent}<om-widget type="legend" {title_attribute}'
                f'position="{WIDGET_POSITIONS["legend"]}">'
            )
            styles = [
                *_legend_order_style(project, indent),
                *_sized_panel_style(settings.legend_width, indent),
            ]
            widgets.append(
                "\n".join([opening, *styles, f"{indent}</om-widget>"])
                if styles
                else f"{opening}</om-widget>"
            )
    # After the legend, so its corner stacks it underneath.
    search = build_search_widget(project, indent)
    if search:
        widgets.append(search)
    # A lone layer gets one too when it opens switched off: there is nothing
    # else to switch it on with.
    if settings.show_layer_switcher and (
        _switchable_layer_count(project) > 1
        or any(not layer.visible for layer in project.exportable_layers)
    ):
        opening = (
            f'{indent}<om-widget type="layer-switcher" '
            f'position="{WIDGET_POSITIONS["layer-switcher"]}">'
        )
        styles = _sized_panel_style(settings.layer_switcher_width, indent)
        widgets.append(
            "\n".join([opening, *styles, f"{indent}</om-widget>"])
            if styles
            else f"{opening}</om-widget>"
        )
    basemaps = switcher_basemaps(settings)
    if basemaps:
        # The runtime's own panel, one radio button per basemap under its own
        # name, the map's current one ticked.
        widgets.append(
            f'{indent}<om-widget type="basemap-switcher" '
            f'options="{" ".join(basemaps)}" '
            f'order="{BOTTOM_LEFT_ORDER["basemap-switcher"]}" '
            f'position="{WIDGET_POSITIONS["basemap-switcher"]}"></om-widget>'
        )
    # One panel per filtered layer, in draw order, under the layer switcher.
    widgets.extend(
        build_filter_widget(layer, indent)
        for layer in project.exportable_layers
        if layer.filter is not None
    )
    # And one time slider per WMS-T or vector layer that follows QGIS's
    # time, under them.
    widgets.extend(
        build_time_slider_widget(layer, indent)
        for layer in project.exportable_layers
        if layer.time is not None
        or (layer.tiles is not None and layer.tiles.times is not None)
    )
    # The units are the author's, the measure tool's and the scale bar's
    # alike: the page's `templates/measure-tool.html` takes the measure
    # widget's own Units row away, so this is the only say in them.
    units = (
        settings.measure_units
        if settings.measure_units in MEASURE_UNITS
        else MEASURE_UNITS[0]
    )
    if settings.show_measure:
        widgets.append(
            f'{indent}<om-widget type="measure" units="{units}" '
            f'order="{BOTTOM_LEFT_ORDER["measure"]}" '
            f'position="{WIDGET_POSITIONS["measure"]}"></om-widget>'
        )
    if settings.show_zoom_controls:
        widgets.append(
            f'{indent}<om-widget type="zoom-controls" '
            f'order="{BOTTOM_LEFT_ORDER["zoom-controls"]}" '
            f'position="{WIDGET_POSITIONS["zoom-controls"]}"></om-widget>'
        )
    if settings.show_scale_bar:
        widgets.append(
            f'{indent}<om-widget type="scale-bar" units="{units}" '
            f'order="{BOTTOM_LEFT_ORDER["scale-bar"]}" '
            f'position="{WIDGET_POSITIONS["scale-bar"]}"></om-widget>'
        )

    return "\n".join(widgets)


def build_fallback_element(project: ExportProject, indent: str = "    ") -> str:
    """What shows where scripts never run.

    Mail previews and iOS QuickLook render HTML attachments with JavaScript
    disabled. Without this the recipient sees a blank frame and concludes the
    file is broken - the incumbent's single worst sharing failure.
    """
    return "\n".join(
        [
            f"{indent}<om-fallback>",
            f'{indent}  <div class="om-fallback">',
            f"{indent}    <h1>{escape_attr(project.title)}</h1>",
            f"{indent}    <p>This interactive map needs JavaScript. Open this file "
            "in a web browser to view it.</p>",
            f"{indent}  </div>",
            f"{indent}</om-fallback>",
        ]
    )


def build_manifest(
    project: ExportProject,
    cap_verdict: CapVerdict | None = None,
    indent: str = "  ",
    compress_data: bool = False,
) -> str:
    """The complete `<om-map>` element for a project.

    Layers are emitted in the model's order, which is bottom-first - OnlyMap
    stacks `<om-layer>` children in document order, so the first child draws
    first. The model already reversed QGIS's top-first tree.
    """
    inner = indent + "  "
    center, zoom = opening_camera(project)

    # A projected map draws flat, in its own plane: the runtime refuses a
    # MapLibre basemap, terrain, pitch and bearing on it, each one an error.
    projected = project.settings.map_crs is not None

    attributes: list[tuple[str, str | None]] = [
        ("center", center),
        ("zoom", zoom),
        # Falls back to "none" rather than trusting the value: an unknown preset
        # would make the runtime request a style it cannot resolve, and a broken
        # basemap is worse than the absent one the user could have had.
        (
            "basemap",
            project.settings.basemap
            if project.settings.basemap in BASEMAP_PRESETS and not projected
            else BASEMAP,
        ),
        # Telemetry is deliberately left to the runtime's default, which is on.
        # Emitting `telemetry="off"` here - which this did until 0.1.3 - opted
        # every exported map out of the anonymous usage reporting NIKA's licence
        # for the runtime provides for. See section 11 of
        # `runtime/ONLYMAP-LICENSE.md` for what a report contains, and
        # `docs/privacy.md` for how we describe it to the person exporting.
    ]

    if projected:
        attributes.append(("crs", project.settings.map_crs))
        attributes.append(("crs-def", project.settings.map_crs_def))

    # Same guard as the basemap: an unknown preset would make the runtime
    # request a DEM it cannot resolve, and blank relief is worse than none.
    terrain = project.settings.terrain
    has_terrain = not projected and terrain != "none" and terrain in TERRAIN_PRESETS
    if has_terrain:
        attributes.append(("terrain", terrain))
        # The runtime replaces the basemap while terrain is on, so the chosen
        # imagery is restored by draping its raster twin over the surface.
        # basemap "none" stays untextured: the user chose no imagery, and
        # relief must not quietly add a network dependency they declined.
        texture = RASTER_TEXTURE_TEMPLATES.get(
            project.settings.basemap
            if project.settings.basemap in BASEMAP_PRESETS
            else BASEMAP
        )
        if texture is not None:
            attributes.append(("terrain-texture", texture))

    # Height is invisible from directly overhead. Tilting is therefore not a
    # style preference but the difference between the extrusion showing and the
    # map looking identical to a flat one - so it follows whatever raises the
    # scene, rather than being a separate control the user has to find.
    if not projected and (
        has_terrain
        or any(layer.elevation.is_set for layer in project.exportable_layers)
    ):
        attributes.append(("pitch", _number(EXTRUDED_PITCH)))

    if cap_verdict is not None and cap_verdict.license_key:
        attributes.append(("license-key", cap_verdict.license_key))

    # Only when something will actually be missing: `validate` mounts the
    # runtime's error panel, which explains the gap to the recipient. A clean
    # export carries no diagnostic badge.
    if cap_verdict is not None and cap_verdict.needs_runtime_validation:
        attributes.append(("validate", ""))
    elif any(
        layer.tiles is not None and layer.source_kind is SourceKind.SERVICE
        for layer in project.exportable_layers
    ):
        # A live WMS or WMTS layer can fail where no export can check it - a
        # service that refuses web pages (CORS), an error the service answers
        # instead of an image. The runtime reports each cause only while
        # validating; `silent` fires `om-validation-error` and leaves the page
        # as it is, so a map whose services all answer looks like any other.
        attributes.append(("validate", "silent"))

    sections = [
        f"{indent}<om-map",
        _attrs_to_string(attributes, inner),
        f"{indent}>",
    ]

    # First, before any layer or any `show-overlay`: behaviours dispatch in
    # document order, so these have to precede the shows to close the previous
    # popup rather than the one just opened.
    resets = build_popup_reset_behaviors(project, inner)
    if resets:
        sections.append(resets)

    for layer in project.exportable_layers:
        sections.append(
            build_layer_element(
                layer,
                inner,
                compress_data=compress_data,
                highlight_color=layer.highlight_color,
            )
        )
        popup = build_popup_elements(layer, inner)
        if popup:
            sections.append(popup)

    # Every label layer after every geometry layer, not interleaved: OnlyMap
    # stacks children in document order, so labels emitted next to their own
    # layer would be painted over by whatever draws above it.
    for layer in project.exportable_layers:
        labels = build_label_element(
            layer,
            inner,
            compress_data=compress_data,
            searchable=project.settings.show_search,
        )
        if labels:
            sections.append(labels)

    widgets = build_widget_elements(project, inner)
    if widgets:
        sections.append(widgets)

    sections.append(build_fallback_element(project, inner))
    sections.append(f"{indent}</om-map>")
    return "\n".join(sections)


def opening_camera(project: ExportProject) -> tuple[str, str]:
    """The `center` and `zoom` the map is written with, as attribute values.

    The page's opening-view script (`map.html`, filled by `opening_view_data`)
    refits this zoom to the window, and only while the attributes are still
    these, so a hand edit to either one stands.
    """
    if project.extent is None:
        return "[0.000000, 0.000000]", _number(2.0)
    center_lon, center_lat = project.extent.center
    zoom = _zoom_for_extent(project.extent.width_degrees)
    return f"[{center_lon:.6f}, {center_lat:.6f}]", _number(round(zoom, 2))


def opening_view_data(project: ExportProject) -> str:
    """What the page needs to open on the whole extent, as a JavaScript value.

    `null` without an extent. Otherwise the written camera, which the script
    refits only while the map still carries it, and the extent's longitude
    span and its south and north edges: the centre is the extent's middle, so
    the span is what has to fit either side of it.
    """
    extent = project.extent
    if extent is None:
        return "null"
    center, zoom = opening_camera(project)
    return json.dumps(
        {
            "center": center,
            "zoom": zoom,
            "lonSpan": round(extent.width_degrees, 6),
            "south": round(extent.south, 6),
            "north": round(extent.north, 6),
            "maxZoom": MAX_WEB_ZOOM,
        }
    )


def _zoom_for_extent(width_degrees: float) -> float:
    """The written zoom: the data's longitude span in one 512 px tile width.

    A first guess, not the opening view. It ignores the latitude span and the
    window, so the page refits it before the runtime starts (`map.html`): to
    the zoom that just shows the whole extent, on both axes, in the window the
    map is opened in. A zero-width extent - one point, or one meridian -
    starts at zoom 12, where one point stays.
    """
    if width_degrees <= 0:
        return 12.0
    zoom = math.log2(360.0 / width_degrees)
    return max(0.0, min(float(MAX_WEB_ZOOM), zoom))
