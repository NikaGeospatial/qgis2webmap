"""The writer and its artifact result.

Needs the OnlyMap runtime on disk; skips cleanly without it, like the QGIS tier.

Copyright (C) 2026 NIKA
SPDX-License-Identifier: GPL-2.0-or-later
"""

from __future__ import annotations

import base64
import dataclasses
import re
from dataclasses import fields
from datetime import datetime, timezone
from pathlib import Path

import pytest

from nika_onlymap_exporter.core.export_ir import (
    Color,
    ExportLayer,
    ExportProject,
    ExportSettings,
    Extent,
    GeometryKind,
    OutputMode,
    RendererKind,
    RendererSpec,
    SourceKind,
    SymbolSpec,
    VectorTileSpec,
)
from nika_onlymap_exporter.core.license_policy import CapVerdict
from nika_onlymap_exporter.packaging import runtime_manager
from nika_onlymap_exporter.packaging.runtime_manager import (
    MVT_WORKER,
    LocalRuntime,
    RuntimeBundle,
    RuntimeUnavailableError,
    bundled_loaders_version,
    discover_runtime_dir,
    lock_mismatches,
    read_lock,
    read_runtime_file,
    sha256_of,
)
from nika_onlymap_exporter.packaging.vector_tile_worker import NOTICE_PATH
from nika_onlymap_exporter.writers.onlymap_writer import (
    GENERATOR_ID,
    PLUGIN_VERSION,
    OnlyMapWriter,
    generator_line,
)

GEOJSON = {
    "type": "FeatureCollection",
    "features": [
        {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [1.0, 2.0]},
            "properties": {"name": "a"},
        }
    ],
}


def make_project(**overrides) -> ExportProject:
    layer = ExportLayer(
        layer_id="pts",
        name="Points",
        geometry_kind=GeometryKind.POINT,
        source_kind=SourceKind.FILE,
        feature_count=1,
        geojson=GEOJSON,
        renderer=RendererSpec(
            kind=RendererKind.SINGLE,
            symbol=SymbolSpec(fill_color=Color(r=255, g=0, b=0)),
        ),
    )
    defaults = dict(
        title="Test map",
        layers=(layer,),
        extent=Extent(west=0.0, south=0.0, east=10.0, north=10.0),
        settings=ExportSettings(),
    )
    defaults.update(overrides)
    return ExportProject(**defaults)


class FakeRuntime:
    """A stand-in so writer tests do not need the real 5 MB bundle."""

    def __init__(self, mvt_worker: bytes | None = None) -> None:
        self.mvt_worker = mvt_worker

    def load(self) -> RuntimeBundle:
        js = b"/* fake runtime */"
        return RuntimeBundle(
            javascript=js,
            css=b"om-map:not(:defined) om-fallback { display: block; }",
            version="0.0.0-test",
            sha256=sha256_of(js),
            mvt_worker=self.mvt_worker,
        )


class TestAttribution:
    """The page names this plugin to the runtime's usage report, and its own
    outward links say where a click came from.

    A visitor who reached NIKA from an exported map arrived as an anonymous
    "direct" visit - the credit links open with `noreferrer`, so nothing else
    says where they came from. That is why the links carry their own tags.
    """

    def page(self) -> str:
        return OnlyMapWriter(runtime_provider=FakeRuntime()).render_html(
            make_project(), FakeRuntime().load(), verdict=CapVerdict(allowed=True)
        )

    def test_the_page_declares_its_generator_in_a_shape_the_runtime_accepts(
        self,
    ) -> None:
        match = re.search(
            r'<meta name="onlymap-generator" content="([^"]*)"', self.page()
        )
        assert match is not None
        declared = match.group(1)
        assert declared == GENERATOR_ID
        # The runtime's own shape check (GENERATOR_PATTERN in onlymap-js): a
        # version it cannot carry would cost the label, so catch it here.
        assert re.fullmatch(
            r"[a-z0-9][a-z0-9._+-]{0,24}(/[a-z0-9][a-z0-9._+-]{0,13})?", declared
        )
        assert declared.startswith("qgis2webmap/")

    def test_the_credit_links_say_they_came_from_an_exported_map(self) -> None:
        page = self.page()
        for host in ("https://onlymap.nikaplanet.com/", "https://www.nikaplanet.com/"):
            link = re.search(rf'href="({re.escape(host)}\?[^"]*)"', page)
            assert link is not None, host
            # `&amp;`, not a bare `&`: it is an HTML attribute.
            assert (
                f"utm_source=qgis2webmap&amp;utm_medium=exported-map"
                f"&amp;utm_content={PLUGIN_VERSION}"
            ) in link.group(1)

    def test_no_token_is_left_unsubstituted(self) -> None:
        assert "@GENERATOR_ID@" not in self.page()
        assert "@PLUGIN_VERSION@" not in self.page()


