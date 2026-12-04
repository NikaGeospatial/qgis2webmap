"""Choosing the zoom each label has room from, and where points stop merging.

Copyright (C) 2026 NIKA
SPDX-License-Identifier: GPL-2.0-or-later
"""

from __future__ import annotations

from nika_onlymap_exporter.core.declutter import (
    CLUSTER_MIN_POINTS,
    STEPS_PER_ZOOM,
    LabelStaging,
    _unit,
    cluster_max_zoom,
    declutter_layer,
    declutter_noting_stacks,
    label_extent,
    stage_labels,
    stage_together,
)
from nika_onlymap_exporter.core.export_ir import (
    ExportLayer,
    GeometryKind,
    LabelingSpec,
    RendererKind,
    RendererSpec,
    SourceKind,
    SymbolSpec,
)


def _grid(
    count: int, spacing: float, text: str = "Label"
) -> list[tuple[float, float, str]]:
    """`count` points in a row near the equator, `spacing` degrees apart."""
    return [(i * spacing, 0.0, text) for i in range(count)]


def _staged(
    labels: list[tuple[float, float, str]], font_px: float = 12, **options: object
) -> list[float | None]:
    return stage_labels(
        [(lon, lat) for lon, lat, _ in labels],
        [label_extent(text, font_px) for _, _, text in labels],
        **options,  # type: ignore[arg-type]
    )


def _overlapping_pairs(
    labels: list[tuple[float, float, str]], zooms: list[float | None], zoom: float
) -> list[tuple[int, int]]:
    """The pairs of labels shown at `zoom` whose boxes overlap there, checked
    pair by pair rather than through the grid the staging uses."""
    scale = 512.0 * 2**zoom
    shown = [i for i, z in enumerate(zooms) if z is not None and z <= zoom]
    boxes = []
    for i in shown:
        lon, lat, text = labels[i]
        ux, uy = _unit(lon, lat)
        left, top, right, bottom = label_extent(text, 12)
        boxes.append(
            (
                ux * scale + left,
                uy * scale + top,
                ux * scale + right,
                uy * scale + bottom,
            )
        )
    return [
        (shown[a], shown[b])
        for a in range(len(boxes))
        for b in range(a + 1, len(boxes))
        if boxes[a][0] < boxes[b][2]
        and boxes[b][0] < boxes[a][2]
        and boxes[a][1] < boxes[b][3]
        and boxes[b][1] < boxes[a][3]
    ]


