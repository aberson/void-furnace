"""Unit tests for :mod:`void_furnace_ui.services.system_metrics`.

Exercises the degrade matrix: psutil populated vs raising, ``nvidia-smi``
parsed vs absent/non-zero/garbage/timeout, and the llama-server ``/health``
liveness probe up/down -- asserting it targets ``/health`` (NOT ``/metrics``,
which would reset the idle-unload timer). Every external is mocked
(``system_metrics.psutil``, ``subprocess.run``, ``urllib.request.urlopen``);
no live host/GPU/server is required.
"""

from __future__ import annotations

import subprocess
import urllib.error
from types import SimpleNamespace
from typing import Any

import pytest

from void_furnace_ui.services import system_metrics as sm_mod
from void_furnace_ui.services.system_metrics import SystemMetrics, collect_system_metrics

_BYTES_PER_GB = 1024**3


def _fake_completed(stdout: str, returncode: int = 0) -> subprocess.CompletedProcess[str]:
    """Build a CompletedProcess mimicking a real ``nvidia-smi`` capture."""
    return subprocess.CompletedProcess(
        args=["nvidia-smi"], returncode=returncode, stdout=stdout, stderr=""
    )


def _stub_all(
    monkeypatch: pytest.MonkeyPatch,
    *,
    cpu: object,
    vm: object,
    smi: object,
    health_up: bool,
) -> None:
    """Stub every external collector so a test exercises only the slice it cares about.

    ``cpu`` / ``vm`` / ``smi`` may be callables that raise to exercise the
    failure branch; otherwise plain values/CompletedProcess are returned.
    """

    def _cpu_percent(*_a: object, **_kw: object) -> object:
        if callable(cpu):
            return cpu()
        return cpu

    def _virtual_memory(*_a: object, **_kw: object) -> object:
        if callable(vm):
            return vm()
        return vm

    monkeypatch.setattr(
        sm_mod, "psutil", SimpleNamespace(cpu_percent=_cpu_percent, virtual_memory=_virtual_memory)
    )

    def _run(*_a: object, **_kw: object) -> object:
        if callable(smi):
            return smi()
        return smi

    monkeypatch.setattr(sm_mod.subprocess, "run", _run)

    def _urlopen(*_a: object, **_kw: object) -> object:
        if health_up:
            # A context-manager-able dummy response.
            class _Resp:
                def __enter__(self) -> _Resp:
                    return self

                def __exit__(self, *_e: object) -> bool:
                    return False

            return _Resp()
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(sm_mod.urllib.request, "urlopen", _urlopen)


# --------------------------------------------------------------------------- #
# Happy path: everything populated.
# --------------------------------------------------------------------------- #


def test_all_sources_populated(monkeypatch: pytest.MonkeyPatch) -> None:
    """psutil + nvidia-smi + health all healthy -> every field populated."""
    vm = SimpleNamespace(used=8 * _BYTES_PER_GB, total=16 * _BYTES_PER_GB)
    _stub_all(
        monkeypatch,
        cpu=42.5,
        vm=vm,
        smi=_fake_completed("37, 12345, 16376\n"),
        health_up=True,
    )

    metrics = collect_system_metrics()

    assert isinstance(metrics, SystemMetrics)
    assert metrics.wsl_cpu_percent == 42.5
    assert metrics.wsl_mem_used_gb == 8.0
    assert metrics.wsl_mem_total_gb == 16.0
    assert metrics.gpu_util_percent == 37
    assert metrics.gpu_vram_used_mb == 12345
    assert metrics.gpu_vram_total_mb == 16376
    assert metrics.llama_server_up is True
    assert isinstance(metrics.sampled_at, str) and metrics.sampled_at


# --------------------------------------------------------------------------- #
# psutil branch.
# --------------------------------------------------------------------------- #


def test_psutil_cpu_raises_yields_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """psutil.cpu_percent raising -> wsl_cpu_percent None (memory unaffected)."""

    def _boom() -> float:
        raise RuntimeError("no /proc/stat")

    vm = SimpleNamespace(used=4 * _BYTES_PER_GB, total=8 * _BYTES_PER_GB)
    _stub_all(monkeypatch, cpu=_boom, vm=vm, smi=_fake_completed("0, 0, 8192\n"), health_up=False)

    metrics = collect_system_metrics()

    assert metrics.wsl_cpu_percent is None
    # Memory is a separate collector and should still resolve.
    assert metrics.wsl_mem_used_gb == 4.0
    assert metrics.wsl_mem_total_gb == 8.0


def test_psutil_memory_raises_yields_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """psutil.virtual_memory raising -> both wsl_mem_* None (cpu unaffected)."""

    def _boom() -> object:
        raise RuntimeError("psutil exploded")

    _stub_all(monkeypatch, cpu=10.0, vm=_boom, smi=_fake_completed("0, 0, 8192\n"), health_up=False)

    metrics = collect_system_metrics()

    assert metrics.wsl_cpu_percent == 10.0
    assert metrics.wsl_mem_used_gb is None
    assert metrics.wsl_mem_total_gb is None


