"""Manifest generation - pure, so it runs in CI without QGIS.

The most valuable test here is `TestAttributeContract`, which checks every
attribute we emit against `onlymapjs.html-data.json` shipped by the runtime. That
turns an upstream rename from a silently broken map into a failing build.

Copyright (C) 2026 NIKA
SPDX-License-Identifier: GPL-2.0-or-later
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import replace
from pathlib import Path
from typing import ClassVar

import pytest

from nika_onlymap_exporter.core.export_ir import (
    CategorySpec,
    Color,
    ElevationSpec,
    ExportLayer,
    ExportProject,
    ExportSettings,
    Extent,
    GeometryKind,
    GraduatedClassSpec,
    GroundSize,
    IconAtlasSpec,
    LabelingSpec,
    LayerTimeSpec,
    PopupFieldMode,
    PopupFieldSpec,
    PopupSpec,
    RasterSpec,
    RendererKind,
    RendererSpec,
    ScaleRange,
    SourceKind,
    SymbolSpec,
)
from nika_onlymap_exporter.core.license_policy import FreeTierPolicy
from nika_onlymap_exporter.core.manifest_builder import (
    TERRAIN_MAX_ZOOM,
    WIDGET_POSITIONS,
    build_label_element,
    build_layer_element,
    build_legend_widget,
    build_manifest,
    build_popup_elements,
    build_popup_reset_behaviors,
    build_raster_layer_element,
    build_widget_elements,
    collect_attributions,
    color_literal,
    dash_attribute,
    escape_attr,
    fill_expression,
    icon_expression,
    json_for_script,
    line_color_expression,
    needs_image_legend,
    numeric_expression,
    opening_view_data,
    terrain_note,
)

RED = Color(r=255, g=0, b=0)
BLUE = Color(r=0, g=0, b=255)
# HTML's own attributes, valid on any element; the schema lists OnlyMap's.
HTML_GLOBAL_ATTRIBUTES = frozenset({"class", "id", "style", "title", "hidden"})
WHITE = Color(r=255, g=255, b=255)
GEOJSON = {
    "type": "FeatureCollection",
    "features": [
        {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [1.0, 2.0]},
            "properties": {"name": "a", "kind": "civil"},
        }
    ],
}


def make_raster_layer(**overrides) -> ExportLayer:
    """A raster layer as `layer_reader` builds one: no geojson, a `RasterSpec`.

    Deliberately not `make_layer(raster=...)` - a raster is not a vector layer
    with extra fields, and a helper that started from the vector defaults would
    hide exactly the mistake these tests exist to catch.
    """
    defaults = dict(
        layer_id="dem",
        name="Elevation",
        geometry_kind=GeometryKind.RASTER,
        source_kind=SourceKind.FILE,
        popup=PopupSpec(enabled=False),
        raster=RasterSpec(
            path="/data/dem.tif",
            band_count=1,
            source_crs="EPSG:32631",
            pixel_width=2048,
            pixel_height=1024,
        ),
    )
    defaults.update(overrides)
    return ExportLayer(**defaults)


def make_layer(**overrides) -> ExportLayer:
    defaults = dict(
        layer_id="layer1",
        name="Test layer",
        geometry_kind=GeometryKind.POINT,
        source_kind=SourceKind.FILE,
        feature_count=1,
        geojson=GEOJSON,
        renderer=RendererSpec(
            kind=RendererKind.SINGLE, symbol=SymbolSpec(fill_color=RED)
        ),
        popup=PopupSpec(enabled=False),
    )
    defaults.update(overrides)
    return ExportLayer(**defaults)


def make_project(layers=None, **overrides) -> ExportProject:
    defaults = dict(
        title="Test map",
        layers=tuple([make_layer()] if layers is None else layers),
        extent=Extent(west=0.0, south=0.0, east=10.0, north=10.0),
    )
    defaults.update(overrides)
    return ExportProject(**defaults)


class TestColorLiteral:
    def test_opaque_colour_is_plain_hex(self) -> None:
        assert color_literal(RED) == "'#ff0000'"

    def test_translucent_colour_carries_alpha(self) -> None:
        assert color_literal(Color(r=255, g=0, b=0, a=0.5)) == "'#ff000080'"

    def test_missing_colour_falls_back(self) -> None:
        assert color_literal(None) == "'#888888'"


class TestFillExpression:
    def test_single_symbol_is_a_literal(self) -> None:
        renderer = RendererSpec(
            kind=RendererKind.SINGLE, symbol=SymbolSpec(fill_color=RED)
        )
        assert fill_expression(renderer, GeometryKind.POLYGON) == "'#ff0000'"

    def test_categorized_is_an_equality_ternary_chain(self) -> None:
        """The shape the legend renders as a category palette."""
        renderer = RendererSpec(
            kind=RendererKind.CATEGORIZED,
            field_name="kind",
            categories=(
                CategorySpec("civil", "Civil", SymbolSpec(fill_color=RED)),
                CategorySpec("military", "Military", SymbolSpec(fill_color=BLUE)),
            ),
        )
        expression = fill_expression(renderer, GeometryKind.POINT)
        assert expression.startswith("$kind == 'civil' ? '#ff0000'")
        assert "$kind == 'military' ? '#0000ff'" in expression
        # The trailing fallback becomes the legend's "other" row.
        assert expression.rstrip().endswith("'#888888cc'")

    def test_categorized_line_reads_the_stroke_color(self) -> None:
        """A line symbol's colour is its stroke; its fill is `None`.

        Reading only the fill exported every categorized line layer - an MRT
        network in official line colours, say - as the '#888888' placeholder.
        """
        renderer = RendererSpec(
            kind=RendererKind.CATEGORIZED,
            field_name="line",
            categories=(
                CategorySpec("NS", "North-South", SymbolSpec(stroke_color=RED)),
                CategorySpec("EW", "East-West", SymbolSpec(stroke_color=BLUE)),
            ),
        )
        expression = fill_expression(renderer, GeometryKind.LINE)
        assert "$line == 'NS' ? '#ff0000'" in expression
        assert "$line == 'EW' ? '#0000ff'" in expression
        assert "'#888888' :" not in expression

    def test_graduated_line_reads_the_stroke_color(self) -> None:
        """Same split as categorized: class colours must survive on lines."""
        renderer = RendererSpec(
            kind=RendererKind.GRADUATED,
            field_name="flow",
            classes=(
                GraduatedClassSpec(0.0, 50.0, "0-50", SymbolSpec(stroke_color=RED)),
                GraduatedClassSpec(50.0, 100.0, "50+", SymbolSpec(stroke_color=BLUE)),
            ),
        )
        expression = fill_expression(renderer, GeometryKind.LINE)
        assert (
            expression == "scale($flow, threshold, ['#ff0000', '#0000ff'], "
            "domain=[50.00000000000001])"
        )

    def test_categorized_marker_strokes_get_their_own_expression(self) -> None:
        """Per-class outline colours must survive - a categorized layer of
        white dots ringed in each class's colour exported ringed all in the
        first class's colour until 0.1.3."""
        renderer = RendererSpec(
            kind=RendererKind.CATEGORIZED,
            field_name="kind",
            categories=(
                CategorySpec(
                    "civil", "Civil", SymbolSpec(fill_color=WHITE, stroke_color=RED)
                ),
                CategorySpec(
                    "military",
                    "Military",
                    SymbolSpec(fill_color=WHITE, stroke_color=BLUE),
                ),
            ),
        )
        expression = line_color_expression(renderer, GeometryKind.POINT)
        assert "$kind == 'civil' ? '#ff0000'" in expression
        assert "$kind == 'military' ? '#0000ff'" in expression

    def test_uniform_marker_strokes_stay_a_literal(self) -> None:
        renderer = RendererSpec(
            kind=RendererKind.CATEGORIZED,
            field_name="kind",
            categories=(
                CategorySpec(
                    "civil", "Civil", SymbolSpec(fill_color=RED, stroke_color=BLUE)
                ),
                CategorySpec(
                    "military",
                    "Military",
                    SymbolSpec(fill_color=BLUE, stroke_color=BLUE),
                ),
            ),
        )
        assert line_color_expression(renderer, GeometryKind.POINT) == "'#0000ff'"

    def test_graduated_is_a_threshold_scale(self) -> None:
        """Threshold, not sequential - QGIS classes are discrete, not a ramp."""
        renderer = RendererSpec(
            kind=RendererKind.GRADUATED,
            field_name="pop",
            classes=(
                GraduatedClassSpec(0.0, 50.0, "0-50", SymbolSpec(fill_color=RED)),
                GraduatedClassSpec(50.0, 100.0, "50-100", SymbolSpec(fill_color=BLUE)),
            ),
        )
        expression = fill_expression(renderer, GeometryKind.POLYGON)
        assert (
            expression == "scale($pop, threshold, ['#ff0000', '#0000ff'], "
            "domain=[50.00000000000001])"
        )

    def test_a_rounded_line_carries_its_caps_and_joins(self) -> None:
        layer = make_layer(
            geometry_kind=GeometryKind.LINE,
            renderer=RendererSpec(
                kind=RendererKind.SINGLE,
                symbol=SymbolSpec(
                    stroke_color=RED,
                    stroke_width=2.0,
                    cap_rounded=True,
                    join_rounded=True,
                ),
            ),
        )
        element = build_layer_element(layer)
        assert 'line-cap-rounded="true"' in element
        assert 'line-joint-rounded="true"' in element

    def test_a_default_line_emits_no_cap_attributes(self) -> None:
        """A default QGIS line is square-capped and bevel-joined, like deck.gl."""
        layer = make_layer(
            geometry_kind=GeometryKind.LINE,
            renderer=RendererSpec(
                kind=RendererKind.SINGLE,
                symbol=SymbolSpec(stroke_color=RED, stroke_width=2.0),
            ),
        )
        element = build_layer_element(layer)
        assert "line-cap-rounded" not in element
        assert "line-joint-rounded" not in element

    def test_graduated_size_becomes_a_threshold_scale(self) -> None:
        """Graduated-by-size used to export every class at one radius."""
        renderer = RendererSpec(
            kind=RendererKind.GRADUATED,
            field_name="pop",
            classes=(
                GraduatedClassSpec(0.0, 50.0, "0-50", SymbolSpec(radius=4.0)),
                GraduatedClassSpec(50.0, 100.0, "50-100", SymbolSpec(radius=12.0)),
            ),
        )
        assert (
            numeric_expression(renderer, "radius")
            == "scale($pop, threshold, [4, 12], domain=[50.00000000000001])"
        )

    def test_categorized_size_becomes_a_ternary_chain(self) -> None:
        renderer = RendererSpec(
            kind=RendererKind.CATEGORIZED,
            field_name="kind",
            categories=(
                CategorySpec("civil", "Civil", SymbolSpec(radius=3.0)),
                CategorySpec("military", "Military", SymbolSpec(radius=9.0)),
            ),
        )
        expression = numeric_expression(renderer, "radius", fallback=5.0)
        assert expression == "$kind == 'civil' ? 3 : $kind == 'military' ? 9 : 5"

    def test_uniform_classes_stay_a_plain_scalar(self) -> None:
        """An expression yielding one number for every feature is pure noise."""
        renderer = RendererSpec(
            kind=RendererKind.GRADUATED,
            field_name="pop",
            classes=(
                GraduatedClassSpec(0.0, 50.0, "0-50", SymbolSpec(radius=4.0)),
                GraduatedClassSpec(50.0, 100.0, "50-100", SymbolSpec(radius=4.0)),
            ),
        )
        assert numeric_expression(renderer, "radius") is None

    def test_single_symbol_has_no_per_class_expression(self) -> None:
        renderer = RendererSpec(kind=RendererKind.SINGLE, symbol=SymbolSpec(radius=4.0))
        assert numeric_expression(renderer, "radius") is None

    def test_a_class_missing_the_value_falls_back_to_the_scalar(self) -> None:
        """Half an expression would draw the missing class at deck.gl's default."""
        renderer = RendererSpec(
            kind=RendererKind.GRADUATED,
            field_name="pop",
            classes=(
                GraduatedClassSpec(0.0, 50.0, "0-50", SymbolSpec(radius=4.0)),
                GraduatedClassSpec(50.0, 100.0, "50-100", SymbolSpec(radius=None)),
            ),
        )
        assert numeric_expression(renderer, "radius") is None

    def test_threshold_breaks_are_one_fewer_than_colours(self) -> None:
        """A d3 threshold scale takes N colours and N-1 interior breaks."""
        classes = tuple(
            GraduatedClassSpec(
                float(i * 10), float((i + 1) * 10), f"c{i}", SymbolSpec(fill_color=RED)
            )
            for i in range(4)
        )
        renderer = RendererSpec(
            kind=RendererKind.GRADUATED, field_name="v", classes=classes
        )
        expression = fill_expression(renderer, GeometryKind.POLYGON)
        colours = expression.count("'#")
        breaks = expression.split("domain=[")[1].rstrip("])").split(", ")
        assert colours == 4
        assert len(breaks) == 3

    def test_category_value_with_a_quote_is_escaped(self) -> None:
        renderer = RendererSpec(
            kind=RendererKind.CATEGORIZED,
            field_name="name",
            categories=(CategorySpec("O'Hare", "OHare", SymbolSpec(fill_color=RED)),),
        )
        assert "O\\'Hare" in fill_expression(renderer, GeometryKind.POINT)


