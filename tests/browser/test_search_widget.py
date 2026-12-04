"""The label search, used the way a reader uses it.

The widget is ours (`templates/search-widget.html`): typing lists the labels
that match, accents and case aside, with the layer each is on when there is
more than one; Enter or a press picks one and the map flies to it, framing the
feature it names but never so far out that its label is hidden, or jumps there
when the map was exported with Reduce motion. At rest the box is as wide as
the legend above it and widens while it is in use. These tests type into the
box and read the camera the map lands on.

Copyright (C) 2026 NIKA
SPDX-License-Identifier: GPL-2.0-or-later
"""

from __future__ import annotations

import math

import pytest
from test_exported_map import open_map, require_webgl, wait_until_drawn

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
from nika_onlymap_exporter.writers.onlymap_writer import OnlyMapWriter

BOX = "om-widget.q2w-search input.query"
OPTIONS = "om-widget.q2w-search li[role=option]"
LIST = "om-widget.q2w-search .results"

BAJIO = (10.0, 5.0)
# The big field's label sits at its centre; it fits the map at about zoom 8,
# but its label only has room from 9.
FIELD = ((0.0, 0.0), (2.0, 1.0))
FIELD_LABEL_ZOOM = 9.0
# A wide plain whose label shows at any zoom: the map frames all of it.
PLAIN = ((20.0, 0.0), (24.0, 2.0))
# Waits until the camera stops: whenSettled alone resolves while a flight on a
# map with no basemap is still under way, so the camera is read until four
# readings 100 ms apart agree (a slow frame can repeat one reading mid-flight).
STILL = """async function still(el) {
  await el.whenSettled({timeout: 20000});
  let last = JSON.stringify(el.getCamera());
  let same = 0;
  for (let i = 0; i < 300 && same < 3; i += 1) {
    await new Promise((done) => setTimeout(done, 100));
    const now = JSON.stringify(el.getCamera());
    same = now === last ? same + 1 : 0;
    last = now;
  }
}"""
# How long the camera moves for after a pick: the flight takes 1.5 s, a jump
# none (the reading ends three waits past the last move).
SETTLING = (
    """async (box) => {
  const el = document.querySelector('om-map');
  const still = """
    + STILL
    + """;
  await still(el);
  const start = performance.now();
  box.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', bubbles: true}));
  await still(el);
  return performance.now() - start;
}"""
)
# The widths of the legend and of the search box under it, as drawn: the box
# inside the widget, which could be narrower than the widget around it.
WIDTHS = """() => [
  document.querySelector('om-widget[type=legend]'),
  document.querySelector('om-widget.q2w-search').shadowRoot.querySelector('.panel'),
].map((element) => element.getBoundingClientRect().width)"""
# The width the box widens to while in use.
IN_USE_WIDTH = 240
CAMERA = (
    """async () => {
  const el = document.querySelector('om-map');
  await ("""
    + STILL
    + """)(el);
  return el.getCamera();
}"""
)
# A bent line 8 degrees long, labelled again and again along it: halfway along
# it is (34, 0), where none of its labels need be.
RIVER = [[30.0, 0.0], [36.0, 0.0], [36.0, 2.0]]
RIVER_MIDDLE = (34.0, 0.0)
# deck.gl's world is 512 pixels wide at zoom 0, as the widget reckons it.
WORLD_PX = 512


def _feature(geometry: dict, name: str) -> dict:
    return {"type": "Feature", "geometry": geometry, "properties": {"name": name}}


def _box(corners) -> dict:
    (west, south), (east, north) = corners
    ring = [[west, south], [east, south], [east, north], [west, north], [west, south]]
    return {"type": "Polygon", "coordinates": [ring]}


def _layer(layer_id, name, kind, features, zooms=None, labeling=None) -> ExportLayer:
    return ExportLayer(
        layer_id=layer_id,
        name=name,
        geometry_kind=kind,
        source_kind=SourceKind.FILE,
        feature_count=len(features),
        geojson={"type": "FeatureCollection", "features": features},
        renderer=RendererSpec(
            kind=RendererKind.SINGLE,
            symbol=SymbolSpec(fill_color=Color(r=31, g=119, b=180), radius=4.0),
        ),
        labeling=labeling or LabelingSpec(enabled=True, field_name="name"),
        popup=PopupSpec(enabled=False),
        label_zooms=zooms,
    )


