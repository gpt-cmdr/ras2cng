"""Shared Cloud Optimized GeoTIFF policy for ras2cng.

Every COG this repository writes goes through the helpers here so the overview
method, creation options, validation gate, and atomic replacement are decided in
exactly one place.  Downstream pipelines (RBFS ``clb_tx_webmap``, the LWI
webmap) consume ras2cng output, so a default fixed here is a default they
inherit instead of re-deriving.

Three things in this module are not the obvious implementation, and the reasons
matter:

``build_area_matched_overviews``
    A flood result raster is a continuous value *plus* an implicit wet/dry mask
    carried by nodata.  GDAL's ``average`` decimation marks a coarse cell valid
    when *any* contributing sub-cell is valid, so the wet mask grows at every
    overview level and the published inundation extent is larger than the model
    produced.  ``nearest`` preserves neither area nor value.  The builder here
    keeps the level-0 wet **area** by solving for a per-level coverage threshold
    and writes the **mean of wet contributors** for every cell it keeps wet.

``area_matched_cog``
    GDAL will not let a caller supply overview pixels directly, and the osgeo
    Python bindings are not a dependency.  The levels are therefore written as
    sidecar GeoTIFFs, attached to a VRT wrapper through ``<Overview>`` elements,
    and embedded by the COG driver with ``OVERVIEWS=FORCE_USE_EXISTING``.

``resolve_crs_authority``
    ``to_epsg(confidence_threshold=25)`` will hand back a code for a CRS that
    merely resembles a registered one.  A Texas Centric Albers definition in US
    survey feet has no exact EPSG match and the "closest" code, EPSG:3083, is
    the **metre** variant -- roughly 25,000 km of displacement.  Authority codes
    are only returned here when the linear unit and ellipsoid round-trip.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from dataclasses import dataclass, field
import math
import os
from pathlib import Path
import tempfile
from typing import Any, Iterator, Mapping, Sequence
import uuid
import warnings
import xml.etree.ElementTree as ET

LOGGER = logging.getLogger(__name__)

# --------------------------------------------------------------------------
# Policy defaults
# --------------------------------------------------------------------------

#: Internal tile size for every COG this repo writes.  Overview pyramids are
#: built until the top level fits inside a single block of this size.
DEFAULT_BLOCKSIZE = 512

#: ZSTD-in-TIFF needs a GDAL built with libzstd.  That is common but not
#: universal across tile servers, QGIS builds, and older client GDAL, and a
#: reader without it fails hard rather than degrading -- an artifact that will
#: not open is worse than one that is slightly larger.  Measured on 3000x3000
#: float32 rasters, DEFLATE costs 2% (terrain), 6% (depth) and 8% (WSE) against
#: ZSTD at the same predictor, with no measurable difference in windowed read
#: time.  Set ``RAS2CNG_COG_COMPRESS=ZSTD`` for internal archives that never
#: leave a known-good GDAL.
DEFAULT_COMPRESS = os.environ.get("RAS2CNG_COG_COMPRESS", "DEFLATE").upper()

#: Predictor 3 (floating point) is the textbook choice, and it is what every
#: float raster here gets -- ``YES`` is GDAL's "pick for me", which resolves to
#: 3 for Float32/Float64 and 2 for integer types.  Writing the literal ``3``
#: instead is a trap: GDAL *hard-fails* an integer raster with "PREDICTOR=3 is
#: only supported with Float32 or Float64", so a class or count raster on the
#: continuous path would abort the conversion rather than fall back.
#:
#: The RBFS stack pairs DEFLATE with predictor 2 throughout; do not copy that
#: pairing without measuring, because predictor 2 was 16-25% larger than
#: predictor 3 on every surface benchmarked here, including the smooth WSE case
#: where it is reported to win.  Override with ``RAS2CNG_COG_PREDICTOR=2``.
DEFAULT_PREDICTOR = os.environ.get("RAS2CNG_COG_PREDICTOR", "YES")

#: Ceiling on the level-0 pixel count the in-memory area-matched builder will
#: accept.  Above this the raster falls back to GDAL resampling and the reason
#: is recorded in the output's tags rather than silently ignored.
#:
#: Level 0 is streamed and never held whole, but the level-1 accumulators are
#: quarter-size and hold a float64 sum plus an int64 weight per cell -- roughly
#: ``4 bytes x pixel_count`` of resident memory, so the default ceiling costs
#: about 1.6 GB at its limit (a 20000x20000 raster).  Lower it on a memory-tight
#: host; raising it trades RAM for correct wet-area overviews on bigger rasters.
MAX_AREA_MATCHED_PIXELS = int(
    os.environ.get("RAS2CNG_AREA_MATCHED_MAX_PIXELS", 400_000_000)
)

def _parse_lerc_default(value: str) -> float | None:
    """Read the LERC default from the environment, allowing it to be switched off."""

    text = (value or "").strip().lower()
    if text in {"", "0", "off", "none", "no", "false", "lossless"}:
        return None
    try:
        tolerance = float(text)
    except ValueError as error:
        raise ValueError(
            f"RAS2CNG_LERC_MAX_Z_ERROR must be a positive number or 'off', got {value!r}"
        ) from error
    if not (tolerance > 0.0) or not math.isfinite(tolerance):
        raise ValueError(
            f"RAS2CNG_LERC_MAX_Z_ERROR must be a positive number or 'off', got {value!r}"
        )
    return tolerance


#: Default LERC tolerance, expressed **in the raster's own vertical units**.
#:
#: 0.01 is chosen for delivery of HEC-RAS result surfaces in US survey feet:
#: 0.01 ft is roughly an eighth of an inch, one to two orders of magnitude below
#: the accuracy of the terrain and boundary conditions any of these values were
#: computed from.  For water surface elevation, depth and velocity mapping it is
#: not a meaningful loss, and it buys 73-95% of the file size back.
#:
#: It is a **lossy** default, and two things follow.  It applies only to
#: floating-point rasters -- integer and categorical rasters stay lossless,
#: because a sub-unit tolerance on a count is pointless and on a class value is
#: meaningless.  And because the units are the raster's own, a model in metres
#: gets a 1 cm tolerance rather than a 3 mm one; check this value against your
#: units before trusting it.
#:
#: Turn it off with ``RAS2CNG_LERC_MAX_Z_ERROR=off`` (or pass
#: ``lerc_max_z_error=None``) for any raster whose values feed a downstream
#: calculation rather than a map.
DEFAULT_LERC_MAX_Z_ERROR: float | None = _parse_lerc_default(
    os.environ.get("RAS2CNG_LERC_MAX_Z_ERROR", "0.01")
)

#: Sentinel: the caller did not express an opinion, so the default applies.
_USE_DEFAULT_LERC: Any = object()

#: PROJ's own default authority-match confidence.  Anything lower will match a
#: CRS to a registered code that differs in linear unit or datum.
MIN_CRS_CONFIDENCE = 70

#: Extra COG creation options for large numeric terrain rasters.  ``SPARSE_OK``
#: matters because a HEC-RAS terrain is usually a small footprint inside a large
#: bounding box.
TERRAIN_CREATION_OPTIONS: dict[str, Any] = {"LEVEL": 9, "SPARSE_OK": "YES"}


#: Which engine writes area-matched COGs and validates layout: ``auto`` (the
#: default) uses terrio where the installed terrio can reproduce the GDAL path
#: exactly, ``terrio`` requires it, ``gdal`` keeps the rasterio/GDAL path and
#: ``rio-cogeo``.  See :func:`terrio_cog_writer` and :func:`area_matched_cog`.
COG_ENGINE_ENV = "RAS2CNG_COG_ENGINE"

#: Creation options terrio's COG writer acts on (GDAL's COG driver names).  An
#: option outside this set sends the write down the GDAL path rather than
#: being refused by terrio's strict option check.
_TERRIO_COG_OPTIONS = frozenset({
    "BIGTIFF", "BLOCKSIZE", "COMPRESS", "LEVEL", "MAX_Z_ERROR",
    "MAX_Z_ERROR_OVERVIEW", "NUM_THREADS", "OVERVIEWS", "OVERVIEW_COMPRESS",
    "OVERVIEW_PREDICTOR", "PREDICTOR", "SPARSE_OK",
})


def cog_engine() -> str:
    """Return the requested COG engine: ``auto``, ``terrio`` or ``gdal``."""

    value = os.environ.get(COG_ENGINE_ENV, "auto").strip().lower() or "auto"
    if value not in {"auto", "terrio", "gdal"}:
        raise ValueError(f"{COG_ENGINE_ENV} must be one of auto, terrio, gdal; got {value!r}")
    return value


def _terrio_signature_has(function: Any, *names: str) -> bool:
    """Whether ``function``'s signature has every parameter in ``names``.

    Matched as whole parameter names: ``band_metadata`` is not ``metadata``.
    """
    import re

    text = getattr(function, "__text_signature__", None) or ""
    return all(re.search(rf"(?<![\w]){re.escape(name)}\s*=", text) for name in names)


def terrio_cog_writer():
    """Return the ``terrio`` module when it writes ras2cng-compatible area-matched COGs, else ``None``.

    Capability-detected rather than version-pinned: requires ``Raster.write``
    to accept ``metadata=``, ``report_metadata=``, and
    ``area_matched_nan_valid=`` (gpt-cmdr/terrio #9 + #23, shipped in CLB
    builds >= 0.5.0.4).  Checking ``metadata=`` alone is not enough because
    upstream PyPI ``terrio >= 0.12.0`` added ``metadata=`` and an
    ``area_matched`` overview mode with different semantics (floor-sized
    overviews on odd dimensions, band-1 ``OVERVIEW_*`` tags, and omitted
    ``IMAGE_STRUCTURE.MAX_Z_ERROR`` on LERC).  Those installs cleanly fall
    back to the GDAL path.
    """

    if cog_engine() == "gdal":
        return None
    try:
        import terrio
    except ImportError:
        return None
    raster = getattr(terrio, "Raster", None)
    if raster is None or not _terrio_signature_has(
        getattr(raster, "write", None),
        "metadata",
        "report_metadata",
        "area_matched_nan_valid",
    ):
        return None
    return terrio


#: Tag names terrio writes from its own measurement when it can
#: (``report_metadata``, gpt-cmdr/terrio #23).  A re-COGed ras2cng COG carries
#: them in its source tags; terrio refuses a report name also given in
#: ``metadata``, so they are dropped from the copied source tags.
_TERRIO_REPORT_TAGS = {
    "area_ratios": "overview_area_ratios",
    "base_valid_pixels": "overview_base_valid_pixels",
}


def terrio_writes_report(terrio: Any) -> bool:
    """Whether terrio writes the area-matched report into the default domain.

    Capability-detected (gpt-cmdr/terrio #23): ``Raster.write`` takes
    ``report_metadata=`` (the measured ``overview_area_ratios`` /
    ``overview_base_valid_pixels`` go into the header with the overviews) and
    ``area_matched_nan_valid=`` (NaN under a numeric nodata counts as valid,
    as rasterio's mask and :func:`build_area_matched_overviews` treat it).
    With both, the :func:`_scan_area_matched` pre-pass is unnecessary.
    """

    raster = getattr(terrio, "Raster", None)
    return raster is not None and _terrio_signature_has(
        getattr(raster, "write", None), "report_metadata", "area_matched_nan_valid"
    )


def terrio_cog_validator():
    """Return ``terrio.validate_cog`` when available (gpt-cmdr/terrio #10), else ``None``."""

    if cog_engine() == "gdal":
        return None
    try:
        import terrio
    except ImportError:
        return None
    return getattr(terrio, "validate_cog", None)


class CogValidationUnavailable(RuntimeError):
    """Raised when ``rio-cogeo`` is not installed, so layout cannot be checked."""


class CogValidationError(ValueError):
    """Raised when a written artifact is not a valid Cloud Optimized GeoTIFF."""


# --------------------------------------------------------------------------
# Atomic replacement (M6)
# --------------------------------------------------------------------------


@contextmanager
def atomic_output(path: Path, *, suffix: str = "") -> Iterator[Path]:
    """Yield a staging path in ``path``'s directory; replace ``path`` on success.

    The partial is a hidden sibling in the *destination* directory so the
    rename stays on one filesystem and is therefore atomic, and it is
    PID/UUID-namespaced so concurrent writers cannot collide.  The previous
    good artifact is never removed until the replacement exists.
    """

    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    staged = destination.with_name(
        f".{destination.name}.partial-{os.getpid()}-{uuid.uuid4().hex[:8]}{suffix}"
    )
    try:
        yield staged
        if not staged.exists():
            raise FileNotFoundError(
                f"Staged output was never written and {destination} was left untouched: {staged}"
            )
        os.replace(staged, destination)
    finally:
        staged.unlink(missing_ok=True)


# --------------------------------------------------------------------------
# Overview level policy (I6)
# --------------------------------------------------------------------------


def overview_factors(
    width: int,
    height: int,
    *,
    blocksize: int = DEFAULT_BLOCKSIZE,
    max_levels: int = 30,
) -> list[int]:
    """Return decimation factors that continue until a level fits one block.

    Stopping earlier -- at 256 px, or capping the factor at 64 -- leaves a large
    raster without a cheap top level, so a zoomed-out read pulls many blocks
    from a mid-level overview instead of one block from the top.
    """

    if width <= 0 or height <= 0:
        return []
    factors: list[int] = []
    factor = 2
    while len(factors) < max_levels:
        previous = math.ceil(max(width, height) / (factor // 2 or 1))
        if previous <= blocksize:
            break
        factors.append(factor)
        factor *= 2
    return factors


# --------------------------------------------------------------------------
# CRS authority resolution (M3)
# --------------------------------------------------------------------------


def _linear_unit_factor(crs) -> float | None:
    try:
        axis = crs.axis_info[0]
    except (AttributeError, IndexError):
        return None
    factor = getattr(axis, "unit_conversion_factor", None)
    return float(factor) if factor else None


def _ellipsoid_matches(source, candidate) -> bool:
    left, right = source.ellipsoid, candidate.ellipsoid
    if left is None or right is None:
        return False
    for attribute in ("semi_major_metre", "inverse_flattening"):
        a = getattr(left, attribute, None)
        b = getattr(right, attribute, None)
        if a is None or b is None:
            # An unspecified inverse flattening (a sphere) is only comparable
            # when both sides agree it is unspecified.
            if a is not b:
                return False
            continue
        if not math.isclose(float(a), float(b), rel_tol=1e-9):
            return False
    return True


def resolve_crs_authority(
    crs: Any,
    *,
    min_confidence: int = MIN_CRS_CONFIDENCE,
) -> tuple[str, str] | None:
    """Return ``(authority, code)`` only when it is safe to publish as one.

    A match is rejected unless the registered definition round-trips the
    source's linear unit and ellipsoid.  That is precisely the check that
    separates a US-survey-foot Albers definition from the metre-based EPSG:3083
    a permissive threshold would happily return.
    """

    if crs is None:
        return None
    try:
        from pyproj import CRS as PyprojCRS

        if hasattr(crs, "to_wkt"):
            source = PyprojCRS.from_wkt(crs.to_wkt())
        else:
            source = PyprojCRS.from_user_input(crs)
        match = source.to_authority(min_confidence=min_confidence)
        if not match:
            return None
        candidate = PyprojCRS.from_authority(*match)
    except Exception:
        return None

    source_unit = _linear_unit_factor(source)
    candidate_unit = _linear_unit_factor(candidate)
    if source_unit is None or candidate_unit is None:
        return None
    if not math.isclose(source_unit, candidate_unit, rel_tol=1e-9):
        return None
    if not _ellipsoid_matches(source, candidate):
        return None
    return str(match[0]), str(match[1])


def describe_crs(crs: Any) -> dict[str, Any]:
    """Describe a CRS for a manifest without ever guessing an authority code.

    ``crs`` is advisory -- it is an authority string only when the code was
    verified, and the verbatim source definition otherwise.  ``proj4`` is the
    authoritative browser-side definition because proj4js bundles no EPSG data.
    """

    if crs is None:
        return {"crs": None, "authority": None, "proj4": None, "wkt": None}

    authority = resolve_crs_authority(crs)
    try:
        wkt = crs.to_wkt() if hasattr(crs, "to_wkt") else str(crs)
    except Exception:
        wkt = None
    try:
        proj4 = crs.to_proj4() if hasattr(crs, "to_proj4") else None
    except Exception:
        proj4 = None
    if proj4:
        # PROJ emits "+type=crs" style booleans as "=True"; strip so proj4js,
        # which does not understand the value form, still parses the string.
        proj4 = " ".join(
            token[:-5] if token.endswith("=True") else token for token in proj4.split()
        )
    if authority:
        label: str | None = f"{authority[0]}:{authority[1]}"
    else:
        try:
            label = (crs.to_string() if hasattr(crs, "to_string") else str(crs)) or None
        except Exception:
            label = wkt
    return {
        "crs": label,
        "authority": f"{authority[0]}:{authority[1]}" if authority else None,
        "proj4": proj4,
        "wkt": wkt,
    }


def assert_plausible_wgs84_bounds(bounds: Sequence[float], source: Any = None) -> None:
    """Fail fast when derived lon/lat bounds cannot be real.

    A wrong CRS almost always shows up here first: the transform succeeds and
    produces coordinates that are out of range, degenerate, or non-finite.
    """

    west, south, east, north = (float(value) for value in bounds)
    label = f" for {source}" if source else ""
    if not all(math.isfinite(value) for value in (west, south, east, north)):
        raise ValueError(f"Derived WGS84 bounds are not finite{label}: {bounds}")
    if not (-180.0 <= west <= 180.0 and -180.0 <= east <= 180.0):
        raise ValueError(f"Derived WGS84 longitude is out of range{label}: {bounds}")
    if not (-90.0 <= south <= 90.0 and -90.0 <= north <= 90.0):
        raise ValueError(f"Derived WGS84 latitude is out of range{label}: {bounds}")
    if east <= west or north <= south:
        raise ValueError(f"Derived WGS84 bounds are degenerate{label}: {bounds}")


# --------------------------------------------------------------------------
# Validation (M5)
# --------------------------------------------------------------------------


@dataclass
class CogValidation:
    """Outcome of the layout and display checks for one written raster."""

    path: Path
    valid: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    layout_checked: bool = False


def _check_layout(
    path: Path, *, require_rio_cogeo: bool = False
) -> tuple[bool, list[str], list[str]] | None:
    """Run the cloud-optimized layout check; ``None`` when no checker is installed.

    terrio's ``validate_cog`` (gpt-cmdr/terrio #10) is preferred when present: it
    ports ``rio_cogeo.cog_validate`` check for check and message for message
    (0 disagreements over 31 files, strict on and off) and reads only the TIFF
    structure.  A file terrio cannot read falls through to rio-cogeo instead of
    being judged on terrio's word alone.  When ``require_rio_cogeo=True``,
    ``rio_cogeo.cog_validate(...)[0]`` is used directly as the hard acceptance
    gate (e.g. for single-pass COGs written by ``fast-map`` or GPU ``terrio``).
    Both gate on the returned boolean.
    """

    if not require_rio_cogeo:
        native = terrio_cog_validator()
        if native is not None:
            try:
                valid, errors, cog_warnings = native(str(path), strict=False)
                return bool(valid), list(errors), list(cog_warnings)
            except Exception:
                pass
    try:
        from rio_cogeo.cogeo import cog_validate
    except ImportError:
        return None
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return cog_validate(str(path), quiet=True)


def validate_cog(
    path: Path, *, require_mask: bool = True, require_rio_cogeo: bool = False
) -> CogValidation:
    """Validate cloud-optimized *layout* and transparent-display readiness.

    ``rio_cogeo.cog_validate`` is the only check that establishes layout: a
    plain tiled GeoTIFF with a ``.ovr`` sidecar, or one whose IFDs are ordered
    wrongly, passes every hand-rolled structural test and is not a COG.

    The ``rio cogeo validate`` **CLI always exits 0**, including on an invalid
    file, so any gate that shells out and trusts ``$?`` is a no-op.  This gates
    on the returned boolean.
    """

    import rasterio
    from rasterio.enums import MaskFlags

    target = Path(path)
    result = CogValidation(path=target, valid=True)

    layout = _check_layout(target, require_rio_cogeo=require_rio_cogeo)
    if layout is None:
        result.warnings.append(
            "rio-cogeo is not installed, so cloud-optimized layout was not verified. "
            "Install ras2cng[pmtiles] to enable the layout gate."
        )
    else:
        is_valid, errors, cog_warnings = layout
        result.layout_checked = True
        result.warnings.extend(str(item) for item in cog_warnings or ())
        if not is_valid:
            result.valid = False
            result.errors.extend(str(item) for item in errors or ())
            if not errors:
                result.errors.append("rio-cogeo reported an invalid COG layout.")

    # cog_validate does not cover nodata/mask, and that is the property that
    # makes a flood raster display transparently outside the wet area.
    if require_mask:
        try:
            with rasterio.open(target) as source:
                flags = set(source.mask_flag_enums[0]) if source.mask_flag_enums else set()
                has_mask = (
                    source.nodata is not None
                    or MaskFlags.alpha in flags
                    or MaskFlags.per_dataset in flags
                )
                if not has_mask:
                    result.valid = False
                    result.errors.append("COG has no nodata value or validity mask.")
                if source.crs is None:
                    result.valid = False
                    result.errors.append("COG has no embedded CRS.")
        except Exception as error:  # pragma: no cover - surfaced to the caller
            result.valid = False
            result.errors.append(f"COG could not be opened: {error}")

    return result


def assert_valid_cog(path: Path, *, require_mask: bool = True) -> CogValidation:
    """Validate and raise :class:`CogValidationError` on failure."""

    result = validate_cog(path, require_mask=require_mask)
    if not result.valid:
        raise CogValidationError(f"{path} is not a valid COG: {'; '.join(result.errors)}")
    return result


# --------------------------------------------------------------------------
# Creation options (M2)
# --------------------------------------------------------------------------


#: Rows read at a time when counting a level. A calibrated depth grid is
#: routinely 35k x 30k; reading a level whole would be tens of gigabytes.
_AUDIT_STRIP_ROWS = 2048

#: Above this the extent is inflating enough to be visible on a zoomed-out map.
_AUDIT_INFLATION_LIMIT = 1.15
#: Above this it is not a tuning question, it is the AVERAGE-on-nodata bug.
_AUDIT_BROKEN_LIMIT = 3.0
#: Below this a majority vote is dissolving sub-pixel channels.
_AUDIT_EROSION_LIMIT = 0.75


@dataclass(frozen=True)
class OverviewExtentLevel:
    """Wet extent measured at one stored overview level."""

    level: int
    wet_pixels: int
    total_pixels: int
    wet_fraction: float
    #: Wet fraction relative to full resolution. 1.0 preserves extent.
    area_ratio: float


@dataclass
class OverviewExtentAudit:
    """Whether a raster's overviews preserve the wet extent of level 0.

    Mirrors :class:`OverviewReport`, which records the same quantity at write
    time; this measures it after the fact from any raster.
    """

    path: Path
    threshold: float
    band: int
    levels: list[OverviewExtentLevel] = field(default_factory=list)
    #: ``stable`` | ``inflating`` | ``broken`` | ``eroding`` | ``empty``
    verdict: str = "stable"
    detail: str = ""

    @property
    def max_area_ratio(self) -> float:
        return max((lv.area_ratio for lv in self.levels), default=1.0)

    @property
    def min_area_ratio(self) -> float:
        return min((lv.area_ratio for lv in self.levels), default=1.0)

    @property
    def ok(self) -> bool:
        """True when extent is preserved. ``eroding`` is deliberate, not a pass."""
        return self.verdict in {"stable", "empty"}

    def as_tags(self) -> dict[str, str]:
        """Same tag shape as :meth:`OverviewReport.as_tags`, for manifests."""
        return {
            "overview_audit_verdict": self.verdict,
            "overview_audit_threshold": f"{self.threshold:g}",
            "overview_audit_area_ratios": ",".join(
                f"{lv.area_ratio:.6f}" for lv in self.levels
            ),
        }


def audit_overview_extent(
    path: Path | str,
    *,
    threshold: float,
    band: int = 1,
) -> OverviewExtentAudit:
    """Measure whether a raster's stored overviews preserve wet extent.

    Counts pixels at or above ``threshold`` at full resolution and at every
    stored overview level, and compares each level's wet fraction to the
    full-resolution fraction.

    Why this is not cosmetic: when a depth grid is thresholded so dry becomes
    nodata, GDAL's ``average`` decimation *skips* nodata children. A coarse
    cell covering four children with one wet is not "25% wet" - it is fully
    wet, at that child's value. Every level then doubles the linear width of
    every wet feature, so a 20 ft creek can draw 1,280 ft wide six levels down
    and a stream network closes into a sheet. The map is wrong only when
    zoomed out, which is why it survives review.

    Each level is streamed in row strips and compared in the raster's own
    dtype, never promoted to float64, so a 35k x 30k grid is safe to audit.

    Args:
        path: Raster to audit. Any GDAL-readable raster with overviews.
        threshold: Wet cutoff in the raster's own units - feet for a float
            depth grid, centi-feet (so ``50``) for an Int16 grid.
        band: 1-based band index.

    Returns:
        OverviewExtentAudit: per-level measurements and a verdict.

    Raises:
        rasterio.errors.RasterioIOError: If the raster cannot be opened.
        ValueError: If ``band`` is not present in the raster.
    """
    import rasterio

    path = Path(path)
    with rasterio.open(path) as src:
        if band < 1 or band > src.count:
            raise ValueError(
                f"band {band} not present in {path.name} (has {src.count})"
            )
        nodata = src.nodata
        total = src.width * src.height
        base_wet = _count_wet(src, band, src.height, src.width, threshold, nodata)
        base_fraction = base_wet / total if total else 0.0

        levels = [
            OverviewExtentLevel(
                level=1,
                wet_pixels=base_wet,
                total_pixels=total,
                wet_fraction=base_fraction,
                area_ratio=1.0,
            )
        ]

        if base_wet == 0:
            audit = OverviewExtentAudit(
                path=path, threshold=threshold, band=band, levels=levels,
                verdict="empty",
                detail=(
                    f"no pixels at or above {threshold:g} at full resolution; "
                    "nothing to compare"
                ),
            )
            LOGGER.info("overview audit %s: %s", path.name, audit.detail)
            return audit

        for factor in src.overviews(band):
            height = max(1, src.height // factor)
            width = max(1, src.width // factor)
            wet = _count_wet(src, band, height, width, threshold, nodata)
            level_total = height * width
            fraction = wet / level_total if level_total else 0.0
            levels.append(
                OverviewExtentLevel(
                    level=factor,
                    wet_pixels=wet,
                    total_pixels=level_total,
                    wet_fraction=fraction,
                    area_ratio=fraction / base_fraction,
                )
            )

    audit = OverviewExtentAudit(
        path=path, threshold=threshold, band=band, levels=levels
    )
    audit.verdict, audit.detail = _classify_extent(audit)
    LOGGER.info("overview audit %s: %s - %s", path.name, audit.verdict, audit.detail)
    return audit


def _count_wet(
    src: Any,
    band: int,
    out_height: int,
    out_width: int,
    threshold: float,
    nodata: float | None,
) -> int:
    """Count pixels at or above ``threshold`` for one decimated read shape."""
    import numpy as np
    from rasterio.enums import Resampling
    from rasterio.windows import Window

    scale_y = src.height / out_height
    wet = 0
    for top in range(0, out_height, _AUDIT_STRIP_ROWS):
        rows = min(_AUDIT_STRIP_ROWS, out_height - top)
        window = Window(0, top * scale_y, src.width, rows * scale_y)
        block = src.read(
            band,
            window=window,
            out_shape=(rows, out_width),
            # nearest so the read reports the stored overview rather than
            # resampling it a second time on the way out.
            resampling=Resampling.nearest,
            boundless=False,
        )
        keep = block >= threshold
        if nodata is not None:
            keep &= block != np.array(nodata).astype(block.dtype)
        if np.issubdtype(block.dtype, np.floating):
            keep &= ~np.isnan(block)
        wet += int(keep.sum())
    return wet


def _classify_extent(audit: OverviewExtentAudit) -> tuple[str, str]:
    """Turn per-level area ratios into a verdict and a one-line explanation."""
    worst = audit.max_area_ratio
    lowest = audit.min_area_ratio

    if worst > _AUDIT_BROKEN_LIMIT:
        return "broken", (
            f"wet extent inflates {worst:.2f}x by the coarsest level - "
            "consistent with AVERAGE decimation over nodata. Rebuild the "
            "overviews with build_area_matched_overviews()."
        )
    if worst > _AUDIT_INFLATION_LIMIT:
        return "inflating", (
            f"wet extent grows {worst:.2f}x. If these are already area-matched "
            "overviews, the wet features are near the pixel floor and no "
            "decimation rule can hold extent; publish at a shallower level."
        )
    if lowest < _AUDIT_EROSION_LIMIT:
        return "eroding", (
            f"sub-pixel features thin to {lowest:.2f}x at depth. Correct for an "
            "extent map, wrong for a locator map - choose deliberately."
        )
    return "stable", (
        f"extent holds across levels ({lowest:.2f}x to {worst:.2f}x)."
    )


def format_overview_audit(audit: OverviewExtentAudit) -> str:
    """Render an audit as a fixed-width table plus verdict, for logs or CLI."""
    lines = [f"{'level':>6}  {'wet %':>9}  {'area ratio':>11}"]
    for level in audit.levels:
        lines.append(
            f"{level.level:>6}  {level.wet_fraction * 100:>8.3f}%  "
            f"{level.area_ratio:>10.2f}x"
        )
    lines.append("")
    lines.append(f"VERDICT: {audit.verdict.upper()} - {audit.detail}")
    return "\n".join(lines)


def numeric_predictor(dtype: Any, *, categorical: bool = False) -> int:
    """Return the best TIFF predictor that is legal for ``dtype``.

    The plain **GTiff** driver only accepts the numeric form (1/2/3); ``YES`` is
    a **COG** driver option and is rejected outright by GTiff.  Predictor 3 is
    additionally float-only -- GDAL hard-fails an integer raster rather than
    degrading -- so intermediates written with the GTiff driver have to resolve
    this themselves.

    Predictor 3 is preferred for continuous float surfaces, where it measured
    16-25% smaller than predictor 2.  That preference **reverses on class data**:
    on a float32 class raster predictor 3 was 0.475 MB against 0.195 MB for
    predictor 2, i.e. 2.4x larger.  Class values are a handful of repeated
    magnitudes, which horizontal differencing collapses and the floating-point
    predictor's byte shuffle does not -- so ``categorical`` keeps 2 whatever the
    storage type.
    """

    import numpy as np

    if categorical:
        return 2
    return 3 if np.dtype(dtype).kind == "f" else 2


def resolve_compression(
    compress: str,
    *,
    lerc_max_z_error: float | None,
    categorical: bool = False,
    floating_point: bool = True,
    explicit: bool = True,
) -> tuple[str, float | None]:
    """Resolve the compression name and the LERC tolerance that applies.

    LERC is **lossy and on by default** (see :data:`DEFAULT_LERC_MAX_Z_ERROR`),
    because these artifacts are built to be served: at 0.01 ft the error is far
    below the accuracy of the inputs the values were computed from, and it
    returns 73-95% of the file size.

    The default is narrowed rather than blanket-applied.  It reaches
    floating-point rasters only; integer and categorical rasters stay lossless,
    since "within 0.01" is pointless on a count and meaningless on a class.
    ``explicit`` separates a caller asking for LERC from the default arriving on
    its own: an explicit request for a lossy class raster is a mistake and is
    refused, whereas the default simply steps aside.
    """

    if lerc_max_z_error is None:
        return compress, None
    if categorical or not floating_point:
        reason = "a categorical" if categorical else "an integer"
        if explicit:
            raise ValueError(
                f"LERC is lossy and cannot be applied to {reason} raster: "
                "a value that is 'within tolerance' is a different value"
            )
        return compress, None
    tolerance = float(lerc_max_z_error)
    if not (tolerance > 0.0) or not math.isfinite(tolerance):
        raise ValueError(
            f"lerc_max_z_error must be a positive tolerance, got {lerc_max_z_error!r}; "
            "omit it for lossless compression"
        )
    base = compress if compress in {"DEFLATE", "ZSTD"} else "DEFLATE"
    return f"LERC_{base}", tolerance


def cog_creation_options(
    *,
    compress: str = DEFAULT_COMPRESS,
    predictor: str = "YES",
    blocksize: int = DEFAULT_BLOCKSIZE,
    overview_resampling: str = "AVERAGE",
    reuse_overviews: bool = False,
    level: int | None = None,
    sparse_ok: bool = True,
    lerc_max_z_error: float | None = _USE_DEFAULT_LERC,
    floating_point: bool = True,
) -> list[str]:
    """Return ``-co`` arguments for a ``gdal_translate -of COG`` invocation.

    ``OVERVIEWS`` is always passed explicitly.  Its default, ``AUTO``, means
    *"reuse the source pyramid verbatim if it has one"* -- and HEC-RAS terrain
    TIFFs routinely ship internal overviews or ``.ovr`` sidecars, so reuse is
    the normal path, not an edge case.  Under ``AUTO`` every
    ``OVERVIEW_RESAMPLING`` setting is silently discarded.
    """

    explicit = lerc_max_z_error is not _USE_DEFAULT_LERC
    compress, tolerance = resolve_compression(
        compress,
        lerc_max_z_error=DEFAULT_LERC_MAX_Z_ERROR if not explicit else lerc_max_z_error,
        floating_point=floating_point,
        explicit=explicit,
    )
    options = [
        "-co", f"COMPRESS={compress}",
        "-co", f"OVERVIEW_COMPRESS={compress}",
        "-co", f"OVERVIEW_RESAMPLING={overview_resampling}",
        # FORCE_USE_EXISTING makes a deliberately pre-built pyramid explicit and
        # fails loudly when it is missing; IGNORE_EXISTING makes the declared
        # resampling above actually run.
        "-co", f"OVERVIEWS={'FORCE_USE_EXISTING' if reuse_overviews else 'IGNORE_EXISTING'}",
        "-co", f"BLOCKSIZE={blocksize}",
        "-co", "BIGTIFF=IF_SAFER",
        "-co", "NUM_THREADS=ALL_CPUS",
    ]
    if tolerance is None:
        # LERC does its own encoding; a byte predictor on top is meaningless,
        # and GDAL rejects the pairing rather than ignoring it.
        options.extend([
            "-co", f"PREDICTOR={predictor}",
            "-co", f"OVERVIEW_PREDICTOR={predictor}",
        ])
    if level is not None:
        options.extend(["-co", f"LEVEL={level}"])
    if sparse_ok:
        options.extend(["-co", "SPARSE_OK=YES"])
    if tolerance is not None:
        options.extend(["-co", f"MAX_Z_ERROR={tolerance:g}"])
    return options


# --------------------------------------------------------------------------
# Area-matched overview construction (M1 / M4)
# --------------------------------------------------------------------------


@dataclass
class OverviewReport:
    """What the overview builder actually did, for tags and the manifest."""

    method: str
    factors: list[int] = field(default_factory=list)
    #: Level-0 wet cell count, then the wet area each level reproduces,
    #: expressed as a fraction of the level-0 area.
    base_valid_pixels: int = 0
    area_ratios: list[float] = field(default_factory=list)
    fallback_reason: str | None = None
    compression: str = ""
    #: Set only for LERC.  Its presence is the record that the artifact is
    #: lossy and by how much.
    lossy_max_z_error: float | None = None
    #: Which writer produced the file: ``gdal`` (VRT + GDAL COG driver) or
    #: ``terrio`` (native area-matched writer).  Not written as a tag: both
    #: engines produce the same pixels and the same provenance tags.
    engine: str = "gdal"
    #: Where ``area_ratios`` came from: ``builder`` (the GDAL path's own
    #: levels), ``scan`` (one streamed pass, terrio without a report) or
    #: ``scan+terrio`` (that pass, confirmed by terrio's report, gpt-cmdr/terrio
    #: #18) or ``terrio`` (measured and written by terrio itself, no scan,
    #: gpt-cmdr/terrio #23).  Not written as a tag: the values are identical
    #: either way.
    ratio_source: str = "builder"
    #: NaN samples under a numeric nodata, counted as valid (as rasterio's
    #: mask does).  Reported by terrio #23 only; not written as a tag.
    nan_pixels: int | None = None
    #: Active accelerator (``cpu`` or ``gpu``) and adapter metadata for the
    #: write pass.  Not written as a TIFF tag so byte/tag equivalence holds.
    accelerator: str = "cpu"
    gpu_adapter: str | None = None
    gpu_backend: str | None = None
    accelerator_fallback_reason: str | None = None

    def as_tags(self) -> dict[str, str]:
        tags = {
            "overview_method": self.method,
            "overview_factors": ",".join(str(f) for f in self.factors),
        }
        if self.compression:
            tags["compression"] = self.compression
        if self.lossy_max_z_error is not None:
            # A lossy artifact that does not say so is indistinguishable from a
            # lossless one, and the tolerance is the whole engineering decision.
            tags["compression_lossy"] = "true"
            tags["compression_max_z_error"] = f"{self.lossy_max_z_error:g}"
        if self.area_ratios:
            tags["overview_area_ratios"] = ",".join(f"{r:.6f}" for r in self.area_ratios)
        if self.base_valid_pixels:
            tags["overview_base_valid_pixels"] = str(self.base_valid_pixels)
        if self.fallback_reason:
            tags["overview_fallback_reason"] = self.fallback_reason
        return tags


def _dither(indices, salt: int):
    """Deterministic per-cell tie-break value.

    Stability across runs matters: an unstable tie-break makes two builds of
    the same model produce different published wet masks.
    """

    import numpy as np

    x = indices.astype(np.uint64) ^ np.uint64(salt & 0xFFFFFFFFFFFFFFFF)
    x = (x * np.uint64(0x9E3779B97F4A7C15)) & np.uint64(0xFFFFFFFFFFFFFFFF)
    x ^= x >> np.uint64(29)
    x = (x * np.uint64(0xBF58476D1CE4E5B9)) & np.uint64(0xFFFFFFFFFFFFFFFF)
    x ^= x >> np.uint64(32)
    return x


def _select_area_matched(weights, factor: int, base_valid: int):
    """Choose which coarse cells stay wet so the level reproduces level-0 area.

    ``weights`` holds, per coarse cell, how many level-0 valid cells it covers.
    The threshold is solved for from the coverage histogram rather than
    hardcoded at 0.5, and the cells sitting exactly on the threshold are broken
    by a coherence rank -- preferring cells beside already-wet cells -- so the
    margin stays connected instead of speckling.
    """

    import numpy as np

    capacity = factor * factor
    target = int(round(base_valid / capacity))
    wet = weights > 0
    if target <= 0:
        return np.zeros_like(wet)
    if not wet.any():
        return wet
    if target >= int(wet.sum()):
        return wet

    counts = np.bincount(weights.ravel(), minlength=capacity + 1)
    accumulated = 0
    threshold = 0
    for level in range(capacity, 0, -1):
        if accumulated + int(counts[level]) >= target:
            threshold = level
            break
        accumulated += int(counts[level])
    else:  # pragma: no cover - guarded by the target >= wet.sum() check above
        return wet

    keep = weights > threshold
    remaining = target - accumulated
    if remaining <= 0:
        return keep

    tie = weights == threshold
    tie_indices = np.flatnonzero(tie.ravel())
    if remaining >= tie_indices.size:
        return keep | tie

    coherence = np.zeros(weights.shape, dtype=np.int16)
    coherence[1:, :] += keep[:-1, :]
    coherence[:-1, :] += keep[1:, :]
    coherence[:, 1:] += keep[:, :-1]
    coherence[:, :-1] += keep[:, 1:]

    tie_coherence = coherence.ravel()[tie_indices]
    tie_dither = _dither(tie_indices, salt=factor * 0x2545F491)
    # lexsort's last key is primary: coherence first, dither as the stable
    # deterministic tie-break beneath it.
    order = np.lexsort((tie_dither, tie_coherence))[::-1]
    chosen = tie_indices[order[:remaining]]
    flat = keep.ravel()
    flat[chosen] = True
    return flat.reshape(weights.shape)


def _reduce_sum(array):
    """Sum 2x2 blocks, zero-padding an odd trailing row or column."""

    import numpy as np

    height, width = array.shape
    padded_h = height + (height % 2)
    padded_w = width + (width % 2)
    if (padded_h, padded_w) != (height, width):
        padded = np.zeros((padded_h, padded_w), dtype=array.dtype)
        padded[:height, :width] = array
        array = padded
    return array.reshape(padded_h // 2, 2, padded_w // 2, 2).sum(axis=(1, 3))


def _reduce_mode(values, valid):
    """Return the modal valid value of each 2x2 block, lowest value breaking ties.

    ``nearest`` on a class raster preserves class membership but not class
    *proportion*; averaging one invents classes that were never in the source.
    """

    import numpy as np

    height, width = values.shape
    padded_h = height + (height % 2)
    padded_w = width + (width % 2)
    if (padded_h, padded_w) != (height, width):
        padded_values = np.zeros((padded_h, padded_w), dtype="float64")
        padded_valid = np.zeros((padded_h, padded_w), dtype=bool)
        padded_values[:height, :width] = values
        padded_valid[:height, :width] = valid
        values, valid = padded_values, padded_valid

    blocks = (
        values.reshape(padded_h // 2, 2, padded_w // 2, 2)
        .transpose(0, 2, 1, 3)
        .reshape(padded_h // 2, padded_w // 2, 4)
    )
    mask = (
        valid.reshape(padded_h // 2, 2, padded_w // 2, 2)
        .transpose(0, 2, 1, 3)
        .reshape(padded_h // 2, padded_w // 2, 4)
    )
    equal = (
        (blocks[..., :, None] == blocks[..., None, :])
        & mask[..., None, :]
        & mask[..., :, None]
    )
    counts = np.where(mask, equal.sum(axis=-1), -1)
    best = counts.max(axis=-1, keepdims=True)
    candidates = np.where(counts == best, blocks, np.inf)
    return candidates.min(axis=-1), best[..., 0] > 0


def _accumulate_first_level(source, band: int, categorical: bool):
    """Stream level 0 into the level-1 accumulators without materializing it.

    Level 0 is never held whole: the peak allocation is the quarter-size
    accumulator pair, not the source band.
    """

    import numpy as np
    from rasterio.windows import Window

    height, width = source.height, source.width
    out_h, out_w = math.ceil(height / 2), math.ceil(width / 2)
    sums = np.zeros((out_h, out_w), dtype="float64")
    weights = np.zeros((out_h, out_w), dtype="int64")
    modes = np.zeros((out_h, out_w), dtype="float64") if categorical else None
    mode_valid = np.zeros((out_h, out_w), dtype=bool) if categorical else None
    base_valid = 0

    strip = max(2, min(height + (height % 2), 2 * max(1, 4_000_000 // max(1, width))))
    strip += strip % 2
    for row in range(0, height, strip):
        rows = min(strip, height - row)
        window = Window(0, row, width, rows)
        data = source.read(band, window=window, masked=True)
        valid = ~np.ma.getmaskarray(data)
        values = np.ma.filled(data, 0).astype("float64", copy=False)
        base_valid += int(valid.sum())

        target = slice(row // 2, row // 2 + math.ceil(rows / 2))
        sums[target, :] = _reduce_sum(np.where(valid, values, 0.0))
        weights[target, :] = _reduce_sum(valid.astype("int64"))
        if categorical:
            block_modes, block_valid = _reduce_mode(values, valid)
            modes[target, :] = block_modes
            mode_valid[target, :] = block_valid

    return sums, weights, modes, mode_valid, base_valid


def build_area_matched_overviews(
    source_path: Path,
    work_dir: Path,
    *,
    factors: Sequence[int],
    categorical: bool = False,
    band: int = 1,
) -> tuple[list[Path], OverviewReport]:
    """Write one sidecar GeoTIFF per overview level, preserving wet area.

    Returns the level files in ascending-factor order along with a report of
    what was built, including the wet area each level actually reproduced.
    """

    import numpy as np
    import rasterio
    from rasterio import Affine

    source_path = Path(source_path)
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    method = "area_matched_mode" if categorical else "area_matched_mean"
    report = OverviewReport(method=method, factors=list(factors))

    with rasterio.open(source_path) as source:
        if source.nodata is None:
            raise ValueError(
                "Area-matched overviews need an explicit nodata value to define the wet mask"
            )
        if source.count != 1:
            raise ValueError(
                f"Area-matched overviews support single-band rasters; {source_path} has {source.count}"
            )
        if source.width * source.height > MAX_AREA_MATCHED_PIXELS:
            raise ValueError(
                f"Raster exceeds RAS2CNG_AREA_MATCHED_MAX_PIXELS "
                f"({source.width * source.height} > {MAX_AREA_MATCHED_PIXELS})"
            )

        nodata = float(source.nodata)
        dtype = source.dtypes[band - 1]
        base_transform = source.transform
        crs = source.crs

        sums, weights, modes, mode_valid, base_valid = _accumulate_first_level(
            source, band, categorical
        )

    report.base_valid_pixels = base_valid
    if base_valid == 0:
        raise ValueError(f"Raster has no valid pixels: {source_path}")

    integral = np.dtype(dtype).kind in "iu"
    level_paths: list[Path] = []

    for index, factor in enumerate(factors):
        if index > 0:
            sums = _reduce_sum(sums)
            weights = _reduce_sum(weights)
            if categorical:
                modes, mode_valid = _reduce_mode(modes, mode_valid)

        keep = _select_area_matched(weights, factor, base_valid)
        kept = int(keep.sum())
        report.area_ratios.append((kept * factor * factor) / base_valid)

        if categorical:
            values = np.where(keep & mode_valid, modes, nodata)
        else:
            with np.errstate(invalid="ignore", divide="ignore"):
                means = np.where(weights > 0, sums / np.maximum(weights, 1), nodata)
            values = np.where(keep, means, nodata)
        if integral:
            values = np.rint(values)

        level_height, level_width = keep.shape
        level_path = work_dir / f"overview_{factor}.tif"
        profile = {
            "driver": "GTiff",
            "width": level_width,
            "height": level_height,
            "count": 1,
            "dtype": dtype,
            "nodata": nodata,
            "crs": crs,
            "transform": base_transform * Affine.scale(float(factor)),
            "tiled": True,
            "blockxsize": _block_dim(level_width),
            "blockysize": _block_dim(level_height),
            "compress": "DEFLATE",
            "BIGTIFF": "IF_SAFER",
        }
        with rasterio.open(level_path, "w", **profile) as destination:
            destination.write(values.astype(dtype, copy=False), 1)
            destination.update_tags(ns="rio_overview", resampling=method)
        level_paths.append(level_path)

        if max(level_width, level_height) <= 1:
            break

    return level_paths, report


def _block_dim(size: int) -> int:
    """Round a level dimension up to a legal 16-multiple TIFF block edge."""

    return max(16, min(DEFAULT_BLOCKSIZE, int(math.ceil(size / 16.0) * 16)))


def _vrt_with_overviews(
    source_path: Path,
    level_paths: Sequence[Path],
    vrt_path: Path,
    *,
    tags: Mapping[str, str] | None = None,
) -> Path:
    """Wrap ``source_path`` in a VRT that declares ``level_paths`` as overviews.

    GDAL exposes VRT ``<Overview>`` elements through the normal overview API,
    so the COG driver will embed them verbatim under
    ``OVERVIEWS=FORCE_USE_EXISTING``.  This is the only route to caller-supplied
    overview pixels without the osgeo Python bindings.
    """

    from rasterio.shutil import copy as copy_raster

    copy_raster(str(source_path), str(vrt_path), driver="VRT")
    tree = ET.parse(vrt_path)
    root = tree.getroot()

    for band_element in root.findall("VRTRasterBand"):
        if band_element.get("band") != "1":
            continue
        for level_path in level_paths:
            overview = ET.SubElement(band_element, "Overview")
            filename = ET.SubElement(overview, "SourceFilename")
            filename.set("relativeToVRT", "0")
            filename.text = str(Path(level_path).resolve())
            ET.SubElement(overview, "SourceBand").text = "1"

    if tags:
        # Only the default metadata domain survives GDAL's GTiff/COG
        # CreateCopy -- a namespaced domain such as rasterio's ``rio_overview``
        # is silently dropped -- so the provenance is written as plain keys any
        # GDAL client can read back.
        metadata = ET.SubElement(root, "Metadata")
        for key, value in tags.items():
            entry = ET.SubElement(metadata, "MDI")
            entry.set("key", key)
            entry.text = str(value)

    tree.write(vrt_path, encoding="utf-8", xml_declaration=False)
    return vrt_path


def _scan_area_matched(source, factors: Sequence[int], band: int = 1):
    """Stream level 0 once for what terrio's writer does not report.

    Returns ``(base_valid, area_ratios, nan_under_numeric_nodata)``.  The ratios
    are exactly what :func:`build_area_matched_overviews` records: its
    selection keeps ``round(base_valid / f**2)`` coarse cells, or every coarse
    cell holding any valid pixel when there are fewer (the tie-break only
    chooses *which* cells), so a running "any valid" pyramid -- one byte per
    level-1 cell -- reproduces them without the float accumulators.
    """

    import numpy as np
    from rasterio.windows import Window

    height, width = source.height, source.width
    nodata = float(source.nodata)
    check_nan = (not math.isnan(nodata)) and np.dtype(source.dtypes[band - 1]).kind == "f"
    any_valid = np.zeros((math.ceil(height / 2), math.ceil(width / 2)), dtype=bool)
    base_valid = 0
    has_nan = False

    strip = max(2, min(height + (height % 2), 2 * max(1, 4_000_000 // max(1, width))))
    strip += strip % 2
    for row in range(0, height, strip):
        rows = min(strip, height - row)
        data = source.read(band, window=Window(0, row, width, rows), masked=True)
        valid = ~np.ma.getmaskarray(data)
        if check_nan and not has_nan:
            has_nan = bool(np.isnan(np.ma.getdata(data)[valid]).any())
        base_valid += int(valid.sum())
        target = slice(row // 2, row // 2 + math.ceil(rows / 2))
        any_valid[target, :] = _reduce_sum(valid.astype(np.uint8)) > 0

    ratios: list[float] = []
    for index, factor in enumerate(factors):
        if index > 0:
            any_valid = _reduce_sum(any_valid.astype(np.uint8)) > 0
        target = int(round(base_valid / (factor * factor)))
        kept = 0 if target <= 0 else min(target, int(any_valid.sum()))
        ratios.append((kept * factor * factor) / base_valid if base_valid else 0.0)
    return base_valid, ratios, has_nan


def _terrio_area_matched_cog(
    terrio: Any,
    source_path: Path,
    destination: Path,
    *,
    factors: Sequence[int],
    categorical: bool,
    compress: str,
    tolerance: float | None,
    predictor: int | str | None,
    blocksize: int,
    extra_options: Mapping[str, Any],
    accelerator: str | None = None,
) -> OverviewReport | None:
    """Write the area-matched COG with terrio, or return ``None`` to use GDAL.

    terrio's ``overview_resampling="area_matched"`` is a port of
    :func:`build_area_matched_overviews` (0 pixel differences), so this path
    only runs where the overviews are the GDAL path's (lossless output is
    pixel-identical; LERC output is within MAX_Z_ERROR of the same lossless
    pyramid, encoded by terrio rather than GDAL): one band, an explicit
    nodata and no other mask, within :data:`MAX_AREA_MATCHED_PIXELS`, and
    every creation option one terrio acts on.  With terrio #23
    (:func:`terrio_writes_report`) terrio writes the area report itself and
    NaN under a numeric nodata is valid there too; without it,
    :func:`_scan_area_matched` computes the tags first and a raster with such
    NaN goes to GDAL (older terrio treats NaN as invalid; rasterio's mask
    treats it as a wet value).  Anything else returns ``None`` and the GDAL
    path reports it as before.
    """

    import rasterio
    from rasterio.enums import MaskFlags

    from ras2cng.accelerator import select_accelerator, terrio_gpu_kwargs

    selection = select_accelerator(accelerator, target="terrio")

    options = {str(key).upper(): value for key, value in extra_options.items()}
    if any(key not in _TERRIO_COG_OPTIONS for key in options):
        return None
    with rasterio.open(source_path) as source:
        if source.count != 1 or source.nodata is None:
            return None
        if source.width * source.height > MAX_AREA_MATCHED_PIXELS:
            return None
        if source.mask_flag_enums and set(source.mask_flag_enums[0]) != {MaskFlags.nodata}:
            return None
        if source.dtypes[0] in {"complex64", "complex128", "complex_int16"}:
            return None
        writes_report = terrio_writes_report(terrio)
        if writes_report:
            # terrio measures the ratios and the valid count in the pass that
            # builds the levels and writes them into the header itself.
            base_valid, ratios, has_nan = None, [], False
        else:
            base_valid, ratios, has_nan = _scan_area_matched(source, factors)
        # The VRT route carries the source's default-domain items, including
        # GDAL's TIFFTAG_* (HEC-RAS writes TIFFTAG_IMAGEDESCRIPTION/ARTIST),
        # which terrio does not read back as metadata; pass them on explicitly.
        source_tags = dict(source.tags())
        # Band items (HEC-RAS: UNITS, TYPE, STATISTICS_*), description, unit,
        # scale and offset likewise travel through the VRT; terrio takes them
        # only when given.
        band: dict[str, Any] = {}
        if source.tags(1):
            band["items"] = dict(source.tags(1))
        if source.descriptions and source.descriptions[0]:
            band["description"] = source.descriptions[0]
        if source.units and source.units[0]:
            band["unit"] = source.units[0]
        if source.scales and source.scales[0] not in (None, 1.0):
            band["scale"] = float(source.scales[0])
        if source.offsets and source.offsets[0] not in (None, 0.0):
            band["offset"] = float(source.offsets[0])
        band_metadata = [band] if band else None
    if base_valid == 0 or has_nan:
        return None

    method = "area_matched_mode" if categorical else "area_matched_mean"
    report = OverviewReport(
        method=method,
        factors=list(factors),
        base_valid_pixels=base_valid or 0,
        area_ratios=ratios,
        compression=compress,
        lossy_max_z_error=tolerance,
        engine="terrio",
        accelerator=selection.active,
        gpu_adapter=selection.gpu_adapter,
        gpu_backend=selection.gpu_backend,
        accelerator_fallback_reason=selection.fallback_reason,
    )
    creation = {
        "COMPRESS": compress,
        "BLOCKSIZE": str(blocksize),
        "BIGTIFF": "IF_SAFER",
        "NUM_THREADS": "ALL_CPUS",
        # Stated explicitly as everywhere else: the pyramid is computed here,
        # never inherited from the source's internal overviews.
        "OVERVIEWS": "IGNORE_EXISTING",
        # terrio builds area-matched levels only under its SOURCE overview
        # policy (ceil-sized, as GDAL's builder sizes them); from terrio 0.9.0
        # the default is GDAL_3_13, which refuses them.  Every terrio with
        # area-matched overviews accepts SOURCE.
        "COG_OVERVIEW_POLICY": "SOURCE",
    }
    for key, value in options.items():
        creation[key] = f"{value:g}" if isinstance(value, float) else str(value)
    if predictor is not None:
        creation["PREDICTOR"] = str(predictor)

    # Lossless output is the GDAL path's file level for level and pixel for
    # pixel.  LERC output holds the same MAX_Z_ERROR bound, but terrio's
    # encoder (lerc-writer) stores each 8x8 micro-block's exact minimum as its
    # offset where GDAL's often does not, so ~8% of pixels decode one
    # quantization step (<= 2 x MAX_Z_ERROR) away from a GDAL-written file;
    # the nodata mask is identical.  Pinned by tests/test_terrio_equivalence.py.
    raster = terrio.open(str(source_path))
    gpu_kw = terrio_gpu_kwargs(selection, getattr(raster, "write", None), op_name="terrio.Raster.write")
    if selection.use_gpu and not gpu_kw:
        report.accelerator = "cpu"
        report.gpu_adapter = None
        report.gpu_backend = None
    if writes_report:
        return _terrio_cog_with_report(
            raster, destination, report, creation=creation, categorical=categorical,
            source_tags=source_tags, band_metadata=band_metadata, gpu_kwargs=gpu_kw,
        )
    try:
        with atomic_output(destination) as staged:
            native_report = raster.write(
                str(staged),
                driver="COG",
                options=creation,
                overview_resampling="area_matched_mode" if categorical else "area_matched",
                metadata={**source_tags, **report.as_tags()},
                band_metadata=band_metadata,
                **gpu_kw,
            )
            # terrio >= gpt-cmdr/terrio #18 returns what its writer measured.
            # The tags above are written into the header before that report
            # exists, so they come from the scan; the report is the check that
            # terrio built the pyramid the tags describe.  A mismatch discards
            # the staged file (the destination is untouched) and the GDAL path
            # runs instead.  Older terrio returns None: nothing to check.
            if native_report is not None:
                _check_terrio_report(native_report, report)
            if gpu_kw:
                _gate_single_pass_rio(staged)
    except _TerrioReportMismatch as error:
        warnings.warn(
            f"terrio's overview report disagrees with ras2cng's scan for "
            f"{destination.name} ({error}); using GDAL",
            RuntimeWarning,
            stacklevel=3,
        )
        return None
    report.ratio_source = "scan+terrio" if native_report is not None else "scan"
    return report


class _TerrioReportMismatch(RuntimeError):
    """terrio's area-matched report does not describe the tagged pyramid."""


class _TerrioDeclined(RuntimeError):
    """terrio wrote a file the GDAL path labels differently (an empty raster)."""


def _gate_single_pass_rio(path: Path) -> None:
    """Enforce a completed ``rio_cogeo.cog_validate(...)[0]`` acceptance gate."""
    validation = validate_cog(path, require_mask=True, require_rio_cogeo=True)
    if not validation.valid or not validation.layout_checked:
        detail = "; ".join(validation.errors) if validation.errors else "rio-cogeo layout check did not complete"
        raise _TerrioReportMismatch(f"rio-cogeo rejected single-pass COG: {detail}")


def _terrio_cog_with_report(
    raster: Any,
    destination: Path,
    report: OverviewReport,
    *,
    creation: Mapping[str, str],
    categorical: bool,
    source_tags: Mapping[str, str],
    band_metadata: Any,
    gpu_kwargs: Mapping[str, Any] | None = None,
) -> OverviewReport | None:
    """Write with terrio's own report in the default domain; no scan.

    terrio (gpt-cmdr/terrio #23) writes ``overview_area_ratios`` and
    ``overview_base_valid_pixels`` from the pass that builds the levels, so
    the tags are what it measured by construction, formatted as
    :meth:`OverviewReport.as_tags` formats them.  NaN under a numeric nodata
    is valid (``area_matched_nan_valid``), as in rasterio's mask and the GDAL
    path's builder, so such rasters stay on terrio.  The returned report is
    still checked: a missing report or different factors discard the staged
    file and the GDAL path runs.  An empty raster also goes to GDAL, which
    labels it ``average`` with a ``fallback_reason``.
    """

    expected = "area_matched_mode" if categorical else "area_matched"
    tags = {k: v for k, v in source_tags.items() if k not in _TERRIO_REPORT_TAGS.values()}
    extra_gpu = dict(gpu_kwargs or {})
    try:
        with atomic_output(destination) as staged:
            native = raster.write(
                str(staged),
                driver="COG",
                options=dict(creation),
                overview_resampling=expected,
                metadata={**tags, **report.as_tags()},
                band_metadata=band_metadata,
                report_metadata=dict(_TERRIO_REPORT_TAGS),
                area_matched_nan_valid=True,
                **extra_gpu,
            )
            _check_terrio_written_report(native, report, expected)
            if extra_gpu:
                _gate_single_pass_rio(staged)
    except _TerrioDeclined:
        return None
    except _TerrioReportMismatch as error:
        warnings.warn(
            f"terrio's overview report for {destination.name} is unusable ({error}); using GDAL",
            RuntimeWarning,
            stacklevel=4,
        )
        return None
    report.base_valid_pixels = int(native["base_valid_pixels"][0])
    report.area_ratios = [float(r) for r in native["area_ratios"][0]]
    nan = list(native.get("nan_pixels") or [])
    report.nan_pixels = int(nan[0]) if nan else None
    report.ratio_source = "terrio"
    return report


def _check_terrio_written_report(native: Any, report: OverviewReport, expected: str) -> None:
    """Raise unless terrio's report describes one band with ``report.factors``.

    :class:`_TerrioReportMismatch` for a missing or inconsistent report,
    :class:`_TerrioDeclined` for an empty raster (no valid pixels).
    """

    if not isinstance(native, Mapping):
        raise _TerrioReportMismatch("terrio returned no overview report")
    problems = []
    if native.get("method") != expected:
        problems.append(f"method {native.get('method')!r} != {expected!r}")
    if list(native.get("factors") or []) != list(report.factors):
        problems.append(f"factors {native.get('factors')} != {report.factors}")
    base = list(native.get("base_valid_pixels") or [])
    ratios = list(native.get("area_ratios") or [])
    if len(base) != 1 or len(ratios) != 1 or len(ratios[0]) != len(report.factors):
        problems.append(f"expected one band, got {base} / {ratios}")
    if problems:
        raise _TerrioReportMismatch("; ".join(problems))
    if int(base[0]) == 0:
        raise _TerrioDeclined("no valid pixels")


def _check_terrio_report(native: Mapping[str, Any], report: OverviewReport) -> None:
    """Raise :class:`_TerrioReportMismatch` unless terrio built the tagged pyramid.

    Compares the factors, the level-0 valid count and every area ratio as
    written to the tag (``%.6f``), so an accepted file's tags are exactly what
    terrio measured.  terrio's count excludes NaN; the scan has already sent
    rasters with NaN under a numeric nodata to GDAL, so the counts agree.
    """

    expected_method = (
        "area_matched_mode" if report.method == "area_matched_mode" else "area_matched"
    )
    problems = []
    if native.get("method") != expected_method:
        problems.append(f"method {native.get('method')!r} != {expected_method!r}")
    if list(native.get("factors") or []) != list(report.factors):
        problems.append(f"factors {native.get('factors')} != {report.factors}")
    base = list(native.get("base_valid_pixels") or [])
    if base != [report.base_valid_pixels]:
        problems.append(f"base_valid_pixels {base} != [{report.base_valid_pixels}]")
    ratios = list(native.get("area_ratios") or [])
    ours = [f"{r:.6f}" for r in report.area_ratios]
    theirs = [f"{r:.6f}" for r in ratios[0]] if len(ratios) == 1 else None
    if theirs != ours:
        problems.append(f"area_ratios {theirs} != {ours}")
    if problems:
        raise _TerrioReportMismatch("; ".join(problems))


def adopt_area_matched_cog(
    source_path: Path,
    destination: Path,
    *,
    categorical: bool = False,
    compress: str = DEFAULT_COMPRESS,
    blocksize: int = DEFAULT_BLOCKSIZE,
    lerc_max_z_error: float | None = _USE_DEFAULT_LERC,
    engine_label: str = "fast-map",
    accelerator: str = "cpu",
    gpu_adapter: str | None = None,
    gpu_backend: str | None = None,
) -> OverviewReport | None:
    """Adopt an already-written single-pass area-matched COG without rewriting it.

    Used when ``fast-map`` (``final_format`` with ``overview_resampling="area_matched"``)
    or ``terrio-clb`` already wrote a publication-ready COG on the first pass.
    ``rio_cogeo.cog_validate(...)[0]`` is the hard acceptance gate: if layout,
    mask/CRS, overview tags, blocksize, or compression/LERC tolerance do not
    match policy, returns ``None`` so :func:`area_matched_cog` runs the normal
    conversion pass instead.
    """

    import shutil

    import numpy as np
    import rasterio

    source_path = Path(source_path)
    destination = Path(destination)
    expected_method = "area_matched_mode" if categorical else "area_matched_mean"

    def _check_metadata(candidate: Path) -> tuple[list[int], str, float | None, dict[str, str]] | None:
        with rasterio.open(candidate) as source:
            factors = overview_factors(source.width, source.height, blocksize=blocksize)
            floating_point = np.dtype(source.dtypes[0]).kind == "f"
            tags = dict(source.tags())
            img_struct = dict(source.tags(ns="IMAGE_STRUCTURE"))
            actual_overviews = list(source.overviews(1)) if source.count >= 1 else []
            block_shapes = list(source.block_shapes) if source.count >= 1 else []

        explicit_lerc = lerc_max_z_error is not _USE_DEFAULT_LERC
        expected_compress, expected_tolerance = resolve_compression(
            compress,
            lerc_max_z_error=DEFAULT_LERC_MAX_Z_ERROR if not explicit_lerc else lerc_max_z_error,
            categorical=categorical,
            floating_point=floating_point,
            explicit=explicit_lerc,
        )

        # Compare actual overviews against expected factors even when factors is empty.
        if actual_overviews != factors:
            return None
        if factors:
            if tags.get("overview_method") != expected_method:
                return None
        elif tags.get("overview_method") not in {None, "none", expected_method}:
            return None

        # Verify tiling and structural TIFF compression (never trust default-domain tag alone).
        if block_shapes:
            bh, bw = block_shapes[0]
            if bh != blocksize or bw != blocksize:
                return None
        struct_compress = (img_struct.get("COMPRESSION") or "").upper()
        tag_compress = (tags.get("compression") or "").upper()
        if not struct_compress or struct_compress != expected_compress.upper():
            return None
        if tag_compress and tag_compress != struct_compress:
            return None
        if expected_tolerance is not None:
            raw_tol = tags.get("compression_max_z_error")
            if raw_tol is None:
                return None
            try:
                if not math.isclose(float(raw_tol), expected_tolerance, rel_tol=1e-6, abs_tol=1e-9):
                    return None
            except ValueError:
                return None
        elif tags.get("compression_lossy", "").lower() == "true":
            return None
        return factors, expected_compress, expected_tolerance, tags

    def _validate_candidate(candidate: Path) -> OverviewReport | None:
        meta = _check_metadata(candidate)
        if meta is None:
            return None
        factors, expected_compress, expected_tolerance, tags = meta

        # Hard acceptance gate: rio_cogeo.cog_validate(...)[0] + mask + CRS.
        validation = validate_cog(candidate, require_mask=True, require_rio_cogeo=True)
        if not validation.valid or not validation.layout_checked:
            return None

        ratios: list[float] = []
        if tags.get("overview_area_ratios"):
            try:
                ratios = [float(item) for item in tags["overview_area_ratios"].split(",") if item]
            except ValueError:
                ratios = []
        base_valid = 0
        if tags.get("overview_base_valid_pixels"):
            try:
                base_valid = int(tags["overview_base_valid_pixels"])
            except ValueError:
                base_valid = 0

        return OverviewReport(
            method=expected_method if factors else "none",
            factors=list(factors),
            base_valid_pixels=base_valid,
            area_ratios=ratios,
            compression=expected_compress,
            lossy_max_z_error=expected_tolerance,
            engine=engine_label,
            ratio_source="single-pass",
            accelerator=accelerator,
            gpu_adapter=gpu_adapter,
            gpu_backend=gpu_backend,
        )

    if source_path.resolve() == destination.resolve():
        return _validate_candidate(source_path)

    # Preflight metadata before copying to avoid staging incompatible large rasters.
    if _check_metadata(source_path) is None:
        return None

    class _AdoptRejected(Exception):
        pass

    try:
        with atomic_output(destination) as staged:
            shutil.copy2(source_path, staged)
            report = _validate_candidate(staged)
            if report is None:
                raise _AdoptRejected()
    except _AdoptRejected:
        return None
    return report


def area_matched_cog(
    source_path: Path,
    destination: Path,
    *,
    categorical: bool = False,
    compress: str = DEFAULT_COMPRESS,
    predictor: int | str | None = None,
    blocksize: int = DEFAULT_BLOCKSIZE,
    scratch_dir: Path | None = None,
    fallback_resampling: str = "average",
    require_area_matched: bool = False,
    lerc_max_z_error: float | None = _USE_DEFAULT_LERC,
    creation_options: Mapping[str, Any] | None = None,
    accelerator: str | None = None,
    adopt_existing: bool = False,
) -> OverviewReport:
    """Write ``source_path`` to ``destination`` as a COG with correct overviews.

    Continuous rasters get area-matched coverage-mask overviews carrying the
    mean of their wet contributors; categorical rasters get the same mask with
    a modal value.  When the area-matched builder cannot run -- no nodata, more
    than one band, or a raster past the pixel ceiling -- the raster falls back
    to GDAL resampling with ``OVERVIEWS=IGNORE_EXISTING`` and the reason is
    recorded in the output's tags.

    Compression is lossy LERC by default at :data:`DEFAULT_LERC_MAX_Z_ERROR`,
    applied to floating-point rasters only; the tolerance is written into the
    artifact's tags so the loss travels with the file.  Pass
    ``lerc_max_z_error=None`` (or set ``RAS2CNG_LERC_MAX_Z_ERROR=off``) for any
    raster whose values feed a downstream calculation rather than a map.

    When ``adopt_existing=True`` and ``source_path`` is already a valid
    single-pass area-matched COG (verified by ``rio_cogeo.cog_validate(...)[0]``),
    the redundant VRT + sidecar overview + GDAL rewrite pass is skipped.
    """

    from rasterio.shutil import copy as copy_raster

    from ras2cng.accelerator import AcceleratorUnavailableError, resolve_accelerator

    source_path = Path(source_path)
    destination = Path(destination)
    resolved_accel = resolve_accelerator(accelerator)
    if adopt_existing and resolved_accel != "gpu_strict":
        adopted = adopt_area_matched_cog(
            source_path,
            destination,
            categorical=categorical,
            compress=compress,
            blocksize=blocksize,
            lerc_max_z_error=lerc_max_z_error,
        )
        if adopted is not None:
            return adopted

    if predictor is None:
        # Continuous float -> 3 (measured 16-25% better); class data -> 2
        # (measured 2.4x better on float32, and the only legal choice on int).
        predictor = 2 if categorical else DEFAULT_PREDICTOR

    import numpy as np
    import rasterio

    with rasterio.open(source_path) as probe:
        factors = overview_factors(probe.width, probe.height, blocksize=blocksize)
        floating_point = np.dtype(probe.dtypes[0]).kind == "f"

    explicit_lerc = lerc_max_z_error is not _USE_DEFAULT_LERC
    compress, tolerance = resolve_compression(
        compress,
        lerc_max_z_error=DEFAULT_LERC_MAX_Z_ERROR if not explicit_lerc else lerc_max_z_error,
        categorical=categorical,
        floating_point=floating_point,
        explicit=explicit_lerc,
    )
    extra_options = dict(creation_options or {})
    if tolerance is not None:
        extra_options["MAX_Z_ERROR"] = tolerance
        # LERC does its own encoding; a byte predictor on top is meaningless.
        predictor = None

    terrio = terrio_cog_writer() if factors else None
    if terrio is None and resolved_accel == "gpu_strict":
        raise AcceleratorUnavailableError(
            "RAS2CNG_ACCELERATOR=gpu_strict requested for COG creation, but no GPU-capable "
            "terrio COG writer is available (GDAL fallback is CPU-only)"
        )
    if terrio is None and factors and cog_engine() == "terrio":
        raise RuntimeError(
            f"{COG_ENGINE_ENV}=terrio, but the installed terrio cannot write area-matched "
            "COGs compatible with ras2cng (needs gpt-cmdr/terrio #9 + #23: "
            "Raster.write(metadata=, report_metadata=, area_matched_nan_valid=, "
            "overview_resampling='area_matched'))."
        )
    if terrio is not None:
        try:
            native = _terrio_area_matched_cog(
                terrio,
                source_path,
                destination,
                factors=factors,
                categorical=categorical,
                compress=compress,
                tolerance=tolerance,
                predictor=predictor,
                blocksize=blocksize,
                extra_options=extra_options,
                accelerator=accelerator,
            )
        except AcceleratorUnavailableError:
            raise
        except Exception as error:
            if resolve_accelerator(accelerator) == "gpu_strict":
                raise AcceleratorUnavailableError(
                    f"RAS2CNG_ACCELERATOR=gpu_strict: terrio COG writer failed for "
                    f"{destination.name} ({error}); refusing CPU-only GDAL fallback"
                ) from error
            if cog_engine() == "terrio":
                raise
            # The GDAL path below writes the same artifact; say why it ran.
            warnings.warn(
                f"terrio could not write {destination.name} ({error}); using GDAL",
                RuntimeWarning,
                stacklevel=2,
            )
            native = None
        if native is not None:
            return native
        if resolve_accelerator(accelerator) == "gpu_strict":
            raise AcceleratorUnavailableError(
                f"RAS2CNG_ACCELERATOR=gpu_strict: terrio COG writer declined {destination.name}; "
                "refusing CPU-only GDAL fallback"
            )

    with tempfile.TemporaryDirectory(
        prefix="ras2cng-cog-",
        dir=str(scratch_dir) if scratch_dir is not None else None,
    ) as temporary:
        work_dir = Path(temporary)
        report: OverviewReport
        level_paths: list[Path] = []

        if not factors:
            report = OverviewReport(
                method="none", factors=[], fallback_reason="raster fits a single block"
            )
        else:
            try:
                level_paths, report = build_area_matched_overviews(
                    source_path, work_dir, factors=factors, categorical=categorical
                )
            except (ValueError, MemoryError) as error:
                if require_area_matched:
                    raise
                report = OverviewReport(
                    method=fallback_resampling,
                    factors=list(factors),
                    fallback_reason=str(error),
                )

        report.compression = compress
        report.lossy_max_z_error = tolerance

        # Both paths go through a VRT wrapper so the overview provenance is
        # recorded on the artifact either way -- a fallback that is not labelled
        # is indistinguishable from the fix having worked.
        vrt_path = work_dir / "source_with_overviews.vrt"
        _vrt_with_overviews(source_path, level_paths, vrt_path, tags=report.as_tags())

        if predictor is not None:
            extra_options["predictor"] = predictor

        with atomic_output(destination) as staged:
            copy_raster(
                str(vrt_path),
                str(staged),
                driver="COG",
                compress=compress,
                blocksize=blocksize,
                **extra_options,
                # FORCE_USE_EXISTING embeds the levels built above verbatim.
                # IGNORE_EXISTING makes the fallback's declared resampling
                # actually run instead of silently inheriting a source pyramid.
                **(
                    {"OVERVIEWS": "FORCE_USE_EXISTING"}
                    if level_paths
                    else {
                        "OVERVIEWS": "IGNORE_EXISTING",
                        "overview_resampling": fallback_resampling,
                    }
                ),
                BIGTIFF="IF_SAFER",
                NUM_THREADS="ALL_CPUS",
            )

    return report