class TestPopupFieldModes:
    """Each mode has to produce its own markup shape, or the choice is a no-op.

    The `*_WITH_DATA` behaviour itself is not testable here: emptiness is a
    per-feature fact and this markup is one template shared by every feature,
    so all these tests can assert is that the row is left *hideable* - the
    stylesheet the overlay carries does the rest.
    """

    @staticmethod
    def _row(mode: PopupFieldMode) -> str:
        layer = make_layer(
            popup=PopupSpec(
                enabled=True, fields=(PopupFieldSpec("name", alias="Name", mode=mode),)
            )
        )
        markup = build_popup_elements(layer)
        # Matched on the opening tag: the overlay also carries the stylesheet,
        # which names every one of these classes in its selectors.
        (row,) = [
            line.strip()
            for line in markup.splitlines()
            if '<div class="om-popup-row' in line
        ]
        return row

    def test_default_mode_markup_is_unchanged(self) -> None:
        """The default must stay byte-identical, or every artifact test churns."""
        assert self._row(PopupFieldMode.INLINE_WITH_DATA) == (
            '<div class="om-popup-row">'
            '<span class="om-popup-label">Name</span>'
            '<span class="om-popup-value">{{name}}</span></div>'
        )

    def test_no_label_emits_the_value_alone(self) -> None:
        row = self._row(PopupFieldMode.NO_LABEL)
        assert "om-popup-label" not in row
        assert '<span class="om-popup-value">{{name}}</span>' in row

    def test_header_modes_are_marked_for_stacked_layout(self) -> None:
        for mode in (PopupFieldMode.HEADER_ALWAYS, PopupFieldMode.HEADER_WITH_DATA):
            assert "om-popup-row-header" in self._row(mode)

    def test_always_modes_opt_out_of_empty_hiding(self) -> None:
        for mode in (
            PopupFieldMode.NO_LABEL,
            PopupFieldMode.INLINE_ALWAYS,
            PopupFieldMode.HEADER_ALWAYS,
        ):
            assert "om-popup-always" in self._row(mode)

    def test_with_data_modes_stay_hideable(self) -> None:
        for mode in (PopupFieldMode.INLINE_WITH_DATA, PopupFieldMode.HEADER_WITH_DATA):
            assert "om-popup-always" not in self._row(mode)

    def test_hidden_fields_produce_no_row_at_all(self) -> None:
        layer = make_layer(
            popup=PopupSpec(
                enabled=True,
                fields=(
                    PopupFieldSpec("name", mode=PopupFieldMode.HIDDEN),
                    PopupFieldSpec("kind", mode=PopupFieldMode.INLINE_ALWAYS),
                ),
            )
        )
        markup = build_popup_elements(layer)
        assert "{{name}}" not in markup
        assert "{{kind}}" in markup

    def test_every_visible_mode_still_interpolates_its_field(self) -> None:
        for mode in PopupFieldMode:
            if mode is PopupFieldMode.HIDDEN:
                continue
            assert "{{name}}" in self._row(mode)

    @pytest.mark.parametrize(
        "name",
        [
            "a<b",
            "R&D",
            'x</span><img src=x onerror="window.reviewSentinel=1">',
        ],
    )
    def test_a_field_name_is_text_in_the_popup_never_markup(self, name: str) -> None:
        """A drawing field keeps its raw name, and that name is the user's text."""
        from html.parser import HTMLParser

        class Tags(HTMLParser):
            def __init__(self) -> None:
                super().__init__()
                self.tags: list[str] = []
                self.attributes: list[str] = []

            def handle_starttag(self, tag: str, attrs: list) -> None:
                self.tags.append(tag)
                self.attributes += [key for key, _ in attrs]

        layer = make_layer(
            popup=PopupSpec(enabled=True, fields=(PopupFieldSpec(name, alias=None),))
        )
        parser = Tags()
        parser.feed(build_popup_elements(layer))
        assert "img" not in parser.tags
        assert "onerror" not in parser.attributes
        assert set(parser.tags) <= {"om-overlay", "style", "div", "span", "om-behavior"}


class TestLayerElement:
    def test_data_is_inline_as_a_direct_child(self) -> None:
        """`file://` blocks fetch of siblings, so a data URL cannot work."""
        markup = build_layer_element(make_layer())
        assert '<script type="application/json">' in markup
        assert "data=" not in markup

    def test_scale_visibility_is_the_any_layer_zoom_range(self) -> None:
        """Regression: it once emitted an attribute the runtime rejects.

        `visible-min-zoom`/`visible-max-zoom` are declared in the runtime's
        schema and map to deck.gl's TileLayer props. On the GeoJsonLayer we
        emit, the runtime logged `Unknown attribute ... likely a typo` in the
        recipient's console and showed the layer at every zoom regardless.
        `visible-zoom-range` is the runtime's own any-layer attribute.
        """
        layer = make_layer(
            scale_range=ScaleRange(min_scale=1_000_000, max_scale=1_000),
            visible_zoom_range=(8.21, 18.17),
        )
        markup = build_layer_element(layer)
        assert 'visible-zoom-range="[8.21, 18.17]"' in markup
        assert "visible-min-zoom" not in markup
        assert "visible-max-zoom" not in markup

    def test_a_layer_without_a_range_carries_none(self) -> None:
        markup = build_layer_element(make_layer())
        assert "zoom" not in markup

    def test_popup_layer_is_pickable_and_highlights(self) -> None:
        layer = make_layer(
            popup=PopupSpec(
                enabled=True,
                fields=(PopupFieldSpec("name", mode=PopupFieldMode.INLINE_WITH_DATA),),
            )
        )
        markup = build_layer_element(layer)
        assert 'pickable="true"' in markup
        assert 'auto-highlight="true"' in markup

    def test_hidden_layer_is_marked_invisible(self) -> None:
        assert 'visible="false"' in build_layer_element(make_layer(visible=False))

    def test_layer_name_is_escaped(self) -> None:
        markup = build_layer_element(make_layer(name='Roads & "Paths"'))
        assert "&amp;" in markup
        assert 'label="Roads &amp; &quot;Paths&quot;"' in markup


class TestManifest:
    def test_emits_no_basemap_and_leaves_telemetry_to_the_runtime_default(self) -> None:
        markup = build_manifest(make_project())
        assert 'basemap="none"' in markup
        # No `telemetry` attribute at all, so the runtime's default (on) applies -
        # exported maps send the anonymous usage report described in
        # `docs/privacy.md` unless the person exporting opts out.
        assert "telemetry" not in markup
        assert "map-id" not in markup

    def test_includes_a_fallback_for_previewers(self) -> None:
        markup = build_manifest(make_project())
        assert "<om-fallback>" in markup
        assert "needs JavaScript" in markup

    def test_widgets_are_on_by_default(self) -> None:
        markup = build_manifest(make_project())
        assert 'type="legend"' in markup
        assert 'type="zoom-controls"' in markup
        assert 'type="scale-bar"' in markup

    def test_the_measure_tool_is_on_by_default(self) -> None:
        markup = build_manifest(make_project())
        assert re.search(
            r'<om-widget type="measure" units="metric" order="\d+" '
            r'position="bottom-left"></om-widget>',
            markup,
        )

    @pytest.mark.parametrize("units", ["imperial", "nautical"])
    def test_the_measure_tool_measures_in_the_units_chosen(self, units) -> None:
        markup = build_manifest(
            make_project(settings=ExportSettings(measure_units=units))
        )
        assert f'<om-widget type="measure" units="{units}" ' in markup
        assert f'<om-widget type="scale-bar" units="{units}" ' in markup

    def test_the_scale_bar_keeps_the_units_without_the_measure_tool(self) -> None:
        markup = build_manifest(
            make_project(
                settings=ExportSettings(show_measure=False, measure_units="nautical")
            )
        )
        assert '<om-widget type="scale-bar" units="nautical" ' in markup
        assert 'type="measure"' not in markup

    def test_units_the_runtime_does_not_know_are_metric(self) -> None:
        """The runtime would ignore them and show metric anyway; saying so
        keeps the page honest about what it measures in."""
        markup = build_manifest(
            make_project(settings=ExportSettings(measure_units='x" onclick="y'))
        )
        assert '<om-widget type="measure" units="metric" ' in markup
        assert '<om-widget type="scale-bar" units="metric" ' in markup
        assert "onclick" not in markup

    def test_the_measure_tool_can_be_switched_off(self) -> None:
        markup = build_manifest(
            make_project(settings=ExportSettings(show_measure=False))
        )
        assert 'type="measure"' not in markup
        # Only that one: the rest of the chrome is unaffected.
        assert 'type="zoom-controls"' in markup
        assert 'type="scale-bar"' in markup

    def test_the_bottom_left_corner_narrows_upward(self) -> None:
        """Widest at the bottom: the slot stacks by `order`, lowest on top."""
        markup = build_manifest(
            make_project(
                settings=ExportSettings(basemap="positron", basemap_switcher=True)
            )
        )
        orders = {
            kind: int(re.search(rf'type="{kind}"[^>]*order="(\d+)"', markup).group(1))
            for kind in ("zoom-controls", "scale-bar", "basemap-switcher", "measure")
        }
        assert sorted(orders, key=orders.get) == [
            "zoom-controls",
            "scale-bar",
            "basemap-switcher",
            "measure",
        ]
        assert {WIDGET_POSITIONS[kind] for kind in orders} == {"bottom-left"}

    def test_widgets_can_be_switched_off(self) -> None:
        project = make_project(
            settings=ExportSettings(show_legend=False, show_scale_bar=False)
        )
        markup = build_manifest(project)
        assert 'type="legend"' not in markup
        assert 'type="scale-bar"' not in markup

    def test_layer_switcher_only_when_there_is_a_choice(self) -> None:
        one = build_manifest(make_project())
        assert 'type="layer-switcher"' not in one

        two = build_manifest(
            make_project([make_layer(layer_id="a"), make_layer(layer_id="b")])
        )
        assert 'type="layer-switcher"' in two

    def test_a_lone_layer_that_opens_switched_off_can_be_switched_on(self) -> None:
        """Without a switcher it would stay hidden for good: a layer QGIS
        does not draw now (switched off, or outside the time QGIS draws)."""
        markup = build_manifest(make_project([make_layer(visible=False)]))
        assert 'type="layer-switcher"' in markup

    def test_the_label_layer_is_named_after_its_own_layer(self) -> None:
        markup = build_manifest(
            make_project(
                [
                    make_layer(
                        name="Peaks",
                        labeling=LabelingSpec(enabled=True, field_name="name"),
                    )
                ]
            )
        )
        assert 'label="Peaks (labels)"' in markup

    def test_labels_count_towards_the_switcher(self) -> None:
        """A labelled layer emits a TextLayer the runtime lists and toggles.

        The count has to follow what reaches the map rather than what is in the
        project, or a one-layer labelled map gets no switcher while its legend
        lists both entries on the same screen.
        """
        labelled = build_manifest(
            make_project(
                [make_layer(labeling=LabelingSpec(enabled=True, field_name="name"))]
            )
        )
        assert 'type="TextLayer"' in labelled
        assert 'type="layer-switcher"' in labelled

    def test_an_unlabelled_lone_layer_still_has_no_switcher(self) -> None:
        markup = build_manifest(
            make_project([make_layer(labeling=LabelingSpec(enabled=False))])
        )
        assert 'type="layer-switcher"' not in markup

    def test_layers_keep_model_order(self) -> None:
        project = make_project(
            [make_layer(layer_id="bottom"), make_layer(layer_id="top")]
        )
        markup = build_manifest(project)
        assert markup.index('id="bottom"') < markup.index('id="top"')

    def test_camera_centres_on_the_extent(self) -> None:
        project = make_project(
            extent=Extent(west=10.0, south=40.0, east=20.0, north=50.0)
        )
        markup = build_manifest(project)
        assert 'center="[15.000000, 45.000000]"' in markup

    def test_antimeridian_extent_centres_on_the_data(self) -> None:
        project = make_project(
            extent=Extent(
                west=170.0,
                south=0.0,
                east=-170.0,
                north=10.0,
                crosses_antimeridian=True,
            )
        )
        markup = build_manifest(project)
        centre = re.search(r'center="\[([-0-9.]+),', markup)
        assert centre is not None
        # Near the dateline, not at longitude zero.
        assert abs(float(centre.group(1))) > 170.0

    def test_no_export_carries_the_runtime_error_panel(self) -> None:
        """Neither a clean project nor one over the caps mounts `validate`.

        The over-cap half used to assert the opposite. See
        `CapVerdict.needs_runtime_validation` for why it flipped: the panel's
        success badge sat on the legend of maps that had nothing wrong with them.
        """
        clean = make_project()
        verdict = FreeTierPolicy().evaluate(clean)
        assert "validate" not in build_manifest(clean, verdict)

        over_cap = make_project([make_layer(layer_id=f"l{i}") for i in range(6)])
        verdict = FreeTierPolicy().evaluate(over_cap)
        assert verdict.has_violations, "the breach is still detected"
        assert "validate" not in build_manifest(over_cap, verdict)


def find_onlymap_schema() -> Path | None:
    """Locate `onlymapjs.html-data.json`, the runtime's attribute contract.

    Not vendored into this repository: it ships inside the separately-licensed
    OnlyMap package, and copying it here would put licensed material in a GPL
    tree for no benefit. Instead it is discovered, with an env var for anyone
    whose checkout differs.

    Once the plugin carries the runtime (the `RuntimeProvider` work), this should
    read the schema from whatever that provides, and the discovery below goes
    away.
    """
    override = os.environ.get("ONLYMAP_HTML_DATA")
    if override:
        path = Path(override)
        return path if path.exists() else None

    # Order matters, and the pinned build wins. A local mirror checkout is
    # whatever someone last pulled: `~/Nika/onlymap-js` was three releases behind
    # when `selection-type` was adopted, so it reported a real 0.6.1 attribute as
    # absent from the schema. Checking the *pinned* runtime first is the same
    # rule that applies to reading the bundle - verify against what the export
    # will actually run, never against the dev tree.
    runtime_dir = os.environ.get("ONLYMAP_RUNTIME_DIR")
    candidates = [
        *([Path(runtime_dir) / "onlymapjs.html-data.json"] if runtime_dir else []),
        Path.home() / "Nika/onlymap-js/onlymapjs.html-data.json",
        Path.home()
        / "Nika/nika-agent/node_modules/@nika-js/onlymap/onlymapjs.html-data.json",
        Path("node_modules/@nika-js/onlymap/onlymapjs.html-data.json"),
    ]
    return next((c for c in candidates if c.exists()), None)


@pytest.fixture(scope="module")
def known_attributes() -> dict[str, set[str]]:
    schema = find_onlymap_schema()
    if schema is None:
        pytest.skip(
            "onlymapjs.html-data.json not found - set ONLYMAP_HTML_DATA to run "
            "the attribute-contract tests"
        )
    data = json.loads(schema.read_text())
    return {
        tag["name"]: {a["name"] for a in tag.get("attributes", [])}
        for tag in data["tags"]
    }