class TestGeneratorLine:
    def test_names_both_versions_and_the_privacy_promise(self) -> None:
        line = generator_line(
            FakeRuntime().load(), when=datetime(2026, 7, 30, 12, 0, tzinfo=timezone.utc)
        )
        assert "QGIS2WebMap by NIKA" in line
        assert "0.0.0-test" in line
        assert "2026-07-30" in line
        assert "Sends one anonymous usage report to NIKA on load" in line


class TestWriter:
    def test_writes_an_index_html(self, tmp_path) -> None:
        """Always `index.html` - a recipient should never have to choose."""
        result = OnlyMapWriter(runtime_provider=FakeRuntime()).write(
            make_project(), tmp_path
        )
        assert result.entry_path.name == "index.html"
        assert result.entry_path.exists()

    def test_uncompressed_artifact_inlines_the_runtime_verbatim(self, tmp_path) -> None:
        result = OnlyMapWriter(runtime_provider=FakeRuntime()).write(
            make_project(), tmp_path, compress=False
        )
        html = result.entry_path.read_text()
        assert "/* fake runtime */" in html
        assert '<script type="application/json">' in html
        assert "om-map:not(:defined)" in html, "the fallback CSS gate must be present"

    def test_compressed_artifact_carries_a_bootstrap(self, tmp_path) -> None:
        """Compressed by default: the runtime becomes base64 plus an inflater."""
        result = OnlyMapWriter(runtime_provider=FakeRuntime()).write(
            make_project(), tmp_path, compress=True
        )
        html = result.entry_path.read_text()
        assert "DecompressionStream" in html
        assert "/* fake runtime */" not in html
        # Small data stays readable so the map can still be hand-edited.
        assert '<script type="application/json">' in html

    def test_reports_itself_as_offline(self, tmp_path) -> None:
        result = OnlyMapWriter(runtime_provider=FakeRuntime()).write(
            make_project(), tmp_path
        )
        assert result.is_offline
        assert result.network_dependencies == ()

    def test_records_runtime_provenance(self, tmp_path) -> None:
        result = OnlyMapWriter(runtime_provider=FakeRuntime()).write(
            make_project(), tmp_path
        )
        assert result.runtime_version == "0.0.0-test"
        assert len(result.runtime_sha256) == 64

    def test_two_writes_produce_the_same_manifest_snapshot(self, tmp_path) -> None:
        """Reproducibility: the same project must always describe itself the same."""
        writer = OnlyMapWriter(runtime_provider=FakeRuntime())
        first = writer.write(make_project(), tmp_path / "a")
        second = writer.write(make_project(), tmp_path / "b")
        assert first.manifest_snapshot == second.manifest_snapshot

    def test_lossy_transform_produces_a_warning(self, tmp_path) -> None:
        project = make_project(settings=ExportSettings(quantize_precision=6))
        result = OnlyMapWriter(runtime_provider=FakeRuntime()).write(project, tmp_path)
        assert any("less precise" in w for w in result.warnings)

    def test_clean_export_has_no_warnings(self, tmp_path) -> None:
        result = OnlyMapWriter(runtime_provider=FakeRuntime()).write(
            make_project(), tmp_path
        )
        assert result.warnings == ()

    def test_title_is_escaped_in_the_document(self, tmp_path) -> None:
        project = make_project(title="Roads & <Paths>")
        result = OnlyMapWriter(runtime_provider=FakeRuntime()).write(project, tmp_path)
        html = result.entry_path.read_text()
        assert "&amp;" in html
        assert "<Paths>" not in html

    @pytest.mark.parametrize("on", [True, False])
    def test_the_measure_tools_page_script_comes_with_the_tool(
        self, tmp_path, on
    ) -> None:
        """After the map, so it finds the widget, and only on a map with one:
        `tests/browser/test_measure_tool.py` drives what it does."""
        result = OnlyMapWriter(runtime_provider=FakeRuntime()).write(
            make_project(settings=ExportSettings(show_measure=on)), tmp_path
        )
        html = result.entry_path.read_text()
        assert ("q2w-measure-hint" in html) is on
        if on:
            assert html.index("</om-map>") < html.index("q2w-measure-hint")

    def test_mode_is_recorded(self, tmp_path) -> None:
        result = OnlyMapWriter(runtime_provider=FakeRuntime()).write(
            make_project(), tmp_path, mode=OutputMode.STANDALONE_HTML
        )
        assert result.mode is OutputMode.STANDALONE_HTML


