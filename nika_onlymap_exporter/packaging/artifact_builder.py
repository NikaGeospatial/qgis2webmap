"""Ties writing and exporting together, and writes the recipient's README.

The plugin's single entry point for "produce an artifact at this path". The
dialog and the Processing provider both call this, so there is one export
implementation rather than two that drift.

Copyright (C) 2026 NIKA
SPDX-License-Identifier: GPL-2.0-or-later
"""

from __future__ import annotations

import re
import tempfile
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

from ..core.cancellation import raise_if_cancelled
from ..core.export_ir import ExportProject, OutputMode
from ..exporters.base import Exporter, ExportOutcome
from ..exporters.folder import FolderExporter
from ..exporters.share_zip import ShareZipExporter
from ..exporters.standalone_html import StandaloneHtmlExporter
from ..writers.onlymap_writer import PLUGIN_VERSION, ArtifactResult, OnlyMapWriter
from .raster_cog import CancelCheck, ProgressCallback

README_TEMPLATE = (
    Path(__file__).resolve().parent.parent / "templates" / "exported-map-README.txt"
)

EXPORTERS: dict[OutputMode, type[Exporter]] = {
    OutputMode.STANDALONE_HTML: StandaloneHtmlExporter,
    OutputMode.SHARE_ZIP: ShareZipExporter,
    OutputMode.FOLDER: FolderExporter,
}


def build_readme(
    project: ExportProject, result: ArtifactResult, open_instruction: str
) -> str:
    """The README that travels with a folder or zip.

    qgis2web ships one of these and it is a good idea worth copying: the
    recipient of a folder has no idea which file to open, and a plain text file
    named README is the one thing they will find.
    """
    template = README_TEMPLATE.read_text(encoding="utf-8")
    hosts = list(dict.fromkeys(_host(entry) for entry in result.network_dependencies))
    if hosts:
        connection = (
            "You do not need\nQGIS or an account, but you do need an internet "
            "connection: parts of this\nmap are read from the web as it is used."
        )
        contents = (
            "The map, its styling and the data it carries are in here, so you can "
            "copy it\nanywhere. What it reads from the web is listed under PRIVACY."
        )
        others = (
            "To draw the map, your browser also asks these servers for what it "
            "shows, so\nthey see those requests and the part of the map being "
            "looked at:\n\n"
            + "".join(f"  - {host}\n" for host in hosts)
            + "\nNothing else leaves your machine."
        )
    else:
        connection = "You do not\nneed QGIS, an account, or an internet connection."
        contents = (
            "Everything. The map, its styling and all of its data are in here, "
            "which is\nwhy it works offline and why you can copy it anywhere."
        )
        others = "Nothing else leaves your machine."
    size_line = (
        f"This map is {result.total_bytes / 1024 / 1024:.1f} MB and contains "
        f"{_carried(project)}."
    )
    replacements = {
        "@TITLE@": project.title,
        "@UNDERLINE@": "=" * len(project.title),
        "@OPEN_INSTRUCTION@": open_instruction,
        "@SIZE_LINE@": size_line,
        "@CONNECTION@": connection,
        "@CONTENTS@": contents,
        "@OTHER_REQUESTS@": others,
        "@GENERATOR@": "-- " + generator_line_first_line(result),
        "@PLUGIN_VERSION@": PLUGIN_VERSION,
    }
    # One regex pass, for the same reason `OnlyMapWriter.render_html` uses one:
    # a sequential loop rescans content it has already inserted, so a project
    # titled "@GENERATOR@" would have the provenance line substituted into its
    # own heading. A single pass can only ever match the template's own tokens.
    pattern = re.compile("|".join(re.escape(token) for token in replacements))
    return pattern.sub(lambda match: replacements[match.group(0)], template)


def _carried(project: ExportProject) -> str:
    """What the map carries, as the README counts it: its features, and the
    raster images and tile archives it carries as files, whose features or
    pixels it does not count."""
    layers = project.exportable_layers
    archives = len(
        {
            layer.vector_tiles.path
            for layer in layers
            if layer.vector_tiles is not None and layer.vector_tiles.is_archive
        }
    )
    rasters = sum(
        1 for layer in layers if layer.raster is not None and not layer.raster.remote
    )
    features = sum(layer.feature_count for layer in project.layers)
    parts = [
        f"{count:,} {noun if count == 1 else noun + 's'}"
        for count, noun in (
            (rasters, "raster image"),
            (archives, "tile archive"),
        )
        if count
    ]
    if features or not parts:
        parts.insert(0, f"{features:,} map feature{'' if features == 1 else 's'}")
    return (
        " and ".join(parts)
        if len(parts) <= 2
        else (", ".join(parts[:-1]) + " and " + parts[-1])
    )


def _host(entry: str) -> str:
    """A network dependency as the README names it: its host, or the entry
    itself where it is one already."""
    return urlsplit(entry).hostname or entry


def generator_line_first_line(result: ArtifactResult) -> str:
    return (
        f"QGIS2WebMap by NIKA, OnlyMap runtime {result.runtime_version} "
        f"(sha256 {result.runtime_sha256[:16]})"
    )