def _project(settings: ExportSettings) -> ExportProject:
    towns = _layer(
        "towns",
        "Towns",
        GeometryKind.POINT,
        [
            _feature({"type": "Point", "coordinates": list(BAJIO)}, "Bajío"),
            _feature({"type": "Point", "coordinates": [10.2, 5.2]}, "Bajo Verde"),
            _feature({"type": "Point", "coordinates": [10.6, 4.8]}, "931"),
        ],
    )
    sections = _layer(
        "sections",
        "Sections",
        GeometryKind.POLYGON,
        [_feature(_box(FIELD), "931"), _feature(_box(PLAIN), "Wide plain")],
        zooms=(FIELD_LABEL_ZOOM, 0.0),
    )
    rivers = _layer(
        "rivers",
        "Rivers",
        GeometryKind.LINE,
        [_feature({"type": "LineString", "coordinates": RIVER}, "Long River")],
        labeling=LabelingSpec(
            enabled=True,
            field_name="name",
            measure_plane="degrees",
            repeat=LineLabelRepeat(0.5, 1e-2),
        ),
    )
    return ExportProject(
        title="Search map",
        layers=(sections, rivers, towns),
        extent=Extent(west=0.0, south=0.0, east=24.0, north=6.0),
        settings=settings,
    )


@pytest.fixture(scope="module")
def search_map(runtime, tmp_path_factory):
    destination = tmp_path_factory.mktemp("search")
    return (
        OnlyMapWriter(runtime_provider=runtime)
        .write(_project(ExportSettings(show_title=False)), destination)
        .entry_path
    )


@pytest.fixture(scope="module")
def unsearchable_map(runtime, tmp_path_factory):
    destination = tmp_path_factory.mktemp("no-search")
    settings = ExportSettings(show_title=False, show_search=False)
    return (
        OnlyMapWriter(runtime_provider=runtime)
        .write(_project(settings), destination)
        .entry_path
    )


# Wider than the box ever widens to: the box keeps the legend's width throughout.
WIDE_LEGEND = 300


@pytest.fixture(scope="module")
def wide_legend_map(runtime, tmp_path_factory):
    destination = tmp_path_factory.mktemp("wide-legend")
    settings = ExportSettings(show_title=False, legend_width=WIDE_LEGEND)
    return (
        OnlyMapWriter(runtime_provider=runtime)
        .write(_project(settings), destination)
        .entry_path
    )


@pytest.fixture(scope="module")
def still_map(runtime, tmp_path_factory):
    destination = tmp_path_factory.mktemp("reduced-motion")
    settings = ExportSettings(show_title=False, reduce_motion=True)
    return (
        OnlyMapWriter(runtime_provider=runtime)
        .write(_project(settings), destination)
        .entry_path
    )


def _open(page, path):
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": 900, "height": 650})
    open_map(page, path)
    require_webgl(page)
    page.wait_for_selector("om-map canvas", timeout=30_000)
    wait_until_drawn(page)
    return errors


@pytest.fixture
def opened(page, search_map):
    errors = _open(page, search_map)
    yield page
    assert not errors, errors


@pytest.fixture
def opened_still(page, still_map):
    errors = _open(page, still_map)
    yield page
    assert not errors, errors


def _names(page) -> list[str]:
    return [
        text.strip() for text in page.locator(f"{OPTIONS} .name").all_text_contents()
    ]


def _type(page, text: str) -> None:
    box = page.locator(BOX)
    box.click()
    box.fill("")
    box.press_sequentially(text, delay=30)
    page.wait_for_function(
        "() => !document.querySelector('om-widget.q2w-search')"
        ".shadowRoot.querySelector('.results').hidden",
        timeout=10_000,
    )


def _fit(span_degrees: float, pixels: float) -> float:
    return math.log2(pixels * 0.8 / (2 * span_degrees / 360 * WORLD_PX))


class TestFindingALabel:
    def test_typing_lists_the_labels_that_start_with_it(self, opened) -> None:
        _type(opened, "baj")
        assert _names(opened) == ["Bajío", "Bajo Verde"]

    def test_accents_and_case_do_not_matter(self, opened) -> None:
        _type(opened, "BAJIO")
        assert _names(opened) == ["Bajío"]
        bold = opened.locator(f"{OPTIONS} .name b").first.text_content()
        assert bold == "Bajío"

    def test_one_label_on_two_layers_is_listed_once_per_layer(self, opened) -> None:
        _type(opened, "931")
        layers = [
            text.strip()
            for text in opened.locator(f"{OPTIONS} .layer").all_text_contents()
        ]
        assert _names(opened) == ["931", "931"]
        assert layers == ["Sections", "Towns"]

    def test_no_match_says_so(self, opened) -> None:
        _type(opened, "zzz")
        assert opened.locator(OPTIONS).count() == 0
        assert "No labels match" in opened.locator(LIST).text_content()

    def test_escape_closes_the_list_then_clears_the_box(self, opened) -> None:
        _type(opened, "baj")
        opened.locator(BOX).press("Escape")
        assert opened.locator(LIST).is_hidden()
        assert opened.locator(BOX).input_value() == "baj"
        opened.locator(BOX).press("Escape")
        assert opened.locator(BOX).input_value() == ""


