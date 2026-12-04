"""Fixture projects, built through PyQGIS rather than committed as `.qgz`.

See README.md in this directory for why. Each builder returns a loaded
`QgsProject`; the tests read it exactly as the dialog would.

Copyright (C) 2026 NIKA
SPDX-License-Identifier: GPL-2.0-or-later
"""

from __future__ import annotations

import pytest

qgis_core = pytest.importorskip(
    "qgis.core", reason="PyQGIS is unavailable; skipping the fixture tier"
)


# `qgis_app` and `project` come from tests/conftest.py - one QgsApplication per
# process, or the interpreter segfaults when two tiers run together.


def _layer(name, geometry, crs, fields, rows):
    """An in-memory layer. No file on disk, so no absolute path to leak."""
    field_spec = "&".join(f"field={f}" for f in fields)
    layer = qgis_core.QgsVectorLayer(
        f"{geometry}?crs={crs}&{field_spec}", name, "memory"
    )
    assert layer.isValid(), f"failed to build fixture layer {name!r}"

    features = []
    for attributes, coordinates in rows:
        feature = qgis_core.QgsFeature(layer.fields())
        for index, value in enumerate(attributes):
            feature.setAttribute(index, value)
        feature.setGeometry(_geometry(geometry, coordinates))
        features.append(feature)

    layer.dataProvider().addFeatures(features)
    layer.updateExtents()
    return layer


def _geometry(kind, coordinates):
    points = [
        qgis_core.QgsPointXY(coordinates[i], coordinates[i + 1])
        for i in range(0, len(coordinates), 2)
    ]
    if kind == "Point":
        return qgis_core.QgsGeometry.fromPointXY(points[0])
    if kind == "LineString":
        return qgis_core.QgsGeometry.fromPolylineXY(points)
    return qgis_core.QgsGeometry.fromPolygonXY([points])


def _label(layer, field_name):
    settings = qgis_core.QgsPalLayerSettings()
    settings.fieldName = field_name
    layer.setLabeling(qgis_core.QgsVectorLayerSimpleLabeling(settings))
    layer.setLabelsEnabled(True)


def _categorized(layer, field_name, colours):
    categories = []
    for value, colour in colours.items():
        symbol = qgis_core.QgsSymbol.defaultSymbol(layer.geometryType())
        symbol.setColor(qgis_core.QgsColorUtils.colorFromString(colour))
        categories.append(qgis_core.QgsRendererCategory(value, symbol, str(value)))
    layer.setRenderer(qgis_core.QgsCategorizedSymbolRenderer(field_name, categories))


@pytest.fixture
def points_categorized(project):
    """Point layer, categorized renderer, labels, popups and a data credit."""
    layer = _layer(
        "stations",
        "Point",
        "EPSG:4326",
        ["name:string", "kind:string"],
        [
            (["Ashford", "civil"], [0.87, 51.15]),
            (["Barnet", "civil"], [-0.2, 51.65]),
            (["Colchester", "military"], [0.9, 51.89]),
        ],
    )
    _label(layer, "name")
    _categorized(layer, "kind", {"civil": "#1f77b4", "military": "#d62728"})
    layer.serverProperties().setAttribution("© Fixture Survey")
    project.addMapLayer(layer)
    project.setTitle("Stations")
    return project


def _label_over_point(layer, field_name):
    """Labels centred on each point, as the gates' geometry assumes."""
    settings = qgis_core.QgsPalLayerSettings()
    settings.fieldName = field_name
    settings.placement = qgis_core.Qgis.LabelPlacement.OverPoint
    layer.setLabeling(qgis_core.QgsVectorLayerSimpleLabeling(settings))
    layer.setLabelsEnabled(True)


# Where the crowded fixture's 30 points are packed, and the labels well away
# from them that a crowd must not hold back.
CROWD_CENTRE = (10.0, 50.0)
CROWD_SIZE = 30
LONE_TOWNS = {
    "Northgate": (10.0, 52.5),
    "Eastholm": (13.5, 50.0),
    "Southmere": (10.0, 47.5),
    "Westbury": (6.5, 50.0),
}
# Two labels on the very same spot: one of them can never have room.
TWINS = {"Twin Oak": (16.0, 46.0), "Twin Elm": (16.0, 46.0)}


