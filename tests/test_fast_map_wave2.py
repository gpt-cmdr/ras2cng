"""fast-map storage areas, velocity, Max derived products, duration and the
native effective terrain (fast-map #18-#20, ras-commander #755/#757/#758).

RasFim and the engine are mocked; every capability is detected from the
engine's method record or RasFim's signature, so the fakes below advertise
exactly what each test needs. No HEC-RAS model or engine run is needed.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from ras2cng import fast_map
from ras2cng.mapping import generate_result_maps

_SLOPING = {"mode": "sloping", "reduce_shallow_to_horizontal": False,
            "use_depth_weighted_faces": False}
_HORIZONTAL = {**_SLOPING, "mode": "horizontal"}
_PRETTY = {**_SLOPING, "mode": "slopingPretty"}

_ENGINE_SLOPING_T08 = {
    "velocity": "rasmapper-sloping-velocity/0",
    "velocity_depth": ["rendered", "horizontal"],
    "velocity_render_modes": ["horizontal", "sloping", "slopingPretty"],
    "derived_products": ["depth_x_velocity", "depth_x_velocity_squared", "froude"],
    "derived_max": "reduce_max/1",
    "storage_area_surfaces": "storage-area-level-pool/1",
}
_ENGINE_WHOLE_T08 = {"duration_rule": fast_map.DURATION_RULE}


@pytest.fixture
def new_engine(monkeypatch):
    """An engine with every fast-map #18-#20 capability, storage areas opted in.

    The product functions read the opt-in from ``render`` (set by preflight)
    or, as here, from ``RAS2CNG_FAST_MAP_STORAGE_AREAS``.
    """
    monkeypatch.setenv(fast_map.STORAGE_AREAS_ENV, "1")
    records = {"sloping": _ENGINE_SLOPING_T08, "whole_simulation": _ENGINE_WHOLE_T08}
    monkeypatch.setattr(fast_map, "engine_method", lambda kind: records.get(kind, {}))
    monkeypatch.setattr(fast_map, "storage_areas_supported", lambda: True)
    monkeypatch.setattr(fast_map, "velocity_supported", lambda: True)
    monkeypatch.setattr(fast_map, "_has_kwargs", lambda function, *names: True)
    return records


def _manifest(folder: Path, *, velocity=False) -> pd.DataFrame:
    depth, wse = folder / "09_Max_depth.tif", folder / "10_Max_wsel.tif"
    depth.write_bytes(b"depth")
    wse.write_bytes(b"wse")
    row = {"profile": "Max", "status": "complete", "depth_tif": str(depth),
           "wse_tif": str(wse), "error": None}
    if velocity:
        vel = folder / "12_Max_velocity.tif"
        vel.write_bytes(b"vel")
        row["velocity_tif"] = str(vel)
    (folder / "fim_manifest.json").write_text(json.dumps({"status": "complete"}))
    return pd.DataFrame([row])


# ---------------------------------------------------------------------------
# Capability detection
# ---------------------------------------------------------------------------


def test_velocity_render_modes_follow_the_engine_record(monkeypatch):
    monkeypatch.setattr(fast_map, "velocity_supported", lambda: True)
    monkeypatch.setattr(fast_map, "_has_kwargs", lambda function, *names: True)
    monkeypatch.setattr(fast_map, "engine_method", lambda kind: {})
    assert fast_map.velocity_render_modes() == ("sloping",)
    assert fast_map.velocity_default_on() is False
    monkeypatch.setattr(fast_map, "engine_method", lambda kind: _ENGINE_SLOPING_T08)
    assert fast_map.velocity_render_modes() == ("sloping", "horizontal", "slopingPretty")
    assert fast_map.velocity_default_on() is True
    monkeypatch.setattr(fast_map, "velocity_supported", lambda: False)
    assert fast_map.velocity_render_modes() == ()


def test_duration_and_derived_capabilities(monkeypatch):
    monkeypatch.setattr(fast_map, "engine_method", lambda kind: {})
    assert fast_map.duration_supported() is False
    assert fast_map.derived_max_supported() is False
    records = {"sloping": _ENGINE_SLOPING_T08, "whole_simulation": _ENGINE_WHOLE_T08}
    monkeypatch.setattr(fast_map, "engine_method", lambda kind: records.get(kind, {}))
    assert fast_map.duration_supported() is True
    with patch("ras_commander.RasFim") as fim:
        fim.map_derived_max = MagicMock()
        assert fast_map.derived_max_supported() is True
        del fim.map_derived_max
        assert fast_map.derived_max_supported() is False


@patch("ras_commander.RasFim")
def test_storage_area_capability_needs_a_true_answer(fim, monkeypatch):
    monkeypatch.undo()  # the real capability check
    monkeypatch.setattr(fast_map, "_has_kwargs", lambda function, *names: True)
    fim.supports_storage_areas.return_value = MagicMock()  # truthy, not True
    assert fast_map.storage_areas_supported() is False
    fim.supports_storage_areas.return_value = True
    assert fast_map.storage_areas_supported() is True
    fim.supports_storage_areas.side_effect = RuntimeError("engine missing")
    assert fast_map.storage_areas_supported() is False


@patch("ras_commander.RasFim")
def test_effective_terrain_capability(fim, monkeypatch):
    monkeypatch.undo()
    fim.supports_effective_terrain.return_value = True
    assert fast_map.effective_terrain_supported() is True
    fim.supports_effective_terrain.return_value = False
    assert fast_map.effective_terrain_supported() is False
    del fim.build_effective_terrain
    fim.supports_effective_terrain.return_value = True
    assert fast_map.effective_terrain_supported() is False


# ---------------------------------------------------------------------------
# Storage areas
# ---------------------------------------------------------------------------


@patch("ras_commander.RasFim")
def test_scope_accepts_storage_areas_only_with_the_capability(fim, tmp_path, monkeypatch):
    fim.validate_2d_model.return_value = {"storage_areas": 2}
    with pytest.raises(fast_map.FastMapUnavailable, match="storage-area-level-pool/1"):
        fast_map._check_scope(fim, tmp_path / "x.p01.hdf", True)
    monkeypatch.setattr(fast_map, "storage_areas_supported", lambda: True)
    assert fast_map._check_scope(fim, tmp_path / "x.p01.hdf", True) == 2


@patch("ras_commander.RasFim")
def test_storage_areas_default_on_and_can_opt_out(fim, tmp_path, monkeypatch):
    """User decision 2026-12-09: storage areas default on when supported; opt-out via False."""
    monkeypatch.setattr(fast_map, "storage_areas_supported", lambda: True)
    fim.validate_2d_model.return_value = {"storage_areas": 1}
    assert fast_map._check_scope(fim, tmp_path / "x.p01.hdf") == 1
    with pytest.raises(fast_map.FastMapUnavailable, match="disabled.*--no-fast-map-storage-areas"):
        fast_map._check_scope(fim, tmp_path / "x.p01.hdf", False)
    fim.validate_2d_model.return_value = {"storage_areas": 0}
    assert fast_map._check_scope(fim, tmp_path / "x.p01.hdf", False) == 0


def test_resolve_storage_areas_reads_the_env(monkeypatch):
    monkeypatch.delenv(fast_map.STORAGE_AREAS_ENV, raising=False)
    assert fast_map.STORAGE_AREAS_DEFAULT is True
    assert fast_map.resolve_storage_areas(None) is True
    assert fast_map.resolve_storage_areas(False) is False
    for value in ("0", "false", "NO", "off"):
        monkeypatch.setenv(fast_map.STORAGE_AREAS_ENV, value)
        assert fast_map.resolve_storage_areas(None) is False
        assert fast_map.resolve_storage_areas(True) is True
    for value in ("1", "true", "YES", "on"):
        monkeypatch.setenv(fast_map.STORAGE_AREAS_ENV, value)
        assert fast_map.resolve_storage_areas(None) is True
        assert fast_map.resolve_storage_areas(False) is False
    monkeypatch.setenv(fast_map.STORAGE_AREAS_ENV, "maybe")
    with pytest.raises(ValueError, match=fast_map.STORAGE_AREAS_ENV):
        fast_map.resolve_storage_areas(None)


@patch("ras_commander.RasFim")
def test_preflight_carries_the_storage_area_count(fim, tmp_path, monkeypatch):
    monkeypatch.delenv(fast_map.STORAGE_AREAS_ENV, raising=False)
    monkeypatch.setattr(fast_map, "storage_areas_supported", lambda: True)
    monkeypatch.setattr(fast_map, "render_settings", lambda ras, mode: dict(_SLOPING))
    fim.validate_2d_model.return_value = {"storage_areas": 1}
    render = fast_map.preflight(tmp_path / "x.p01.hdf", MagicMock(), None)
    assert render["storage_areas"] == 1 and render["storage_areas_enabled"] is True
    with pytest.raises(fast_map.FastMapUnavailable, match="disabled"):
        fast_map.preflight(tmp_path / "x.p01.hdf", MagicMock(), None, storage_areas=False)
    monkeypatch.setenv(fast_map.STORAGE_AREAS_ENV, "0")
    with pytest.raises(fast_map.FastMapUnavailable, match="disabled"):
        fast_map.preflight(tmp_path / "x.p01.hdf", MagicMock(), None)
    assert (
        fast_map.preflight(tmp_path / "x.p01.hdf", MagicMock(), None, storage_areas=True)[
            "storage_areas"
        ]
        == 1
    )
    fim.validate_2d_model.return_value = {"storage_areas": 0}
    render = fast_map.preflight(tmp_path / "x.p01.hdf", MagicMock(), None, storage_areas=False)
    assert "storage_areas" not in render and render["storage_areas_enabled"] is False


@patch("ras_commander.RasFim")
def test_product_functions_follow_the_preflight_opt_in(fim, tmp_path, new_engine, monkeypatch):
    """A render from preflight carries the storage-area setting; it wins over the env var."""
    monkeypatch.delenv(fast_map.STORAGE_AREAS_ENV, raising=False)
    fim.validate_2d_model.return_value = {"storage_areas": 1}
    fim.map_sloping_profiles.side_effect = lambda hdf, t, folder, **kw: _manifest(Path(folder))
    with pytest.raises(fast_map.FastMapUnavailable, match="disabled"):
        fast_map.map_plan(
            tmp_path / "x.p07.hdf", tmp_path / "t.tif", tmp_path / "a",
            map_types=["depth"], render={**_SLOPING, "storage_areas_enabled": False},
            product_writer="rasterio",
        )
    out = tmp_path / "b"
    fast_map.map_plan(
        tmp_path / "x.p07.hdf", tmp_path / "t.tif", out,
        map_types=["depth"], render={**_SLOPING, "storage_areas_enabled": True},
        product_writer="rasterio",
    )
    details = json.loads((out / fast_map.FAST_MAP_MANIFEST).read_text())["ras2cng"]
    assert details["storage_areas"] == 1 and details["storage_areas_opt_in"] is True


@patch("ras_commander.RasFim")
def test_sloping_storage_area_plan_draws_level_pools(fim, tmp_path, new_engine):
    fim.validate_2d_model.return_value = {"storage_areas": 1}
    fim.map_sloping_profiles.side_effect = lambda hdf, t, folder, **kw: _manifest(Path(folder))
    out = tmp_path / "p07"
    result = fast_map.map_plan(
        tmp_path / "x.p07.hdf", tmp_path / "t.tif", out,
        map_types=["wse", "depth", "velocity"], render=_SLOPING, velocity=True,
        product_writer="rasterio",
    )
    assert set(result) == {"wse", "depth"}, "velocity is refused with storage areas"
    kwargs = fim.map_sloping_profiles.call_args.kwargs
    assert kwargs["storage_areas"] is True and "velocity" not in kwargs
    details = json.loads((out / fast_map.FAST_MAP_MANIFEST).read_text())["ras2cng"]
    assert details["storage_areas"] == 1
    assert details["storage_area_method"] == "storage-area-level-pool/1"


@patch("ras_commander.RasFim")
def test_horizontal_storage_area_plan_names_the_pool_profile(fim, tmp_path, new_engine):
    fim.validate_2d_model.return_value = {"storage_areas": 1}
    fim.map_horizontal_profiles.side_effect = lambda c, t, folder, **kw: _manifest(Path(folder))
    fast_map.map_plan(
        tmp_path / "x.p07.hdf", tmp_path / "t.tif", tmp_path / "out",
        map_types=["depth"], render=_HORIZONTAL,
    )
    assert fim.map_horizontal_profiles.call_args.kwargs["storage_areas"] == {"wsel_max": "Max"}


@patch("ras_commander.RasFim")
def test_plan_without_storage_areas_passes_nothing_new(fim, tmp_path, new_engine):
    fim.validate_2d_model.return_value = {"storage_areas": 0}
    fim.map_sloping_profiles.side_effect = lambda hdf, t, folder, **kw: _manifest(Path(folder))
    fast_map.map_plan(
        tmp_path / "x.p01.hdf", tmp_path / "t.tif", tmp_path / "out",
        map_types=["depth"], render=_SLOPING, product_writer="rasterio",
    )
    assert "storage_areas" not in fim.map_sloping_profiles.call_args.kwargs


@patch("ras_commander.RasFim")
def test_boundary_refuses_storage_areas(fim, tmp_path, new_engine):
    fim.validate_2d_model.return_value = {"storage_areas": 1}
    with pytest.raises(fast_map.FastMapUnavailable, match="storage-area"):
        fast_map.map_boundary(
            tmp_path / "x.p07.hdf", tmp_path / "t.tif", tmp_path / "t.hdf", tmp_path / "out",
            render=_SLOPING,
        )
    fim.map_inundation_boundaries.assert_not_called()


# ---------------------------------------------------------------------------
# Velocity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("render", "requested", "expected"),
    [
        (_SLOPING, None, "rendered"),
        (_HORIZONTAL, None, "horizontal"),
        (_PRETTY, None, None),          # opt-in
        (_PRETTY, True, "rendered"),
        ({**_PRETTY, "reduce_shallow_to_horizontal": True}, True, None),
        (_SLOPING, False, None),
        ({**_SLOPING, "storage_areas": 1}, True, None),
    ],
)
def test_velocity_plan(new_engine, render, requested, expected):
    depth, reason = fast_map.velocity_plan(render, requested)
    assert depth == expected
    assert (reason is None) == (expected is not None)


def test_velocity_stays_opt_in_on_older_engines(monkeypatch):
    monkeypatch.setattr(fast_map, "velocity_supported", lambda: True)
    monkeypatch.setattr(fast_map, "engine_method", lambda kind: {})
    assert fast_map.velocity_plan(_SLOPING, None) == (
        None, "velocity is opt-in on this fast-map (--fast-map-velocity)"
    )
    assert fast_map.velocity_plan(_SLOPING, True) == ("rendered", None)
    assert fast_map.velocity_plan(_HORIZONTAL, True)[0] is None


@patch("ras_commander.RasFim")
def test_horizontal_velocity_renders_sloping_clipped_by_horizontal_depth(fim, tmp_path, new_engine):
    fim.validate_2d_model.return_value = {"storage_areas": 0}
    fim.map_sloping_profiles.side_effect = (
        lambda hdf, t, folder, **kw: _manifest(Path(folder), velocity=True)
    )
    out = tmp_path / "p01"
    result = fast_map.map_velocity(
        tmp_path / "x.p01.hdf", tmp_path / "t.tif", out, render=_HORIZONTAL,
        velocity_depth="horizontal", terrain_hdf=tmp_path / "T.hdf", terrain_kind="source",
    )
    assert result == {"velocity": [out / "Velocity (Max).tif"]}
    assert (out / "Velocity (Max).tif").read_bytes() == b"vel"
    assert not (out / "Depth (Max).tif").exists(), "WSE/Depth of this call are discarded"
    kwargs = fim.map_sloping_profiles.call_args.kwargs
    assert kwargs["render_mode"] == "sloping" and kwargs["velocity"] is True
    assert kwargs["velocity_depth"] == "horizontal" and kwargs["product_writer"] == "rasterio"
    assert kwargs["terrain_hdf"] == tmp_path / "T.hdf"
    details = json.loads((out / fast_map.FAST_MAP_VELOCITY_MANIFEST).read_text())["ras2cng"]
    assert details["velocity_depth"] == "horizontal" and details["terrain_kind"] == "source"
    assert not list(out.glob(".fast-map-velocity-*"))


@patch("ras_commander.RasFim")
def test_map_velocity_refuses_storage_areas(fim, tmp_path, new_engine):
    fim.validate_2d_model.return_value = {"storage_areas": 1}
    with pytest.raises(fast_map.FastMapUnavailable, match="storage-area"):
        fast_map.map_velocity(
            tmp_path / "x.p07.hdf", tmp_path / "t.tif", tmp_path / "out", render=_SLOPING,
        )


# ---------------------------------------------------------------------------
# Max D x V, D x V^2, Froude
# ---------------------------------------------------------------------------


def _derived_frame(folder: Path, products) -> pd.DataFrame:
    rows = []
    for product in products:
        tif = folder / f"14_max_{product}.tif"
        tif.write_bytes(product.encode())
        rows.append({"product": product, "tif": str(tif), "valid_pixels": 973956})
    frame = pd.DataFrame(rows)
    frame.attrs["max_derived"] = {"method": "reduce_max/1", "times": 433}
    return frame


@pytest.mark.parametrize(("render", "velocity_depth"), [(_SLOPING, "rendered"), (_HORIZONTAL, "horizontal")])
@patch("ras_commander.RasFim")
def test_map_derived_names_products_like_rasmapper(fim, tmp_path, new_engine, render, velocity_depth):
    fim.validate_2d_model.return_value = {"storage_areas": 0}
    fim.map_derived_max.side_effect = (
        lambda hdf, t, folder, **kw: _derived_frame(Path(folder), kw["products"])
    )
    out = tmp_path / "p05"
    result = fast_map.map_derived(
        tmp_path / "x.p05.hdf", tmp_path / "t.tif", out,
        map_types=["froude", "depth_x_velocity_sq", "depth_x_velocity", "wse"], render=render,
    )
    assert result == {
        "depth_x_velocity": [out / "D _ V (Max).tif"],
        "depth_x_velocity_sq": [out / "D _ V^2 (Max).tif"],
        "froude": [out / "Froude (Max).tif"],
    }
    kwargs = fim.map_derived_max.call_args.kwargs
    assert kwargs["products"] == ("depth_x_velocity", "depth_x_velocity_squared", "froude")
    assert kwargs["render_mode"] == "sloping" and kwargs["velocity_depth"] == velocity_depth
    assert kwargs["max_inflight_profiles"] == fast_map.DERIVED_MAX_INFLIGHT
    details = json.loads((out / fast_map.FAST_MAP_DERIVED_MANIFEST).read_text())
    assert details["max_derived"]["method"] == "reduce_max/1"
    assert details["products"]["froude"]["valid_pixels"] == 973956


@pytest.mark.parametrize(
    ("render", "enabled", "ok"),
    [(_SLOPING, True, True), (_HORIZONTAL, True, True), (_PRETTY, True, False),
     (_SLOPING, False, False), ({**_SLOPING, "storage_areas": 1}, True, False)],
)
def test_derived_plan(new_engine, render, enabled, ok):
    with patch("ras_commander.RasFim") as fim:
        fim.map_derived_max = MagicMock()
        assert (fast_map.derived_plan(render, enabled) is None) is ok


# ---------------------------------------------------------------------------
# Duration and storage areas in whole-simulation products
# ---------------------------------------------------------------------------


def test_whole_simulation_types(new_engine, monkeypatch):
    types, notes = fast_map.whole_simulation_types(
        ["wse", "arrival_time", "duration", "percent_inundated"], _SLOPING
    )
    assert types == ["arrival_time", "percent_inundated", "duration"] and notes == []
    types, notes = fast_map.whole_simulation_types(
        ["arrival_time", "duration"], {**_SLOPING, "storage_areas": 1}
    )
    assert types == ["arrival_time"] and "storage-area" in notes[0]
    # An engine that maps duration on level pools (storage_area_products).
    record = fast_map.engine_method("whole_simulation")
    monkeypatch.setattr(fast_map, "engine_method", lambda kind: dict(
        record, storage_area_products=["arrival_time", "duration", "percent_inundated"])
        if kind == "whole_simulation" else {})
    types, notes = fast_map.whole_simulation_types(
        ["arrival_time", "duration"], {**_SLOPING, "storage_areas": 1}
    )
    assert types == ["arrival_time", "duration"] and notes == []
    monkeypatch.setattr(fast_map, "engine_method", lambda kind: {})
    types, notes = fast_map.whole_simulation_types(["duration"], _SLOPING)
    assert types == [] and "duration" in notes[0]


def _whole_manifest(folder: Path, products) -> pd.DataFrame:
    rows = []
    for product in products:
        tif = folder / f"{product}.tif"
        tif.write_bytes(product.encode())
        rows.append({"product": product, "status": "complete", "tif": str(tif), "units": "hours",
                     "output_times": 433, "wet_pixels": 10, "qualified": True})
    return pd.DataFrame(rows)


@patch("ras_commander.RasFim")
def test_whole_simulation_maps_duration_and_level_pools(fim, tmp_path, new_engine, monkeypatch):
    monkeypatch.setattr(fast_map, "plan_units", lambda hdf: "ft")
    fim.map_whole_simulation.side_effect = (
        lambda hdf, t, folder, **kw: _whole_manifest(Path(folder), kw["products"])
    )
    fim.validate_2d_model.return_value = {"storage_areas": 0}
    out = tmp_path / "p05"
    result = fast_map.map_whole_simulation(
        tmp_path / "x.p05.hdf", tmp_path / "t.tif", out,
        map_types=["arrival_time", "duration"], threshold=0.5, render=_SLOPING,
    )
    assert result["duration"] == [out / "Duration (0.5ft hrs).tif"]
    assert fim.map_whole_simulation.call_args.kwargs["products"] == ("arrival_time", "duration")
    assert "storage_areas" not in fim.map_whole_simulation.call_args.kwargs
    details = json.loads((out / fast_map.FAST_MAP_WHOLE_SIMULATION_MANIFEST).read_text())
    assert details["duration_rule"] == fast_map.DURATION_RULE

    fim.validate_2d_model.return_value = {"storage_areas": 1}
    out = tmp_path / "p07"
    result = fast_map.map_whole_simulation(
        tmp_path / "x.p07.hdf", tmp_path / "t.tif", out,
        map_types=["arrival_time", "duration"], threshold=0.5, render=_SLOPING,
    )
    assert set(result) == {"arrival_time"}, "duration is refused with level pools"
    kwargs = fim.map_whole_simulation.call_args.kwargs
    assert kwargs["storage_areas"] is True and kwargs["products"] == ("arrival_time",)

    # An engine that maps duration on level pools keeps duration in Rust.
    monkeypatch.setattr(fast_map, "storage_area_duration_supported", lambda: True)
    out = tmp_path / "p08"
    result = fast_map.map_whole_simulation(
        tmp_path / "x.p08.hdf", tmp_path / "t.tif", out,
        map_types=["arrival_time", "duration"], threshold=0.5, render=_SLOPING,
    )
    assert result["duration"] == [out / "Duration (0.5ft hrs).tif"]
    kwargs = fim.map_whole_simulation.call_args.kwargs
    assert kwargs["storage_areas"] is True
    assert kwargs["products"] == ("arrival_time", "duration")


# ---------------------------------------------------------------------------
# Native effective terrain
# ---------------------------------------------------------------------------


def _resolver(tmp_path, monkeypatch, *, effective=True, source=True,
              program_version="6.60", ras_version=None):
    """A resolver over an unmodified terrain HDF.

    No installed HEC-RAS is assumed (ras-commander detects no release, as on
    Linux), so the release comes from ``ras_version`` or the plan file's
    ``Program Version`` (``None`` writes no plan file).
    """
    if program_version is not None:
        (tmp_path / "a.p01").write_text(f"Plan Title=P\nProgram Version={program_version}\n")
    resolver = fast_map.TerrainResolver(
        tmp_path / "a.prj", tmp_path / "w", terrain_name="T", effective=effective,
        ras_version=ras_version,
    )
    real_resolve = fast_map.resolve_hecras_runtime
    monkeypatch.setattr(
        fast_map, "resolve_hecras_runtime",
        lambda prj, version: real_resolve(prj, version) if version else fast_map.HecRasRuntime(
            None, "project plan files", None, "no installed HEC-RAS release (test)"),
    )
    monkeypatch.setattr(fast_map, "source_terrain_supported", lambda: source)
    monkeypatch.setattr(fast_map, "effective_terrain_supported", lambda: True)
    monkeypatch.setattr(resolver, "_source", lambda plan: (tmp_path / "src.tif", tmp_path / "T.hdf"))
    monkeypatch.setattr(resolver, "_canonical", lambda tif: None)
    monkeypatch.setattr(resolver, "_terrain_hdf_for", lambda plan: tmp_path / "T.hdf")
    monkeypatch.setattr(resolver, "for_plan", lambda plan: tmp_path / "export.tif")
    # An unmodified terrain HDF: modified (or unreadable) terrains never reach Rust.
    import h5py

    with h5py.File(tmp_path / "T.hdf", "w") as handle:
        handle.create_group("Terrain")
    return resolver


@patch("ras_commander.RasFim")
def test_effective_terrain_comes_after_the_source_and_before_the_export(fim, tmp_path, monkeypatch):
    resolver = _resolver(tmp_path, monkeypatch)
    fim.build_effective_terrain.side_effect = lambda hdf, target, **kw: {"output": str(target)}
    kinds = []

    def run(tif, hdf, kind):
        kinds.append((kind, tif, hdf))
        if kind == fast_map.TERRAIN_SOURCE:
            raise fast_map.FastMapUnavailable("28 storage-area pixels lie outside the footprint")
        return "ok"

    assert fast_map.with_terrain(resolver, tmp_path / "a.p07.hdf", run)[1] == fast_map.TERRAIN_EFFECTIVE
    assert [k for k, _, _ in kinds] == ["source", "effective"]
    assert kinds[1][1] == tmp_path / "w" / "T.effective.tif" and kinds[1][2] is None
    # Built once per terrain HDF per run.
    fast_map.with_terrain(resolver, tmp_path / "a.p08.hdf", run)
    fim.build_effective_terrain.assert_called_once()
    assert fim.build_effective_terrain.call_args.args[0] == tmp_path / "T.hdf"


@patch("ras_commander.RasFim")
def test_a_refused_effective_terrain_falls_back_to_the_export(fim, tmp_path, monkeypatch):
    resolver = _resolver(tmp_path, monkeypatch, source=False)
    fim.build_effective_terrain.side_effect = RuntimeError("terrain has modifications ['hdf:Channel']")
    result, kind = fast_map.with_terrain(resolver, tmp_path / "a.p01.hdf", lambda t, h, k: k)
    assert kind == fast_map.TERRAIN_EXPORT
    assert any("modifications" in note for note in resolver.notes)


@pytest.mark.parametrize("program_version, release", [
    ("6.60", "6.6"), ("6.70", "6.7"), ("7.00", "7.0"), ("7.01", "7.0.1"), ("7.02", "7.0.2"),
])
@patch("ras_commander.RasFim")
def test_effective_terrain_runs_on_qualified_releases(fim, program_version, release,
                                                      tmp_path, monkeypatch):
    """6.6 and later, to the latest qualified (7.0.2), read from the plan files."""
    resolver = _resolver(tmp_path, monkeypatch, source=False, program_version=program_version)
    fim.build_effective_terrain.side_effect = lambda hdf, target, **kw: {"output": str(target)}
    plan = tmp_path / "a.p01.hdf"
    assert fast_map.with_terrain(resolver, plan, lambda t, h, k: k)[1] == fast_map.TERRAIN_EFFECTIVE
    route = resolver.effective_route(plan)
    assert route["route"] == fast_map.EFFECTIVE_ROUTE_NATIVE and route["reason"] is None
    assert route["hecras_release"] == release
    assert route["hecras_release_basis"] == f"Program Version {program_version} in a.p01"
    group = resolver.record_product_group(plan, "WSE/Depth", fast_map.TERRAIN_EFFECTIVE)
    assert group["terrain"] == "effective" and "route" not in group
    assert group["effective_terrain"]["route"] == fast_map.EFFECTIVE_ROUTE_NATIVE


@pytest.mark.parametrize("program_version, release", [
    ("6.50", "6.5"), ("6.41", "6.4.1"), ("6.31", "6.3.1"), ("5.07", "5.0.7"), ("7.10", "7.1"),
    ("7.03", "7.0.3"),
])
@patch("ras_commander.RasFim")
def test_unqualified_releases_send_an_unmodified_terrain_to_the_export(
    fim, program_version, release, tmp_path, monkeypatch
):
    """Base terrains on 6.5 and earlier differ from RAS Mapper, and releases
    after 7.0.2 are unqualified. The source TIFF is still tried first; only the
    effective terrain is skipped, with hecras_version_unqualified recorded."""
    resolver = _resolver(tmp_path, monkeypatch, program_version=program_version)
    kinds = []

    def run(tif, hdf, kind):
        kinds.append(kind)
        if kind == fast_map.TERRAIN_SOURCE:
            raise fast_map.FastMapUnavailable("28 storage-area pixels lie outside the footprint")
        return "ok"

    plan = tmp_path / "a.p01.hdf"
    assert fast_map.with_terrain(resolver, plan, run)[1] == fast_map.TERRAIN_EXPORT
    assert kinds == ["source", "export"]
    fim.build_effective_terrain.assert_not_called()
    route = resolver.effective_route(plan)
    assert route["route"] == fast_map.EFFECTIVE_ROUTE_RASMAPPER
    assert route["reason_code"] == fast_map.HECRAS_VERSION_UNQUALIFIED
    assert route["hecras_release"] == release
    assert route["reason"].startswith(f"[{fast_map.HECRAS_VERSION_UNQUALIFIED}]")
    assert any(fast_map.HECRAS_VERSION_UNQUALIFIED in n for n in resolver.notes)
    # MapResult's record and the route manifest: a separate "effective_terrain" entry.
    group = resolver.record_product_group(plan, "WSE/Depth", fast_map.TERRAIN_EXPORT)
    assert group["product_group"] == "WSE/Depth" and group["terrain"] == "export"
    assert group["effective_terrain"]["reason_code"] == fast_map.HECRAS_VERSION_UNQUALIFIED
    assert "product_groups" not in group["effective_terrain"]
    manifest = json.loads((tmp_path / "w" / fast_map.TERRAIN_ROUTE_MANIFEST).read_text())
    assert manifest["routes"] == []
    (entry,) = manifest["effective_terrain"]
    assert entry["reason_code"] == fast_map.HECRAS_VERSION_UNQUALIFIED
    assert entry["product_groups"]["a.p01.hdf"]["WSE/Depth"] == {"terrain": "export"}


@patch("ras_commander.RasFim")
def test_the_single_source_path_is_not_gated_by_release(fim, tmp_path, monkeypatch):
    """Mapping directly on the priority-1 source TIFF builds no effective
    terrain, so it is used on any release and nothing is recorded."""
    resolver = _resolver(tmp_path, monkeypatch, program_version="6.50")
    plan = tmp_path / "a.p01.hdf"
    assert fast_map.with_terrain(resolver, plan, lambda t, h, k: k)[1] == fast_map.TERRAIN_SOURCE
    fim.build_effective_terrain.assert_not_called()
    assert resolver.record_product_group(plan, "WSE/Depth", fast_map.TERRAIN_SOURCE) is None
    assert not (tmp_path / "w" / fast_map.TERRAIN_ROUTE_MANIFEST).exists()


@patch("ras_commander.RasFim")
def test_an_unresolved_release_fails_closed_to_the_export(fim, tmp_path, monkeypatch):
    resolver = _resolver(tmp_path, monkeypatch, source=False, program_version=None)
    plan = tmp_path / "a.p01.hdf"
    assert fast_map.with_terrain(resolver, plan, lambda t, h, k: k)[1] == fast_map.TERRAIN_EXPORT
    fim.build_effective_terrain.assert_not_called()
    route = resolver.effective_route(plan)
    assert route["reason_code"] == fast_map.HECRAS_VERSION_UNRESOLVED
    assert route["hecras_release"] is None and "--ras-version" in route["reason"]


@pytest.mark.parametrize("ras_version, kind", [
    ("7.0.2", fast_map.TERRAIN_EFFECTIVE), ("6.5", fast_map.TERRAIN_EXPORT),
])
@patch("ras_commander.RasFim")
def test_ras_version_decides_over_the_plan_files(fim, ras_version, kind, tmp_path, monkeypatch):
    resolver = _resolver(
        tmp_path, monkeypatch, source=False,
        program_version="6.50" if kind == fast_map.TERRAIN_EFFECTIVE else "7.02",
        ras_version=ras_version,
    )
    fim.build_effective_terrain.side_effect = lambda hdf, target, **kw: {"output": str(target)}
    plan = tmp_path / "a.p01.hdf"
    assert fast_map.with_terrain(resolver, plan, lambda t, h, k: k)[1] == kind
    assert resolver.effective_route(plan)["hecras_release_basis"] == f"--ras-version {ras_version}"


def test_project_program_release_takes_the_newest(tmp_path):
    (tmp_path / "m.p01").write_text("Plan Title=a\nProgram Version=6.50\n")
    (tmp_path / "m.g01").write_text("Geom Title=g\nProgram Version=7.02\n")
    (tmp_path / "m.p02").write_text("Plan Title=b\nProgram Version=6.60\n")
    (tmp_path / "m.p03.hdf").write_text("Program Version=9.99\n")  # not a text plan file
    assert fast_map.project_program_release(tmp_path) == ("7.0.2", "Program Version 7.02 in m.g01")
    assert fast_map.project_program_release(tmp_path / "missing") is None


@patch("ras_commander.RasFim")
def test_effective_terrain_can_be_disabled(fim, tmp_path, monkeypatch):
    resolver = _resolver(tmp_path, monkeypatch, effective=False, source=False)
    assert fast_map.with_terrain(resolver, tmp_path / "a.p01.hdf", lambda t, h, k: k)[1] == "export"
    fim.build_effective_terrain.assert_not_called()


# ---------------------------------------------------------------------------
# generate_result_maps routing
# ---------------------------------------------------------------------------


def _fake_ras(tmp_path):
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / "TestModel.prj").write_text("Proj Title=Test\nEnglish Units\n")
    (project_dir / "TestModel.p01.hdf").touch()
    ras = MagicMock()
    ras.project_name = "TestModel"
    ras.project_folder = str(project_dir)
    ras.plan_df = pd.DataFrame([{"plan_number": "01", "geometry_number": "01"}])
    return ras, project_dir


def _route(tmp_path, monkeypatch, render, real_preflight=False, **kwargs):
    """Run generate_result_maps with every fast-map group mocked; return calls.

    ``real_preflight`` keeps :func:`fast_map.preflight` (scope from the
    patched RasFim, render from ``render``) instead of returning ``render``.
    """
    ras, project_dir = _fake_ras(tmp_path)
    terrain = tmp_path / "dem.tif"
    terrain.write_bytes(b"x")
    out = tmp_path / "maps" / "p01"
    calls = {}

    def group(name, products):
        def fake(*args, **kw):
            calls[name] = kw
            return fast_map.FastMapProducts({p: [out / f"{p}.tif"] for p in products(kw)})
        return fake

    if real_preflight:
        monkeypatch.setattr(fast_map, "render_settings", lambda ras, mode: dict(render))
    else:
        monkeypatch.setattr(fast_map, "preflight", lambda plan, r, mode, **kw: dict(render))
    monkeypatch.setattr(fast_map, "map_plan", group(
        "plan", lambda kw: [t for t in kw["map_types"] if t in ("wse", "depth")]))
    monkeypatch.setattr(fast_map, "map_velocity", group("velocity", lambda kw: ["velocity"]))
    monkeypatch.setattr(fast_map, "map_derived", group("derived", lambda kw: kw["map_types"]))
    monkeypatch.setattr(fast_map, "map_whole_simulation", group("whole", lambda kw: kw["map_types"]))
    with patch("ras2cng.mapping.init_ras_project", return_value=ras), \
            patch("ras2cng.mapping._configure_rasprocess"), \
            patch("ras2cng.mapping._generate_plan_maps", return_value={}) as gen:
        results = generate_result_maps(
            project_dir, tmp_path / "maps", map_engine="fast-map", fast_map_terrain=terrain,
            **kwargs,
        )
    flags = gen.call_args.kwargs if gen.called else {}
    return results[0], calls, {k for k, v in flags.items() if v is True and k in fast_map_types()}


def test_relative_output_dir_is_resolved_before_rasmapper(tmp_path, monkeypatch):
    """RAS Mapper resolves a relative folder against the project directory."""
    ras, project_dir = _fake_ras(tmp_path)
    monkeypatch.chdir(tmp_path)
    with patch("ras2cng.mapping.init_ras_project", return_value=ras),             patch("ras2cng.mapping._configure_rasprocess"),             patch("ras2cng.mapping._generate_plan_maps", return_value={}) as gen:
        results = generate_result_maps(project_dir, "maps", map_engine="rasmapper")
    output_dir = gen.call_args.kwargs["output_dir"]
    assert output_dir.is_absolute() and output_dir == (tmp_path / "maps" / "p01").resolve()
    assert results[0].output_dir.is_absolute()


def fast_map_types():
    from ras2cng.mapping import MAP_TYPE_VARIABLES

    return set(MAP_TYPE_VARIABLES)


@pytest.mark.parametrize("render", [_SLOPING, _HORIZONTAL])
def test_default_routing_on_a_new_engine(tmp_path, monkeypatch, new_engine, render):
    with patch("ras_commander.RasFim") as fim:
        fim.map_derived_max = MagicMock()
        result, calls, rasmapper = _route(
            tmp_path, monkeypatch, render, froude=True, depth_x_velocity=True,
            duration=True, arrival_time=True, shear_stress=True,
        )
    assert rasmapper == {"shear_stress"}
    assert result.engines["velocity"] == "fast-map"
    assert calls["velocity"]["velocity_depth"] == (
        "horizontal" if render["mode"] == "horizontal" else "rendered"
    )
    assert calls["derived"]["map_types"] == ["depth_x_velocity", "froude"]
    assert calls["whole"]["map_types"] == ["arrival_time", "duration"]
    assert "velocity" not in calls["plan"], "WSE/Depth never carry velocity"


def test_storage_area_plan_keeps_unqualified_products_on_rasmapper(tmp_path, monkeypatch, new_engine):
    with patch("ras_commander.RasFim") as fim:
        fim.map_derived_max = MagicMock()
        result, calls, rasmapper = _route(
            tmp_path, monkeypatch, {**_SLOPING, "storage_areas": 1},
            froude=True, duration=True, arrival_time=True,
        )
    assert rasmapper == {"velocity", "froude", "duration"}
    assert result.engines["wse"] == result.engines["arrival_time"] == "fast-map"
    assert "velocity" not in calls and "derived" not in calls
    assert calls["whole"]["map_types"] == ["arrival_time"]


def test_storage_area_plan_opt_out_goes_to_rasmapper(tmp_path, monkeypatch, new_engine):
    """Opting out sends a storage-area plan wholly to RAS Mapper with the reason recorded."""
    monkeypatch.delenv(fast_map.STORAGE_AREAS_ENV, raising=False)
    with patch("ras_commander.RasFim") as fim:
        fim.validate_2d_model.return_value = {"storage_areas": 1}
        result, calls, rasmapper = _route(
            tmp_path, monkeypatch, _SLOPING, real_preflight=True, arrival_time=True,
            fast_map_storage_areas=False,
        )
    assert calls == {}, "no fast-map product group runs"
    assert rasmapper == {"wse", "depth", "velocity", "arrival_time"}
    assert set(result.engines.values()) == {"rasmapper"}
    assert set(result.fast_map_skipped) == {"wse", "depth", "velocity", "arrival_time"}
    assert "disabled" in result.fast_map_skipped["wse"]


def test_storage_area_plan_maps_level_pools_by_default(tmp_path, monkeypatch, new_engine):
    """User decision 2026-12-09: storage areas default on when supported."""
    monkeypatch.delenv(fast_map.STORAGE_AREAS_ENV, raising=False)
    with patch("ras_commander.RasFim") as fim:
        fim.validate_2d_model.return_value = {"storage_areas": 1}
        result, calls, rasmapper = _route(
            tmp_path, monkeypatch, _SLOPING, real_preflight=True, arrival_time=True,
        )
    assert calls["plan"]["render"]["storage_areas"] == 1
    assert calls["plan"]["render"]["storage_areas_enabled"] is True
    assert result.engines["wse"] == result.engines["arrival_time"] == "fast-map"
    assert rasmapper == {"velocity"}, "velocity is not qualified with storage areas"
    assert "velocity" in result.fast_map_skipped and "wse" not in result.fast_map_skipped


def test_sloping_pretty_velocity_is_opt_in(tmp_path, monkeypatch, new_engine):
    _, calls, rasmapper = _route(tmp_path, monkeypatch, _PRETTY)
    assert "velocity" not in calls and rasmapper == {"velocity"}
    (tmp_path / "b").mkdir()
    _, calls, rasmapper = _route(tmp_path / "b", monkeypatch, _PRETTY, fast_map_velocity=True)
    assert calls["velocity"]["velocity_depth"] == "rendered" and rasmapper == set()


def test_no_fast_map_velocity_and_derived(tmp_path, monkeypatch, new_engine):
    _, calls, rasmapper = _route(
        tmp_path, monkeypatch, _SLOPING, froude=True,
        fast_map_velocity=False, fast_map_derived=False,
    )
    assert "velocity" not in calls and "derived" not in calls
    assert rasmapper == {"velocity", "froude"}


def test_non_max_profile_does_no_terrain_work(tmp_path, monkeypatch, new_engine):
    (tmp_path / "x").mkdir()
    result, calls, rasmapper = _route(
        tmp_path / "x", monkeypatch, _SLOPING, profile="02JAN1999 13:00:00", arrival_time=True,
    )
    assert set(calls) == {"whole"}, "only whole-simulation products ignore the profile"
    assert rasmapper == {"wse", "depth", "velocity"}


def test_sloping_pretty_whole_simulation_is_decided_before_terrain_work(tmp_path, monkeypatch, new_engine):
    types, notes = fast_map.whole_simulation_types(["arrival_time", "duration"], _PRETTY)
    assert types == [] and "slopingPretty" in notes[0]
    _, calls, rasmapper = _route(tmp_path, monkeypatch, _PRETTY, arrival_time=True, velocity=False)
    assert "whole" not in calls and rasmapper == {"arrival_time"}
