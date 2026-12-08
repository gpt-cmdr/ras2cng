"""
Project-level orchestration for ras2cng.

Provides:
- inspect_project(): Discover project structure without extraction
- archive_project(): Full project archive (geometry, optionally results + terrain)
- export_project_metadata(): Export RasPrj dataframes to plain Parquet
"""

from __future__ import annotations

import json
import gc
import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional, Sequence

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from ras_commander import init_ras_project

from ras2cng.results import export_all_variables

from rich.console import Console
from rich.table import Table

from ras2cng.catalog import (
    Manifest,
    ManifestGeomEntry,
    ManifestLayer,
    ManifestPlanEntry,
    ManifestResultVariable,
    ManifestTerrainEntry,
    ManifestTerrainModificationEntry,
    ManifestTerrainSourceEntry,
    PYTHON_PATH_SCHEMA_VERSION,
)
from ras2cng.cog import atomic_output
from ras2cng.geometry import (
    export_all_hdf_layers,
    export_all_text_layers,
    merge_all_layers,
)

console = Console()
logger = logging.getLogger(__name__)

VALID_RESULTS_LAYOUTS = {"plan", "variable"}
VALID_RESULTS_GEOMETRY_MODES = {"polygon", "point", "none"}
_STEADY_RESULT_JOIN_COLUMNS = {"River": "river", "Reach": "reach", "RS": "node_id"}


def _steady_results_requested(result_variables: Optional[Sequence[str]]) -> bool:
    """Return whether a steady cross-section result table was requested."""
    if not result_variables:
        return True
    requested = {str(value).strip().lower().replace(" ", "_") for value in result_variables}
    return bool(requested & {"steady_cross_sections", "cross_sections"})


def _unsteady_results_requested(result_variables: Optional[Sequence[str]]) -> bool:
    """Return whether an unsteady cross-section result table was requested."""
    if not result_variables:
        return True
    requested = {str(value).strip().lower().replace(" ", "_") for value in result_variables}
    return bool(requested & {"unsteady_cross_sections", "cross_sections"})


# ---------------------------------------------------------------------------
# Project discovery
# ---------------------------------------------------------------------------

def resolve_project_path(path: Path) -> tuple[Path, Path]:
    """Return (project_dir, prj_file) from either a .prj file or a directory.

    ras-commander's init_ras_project accepts either, so we just validate here.
    """
    path = Path(path)
    if path.is_file() and path.suffix.lower() == ".prj":
        return path.parent, path
    elif path.is_dir():
        # Let ras-commander find the .prj; we just need the folder
        prj_files = list(path.glob("*.prj"))
        if not prj_files:
            raise FileNotFoundError(f"No .prj file found in {path}")
        if len(prj_files) > 1:
            raise ValueError(
                f"Multiple .prj files found in {path}: {[p.name for p in prj_files]}. "
                "Pass the specific .prj file instead of the directory."
            )
        return path, prj_files[0]
    else:
        raise ValueError(f"Not a .prj file or directory: {path}")


# ---------------------------------------------------------------------------
# Inspect
# ---------------------------------------------------------------------------

@dataclass
class GeomFileInfo:
    geom_id: str           # e.g. "g01"
    geom_number: str       # e.g. "01"
    hdf_path: Optional[Path]
    text_path: Optional[Path]
    hdf_exists: bool
    text_exists: bool
    geom_title: str = ""
    has_2d_mesh: bool = False
    has_1d_xs: bool = False


@dataclass
class PlanFileInfo:
    plan_id: str           # e.g. "p01"
    plan_number: str       # e.g. "01"
    plan_title: str
    geom_number: Optional[str]
    flow_id: Optional[str]
    hdf_path: Optional[Path]
    hdf_exists: bool
    completed: Optional[bool] = None


@dataclass
class TerrainFileInfo:
    """Detailed terrain layer information from rasmap."""
    name: str
    hdf_path: Optional[Path] = None
    hdf_exists: bool = False
    tif_files: list[Path] = field(default_factory=list)
    crs: Optional[str] = None
    resolution: Optional[str] = None       # e.g. "50.0 x 50.0"
    total_size_mb: float = 0.0
    #: Stored vs active modifications in this project
    #: (``ras2cng.terrain.TerrainModificationStatus.to_dict()``), or None.
    modifications: Optional[dict] = None


@dataclass
class ProjectInfo:
    name: str
    prj_file: Path
    project_dir: Path
    crs: Optional[str]
    units: str
    geom_files: list[GeomFileInfo] = field(default_factory=list)
    plan_files: list[PlanFileInfo] = field(default_factory=list)
    terrain_files: list[Path] = field(default_factory=list)
    ras_version: Optional[str] = None
    terrain_details: list[TerrainFileInfo] = field(default_factory=list)
    rasmap_path: Optional[Path] = None


def inspect_project(project_path: Path) -> ProjectInfo:
    """Discover HEC-RAS project structure without extracting any data.

    Args:
        project_path: Path to .prj file or project directory

    Returns:
        ProjectInfo with geometry files, plan files, and terrain discovered
    """
    project_dir, prj_file = resolve_project_path(Path(project_path))

    # Initialize with load_results_summary=False for speed (we just want structure)
    ras = init_ras_project(project_dir, ras_object="new", load_results_summary=False)

    # Detect CRS from a geometry HDF if available
    crs = _detect_project_crs(ras)

    # Build geometry file list
    geom_files: list[GeomFileInfo] = []
    if ras.geom_df is not None and not ras.geom_df.empty:
        for _, row in ras.geom_df.iterrows():
            geom_num = str(row.get("geom_number", "")).zfill(2)
            hdf_p = Path(str(row["hdf_path"])) if row.get("hdf_path") else None
            text_p = Path(str(row["full_path"])) if row.get("full_path") else None
            geom_files.append(GeomFileInfo(
                geom_id=f"g{geom_num}",
                geom_number=geom_num,
                hdf_path=hdf_p,
                text_path=text_p,
                hdf_exists=hdf_p.exists() if hdf_p else False,
                text_exists=text_p.exists() if text_p else False,
                geom_title=str(row.get("geom_title") or ""),
                has_2d_mesh=bool(row.get("has_2d_mesh", False)),
                has_1d_xs=bool(row.get("has_1d_xs", False)),
            ))

    # Build plan file list
    plan_files: list[PlanFileInfo] = []
    if ras.plan_df is not None and not ras.plan_df.empty:
        for _, row in ras.plan_df.iterrows():
            plan_num = str(row.get("plan_number", "")).zfill(2)
            geom_num = str(row.get("geometry_number", "")).zfill(2) if row.get("geometry_number") else None
            unsteady = row.get("unsteady_number")
            flow_num = str(unsteady).zfill(2) if unsteady else None
            hdf_p = project_dir / f"{ras.project_name}.p{plan_num}.hdf"
            plan_files.append(PlanFileInfo(
                plan_id=f"p{plan_num}",
                plan_number=plan_num,
                plan_title=str(row.get("Plan Title", row.get("plan_title", ""))),
                geom_number=geom_num,
                flow_id=f"u{flow_num}" if flow_num else None,
                hdf_path=hdf_p,
                hdf_exists=hdf_p.exists(),
            ))

    # Detect RAS version from plan_df
    ras_version = _detect_ras_version(ras)

    # Detect rasmap
    rasmap_path = None
    rasmap_files = list(project_dir.glob("*.rasmap"))
    if rasmap_files:
        rasmap_path = rasmap_files[0]

    # Discover terrain files (legacy flat list, deduplicate for case-insensitive FS)
    terrain_dir_path = project_dir / "Terrain"
    if terrain_dir_path.exists():
        terrain_files = sorted(set(
            list(terrain_dir_path.glob("*.tif")) + list(terrain_dir_path.glob("*.TIF"))
        ))
    else:
        terrain_files = []

    # Discover detailed terrain info
    terrain_details = _discover_terrain_details(ras, project_dir)

    # Populate plan completed status from results_df if available
    if ras.plan_df is not None and not ras.plan_df.empty:
        try:
            ras_with_results = init_ras_project(project_dir, ras_object="new", load_results_summary=True)
            if ras_with_results.results_df is not None and not ras_with_results.results_df.empty:
                for pf in plan_files:
                    mask = ras_with_results.results_df["plan_number"].astype(str).str.zfill(2) == pf.plan_number
                    if mask.any():
                        pf.completed = bool(ras_with_results.results_df.loc[mask, "completed"].iloc[0])
        except Exception:
            pass

    return ProjectInfo(
        name=ras.project_name,
        prj_file=prj_file,
        project_dir=project_dir,
        crs=crs,
        units=_detect_units(project_dir, prj_file),
        geom_files=geom_files,
        plan_files=plan_files,
        terrain_files=sorted(set(terrain_files)),
        ras_version=ras_version,
        terrain_details=terrain_details,
        rasmap_path=rasmap_path,
    )


