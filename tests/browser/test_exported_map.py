"""The release gates that are only true if a browser says so.

From issue #29:

- The exported map opens successfully on a clean machine with no QGIS installed.
- Standalone HTML makes no unwanted network request. Since 0.1.3 the runtime's
  anonymous telemetry call is expected; anything beyond it is not.
- The two acquisition calls to action are keyboard accessible, do not cover map
  controls, and do not exfiltrate map data.

Run against each supported engine:

    pytest tests/browser --browser chromium --browser firefox --browser webkit

Chrome and Edge are both Chromium; `--browser chromium` covers the engine, and
the branded-channel run (`--browser-channel msedge`) is for the release matrix.

Copyright (C) 2026 NIKA
SPDX-License-Identifier: GPL-2.0-or-later
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from nika_onlymap_exporter.core.manifest_builder import RASTER_TEXTURE_TEMPLATES
from nika_onlymap_exporter.ui.dialog_labels import CHROME_SCALE_LABELS

# The runtime's telemetry endpoint, observed rather than documented - the
# licence names the reports but not the host. Matched as a prefix so a path
# change does not fail the suite, and kept narrow so a *different* host does.
TELEMETRY_ENDPOINT = "https://om-api.nika.eco/"

WEBGL2_PROBE = """
() => {
  try {
    const canvas = document.createElement('canvas');
    return canvas.getContext('webgl2') !== null;
  } catch (error) {
    return false;
  }
}
"""


def open_map(page, exported_map):
    """Load the artifact from disk and wait for the runtime to define <om-map>."""
    page.goto(exported_map.as_uri())
    page.wait_for_function(
        "() => customElements.get('om-map') !== undefined", timeout=30_000
    )
    return page


def require_webgl(page):
    """Skip when the browser has no WebGL2 context to give.

    deck.gl needs one, so without it the map genuinely cannot draw -- but that
    is a fact about the machine, not about the export. Headless Firefox has no
    bundled software renderer the way Chromium has SwiftShader, so on a box
    where it finds no EGL (see `browser_type_launch_args`) it reports
    `FEATURE_FAILURE_WEBGL_EXHAUSTED_DRIVERS`.

    Skipping keeps that honest in both directions: this tier stays silent about
    an environment it cannot judge, and still fails loudly on a machine that
    *can* render, which is what the release matrix runs on. With
    `Q2W_REQUIRE_WEBGL2` set, as CI sets it, the skip is a failure instead.
    """
    if not page.evaluate(WEBGL2_PROBE):
        pytest.skip("no WebGL2 context in this browser/environment")


def wait_until_drawn(page, timeout: int = 30_000) -> None:
    """Block until the runtime says the map has finished drawing.

    `ready` is the runtime's own signal that the renderer is up and every
    declared data URL has settled; `whenSettled` additionally waits for deck's
    layers to report loaded and for one further painted frame. A mounted canvas
    proves neither. `whenSettled` resolves `{settled: false}` on its own
    timeout, which this treats as "not yet" so the failure is Playwright's loud
    timeout rather than a silent early return.
    """
    page.wait_for_function(
        """() => {
            const map = document.querySelector('om-map');
            if (!map) return false;
            return map.ready
              .then(() => map.whenSettled({ timeout: 20000 }))
              .then((result) => result.settled === true);
        }""",
        timeout=timeout,
    )


def next_frames(page, count: int = 2) -> None:
    """Let the browser paint `count` frames, so a pointer event queued by the
    last mouse move has been delivered and handled before the DOM is read."""
    page.evaluate(
        """(count) => new Promise((resolve) => {
            const step = (left) =>
              left === 0 ? resolve() : requestAnimationFrame(() => step(left - 1));
            step(count);
        })""",
        count,
    )


class TestItOpens:
    def test_the_map_mounts(self, page, exported_map) -> None:
        """The first gate: a recipient double-clicks the file and sees a map."""
        open_map(page, exported_map)
        assert page.locator("om-map").count() == 1
        page.wait_for_selector("om-map canvas", timeout=30_000)

    def test_the_canvas_has_real_size(self, page, exported_map) -> None:
        """A mounted-but-zero-height canvas looks identical to a broken export."""
        open_map(page, exported_map)
        box = page.locator("om-map canvas").first.bounding_box()
        assert box is not None
        assert box["width"] > 100
        assert box["height"] > 100

    def test_no_console_errors(self, page, exported_map) -> None:
        errors: list[str] = []
        page.on(
            "console",
            lambda message: (
                errors.append(message.text) if message.type == "error" else None
            ),
        )
        page.on("pageerror", lambda error: errors.append(str(error)))
        open_map(page, exported_map)
        require_webgl(page)
        page.wait_for_selector("om-map canvas", timeout=30_000)
        assert not errors, f"console errors: {errors}"

    def test_the_title_reaches_the_document(self, page, exported_map) -> None:
        open_map(page, exported_map)
        assert page.title() == "Browser tier map"


class TestWhatLeavesTheMachine:
    def test_the_only_external_call_is_telemetry(
        self, page_with_network_log, exported_map
    ) -> None:
        """The privacy promise, measured rather than asserted by design.

        An exported map reports anonymous usage to the runtime's telemetry
        endpoint - see section 11 of `runtime/ONLYMAP-LICENSE.md`, and
        `docs/privacy.md` for how that is described to the person exporting.
        Nothing else is allowed out, so this asserts the exact permitted set
        rather than a count: a second endpoint appearing is the thing that must
        fail here, and it would otherwise be invisible.

        This was `test_it_makes_no_external_request` until 0.1.3, when the
        exporter stopped emitting `telemetry="off"`.
        """
        page = open_map(page_with_network_log, exported_map)
        page.wait_for_selector("om-map canvas", timeout=30_000)

        external = [
            url
            for url in page.requests_made
            if not url.startswith(("file://", "data:", "blob:"))
        ]
        unexpected = [url for url in external if not url.startswith(TELEMETRY_ENDPOINT)]
        assert not unexpected, f"the exported map called out to: {unexpected}"

    def test_it_works_with_javascript_disabled(
        self, browser, exported_map, browser_name
    ) -> None:
        """Mail previews and iOS QuickLook run HTML with scripts off.

        Without the fallback the recipient sees a blank frame and concludes the
        file is broken - the incumbent's worst sharing failure.
        """
        context = browser.new_context(java_script_enabled=False)
        page = context.new_page()
        page.goto(exported_map.as_uri())

        text = page.locator("om-fallback").inner_text()
        assert "web browser" in text.lower()
        context.close()


class TestTheCreditComponent:
    def test_the_attribution_is_visible(self, page, exported_map) -> None:
        """`.first` because the data credit can name NIKA too, and two matches
        is a strict-mode error rather than a pass."""
        open_map(page, exported_map)
        assert page.get_by_role("link", name="OnlyMap").first.is_visible()
        assert page.get_by_role("link", name="NIKA").first.is_visible()

    def test_the_removed_calls_to_action_are_gone(self, page, exported_map) -> None:
        """ "Enhance" and "Host" pointed at pages that 404ed.

        Asserted from the rendered page rather than the markup: the point is
        that no recipient can click through to a dead end.
        """
        open_map(page, exported_map)
        assert page.get_by_role("link", name="Enhance").count() == 0
        assert page.get_by_role("link", name="Host").count() == 0

    def test_the_data_credit_is_visible(self, page, exported_map) -> None:
        """Attribution behind a click would not satisfy a licence obligation."""
        open_map(page, exported_map)
        assert page.locator(".om-credit-data").is_visible()
        assert "Fixture Survey" in page.locator(".om-credit-data").inner_text()

    def test_the_links_are_reachable_by_keyboard(self, page, exported_map) -> None:
        """A release gate, and the reason the credit is anchors not divs.

        Read off whichever credit the page actually shows. On an unlicensed map
        that is the runtime's own badge - our duplicate row is hidden, and
        asserting focus on a `display: none` anchor would fail for a reason that
        has nothing to do with keyboard access. A licensed map has no badge and
        keeps our row, so the same assertion covers both.
        """
        open_map(page, exported_map)
        page.wait_for_selector("om-map canvas", timeout=30_000)
        shown = (
            "[data-om-badge]"
            if page.locator("[data-om-badge]").count()
            else ".om-credit"
        )
        handles = page.locator(f"{shown} a")
        # Two: OnlyMap and NIKA.
        assert handles.count() >= 2
        for index in range(handles.count()):
            link = handles.nth(index)
            link.focus()
            # `getRootNode()`, not `document`. Equivalent here, since the
            # component is in the light DOM - but it stays correct if it ever
            # moves inside an `om-widget`, which was tried and reverted. In a
            # shadow root `document.activeElement` reports the *host*, so a
            # perfectly focused link reads as unreachable; each root tracks its
            # own `activeElement`.
            assert link.evaluate("el => el.getRootNode().activeElement === el")

    def test_it_does_not_cover_the_map_controls(self, page, exported_map) -> None:
        """The gate the below-the-map layout used to satisfy by construction.

        Now that the component overlays the map, it has to be checked: the
        manifest puts zoom controls and the scale bar in `bottom-start`, so a
        `bottom-end` chip must not reach them.
        """
        open_map(page, exported_map)
        page.wait_for_selector("om-map canvas", timeout=30_000)

        credit = page.locator(".om-credit").bounding_box()
        assert credit is not None

        for selector in (
            'om-widget[type="zoom-controls"]',
            'om-widget[type="scale-bar"]',
        ):
            widget = page.locator(selector)
            if widget.count() == 0:
                continue
            box = widget.first.bounding_box()
            if box is None:
                continue
            overlaps = (
                credit["x"] < box["x"] + box["width"]
                and box["x"] < credit["x"] + credit["width"]
                and credit["y"] < box["y"] + box["height"]
                and box["y"] < credit["y"] + credit["height"]
            )
            assert not overlaps, f"the credit component covers {selector}"

    def test_the_runtime_attribution_sits_above_the_credit_chip(
        self, page, exported_map
    ) -> None:
        """The regression that put our chip and the runtime's control together.

        0.6.0 mounts mandated chrome of its own - the provider attribution into
        the `bottom-end` slot - and that container is anchored at exactly the
        `bottom: 12px` our chip claimed, so they drew on top of each other. The
        chip keeps the corner and the slot is lifted over it.

        The slot container is asserted rather than the control inside it: the
        control is only *filled* when there is a provider to credit, and this
        fixture has no basemap, so measuring the control would silently pass by
        measuring a zero-height box.
        """
        open_map(page, exported_map)
        page.wait_for_selector("om-map canvas", timeout=30_000)

        slot = page.locator('[data-om-widget-slot="bottom-end"]')
        assert slot.count() > 0, "0.6.0 always creates the bottom-end slot"

        reserved = slot.first.evaluate("el => parseFloat(getComputedStyle(el).bottom)")
        credit = page.locator(".om-credit").bounding_box()
        map_box = page.locator("om-map").bounding_box()
        assert credit is not None and map_box is not None

        credit_top_from_bottom = (map_box["y"] + map_box["height"]) - credit["y"]
        assert reserved >= credit_top_from_bottom, (
            "the runtime's bottom-end slot reaches into the credit chip "
            f"(slot reserved {reserved:.0f}px, chip occupies "
            f"{credit_top_from_bottom:.0f}px from the bottom)"
        )

    def test_it_contains_no_script_or_form(self, page, exported_map) -> None:
        """No exfiltration: the component is links and text, nothing else."""
        open_map(page, exported_map)
        markup = page.locator(".om-credit").inner_html()
        for forbidden in ("<script", "<form", "<input", "onerror=", "onclick="):
            assert forbidden not in markup.lower()


class TestSmallScreens:
    """What the chip does at 480px, now that the OnlyMap row is usually gone.

    The row and its disclosure toggle used to be the whole story here: the row
    collapsed behind a mark and keyboard focus brought it back. On an UNLICENSED
    map neither exists any more, because the runtime prints the same sentence in
    the opposite corner and one of the two had to go. What must survive the
    collapse is the data credit, which carries a licence obligation.
    """

    def test_the_data_credit_survives_the_narrow_layout(
        self, page, exported_map
    ) -> None:
        page.set_viewport_size({"width": 480, "height": 800})
        open_map(page, exported_map)
        page.wait_for_selector("om-map canvas", timeout=30_000)

        assert page.locator(".om-credit-data").is_visible()
        assert "Fixture Survey" in page.locator(".om-credit-data").inner_text()

    def test_the_duplicate_row_and_its_toggle_are_gone(
        self, page, exported_map
    ) -> None:
        """Both, and on focus too.

        `.om-credit:focus-within .om-credit-row` is more specific than a plain
        `body:has(...)` rule, so an under-specified fix would have hidden the
        duplicate everywhere except the one place a keyboard user looks.
        """
        page.set_viewport_size({"width": 480, "height": 800})
        open_map(page, exported_map)
        page.wait_for_selector("om-map canvas", timeout=30_000)
        assert page.locator("[data-om-badge]").count() > 0, (
            "this fixture is unlicensed, so the runtime badge must be present - "
            "without it the rule under test does not apply at all"
        )

        assert not page.locator(".om-credit-mark").is_visible()
        assert not page.locator(".om-credit-row").is_visible()
        page.locator(".om-credit").hover()
        assert not page.locator(".om-credit-row").is_visible()

    def test_the_runtime_badge_is_the_one_that_remains(
        self, page, exported_map
    ) -> None:
        # The point of removing ours: the credit is still on the page, once.
        open_map(page, exported_map)
        page.wait_for_selector("om-map canvas", timeout=30_000)

        badge = page.locator("[data-om-badge]")
        assert badge.is_visible()
        assert "OnlyMap" in badge.inner_text()


class TestPopupFieldModes:
    """The half of the popup-mode feature only a browser can settle.

    Whether a "with data" row disappears depends on the value of the feature the
    recipient clicked, and the popup is one template shared by every feature -
    so the exported file cannot decide it. The runtime interpolates `{{name}}`
    to an empty string and the shipped stylesheet does the rest, which makes
    this tier the only place the behaviour exists to be tested.

    The selection is injected rather than clicked: hitting a 6px deck.gl point
    needs its projected pixel, and `injectPickInternal` is the entry point the
    runtime's own tests use, landing on the same path a real pick takes -
    interpolation, overlay flush and all. It is an internal name, so an upstream
    rename breaks this test loudly, which is the intended trade.
    """

    # Field order in the `popup_modes_map` fixture, restated because `tests/` is
    # not a package and conftest cannot be imported. A hidden row is still in
    # the DOM, so indexing stays stable whatever the styles do.
    ORDER = (
        "inline_with_data",
        "header_with_data",
        "inline_always",
        "header_always",
        "no_label",
    )

    # Feature 0 has a value for every field; feature 1 has none.
    WITH_DATA = 0
    WITHOUT_DATA = 1

    def _open_popup(self, page, popup_modes_map, feature: int) -> dict[str, dict]:
        """Show the popup for one of the fixture's two features.

        The picked object is read back out of the mounted layer rather than
        rebuilt here, so the popup is interpolated from the data the artifact
        actually shipped - the same object a real click would hand it.
        """
        open_map(page, popup_modes_map)
        require_webgl(page)
        page.wait_for_selector("om-map canvas", timeout=30_000)
        # The data layer, found by its fields rather than its position:
        # `getLayers()` does not promise an order, and taking the first layer
        # sometimes picked a companion with no attributes - the popup then
        # showed every value empty and the "with data" rows hid, failing this
        # test now and then with nothing wrong in the export. Waited for,
        # because the canvas mounts before the data has loaded.
        page.wait_for_function(
            """(index) => {
                const map = document.querySelector('om-map');
                const layer = map.getLayers().find((candidate) => {
                    const row = candidate?.data?.[index];
                    return row?.properties && 'inline_with_data' in row.properties;
                });
                if (!layer) return false;
                map.injectPickInternal({
                    layerId: layer.id,
                    object: layer.data[index],
                    index,
                    coordinate: [0.87, 51.15],
                    pixel: [100, 100],
                    type: 'click',
                });
                return true;
            }""",
            arg=feature,
            timeout=30_000,
        )
        # Wait for the interpolation, not merely for the rows: the overlay
        # renders the raw template first and substitutes values on the next
        # frame, and a row still holding `{{name}}` is not empty - measuring
        # there would report every row as visible whatever the styles say.
        page.wait_for_function(
            """() => {
                const root = document.querySelector('om-overlay')?.shadowRoot;
                const rows = root?.querySelectorAll('.om-popup-row');
                if (!rows || rows.length === 0) return false;
                return Array.from(rows).every(
                    (row) =>
                        !row.querySelector('.om-popup-value').textContent.includes('{{')
                );
            }""",
            timeout=10_000,
        )

        if feature == self.WITH_DATA:
            # Not just placeholders gone: the overlay can pass through a frame
            # with every value empty before the picked feature's arrive, and
            # measuring there hid the "with data" rows - an occasional failure
            # in CI and locally with nothing wrong in the export.
            page.wait_for_function(
                """() => Array.from(
                    document.querySelector('om-overlay').shadowRoot
                        .querySelectorAll('.om-popup-value')
                ).every((value) => value.textContent.trim() !== '')""",
                timeout=10_000,
            )

        # Geometry, not computed `display`, decides "above" versus "beside": a
        # span inside a flex row is blockified to `block` too, so the property
        # reads identically in both layouts and would prove nothing.
        measured = page.evaluate(
            """() => {
                const root = document.querySelector('om-overlay').shadowRoot;
                return Array.from(root.querySelectorAll('.om-popup-row')).map((row) => {
                    const label = row.querySelector('.om-popup-label');
                    const value = row.querySelector('.om-popup-value');
                    return {
                        display: getComputedStyle(row).display,
                        hasLabel: label !== null,
                        labelBox: label ? label.getBoundingClientRect().toJSON() : null,
                        valueBox: value.getBoundingClientRect().toJSON(),
                    };
                });
            }"""
        )
        assert len(measured) == len(self.ORDER)
        return dict(zip(self.ORDER, measured))

    def test_the_stylesheet_reaches_the_shadow_root_at_all(
        self, page, popup_modes_map
    ) -> None:
        """The rule this whole feature rests on. A div defaults to `block`, so
        seeing `flex` proves the popup CSS travelled inside the overlay."""
        rows = self._open_popup(page, popup_modes_map, self.WITH_DATA)
        assert rows["inline_always"]["display"] == "flex"

    def test_with_data_rows_vanish_when_the_value_is_empty(
        self, page, popup_modes_map
    ) -> None:
        rows = self._open_popup(page, popup_modes_map, self.WITHOUT_DATA)
        assert rows["inline_with_data"]["display"] == "none"
        assert rows["header_with_data"]["display"] == "none"

    def test_always_rows_survive_an_empty_value(self, page, popup_modes_map) -> None:
        """The whole point of the distinction: these stay put."""
        rows = self._open_popup(page, popup_modes_map, self.WITHOUT_DATA)
        for name in ("inline_always", "header_always", "no_label"):
            assert rows[name]["display"] != "none"

    def test_every_row_shows_when_the_feature_has_data(
        self, page, popup_modes_map
    ) -> None:
        rows = self._open_popup(page, popup_modes_map, self.WITH_DATA)
        hidden = [name for name, row in rows.items() if row["display"] == "none"]
        assert hidden == []

    def test_header_fields_stack_their_label_above_the_value(
        self, page, popup_modes_map
    ) -> None:
        rows = self._open_popup(page, popup_modes_map, self.WITH_DATA)

        for name in ("header_always", "header_with_data"):
            row = rows[name]
            assert row["labelBox"]["bottom"] <= row["valueBox"]["top"], (
                f"{name}: the label should sit above its value"
            )

        # The inline modes keep the label beside the value, on one line.
        inline = rows["inline_always"]
        assert inline["labelBox"]["right"] <= inline["valueBox"]["left"]
        assert inline["labelBox"]["top"] == inline["valueBox"]["top"]

        assert rows["no_label"]["hasLabel"] is False


class TestExtrusion:
    """A raised map has to be raised in the renderer, not only in the markup.

    deck.gl ignores props it does not recognise without complaining, so an
    attribute that reached the file but not the layer looks identical on disk
    and draws flat.
    """

    def test_it_opens_without_console_errors(self, page, extruded_map) -> None:
        errors: list[str] = []
        page.on(
            "console",
            lambda message: (
                errors.append(message.text) if message.type == "error" else None
            ),
        )
        open_map(page, extruded_map)
        require_webgl(page)
        wait_until_drawn(page)
        assert errors == []

    def test_the_layer_is_extruded_and_tilted(self, page, extruded_map) -> None:
        open_map(page, extruded_map)
        require_webgl(page)
        assert (
            page.evaluate(
                "() => document.querySelector('om-layer').getAttribute('extruded')"
            )
            == "true"
        )
        # Without the tilt the extrusion is invisible, which is the whole point.
        assert (
            float(
                page.evaluate(
                    "() => document.querySelector('om-map').getAttribute('pitch')"
                )
            )
            > 0
        )


class TestTexturedTerrain:
    """Relief carries the basemap's imagery instead of a grey shell.

    The requests to the DEM and imagery hosts are aborted, so the tier stays
    offline-deterministic: the claim is that the attributes reach the element,
    which is the exported file's whole contract with the runtime.
    """

    @staticmethod
    def _offline(page) -> None:
        page.route(
            "**/*",
            lambda route: (
                route.abort()
                if any(
                    host in route.request.url
                    for host in (
                        "s3.amazonaws.com",
                        "cartocdn.com",
                        "gibs.earthdata.nasa.gov",
                        "unpkg.com",
                    )
                )
                else route.continue_()
            ),
        )

    def test_the_texture_and_offset_reach_the_elements(
        self, page, textured_terrain_map
    ) -> None:
        self._offline(page)
        open_map(page, textured_terrain_map)
        require_webgl(page)
        get = "() => document.querySelector('om-map').getAttribute('%s')"
        assert page.evaluate(get % "terrain") == "terrarium"
        texture = page.evaluate(get % "terrain-texture")
        assert texture == RASTER_TEXTURE_TEMPLATES["voyager"]
        # No per-layer terrain mode: everything drapes, which is the
        # painted-mountains look the feature exists for.
        assert (
            page.evaluate(
                "() => document.querySelector('om-layer').getAttribute('terrain')"
            )
            is None
        )

    def test_the_terrain_attribution_clears_a_wrapped_credit_chip(
        self, page, textured_terrain_map
    ) -> None:
        """The relief's attribution sits wholly above the credit chip.

        Relief credits "Terrain: Mapzen, NOAA ETOPO1, USGS & others" in the
        runtime's `bottom-end` slot, and our chip carries the drape's imagery
        credit, which wraps to two lines at the chip's max-width. The slot used
        to be lifted by a height assumed from the markup - one line, once the
        badge hides the OnlyMap row - so the attribution sat on the chip's top
        border. It is lifted by the chip's measured height now.

        Measured on the attribution itself, not the slot, and only once it has
        text and the badge has shortened the chip: an empty control or a chip
        still showing its OnlyMap row would pass without testing anything.
        """
        page.set_viewport_size({"width": 1280, "height": 800})
        self._offline(page)
        open_map(page, textured_terrain_map)
        page.wait_for_selector("[data-om-badge]", timeout=30_000)
        attribution = page.locator(
            '[data-om-widget-slot="bottom-end"] [data-om-mandated-chrome="attribution"]'
        )
        page.wait_for_function(
            """() => {
                const el = document.querySelector(
                  '[data-om-mandated-chrome="attribution"]');
                return !!el && el.getBoundingClientRect().height > 0;
            }""",
            timeout=30_000,
        )
        next_frames(page)

        credit = page.locator(".om-credit-data").bounding_box()
        assert credit is not None
        assert credit["height"] > 24, "the imagery credit no longer wraps"
        assert not page.locator(".om-credit-row").is_visible()

        chip = page.locator(".om-credit").bounding_box()
        box = attribution.bounding_box()
        assert chip is not None and box is not None
        bottom = box["y"] + box["height"]
        assert bottom <= chip["y"], (
            f"the attribution reaches {bottom - chip['y']:.1f}px into the credit "
            f"chip (attribution bottom {bottom:.1f}, chip top {chip['y']:.1f})"
        )


class TestHighlightColour:
    """The setting that looked configurable and was inert.

    Every layer of this is invisible on disk. The attribute was in the file, the
    unit tier asserted it was in the file, and it still did nothing: quoted as an
    expression-language literal, the runtime handed deck.gl the raw string
    `'#1de9c880'`, deck's `Array.isArray(highlightColor)` guard rejected it, and
    the highlight rendered in deck's default navy `[0, 0, 128, 128]`. Only the
    resolved layer prop tells the two apart, so only a browser can.
    """

    @staticmethod
    def _prop(page):
        return page.evaluate(
            """() => {
              const core = document.querySelector('om-map').core;
              const deck = core.deck || core._deck;
              const layer = deck.props.layers.find((l) => l.id === 'stations');
              return layer ? layer.props.highlightColor : null;
            }"""
        )

    def test_the_colour_reaches_deck_as_rgba(self, page, highlighted_map) -> None:
        open_map(page, highlighted_map)
        require_webgl(page)
        page.wait_for_selector("om-map canvas", timeout=30_000)
        wait_until_drawn(page)

        assert self._prop(page) == [29, 233, 200, 128]

    def test_it_is_not_left_as_an_unresolved_string(
        self, page, highlighted_map
    ) -> None:
        """The regression guard, stated as the failure rather than the fix.

        A future change that reintroduces quoting passes the previous test's
        `==` never - but says nothing about *why*. This one names the shape.
        """
        open_map(page, highlighted_map)
        require_webgl(page)
        page.wait_for_selector("om-map canvas", timeout=30_000)
        wait_until_drawn(page)

        value = self._prop(page)
        assert not isinstance(value, str), f"deck.gl will ignore {value!r}"
        assert value != [0, 0, 128, 128], "this is deck's default, not ours"


class TestIconMarkers:
    """Markers QGIS rasterised, drawn by a real deck.gl.

    Everything here fails silently on disk. `point-type` reaching the file but
    not the layer, a sprite sheet the browser will not decode, an icon name the
    mapping does not contain - each produces a map with no markers at all and no
    error, which looks exactly like a map that has not finished loading.
    """

    def test_it_opens_without_console_errors(self, page, icon_map) -> None:
        errors: list[str] = []
        page.on(
            "console",
            lambda message: (
                errors.append(message.text) if message.type == "error" else None
            ),
        )
        page.on("pageerror", lambda error: errors.append(str(error)))
        open_map(page, icon_map)
        require_webgl(page)
        wait_until_drawn(page)
        assert errors == [], f"console errors: {errors}"

    def test_the_runtime_accepts_every_icon_attribute(self, page, icon_map) -> None:
        """The runtime warns by name for an attribute it does not recognise, so
        this catches a prop we invented or one deck.gl has since renamed -
        which is otherwise invisible until someone looks at the map."""
        warnings: list[str] = []
        page.on(
            "console",
            lambda message: (
                warnings.append(message.text) if message.type == "warning" else None
            ),
        )
        open_map(page, icon_map)
        require_webgl(page)
        wait_until_drawn(page)
        unknown = [w for w in warnings if "Unknown attribute" in w]
        assert unknown == [], f"the runtime rejected an attribute: {unknown}"

    def test_the_point_sublayer_is_icons(self, page, icon_map) -> None:
        open_map(page, icon_map)
        assert (
            page.evaluate(
                "() => document.querySelector('om-layer').getAttribute('point-type')"
            )
            == "icon"
        )

    def test_the_sheet_is_a_decodable_image(self, page, icon_map) -> None:
        """A sprite sheet the browser cannot decode leaves every marker
        undrawn. Decoding it here is the only way to know the bytes are good."""
        open_map(page, icon_map)
        decoded = page.evaluate(
            """
            async () => {
              const src = document.querySelector('om-layer')
                .getAttribute('icon-atlas');
              const image = new Image();
              image.src = src;
              try {
                await image.decode();
              } catch (error) {
                return null;
              }
              return [image.naturalWidth, image.naturalHeight];
            }
            """
        )
        assert decoded is not None, "the browser could not decode the sprite sheet"
        assert decoded[0] > 0 and decoded[1] > 0

    def test_the_named_cell_is_inside_the_sheet(self, page, icon_map) -> None:
        """deck.gl draws nothing for a cell that runs off the edge, and says
        nothing about it."""
        open_map(page, icon_map)
        result = page.evaluate(
            """
            async () => {
              const layer = document.querySelector('om-layer');
              const mapping = JSON.parse(layer.getAttribute('icon-mapping'));
              const name = layer.getAttribute('get-icon').replace(/'/g, '');
              const image = new Image();
              image.src = layer.getAttribute('icon-atlas');
              await image.decode();
              const cell = mapping[name];
              if (!cell) return 'the named cell is missing from the mapping';
              if (cell.x + cell.width > image.naturalWidth) return 'cell overruns';
              if (cell.y + cell.height > image.naturalHeight) return 'cell overruns';
              return 'ok';
            }
            """
        )
        assert result == "ok"

    def test_the_map_still_draws(self, page, icon_map) -> None:
        open_map(page, icon_map)
        require_webgl(page)
        page.wait_for_selector("om-map canvas", timeout=30_000)
        box = page.locator("om-map canvas").first.bounding_box()
        assert box is not None and box["width"] > 100

    def test_the_legend_shows_the_markers_own_picture(self, page, icon_map) -> None:
        """The custom legend's whole reason to exist: its swatch is cut from the
        same rendering the map draws, so the two cannot disagree. A swatch that
        failed to load reports a natural size of zero."""
        open_map(page, icon_map)
        # Search every widget rather than the first: the runtime's layout
        # manager reparents widgets into slot containers, so document order is
        # its business, not ours. Pinning to `querySelector('om-widget')` made
        # this test fail on a runtime bump for a legend that rendered perfectly.
        size = page.evaluate(
            """
            async () => {
              for (const widget of document.querySelectorAll('om-widget')) {
                const img = widget.shadowRoot
                  && widget.shadowRoot.querySelector('img.omni-swatch');
                if (!img) continue;
                await img.decode();
                return [img.naturalWidth, img.naturalHeight];
              }
              return null;
            }
            """
        )
        assert size is not None, "the legend has no image swatch"
        assert size[0] > 0 and size[1] > 0

    def test_the_legend_needs_no_script(self, page, icon_map) -> None:
        """A static widget, so the export stays markup and the Content Security
        Policy needs nothing beyond `data:` images for it."""
        open_map(page, icon_map)
        assert (
            page.evaluate("() => document.querySelectorAll('om-widget script').length")
            == 0
        )


class TestPopupsDoNotStack:
    """Reported from a real project: three overlapping layers, three popups.

    `show-overlay` sets `visible="true"` and nothing ever sets it back, and the
    runtime dispatches behaviours only when there is a pick - there is no
    unhover event. So a popup opened once stayed open forever, and hovering a
    spot covered by several layers left their popups piled on one coordinate.
    """

    @staticmethod
    def _visible(page) -> list[str]:
        return page.evaluate(
            """() => [...document.querySelectorAll('om-overlay')]
                 .filter(o => getComputedStyle(o).visibility !== 'hidden'
                           && o.getBoundingClientRect().width > 0)
                 .map(o => o.id)"""
        )

    def test_at_most_one_popup_is_ever_open(self, page, stacked_popups_map) -> None:
        open_map(page, stacked_popups_map)
        require_webgl(page)
        page.wait_for_selector("om-map canvas", timeout=30_000)
        wait_until_drawn(page)

        box = page.locator("om-map canvas").first.bounding_box()
        worst = 0
        opened = False
        # Sweep the middle of the canvas, where the shared coordinate sits.
        for gx in range(10, 23):
            for gy in range(6, 17):
                page.mouse.move(
                    box["x"] + box["width"] * gx / 32,
                    box["y"] + box["height"] * gy / 22,
                )
                next_frames(page)
                # The pick reads the GPU back, which WebKit answers a beat
                # after the frames it painted.
                page.wait_for_timeout(40)
                count = len(self._visible(page))
                opened = opened or count > 0
                worst = max(worst, count)
        # A sweep that never opens a popup would pass the bound below for
        # the wrong reason, so the reads must have been able to see one.
        assert opened, "no popup ever opened, so the stacking bound proves nothing"
        assert worst <= 1, f"{worst} popups were open at once"

    def test_hovering_empty_space_closes_the_popup(
        self, page, stacked_popups_map
    ) -> None:
        """The reason the overlays stay unscoped: an unscoped overlay follows a
        null selection to nowhere and hides itself. Scoping them would fix the
        stacking and leave the last popup stranded on screen instead."""
        open_map(page, stacked_popups_map)
        require_webgl(page)
        page.wait_for_selector("om-map canvas", timeout=30_000)
        wait_until_drawn(page)

        box = page.locator("om-map canvas").first.bounding_box()
        opened = False
        for gx in range(10, 23):
            for gy in range(6, 17):
                page.mouse.move(
                    box["x"] + box["width"] * gx / 32,
                    box["y"] + box["height"] * gy / 22,
                )
                next_frames(page)
                page.wait_for_timeout(40)
                if self._visible(page):
                    opened = True
                    break
            if opened:
                break
        assert opened, "no popup ever opened, so the close cannot be tested"

        page.mouse.move(box["x"] + 5, box["y"] + box["height"] - 5)
        page.wait_for_function(
            """() => ![...document.querySelectorAll('om-overlay')]
                 .some(o => getComputedStyle(o).visibility !== 'hidden'
                         && o.getBoundingClientRect().width > 0)""",
            timeout=10_000,
        )
        assert self._visible(page) == []


# Counts pixels of the layer's colour in the map's own snapshot. `snapshot()`
# is used rather than a page screenshot because a deck.gl canvas is not
# guaranteed to preserve its drawing buffer, so reading it directly can return
# an empty image on a perfectly working map. Decoding happens in the browser -
# it already has a PNG decoder, and it saves this tier a Python imaging
# dependency it does not otherwise need.
COUNT_RED_PIXELS = """
async () => {
  const el = document.querySelector('om-map');
  const url = await el.snapshot();
  const img = new Image();
  await new Promise((resolve, reject) => {
    img.onload = resolve;
    img.onerror = reject;
    img.src = url;
  });
  const canvas = document.createElement('canvas');
  canvas.width = img.width;
  canvas.height = img.height;
  const ctx = canvas.getContext('2d');
  ctx.drawImage(img, 0, 0);
  const { data } = ctx.getImageData(0, 0, canvas.width, canvas.height);
  let red = 0;
  for (let i = 0; i < data.length; i += 4) {
    // Generous on the exact value: deck.gl antialiases the marker edge and the
    // canvas may be composited, so an exact 255/0/0 match would count only the
    // very centre of each point.
    if (data[i] > 180 && data[i + 1] < 80 && data[i + 2] < 80 && data[i + 3] > 200) {
      red++;
    }
  }
  return { red, width: canvas.width, height: canvas.height };
}
"""


class TestItDrawsAcrossTheAntimeridian:
    """The P0 blank-map bug, verified fixed against the pinned runtime.

    Data spanning ±180 used to vanish: deck.gl rendered one world copy while
    MapLibre repeated the world, so panning toward the seam produced a white
    map. Filed with NIKA 2026-08-03 and fixed upstream in 0.5.9. These tests
    exist so a future runtime bump cannot silently reintroduce it.
    """

    def test_the_map_mounts_on_the_seam(self, page, antimeridian_map) -> None:
        open_map(page, antimeridian_map)
        page.wait_for_selector("om-map canvas", timeout=30_000)
        # Centred on the seam itself, which is where the bug lived.
        assert page.locator("om-map[center='[180.000000, 51.000000]']").count() == 1

    def test_features_on_both_sides_of_the_seam_are_drawn(
        self, page, antimeridian_map
    ) -> None:
        """The actual regression: are the points on screen, or is it white?"""
        open_map(page, antimeridian_map)
        require_webgl(page)
        page.wait_for_selector("om-map canvas", timeout=30_000)
        wait_until_drawn(page)

        result = page.evaluate(COUNT_RED_PIXELS)
        assert result["width"] > 0 and result["height"] > 0
        assert result["red"] > 0, (
            "no layer pixels on a map centred on the antimeridian - "
            "the world-copy bug is back"
        )


class TestTheRuntimeHasNoComplaints:
    """An exported map must reach its recipient with a silent console.

    Not cosmetic. The runtime's response to an attribute it does not understand
    is a `console.warn` and then ignoring it, which means every feature we get
    wrong this way looks exactly like a feature that works. Three shipped bugs
    came out of that gap, so the warning stream itself is now the assertion.

    GPU driver chatter is excluded: it is the machine talking, not the map.
    So is Firefox's deprecation notice for the renderer-name extension, which
    the runtime's WebGL library asks every browser for: it is Firefox talking
    about that library, and says nothing about our attributes.
    """

    # Emitted by the driver under software rendering, not by the runtime; the
    # last by Firefox whenever a page asks for the extension.
    IGNORED = (
        "GL Driver Message",
        "GPU stall",
        "WEBGL_debug_renderer_info is deprecated in Firefox",
    )

    def test_a_plain_export_warns_about_nothing(
        self, page_with_console_log, exported_map
    ) -> None:
        page = page_with_console_log
        open_map(page, exported_map)
        require_webgl(page)
        page.wait_for_selector("om-map canvas", timeout=30_000)
        wait_until_drawn(page)
        # Then a window on purpose: a silent console is an absence claim, and a
        # warning emitted late (after the first settled frame) must still land.
        page.wait_for_timeout(2000)

        complaints = [
            m
            for m in page.console_messages
            if not any(noise in m for noise in self.IGNORED)
        ]
        assert complaints == [], (
            "the runtime complained about an exported map:\n  "
            + "\n  ".join(complaints)
        )


class TestLabelsActuallyDraw:
    """Labels reaching the markup is not the same as deck.gl drawing them.

    Every release up to 0.1.3 shipped labels that rendered NOTHING. A bare
    `TextLayer` reads `getPosition` off each row, and a row here is a GeoJSON
    Feature -- so with no `get-position` the accessor returned `undefined`,
    every label was positioned at nowhere, and the layer drew empty. Silently:
    no console error, the layer present in the switcher and the legend, and a
    map with no text on it.

    That is precisely the shape of failure the markup tier cannot see, and it
    survived a round of fixes to the label *styling* attributes -- getting a
    label's colour right does nothing for a label with no place to be. So this
    counts glyph pixels, and the control proves the count means something.
    """

    def _red_pixels(self, page, artifact) -> int:
        open_map(page, artifact)
        require_webgl(page)
        page.wait_for_selector("om-map canvas", timeout=30_000)
        wait_until_drawn(page)
        return page.evaluate(COUNT_RED_PIXELS)["red"]

    def test_labels_put_text_on_the_map(self, page, labelled_map) -> None:
        assert self._red_pixels(page, labelled_map) > 0, (
            "a layer with labelling enabled drew no label pixels - the text "
            "layer is probably missing get-position again"
        )

    def test_labels_off_draws_no_text(self, page, unlabelled_map) -> None:
        """The control. Without it, red pixels could come from anything."""
        assert self._red_pixels(page, unlabelled_map) == 0


RED_PIXELS_AT = """
async ([lon, lat, zoom]) => {
  const el = document.querySelector('om-map');
  el.flyTo([lon, lat], zoom);
  const settled = await el.whenSettled({ timeout: 20000 });
  if (!settled.settled) throw new Error('the map did not settle');
  const url = await el.snapshot();
  const img = new Image();
  await new Promise((resolve, reject) => {
    img.onload = resolve;
    img.onerror = reject;
    img.src = url;
  });
  const canvas = document.createElement('canvas');
  canvas.width = img.width;
  canvas.height = img.height;
  const ctx = canvas.getContext('2d');
  ctx.drawImage(img, 0, 0);
  const { data } = ctx.getImageData(0, 0, canvas.width, canvas.height);
  let red = 0;
  for (let i = 0; i < data.length; i += 4) {
    if (data[i] > 180 && data[i + 1] < 80 && data[i + 2] < 80 && data[i + 3] > 200) {
      red++;
    }
  }
  return red;
}
"""


class TestLabelsAppearAsTheyGetRoom:
    """Each label shows from the zoom it has room (`min-zoom-field`), gated by
    the runtime on the live zoom. Two labels that collide until about zoom 14:
    one is drawn zoomed out, both once zoomed in - not neither, as when a
    whole layer's labels waited for most of them to fit."""

    def test_the_second_label_appears_when_there_is_room(
        self, page, staged_label_map
    ) -> None:
        page.set_viewport_size({"width": 900, "height": 650})
        open_map(page, staged_label_map)
        require_webgl(page)
        page.wait_for_selector("om-map canvas", timeout=30_000)
        wait_until_drawn(page)
        one = page.evaluate(RED_PIXELS_AT, [0.002, 0.0, 12])
        both = page.evaluate(RED_PIXELS_AT, [0.002, 0.0, 15.5])
        assert one > 0, "zoomed out, the first label should already show"
        assert both > 1.6 * one, (one, both)


# Red glyph pixels in a box around each of `points` ([lon, lat]), in CSS
# pixels around where the map projects it.
COUNT_RED_PIXELS_NEAR = """
async ([points, halfWidth, halfHeight]) => {
  const el = document.querySelector('om-map');
  const url = await el.snapshot();
  const img = new Image();
  await new Promise((resolve, reject) => {
    img.onload = resolve;
    img.onerror = reject;
    img.src = url;
  });
  const canvas = document.createElement('canvas');
  canvas.width = img.width;
  canvas.height = img.height;
  const ctx = canvas.getContext('2d');
  ctx.drawImage(img, 0, 0);
  const { data } = ctx.getImageData(0, 0, canvas.width, canvas.height);
  const ratio = img.width / el.getBoundingClientRect().width;
  return points.map(([lon, lat]) => {
    const [px, py] = el.project([lon, lat]);
    let red = 0;
    const x0 = Math.max(0, Math.round((px - halfWidth) * ratio));
    const x1 = Math.min(canvas.width, Math.round((px + halfWidth) * ratio));
    const y0 = Math.max(0, Math.round((py - halfHeight) * ratio));
    const y1 = Math.min(canvas.height, Math.round((py + halfHeight) * ratio));
    for (let y = y0; y < y1; y++) {
      for (let x = x0; x < x1; x++) {
        const i = (y * canvas.width + x) * 4;
        const [r, g, b, a] = [data[i], data[i + 1], data[i + 2], data[i + 3]];
        if (r > 180 && g < 80 && b < 80 && a > 200) red++;
      }
    }
    return red;
  });
}
"""


@pytest.fixture(scope="module")
def expression_label_map(tmp_path_factory):
    """A map labelled from a QGIS expression, and what QGIS draws for it.

    Built by `label_fixture_builder.py` with real QGIS, since this tier's
    interpreter has none; `QGIS_PYTHON` names QGIS's.
    """
    prebuilt = os.environ.get("LABEL_FIXTURES_DIR")
    if prebuilt:
        expected = Path(prebuilt) / "expected.json"
        if not expected.exists():
            pytest.fail(f"LABEL_FIXTURES_DIR has no expected.json: {prebuilt}")
        return Path(prebuilt), json.loads(expected.read_text())
    qgis_python = os.environ.get("QGIS_PYTHON")
    if not qgis_python:
        pytest.skip("set QGIS_PYTHON to QGIS's interpreter to build the fixtures")
    out_dir = tmp_path_factory.mktemp("expression-labels")
    builder = Path(__file__).resolve().parent / "label_fixture_builder.py"
    completed = subprocess.run(
        [qgis_python, str(builder), str(out_dir)],
        env=dict(os.environ, QT_QPA_PLATFORM="offscreen"),
        capture_output=True,
        text=True,
        timeout=300,
    )
    expected = out_dir / "expected.json"
    assert expected.exists(), completed.stdout + completed.stderr
    return out_dir, json.loads(expected.read_text())


class TestExpressionLabelsDraw:
    """Labels from a QGIS expression are worked out at export; the text that
    reaches the page must be the text QGIS draws, and the browser must draw it.

    The expression repeats a letter a different number of times per feature,
    so the glyph pixels at each point grow with the text QGIS draws there,
    and the feature QGIS labels with NULL shows none.
    """

    def test_each_point_shows_the_text_qgis_draws(
        self, page, expression_label_map
    ) -> None:
        fixtures, expected = expression_label_map
        points = expected["points"]
        assert [p["text"] for p in points] == ["W", "WWWW", "W" * 12, None], (
            "QGIS no longer draws what this test was written against"
        )
        page.set_viewport_size({"width": 1000, "height": 800})
        open_map(page, fixtures / expected["entry"])
        require_webgl(page)
        page.wait_for_selector("om-map canvas", timeout=30_000)
        wait_until_drawn(page)

        one, four, twelve, none = page.evaluate(
            COUNT_RED_PIXELS_NEAR,
            [[[p["lon"], p["lat"]] for p in points], 260, 22],
        )
        assert one > 0, "the one-letter label drew nothing"
        assert four > 2.5 * one, f"four letters drew {four} px against {one}"
        assert twelve > 2.0 * four, f"twelve letters drew {twelve} px against {four}"
        assert none == 0, "a feature QGIS labels with NULL shows text"


class TestRepeatedLineLabelsDraw:
    """A line labelled at several places along it draws text at each, not only
    the first: the anchors reaching the markup is not the same as deck.gl
    drawing a label at every one."""

    def _red_near_anchors(self, page, fixture) -> list[int]:
        artifact, anchors = fixture
        assert len(anchors) == 5
        page.set_viewport_size({"width": 1000, "height": 800})
        open_map(page, artifact)
        require_webgl(page)
        page.wait_for_selector("om-map canvas", timeout=30_000)
        wait_until_drawn(page)
        return page.evaluate(COUNT_RED_PIXELS_NEAR, [anchors, 30, 18])

    def test_a_label_draws_at_every_repeat(
        self, page, repeated_line_labels_map
    ) -> None:
        counts = self._red_near_anchors(page, repeated_line_labels_map)
        assert all(count > 0 for count in counts), counts

    def test_once_draws_only_at_the_middle(self, page, single_line_label_map) -> None:
        """The control: the boxes around the other places stay empty."""
        counts = self._red_near_anchors(page, single_line_label_map)
        assert counts[2] > 0
        assert counts[:2] + counts[3:] == [0, 0, 0, 0], counts


class TestAccentedNamesDraw:
    """A point layer's Names show a field other than its label field. The page
    declares the font atlas it needs, which replaces the runtime's, so a name
    whose glyphs only the names field uses drew blank when the atlas was the
    label field's. The names here are nothing but such glyphs."""

    def test_every_name_draws_its_glyphs(self, page, expression_label_map) -> None:
        fixtures, expected = expression_label_map
        names = expected["names"]
        page.set_viewport_size({"width": 1000, "height": 800})
        open_map(page, fixtures / names["entry"])
        require_webgl(page)
        page.wait_for_selector("om-map canvas", timeout=30_000)
        wait_until_drawn(page)
        counts = page.evaluate(COUNT_RED_PIXELS_NEAR, [names["points"], 60, 40])
        assert all(count > 20 for count in counts), counts


class TestDashedLinesReallyDash:
    """`dash` reaching the markup is not the same as deck.gl honouring it.

    deck.gl ignores a prop it does not understand without complaint, and the
    attribute is in line-width units rather than pixels - a conversion that
    would be silently wrong in either direction. Only a rendered line settles
    it, so this counts the pixels a solid line draws against a dashed one.
    """

    def _red_pixels(self, page, artifact) -> int:
        open_map(page, artifact)
        require_webgl(page)
        page.wait_for_selector("om-map canvas", timeout=30_000)
        wait_until_drawn(page)
        return page.evaluate(COUNT_RED_PIXELS)["red"]

    def test_a_dashed_line_draws_less_than_a_solid_one(
        self, page, solid_line_map, dashed_line_map
    ) -> None:
        solid = self._red_pixels(page, solid_line_map)
        dashed = self._red_pixels(page, dashed_line_map)

        assert solid > 0, "the control line did not draw at all"
        assert dashed > 0, "the dashed line vanished entirely"
        # 4-on/2-off leaves roughly two thirds drawn. Asserting a generous
        # margin rather than a ratio keeps this from failing on antialiasing.
        assert dashed < solid * 0.9, (
            f"dashed line drew {dashed} pixels against a solid {solid} - "
            "the dash pattern is not reaching deck.gl"
        )


class TestGhostPopups:
    """The popup that followed the pointer, reported from a real Alaska project.

    Click a river, then move the pointer over an airport without clicking: the
    river's popup stayed open, kept its title, and redrew the airport's object
    into its rows - so every field it named came out blank.

    The cause was upstream and had no author-side workaround: `handleSelectionChange`
    writes hover and click picks into one `ctx.selection`, and `updatePosition`
    filtered only on the `layer` attribute, so any pick re-anchored *and
    re-interpolated* every selection-anchored overlay. Runtime 0.6.1 added
    `selection-type`; these pin that the export asks for it and that it works.
    """

    def _pick(self, page, layer_id: str, pick_type: str) -> None:
        page.evaluate(
            """({layerId, pickType}) => {
                const map = document.querySelector('om-map');
                const layer = map.getLayers().find((l) => l.id === layerId);
                map.injectPickInternal({
                    layerId: layer.id,
                    object: layer.data[0],
                    index: 0,
                    coordinate: [0.0, 51.0],
                    pixel: [100, 100],
                    type: pickType,
                });
            }""",
            {"layerId": layer_id, "pickType": pick_type},
        )

    def _popup_text(self, page, overlay_id: str) -> str:
        return page.evaluate(
            """(id) => {
                const overlay = document.getElementById(id);
                return overlay?.shadowRoot?.textContent ?? '';
            }""",
            overlay_id,
        )

    def test_the_export_scopes_popups_to_their_pick_type(
        self, page, ghost_popup_map
    ) -> None:
        open_map(page, ghost_popup_map)
        for overlay_id in ("rivers-popup", "airports-popup"):
            scope = page.evaluate(
                "(id) => document.getElementById(id).getAttribute('selection-type')",
                overlay_id,
            )
            assert scope == "click", f"{overlay_id} must ignore hover picks"

    def test_hovering_another_layer_does_not_rewrite_an_open_popup(
        self, page, ghost_popup_map
    ) -> None:
        """The report itself: click a river, hover an airport, read the popup."""
        open_map(page, ghost_popup_map)
        require_webgl(page)
        page.wait_for_selector("om-map canvas", timeout=30_000)

        self._pick(page, "rivers", "click")
        page.wait_for_function(
            """() => {
                const root = document.getElementById('rivers-popup')?.shadowRoot;
                return !!root && root.textContent.includes('Test River');
            }""",
            timeout=10_000,
        )

        # No click. This is the pointer merely crossing the other layer, which
        # deck reports for every pointer movement.
        self._pick(page, "airports", "hover")
        # A sleep on purpose: this proves a popup does NOT change. There is no
        # event for "the runtime looked at that hover and ignored it", so the
        # only way to assert the absence is to give it a window to misbehave.
        page.wait_for_timeout(600)

        text = self._popup_text(page, "rivers-popup")
        assert "Test River" in text, (
            "the river popup lost its own value to a hover over another layer"
        )
        assert "TST" not in text, (
            "the airport's object was interpolated into the river's popup"
        )

    def test_a_click_on_empty_space_still_closes_it(
        self, page, ghost_popup_map
    ) -> None:
        """The dismissal that has to survive scoping.

        `selection-type` makes non-matching picks inert, and an empty pick has a
        null selection - so the runtime keeps the pointer-event type beside it
        precisely so a *click* on empty space can still dismiss a click popup.
        Without that this scoping would strand every popup on screen.
        """
        open_map(page, ghost_popup_map)
        require_webgl(page)
        page.wait_for_selector("om-map canvas", timeout=30_000)

        self._pick(page, "rivers", "click")
        page.wait_for_function(
            """() => {
                const el = document.getElementById('rivers-popup');
                return el?.getAttribute('visible') === 'true';
            }""",
            timeout=10_000,
        )

        # `clearSelection` belongs to the runtime's own `mountForTest` harness,
        # which an exported file does not carry; it is a thin wrapper over this.
        # A null selection with an explicit "click" is what a click on empty
        # space produces, and `lastPickType` is how the runtime remembers that.
        page.evaluate(
            """() => document.querySelector('om-map')
                     .injectPickInternal(null, 'click')"""
        )
        page.wait_for_function(
            """() => {
                const el = document.getElementById('rivers-popup');
                return !el.getVisibleRect || el.getVisibleRect() === null;
            }""",
            timeout=10_000,
        )


class TestHostileFieldName:
    """A field name is the user's text; it must never become the page's markup."""

    def test_the_popup_shows_the_value_and_runs_nothing(
        self, page, hostile_field_map
    ) -> None:
        open_map(page, hostile_field_map)
        require_webgl(page)
        page.wait_for_selector("om-map canvas", timeout=30_000)
        page.wait_for_function(
            """() => {
                const map = document.querySelector('om-map');
                const layer = map.getLayers().find(
                    (candidate) => candidate?.data?.[0]?.properties
                );
                if (!layer) return false;
                map.injectPickInternal({
                    layerId: layer.id,
                    object: layer.data[0],
                    index: 0,
                    coordinate: [0.87, 51.15],
                    pixel: [100, 100],
                    type: 'click',
                });
                return true;
            }""",
            timeout=30_000,
        )
        page.wait_for_function(
            """() => Array.from(
                document.querySelector('om-overlay')?.shadowRoot
                    ?.querySelectorAll('.om-popup-value') ?? []
            ).some((value) => value.textContent.trim() === 'real value')""",
            timeout=10_000,
        )
        assert page.evaluate("() => window.reviewSentinel") is None
        assert (
            page.evaluate(
                "() => document.querySelector('om-overlay').shadowRoot"
                ".querySelectorAll('img').length"
            )
            == 0
        )


def _controls_toggle(page):
    """The top fold button; its name flips to "Close ..." once it is open."""
    return page.locator('[data-om-fold-toggle="top"]')


def _wait_for_fold_toggle(page) -> None:
    page.wait_for_selector('[data-om-fold-toggle="top"]', timeout=30_000)


def _rects_overlap(a: dict, b: dict) -> bool:
    return not (
        a["x"] + a["width"] <= b["x"]
        or b["x"] + b["width"] <= a["x"]
        or a["y"] + a["height"] <= b["y"]
        or b["y"] + b["height"] <= a["y"]
    )


# The Sizes whose controls do not fit a laptop window, by the window's height:
# `TestTallControls`' crowded map. The layer list takes half the map, and the
# bottom-left stack (measure tool, scale bar, zoom, on the licence badge) grows
# with the Size. With the compact measure panel, measured in chromium at 1280
# wide in 20px steps, Large folds on a 520px window (it fits at 540) and Larger
# on a 580px one (it fits at 600), so neither folds on a laptop window. Largest
# folds on any window up to 1280px wide (`_fold_rules`).
LAPTOP_FOLDS = {700: (2.0,), 800: (2.0,)}
# The smallest common window each Size's controls fit in unfolded, so the
# panels are still cut short at half the map.
ROOMY_WINDOWS = {
    0.85: (1280, 700),
    1.0: (1280, 700),
    1.25: (1280, 900),
    1.5: (1280, 900),
    2.0: (1920, 1200),
}


class TestTallControls:
    """A legend or layer list longer than the map scrolls inside its panel.

    A 30-layer legend ran past the bottom of the map and the whole page gained
    a scrollbar. Each top corner now holds at most half the map's height."""

    PANELS = ('om-widget[type="legend"]', 'om-widget[type="layer-switcher"]')

    def _open(self, page, crowded_controls_map, size=(1280, 700)):
        page.set_viewport_size({"width": size[0], "height": size[1]})
        open_map(page, crowded_controls_map)
        for selector in self.PANELS:
            page.wait_for_function(
                """(selector) => document.querySelector(selector)
                     ?.shadowRoot?.querySelector('.omni-panel')""",
                arg=selector,
                timeout=30_000,
            )
        # The short-window fold runs on the frame after the controls arrive.
        next_frames(page)
        return page

    def test_the_page_never_scrolls(self, page, crowded_controls_map) -> None:
        self._open(page, crowded_controls_map)
        sizes = page.evaluate(
            """() => [document.documentElement.scrollHeight, innerHeight,
                      document.documentElement.scrollWidth, innerWidth]"""
        )
        assert sizes[0] <= sizes[1] and sizes[2] <= sizes[3], sizes

    def test_each_panel_takes_at_most_half_the_map(
        self, page, crowded_controls_map
    ) -> None:
        self._open(page, crowded_controls_map)
        map_box = page.locator("om-map").bounding_box()
        assert map_box is not None
        for selector in self.PANELS:
            box = page.locator(selector).bounding_box()
            assert box is not None
            assert box["height"] <= map_box["height"] / 2 + 1, selector
            # Cut short, not emptied: what does not fit is there to scroll to.
            overflow = page.locator(selector).evaluate(
                "el => el.scrollHeight - el.clientHeight"
            )
            assert overflow > 100, (selector, overflow)

    def _assert_nothing_scrolls_or_overlaps(self, page) -> None:
        sizes = page.evaluate(
            """() => [document.documentElement.scrollHeight, innerHeight,
                      document.documentElement.scrollWidth, innerWidth]"""
        )
        assert sizes[0] <= sizes[1] and sizes[2] <= sizes[3], sizes
        boxes = page.evaluate(
            """() => [...document.querySelectorAll(
                  'om-widget, .om-credit, [data-om-badge], [data-om-fold-toggle]')]
                .filter((e) => !e.closest('[data-om-fold-panel]'))
                .map((e) => { const r = e.getBoundingClientRect();
                  return {name: e.getAttribute('type') || e.className
                                || e.getAttribute('data-om-fold-toggle') || 'badge',
                          x: r.x, y: r.y, width: r.width, height: r.height}; })
                .filter((r) => r.width > 0 && r.height > 0)"""
        )
        for place, box in enumerate(boxes):
            for other in boxes[place + 1 :]:
                assert not _rects_overlap(box, other), (box["name"], other["name"])

    @pytest.mark.parametrize("scale", sorted(CHROME_SCALE_LABELS))
    def test_at_every_size_each_panel_takes_at_most_half_the_map(
        self, page, crowded_controls_map_at, scale
    ) -> None:
        """Appearance > Size grows each panel with a transform, after layout:
        at Largest the half-the-map corners reached past the map's foot by
        their 12px inset, and the page scrolled.

        Each in a window with room for its controls in their corners (a
        shorter one folds the bigger sizes - see
        `test_on_a_laptop_window_only_what_cannot_fit_folds`)."""
        self._open(page, crowded_controls_map_at(scale), ROOMY_WINDOWS[scale])
        assert page.locator("[data-om-fold-toggle]").count() == 0
        self._assert_nothing_scrolls_or_overlaps(page)
        map_box = page.locator("om-map").bounding_box()
        assert map_box is not None
        for selector in self.PANELS:
            box = page.locator(selector).bounding_box()
            assert box is not None
            assert box["height"] <= map_box["height"] / 2 + 1, selector
            assert box["y"] + box["height"] <= map_box["y"] + map_box["height"] - 11, (
                selector
            )
            overflow = page.locator(selector).evaluate(
                "el => el.scrollHeight - el.clientHeight"
            )
            assert overflow > 0, (selector, overflow)

    @pytest.mark.parametrize("height", sorted(LAPTOP_FOLDS))
    @pytest.mark.parametrize("scale", sorted(CHROME_SCALE_LABELS))
    def test_on_a_laptop_window_only_what_cannot_fit_folds(
        self, page, crowded_controls_map_at, scale, height
    ) -> None:
        """The panels stay in their corners while the controls fit around
        them, and fold into the drawer only when the bottom-left stack would
        reach the layer list; opened, the drawer shows both panels, and
        neither way does the page scroll or a control cover another."""
        self._open(page, crowded_controls_map_at(scale), (1280, height))
        self._assert_nothing_scrolls_or_overlaps(page)
        map_box = page.locator("om-map").bounding_box()
        assert map_box is not None
        if scale not in LAPTOP_FOLDS[height]:
            assert page.locator("[data-om-fold-toggle]").count() == 0
            for selector in self.PANELS:
                box = page.locator(selector).bounding_box()
                assert box is not None, selector
                assert box["height"] <= map_box["height"] / 2 + 1, selector
            return

        _controls_toggle(page).click(timeout=10_000)
        drawer = page.locator('[data-om-fold-panel="top"]')
        drawer.wait_for(state="visible", timeout=10_000)
        self._assert_nothing_scrolls_or_overlaps(page)
        drawer_box = drawer.bounding_box()
        assert drawer_box is not None
        assert drawer_box["y"] >= map_box["y"]
        assert (
            drawer_box["y"] + drawer_box["height"] <= map_box["y"] + map_box["height"]
        )
        for selector in self.PANELS:
            panel = drawer.locator(selector)
            # In the drawer, which scrolls to each of them.
            panel.scroll_into_view_if_needed(timeout=10_000)
            box = panel.bounding_box()
            assert box is not None, selector
            assert box["y"] < drawer_box["y"] + drawer_box["height"], selector
            assert box["y"] + box["height"] > drawer_box["y"], selector

    def test_the_wheel_scrolls_the_legend_not_the_map(
        self, page, crowded_controls_map
    ) -> None:
        self._open(page, crowded_controls_map)
        legend = page.locator('om-widget[type="legend"]')
        box = legend.bounding_box()
        assert box is not None
        before = page.evaluate(
            "() => JSON.stringify(document.querySelector('om-map').getCamera())"
        )
        page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        for _ in range(8):
            page.mouse.wheel(0, 200)
            next_frames(page)
        page.wait_for_function(
            """() => document.querySelector('om-widget[type="legend"]')
                 .scrollTop > 0""",
            timeout=5_000,
        )
        # The legend's last row - the lowest, now the bottom layer, as the
        # legend reads top layer first - can be scrolled into the panel's view.
        last = legend.evaluate(
            """el => {
                const rows = [...el.shadowRoot.querySelectorAll('.omni-row')]
                  .map(r => r.getBoundingClientRect());
                const row = rows.reduce((a, b) => (b.bottom > a.bottom ? b : a));
                const panel = el.getBoundingClientRect();
                return row.bottom <= panel.bottom + 1 && row.top >= panel.top;
            }"""
        )
        assert last
        after = page.evaluate(
            "() => JSON.stringify(document.querySelector('om-map').getCamera())"
        )
        assert after == before


class TestTitleAndPhoneControls:
    """A long centred title at 320px used to sit on the folded controls button,
    and a real click on it was intercepted by the title."""

    def _open_phone(self, page, long_title_map):
        page.set_viewport_size({"width": 320, "height": 640})
        open_map(page, long_title_map)
        _wait_for_fold_toggle(page)
        return page

    def test_the_controls_button_is_clickable(self, page, long_title_map) -> None:
        self._open_phone(page, long_title_map)
        # A real click by its accessible name: Playwright fails it if another
        # element intercepts.
        page.get_by_role("button", name="Open top map controls", exact=True).click(
            timeout=3_000
        )
        button = _controls_toggle(page)
        assert button.get_attribute("aria-expanded") == "true"
        box = button.bounding_box()
        assert box is not None
        hit = page.evaluate(
            """([x, y]) => document.elementFromPoint(x, y)
                 ?.closest('[data-om-fold-toggle]')?.getAttribute('aria-label')""",
            [box["x"] + box["width"] / 2, box["y"] + box["height"] / 2],
        )
        assert hit == "Close top map controls"

    def test_the_controls_button_is_a_touch_target(self, page, long_title_map) -> None:
        self._open_phone(page, long_title_map)
        for edge in ("top", "bottom"):
            box = page.locator(f'[data-om-fold-toggle="{edge}"]').bounding_box()
            assert box is not None
            assert box["width"] >= 44 and box["height"] >= 44, (edge, box)

    def test_the_long_title_stays_clear_of_the_controls(
        self, page, long_title_map
    ) -> None:
        self._open_phone(page, long_title_map)
        caption = page.locator(".om-caption").bounding_box()
        assert caption is not None
        assert caption["x"] >= 0 and caption["x"] + caption["width"] <= 320
        for edge in ("top", "bottom"):
            button = page.locator(f'[data-om-fold-toggle="{edge}"]').bounding_box()
            assert button is not None
            assert not _rects_overlap(caption, button), (edge, caption, button)
        assert page.evaluate("() => document.documentElement.scrollWidth <= innerWidth")

    def test_the_controls_button_opens_from_the_keyboard(
        self, page, long_title_map
    ) -> None:
        self._open_phone(page, long_title_map)
        button = _controls_toggle(page)
        button.focus()
        page.keyboard.press("Enter")
        assert button.get_attribute("aria-expanded") == "true"
        focused = page.evaluate(
            "() => document.activeElement?.closest('[data-om-fold-panel]') !== null"
        )
        assert focused


WIDGET_TEXT_AND_SURFACE = """
() => {
  const out = [];
  const parse = (value) => value.match(/[\\d.]+/g).map(Number);
  const opaque = (value) => {
    const [r, g, b, a = 1] = parse(value);
    return { r, g, b, a };
  };
  for (const widget of document.querySelectorAll('om-widget')) {
    const root = widget.shadowRoot;
    if (!root) continue;
    for (const element of root.querySelectorAll('.omni-panel, .label, button')) {
      const style = getComputedStyle(element);
      // Text is drawn on the element's own fill, else on the host's.
      let fill = opaque(style.backgroundColor);
      if (fill.a === 0) fill = opaque(getComputedStyle(widget).backgroundColor);
      out.push({
        widget: widget.getAttribute('type'),
        cls: element.className,
        text: opaque(style.color),
        fill,
      });
    }
  }
  return out;
}
"""


def _luminance(c: dict) -> float:
    def channel(v: float) -> float:
        v /= 255
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    return (
        0.2126 * channel(c["r"]) + 0.7152 * channel(c["g"]) + 0.0722 * channel(c["b"])
    )


def _contrast(a: dict, b: dict) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


class TestWidgetColoursAreReadable:
    def _readings(self, page, path):
        open_map(page, path)
        page.wait_for_function(
            "() => document.querySelector('om-widget[type=\"scale-bar\"]')"
            "?.shadowRoot?.textContent?.includes('km')",
            timeout=30_000,
        )
        readings = page.evaluate(WIDGET_TEXT_AND_SURFACE)
        assert readings, "no widget text found"
        return readings

    @pytest.mark.parametrize("fixture", ["black_background_map", "white_text_map"])
    def test_a_default_partner_colour_is_readable(self, page, request, fixture) -> None:
        path = request.getfixturevalue(fixture)
        page.set_viewport_size({"width": 1000, "height": 700})
        for reading in self._readings(page, path):
            ratio = _contrast(reading["text"], reading["fill"])
            assert ratio >= 4.5, (fixture, reading, ratio)

    def test_the_scale_label_has_a_surface(self, page, exported_map) -> None:
        page.set_viewport_size({"width": 1000, "height": 700})
        open_map(page, exported_map)
        page.wait_for_selector('om-widget[type="scale-bar"]', timeout=30_000)
        alpha = page.evaluate(
            """() => {
              const host = document.querySelector('om-widget[type="scale-bar"]');
              return parseFloat(getComputedStyle(host).backgroundColor
                .match(/[\\d.]+/g).slice(3)[0] ?? '1');
            }"""
        )
        assert alpha > 0.5


MEASURE_RED_CIRCLE = """
async ([lon, lat, zoom]) => {
  const el = document.querySelector('om-map');
  el.flyTo([lon, lat], zoom);
  const settled = await el.whenSettled({ timeout: 20000 });
  if (!settled.settled) throw new Error('the map did not settle');
  // Ground metres per CSS pixel where the circle is, from the map's own
  // projection: two points 200 px apart through the middle, haversine apart.
  const box = el.getBoundingClientRect();
  const cx = box.width / 2, cy = box.height / 2;
  const a = el.unproject([cx, cy]), b = el.unproject([cx + 200, cy]);
  const rad = (d) => (d * Math.PI) / 180;
  const h = Math.sin(rad(b[1] - a[1]) / 2) ** 2 +
    Math.cos(rad(a[1])) * Math.cos(rad(b[1])) * Math.sin(rad(b[0] - a[0]) / 2) ** 2;
  const metres = 2 * 6371008.8 * Math.asin(Math.sqrt(h));
  const url = await el.snapshot();
  const img = new Image();
  await new Promise((resolve, reject) => {
    img.onload = resolve;
    img.onerror = reject;
    img.src = url;
  });
  const canvas = document.createElement('canvas');
  canvas.width = img.width;
  canvas.height = img.height;
  const ctx = canvas.getContext('2d');
  ctx.drawImage(img, 0, 0);
  const { data } = ctx.getImageData(0, 0, canvas.width, canvas.height);
  let red = 0;
  for (let i = 0; i < data.length; i += 4) {
    if (data[i] > 180 && data[i + 1] < 80 && data[i + 2] < 80 && data[i + 3] > 200) {
      red++;
    }
  }
  // The snapshot may be at a device pixel ratio; the radius is in CSS pixels.
  const ratio = img.width / box.width;
  return {
    radius: Math.sqrt(red / Math.PI) / ratio,
    metresPerPixel: metres / 200,
  };
}
"""


@pytest.fixture(scope="module")
def ground_size_maps(tmp_path_factory):
    """Maps with a 100 m circle in three CRS/unit cases, and what QGIS draws.

    Built by `ground_size_fixture_builder.py` with real QGIS, since this tier's
    interpreter has none; `QGIS_PYTHON` names QGIS's.
    """
    prebuilt = os.environ.get("GROUND_SIZE_FIXTURES_DIR")
    if prebuilt:
        expected = Path(prebuilt) / "expected.json"
        if not expected.exists():
            pytest.fail(f"GROUND_SIZE_FIXTURES_DIR has no expected.json: {prebuilt}")
        return Path(prebuilt), json.loads(expected.read_text())
    qgis_python = os.environ.get("QGIS_PYTHON")
    if not qgis_python:
        pytest.skip("set QGIS_PYTHON to QGIS's interpreter to build the fixtures")
    out_dir = tmp_path_factory.mktemp("ground-sizes")
    builder = Path(__file__).resolve().parent / "ground_size_fixture_builder.py"
    completed = subprocess.run(
        [qgis_python, str(builder), str(out_dir)],
        env=dict(os.environ, QT_QPA_PLATFORM="offscreen"),
        capture_output=True,
        text=True,
        timeout=300,
    )
    expected = out_dir / "expected.json"
    assert expected.exists(), completed.stdout + completed.stderr
    return out_dir, json.loads(expected.read_text())


class TestSizesOnTheGroundZoomWithTheMap:
    """A 100 m circle covers the pixels QGIS draws for it at every zoom.

    The exporter used to freeze a size in map units or metres on the ground at
    one pixel size, so the circle stayed the same on screen while the map zoomed
    under it. The expectation is QGIS itself: the circle radius measured on a
    render of the same layer at the scale the web map shows at that zoom.
    """

    @pytest.mark.parametrize(
        "case", ["utm-metres", "mercator-metres", "mercator-map-units"]
    )
    def test_the_circle_has_the_radius_qgis_draws(
        self, page, ground_size_maps, case
    ) -> None:
        fixtures, maps = ground_size_maps
        expected = maps[case]
        page.set_viewport_size({"width": 1000, "height": 800})
        open_map(page, fixtures / expected["entry"])
        require_webgl(page)
        page.wait_for_selector("om-map canvas", timeout=30_000)
        wait_until_drawn(page)

        radii = {}
        for zoom, qgis in expected["zooms"].items():
            measured = page.evaluate(
                MEASURE_RED_CIRCLE, [expected["lon"], expected["lat"], int(zoom)]
            )
            # The map must really be at the zoom's scale before the circle can
            # be compared with QGIS's at that scale.
            assert measured["metresPerPixel"] == pytest.approx(
                qgis["ground_metres_per_pixel"], rel=0.01
            )
            assert measured["radius"] == pytest.approx(
                qgis["radius_px"], rel=0.03, abs=1.5
            )
            # And it is the ground distance QGIS means, by the map's own scale.
            assert measured["radius"] == pytest.approx(
                expected["ground_radius_m"] / measured["metresPerPixel"],
                rel=0.03,
                abs=1.5,
            )
            radii[zoom] = measured["radius"]

        # Two zooms apart is four times the size, which no fixed pixel size does.
        low, high = sorted(radii, key=int)
        assert radii[high] / radii[low] == pytest.approx(
            2 ** (int(high) - int(low)), rel=0.04
        )


@pytest.fixture(scope="module")
def rule_based_map(tmp_path_factory):
    """A map of squares drawn by a rule-based layer, and the colour QGIS draws
    on top of each.

    Built by `rule_based_fixture_builder.py` with real QGIS, since this tier's
    interpreter has none; `QGIS_PYTHON` names QGIS's.
    """
    prebuilt = os.environ.get("RULE_BASED_FIXTURES_DIR")
    if prebuilt:
        expected = Path(prebuilt) / "expected.json"
        if not expected.exists():
            pytest.fail(f"RULE_BASED_FIXTURES_DIR has no expected.json: {prebuilt}")
        return Path(prebuilt), json.loads(expected.read_text())
    qgis_python = os.environ.get("QGIS_PYTHON")
    if not qgis_python:
        pytest.skip("set QGIS_PYTHON to QGIS's interpreter to build the fixture")
    out_dir = tmp_path_factory.mktemp("rule-based")
    builder = Path(__file__).resolve().parent / "rule_based_fixture_builder.py"
    completed = subprocess.run(
        [qgis_python, str(builder), str(out_dir)],
        env=dict(os.environ, QT_QPA_PLATFORM="offscreen"),
        capture_output=True,
        text=True,
        timeout=300,
    )
    expected = out_dir / "expected.json"
    assert expected.exists(), completed.stdout + completed.stderr
    return out_dir, json.loads(expected.read_text())


@pytest.fixture(scope="module")
def served_rule_based_map(rule_based_map):
    """The same map served over http from its folder, as a web host would."""
    import functools
    import threading
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

    fixtures, expected = rule_based_map
    handler = functools.partial(SimpleHTTPRequestHandler, directory=str(fixtures))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/{expected['entry']}"
    server.shutdown()
    server.server_close()


# The colour of the map's own snapshot at each `[lon, lat]`, as `#rrggbb`.
COLOURS_AT = """
async (points) => {
  const el = document.querySelector('om-map');
  const url = await el.snapshot();
  const img = new Image();
  await new Promise((resolve, reject) => {
    img.onload = resolve;
    img.onerror = reject;
    img.src = url;
  });
  const canvas = document.createElement('canvas');
  canvas.width = img.width;
  canvas.height = img.height;
  const ctx = canvas.getContext('2d');
  ctx.drawImage(img, 0, 0);
  // The snapshot may be at a device pixel ratio; `project` is in CSS pixels.
  const ratio = img.width / el.getBoundingClientRect().width;
  return points.map(([lon, lat]) => {
    const [x, y] = el.project([lon, lat]);
    const at = [Math.round(x * ratio), Math.round(y * ratio)];
    const [r, g, b] = ctx.getImageData(at[0], at[1], 1, 1).data;
    return '#' + [r, g, b].map((v) => v.toString(16).padStart(2, '0')).join('');
  });
}
"""

# The legend widget's class rows under the layer, in its shadow root.
LEGEND_ENTRIES = """
() => {
  const widget = document.querySelector('om-widget[type="legend"]');
  const root = widget.shadowRoot || widget;
  return [...root.querySelectorAll('.omni-legend-entry span:last-child')]
    .map((span) => span.textContent.trim());
}
"""


class TestARuleBasedLayerDrawsAsInQgis:
    """Each square of a rule-based layer - nested rules, ELSE rules,
    overlapping and switched-off ones - comes out in the colour QGIS draws on
    top of it, measured from QGIS's own render of the same layer, and the
    legend lists the rules by their labels."""

    def _open(self, page, rule_based_map, served_rule_based_map, served: str):
        fixtures, expected = rule_based_map
        page.set_viewport_size({"width": 1000, "height": 600})
        if served == "http":
            page.goto(served_rule_based_map)
            page.wait_for_function(
                "() => customElements.get('om-map') !== undefined", timeout=30_000
            )
        else:
            open_map(page, fixtures / expected["entry"])
        require_webgl(page)
        page.wait_for_selector("om-map canvas", timeout=30_000)
        wait_until_drawn(page)
        return expected

    @pytest.mark.parametrize("served", ["file", "http"])
    def test_every_square_has_the_colour_qgis_draws_on_top(
        self, page, rule_based_map, served_rule_based_map, served
    ) -> None:
        expected = self._open(page, rule_based_map, served_rule_based_map, served)
        squares = expected["squares"]
        colours = page.evaluate(
            COLOURS_AT, [[square["lon"], square["lat"]] for square in squares]
        )
        drawn_by_qgis = {s["colour"] for s in squares if s["colour"]}
        for square, colour in zip(squares, colours, strict=True):
            if square["colour"] is None:
                # QGIS draws nothing there: no rule's colour may show.
                assert colour not in drawn_by_qgis, (square, colour)
            else:
                assert colour == square["colour"], (square, colour)

    def test_the_legend_lists_the_rules_by_their_labels(
        self, page, rule_based_map, served_rule_based_map
    ) -> None:
        self._open(page, rule_based_map, served_rule_based_map, "file")
        entries = page.evaluate(LEGEND_ENTRIES)
        assert entries[:4] == ["Above 1", "Small x", "Other x", "Rest"]