def terrain_zoom_clamp(project: ExportProject) -> str:
    """A camera cap for relief exports, applied through the page hook.

    The public elevation tiles end at z14 and the runtime blanks the surface
    rather than magnifying past them, so a relief map needs its camera stopped
    around z13 (~1:2.5 km) where the picture still holds. The runtime has no
    camera-cap attribute yet (requested), so the artifact carries a script
    built ONLY on the element's public surface: the `om-view-changed` settle
    event and the documented consumer-testing `setViewInternal` method. When
    the runtime grows a real attribute this hook is deleted in its favour.
    """
    from ..core.manifest_builder import TERRAIN_MAX_ZOOM, TERRAIN_PRESETS

    terrain = project.settings.terrain
    if terrain == "none" or terrain not in TERRAIN_PRESETS:
        return ""
    cap = TERRAIN_MAX_ZOOM
    return (
        "<script>\n"
        "  // Relief detail ends at ~1:2.5 km; past it the terrain blanks, so\n"
        "  // the camera glides back to the closest zoom that still renders.\n"
        '  document.addEventListener("DOMContentLoaded", function () {\n'
        '    var map = document.querySelector("om-map");\n'
        "    if (!map) return;\n"
        '    map.addEventListener("om-view-changed", function (event) {\n'
        "      var zoom = event.detail && event.detail.zoom;\n"
        f'      if (typeof zoom === "number" && zoom > {cap:g}'
        " && map.setViewInternal) {\n"
        f"        map.setViewInternal({{ zoom: {cap:g} }});\n"
        "      }\n"
        "    });\n"
        "  });\n"
        "</script>"
    )


def zip_open_instruction(project: ExportProject) -> str:
    """How the recipient of a zip opens it -- which depends on what is in it.

    A vector-only zip is extract-and-double-click, and has been since the tier
    existed. A zip with a raster or a tile archive in it is not: the page
    fetches the COG or the archive as a sibling file, and a browser refuses to
    read a sibling from a `file://` page (measured -- the request fails
    outright, and with the browser flag that permits it the response is a full
    file where a byte range was asked for, which the reader mis-slices). So
    the map has to be served.

    Printing the old instruction anyway would send someone to a map whose
    imagery is missing, with a README telling them they did it right. Pure and
    separate from `build_artifact` so the branch is testable without writing an
    artifact.
    """
    if not any(
        (layer.raster is not None and not layer.raster.remote)
        or (layer.vector_tiles is not None and layer.vector_tiles.is_archive)
        for layer in project.layers
    ):
        return "Extract this zip, then open index.html."
    return (
        "Extract this zip, then serve the folder over HTTP -- upload it to a "
        "web server, or run `npx http-server` inside it and open the address "
        "it prints. The map's raster imagery or tile archive is a separate "
        "file next to index.html, and Chrome, Edge and Safari will not read it "
        "from a folder opened by double-click (Firefox does). (Python's "
        "`http.server` will not do: it "
        "ignores the byte-range requests the file is read with, and the layer "
        "comes out blank.)"
    )


def build_artifact(
    project: ExportProject,
    destination: Path,
    mode: OutputMode = OutputMode.STANDALONE_HTML,
    writer: OnlyMapWriter | None = None,
    compress: bool = True,
    on_progress: ProgressCallback | None = None,
    should_cancel: CancelCheck | None = None,
    on_commit: Callable[[], None] | None = None,
) -> tuple[ArtifactResult, ExportOutcome]:
    """Write an artifact and place it at `destination`.

    Staged through a temporary directory so a failure part-way leaves nothing
    half-written where the user asked for their map.

    `on_progress` and `should_cancel` are forwarded to the writer's raster pass
    and mean nothing to a vector-only export, which finishes too fast to report
    on. They are plumbed through here rather than left to callers of the writer
    because this function is the plugin's single export entry point: a dialog
    that wants a progress bar for a half-gigabyte orthophoto, and a Processing
    algorithm that wants its `feedback.isCanceled()` honoured, both arrive here.

    **The commit boundary.** `should_cancel` is consulted through the raster
    pass and once more just before the exporter moves the finished artifact to
    `destination` (the atomic `os.replace` in `staged_beside`); a stop at any of
    those raises `ExportCancelledError` with `destination` untouched. After that
    check it is never consulted again, so an export that gets as far as writing
    the file always returns normally - reporting "cancelled" over a file that is
    on disk would be false. `on_commit` is called at the boundary, after the
    last check, so a caller can stop offering Cancel from there.
    """
    writer = writer or OnlyMapWriter()
    exporter = EXPORTERS[mode]()

    with tempfile.TemporaryDirectory(prefix="qgis2webmap-") as staging:
        staging_path = Path(staging)
        # Only the folder tier unbundles. The other two are opened straight from
        # a filesystem, where a module script cannot be fetched from a sibling
        # file - and the folder tier exists precisely to be served over HTTP.
        result = writer.write(
            project,
            staging_path,
            mode=mode,
            compress=compress,
            preview_hook=terrain_zoom_clamp(project),
            unbundle=mode is OutputMode.FOLDER,
            on_progress=on_progress,
            should_cancel=should_cancel,
        )

        # Folder and zip tiers carry a README; a single file has nowhere to put
        # one, and its filename already says what it is.
        if mode in (OutputMode.SHARE_ZIP, OutputMode.FOLDER):
            instruction = (
                zip_open_instruction(project)
                if mode is OutputMode.SHARE_ZIP
                else (
                    "Upload this folder to a web server and open index.html "
                    "from there. Keep index.html and onlymap.js together. "
                    "Opening index.html straight off your disk does not work "
                    "in Chrome, Edge or Safari, which refuse to load the "
                    "runtime that way (Firefox loads it); that is what the "
                    "single-file export is for."
                )
            )
            (staging_path / "README.txt").write_text(
                build_readme(project, result, instruction), encoding="utf-8"
            )

        raise_if_cancelled(should_cancel)
        if on_commit is not None:
            on_commit()
        outcome = exporter.export(result, destination)

    return result, outcome