class TestLegendSwatch:
    """The legend reads `color`, not the accessor expression.

    Its swatch source is `layer.color ?? <derived legend entry> ?? "#999"`. A
    single symbol compiles to a bare colour literal, which it cannot pull
    structure from - so without the shorthand every single-symbol layer showed
    a grey swatch next to correctly-coloured geometry.
    """

    # `get-fill-color` ends in the same six characters, so the shorthand has to
    # be matched as a whole attribute rather than as a substring.
    SHORTHAND = re.compile(r'(?<![-\w])color="([^"]+)"')

    def test_a_single_symbol_layer_carries_the_shorthand(self) -> None:
        match = self.SHORTHAND.search(build_layer_element(make_layer()))
        assert match is not None
        assert match.group(1) == "#ff0000"

    def test_a_line_layer_uses_its_stroke(self) -> None:
        layer = make_layer(
            geometry_kind=GeometryKind.LINE,
            renderer=RendererSpec(
                kind=RendererKind.SINGLE, symbol=SymbolSpec(stroke_color=BLUE)
            ),
        )
        match = self.SHORTHAND.search(build_layer_element(layer))
        assert match is not None
        assert match.group(1) == "#0000ff"

    def test_a_categorized_layer_does_not_carry_it(self) -> None:
        """Its derived entries are richer than one colour; this would win."""
        layer = make_layer(
            renderer=RendererSpec(
                kind=RendererKind.CATEGORIZED,
                field_name="kind",
                categories=(
                    CategorySpec("civil", "Civil", SymbolSpec(fill_color=RED)),
                ),
            )
        )
        assert self.SHORTHAND.search(build_layer_element(layer)) is None


class TestPopupTrigger:
    def test_click_is_the_default(self) -> None:
        layer = make_layer(
            popup=PopupSpec(enabled=True, fields=(PopupFieldSpec("name"),))
        )
        assert 'on="click"' in build_popup_elements(layer)

    def test_hover_replaces_click_rather_than_adding_to_it(self) -> None:
        """Both bound at once leaves a click on an open popup doing nothing."""
        layer = make_layer(
            popup=PopupSpec(enabled=True, fields=(PopupFieldSpec("name"),))
        )
        markup = build_popup_elements(layer, hover=True)
        assert 'on="hover"' in markup
        assert 'on="click"' not in markup


class TestWidgetPositions:
    """The one place a value is asserted, not just an attribute name.

    The schema documents eight logical slots plus four legacy corner aliases,
    but the shipped runtime implements only the corners - it looks `position`
    up in a four-entry table and silently falls back to `top-left`. Emitting
    `top-end` therefore does not place the legend on the right; it stacks every
    widget in one corner, on top of each other. The schema alone cannot catch
    that, which is why these values are pinned here.
    """

    RUNTIME_CORNERS = frozenset(
        {"top-left", "top-right", "bottom-left", "bottom-right"}
    )

    def test_every_position_is_one_the_runtime_implements(self) -> None:
        assert set(WIDGET_POSITIONS.values()) <= self.RUNTIME_CORNERS

    def test_the_manifest_only_emits_those_corners(self) -> None:
        markup = build_manifest(
            make_project([make_layer(), make_layer(layer_id="second")])
        )
        emitted = re.findall(r'<om-widget[^>]*position="([^"]+)"', markup)
        assert emitted, "the default export should carry widgets"
        assert set(emitted) <= self.RUNTIME_CORNERS

    def test_the_chrome_does_not_all_land_in_one_corner(self) -> None:
        """The actual defect: four widgets, one corner, piled up."""
        markup = build_manifest(
            make_project([make_layer(), make_layer(layer_id="second")])
        )
        emitted = re.findall(r'<om-widget[^>]*position="([^"]+)"', markup)
        assert len(set(emitted)) >= 3

    def test_the_legend_and_the_credit_chip_do_not_share_a_corner(self) -> None:
        """`map.html` pins the credit component to the bottom-right."""
        assert WIDGET_POSITIONS["legend"] != "bottom-right"
        assert "bottom-right" not in set(WIDGET_POSITIONS.values())

    def test_the_legend_drops_its_heading_when_the_caption_shows_the_title(
        self,
    ) -> None:
        """Otherwise the title is on screen twice, which testing found."""
        from nika_onlymap_exporter.core.export_ir import ExportSettings

        markup = build_manifest(
            make_project([make_layer()], settings=ExportSettings(show_title=True))
        )
        legend = re.search(r'<om-widget type="legend"[^>]*>', markup)
        assert legend is not None, "the legend should still be emitted"
        assert "title=" not in legend.group(0)

    def test_the_legend_keeps_its_heading_when_the_caption_is_off(self) -> None:
        """With no caption the legend is the only thing that can name the map."""
        from nika_onlymap_exporter.core.export_ir import ExportSettings

        markup = build_manifest(
            make_project([make_layer()], settings=ExportSettings(show_title=False))
        )
        legend = re.search(r'<om-widget type="legend"[^>]*>', markup)
        assert legend is not None
        assert "title=" in legend.group(0)


class TestRasterLayer:
    """`<om-layer type="COGLayer">` for a georeferenced raster.

    Before this the reader returned `None` for every raster and the layer left
    the map entirely, with a fidelity note as its only trace. The tests here
    pin the two things that made that worth changing: the element exists, and
    it carries nothing the runtime does not understand.
    """

    def test_a_raster_becomes_a_cog_layer(self) -> None:
        markup = build_layer_element(make_raster_layer())
        assert 'type="COGLayer"' in markup
        assert 'src="/data/dem.tif"' in markup
        assert 'label="Elevation"' in markup

    def test_it_carries_no_vector_styling(self) -> None:
        """A raster has no symbology, so none of the accessors may appear -
        `get-fill-color` on a COGLayer is an attribute the runtime rejects."""
        markup = build_layer_element(make_raster_layer())
        for attribute in (
            "get-fill-color",
            "get-line-color",
            "get-line-width",
            "point-type",
            "pickable",
            "color=",
        ):
            assert attribute not in markup

    def test_it_has_no_data_payload(self) -> None:
        """The pixels are referenced, not inlined. A `<script>` child would be
        an empty JSON body the runtime would try to parse as features."""
        markup = build_layer_element(make_raster_layer())
        assert "<script" not in markup
        assert markup.rstrip().endswith("></om-layer>")

    def test_packaged_src_wins_over_the_source_path(self) -> None:
        """Packaging rewrites `src` to whatever the artifact actually carries;
        the on-disk path stays in the model for the converter to read."""
        layer = make_raster_layer(
            raster=RasterSpec(path="/data/dem.tif", src="./dem_cog.tif")
        )
        markup = build_raster_layer_element(layer, layer.raster)
        assert 'src="./dem_cog.tif"' in markup
        assert "/data/dem.tif" not in markup

    def test_the_contrast_stretch_is_emitted_as_a_pair(self) -> None:
        layer = make_raster_layer(
            raster=RasterSpec(path="/d.tif", rescale_min=0.0, rescale_max=3200.0)
        )
        markup = build_raster_layer_element(layer, layer.raster)
        assert 'min="0"' in markup
        assert 'max="3200"' in markup

    def test_half_a_stretch_is_emitted_as_none(self) -> None:
        """rescaleMin and rescaleMax are a pair: one alone leaves the other at
        a default unrelated to this raster and restretches the image."""
        layer = make_raster_layer(
            raster=RasterSpec(path="/d.tif", rescale_min=0.0, rescale_max=None)
        )
        markup = build_raster_layer_element(layer, layer.raster)
        assert 'min="' not in markup
        assert 'max="' not in markup

    def test_nodata_is_emitted_when_the_source_masks_a_value(self) -> None:
        layer = make_raster_layer(raster=RasterSpec(path="/d.tif", nodata=-9999.0))
        assert 'nodata="-9999"' in build_raster_layer_element(layer, layer.raster)

    def test_opacity_and_visibility_match_the_vector_path(self) -> None:
        layer = make_raster_layer(opacity=0.25, visible=False)
        markup = build_raster_layer_element(layer, layer.raster)
        assert 'opacity="0.25"' in markup
        assert 'visible="false"' in markup

    def test_an_opaque_visible_raster_emits_neither(self) -> None:
        layer = make_raster_layer()
        markup = build_raster_layer_element(layer, layer.raster)
        assert "opacity=" not in markup
        assert "visible=" not in markup

    def test_scale_visibility_is_emitted_as_on_vectors(self) -> None:
        """Parity with vectors: the zoom range is valid on any layer type."""
        layer = make_raster_layer(
            scale_range=ScaleRange(min_scale=1e6, max_scale=1e3),
            visible_zoom_range=(8.21, 18.17),
        )
        markup = build_raster_layer_element(layer, layer.raster)
        assert 'visible-zoom-range="[8.21, 18.17]"' in markup

    def test_a_raster_reaches_the_manifest_in_draw_order(self) -> None:
        """Document order is draw order, so a raster under a vector layer in
        QGIS has to come out first - the classic upside-down-map bug."""
        markup = build_manifest(
            make_project([make_raster_layer(), make_layer(layer_id="roads")])
        )
        assert markup.index('id="dem"') < markup.index('id="roads"')

    def test_a_raster_only_project_is_exportable(self) -> None:
        """`exportable_layers` used to mean "has geojson", which dropped every
        raster before the manifest ever saw it."""
        project = make_project([make_raster_layer()])
        assert project.is_exportable
        assert 'type="COGLayer"' in build_manifest(project)

    def test_a_raster_produces_no_label_or_popup_element(self) -> None:
        markup = build_manifest(make_project([make_raster_layer()]))
        assert "TextLayer" not in markup
        assert "om-overlay" not in markup


class TestRasterSpec:
    """The model's own invariants, independent of any markup."""

    def test_a_vector_layer_is_not_a_raster(self) -> None:
        assert make_layer().is_raster is False
        assert make_raster_layer().is_raster is True

    def test_the_reference_falls_back_to_the_source_path(self) -> None:
        """A manifest built before packaging resolves `src` points somewhere
        visibly wrong rather than nowhere at all."""
        assert RasterSpec(path="/d.tif").reference == "/d.tif"
        assert RasterSpec(path="/d.tif", src="./x.tif").reference == "./x.tif"

    def test_cog_detection_starts_unanswered(self) -> None:
        """`None`, not `False`: the reader has no GDAL and must not claim to
        know. `packaging/raster_cog.is_cog` fills it in."""
        assert RasterSpec(path="/d.tif").is_cog is None

    def test_the_snapshot_is_json_ready_and_ordered(self) -> None:
        snapshot = make_raster_layer().snapshot()
        assert snapshot["geometryKind"] == "raster"
        assert snapshot["raster"]["path"] == "/data/dem.tif"
        assert snapshot["raster"]["isCog"] is None
        assert json.dumps(snapshot)

    def test_a_vector_snapshot_carries_a_null_raster(self) -> None:
        assert make_layer().snapshot()["raster"] is None


class TestAttributeContract:
    """Every attribute we emit must exist in the runtime's own schema.

    `onlymapjs.html-data.json` enumerates all eight elements and their
    attributes. Checking against it turns an upstream rename into a failing
    build here, rather than a map that silently ignores an attribute.
    """

    def test_every_emitted_attribute_exists(self, known_attributes) -> None:
        project = make_project(
            [
                make_layer(
                    layer_id="styled",
                    scale_range=ScaleRange(min_scale=1_000_000, max_scale=1_000),
                    visible_zoom_range=(8.21, 18.17),
                    opacity=0.5,
                    visible=False,
                    renderer=RendererSpec(
                        kind=RendererKind.SINGLE,
                        symbol=SymbolSpec(
                            fill_color=RED,
                            stroke_color=BLUE,
                            stroke_width=2.0,
                            radius=5.0,
                        ),
                    ),
                    popup=PopupSpec(enabled=True, fields=(PopupFieldSpec("name"),)),
                ),
                # A labelled layer too, so the companion TextLayer's attributes
                # are checked against the schema rather than assumed.
                make_layer(
                    layer_id="labelled",
                    labeling=LabelingSpec(
                        enabled=True,
                        field_name="name",
                        font_family="Inter",
                        font_size=14.0,
                        color=RED,
                        halo_color=BLUE,
                        halo_width=1.5,
                        character_set="Zü",
                    ),
                ),
                # And a raised one, so `extruded`, `get-elevation`, `wireframe`
                # and the map's `pitch` are checked too.
                make_layer(
                    layer_id="raised",
                    geometry_kind=GeometryKind.POLYGON,
                    elevation=ElevationSpec(
                        extruded=True, height_field="height", wireframe=True
                    ),
                ),
            ],
            settings=ExportSettings(terrain="terrarium"),
        )
        markup = build_manifest(project)

        unknown: list[str] = []
        for element, attributes in re.findall(r"<(om-[a-z]+)\b([^>]*)>", markup):
            for name in re.findall(r'(?:^|\s)([a-z][a-z0-9-]*)="', attributes):
                # HTML's own attributes, which every element has and the
                # runtime does not read: the search widget's class, style
                # and data-layers (`build_search_widget`).
                if name in HTML_GLOBAL_ATTRIBUTES or name.startswith("data-"):
                    continue
                if name not in known_attributes.get(element, set()):
                    unknown.append(f"{element}[{name}]")

        assert not unknown, f"attributes absent from the OnlyMap schema: {unknown}"

    def test_every_element_we_emit_exists(self, known_attributes) -> None:
        markup = build_manifest(make_project())
        for element in set(re.findall(r"<(om-[a-z]+)", markup)):
            assert element in known_attributes, f"{element} is not an OnlyMap element"


