"""The label search: which labels it lists, and the widget it is written as.

What the reader does with it - typing, picking, where the map flies - is
`tests/browser/test_search_widget.py`.
"""

from __future__ import annotations

import html
import json
import re

from nika_onlymap_exporter.core.export_ir import (
    Color,
    ExportLayer,
    ExportProject,
    ExportSettings,
    Extent,
    GeometryKind,
    LabelingSpec,
    LineLabelRepeat,
    PopupSpec,
    RendererKind,
    RendererSpec,
    SourceKind,
    SymbolSpec,
)
from nika_onlymap_exporter.core.label_points import (
    LABEL_PROPERTY,
    build_label_collection_noting_repeats,
)
from nika_onlymap_exporter.core.manifest_builder import (
    MIN_ZOOM_PROPERTY,
    SEARCH_CENTRE_PROPERTY,
    SEARCH_EXTENT_PROPERTY,
    SEARCH_WIDGET_PATH,
    build_label_element,
    build_manifest,
    build_search_widget,
    build_widget_elements,
)
from nika_onlymap_exporter.writers.onlymap_writer import _widget_color_block

BLACK = Color(r=0, g=0, b=0)


def _feature(geometry: dict, name: str) -> dict:
    return {"type": "Feature", "geometry": geometry, "properties": {"name": name}}


def _layer(features: list[dict], **overrides) -> ExportLayer:
    labeling = overrides.pop("labeling", LabelingSpec(enabled=True, field_name="name"))
    defaults: dict = dict(
        layer_id="places",
        name="Places",
        geometry_kind=GeometryKind.POINT,
        source_kind=SourceKind.FILE,
        feature_count=len(features),
        geojson={"type": "FeatureCollection", "features": features},
        renderer=RendererSpec(
            kind=RendererKind.SINGLE, symbol=SymbolSpec(fill_color=BLACK)
        ),
        labeling=labeling,
        popup=PopupSpec(enabled=False),
    )
    defaults.update(overrides)
    return ExportLayer(**defaults)


def _project(*layers: ExportLayer, **settings) -> ExportProject:
    return ExportProject(
        title="Search",
        layers=layers,
        extent=Extent(west=0.0, south=0.0, east=1.0, north=1.0),
        settings=ExportSettings(**settings),
    )


POINTS = [
    _feature({"type": "Point", "coordinates": [0.1, 0.2]}, "Bajío"),
    _feature({"type": "Point", "coordinates": [0.5, 0.5]}, "931"),
]


def _rows(markup: str) -> list[dict]:
    payload = markup.split('<script type="application/json">')[1].split("</script>")[0]
    return json.loads(payload)["features"]


def _listed(markup: str) -> list[dict]:
    return [
        row["properties"]
        for row in _rows(markup)
        if SEARCH_EXTENT_PROPERTY in row["properties"]
    ]


def _data_layers(widgets: str) -> list[dict]:
    match = re.search(r'class="q2w-search" data-layers="([^"]*)"', widgets)
    assert match, widgets
    return json.loads(html.unescape(match.group(1)))


class TestTheWidget:
    def test_a_labelled_map_gets_the_search_under_the_legend(self) -> None:
        widgets = build_widget_elements(_project(_layer(POINTS)))
        assert widgets.index('type="legend"') < widgets.index('class="q2w-search"')
        assert 'position="top-right"' in widgets.split('class="q2w-search"')[0][-60:]
        assert _data_layers(widgets) == [
            {"id": "places-labels", "name": "Places", "min": 0.0, "max": None}
        ]

    def test_switched_off_there_is_no_search(self) -> None:
        widgets = build_widget_elements(_project(_layer(POINTS), show_search=False))
        assert "q2w-search" not in widgets

    def test_a_map_without_labels_has_nothing_to_search(self) -> None:
        layer = _layer(POINTS, labeling=LabelingSpec(enabled=False))
        assert build_search_widget(_project(layer)) == ""

    def test_every_labelled_layer_is_listed_with_its_zoom_range(self) -> None:
        roads = _layer(POINTS, layer_id="roads", name="Roads")
        towns = _layer(
            POINTS, layer_id="towns", name="Towns", visible_zoom_range=(8.0, 15.0)
        )
        widgets = build_widget_elements(_project(roads, towns))
        assert _data_layers(widgets) == [
            {"id": "roads-labels", "name": "Roads", "min": 0.0, "max": None},
            {"id": "towns-labels", "name": "Towns", "min": 8.0, "max": 15.0},
        ]

    def test_the_layers_survive_a_name_with_quotes_and_ampersands(self) -> None:
        layer = _layer(POINTS, name='Roads & "rivers" <main>')
        widgets = build_widget_elements(_project(layer))
        assert _data_layers(widgets)[0]["name"] == 'Roads & "rivers" <main>'

    def test_the_script_reads_the_properties_the_label_rows_carry(self) -> None:
        template = SEARCH_WIDGET_PATH.read_text(encoding="utf-8")
        for name in (LABEL_PROPERTY, MIN_ZOOM_PROPERTY, SEARCH_EXTENT_PROPERTY):
            assert f"properties.{name}" in template

    def test_every_placeholder_is_filled(self) -> None:
        widgets = build_search_widget(_project(_layer(POINTS)))
        assert "@POSITION@" not in widgets and "@LAYERS@" not in widgets
        assert "@MOTION@" not in widgets

    def test_the_camera_flies_unless_motion_is_reduced(self) -> None:
        flies = build_search_widget(_project(_layer(POINTS)))
        jumps = build_search_widget(_project(_layer(POINTS), reduce_motion=True))
        assert 'data-motion="full"' in flies
        assert 'data-motion="reduce"' in jumps

    def test_the_widget_sits_inside_the_map(self) -> None:
        manifest = build_manifest(_project(_layer(POINTS)))
        assert manifest.index('class="q2w-search"') < manifest.index("</om-map>")


