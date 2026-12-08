"""Build a compact MapLibre project bundle from a ras2cng archive.

The archive remains the authoritative, queryable delivery format. This module
creates a browser delivery companion: one PMTiles archive for geometry and,
when requested, one PMTiles archive for raw HDF result values joined to their
source model elements. It intentionally does not rasterize results; stored-map
COGs are a separate, explicit publication step.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import math
import os
from pathlib import Path, PureWindowsPath
import re
import subprocess
import tempfile
import warnings
from typing import Any, Iterable, Mapping, Sequence, Union

import geopandas as gpd
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import shapely

from ras2cng.cog import (
    assert_plausible_wgs84_bounds,
    atomic_output,
    describe_crs,
    overview_factors,
)
from ras2cng import raster_tiles, simplify, vector_tiles
from ras2cng.pmtiles import _require_cli
from ras2cng.viewer_manifest import apply_manifest_v2

LOGGER = logging.getLogger(__name__)


# Columns that stay in the archive GeoParquet and are not delivered in vector
# tiles. ``Terrain_Profiles`` is a station/elevation list on every pipe conduit
# (``layer = 'pipe_conduits'``): as the numpy text it used to be delivered as
# it was 70% of Davis ``geometry.pmtiles`` (1,129,401 bytes with it, 343,964
# without), because every tile a conduit crosses repeats it at every zoom.
# Compact JSON was measured and is not small either (1,028,364 bytes at full
# float32 precision, 769,016 at two decimals), so it is kept out of tiles.
ARCHIVE_ONLY_COLUMNS = frozenset({"Terrain_Profiles"})

_INTERNAL_COLUMNS = {
    *ARCHIVE_ONLY_COLUMNS,
    "layer",
    # GeoParquet bbox covering: the 1.1 struct (manifest schema 2.7+) and the
    # flat columns of older archives.
    "bbox",
    "bbox_xmin",
    "bbox_ymin",
    "bbox_xmax",
    "bbox_ymax",
    "hilbert_index",
    "join_index",
    # The same columns of a plan file as a result join names them: a copy of
    # mesh_name, the variable the layer already is, and a sort key. 24-25% of the
    # results-detail tiles on UPGU3 and UPGU4.
    "mesh_name_result",
    "layer_result",
    "hilbert_index_result",
}

_WEB_MERCATOR_INITIAL_RESOLUTION = 156543.03392804097

_DELIVERY_ATTRIBUTE_COLUMNS = {
    "mesh_areas": ("mesh_name", "Name", "SA-2D"),
    "mesh_cells": ("mesh_name", "cell_id"),
    "mesh_faces": ("mesh_name", "face_id"),
    "bc_lines": ("Name", "SA-2D", "bc_line_id"),
    "breaklines": ("Name", "bl_id"),
    "refinement_regions": ("Name", "rr_id"),
    "reference_lines": ("Name", "refln_id"),
    "reference_points": ("Name",),
    "storage_areas": ("Name",),
    "centerlines": ("River", "Reach"),
    "river_reaches": ("river_id", "River Name", "Reach Name", "River", "Reach"),
    "edge_lines": ("edge_id", "bank_side", "River", "Reach"),
    "cross_sections": ("River", "Reach", "RS"),
    "structures": ("Name", "Type", "Connection", "SA-2D", "River", "Reach", "RS"),
    "pipe_conduits": ("conduit_id", "Name", "System Name", "US Node", "DS Node", "Shape", "Rise", "Span", "Manning's n"),
    "pipe_nodes": ("node_id", "Name", "System Name", "Node Type", "Invert Elevation", "Terrain Elevation", "Depth"),
    "pump_stations": ("station_id", "Name", "Pump Station"),
    "mannings_n_regions": ("region_id", "Name", "2D_Area_Name"),
    "infiltration_regions": ("region_id", "Name"),
}

_GEOMETRY_LABELS = {
    "model_extents": "Model Extents",
    "mesh_areas": "2D Flow Areas",
    "mesh_cells": "2D Mesh Cells",
    "mesh_faces": "2D Mesh Faces",
    "centerlines": "River Centerlines",
    "river_reaches": "Rivers / Reaches",
    "edge_lines": "River Edge Lines",
    "cross_sections": "Cross Sections",
    "structures": "Hydraulic Structures",
    "pipe_conduits": "Pipe Conduits",
    "pipe_nodes": "Pipe Nodes",
    "bc_lines": "Boundary Conditions",
    "breaklines": "Breaklines",
    "refinement_regions": "Refinement Regions",
    "reference_lines": "Reference Lines",
    "reference_points": "Reference Points",
    "storage_areas": "Storage Areas",
    "pump_stations": "Pump Stations",
    "mannings_n_regions": "Manning's n Regions",
    "infiltration_regions": "Infiltration Regions",
    "terrain_modification_lines": "Modification Lines",
    "terrain_modification_polygons": "Modification Polygons",
    "terrain_modification_footprints": "Modification Footprints",
    "terrain_modification_control_points": "Elevation Control Points",
    "terrain_source_footprints": "Source Raster Footprints",
}

_GEOMETRY_STYLES = {
    "model_extents": {"fill": "#f59e0b", "fillOpacity": 0.08, "line": "#ea580c", "lineWidth": 2.0},
    "mesh_areas": {"fill": "#60a5fa", "fillOpacity": 0.10, "line": "#1d4ed8", "lineWidth": 1.0},
    "mesh_cells": {"fill": "#93c5fd", "fillOpacity": 0.14, "line": "#2563eb", "lineWidth": 0.35, "minzoom": 13},
    "mesh_faces": {"fill": "#2563eb", "fillOpacity": 0.0, "line": "#2563eb", "lineWidth": 0.65, "minzoom": 14},
    "centerlines": {"fill": "#0f766e", "fillOpacity": 0.0, "line": "#0f766e", "lineWidth": 1.2},
    "river_reaches": {"fill": "#0891b2", "fillOpacity": 0.0, "line": "#0891b2", "lineWidth": 1.5},
    "edge_lines": {"fill": "#64748b", "fillOpacity": 0.0, "line": "#64748b", "lineWidth": 0.9},
    "cross_sections": {"fill": "#0f766e", "fillOpacity": 0.0, "line": "#0f766e", "lineWidth": 1.0},
    "structures": {"fill": "#dc2626", "fillOpacity": 0.0, "line": "#dc2626", "lineWidth": 1.4},
    "pipe_conduits": {"fill": "#0891b2", "fillOpacity": 0.0, "line": "#0891b2", "lineWidth": 1.6},
    "pipe_nodes": {"fill": "#facc15", "fillOpacity": 0.72, "line": "#a16207", "lineWidth": 0.9},
    "bc_lines": {"fill": "#7c3aed", "fillOpacity": 0.0, "line": "#7c3aed", "lineWidth": 1.0},
    "breaklines": {"fill": "#a16207", "fillOpacity": 0.0, "line": "#a16207", "lineWidth": 1.0},
    "refinement_regions": {"fill": "#c4b5fd", "fillOpacity": 0.12, "line": "#7c3aed", "lineWidth": 1.0},
    "reference_lines": {"fill": "#0f766e", "fillOpacity": 0.0, "line": "#0f766e", "lineWidth": 1.0},
    "reference_points": {"fill": "#facc15", "fillOpacity": 0.55, "line": "#a16207", "lineWidth": 0.75},
    "storage_areas": {"fill": "#38bdf8", "fillOpacity": 0.10, "line": "#0284c7", "lineWidth": 1.0},
    "pump_stations": {"fill": "#f97316", "fillOpacity": 0.82, "line": "#9a3412", "lineWidth": 1.0},
    "mannings_n_regions": {"fill": "#84cc16", "fillOpacity": 0.12, "line": "#4d7c0f", "lineWidth": 1.0},
    "infiltration_regions": {"fill": "#22c55e", "fillOpacity": 0.10, "line": "#15803d", "lineWidth": 1.0},
    "terrain_modification_lines": {"fill": "#f97316", "fillOpacity": 0.0, "line": "#ea580c", "lineWidth": 2.0},
    "terrain_modification_polygons": {"fill": "#facc15", "fillOpacity": 0.18, "line": "#ca8a04", "lineWidth": 1.4},
    "terrain_modification_footprints": {"fill": "#fb923c", "fillOpacity": 0.10, "line": "#c2410c", "lineWidth": 1.0},
    "terrain_modification_control_points": {"fill": "#ef4444", "fillOpacity": 0.9, "line": "#7f1d1d", "lineWidth": 1.0},
    "terrain_source_footprints": {"fill": "#14b8a6", "fillOpacity": 0.08, "line": "#0f766e", "lineWidth": 1.2},
}

_RESULT_STYLES = {
    "depth": {"fill": "#2563eb", "fillOpacity": 0.42, "line": "#1d4ed8", "lineWidth": 0.35},
    "water_surface": {"fill": "#0f766e", "fillOpacity": 0.40, "line": "#0f766e", "lineWidth": 0.35},
    "velocity": {"fill": "#ea580c", "fillOpacity": 0.42, "line": "#c2410c", "lineWidth": 0.35},
}


@dataclass(frozen=True)
class PackageSummary:
    """Files and counts produced by :func:`package_maplibre_viewer`."""

    manifest_path: Path
    geometry_pmtiles: Path
    result_pmtiles: Path | None
    geometry_layer_count: int
    result_layer_count: int
    bounds: tuple[float, float, float, float]
    #: Results joined to mesh cells/faces, which start at ``detail_min_zoom``.
    result_detail_pmtiles: Path | None = None
    #: First zoom of the dense geometry-detail / results-detail tilesets.
    detail_min_zoom: int | None = None


@dataclass(frozen=True)
class TerrainPackageSummary:
    """Browser terrain artifact produced from an archived terrain COG."""

    manifest_path: Path
    pmtiles_path: Path
    source_cog: Path
    raster_stats: dict[str, float]
    max_zoom: int


@dataclass(frozen=True)
class RasterPackageSummary:
    """Browser display derivative paired with an authoritative numeric COG."""

    manifest_path: Path
    pmtiles_path: Path
    source_cog: Path
    raster_stats: dict[str, float]
    max_zoom: int
    layer_id: str


@dataclass(frozen=True)
class VectorResultPackageSummary:
    """Queryable vector Stored Map packaged for browser delivery."""

    manifest_path: Path
    pmtiles_path: Path
    source_vector: Path
    feature_count: int
    layer_id: str


# RASMapper's standard terrain palette. The input elevation range is stretched
# across this palette so each model retains usable local relief without
# resampling its source elevation values.
_RAS_TERRAIN_COLORS: tuple[tuple[int, int, int, int, int], ...] = (
    (466, 105, 210, 179, 255),
    (795, 68, 214, 74, 255),
    (1044, 200, 238, 47, 255),
    (1243, 242, 212, 58, 255),
    (1436, 240, 138, 36, 255),
    (1621, 200, 30, 30, 255),
    (1836, 127, 0, 0, 255),
    (2300, 217, 217, 217, 255),
    (2542, 255, 255, 255, 255),
)

_RESULT_COLOR_RAMPS: dict[str, tuple[tuple[int, int, int, int], ...]] = {
    "depth": (
        (239, 246, 255, 210),
        (147, 197, 253, 225),
        (37, 99, 235, 235),
        (30, 58, 138, 245),
    ),
    "velocity": (
        (254, 249, 195, 220),
        (250, 204, 21, 230),
        (249, 115, 22, 235),
        (220, 38, 38, 240),
        (126, 34, 206, 245),
    ),
    "water_surface_elevation": (
        (34, 197, 94, 225),
        (250, 204, 21, 230),
        (249, 115, 22, 235),
        (220, 38, 38, 240),
        (248, 250, 252, 245),
    ),
    "inundation": (
        (96, 165, 250, 215),
        (29, 78, 216, 235),
    ),
    "froude": (
        (30, 64, 175, 225),
        (56, 189, 248, 225),
        (74, 222, 128, 230),
        (250, 204, 21, 235),
        (220, 38, 38, 245),
    ),
    "shear_stress": (
        (254, 249, 195, 215),
        (251, 146, 60, 230),
        (220, 38, 38, 240),
        (126, 34, 206, 245),
    ),
    "arrival_time": (
        (220, 38, 38, 240),
        (249, 115, 22, 235),
        (250, 204, 21, 230),
        (34, 197, 94, 225),
        (37, 99, 235, 240),
    ),
    "duration": (
        (239, 246, 255, 210),
        (147, 197, 253, 225),
        (59, 130, 246, 235),
        (67, 56, 202, 240),
        (88, 28, 135, 245),
    ),
    "percent_inundated": (
        (239, 246, 255, 210),
        (147, 197, 253, 225),
        (59, 130, 246, 235),
        (30, 64, 175, 245),
    ),
    "difference": (
        (30, 64, 175, 240),
        (147, 197, 253, 225),
        (248, 250, 252, 210),
        (252, 165, 165, 225),
        (185, 28, 28, 240),
    ),
    "depth_velocity": (
        (254, 249, 195, 215),
        (250, 204, 21, 225),
        (249, 115, 22, 235),
        (190, 24, 93, 240),
        (88, 28, 135, 245),
    ),
    "hazard_class": (
        (214, 244, 210, 235),
        (166, 217, 106, 235),
        (255, 237, 111, 235),
        (253, 174, 97, 240),
        (239, 91, 82, 245),
        (165, 0, 38, 250),
    ),
    "threshold": (
        (0, 0, 0, 0),
        (37, 99, 235, 235),
    ),
}


def _categorical_legend_entries(map_type: str) -> list[dict[str, Any]]:
    """Return fixed, query-safe labels for controlled categorical recipes."""

    normalized = _slug(map_type).replace("-", "_")
    if normalized == "hazard_class":
        values = range(1, 7)
        labels = [f"H{value}" for value in values]
        palette = _RESULT_COLOR_RAMPS["hazard_class"]
    elif normalized == "inundation_threshold":
        values = (0, 1)
        labels = ["Below threshold", "At or above threshold"]
        palette = _RESULT_COLOR_RAMPS["threshold"]
    else:
        return []
    return [
        {
            "value": value,
            "label": label,
            "color": f"#{red:02x}{green:02x}{blue:02x}",
        }
        for value, label, (red, green, blue, _alpha) in zip(values, labels, palette)
    ]


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def _tippecanoe_command() -> str:
    """Return the executable used for tippecanoe vector tile generation."""

    return vector_tiles.tippecanoe_command()


def _pmtiles_command() -> str:
    """Return the PMTiles conversion executable for vector tile delivery."""

    return vector_tiles.pmtiles_command()


def _gdal_command(name: str) -> str:
    """Return a GDAL executable, allowing workers to use explicit wrappers."""

    key = f"RAS2CNG_{name.upper().replace('-', '_')}"
    return os.environ.get(key, name)


def _gdalinfo_command() -> str:
    return _gdal_command("gdalinfo")


def _gdaldem_command() -> str:
    return _gdal_command("gdaldem")


def _gdalwarp_command() -> str:
    return _gdal_command("gdalwarp")


def _gdal_translate_command() -> str:
    return _gdal_command("gdal_translate")


def _gdaladdo_command() -> str:
    return _gdal_command("gdaladdo")


def _gdal_thread_count() -> str:
    """Return the bounded raster-processing thread count for shared workers."""

    return os.environ.get("RAS2CNG_GDAL_THREADS", "4")



def _file_name(path: object) -> str:
    r"""File name of a path recorded in a manifest, whichever OS wrote it.

    Archives written on Windows record ``H:\models\Terrain.hdf``; ``Path(...).name`` on
    POSIX would return that whole string and leak the workstation path into the viewer.
    ``PureWindowsPath`` splits on both separators.
    """
    return PureWindowsPath(str(path or "")).name


def _display_name(value: str) -> str:
    return _GEOMETRY_LABELS.get(value, value.replace("_", " ").title())


def _bounds(gdf: gpd.GeoDataFrame) -> list[float]:
    minx, miny, maxx, maxy = gdf.total_bounds
    return [float(minx), float(miny), float(maxx), float(maxy)]


def _merge_bounds(bounds: Iterable[Sequence[float]]) -> tuple[float, float, float, float]:
    values = list(bounds)
    if not values:
        raise ValueError("No spatial features were available for the MapLibre bundle.")
    return (
        min(float(item[0]) for item in values),
        min(float(item[1]) for item in values),
        max(float(item[2]) for item in values),
        max(float(item[3]) for item in values),
    )


def _default_zoom(bounds: Sequence[float]) -> int:
    span = max(float(bounds[2]) - float(bounds[0]), float(bounds[3]) - float(bounds[1]))
    if span <= 0.005:
        return 14
    if span <= 0.025:
        return 12
    if span <= 0.08:
        return 11
    if span <= 0.25:
        return 10
    return 8


def _read_layer(path: Path, filter_value: str) -> gpd.GeoDataFrame:
    """Read one logical layer without expanding the whole project archive."""

    try:
        gdf = gpd.read_parquet(path, filters=[("layer", "==", filter_value)])
    except TypeError:
        # GeoPandas before 0.14 did not forward Arrow predicate filters.
        gdf = gpd.read_parquet(path)
        if "layer" in gdf.columns:
            gdf = gdf[gdf["layer"] == filter_value]
    return gdf


def _to_wgs84(
    gdf: gpd.GeoDataFrame,
    source: Path,
    fallback_crs: str | None = None,
    *,
    simplify_kind: str | None = None,
    simplification: dict[str, Any] | None = None,
) -> gpd.GeoDataFrame:
    """A delivery copy in EPSG:4326, 2D, without null or empty geometries.

    With ``simplify_kind``, the layer's polygons are first simplified in the
    model CRS (Douglas-Peucker at the web-map tolerance, see
    :mod:`ras2cng.simplify`; never mesh cells or faces), and the record of what
    was done is put in ``simplification``.
    """
    if gdf.crs is None:
        if not fallback_crs:
            raise ValueError(f"GeoParquet layer has no CRS and cannot be published: {source}")
        gdf = gdf.set_crs(fallback_crs)
    gdf = gdf[gdf.geometry.notna() & ~gdf.geometry.is_empty].copy()
    if gdf.empty:
        return gdf
    # HEC-RAS sometimes writes a NaN Z ordinate on otherwise valid polygons.
    # GeoParquet preserves that source value, but GEOS cannot reproject an
    # unclosed 3D ring whose closing NaN does not compare equal. Browser tiles
    # are 2D by definition, so drop Z only in this delivery copy.
    gdf.geometry = shapely.force_2d(gdf.geometry.values)
    if simplify_kind is not None:
        gdf, record = simplify.simplify_frame(
            gdf, kind=simplify_kind, tolerance_ft=simplify.tile_tolerance_ft()
        )
        if record is not None and simplification is not None:
            simplification.update(simplify.camel_record(record))
    return gdf.to_crs("EPSG:4326")


def _drop_internal_columns(gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    return gdf.drop(columns=[name for name in _INTERNAL_COLUMNS if name in gdf.columns])


def _write_ndgeojson(gdf: gpd.GeoDataFrame, path: Path) -> tuple[int, list[str], list[float]]:
    path.parent.mkdir(parents=True, exist_ok=True)
    cleaned = _drop_internal_columns(gdf)
    with path.open("w", encoding="utf-8") as handle:
        for feature in cleaned.iterfeatures(drop_id=True, na="null", show_bbox=False):
            json.dump(feature, handle, default=str, separators=(",", ":"))
            handle.write("\n")
    return len(cleaned), sorted(set(cleaned.geom_type.dropna())), _bounds(cleaned)


def _stream_dense_layer_ndgeojson(
    source: Path,
    filter_value: str,
    kind: str,
    path: Path,
    fallback_crs: str | None,
    batch_size: int = 20_000,
    pixel_sizes: list[np.ndarray] | None = None,
) -> tuple[int, list[str], list[float]]:
    """Write a dense delivery layer without loading its full mesh into memory.

    When ``pixel_sizes`` is given, a sample of feature sizes (see
    :func:`_feature_pixel_sizes`) is appended for choosing the tileset floor.
    """

    parquet = pq.ParquetFile(source)
    available_columns = set(parquet.schema_arrow.names)
    columns = ["geometry", "layer"]
    columns.extend(
        column
        for column in _DELIVERY_ATTRIBUTE_COLUMNS.get(kind, ())
        if column in available_columns
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    geometry_types: set[str] = set()
    bounds: list[Sequence[float]] = []

    with path.open("w", encoding="utf-8") as handle:
        for batch in parquet.iter_batches(batch_size=batch_size, columns=columns):
            table = pa.Table.from_batches([batch]).filter(
                pc.equal(batch.column(batch.schema.get_field_index("layer")), filter_value)
            )
            if not table.num_rows:
                continue
            gdf = _to_wgs84(gpd.GeoDataFrame.from_arrow(table), source, fallback_crs)
            if gdf.empty:
                continue
            cleaned = _drop_internal_columns(gdf)
            # Only emit a property in batches where the source layer has a value.
            cleaned = cleaned.drop(
                columns=[
                    column
                    for column in cleaned.columns
                    if column != cleaned.geometry.name and not cleaned[column].notna().any()
                ]
            )
            for feature in cleaned.iterfeatures(drop_id=True, na="null", show_bbox=False):
                json.dump(feature, handle, default=str, separators=(",", ":"))
                handle.write("\n")
            count += len(cleaned)
            geometry_types.update(cleaned.geom_type.dropna())
            bounds.append(_bounds(cleaned))
            if pixel_sizes is not None:
                pixel_sizes.append(_feature_pixel_sizes(cleaned.geometry.values[::10]))

    if not count:
        raise ValueError(f"No {kind} features were written from {source}")
    return count, sorted(geometry_types), _merge_bounds(bounds)


DeliverySource = Union[Path, vector_tiles.ArrowLayer]


def _write_delivery_source(
    gdf: gpd.GeoDataFrame, path: Path, arrow: bool, *, kind: str | None = None
) -> tuple[DeliverySource, int, list[str], list[float]]:
    """Write one WGS84 delivery layer for the vector tiler.

    NDGeoJSON for tippecanoe and older freestiler builds; with freestiler Arrow
    input, an Arrow IPC spill file beside it (``.arrow``) that is read back
    only when the tiler reaches the layer. ``kind`` names the layer the features
    come from: with it, a polygon layer gets the tiler's per-zoom simplification
    (:func:`ras2cng.simplify.tile_polygon_pixels`; never mesh cells or faces),
    and a line layer the per-zoom line tolerance
    (:func:`ras2cng.simplify.tile_line_pixels`; never mesh faces).
    """

    if not arrow:
        count, geometry_types, bounds = _write_ndgeojson(gdf, path)
        return path, count, geometry_types, bounds
    cleaned = _drop_internal_columns(gdf)
    pixels = None
    if vector_tiles.polygon_simplify_available() and cleaned.geom_type.isin(("Polygon", "MultiPolygon")).any():
        pixels = simplify.tile_polygon_pixels(kind)
    line_pixels = None
    if vector_tiles.line_simplify_available() and cleaned.geom_type.isin(
        ("LineString", "MultiLineString")
    ).any():
        line_pixels = simplify.tile_line_pixels(kind)
    layer = vector_tiles.write_arrow_spill(
        vector_tiles.frame_table(cleaned),
        path.with_suffix(".arrow"),
        polygon_simplify=pixels,
        kind=kind,
        line_simplify=line_pixels,
    )
    return layer, len(cleaned), sorted(set(cleaned.geom_type.dropna())), _bounds(cleaned)


def _dense_layer_arrow(
    source: Path,
    filter_value: str,
    kind: str,
    fallback_crs: str | None,
    batch_size: int = 20_000,
    pixel_sizes: list[np.ndarray] | None = None,
) -> tuple[vector_tiles.ArrowLayer, int, list[str], list[float]]:
    """A dense archive layer for freestiler's Arrow input, in the model CRS.

    The layer is read from the archive GeoParquet with column projection and a
    ``layer`` filter only when the tiler reaches it, and freestiler reprojects
    it in Rust. This pass computes the viewer metadata the NDGeoJSON writer
    produced (count, geometry types, WGS84 bounds, the feature-size sample)
    from the geometry alone, with the same batches, null/empty filter and
    pyproj transformation as :func:`_stream_dense_layer_ndgeojson`, so the
    manifest and the detail floor are unchanged.
    """

    from pyproj import CRS, Transformer

    parquet = pq.ParquetFile(source)
    schema = parquet.schema_arrow
    try:
        geometry_column, crs = vector_tiles.geoparquet_crs(schema, fallback_crs)
    except ValueError:
        raise ValueError(f"GeoParquet layer has no CRS and cannot be published: {source}") from None
    available_columns = set(schema.names)
    attributes = [
        column
        for column in _DELIVERY_ATTRIBUTE_COLUMNS.get(kind, ())
        if column in available_columns
    ]
    transformer = Transformer.from_crs(CRS.from_user_input(crs), "EPSG:4326", always_xy=True)

    def to_lonlat(coords: np.ndarray) -> np.ndarray:
        x, y = transformer.transform(coords[:, 0], coords[:, 1])
        return np.column_stack([x, y])

    count = 0
    geometry_types: set[str] = set()
    bounds: list[Sequence[float]] = []
    for batch in parquet.iter_batches(batch_size=batch_size, columns=[geometry_column, "layer"]):
        mask = pc.equal(batch.column(batch.schema.get_field_index("layer")), filter_value)
        wkb = pc.filter(batch.column(batch.schema.get_field_index(geometry_column)), mask)
        if not len(wkb):
            continue
        geometries = shapely.from_wkb(wkb.to_numpy(zero_copy_only=False))
        geometries = geometries[~shapely.is_missing(geometries) & ~shapely.is_empty(geometries)]
        if not len(geometries):
            continue
        geometries = shapely.force_2d(geometries)
        count += len(geometries)
        geometry_types.update(vector_tiles.geometry_type_names(geometries))
        xy = shapely.get_coordinates(geometries)
        x, y = transformer.transform(xy[:, 0], xy[:, 1])
        bounds.append([float(np.min(x)), float(np.min(y)), float(np.max(x)), float(np.max(y))])
        if pixel_sizes is not None:
            pixel_sizes.append(_feature_pixel_sizes(shapely.transform(geometries[::10], to_lonlat)))

    if not count:
        raise ValueError(f"No {kind} features were written from {source}")

    columns = [geometry_column, *attributes]

    def load() -> pa.Table:
        table = pq.read_table(source, columns=columns, filters=[("layer", "==", filter_value)])
        return vector_tiles.delivery_table(table, geometry_column)

    layer = vector_tiles.ArrowLayer(load=load, crs=crs, geometry_column=geometry_column, kind=kind)
    return layer, count, sorted(geometry_types), _merge_bounds(bounds)


# Lowest zoom of a dense (mesh cell / face) tileset.  Below it, complete mesh
# tiles are multi-megabyte (measured 1.2-1.6 MB at z12 and 4-9 MB at z10 for
# 87k- and 1M-cell meshes, versus 0.6-0.8 MB at z13), and thinning them to fit
# -- tippecanoe --drop-densest-as-needed -- renders as stripes.  The floor
# keeps every feature wherever the layer is drawn.
_DETAIL_MIN_ZOOM = 13

# A dense layer starts no lower than the zoom where its median feature spans
# this many CSS pixels, so a finer mesh starts at a higher zoom.
_DETAIL_LEGIBLE_PIXELS = 2.0

# MapLibre renders 512 CSS-pixel tiles, so the world is 512 px wide at z0.
_WORLD_PIXELS_Z0 = 512.0


def _feature_pixel_sizes(geometries: Any) -> np.ndarray:
    """Return each WGS84 feature's larger bbox side in Web Mercator z0 pixels.

    The larger side, rather than area, keeps axis-aligned mesh faces (lines
    with a zero-height bbox) measured at their length.
    """

    extents = shapely.bounds(np.asarray(geometries, dtype=object))
    if not len(extents):
        return np.empty(0)
    latitude = np.radians(np.clip((extents[:, 1] + extents[:, 3]) / 2.0, -85.0, 85.0))
    width = extents[:, 2] - extents[:, 0]
    height = (extents[:, 3] - extents[:, 1]) / np.cos(latitude)
    return np.maximum(width, height) * _WORLD_PIXELS_Z0 / 360.0


def _detail_min_zoom(
    pixel_sizes: Sequence[np.ndarray],
    min_zoom: int,
    max_zoom: int,
) -> int:
    """Choose the first zoom of a dense tileset from its median feature size."""

    floor = max(int(min_zoom), _DETAIL_MIN_ZOOM)
    sizes = np.concatenate(list(pixel_sizes)) if pixel_sizes else np.empty(0)
    sizes = sizes[np.isfinite(sizes) & (sizes > 0)]
    if sizes.size:
        median = float(np.median(sizes))
        floor = max(floor, math.ceil(math.log2(_DETAIL_LEGIBLE_PIXELS / median)))
    return min(floor, int(max_zoom))


def _arrow_delivery(backend: str) -> bool:
    """Whether delivery layers go to freestiler as Arrow (no NDGeoJSON)."""

    return backend == vector_tiles.FREESTILER and vector_tiles.arrow_input_enabled()


def _require_vector_tiler() -> str:
    """Resolve the vector tiler and fail before any expensive work if absent."""

    backend = vector_tiles.vector_tiler_backend()
    if backend == vector_tiles.FREESTILER:
        vector_tiles.require_freestiler()
    else:
        _require_cli(_tippecanoe_command())
        _require_cli(_pmtiles_command())
    return backend


def _run_vector_tiler(
    output: Path,
    layers: Sequence[tuple[str, DeliverySource]],
    min_zoom: int,
    max_zoom: int,
    temporary_directory: Path | None = None,
) -> None:
    """Tile delivery sources into one PMTiles archive.

    Sources are newline-delimited GeoJSON paths, which dispatch on
    ``RAS2CNG_VECTOR_TILER`` (see :mod:`ras2cng.vector_tiles`), or Arrow layers
    from :func:`_write_delivery_source` / :func:`_dense_layer_arrow`, which go
    to freestiler directly. Every backend keeps every feature at every zoom of
    the tileset.
    """

    if not layers:
        raise ValueError("A vector tileset needs at least one non-empty source layer.")
    if any(isinstance(source, vector_tiles.ArrowLayer) for _, source in layers):
        vector_tiles.run_freestiler(output, dict(layers), min_zoom, max_zoom)
        return
    if vector_tiles.vector_tiler_backend() == vector_tiles.FREESTILER:
        # Each layer is read from its GeoJSON source only when freestiler
        # reaches it, so a multi-layer tileset holds one layer at a time.
        sources = {
            name: (lambda source=path: vector_tiles.read_ndgeojson(source))
            for name, path in layers
        }
        vector_tiles.run_freestiler(output, sources, min_zoom, max_zoom)
        return
    _run_tippecanoe(output, layers, min_zoom, max_zoom, temporary_directory)


def _log_tippecanoe_output(stderr: str | None) -> None:
    """Surface tippecanoe's diagnostics instead of discarding them.

    Tippecanoe reports dropped features and oversized tiles on stderr even when
    it exits zero; swallowing that makes silent data loss invisible.
    """

    for line in (stderr or "").splitlines():
        text = line.strip()
        if not text:
            continue
        if any(token in text.lower() for token in ("dropp", "exceed", "too large", "warning")):
            LOGGER.warning("tippecanoe: %s", text)
        else:
            LOGGER.debug("tippecanoe: %s", text)


def _run_tippecanoe(
    output: Path,
    layers: Sequence[tuple[str, Path]],
    min_zoom: int,
    max_zoom: int,
    temporary_directory: Path | None = None,
) -> None:
    if not layers:
        raise ValueError("Tippecanoe needs at least one non-empty source layer.")
    output.parent.mkdir(parents=True, exist_ok=True)
    if temporary_directory is not None:
        temporary_directory.mkdir(parents=True, exist_ok=True)

    # The .mbtiles intermediate is multi-GB for a large mesh.  Writing it beside
    # the final output put it inside the published release tree, where a kill
    # between tippecanoe and `pmtiles convert` left both an orphan intermediate
    # and a truncated tileset at the published path.
    with tempfile.TemporaryDirectory(
        prefix="ras2cng-tippecanoe-",
        dir=str(temporary_directory) if temporary_directory is not None else None,
    ) as scratch:
        scratch_dir = Path(scratch)
        mbtiles_path = scratch_dir / f"{output.stem}.mbtiles"
        command = [
            _tippecanoe_command(),
            "--force",
            "--read-parallel",
            # Every feature at every zoom.  Tile weight is bounded by each
            # tileset's minimum zoom, never by dropping: --drop-densest-as-needed
            # thins a uniform mesh into visible stripes, and
            # --drop-fraction-as-needed crashes on mixed dense layers.
            "--no-tile-size-limit",
            "--no-feature-limit",
            # Adjacent RAS mesh cells share edges.  Simplified independently,
            # those edges diverge and open visible slivers between cells at low
            # zoom.
            "--no-simplification-of-shared-nodes",
            # Tippecanoe's default drop rate (2.5) thins point layers below the
            # maximum zoom whatever the limits above say: Davis lost 2,243 of
            # its pipe-node points over z0-z16 (1 of 133 left at z0).
            "--drop-rate=1",
            f"--minimum-zoom={min_zoom}",
            f"--maximum-zoom={max_zoom}",
            "--output",
            str(mbtiles_path),
            "--temporary-directory",
            str(scratch_dir),
        ]
        for source_layer, source_path in layers:
            command.extend(["-L", f"{source_layer}:{source_path}"])

        completed = subprocess.run(command, check=True, capture_output=True, text=True)
        _log_tippecanoe_output(completed.stderr)
        with atomic_output(output) as staged:
            subprocess.run(
                [_pmtiles_command(), "convert", str(mbtiles_path), str(staged)],
                check=True,
                capture_output=True,
                text=True,
            )


def _gdalinfo(path: Path) -> dict[str, Any]:
    """Read GDAL JSON metadata, calculating band statistics when needed.

    With the terrio raster backend the same statistics come from
    ``terrio.info(stats=True)`` (identical min/max/mean/stddev to gdalinfo on
    HEC-RAS terrain), so no GDAL CLI is needed.
    """

    if raster_tiles.resolve_backend() == raster_tiles.TERRIO:
        return raster_tiles.raster_info(Path(path))
    completed = subprocess.run(
        [_gdalinfo_command(), "-json", "-stats", str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    try:
        return json.loads(completed.stdout)
    except json.JSONDecodeError as error:
        raise RuntimeError(f"GDAL did not return JSON metadata for {path}") from error


def _raster_stats(info: Mapping[str, Any]) -> dict[str, float]:
    """Return finite first-band statistics from ``gdalinfo -json -stats``."""

    bands = info.get("bands") or []
    if not bands:
        raise ValueError("Numeric COG has no raster bands.")
    band = bands[0]
    values: dict[str, float] = {}
    for output_key, keys in {
        "minimum": ("minimum", "computedMin"),
        "maximum": ("maximum", "computedMax"),
        "mean": ("mean", "computedMean"),
        "stddev": ("stdDev", "computedStdDev"),
    }.items():
        value = next((band.get(key) for key in keys if band.get(key) is not None), None)
        if value is not None:
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                continue
            if numeric == numeric and numeric not in (float("inf"), float("-inf")):
                values[output_key] = numeric
    if "minimum" not in values or "maximum" not in values:
        raise ValueError("Numeric COG does not have finite minimum and maximum statistics.")
    if values["maximum"] < values["minimum"]:
        raise ValueError("Numeric COG maximum is less than its minimum.")
    return values


def _expanded_raster_domain(minimum: float, maximum: float) -> tuple[float, float]:
    """Return a GDAL-color-relief-safe domain while preserving constant stats."""

    if maximum > minimum:
        return minimum, maximum
    epsilon = max(abs(minimum) * 1e-9, 1e-9)
    return minimum - epsilon, maximum + epsilon


def _native_raster_zoom_from_resolution(resolution: float) -> int:
    """Calculate a no-upsample Web Mercator zoom from a native cell size."""

    import math

    if resolution <= 0:
        raise ValueError("Terrain cell resolution must be positive.")
    return max(0, int(math.floor(math.log2(_WEB_MERCATOR_INITIAL_RESOLUTION / resolution))))


def _web_mercator_raster_resolution(cog_path: Path) -> float:
    """Return the source grid's approximate pixel size after EPSG:3857 reprojection."""

    import rasterio
    from rasterio.warp import calculate_default_transform

    with rasterio.open(cog_path) as source:
        if source.crs is None:
            raise ValueError(f"Numeric COG has no CRS: {cog_path}")
        transform, _, _ = calculate_default_transform(
            source.crs,
            "EPSG:3857",
            source.width,
            source.height,
            *source.bounds,
        )
    return max(abs(float(transform.a)), abs(float(transform.e)))