def print_project_info(info: ProjectInfo, as_json: bool = False) -> None:
    """Print ProjectInfo to console as rich table or JSON."""
    if as_json:
        import json
        data = {
            "project": {
                "name": info.name,
                "prj_file": str(info.prj_file),
                "crs": info.crs,
                "units": info.units,
                "ras_version": info.ras_version,
                "rasmap": str(info.rasmap_path) if info.rasmap_path else None,
            },
            "geometry_files": [
                {
                    "geom_id": g.geom_id,
                    "hdf_exists": g.hdf_exists,
                    "text_exists": g.text_exists,
                    "has_2d_mesh": g.has_2d_mesh,
                    "has_1d_xs": g.has_1d_xs,
                }
                for g in info.geom_files
            ],
            "plan_files": [
                {
                    "plan_id": p.plan_id,
                    "plan_title": p.plan_title,
                    "geom_number": p.geom_number,
                    "flow_id": p.flow_id,
                    "hdf_exists": p.hdf_exists,
                    "completed": p.completed,
                }
                for p in info.plan_files
            ],
            "terrain_files": [str(t) for t in info.terrain_files],
            "terrain_details": [
                {
                    "name": td.name,
                    "hdf_path": str(td.hdf_path) if td.hdf_path else None,
                    "hdf_exists": td.hdf_exists,
                    "tif_count": len(td.tif_files),
                    "crs": td.crs,
                    "resolution": td.resolution,
                    "total_size_mb": round(td.total_size_mb, 2),
                    "modifications": _modification_summary(td.modifications),
                }
                for td in info.terrain_details
            ],
        }
        console.print_json(json.dumps(data, indent=2))
        return

    console.print(f"\n[bold]Project:[/bold] {info.name}")
    console.print(f"  PRJ file    : {info.prj_file.name}")
    console.print(f"  RAS version : {info.ras_version or 'Unknown'}")
    console.print(f"  CRS         : {info.crs or 'Unknown'}")
    console.print(f"  Units       : {info.units}")
    console.print(f"  Rasmap      : {info.rasmap_path.name if info.rasmap_path else 'Not found'}")

    # Geometry table
    geom_table = Table(title="Geometry Files", show_lines=True)
    geom_table.add_column("ID", style="cyan")
    geom_table.add_column("HDF", justify="center")
    geom_table.add_column("Text", justify="center")
    geom_table.add_column("2D Mesh", justify="center")
    geom_table.add_column("1D XS", justify="center")
    for g in info.geom_files:
        geom_table.add_row(
            g.geom_id,
            "Y" if g.hdf_exists else "N",
            "Y" if g.text_exists else "N",
            "Y" if g.has_2d_mesh else "-",
            "Y" if g.has_1d_xs else "-",
        )
    console.print(geom_table)

    # Plan table with Completed column
    plan_table = Table(title="Plan Files", show_lines=True)
    plan_table.add_column("ID", style="cyan")
    plan_table.add_column("Title")
    plan_table.add_column("Geom", justify="center")
    plan_table.add_column("Flow", justify="center")
    plan_table.add_column("HDF Results", justify="center")
    plan_table.add_column("Completed", justify="center")
    for p in info.plan_files:
        completed_str = "-"
        if p.completed is True:
            completed_str = "Y"
        elif p.completed is False:
            completed_str = "N"
        plan_table.add_row(
            p.plan_id,
            p.plan_title or "-",
            f"g{p.geom_number}" if p.geom_number else "-",
            p.flow_id or "-",
            "Y" if p.hdf_exists else "N",
            completed_str,
        )
    console.print(plan_table)

    # Terrain details table
    if info.terrain_details:
        terrain_table = Table(title="Terrain", show_lines=True)
        terrain_table.add_column("Name", style="cyan")
        terrain_table.add_column("HDF", justify="center")
        terrain_table.add_column("TIF Count", justify="center")
        terrain_table.add_column("CRS")
        terrain_table.add_column("Resolution")
        terrain_table.add_column("Size (MB)", justify="right")
        terrain_table.add_column("Mods (active/stored)", justify="center")
        for td in info.terrain_details:
            terrain_table.add_row(
                td.name,
                "Y" if td.hdf_exists else "N",
                str(len(td.tif_files)),
                td.crs or "-",
                td.resolution or "-",
                f"{td.total_size_mb:.1f}" if td.total_size_mb > 0 else "-",
                _modification_cell(td.modifications),
            )
        console.print(terrain_table)
    elif info.terrain_files:
        console.print(f"\n[bold]Terrain:[/bold] {len(info.terrain_files)} raster(s)")
        for t in info.terrain_files:
            console.print(f"  {t.name}")


# ---------------------------------------------------------------------------
# GeoParquet writer with bbox + covering metadata
# ---------------------------------------------------------------------------

def _write_geoparquet(gdf, output_path: Path, *, hilbert: bool = False) -> dict:
    """Write an archive GeoParquet with a GeoParquet 1.1 ``bbox`` covering.

    Delegates to :func:`ras2cng.geoparquet.write_geoparquet`: ZSTD, a nullable
    ``bbox`` struct (``bbox.xmin`` ...) with ``covering`` metadata, rows
    grouped by ``layer`` with a row group ending at every layer boundary, and,
    with ``hilbert=True``, Hilbert order within each layer. terrio's native
    writer is used when installed; otherwise pyarrow writes the identical
    layout. Returns the writer record
    stored in the manifest (``engine``, ``fallback_reason``, ``hilbert``...).
    """
    from ras2cng.geoparquet import write_geoparquet
    from ras2cng.spatial_index import HILBERT_COLUMN

    # With ``hilbert`` the writer also stores the key as ``hilbert_index``, so
    # the spatial-index post-pass does not have to rewrite the file.
    return write_geoparquet(
        gdf,
        output_path,
        layer_column="layer",
        hilbert=hilbert,
        hilbert_column=HILBERT_COLUMN if hilbert else None,
    )


def _report_writer(info: dict, sort: bool) -> None:
    """Print how an archive GeoParquet was written, and any fallback."""
    if not info:
        return
    engine = info.get("engine", "")
    detail = f"    writer: {engine}"
    if sort:
        detail += f", Hilbert: {info.get('hilbert') or 'not applied'}"
    console.print(detail)
    if info.get("fallback_reason"):
        console.print(f"    [yellow]terrio writer not used:[/yellow] {info['fallback_reason']}")
    if sort and info.get("hilbert") == "numpy":
        console.print(
            "    [yellow]Warning:[/yellow] DuckDB spatial unavailable; Hilbert keys came "
            "from the bit-identical NumPy port"
        )


def _report_direct(record: dict) -> None:
    """Print what the direct path wrote natively and what came from Python."""
    python_layers = record.get("python_layers") or {}
    console.print(
        f"    direct: {len(record.get('native_layers') or [])} native, "
        f"{len(python_layers)} Python layer(s); CRS from {record.get('crs_source')}"
    )
    for item in record.get("refused") or []:
        state = "filled from Python" if item.get("filled") else "not readable in Python either"
        console.print(
            f"    [yellow]Engine refused[/yellow] {item.get('layer')}: {state} ({item.get('reason')})"
        )


def _layer_crs_label(parquet_path: Path) -> Optional[str]:
    """The manifest CRS label of a written file: the EPSG code, else the definition."""
    from pyproj import CRS

    from ras2cng.archive_direct import stored_crs

    stored = stored_crs(parquet_path)
    if stored is None:
        return None
    parsed = CRS.from_user_input(stored)
    try:
        epsg = parsed.to_epsg()
        if epsg:
            return f"EPSG:{epsg}"
    except Exception:
        pass
    return str(parsed)


def _geom_parquet(output_dir: Path, manifest: Manifest, geom_num: str) -> Optional[Path]:
    """The archived geometry file a plan joins to, whose CRS its results share."""
    for entry in manifest.geometry:
        if entry.get("geom_id") == f"g{geom_num}" and entry.get("parquet"):
            path = output_dir / entry["parquet"]
            if path.exists():
                return path
    return None


def _frame_has_geometry(frame) -> bool:
    if "geometry" not in getattr(frame, "columns", []):
        return False
    try:
        return frame.geometry.name == "geometry"
    except Exception:
        return False