class TestRepresentativeSymbol:
    """Regression: categorized and graduated layers lost width and radius.

    `renderer.symbol` is None for those kinds, so reading it directly meant the
    layer drew at defaults with nothing reporting why - the exact class of
    silent symbology loss this project exists to avoid.
    """

    STYLED = SymbolSpec(fill_color=RED, stroke_width=3.0, radius=8.0)

    def test_single_symbol_is_its_own_representative(self) -> None:
        renderer = RendererSpec(kind=RendererKind.SINGLE, symbol=self.STYLED)
        assert renderer.representative_symbol is self.STYLED

    def test_categorized_uses_its_first_class(self) -> None:
        renderer = RendererSpec(
            kind=RendererKind.CATEGORIZED,
            field_name="k",
            categories=(CategorySpec("a", "A", self.STYLED),),
        )
        assert renderer.representative_symbol is self.STYLED

    def test_graduated_uses_its_first_class(self) -> None:
        renderer = RendererSpec(
            kind=RendererKind.GRADUATED,
            field_name="v",
            classes=(GraduatedClassSpec(0.0, 1.0, "a", self.STYLED),),
        )
        assert renderer.representative_symbol is self.STYLED

    def test_unsupported_renderer_has_none(self) -> None:
        assert RendererSpec(kind=RendererKind.UNSUPPORTED).representative_symbol is None

    def test_categorized_point_layer_keeps_radius_and_width(self) -> None:
        renderer = RendererSpec(
            kind=RendererKind.CATEGORIZED,
            field_name="k",
            categories=(CategorySpec("a", "A", self.STYLED),),
        )
        markup = build_layer_element(make_layer(renderer=renderer))
        assert "get-point-radius=" in markup
        assert "get-line-width=" in markup

    def test_graduated_polygon_layer_keeps_stroke_width(self) -> None:
        renderer = RendererSpec(
            kind=RendererKind.GRADUATED,
            field_name="v",
            classes=(GraduatedClassSpec(0.0, 1.0, "a", self.STYLED),),
        )
        layer = make_layer(geometry_kind=GeometryKind.POLYGON, renderer=renderer)
        assert "get-line-width=" in build_layer_element(layer)


class TestGroundSizes:
    """Sizes given on the ground are emitted in the runtime's ground units."""

    @staticmethod
    def _graduated(*symbols: SymbolSpec) -> RendererSpec:
        return RendererSpec(
            kind=RendererKind.GRADUATED,
            field_name="v",
            classes=tuple(
                GraduatedClassSpec(float(i), float(i + 1), str(i), symbol)
                for i, symbol in enumerate(symbols)
            ),
        )

    def test_a_radius_and_width_on_the_ground_are_in_meters(self) -> None:
        symbol = SymbolSpec(
            fill_color=RED,
            radius=9.0,
            radius_ground=GroundSize(50.0, "meters"),
            stroke_width=2.0,
            stroke_width_ground=GroundSize(10.0, "meters"),
        )
        markup = build_layer_element(
            make_layer(renderer=RendererSpec(kind=RendererKind.SINGLE, symbol=symbol))
        )
        assert 'get-point-radius="50"' in markup
        assert 'point-radius-units="meters"' in markup
        assert 'get-line-width="10"' in markup
        assert 'line-width-units="meters"' in markup

    def test_each_size_keeps_its_own_unit(self) -> None:
        """A radius on the ground and a stroke in millimetres, on one marker."""
        symbol = SymbolSpec(
            fill_color=RED,
            radius=9.0,
            radius_ground=GroundSize(50.0, "meters"),
            stroke_width=2.0,
        )
        markup = build_layer_element(
            make_layer(renderer=RendererSpec(kind=RendererKind.SINGLE, symbol=symbol))
        )
        assert 'point-radius-units="meters"' in markup
        assert 'get-line-width="2"' in markup
        assert 'line-width-units="pixels"' in markup

    def test_web_mercator_sizes_keep_their_small_digits(self) -> None:
        symbol = SymbolSpec(
            fill_color=RED,
            radius=4.0,
            radius_ground=GroundSize(0.00063883, "common"),
        )
        markup = build_layer_element(
            make_layer(renderer=RendererSpec(kind=RendererKind.SINGLE, symbol=symbol))
        )
        assert 'get-point-radius="0.00063883"' in markup
        assert 'point-radius-units="common"' in markup

    def test_classes_on_the_ground_get_a_per_class_expression(self) -> None:
        classes = [
            SymbolSpec(
                fill_color=RED,
                radius=3.0 * (i + 1),
                radius_ground=GroundSize(10.0 * (i + 1), "meters"),
            )
            for i in range(2)
        ]
        markup = build_layer_element(make_layer(renderer=self._graduated(*classes)))
        assert 'point-radius-units="meters"' in markup
        assert re.search(r'get-point-radius="[^"]*10[^"]*20', markup)

    def test_classes_in_different_units_keep_their_pixel_sizes(self) -> None:
        """One `*-units` per layer: a mix cannot be emitted on the ground."""
        classes = [
            SymbolSpec(
                fill_color=RED, radius=3.0, radius_ground=GroundSize(10.0, "meters")
            ),
            SymbolSpec(fill_color=RED, radius=6.0),
        ]
        markup = build_layer_element(make_layer(renderer=self._graduated(*classes)))
        assert 'point-radius-units="pixels"' in markup
        assert "meters" not in markup

    def test_an_icon_layer_sizes_its_icons_on_the_ground(self) -> None:
        symbol = SymbolSpec(
            icon_name="i0",
            icon_size=20.0,
            icon_size_ground=GroundSize(140.0, "meters"),
        )
        layer = make_layer(
            renderer=RendererSpec(kind=RendererKind.SINGLE, symbol=symbol),
            icon_atlas=IconAtlasSpec(
                data_uri="data:image/png;base64,AAAA", mapping={"i0": {}}
            ),
        )
        markup = build_layer_element(layer)
        assert 'get-icon-size="140"' in markup
        assert 'icon-size-units="meters"' in markup


class TestTemplateTokenSafety:
    """Regression: sequential token replacement could inject the runtime.

    Replacing tokens one after another rescans already-inserted content, so a
    layer named `@RUNTIME_JS@` had five megabytes of library pasted into its
    label. A single-pass substitution can only match the template's own tokens.
    """

    def test_layer_named_like_a_token_is_left_alone(self, tmp_path) -> None:
        from nika_onlymap_exporter.packaging.runtime_manager import (
            RuntimeBundle,
            sha256_of,
        )
        from nika_onlymap_exporter.writers.onlymap_writer import OnlyMapWriter

        class FakeRuntime:
            def load(self) -> RuntimeBundle:
                js = b"/* RUNTIME BODY */"
                return RuntimeBundle(
                    javascript=js, css=b"", version="t", sha256=sha256_of(js)
                )

        hostile = make_project([make_layer(name="@RUNTIME_JS@")])
        result = OnlyMapWriter(runtime_provider=FakeRuntime()).write(
            hostile, tmp_path, compress=False
        )
        html = result.entry_path.read_text()

        # The label keeps the literal text; the runtime appears exactly once.
        assert 'label="@RUNTIME_JS@"' in html
        assert html.count("/* RUNTIME BODY */") == 1


class TestScriptEmbeddingSafety:
    """Regression: a feature attribute could close the inline JSON block.

    `json.dumps` leaves `<` literal, so a value containing `</script>` ended the
    script element early - breaking the map, and turning the rest of the
    attribute into live markup. Reachable with ordinary QGIS data.
    """

    HOSTILE: ClassVar[dict] = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [0.0, 0.0]},
                "properties": {"note": "</script><img src=x onerror=alert(1)>"},
            }
        ],
    }

    def test_closing_tag_cannot_survive(self) -> None:
        payload = json_for_script(self.HOSTILE)
        assert "</script>" not in payload
        assert "<" not in payload

    def test_escaping_round_trips(self) -> None:
        """The data must be unchanged for the map that reads it."""
        assert json.loads(json_for_script(self.HOSTILE)) == self.HOSTILE

    def test_javascript_line_terminators_are_escaped(self) -> None:
        """U+2028/9 are legal in JSON strings but break JavaScript source.

        Written as escape sequences, not literals: the characters are
        invisible in an editor, which is precisely why they cause trouble.
        """
        line_sep, para_sep = "\u2028", "\u2029"
        original = f"x{line_sep}y{para_sep}z"
        payload = json_for_script({"a": original})

        # The raw characters must not reach the script body...
        assert line_sep not in payload
        assert para_sep not in payload
        # ...but the data is unchanged for whatever reads it back.
        assert json.loads(payload)["a"] == original

    def test_a_hostile_layer_produces_a_well_formed_element(self) -> None:
        markup = build_layer_element(make_layer(geojson=self.HOSTILE))
        # Exactly one opening and one closing script tag for the data block.
        assert markup.count("<script") == 1
        assert markup.count("</script>") == 1


class TestAttributeEscaping:
    def test_single_quotes_stay_readable(self) -> None:
        """Accessors are full of single quotes; entities make them unreadable."""
        assert escape_attr("$k == 'a' ? 'b' : 'c'") == "$k == 'a' ? 'b' : 'c'"

    def test_double_quotes_are_escaped(self) -> None:
        assert escape_attr('say "hi"') == "say &quot;hi&quot;"

    def test_markup_characters_are_escaped(self) -> None:
        assert escape_attr("a & b <c>") == "a &amp; b &lt;c&gt;"

    def test_a_layer_name_cannot_inject_an_attribute(self) -> None:
        markup = build_layer_element(make_layer(name='" onload="evil()'))
        assert 'onload="evil()' not in markup
        assert "&quot;" in markup


