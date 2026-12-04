"""Issue #29's release gates, run against every fixture project.

The gates, verbatim from the issue:

- The exported map opens successfully on a clean machine with no QGIS installed.
- Standalone HTML makes no unwanted network request.
- Share ZIP detects missing assets before writing the zip.
- Every unsupported item appears in the fidelity report; none disappear silently.
- All source-data paths and credentials are stripped from the delivered artifact.
- The two acquisition calls to action are keyboard accessible, do not cover map
  controls, and do not exfiltrate map data.

And what each release promises a map's reader, checked against the outcome the
reader should get rather than against how the plugin gets there. For 0.3.4:
labels never overlap, each shows from the zoom where it first has room however
crowded the rest of the map is, one is left out only when it can never have
room, and the label search finds every label shown and frames what it names.
Where these gates measure, they measure independently - text widths with Qt's
own font metrics, positions with the Web Mercator formulas - never with the
plugin's code.

The first is a browser fact and lives in `tests/browser`. The rest are checkable
here, against the real writer, and this is where "all supported fixture projects
pass" stops being an aspiration.

Copyright (C) 2026 NIKA
SPDX-License-Identifier: GPL-2.0-or-later
"""

from __future__ import annotations

import html as html_text
import json
import math
import re
import zipfile
from dataclasses import dataclass

import pytest

from nika_onlymap_exporter.core.export_ir import ExportSettings, OutputMode
from nika_onlymap_exporter.core.fidelity_report import FidelityReportBuilder
from nika_onlymap_exporter.core.project_reader import read_project
from nika_onlymap_exporter.exporters.share_zip import ShareZipExporter
from nika_onlymap_exporter.packaging.runtime_manager import (
    LocalRuntime,
    discover_runtime_dir,
)
from nika_onlymap_exporter.ui.links import FEATURE_REQUEST_URL
from nika_onlymap_exporter.writers.onlymap_writer import OnlyMapWriter


@pytest.fixture
def runtime_available():
    directory = discover_runtime_dir()
    if directory is None:
        pytest.skip("OnlyMap runtime not available; set ONLYMAP_RUNTIME_DIR")
    return LocalRuntime(directory)


class TestEveryFixtureReads:
    def test_it_produces_an_exportable_model(self, fixture_project) -> None:
        project, name = fixture_project
        export = read_project(project, FidelityReportBuilder())
        assert export.is_exportable, f"{name} produced nothing to export"
        assert export.layers

    def test_nothing_passes_through_unreported(self, fixture_project) -> None:
        """The ground rule: informed breakage is fine, undiscovered is a defect."""
        project, name = fixture_project
        report = FidelityReportBuilder()
        export = read_project(project, report)

        for layer in export.layers:
            assert report.for_layer(layer.layer_id), (
                f"{name}: layer {layer.name!r} produced no fidelity entries"
            )

    def test_everything_lands_in_wgs84(self, fixture_project) -> None:
        project, name = fixture_project
        export = read_project(project, FidelityReportBuilder())

        for layer in export.layers:
            for feature in (layer.geojson or {}).get("features", []):
                for lon, lat in _coordinates(feature["geometry"]):
                    assert -180.0 <= lon <= 180.0, f"{name}: {lon} is not a longitude"
                    assert -90.0 <= lat <= 90.0, f"{name}: {lat} is not a latitude"

    def test_the_model_is_deterministic(self, fixture_project) -> None:
        project, _ = fixture_project
        first = read_project(project, FidelityReportBuilder()).snapshot()
        second = read_project(project, FidelityReportBuilder()).snapshot()
        assert first == second


@dataclass(frozen=True)
class StandaloneArtifact:
    """The serialized output of one standalone export, safe to share across tests.

    Holds only immutable values - never a QgsProject - because `fixture_project`
    clears the QgsProject singleton after every test.
    """

    html: str
    network_dependencies: tuple
    is_offline: bool


@pytest.fixture(scope="module")
def standalone_cache(tmp_path_factory):
    """Standalone exports keyed by fixture name, filled by the first test to ask."""
    return {}, tmp_path_factory


