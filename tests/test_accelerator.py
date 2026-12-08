"""Tests for the unified accelerator contract, single-pass COG adoption,
fused raster PMTiles hooks, and fast-map single-pass plan-bundle hooks.
"""
from __future__ import annotations

import inspect
import json
import re
import sys
import types
from pathlib import Path

import numpy as np
import pytest
import rasterio
from rasterio.crs import CRS
from rasterio.transform import from_origin
from typer.testing import CliRunner

from ras2cng import accelerator, cog, fast_map, raster_tiles, terrain, warp
from ras2cng.catalog import Manifest
from ras2cng.cli import app


runner = CliRunner()


def _write_test_tif(
    path: Path,
    *,
    width: int = 128,
    height: int = 128,
    nodata: float = -9999.0,
    crs: str = "EPSG:3857",
) -> Path:
    data = np.full((height, width), nodata, dtype=np.float32)
    yy, xx = np.mgrid[0:height, 0:width]
    wet = (xx >= 16) & (xx < width - 16) & (yy >= 16) & (yy < height - 16)
    data[wet] = (1.5 + 0.05 * xx[wet] + 0.02 * yy[wet]).astype(np.float32)
    transform = from_origin(-8650000.0, 5050000.0, 30.0, 30.0)
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=height,
        width=width,
        count=1,
        dtype="float32",
        crs=CRS.from_string(crs),
        transform=transform,
        nodata=nodata,
    ) as dst:
        dst.write(data, 1)
    return path


# ---------------------------------------------------------------------------
# Phase 1: Unified Accelerator Contract & Capability Detection
# ---------------------------------------------------------------------------


def test_default_accelerator_is_cpu(monkeypatch):
    monkeypatch.delenv(accelerator.ACCELERATOR_ENV, raising=False)
    assert accelerator.resolve_accelerator() == "cpu"


def test_accelerator_precedence_and_aliases(monkeypatch):
    monkeypatch.setenv(accelerator.ACCELERATOR_ENV, "auto")
    assert accelerator.resolve_accelerator() == "auto"
    with accelerator.accelerator_options("gpu-strict"):
        assert accelerator.resolve_accelerator() == "gpu_strict"
        assert accelerator.resolve_accelerator("cpu") == "cpu"
    assert accelerator.resolve_accelerator() == "auto"

    with pytest.raises(ValueError, match="RAS2CNG_ACCELERATOR"):
        accelerator.normalize_accelerator("tpu")


def test_uma_memory_budget_parsing(monkeypatch):
    monkeypatch.delenv(accelerator.MAX_MEMORY_ENV, raising=False)
    assert accelerator.uma_memory_budget_mib() is None
    monkeypatch.setenv(accelerator.MAX_MEMORY_ENV, "2048")
    assert accelerator.uma_memory_budget_mib() == 2048.0
    assert accelerator.uma_memory_budget_mib(1024) == 1024.0
    monkeypatch.setenv(accelerator.MAX_MEMORY_ENV, "-5")
    with pytest.raises(ValueError):
        accelerator.uma_memory_budget_mib()


def test_stock_pypi_capability_detection_never_fails(monkeypatch):
    fake_terrio = types.SimpleNamespace(__version__="0.7.0")
    monkeypatch.setitem(sys.modules, "terrio", fake_terrio)
    info = accelerator.terrio_gpu_info()
    assert info["available"] is False
    assert "no gpu_info" in (info["reason"] or "")

    fake_ras_cmd = types.SimpleNamespace(
        RasFim=types.SimpleNamespace(
            find_engine=lambda: Path("ras2fim-batch"),
            get_engine_info=lambda engine=None: {"version": "0.18.0", "methods": []},
        )
    )
    monkeypatch.setitem(sys.modules, "ras_commander", fake_ras_cmd)
    fm_info = accelerator.fast_map_gpu_info()
    assert fm_info["available"] is False
    assert "gpu_acceleration" in (fm_info["reason"] or "")


def test_select_accelerator_cpu_never_probes_gpu(monkeypatch):
    called = False

    def _boom():
        nonlocal called
        called = True
        raise AssertionError("GPU probe should not run when accelerator=cpu")

    monkeypatch.setattr(accelerator, "terrio_gpu_info", _boom)
    sel = accelerator.select_accelerator("cpu", target="terrio")
    assert not called
    assert sel.active == "cpu"
    assert sel.use_gpu is False
    assert sel.to_viewer_dict() == {"requested": "cpu", "active": "cpu"}


def test_select_accelerator_gpu_fallback_and_strict_error(monkeypatch):
    monkeypatch.setattr(
        accelerator,
        "terrio_gpu_info",
        lambda: {"available": False, "adapter": None, "backend": None, "device_type": None, "is_uma": None, "methods": None, "reason": "no wgpu build"},
    )
    sel_auto = accelerator.select_accelerator("auto", target="terrio")
    assert sel_auto.active == "cpu"
    assert sel_auto.requested == "auto"

    with pytest.warns(RuntimeWarning, match="using CPU"):
        sel_gpu = accelerator.select_accelerator("gpu", target="terrio")
    assert sel_gpu.active == "cpu"

    with pytest.raises(accelerator.AcceleratorUnavailableError, match="gpu_strict"):
        accelerator.select_accelerator("gpu_strict", target="terrio")


