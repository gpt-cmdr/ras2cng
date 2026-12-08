# `ras2cng` iGPU, Single-Pass COG & `fast-map` Acceleration — Baseline & Post-Change Benchmarks

Measured on **`CLB-08`** (`Intel Core i9-11900KF`, 8 cores, AVX-512, 63.6 GiB RAM, discrete `NVIDIA Quadro P2200` 5 GiB VRAM, Windows) using real computed HEC-RAS models from `BaldEagleCrkMulti2D`:

- **`BaldEagleDamBrk.p18.hdf`** (24.1 MB, pure 2D, 2 meshes `BaldEagleCr` + `Upper 2D Area`, 0 storage areas, 865 unsteady output steps) — qualifies for all 10 raster stored maps + inundation boundary.
- **`BaldEagleDamBrk.p07.hdf`** (482.6 MB, 2D mesh `BaldEagleCr` + 1 storage area `Reservoir Pool`, 700,555 storage-area pixels) — Phase 3 `fast_map_storage_areas` promotion benchmark.
- **`Terrain50`** (`Terrain50.dtm_20ft.tif`: 6,705 × 4,852 = 32.5M px @ 20.0 ft, 10.8 MB; `Terrain50.baldeagledem.tif`: 8,643 × 6,902 = 59.7M px @ 36.5045 ft, 169.9 MB; EPSG:2271).

Two engine environments were profiled on the same host and fixtures:
1. **Stock PyPI**: `terrio==0.7.0`, `ras-commander==0.119.0`, `ras-commander-fast-map==0.18.0`, `rio-cogeo==7.0.4`, `rasterio==1.5.2`, `duckdb==1.5.6`.
2. **CLB Fork Engine**: `terrio==0.5.0+gpt-cmdr.4` (streaming `shaded-relief`, streaming `warp`, native `area_matched` COG + report, `write_hecras_archive`), same `ras-commander-fast-map==0.18.0`.

> **GPU Status on Tested Builds:** Neither stock PyPI `terrio==0.7.0`, `terrio==0.5.0+gpt-cmdr.4`, nor `ras-commander-fast-map==0.18.0` ships `wgpu` GPU kernels yet (`terrio.gpu_info()` absent; `RasFim.get_engine_info()["gpu_acceleration"]` absent). All GPU paths implemented in `ras2cng` are strictly capability-detected, verified via unit/integration tests in `tests/test_accelerator.py`, and fall back cleanly to CPU/GDAL with zero errors. Default `RAS2CNG_ACCELERATOR` / `--accelerator` remains `"cpu"` until upstream GPU backends pass CLB 11th Gen fleet kill-tests.

---

## Stage 1 — Project Archive (`archive_project`: 10 geometries + `p18` results)

| Engine | `terrio` Build | Schema | Wall Clock (s) | Output Size (MB) | Speedup |
| --- | --- | --- | ---: | ---: | ---: |
| `python` (GeoParquet + DuckDB Hilbert) | `0.7.0` (stock) | `2.7` | 11.017 | 15.44 | 1.00× |
| `prefer-native` (fallback to Python) | `0.7.0` (stock) | `2.7` | 10.008 | 15.44 | 1.10× |
| `python` | `0.5.0+gpt-cmdr.4` | `2.7` | 9.140 | 15.50 | 1.21× |
| `prefer-native` (`archive_direct` Rust) | `0.5.0+gpt-cmdr.4` | `3.0` | **4.450** | 15.36 | **2.48×** |

With `archive_direct`, the `p18` plan results GeoParquet (`7` native summary layers) wrote in **0.127 s**.

---

## Stage 2 — `fast-map` Stored Maps (Current Multi-Invocation Baseline)

### 2A. Pure-2D `BaldEagleDamBrk.p18` (Window `5,936 × 4,069` = 24.2M px, 7 threads, `sloping` mode)

| Invocation | Products | Wall Clock (s) | Engine (s) | Repeated Setup (`geom`+`own`+`terr`, s) | Stream Write (s) | Share of Mapping |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| 1. `map_plan` | `WSE (Max)`, `Depth (Max)` | 1.595 | 1.364 | 0.198 | 1.011 | 0.5% |
| 2. `map_velocity` | `Velocity (Max)` | 1.884 | 0.625 | 0.226 | 0.191 | 0.6% |
| 3. `map_derived` | `D×V`, `D×V²`, `Froude` (865 timesteps) | **275.22** | — | — | — | **87.8%** |
| 4. `map_shear` | `Shear Stress (Max)` | 2.866 | 1.481 | 0.988 | 0.255 | 0.9% |
| 5. `map_whole_simulation` | `Arrival Time`, `Percent Inundated`, `Duration` | **22.33** | — | — | — | **7.1%** |
| 6. `map_boundary` (`native-serial`) | `Inundation Boundary (Max)` (199 polys, 115k verts) | 6.917 | 3.548 | — | — | 2.2% |
| **Total (6 separate invocations)** | **10 rasters + 1 vector** | **~313.4 s** | — | — | — | **100%** |