class TestEveryFixtureExports:
    """The gates that need a real artifact on disk."""

    def standalone(self, standalone_cache, project, name, runtime_available):
        """One standalone export per fixture project, shared by the HTML gates."""
        cache, tmp_path_factory = standalone_cache
        if name not in cache:
            result, _ = self.artifact(
                project, runtime_available, tmp_path_factory.mktemp(name)
            )
            cache[name] = StandaloneArtifact(
                html=result.entry_path.read_text(encoding="utf-8"),
                network_dependencies=tuple(result.network_dependencies),
                is_offline=result.is_offline,
            )
        return cache[name]

    def artifact(self, project, runtime_available, tmp_path, **kwargs):
        export = read_project(project, FidelityReportBuilder())
        writer = OnlyMapWriter(runtime_provider=runtime_available)
        return writer.write(export, tmp_path, **kwargs), export

    def test_standalone_html_makes_no_network_request(
        self, fixture_project, runtime_available, standalone_cache
    ) -> None:
        """The promise the README makes in its second paragraph."""
        project, name = fixture_project
        built = self.standalone(standalone_cache, project, name, runtime_available)

        assert built.network_dependencies == (), name
        assert built.is_offline, name

        # The runtime is a minified bundle full of URL-ish strings, so check the
        # authored part of the document rather than the whole file.
        authored = _authored(built.html)
        for pattern in (r'src="https?://', r'href="https?://[^"]*\.(js|css)'):
            assert not re.search(pattern, authored), f"{name}: remote asset reference"

    def test_no_source_paths_or_credentials_reach_the_artifact(
        self, fixture_project, runtime_available, standalone_cache
    ) -> None:
        project, name = fixture_project
        built = self.standalone(standalone_cache, project, name, runtime_available)
        authored = _authored(built.html)

        for leak in ("/home/", "/Users/", "C:\\\\", "password=", "memory?crs="):
            assert leak not in authored, f"{name}: {leak!r} reached the artifact"

    def test_the_credit_component_ships(
        self, fixture_project, runtime_available, standalone_cache
    ) -> None:
        project, name = fixture_project
        built = self.standalone(standalone_cache, project, name, runtime_available)
        html = built.html

        assert 'class="om-credit"' in html, name
        assert "OnlyMap" in html, name
        # The "Enhance" and "Host" calls to action were removed: both pointed at
        # pages that 404ed, and a dead link shipped in every exported map.
        assert ">Enhance</a>" not in html, name
        assert ">Host</a>" not in html, name

        # The preview's "Host" call to action is plugin UI, shown to the author
        # while they check their map. It must never reach a recipient. It is
        # composed in `ui.preview` and the export path passes its own hook
        # through the same slot, so this is the assertion that fails if the two
        # are ever confused.
        assert "om-preview-cta" not in html, name
        assert FEATURE_REQUEST_URL not in html, name

    def test_share_zip_is_openable_and_self_contained(
        self, fixture_project, runtime_available, tmp_path
    ) -> None:
        project, name = fixture_project
        result, _ = self.artifact(
            project, runtime_available, tmp_path / "build", mode=OutputMode.SHARE_ZIP
        )
        destination = tmp_path / f"{name}.zip"
        ShareZipExporter().export(result, destination)

        assert destination.is_file()
        with zipfile.ZipFile(destination) as archive:
            assert archive.testzip() is None, f"{name}: corrupt zip"
            names = archive.namelist()
            # One top-level folder, so extracting does not scatter files across
            # whatever directory the recipient happened to be in.
            assert all("/" in n for n in names), f"{name}: {names} would scatter"
            assert any(n.endswith("/index.html") for n in names), (
                f"{name}: no entry point in {names}"
            )
            # Relative paths only - an absolute or traversing path is both
            # unportable and a zip-slip hazard on extraction.
            for entry in names:
                assert not entry.startswith("/"), f"{name}: absolute path {entry}"
                assert ".." not in entry, f"{name}: traversing path {entry}"

    def test_the_artifact_is_byte_identical_across_runs(
        self, fixture_project, runtime_available, tmp_path
    ) -> None:
        """Deterministic output is what makes a regression visible in a diff."""
        project, name = fixture_project
        when = __import__("datetime").datetime(
            2026, 1, 1, tzinfo=__import__("datetime").timezone.utc
        )
        first, _ = self.artifact(project, runtime_available, tmp_path / "a", when=when)
        second, _ = self.artifact(project, runtime_available, tmp_path / "b", when=when)

        assert first.entry_path.read_bytes() == second.entry_path.read_bytes(), name


class TestLabelledFixture:
    """Labels reach the artifact - the gap this fixture tier was added to hold."""

    def test_a_labelled_layer_produces_a_text_layer(
        self, points_categorized, runtime_available, tmp_path
    ) -> None:
        export = read_project(points_categorized, FidelityReportBuilder())
        result = OnlyMapWriter(runtime_provider=runtime_available).write(
            export, tmp_path
        )
        html = result.entry_path.read_text(encoding="utf-8")

        assert 'type="TextLayer"' in html
        assert "Ashford" in html

    def test_the_data_credit_reaches_the_artifact(
        self, points_categorized, runtime_available, tmp_path
    ) -> None:
        export = read_project(points_categorized, FidelityReportBuilder())
        result = OnlyMapWriter(runtime_provider=runtime_available).write(
            export, tmp_path
        )
        html = result.entry_path.read_text(encoding="utf-8")

        assert "Fixture Survey" in html