def test_select_accelerator_active_uma_gpu_and_kwargs(monkeypatch):
    monkeypatch.setenv(accelerator.MAX_MEMORY_ENV, "2048")
    monkeypatch.setattr(
        accelerator,
        "terrio_gpu_info",
        lambda: {
            "available": True,
            "adapter": "Intel(R) UHD Graphics 750",
            "backend": "Vulkan",
            "device_type": "IntegratedGpu",
            "is_uma": True,
            "methods": ["dem", "warp"],
            "reason": None,
        },
    )
    sel = accelerator.select_accelerator("auto", target="terrio")
    assert sel.use_gpu is True
    assert sel.active == "gpu"
    assert sel.gpu_adapter == "Intel(R) UHD Graphics 750"
    assert sel.gpu_backend == "Vulkan"
    assert sel.is_uma is True
    assert sel.max_memory_mib == 2048.0

    viewer = sel.to_viewer_dict()
    assert viewer["active"] == "gpu"
    assert viewer["gpuAdapter"] == "Intel(R) UHD Graphics 750"
    assert viewer["isUma"] is True
    assert viewer["maxMemoryMib"] == 2048.0
    # Viewer dict must never contain filesystem paths
    assert ":\\" not in json.dumps(viewer)

    def _gpu_op(src, gpu=False, max_memory_mib=None):
        pass

    kw = accelerator.terrio_gpu_kwargs(sel, _gpu_op, op_name="terrio.dem")
    assert kw == {"gpu": True, "max_memory_mib": 2048.0}

    # Stock callable without gpu kwarg falls back silently under auto, raises under gpu_strict
    def _cpu_only_op(src):
        pass

    assert accelerator.terrio_gpu_kwargs(sel, _cpu_only_op, op_name="terrio.dem") == {}
    strict_sel = accelerator.select_accelerator("gpu_strict", target="terrio")
    with pytest.raises(accelerator.AcceleratorUnavailableError):
        accelerator.terrio_gpu_kwargs(strict_sel, _cpu_only_op, op_name="terrio.dem")


# ---------------------------------------------------------------------------
# Phase 2A: Single-Pass Area-Matched COG Adoption & Hard rio-cogeo Gate
# ---------------------------------------------------------------------------


def test_adopt_area_matched_cog_skips_gdal_rewrite(tmp_path: Path, monkeypatch):
    src = _write_test_tif(tmp_path / "depth_raw.tif", width=600, height=600)
    first_cog = tmp_path / "depth_first_cog.tif"
    # Build a valid area-matched COG once (with GDAL so stock PyPI works)
    monkeypatch.setenv(cog.COG_ENGINE_ENV, "gdal")
    cog.area_matched_cog(src, first_cog, scratch_dir=tmp_path)
    assert cog.validate_cog(first_cog, require_rio_cogeo=True).valid

    # Adopting it into dst must NOT call build_area_matched_overviews or _vrt_with_overviews
    def _must_not_run(*args, **kwargs):
        raise AssertionError("GDAL overview/VRT rewrite should have been skipped")

    monkeypatch.setattr(cog, "build_area_matched_overviews", _must_not_run)
    monkeypatch.setattr(cog, "_vrt_with_overviews", _must_not_run)

    adopted = tmp_path / "depth_adopted_cog.tif"
    report = cog.area_matched_cog(first_cog, adopted, adopt_existing=True)
    assert adopted.is_file()
    assert report.engine == "fast-map"
    assert report.ratio_source == "single-pass"
    assert report.method == "area_matched_mean"
    assert report.factors == [2]
    assert cog.validate_cog(adopted, require_rio_cogeo=True).valid


def test_adopt_area_matched_cog_rejects_raw_non_cog_and_rebuilds(tmp_path: Path, monkeypatch):
    raw = _write_test_tif(tmp_path / "raw_non_cog.tif")
    monkeypatch.setenv(cog.COG_ENGINE_ENV, "gdal")
    assert cog.adopt_area_matched_cog(raw, tmp_path / "nope.tif") is None

    # area_matched_cog(..., adopt_existing=True) falls back cleanly to normal build
    out = tmp_path / "rebuilt_cog.tif"
    report = cog.area_matched_cog(raw, out, adopt_existing=True, scratch_dir=tmp_path)
    assert out.is_file()
    assert report.engine == "gdal"
    assert cog.validate_cog(out, require_rio_cogeo=True).valid


def test_cog_gpu_strict_raises_without_gpu_terrio(tmp_path: Path, monkeypatch):
    raw = _write_test_tif(tmp_path / "raw.tif")
    monkeypatch.setattr(
        accelerator,
        "terrio_gpu_info",
        lambda: {"available": False, "adapter": None, "backend": None, "device_type": None, "is_uma": None, "methods": None, "reason": "CPU build"},
    )
    with pytest.raises(accelerator.AcceleratorUnavailableError):
        cog.area_matched_cog(raw, tmp_path / "out.tif", accelerator="gpu_strict")