class TestRenderMapElement:
    """`render_map_element`, for embedding `<om-map>` in another document.

    The cartograph's live frames need the element alone, not a full page -
    see `spike-findings.md` §1. The guarantee that matters is that this is
    not a second renderer: it must produce exactly what the full page's own
    manifest produces, through the same `build_manifest` call.
    """

    def element(self, **project_overrides) -> str:
        return OnlyMapWriter(runtime_provider=FakeRuntime()).render_map_element(
            make_project(**project_overrides),
            verdict=CapVerdict(allowed=True),
        )

    def full_page(self, **project_overrides) -> str:
        return OnlyMapWriter(runtime_provider=FakeRuntime()).render_html(
            make_project(**project_overrides),
            FakeRuntime().load(),
            verdict=CapVerdict(allowed=True),
        )

    def test_the_element_is_byte_identical_to_the_one_in_the_full_page(self) -> None:
        """Proves the single code path: the manifest cannot drift between them.

        The template's own comments mention "<om-map>" in prose (e.g. "The
        <om-map> block below IS the map"), closed on the same breath, so a
        plain `.index("<om-map")` finds that first. The real opening tag is
        never self-closing on the spot - it is followed by attributes - which
        is what the negative lookahead below tells apart.
        """
        page = self.full_page()
        match = re.search(r"<om-map(?!>)", page)
        assert match is not None, "the real <om-map> tag was not found"
        # Back up to the start of the line: `build_manifest` leads with
        # indentation the tag match itself does not include.
        start = page.rfind("\n", 0, match.start()) + 1
        end = page.index("</om-map>", match.start()) + len("</om-map>")
        embedded_in_page = page[start:end]

        assert self.element() == embedded_in_page

    def test_the_element_carries_no_page_chrome_or_boot_script(self) -> None:
        """The cartograph loads the runtime itself; a second boot would race it."""
        element = self.element()
        assert "om-credit" not in element
        assert "<html" not in element.lower()
        assert "<body" not in element.lower()
        assert "/* fake runtime */" not in element
        assert "DecompressionStream" not in element


