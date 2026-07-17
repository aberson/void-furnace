"""Host/WSL + GPU system-metrics data: CPU%/memory (psutil), RTX 4070 GPU
utilization/VRAM (``nvidia-smi`` subprocess), and a llama-server liveness flag.

The operator UI's /Health page shows "trust but verify" resource telemetry so
the operator can see what the open-model runtime is actually doing on the box.
This module is the data builder; the rendering lands on the Health page in
Phase OMR Step 13 (it inherits that page's 30s autorefresh).

Collection sources:
  - **WSL CPU% / memory** via :mod:`psutil` (``cpu_percent`` with a small real
    sample interval + ``virtual_memory``), reported from inside the WSL VM.
  - **GPU util / VRAM** via the ``nvidia-smi`` CLI (a single bounded subprocess,
    ``--query-gpu=... --format=csv,noheader,nounits``), parsed from one CSV line.
  - **llama-server liveness** via a lightweight ``urllib`` GET to ``/health``.
    CRITICAL: it hits ``/health`` (NOT ``/metrics``) -- scraping Prometheus
    ``/metrics`` resets llama-server's idle-unload timer, so a UI poll would
    keep a model from ever sleeping / freeing VRAM. ``/health`` has no such
    side effect (same rationale as ``scripts.llama_server.status``, which uses
    ``/props``).

Fully defensive: every collector degrades independently and NO exception
escapes :func:`collect_system_metrics` (it must never crash the Health page).
A psutil failure -> ``wsl_*`` None; ``nvidia-smi`` absent (FileNotFoundError) /
non-zero exit / timeout / parse error -> ``gpu_*`` None; llama-server
unreachable -> ``llama_server_up`` False. ``Exception`` is caught (not bare
``except``) so ``KeyboardInterrupt`` / ``SystemExit`` still propagate.

The ``nvidia-smi`` subprocess follows the KDD-13 discipline (``shell=False``,
bounded timeout, captured output) -- same precedent as
:func:`void_furnace.main._capture_factory_version` and
:mod:`void_furnace_ui.services.deployed_version`.

NO streamlit import (enforced by
``tests/test_void_furnace_ui/test_no_streamlit_in_services.py``): this is a
data builder; the rendering lives on the Health page.
"""

from __future__ import annotations

import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

import psutil

# Default loopback llama-server endpoint (the substrate runs it locally).
_DEFAULT_LLAMA_HOST: Final[str] = "127.0.0.1"
_DEFAULT_LLAMA_PORT: Final[int] = 8080

# A small real sampling interval so the FIRST call returns a true CPU% rather
# than psutil's 0.0 baseline (cpu_percent() with interval=None returns 0.0 on
# the first call, comparing against an as-yet-unset baseline).
_CPU_SAMPLE_INTERVAL_S: Final[float] = 0.1

# Bounded subprocess timeout for nvidia-smi (it is a fast local query).
_NVIDIA_SMI_TIMEOUT_S: Final[float] = 5.0

# Short HTTP timeout for the llama-server /health probe.
_HEALTH_TIMEOUT_S: Final[float] = 2.0

# Bytes -> GiB.
_BYTES_PER_GB: Final[int] = 1024**3


@dataclass(frozen=True)
class SystemMetrics:
    """A one-glance snapshot of host/WSL + GPU resource utilization.

    Every collector degrades independently: a field is ``None`` when its
    source was unavailable (psutil raised, ``nvidia-smi`` is absent / errored,
    output failed to parse), so the renderer shows a placeholder rather than
    crashing. ``llama_server_up`` is ``False`` (not ``None``) when the server
    is unreachable. ``sampled_at`` is always present.
    """

    wsl_cpu_percent: float | None
    wsl_mem_used_gb: float | None
    wsl_mem_total_gb: float | None
    gpu_util_percent: int | None
    gpu_vram_used_mb: int | None
    gpu_vram_total_mb: int | None
    llama_server_up: bool
    sampled_at: str


def _collect_cpu(interval: float) -> float | None:
    """``psutil.cpu_percent(interval=...)`` or ``None`` on any failure."""
    try:
        return float(psutil.cpu_percent(interval=interval))
    except Exception:  # noqa: BLE001 -- defensive; degrade to None, never crash the page
        return None


def _collect_memory() -> tuple[float | None, float | None]:
    """``(used_gb, total_gb)`` from ``psutil.virtual_memory()``; ``(None, None)`` on failure.

    Rounds to 2 decimals. ``used`` is the kernel's ``total - available``
    figure (what psutil reports as ``used``), the value an operator expects to
    match ``free -h``'s "used" column closely.
    """
    try:
        vm = psutil.virtual_memory()
        used_gb = round(vm.used / _BYTES_PER_GB, 2)
        total_gb = round(vm.total / _BYTES_PER_GB, 2)
    except Exception:  # noqa: BLE001 -- defensive; degrade to None, never crash the page
        return None, None
    return used_gb, total_gb