class TestPickingALabel:
    def test_enter_centres_the_map_on_a_point_at_street_level(self, opened) -> None:
        _type(opened, "bajio")
        opened.locator(BOX).press("Enter")
        camera = opened.evaluate(CAMERA)
        assert camera["longitude"] == pytest.approx(BAJIO[0], abs=1e-4)
        assert camera["latitude"] == pytest.approx(BAJIO[1], abs=1e-4)
        assert camera["zoom"] == pytest.approx(16.0, abs=0.01)
        assert opened.locator(LIST).is_hidden()
        assert opened.locator(BOX).input_value() == "Bajío"

    def test_a_feature_is_never_framed_further_out_than_its_label_shows(
        self, opened
    ) -> None:
        assert _fit(1.0, 900) < FIELD_LABEL_ZOOM
        _type(opened, "931")
        opened.locator(BOX).press("ArrowDown")
        opened.locator(BOX).press("Enter")
        camera = opened.evaluate(CAMERA)
        assert camera["longitude"] == pytest.approx(1.0, abs=1e-3)
        assert camera["zoom"] == pytest.approx(FIELD_LABEL_ZOOM + 0.05, abs=0.01)

    def test_a_big_feature_is_framed_whole_zooming_out(self, opened) -> None:
        opened.evaluate(
            """async () => {
              const el = document.querySelector('om-map');
              el.flyTo([22, 1], 12);
              await el.whenSettled({timeout: 20000});
            }"""
        )
        _type(opened, "wide")
        opened.locator(f"{OPTIONS}").first.dispatch_event("pointerdown")
        camera = opened.evaluate(CAMERA)
        assert camera["zoom"] < 8
        corners = opened.evaluate(
            """([a, b]) => {
              const el = document.querySelector('om-map');
              const size = el.getBoundingClientRect();
              return [a, b].map((p) => {
                const [x, y] = el.project(p);
                return x >= 0 && y >= 0 && x <= size.width && y <= size.height;
              });
            }""",
            [list(PLAIN[0]), list(PLAIN[1])],
        )
        assert corners == [True, True]


def _settling_time(page, label: str) -> float:
    _type(page, label)
    return page.locator(BOX).evaluate(SETTLING)


class TestTheFlight:
    def test_the_camera_flies_to_a_picked_label(self, opened) -> None:
        assert _settling_time(opened, "bajio") > 1000
        camera = opened.evaluate(CAMERA)
        assert camera["longitude"] == pytest.approx(BAJIO[0], abs=1e-4)
        assert camera["zoom"] == pytest.approx(16.0, abs=0.01)

    def test_with_reduce_motion_it_jumps_there(self, opened_still) -> None:
        assert _settling_time(opened_still, "bajio") < 500
        camera = opened_still.evaluate(CAMERA)
        assert camera["longitude"] == pytest.approx(BAJIO[0], abs=1e-4)
        assert camera["zoom"] == pytest.approx(16.0, abs=0.01)

    def test_a_reader_who_asks_for_less_motion_gets_the_jump(self, opened) -> None:
        opened.emulate_media(reduced_motion="reduce")
        assert _settling_time(opened, "bajio") < 500


class TestTheBoxWidth:
    def test_at_rest_it_is_as_wide_as_the_legend(self, opened) -> None:
        legend, search = opened.evaluate(WIDTHS)
        assert legend < IN_USE_WIDTH - 20
        assert search == pytest.approx(legend, abs=1)

    def test_in_use_it_widens_and_narrows_back(self, opened) -> None:
        legend, _ = opened.evaluate(WIDTHS)
        opened.locator(BOX).click()
        opened.wait_for_function(
            f"() => ({WIDTHS})()[1] >= {IN_USE_WIDTH - 0.5}", timeout=5_000
        )
        opened.locator(BOX).evaluate("(box) => box.blur()")
        opened.wait_for_function(
            f"() => Math.abs(({WIDTHS})()[1] - {legend}) < 1", timeout=5_000
        )

    def test_beside_a_wider_legend_it_keeps_the_legends_width(
        self, page, wide_legend_map
    ) -> None:
        errors = _open(page, wide_legend_map)
        legend, search = page.evaluate(WIDTHS)
        assert legend == pytest.approx(WIDE_LEGEND, abs=1)
        assert search == pytest.approx(legend, abs=1)
        page.locator(BOX).click()
        page.locator(BOX).press_sequentially("baj", delay=30)
        page.wait_for_timeout(400)
        assert page.evaluate(WIDTHS) == pytest.approx([legend, legend], abs=1)
        assert not errors, errors


def test_a_line_is_centred_halfway_along_it(opened) -> None:
    _type(opened, "long river")
    opened.locator(BOX).press("Enter")
    camera = opened.evaluate(CAMERA)
    assert camera["longitude"] == pytest.approx(RIVER_MIDDLE[0], abs=1e-3)
    assert camera["latitude"] == pytest.approx(RIVER_MIDDLE[1], abs=1e-3)


def test_switched_off_the_map_has_no_search(page, unsearchable_map) -> None:
    open_map(page, unsearchable_map)
    page.wait_for_selector("om-map canvas", timeout=30_000)
    assert page.locator("om-widget.q2w-search").count() == 0