def _write_result_frame(frame, output_path: Path, *, hilbert: bool = False) -> dict:
    """Write either GeoParquet or plain Parquet depending on geometry presence."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if _frame_has_geometry(frame):
        return _write_geoparquet(frame, output_path, hilbert=hilbert)
    frame.to_parquet(output_path, compression="zstd", index=False)
    return {}


def _result_join_metadata(frame) -> tuple[str, str]:
    """Return the result key column and matching geometry layer filter."""
    if "face_id" in frame.columns and frame["face_id"].notna().any():
        return "face_id", "mesh_faces"
    if "cell_id" in frame.columns and frame["cell_id"].notna().any():
        return "cell_id", "mesh_cells"
    return "", ""


# ---------------------------------------------------------------------------
# Project metadata export
# ---------------------------------------------------------------------------

_STRING_MAP = pa.map_(pa.string(), pa.string())

# Dict-valued metadata columns whose keys vary from row to row (for example
# ``rasmap_field_errors``: failed RASMapper field -> error message).  They are
# written as Parquet MAP<string, string>, not STRUCT, so the archive schema does
# not depend on which fields happened to fail, and an empty mapping is
# representable (a struct with no children cannot be written to Parquet).
_PROJECT_METADATA_MAP_COLUMNS = frozenset({"rasmap_field_errors"})


def _string_map_array(values: pd.Series) -> pa.Array:
    """Convert a column of ``dict``/null values to a MAP<string, string> array."""
    items = []
    for value in values:
        if isinstance(value, dict):
            items.append(list(value.items()))
        elif value is None or (isinstance(value, float) and pd.isna(value)):
            items.append(None)
        else:
            raise TypeError(
                f"Column {values.name!r} holds a {type(value).__name__}; "
                "expected a dict or null"
            )
    return pa.array(items, type=_STRING_MAP)


def _project_metadata_table(frame: pd.DataFrame) -> pa.Table:
    """Build the Arrow table for the project metadata Parquet.

    Dict-valued columns are inferred by pyarrow as STRUCTs and written as real
    Parquet structs (e.g. ``current_settings``).  Two cases are converted to
    MAP<string, string> instead: the known variable-key columns in
    ``_PROJECT_METADATA_MAP_COLUMNS``, and any column inferred as a struct with
    no children (every value is ``{}`` or null), which Parquet cannot store.
    """
    table = pa.Table.from_pandas(frame, preserve_index=False)
    for index, column in enumerate(table.schema):
        empty_struct = pa.types.is_struct(column.type) and column.type.num_fields == 0
        if column.name in _PROJECT_METADATA_MAP_COLUMNS or empty_struct:
            table = table.set_column(
                index,
                pa.field(column.name, _STRING_MAP),
                _string_map_array(frame[column.name]),
            )
    return table


def export_project_metadata(ras, output_path: Path) -> Optional[Path]:
    """Export RasPrj dataframes to a single Parquet file with ``_table`` discriminator.

    Reads plan_df, geom_df, flow_df, unsteady_df, boundaries_df, results_df,
    rasmap_df from the RasPrj object and unions them into one DataFrame.

    The file is staged beside ``output_path`` and renamed into place only after
    a complete write, so a failure raises and never leaves an empty or partial
    file.  Returns the written path, or ``None`` when every table is empty and
    nothing was written.
    """
    table_names = [
        "plan_df", "geom_df", "flow_df", "unsteady_df",
        "boundaries_df", "results_df", "rasmap_df",
    ]
    all_dfs: list[pd.DataFrame] = []

    for name in table_names:
        df = getattr(ras, name, None)
        if df is None or (hasattr(df, "empty") and df.empty):
            continue
        df = df.copy()
        df["_table"] = name
        all_dfs.append(df)

    if not all_dfs:
        return None

    merged = pd.concat(all_dfs, ignore_index=True)
    table = _project_metadata_table(merged)
    with atomic_output(output_path) as staged:
        # Own the file handle: when pyarrow fails after opening a path sink it
        # can leave the handle open, which on Windows blocks deleting the partial.
        with open(staged, "wb") as sink:
            pq.write_table(table, sink, compression="zstd")
    return output_path


# ---------------------------------------------------------------------------
# Archive
# ---------------------------------------------------------------------------

def archive_project(
    project_path: Path,
    output_dir: Path,
    *,
    include_results: bool = False,
    include_terrain: bool = False,
    include_plan_geometry: bool = False,
    plans: Optional[list[str]] = None,
    skip_errors: bool = True,
    sort: bool = True,
    result_variables: Optional[Sequence[str]] = None,
    results_layout: str = "plan",
    results_geometry: str = "polygon",
    include_auxiliary_results: bool = True,
    map_results: bool = False,
    consolidate_terrain: bool = False,
    terrain_target_resolutions: Optional[dict[str, float]] = None,
    render_mode: Optional[str] = None,
    ras_version: Optional[str] = None,
    rasprocess_path: Optional[Path] = None,
    crs: Optional[str] = None,
    archive_engine: Optional[str] = None,
    simplify_tolerance_ft: Optional[float] = None,
    accelerator: Optional[str] = None,
) -> Manifest:
    """Archive a HEC-RAS project to consolidated GeoParquet files.

    Produces one parquet per geometry source file and one per plan, plus a
    project metadata parquet. All geometry layers are merged into a single
    file with a ``layer`` discriminator column.

    Args:
        project_path: Path to .prj file or project directory
        output_dir: Archive root directory (created if needed)
        include_results: If True, export plan results summary variables
        include_terrain: If True, convert terrain TIFFs to Cloud Optimized GeoTIFF
        include_plan_geometry: If True (and include_results=True), also extract the
            geometry copy embedded in each plan HDF
        plans: Restrict results export to specific plan IDs (e.g. ["p01", "p02"]).
            None = all plans with .hdf results
        skip_errors: If True, log and continue past per-layer extraction errors
        sort: If True (default), apply Hilbert spatial sort within each layer
        result_variables: Restrict results to selected summary variable names/slugs.
            None = all available variables.
        results_layout: "plan" keeps the legacy one parquet per plan layout.
            "variable" writes results/{plan_id}/{variable}.parquet one variable
            at a time, which is safer for large 2D models.
        results_geometry: "polygon" joins results to mesh-cell polygons,
            "point" keeps ras-commander result points, and "none" writes
            attribute-only tables keyed by mesh_name/cell_id or face_id.
        include_auxiliary_results: Export reference, structure, pump, pipe,
            and other non-mesh raw result summaries with geometry join metadata.
        map_results: If True, generate result rasters via RasProcess after export
        consolidate_terrain: If True, merge terrains into single COG
        terrain_target_resolutions: Explicit output cell size by named terrain,
            required for any terrain whose TIFF members have mixed resolutions.
        render_mode: Water surface render mode: "horizontal", "sloping", or "slopingPretty"
        ras_version: HEC-RAS version for RasProcess mapping
        rasprocess_path: Path to RasProcess.exe (required on Linux/Wine)
        crs: Validated project CRS override when it is absent from source HDF files
        archive_engine: ``auto``, ``prefer-native``, ``native`` or ``python``
            (default: ``RAS2CNG_ARCHIVE_ENGINE``, else ``auto``). See
            :mod:`ras2cng.archive_direct`.
        simplify_tolerance_ft: Opt-in Douglas-Peucker tolerance in feet for the
            polygons of the geometry layers (never ``mesh_cells``/``mesh_faces``),
            converted to the CRS units; recorded in each geometry entry's
            ``simplification``. Default None: the archive keeps every vertex.
            See :mod:`ras2cng.simplify`.

    Returns:
        Manifest: The completed project manifest (also written to output_dir/manifest.json)
    """
    project_path = Path(project_path)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    if results_layout not in VALID_RESULTS_LAYOUTS:
        raise ValueError(f"Unsupported results_layout: {results_layout}. Expected one of {sorted(VALID_RESULTS_LAYOUTS)}")
    if results_geometry not in VALID_RESULTS_GEOMETRY_MODES:
        raise ValueError(
            f"Unsupported results_geometry: {results_geometry}. "
            f"Expected one of {sorted(VALID_RESULTS_GEOMETRY_MODES)}"
        )

    from ras2cng.accelerator import (
        AcceleratorUnavailableError,
        resolve_accelerator,
        uma_memory_budget_mib,
    )

    resolved_accelerator = resolve_accelerator(accelerator)
    memory_budget = uma_memory_budget_mib()

    from ras2cng.archive_direct import (
        DirectArchiveRequired,
        fallback_text,
        options_reason,
        plan_options_reason,
        read_mesh_cells,
        resolve_engine,
        write_geometry,
        write_plan,
    )

    engine = resolve_engine(archive_engine)
    geometry_off = options_reason(sort=sort) if engine.active else None
    plan_off = (
        geometry_off or plan_options_reason(results_layout=results_layout, results_geometry=results_geometry)
        if engine.active and include_results
        else None
    )
    if engine.strict and (geometry_off or plan_off):
        raise DirectArchiveRequired(f"RAS2CNG_ARCHIVE_ENGINE=native: {geometry_off or plan_off}")

    project_dir, prj_file = resolve_project_path(project_path)
    console.print(f"\n[bold cyan]ras2cng archive[/bold cyan] -> {output_dir}")
    console.print(f"  Project : {prj_file.name}")

    ras = init_ras_project(project_dir, ras_object="new", load_results_summary=include_results)

    crs = crs or _detect_project_crs(ras)
    units = _detect_units(project_dir, prj_file)

    plan_count = len(ras.plan_df) if ras.plan_df is not None else 0
    geom_count = len(ras.geom_df) if ras.geom_df is not None else 0

    manifest = Manifest.create(
        project_name=ras.project_name,
        prj_file=prj_file,
        source_path=project_dir,
        archive_path=output_dir,
        crs=crs,
        units=units,
        plan_count=plan_count,
        geom_count=geom_count,
    )
    if not engine.active:
        manifest.schema_version = PYTHON_PATH_SCHEMA_VERSION

    accelerator_stages: dict[str, dict] = {}

    # -----------------------------------------------------------------
    # Step 1: Export geometry from all geometry files (consolidated)
    # -----------------------------------------------------------------
    console.print(f"\n[bold]Geometry:[/bold] {geom_count} file(s)")

    mesh_cells_by_geom: dict[str, object] = {}  # geom_number -> mesh_cells GeoDataFrame
    # geom_number -> file holding mesh_cells. The direct path keeps no frame; a
    # plan that has to join in Python reads the layer back from this file.
    mesh_cells_files: dict[str, Path] = {}

    def mesh_cells_for(number: str):
        if number not in mesh_cells_by_geom and number in mesh_cells_files:
            mesh_cells_by_geom[number] = read_mesh_cells(mesh_cells_files[number])
        return mesh_cells_by_geom.get(number)

    if ras.geom_df is not None and not ras.geom_df.empty:
        for _, row in ras.geom_df.iterrows():
            geom_num = str(row.get("geom_number", "")).zfill(2)
            geom_id = f"g{geom_num}"

            # Which plans use this geometry?
            plans_using = []
            if ras.plan_df is not None and not ras.plan_df.empty and "geometry_number" in ras.plan_df.columns:
                mask = ras.plan_df["geometry_number"].astype(str).str.zfill(2) == geom_num
                plans_using = [f"p{n.zfill(2)}" for n in ras.plan_df.loc[mask, "plan_number"].tolist()]

            # Resolve paths
            hdf_p = Path(str(row["hdf_path"])) if row.get("hdf_path") else None
            text_p = Path(str(row["full_path"])) if row.get("full_path") else None
            hdf_path = hdf_p if hdf_p and hdf_p.exists() else None
            text_path = text_p if text_p and text_p.exists() else None

            parquet_name = f"{ras.project_name}.g{geom_num}.parquet"
            parquet_path = output_dir / parquet_name

            geom_entry = ManifestGeomEntry(
                geom_id=geom_id,
                source_file=prj_file.parent.name + f"/{ras.project_name}.{geom_id}.hdf",
                file_type="",
                geom_title=str(row.get("geom_title") or ""),
                parquet=parquet_name,
                plans_using=plans_using,
            )
            file_types = []
            geom_simplification: list[dict] = []

            console.print(f"  [{geom_id}] -> {parquet_name}")
            try:
                direct, direct_done = None, False
                if engine.active:
                    if geometry_off:
                        geom_entry.archive = engine.fallback(geometry_off)
                    elif not hdf_path:
                        geom_entry.archive = engine.not_applicable("no geometry HDF")
                    else:
                        try:
                            direct = write_geometry(
                                hdf_path,
                                text_path,
                                parquet_path,
                                project_crs=crs,
                                engine=engine,
                                simplify_tolerance_ft=simplify_tolerance_ft,
                                simplification=geom_simplification,
                            )
                            direct_done = True
                        except DirectArchiveRequired:
                            raise
                        except Exception as exc:
                            geom_entry.archive = engine.fallback(fallback_text(exc))
                            console.print(
                                f"    [yellow]Direct path not used:[/yellow] "
                                f"{geom_entry.archive['fallback_reason']}"
                            )
                if direct is not None:
                    geom_entry.geoparquet = direct.geoparquet
                    geom_entry.archive = direct.archive
                    _report_writer(geom_entry.geoparquet, sort)
                    _report_direct(direct.archive)
                    file_types.append("hdf")
                    if any(layer["layer"].endswith("_text") for layer in direct.layers):
                        file_types.append("text")
                    layer_crs = _layer_crs_label(parquet_path)
                    for layer in direct.layers:
                        geom_entry.add_layer(ManifestLayer(
                            layer=layer["layer"],
                            filter_value=layer["layer"],
                            rows=layer["rows"],
                            geometry_type=layer["geometry_type"],
                            crs=layer_crs,
                        ))
                        if layer["layer"] == "mesh_cells":
                            mesh_cells_files[geom_num] = parquet_path
                    geom_entry.size_bytes = parquet_path.stat().st_size

                # The writer applies the Hilbert order (natively when terrio
                # is installed), so the layers are not sorted twice.
                merged_gdf = None if direct_done else merge_all_layers(
                    hdf_path=hdf_path,
                    text_path=text_path,
                    sort=False,
                )
                if merged_gdf is not None and len(merged_gdf) > 0:
                    if merged_gdf.crs is None and crs:
                        merged_gdf = merged_gdf.set_crs(crs)
                    if simplify_tolerance_ft:
                        from ras2cng.simplify import simplify_layers

                        merged_gdf, geom_simplification[:] = simplify_layers(
                            merged_gdf, tolerance_ft=simplify_tolerance_ft, fallback_crs=crs
                        )
                    if hdf_path:
                        file_types.append("hdf")
                    if text_path:
                        # Check if any text layers were actually extracted
                        text_layers = merged_gdf[merged_gdf["layer"].str.endswith("_text")]
                        if len(text_layers) > 0:
                            file_types.append("text")

                    geom_entry.geoparquet = _write_geoparquet(
                        merged_gdf, parquet_path, hilbert=sort
                    )
                    _report_writer(geom_entry.geoparquet, sort)

                    # Build layer metadata for manifest
                    for layer_val in merged_gdf["layer"].unique():
                        layer_subset = merged_gdf[merged_gdf["layer"] == layer_val]
                        geom_type = layer_subset.geometry.geom_type.iloc[0] if len(layer_subset) > 0 else "Unknown"
                        layer_crs = str(layer_subset.crs) if layer_subset.crs else None
                        if layer_subset.crs:
                            try:
                                epsg = layer_subset.crs.to_epsg()
                                if epsg:
                                    layer_crs = f"EPSG:{epsg}"
                            except Exception:
                                pass
                        geom_entry.add_layer(ManifestLayer(
                            layer=layer_val,
                            filter_value=layer_val,
                            rows=len(layer_subset),
                            geometry_type=geom_type,
                            crs=layer_crs,
                        ))

                    geom_entry.size_bytes = parquet_path.stat().st_size

                    # Extract mesh_cells subset for results join
                    mc_mask = merged_gdf["layer"] == "mesh_cells"
                    if mc_mask.any():
                        mc_gdf = merged_gdf[mc_mask].drop(columns=["layer"]).copy()
                        import geopandas as gpd
                        mesh_cells_by_geom[geom_num] = gpd.GeoDataFrame(
                            mc_gdf, geometry="geometry"
                        )

            except DirectArchiveRequired:
                raise
            except Exception as e:
                console.print(f"  [yellow]Warning:[/yellow] Geometry extraction failed for {geom_id}: {e}")
                if not skip_errors:
                    raise

            if geom_simplification:
                from ras2cng.simplify import METHOD

                geom_entry.simplification = {
                    "method": METHOD,
                    "tolerance_ft": float(simplify_tolerance_ft),
                    "layers": geom_simplification,
                }
            geom_entry.file_type = "+".join(file_types) if file_types else "unknown"
            if file_types:
                manifest.add_geom_entry(geom_entry)

    # -----------------------------------------------------------------
    # Step 2: Terrain conversion (opt-in)
    # -----------------------------------------------------------------
    if include_terrain:
        tif_files = _archive_terrain_tifs(ras, project_dir)
        if tif_files:
            console.print(f"\n[bold]Terrain:[/bold] {len(tif_files)} raster(s) -> COG")
            cog_out_dir = output_dir / "terrain"
            cog_out_dir.mkdir(parents=True, exist_ok=True)
            cog_names: set[str] = set()
            from ras2cng.cog import TERRAIN_CREATION_OPTIONS, area_matched_cog

            for tif in tif_files:
                cog_path = _terrain_cog_path(tif, cog_out_dir, cog_names)
                try:
                    # Terrain is continuous, but it still carries a nodata
                    # footprint, and `average` marks a coarse cell valid when any
                    # sub-cell is -- so the terrain edge creeps outward one coarse
                    # cell per overview level.  Measured on an irregular footprint:
                    # 100.2% / 100.5% / 101.1% against 100.0% area-matched.  Going
                    # through the shared builder also drops the dependency on a
                    # system gdal_translate new enough to have the COG driver, and
                    # falls back gracefully (with the reason tagged) on terrains
                    # past the in-memory ceiling.
                    report = area_matched_cog(
                        tif,
                        cog_path,
                        predictor="YES",
                        scratch_dir=cog_out_dir,
                        creation_options=TERRAIN_CREATION_OPTIONS,
                        accelerator=resolved_accelerator,
                    )
                    stage_entry: dict[str, object] = {
                        "requested": resolved_accelerator,
                        "active": report.accelerator,
                        "adapter": report.gpu_adapter,
                        "backend": report.gpu_backend,
                    }
                    if report.accelerator_fallback_reason:
                        stage_entry["fallback_reason"] = report.accelerator_fallback_reason
                    accelerator_stages[f"terrain_cog:{cog_path.relative_to(output_dir).as_posix()}"] = stage_entry
                    terrain_crs = _tif_crs(tif)
                    manifest.add_terrain_entry(ManifestTerrainEntry(
                        source_file=_terrain_source_file(tif, project_dir),
                        cog_file=cog_path.relative_to(output_dir).as_posix(),
                        size_bytes=cog_path.stat().st_size,
                        crs=terrain_crs,
                    ))
                    console.print(f"  {tif.name} -> {cog_path.name}")
                except AcceleratorUnavailableError:
                    raise
                except Exception as e:
                    console.print(f"  [yellow]Warning:[/yellow] COG conversion failed for {tif.name}: {e}")
                    if not skip_errors:
                        raise
        else:
            console.print("\n[bold]Terrain:[/bold] No TIFF terrain sources found")

    if include_terrain or consolidate_terrain:
        from ras2cng.terrain import (
            discover_terrains,
            export_terrain_modifications,
            export_terrain_source_footprints,
        )

        for terrain in discover_terrains(project_path):
            terrain_slug = re.sub(r"[^a-z0-9]+", "-", terrain.name.lower()).strip("-") or "terrain"
            if terrain.tif_files:
                source_path = (
                    output_dir / "terrain" / "sources" / terrain_slug /
                    "terrain_source_footprints.parquet"
                )
                try:
                    export_terrain_source_footprints(
                        terrain.tif_files,
                        source_path,
                        out_crs=manifest.project.get("crs"),
                    )
                    metadata = _parquet_meta(source_path)
                    manifest.add_terrain_source_entry(
                        ManifestTerrainSourceEntry(
                            terrain_name=terrain.name,
                            layers=[
                                {
                                    "layer": "terrain_source_footprints",
                                    "parquet": source_path.relative_to(output_dir).as_posix(),
                                    "rows": metadata["rows"],
                                    "geometry_type": metadata["geometry_type"],
                                    "crs": metadata["crs"],
                                }
                            ],
                        )
                    )
                except Exception as e:
                    console.print(
                        f"  [yellow]Warning:[/yellow] Terrain source footprints failed for "
                        f"{terrain.name}: {e}"
                    )
                    if not skip_errors:
                        raise

            if not terrain.hdf_path or not terrain.hdf_path.is_file():
                continue
            modification_dir = output_dir / "terrain" / "modifications" / terrain_slug
            try:
                written = export_terrain_modifications(
                    terrain.hdf_path,
                    modification_dir,
                    crs=manifest.project.get("crs"),
                )
                if not written:
                    continue
                layers = []
                for layer_name, path in written.items():
                    metadata = _parquet_meta(path)
                    layers.append(
                        {
                            "layer": layer_name,
                            "parquet": path.relative_to(output_dir).as_posix(),
                            "rows": metadata["rows"],
                            "geometry_type": metadata["geometry_type"],
                            "crs": metadata["crs"],
                        }
                    )
                status = terrain.modifications or {}
                manifest.add_terrain_modification_entry(
                    ManifestTerrainModificationEntry(
                        terrain_name=terrain.name,
                        source_hdf=str(terrain.hdf_path),
                        layers=layers,
                        stored_modifications=list(status.get("stored") or []),
                        active_modifications=list(status.get("active") or []),
                        inactive_modifications=list(status.get("inactive") or []),
                        activation_basis=status.get("basis"),
                    )
                )
            except Exception as e:
                console.print(
                    f"  [yellow]Warning:[/yellow] Terrain modifications failed for "
                    f"{terrain.name}: {e}"
                )
                if not skip_errors:
                    raise

    # -----------------------------------------------------------------
    # Step 3: Plan results (opt-in)
    # -----------------------------------------------------------------
    if include_results:
        from ras2cng.results import (
            STEADY_CROSS_SECTION_RESULT_VARIABLE,
            UNSTEADY_CROSS_SECTION_RESULT_VARIABLE,
            extract_auxiliary_result_tables,
            extract_steady_cross_section_results,
            extract_unsteady_cross_section_results,
            extract_results_variable,
            merge_all_variables,
            result_variable_slug,
            selected_summary_variables,
        )

        plan_filter = set(plans) if plans else None
        plan_rows = ras.plan_df if ras.plan_df is not None and not ras.plan_df.empty else []

        console.print(
            f"\n[bold]Results:[/bold] {len(plan_rows)} plan(s) in project "
            f"(layout={results_layout}, geometry={results_geometry})"
        )

        for _, row in (plan_rows.iterrows() if hasattr(plan_rows, "iterrows") else []):
            plan_num = str(row.get("plan_number", "")).zfill(2)
            plan_id = f"p{plan_num}"

            if plan_filter and plan_id not in plan_filter:
                continue

            plan_hdf = project_dir / f"{ras.project_name}.p{plan_num}.hdf"
            if not plan_hdf.exists():
                console.print(f"  [{plan_id}] No HDF results - skipping")
                continue

            geom_num = str(row.get("geometry_number", "")).zfill(2)
            unsteady = row.get("unsteady_number")
            flow_id = f"u{str(unsteady).zfill(2)}" if unsteady else None
            mesh_cells_gdf = None

            # Determine completed status from results_df if available
            completed = None
            if ras.results_df is not None and not ras.results_df.empty:
                mask = ras.results_df["plan_number"] == row["plan_number"]
                if mask.any():
                    completed = bool(ras.results_df.loc[mask, "completed"].iloc[0])

            parquet_name = f"{ras.project_name}.p{plan_num}.parquet"
            parquet_path = output_dir / parquet_name
            plan_parquet = parquet_name if results_layout == "plan" else ""

            plan_entry = ManifestPlanEntry(
                plan_id=plan_id,
                plan_title=str(row.get("Plan Title", row.get("plan_title", ""))),
                geom_id=f"g{geom_num}",
                flow_id=flow_id,
                hdf_exists=True,
                completed=bool(completed) if completed is not None else True,
                parquet=plan_parquet,
                layout=results_layout,
                geometry_mode=results_geometry,
            )

            console.print(f"  [{plan_id}] -> {parquet_name if results_layout == 'plan' else f'results/{plan_id}/'}")
            try:
                steady_results = extract_steady_cross_section_results(plan_hdf)
                has_steady_results = not steady_results.empty
                if has_steady_results:
                    if _steady_results_requested(result_variables):
                        steady_results["layer"] = STEADY_CROSS_SECTION_RESULT_VARIABLE
                        if results_layout == "variable":
                            variable_rel = Path("results") / plan_id / f"{STEADY_CROSS_SECTION_RESULT_VARIABLE}.parquet"
                            variable_path = output_dir / variable_rel
                            _write_result_frame(steady_results, variable_path)
                            result_parquet = variable_rel.as_posix()
                        else:
                            _write_result_frame(steady_results, parquet_path)
                            result_parquet = parquet_name

                        size_bytes = (output_dir / result_parquet).stat().st_size
                        plan_entry.geometry_mode = "none"
                        plan_entry.add_variable(ManifestResultVariable(
                            variable=STEADY_CROSS_SECTION_RESULT_VARIABLE,
                            filter_value=STEADY_CROSS_SECTION_RESULT_VARIABLE,
                            rows=len(steady_results),
                            parquet=result_parquet,
                            geometry_mode="none",
                            geometry_filter="cross_sections",
                            join_columns=_STEADY_RESULT_JOIN_COLUMNS,
                            profile_column="profile",
                            source="Raw HEC-RAS HDF steady cross-section result values",
                            size_bytes=size_bytes,
                        ))
                        plan_entry.size_bytes = size_bytes
                    del steady_results
                    gc.collect()
                else:
                    unsteady_results = extract_unsteady_cross_section_results(plan_hdf)
                    if (
                        not unsteady_results.empty
                        and _unsteady_results_requested(result_variables)
                    ):
                        unsteady_results["layer"] = UNSTEADY_CROSS_SECTION_RESULT_VARIABLE
                        variable_rel = (
                            Path("results")
                            / plan_id
                            / f"{UNSTEADY_CROSS_SECTION_RESULT_VARIABLE}.parquet"
                        )
                        variable_path = output_dir / variable_rel
                        _write_result_frame(unsteady_results, variable_path)
                        size_bytes = variable_path.stat().st_size
                        plan_entry.add_variable(
                            ManifestResultVariable(
                                variable=UNSTEADY_CROSS_SECTION_RESULT_VARIABLE,
                                filter_value=UNSTEADY_CROSS_SECTION_RESULT_VARIABLE,
                                rows=len(unsteady_results),
                                parquet=variable_rel.as_posix(),
                                geometry_mode="none",
                                geometry_filter="cross_sections",
                                join_columns=_STEADY_RESULT_JOIN_COLUMNS,
                                source=(
                                    "Raw HEC-RAS HDF unsteady cross-section "
                                    "summary values"
                                ),
                                size_bytes=size_bytes,
                            )
                        )
                        plan_entry.size_bytes += size_bytes
                    del unsteady_results
                    gc.collect()

                direct_plan = None
                if not has_steady_results and engine.active:
                    direct_off = plan_off or (
                        None
                        if geom_num in mesh_cells_files or geom_num in mesh_cells_by_geom
                        else f"no mesh_cells archived for g{geom_num}"
                    )
                    if direct_off:
                        plan_entry.archive = engine.fallback(direct_off)
                    else:
                        try:
                            direct_plan = write_plan(
                                plan_hdf,
                                parquet_path,
                                selected=selected_summary_variables(plan_hdf, result_variables),
                                crs_from=_geom_parquet(output_dir, manifest, geom_num),
                                project_crs=crs,
                                mesh_cells=lambda number=geom_num: mesh_cells_for(number),
                                engine=engine,
                            )
                        except DirectArchiveRequired:
                            raise
                        except Exception as exc:
                            plan_entry.archive = engine.fallback(fallback_text(exc))
                            console.print(
                                f"    [yellow]Direct path not used:[/yellow] "
                                f"{plan_entry.archive['fallback_reason']}"
                            )
                        else:
                            if direct_plan is None:
                                plan_entry.archive = {
                                    "path": "none",
                                    "fallback_reason": "",
                                    "note": "no summary variables selected",
                                }
                elif engine.active:
                    plan_entry.archive = engine.not_applicable(
                        "steady results are written by the Python path"
                    )
                nothing_to_write = plan_entry.archive.get("path") == "none"
                if direct_plan is None and not nothing_to_write and not has_steady_results:
                    mesh_cells_gdf = (
                        mesh_cells_for(geom_num) if results_geometry == "polygon" else None
                    )

                if direct_plan is not None:
                    plan_entry.geoparquet = direct_plan.geoparquet
                    plan_entry.archive = direct_plan.archive
                    _report_writer(plan_entry.geoparquet, sort)
                    _report_direct(direct_plan.archive)
                    for layer in direct_plan.layers:
                        plan_entry.add_variable(ManifestResultVariable(
                            variable=layer["layer"],
                            filter_value=layer["layer"],
                            rows=layer["rows"],
                            geometry_mode=results_geometry,
                            index_column=layer["index_column"],
                            geometry_filter=layer["geometry_filter"],
                        ))
                    plan_entry.size_bytes = parquet_path.stat().st_size
                elif nothing_to_write:
                    pass
                elif not has_steady_results and results_layout == "variable":
                    selected_variables = selected_summary_variables(plan_hdf, result_variables)
                    for variable in selected_variables:
                        variable_slug = result_variable_slug(variable)
                        variable_rel = Path("results") / plan_id / f"{variable_slug}.parquet"
                        variable_path = output_dir / variable_rel
                        try:
                            frame = extract_results_variable(
                                plan_hdf,
                                variable,
                                mesh_cells_gdf=mesh_cells_gdf,
                                geometry_mode=results_geometry,
                            )
                            if frame is None or len(frame) == 0:
                                continue
                            frame["layer"] = variable_slug
                            _write_result_frame(frame, variable_path)
                            size_bytes = variable_path.stat().st_size
                            index_column, geometry_filter = _result_join_metadata(frame)
                            plan_entry.add_variable(ManifestResultVariable(
                                variable=variable_slug,
                                filter_value=variable_slug,
                                rows=len(frame),
                                parquet=variable_rel.as_posix(),
                                geometry_mode=results_geometry,
                                index_column=index_column,
                                geometry_filter=geometry_filter,
                                size_bytes=size_bytes,
                            ))
                            plan_entry.size_bytes += size_bytes
                        except Exception as e:
                            console.print(f"    [yellow]Warning:[/yellow] Results variable failed for {plan_id}/{variable}: {e}")
                            if not skip_errors:
                                raise
                        finally:
                            try:
                                del frame
                            except UnboundLocalError:
                                pass
                            gc.collect()
                elif not has_steady_results:
                    results_gdf = merge_all_variables(
                        plan_hdf,
                        mesh_cells_gdf=mesh_cells_gdf,
                        variables=result_variables,
                        geometry_mode=results_geometry,
                    )
                    if results_gdf is not None and len(results_gdf) > 0:
                        plan_entry.geoparquet = _write_result_frame(
                            results_gdf, parquet_path, hilbert=sort
                        )
                        _report_writer(plan_entry.geoparquet, sort)

                        for var_name in results_gdf["layer"].unique():
                            var_subset = results_gdf[results_gdf["layer"] == var_name]
                            index_column, geometry_filter = _result_join_metadata(var_subset)
                            plan_entry.add_variable(ManifestResultVariable(
                                variable=var_name,
                                filter_value=var_name,
                                rows=len(var_subset),
                                geometry_mode=results_geometry,
                                index_column=index_column,
                                geometry_filter=geometry_filter,
                            ))

                        plan_entry.size_bytes = parquet_path.stat().st_size
                    del results_gdf
                    gc.collect()
            except DirectArchiveRequired:
                raise
            except Exception as e:
                console.print(f"  [yellow]Warning:[/yellow] Results export failed for {plan_id}: {e}")
                if not skip_errors:
                    raise

            if include_auxiliary_results:
                try:
                    for auxiliary in extract_auxiliary_result_tables(plan_hdf):
                        variable_slug = result_variable_slug(auxiliary.variable)
                        variable_rel = Path("results") / plan_id / f"{variable_slug}.parquet"
                        variable_path = output_dir / variable_rel
                        frame = auxiliary.frame.copy()
                        frame["layer"] = variable_slug
                        _write_result_frame(frame, variable_path)
                        size_bytes = variable_path.stat().st_size
                        plan_entry.add_variable(
                            ManifestResultVariable(
                                variable=variable_slug,
                                filter_value=variable_slug,
                                rows=len(frame),
                                parquet=variable_rel.as_posix(),
                                geometry_mode="none",
                                index_column=auxiliary.index_column,
                                geometry_filter=auxiliary.geometry_filter,
                                join_columns=auxiliary.join_columns,
                                source=auxiliary.source,
                                size_bytes=size_bytes,
                            )
                        )
                        plan_entry.size_bytes += size_bytes
                        del frame
                        gc.collect()
                except Exception as e:
                    console.print(
                        f"    [yellow]Warning:[/yellow] Auxiliary results failed for {plan_id}: {e}"
                    )
                    if not skip_errors:
                        raise

            manifest.add_plan_entry(plan_entry)

            # Optional: geometry copy from plan HDF
            if include_plan_geometry:
                pg_out = output_dir / "plan_geometry" / plan_id
                try:
                    export_all_hdf_layers(plan_hdf, pg_out)
                except Exception as e:
                    console.print(f"  [yellow]Warning:[/yellow] Plan geometry extraction failed for {plan_id}: {e}")
                    if not skip_errors:
                        raise

    # -----------------------------------------------------------------
    # Step 3b: Terrain consolidation (opt-in)
    # -----------------------------------------------------------------
    if consolidate_terrain:
        try:
            from ras2cng.terrain import consolidate_project_terrains

            console.print("\n[bold]Terrain Consolidation:[/bold]")
            terrain_out = output_dir / "terrain"
            horizontal_units = "Meters" if manifest.project.get("units") == "Meters" else "Feet"
            consolidated_paths = consolidate_project_terrains(
                project_path,
                terrain_out,
                target_resolutions=terrain_target_resolutions,
                horizontal_units=horizontal_units,
                accelerator=resolved_accelerator,
            )

            for terrain_source_name, consolidated_path in consolidated_paths.items():
                if not consolidated_path.exists() or consolidated_path.suffix.lower() != ".tif":
                    continue
                from ras2cng.cog import TERRAIN_CREATION_OPTIONS, area_matched_cog

                cog_path = terrain_out / f"{consolidated_path.stem}_cog.tif"
                provenance_path = terrain_out / f"{consolidated_path.stem.removesuffix('_merged')}_terrain-provenance.json"
                try:
                    report = area_matched_cog(
                        consolidated_path,
                        cog_path,
                        predictor="YES",
                        scratch_dir=terrain_out,
                        creation_options=TERRAIN_CREATION_OPTIONS,
                        accelerator=resolved_accelerator,
                    )
                    stage_entry = {
                        "requested": resolved_accelerator,
                        "active": report.accelerator,
                        "adapter": report.gpu_adapter,
                        "backend": report.gpu_backend,
                    }
                    if report.accelerator_fallback_reason:
                        stage_entry["fallback_reason"] = report.accelerator_fallback_reason
                    accelerator_stages[f"consolidate_terrain:{cog_path.relative_to(output_dir).as_posix()}"] = stage_entry
                    terrain_crs = _tif_crs(consolidated_path)
                    provenance = (
                        json.loads(provenance_path.read_text(encoding="utf-8"))
                        if provenance_path.is_file()
                        else {}
                    )
                    if provenance.get("accelerator"):
                        accelerator_stages[f"terrain_merge:{terrain_source_name}"] = provenance["accelerator"]
                    resolution = provenance.get("resolution") or {}
                    manifest.add_terrain_entry(ManifestTerrainEntry(
                        source_file=terrain_source_name,
                        cog_file=cog_path.relative_to(output_dir).as_posix(),
                        size_bytes=cog_path.stat().st_size,
                        crs=terrain_crs,
                        terrain_name=terrain_source_name,
                        source_files=[
                            str(item.get("path", ""))
                            for item in provenance.get("sources", [])
                        ],
                        native_resolutions=[
                            float(value)
                            for value in resolution.get("native_resolutions", [])
                        ],
                        target_resolution=resolution.get("target_resolution"),
                        horizontal_units=resolution.get("horizontal_units", ""),
                        resolution_decision=resolution,
                        provenance_file=(
                            provenance_path.relative_to(output_dir).as_posix()
                            if provenance_path.is_file()
                            else ""
                        ),
                        authoritative=True,
                    ))
                    console.print(f"  {terrain_source_name} -> {cog_path.name}")
                except AcceleratorUnavailableError:
                    raise
                except Exception as e:
                    console.print(
                        f"  [yellow]Warning:[/yellow] COG conversion of "
                        f"{terrain_source_name} failed: {e}"
                    )
                    if not skip_errors:
                        raise
        except AcceleratorUnavailableError:
            raise
        except Exception as e:
            console.print(f"  [yellow]Warning:[/yellow] Terrain consolidation failed: {e}")
            if not skip_errors:
                raise

    # -----------------------------------------------------------------
    # Step 3c: Map generation (opt-in)
    # -----------------------------------------------------------------
    if map_results:
        try:
            from ras2cng.mapping import generate_result_maps
            from ras2cng.catalog import ManifestMapEntry

            console.print("\n[bold]Map Generation:[/bold]")
            plan_filter_list = list(set(plans)) if plans else None
            map_output = output_dir / "maps"

            map_results_list = generate_result_maps(
                project_path,
                map_output,
                plans=plan_filter_list,
                render_mode=render_mode,
                ras_version=ras_version,
                rasprocess_path=rasprocess_path,
                skip_errors=skip_errors,
                accelerator=resolved_accelerator,
            )

            for mr in map_results_list:
                if mr.accelerator:
                    accelerator_stages[f"map_{mr.plan_id}"] = mr.accelerator
                raster_list = []
                for map_type, paths in mr.map_types.items():
                    for p in paths:
                        raster_list.append({
                            "type": map_type,
                            "file": str(p.relative_to(output_dir)) if p.is_relative_to(output_dir) else str(p),
                            "size_bytes": p.stat().st_size if p.exists() else 0,
                        })

                manifest.add_map_entry(ManifestMapEntry(
                    plan_id=mr.plan_id,
                    profile="Max",
                    rasters=raster_list,
                ))
        except AcceleratorUnavailableError:
            raise
        except Exception as e:
            console.print(f"  [yellow]Warning:[/yellow] Map generation failed: {e}")
            if not skip_errors:
                raise

    # -----------------------------------------------------------------
    # Step 4: Project metadata parquet
    # -----------------------------------------------------------------
    meta_parquet_name = f"{ras.project_name}.parquet"
    meta_parquet_path = output_dir / meta_parquet_name
    try:
        if export_project_metadata(ras, meta_parquet_path) is not None:
            manifest.project_parquet = meta_parquet_name
            console.print(f"\n[bold]Metadata:[/bold] {meta_parquet_name}")
    except Exception as e:
        console.print(f"  [yellow]Warning:[/yellow] Project metadata export failed: {e}")
        manifest.add_error("project_metadata", meta_parquet_name, e)
        if not skip_errors:
            raise

    # -----------------------------------------------------------------
    # Step 5: Spatial post-processing
    # -----------------------------------------------------------------
    if sort:
        try:
            from ras2cng.spatial_index import postprocess_archive

            console.print("\n[bold]Spatial index:[/bold] Hilbert sorting and join indexing")
            index_summary = postprocess_archive(
                output_dir,
                manifest=manifest,
                write_manifest=False,
                skip_errors=skip_errors,
            )
            console.print(
                "  indexed "
                f"{index_summary.get('geometry_file_count', 0)} geometry file(s), "
                f"{index_summary.get('result_file_count', 0)} result file(s)"
            )
            if index_summary.get("error_count"):
                console.print(f"  [yellow]Warning:[/yellow] {index_summary['error_count']} spatial index error(s)")
        except Exception as e:
            console.print(f"  [yellow]Warning:[/yellow] Spatial post-processing failed: {e}")
            if not skip_errors:
                raise

    if accelerator_stages or resolved_accelerator != "cpu":
        active_modes = [
            str(stage.get("accelerator") or stage.get("active"))
            for stage in accelerator_stages.values()
            if stage.get("accelerator") or stage.get("active")
        ]
        active = "gpu" if "gpu" in active_modes else "cpu"
        # Pick adapter and backend together from a single stage so summary fields
        # never mix metadata from two different accelerator backends.
        gpu_stage = next(
            (
                stage
                for stage in accelerator_stages.values()
                if (stage.get("accelerator") or stage.get("active")) == "gpu"
                and (stage.get("gpu_adapter") or stage.get("adapter") or stage.get("gpu_backend") or stage.get("backend"))
            ),
            None,
        )
        adapter = (gpu_stage.get("gpu_adapter") or gpu_stage.get("adapter")) if gpu_stage else None
        backend_name = (gpu_stage.get("gpu_backend") or gpu_stage.get("backend")) if gpu_stage else None
        accel_record: dict[str, object] = {
            "requested": resolved_accelerator,
            "accelerator": active,
        }
        if adapter:
            accel_record["gpu_adapter"] = adapter
        if backend_name:
            accel_record["gpu_backend"] = backend_name
        if memory_budget is not None:
            accel_record["max_memory_mib"] = memory_budget
        if accelerator_stages:
            accel_record["stages"] = accelerator_stages
        manifest.accelerator = accel_record

    # -----------------------------------------------------------------
    # Write manifest
    # -----------------------------------------------------------------
    manifest_path = output_dir / "manifest.json"
    manifest.write(manifest_path)
    console.print(f"\n[green]OK[/green] manifest.json written -> {manifest_path}")
    if manifest.errors:
        console.print(
            f"[yellow]Archive completed with {len(manifest.errors)} error(s):[/yellow] {output_dir}"
        )
        for error in manifest.errors:
            console.print(f"  [yellow]-[/yellow] {error['step']} ({error['file']}): {error['error']}")
        console.print()
    else:
        console.print(f"[green]OK[/green] Archive complete: {output_dir}\n")

    return manifest


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _detect_project_crs(ras) -> Optional[str]:
    """Try to detect CRS from the first available geometry HDF."""
    try:
        from ras_commander.hdf import HdfBase
        if ras.geom_df is None or ras.geom_df.empty:
            return None
        for _, row in ras.geom_df.iterrows():
            hdf_p = Path(str(row["hdf_path"])) if row.get("hdf_path") else None
            if hdf_p and hdf_p.exists():
                proj = HdfBase.get_projection(hdf_p)
                if proj:
                    # Try to convert WKT/PROJ string to EPSG code
                    try:
                        from pyproj import CRS
                        epsg = CRS.from_user_input(proj).to_epsg()
                        return f"EPSG:{epsg}" if epsg else proj[:60]
                    except Exception:
                        return proj[:60]
    except Exception:
        pass
    return None


def _detect_units(project_dir: Path, prj_file: Path) -> str:
    """Read project units from .prj file ('English Units' or 'Metric Units')."""
    try:
        text = prj_file.read_text(encoding="utf-8", errors="replace")
        if "English Units" in text:
            return "US Survey Feet"
        if "Metric Units" in text:
            return "Meters"
    except Exception:
        pass
    return "Unknown"


def _parquet_meta(path: Path) -> dict:
    """Read row count, geometry type, and CRS from a parquet file."""
    try:
        import geopandas as gpd
        gdf = gpd.read_parquet(path)
        geom_type = gdf.geometry.geom_type.iloc[0] if len(gdf) > 0 else "Unknown"
        crs_str = gdf.crs.to_epsg() if gdf.crs else None
        crs_out = f"EPSG:{crs_str}" if crs_str else (str(gdf.crs) if gdf.crs else None)
        return {"rows": len(gdf), "geometry_type": geom_type, "crs": crs_out}
    except Exception:
        return {"rows": 0, "geometry_type": "Unknown", "crs": None}


def _tif_crs(tif_path: Path) -> Optional[str]:
    """Get a publishable CRS string from a GeoTIFF.

    Older HEC-RAS terrain TIFFs carry ESRI-flavored WKT that GDAL uses
    correctly but does not identify.  Matching those at a permissive confidence
    is not the answer: a Texas Centric Albers definition in US survey feet has
    no exact EPSG match, and the nearest code is the *metre* variant -- about
    25,000 km of displacement.  An authority code is returned only when the
    linear unit and ellipsoid round-trip; otherwise the verbatim source
    definition is, which is what a consumer needs anyway.
    """
    try:
        import rasterio

        from ras2cng.cog import describe_crs

        with rasterio.open(tif_path) as src:
            if not src.crs:
                return None
            return describe_crs(src.crs)["crs"]
    except Exception:
        return None


def _archive_terrain_tifs(ras, project_dir: Path) -> list[Path]:
    """Collect unique, existing TIFF terrain sources for archive conversion.

    HEC-RAS projects commonly keep rasmap-referenced terrain in ``Terrain/``,
    but example projects can also keep it in directories such as ``External
    Dependencies``.  The detailed rasmap discovery is therefore authoritative
    in addition to the legacy ``Terrain/`` scan.
    """
    terrain_dir = project_dir / "Terrain"
    candidates: list[Path] = []
    if terrain_dir.exists():
        candidates.extend(
            path
            for path in terrain_dir.iterdir()
            if path.is_file() and path.suffix.lower() in {".tif", ".tiff"}
        )

    for terrain in _discover_terrain_details(ras, project_dir):
        candidates.extend(terrain.tif_files)

    unique_sources: dict[Path, Path] = {}
    for source in candidates:
        tif = Path(source)
        if not tif.is_absolute():
            tif = project_dir / tif
        if tif.suffix.lower() not in {".tif", ".tiff"} or not tif.is_file():
            continue

        resolved = tif.resolve()
        unique_sources.setdefault(resolved, resolved)

    return sorted(unique_sources.values(), key=lambda path: path.as_posix().casefold())


def _terrain_source_file(tif_path: Path, project_dir: Path) -> str:
    """Return a project-relative source path when possible for the manifest."""
    try:
        return tif_path.resolve().relative_to(project_dir.resolve()).as_posix()
    except ValueError:
        return str(tif_path.resolve())


def _terrain_cog_path(tif_path: Path, cog_out_dir: Path, used_names: set[str]) -> Path:
    """Return a stable COG path without overwriting another terrain source."""
    stem = f"{tif_path.stem}_cog"
    suffix = 1
    while True:
        name = f"{stem}.tif" if suffix == 1 else f"{stem}_{suffix}.tif"
        key = name.casefold()
        if key not in used_names:
            used_names.add(key)
            return cog_out_dir / name
        suffix += 1


def _terrain_cog_creation_options() -> list[str]:
    """Render the terrain COG policy as ``gdal_translate -co`` arguments.

    The archive path builds terrain through :func:`ras2cng.cog.area_matched_cog`
    rather than shelling out; this remains the CLI rendering of the same policy
    for callers that do shell out.

    HEC-RAS terrain TIFFs frequently ship internal overviews or ``.ovr``
    sidecars, and these translate the source TIFF directly -- so the COG
    driver's ``OVERVIEWS=AUTO`` default (reuse the source pyramid verbatim) is
    the *normal* path here, not an edge case.  Under AUTO the
    ``OVERVIEW_RESAMPLING`` below is silently discarded.  The shared helper
    always states ``OVERVIEWS`` explicitly so the declared method actually runs.
    """

    from ras2cng.cog import cog_creation_options

    return cog_creation_options(
        predictor="YES",
        overview_resampling="AVERAGE",
        level=9,
    )


def _detect_ras_version(ras) -> Optional[str]:
    """Detect HEC-RAS version from plan_df or plan HDF attributes."""
    # Try plan_df first (ras-commander parses "Program Version=" from plan files)
    if ras.plan_df is not None and not ras.plan_df.empty:
        for col in ["program_version", "Program Version", "ras_version"]:
            if col in ras.plan_df.columns:
                val = ras.plan_df[col].dropna()
                if len(val) > 0:
                    return str(val.iloc[0]).strip()

    # Fall back to reading plan HDF attribute
    try:
        if ras.plan_df is not None and not ras.plan_df.empty:
            plan_num = str(ras.plan_df.iloc[0].get("plan_number", "01")).zfill(2)
            project_dir = Path(ras.project_folder) if hasattr(ras, "project_folder") else None
            if project_dir:
                plan_hdf = project_dir / f"{ras.project_name}.p{plan_num}.hdf"
                if plan_hdf.exists():
                    import h5py
                    with h5py.File(plan_hdf, "r") as hf:
                        # Try common attribute locations
                        for attr_path in [
                            "Plan Data/Plan Information",
                            "Plan Data/Plan Parameters",
                        ]:
                            grp = hf.get(attr_path)
                            if grp is not None:
                                for attr_name in ["Program Version", "HEC-RAS Version"]:
                                    if attr_name in grp.attrs:
                                        val = grp.attrs[attr_name]
                                        if isinstance(val, bytes):
                                            val = val.decode("utf-8")
                                        return str(val).strip()
    except Exception:
        pass

    return None


def _resolve_rasmap_path(project_dir: Path, filename: str) -> Path:
    """Resolve a RASMapper file reference without relying on host path rules."""
    normalized = filename.strip().replace("\\", "/")
    path = Path(normalized)
    return path if path.is_absolute() else project_dir / path


def _terrain_hdf_paths_from_rasmap(rasmap_path: Path, project_dir: Path) -> dict[str, Path]:
    """Return terrain-layer names mapped to their HDF source paths.

    ``RasPrj.rasmap_df`` stores terrain HDF paths as a list and does not retain
    the corresponding terrain names.  The XML records are the authoritative
    source for that association and work for paths such as ``External
    Dependencies\\Terrain.hdf``.
    """
    try:
        root = ET.parse(rasmap_path).getroot()
    except (ET.ParseError, OSError):
        return {}

    paths: dict[str, Path] = {}
    for layer in root.findall("./Terrains/Layer"):
        if layer.attrib.get("Type") != "TerrainLayer":
            continue
        name = layer.attrib.get("Name", "").strip()
        filename = layer.attrib.get("Filename", "").strip()
        if name and filename:
            paths[name] = _resolve_rasmap_path(project_dir, filename)
    return paths


def _terrain_modification_record(
    hdf_path: Optional[Path], rasmap_path: Optional[Path]
) -> Optional[dict]:
    """Stored vs active modifications of one terrain, or None (no readable HDF)."""
    if hdf_path is None or not Path(hdf_path).is_file():
        return None
    from ras2cng.terrain import terrain_modification_status

    try:
        return terrain_modification_status(Path(hdf_path), rasmap_path).to_dict()
    except Exception as exc:
        logger.warning("Could not read terrain modifications of %s: %s", hdf_path, exc)
        return None


def _modification_summary(record: Optional[dict]) -> Optional[dict]:
    if record is None:
        return None
    return {
        key: record.get(key)
        for key in ("stored", "active", "inactive", "basis", "problems")
    }


def _modification_cell(record: Optional[dict]) -> str:
    if record is None:
        return "-"
    cell = f"{len(record.get('active') or [])}/{len(record.get('stored') or [])}"
    if record.get("basis") != "rasmap" and record.get("stored"):
        cell += " (no .rasmap entry: all counted)"
    return cell


def _discover_terrain_details(ras, project_dir: Path) -> list[TerrainFileInfo]:
    """Discover detailed terrain information from rasmap and filesystem.

    Uses RasMap.get_terrain_names() if available, falls back to scanning
    the Terrain/ directory for HDF and TIF files.
    """
    terrain_details: list[TerrainFileInfo] = []

    # Try to get terrain info from rasmap
    try:
        from ras_commander import RasMap
        rasmap_files = list(project_dir.glob("*.rasmap"))
        if rasmap_files:
            terrain_names = RasMap.get_terrain_names(str(rasmap_files[0]))
            if terrain_names:
                hdf_paths = _terrain_hdf_paths_from_rasmap(
                    rasmap_files[0], project_dir
                )

                for name in terrain_names:
                    hdf_path = hdf_paths.get(name)
                    tif_files = _discover_terrain_tifs(hdf_path, project_dir, name)
                    raster_info = _get_terrain_raster_info(tif_files)

                    terrain_details.append(TerrainFileInfo(
                        name=name,
                        hdf_path=hdf_path,
                        hdf_exists=hdf_path.exists() if hdf_path else False,
                        tif_files=tif_files,
                        crs=raster_info.get("crs"),
                        resolution=raster_info.get("resolution"),
                        total_size_mb=sum(
                            f.stat().st_size for f in tif_files if f.exists()
                        ) / (1024 * 1024) if tif_files else 0.0,
                        modifications=_terrain_modification_record(
                            hdf_path, rasmap_files[0]
                        ),
                    ))
                return terrain_details
    except Exception:
        pass

    # Fallback: scan Terrain/ directory
    terrain_dir = project_dir / "Terrain"
    if not terrain_dir.exists():
        return terrain_details

    hdf_files = sorted(terrain_dir.glob("*.hdf"))
    if hdf_files:
        for hdf_f in hdf_files:
            tif_files = _discover_terrain_tifs(hdf_f, project_dir, hdf_f.stem)
            raster_info = _get_terrain_raster_info(tif_files)
            terrain_details.append(TerrainFileInfo(
                name=hdf_f.stem,
                hdf_path=hdf_f,
                hdf_exists=True,
                tif_files=tif_files,
                crs=raster_info.get("crs"),
                resolution=raster_info.get("resolution"),
                total_size_mb=sum(
                    f.stat().st_size for f in tif_files if f.exists()
                ) / (1024 * 1024) if tif_files else 0.0,
                modifications=_terrain_modification_record(hdf_f, None),
            ))
    else:
        # Just TIF files, no HDFs
        tif_files = sorted(set(
            list(terrain_dir.glob("*.tif")) + list(terrain_dir.glob("*.TIF"))
        ))
        if tif_files:
            raster_info = _get_terrain_raster_info(tif_files)
            terrain_details.append(TerrainFileInfo(
                name="Terrain",
                tif_files=tif_files,
                crs=raster_info.get("crs"),
                resolution=raster_info.get("resolution"),
                total_size_mb=sum(
                    f.stat().st_size for f in tif_files if f.exists()
                ) / (1024 * 1024),
            ))

    return terrain_details


def _discover_terrain_tifs(
    hdf_path: Optional[Path],
    project_dir: Path,
    terrain_name: str,
) -> list[Path]:
    """Find TIF files associated with a terrain HDF or name."""
    tifs: list[Path] = []

    # Look near the HDF file first
    if hdf_path and hdf_path.parent.exists():
        parent = hdf_path.parent
        stem = hdf_path.stem
        tifs = sorted(set(
            list(parent.glob(f"{stem}*.tif"))
            + list(parent.glob(f"{stem}*.TIF"))
        ))

    # Fall back to Terrain/ directory
    if not tifs:
        terrain_dir = project_dir / "Terrain"
        if terrain_dir.exists():
            all_tifs = sorted(set(
                list(terrain_dir.glob("*.tif")) + list(terrain_dir.glob("*.TIF"))
            ))
            tifs = sorted(f for f in all_tifs if terrain_name.lower() in f.stem.lower())
            # If still nothing, grab all TIFs
            if not tifs:
                tifs = all_tifs

    return tifs


def _get_terrain_raster_info(tif_files: list[Path]) -> dict:
    """Read CRS and resolution from the first available TIFF (lazy rasterio import)."""
    if not tif_files:
        return {}
    try:
        import rasterio
    except ImportError:
        return {}

    for tif in tif_files:
        if not tif.exists():
            continue
        try:
            with rasterio.open(tif) as src:
                crs_str = None
                if src.crs:
                    epsg = src.crs.to_epsg()
                    crs_str = f"EPSG:{epsg}" if epsg else str(src.crs)[:60]
                res_x, res_y = abs(src.res[0]), abs(src.res[1])
                return {"crs": crs_str, "resolution": f"{res_x:.1f} x {res_y:.1f}"}
        except Exception:
            continue
    return {}