class TestStageLabels:
    def test_spread_out_labels_all_show_from_the_start(self) -> None:
        # 90 degrees apart (~128 px at zoom 0): room for a short label at every zoom.
        assert _staged(_grid(4, 90.0)) == [0.0] * 4

    def test_dense_labels_appear_a_few_at_a_time(self) -> None:
        """~110 m apart: one label zoomed right out, every one by street level,
        and more at each zoom in between."""
        zooms = _staged(_grid(50, 0.001))
        assert zooms[0] == 0.0
        assert all(z is not None for z in zooms)
        shown = [
            sum(1 for z in zooms if z is not None and z <= zoom) for zoom in range(19)
        ]
        assert shown == sorted(shown)
        assert shown[0] < shown[12] < shown[18] == 50

    def test_no_two_shown_labels_ever_overlap(self) -> None:
        labels = [
            (lon * 0.0007 + (lat % 3) * 0.0002, lat * 0.0004, f"Place {lon * 7 + lat}")
            for lon in range(12)
            for lat in range(9)
        ]
        zooms = _staged(labels)
        for step in range(0, 20 * STEPS_PER_ZOOM):
            assert _overlapping_pairs(labels, zooms, step / STEPS_PER_ZOOM) == []

    def test_zooms_are_tenths_not_whole_zooms(self) -> None:
        """Two labels that part at x.4 show from x.4, not from the next zoom."""
        zooms = _staged(_grid(2, 0.01))
        assert zooms[0] == 0.0
        assert zooms[1] is not None and zooms[1] != int(zooms[1])

    def test_the_label_first_in_order_wins_a_collision(self) -> None:
        pair = _grid(2, 0.001)
        assert _staged(pair)[0] == 0.0
        assert _staged(pair, order=[1, 0])[1] == 0.0
        assert _staged(pair, order=[1, 0])[0] == _staged(pair)[1]

    def test_longer_text_needs_a_closer_zoom(self) -> None:
        short = _staged(_grid(2, 0.01, "A"))[1]
        long = _staged(_grid(2, 0.01, "A much longer label"))[1]
        assert short is not None and long is not None
        assert long > short

    def test_a_single_label_never_hides(self) -> None:
        assert _staged(_grid(1, 1.0)) == [0.0]

    def test_labels_at_one_spot_show_once(self) -> None:
        """They never part, so the first is shown and the rest never are."""
        assert _staged([(5.0, 5.0, "Site")] * 3) == [0.0, None, None]

    def test_staging_starts_at_first_and_stops_before_last(self) -> None:
        zooms = _staged(_grid(50, 0.001), first=9.0, last=14.0)
        assert min(z for z in zooms if z is not None) == 9.0
        assert all(z is None or z < 14.0 for z in zooms)
        assert None in zooms

    def test_the_box_follows_the_anchor_and_baseline(self) -> None:
        """Anchored at its start a label reaches right of its point, at its end
        left of it; on its top baseline it hangs below the point."""
        start = label_extent("Long label", 12, anchor="start", baseline="top")
        assert start[0] == 0.0 < start[2] and start[1] == 0.0 < start[3]
        end = label_extent("Long label", 12, anchor="end", baseline="bottom")
        assert end[0] < end[2] == 0.0 and end[1] < end[3] == 0.0
        middle = label_extent("Long label", 12)
        assert middle[0] == -middle[2] and middle[1] == -middle[3]

    def test_wide_glyphs_and_bold_are_wider(self) -> None:
        def width(extent: tuple[float, float, float, float]) -> float:
            return extent[2] - extent[0]

        assert width(label_extent("iiii", 12)) < width(label_extent("MMMM", 12))
        assert width(label_extent("東京", 12)) > width(label_extent("ab", 12))
        assert width(label_extent("Name", 12, bold=True)) > width(
            label_extent("Name", 12)
        )
        assert width(label_extent("Ünïcódé", 12)) == width(label_extent("Unicode", 12))


class TestClusterMaxZoom:
    def test_a_small_layer_does_not_cluster(self) -> None:
        points = [(x, y) for x, y, _ in _grid(CLUSTER_MIN_POINTS - 1, 0.001)]
        assert cluster_max_zoom(points, radius_px=4) is None

    def test_a_dense_layer_clusters_until_its_points_have_room(self) -> None:
        points = [(x, y) for x, y, _ in _grid(500, 0.001)]
        zoom = cluster_max_zoom(points, radius_px=4)
        assert zoom is not None
        assert 8 <= zoom <= 18

    def test_a_large_but_spread_layer_does_not_cluster(self) -> None:
        # A 10 x 10 world grid, 16+ degrees apart: every marker has room even
        # zoomed right out.
        points = [
            (-170.0 + 34 * i, -72.0 + 16 * j) for i in range(10) for j in range(10)
        ]
        assert len(points) >= CLUSTER_MIN_POINTS
        assert cluster_max_zoom(points, radius_px=3) is None


def test_points_at_one_spot_count_as_one_pile_for_labels() -> None:
    """Repeat samples at a few well-spaced sites must not hold the labels until
    the last zoom: points at one spot never separate. They still cluster, so
    each site shows how many samples it has."""
    sites = [(-150.0 + 30 * i, 0.0) for i in range(10)]
    points = [site for site in sites for _ in range(20)]
    assert cluster_max_zoom(points, radius_px=4) is not None
    labels = [(lon, lat, "Site") for lon, lat in points]
    zooms = _staged(labels)
    # One label per site, from where the sites themselves part.
    assert [z for z in zooms if z is not None] == [0.0] * 10