# ---------------------------------------------------------------------------
# Phase 2B: Fused Zero-Temp-File Raster PMTiles & MapLibre Provenance
# ---------------------------------------------------------------------------


def test_raster_tiles_fused_zero_temp_file_hook(tmp_path: Path, monkeypatch):
    src = _write_test_tif(tmp_path / "depth_cog.tif")
    ramp = tmp_path / "ramp.txt"
    ramp.write_text("0 0 0 255 255\nnv 0 0 0 0\n", encoding="utf-8")
    out = tmp_path / "depth.pmtiles"
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    recorded: dict = {}

    def fake_fused(
        src_path,
        dst_path,
        *,
        color_file=None,
        alpha=True,
        t_srs=None,
        tr=None,
        tap=False,
        resampling=None,
        max_zoom=None,
        tile_format=None,
        overview_resampling=None,
        hillshade=False,
        hillshade_strength=None,
        multidirectional=None,
        compute_edges=None,
        scale=None,
        name=None,
        description=None,
        gpu=False,
        max_memory_mib=None,
    ):
        recorded.update(
            src_path=src_path,
            dst_path=dst_path,
            color_file=color_file,
            alpha=alpha,
            t_srs=t_srs,
            tr=tr,
            tap=tap,
            resampling=resampling,
            max_zoom=max_zoom,
            tile_format=tile_format,
            overview_resampling=overview_resampling,
            hillshade=hillshade,
            hillshade_strength=hillshade_strength,
            name=name,
            gpu=gpu,
            max_memory_mib=max_memory_mib,
        )
        Path(dst_path).write_bytes(b"PMTiles\x03mock")

    fake_terrio = types.SimpleNamespace(
        raster_tiles_from_source=fake_fused,
        open=lambda path: types.SimpleNamespace(crs="EPSG:3857"),
        gpu_info=lambda: {
            "available": True,
            "adapter": "Intel(R) UHD Graphics 750",
            "backend": "Vulkan",
            "device_type": "IntegratedGpu",
            "is_uma": True,
        },
    )
    monkeypatch.setitem(sys.modules, "terrio", fake_terrio)
    monkeypatch.setenv(accelerator.MAX_MEMORY_ENV, "1536")

    prov: dict = {}
    raster_tiles.render_pmtiles(
        src,
        out,
        ramp_path=ramp,
        max_zoom=12,
        kind="result",
        hillshade=False,
        name="depth-max",
        scratch_dir=scratch,
        accelerator="auto",
        provenance=prov,
    )

    assert out.is_file()
    assert list(scratch.iterdir()) == []  # ZERO temp GeoTIFFs written!
    assert recorded["t_srs"] == "EPSG:3857"
    assert recorded["tap"] is True
    assert recorded["resampling"] == "bilinear"
    assert recorded["overview_resampling"] == "NEAREST"  # wet-area preserving!
    assert recorded["tile_format"] == "PNG"
    assert recorded["gpu"] is True
    assert recorded["max_memory_mib"] == 1536.0
    assert prov["path"] == "fused-gpu"
    assert prov["intermediate_tifs"] == 0
    assert prov["overview_resampling"] == "NEAREST"
    assert prov["accelerator"]["active"] == "gpu"
    assert prov["accelerator"]["gpuAdapter"] == "Intel(R) UHD Graphics 750"

    # Terrain kind passes AVERAGE + hillshade_strength
    out_terr = tmp_path / "terrain.pmtiles"
    prov_terr: dict = {}
    raster_tiles.render_pmtiles(
        src,
        out_terr,
        ramp_path=ramp,
        max_zoom=12,
        kind="terrain",
        hillshade=True,
        name="terrain",
        scratch_dir=scratch,
        accelerator="cpu",
        provenance=prov_terr,
    )
    assert recorded["overview_resampling"] == "AVERAGE"
    assert recorded["hillshade"] is True
    assert recorded["hillshade_strength"] == raster_tiles.HILLSHADE_STRENGTH
    assert recorded["gpu"] is False
    assert prov_terr["path"] == "fused-cpu"


# ---------------------------------------------------------------------------
# Phase 3: fast-map Single-Pass Plan Bundle, Final Format & Storage Areas
# ---------------------------------------------------------------------------


def test_storage_areas_default_remains_false():
    assert fast_map.STORAGE_AREAS_DEFAULT is False
    assert fast_map.resolve_storage_areas(None) is False
    assert fast_map.resolve_storage_areas(True) is True


