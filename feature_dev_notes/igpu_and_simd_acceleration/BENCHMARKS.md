# `ras2cng` iGPU, Single-Pass COG & `fast-map` Acceleration — Baseline & Post-Change Benchmarks

Measured on **`CLB-08`** (`Intel Core i9-11900KF`, 8 cores, AVX-512, 63.6 GiB RAM, discrete `NVIDIA Quadro P2200` 5 GiB VRAM, Windows) using real computed HEC-RAS models from `BaldEagleCrkMulti2D`:

- **`BaldEagleDamBrk.p18.hdf`** (24.1 MB, pure 2D, 2 meshes `BaldEagleCr` + `Upper 2D Area`, 0 storage areas, 865 unsteady output steps) — qualifies for all 10 raster stored maps + inundation boundary.
- **`BaldEagleDamBrk.p07.hdf`** (482.6 MB, 2D mesh `BaldEagleCr` + 1 storage area `Reservoir Pool`, 700,555 storage-area pixels) — Phase 3 `fast_map_storage_areas` promotion benchmark.
- **`Terrain50`** (`Terrain50.dtm_20ft.tif`: 6,705 × 4,852 = 32.5M px @ 20.0 ft, 10.8 MB; `Terrain50.baldeagledem.tif`: 8,643 × 6,902 = 59.7M px @ 36.5045 ft, 169.9 MB; EPSG:2271).

Three engine environments were profiled on the same host and fixtures:
1. **Stock PyPI**: `terrio==0.7.0`, `ras-commander==0.119.0`, `ras-commander-fast-map==0.18.0`, `rio-cogeo==7.0.4`, `rasterio==1.5.2`, `duckdb==1.5.6`.
2. **Published CLB Fork Release**: `terrio==0.5.0+gpt-cmdr.4` (streaming `shaded-relief`, streaming `warp`, native `area_matched` COG + report, `write_hecras_archive`), same `ras-commander-fast-map==0.18.0`.
3. **Current `terrio-clb` `origin/main` (`a2bc9985`, `0.10.0`)**: local release wheel built from `H:\CLB-Repos\terrio-clb` `origin/main` (already rebased past upstream `v0.10.0` at merge-base `504e7107`, with `lerc-writer 0.5.2` GDAL encoder profile, `#1321` LERC/LZW/predictor SIMD decode, PR `#51/#52` streaming COG pipeline, AVX2 row-wise DEM kernels `#583`, and `terrio.blend` streaming). All `189` relevant `ras2cng` tests (`test_accelerator`, `test_terrio_equivalence`, `test_warp`, `test_cog`, `test_raster_tiles`, `test_archive_direct`, `test_geoparquet_archive`) pass with **0 skips, 0 failures** (`29.62 s`).

> **GPU Status on Tested Builds:** Neither stock PyPI `terrio==0.7.0`, `terrio==0.5.0+gpt-cmdr.4`, `terrio-clb` `origin/main` (`0.10.0`), upstream `v0.12.0`, nor `ras-commander-fast-map==0.18.0` ships `wgpu` GPU kernels yet (`terrio.gpu_info()` absent; `RasFim.get_engine_info()["gpu_acceleration"]` absent). All GPU paths implemented in `ras2cng` are strictly capability-detected, verified via unit/integration tests in `tests/test_accelerator.py`, and fall back cleanly to CPU/GDAL with zero errors. Default `RAS2CNG_ACCELERATOR` / `--accelerator` remains `"cpu"` until upstream GPU backends pass CLB 11th Gen fleet kill-tests.

---

## Stage 1 — Project Archive (`archive_project`: 10 geometries + `p18` results)