class TestLabelLayer:
    """Labels were translated into `LabelingSpec` and then dropped.

    The reader built the spec - font, colour, halo, character set - and the
    manifest builder never referenced it, so a labelled QGIS project exported to
    a map with no labels and nothing in the fidelity report saying so.
    """

    LABELLED: ClassVar[dict] = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [1.0, 2.0]},
                "properties": {"name": "Alpha"},
            }
        ],
    }

    def labelled_layer(self, **labeling_overrides) -> ExportLayer:
        defaults = dict(enabled=True, field_name="name")
        defaults.update(labeling_overrides)
        return make_layer(geojson=self.LABELLED, labeling=LabelingSpec(**defaults))

    def test_an_unlabelled_layer_emits_no_text_layer(self) -> None:
        assert build_label_element(make_layer()) == ""

    def test_a_labelled_layer_emits_a_text_layer(self) -> None:
        markup = build_label_element(self.labelled_layer())
        assert 'type="TextLayer"' in markup
        assert 'get-text="$label"' in markup

    def test_the_text_layer_is_told_where_the_text_goes(self) -> None:
        """Regression: every release up to 0.1.3 drew no labels at all.

        A bare TextLayer reads `getPosition` off each row, and a row here is a
        GeoJSON Feature. Without this the accessor returns `undefined`, every
        label is positioned at nowhere, and the layer renders empty - with no
        console error and the layer still listed in the switcher and legend.
        `tests/browser` counts the glyph pixels; this catches it for free.
        """
        markup = build_label_element(self.labelled_layer())
        assert 'get-position="$geometry.coordinates"' in markup

    def test_placement_quadrant_becomes_anchor_and_baseline(self) -> None:
        """QGIS "above left" pins the text's end and bottom to the point."""
        markup = build_label_element(
            self.labelled_layer(anchor="end", baseline="bottom")
        )
        assert "get-text-anchor=\"'end'\"" in markup
        assert "get-alignment-baseline=\"'bottom'\"" in markup

    def test_a_centred_label_emits_no_placement_noise(self) -> None:
        markup = build_label_element(self.labelled_layer())
        assert "get-text-anchor" not in markup
        assert "get-alignment-baseline" not in markup

    def test_offset_rotation_and_weight_are_carried(self) -> None:
        markup = build_label_element(
            self.labelled_layer(offset_x=4.0, offset_y=-2.0, rotation=45.0, bold=True)
        )
        assert 'get-pixel-offset="[4, -2]"' in markup
        assert 'get-angle="45"' in markup
        assert 'font-weight="bold"' in markup

    def test_label_background_needs_its_flag(self) -> None:
        """Colour and padding are ignored silently without background."""
        markup = build_label_element(
            self.labelled_layer(
                background_color=Color(r=255, g=255, b=255),
                background_padding=(3.0, 2.0),
            )
        )
        assert 'background="true"' in markup
        assert "get-background-color=\"'#ffffff'\"" in markup
        assert 'background-padding="[3, 2]"' in markup

    # The composite-layer spellings. A GeoJsonLayer draws labels through an
    # internal TextLayer and prefixes these to keep them apart from its own fill
    # and line props; a standalone TextLayer takes the plain names. Every one of
    # these was emitted at some point, and none of them failed loudly - an
    # unknown attribute is dropped with a console warning, so labels quietly
    # came out in deck.gl's defaults: black, 32px, no halo, and sized in metres
    # rather than pixels, which is the "labels balloon as you zoom" bug.
    COMPOSITE_SPELLINGS: ClassVar[tuple[str, ...]] = (
        "get-text-color",
        "get-text-size",
        "text-size-units",
        "text-font-family",
        "text-font-weight",
        "text-outline-color",
        "text-outline-width",
        "get-text-alignment-baseline",
        "get-text-pixel-offset",
        "get-text-angle",
        "text-background",
        "get-text-background-color",
        "text-background-padding",
        "text-character-set",
    )

    def test_no_label_attribute_uses_the_composite_spelling(self) -> None:
        """The attribute-contract test cannot catch this on its own.

        `onlymapjs.html-data.json` lists every attribute against `om-layer` as
        one flat set, because a composite layer legitimately accepts the
        prefixed names. So each of these IS a real OnlyMap attribute, just not
        one a standalone TextLayer honours - which is exactly why the contract
        test passed while every label rendered unstyled.
        """
        markup = build_label_element(
            self.labelled_layer(
                font_family="Inter",
                bold=True,
                halo_width=2.0,
                halo_color=Color(r=255, g=255, b=255),
                anchor="end",
                baseline="bottom",
                offset_x=4.0,
                offset_y=-2.0,
                rotation=45.0,
                background_color=Color(r=0, g=0, b=0),
                background_padding=(3.0, 2.0),
                character_set="Alpha",
            )
        )

        for spelling in self.COMPOSITE_SPELLINGS:
            assert f'{spelling}="' not in markup, (
                f"{spelling} is a composite-layer prop name; a standalone "
                "TextLayer drops it silently and renders the default instead"
            )

    def test_a_fully_styled_label_carries_every_setting(self) -> None:
        """The positive half: each QGIS setting reaches deck.gl's own prop."""
        markup = build_label_element(
            self.labelled_layer(
                font_family="Inter",
                bold=True,
                halo_width=2.0,
                halo_color=Color(r=255, g=255, b=255),
                background_color=Color(r=0, g=0, b=0),
            )
        )

        for expected in (
            'get-color="',
            'get-size="',
            'size-units="pixels"',
            'font-family="Inter"',
            'font-weight="bold"',
            'background="true"',
            'get-background-color="',
        ):
            assert expected in markup, f"{expected} missing from the label layer"

    def test_the_text_layer_carries_only_label_points(self) -> None:
        """Not the source geometry: that would embed the data twice."""
        markup = build_label_element(self.labelled_layer())
        payload = json.loads(
            markup.split('<script type="application/json">')[1].split("</script>")[0]
        )

        (label_feature,) = payload["features"]
        assert label_feature["geometry"] == {
            "type": "Point",
            "coordinates": [1.0, 2.0],
        }
        assert label_feature["properties"] == {"label": "Alpha"}

    def test_labels_are_not_pickable(self) -> None:
        """A pickable text layer swallows the clicks meant for the geometry."""
        markup = build_label_element(self.labelled_layer())
        assert "pickable" not in markup

    def test_font_size_is_in_pixels(self) -> None:
        """In metres, labels balloon on zoom-in and vanish on zoom-out."""
        markup = build_label_element(self.labelled_layer(font_size=18.0))
        assert 'get-size="18"' in markup
        assert 'size-units="pixels"' in markup

    def test_a_qgis_buffer_becomes_a_box_behind_the_text(self) -> None:
        """Not deck.gl's outline: at label sizes the runtime draws outlined
        text with the colours swapped inside the glyphs - pale letters with a
        dark fringe, unreadable on imagery. A soft box in the buffer colour
        keeps the text legible on anything."""
        markup = build_label_element(
            self.labelled_layer(halo_width=2.0, halo_color=BLUE)
        )
        assert 'background="true"' in markup
        assert "get-background-color=\"'#0000ffcc'\"" in markup
        assert "outline-width" not in markup
        assert "font-settings" not in markup

    def test_a_boxed_label_on_a_point_sits_above_its_marker(self) -> None:
        """A box centred on the point would hide the marker it names."""
        layer = self.labelled_layer(halo_width=2.0, halo_color=BLUE)
        layer = replace(
            layer,
            geometry_kind=GeometryKind.POINT,
            renderer=RendererSpec(
                kind=RendererKind.SINGLE, symbol=SymbolSpec(radius=5.0)
            ),
        )
        markup = build_label_element(layer)
        assert "get-alignment-baseline=\"'bottom'\"" in markup
        assert 'get-pixel-offset="[0, -7]"' in markup

    def test_an_unboxed_centred_label_stays_on_its_point(self) -> None:
        layer = replace(self.labelled_layer(), geometry_kind=GeometryKind.POINT)
        markup = build_label_element(layer)
        assert "get-alignment-baseline" not in markup
        assert "get-pixel-offset" not in markup

    def test_a_qgis_background_wins_over_its_buffer(self) -> None:
        markup = build_label_element(
            self.labelled_layer(
                halo_width=2.0,
                halo_color=BLUE,
                background_color=Color(r=0, g=0, b=0),
            )
        )
        assert markup.count('background="true"') == 1
        assert "#0000ff" not in markup

    def test_the_readers_character_set_wins(self) -> None:
        markup = build_label_element(self.labelled_layer(character_set="Zü"))
        assert 'character-set="Zü"' in markup

    def test_a_label_field_with_no_values_emits_nothing(self) -> None:
        layer = make_layer(
            geojson=self.LABELLED,
            labeling=LabelingSpec(enabled=True, field_name="gone"),
        )
        assert build_label_element(layer) == ""

    def test_labels_follow_their_layers_zoom_range(self) -> None:
        """Kept as a pair with the layer's own test so the two cannot drift: a
        label outliving the geometry it names is the rendering bug this
        prevents."""
        layer = make_layer(
            geojson=self.LABELLED,
            labeling=LabelingSpec(enabled=True, field_name="name"),
            scale_range=ScaleRange(min_scale=1_000_000, max_scale=1_000),
            visible_zoom_range=(8.21, 18.17),
        )
        markup = build_label_element(layer)
        assert 'visible-zoom-range="[8.21, 18.17]"' in markup

    def test_label_layers_are_emitted_after_every_geometry_layer(self) -> None:
        """Otherwise the layer stacked above paints over the labels below it."""
        bottom = self.labelled_layer()
        top = make_layer(layer_id="top", name="Top", geojson=self.LABELLED)
        markup = build_manifest(make_project([bottom, top]))

        assert markup.index('id="top"') < markup.index('id="layer1-labels"')


class TestAttributionCollection:
    """Attribution was read from QGIS, stored, snapshotted - and never rendered.

    OnlyMap has no layer-level attribution: its control credits the *basemap*
    provider, and 0.1.0 ships no basemap. So the artifact must render these
    itself or the credit never reaches the recipient.
    """

    def test_no_credits_yields_an_empty_tuple(self) -> None:
        assert collect_attributions(make_project()) == ()

    def test_credits_are_collected_in_draw_order(self) -> None:
        project = make_project(
            [
                make_layer(layer_id="a", attribution="Statistics Canada"),
                make_layer(layer_id="b", attribution="OSM contributors"),
            ]
        )
        assert collect_attributions(project) == (
            "Statistics Canada",
            "OSM contributors",
        )

    def test_duplicate_credits_appear_once(self) -> None:
        project = make_project(
            [
                make_layer(layer_id="a", attribution="OSM contributors"),
                make_layer(layer_id="b", attribution="OSM contributors"),
            ]
        )
        assert collect_attributions(project) == ("OSM contributors",)

    def test_blank_credits_are_ignored(self) -> None:
        project = make_project(
            [
                make_layer(layer_id="a", attribution="   "),
                make_layer(layer_id="b", attribution=None),
            ]
        )
        assert collect_attributions(project) == ()


class TestThinLinesStayClickable:
    """deck.gl picks against what it drew, so drawn width *is* hit width.

    A QGIS hairline exports as a sub-pixel line: visible, and effectively
    impossible to click, which makes its popup unreachable. Testing found this.
    """

    def _line_layer(self, width: float):
        from nika_onlymap_exporter.core.export_ir import (
            Color,
            ExportLayer,
            GeometryKind,
            RendererKind,
            RendererSpec,
            SourceKind,
            SymbolSpec,
        )

        return ExportLayer(
            layer_id="l",
            name="Rivers",
            geometry_kind=GeometryKind.LINE,
            source_kind=SourceKind.FILE,
            feature_count=1,
            geojson={"type": "FeatureCollection", "features": []},
            renderer=RendererSpec(
                kind=RendererKind.SINGLE,
                symbol=SymbolSpec(
                    stroke_color=Color(r=0, g=0, b=255), stroke_width=width
                ),
            ),
        )

    def test_a_hairline_gets_a_minimum_drawn_width(self) -> None:
        markup = build_layer_element(self._line_layer(0.26))
        assert "line-width-min-pixels" in markup

    def test_the_authored_width_is_still_emitted(self) -> None:
        """The floor must not overwrite what QGIS actually said."""
        markup = build_layer_element(self._line_layer(0.26))
        assert 'get-line-width="0.26"' in markup

    def test_polygons_do_not_get_a_thickened_outline(self) -> None:
        """A polygon is picked by its interior; a fat outline would eat it."""
        from nika_onlymap_exporter.core.export_ir import (
            Color,
            ExportLayer,
            GeometryKind,
            RendererKind,
            RendererSpec,
            SourceKind,
            SymbolSpec,
        )

        layer = ExportLayer(
            layer_id="p",
            name="Parcels",
            geometry_kind=GeometryKind.POLYGON,
            source_kind=SourceKind.FILE,
            feature_count=1,
            geojson={"type": "FeatureCollection", "features": []},
            renderer=RendererSpec(
                kind=RendererKind.SINGLE,
                symbol=SymbolSpec(
                    fill_color=Color(r=1, g=2, b=3),
                    stroke_color=Color(r=0, g=0, b=0),
                    stroke_width=0.26,
                ),
            ),
        )
        assert "line-width-min-pixels" not in build_layer_element(layer)


class TestExtrusion:
    """Raised polygons, from either place QGIS keeps a height.

    The invariant worth guarding is the pitch: without it the map opens looking
    straight down, where an extruded scene and a flat one are the same picture,
    and the whole feature reads as not working.
    """

    def _raised(self, **elevation):
        return make_layer(
            layer_id="buildings",
            geometry_kind=GeometryKind.POLYGON,
            elevation=ElevationSpec(**elevation),
        )

    def test_a_constant_height_becomes_a_number(self) -> None:
        markup = build_layer_element(self._raised(extruded=True, height=12.0))
        assert 'extruded="true"' in markup
        assert 'get-elevation="12"' in markup

    def test_a_field_driven_height_becomes_an_accessor(self) -> None:
        markup = build_layer_element(self._raised(extruded=True, height_field="floors"))
        assert 'get-elevation="$floors"' in markup

    def test_a_flat_layer_emits_nothing(self) -> None:
        markup = build_layer_element(make_layer())
        assert "extruded" not in markup
        assert "get-elevation" not in markup

    def test_extruded_without_a_height_is_not_extruded(self) -> None:
        # A 3D renderer set to zero height draws nothing in QGIS either; the
        # attribute pair would only cost bytes.
        markup = build_layer_element(self._raised(extruded=True))
        assert "extruded" not in markup

    def test_edges_become_a_wireframe(self) -> None:
        markup = build_layer_element(
            self._raised(extruded=True, height=5.0, wireframe=True)
        )
        assert 'wireframe="true"' in markup

    def test_edges_off_emits_nothing(self) -> None:
        markup = build_layer_element(self._raised(extruded=True, height=5.0))
        assert "wireframe" not in markup

    def test_a_raised_layer_tilts_the_map(self) -> None:
        markup = build_manifest(make_project([self._raised(extruded=True, height=5.0)]))
        assert 'pitch="45"' in markup

    def test_a_flat_map_is_not_tilted(self) -> None:
        assert "pitch" not in build_manifest(make_project())


class TestProjectedMap:
    """A cartograph's live frame in a projected CRS: the runtime refuses a
    MapLibre basemap, terrain and pitch on a map with `crs`, each an error."""

    SETTINGS: ClassVar[dict[str, str]] = {
        "map_crs": "EPSG:32648",
        "map_crs_def": "+proj=utm +zone=48 +datum=WGS84 +units=m +no_defs",
    }

    def test_crs_and_its_definition_are_written(self) -> None:
        markup = build_manifest(make_project(settings=ExportSettings(**self.SETTINGS)))
        assert 'crs="EPSG:32648"' in markup
        assert 'crs-def="+proj=utm +zone=48 +datum=WGS84 +units=m +no_defs"' in markup

    def test_no_basemap_terrain_or_tilt_reaches_a_projected_map(self) -> None:
        markup = build_manifest(
            make_project(
                settings=ExportSettings(
                    basemap="osm", terrain="terrarium", **self.SETTINGS
                )
            )
        )
        assert 'basemap="none"' in markup
        assert "terrain" not in markup
        assert "pitch" not in markup

    def test_a_web_map_has_no_crs(self) -> None:
        assert "crs" not in build_manifest(make_project())