class TestWhichLabelsAreListed:
    def test_each_feature_is_listed_once_with_its_bounds(self) -> None:
        listed = _listed(build_label_element(_layer(POINTS), searchable=True))
        assert [row[LABEL_PROPERTY] for row in listed] == ["Bajío", "931"]
        assert listed[0][SEARCH_EXTENT_PROPERTY] == [0.1, 0.2, 0.1, 0.2]

    def test_nothing_is_marked_with_the_search_off(self) -> None:
        assert _listed(build_label_element(_layer(POINTS))) == []

    def test_a_polygon_carries_its_whole_bounds(self) -> None:
        ring = [[0.0, 0.0], [2.0, 0.0], [2.0, 1.0], [0.0, 1.0], [0.0, 0.0]]
        layer = _layer(
            [_feature({"type": "Polygon", "coordinates": [ring]}, "Field")],
            geometry_kind=GeometryKind.POLYGON,
        )
        listed = _listed(build_label_element(layer, searchable=True))
        assert listed[0][SEARCH_EXTENT_PROPERTY] == [0.0, 0.0, 2.0, 1.0]

    def test_a_multipoint_labelled_at_every_point_is_listed_once(self) -> None:
        points = [[0.0, 0.0], [1.0, 1.0], [2.0, 0.5]]
        layer = _layer([_feature({"type": "MultiPoint", "coordinates": points}, "Hut")])
        markup = build_label_element(layer, searchable=True)
        assert len(_rows(markup)) == 3
        assert [row[SEARCH_EXTENT_PROPERTY] for row in _listed(markup)] == [
            [0.0, 0.0, 2.0, 1.0]
        ]

    def test_a_line_labelled_along_its_length_is_listed_at_its_middle(self) -> None:
        line = _feature(
            {"type": "LineString", "coordinates": [[0.0, 0.0], [1.0, 0.0]]}, "Main St"
        )
        labeling = LabelingSpec(
            enabled=True,
            field_name="name",
            measure_plane="degrees",
            repeat=LineLabelRepeat(0.05, 1e-4),
        )
        layer = _layer([line], geometry_kind=GeometryKind.LINE, labeling=labeling)
        markup = build_label_element(layer, searchable=True)
        rows = _rows(markup)
        assert len(rows) > 3
        _, repeats = build_label_collection_noting_repeats(
            layer.geojson, "name", plane="degrees", repeat=labeling.repeat
        )
        middle = next(i for i in range(len(rows)) if i not in repeats.extras)
        listed = [
            i
            for i, row in enumerate(rows)
            if SEARCH_EXTENT_PROPERTY in row["properties"]
        ]
        assert listed == [middle]

    def test_a_line_is_centred_halfway_along_it_not_on_a_label(self) -> None:
        line = _feature(
            {"type": "LineString", "coordinates": [[0.0, 0.0], [3.0, 0.0], [3.0, 1.0]]},
            "Main St",
        )
        labeling = LabelingSpec(
            enabled=True,
            field_name="name",
            measure_plane="degrees",
            repeat=LineLabelRepeat(0.05, 1e-4),
        )
        layer = _layer([line], geometry_kind=GeometryKind.LINE, labeling=labeling)
        (listed,) = _listed(build_label_element(layer, searchable=True))
        assert listed[SEARCH_CENTRE_PROPERTY] == [2.0, 0.0]

    def test_a_point_or_an_area_is_centred_on_its_label(self) -> None:
        listed = _listed(build_label_element(_layer(POINTS), searchable=True))
        assert all(SEARCH_CENTRE_PROPERTY not in row for row in listed)

    def test_a_label_left_out_for_want_of_room_is_not_listed(self) -> None:
        layer = _layer(POINTS, label_zooms=(3.0, None))
        listed = _listed(build_label_element(layer, searchable=True))
        assert [row[LABEL_PROPERTY] for row in listed] == ["Bajío"]
        assert listed[0][MIN_ZOOM_PROPERTY] == 3.0

    def test_the_earliest_of_a_features_labels_is_the_one_listed(self) -> None:
        points = [[0.0, 0.0], [1.0, 1.0], [2.0, 0.5]]
        layer = _layer(
            [_feature({"type": "MultiPoint", "coordinates": points}, "Hut")],
            label_zooms=(9.0, None, 4.5),
        )
        listed = _listed(build_label_element(layer, searchable=True))
        assert [row[MIN_ZOOM_PROPERTY] for row in listed] == [4.5]


class TestScaledControls:
    def test_the_legend_corner_scales_as_one_with_the_search_in_it(self) -> None:
        block = _widget_color_block(_project(_layer(POINTS), chrome_scale=1.5))
        assert (
            '[data-om-widget-slot="top-end"] {\n        transform: scale(1.5);' in block
        )

    def test_without_the_search_the_corner_is_left_as_it_was(self) -> None:
        block = _widget_color_block(
            _project(_layer(POINTS), chrome_scale=1.5, show_search=False)
        )
        assert '[data-om-widget-slot="top-end"] {\n        transform' not in block