# The label gates. A map's reader sees labels in Web Mercator pixels: the world
# is 512 pixels wide at zoom 0 and twice as wide at each zoom after.
WORLD_PX = 512
# The closest a reader's map zooms in.
TOP_ZOOM = 22
# Labels come in at tenths of a zoom, so that is how finely "from the zoom where
# it has room" can be held to.
STEP = 0.1
# Qt measures the text here and the reader's browser draws it, perhaps in a
# slightly different face: this much is allowed either way, and no more.
FONT_SLACK = 0.10
# Two labels whose boxes all but touch read as one: a label counts as having
# room once a hairline of clear space, this many pixels, parts it from the rest.
CLEARANCE_PX = 2.0
NOTE_COUNT = re.compile(r"([\d,]+) of ([\d,]+) labels sit on top of another")


@dataclass(frozen=True)
class Label:
    layer: str
    text: str
    lon: float
    lat: float
    minzoom: float | None
    extent: tuple | None
    half_width: float
    half_height: float
    font: tuple = ("", 0.0, 0.0, 0.0)
    # Where the search centres the map on this label's feature, when not on
    # the label itself.
    centre: tuple | None = None

    def placed_as(self, text: str, lon: float, lat: float) -> Label:
        """Another label in this one's layer and style, at a point of its own."""
        family, size, pad_x, pad_y = self.font
        return Label(
            layer=self.layer,
            text=text,
            lon=lon,
            lat=lat,
            minzoom=None,
            extent=None,
            half_width=_text_width(text, family, size) / 2 + pad_x,
            half_height=size / 2 + pad_y,
            font=self.font,
        )

    def pixel(self) -> tuple[float, float]:
        """Where it is at zoom 0, in pixels from the world's top left."""
        x = (self.lon + 180.0) / 360.0 * WORLD_PX
        sine = math.sin(math.radians(self.lat))
        y = (0.5 - math.log((1 + sine) / (1 - sine)) / (4 * math.pi)) * WORLD_PX
        return x, y


def _apart_from(a: Label, b: Label, scale: float, clearance: float = 0.0) -> float:
    """The zoom from which the two boxes, each grown by `scale`, are
    `clearance` pixels apart.

    They are apart once either their horizontal or their vertical distance
    covers their half sizes; distances double with each zoom.
    """
    (ax, ay), (bx, by) = a.pixel(), b.pixel()
    zooms = []
    for distance, need in (
        (abs(ax - bx), (a.half_width + b.half_width) * scale + clearance),
        (abs(ay - by), (a.half_height + b.half_height) * scale + clearance),
    ):
        zooms.append(math.log2(need / distance) if distance > 0 else math.inf)
    return min(zooms)


def _attributes(tag: str) -> dict[str, str]:
    return {
        name: html_text.unescape(value)
        for name, value in re.findall(r'([\w:-]+)="([^"]*)"', tag)
    }


def _text_width(text: str, family: str, size: float) -> float:
    """How wide Qt draws `text` at `size` pixels: a measurement, not a guess."""
    from qgis.PyQt.QtGui import QFont, QFontMetricsF

    font = QFont(family)
    font.setPixelSize(100)
    return QFontMetricsF(font).horizontalAdvance(text) * size / 100.0


def _labels(html: str) -> list[Label]:
    """Every label row the map carries, with the box it is drawn in."""
    labels = []
    for match in re.finditer(r'<om-layer\b[^>]*type="TextLayer"[^>]*>', html):
        tag = _attributes(match.group(0))
        for unsupported in (
            "get-text-anchor",
            "get-alignment-baseline",
            "get-pixel-offset",
        ):
            assert unsupported not in tag, f"{tag['id']}: {unsupported} moves the box"
        # A whole layer may wait for a zoom (as 0.3.3 held crowded layers back),
        # and each row may wait for its own; a row whose own zoom is empty is
        # never drawn.
        layer_from = float(tag.get("min-zoom", 0.0))
        if "visible-zoom-range" in tag:
            low = re.findall(r"[-\d.]+", tag["visible-zoom-range"])[0]
            layer_from = max(layer_from, float(low))
        field = tag.get("min-zoom-field")
        body = html[match.end() : html.index("</om-layer>", match.end())]
        rows = json.loads(
            body.split('<script type="application/json">')[1].split("</script>")[0]
        )["features"]
        size = float(tag["get-size"])
        pad_x, pad_y = json.loads(tag.get("background-padding", "[0, 0]"))
        for row in rows:
            lon, lat = row["geometry"]["coordinates"][:2]
            properties = row["properties"]
            text = str(properties["label"])
            width = _text_width(text, tag["font-family"], size)
            extent = properties.get("extent")
            labels.append(
                Label(
                    layer=tag["id"],
                    text=text,
                    lon=lon,
                    lat=lat,
                    minzoom=_shown_from(properties, field, layer_from),
                    extent=tuple(extent) if extent else None,
                    half_width=width / 2 + pad_x,
                    half_height=size / 2 + pad_y,
                    font=(tag["font-family"], size, pad_x, pad_y),
                    centre=tuple(properties["at"]) if "at" in properties else None,
                )
            )
    return labels