def test_a_wrapped_label_is_as_wide_as_its_longest_line() -> None:
    one_line = _staged(_grid(2, 0.01, "Long label text here"))[1]
    wrapped = _staged(_grid(2, 0.01, "Long label\ntext here"))[1]
    assert one_line is not None and wrapped is not None
    assert wrapped < one_line


def _layer(
    count: int,
    spacing: float,
    kind: GeometryKind = GeometryKind.POINT,
    labelled: bool = True,
    **overrides: object,
) -> ExportLayer:
    geometry = "Point" if kind is GeometryKind.POINT else "LineString"
    features = [
        {
            "type": "Feature",
            "geometry": {
                "type": geometry,
                "coordinates": [x, y]
                if geometry == "Point"
                else [[x, y], [x + spacing / 2, y]],
            },
            "properties": {"name": f"Place {i}"},
        }
        for i, (x, y, _) in enumerate(_grid(count, spacing))
    ]
    fields: dict[str, object] = dict(
        layer_id="places",
        name="Places",
        geometry_kind=kind,
        source_kind=SourceKind.FILE,
        feature_count=count,
        geojson={"type": "FeatureCollection", "features": features},
        renderer=RendererSpec(kind=RendererKind.SINGLE, symbol=SymbolSpec(radius=4)),
        labeling=LabelingSpec(enabled=labelled, field_name="name"),
    )
    fields.update(overrides)
    return ExportLayer(**fields)  # type: ignore[arg-type]


def _staged_together(*layers: ExportLayer) -> list[ExportLayer]:
    """`layers`, bottom first, with their labels staged across all of them."""
    stagings: list[LabelStaging] = []
    read = [declutter_noting_stacks(layer, 12, stagings)[0] for layer in layers]
    return stage_together(read, stagings)


class TestLabelsAcrossLayers:
    """QGIS keeps labels apart across layers, the top layer's placed first."""

    def test_where_two_layers_label_one_spot_the_top_one_wins(self) -> None:
        under = _layer(1, 1.0, layer_id="under", name="Under")
        over = _layer(1, 1.0, layer_id="over", name="Over")
        under, over = _staged_together(under, over)
        assert over.label_zooms is None  # shown wherever its labels show
        assert under.label_zooms == (None,)

    def test_a_layer_that_stops_showing_stops_keeping_others_off(self) -> None:
        under = _layer(1, 1.0, layer_id="under", name="Under")
        over = _layer(
            1, 1.0, layer_id="over", name="Over", visible_zoom_range=(0.0, 5.0)
        )
        under, over = _staged_together(under, over)
        assert under.label_zooms == (5.0,)

    def test_layers_apart_on_the_map_do_not_wait_for_each_other(self) -> None:
        under = _layer(3, 1.0, layer_id="under", name="Under")
        over = _layer(
            3,
            1.0,
            layer_id="over",
            name="Over",
            geojson={
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "geometry": {"type": "Point", "coordinates": [100.0 + i, 40.0]},
                        "properties": {"name": f"Place {i}"},
                    }
                    for i in range(3)
                ],
            },
        )
        alone = [declutter_layer(layer, 12) for layer in (under, over)]
        assert [layer.label_zooms for layer in _staged_together(under, over)] == [
            layer.label_zooms for layer in alone
        ]