def test_plan_bundle_capability_and_qualification(monkeypatch):
    # Stock fast-map does not advertise plan-bundle/1 or final_format area_matched
    assert fast_map.plan_bundle_supported() is False
    assert fast_map.final_format_area_matched_supported() is False

    # Simulated upgraded ras-commander + fast-map engine
    class FakeRasFim:
        @staticmethod
        def map_plan_bundle(*args, final_format=None, accelerator=None, **kwargs):
            return {}

        @staticmethod
        def map_sloping_profiles(*args, final_format=None, accelerator=None, **kwargs):
            return {}

        @staticmethod
        def map_velocity_max(*args, **kwargs):
            return {}

        @staticmethod
        def map_derived_max(*args, **kwargs):
            return {}

        @staticmethod
        def map_shear_max(*args, **kwargs):
            return {}

        @staticmethod
        def map_whole_simulation(*args, **kwargs):
            return {}

    monkeypatch.setitem(sys.modules, "ras_commander", types.SimpleNamespace(RasFim=FakeRasFim))
    methods = {
        "plan_bundle": {
            "method_id": fast_map.PLAN_BUNDLE_METHOD,
            "supported": True,
            "native_final_format": {
                "overview_resampling": ["average", "area_matched"],
                "cog": True,
                "write_overview_tags": True,
                "compressions": ["DEFLATE", "LERC_DEFLATE"],
                "max_z_error": True,
            },
        },
        "velocity": {"method_id": "velocity-max-sloping/1", "qualified": True},
        "derived": {"method_id": "derived-max-sloping/1", "qualified": True},
        "shear": {"method_id": "shear-max-sloping/1", "qualified": True},
        "whole_simulation": {"method_id": "whole-simulation-depth/1", "duration": True},
    }
    monkeypatch.setattr(fast_map, "engine_method", lambda name: methods.get(name, {}))
    monkeypatch.setattr(fast_map, "velocity_plan", lambda render, opt=None: ("rendered", None))
    monkeypatch.setattr(fast_map, "derived_plan", lambda render, opt=True: None)
    monkeypatch.setattr(fast_map, "shear_plan", lambda render, opt=True: ("rendered", None))
    monkeypatch.setattr(
        fast_map,
        "whole_simulation_types",
        lambda types_req, render, enabled=True: (
            [t for t in ("arrival_time", "percent_inundated", "duration") if t in types_req and (t != "duration" or not render.get("storage_areas"))],
            None,
        ),
    )

    assert fast_map.plan_bundle_supported() is True
    assert fast_map.final_format_area_matched_supported() is True

    spec = fast_map.build_final_format_spec(lerc_max_z_error=0.01)
    assert spec == {
        "nodata": -9999.0,
        "block_size": 512,
        "zlevel": 6,
        "overview_resampling": "area_matched",
        "cog": True,
        "write_overview_tags": True,
        "compression": "LERC_DEFLATE",
        "max_z_error": 0.01,
    }

    # Strict FinalFormat without extended LERC/COG flags emits only core serde fields
    monkeypatch.setattr(
        fast_map,
        "engine_method",
        lambda name: (
            {
                "method_id": fast_map.PLAN_BUNDLE_METHOD,
                "supported": True,
                "native_final_format": {"overview_resampling": ["average", "area_matched"]},
            }
            if name == "plan_bundle"
            else methods.get(name, {})
        ),
    )
    minimal_spec = fast_map.build_final_format_spec(overview_factors=[2, 4])
    assert minimal_spec == {
        "nodata": -9999.0,
        "block_size": 512,
        "zlevel": 6,
        "overview_resampling": "area_matched",
        "overview_factors": [2, 4],
    }

    # Qualification gate respects render mode and toggles
    planned, reason = fast_map.plan_bundle_plan(
        [
            "wse", "depth", "velocity", "froude", "depth_x_velocity",
            "depth_x_velocity_sq", "shear_stress", "arrival_time",
            "percent_inundated", "duration",
        ],
        {"mode": "sloping", "storage_areas_enabled": False},
        fast_map_velocity=None,
        fast_map_derived=True,
        fast_map_shear=True,
        fast_map_whole_simulation=True,
        profile="Max",
    )
    assert reason is None
    assert len(planned) == 10
    assert set(planned) == set(fast_map.PLAN_BUNDLE_RASTER_TYPES)

    # Storage area plans skip velocity/derived/shear/duration when their gates refuse
    monkeypatch.setattr(fast_map, "velocity_plan", lambda render, opt=None: (None, "storage areas"))
    monkeypatch.setattr(fast_map, "derived_plan", lambda render, opt=True: "storage areas")
    monkeypatch.setattr(fast_map, "shear_plan", lambda render, opt=True: (None, "storage areas"))
    planned_sa, reason_sa = fast_map.plan_bundle_plan(
        list(fast_map.PLAN_BUNDLE_RASTER_TYPES),
        {"mode": "sloping", "storage_areas_enabled": True, "storage_areas": 1},
        fast_map_velocity=None,
        fast_map_derived=True,
        fast_map_shear=True,
        fast_map_whole_simulation=True,
        profile="Max",
    )
    assert reason_sa is None
    assert planned_sa == ["wse", "depth", "arrival_time", "percent_inundated"]