def _shown_from(properties: dict, field: str | None, layer_from: float) -> float | None:
    if field is None:
        return layer_from
    own = properties.get(field)
    return None if own is None else max(layer_from, float(own))


def _search_layers(html: str) -> list[dict]:
    match = re.search(r'<om-widget\b[^>]*class="q2w-search"[^>]*>', html)
    assert match, "the label search is missing"
    return json.loads(_attributes(match.group(0))["data-layers"])


@pytest.fixture(scope="module")
def crowded_export(tmp_path_factory):
    """The crowded fixture's map and Fidelity report, exported once."""
    return {}, tmp_path_factory


class TestLabelsShowWhereTheyHaveRoom:
    """0.3.4: labels never overlap, none waits for a crowd elsewhere, and one is
    left out only when it can never have room."""

    def build(self, crowded_export, project, runtime_available):
        cache, tmp_path_factory = crowded_export
        if "html" not in cache:
            report = FidelityReportBuilder()
            export = read_project(project, report)
            result = OnlyMapWriter(runtime_provider=runtime_available).write(
                export, tmp_path_factory.mktemp("crowded")
            )
            cache["html"] = result.entry_path.read_text(encoding="utf-8")
            cache["notes"] = [item.detail for item in report.items]
            cache["sources"] = {
                layer.name(): [
                    (str(feature["name"]), feature.geometry().boundingBox())
                    for feature in layer.getFeatures()
                ]
                for layer in project.mapLayers().values()
            }
            cache["middles"] = {
                str(feature["name"]): feature.geometry()
                .interpolate(feature.geometry().length() / 2)
                .asPoint()
                for layer in project.mapLayers().values()
                if layer.name() == "rivers"
                for feature in layer.getFeatures()
            }
        return cache

    def test_no_two_labels_ever_overlap(
        self, crowded_labels, runtime_available, crowded_export
    ) -> None:
        shown = [
            label
            for label in _labels(
                self.build(crowded_export, crowded_labels, runtime_available)["html"]
            )
            if label.minzoom is not None
        ]
        overlaps = []
        for i, a in enumerate(shown):
            for b in shown[i + 1 :]:
                together = max(a.minzoom, b.minzoom)
                apart = _apart_from(a, b, 1 - FONT_SLACK)
                if apart > together + 1e-6:
                    overlaps.append((a.text, b.text, together, round(apart, 2)))
        assert not overlaps, f"overlapping from the zoom both show: {overlaps[:10]}"

    def test_no_label_waits_when_nothing_shown_is_in_its_way(
        self, crowded_labels, runtime_available, crowded_export
    ) -> None:
        """The 0.3.3 bug: a crowd hid every label on its layer until zoom 13.

        Labels arrive on a grid of tenths of a zoom, so one may show a tenth
        after the zoom it first has room at; any later and something must be
        in its way at every tenth before it.
        """
        labels = _labels(
            self.build(crowded_export, crowded_labels, runtime_available)["html"]
        )
        shown = [label for label in labels if label.minzoom is not None]
        held = []
        for a in shown:
            for k in range(round(a.minzoom / STEP) - 1):
                zoom = k * STEP
                blocked = any(
                    b is not a
                    and b.minzoom <= zoom + 1e-6
                    and _apart_from(a, b, 1 + FONT_SLACK, CLEARANCE_PX) > zoom
                    for b in shown
                )
                if not blocked:
                    held.append((a.text, round(zoom, 1), a.minzoom))
                    break
        assert not held, (
            f"hidden with nothing in the way (label, zoom, shown from): {held}"
        )

    def test_a_label_is_left_out_only_when_it_can_never_have_room(
        self, crowded_labels, runtime_available, crowded_export
    ) -> None:
        """Every labelled point and area is on the map or counted as left out,
        and only a label that something shown covers at every zoom is."""
        built = self.build(crowded_export, crowded_labels, runtime_available)
        html = built["html"]
        labels = _labels(html)
        shown = [label for label in labels if label.minzoom is not None]
        layer_ids = {layer["name"]: layer["id"] for layer in _search_layers(html)}
        left_out = []
        for layer in ("towns", "parcels"):
            on_map = {label.text for label in shown if label.layer == layer_ids[layer]}
            style = next(label for label in shown if label.layer == layer_ids[layer])
            for name, box in built["sources"][layer]:
                if name not in on_map:
                    centre = box.center()
                    left_out.append(style.placed_as(name, centre.x(), centre.y()))
        assert [label.text for label in left_out] in (["Twin Oak"], ["Twin Elm"])
        for a in left_out:
            assert any(_apart_from(a, b, 1 - FONT_SLACK) > TOP_ZOOM for b in shown), (
                f"{a.text} is left out but has room at some zoom"
            )
        counts = [NOTE_COUNT.search(note) for note in built["notes"]]
        said = sum(int(match.group(1).replace(",", "")) for match in counts if match)
        assert said == len(left_out), "the Fidelity tab miscounts the labels left out"

    def test_the_search_lists_each_shown_label_once_with_what_it_names(
        self, crowded_labels, runtime_available, crowded_export
    ) -> None:
        built = self.build(crowded_export, crowded_labels, runtime_available)
        html = built["html"]
        labels = _labels(html)
        listed = {layer["id"] for layer in _search_layers(html)}
        assert listed == {label.layer for label in labels}
        searchable = [label for label in labels if label.extent is not None]
        shown_texts = sorted(
            {label.text for label in labels if label.minzoom is not None}
        )
        assert sorted(label.text for label in searchable) == shown_texts
        boxes = {
            name: box
            for features in built["sources"].values()
            for name, box in features
        }
        for label in searchable:
            assert label.minzoom is not None, f"{label.text} is listed but never shown"
            west, south, east, north = label.extent
            box = boxes[label.text]
            assert west <= box.xMinimum() + 1e-6 and east >= box.xMaximum() - 1e-6
            assert south <= box.yMinimum() + 1e-6 and north >= box.yMaximum() - 1e-6
            assert west <= label.lon <= east and south <= label.lat <= north

    def test_a_line_is_found_at_its_middle(
        self, crowded_labels, runtime_available, crowded_export
    ) -> None:
        built = self.build(crowded_export, crowded_labels, runtime_available)
        rows = [label for label in _labels(built["html"]) if label.text == "Long River"]
        assert len(rows) > 1, "the long line should carry its label more than once"
        (found,) = [label for label in rows if label.extent is not None]
        middle = built["middles"]["Long River"]
        lon, lat = found.centre or (found.lon, found.lat)
        # Within a hundredth of a degree of the point halfway along, as QGIS
        # measures it.
        assert math.hypot(lon - middle.x(), lat - middle.y()) < 0.01