class TestCreditComponent:
    """The OnlyMap corner component and its data credits.

    Issue #29 makes both acquisition calls to action part of the artifact
    contract, and sets release gates on them: keyboard accessible, not covering
    map controls, and no exfiltration of map data.
    """

    def html(self, **project_overrides) -> str:
        return OnlyMapWriter(runtime_provider=FakeRuntime()).render_html(
            make_project(**project_overrides),
            FakeRuntime().load(),
            verdict=CapVerdict(allowed=True),
        )

    def test_the_attribution_is_present(self) -> None:
        markup = self.html()
        assert "Built with" in markup
        assert "OnlyMap" in markup

    def test_no_link_in_the_credit_is_dead(self) -> None:
        """ "Enhance" and "Host" pointed at pages that returned 404.

        Every exported map carried them, so every recipient met a dead link. They
        are gone until there is something behind them - for Enhance, something
        that hands the file to an AI assistant rather than describing how to.
        """
        markup = self.html()
        assert ">Enhance</a>" not in markup
        assert ">Host</a>" not in markup
        assert "enhance-with-ai" not in markup
        assert "onlymap/hosting" not in markup

    def test_every_credit_link_opens_in_a_new_tab(self) -> None:
        """Following one in place unloads the map and loses the reader's view.

        Coming back means a full reload of an inlined dataset, at whatever
        default viewport the map was authored with. `noopener noreferrer` rides
        along: the first denies the opened page `window.opener`, the second
        keeps a local file path out of the Referer header.
        """
        credit = (
            self.html().split('<footer class="om-credit">')[1].split("</footer>")[0]
        )
        anchors = credit.split("<a")[1:]
        assert anchors, "the credit is supposed to carry links"
        for anchor in anchors:
            opening = anchor.split(">")[0]
            assert 'target="_blank"' in opening
            assert 'rel="noopener noreferrer"' in opening

    def test_the_runtime_attribution_sits_above_the_credit_chip(self) -> None:
        """Bottom-right, but not flush with the corner any more.

        Runtime 0.6.0 mounts its own provider-attribution control into the
        `bottom-end` widget slot, and that slot container is anchored at exactly
        `bottom: 12px; inset-inline-end: 12px` - the coordinates this chip used
        to claim. They drew on top of each other. The control measures 24px, so
        the chip clears it by 12 + 24 + 8, the last being the runtime's own
        `--om-widget-gap-y`.

        An `om-widget` in that slot would be better than an offset and was
        tried: the runtime only adopts an `om-widget` that is a child of
        `<om-map>`, and this component is a sibling of it in the template body,
        so it was never slotted - it just lost its positioning and landed on the
        zoom controls. Moving it inside means moving it into `build_manifest`.
        """
        markup = self.html()
        credit_css = markup.split(".om-credit {")[1].split("}")[0]
        assert "position: absolute" in credit_css
        assert "right: 12px" in credit_css
        # The corner, unless the bottom row is under it - then as high as the
        # page measures it has to be.
        assert "bottom: var(--om-credit-bottom, 12px)" in credit_css

        # The attribution is the thing that moves, lifted clear of the chip.
        # Two reservations: the chip is one line, or two once it carries a data
        # credit, and it grows upward from its anchor. Both are fallbacks for
        # the height measured in the page, which a wrapped credit exceeds.
        assert '[data-om-widget-slot="bottom-end"]' in markup
        lifted = (
            "var(--om-credit-bottom, 12px) + max(var(--om-credit-height, {0}), {0})"
        )
        assert lifted.format("36px") + " + 8px" in markup
        assert "body:has(.om-credit-data)" in markup
        assert lifted.format("54px") + " + 8px" in markup
        assert 'setProperty("--om-credit-measured"' in markup
        assert 'setProperty("--om-credit-lifted"' in markup

    def test_the_widget_stack_is_not_hand_offset(self) -> None:
        """The bottom-left corner is the runtime's flex slot to lay out.

        The template used to force `bottom: 58px !important` on the zoom
        controls and `30px` on the scale bar, to clear a licence notice the
        runtime drew loose in that corner. 0.6.0 puts the badge in the
        `bottom-start` slot with them, and the slot spaces all three - so the
        offsets only shifted widgets out of a flow that still reserved their
        space, which is the ragged gap in the corner.
        """
        markup = self.html()
        assert "58px !important" not in markup
        # The scale bar may carry its own surface, but never a position.
        scale_rule = markup.split('om-widget[type="scale-bar"] {')[1].split("}")[0]
        assert "bottom" not in scale_rule

    def test_it_is_reachable_by_keyboard(self) -> None:
        """`:focus-within` is what expands it for a tabbing user, no script."""
        markup = self.html()
        assert ".om-credit:focus-within .om-credit-row" in markup
        assert "<button" in markup.split('class="om-credit"')[1]

    def test_it_never_posts_anywhere(self) -> None:
        """The release gate: opening the map must not move its data."""
        credit = (
            self.html().split('<footer class="om-credit">')[1].split("</footer>")[0]
        )
        for forbidden in ("fetch(", "XMLHttpRequest", "<form", "navigator.sendBeacon"):
            assert forbidden not in credit

    def test_no_credits_means_no_data_line(self) -> None:
        assert 'class="om-credit-data"' not in self.html()

    def test_relief_credits_the_imagery_provider(self) -> None:
        """Nobody but the exporter can name the drape's provider: the imagery
        is picked from the basemap by `RASTER_TEXTURE_TEMPLATES`, so it reaches
        the runtime as a bare URL with no attribution attached to it."""
        markup = self.html(
            settings=ExportSettings(terrain="terrarium", basemap="voyager")
        )
        assert 'class="om-credit-data"' in markup
        assert "NASA" in markup
        assert "GIBS" in markup

    def test_the_imagery_credit_shows_without_any_layer_credit(self) -> None:
        """The regression the segment list exists to prevent: the old code
        returned early on an empty layer-credit list, which would have dropped
        NASA's credit from every map whose layers carry no metadata - which is
        most of them."""
        markup = self.html(
            settings=ExportSettings(terrain="terrarium", basemap="voyager")
        )
        assert "Data:" not in markup.split('class="om-credit-data"')[1][:200]
        assert "NASA" in markup

    def test_a_flat_map_owes_no_imagery_credit(self) -> None:
        """The drape is only fetched when relief is on."""
        markup = self.html(settings=ExportSettings(basemap="voyager"))
        assert "NASA" not in markup

    def test_relief_over_a_vector_basemap_credits_nobody(self) -> None:
        """liberty and bright get no drape, so there is no imagery to credit."""
        markup = self.html(
            settings=ExportSettings(terrain="terrarium", basemap="liberty")
        )
        assert "NASA" not in markup

    def test_layer_attribution_reaches_the_artifact(self) -> None:
        """The gap this closes: read from QGIS, stored, and never rendered."""
        layer = make_project().layers[0]
        credited = ExportLayer(
            **{
                **{f.name: getattr(layer, f.name) for f in fields(layer)},
                "attribution": "© OSM contributors",
            }
        )
        markup = self.html(layers=(credited,))

        assert 'class="om-credit-data"' in markup
        assert "© OSM contributors" in markup

    def test_a_credit_cannot_inject_markup(self) -> None:
        """Layer metadata is author-controlled text, not trusted markup."""
        layer = make_project().layers[0]
        hostile = ExportLayer(
            **{
                **{f.name: getattr(layer, f.name) for f in fields(layer)},
                "attribution": "<img src=x onerror=alert(1)>",
            }
        )
        markup = self.html(layers=(hostile,))

        assert "<img src=x" not in markup
        assert "&lt;img src=x" in markup