def test_map_plan_bundle_single_invocation_and_direct_cog(tmp_path: Path, monkeypatch):
    plan_hdf = tmp_path / "model.p01.hdf"
    plan_hdf.write_bytes(b"hdf")
    terr_tif = _write_test_tif(tmp_path / "terrain.tif")
    out_dir = tmp_path / "out"
    out_dir.mkdir()

    monkeypatch.setattr(
        fast_map,
        "engine_method",
        lambda name: (
            {
                "method_id": fast_map.PLAN_BUNDLE_METHOD,
                "supported": True,
                "native_final_format": {
                    "overview_resampling": ["area_matched"],
                    "cog": True,
                },
            }
            if name == "plan_bundle"
            else {}
        ),
    )
    monkeypatch.setattr(fast_map, "plan_units", lambda path: "ft")
    monkeypatch.setenv(accelerator.MAX_MEMORY_ENV, "2048")

    captured_calls: list[dict] = []

    class FakeRasFim:
        @staticmethod
        def find_engine():
            return Path("ras2fim-batch")

        @staticmethod
        def validate_2d_model(path):
            return {"storage_areas": 0}

        @staticmethod
        def get_engine_info(engine=None):
            return {
                "version": "0.20.0",
                "gpu_acceleration": {
                    "available": True,
                    "adapter": "Intel(R) UHD Graphics 750",
                    "backend": "Vulkan",
                    "device_type": "IntegratedGpu",
                    "is_uma": True,
                },
            }

        @staticmethod
        def map_plan_bundle(
            hdf,
            terrain_path,
            work_dir,
            *,
            products=(),
            profile="Max",
            render_mode="sloping",
            reduce_shallow_to_horizontal=False,
            use_depth_weighted_faces=False,
            threshold=0.0,
            final_format=None,
            accelerator=None,
            threads=None,
            writer_threads=2,
            max_working_mib=None,
            timeout=None,
            **extra,
        ):
            captured_calls.append(
                {
                    "products": products,
                    "final_format": final_format,
                    "accelerator": accelerator,
                    "max_working_mib": max_working_mib,
                }
            )
            out_map = {}
            for prod in products:
                p = Path(work_dir) / f"{prod}.tif"
                p.write_bytes(b"fake-cog")
                out_map[prod] = {"status": "complete", "tif": str(p), "is_cog": bool(final_format)}
            return out_map

    monkeypatch.setitem(sys.modules, "ras_commander", types.SimpleNamespace(RasFim=FakeRasFim))

    products = fast_map.map_plan_bundle(
        plan_hdf,
        terr_tif,
        out_dir,
        map_types=["wse", "depth", "velocity", "froude"],
        profile="Max",
        render={"mode": "sloping"},
        direct_cog=True,
        accelerator="auto",
        max_working_mib=8192,  # should be capped by UMA budget 2048
    )

    assert len(captured_calls) == 1
    call = captured_calls[0]
    assert set(call["products"]) == {"wse", "depth", "velocity", "froude"}
    assert call["accelerator"] == "gpu"
    assert call["final_format"]["cog"] is True
    assert call["final_format"]["overview_resampling"] == "area_matched"
    assert call["max_working_mib"] == 2048
    assert set(products.keys()) == {"wse", "depth", "velocity", "froude"}
    assert set(products.direct_cog_types) == {"wse", "depth", "velocity", "froude"}
    assert products.accelerator["accelerator"] == "gpu"
    assert products.accelerator["gpu_adapter"] == "Intel(R) UHD Graphics 750"

    manifest_path = out_dir / fast_map.FAST_MAP_PLAN_BUNDLE_MANIFEST
    assert manifest_path.is_file()
    saved = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert saved["accelerator"]["accelerator"] == "gpu"
    assert set(saved["direct_cog_types"]) == {"wse", "depth", "velocity", "froude"}


# ---------------------------------------------------------------------------
# Catalog Manifest, Terrain Provenance, Warp & CLI Integration
# ---------------------------------------------------------------------------


def test_manifest_accelerator_roundtrip(tmp_path: Path):
    m = Manifest.create(
        project_name="Test",
        prj_file=tmp_path / "Test.prj",
        source_path=tmp_path,
        archive_path=tmp_path / "out",
    )
    # Empty accelerator is omitted from serialized JSON
    assert "accelerator" not in m.to_dict()

    m.accelerator = {"requested": "auto", "active": "gpu", "adapter": "UHD 750"}
    path = tmp_path / "manifest.json"
    m.write(path)
    loaded = Manifest.load(path)
    assert loaded.accelerator == {"requested": "auto", "active": "gpu", "adapter": "UHD 750"}


def test_terrain_consolidate_records_accelerator_provenance(tmp_path: Path):
    t1 = _write_test_tif(tmp_path / "t1.tif", width=64, height=64)
    out_dir = tmp_path / "merged"
    merged = terrain.consolidate_terrain_files(
        [t1],
        out_dir,
        terrain_name="TestTerrain",
        target_resolution=60.0,
        horizontal_units="Feet",
        accelerator="cpu",
    )
    assert merged.is_file()
    prov = json.loads((out_dir / "TestTerrain_terrain-provenance.json").read_text(encoding="utf-8"))
    assert prov["accelerator"]["requested"] == "cpu"
    assert prov["accelerator"]["accelerator"] == "cpu"