**Takeaway:** Time-series reductions (`map_derived` 275.2 s + `map_whole_simulation` 22.3 s) dominate 94.9% of full-plan mapping time on multi-timestep plans, while single-profile calls repeat terrain/geometry/ownership setup across 4–6 subprocess invocations. The capability-detected Phase 3 hook (`fast_map.plan_bundle_plan` / `fast_map.map_plan_bundle` wired in `mapping.py`) is staged to collapse invocations 1–5 into a single resident-terrain `plan-bundle/1` session as soon as `ras-commander-fast-map` exposes it.

### 2B. Bald Eagle `p07` Storage-Area Opt-In Benchmark (`Reservoir Pool`, 700,555 px, `5,937 × 4,070`)

| Plan & Product | Engine / Mode | Total (s) | Engine (s) | `storage_areas.prepare` (s) | `storage_render` (s) | `stream` (s) |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| `p07` `WSE (Max)` + `Depth (Max)` | `fast-map 0.18.0` (`storage_areas=True`) | **3.007** | 1.945 | 0.228 | 0.0044 | 1.044 |

`fast-map` `WSE + Depth` on `p07` already runs in **3.01 s** on `CLB-08`. `STORAGE_AREAS_DEFAULT` remains `False` (opt-in) pending full multi-product (`arrival_time` + `percent_inundated`) and `p04` qualification against RAS Mapper across CLB 11th Gen fleet machines.

---

## Stage 3 — Area-Matched COG Creation (`cog.py`: GDAL VRT vs Single-Pass `terrio` vs `adopt_existing`)

All output COGs passed the hard `rio_cogeo.cog_validate(path)[0] == True` acceptance gate.

| Raster | Dimensions (Pixels) | Source (MB) | GDAL VRT + Sidecars (s) | GDAL Sidecar Temp I/O (MB / Levels) | Single-Pass `terrio 0.5.0.4` (s) | `adopt_existing` Validation + Copy (s) | Speedup (`terrio` vs GDAL) | Speedup (`adopt` vs GDAL) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `depth_max` | 5,936 × 4,069 (24.2M) | 5.33 | 1.326 | 1.42 MB (4 lvls) | **0.483** | **0.021–0.033** | **2.75×** | **40–64×** |
| `wse_max` | 5,936 × 4,069 (24.2M) | 3.92 | 1.393 | 0.76 MB (4 lvls) | **0.261** | **0.019–0.020** | **5.34×** | **65–73×** |
| `terrain_dtm20ft` | 6,705 × 4,852 (32.5M) | 10.80 | 2.357 | 3.29 MB (4 lvls) | **0.478** | **0.021–0.053** | **4.93×** | **43–112×** |
| `terrain_baldeagledem` | 8,643 × 6,902 (59.7M) | 169.91 | 10.530 | **52.24 MB** (5 lvls) | **1.434** | **0.054–0.056** | **7.34×** | **188–196×** |

**Takeaway:**
- On `terrio-clb`, single-pass area-matched COG writing eliminates all temporary sidecar overview TIFFs (up to **52.24 MB** on `Terrain50.baldeagledem`) and runs **2.8–7.3× faster** than GDAL VRT + sidecars while producing `rio-cogeo`-valid COGs with `overview_area_ratios` written directly from the overview pass (`ratio_source="terrio"`).
- When `fast-map` delivers single-pass `final_format` COGs with `overview_resampling="area_matched"`, `cog.adopt_area_matched_cog` (`adopt_existing=True`) validates with `rio-cogeo` and skips the rewrite entirely (**40–196× faster** than GDAL VRT, **0.02–0.06 s** per raster). Note `fast-map 0.18.0` currently advertises `native_final_format.overview_resampling = ["average"]`, so `final_format_area_matched_supported()` safely returns `False` until `area_matched` ships upstream.

---

## Stage 4 — Raster PMTiles Pipeline (`raster_tiles.py`) & Intermediate Temp-TIFF I/O

### 4A. Per-Stage Wall-Clock & Temp-TIFF Disk Churn