class TestRuntimeManager:
    def test_missing_runtime_raises_rather_than_degrading(self, tmp_path) -> None:
        """A placeholder runtime is a blank page for the recipient."""
        with pytest.raises(RuntimeUnavailableError):
            LocalRuntime(tmp_path).load()

    def test_missing_stylesheet_is_also_fatal(self, tmp_path) -> None:
        """Without the CSS the no-JavaScript fallback silently stops working."""
        (tmp_path / "onlymap.standalone.js").write_bytes(b"x")
        with pytest.raises(RuntimeUnavailableError, match="stylesheet"):
            LocalRuntime(tmp_path).load()

    def test_real_runtime_loads_when_present(self) -> None:
        directory = discover_runtime_dir()
        if directory is None:
            pytest.skip("OnlyMap runtime not available; set ONLYMAP_RUNTIME_DIR")
        bundle = LocalRuntime(directory).load()
        assert bundle.total_bytes > 1_000_000
        assert bundle.version != ""
        assert len(bundle.sha256) == 64

    def test_no_developer_paths_anywhere_in_the_module(self) -> None:
        """It ships to macOS and Windows, where `~/Nika/...` does not exist.

        A hardcoded checkout path also *hides* a missing runtime on the one
        machine that has a checkout, so the packaging gap only ever surfaces on
        a user's machine.

        `Path.home()` itself is fine and necessary - `default_cache_dir` builds
        the per-platform cache location from it. What must never appear is a
        path naming somebody's project directory.
        """
        source = Path(runtime_manager.__file__).read_text(encoding="utf-8")
        for developer_path in ("Nika/nika-agent", "/Users/", "C:\\", "/nix/store"):
            assert developer_path not in source, f"{developer_path} is hardcoded"

    def test_discovery_uses_only_relative_candidates(self) -> None:
        """Discovery must resolve from a checkout and resolve to nothing else."""
        source = Path(runtime_manager.__file__).read_text(encoding="utf-8")
        body = source.split("def discover_runtime_dir")[1].split("\ndef ")[0]
        assert "Path.home()" not in body