class TestTerrain:
    def test_a_preset_is_emitted_and_tilts_the_map(self) -> None:
        markup = build_manifest(
            make_project(settings=ExportSettings(terrain="terrarium"))
        )
        assert 'terrain="terrarium"' in markup
        assert 'pitch="45"' in markup

    def test_off_by_default(self) -> None:
        markup = build_manifest(make_project())
        assert "terrain" not in markup

    def test_an_unknown_preset_is_dropped_rather_than_passed_through(self) -> None:
        # Same rule as the basemap: a DEM the runtime cannot resolve gives blank
        # relief, which is worse than the flat map the user could have had.
        markup = build_manifest(
            make_project(settings=ExportSettings(terrain="whatever"))
        )
        assert "terrain=" not in markup
        assert "pitch" not in markup

    def test_the_note_names_the_host_and_the_tilt(self) -> None:
        note = terrain_note("terrarium")
        assert note is not None
        assert "s3.amazonaws.com" in note
        assert "tilted" in note

    def test_no_note_when_flat(self) -> None:
        assert terrain_note("none") is None

    def test_texture_is_derived_from_the_basemap(self) -> None:
        """The runtime replaces the basemap while terrain is on, so the
        texture is the restoration of a choice the user already made.

        That restoration is now approximate for the three presets whose raster
        twin was CARTO's: those tiles began returning an "API KEY REQUIRED"
        watermark in late August 2026, so the drape is NASA GIBS shaded relief
        instead. The choice being honoured is "show me the ground", not the
        exact cartography - see RASTER_TEXTURE_TEMPLATES for why no key-bearing
        alternative is acceptable in a file the user hands out.
        """
        markup = build_manifest(
            make_project(
                settings=ExportSettings(terrain="terrarium", basemap="voyager")
            )
        )
        assert (
            'terrain-texture="https://gibs.earthdata.nasa.gov/wmts/epsg3857'
            "/best/ASTER_GDEM_Color_Shaded_Relief/default/default"
            '/GoogleMapsCompatible_Level12/{z}/{y}/{x}.jpeg"' in markup
        )

    def test_no_drape_is_served_by_cartos_retired_raster_tiles(self) -> None:
        """The regression that broke relief on already-exported maps.

        CARTO's raster endpoints still answer 200; what changed is the picture,
        so nothing that checks status codes or tile sizes catches this. Pinning
        the host is what makes a drift back to them fail here rather than in a
        recipient's browser.
        """
        for basemap in ("positron", "dark-matter", "voyager"):
            markup = build_manifest(
                make_project(
                    settings=ExportSettings(terrain="terrarium", basemap=basemap)
                )
            )
            assert "cartocdn.com" not in markup, basemap

    def test_every_drape_stays_within_the_camera_zoom_clamp(self) -> None:
        """GIBS serves ASTER to zoom 12 and 404s above it, which is only safe
        because TERRAIN_MAX_ZOOM caps the camera at exactly that. If the clamp
        is ever raised, the drape disappears past the new ceiling."""
        assert TERRAIN_MAX_ZOOM <= 12.0

    def test_no_texture_without_terrain(self) -> None:
        markup = build_manifest(
            make_project(settings=ExportSettings(basemap="voyager"))
        )
        assert "terrain-texture" not in markup

    def test_no_texture_when_the_basemap_is_none(self) -> None:
        """The user chose no imagery; relief must not inject a basemap."""
        markup = build_manifest(
            make_project(settings=ExportSettings(terrain="terrarium"))
        )
        assert "terrain-texture" not in markup

    def test_no_texture_for_vector_only_basemaps(self) -> None:
        """liberty and bright have no raster twin to drape."""
        for basemap in ("liberty", "bright"):
            markup = build_manifest(
                make_project(
                    settings=ExportSettings(terrain="terrarium", basemap=basemap)
                )
            )
            assert "terrain-texture" not in markup, basemap

    def test_layers_are_left_to_drape_over_the_relief(self) -> None:
        """The painted look is the point: no per-layer terrain mode is
        emitted, so everything drapes onto the surface - including extruded
        layers, whose colour paints the mountains while the column height
        deliberately does not show."""
        project = make_project(
            layers=[
                make_layer(
                    layer_id="raised",
                    geometry_kind=GeometryKind.POLYGON,
                    elevation=ElevationSpec(extruded=True, height_field="h"),
                )
            ],
            settings=ExportSettings(terrain="terrarium", basemap="positron"),
        )
        markup = build_manifest(project)
        assert 'terrain="offset"' not in markup

    def test_the_note_names_every_host_the_texture_adds(self) -> None:
        note = terrain_note("terrarium", basemap="voyager")
        assert note is not None
        assert "s3.amazonaws.com" in note
        assert "earthdata.nasa.gov" in note
        assert "unpkg.com" in note

    def test_no_camera_zoom_cap_is_emitted(self) -> None:
        """There is no schema-valid camera clamp: `max-zoom` exists only
        per-layer, where it would hide our layers rather than stop the
        camera. When the runtime grows an om-map camera cap, terrain exports
        should emit it at ~z13 (1:2.5 km), where the relief still renders."""
        markup = build_manifest(
            make_project(settings=ExportSettings(terrain="terrarium"))
        )
        assert "max-zoom" not in markup

    def test_the_note_says_vector_basemaps_leave_relief_untextured(self) -> None:
        note = terrain_note("terrarium", basemap="liberty")
        assert note is not None
        assert "plain" in note or "untextured" in note


# --------------------------------------------------------------------------
# Symbol atlas: markers QGIS had to draw itself
# --------------------------------------------------------------------------

ATLAS = IconAtlasSpec(
    data_uri="data:image/png;base64,SHEET",
    mapping={
        "i0": {
            "x": 0,
            "y": 0,
            "width": 30,
            "height": 30,
            "anchorX": 15,
            "anchorY": 15,
            "mask": False,
        },
        "i1": {
            "x": 30,
            "y": 0,
            "width": 30,
            "height": 30,
            "anchorX": 15,
            "anchorY": 15,
            "mask": False,
        },
    },
    swatches={
        "i0": "data:image/png;base64,SWATCH0",
        "i1": "data:image/png;base64,SWATCH1",
    },
    supersample=3,
)


def icon_symbol(name: str, size: float, **overrides) -> SymbolSpec:
    defaults = dict(fill_color=RED, marker_shape="star", radius=size / 2)
    defaults.update(overrides)
    return SymbolSpec(icon_name=name, icon_size=size, **defaults)


def make_icon_layer(renderer: RendererSpec, **overrides) -> ExportLayer:
    return make_layer(renderer=renderer, icon_atlas=ATLAS, **overrides)


SINGLE_ICON = RendererSpec(kind=RendererKind.SINGLE, symbol=icon_symbol("i0", 12.0))

CATEGORIZED_ICONS = RendererSpec(
    kind=RendererKind.CATEGORIZED,
    field_name="kind",
    categories=(
        CategorySpec(value="civil", label="Civil", symbol=icon_symbol("i0", 12.0)),
        CategorySpec(value="metro", label="Metro", symbol=icon_symbol("i1", 20.0)),
    ),
)

GRADUATED_ICONS = RendererSpec(
    kind=RendererKind.GRADUATED,
    field_name="pop",
    classes=(
        GraduatedClassSpec(
            lower=0, upper=100, label="0 - 100", symbol=icon_symbol("i0", 12.0)
        ),
        GraduatedClassSpec(
            lower=100, upper=500, label="100 - 500", symbol=icon_symbol("i1", 20.0)
        ),
    ),
)


class TestIconLayer:
    """A point layer whose markers were rasterised.

    The whole feature turns on one decision: the layer stays a `GeoJsonLayer`
    and swaps its internal point sublayer via `point-type`, rather than becoming
    an `IconLayer`. An `IconLayer` takes rows with a position accessor, not
    GeoJSON, so that route would ship the coordinates a second time and drop any
    non-point geometry sharing the file.
    """

    def test_the_layer_class_does_not_change(self) -> None:
        markup = build_layer_element(make_icon_layer(SINGLE_ICON))
        assert 'type="GeoJsonLayer"' in markup
        assert 'type="IconLayer"' not in markup

    def test_the_point_sublayer_switches_to_icons(self) -> None:
        markup = build_layer_element(make_icon_layer(SINGLE_ICON))
        assert 'point-type="icon"' in markup

    def test_the_sheet_and_its_mapping_are_emitted(self) -> None:
        markup = build_layer_element(make_icon_layer(SINGLE_ICON))
        assert 'icon-atlas="data:image/png;base64,SHEET"' in markup
        assert "icon-mapping=" in markup
        # The mapping travels as JSON, so its quotes are escaped for the
        # attribute rather than ending it early.
        assert "&quot;anchorX&quot;" in markup

    def test_sizes_are_pixels(self) -> None:
        """Without this deck.gl reads the size as metres: markers balloon on
        zoom in and vanish on zoom out."""
        markup = build_layer_element(make_icon_layer(SINGLE_ICON))
        assert 'icon-size-units="pixels"' in markup

    def test_a_single_symbol_names_its_icon_as_a_literal(self) -> None:
        assert icon_expression(SINGLE_ICON) == "'i0'"

    def test_a_categorized_layer_gets_a_ternary_chain(self) -> None:
        expression = icon_expression(CATEGORIZED_ICONS)
        assert expression == (
            "$kind == 'civil' ? 'i0' : $kind == 'metro' ? 'i1' : 'i0'"
        )

    def test_the_categorized_fallback_is_a_real_icon(self) -> None:
        """deck.gl draws nothing at all for an icon name it cannot resolve, so
        a feature outside every class would silently vanish."""
        expression = icon_expression(CATEGORIZED_ICONS)
        assert expression.rsplit(" : ", 1)[-1] in ("'i0'", "'i1'")

    def test_a_graduated_layer_gets_a_threshold_scale(self) -> None:
        assert icon_expression(GRADUATED_ICONS) == (
            "scale($pop, threshold, ['i0', 'i1'], domain=[100.00000000000001])"
        )

    def test_per_class_sizes_survive(self) -> None:
        """A graduated-by-size layer of icons is the case this rescues: without
        it every class draws at one size and the map's whole point is lost."""
        markup = build_layer_element(make_icon_layer(GRADUATED_ICONS))
        assert (
            'get-icon-size="scale($pop, threshold, [12, 20], '
            'domain=[100.00000000000001])"' in markup
        )

    def test_one_size_stays_a_constant(self) -> None:
        markup = build_layer_element(make_icon_layer(SINGLE_ICON))
        assert 'get-icon-size="12"' in markup

    def test_the_circle_radius_is_not_also_emitted(self) -> None:
        """The circle sublayer is not drawn when `point-type` is icon, so a
        radius alongside it is noise that reads as a contradiction."""
        markup = build_layer_element(make_icon_layer(SINGLE_ICON))
        assert "get-point-radius=" not in markup

    def test_a_marker_offset_becomes_a_pixel_offset(self) -> None:
        renderer = RendererSpec(
            kind=RendererKind.SINGLE,
            symbol=icon_symbol("i0", 12.0, offset_x=3.0, offset_y=-4.0),
        )
        markup = build_layer_element(make_icon_layer(renderer))
        assert 'get-icon-pixel-offset="[3, -4]"' in markup

    def test_a_layer_without_an_atlas_is_untouched(self) -> None:
        """Byte-for-byte the output it always had: almost every layer is this
        one, and a change here would be a regression for all of them."""
        markup = build_layer_element(
            make_layer(
                renderer=RendererSpec(
                    kind=RendererKind.SINGLE,
                    symbol=SymbolSpec(fill_color=RED, radius=5.0),
                )
            )
        )
        for attribute in ("point-type", "icon-atlas", "get-icon", "icon-mapping"):
            assert attribute not in markup
        assert "get-point-radius=" in markup

    def test_an_atlas_without_icon_names_emits_nothing(self) -> None:
        """A half-built atlas must not produce `get-icon` pointing at names the
        mapping does not contain - that draws an empty map, not a fallback."""
        renderer = RendererSpec(
            kind=RendererKind.SINGLE, symbol=SymbolSpec(fill_color=RED, radius=5.0)
        )
        markup = build_layer_element(make_icon_layer(renderer))
        assert "point-type=" not in markup

    def test_every_icon_attribute_exists_in_the_schema(self, known_attributes) -> None:
        project = make_project([make_icon_layer(CATEGORIZED_ICONS)])
        markup = build_manifest(project)

        unknown = [
            f"{element}[{name}]"
            for element, attributes in re.findall(r"<(om-[a-z]+)\b([^>]*)>", markup)
            for name in re.findall(r'(?:^|\s)([a-z][a-z0-9-]*)="', attributes)
            if name not in known_attributes.get(element, set())
        ]
        assert not unknown, f"attributes absent from the OnlyMap schema: {unknown}"


class TestImageLegend:
    """The legend has to show the markers the map draws, not an approximation.

    A hand-drawn swatch beside a rasterised marker is exactly the divergence
    this widget exists to prevent - and it is why the swatch is a picture cut
    from the same rendering the map uses.
    """

    def test_a_project_without_icons_keeps_the_built_in_widget(self) -> None:
        """The built-in legend is interactive and follows layer visibility. It
        is kept for almost every project, so we do not fork it forever."""
        widgets = build_widget_elements(make_project())
        assert 'type="legend"' in widgets

    def test_a_project_with_icons_needs_its_own(self) -> None:
        assert needs_image_legend(make_project([make_icon_layer(CATEGORIZED_ICONS)]))
        assert not needs_image_legend(make_project())

    def test_the_custom_legend_replaces_the_built_in_one(self) -> None:
        widgets = build_widget_elements(
            make_project([make_icon_layer(CATEGORIZED_ICONS)])
        )
        assert 'type="legend"' not in widgets
        assert "omni-panel" in widgets

    def test_it_carries_no_script(self) -> None:
        """A widget with no type and no `om/widget` script is purely static, so
        this stays markup rather than the generated JavaScript this project
        exists not to write."""
        markup = build_legend_widget(make_project([make_icon_layer(SINGLE_ICON)]))
        assert "<script" not in markup

    def test_swatches_come_from_the_atlas(self) -> None:
        markup = build_legend_widget(make_project([make_icon_layer(CATEGORIZED_ICONS)]))
        assert "data:image/png;base64,SWATCH0" in markup
        assert "data:image/png;base64,SWATCH1" in markup

    def test_class_labels_are_shown(self) -> None:
        markup = build_legend_widget(make_project([make_icon_layer(CATEGORIZED_ICONS)]))
        assert "Civil" in markup and "Metro" in markup

    def test_a_categorized_layer_lists_no_class_qgis_does_not(self) -> None:
        """No "other" row: an "all other values" class is listed as its own
        row, and without one QGIS draws nothing outside the classes."""
        markup = build_legend_widget(make_project([make_icon_layer(CATEGORIZED_ICONS)]))
        assert ">other<" not in markup

    def test_a_graduated_layer_lists_its_ranges(self) -> None:
        markup = build_legend_widget(make_project([make_icon_layer(GRADUATED_ICONS)]))
        assert "0 - 100" in markup and "100 - 500" in markup

    def test_a_colour_layer_beside_an_icon_layer_keeps_a_colour_swatch(self) -> None:
        """A mixed project must not lose the plain layers: once the custom
        legend takes over it is the only legend, so it renders everything."""
        project = make_project(
            [
                make_icon_layer(SINGLE_ICON),
                make_layer(
                    layer_id="plain",
                    name="Plain layer",
                    renderer=RendererSpec(
                        kind=RendererKind.SINGLE, symbol=SymbolSpec(fill_color=BLUE)
                    ),
                ),
            ]
        )
        markup = build_legend_widget(project)
        assert "Plain layer" in markup
        assert "background:#0000ff" in markup

    def test_its_styles_travel_inside_it(self) -> None:
        """`om-widget` moves its children into a shadow root, which document
        rules never reach - the same boundary the popup styles hit."""
        markup = build_legend_widget(make_project([make_icon_layer(SINGLE_ICON)]))
        opening = markup.index("<om-widget")
        closing = markup.index("</om-widget>")
        assert opening < markup.index("<style>") < closing

    def test_it_uses_the_runtime_theming_hooks(self) -> None:
        """Custom properties inherit through a shadow root, so a user theming
        the map still themes this - and a map with SVG markers does not look
        like a different product from one without."""
        markup = build_legend_widget(make_project([make_icon_layer(SINGLE_ICON)]))
        assert "--om-widget-bg" in markup
        assert "--om-widget-fg" in markup

    def test_it_sits_where_the_built_in_legend_sits(self) -> None:
        markup = build_legend_widget(make_project([make_icon_layer(SINGLE_ICON)]))
        assert f'position="{WIDGET_POSITIONS["legend"]}"' in markup

    def test_it_is_suppressed_with_the_legend_setting(self) -> None:
        project = make_project(
            [make_icon_layer(SINGLE_ICON)],
            settings=ExportSettings(show_legend=False),
        )
        assert "omni-panel" not in build_widget_elements(project)

    def test_layer_names_are_escaped(self) -> None:
        """Layer names are user text and reach the artifact as markup."""
        project = make_project([make_icon_layer(SINGLE_ICON, name='<img onerror="x">')])
        markup = build_legend_widget(project)
        assert "<img onerror" not in markup
        assert "&lt;img onerror" in markup