def _web_mercator_bounds(cog_path: Path) -> tuple[float, float, float, float]:
    """Return the source raster's extent in EPSG:3857."""

    import rasterio
    from rasterio.warp import transform_bounds

    with rasterio.open(cog_path) as source:
        if source.crs is None:
            raise ValueError(f"Numeric COG has no CRS: {cog_path}")
        west, south, east, north = transform_bounds(
            source.crs, "EPSG:3857", *source.bounds, densify_pts=21
        )
    return float(west), float(south), float(east), float(north)


def _terrain_color_ramp(stats: Mapping[str, float], path: Path) -> None:
    """Write a stretched RAS terrain palette with transparent no-data cells."""

    minimum, maximum = _expanded_raster_domain(
        float(stats["minimum"]),
        float(stats["maximum"]),
    )
    source_minimum = _RAS_TERRAIN_COLORS[0][0]
    source_maximum = _RAS_TERRAIN_COLORS[-1][0]
    span = source_maximum - source_minimum
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for elevation, red, green, blue, alpha in _RAS_TERRAIN_COLORS:
        fraction = (elevation - source_minimum) / span
        value = minimum + (maximum - minimum) * fraction
        lines.append(f"{value:.9f} {red} {green} {blue} {alpha}")
    # HEC-RAS terrains conventionally use -9999 outside the valid terrain
    # footprint. Without this palette entry, gdaldem assigns those cells the
    # first terrain color instead of preserving the raster's no-data mask.
    #
    # The RGB carried at alpha 0 matters: gdaladdo averages each band
    # independently and does not premultiply by alpha, so a (0,0,0,0) nodata
    # pixel mixes pure black into every overview tile that straddles the
    # terrain edge -- a dark fringe that widens as you zoom out.  Carrying the
    # adjacent ramp colour instead keeps the mix neutral.
    edge_red, edge_green, edge_blue = _RAS_TERRAIN_COLORS[0][1:4]
    lines.append(f"nv {edge_red} {edge_green} {edge_blue} 0")
    path.write_text("\n".join(lines) + "\n", encoding="ascii")