class TestRuntimeLock:
    """`runtime-lock.json` pins the OnlyMap build the plugin is tested against."""

    def test_the_lock_file_ships_and_parses(self) -> None:
        lock = read_lock()
        assert lock, "runtime-lock.json is missing or unreadable"
        assert lock["version"]
        assert set(lock["files"]) == {
            "onlymap.standalone.js",
            "onlymapjs.css",
            "cartograph.standalone.js",
            "cartograph.css",
        }

    def test_matching_bytes_produce_no_warning(self) -> None:
        directory = discover_runtime_dir()
        if directory is None:
            pytest.skip("OnlyMap runtime not available; set ONLYMAP_RUNTIME_DIR")
        bundle = LocalRuntime(directory).load()
        assert bundle.lock_warnings == (), (
            "the runtime on disk is not the pinned build; "
            "run scripts/lock_runtime.py if the move was deliberate"
        )

    def test_the_worker_pinned_is_the_loaders_gl_the_runtime_bundles(self) -> None:
        """The runtime builds its worker's URL from its own loaders.gl version,
        so a worker of any other version is not the one it would have started."""
        directory = discover_runtime_dir()
        if directory is None:
            pytest.skip("OnlyMap runtime not available; set ONLYMAP_RUNTIME_DIR")
        javascript = read_runtime_file(directory, "onlymap.standalone.js")
        assert javascript is not None
        worker = read_lock()["workers"][MVT_WORKER]
        assert (worker["package"], worker["version"]) == (
            "@loaders.gl/mvt",
            bundled_loaders_version(javascript),
        )

    def test_an_unexpected_build_is_reported(self) -> None:
        assert lock_mismatches(b"not the runtime", b"not the css")

    def test_a_test_double_trips_nothing(self) -> None:
        """Providers own the check, so a fake bundle carries no warnings."""
        assert FakeRuntime().load().lock_warnings == ()


def _vector_tile_layer(layer_id: str) -> ExportLayer:
    return ExportLayer(
        layer_id=layer_id,
        name=layer_id,
        geometry_kind=GeometryKind.RASTER,
        source_kind=SourceKind.SERVICE,
        vector_tiles=VectorTileSpec(
            url=f"https://tiles.example.org/{layer_id}/{{z}}/{{x}}/{{y}}.pbf",
            style_url=f"https://tiles.example.org/{layer_id}/style.json",
        ),
    )