class TestTheSearchFollowsTheDialog:
    def test_reduce_motion_makes_the_search_jump(
        self, crowded_labels, runtime_available, tmp_path
    ) -> None:
        for reduce, motion in ((False, "full"), (True, "reduce")):
            export = read_project(
                crowded_labels,
                FidelityReportBuilder(),
                settings=ExportSettings(reduce_motion=reduce),
            )
            result = OnlyMapWriter(runtime_provider=runtime_available).write(
                export, tmp_path / motion
            )
            html = result.entry_path.read_text(encoding="utf-8")
            assert f'data-motion="{motion}"' in html

    def test_switched_off_there_is_no_search(
        self, crowded_labels, runtime_available, tmp_path
    ) -> None:
        export = read_project(
            crowded_labels,
            FidelityReportBuilder(),
            settings=ExportSettings(show_search=False),
        )
        result = OnlyMapWriter(runtime_provider=runtime_available).write(
            export, tmp_path
        )
        assert "q2w-search" not in result.entry_path.read_text(encoding="utf-8")


def _authored(html: str) -> str:
    """The document without the runtime bundle: everything the plugin wrote,
    including the label search's script and the page's own scripts."""
    start = html.index('<script type="module">')
    return html[:start] + html[html.index("</script>", start) :]


def _coordinates(geometry):
    """Every [lon, lat] pair in a GeoJSON geometry, at any nesting depth."""
    coordinates = geometry.get("coordinates")
    if not coordinates:
        return

    def walk(node):
        if isinstance(node[0], (int, float)):
            yield node[0], node[1]
            return
        for child in node:
            yield from walk(child)

    yield from walk(coordinates)