def _result_color_ramp(
    stats: Mapping[str, float],
    map_type: str,
    path: Path,
) -> tuple[str, list[str]]:
    """Write a transparent-nodata result ramp and return its preset/colors."""

    normalized = _slug(map_type).replace("-", "_")
    aliases = {
        "wse": "water_surface_elevation",
        "water_surface": "water_surface_elevation",
        "water_surface_elevation": "water_surface_elevation",
        "inundation_boundary": "inundation",
        "floodplain_boundary": "inundation",
        "max_depth": "depth",
        "maximum_depth": "depth",
        "max_velocity": "velocity",
        "maximum_velocity": "velocity",
        "froude_number": "froude",
        "depth_x_velocity": "depth_velocity",
        "depth_x_velocity_squared": "depth_velocity",
        "percent_time_inundated": "percent_inundated",
        "compare_wse": "difference",
        "compare_depth": "difference",
        "compare_velocity": "difference",
        "terrain_mod_delta": "difference",
        "depth_velocity": "depth_velocity",
        "depth_velocity_squared": "depth_velocity",
        "hazard_class": "hazard_class",
        "inundation_threshold": "threshold",
    }
    palette_key = aliases.get(normalized, normalized)
    palette = _RESULT_COLOR_RAMPS.get(palette_key, _RESULT_COLOR_RAMPS["depth"])
    minimum, maximum = _expanded_raster_domain(
        float(stats["minimum"]),
        float(stats["maximum"]),
    )
    span = maximum - minimum
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = []
    for index, (red, green, blue, alpha) in enumerate(palette):
        fraction = index / max(1, len(palette) - 1)
        lines.append(f"{minimum + span * fraction:.9f} {red} {green} {blue} {alpha}")
    # Alpha-0 nodata carries the low ramp colour rather than black: gdaladdo
    # averages RGB without premultiplying by alpha, so black here paints a dark
    # fringe along every flood boundary at every overview level.
    edge_red, edge_green, edge_blue = palette[0][:3]
    lines.append(f"nv {edge_red} {edge_green} {edge_blue} 0")
    path.write_text("\n".join(lines) + "\n", encoding="ascii")
    preset = {
        "froude": "rascommander.froude",
        "shear_stress": "rascommander.shear-stress",
        "arrival_time": "rascommander.arrival-time",
        "duration": "rascommander.duration",
        "percent_inundated": "rascommander.percent-inundated",
        "difference": "rascommander.difference",
        "depth_velocity": "rascommander.depth-velocity",
        "hazard_class": "rascommander.hazard-aidr-2017",
        "threshold": "rascommander.threshold",
    }.get(palette_key, f"rasmapper.{palette_key.replace('_', '-')}")
    return (
        preset,
        [f"#{red:02x}{green:02x}{blue:02x}" for red, green, blue, _ in palette],
    )


def _relative_href(path: Path, base_dir: Path) -> str:
    """Return a browser-safe relative href from a viewer directory."""

    return Path(os.path.relpath(path.resolve(), base_dir.resolve())).as_posix()


def _raster_source_metadata(path: Path) -> dict[str, Any]:
    """Read CRS, native bounds, WGS84 bounds, dtype, and nodata from a COG."""

    import rasterio
    from rasterio.warp import transform_bounds

    with rasterio.open(path) as source:
        if source.crs is None:
            raise ValueError(f"Numeric raster has no CRS and cannot be published: {path}")
        # RASMapper GeoTIFF WKT frequently omits the projected CRS authority.
        # The browser needs an explicit Proj4 definition regardless, because
        # proj4js bundles no EPSG data -- so `sourceProj4`, taken verbatim from
        # the source, is the authoritative field and `sourceCrs` is advisory.
        #
        # Matching the authority at a permissive confidence is not a substitute:
        # a Texas Centric Albers definition in US survey feet has no exact EPSG
        # match, and the nearest code (3083) is the metre variant, which
        # displaces the raster by roughly 25,000 km.  `describe_crs` returns a
        # code only when the linear unit and ellipsoid round-trip.
        described = describe_crs(source.crs)
        wgs84_bounds = transform_bounds(
            source.crs,
            "EPSG:4326",
            *source.bounds,
            densify_pts=21,
        )
        # A wrong CRS shows up here first, as out-of-range or degenerate lon/lat.
        assert_plausible_wgs84_bounds(wgs84_bounds, path)
        nodata = source.nodata
        if nodata is not None and not math.isfinite(float(nodata)):
            nodata = None
        return {
            "sourceCrs": described["crs"],
            "sourceCrsAuthority": described["authority"],
            "sourceProj4": described["proj4"],
            "sourceWkt": described["wkt"],
            "sourceBounds": [float(value) for value in source.bounds],
            "bounds": [float(value) for value in wgs84_bounds],
            "dtype": str(source.dtypes[0]),
            "nodata": None if nodata is None else float(nodata),
        }


def _require_gdal_raster_tools() -> None:
    for executable in (
        _gdalinfo_command(),
        _gdaldem_command(),
        _gdalwarp_command(),
        _gdal_translate_command(),
        _gdaladdo_command(),
        _pmtiles_command(),
    ):
        _require_cli(executable)


def _raster_backend_for(cog_path: Path) -> str:
    """Pick the raster tiler for one raster; see :mod:`ras2cng.raster_tiles`.

    ``auto`` uses terrio when installed and the raster fits its in-memory
    budget, otherwise the GDAL CLI chain (whose executables must then exist).
    A terrio that streams the relief, warp and pyramid has no budget, so it
    takes every raster.
    """

    backend = raster_tiles.resolve_backend()
    if backend == raster_tiles.TERRIO:
        try:
            raster_tiles.check_fits(cog_path)
        except raster_tiles.TerrioTooLarge as exc:
            if raster_tiles.requested_backend() == raster_tiles.TERRIO:
                raise
            LOGGER.warning("%s; using the GDAL raster tiler", exc)
            backend = raster_tiles.GDAL
    if backend == raster_tiles.GDAL:
        _require_gdal_raster_tools()
    return backend