class TestDeclutterLayer:
    def test_a_dense_point_layer_clusters_and_its_labels_wait_for_the_split(
        self,
    ) -> None:
        layer = declutter_layer(_layer(500, 0.001), default_font_px=12)
        assert layer.cluster_max_zoom is not None
        assert layer.label_min_zoom is not None
        assert layer.label_min_zoom > layer.cluster_max_zoom

    def test_lines_never_cluster_but_their_labels_still_wait(self) -> None:
        layer = declutter_layer(
            _layer(500, 0.001, kind=GeometryKind.LINE), default_font_px=12
        )
        assert layer.cluster_max_zoom is None
        assert layer.label_min_zoom is None
        assert layer.label_zooms is not None
        assert len({zoom for zoom in layer.label_zooms}) > 1

    def test_an_unlabelled_layer_gets_no_label_limit(self) -> None:
        layer = declutter_layer(_layer(500, 0.001, labelled=False), default_font_px=12)
        assert layer.label_min_zoom is None
        assert layer.label_zooms is None

    def test_labels_with_room_wherever_the_layer_shows_are_not_staged(self) -> None:
        layer = declutter_layer(
            _layer(50, 0.01, visible_zoom_range=(17.0, 30.0)), default_font_px=12
        )
        assert layer.label_min_zoom is None
        assert layer.label_zooms is None

    def test_labels_are_staged_from_the_layers_own_range(self) -> None:
        layer = declutter_layer(
            _layer(50, 0.001, visible_zoom_range=(9.0, 30.0)), default_font_px=12
        )
        assert layer.label_zooms is not None
        assert min(z for z in layer.label_zooms if z is not None) == 9.0

    def test_a_sparse_layer_is_returned_unchanged(self) -> None:
        original = _layer(4, 90.0)
        assert declutter_layer(original, default_font_px=12) is original

    def test_small_labels_on_big_markers_still_wait_for_the_bubbles(self) -> None:
        # Tiny text would fit long before 30-px markers stop merging; a bubble
        # must not wear one point's name.
        layer = declutter_layer(
            _layer(
                500,
                0.001,
                renderer=RendererSpec(
                    kind=RendererKind.SINGLE, symbol=SymbolSpec(radius=30)
                ),
                labeling=LabelingSpec(enabled=True, field_name="name", font_size=2),
            ),
            default_font_px=12,
        )
        assert layer.cluster_max_zoom is not None
        assert layer.label_min_zoom == layer.cluster_max_zoom + 1
        assert layer.label_zooms is None or all(
            zoom is None or zoom >= layer.label_min_zoom for zoom in layer.label_zooms
        )


def test_stacked_samples_cluster_but_do_not_hold_their_labels_back() -> None:
    """Ten well-spaced sites, twenty samples each: the stacks stay counted
    bubbles at every zoom, and the labels show once the sites have room."""
    sites = [(-150.0 + 30 * i, 0.0) for i in range(10)]
    features = [
        {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [x, y]},
            "properties": {"name": f"Site {n}"},
        }
        for n, (x, y) in enumerate(sites)
        for _ in range(20)
    ]
    layer = _layer(
        200,
        0.001,
        geojson={"type": "FeatureCollection", "features": features},
    )
    result = declutter_layer(layer, default_font_px=12)
    assert result.cluster_max_zoom is not None
    assert result.label_min_zoom is None or result.label_min_zoom <= 3


def test_every_part_of_a_multipolygon_counts_towards_the_crowding() -> None:
    """With "Label every part" a multi-part feature is many labels on the map,
    so they are staged against each other, not taken as one."""
    squares = [
        [[[x, 0.0], [x + 0.0005, 0.0], [x + 0.0005, 0.0005], [x, 0.0005], [x, 0.0]]]
        for x in (i * 0.001 for i in range(50))
    ]
    feature = {
        "type": "Feature",
        "geometry": {"type": "MultiPolygon", "coordinates": squares},
        "properties": {"name": "Shoals"},
    }

    def decluttered(per_part: bool) -> ExportLayer:
        layer = ExportLayer(
            layer_id="shoals",
            name="Shoals",
            geometry_kind=GeometryKind.POLYGON,
            source_kind=SourceKind.FILE,
            feature_count=1,
            geojson={"type": "FeatureCollection", "features": [feature]},
            renderer=RendererSpec(kind=RendererKind.SINGLE, symbol=SymbolSpec()),
            labeling=LabelingSpec(enabled=True, field_name="name", per_part=per_part),
        )
        return declutter_layer(layer, default_font_px=12)

    assert decluttered(per_part=False).label_zooms is None
    assert decluttered(per_part=True).label_zooms is not None