def test_warp_gpu_strict_raises_without_gpu(tmp_path: Path, monkeypatch):
    src = _write_test_tif(tmp_path / "src.tif", width=32, height=32)
    monkeypatch.setattr(
        accelerator,
        "terrio_gpu_info",
        lambda: {"available": False, "adapter": None, "backend": None, "device_type": None, "is_uma": None, "methods": None, "reason": "CPU build"},
    )
    with pytest.raises(accelerator.AcceleratorUnavailableError):
        warp.reproject_path(src, tmp_path / "dst.tif", dst_crs="EPSG:4326", accelerator="gpu_strict")


@pytest.mark.parametrize(
    "cmd",
    [
        "archive",
        "pmtiles",
        "maplibre-terrain",
        "maplibre-stored-map",
        "maplibre-import-stored-maps",
        "maplibre-calculated-map",
        "terrain",
        "map",
        "map-hdf",
    ],
)
def test_cli_commands_expose_accelerator_option(cmd: str):
    res = runner.invoke(app, [cmd, "--help"])
    assert res.exit_code == 0, res.output
    plain = re.sub(r"\x1b\[[0-9;]*m", "", res.output)
    assert "--accelerator" in plain


def test_cli_accelerator_option_propagates_and_validates(tmp_path: Path, monkeypatch):
    seen: list[str] = []

    def fake_consolidate(*args, **kwargs):
        seen.append(accelerator.resolve_accelerator())
        return tmp_path / "out.tif"

    monkeypatch.setattr(terrain, "consolidate_terrain", fake_consolidate)
    res = runner.invoke(
        app,
        ["terrain", "model.prj", str(tmp_path), "--accelerator", "auto"],
    )
    assert res.exit_code == 0, res.output
    assert seen == ["auto"]

    bad = runner.invoke(
        app,
        ["terrain", "model.prj", str(tmp_path), "--accelerator", "quantum"],
    )
    assert bad.exit_code != 0


def test_maplibre_terrain_records_accelerator_and_path_in_viewer_manifest(
    tmp_path: Path, monkeypatch
):
    from ras2cng import maplibre
    from ras2cng.viewer_manifest import validate_manifest_v2

    cog_src = _write_test_tif(tmp_path / "terrain_cog.tif", width=64, height=64)
    viewer = tmp_path / "viewer"
    viewer.mkdir()
    (viewer / "manifest.json").write_text(
        json.dumps(
            {
                "schema": "rascommander.maplibre.project/1",
                "generatedBy": "ras2cng maplibre",
                "sourceProject": "Test",
                "sourceCrs": "EPSG:3857",
                "tilesets": [],
                "groups": [],
            }
        ),
        encoding="utf-8",
    )

    def fake_render(
        src_path,
        out_path,
        *,
        ramp_path,
        max_zoom,
        kind="result",
        hillshade=False,
        name=None,
        scratch_dir=None,
        accelerator=None,
        provenance=None,
    ):
        Path(out_path).write_bytes(b"PMTiles\x03mock")
        if provenance is not None:
            provenance.update(
                path="fused-gpu",
                intermediate_tifs=0,
                overview_resampling="AVERAGE",
                accelerator={
                    "requested": accelerator or "auto",
                    "active": "gpu",
                    "gpuAdapter": "Intel(R) UHD Graphics 750",
                    "gpuBackend": "Vulkan",
                    "isUma": True,
                },
            )

    monkeypatch.setenv("RAS2CNG_RASTER_TILER", "terrio")
    monkeypatch.setattr(raster_tiles, "check_fits", lambda path: None)
    monkeypatch.setattr(raster_tiles, "render_pmtiles", fake_render)
    monkeypatch.setattr(
        maplibre,
        "_gdalinfo",
        lambda path: {
            "bands": [{"minimum": 1.0, "maximum": 10.0, "mean": 5.0, "stdDev": 2.0}]
        },
    )

    maplibre.package_maplibre_terrain(
        cog_src,
        viewer,
        name="Terrain",
        source_cog="../archive/terrain/terrain_cog.tif",
        max_zoom=10,
        accelerator="auto",
    )

    manifest = json.loads((viewer / "manifest.json").read_text(encoding="utf-8"))
    validate_manifest_v2(manifest)
    tileset = manifest["tilesets"][0]
    assert tileset["rasterTiler"] == "terrio"
    assert tileset["rasterTilerPath"] == "fused-gpu"
    assert tileset["accelerator"]["active"] == "gpu"
    assert tileset["accelerator"]["gpuAdapter"] == "Intel(R) UHD Graphics 750"
    assert ":\\" not in json.dumps(tileset["accelerator"])


def test_mapping_convert_to_cog_adopts_direct_cog_without_rewrite(tmp_path: Path, monkeypatch):
    from ras2cng import mapping

    src = _write_test_tif(tmp_path / "depth_raw.tif", width=600, height=600)
    direct = tmp_path / "Depth (Max).tif"
    monkeypatch.setenv(cog.COG_ENGINE_ENV, "gdal")
    cog.area_matched_cog(src, direct, scratch_dir=tmp_path)

    def _must_not_run(*args, **kwargs):
        raise AssertionError("GDAL rewrite should be bypassed for adopt_existing=True")

    monkeypatch.setattr(cog, "build_area_matched_overviews", _must_not_run)
    monkeypatch.setattr(cog, "_vrt_with_overviews", _must_not_run)

    cogs = mapping._convert_to_cog(
        [direct],
        map_type="depth",
        accelerator="cpu",
        adopt_existing=True,
    )
    out_cog = cogs[0]
    assert out_cog.name == "Depth (Max)_cog.tif"
    assert out_cog.is_file()
    assert cog.validate_cog(out_cog, require_rio_cogeo=True).valid


