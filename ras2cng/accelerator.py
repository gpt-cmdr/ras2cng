"""Unified accelerator contract, capability detection, and UMA memory admission.

``ras2cng`` stays a thin, capability-detecting Python orchestrator; GPU
(``wgpu``) and SIMD kernels live in upstream engines (``terrio-clb`` and
``ras-commander-fast-map``).  This module provides the shared accelerator
policy so ``ras2cng map``, ``ras2cng map-hdf``, ``ras2cng archive``,
``ras2cng terrain``, ``ras2cng pmtiles``, and ``ras2cng maplibre-*`` all
interpret ``RAS2CNG_ACCELERATOR`` / ``--accelerator`` and UMA memory limits
(``RAS2CNG_TERRIO_MAX_MEMORY_MIB``) identically.

Values:

``cpu`` (default during GPU qualification)
    Stay on CPU paths without probing or initializing any GPU context.
``auto``
    Use GPU when the target engine advertises a qualified adapter and
    supports the requested operation; otherwise fall back cleanly to CPU.
``gpu``
    Prefer GPU; fall back to CPU with a warning if unavailable.
``gpu_strict``
    Require GPU; raise :class:`AcceleratorUnavailableError` if the target
    engine or host cannot execute on GPU.

Every probe is strictly capability-detected (``terrio.gpu_info()``,
``RasFim.get_engine_info()["gpu_acceleration"]``), so stock PyPI builds
without GPU features stay on CPU with zero breakage.
"""

from __future__ import annotations

import contextlib
import contextvars
import inspect
import os
import re
import warnings
from dataclasses import dataclass
from typing import Any, Iterator, Mapping, Optional

CPU = "cpu"
AUTO = "auto"
GPU = "gpu"
GPU_STRICT = "gpu_strict"
ACCELERATORS = (CPU, AUTO, GPU, GPU_STRICT)

#: Environment variable controlling accelerator selection.
ACCELERATOR_ENV = "RAS2CNG_ACCELERATOR"

#: Default remains ``cpu`` until GPU backends are qualified across CLB 11th Gen
#: hardware; preserves full backward compatibility with stock PyPI installs.
DEFAULT_ACCELERATOR = CPU

#: Shared UMA / tile-slab memory limit environment variable (MiB).
MAX_MEMORY_ENV = "RAS2CNG_TERRIO_MAX_MEMORY_MIB"

_ACCELERATOR_CTX: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "ras2cng_accelerator", default=None
)


class AcceleratorUnavailableError(RuntimeError):
    """Raised under ``gpu_strict`` when GPU acceleration is unavailable."""


def normalize_accelerator(value: Optional[str]) -> Optional[str]:
    """Normalize an accelerator value, or return ``None`` when unset."""
    if value is None:
        return None
    text = str(value).strip().lower().replace("-", "_")
    if not text:
        return None
    if text not in ACCELERATORS:
        raise ValueError(
            f"{ACCELERATOR_ENV} / --accelerator must be one of "
            f"{', '.join(ACCELERATORS)}; got {value!r}"
        )
    return text


def resolve_accelerator(accelerator: Optional[str] = None) -> str:
    """Resolve the requested accelerator: explicit arg -> context -> env -> default."""
    explicit = normalize_accelerator(accelerator)
    if explicit is not None:
        return explicit
    ctx = _ACCELERATOR_CTX.get()
    if ctx is not None:
        return ctx
    env_val = normalize_accelerator(os.environ.get(ACCELERATOR_ENV))
    if env_val is not None:
        return env_val
    return DEFAULT_ACCELERATOR


@contextlib.contextmanager
def accelerator_options(accelerator: Optional[str] = None) -> Iterator[None]:
    """Scope an ``--accelerator`` choice across nested ras2cng calls."""
    normalized = normalize_accelerator(accelerator)
    if normalized is None:
        yield
        return
    token = _ACCELERATOR_CTX.set(normalized)
    try:
        yield
    finally:
        _ACCELERATOR_CTX.reset(token)