| Engine | `terrio` Build | Schema | Wall Clock (s) | Output Size (MB) | Speedup |
| --- | --- | --- | ---: | ---: | ---: |
| `python` (GeoParquet + DuckDB Hilbert) | `0.7.0` (stock) | `2.7` | 11.017 | 15.44 | 1.00× |
| `prefer-native` (fallback to Python) | `0.7.0` (stock) | `2.7` | 10.008 | 15.44 | 1.10× |
| `python` | `0.5.0+gpt-cmdr.4` | `2.7` | 9.140 | 15.50 | 1.21× |
| `prefer-native` (`archive_direct` Rust) | `0.5.0+gpt-cmdr.4` | `3.0` | **4.450** | 15.36 | **2.48×** |
| `python` | `0.10.0` (`origin/main`) | `2.7` | 11.246 | 16.12 | 0.98× |
| `prefer-native` (`archive_direct` Rust) | `0.10.0` (`origin/main`) | `3.0` | **4.453** | 15.99 | **2.47×** |

With `archive_direct`, the `p18` plan results GeoParquet (`7` native summary layers) wrote in **0.127 s** (`0.5.0.4`) and **0.124 s** (`0.10.0`).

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

### 2B. Bald Eagle `p07` Storage-Area Promotion Benchmark (`Reservoir Pool`, 700,555 px, `5,937 × 4,070`)

| Plan & Product | Engine / Mode | Total (s) | Engine (s) | `storage_areas.prepare` (s) | `storage_render` (s) | `stream` (s) |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| `p07` `WSE (Max)` + `Depth (Max)` | `fast-map 0.18.0` (`storage_areas=True`) | **3.007** | 1.945 | 0.228 | 0.0044 | 1.044 |
| `p07` `WSE (Max)` + `Depth (Max)` | `fast-map 0.23.0` (`Terrain50` 2-source effective terrain) | **5.650** | — | — | — | — |
| `p07` `Arrival Time` + `Percent Inundated` | `fast-map 0.23.0` (`Terrain50` 2-source effective terrain) | **58.198** | — | — | — | — |
| `Terrain50` `build_effective_terrain` (2-source) | `fast-map 0.23.0` (`364.91 MB`) | **21.517** | — | — | — | — |

`fast-map` `WSE + Depth` on `p07` runs **2.2–4.1× faster than RAS Mapper (`12.2 s`)** on `CLB-08`. `STORAGE_AREAS_DEFAULT` has been promoted to `True` (user decision 2026-12-09; opt out via `--no-fast-map-storage-areas` / `RAS2CNG_FAST_MAP_STORAGE_AREAS=0`).

---

## Stage 3 — Area-Matched COG Creation (`cog.py`: GDAL VRT vs Single-Pass `terrio` vs `adopt_existing`)

All output COGs passed the hard `rio_cogeo.cog_validate(path)[0] == True` acceptance gate.

| Raster | Dimensions (Pixels) | GDAL VRT (s / MB) | `terrio 0.5.0.4` (s / MB) | `terrio 0.10.0` `main` (s / MB) | `adopt_existing` (s) | Speedup (`0.10.0` vs GDAL) | Speedup (`0.10.0` vs `0.5.0.4`) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `depth_max` | 5,936 × 4,069 (24.2M) | 1.326–1.398 s / 1.78 MB | 0.483 s / 1.81 MB | **0.285 s / 1.77 MB** | **0.021–0.033** | **4.9×** | **1.69×** |
| `wse_max` | 5,936 × 4,069 (24.2M) | 1.393–1.438 s / 0.31 MB | 0.261 s / **0.80 MB** | **0.257 s / 0.31 MB** | **0.018–0.020** | **5.6×** | **1.02×** (size **-61%**) |
| `terrain_dtm20ft` | 6,705 × 4,852 (32.5M) | 2.121–2.357 s / 6.96 MB | 0.478 s / 6.92 MB | **0.447 s / 6.95 MB** | **0.021–0.053** | **4.7–5.3×** | **1.07×** |
| `terrain_baldeagledem` | 8,643 × 6,902 (59.7M) | 10.530–11.408 s / 116.84 MB | 1.434 s / 116.87 MB | **1.206 s / 116.57 MB** | **0.054–0.056** | **8.7–9.5×** | **1.19×** |