def test_pmtiles_cli_rejects_accelerator_for_non_geotiff(tmp_path: Path):
    pq = tmp_path / "layer.parquet"
    pq.write_bytes(b"")
    res = runner.invoke(
        app,
        ["pmtiles", str(pq), str(tmp_path / "out.pmtiles"), "--accelerator", "gpu_strict"],
    )
    assert res.exit_code != 0
    plain = re.sub(r"\x1b\[[0-9;]*m", "", res.output)
    assert "GeoTIFF" in plain


def test_effective_selection_demotes_when_callable_has_no_gpu_kwargs():
    sel = accelerator.AcceleratorSelection(
        requested="auto",
        active="gpu",
        target="terrio",
        gpu_adapter="Intel(R) UHD Graphics 750",
        gpu_backend="Vulkan",
    )
    eff = accelerator.effective_selection_for_kwargs(sel, {}, op_name="terrio.dem")
    assert eff.active == "cpu"
    assert eff.gpu_adapter is None
    assert eff.gpu_backend is None
    assert eff.fallback_reason and "terrio.dem" in eff.fallback_reason


def test_gate_single_pass_rio_requires_layout_checked(tmp_path: Path, monkeypatch):
    fake_path = tmp_path / "out.tif"
    fake_path.write_bytes(b"")
    monkeypatch.setattr(
        cog,
        "validate_cog",
        lambda *a, **kw: cog.CogValidation(
            path=fake_path,
            valid=True,
            layout_checked=False,
            errors=[],
        ),
    )
    with pytest.raises(cog._TerrioReportMismatch):
        cog._gate_single_pass_rio(fake_path)


def test_adopt_rejects_blocksize_mismatch_even_without_overviews(tmp_path: Path):
    small = _write_test_tif(tmp_path / "small.tif", width=256, height=256)
    small_cog = tmp_path / "small_128.tif"
    # Build a valid 256x256 lossless COG with 128px blocks (0 overview levels for blocksize=512).
    cog.area_matched_cog(
        small,
        small_cog,
        blocksize=128,
        lerc_max_z_error=None,
        scratch_dir=tmp_path,
    )
    # Requesting blocksize=512 produces factors=[] — adoption must still reject 128!=512.
    adopted = cog.adopt_area_matched_cog(
        small_cog,
        tmp_path / "adopted.tif",
        blocksize=512,
        lerc_max_z_error=None,
    )
    assert adopted is None
    assert not (tmp_path / "adopted.tif").exists()


def test_cog_gpu_strict_never_falls_back_to_gdal(tmp_path: Path, monkeypatch):
    src = _write_test_tif(tmp_path / "src.tif", width=600, height=600)
    fake_terrio = types.ModuleType("terrio")
    monkeypatch.setattr(cog, "terrio_cog_writer", lambda: fake_terrio)
    monkeypatch.setattr(cog, "_terrio_area_matched_cog", lambda *a, **kw: None)
    with pytest.raises(accelerator.AcceleratorUnavailableError):
        cog.area_matched_cog(src, tmp_path / "dst.tif", accelerator="gpu_strict")

    def _boom(*a, **kw):
        raise RuntimeError("transient gpu error")

    monkeypatch.setattr(cog, "_terrio_area_matched_cog", _boom)
    with pytest.raises(accelerator.AcceleratorUnavailableError):
        cog.area_matched_cog(src, tmp_path / "dst2.tif", accelerator="gpu_strict")


def test_warp_gpu_strict_does_not_retry_on_cpu_rasterio(tmp_path: Path, monkeypatch):
    src = _write_test_tif(tmp_path / "src.tif", width=64, height=64)
    monkeypatch.setattr(warp, "terrio_warp_supported", lambda: True)

    def _boom(*a, **kw):
        raise RuntimeError("gpu warp failure")

    monkeypatch.setattr(warp, "_reproject_terrio", _boom)
    monkeypatch.setattr(
        warp,
        "_reproject_rasterio",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("must not fall back to rasterio")),
    )
    with pytest.raises(accelerator.AcceleratorUnavailableError):
        warp.reproject_path(
            src, tmp_path / "dst.tif", dst_crs="EPSG:4326", accelerator="gpu_strict"
        )