class TestVectorTileWorker:
    """A page with vector tile layers carries their decoder worker, once."""

    WORKER = b"// the vector tile decoder worker"

    def test_one_copy_and_its_notice_serve_every_vector_tile_layer(
        self, tmp_path
    ) -> None:
        project = make_project(
            layers=(_vector_tile_layer("roads"), _vector_tile_layer("water"))
        )
        result = OnlyMapWriter(runtime_provider=FakeRuntime(self.WORKER)).write(
            project, tmp_path
        )
        page = result.entry_path.read_text(encoding="utf-8")

        pinned = read_lock()["workers"][MVT_WORKER]

        assert page.count(base64.b64encode(self.WORKER).decode()) == 1
        # Its licences travel with it, naming what it is.
        assert f"{MVT_WORKER} from {pinned['package']} {pinned['version']}" in page
        assert "Copyright (c) vis.gl contributors" in page
        assert "Copyright (c) 2017, Mapbox" in page
        assert not any("unpkg.com" in warning for warning in result.warnings)
        assert "unpkg.com" not in result.network_dependencies

    def test_a_page_without_one_carries_nothing(self, tmp_path) -> None:
        result = OnlyMapWriter(runtime_provider=FakeRuntime(self.WORKER)).write(
            make_project(), tmp_path
        )
        page = result.entry_path.read_text(encoding="utf-8")

        assert base64.b64encode(self.WORKER).decode() not in page
        assert NOTICE_PATH.name not in page and "vis.gl" not in page

    def test_a_runtime_without_the_worker_says_what_the_map_then_needs(
        self, tmp_path
    ) -> None:
        """In the warning, and among the hosts the map needs, which a shared
        zip's README lists."""
        project = make_project(layers=(_vector_tile_layer("roads"),))
        result = OnlyMapWriter(runtime_provider=FakeRuntime(None)).write(
            project, tmp_path
        )

        assert any(
            "unpkg.com" in warning and "internet" in warning
            for warning in result.warnings
        )
        assert "unpkg.com" in result.network_dependencies

    @pytest.mark.parametrize("carried", [True, False])
    def test_an_archive_drawn_through_the_webs_decoder_says_so(
        self, tmp_path, carried: bool
    ) -> None:
        """A carried archive is no web layer, but without the worker its
        decoder is: the Fidelity tab names the host, and the page names the
        layer when the decoder cannot be had (offline, a filtered network)."""
        source = tmp_path / "roads.pmtiles"
        source.write_bytes(b"x")
        archive = dataclasses.replace(
            _vector_tile_layer("roads"),
            vector_tiles=VectorTileSpec(str(source), path=str(source)),
        )
        result = OnlyMapWriter(
            runtime_provider=FakeRuntime(self.WORKER if carried else None)
        ).write(make_project(layers=(archive,)), tmp_path / "out")
        rows = [i for i in result.fidelity if i.subject == "Vector tile decoder"]
        page = result.entry_path.read_text(encoding="utf-8")
        assert bool(rows) is not carried
        assert all("unpkg.com" in row.detail for row in rows)
        assert ("data-q2w-layer-notice" in page) is not carried


class TestOsmFromAFile:
    """OpenStreetMap's tile servers refuse a map opened straight from a file.

    Their policy wants a `Referer`, a page opened by double-click sends none,
    and a page cannot set its own `User-Agent` - so a recipient sees "Access
    blocked" tiles. The basemap is kept as chosen - the author is warned
    instead, on the Map tab and in the Fidelity tab.
    """

    @staticmethod
    def _page(tmp_path, mode) -> str:
        from nika_onlymap_exporter.core.export_ir import OutputMode

        result = OnlyMapWriter(runtime_provider=FakeRuntime()).write(
            make_project(settings=ExportSettings(basemap="osm")),
            tmp_path / mode,
            mode=getattr(OutputMode, mode),
        )
        return result.entry_path.read_text()

    def test_a_single_file_keeps_the_chosen_basemap(self, tmp_path) -> None:
        page = self._page(tmp_path, "STANDALONE_HTML")
        assert 'basemap="osm"' in page
        assert 'basemap="liberty"' not in page

    def test_a_share_zip_keeps_it_too(self, tmp_path) -> None:
        assert 'basemap="osm"' in self._page(tmp_path, "SHARE_ZIP")

    def test_a_folder_keeps_osm(self, tmp_path) -> None:
        assert 'basemap="osm"' in self._page(tmp_path, "FOLDER")