def _render_raster_pmtiles(
    cog_path: Path,
    output: Path,
    *,
    ramp_writer,
    max_zoom: int | None,
    scratch_dir: Path | None,
    prefix: str,
    kind: str = "result",
    hillshade: bool = False,
    backend: str | None = None,
    accelerator: str | None = None,
    provenance: dict[str, Any] | None = None,
) -> int:
    """Render a numeric COG to transparent PNG PMTiles.

    terrio (default when installed) or the GDAL CLI chain; see
    :mod:`ras2cng.raster_tiles`. ``kind`` is ``"terrain"`` or ``"result"``
    and selects the overview resampling. ``hillshade`` bakes a terrio
    hillshade into the colours and is ignored, with a warning, by GDAL.
    """

    native_resolution = _web_mercator_raster_resolution(cog_path)
    native_max_zoom = _native_raster_zoom_from_resolution(native_resolution)
    selected_max_zoom = (
        native_max_zoom
        if max_zoom is None
        else min(int(max_zoom), native_max_zoom)
    )
    if selected_max_zoom < 0:
        raise ValueError("max_zoom must be zero or greater")
    display_resolution = _WEB_MERCATOR_INITIAL_RESOLUTION / (2**selected_max_zoom)
    backend = backend or _raster_backend_for(cog_path)

    if backend == raster_tiles.TERRIO:
        with tempfile.TemporaryDirectory(
            prefix=f"ras2cng-{prefix}-",
            dir=str(scratch_dir) if scratch_dir is not None else None,
        ) as temporary:
            ramp = Path(temporary) / "ramp.txt"
            ramp_writer(ramp)
            raster_tiles.render_pmtiles(
                cog_path,
                output,
                ramp_path=ramp,
                max_zoom=selected_max_zoom,
                kind=kind,
                hillshade=hillshade,
                name=prefix,
                scratch_dir=Path(temporary),
                accelerator=accelerator,
                provenance=provenance,
            )
        return selected_max_zoom

    from ras2cng.accelerator import (
        AcceleratorUnavailableError,
        resolve_accelerator,
        select_accelerator,
    )

    resolved_accel = resolve_accelerator(accelerator)
    if resolved_accel == "gpu_strict":
        raise AcceleratorUnavailableError(
            "GDAL raster PMTiles backend has no GPU support; "
            "use RAS2CNG_RASTER_TILER=terrio with a GPU-capable terrio build."
        )
    if provenance is not None:
        selection = select_accelerator(
            "cpu" if resolved_accel == "cpu" else resolved_accel,
            target="terrio",
        )
        viewer_accel = selection.to_viewer_dict()
        viewer_accel["active"] = "cpu"
        provenance.update(
            path="gdal",
            overview_resampling="AVERAGE",
            accelerator=viewer_accel,
        )

    if hillshade:
        LOGGER.warning(
            "Hillshade needs the terrio raster tiler; %s is rendered without it", cog_path
        )

    with tempfile.TemporaryDirectory(
        prefix=f"ras2cng-{prefix}-",
        dir=str(scratch_dir) if scratch_dir is not None else None,
    ) as temporary:
        work_dir = Path(temporary)
        ramp = work_dir / "ramp.txt"
        colorized = work_dir / "colorized.tif"
        web_mercator = work_dir / "display-3857.tif"
        mbtiles = work_dir / "display.mbtiles"
        ramp_writer(ramp)
        subprocess.run(
            [_gdaldem_command(), "color-relief", str(cog_path), str(ramp), str(colorized), "-alpha"],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [
                _gdalwarp_command(),
                "-t_srs", "EPSG:3857",
                "-r", "bilinear",
                "-srcalpha",
                "-dstalpha",
                "-multi",
                "-wo", f"NUM_THREADS={_gdal_thread_count()}",
                "-wm", "512",
                "-tr", str(display_resolution), str(display_resolution),
                "-tap",
                str(colorized),
                str(web_mercator),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [
                _gdal_translate_command(),
                "-of", "MBTiles",
                "-co", "TILE_FORMAT=PNG",
                "-co", "ZOOM_LEVEL_STRATEGY=LOWER",
                str(web_mercator),
                str(mbtiles),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        # Pyramid depth follows the raster, rather than a fixed 2..128 ladder
        # that over-builds a small raster and stops short on a large one.
        # MBTiles tiles are 256 px, so that is the size the top level must fit.
        west, south, east, north = _web_mercator_bounds(cog_path)
        addo_factors = overview_factors(
            max(1, math.ceil((east - west) / display_resolution)),
            max(1, math.ceil((north - south) / display_resolution)),
            blocksize=256,
        )
        if addo_factors:
            subprocess.run(
                [_gdaladdo_command(), "-r", "average", str(mbtiles)]
                + [str(factor) for factor in addo_factors],
                check=True,
                capture_output=True,
                text=True,
            )
        # Never delete the published tileset before its replacement exists: a
        # crash, a full disk, or a missing `pmtiles` binary between the two used
        # to leave the release with no tileset at all.
        with atomic_output(output) as staged:
            subprocess.run(
                [_pmtiles_command(), "convert", str(mbtiles), str(staged)],
                check=True,
                capture_output=True,
                text=True,
            )
    return selected_max_zoom


def _viewer_archive_metadata(viewer_dir: Path) -> dict[str, Any] | None:
    """Load the sibling archive context used by incremental viewer imports."""

    archive_manifest = Path(viewer_dir).parent / "archive" / "manifest.json"
    if not archive_manifest.is_file():
        return None
    value = json.loads(archive_manifest.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError(f"Archive manifest must contain an object: {archive_manifest}")
    return value


def package_maplibre_terrain(
    cog_path: Path,
    viewer_dir: Path,
    *,
    name: str = "Terrain",
    layer_id: str | None = None,
    source_cog: str | None = None,
    units: str = "ft",
    visible: bool = True,
    max_zoom: int | None = None,
    scratch_dir: Path | None = None,
    overwrite: bool = False,
    hillshade: bool = True,
    accelerator: str | None = None,
) -> TerrainPackageSummary:
    """Add a RAS-styled, queryable terrain PMTiles layer to a viewer bundle.

    The source COG remains the numerical source for identify queries. The
    PMTiles overlay is a colorized Web Mercator representation used only for
    display. Its highest zoom is capped at source cell resolution so no
    terrain detail is invented in the browser.

    ``hillshade`` (default on) multiplies a terrio multidirectional
    hillshade into the display colours, as RAS Mapper shades terrain. It
    needs the terrio raster tiler; with GDAL the terrain is drawn unshaded.
    Identify values still come from the unshaded source COG.
    """

    cog_path = Path(cog_path)
    viewer_dir = Path(viewer_dir)
    manifest_path = viewer_dir / "manifest.json"
    if not cog_path.is_file():
        raise FileNotFoundError(f"Terrain COG does not exist: {cog_path}")
    if not manifest_path.is_file():
        raise FileNotFoundError(f"MapLibre viewer manifest does not exist: {manifest_path}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    tilesets = manifest.setdefault("tilesets", [])
    terrain_id = _slug(layer_id or "terrain")
    if not terrain_id:
        raise ValueError("Terrain layer ID must contain at least one letter or number.")
    existing = next((item for item in tilesets if item.get("id") == terrain_id), None)
    if existing and not overwrite:
        raise FileExistsError(
            f"Viewer already has terrain tileset {terrain_id!r}; "
            "pass overwrite=True to replace it."
        )

    backend = _raster_backend_for(cog_path)

    if scratch_dir is not None:
        scratch_dir = Path(scratch_dir).resolve()
        scratch_dir.mkdir(parents=True, exist_ok=True)
        if not scratch_dir.is_dir():
            raise ValueError(f"Terrain scratch directory is not a directory: {scratch_dir}")

    stats = _raster_stats(_gdalinfo(cog_path))
    raster_metadata = _raster_source_metadata(cog_path)
    tiles_dir = viewer_dir / "tiles"
    tiles_dir.mkdir(parents=True, exist_ok=True)
    output = tiles_dir / f"{terrain_id}.pmtiles"
    if output.exists() and not overwrite:
        raise FileExistsError(f"Terrain PMTiles already exists: {output}")
    source_href = source_cog or _relative_href(cog_path, viewer_dir)

    render_provenance: dict[str, Any] = {}
    selected_max_zoom = _render_raster_pmtiles(
        cog_path,
        output,
        ramp_writer=lambda path: _terrain_color_ramp(stats, path),
        max_zoom=max_zoom,
        scratch_dir=scratch_dir,
        prefix=terrain_id,
        kind="terrain",
        hillshade=hillshade,
        backend=backend,
        accelerator=accelerator,
        provenance=render_provenance,
    )

    terrain_tileset = {
        "id": terrain_id,
        "name": name,
        "type": "raster",
        "href": f"tiles/{terrain_id}.pmtiles",
        "sourceCog": source_href,
        "bytes": output.stat().st_size,
        "tileSize": 256,
        "groupId": "ras-terrains",
        "visible": visible,
        "opacity": 1.0,
        "maxzoom": selected_max_zoom,
        "rasterStats": stats,
        "ramp": "stretched",
        "hillshade": bool(hillshade and backend == raster_tiles.TERRIO),
        "rasterTiler": backend,
        **({"rasterTilerPath": render_provenance["path"]} if render_provenance.get("path") else {}),
        **({"accelerator": render_provenance["accelerator"]} if render_provenance.get("accelerator") else {}),
        "domainPolicy": "fixed",
        "sourceKind": "terrain",
        "legend": {
            "type": "continuous",
            "mode": "stretched",
            "preset": "rasmapper.terrain",
            "domainPolicy": "fixed",
            "colors": [
                f"#{red:02x}{green:02x}{blue:02x}"
                for _, red, green, blue, _ in _RAS_TERRAIN_COLORS
            ],
        },
        "queryable": True,
        "units": units,
        "storedMap": {
            "mapType": "terrain",
            "source": "HEC-RAS terrain GeoTIFF",
            "cogBytes": cog_path.stat().st_size,
        },
        **raster_metadata,
    }
    if existing:
        tilesets[tilesets.index(existing)] = terrain_tileset
    else:
        tilesets.append(terrain_tileset)
    groups = manifest.setdefault("groups", [])
    if not any(group.get("id") == "ras-terrains" for group in groups):
        groups.append({"id": "ras-terrains", "name": "Terrain", "visible": True})
    apply_manifest_v2(manifest, archive=_viewer_archive_metadata(viewer_dir))
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return TerrainPackageSummary(
        manifest_path=manifest_path,
        pmtiles_path=output,
        source_cog=cog_path,
        raster_stats=stats,
        max_zoom=selected_max_zoom,
    )


def package_maplibre_stored_map(
    cog_path: Path,
    viewer_dir: Path,
    *,
    plan: str,
    map_type: str,
    name: str | None = None,
    profile: str | None = None,
    geometry: str | None = None,
    layer_id: str | None = None,
    source_cog: str | None = None,
    units: str = "ft",
    visible: bool = False,
    domain_policy: str = "fixed",
    max_zoom: int | None = None,
    scratch_dir: Path | None = None,
    overwrite: bool = False,
    accelerator: str | None = None,
) -> RasterPackageSummary:
    """Publish one RASMapper Stored Map as display PMTiles plus numeric COG.

    The numeric COG remains authoritative for Identify and future view-local
    styling. The PMTiles derivative is a fast default visualization and is
    explicitly recorded as RASMapper/RasProcess interpolation, not raw HDF
    computation-element data.
    """

    provenance: dict[str, Any] = {
        "mapType": map_type,
        "source": "RASMapper/RasProcess Stored Map",
        "interpolationAuthority": "RASMapper/RasProcess",
    }
    return _package_maplibre_numeric_raster(
        cog_path,
        viewer_dir,
        plan=plan,
        map_type=map_type,
        name=name,
        profile=profile,
        geometry=geometry,
        layer_id=layer_id,
        source_cog=source_cog,
        units=units,
        visible=visible,
        domain_policy=domain_policy,
        max_zoom=max_zoom,
        scratch_dir=scratch_dir,
        overwrite=overwrite,
        accelerator=accelerator,
        source_kind="stored-map",
        provenance=provenance,
        result_kind="rasmapper_stored_map",
        legend_type="continuous",
        legend_mode="stretched",
    )


def package_maplibre_stored_vector(
    vector_path: Path,
    viewer_dir: Path,
    *,
    plan: str,
    map_type: str,
    name: str | None = None,
    profile: str | None = None,
    geometry: str | None = None,
    layer_id: str | None = None,
    crs: str | None = None,
    visible: bool = False,
    min_zoom: int = 0,
    max_zoom: int = 17,
    scratch_dir: Path | None = None,
    overwrite: bool = False,
) -> VectorResultPackageSummary:
    """Publish a RASMapper vector Stored Map as queryable PMTiles."""

    vector_path = Path(vector_path)
    viewer_dir = Path(viewer_dir)
    manifest_path = viewer_dir / "manifest.json"
    if not vector_path.is_file():
        raise FileNotFoundError(f"Stored Map vector does not exist: {vector_path}")
    if not manifest_path.is_file():
        raise FileNotFoundError(f"MapLibre viewer manifest does not exist: {manifest_path}")

    plan_id = _slug(plan)
    if plan_id.isdigit():
        plan_id = f"p{plan_id.zfill(2)}"
    elif plan_id.startswith("p") and plan_id[1:].isdigit():
        plan_id = f"p{plan_id[1:].zfill(2)}"
    if not plan_id:
        raise ValueError("A plan identifier is required for every Stored Map vector")
    map_slug = _slug(map_type)
    profile_slug = _slug(profile or "")
    layer_id = layer_id or "-".join(
        value for value in (plan_id, map_slug, profile_slug) if value
    )
    if not layer_id:
        raise ValueError("Could not derive a Stored Map vector layer identifier")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    tilesets = manifest.setdefault("tilesets", [])
    existing = next((item for item in tilesets if item.get("id") == layer_id), None)
    if existing and not overwrite:
        raise FileExistsError(
            f"Viewer already has vector layer {layer_id}; pass overwrite=True to replace it."
        )

    arrow = _arrow_delivery(_require_vector_tiler())
    if vector_path.suffix.lower() in {".parquet", ".geoparquet"}:
        frame = gpd.read_parquet(vector_path)
    else:
        frame = gpd.read_file(vector_path)
    stored_simplification: dict[str, Any] = {}
    frame = _to_wgs84(
        frame,
        vector_path,
        crs,
        simplify_kind=map_slug.replace("-", "_"),
        simplification=stored_simplification,
    )
    if frame.empty:
        raise ValueError(f"Stored Map vector has no publishable features: {vector_path}")

    scratch_parent = Path(scratch_dir).resolve() if scratch_dir else None
    if scratch_parent:
        scratch_parent.mkdir(parents=True, exist_ok=True)
    output = viewer_dir / "tiles" / f"{layer_id}.pmtiles"
    if output.exists() and not overwrite:
        raise FileExistsError(f"Vector PMTiles already exists: {output}")
    with tempfile.TemporaryDirectory(
        prefix=f"ras2cng-{layer_id}-",
        dir=str(scratch_parent) if scratch_parent else None,
    ) as temporary:
        work_dir = Path(temporary)
        delivery, feature_count, geometry_types, bounds = _write_delivery_source(
            frame, work_dir / f"{layer_id}.ndgeojson", arrow, kind=map_slug.replace("-", "_")
        )
        _run_vector_tiler(
            output,
            [(layer_id, delivery)],
            min_zoom,
            max_zoom,
            work_dir / "tippecanoe",
        )

    provenance: dict[str, Any] = {
        "source": "RASMapper/RasProcess Stored Map",
        "interpolationAuthority": "RASMapper/RasProcess",
        "mapType": map_type,
        "plan": plan_id,
        "sourceVector": vector_path.name,
    }
    if profile:
        provenance["profile"] = profile
    if geometry:
        provenance["geometry"] = geometry
    layer = {
        "id": layer_id,
        "name": name or " ".join(value for value in (map_type, profile) if value),
        "sourceLayer": layer_id,
        "groupId": f"ras-results-{plan_id}",
        "geometryId": geometry,
        "visible": visible,
        "kind": map_slug.replace("-", "_"),
        "sourceKind": "stored-map",
        "style": {
            "fill": "#2563eb",
            "fillOpacity": 0.12,
            "line": "#1d4ed8",
            "lineWidth": 1.6,
        },
        "featureCount": feature_count,
        "geometryTypes": geometry_types,
        "bounds": list(bounds),
        "sort": 90,
        "queryable": True,
        "provenance": provenance,
    }
    if isinstance(delivery, vector_tiles.ArrowLayer) and delivery.polygon_simplify is not None:
        stored_simplification["tilePolygonSimplifyPx"] = delivery.polygon_simplify
    if isinstance(delivery, vector_tiles.ArrowLayer) and delivery.line_simplify is not None:
        stored_simplification["tileLinePixels"] = delivery.line_simplify
    if stored_simplification:
        layer["simplification"] = stored_simplification
    tileset = {
        "id": layer_id,
        "type": "vector",
        "href": f"tiles/{layer_id}.pmtiles",
        "bytes": output.stat().st_size,
        "layers": [layer],
        "groupId": f"ras-results-{plan_id}",
        "resultKind": "stored_map",
    }
    if existing:
        tilesets[tilesets.index(existing)] = tileset
    else:
        tilesets.append(tileset)
    groups = manifest.setdefault("groups", [])
    group_id = f"ras-results-{plan_id}"
    if not any(group.get("id") == group_id for group in groups):
        groups.append(
            {
                "id": group_id,
                "name": f"Plan {plan_id}",
                "visible": False,
                "resultKind": "stored_map",
            }
        )
    apply_manifest_v2(manifest, archive=_viewer_archive_metadata(viewer_dir))
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return VectorResultPackageSummary(
        manifest_path=manifest_path,
        pmtiles_path=output,
        source_vector=vector_path,
        feature_count=feature_count,
        layer_id=layer_id,
    )


def package_maplibre_calculated_map(
    cog_path: Path,
    viewer_dir: Path,
    *,
    plan: str,
    recipe_id: str,
    name: str | None = None,
    profile: str | None = None,
    geometry: str | None = None,
    layer_id: str | None = None,
    source_cog: str | None = None,
    units: str | None = None,
    provenance_path: Path | None = None,
    visible: bool = False,
    domain_policy: str = "fixed",
    max_zoom: int | None = None,
    scratch_dir: Path | None = None,
    overwrite: bool = False,
    accelerator: str | None = None,
) -> RasterPackageSummary:
    """Publish a controlled recipe output under a plan's Calculated Layers."""

    from ras2cng.raster_recipes import get_raster_recipe

    cog_path = Path(cog_path)
    recipe = get_raster_recipe(recipe_id)
    provenance_path = Path(provenance_path) if provenance_path else cog_path.with_suffix(".provenance.json")
    recipe_run: dict[str, Any] = {}
    if provenance_path.is_file():
        recipe_run = json.loads(provenance_path.read_text(encoding="utf-8"))
        recorded_id = (recipe_run.get("recipe") or {}).get("recipe_id")
        if recorded_id and recorded_id != recipe_id:
            raise ValueError(
                f"Calculated raster provenance records recipe {recorded_id!r}, not {recipe_id!r}"
            )
    profile = profile or recipe_run.get("profile")
    units = units or (recipe_run.get("output") or {}).get("units")
    if not units:
        raise ValueError("Calculated raster units are required or must exist in its provenance sidecar")
    if recipe.categorical and domain_policy != "fixed":
        raise ValueError("Categorical calculated rasters require domain_policy='fixed'")
    provenance: dict[str, Any] = {
        "mapType": recipe.recipe_id,
        "recipeId": recipe.recipe_id,
        "recipeVersion": recipe.version,
        "source": "ras2cng controlled raster recipe",
        "arithmeticAuthority": "ras2cng",
        "interpolationAuthority": "RASMapper/RasProcess source rasters",
        "parameters": recipe_run.get("parameters", dict(recipe.parameter_defaults)),
        "inputs": recipe_run.get("inputs", {}),
    }
    return _package_maplibre_numeric_raster(
        cog_path,
        viewer_dir,
        plan=plan,
        map_type=recipe.recipe_id,
        name=name or recipe.name,
        profile=profile,
        geometry=geometry,
        layer_id=layer_id,
        source_cog=source_cog,
        units=units,
        visible=visible,
        domain_policy=domain_policy,
        max_zoom=max_zoom,
        scratch_dir=scratch_dir,
        overwrite=overwrite,
        accelerator=accelerator,
        source_kind="calculated",
        provenance=provenance,
        result_kind="calculated_raster",
        legend_type="categorical" if recipe.categorical else "continuous",
        legend_mode="discrete" if recipe.categorical else "stretched",
    )


def _package_maplibre_numeric_raster(
    cog_path: Path,
    viewer_dir: Path,
    *,
    plan: str,
    map_type: str,
    name: str | None,
    profile: str | None,
    geometry: str | None,
    layer_id: str | None,
    source_cog: str | None,
    units: str,
    visible: bool,
    domain_policy: str,
    max_zoom: int | None,
    scratch_dir: Path | None,
    overwrite: bool,
    accelerator: str | None = None,
    source_kind: str,
    provenance: Mapping[str, Any],
    result_kind: str,
    legend_type: str,
    legend_mode: str,
) -> RasterPackageSummary:
    """Shared numeric COG plus display PMTiles publication implementation."""

    cog_path = Path(cog_path)
    viewer_dir = Path(viewer_dir)
    manifest_path = viewer_dir / "manifest.json"
    if not cog_path.is_file():
        raise FileNotFoundError(f"Numeric COG does not exist: {cog_path}")
    if not manifest_path.is_file():
        raise FileNotFoundError(f"MapLibre viewer manifest does not exist: {manifest_path}")
    if domain_policy not in {"fixed", "current-view"}:
        raise ValueError("domain_policy must be 'fixed' or 'current-view'")

    plan_id = _slug(plan)
    if plan_id.isdigit():
        plan_id = f"p{plan_id.zfill(2)}"
    elif plan_id.startswith("p") and plan_id[1:].isdigit():
        plan_id = f"p{plan_id[1:].zfill(2)}"
    if not plan_id:
        raise ValueError("A plan identifier is required for every result raster")
    map_slug = _slug(map_type)
    profile_slug = _slug(profile or "")
    layer_id = layer_id or "-".join(
        value for value in (plan_id, map_slug, profile_slug) if value
    )
    if not layer_id:
        raise ValueError("Could not derive a result raster layer identifier")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    tilesets = manifest.setdefault("tilesets", [])
    existing = next((item for item in tilesets if item.get("id") == layer_id), None)
    if existing and not overwrite:
        raise FileExistsError(
            f"Viewer already has raster layer {layer_id}; pass overwrite=True to replace it."
        )

    backend = _raster_backend_for(cog_path)

    if scratch_dir is not None:
        scratch_dir = Path(scratch_dir).resolve()
        scratch_dir.mkdir(parents=True, exist_ok=True)
        if not scratch_dir.is_dir():
            raise ValueError(f"Raster scratch directory is not a directory: {scratch_dir}")

    source_info = _gdalinfo(cog_path)
    stats = _raster_stats(source_info)
    raster_metadata = _raster_source_metadata(cog_path)
    tiles_dir = viewer_dir / "tiles"
    tiles_dir.mkdir(parents=True, exist_ok=True)
    output = tiles_dir / f"{layer_id}.pmtiles"
    if output.exists() and not overwrite:
        raise FileExistsError(f"Raster PMTiles already exists: {output}")
    source_href = source_cog or _relative_href(cog_path, viewer_dir)
    legend: dict[str, Any] = {}

    def write_ramp(path: Path) -> None:
        preset, colors = _result_color_ramp(stats, map_type, path)
        legend["preset"] = preset
        legend["colors"] = colors

    render_provenance: dict[str, Any] = {}
    selected_max_zoom = _render_raster_pmtiles(
        cog_path,
        output,
        ramp_writer=write_ramp,
        max_zoom=max_zoom,
        scratch_dir=scratch_dir,
        prefix=layer_id,
        kind="result",
        backend=backend,
        accelerator=accelerator,
        provenance=render_provenance,
    )

    stored_map: dict[str, Any] = {
        **dict(provenance),
        "mapType": map_type,
        "plan": plan_id,
        "cogBytes": cog_path.stat().st_size,
    }
    if profile:
        stored_map["profile"] = profile
    if geometry:
        stored_map["geometry"] = geometry
    legend_record: dict[str, Any] = {
        "type": legend_type,
        "mode": legend_mode,
        "preset": legend["preset"],
        "domainPolicy": domain_policy,
        "colors": legend["colors"],
    }
    categories = _categorical_legend_entries(map_type)
    if categories:
        legend_record["categories"] = categories

    raster_tileset: dict[str, Any] = {
        "id": layer_id,
        "name": name or " ".join(value for value in (map_type, profile) if value),
        "type": "raster",
        "href": f"tiles/{layer_id}.pmtiles",
        "sourceCog": source_href,
        "bytes": output.stat().st_size,
        "tileSize": 256,
        "groupId": f"ras-results-{plan_id}",
        "visible": visible,
        "opacity": 0.82,
        "maxzoom": selected_max_zoom,
        "rasterStats": stats,
        "ramp": legend_mode,
        "rasterTiler": backend,
        **({"rasterTilerPath": render_provenance["path"]} if render_provenance.get("path") else {}),
        **({"accelerator": render_provenance["accelerator"]} if render_provenance.get("accelerator") else {}),
        "domainPolicy": domain_policy,
        "sourceKind": source_kind,
        "legend": legend_record,
        "queryable": True,
        "units": units,
        "storedMap": stored_map,
        **raster_metadata,
    }
    if existing:
        # The bounded raster service is attached after the first fixed-style
        # packaging pass. Preserve its allowlist identity when a publisher
        # subsequently enables current-view styling with --overwrite.
        for key in ("serviceAsset", "serviceRevision"):
            if existing.get(key):
                raster_tileset[key] = existing[key]
    if geometry:
        raster_tileset["geometryId"] = geometry
    if existing:
        tilesets[tilesets.index(existing)] = raster_tileset
    else:
        tilesets.append(raster_tileset)
    groups = manifest.setdefault("groups", [])
    group_id = f"ras-results-{plan_id}"
    if not any(group.get("id") == group_id for group in groups):
        groups.append(
            {
                "id": group_id,
                "name": f"Plan {plan_id}",
                "visible": False,
                "resultKind": result_kind,
            }
        )
    apply_manifest_v2(manifest, archive=_viewer_archive_metadata(viewer_dir))
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return RasterPackageSummary(
        manifest_path=manifest_path,
        pmtiles_path=output,
        source_cog=cog_path,
        raster_stats=stats,
        max_zoom=selected_max_zoom,
        layer_id=layer_id,
    )


def _extent_from_hdf(
    hdf_path: Path,
    fallback_crs: str | None = None,
    simplification: dict[str, Any] | None = None,
) -> gpd.GeoDataFrame:
    """Return the authoritative no-buffer footprint from ras-commander."""

    from ras_commander.hdf import HdfProject

    try:
        footprint, _ = HdfProject.get_project_extent(
            hdf_path,
            geometry_type="footprint",
            buffer_percent=0,
        )
    except TypeError as error:
        raise RuntimeError(
            "MapLibre packaging requires the ras-commander footprint API "
            "(HdfProject.get_project_extent(..., geometry_type='footprint')). "
            "Install ras-commander from current main before packaging."
        ) from error
    if footprint.empty:
        raise ValueError(f"No model footprint was returned for {hdf_path}")
    return _to_wgs84(
        footprint,
        hdf_path,
        fallback_crs,
        simplify_kind="model_extents",
        simplification=simplification,
    )


def _result_style(variable: str) -> dict[str, float | str]:
    lowered = variable.lower()
    for key, style in _RESULT_STYLES.items():
        if key in lowered:
            return style.copy()
    return {"fill": "#64748b", "fillOpacity": 0.42, "line": "#475569", "lineWidth": 0.35}


def _normalize_text_join_key(value: Any) -> str:
    if pd.isna(value):
        return ""
    return " ".join(str(value).split()).casefold()


def _reconcile_sa2d_structure_keys(
    geometry_values: pd.Series,
    result_values: pd.Series,
    *,
    result_path: Path,
) -> tuple[pd.Series, pd.Series]:
    """Match HDF ``<area> <connection>`` names to geometry connections."""

    geometry_keys = geometry_values.map(_normalize_text_join_key)
    available = {value for value in geometry_keys if value}
    resolved: list[Any] = []
    for raw_value in result_values:
        result_key = _normalize_text_join_key(raw_value)
        if result_key in available:
            resolved.append(result_key)
            continue
        candidates = [
            candidate
            for candidate in available
            if result_key.endswith(f" {candidate}")
        ]
        if not candidates:
            resolved.append(pd.NA)
            continue
        longest = max(map(len, candidates))
        best = [candidate for candidate in candidates if len(candidate) == longest]
        resolved.append(best[0] if len(best) == 1 else pd.NA)

    resolved_keys = pd.Series(resolved, index=result_values.index, dtype="string")
    if resolved_keys.dropna().duplicated().any():
        raise ValueError(
            f"Cannot join raw results from {result_path}: normalized SA/2D "
            "structure keys are not unique."
        )
    return geometry_keys.astype("string"), resolved_keys


def _index_join_keys(
    index_column: str, result_columns: Iterable[str], geometry_columns: Iterable[str]
) -> list[str]:
    """The columns a result joins to its geometry on.

    Cell and face IDs restart in every 2D flow area, so ``mesh_name`` is part of
    the key whenever both tables have it. Joined on the ID alone, Davis's 11-cell
    ``DS Channel`` and the first 11 cells of ``area2`` each took both meshes' values.
    """

    if index_column != "mesh_name" and "mesh_name" in set(result_columns) & set(geometry_columns):
        return ["mesh_name", index_column]
    return [index_column]


def _check_unmatched(
    result_path: Path,
    filters: Mapping[str, Any] | None,
    keys: Sequence[str],
    result_rows: int,
    geometry_rows: int,
    joined_rows: int,
) -> None:
    """Warn when a key-unique join leaves a result value or a feature unpaired."""

    if result_rows != joined_rows or geometry_rows != joined_rows:
        where = f"{result_path}" + (f" {dict(filters)}" if filters else "")
        warnings.warn(
            f"Raw result join on {list(keys)} for {where}: {result_rows - joined_rows} of "
            f"{result_rows} result rows have no feature and {geometry_rows - joined_rows} of "
            f"{geometry_rows} features have no result row; neither is in the tiles.",
            RuntimeWarning,
            stacklevel=3,
        )


def _join_raw_result(
    result_path: Path,
    geometry: gpd.GeoDataFrame,
    index_column: str = "",
    *,
    join_columns: Mapping[str, str] | None = None,
    filters: Mapping[str, Any] | None = None,
) -> gpd.GeoDataFrame:
    """Join raw HDF values to the feature geometry solely for vector delivery.

    A long summary table (reference lines and points) is first pivoted to one row
    per feature, so that a feature carries all of its values.
    """

    if filters:
        # A consolidated plan file holds every variable and its geometry.
        attributes = _read_result_table(result_path, filters).to_pandas()
    else:
        attributes = pd.read_parquet(result_path).drop(columns=["geometry"], errors="ignore")
    if index_column:
        if index_column not in attributes.columns or index_column not in geometry.columns:
            raise ValueError(
                f"Cannot join raw results from {result_path}: index '{index_column}' "
                "is not present in both the results and geometry tables."
            )
        keys = _index_join_keys(index_column, attributes.columns, geometry.columns)
        if attributes.duplicated(subset=keys).any() or geometry.duplicated(subset=keys).any():
            # A many-to-many merge would give a feature another element's values.
            raise ValueError(
                f"Cannot join raw results from {result_path}: keys {keys} are not unique "
                "in the results or the geometry, so values cannot be attributed to features."
            )
        joined = geometry.merge(attributes, on=keys, how="inner", suffixes=("", "_result"))
        _check_unmatched(result_path, filters, keys, len(attributes), len(geometry), len(joined))
    elif join_columns:
        geometry_columns = list(join_columns)
        result_columns = list(join_columns.values())
        missing_geometry = [column for column in geometry_columns if column not in geometry.columns]
        missing_result = [column for column in result_columns if column not in attributes.columns]
        if missing_geometry or missing_result:
            raise ValueError(
                f"Cannot join raw results from {result_path}: missing geometry columns "
                f"{missing_geometry} or result columns {missing_result}."
            )
        if {"Variable", "Statistic", "Value"}.issubset(attributes.columns):
            attributes = _pivot_long_summary(attributes, result_columns, result_path)
        if attributes.duplicated(subset=result_columns).any():
            raise ValueError(
                f"Cannot join raw results from {result_path}: composite result keys are not unique."
            )
        delivery_geometry = geometry.copy()
        delivery_attributes = attributes.copy()
        for geometry_column, result_column in join_columns.items():
            delivery_geometry[geometry_column] = delivery_geometry[geometry_column].astype("string").str.strip()
            delivery_attributes[result_column] = delivery_attributes[result_column].astype("string").str.strip()
        if join_columns == {"Connection": "structure_name"}:
            geometry_key, result_key = _reconcile_sa2d_structure_keys(
                delivery_geometry["Connection"],
                delivery_attributes["structure_name"],
                result_path=result_path,
            )
            delivery_geometry["__ras2cng_join_key"] = geometry_key
            delivery_attributes["__ras2cng_join_key"] = result_key
            joined = delivery_geometry.merge(
                delivery_attributes.dropna(subset=["__ras2cng_join_key"]),
                on="__ras2cng_join_key",
                how="inner",
                suffixes=("", "_result"),
            ).drop(columns=["__ras2cng_join_key"])
        else:
            joined = delivery_geometry.merge(
                delivery_attributes,
                left_on=geometry_columns,
                right_on=result_columns,
                how="inner",
                suffixes=("", "_result"),
            )
        joined = joined.drop(columns=result_columns, errors="ignore")
    else:
        raise ValueError(f"Cannot join raw results from {result_path}: no join key was declared.")
    return gpd.GeoDataFrame(joined, geometry="geometry", crs=geometry.crs)


def _pandas_metadata_is_plain(schema: pa.Schema) -> bool:
    """Whether converting this file to pandas restores nothing from ``pandas`` metadata.

    A stored index or an extension dtype (nullable integers, categoricals) changes
    what ``to_pandas`` returns, and so what the join delivers.
    """

    raw = (schema.metadata or {}).get(b"pandas")
    if not raw:
        return True
    metadata = json.loads(raw)
    if any(isinstance(column, str) for column in metadata.get("index_columns", [])):
        return False
    return all(
        str(column.get("numpy_type", "object")) == str(column.get("numpy_type", "object")).lower()
        and column.get("pandas_type") != "categorical"
        for column in metadata.get("columns", [])
    )


def _delivers_like_pandas(data_type: pa.DataType) -> bool:
    """Column types that reach the tiler the same through Arrow as through pandas."""

    return (
        pa.types.is_integer(data_type)
        or pa.types.is_floating(data_type)
        or pa.types.is_boolean(data_type)
        or pa.types.is_string(data_type)
        or pa.types.is_large_string(data_type)
        or pa.types.is_timestamp(data_type)
        or pa.types.is_null(data_type)
    )


def _column_positions(parquet: pq.ParquetFile) -> dict[str, int]:
    metadata = parquet.metadata
    if not metadata.num_row_groups:
        return {}
    first = metadata.row_group(0)
    return {first.column(index).path_in_schema: index for index in range(first.num_columns)}


def _integers_with_nulls(parquet: pq.ParquetFile, names: Iterable[str]) -> list[str]:
    """Integer columns holding a null anywhere in the file (row group statistics).

    pandas reads such a column as float64, so a consolidated plan file delivers
    a variable's integers as doubles whenever another variable's rows are null
    there. The tiles keep that, whichever rows this read actually takes.
    """

    schema = parquet.schema_arrow
    metadata = parquet.metadata
    positions = _column_positions(parquet)
    found: list[str] = []
    for name in names:
        if not pa.types.is_integer(schema.field(name).type):
            continue
        for group in range(metadata.num_row_groups):
            statistics = metadata.row_group(group).column(positions[name]).statistics
            if statistics is not None and statistics.has_null_count:
                nulls = statistics.null_count
            else:
                nulls = parquet.read_row_group(group, columns=[name]).column(0).null_count
            if nulls:
                found.append(name)
                break
    return found


def _integers_as_float(table: pa.Table, names: Iterable[str]) -> pa.Table:
    """Cast integer columns to float64, as ``to_pandas`` does when they hold nulls."""

    for name in names:
        index = table.schema.get_field_index(name)
        if index >= 0:
            column = pc.cast(table.column(index), pa.float64(), safe=False)
            table = table.set_column(index, pa.field(name, pa.float64()), column)
    return table


def _layer_row_groups(parquet: pq.ParquetFile, value: str) -> list[int]:
    """Row groups that can hold ``layer == value``, from their statistics."""

    metadata = parquet.metadata
    position = _column_positions(parquet).get("layer")
    groups: list[int] = []
    for group in range(metadata.num_row_groups):
        statistics = None if position is None else metadata.row_group(group).column(position).statistics
        if (
            statistics is None
            or not statistics.has_min_max
            or not isinstance(statistics.min, str)
            or statistics.min <= value <= statistics.max
        ):
            groups.append(group)
    return groups


def _all_null_columns(parquet: pq.ParquetFile, groups: Sequence[int]) -> set[str]:
    """Top-level columns with no value in these row groups, from their statistics."""

    metadata = parquet.metadata
    names = set(parquet.schema_arrow.names)
    found: set[str] = set()
    if not groups:
        return found
    for name, position in _column_positions(parquet).items():
        if name not in names:
            continue
        for group in groups:
            row_group = metadata.row_group(group)
            statistics = row_group.column(position).statistics
            if (
                statistics is None
                or not statistics.has_null_count
                or statistics.null_count != row_group.num_rows
            ):
                break
        else:
            found.add(name)
    return found


def _read_result_table(
    result_path: Path, filters: Mapping[str, Any] | None, *, skip: Iterable[str] = ()
) -> pa.Table:
    """The rows of one variable from a plan file, without its geometry.

    Equal to ``pd.read_parquet(path)`` filtered, in what the join can see: the
    filter is pushed down to row groups and the geometry is never decoded, but an
    integer column with a null anywhere in the file is still float64 (see
    :func:`_integers_with_nulls`).
    """

    parquet = pq.ParquetFile(result_path)
    schema_names = parquet.schema_arrow.names
    skipped = set(skip)
    names = [name for name in schema_names if name != "geometry" and name not in skipped]
    expressions = []
    for column, value in (filters or {}).items():
        if column not in schema_names:
            raise ValueError(f"Cannot filter raw results from {result_path}: '{column}' is absent.")
        expressions.append((column, "==", value.item() if isinstance(value, np.generic) else value))
    table = pq.read_table(result_path, columns=names, filters=expressions or None)
    if not _pandas_metadata_is_plain(parquet.schema_arrow):
        return table
    return _integers_as_float(table, _integers_with_nulls(parquet, names))


def _without_null_columns(
    path: Path, names: Sequence[str], schema: pa.Schema, filters: Sequence[tuple[str, str, Any]] | None
) -> list[str] | None:
    """``names`` without columns that are all null in these rows but could differ through pandas.

    Statistics cannot tell a null list from an empty one, so such a column is
    read. None if one of them has a value: this file needs the pandas path.
    """

    plain = [name for name in names if _delivers_like_pandas(schema.field(name).type)]
    others = [name for name in names if name not in plain]
    if others:
        table = pq.read_table(path, columns=others, filters=filters)
        if any(column.null_count != table.num_rows for column in table.columns):
            return None
    return plain


@dataclass(frozen=True)
class _DenseGeometry:
    """A mesh layer's WGS84 delivery form on disk, shared by the results joined to it.

    Result layers are one feature per element, so holding this layer as a
    GeoDataFrame (shapely objects for every element, the whole run) and copying
    its WKB into a spill per variable is most of what a viewer with results
    costs. ``geometry_path`` holds the WKB and ``attributes_path`` the delivered
    properties, in the same rows; ``columns`` are the column names of the frame
    the layer would read as, which decide the join's name suffixes.
    """

    source: Path
    filter_value: str
    kind: str
    fallback_crs: str | None
    geometry_path: Path
    attributes_path: Path
    columns: tuple[str, ...]
    count: int
    geometry_types: tuple[str, ...]
    bounds: tuple[float, float, float, float]

    def frame(self) -> gpd.GeoDataFrame:
        """The layer as a GeoDataFrame, for joins that need the pandas path."""

        return _to_wgs84(_read_layer(self.source, self.filter_value), self.source, self.fallback_crs)

    def attributes(self) -> pa.Table:
        return _read_ipc(self.attributes_path)

    def table(self) -> pa.Table:
        return _with_geometry(self.attributes(), _read_ipc(self.geometry_path).column(0))

    def layer(self) -> vector_tiles.ArrowLayer:
        return vector_tiles.ArrowLayer(
            load=self.table, crs=vector_tiles.WGS84, kind=self.kind,
            line_simplify=_joined_line_pixels(self.kind, self.geometry_types),
        )


def _joined_line_pixels(kind: str | None, geometry_types: Sequence[str]) -> float | None:
    """The per-zoom line tolerance for a layer joined to results, or None.

    None for mesh cells and faces (:func:`ras2cng.simplify.tile_line_pixels`),
    for layers without lines, and when the tiler has no ``line_simplify``.
    """

    if not vector_tiles.line_simplify_available():
        return None
    if not any(name in ("LineString", "MultiLineString") for name in geometry_types):
        return None
    return simplify.tile_line_pixels(kind)


def _read_ipc(path: Path) -> pa.Table:
    with pa.OSFile(str(path), "rb") as source:
        return pa.ipc.open_file(source).read_all()


def _write_ipc(table: pa.Table, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with pa.OSFile(str(path), "wb") as sink, pa.ipc.new_file(sink, table.schema) as writer:
        writer.write_table(table)


def _with_geometry(attributes: pa.Table, geometry: pa.ChunkedArray) -> pa.Table:
    if not attributes.num_columns:
        return pa.table({"geometry": geometry})
    return attributes.append_column(pa.field("geometry", pa.binary()), geometry)


def _dense_geometry_columns(schema: pa.Schema) -> list[str] | None:
    """The columns ``gpd.read_parquet`` returns, or None if this file needs it.

    A covering bbox column is not read. Anything but plain WKB and plain pandas
    metadata stays on the GeoDataFrame path.
    """

    metadata = schema.metadata or {}
    if b"geo" not in metadata or not _pandas_metadata_is_plain(schema):
        return None
    geo = json.loads(metadata[b"geo"])
    primary = geo.get("primary_column") or "geometry"
    column = (geo.get("columns") or {}).get(primary)
    if column is None or str(column.get("encoding", "WKB")).upper() != "WKB":
        return None
    if primary not in schema.names or not (
        pa.types.is_binary(schema.field(primary).type) or pa.types.is_large_binary(schema.field(primary).type)
    ):
        return None
    covering = ((column.get("covering") or {}).get("bbox") or {}).get("xmin")
    return [name for name in schema.names if not covering or name != covering[0]]


def _spill_dense_geometry(
    source: Path,
    filter_value: str,
    kind: str,
    fallback_crs: str | None,
    directory: Path,
    stem: str,
    *,
    pixel_sizes: list[np.ndarray] | None = None,
    batch_size: int = 65_536,
) -> _DenseGeometry | None:
    """Write a mesh layer's delivery form to disk one batch at a time.

    Equal to ``_to_wgs84(_read_layer(...))`` followed by
    :func:`vector_tiles.frame_table`: the same null/empty filter, the same
    GeoPandas transformation, the same property shaping, and the same feature-size
    sample and metadata. Returns None when this file needs that path instead; a
    layer with no geometry comes back with ``count == 0``.
    """

    parquet = pq.ParquetFile(source)
    schema = parquet.schema_arrow
    columns = _dense_geometry_columns(schema)
    if columns is None or "layer" not in schema.names:
        return None
    geo = json.loads(schema.metadata[b"geo"])
    geometry_column = geo.get("primary_column") or "geometry"
    crs = (geo.get("columns") or {}).get(geometry_column, {}).get("crs", "OGC:CRS84")
    if crs is None:
        crs = fallback_crs
    if crs is None:
        raise ValueError(f"GeoParquet layer has no CRS and cannot be published: {source}")

    groups = _layer_row_groups(parquet, filter_value)
    empty = _all_null_columns(parquet, groups)
    attributes = [
        name
        for name in columns
        if name != geometry_column and name not in _INTERNAL_COLUMNS and name not in empty
    ]
    attributes = _without_null_columns(source, attributes, schema, [("layer", "==", filter_value)])
    if attributes is None:
        return None

    geometry_path = directory / f"{stem}.geometry.arrow"
    attributes_path = directory / f"{stem}.attributes.arrow"
    directory.mkdir(parents=True, exist_ok=True)
    kept: list[pa.Table] = []
    count = 0
    geometry_types: set[str] = set()
    bounds: list[Sequence[float]] = []
    field = pa.field("geometry", pa.binary())
    with pa.OSFile(str(geometry_path), "wb") as sink, pa.ipc.new_file(sink, pa.schema([field])) as writer:
        read = [geometry_column, "layer", *attributes]
        for batch in parquet.iter_batches(batch_size=batch_size, columns=read, row_groups=groups):
            table = pa.Table.from_batches([batch])
            table = table.filter(pc.equal(table.column("layer"), filter_value))
            if not table.num_rows:
                continue
            geometries = shapely.from_wkb(table.column(geometry_column).to_numpy(zero_copy_only=False))
            usable = ~shapely.is_missing(geometries) & ~shapely.is_empty(geometries)
            if not usable.any():
                continue
            geometries = shapely.force_2d(geometries[usable])
            wgs84 = np.asarray(gpd.GeoSeries(geometries, crs=crs).to_crs("EPSG:4326").values)
            if pixel_sizes is not None:
                # Every tenth feature of the layer, across batches.
                pixel_sizes.append(_feature_pixel_sizes(wgs84[-count % 10 :: 10]))
            count += len(wgs84)
            geometry_types.update(vector_tiles.geometry_type_names(wgs84))
            bounds.append([float(value) for value in shapely.total_bounds(wgs84)])
            writer.write_table(
                pa.table([pa.array(shapely.to_wkb(wgs84), type=pa.binary())], schema=pa.schema([field]))
            )
            kept.append(table.select(attributes).filter(pa.array(usable)))
    if not count:
        return _DenseGeometry(
            source, filter_value, kind, fallback_crs, geometry_path, attributes_path,
            tuple(columns), 0, (), (0.0, 0.0, 0.0, 0.0),
        )
    delivered = pa.concat_tables(kept).combine_chunks()
    del kept
    # read_parquet reads the layer's rows, so nulls only count within them.
    delivered = _integers_as_float(
        delivered,
        [
            name
            for name, column in zip(delivered.column_names, delivered.columns)
            if pa.types.is_integer(column.type) and column.null_count
        ],
    )
    _write_ipc(vector_tiles.delivery_table(delivered, ""), attributes_path)
    del delivered
    vector_tiles.release_arrow_memory()
    return _DenseGeometry(
        source, filter_value, kind, fallback_crs, geometry_path, attributes_path,
        tuple(columns), count, tuple(sorted(geometry_types)), _merge_bounds(bounds),
    )


def _join_dense_result(
    result_path: Path,
    geometry: _DenseGeometry,
    index_column: str,
    filters: Mapping[str, Any] | None,
    spill: Path,
) -> tuple[vector_tiles.ArrowLayer | None, int, list[str], list[float]] | None:
    """Join one result variable to a spilled mesh layer without copying its geometry.

    Delivers what ``_join_raw_result`` followed by ``_write_delivery_source``
    delivers: the feature order comes from the same ``DataFrame.merge``, on the
    keys alone (:func:`_index_join_keys`), and the columns keep the same names,
    suffixes and order. Keys that are not unique go to that path, which refuses
    them. What is on disk for the variable is its properties; the
    tiler's load attaches the layer's geometry column, so N variables share one
    copy of the WKB. Returns None when the file needs the pandas path; an empty
    join has a count of 0 and no layer.
    """

    parquet = pq.ParquetFile(result_path)
    schema = parquet.schema_arrow
    if not _pandas_metadata_is_plain(schema) or not set(filters or ()) <= set(schema.names):
        return None
    if index_column not in schema.names or index_column not in geometry.columns:
        raise ValueError(
            f"Cannot join raw results from {result_path}: index '{index_column}' "
            "is not present in both the results and geometry tables."
        )
    join_keys = _index_join_keys(index_column, schema.names, geometry.columns)
    left_names = set(geometry.columns)
    final_names = {
        name: f"{name}_result" if name in left_names and name not in join_keys else name
        for name in schema.names
        if name != "geometry"
    }
    # A column the delivery would drop under its final name is not read.
    skip = {name for name, final in final_names.items() if final in _INTERNAL_COLUMNS}
    if filters and "layer" in filters:
        skip |= _all_null_columns(parquet, _layer_row_groups(parquet, filters["layer"]))
    skip.difference_update(join_keys)
    expressions = [
        (column, "==", value.item() if isinstance(value, np.generic) else value)
        for column, value in (filters or {}).items()
    ]
    names = _without_null_columns(
        result_path, [name for name in final_names if name not in skip], schema, expressions or None
    )
    if names is None or not set(join_keys) <= set(names):
        return None
    skip = set(schema.names) - set(names)

    attributes = geometry.attributes()
    if not set(join_keys) <= set(attributes.column_names):
        return None  # all null in the geometry: leave that join to pandas
    # pandas refuses or renames some collisions: let it decide those.
    delivered_names = [final for name, final in final_names.items() if name not in join_keys]
    if len(set(delivered_names)) != len(delivered_names) or set(delivered_names) & left_names:
        return None

    result = _read_result_table(result_path, filters, skip=skip)
    left_keys = pd.DataFrame({key: attributes.column(key).to_pandas() for key in join_keys})
    right_keys = pd.DataFrame({key: result.column(key).to_pandas() for key in join_keys})
    if left_keys.duplicated().any() or right_keys.duplicated().any():
        return None
    result_rows = result.num_rows
    keys = left_keys.assign(__ras2cng_left=np.arange(attributes.num_rows, dtype=np.int64)).merge(
        right_keys.assign(__ras2cng_right=np.arange(result.num_rows, dtype=np.int64)),
        on=join_keys,
        how="inner",
    )
    del left_keys, right_keys
    left = keys["__ras2cng_left"].to_numpy()
    right = keys["__ras2cng_right"].to_numpy()
    del keys
    _check_unmatched(result_path, filters, join_keys, result_rows, attributes.num_rows, left.size)
    if not left.size:
        return None, 0, [], []
    aligned = left.size == geometry.count and bool(np.array_equal(left, np.arange(left.size)))
    if not aligned:
        attributes = attributes.take(pa.array(left))
    result = result.drop_columns(join_keys)
    if right.size != result.num_rows or not np.array_equal(right, np.arange(right.size)):
        result = result.take(pa.array(right))
    joined = attributes
    for name, column in zip(result.column_names, result.columns):
        joined = joined.append_column(final_names[name], column)
    del attributes, result
    _write_ipc(vector_tiles.delivery_table(joined, ""), spill)
    del joined
    vector_tiles.release_arrow_memory()

    if aligned or np.bincount(left, minlength=geometry.count).all():
        geometry_types, bounds = list(geometry.geometry_types), list(geometry.bounds)
    else:
        geometry_types, bounds = _taken_extent(geometry, np.unique(left))

    def load() -> pa.Table:
        column = _read_ipc(geometry.geometry_path).column(0)
        if not aligned:
            column = column.take(pa.array(left))
        return _with_geometry(_read_ipc(spill), column)

    layer = vector_tiles.ArrowLayer(
        load=load, crs=vector_tiles.WGS84, kind=geometry.kind,
        line_simplify=_joined_line_pixels(geometry.kind, geometry_types),
    )
    return layer, int(left.size), geometry_types, bounds


def _result_join_keys(
    result_path: Path, index_column: str, dense: _DenseGeometry | None, geometry: gpd.GeoDataFrame | None
) -> list[str]:
    """The keys a variable was joined on, for the manifest."""

    columns = dense.columns if dense is not None else geometry.columns
    return _index_join_keys(index_column, pq.read_schema(result_path).names, columns)


def _taken_extent(geometry: _DenseGeometry, rows: np.ndarray) -> tuple[list[str], list[float]]:
    """Geometry types and bounds of some rows of a spilled layer."""

    types: set[str] = set()
    bounds: list[Sequence[float]] = []
    start = 0
    for chunk in _read_ipc(geometry.geometry_path).column(0).chunks:
        stop = start + len(chunk)
        within = rows[(rows >= start) & (rows < stop)] - start
        if within.size:
            features = shapely.from_wkb(chunk.take(pa.array(within)).to_numpy(zero_copy_only=False))
            types.update(vector_tiles.geometry_type_names(features))
            bounds.append([float(value) for value in shapely.total_bounds(features)])
        start = stop
    return sorted(types), list(_merge_bounds(bounds))


def _summary_column(*parts: Any) -> str:
    return "_".join(re.sub(r"[^0-9a-z]+", "_", str(part).strip().lower()).strip("_") for part in parts)


def _pivot_long_summary(
    table: pd.DataFrame, keys: Sequence[str], result_path: Path
) -> pd.DataFrame:
    """One row per feature from a long ``Variable``/``Statistic``/``Value`` summary.

    ``HdfResultsPlan.get_reference_summary`` returns one row per feature, variable
    and statistic, and a tile feature carries one set of properties. The rows
    become ``<variable>_<statistic>`` and ``<variable>_<statistic>_time`` columns
    plus ``<variable>_units``, for example ``flow_maximum``, so every value is
    kept. A table in which this would lose a value is refused: a repeated
    variable and statistic, or another column that varies within a feature.
    The archive table stays long.
    """

    keys = list(keys)
    identity = [*keys, "Variable", "Statistic"]
    if "Mesh Name" in table.columns:
        # The same name in two 2D areas is two features the name cannot tell apart.
        if table.groupby(keys, dropna=False)["Mesh Name"].nunique().gt(1).any():
            raise ValueError(
                f"Cannot join raw results from {result_path}: composite result keys are not unique "
                "(a name appears in more than one 2D flow area)."
            )
    if table.duplicated(subset=identity).any():
        raise ValueError(
            f"Cannot join raw results from {result_path}: composite result keys are not unique "
            "(a feature repeats a variable and statistic)."
        )
    pivoted = {"Value", "Time", "Units", "Variable", "Statistic"}
    fixed = [
        column
        for column in table.dropna(axis=1, how="all").columns
        if column not in pivoted and column not in keys and column not in _INTERNAL_COLUMNS
    ]
    groups = table.groupby(keys, sort=False, dropna=False)
    varying = [column for column in fixed if groups[column].nunique(dropna=False).gt(1).any()]
    if "Units" in table.columns and table.groupby([*keys, "Variable"], dropna=False)["Units"].nunique().gt(1).any():
        varying.append("Units")
    if varying:
        raise ValueError(
            f"Cannot join raw results from {result_path}: columns {varying} vary within a feature."
        )
    wide = groups[fixed].first()
    for (variable, statistic), rows in table.groupby(["Variable", "Statistic"], sort=False):
        rows = rows.set_index(keys)
        name = _summary_column(variable, statistic)
        wide[name] = rows["Value"]
        if "Time" in rows.columns:
            wide[f"{name}_time"] = rows["Time"]
    if "Units" in table.columns:
        for variable, rows in table.groupby("Variable", sort=False):
            wide[_summary_column(variable, "units")] = rows.groupby(keys, sort=False, dropna=False)["Units"].first()
    return wide.reset_index()


def _project_metadata(archive_dir: Path) -> dict[str, Any]:
    project_path = archive_dir.parent / "project.json"
    if not project_path.is_file():
        return {}
    return json.loads(project_path.read_text(encoding="utf-8"))


def package_maplibre_viewer(
    archive_dir: Path,
    output_dir: Path,
    *,
    geometry_hdfs: Mapping[str, Path],
    title: str | None = None,
    source_project: str | None = None,
    crs: str | None = None,
    include_vector_results: bool = False,
    primary_geometry: str | None = None,
    show_all_primary_geometry: bool = False,
    min_zoom: int = 0,
    max_zoom: int = 17,
    scratch_dir: Path | None = None,
) -> PackageSummary:
    """Create a MapLibre viewer bundle from a completed ras2cng archive.

    ``geometry_hdfs`` maps archive IDs such as ``g01`` to their original HDF
    geometry files. Requiring that mapping ensures every model footprint in the
    browser bundle is produced by ``HdfProject.get_project_extent`` rather than
    approximated from delivery tiles.
    """

    archive_dir = Path(archive_dir)
    output_dir = Path(output_dir)
    archive_manifest_path = archive_dir / "manifest.json"
    if not archive_manifest_path.is_file():
        raise FileNotFoundError(f"ras2cng archive manifest not found: {archive_manifest_path}")
    if output_dir.exists() and any(output_dir.iterdir()):
        raise FileExistsError(f"MapLibre output directory is not empty: {output_dir}")

    archive = json.loads(archive_manifest_path.read_text(encoding="utf-8"))
    geometry_entries = archive.get("geometry", [])
    if not geometry_entries:
        raise ValueError(f"Archive has no geometry entries: {archive_manifest_path}")

    missing_hdfs = [entry["geom_id"] for entry in geometry_entries if entry["geom_id"] not in geometry_hdfs]
    if missing_hdfs:
        raise ValueError(
            "Missing geometry HDF mapping(s) required for API-derived footprints: "
            + ", ".join(missing_hdfs)
        )
    for geom_id, hdf_path in geometry_hdfs.items():
        if not Path(hdf_path).is_file():
            raise FileNotFoundError(f"Geometry HDF for {geom_id} does not exist: {hdf_path}")

    metadata = _project_metadata(archive_dir)
    project_crs = crs or metadata.get("crs") or archive.get("project", {}).get("crs")
    arrow = _arrow_delivery(_require_vector_tiler())
    output_dir.mkdir(parents=True, exist_ok=True)
    tiles_dir = output_dir / "tiles"
    viewer_title = title or metadata.get("title") or archive.get("project", {}).get("name") or archive_dir.name
    source_project = source_project or metadata.get("href") or "../project.json"
    if scratch_dir is not None:
        scratch_dir = Path(scratch_dir).resolve()
        scratch_dir.mkdir(parents=True, exist_ok=True)
        if not scratch_dir.is_dir():
            raise ValueError(f"MapLibre scratch directory is not a directory: {scratch_dir}")

    geometry_cache: dict[tuple[str, str], gpd.GeoDataFrame] = {}
    dense_cache: dict[tuple[str, str], _DenseGeometry] = {}
    result_geometry_keys = {
        (str(plan.get("geom_id", "")).lower(), str(variable["geometry_filter"]))
        for plan in archive.get("results", [])
        for variable in plan.get("variables", [])
        if include_vector_results and variable.get("geometry_filter")
    }
    geometry_overview_sources: list[tuple[str, DeliverySource]] = []
    geometry_detail_sources: list[tuple[str, DeliverySource]] = []
    geometry_overview_layers: list[dict[str, Any]] = []
    geometry_detail_layers: list[dict[str, Any]] = []
    geometry_layers: list[dict[str, Any]] = []
    groups: list[dict[str, Any]] = []
    extent_features: list[dict[str, Any]] = []
    all_bounds: list[Sequence[float]] = []
    detail_pixel_sizes: list[np.ndarray] = []

    with tempfile.TemporaryDirectory(
        prefix="ras2cng-maplibre-",
        dir=str(scratch_dir) if scratch_dir is not None else None,
    ) as temporary:
        work_dir = Path(temporary)
        for geometry_index, entry in enumerate(geometry_entries):
            geom_id = entry["geom_id"].lower()
            group_id = f"ras-geometry-{geom_id}"
            group_layers: list[dict[str, Any]] = []
            groups.append(
                {
                    "id": group_id,
                    "name": _geometry_display_label(
                        geom_id,
                        entry.get("geom_title"),
                    ),
                    "visible": geometry_index == 0,
                }
            )

            extent_simplification: dict[str, Any] = {}
            extent = _extent_from_hdf(
                Path(geometry_hdfs[entry["geom_id"]]), project_crs, extent_simplification
            )
            extent["geometry_id"] = geom_id
            extent_source = f"{group_id}-model-extents"
            extent_delivery, count, geometry_types, bounds = _write_delivery_source(
                extent, work_dir / "geometry" / f"{extent_source}.ndgeojson", arrow, kind="model_extents"
            )
            geometry_overview_sources.append((extent_source, extent_delivery))
            all_bounds.append(bounds)
            group_layers.append(
                {
                    "id": extent_source,
                    "name": _display_name("model_extents"),
                    "sourceLayer": extent_source,
                    "groupId": group_id,
                    "visible": False,
                    "kind": "model_extents",
                    "style": _GEOMETRY_STYLES["model_extents"].copy(),
                    "featureCount": count,
                    "geometryTypes": geometry_types,
                    "bounds": bounds,
                    "sort": 0,
                    "queryable": True,
                    "extentSource": "HdfProject.get_project_extent(geometry_type='footprint')",
                }
            )
            if extent_simplification:
                group_layers[-1]["simplification"] = extent_simplification
            extent_features.extend(extent.iterfeatures(drop_id=True, na="null", show_bbox=False))

            archive_geometry_path = archive_dir / entry["parquet"]
            for layer in entry.get("layers", []):
                kind = layer.get("layer") or layer.get("filter_value")
                filter_value = layer.get("filter_value") or kind
                if not kind or not filter_value:
                    continue
                source_layer = f"{group_id}-{_slug(kind)}"
                source_path = work_dir / "geometry" / f"{source_layer}.ndgeojson"
                cache_geometry = (geom_id, kind) in result_geometry_keys
                layer_simplification: dict[str, Any] = {}
                gdf: gpd.GeoDataFrame | None = None
                delivery: DeliverySource = source_path
                dense: _DenseGeometry | None = None
                if _is_detail_geometry(kind) and cache_geometry and arrow:
                    dense = _spill_dense_geometry(
                        archive_geometry_path,
                        filter_value,
                        kind,
                        project_crs,
                        work_dir / "geometry",
                        source_layer,
                        pixel_sizes=detail_pixel_sizes,
                    )
                if dense is not None:
                    if not dense.count:
                        continue
                    dense_cache[(geom_id, kind)] = dense
                    delivery = dense.layer()
                    count, geometry_types, bounds = dense.count, list(dense.geometry_types), list(dense.bounds)
                elif _is_detail_geometry(kind) and not cache_geometry and arrow:
                    delivery, count, geometry_types, bounds = _dense_layer_arrow(
                        archive_geometry_path,
                        filter_value,
                        kind,
                        project_crs,
                        pixel_sizes=detail_pixel_sizes,
                    )
                elif _is_detail_geometry(kind) and not cache_geometry:
                    count, geometry_types, bounds = _stream_dense_layer_ndgeojson(
                        archive_geometry_path,
                        filter_value,
                        kind,
                        source_path,
                        project_crs,
                        pixel_sizes=detail_pixel_sizes,
                    )
                else:
                    gdf = _to_wgs84(
                        _read_layer(archive_geometry_path, filter_value),
                        archive_geometry_path,
                        project_crs,
                        simplify_kind=kind,
                        simplification=layer_simplification,
                    )
                    if gdf.empty:
                        continue
                    if cache_geometry:
                        geometry_cache[(geom_id, kind)] = gdf
                    if _is_detail_geometry(kind):
                        detail_pixel_sizes.append(_feature_pixel_sizes(gdf.geometry.values[::10]))
                    delivery, count, geometry_types, bounds = _write_delivery_source(
                        gdf, source_path, arrow, kind=kind
                    )
                source_layers = (
                    geometry_detail_sources if _is_detail_geometry(kind) else geometry_overview_sources
                )
                source_layers.append((source_layer, delivery))
                all_bounds.append(bounds)
                group_layers.append(
                    {
                        "id": source_layer,
                        "name": _display_name(kind),
                        "sourceLayer": source_layer,
                        "groupId": group_id,
                        "visible": False,
                        "kind": kind,
                        "style": _GEOMETRY_STYLES.get(
                            kind,
                            {"fill": "#94a3b8", "fillOpacity": 0.12, "line": "#475569", "lineWidth": 1.0},
                        ).copy(),
                        "featureCount": count,
                        "geometryTypes": geometry_types,
                        "bounds": bounds,
                        "sort": _geometry_sort(kind),
                        "queryable": True,
                    }
                )
                if layer_simplification:
                    group_layers[-1]["simplification"] = layer_simplification
                if gdf is not None and not cache_geometry:
                    del gdf

            geometry_layers.extend(group_layers)
            for layer in group_layers:
                target_layers = (
                    geometry_detail_layers
                    if _is_detail_geometry(layer["kind"])
                    else geometry_overview_layers
                )
                target_layers.append(layer)

        for terrain_entry in archive.get("terrain_sources", []):
            terrain_name = str(terrain_entry.get("terrain_name") or "Terrain")
            terrain_slug = _slug(terrain_name) or "terrain"
            group_id = f"ras-terrain-sources-{terrain_slug}"
            groups.append(
                {
                    "id": group_id,
                    "name": f"{terrain_name} Sources",
                    "visible": False,
                }
            )
            for layer in terrain_entry.get("layers", []):
                kind = str(layer.get("layer") or "")
                parquet_href = layer.get("parquet")
                if not kind or not parquet_href:
                    continue
                source_path_archive = archive_dir / parquet_href
                terrain_simplification: dict[str, Any] = {}
                gdf = _to_wgs84(
                    gpd.read_parquet(source_path_archive),
                    source_path_archive,
                    project_crs,
                    simplify_kind=kind,
                    simplification=terrain_simplification,
                )
                if gdf.empty:
                    continue
                source_layer = f"{group_id}-{_slug(kind)}"
                delivery, count, geometry_types, bounds = _write_delivery_source(
                    gdf, work_dir / "terrain-sources" / f"{source_layer}.ndgeojson", arrow, kind=kind
                )
                geometry_overview_sources.append((source_layer, delivery))
                all_bounds.append(bounds)
                viewer_layer = {
                    "id": source_layer,
                    "name": _display_name(kind),
                    "sourceLayer": source_layer,
                    "groupId": group_id,
                    "visible": False,
                    "kind": kind,
                    "sourceKind": "terrain-source",
                    "style": _GEOMETRY_STYLES[kind].copy(),
                    "featureCount": count,
                    "geometryTypes": geometry_types,
                    "bounds": bounds,
                    "sort": _geometry_sort(kind),
                    "queryable": True,
                    "provenance": {
                        "source": "Native HEC-RAS terrain TIFF members",
                        "terrain": terrain_name,
                    },
                }
                if terrain_simplification:
                    viewer_layer["simplification"] = terrain_simplification
                geometry_overview_layers.append(viewer_layer)
                geometry_layers.append(viewer_layer)

        for terrain_entry in archive.get("terrain_modifications", []):
            terrain_name = str(terrain_entry.get("terrain_name") or "Terrain")
            terrain_slug = _slug(terrain_name) or "terrain"
            group_id = f"ras-terrain-modifications-{terrain_slug}"
            groups.append(
                {
                    "id": group_id,
                    "name": f"{terrain_name} Modifications",
                    "visible": False,
                }
            )
            for layer in terrain_entry.get("layers", []):
                kind = str(layer.get("layer") or "")
                parquet_href = layer.get("parquet")
                if not kind or not parquet_href:
                    continue
                source_path_archive = archive_dir / parquet_href
                terrain_simplification: dict[str, Any] = {}
                gdf = _to_wgs84(
                    gpd.read_parquet(source_path_archive),
                    source_path_archive,
                    project_crs,
                    simplify_kind=kind,
                    simplification=terrain_simplification,
                )
                if gdf.empty:
                    continue
                source_layer = f"{group_id}-{_slug(kind)}"
                delivery, count, geometry_types, bounds = _write_delivery_source(
                    gdf, work_dir / "terrain-modifications" / f"{source_layer}.ndgeojson", arrow, kind=kind
                )
                geometry_overview_sources.append((source_layer, delivery))
                all_bounds.append(bounds)
                viewer_layer = {
                    "id": source_layer,
                    "name": _display_name(kind),
                    "sourceLayer": source_layer,
                    "groupId": group_id,
                    "visible": False,
                    "kind": kind,
                    "sourceKind": "terrain-modification",
                    "style": _GEOMETRY_STYLES[kind].copy(),
                    "featureCount": count,
                    "geometryTypes": geometry_types,
                    "bounds": bounds,
                    "sort": _geometry_sort(kind),
                    "queryable": True,
                    "provenance": {
                        "source": "HEC-RAS terrain modification HDF",
                        "terrain": terrain_name,
                        "sourceHdf": _file_name(terrain_entry.get("source_hdf")),
                    },
                }
                if terrain_simplification:
                    viewer_layer["simplification"] = terrain_simplification
                geometry_overview_layers.append(viewer_layer)
                geometry_layers.append(viewer_layer)

        # The overview tileset carries the sparse engineering layers (cross
        # sections, structures, BC and reference lines), complete at every
        # zoom.  Dense mesh layers and the results joined to them go into
        # separate tilesets that start at ``detail_min_zoom``: complete tiles
        # below it are multi-megabyte, and thinning them shows as stripes.
        detail_min_zoom = _detail_min_zoom(detail_pixel_sizes, min_zoom, max_zoom)
        geometry_pmtiles = tiles_dir / "geometry.pmtiles"
        _run_vector_tiler(
            geometry_pmtiles,
            geometry_overview_sources,
            min_zoom,
            max_zoom,
            work_dir / "tiles-overview",
        )
        geometry_detail_pmtiles: Path | None = None
        if geometry_detail_sources:
            geometry_detail_pmtiles = tiles_dir / "geometry-detail.pmtiles"
            _run_vector_tiler(
                geometry_detail_pmtiles,
                geometry_detail_sources,
                detail_min_zoom,
                max_zoom,
                work_dir / "tiles-detail",
            )

        result_sources: list[tuple[str, DeliverySource]] = []
        result_detail_sources: list[tuple[str, DeliverySource]] = []
        result_layers: list[dict[str, Any]] = []
        result_detail_layers: list[dict[str, Any]] = []
        if include_vector_results:
            for plan in archive.get("results", []):
                plan_id = str(plan.get("plan_id", "plan")).lower()
                result_group_id = f"ras-results-{plan_id}"
                plan_layers: list[dict[str, Any]] = []
                for variable in plan.get("variables", []):
                    variable_path = variable.get("parquet") or plan.get("parquet")
                    variable_filter = (
                        variable.get("filter_value")
                        if not variable.get("parquet") and plan.get("parquet")
                        else None
                    )
                    geometry_kind = variable.get("geometry_filter")
                    index_column = str(variable.get("index_column") or "")
                    join_columns = variable.get("join_columns") or {}
                    geom_id = str(plan.get("geom_id", "")).lower()
                    if not variable_path or not geometry_kind or not (index_column or join_columns):
                        continue
                    geometry = geometry_cache.get((geom_id, geometry_kind))
                    dense = dense_cache.get((geom_id, geometry_kind))
                    if geometry is None and dense is None:
                        warnings.warn(
                            f"Plan {plan_id} result {variable.get('variable') or variable_path!r} has no "
                            f"{geometry_kind!r} geometry to join to, so it is not in the tiles; "
                            "it stays in the archive.",
                            RuntimeWarning,
                            stacklevel=2,
                        )
                        continue
                    raw_path = archive_dir / variable_path
                    variable_name = variable.get("variable") or variable.get("filter_value") or raw_path.stem
                    profile_column = str(variable.get("profile_column") or "")
                    profiles: list[Any] = [None]
                    if profile_column:
                        profile_columns = [profile_column]
                        if variable_filter:
                            profile_columns.append("layer")
                        profile_frame = pd.read_parquet(raw_path, columns=profile_columns)
                        if variable_filter:
                            profile_frame = profile_frame.loc[
                                profile_frame["layer"] == variable_filter
                            ]
                        profile_values = profile_frame[profile_column]
                        profiles = list(pd.unique(profile_values.dropna()))
                    for profile_index, profile in enumerate(profiles):
                        filters: dict[str, Any] = {}
                        if variable_filter:
                            filters["layer"] = variable_filter
                        if profile_column:
                            filters[profile_column] = profile
                        profile_suffix = f"-{_slug(str(profile))}" if profile is not None else ""
                        source_layer = f"{result_group_id}-{_slug(variable_name)}{profile_suffix}"
                        source_path = work_dir / "results" / f"{source_layer}.ndgeojson"
                        fast_join = None
                        if dense is not None and index_column:
                            fast_join = _join_dense_result(
                                raw_path,
                                dense,
                                index_column,
                                filters or None,
                                source_path.with_suffix(".arrow"),
                            )
                        if fast_join is not None:
                            delivery, count, geometry_types, bounds = fast_join
                            if not count:
                                continue
                        else:
                            joined = _join_raw_result(
                                raw_path,
                                geometry if geometry is not None else dense.frame(),
                                index_column,
                                join_columns=join_columns,
                                filters=filters or None,
                            )
                            if joined.empty:
                                continue
                            delivery, count, geometry_types, bounds = _write_delivery_source(
                                joined, source_path, arrow, kind=geometry_kind
                            )
                            del joined
                        dense_result = _is_detail_geometry(geometry_kind)
                        (result_detail_sources if dense_result else result_sources).append(
                            (source_layer, delivery)
                        )
                        all_bounds.append(bounds)
                        style = _result_style(variable_name)
                        if dense_result:
                            style["minzoom"] = detail_min_zoom
                        layer_name = _display_name(variable_name)
                        if profile is not None:
                            layer_name = f"{layer_name} - {profile}"
                        raw_result = {
                            "source": variable.get("source") or "Raw HEC-RAS HDF summary result values",
                            "plan": plan_id,
                            "variable": variable_name,
                            "geometryJoin": geometry_kind,
                            "archiveParquet": variable_path,
                        }
                        if index_column:
                            raw_result["indexColumn"] = index_column
                            raw_result["joinKeys"] = _result_join_keys(raw_path, index_column, dense, geometry)
                        if join_columns:
                            raw_result["joinColumns"] = join_columns
                        if variable_filter:
                            raw_result["archiveFilter"] = {
                                "column": "layer",
                                "value": variable_filter,
                            }
                        if profile is not None:
                            raw_result["profile"] = profile
                        plan_layers.append(
                            {
                                "id": source_layer,
                                "name": layer_name,
                                "sourceLayer": source_layer,
                                "groupId": result_group_id,
                                "visible": False,
                                "kind": f"{plan_id}_{variable_name}{profile_suffix}",
                                "style": style,
                                "featureCount": count,
                                "geometryTypes": geometry_types,
                                "bounds": bounds,
                                "sort": 100 + profile_index,
                                "queryable": True,
                                "rawResult": raw_result,
                                "_dense": dense_result,
                            }
                        )
                if plan_layers:
                    groups.append(
                        {
                            "id": result_group_id,
                            "name": f"Vector Results {plan_id}",
                            "visible": False,
                            "resultKind": "raw_hdf",
                        }
                    )
                    for plan_layer in plan_layers:
                        target = result_detail_layers if plan_layer.pop("_dense") else result_layers
                        target.append(plan_layer)

        # Sparse joins (cross sections, reference lines and points) are
        # complete at every zoom.  Values joined to mesh cells or faces are one
        # feature per element -- as dense as the detail geometry -- so they
        # share its floor.
        result_pmtiles: Path | None = None
        if result_sources:
            result_pmtiles = tiles_dir / "results.pmtiles"
            _run_vector_tiler(
                result_pmtiles,
                result_sources,
                min_zoom,
                max_zoom,
                work_dir / "tiles-results",
            )
        result_detail_pmtiles: Path | None = None
        if result_detail_sources:
            result_detail_pmtiles = tiles_dir / "results-detail.pmtiles"
            _run_vector_tiler(
                result_detail_pmtiles,
                result_detail_sources,
                detail_min_zoom,
                max_zoom,
                work_dir / "tiles-results-detail",
            )

    final_bounds = _merge_bounds(all_bounds)
    center = [
        (final_bounds[0] + final_bounds[2]) / 2.0,
        (final_bounds[1] + final_bounds[3]) / 2.0,
    ]
    geometry_tilesets: list[dict[str, Any]] = [
        {
            "id": "geometry",
            "type": "vector",
            "href": "tiles/geometry.pmtiles",
            "bytes": geometry_pmtiles.stat().st_size,
            "layers": geometry_overview_layers,
        }
    ]
    if geometry_detail_pmtiles:
        geometry_tilesets.append(
            {
                "id": "geometry-detail",
                "type": "vector",
                "href": "tiles/geometry-detail.pmtiles",
                "bytes": geometry_detail_pmtiles.stat().st_size,
                "layers": geometry_detail_layers,
                "minzoom": detail_min_zoom,
            }
        )

    manifest: dict[str, Any] = {
        "schema": "rascommander.maplibre.project/1",
        "generatedBy": "ras2cng maplibre",
        "sourceProject": source_project,
        "title": viewer_title,
        "bounds": list(final_bounds),
        "center": center,
        "zoom": _default_zoom(final_bounds),
        "sourceCrs": project_crs,
        "vectorSimplification": _vector_simplification_summary(
            [
                *geometry_overview_sources,
                *geometry_detail_sources,
                *result_sources,
                *result_detail_sources,
            ]
        ),
        "vectorShortLines": _short_lines_summary(
            [
                *geometry_overview_sources,
                *geometry_detail_sources,
                *result_sources,
                *result_detail_sources,
            ]
        ),
        "vectorArchive": _vector_archive_summary(),
        "tilesets": geometry_tilesets,
        "groups": groups,
        "notes": (
            "Geometry is delivered as PMTiles. Vector Results are raw HEC-RAS "
            "HDF summary values joined to their source geometry for display; "
            "they are not RASMapper-interpolated raster results."
        ),
    }
    primary_geometry_group_id = None
    if primary_geometry:
        normalized_primary = _slug(primary_geometry)
        primary_geometry_group_id = (
            normalized_primary
            if normalized_primary.startswith("ras-geometry-")
            else f"ras-geometry-{normalized_primary}"
        )
    apply_maplibre_default_visibility(
        manifest,
        primary_geometry_group_id=(
            primary_geometry_group_id or _preferred_result_geometry_group_id(archive)
        ),
        show_all_primary_geometry=show_all_primary_geometry,
    )
    if result_pmtiles:
        manifest["tilesets"].append(
            {
                "id": "results",
                "type": "vector",
                "href": "tiles/results.pmtiles",
                "bytes": result_pmtiles.stat().st_size,
                "layers": result_layers,
                "resultKind": "raw_hdf",
            }
        )
    if result_detail_pmtiles:
        manifest["tilesets"].append(
            {
                "id": "results-detail",
                "type": "vector",
                "href": "tiles/results-detail.pmtiles",
                "bytes": result_detail_pmtiles.stat().st_size,
                "layers": result_detail_layers,
                "resultKind": "raw_hdf",
                "minzoom": detail_min_zoom,
            }
        )
    apply_manifest_v2(manifest, archive=archive)

    (output_dir / "model_extent.geojson").write_text(
        json.dumps(
            {
                "type": "FeatureCollection",
                "name": f"{_slug(viewer_title)}-model-extents",
                "features": extent_features,
            },
            indent=2,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )
    manifest_path = output_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return PackageSummary(
        manifest_path=manifest_path,
        geometry_pmtiles=geometry_pmtiles,
        result_pmtiles=result_pmtiles,
        geometry_layer_count=len(geometry_layers),
        result_layer_count=len(result_layers) + len(result_detail_layers),
        bounds=final_bounds,
        result_detail_pmtiles=result_detail_pmtiles,
        detail_min_zoom=detail_min_zoom,
    )


def _geometry_sort(kind: str) -> int:
    order = {
        "mesh_areas": 10,
        "mesh_cells": 20,
        "mesh_faces": 30,
        "breaklines": 40,
        "centerlines": 50,
        "structures": 60,
        "pipe_conduits": 65,
        "pipe_nodes": 66,
        "cross_sections": 70,
        "bc_lines": 80,
        "terrain_modification_footprints": 195,
        "terrain_modification_polygons": 200,
        "terrain_modification_lines": 210,
        "terrain_modification_control_points": 220,
        "terrain_source_footprints": 190,
    }
    return order.get(kind, 90)


def _vector_simplification_summary(
    sources: Sequence[tuple[str, DeliverySource]] = (),
) -> dict[str, Any]:
    """The viewer manifest's ``vectorSimplification``: the web-map polygon filters."""

    tolerance = simplify.tile_tolerance_ft()
    summary: dict[str, Any] = {"enabled": False}
    if tolerance is not None:
        summary = {
            "enabled": True,
            "method": simplify.METHOD,
            "toleranceFt": tolerance,
            "engine": simplify.resolve_engine(),
            "scope": "polygons of every layer except mesh_cells and mesh_faces; lines and points unchanged",
        }
    summary["perZoom"] = _per_zoom_summary(sources)
    summary["lines"] = _line_simplify_summary(sources)
    return summary


def _line_simplify_summary(sources: Sequence[tuple[str, DeliverySource]]) -> dict[str, Any]:
    """What the tiler's per-zoom ``line_simplify`` did, or why it did not run."""

    used = {
        name: source.line_simplify
        for name, source in sources
        if isinstance(source, vector_tiles.ArrowLayer) and source.line_simplify is not None
    }
    if used:
        return {
            "enabled": True,
            "method": "freestiler line_simplify (Douglas-Peucker per zoom)",
            "tilePixels": next(iter(used.values())),
            "scope": "lines of every layer except mesh_cells and mesh_faces",
            "layers": list(used),
        }
    if simplify.tile_line_pixels_setting() is None:
        reason = "turned off"
    elif not vector_tiles.line_simplify_available():
        reason = "the installed freestiler has no line_simplify, or none is installed"
    elif not any(isinstance(source, vector_tiles.ArrowLayer) for _, source in sources):
        reason = "the layers did not go to freestiler as Arrow"
    else:
        reason = "no line layer outside mesh_faces"
    return {"enabled": False, "reason": reason}


def _vector_archive_summary() -> dict[str, Any]:
    """The viewer manifest's ``vectorArchive``: lossless archive options and
    the columns kept out of tiles."""

    if vector_tiles.vector_tiler_backend() == vector_tiles.FREESTILER:
        summary = vector_tiles.compaction_summary()
    else:
        summary = {
            "deduplicate": False, "sortValues": False,
            "reason": "tippecanoe tileset (pmtiles convert deduplicates its tiles)",
        }
    summary["archiveOnlyColumns"] = sorted(ARCHIVE_ONLY_COLUMNS)
    return summary


def _per_zoom_summary(sources: Sequence[tuple[str, DeliverySource]]) -> dict[str, Any]:
    """What the tiler's per-zoom ``polygon_simplify`` did, or why it did not run."""

    used = {
        name: source.polygon_simplify
        for name, source in sources
        if isinstance(source, vector_tiles.ArrowLayer) and source.polygon_simplify is not None
    }
    if used:
        return {
            "enabled": True,
            "method": "freestiler polygon_simplify",
            "tilePixels": next(iter(used.values())),
            "scope": "polygons of every layer except mesh_cells and mesh_faces",
            "layers": list(used),
        }
    if simplify.tile_pixels_setting() is None:
        reason = "turned off"
    elif not vector_tiles.polygon_simplify_available():
        reason = "the installed freestiler has no polygon_simplify, or none is installed"
    elif not any(isinstance(source, vector_tiles.ArrowLayer) for _, source in sources):
        reason = "the layers did not go to freestiler as Arrow"
    else:
        reason = "no polygon layer outside mesh_cells and mesh_faces"
    return {"enabled": False, "reason": reason}


def _short_lines_summary(sources: Sequence[tuple[str, DeliverySource]]) -> dict[str, Any]:
    """The viewer manifest's ``vectorShortLines``: which layers keep collapsed lines, or why none."""

    scope = sorted(vector_tiles.KEEP_SHORT_LINES_KINDS)
    if not vector_tiles.keep_short_lines_enabled():
        return {"enabled": False, "reason": "turned off"}
    if not vector_tiles.keep_short_lines_available():
        return {"enabled": False, "reason": "the installed freestiler has no keep_short_lines, or none is installed"}
    arrow = [(name, source) for name, source in sources if isinstance(source, vector_tiles.ArrowLayer)]
    if not arrow:
        return {"enabled": False, "reason": "the layers did not go to freestiler as Arrow"}
    used = [name for name, source in arrow if vector_tiles.keeps_short_lines(source.kind)]
    if not used:
        return {"enabled": False, "reason": f"no layer of kind {', '.join(scope)}"}
    return {
        "enabled": True,
        "method": "freestiler keep_short_lines",
        "scope": f"{' and '.join(scope)}, alone or joined to results",
        "layers": used,
    }


def _is_detail_geometry(kind: str) -> bool:
    """Dense mesh delivery belongs in a high-zoom source, never the overview."""

    return kind in {"mesh_cells", "mesh_faces"}


def _preferred_result_geometry_group_id(archive: Mapping[str, Any]) -> str | None:
    """Choose the geometry associated with the first publishable result plan."""

    for plan in archive.get("results", []):
        geometry_id = str(plan.get("geom_id") or "").strip().lower()
        if geometry_id and plan.get("variables"):
            return f"ras-geometry-{geometry_id}"
    return None


def apply_maplibre_default_visibility(
    manifest: dict[str, Any],
    *,
    primary_geometry_group_id: str | None = None,
    show_all_primary_geometry: bool = False,
) -> None:
    """Apply the standard initial geometry view to a MapLibre manifest.

    The viewer should begin with one geometry configuration, its authoritative
    model-limit footprint, and enough model context to orient a reviewer. A
    1D geometry uses centerlines; a 2D geometry uses mesh context plus mesh
    refinement controls when they are present. Dense faces, cross sections,
    boundary conditions, and structures remain opt-in.
    """

    geometry_groups: dict[str, list[dict[str, Any]]] = {}
    for tileset in manifest.get("tilesets", []):
        if tileset.get("type") != "vector":
            continue
        for layer in tileset.get("layers", []):
            group_id = str(layer.get("groupId") or "")
            if group_id.startswith("ras-geometry-"):
                geometry_groups.setdefault(group_id, []).append(layer)

    if not geometry_groups:
        return

    if primary_geometry_group_id not in geometry_groups:
        configured_groups = [
            str(group.get("id"))
            for group in manifest.get("groups", [])
            if group.get("visible") and str(group.get("id")) in geometry_groups
        ]
        primary_geometry_group_id = configured_groups[0] if configured_groups else next(iter(geometry_groups))

    for group_id, layers in geometry_groups.items():
        for layer in layers:
            layer["visible"] = False
        for group in manifest.get("groups", []):
            if group.get("id") == group_id:
                group["visible"] = group_id == primary_geometry_group_id

    primary_layers = geometry_groups[primary_geometry_group_id]
    if show_all_primary_geometry:
        for layer in primary_layers:
            layer["visible"] = True
        return

    kinds = {str(layer.get("kind") or "") for layer in primary_layers}
    is_2d = bool({"mesh_areas", "mesh_cells", "mesh_faces", "breaklines", "refinement_regions"} & kinds)
    default_kinds = {"model_extents", "pipe_conduits", "pipe_nodes"}
    if is_2d:
        default_kinds.update({"mesh_areas", "mesh_cells", "breaklines", "refinement_regions"})
    else:
        default_kinds.update({"centerlines", "river_centerlines", "river_reaches"})

    for layer in primary_layers:
        if layer.get("kind") in default_kinds:
            layer["visible"] = True


def _geometry_display_label(geom_id: str, geom_title: Any = None) -> str:
    """Return a compact RASMapper-style geometry label."""

    normalized = str(geom_id or "").strip().lower()
    number = normalized[1:] if normalized.startswith("g") else normalized
    label = f"Geometry {number or normalized}"
    title = str(geom_title or "").strip()
    return f"{label} - {title}" if title else label