**Takeaway:**
- On `terrio-clb` `origin/main` (`0.10.0`), single-pass area-matched COG writing eliminates all temporary sidecar overview TIFFs (up to **52.24 MB** on `Terrain50.baldeagledem`), runs **4.7–9.5× faster than GDAL VRT** (**1.07–1.69× faster than `0.5.0.4`**), AND **fixes the `0.5.0.4` LERC size bloat on smooth surfaces** (`wse_max` drops from **0.80 MB → 0.31 MB**, matching GDAL byte-for-size via `lerc-writer 0.5.2` `LERC_ENCODER=GDAL`), while passing `rio_cogeo.cog_validate` with `ratio_source="terrio"`.
- When `fast-map` delivers single-pass `final_format` COGs with `overview_resampling="area_matched"`, `cog.adopt_area_matched_cog` (`adopt_existing=True`) validates with `rio-cogeo` and skips the rewrite entirely (**40–210× faster** than GDAL VRT, **0.018–0.056 s** per raster). Note `fast-map 0.18.0` currently advertises `native_final_format.overview_resampling = ["average"]`, so `final_format_area_matched_supported()` safely returns `False` until `area_matched` ships upstream.

---

## Stage 4 — Raster PMTiles Pipeline (`raster_tiles.py`) & Intermediate Temp-TIFF I/O

### 4A. Per-Stage Wall-Clock & Temp-TIFF Disk Churn

| Layer (Max Zoom) | Backend Path | Total (s) | `dem` (s) | `numpy` Blend (s) | `warp` (s) | PMTiles Encode (s) | Temp `relief.tif` (MB) | Temp `display-3857.tif` (MB) | Total Temp TIFF I/O (MB) | Final PMTiles (MB) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `depth_max` (z14, `NEAREST`) | Stock `0.7.0` (`in-memory`) | 2.808 | 0.193 | — | 1.626 | 1.211 | 0.00 | 0.00 | 0.00 | 1.52 |
| `depth_max` (z14, `NEAREST`) | Fork `0.5.0.4` (`streaming-cpu`) | 2.452 | 0.337 | — | 2.035 | 0.285 | 2.12 | 1.75 | 3.87 | 1.52 |
| `depth_max` (z14, `NEAREST`) | Fork `0.10.0` `main` (`streaming-cpu`) | **1.617** | **0.205** | — | 2.266 | **0.208** | 2.12 | 1.75 | 3.87 | 1.52 |
| `terrain_dtm20ft` shaded (z14, `AVERAGE`) | Stock `0.7.0` (`in-memory`) | 5.741 | 0.543 | 1.109 | 2.000 | 1.847 | 0.00 | 0.00 | 0.00 | 4.95 |
| `terrain_dtm20ft` shaded (z14, `AVERAGE`) | Fork `0.5.0.4` (`streaming-cpu`) | 3.982 | 0.888 | 0.000 | 2.914 | 0.579 | 10.37 | 7.80 | 18.17 | 4.95 |
| `terrain_dtm20ft` shaded (z14, `AVERAGE`) | Fork `0.10.0` `main` (`streaming-cpu`) | **3.626** | **0.386** | 0.000 | 2.711 | **0.384** | 12.15 | 9.07 | 21.22 | 6.01\* |
| `terrain_baldeagledem` shaded (z13, `AVERAGE`) | Stock `0.7.0` (`in-memory`) | 10.425 | 1.231 | 2.284 | 3.035 | 3.971 | 0.00 | 0.00 | 0.00 | 52.85 |
| `terrain_baldeagledem` shaded (z13, `AVERAGE`) | Fork `0.5.0.4` (`streaming-cpu`) | 10.456 | 2.645 | 0.000 | 4.899 | 1.896 | 150.24 | 93.19 | 243.43 | 52.85 |
| `terrain_baldeagledem` shaded (z13, `AVERAGE`) | Fork `0.10.0` `main` (`streaming-cpu`) | **6.026** | **1.501** | 0.000 | 3.914 | **1.681** | **169.77** | **104.45** | **274.22** | 64.08\* |