@pytest.fixture
def crowded_labels(project):
    """The 0.3.3 bug's shape: a dense crowd of labels and lone labels far from
    it on the same layer, two labels on one spot, labelled polygons of
    different sizes and a long line labelled along its length."""
    cx, cy = CROWD_CENTRE
    crowd = [
        ([f"Crowd {i + 1}"], [cx + (i % 6) * 0.0004, cy + (i // 6) * 0.0004])
        for i in range(CROWD_SIZE)
    ]
    lone = [([name], list(where)) for name, where in LONE_TOWNS.items()]
    twins = [([name], list(where)) for name, where in TWINS.items()]
    towns = _layer("towns", "Point", "EPSG:4326", ["name:string"], crowd + lone + twins)
    _label_over_point(towns, "name")

    parcels = _layer(
        "parcels",
        "Polygon",
        "EPSG:4326",
        ["name:string"],
        [
            (["Small Parcel"], [20.0, 40.0, 20.01, 40.0, 20.01, 40.01, 20.0, 40.01]),
            (["Wide Estate"], [22.0, 40.0, 25.0, 40.0, 25.0, 42.0, 22.0, 42.0]),
            # Its label lands in the middle of the crowd on the other layer: QGIS
            # keeps labels apart across layers, not only within one.
            (
                ["Market Square"],
                [9.999, 49.999, 10.003, 49.999, 10.003, 50.003, 9.999, 50.003],
            ),
        ],
    )
    _label(parcels, "name")

    rivers = _layer(
        "rivers",
        "LineString",
        "EPSG:4326",
        ["name:string"],
        [(["Long River"], [0.0, 30.0, 5.0, 30.5, 10.0, 30.0, 15.0, 30.5, 20.0, 30.0])],
    )
    settings = qgis_core.QgsPalLayerSettings()
    settings.fieldName = "name"
    settings.placement = qgis_core.Qgis.LabelPlacement.Line
    settings.repeatDistance = 40.0
    settings.repeatDistanceUnit = qgis_core.Qgis.RenderUnit.Millimeters
    rivers.setLabeling(qgis_core.QgsVectorLayerSimpleLabeling(settings))
    rivers.setLabelsEnabled(True)

    for layer in (towns, parcels, rivers):
        project.addMapLayer(layer)
    project.setTitle("Crowded labels")
    return project


@pytest.fixture
def lines_graduated(project):
    """Line layer with a graduated renderer and scale-range visibility."""
    layer = _layer(
        "routes",
        "LineString",
        "EPSG:4326",
        ["name:string", "load:double"],
        [
            (["North", 12.5], [0.0, 51.0, 0.5, 51.4]),
            (["South", 88.0], [0.1, 50.6, 0.7, 50.2]),
        ],
    )
    layer.setScaleBasedVisibility(True)
    layer.setMinimumScale(1_000_000)
    layer.setMaximumScale(1_000)
    project.addMapLayer(layer)
    project.setTitle("Routes")
    return project


@pytest.fixture
def polygons_grouped(project):
    """Polygon layer inside a group, with an aliased and a hidden field."""
    layer = _layer(
        "wards",
        "Polygon",
        "EPSG:4326",
        ["name:string", "pop:integer", "internal_id:string"],
        [
            (["Central", 4200, "x-91"], [0.0, 51.0, 0.4, 51.0, 0.4, 51.3, 0.0, 51.3]),
            (["Harbour", 1800, "x-92"], [0.5, 51.0, 0.9, 51.0, 0.9, 51.3, 0.5, 51.3]),
        ],
    )
    layer.setFieldAlias(1, "Population")

    # Hide the internal id the way a user would, through the field's editor
    # configuration, so the reader is exercised rather than a shortcut.
    setup = qgis_core.QgsEditorWidgetSetup("Hidden", {})
    layer.setEditorWidgetSetup(2, setup)

    project.addMapLayer(layer, False)
    group = project.layerTreeRoot().addGroup("Boundaries")
    group.addLayer(layer)
    project.setTitle("Wards")
    return project


@pytest.fixture
def mixed_crs(project):
    """Two layers in different projections; both must land in WGS84."""
    wgs84 = _layer(
        "in_wgs84", "Point", "EPSG:4326", ["name:string"], [(["a"], [10.0, 50.0])]
    )
    utm = _layer(
        "in_utm",
        "Point",
        "EPSG:32633",
        ["name:string"],
        [(["b"], [500000.0, 5540000.0])],
    )
    project.addMapLayer(wgs84)
    project.addMapLayer(utm)
    project.setTitle("Mixed projections")
    return project


@pytest.fixture
def antimeridian(project):
    """Data spanning 180 degrees - the case a naive bounding box ruins."""
    layer = _layer(
        "aleutian_like",
        "Point",
        "EPSG:4326",
        ["name:string"],
        [
            (["west"], [179.5, 52.0]),
            (["east"], [-179.0, 52.5]),
            (["mainland"], [-176.0, 53.0]),
        ],
    )
    project.addMapLayer(layer)
    project.setTitle("Across the antimeridian")
    return project


ALL_FIXTURES = (
    "points_categorized",
    "lines_graduated",
    "polygons_grouped",
    "mixed_crs",
    "antimeridian",
    "crowded_labels",
)


def pytest_generate_tests(metafunc):
    """Feed every fixture project to any test asking for `fixture_name`.

    Parametrising from here rather than exporting `ALL_FIXTURES` to the test
    module: `tests/` is not a package, so `from .conftest import ...` fails, and
    a second copy of the list in the test file is exactly the drift this tier
    exists to catch. Adding a fixture stays a one-line change.
    """
    if "fixture_name" in metafunc.fixturenames:
        metafunc.parametrize("fixture_name", ALL_FIXTURES)


@pytest.fixture
def fixture_project(request, fixture_name):
    """The named fixture project, plus its name for assertion messages."""
    return request.getfixturevalue(fixture_name), fixture_name