def test_terrain_rasterio_merge_rejects_gpu_strict_and_records_cpu_fallback(
    tmp_path: Path, monkeypatch
):
    src = _write_test_tif(tmp_path / "t1.tif", width=64, height=64)
    # Simulate GPU-capable terrio while default merge engine remains rasterio.
    monkeypatch.setattr(
        accelerator,
        "terrio_gpu_info",
        lambda: {
            "available": True,
            "adapter": "Intel(R) UHD Graphics 750",
            "backend": "Vulkan",
            "device_type": "IntegratedGpu",
            "is_uma": True,
            "methods": ["warp"],
            "reason": None,
        },
    )
    monkeypatch.setenv(warp.TERRAIN_MERGE_ENGINE_ENV, "rasterio")

    with pytest.raises(accelerator.AcceleratorUnavailableError):
        terrain.consolidate_terrain_files(
            [src], tmp_path / "strict_out", terrain_name="T", accelerator="gpu_strict"
        )

    out_dir = tmp_path / "auto_out"
    terrain.consolidate_terrain_files(
        [src], out_dir, terrain_name="T", accelerator="auto"
    )
    prov = json.loads((out_dir / "T_terrain-provenance.json").read_text(encoding="utf-8"))
    assert prov["merge_engine"] == "rasterio"
    assert prov["accelerator"]["accelerator"] == "cpu"
    assert prov["accelerator"]["target"] == "rasterio"
    assert "gpu_adapter" not in prov["accelerator"]
    assert prov["accelerator"].get("fallback_reason")


def test_map_plan_bundle_stages_atomically_on_mid_bundle_failure(tmp_path: Path, monkeypatch):
    plan_hdf = tmp_path / "model.p01.hdf"
    plan_hdf.write_bytes(b"")
    terr = _write_test_tif(tmp_path / "terr.tif", width=64, height=64)
    out_dir = tmp_path / "plan_out"
    out_dir.mkdir()
    existing_wse = out_dir / "WSE (Max).tif"
    existing_wse.write_bytes(b"ORIGINAL_WSE")

    class _FakeRasFim:
        @staticmethod
        def map_plan_bundle(plan_hdf, terrain_tif, work_dir, **kwargs):
            good = Path(work_dir) / "wse.tif"
            good.write_bytes(b"NEW_WSE")
            return {
                "wse": {"status": "complete", "tif": str(good)},
                "depth": {"status": "failed", "error": "boom"},
            }

    fake_pkg = types.ModuleType("ras_commander")
    fake_pkg.RasFim = _FakeRasFim
    fake_fim = types.ModuleType("ras_commander.fim")
    fake_fim.__path__ = []
    fake_fim.RasFim = _FakeRasFim
    fake_fim_errors = types.ModuleType("ras_commander.fim.errors")
    fake_fim_errors.FimUnsupportedError = RuntimeError
    monkeypatch.setitem(sys.modules, "ras_commander", fake_pkg)
    monkeypatch.setitem(sys.modules, "ras_commander.fim", fake_fim)
    monkeypatch.setitem(sys.modules, "ras_commander.fim.errors", fake_fim_errors)
    monkeypatch.setattr(fast_map, "plan_bundle_supported", lambda: True)
    monkeypatch.setattr(fast_map, "_check_scope", lambda *a, **kw: False)

    with pytest.raises(RuntimeError, match="depth failed"):
        fast_map.map_plan_bundle(
            plan_hdf,
            terr,
            out_dir,
            map_types=["wse", "depth"],
            render={"mode": "sloping"},
            accelerator="cpu",
        )
    # Existing live WSE file must remain untouched when depth failed.
    assert existing_wse.read_bytes() == b"ORIGINAL_WSE"


def test_stored_maps_overwrite_preserves_existing_cog_on_render_failure(
    tmp_path: Path, monkeypatch
):
    from ras2cng import stored_maps

    archive_dir = tmp_path / "archive"
    viewer_dir = tmp_path / "viewer"
    viewer_dir.mkdir()
    (archive_dir / "stored-maps" / "p01").mkdir(parents=True)
    (archive_dir / "manifest.json").write_text("{}", encoding="utf-8")
    (viewer_dir / "manifest.json").write_text('{"tilesets": []}', encoding="utf-8")
    live_cog = archive_dir / "stored-maps" / "p01" / "depth-max.cog.tif"
    live_cog.write_bytes(b"PREVIOUS_PUBLISHED_COG")

    maps_dir = tmp_path / "maps"
    (maps_dir / "p01").mkdir(parents=True)
    new_src = maps_dir / "p01" / "Depth (Max)_cog.tif"
    new_src.write_bytes(b"NEW_CANDIDATE_COG")

    manifest_obj = Manifest(
        project={"name": "Fake", "crs": "EPSG:2271"},
        results=[{"plan_id": "p01", "geom_id": "g01", "completed": True}],
    )
    monkeypatch.setattr(Manifest, "load", classmethod(lambda cls, p: manifest_obj))
    monkeypatch.setattr(
        stored_maps,
        "package_maplibre_stored_map",
        lambda *a, **kw: (_ for _ in ()).throw(
            accelerator.AcceleratorUnavailableError("gpu_strict rejected on GDAL")
        ),
    )

    with pytest.raises(accelerator.AcceleratorUnavailableError):
        stored_maps.import_rasprocess_stored_maps(
            maps_dir,
            archive_dir,
            viewer_dir,
            require_all=False,
            overwrite=True,
            accelerator="gpu_strict",
        )
    assert live_cog.read_bytes() == b"PREVIOUS_PUBLISHED_COG"