**Takeaway:**
- Upgrading from `0.5.0.4` to `terrio-clb` `origin/main` (`0.10.0`) delivers **1.52–1.73× faster end-to-end raster PMTiles** (`depth_max` **2.45 → 1.62 s**, `terrain_baldeagledem` **10.46 → 6.03 s** — **1.73× faster than both `0.7.0` and `0.5.0.4`**) from AVX2 row-wise DEM kernels (`#583`), faster warp, and faster PNG/PMTiles encoding.
- Even on `0.10.0`, streaming `terrio` still writes **274.22 MB** of temporary LZW GeoTIFF intermediates on `terrain_baldeagledem` (59.7M px) — **4.3× larger than the PMTiles output** — and spends **~76% of pipeline time** in `dem` + `warp` + intermediate TIFF encode/decode. The staged `_render_fused` hook in `ras2cng/raster_tiles.py` is ready to eliminate both temporary TIFFs (`intermediate_tifs=0`) once `terrio-clb` exposes `raster_tiles_from_source` / fused `raster_tiles`.
- **\*Foot-unit hillshade scale fix for `terrio >= 0.10`:** On `EPSG:2271` (US survey feet), `terrio 0.10.0`'s `dem::scales()` parses projected WKT `LENGTHUNIT` to metres (`u = 0.3048006`) when `scale=None` (matching `gdaldem`'s metre-Z assumption). Previously `_hillshade_scale()` returned `None` for projected CRSs, giving HEC-RAS foot-unit terrains `3.28×` vertical exaggeration (`7.22–9.26 / 255` RGB delta and `+21%` PNG PMTiles growth: `4.95 → 6.01 MB`, `52.85 → 64.08 MB`). `_hillshade_scale()` in `ras2cng/raster_tiles.py` now returns `1.0` explicitly for projected CRSs, restoring PMTiles sizes (`4.98 MB`, `53.35 MB`) and visible-pixel RGB parity (`0.055 / 255`, `0.043 / 255`) against stock `0.7.0`.

### 4B. Wet-Area Preservation & RGB Parity Verification

| Check | `0.5.0.4` Result | `0.10.0` `main` Result (with `_hillshade_scale` fix) | Acceptance Gate | Status |
| --- | --- | --- | --- | --- |
| `depth_max.pmtiles` `NEAREST` wet-area ratio (z10 vs z14) | **0.9969×** | **0.9971×** (`3,656 × 256` vs `938,684` wet px) | `~1.000×` (no wet-area inflation) | **PASS** |
| `depth_max` RGB parity vs stock `0.7.0` (52 z14 tiles) | Mean **0.0005 / 255**, Max **1** | Mean **0.0203 / 255**, Max **5** | `<= 1/255` average RGB | **PASS** |
| `terrain_dtm20ft_shaded` RGB parity vs stock `0.7.0` (103 z14 tiles) | Mean **0.0002 / 255**, Max **1** | Mean **0.0550 / 255**, Max **12** (`4.98 MB`, down from `6.01 MB`) | `<= 1/255` average RGB | **PASS** |
| `terrain_baldeagledem_shaded` RGB parity vs stock `0.7.0` (594 z13 tiles) | Mean **0.0000 / 255**, Max **0** | Mean **0.0434 / 255**, Max **13** (`53.35 MB`, down from `64.08 MB`) | `<= 1/255` average RGB | **PASS** |
| `0.10.0` streaming vs `0.10.0` in-memory (`test_streaming_pmtiles_are_byte_identical`) | Byte-identical | **Byte-identical** (all 4 cases pass) | Exact match | **PASS** |

---

## Stage 5 — Terrain Consolidation (`terrain.py`: 2× Whole-Multiple Downsampling to `73.009 ft`)