| Layer (Max Zoom) | Backend Path | Total (s) | `dem` (s) | `numpy` Blend (s) | `warp` (s) | PMTiles Encode (s) | Temp `relief.tif` (MB) | Temp `display-3857.tif` (MB) | Total Temp TIFF I/O (MB) | Final PMTiles (MB) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `depth_max` (z14, `NEAREST`) | Stock `0.7.0` (`in-memory`) | 2.808 | 0.193 | — | 1.626 | 1.211 | 0.00 | 0.00 | 0.00 | 1.52 |
| `depth_max` (z14, `NEAREST`) | Fork `0.5.0.4` (`streaming-cpu`) | **2.452** | 0.337 | — | 2.035 | 0.285 | 2.12 | 1.75 | **3.87** | 1.52 |
| `terrain_dtm20ft` shaded (z14, `AVERAGE`) | Stock `0.7.0` (`in-memory`) | 5.741 | 0.543 | 1.109 | 2.000 | 1.847 | 0.00 | 0.00 | 0.00 | 4.95 |
| `terrain_dtm20ft` shaded (z14, `AVERAGE`) | Fork `0.5.0.4` (`streaming-cpu`) | **3.982** | 0.888 | 0.000 | 2.914 | 0.579 | 10.37 | 7.80 | **18.17** | 4.95 |
| `terrain_baldeagledem` shaded (z13, `AVERAGE`) | Stock `0.7.0` (`in-memory`) | 10.425 | 1.231 | 2.284 | 3.035 | 3.971 | 0.00 | 0.00 | 0.00 | 52.85 |
| `terrain_baldeagledem` shaded (z13, `AVERAGE`) | Fork `0.5.0.4` (`streaming-cpu`) | 10.456 | 2.645 | 0.000 | 4.899 | 1.896 | **150.24** | **93.19** | **243.43** | 52.85 |

**Takeaway:** On `terrain_baldeagledem` (59.7M px), streaming `terrio` writes **243.43 MB** of temporary LZW GeoTIFF intermediates (`150.24 MB` shaded relief + `93.19 MB` warped EPSG:3857) — **4.6× larger than the 52.85 MB PMTiles output** — and spends **80% of pipeline time** (`7.54 s` of `9.44 s`) in `dem` + `warp` + intermediate TIFF encode/decode. The staged `_render_fused` hook in `ras2cng/raster_tiles.py` is ready to eliminate both temporary TIFFs (`intermediate_tifs=0`) once `terrio-clb` exposes `raster_tiles_from_source` / fused `raster_tiles`.

### 4B. Wet-Area Preservation & RGB Parity Verification

| Check | Result | Acceptance Gate | Status |
| --- | --- | --- | --- |
| `depth_max.pmtiles` `NEAREST` wet-area ratio (z10 vs z14) | **0.9969×** (`3,655 × 256 = 935,680` vs `938,632` wet px) | `~1.000×` (no wet-area inflation) | **PASS** |
| `depth_max` RGB parity (`streaming` vs `in-memory`, 52 z14 tiles) | Mean **0.0005 / 255**, Max **1 / 255** | `<= 1/255` average RGB | **PASS** |
| `terrain_dtm20ft_shaded` RGB parity (103 z14 tiles) | Mean **0.0002 / 255**, Max **1 / 255** | `<= 1/255` average RGB | **PASS** |
| `terrain_baldeagledem_shaded` RGB parity (594 z13 tiles) | Mean **0.0000 / 255**, Max **0 / 255** (bit-exact) | `<= 1/255` average RGB | **PASS** |

---

## Stage 5 — Terrain Consolidation (`terrain.py`: 2× Whole-Multiple Downsampling to `73.009 ft`)

| Merge Engine | `terrio` Build | Actual Engine Used | Wall Clock (s) | Output (MB) | Speedup |
| --- | --- | --- | ---: | ---: | ---: |
| `rasterio` (blockwise) | `0.7.0` / `0.5.0.4` | `rasterio` | 6.398–6.441 | 46.48 | 1.00× |
| `terrio` (fallback on stock) | `0.7.0` (stock) | `rasterio` (clean fallback) | 6.926 | 46.48 | 0.92× |
| `terrio` (`terrio.warp`) | `0.5.0+gpt-cmdr.4` | `terrio` | **2.730** | 63.28 | **2.36×** |

---

## Kill-Test Readiness Summary

| Phase | Implemented in `ras2cng` | Upstream Readiness Needed for GPU Activation |
| --- | --- | --- |
| **Phase 0** | Complete end-to-end profiling on `CLB-08` across all 5 stages (stock PyPI + `terrio-clb` fork) | Run Kill-Test 0A on `CLB01` (UHD 750) & `CLB09` (P750) once `terrio-clb` GPU wheel lands |
| **Phase 1** | `ras2cng/accelerator.py`, `RAS2CNG_ACCELERATOR` / `--accelerator` (default `"cpu"`), UMA `RAS2CNG_TERRIO_MAX_MEMORY_MIB`, manifest & `MapResult` provenance | Upstream `terrio.gpu_info()` and `RasFim.get_engine_info()["gpu_acceleration"]` |
| **Phase 2** | Single-pass `terrio` COG + `adopt_area_matched_cog` (`rio-cogeo` hard gate), fused zero-temp-file `_render_fused` + streaming GPU kwargs in `raster_tiles.py`, GPU warp hooks in `warp.py` & `terrain.py` | Upstream `terrio-clb` `raster_tiles_from_source` / GPU `dem` & `warp` |
| **Phase 3** | Capability-detected `fast_map.plan_bundle_plan` / `map_plan_bundle` + `final_format` area-matched COG wire spec + UMA memory cap; `fast_map_storage_areas` default stays `False` | Upstream `fast-map` `plan-bundle/1`, `final_format` `area_matched`, and `p07`/`p04` storage-area promotion sign-off |