# --------------------------------------------------------------------------- #
# nvidia-smi branch.
# --------------------------------------------------------------------------- #


def test_nvidia_smi_parsed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A realistic CSV line -> the three GPU fields are parsed as ints."""
    _stub_all(
        monkeypatch,
        cpu=1.0,
        vm=SimpleNamespace(used=1 * _BYTES_PER_GB, total=8 * _BYTES_PER_GB),
        smi=_fake_completed("88, 7000, 8192"),
        health_up=False,
    )

    metrics = collect_system_metrics()

    assert metrics.gpu_util_percent == 88
    assert metrics.gpu_vram_used_mb == 7000
    assert metrics.gpu_vram_total_mb == 8192


def test_nvidia_smi_missing_yields_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """nvidia-smi not on PATH (FileNotFoundError) -> all gpu_* None."""

    def _no_smi() -> object:
        raise FileNotFoundError("nvidia-smi not found")

    _stub_all(
        monkeypatch,
        cpu=1.0,
        vm=SimpleNamespace(used=1 * _BYTES_PER_GB, total=8 * _BYTES_PER_GB),
        smi=_no_smi,
        health_up=False,
    )

    metrics = collect_system_metrics()

    assert metrics.gpu_util_percent is None
    assert metrics.gpu_vram_used_mb is None
    assert metrics.gpu_vram_total_mb is None
    # The other collectors still resolve.
    assert metrics.wsl_cpu_percent == 1.0


def test_nvidia_smi_nonzero_exit_yields_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-zero nvidia-smi exit -> all gpu_* None."""
    _stub_all(
        monkeypatch,
        cpu=1.0,
        vm=SimpleNamespace(used=1 * _BYTES_PER_GB, total=8 * _BYTES_PER_GB),
        smi=_fake_completed("No devices were found\n", returncode=9),
        health_up=False,
    )

    metrics = collect_system_metrics()

    assert metrics.gpu_util_percent is None
    assert metrics.gpu_vram_used_mb is None
    assert metrics.gpu_vram_total_mb is None