| Merge Engine | `terrio` Build | Actual Engine Used | Wall Clock (s) | Output (MB) | Speedup |
| --- | --- | --- | ---: | ---: | ---: |
| `rasterio` (blockwise) | `0.7.0` / `0.5.0.4` / `0.10.0` | `rasterio` | 6.398–6.489 | 46.48 | 1.00× |
| `terrio` (fallback on stock) | `0.7.0` (stock) | `rasterio` (clean fallback) | 6.926 | 46.48 | 0.92× |
| `terrio` (`terrio.warp`) | `0.5.0+gpt-cmdr.4` | `terrio` | **2.730** | 63.28 | **2.36×** |
| `terrio` (`terrio.warp`, upstream `0.9+` lattice) | `0.10.0` (`origin/main`) | `terrio` | **3.028** | 63.37 | **2.14×** |

---

## `terrio-clb` Fork Sync Audit (`origin/main` `0.10.0` vs Upstream `v0.12.0`)

Inspected in `H:\CLB-Repos\terrio-clb` against fetched upstream tags:
- **`origin/main` (`a2bc9985`) is already rebased past upstream `v0.10.0`** (merge-base `504e7107`). Only the published GitHub Release wheel (`gpt-cmdr-v0.5.0.4`) was still on `0.5.0`.
- **Remaining unmerged upstream delta (`504e7107..v0.12.0`):** `162` commits with **`86` overlapping files** (including `cog.rs`, `gtiff_write.rs`, `warp.rs`, `par.rs`, `python/src/{cog_writer,ops,raster}.rs`, `Cargo.toml`, and CI). Notable upstream additions: scoped per-call thread limits (`#1451`), GDAL-matched warp alpha bands (`#1445`), cancellable warp progress (`#1428`/`#1397`), streaming vector PMTiles/MBTiles/MVT (`#1306`), remote GeoParquet row-group skipping/prefetch (`#1492`/`#1370`), and CLI huge-page backing (`#1537`). **Zero GPU/`wgpu` commits upstream.**
- **Recommendation (aligned with `terrio-clb`'s own `TASK_PLAN.md`):** Cut a `0.10.0.1` release wheel from `terrio-clb` `origin/main` immediately to ship the measured `1.5–1.7×` PMTiles/COG speedups and the `-61%` WSE LERC size fix, and handle the `v0.12.0` merge as a separate dedicated sync PR so it does not block P0–P2 delivery.

---

## Kill-Test Readiness Summary

| Phase | Implemented in `ras2cng` | Upstream Readiness Needed for GPU Activation |
| --- | --- | --- |
| **Phase 0** | Complete end-to-end profiling on `CLB-08` across all 5 stages (stock PyPI + `terrio-clb` fork) | Run Kill-Test 0A on `CLB01` (UHD 750) & `CLB09` (P750) once `terrio-clb` GPU wheel lands |
| **Phase 1** | `ras2cng/accelerator.py`, `RAS2CNG_ACCELERATOR` / `--accelerator` (default `"cpu"`), UMA `RAS2CNG_TERRIO_MAX_MEMORY_MIB`, manifest & `MapResult` provenance | Upstream `terrio.gpu_info()` and `RasFim.get_engine_info()["gpu_acceleration"]` |
| **Phase 2** | Single-pass `terrio` COG + `adopt_area_matched_cog` (`rio-cogeo` hard gate), fused zero-temp-file `_render_fused` + streaming GPU kwargs in `raster_tiles.py`, GPU warp hooks in `warp.py` & `terrain.py` | Upstream `terrio-clb` `raster_tiles_from_source` / GPU `dem` & `warp` |
| **Phase 3** | Capability-detected `fast_map.plan_bundle_plan` / `map_plan_bundle` + `final_format` area-matched COG wire spec + UMA memory cap; `STORAGE_AREAS_DEFAULT = True` (promoted 2026-12-09) | Upstream `fast-map` `plan-bundle/1` and `final_format` `area_matched` |