def uma_memory_budget_mib(explicit_mib: Optional[float] = None) -> Optional[float]:
    """Return the configured memory cap in MiB from arg or ``RAS2CNG_TERRIO_MAX_MEMORY_MIB``.

    On UMA integrated GPUs (Intel UHD 750 / P750 / Iris Xe), GPU buffers draw
    from host DDR4/LPDDR4x RAM and must be accounted inside the same working
    memory ceiling.
    """
    if explicit_mib is not None:
        mib = float(explicit_mib)
        if not mib > 0:
            raise ValueError(f"max_memory_mib must be positive; got {explicit_mib!r}")
        return mib
    raw = os.environ.get(MAX_MEMORY_ENV, "").strip()
    if not raw:
        return None
    mib = float(raw)
    if not mib > 0:
        raise ValueError(f"{MAX_MEMORY_ENV} must be positive; got {raw!r}")
    return mib


def _normalize_gpu_record(raw: Any, *, missing_reason: str) -> dict[str, Any]:
    """Normalize heterogeneous ``gpu_info`` / ``gpu_acceleration`` dicts."""
    if not isinstance(raw, Mapping):
        return {
            "available": False,
            "adapter": None,
            "backend": None,
            "device_type": None,
            "is_uma": None,
            "methods": None,
            "reason": missing_reason,
        }
    available = bool(raw.get("available", raw.get("supported", False)))
    adapter = raw.get("adapter") or raw.get("adapter_name") or raw.get("name")
    backend = raw.get("backend") or raw.get("api")
    device_type = raw.get("device_type") or raw.get("deviceType")
    is_uma = raw.get("is_uma")
    if is_uma is None:
        is_uma = raw.get("uma")
    if is_uma is None and isinstance(device_type, str):
        lowered = device_type.lower()
        if "integrated" in lowered:
            is_uma = True
        elif "discrete" in lowered:
            is_uma = False
    methods = raw.get("methods")
    reason = raw.get("reason")
    if not available and not reason:
        reason = missing_reason
    return {
        "available": available,
        "adapter": str(adapter) if adapter else None,
        "backend": str(backend) if backend else None,
        "device_type": str(device_type) if device_type else None,
        "is_uma": bool(is_uma) if is_uma is not None else None,
        "methods": list(methods) if isinstance(methods, (list, tuple)) else None,
        "reason": str(reason) if reason else None,
    }


def terrio_gpu_info() -> dict[str, Any]:
    """Probe ``terrio.gpu_info()`` without failing on stock PyPI ``terrio``."""
    try:
        import terrio
    except ImportError as exc:
        return _normalize_gpu_record(None, missing_reason=f"terrio is not installed ({exc})")
    probe = getattr(terrio, "gpu_info", None)
    if not callable(probe):
        return _normalize_gpu_record(
            None,
            missing_reason="installed terrio has no gpu_info() (CPU-only build)",
        )
    try:
        raw = probe()
    except Exception as exc:
        return _normalize_gpu_record(
            None,
            missing_reason=f"terrio.gpu_info() failed: {type(exc).__name__}: {exc}",
        )
    return _normalize_gpu_record(
        raw,
        missing_reason="terrio reported no usable GPU adapter",
    )