class TestLegendOrder:
    """QGIS lists the top layer first; the map draws the bottom one first."""

    LAYERS = (
        make_layer(layer_id="under", name="Under layer"),
        make_layer(layer_id="over", name="Over layer"),
    )

    def test_our_legend_lists_the_top_layer_first(self) -> None:
        layers = [
            make_icon_layer(SINGLE_ICON, layer_id=lid, name=name)
            for lid, name in (("under", "Under layer"), ("over", "Over layer"))
        ]
        markup = build_legend_widget(make_project(layers))
        assert markup.index("Over layer") < markup.index("Under layer")

    def test_the_built_in_legend_is_ordered_top_first(self) -> None:
        widgets = build_widget_elements(make_project(list(self.LAYERS)))
        legend = widgets[widgets.index('<om-widget type="legend"') :]
        legend = legend[: legend.index("</om-widget>")]
        assert '[data-layer="over"] { order: 1; }' in legend
        assert '[data-layer="over-labels"] { order: 1; }' in legend
        assert '[data-layer="under"] { order: 2; }' in legend
        # The draw order itself is left alone.
        manifest = build_manifest(make_project(list(self.LAYERS)))
        assert manifest.index('id="under"') < manifest.index('id="over"')

    def test_a_single_layer_legend_is_as_before(self) -> None:
        widgets = build_widget_elements(make_project())
        assert '"></om-widget>' in widgets.split('type="legend"', 1)[1].split("\n")[0]

    def test_an_id_cannot_break_out_of_the_rule(self) -> None:
        layers = [
            make_layer(layer_id='a"] </style><b>', name="Odd"),
            make_layer(layer_id="plain", name="Plain"),
        ]
        widgets = build_widget_elements(make_project(layers))
        rules = widgets.split("<style>", 1)[1].split("</style>", 1)[0]
        assert "<" not in rules and '"]' not in rules.replace('"] {', "")
        assert "<b>" not in widgets


class TestOpeningView:
    def test_it_carries_the_written_camera_and_the_extent(self) -> None:
        project = make_project(
            extent=Extent(west=10.0, south=40.0, east=10.5, north=60.0)
        )
        data = json.loads(opening_view_data(project))
        manifest = build_manifest(project)
        assert f'center="{data["center"]}"' in manifest
        assert f'zoom="{data["zoom"]}"' in manifest
        assert data["lonSpan"] == 0.5
        assert (data["south"], data["north"]) == (40.0, 60.0)

    def test_an_antimeridian_extent_spans_its_own_width(self) -> None:
        project = make_project(
            extent=Extent(
                west=170.0,
                south=50.0,
                east=-170.0,
                north=60.0,
                crosses_antimeridian=True,
            )
        )
        assert json.loads(opening_view_data(project))["lonSpan"] == 20.0

    def test_no_extent_gives_the_page_nothing_to_fit(self) -> None:
        assert opening_view_data(make_project(extent=None)) == "null"


class TestPopupsDoNotStack:
    """Only one popup may be open at a time.

    `show-overlay` sets `visible="true"` and nothing ever sets it back, and the
    runtime dispatches behaviours only when there *is* a pick - there is no
    unhover event. So every popup ever opened stayed open, and both symptoms
    below came back from a real project.
    """

    @staticmethod
    def _project(hover: bool = True, count: int = 3) -> ExportProject:
        return make_project(
            [
                make_layer(
                    layer_id=f"layer{i}",
                    name=f"Layer {i}",
                    popup=PopupSpec(
                        enabled=True,
                        fields=(PopupFieldSpec("name"),),
                        on_hover=hover,
                    ),
                )
                for i in range(count)
            ]
        )

    def test_every_popup_gets_a_close_behavior(self) -> None:
        markup = build_manifest(self._project())
        for i in range(3):
            assert f'action="hide-overlay" target="layer{i}-popup"' in markup, (
                f"layer{i} has no way to close"
            )

    def test_the_close_behaviors_are_not_scoped_to_a_layer(self) -> None:
        """A pick on *any* layer has to close the others, so these must carry
        no `layer` filter - the runtime skips a scoped behaviour whose layer
        does not match the pick."""
        for line in build_popup_reset_behaviors(self._project()).splitlines():
            assert "layer=" not in line, line

    def test_every_close_precedes_every_open(self) -> None:
        """The load-bearing property. `dispatchToBehaviors` walks the behaviours
        in document order and dispatches synchronously, so a hide emitted after
        a show would close the popup that pick had just opened - turning a
        stacking bug into a map where popups never appear at all."""
        markup = build_manifest(self._project())
        last_hide = markup.rindex('action="hide-overlay"')
        first_show = markup.index('action="show-overlay"')
        assert last_hide < first_show

    def test_a_hover_project_emits_no_click_resets(self) -> None:
        markup = build_popup_reset_behaviors(self._project(hover=True))
        assert 'on="hover"' in markup
        assert 'on="click"' not in markup

    def test_a_click_project_emits_no_hover_resets(self) -> None:
        markup = build_popup_reset_behaviors(self._project(hover=False))
        assert 'on="click"' in markup
        assert 'on="hover"' not in markup

    def test_a_mixed_project_emits_both(self) -> None:
        """A project can set hover per layer, and a pick of either kind has to
        close whatever is open."""
        project = make_project(
            [
                make_layer(
                    layer_id="hovered",
                    popup=PopupSpec(
                        enabled=True, fields=(PopupFieldSpec("name"),), on_hover=True
                    ),
                ),
                make_layer(
                    layer_id="clicked",
                    popup=PopupSpec(
                        enabled=True, fields=(PopupFieldSpec("name"),), on_hover=False
                    ),
                ),
            ]
        )
        markup = build_popup_reset_behaviors(project)
        assert 'on="hover"' in markup and 'on="click"' in markup
        for target in ("hovered-popup", "clicked-popup"):
            assert markup.count(f'target="{target}"') == 2

    def test_a_project_with_no_popups_emits_nothing(self) -> None:
        assert build_popup_reset_behaviors(make_project()) == ""

    def test_a_layer_without_a_popup_gets_no_reset(self) -> None:
        """A layer whose popups the author turned off has no overlay to close,
        and a hide aimed at a missing overlay logs a runtime warning."""
        project = make_project(
            [
                make_layer(
                    layer_id="withpopup",
                    popup=PopupSpec(
                        enabled=True, fields=(PopupFieldSpec("name"),), on_hover=True
                    ),
                ),
                make_layer(layer_id="silent", popup=PopupSpec(enabled=False)),
            ]
        )
        markup = build_popup_reset_behaviors(project)
        assert "withpopup-popup" in markup
        assert "silent" not in markup

    def test_the_reset_attributes_exist_in_the_schema(self, known_attributes) -> None:
        markup = build_manifest(self._project())
        unknown = [
            f"{element}[{name}]"
            for element, attributes in re.findall(r"<(om-[a-z]+)\b([^>]*)>", markup)
            for name in re.findall(r'(?:^|\s)([a-z][a-z0-9-]*)="', attributes)
            if name not in known_attributes.get(element, set())
        ]
        assert not unknown, f"attributes absent from the OnlyMap schema: {unknown}"

    def test_overlays_stay_unscoped(self) -> None:
        """Scoping an overlay with `layer=` is the fix that suggests itself and
        is wrong: an overlay hides because an *unscoped* one follows a null
        selection to nowhere. Scoped, it would stay stranded on screen after the
        cursor left every feature."""
        markup = build_manifest(self._project())
        for overlay in re.findall(r"<om-overlay\b[^>]*>", markup):
            assert "layer=" not in overlay, overlay


class TestLicenseKeyReachesTheMarkup:
    """The last link in the chain a paying customer depends on.

    The dialog collects a key, the policy carries it, the verdict holds it - and
    none of that matters unless it lands on `<om-map>`, which is the only thing
    the runtime reads.
    """

    def test_a_licensed_verdict_emits_the_attribute(self) -> None:
        from nika_onlymap_exporter.core.license_policy import LicensedPolicy

        project = make_project()
        verdict = LicensedPolicy("om_live_eyJhIjoxfQ.c2ln").evaluate(project)

        assert 'license-key="om_live_eyJhIjoxfQ.c2ln"' in build_manifest(
            project, verdict
        )

    def test_the_free_tier_emits_no_attribute(self) -> None:
        """An unlicensed map must not carry an empty or placeholder key."""
        project = make_project()
        verdict = FreeTierPolicy().evaluate(project)
        assert "license-key" not in build_manifest(project, verdict)

    def test_a_licensed_map_does_not_wear_the_error_panel(self) -> None:
        """`validate` mounts a diagnostic badge. A licensed map has nothing to
        report, so it must not arrive wearing one."""
        from nika_onlymap_exporter.core.license_policy import (
            FREE_TIER_MAX_ROWS_PER_LAYER,
            LicensedPolicy,
        )

        over_cap = make_layer(feature_count=FREE_TIER_MAX_ROWS_PER_LAYER + 1)
        project = make_project([over_cap])

        licensed = LicensedPolicy("om_live_eyJhIjoxfQ.c2ln").evaluate(project)
        assert not licensed.needs_runtime_validation

        # Nor does the same project without a key, since runtime 0.6.0 - the
        # caps it breaches do not apply where these artifacts are opened.
        assert not FreeTierPolicy().evaluate(project).needs_runtime_validation


class TestDashedLines:
    """QGIS dash patterns reaching the map.

    They were read from QGIS into the model and then dropped at the writer, so
    every dashed line exported solid. The runtime has taken `dash` since 0.5.10.
    """

    def _symbol(self, **overrides) -> SymbolSpec:
        base = {"stroke_width": 2.0, "stroke_color": Color(r=0, g=0, b=0)}
        base.update(overrides)
        return SymbolSpec(**base)

    def test_a_solid_line_emits_nothing(self) -> None:
        assert dash_attribute(self._symbol()) is None

    def test_pixels_become_line_width_units(self) -> None:
        """deck.gl's dashArray is in widths, not pixels - 8px on a 2px line is 4."""
        assert dash_attribute(self._symbol(stroke_dash=(8.0, 4.0))) == "[4, 2]"

    def test_the_pattern_scales_with_the_line_width(self) -> None:
        """The same pixels on a thicker line must not dash the same."""
        thin = dash_attribute(self._symbol(stroke_width=2.0, stroke_dash=(8.0, 4.0)))
        thick = dash_attribute(self._symbol(stroke_width=4.0, stroke_dash=(8.0, 4.0)))
        assert thin != thick

    def test_a_dash_dot_pattern_is_cut_to_one_pair(self) -> None:
        """deck.gl strokes exactly one on/off pair."""
        symbol = self._symbol(stroke_dash=(8.0, 4.0, 2.0, 4.0))
        assert dash_attribute(symbol) == "[4, 2]"

    def test_a_zero_dash_length_is_refused(self) -> None:
        """The runtime rejects it outright; better to export a solid line."""
        assert dash_attribute(self._symbol(stroke_dash=(0.0, 4.0))) is None

    def test_a_widthless_line_is_refused(self) -> None:
        """Dividing by a zero width is how a NaN reaches the markup."""
        assert (
            dash_attribute(self._symbol(stroke_width=0.0, stroke_dash=(8.0, 4.0)))
            is None
        )

    def test_it_reaches_the_layer_element(self) -> None:
        layer = make_layer(
            geometry_kind=GeometryKind.LINE,
            renderer=RendererSpec(
                kind=RendererKind.SINGLE,
                symbol=self._symbol(stroke_dash=(8.0, 4.0)),
            ),
        )
        assert 'dash="[4, 2]"' in build_layer_element(layer)