def _parse_nvidia_smi_line(
    line: str,
) -> tuple[int | None, int | None, int | None]:
    """Parse one ``utilization.gpu, memory.used, memory.total`` CSV line.

    The query is run with ``--format=csv,noheader,nounits``, so the line is
    three bare integers (e.g. ``"37, 12345, 16376"``). Returns
    ``(util%, vram_used_mb, vram_total_mb)``; any garbage / short / non-int
    line degrades all three to ``None`` (a partial parse is not trusted).
    """
    parts = [p.strip() for p in line.split(",")]
    if len(parts) != 3:
        return None, None, None
    try:
        util = int(parts[0])
        used = int(parts[1])
        total = int(parts[2])
    except (ValueError, TypeError):
        return None, None, None
    return util, used, total


def _collect_gpu() -> tuple[int | None, int | None, int | None]:
    """``(util%, vram_used_mb, vram_total_mb)`` via ``nvidia-smi``; all ``None`` on failure.

    Defensive across every failure mode: ``nvidia-smi`` not on PATH
    (FileNotFoundError), non-zero exit, timeout, OSError, and unparseable
    output all degrade to ``(None, None, None)``. A catch-all ``Exception``
    backstop honors the "never crash the page" contract for any unexpected
    error shape.
    """
    try:
        result = subprocess.run(  # KDD-13: bounded, shell=False, captured
            [
                "nvidia-smi",
                "--query-gpu=utilization.gpu,memory.used,memory.total",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            shell=False,
            timeout=_NVIDIA_SMI_TIMEOUT_S,
        )
        if result.returncode != 0:
            return None, None, None
        # A multi-GPU box emits one line per GPU; take the first (RTX 4070).
        lines = result.stdout.strip().splitlines()
        if not lines:
            return None, None, None
        return _parse_nvidia_smi_line(lines[0])
    except Exception:  # noqa: BLE001 -- defensive; degrade to None, never crash the page
        return None, None, None


def _check_llama_server(host: str, port: int, *, timeout_s: float) -> bool:
    """``True`` if llama-server's ``/health`` is reachable, else ``False``.

    Hits ``/health`` (NOT ``/metrics`` -- scraping ``/metrics`` resets the
    idle-unload timer). ANY HTTP response (even a non-200) means the server is
    up; connection-refused / timeout / DNS / any error means down. Never
    raises.
    """
    url = f"http://{host}:{port}/health"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s):  # noqa: S310 -- loopback llama-server
            return True
    except urllib.error.HTTPError:
        # The server answered (e.g. 503 while loading) -> it is up.
        return True
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False
    except Exception:  # noqa: BLE001 -- defensive; any other error means "down", never crash
        return False


def collect_system_metrics(
    *,
    llama_host: str = _DEFAULT_LLAMA_HOST,
    llama_port: int = _DEFAULT_LLAMA_PORT,
    cpu_interval: float = _CPU_SAMPLE_INTERVAL_S,
    health_timeout_s: float = _HEALTH_TIMEOUT_S,
) -> SystemMetrics:
    """Collect host/WSL CPU+memory, GPU util+VRAM, and llama-server liveness.

    Never raises: each collector degrades to ``None`` (or ``False`` for the
    liveness flag) independently, so a missing psutil / ``nvidia-smi`` /
    llama-server never crashes the Health page.

    Args:
        llama_host / llama_port: the llama-server endpoint for the ``/health``
            probe (defaults to ``127.0.0.1:8080``).
        cpu_interval: blocking sample window for ``psutil.cpu_percent`` so the
            first render shows a real number (default 0.1s).
        health_timeout_s: per-request timeout for the ``/health`` GET.
    """
    cpu = _collect_cpu(cpu_interval)
    mem_used_gb, mem_total_gb = _collect_memory()
    gpu_util, vram_used, vram_total = _collect_gpu()
    llama_up = _check_llama_server(llama_host, llama_port, timeout_s=health_timeout_s)
    sampled_at = datetime.now(UTC).isoformat()

    return SystemMetrics(
        wsl_cpu_percent=cpu,
        wsl_mem_used_gb=mem_used_gb,
        wsl_mem_total_gb=mem_total_gb,
        gpu_util_percent=gpu_util,
        gpu_vram_used_mb=vram_used,
        gpu_vram_total_mb=vram_total,
        llama_server_up=llama_up,
        sampled_at=sampled_at,
    )


__all__ = [
    "SystemMetrics",
    "collect_system_metrics",
]