def fast_map_gpu_info(engine_info: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
    """Probe ``RasFim.get_engine_info()['gpu_acceleration']`` safely."""
    info = engine_info
    if info is None:
        try:
            from ras_commander import RasFim

            engine = RasFim.find_engine()
            info = RasFim.get_engine_info(engine)
        except Exception as exc:
            return _normalize_gpu_record(
                None,
                missing_reason=f"fast-map engine info unavailable: {exc}",
            )
    if not isinstance(info, Mapping):
        return _normalize_gpu_record(
            None,
            missing_reason="fast-map engine info is not a mapping",
        )
    gpu_block = info.get("gpu_acceleration")
    if gpu_block is None and isinstance(info.get("method"), Mapping):
        method_dict = info["method"]
        gpu_block = method_dict.get("gpu_acceleration")
        if gpu_block is None and isinstance(method_dict.get("engine"), Mapping):
            gpu_block = method_dict["engine"].get("gpu_acceleration")
    if gpu_block is None:
        return _normalize_gpu_record(
            None,
            missing_reason="installed fast-map engine advertises no gpu_acceleration",
        )
    if isinstance(gpu_block, bool):
        gpu_block = {"available": gpu_block}
    return _normalize_gpu_record(
        gpu_block,
        missing_reason="fast-map reported GPU acceleration unavailable",
    )


@dataclass(frozen=True)
class AcceleratorSelection:
    """Resolved accelerator decision and provenance for one execution."""

    requested: str
    active: str
    target: str = "terrio"
    gpu_adapter: Optional[str] = None
    gpu_backend: Optional[str] = None
    device_type: Optional[str] = None
    is_uma: Optional[bool] = None
    max_memory_mib: Optional[float] = None
    fallback_reason: Optional[str] = None

    @property
    def use_gpu(self) -> bool:
        return self.active == GPU

    def to_manifest_dict(self) -> dict[str, Any]:
        """Snake-case provenance record for archive ``manifest.json`` and ``MapResult``."""
        record: dict[str, Any] = {
            "requested": self.requested,
            "accelerator": self.active,
            "target": self.target,
        }
        if self.gpu_adapter is not None:
            record["gpu_adapter"] = self.gpu_adapter
        if self.gpu_backend is not None:
            record["gpu_backend"] = self.gpu_backend
        if self.device_type is not None:
            record["device_type"] = self.device_type
        if self.is_uma is not None:
            record["is_uma"] = self.is_uma
        if self.max_memory_mib is not None:
            record["max_memory_mib"] = self.max_memory_mib
        if self.fallback_reason:
            record["fallback_reason"] = self.fallback_reason
        return record

    def to_viewer_dict(self) -> dict[str, Any]:
        """Camel-case provenance record for MapLibre viewer ``manifest.json``."""
        record: dict[str, Any] = {
            "requested": self.requested,
            "active": self.active,
        }
        if self.gpu_adapter is not None:
            record["gpuAdapter"] = self.gpu_adapter
        if self.gpu_backend is not None:
            record["gpuBackend"] = self.gpu_backend
        if self.device_type is not None:
            record["deviceType"] = self.device_type
        if self.is_uma is not None:
            record["isUma"] = self.is_uma
        if self.max_memory_mib is not None:
            record["maxMemoryMib"] = self.max_memory_mib
        if self.fallback_reason:
            record["fallbackReason"] = self.fallback_reason
        return record


def select_accelerator(
    requested: Optional[str] = None,
    *,
    target: str = "terrio",
    capability_info: Optional[Mapping[str, Any]] = None,
    max_memory_mib: Optional[float] = None,
    warn_on_fallback: bool = True,
) -> AcceleratorSelection:
    """Resolve active accelerator (``cpu`` or ``gpu``) with strict capability gating.

    When ``requested`` resolves to ``cpu``, no GPU runtime is probed or
    initialized (preserving Linux ``fork()`` safety and zero startup cost).
    """
    mode = resolve_accelerator(requested)
    budget = uma_memory_budget_mib(max_memory_mib)
    if mode == CPU:
        return AcceleratorSelection(
            requested=mode,
            active=CPU,
            target=target,
            max_memory_mib=budget,
        )

    if capability_info is not None:
        info = _normalize_gpu_record(
            capability_info,
            missing_reason=f"{target} GPU capability unavailable",
        )
    elif target == "fast-map":
        info = fast_map_gpu_info()
    else:
        info = terrio_gpu_info()

    if info["available"]:
        return AcceleratorSelection(
            requested=mode,
            active=GPU,
            target=target,
            gpu_adapter=info["adapter"],
            gpu_backend=info["backend"],
            device_type=info["device_type"],
            is_uma=info["is_uma"],
            max_memory_mib=budget,
        )

    reason = info["reason"] or f"{target} GPU acceleration is unavailable"
    if mode == GPU_STRICT:
        raise AcceleratorUnavailableError(
            f"{ACCELERATOR_ENV}=gpu_strict requested for {target}, but GPU is unavailable: {reason}"
        )
    if mode == GPU and warn_on_fallback:
        warnings.warn(
            f"GPU acceleration requested for {target} but unavailable ({reason}); using CPU",
            RuntimeWarning,
            stacklevel=2,
        )
    return AcceleratorSelection(
        requested=mode,
        active=CPU,
        target=target,
        max_memory_mib=budget,
        fallback_reason=reason,
    )


def cpu_fallback_selection(
    requested: Optional[str] = None,
    *,
    target: str = "cpu",
    reason: str,
    max_memory_mib: Optional[float] = None,
) -> AcceleratorSelection:
    """Build a CPU :class:`AcceleratorSelection` for a CPU-only backend.

    Under ``gpu_strict``, raises :class:`AcceleratorUnavailableError(reason)`
    instead of falling back silently.  Under ``cpu``, leaves
    ``fallback_reason=None``; under ``auto`` or ``gpu``, records ``reason``.
    """
    req = resolve_accelerator(requested)
    budget = uma_memory_budget_mib(max_memory_mib)
    if req == GPU_STRICT:
        raise AcceleratorUnavailableError(f"{ACCELERATOR_ENV}=gpu_strict: {reason}")
    return AcceleratorSelection(
        requested=req,
        active=CPU,
        target=target,
        max_memory_mib=budget,
        fallback_reason=None if req == CPU else reason,
    )


def demote_to_cpu(
    selection: AcceleratorSelection,
    reason: str,
) -> AcceleratorSelection:
    """Return a CPU copy of ``selection`` with an operation-level fallback reason."""
    return AcceleratorSelection(
        requested=selection.requested,
        active=CPU,
        target=selection.target,
        max_memory_mib=selection.max_memory_mib,
        fallback_reason=reason if selection.requested != CPU else None,
    )


def effective_selection_for_kwargs(
    selection: AcceleratorSelection,
    gpu_kwargs: Mapping[str, Any],
    *,
    op_name: str,
) -> AcceleratorSelection:
    """Demote ``selection`` to CPU if GPU was active but no GPU kwargs applied."""
    if selection.use_gpu and not gpu_kwargs:
        return demote_to_cpu(
            selection,
            f"installed {op_name} does not accept GPU kwargs",
        )
    return selection


def _callable_accepts(function: Any, name: str) -> bool:
    """True when ``function`` accepts keyword parameter ``name``."""
    if function is None:
        return False
    text_sig = getattr(function, "__text_signature__", None)
    if isinstance(text_sig, str) and text_sig:
        if re.search(rf"(?<![\w]){re.escape(name)}\s*=", text_sig):
            return True
    try:
        params = inspect.signature(function).parameters
    except (TypeError, ValueError):
        return False
    if name in params:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def terrio_gpu_kwargs(
    selection: AcceleratorSelection,
    function: Any,
    *,
    op_name: str = "terrio",
) -> dict[str, Any]:
    """Return capability-detected GPU/memory kwargs accepted by ``function``.

    Supports both boolean ``gpu=True`` and string ``accelerator="gpu"`` APIs on
    future ``terrio-clb`` builds, plus UMA memory budget kwargs
    (``gpu_budget_mib`` / ``max_memory_mib``).  Under ``gpu_strict``, raises
    :class:`AcceleratorUnavailableError` if the callable accepts neither GPU
    parameter.
    """
    if not selection.use_gpu:
        return {}
    kwargs: dict[str, Any] = {}
    if _callable_accepts(function, "accelerator"):
        kwargs["accelerator"] = selection.requested if selection.requested == GPU_STRICT else GPU
    elif _callable_accepts(function, "gpu"):
        kwargs["gpu"] = True
    else:
        if selection.requested == GPU_STRICT:
            raise AcceleratorUnavailableError(
                f"{ACCELERATOR_ENV}=gpu_strict: installed {op_name} does not accept "
                "a GPU parameter (gpu= / accelerator=)"
            )
        return {}
    if selection.max_memory_mib is not None:
        if _callable_accepts(function, "gpu_budget_mib"):
            kwargs["gpu_budget_mib"] = selection.max_memory_mib
        elif _callable_accepts(function, "max_memory_mib"):
            kwargs["max_memory_mib"] = selection.max_memory_mib
    return kwargs


def fast_map_accelerator_kwargs(
    selection: AcceleratorSelection,
    function: Any,
) -> dict[str, Any]:
    """Return capability-detected ``accelerator`` kwargs for a ``RasFim`` method."""
    if not selection.use_gpu:
        return {}
    if _callable_accepts(function, "accelerator"):
        return {"accelerator": selection.requested if selection.requested == GPU_STRICT else GPU}
    if selection.requested == GPU_STRICT:
        raise AcceleratorUnavailableError(
            f"{ACCELERATOR_ENV}=gpu_strict: installed {getattr(function, '__name__', 'RasFim')} "
            "does not accept accelerator="
        )
    return {}