class TestTileLayer:
    """`<om-layer type="TileLayer">` for a live XYZ service."""

    @staticmethod
    def tile_layer(**overrides):
        from nika_onlymap_exporter.core.export_ir import TileSpec

        defaults = dict(
            layer_id="osm",
            name="OpenStreetMap",
            geometry_kind=GeometryKind.RASTER,
            source_kind=SourceKind.FILE,
            tiles=TileSpec(
                url="https://tile.openstreetmap.org/{z}/{x}/{y}.png",
                min_zoom=0,
                max_zoom=19,
            ),
        )
        defaults.update(overrides)
        return ExportLayer(**defaults)

    def test_it_is_a_tile_layer_on_the_same_template(self) -> None:
        markup = build_layer_element(self.tile_layer())
        assert 'type="TileLayer"' in markup
        assert 'data="https://tile.openstreetmap.org/{z}/{x}/{y}.png"' in markup
        assert 'min-zoom="0"' in markup
        assert 'max-zoom="19"' in markup
        assert "<script" not in markup

    def test_it_is_exported_and_has_an_image_swatch(self) -> None:
        project = make_project(layers=(self.tile_layer(),))
        assert len(project.exportable_layers) == 1
        legend = build_legend_widget(project)
        assert "omni-swatch-raster" in legend

    WMS = (
        "https://example.org/wms?map=a&SERVICE=WMS&VERSION=1.3.0&REQUEST=GetMap"
        "&LAYERS=a,b&STYLES=,&FORMAT=image/png&TRANSPARENT=TRUE&CRS=EPSG:3857"
        "&WIDTH={width}&HEIGHT={height}&BBOX={bbox-epsg-3857}"
    )

    def wms_layer(self):
        from nika_onlymap_exporter.core.export_ir import TileSpec

        return self.tile_layer(tiles=TileSpec(self.WMS, 0, 19, tile_size=512))

    def test_a_wms_template_travels_escaped_with_its_tile_size(self) -> None:
        """The `&`s are the attribute's to escape; the tokens stay literal,
        since the runtime fills only `{bbox-epsg-3857}` exactly as written."""
        import html

        markup = build_layer_element(self.wms_layer())
        assert 'tile-size="512"' in markup
        (data,) = re.findall(r'data="([^"]*)"', markup)
        assert html.unescape(data) == self.WMS
        assert "&amp;BBOX={bbox-epsg-3857}" in data

    def test_an_xyz_layer_keeps_no_tile_size_of_its_own(self) -> None:
        """The model is unchanged for the XYZ layers exported before WMS; the
        element asks for QGIS's 256 (`test_map_services`, in a browser)."""
        assert "tileSize" not in json.dumps(self.tile_layer().snapshot())

    def test_the_tile_size_is_in_the_runtime_schema(self, known_attributes) -> None:
        assert "tile-size" in known_attributes["om-layer"]

    def test_a_live_service_makes_the_map_report_tile_failures(self) -> None:
        """Without `validate` the runtime keeps a CORS refusal to itself;
        `silent` reports it on `om-validation-error` with no on-page panel."""
        service = replace(self.wms_layer(), source_kind=SourceKind.SERVICE)
        assert 'validate="silent"' in build_manifest(make_project(layers=(service,)))

    def test_an_xyz_map_is_unchanged(self) -> None:
        markup = build_manifest(make_project(layers=(self.tile_layer(),)))
        assert "validate" not in markup

    GRID = '{"supportedCRS":"EPSG:2056","tileMatrix":[]}'

    def test_a_national_grid_travels_as_its_tile_matrix_set(self) -> None:
        """OnlyMap 0.13.4: a WMTS off the Web Mercator grid names it."""
        import html

        from nika_onlymap_exporter.core.export_ir import TileSpec

        layer = self.tile_layer(
            tiles=TileSpec(
                "https://w.example/{TileMatrix}/{TileRow}/{TileCol}.png",
                0,
                27,
                tile_matrix_set=self.GRID,
            )
        )
        markup = build_layer_element(layer)
        (grid,) = re.findall(r'tile-matrix-set="([^"]*)"', markup)
        assert html.unescape(grid) == self.GRID
        assert "tile-size" not in markup

    def test_grid_and_time_attributes_are_in_the_runtime_schema(
        self, known_attributes
    ) -> None:
        assert {"tile-matrix-set", "time"} <= known_attributes["om-layer"]
        assert "times" in known_attributes["om-widget"]

    def wmst_layer(self):
        layer = self.wms_layer()
        assert layer.tiles is not None
        return replace(
            layer,
            tiles=replace(
                layer.tiles,
                url=self.WMS.replace("&WIDTH", "&TIME={time}&WIDTH"),
                time="2020-01-05",
                times="2020-01-01/2020-12-31/P1D",
            ),
        )

    def test_a_wms_t_opens_at_its_time_and_gets_a_time_slider(self) -> None:
        layer = self.wmst_layer()
        assert 'time="2020-01-05"' in build_layer_element(layer)
        widgets = build_widget_elements(make_project(layers=(layer,)))
        (slider,) = re.findall(r'<om-widget type="time-slider"[^>]*>', widgets)
        assert 'layer="osm"' in slider
        assert 'times="2020-01-01/2020-12-31/P1D"' in slider
        assert 'position="top-left"' in slider

    def test_without_times_there_is_no_slider_and_no_time(self) -> None:
        markup = build_manifest(make_project(layers=(self.wms_layer(),)))
        assert "time-slider" not in markup
        assert re.search(r"\stime=\"", markup) is None
        assert "tile-matrix-set" not in markup

    LEGEND = (
        "https://example.org/wms?SERVICE=WMS&VERSION=1.3.0&SLD_VERSION=1.1.0"
        "&REQUEST=GetLegendGraphic&FORMAT=image/png&LAYER=a&STYLE=&TRANSPARENT=true"
    )

    def legend_layer(self, *images):
        from nika_onlymap_exporter.core.export_ir import LegendImage

        layer = self.wms_layer()
        assert layer.tiles is not None
        pictures = tuple(LegendImage(url, label) for url, label in images)
        return replace(layer, tiles=replace(layer.tiles, legend=pictures))

    def test_a_service_legend_picture_sits_under_its_layers_row(self) -> None:
        """A plain `<img>` with empty alt text, so one that cannot load takes
        no room and leaves the row as it is."""
        import html

        legend = build_legend_widget(
            make_project(layers=(self.legend_layer((self.LEGEND, "")),))
        )
        row = legend.index("<span>OpenStreetMap</span>")
        (image,) = re.findall(r'<img src="([^"]*)" alt="">', legend)
        assert html.unescape(image) == self.LEGEND
        assert legend.index('class="omni-legend-graphic"') > row
        assert 'class="omni-legend-field"' not in legend
        assert "<script" not in legend

    def test_several_sublayers_each_have_their_name(self) -> None:
        legend = build_legend_widget(
            make_project(
                layers=(
                    self.legend_layer(
                        (self.LEGEND, "Roads & rails"),
                        (self.LEGEND.replace("LAYER=a", "LAYER=b"), "Rivers"),
                    ),
                )
            )
        )
        fields = re.findall(r'<div class="omni-legend-field">([^<]*)</div>', legend)
        assert fields == ["Roads &amp; rails", "Rivers"]
        assert legend.count("<img ") == 2
        assert legend.index("Rivers") < legend.rindex("LAYER=b")

    def test_a_tall_or_wide_picture_is_bounded(self) -> None:
        legend = build_legend_widget(
            make_project(layers=(self.legend_layer((self.LEGEND, "")),))
        )
        rules = re.search(r"\.omni-legend-graphic \{([^}]*)\}", legend)
        assert rules is not None
        # Scrolled, never shrunk: `test_map_services` sees it in a browser.
        assert "max-height" in rules.group(1) and "overflow: auto" in rules.group(1)

    def test_a_layer_without_one_is_unchanged(self) -> None:
        legend = build_legend_widget(make_project(layers=(self.wms_layer(),)))
        assert "<img" not in legend
        assert 'class="omni-legend-sub"' not in legend
        assert "legend" not in json.dumps(self.wms_layer().snapshot()["tiles"])


class TestDeclutter:
    """Clusters and held-back labels, as `core.declutter` decided them."""

    LABELLED = make_layer(labeling=LabelingSpec(enabled=True, field_name="name"))

    def test_a_clustered_layer_says_until_when(self) -> None:
        element = build_layer_element(make_layer(cluster_max_zoom=9))
        assert 'cluster="true"' in element
        assert 'cluster-max-zoom="9"' in element

    def test_single_symbol_bubbles_take_the_symbol_colour(self) -> None:
        element = build_layer_element(make_layer(cluster_max_zoom=9))
        assert "get-cluster-fill-color=\"'#ff0000'\"" in element

    def test_bubbles_of_a_classed_layer_are_neutral(self) -> None:
        renderer = RendererSpec(
            kind=RendererKind.CATEGORIZED,
            field_name="kind",
            categories=(
                CategorySpec(value="a", label="A", symbol=SymbolSpec(fill_color=RED)),
            ),
        )
        element = build_layer_element(make_layer(cluster_max_zoom=9, renderer=renderer))
        assert "get-cluster-fill-color=\"'#475569'\"" in element

    def test_bubbles_grow_on_a_log_scale_of_their_count(self) -> None:
        """A 5,000-point bubble a step bigger than a 500-point one, not ten
        times the area, and the same size at every zoom."""
        element = build_layer_element(
            make_layer(cluster_max_zoom=9, feature_count=5000)
        )
        assert (
            'get-cluster-radius="scale($count, log, [8, 22], domain=[2, 5000])"'
            in element
        )

    def test_an_unclustered_layer_has_no_cluster_attributes(self) -> None:
        assert "cluster" not in build_layer_element(make_layer())

    def test_labels_wait_for_their_minimum_zoom(self) -> None:
        layer = replace(self.LABELLED, label_min_zoom=11)
        assert 'visible-zoom-range="[11, 30]"' in build_label_element(layer)

    def test_the_label_limit_narrows_the_layers_own_range(self) -> None:
        layer = replace(
            self.LABELLED, label_min_zoom=11, visible_zoom_range=(5.0, 15.0)
        )
        assert 'visible-zoom-range="[11, 15]"' in build_label_element(layer)

    def test_labels_that_only_fit_past_the_layers_range_are_left_out(
        self,
    ) -> None:
        """Drawn across [0, 12] they would pile up - what waiting prevents."""
        layer = replace(
            self.LABELLED, label_min_zoom=15, visible_zoom_range=(0.0, 12.0)
        )
        assert build_label_element(layer) == ""

    def test_the_layer_itself_ignores_the_label_limit(self) -> None:
        layer = replace(self.LABELLED, label_min_zoom=11)
        assert "visible-zoom-range" not in build_layer_element(layer)

    def _label_rows(self, element: str) -> list[dict[str, object]]:
        payload = element.split('<script type="application/json">')[1]
        return [
            feature["properties"]
            for feature in json.loads(payload.split("</script>")[0])["features"]
        ]

    def test_each_label_carries_the_zoom_it_shows_from(self) -> None:
        """The runtime gates each label on the live zoom from its own
        `minzoom`; a label that never has room is left out."""
        count = len(self._label_rows(build_label_element(self.LABELLED)))
        zooms = tuple([0.0, 12.8, None] * count)[:count]
        element = build_label_element(replace(self.LABELLED, label_zooms=zooms))
        assert 'min-zoom-field="minzoom"' in element
        rows = self._label_rows(element)
        assert [row["minzoom"] for row in rows] == [z for z in zooms if z is not None]

    def test_unstaged_labels_have_no_zoom_field(self) -> None:
        element = build_label_element(self.LABELLED)
        assert "min-zoom-field" not in element
        assert all("minzoom" not in row for row in self._label_rows(element))

    def test_labels_none_of_which_has_room_are_left_out(self) -> None:
        count = len(self._label_rows(build_label_element(self.LABELLED)))
        layer = replace(self.LABELLED, label_zooms=(None,) * count)
        assert build_label_element(layer) == ""

    def test_zooms_for_other_label_points_are_an_error(self) -> None:
        """Zooms worked out for a different set of label points would put
        each label's zoom on another label."""
        count = len(self._label_rows(build_label_element(self.LABELLED)))
        layer = replace(self.LABELLED, label_zooms=(0.0,) * (count + 1))
        with pytest.raises(ValueError):
            build_label_element(layer)

    def test_a_clustered_layers_popup_opens_on_points_only(self) -> None:
        layer = make_layer(
            cluster_max_zoom=9,
            popup=PopupSpec(enabled=True, fields=(PopupFieldSpec(name="name"),)),
        )
        assert 'pick="point"' in build_popup_elements(layer)

    def test_an_unclustered_layers_popup_opens_on_anything(self) -> None:
        layer = make_layer(
            popup=PopupSpec(enabled=True, fields=(PopupFieldSpec(name="name"),)),
        )
        assert "pick=" not in build_popup_elements(layer)


class TestVectorTimeSlider:
    """A vector layer that follows QGIS's time: the runtime's field slider,
    and the filter the layer opens with (`core.vector_time`)."""

    TIME = LayerTimeSpec(
        field_name="qgis_time_ms",
        start=1_583_366_400_000,
        low=1_583_280_000_000,
        window=86_400_000,
        duration=10_000,
        date_style="date",
    )

    def test_the_slider_is_headed_by_the_layer_and_labels_in_utc(
        self, known_attributes
    ) -> None:
        layer = make_layer(name="Quakes", time=self.TIME)
        widgets = build_widget_elements(make_project(layers=(layer,)))
        (slider,) = re.findall(r'<om-widget type="time-slider"[^>]*>', widgets)
        attributes = dict(re.findall(r'([\w-]+)="([^"]*)"', slider))
        assert attributes == {
            "type": "time-slider",
            "layer": "layer1",
            "field": "qgis_time_ms",
            "title": "Quakes",
            "window": "86400000",
            "duration": "10000",
            "format": "date",
            "date-style": "date",
            "time-zone": "UTC",
            "position": WIDGET_POSITIONS["time-slider"],
        }
        assert set(attributes) <= known_attributes["om-widget"]
        markup = build_layer_element(layer)
        assert 'filter-field="qgis_time_ms"' in markup
        assert 'filter-range="[1583280000000, 1583366400000]"' in markup

    def test_accumulated_features_have_no_window(self) -> None:
        layer = make_layer(time=replace(self.TIME, window=None))
        widgets = build_widget_elements(make_project(layers=(layer,)))
        assert "window=" not in widgets and 'field="qgis_time_ms"' in widgets

    def test_beside_a_filter_slider_both_ranges_are_declared(self) -> None:
        from nika_onlymap_exporter.core.export_ir import FilterKind, LayerFilterSpec

        panel = LayerFilterSpec("mag", "Magnitude", FilterKind.NUMBER, (1.0, 7.5))
        layer = make_layer(filter=panel, time=self.TIME)
        markup = build_layer_element(layer)
        assert "filter-field=" not in markup
        (ranges,) = re.findall(
            r"filter-fields='([^']*)'|filter-fields=\"([^\"]*)\"", markup
        )
        import html

        declared = json.loads(html.unescape(next(r for r in ranges if r)))
        assert declared == [
            {"field": "mag", "range": [1.0, 7.5]},
            {"field": "qgis_time_ms", "range": [self.TIME.low, self.TIME.start]},
        ]

    def test_beside_tick_boxes_the_time_keeps_its_own_range(self) -> None:
        from nika_onlymap_exporter.core.export_ir import FilterKind, LayerFilterSpec

        panel = LayerFilterSpec("kind", "Kind", FilterKind.TEXT, categories=("a",))
        markup = build_layer_element(make_layer(filter=panel, time=self.TIME))
        assert 'filter-category="kind"' in markup
        assert 'filter-field="qgis_time_ms"' in markup