def test_nvidia_smi_garbage_yields_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unparseable nvidia-smi output -> all gpu_* None (no partial trust)."""
    _stub_all(
        monkeypatch,
        cpu=1.0,
        vm=SimpleNamespace(used=1 * _BYTES_PER_GB, total=8 * _BYTES_PER_GB),
        smi=_fake_completed("totally not a csv line\n"),
        health_up=False,
    )

    metrics = collect_system_metrics()

    assert metrics.gpu_util_percent is None
    assert metrics.gpu_vram_used_mb is None
    assert metrics.gpu_vram_total_mb is None


def test_nvidia_smi_timeout_yields_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """A subprocess timeout -> all gpu_* None."""

    def _timeout() -> object:
        raise subprocess.TimeoutExpired(cmd="nvidia-smi", timeout=5.0)

    _stub_all(
        monkeypatch,
        cpu=1.0,
        vm=SimpleNamespace(used=1 * _BYTES_PER_GB, total=8 * _BYTES_PER_GB),
        smi=_timeout,
        health_up=False,
    )

    metrics = collect_system_metrics()

    assert metrics.gpu_util_percent is None
    assert metrics.gpu_vram_used_mb is None
    assert metrics.gpu_vram_total_mb is None


# --------------------------------------------------------------------------- #
# llama-server /health branch.
# --------------------------------------------------------------------------- #


def test_llama_server_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """A reachable /health -> llama_server_up True."""
    _stub_all(
        monkeypatch,
        cpu=1.0,
        vm=SimpleNamespace(used=1 * _BYTES_PER_GB, total=8 * _BYTES_PER_GB),
        smi=_fake_completed("0, 0, 8192"),
        health_up=True,
    )

    metrics = collect_system_metrics()

    assert metrics.llama_server_up is True


def test_llama_server_down(monkeypatch: pytest.MonkeyPatch) -> None:
    """A refused connection -> llama_server_up False (never raises)."""
    _stub_all(
        monkeypatch,
        cpu=1.0,
        vm=SimpleNamespace(used=1 * _BYTES_PER_GB, total=8 * _BYTES_PER_GB),
        smi=_fake_completed("0, 0, 8192"),
        health_up=False,
    )

    metrics = collect_system_metrics()

    assert metrics.llama_server_up is False


def test_llama_server_http_error_counts_as_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """An HTTP error response (server answered, e.g. 503 loading) -> up True."""

    def _http_error(*_a: object, **_kw: object) -> object:
        raise urllib.error.HTTPError(
            url="http://127.0.0.1:8080/health", code=503, msg="loading", hdrs=None, fp=None
        )

    monkeypatch.setattr(sm_mod.urllib.request, "urlopen", _http_error)
    monkeypatch.setattr(
        sm_mod,
        "psutil",
        SimpleNamespace(
            cpu_percent=lambda *_a, **_k: 1.0,
            virtual_memory=lambda: SimpleNamespace(used=1 * _BYTES_PER_GB, total=8 * _BYTES_PER_GB),
        ),
    )
    monkeypatch.setattr(sm_mod.subprocess, "run", lambda *_a, **_k: _fake_completed("0, 0, 8192"))

    metrics = collect_system_metrics()

    assert metrics.llama_server_up is True


def test_health_targets_health_not_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    """The liveness probe MUST hit /health, never /metrics (idle-unload timer)."""
    seen: dict[str, Any] = {}

    def _capture(req: Any, *_a: object, **_kw: object) -> object:
        seen["url"] = req.full_url if hasattr(req, "full_url") else req

        class _Resp:
            def __enter__(self) -> _Resp:
                return self

            def __exit__(self, *_e: object) -> bool:
                return False

        return _Resp()

    monkeypatch.setattr(sm_mod.urllib.request, "urlopen", _capture)
    monkeypatch.setattr(
        sm_mod,
        "psutil",
        SimpleNamespace(
            cpu_percent=lambda *_a, **_k: 1.0,
            virtual_memory=lambda: SimpleNamespace(used=1 * _BYTES_PER_GB, total=8 * _BYTES_PER_GB),
        ),
    )
    monkeypatch.setattr(sm_mod.subprocess, "run", lambda *_a, **_k: _fake_completed("0, 0, 8192"))

    collect_system_metrics(llama_host="127.0.0.1", llama_port=8080)

    assert seen["url"].endswith("/health")
    assert "/metrics" not in seen["url"]


def test_health_uses_custom_host_port(monkeypatch: pytest.MonkeyPatch) -> None:
    """Custom host/port are threaded into the probe URL."""
    seen: dict[str, Any] = {}

    def _capture(req: Any, *_a: object, **_kw: object) -> object:
        seen["url"] = req.full_url

        class _Resp:
            def __enter__(self) -> _Resp:
                return self

            def __exit__(self, *_e: object) -> bool:
                return False

        return _Resp()

    monkeypatch.setattr(sm_mod.urllib.request, "urlopen", _capture)
    monkeypatch.setattr(
        sm_mod,
        "psutil",
        SimpleNamespace(
            cpu_percent=lambda *_a, **_k: 1.0,
            virtual_memory=lambda: SimpleNamespace(used=1 * _BYTES_PER_GB, total=8 * _BYTES_PER_GB),
        ),
    )
    monkeypatch.setattr(sm_mod.subprocess, "run", lambda *_a, **_k: _fake_completed("0, 0, 8192"))

    collect_system_metrics(llama_host="10.0.0.5", llama_port=9999)

    assert seen["url"] == "http://10.0.0.5:9999/health"


# --------------------------------------------------------------------------- #
# Total degradation + timestamp.
# --------------------------------------------------------------------------- #


def test_everything_fails_yields_all_none_but_does_not_crash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All sources broken -> every field None / False, sampled_at still set, no raise."""

    def _boom(*_a: object, **_kw: object) -> object:
        raise RuntimeError("everything is on fire")

    monkeypatch.setattr(sm_mod, "psutil", SimpleNamespace(cpu_percent=_boom, virtual_memory=_boom))
    monkeypatch.setattr(sm_mod.subprocess, "run", _boom)
    monkeypatch.setattr(
        sm_mod.urllib.request,
        "urlopen",
        lambda *_a, **_k: (_ for _ in ()).throw(urllib.error.URLError("down")),
    )

    metrics = collect_system_metrics()

    assert metrics.wsl_cpu_percent is None
    assert metrics.wsl_mem_used_gb is None
    assert metrics.wsl_mem_total_gb is None
    assert metrics.gpu_util_percent is None
    assert metrics.gpu_vram_used_mb is None
    assert metrics.gpu_vram_total_mb is None
    assert metrics.llama_server_up is False
    assert isinstance(metrics.sampled_at, str) and metrics.sampled_at


def test_sampled_at_is_iso_string(monkeypatch: pytest.MonkeyPatch) -> None:
    """sampled_at is a non-empty parseable ISO8601 string."""
    from datetime import datetime

    _stub_all(
        monkeypatch,
        cpu=1.0,
        vm=SimpleNamespace(used=1 * _BYTES_PER_GB, total=8 * _BYTES_PER_GB),
        smi=_fake_completed("0, 0, 8192"),
        health_up=True,
    )

    metrics = collect_system_metrics()

    # Round-trips through fromisoformat without raising.
    parsed = datetime.fromisoformat(metrics.sampled_at)
    assert parsed.tzinfo is not None  # we stamp with UTC tz-aware
