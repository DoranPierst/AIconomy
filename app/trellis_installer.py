"""Automatic, resumable, SHA-256 verified Windows installer for native trellis.cpp (TRELLIS.2 GGUF).

Supports 3 VRAM model tiers (Q4 8GB+, Q8 12-16GB+, F16 24GB+) and 4 GPU backends
(CUDA, CUDA 12 Legacy, Vulkan for AMD/Intel, ROCm) with zero Python or CUDA Toolkit setup.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from typing import Any, Callable

from .security import resolve_executable_no_cwd
from .updater import get_current_app_version

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

TRELLIS_REPO = "pwilkin/trellis.cpp"
TRELLIS_HF_REPO = "ilintar/trellis2-gguf"
TRELLIS_FALLBACK_TAG = "v0.8.1"
TRELLIS_META_FILENAME = "aiconomy-trellis.json"

TRELLIS_CORE_GGUF_FILES: tuple[str, ...] = (
    "birefnet.gguf",
    "dinov3.gguf",
    "ss_flow.gguf",
    "ss_dec.gguf",
    "shape_flow_512.gguf",
    "shape_flow_1024.gguf",
    "shape_dec.gguf",
    "tex_flow_512.gguf",
    "tex_flow_1024.gguf",
    "tex_dec.gguf",
)

_ALLOWED_DOWNLOAD_HOSTS: frozenset[str] = frozenset(
    {
        "github.com",
        "api.github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "raw.githubusercontent.com",
        "huggingface.co",
        "hf.co",
        "cas-bridge.xethub.hf.co",
        "cdn-lfs.hf.co",
        "cdn-lfs-us-1.hf.co",
        "cdn-lfs-eu-1.hf.co",
        "cdn-lfs.huggingface.co",
    }
)


@dataclasses.dataclass(frozen=True)
class TrellisTierSpec:
    id: str  # q4 | q8 | f16
    hf_subpath: str  # "q4" | "q8" | ""
    vram_min_gb: int
    approx_model_gb: float
    default_res: int
    title_en: str
    title_tr: str
    desc_en: str
    desc_tr: str


@dataclasses.dataclass(frozen=True)
class TrellisBackendSpec:
    id: str  # cuda | cuda12 | vulkan | rocm
    asset_name: str
    approx_mb: int
    label_en: str
    label_tr: str


@dataclasses.dataclass(frozen=True)
class GpuHardwareInfo:
    vendor: str  # nvidia | amd | intel | unknown
    name: str
    vram_mb: int
    compute_cap: float
    recommended_backend: str
    recommended_tier: str


@dataclasses.dataclass(frozen=True)
class TrellisDownloadItem:
    label: str
    url: str
    dest_path: pathlib.Path
    expected_bytes: int
    expected_sha256: str
    is_runtime_zip: bool = False


TRELLIS_TIERS: tuple[TrellisTierSpec, ...] = (
    TrellisTierSpec(
        id="q4",
        hf_subpath="q4",
        vram_min_gb=8,
        approx_model_gb=6.1,
        default_res=512,
        title_en="Q4 — Lightweight (8 GB+ VRAM · ~6.1 GB)",
        title_tr="Q4 — Hafif (8 GB+ VRAM · ~6.1 GB)",
        desc_en="Best for 8–12 GB GPUs (RTX 3060/4060, AMD/Intel Vulkan). Fastest download & lowest VRAM usage with slight quality reduction.",
        desc_tr="8–12 GB ekran kartları (RTX 3060/4060, AMD/Intel Vulkan) için ideal. En hızlı indirme ve düşük VRAM tüketimi; çok hafif kalite farkı.",
    ),
    TrellisTierSpec(
        id="q8",
        hf_subpath="q8",
        vram_min_gb=12,
        approx_model_gb=9.3,
        default_res=1024,
        title_en="Q8 — Balanced / Recommended (12–16 GB+ VRAM · ~9.3 GB)",
        title_tr="Q8 — Dengeli / Önerilen (12–16 GB+ VRAM · ~9.3 GB)",
        desc_en="Near-lossless quality for 12–16 GB GPUs (RTX 4070 Ti / 4080 / 5070 Ti). Best balance of geometry detail, speed, and disk size.",
        desc_tr="12–16 GB ekran kartları (RTX 4070 Ti / 4080 / 5070 Ti) için neredeyse kayıpsız kalite. Detay, hız ve disk boyutu dengesi en iyi seçenek.",
    ),
    TrellisTierSpec(
        id="f16",
        hf_subpath="",
        vram_min_gb=24,
        approx_model_gb=15.3,
        default_res=1024,
        title_en="F16 — Full Precision (24 GB+ VRAM · ~15.3 GB)",
        title_tr="F16 — Tam Hassasiyet (24 GB+ VRAM · ~15.3 GB)",
        desc_en="Uncompressed FP16 weights for 24 GB+ flagship GPUs (RTX 3090 / 4090 / 5090). Maximum geometric & PBR texture fidelity.",
        desc_tr="24 GB+ üst seviye kartlar (RTX 3090 / 4090 / 5090) için sıkıştırılmamış tam F16 ağırlıklar. En yüksek geometri ve PBR doku kalitesi.",
    ),
)

TRELLIS_TIERS_BY_ID: dict[str, TrellisTierSpec] = {t.id: t for t in TRELLIS_TIERS}

TRELLIS_BACKENDS: tuple[TrellisBackendSpec, ...] = (
    TrellisBackendSpec(
        id="cuda",
        asset_name="trellis-cuda-windows-x64.zip",
        approx_mb=682,
        label_en="NVIDIA CUDA (RTX 20/30/40/50 · ~682 MB)",
        label_tr="NVIDIA CUDA (RTX 20/30/40/50 · ~682 MB)",
    ),
    TrellisBackendSpec(
        id="cuda12",
        asset_name="trellis-cuda12-windows-x64.zip",
        approx_mb=612,
        label_en="NVIDIA CUDA 12 Legacy (GTX 10 / Pascal · ~612 MB)",
        label_tr="NVIDIA CUDA 12 Eski Nesil (GTX 10 / Pascal · ~612 MB)",
    ),
    TrellisBackendSpec(
        id="vulkan",
        asset_name="trellis-vulkan-windows-x64.zip",
        approx_mb=14,
        label_en="Vulkan (AMD Radeon / Intel Arc / Universal · ~14 MB)",
        label_tr="Vulkan (AMD Radeon / Intel Arc / Evrensel · ~14 MB)",
    ),
    TrellisBackendSpec(
        id="rocm",
        asset_name="trellis-rocm-windows-x64.zip",
        approx_mb=182,
        label_en="AMD ROCm (requires TheRock ROCm runtime · ~182 MB)",
        label_tr="AMD ROCm (TheRock ROCm çalışma zamanı gerekir · ~182 MB)",
    ),
)

TRELLIS_BACKENDS_BY_ID: dict[str, TrellisBackendSpec] = {b.id: b for b in TRELLIS_BACKENDS}


def _ua() -> str:
    return f"AIconomy/{get_current_app_version()}"


def _is_trusted_download_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return False
    if parsed.scheme != "https":
        return False
    host = (parsed.hostname or "").lower()
    if host in _ALLOWED_DOWNLOAD_HOSTS:
        return True
    return host.endswith(".githubusercontent.com") or host.endswith(".hf.co")


class _TrustedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Allow redirects only across trusted GitHub / HuggingFace / CDN HTTPS hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if not _is_trusted_download_url(resolved):
            raise urllib.error.URLError(f"Blocked untrusted download redirect target: {resolved}")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def recommend_trellis_tier(vram_mb: int) -> str:
    if vram_mb >= 22000:
        return "f16"
    if vram_mb >= 11000:
        return "q8"
    return "q4"


def detect_gpu_hardware() -> GpuHardwareInfo:
    """Detect GPU vendor, name, total VRAM (MB), compute capability, and ideal trellis.cpp backend/tier."""
    nvidia_smi = resolve_executable_no_cwd("nvidia-smi")
    if nvidia_smi:
        try:
            proc = subprocess.run(
                [
                    nvidia_smi,
                    "--query-gpu=name,memory.total,compute_cap",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=4,
                creationflags=NO_WINDOW,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                first = proc.stdout.strip().splitlines()[0]
                parts = [p.strip() for p in first.split(",")]
                if len(parts) >= 2:
                    gpu_name = parts[0]
                    vram_mb = int(float(parts[1]))
                    cap = 0.0
                    if len(parts) >= 3:
                        try:
                            cap = float(parts[2])
                        except ValueError:
                            cap = 0.0
                    backend = "cuda12" if (6.0 <= cap < 7.5) else "cuda"
                    return GpuHardwareInfo(
                        vendor="nvidia",
                        name=gpu_name,
                        vram_mb=vram_mb,
                        compute_cap=cap,
                        recommended_backend=backend,
                        recommended_tier=recommend_trellis_tier(vram_mb),
                    )
        except Exception:
            pass

    # Fallback: query Windows WMI for AMD / Intel GPUs (Vulkan backend)
    if os.name == "nt":
        ps_exe = resolve_executable_no_cwd("powershell") or "powershell.exe"
        try:
            ps_cmd = (
                "Get-CimInstance Win32_VideoController | "
                "Select-Object Name,AdapterRAM | ConvertTo-Json -Compress"
            )
            proc = subprocess.run(
                [ps_exe, "-NoProfile", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=NO_WINDOW,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                raw = json.loads(proc.stdout.strip())
                items = raw if isinstance(raw, list) else [raw]
                best_name = ""
                best_vram = 0
                best_vendor = "unknown"
                for it in items:
                    if not isinstance(it, dict):
                        continue
                    nm = str(it.get("Name") or "").strip()
                    if not nm or "microsoft basic" in nm.lower() or "virtual" in nm.lower():
                        continue
                    ram_bytes = int(it.get("AdapterRAM") or 0)
                    # Win32_VideoController AdapterRAM is uint32 (caps at 4 GB); treat 4095 MB as >=4GB
                    ram_mb = max(0, ram_bytes // (1024 * 1024))
                    low = nm.lower()
                    vendor = "amd" if ("amd" in low or "radeon" in low) else ("intel" if "intel" in low else "unknown")
                    if not best_name or ram_mb > best_vram or (best_vendor == "unknown" and vendor != "unknown"):
                        best_name = nm
                        best_vram = ram_mb
                        best_vendor = vendor
                if best_name:
                    return GpuHardwareInfo(
                        vendor=best_vendor,
                        name=best_name,
                        vram_mb=best_vram,
                        compute_cap=0.0,
                        recommended_backend="vulkan",
                        recommended_tier="q4",
                    )
        except Exception:
            pass

    return GpuHardwareInfo(
        vendor="unknown",
        name="",
        vram_mb=0,
        compute_cap=0.0,
        recommended_backend="vulkan",
        recommended_tier="q4",
    )


def get_free_disk_bytes(dest_dir: pathlib.Path) -> int:
    """Return available free bytes on the filesystem that will hold ``dest_dir``."""
    probe = dest_dir
    try:
        probe = dest_dir.resolve()
    except OSError:
        pass
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        return int(shutil.disk_usage(probe).free)
    except OSError:
        return 0


def estimate_required_bytes(tier_id: str, backend_id: str) -> int:
    tier = TRELLIS_TIERS_BY_ID.get(tier_id, TRELLIS_TIERS_BY_ID["q8"])
    backend = TRELLIS_BACKENDS_BY_ID.get(backend_id, TRELLIS_BACKENDS_BY_ID["cuda"])
    # Model GGUFs + runtime zip + extracted runtime + 1.5 GB safety headroom
    return int((tier.approx_model_gb + 1.5) * (1024**3) + backend.approx_mb * 2 * (1024**2))


def read_installed_trellis_meta(dest_dir: str | pathlib.Path) -> dict[str, Any]:
    if not dest_dir:
        return {}
    meta_path = pathlib.Path(dest_dir) / TRELLIS_META_FILENAME
    if not meta_path.is_file():
        return {}
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def detect_installed_trellis_info(dest_dir: str | pathlib.Path) -> dict[str, Any]:
    """Detect installed TRELLIS model tier (q4/q8/f16), GPU backend, and total model GB even on pre-existing installs."""
    if not dest_dir:
        return {}
    root = pathlib.Path(dest_dir)
    info: dict[str, Any] = dict(read_installed_trellis_meta(root))

    # 1. Inspect existing models/*.gguf total size & signature flow model size
    models_dir = root / "models"
    total_gguf_bytes = 0
    if models_dir.is_dir():
        try:
            for p in models_dir.glob("*.gguf"):
                if p.is_file():
                    total_gguf_bytes += p.stat().st_size
        except OSError:
            pass
    if total_gguf_bytes > 0:
        info["models_gb"] = round(total_gguf_bytes / (1024**3), 1)

    # 2. Fallback tier/backend detection from legacy download-manifest.json
    manifest_p = root / "download-manifest.json"
    if (not info.get("tier") or not info.get("backend")) and manifest_p.is_file():
        try:
            m_raw = json.loads(manifest_p.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(m_raw, list):
                for entry in m_raw:
                    if not isinstance(entry, dict):
                        continue
                    url = str(entry.get("url") or "").lower()
                    if not info.get("tier") and "trellis2-gguf" in url and url.endswith(".gguf"):
                        if "/q4/" in url:
                            info["tier"] = "q4"
                        elif "/q8/" in url:
                            info["tier"] = "q8"
                        else:
                            info["tier"] = "f16"
                    if not info.get("backend") and "trellis-" in url and "-windows-x64.zip" in url:
                        for bk_id in ("cuda12", "cuda", "vulkan", "rocm"):
                            if f"trellis-{bk_id}-windows-x64.zip" in url:
                                info["backend"] = bk_id
                                break
        except Exception:
            pass

    # 3. Fallback tier detection from flow GGUF file size (q4 ~0.85 GB, q8 ~1.38 GB, f16 ~2.41 GB)
    if not info.get("tier") and models_dir.is_dir():
        for probe_name in ("shape_flow_1024.gguf", "shape_flow_512.gguf", "ss_flow.gguf"):
            pf = models_dir / probe_name
            if pf.is_file():
                try:
                    sz_gb = pf.stat().st_size / (1024**3)
                    if sz_gb < 1.05:
                        info["tier"] = "q4"
                    elif sz_gb < 1.90:
                        info["tier"] = "q8"
                    else:
                        info["tier"] = "f16"
                    break
                except OSError:
                    pass

    # 4. Fallback backend detection from runtime DLLs
    rt_dir = root / "runtime"
    if not info.get("backend") and rt_dir.is_dir():
        if (rt_dir / "ggml-cuda.dll").is_file():
            info["backend"] = "cuda12" if (rt_dir / "cudart64_12.dll").is_file() else "cuda"
        elif (rt_dir / "ggml-vulkan.dll").is_file():
            info["backend"] = "vulkan"
        elif (rt_dir / "ggml-hip.dll").is_file():
            info["backend"] = "rocm"

    return info


def _fetch_json(url: str, timeout: float = 15.0) -> Any:
    if not _is_trusted_download_url(url):
        raise ValueError(f"Untrusted URL: {url}")
    opener = urllib.request.build_opener(_TrustedRedirectHandler())
    req = urllib.request.Request(url, headers={"User-Agent": _ua(), "Accept": "application/json"})
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def resolve_trellis_download_plan(
    tier_id: str,
    backend_id: str,
    dest_dir: pathlib.Path,
) -> tuple[str, list[TrellisDownloadItem]]:
    """Resolve exact GitHub runtime zip + HuggingFace GGUF URLs, byte sizes, and SHA-256 hashes."""
    tier = TRELLIS_TIERS_BY_ID.get(tier_id)
    if tier is None:
        raise ValueError(f"Unsupported TRELLIS tier: {tier_id}")
    backend = TRELLIS_BACKENDS_BY_ID.get(backend_id)
    if backend is None:
        raise ValueError(f"Unsupported TRELLIS backend: {backend_id}")

    items: list[TrellisDownloadItem] = []

    # 1. Resolve latest trellis.cpp Windows runtime bundle from GitHub Releases API (with fallback)
    rel_tag = TRELLIS_FALLBACK_TAG
    runtime_url = f"https://github.com/{TRELLIS_REPO}/releases/latest/download/{backend.asset_name}"
    runtime_size = backend.approx_mb * 1024 * 1024
    runtime_sha = ""
    try:
        rel = _fetch_json(f"https://api.github.com/repos/{TRELLIS_REPO}/releases/latest", timeout=12.0)
        if isinstance(rel, dict):
            tag = str(rel.get("tag_name") or "").strip()
            if tag:
                rel_tag = tag
            for asset in rel.get("assets") or []:
                if isinstance(asset, dict) and asset.get("name") == backend.asset_name:
                    dl_u = str(asset.get("browser_download_url") or "").strip()
                    if dl_u and _is_trusted_download_url(dl_u):
                        runtime_url = dl_u
                    if asset.get("size"):
                        runtime_size = int(asset["size"])
                    raw_dig = str(asset.get("digest") or "").strip().lower()
                    if raw_dig.startswith("sha256:"):
                        cand_sha = raw_dig.removeprefix("sha256:").strip()
                        if len(cand_sha) == 64:
                            runtime_sha = cand_sha
                    break
    except Exception:
        # Keep direct latest-download URL fallback if GitHub API is rate-limited
        pass

    items.append(
        TrellisDownloadItem(
            label=backend.asset_name,
            url=runtime_url,
            dest_path=dest_dir / "downloads" / backend.asset_name,
            expected_bytes=runtime_size,
            expected_sha256=runtime_sha,
            is_runtime_zip=True,
        )
    )

    # 2. Resolve exact 10 core GGUF weights from HuggingFace tree API (with LFS SHA-256 digests)
    sub = f"/{tier.hf_subpath}" if tier.hf_subpath else ""
    hf_api_url = f"https://huggingface.co/api/models/{TRELLIS_HF_REPO}/tree/main{sub}?recursive=false&expand=false"
    hf_entries = _fetch_json(hf_api_url, timeout=20.0)
    if not isinstance(hf_entries, list):
        raise RuntimeError("Unexpected response from HuggingFace model index.")

    by_filename: dict[str, dict[str, Any]] = {}
    for entry in hf_entries:
        if not isinstance(entry, dict):
            continue
        p_str = str(entry.get("path") or "")
        fname = pathlib.PurePosixPath(p_str).name
        if fname in TRELLIS_CORE_GGUF_FILES:
            by_filename[fname] = entry

    missing = [fn for fn in TRELLIS_CORE_GGUF_FILES if fn not in by_filename]
    if missing:
        raise RuntimeError(f"Missing model weights in HuggingFace repository ({tier.id}): {', '.join(missing)}")

    for fname in TRELLIS_CORE_GGUF_FILES:
        entry = by_filename[fname]
        rel_path = str(entry["path"]).lstrip("/")
        dl_url = f"https://huggingface.co/{TRELLIS_HF_REPO}/resolve/main/{rel_path}"
        sz = int(entry.get("size") or 0)
        lfs_oid = str((entry.get("lfs") or {}).get("oid") or "").strip().lower()
        sha_hex = lfs_oid if len(lfs_oid) == 64 else ""
        items.append(
            TrellisDownloadItem(
                label=fname,
                url=dl_url,
                dest_path=dest_dir / "models" / fname,
                expected_bytes=sz,
                expected_sha256=sha_hex,
                is_runtime_zip=False,
            )
        )

    return rel_tag, items


def _sha256_file(path: pathlib.Path, cancel_event: threading.Event | None = None) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("cancelled")
            buf = fh.read(4 * 1024 * 1024)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest().lower()


def _safe_extract_zip(zip_path: pathlib.Path, target_dir: pathlib.Path) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)
    target_root = target_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            if not name or name.endswith("/"):
                continue
            dest = (target_root / name).resolve()
            try:
                dest.relative_to(target_root)
            except ValueError as exc:
                raise RuntimeError(f"Blocked unsafe zip path traversal: {info.filename}") from exc
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, "r") as src, dest.open("wb") as out:
                shutil.copyfileobj(src, out, length=1024 * 1024)


_LEGACY_IWR_NO_BASIC_RE = re.compile(
    r"(Invoke-WebRequest)(?![^\r\n]*-UseBasicParsing\b)",
    re.IGNORECASE,
)


def repair_legacy_trellis_start_script(dest_dir: str | pathlib.Path) -> bool:
    """Patch legacy ``start.ps1`` files that call PowerShell 5.1 ``Invoke-WebRequest`` without ``-UseBasicParsing``.

    Without ``-UseBasicParsing``, Windows PowerShell 5.1 initializes IE/MSHTML in headless/background
    shells and hangs indefinitely on ``/health`` probes. Returns True when the file was repaired.
    """
    if not dest_dir:
        return False
    ps1_path = pathlib.Path(dest_dir) / "start.ps1"
    if not ps1_path.is_file():
        return False
    try:
        orig = ps1_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    patched = _LEGACY_IWR_NO_BASIC_RE.sub(r"\1 -UseBasicParsing", orig)
    if patched == orig:
        return False
    try:
        ps1_path.write_text(patched, encoding="utf-8")
        return True
    except OSError:
        return False


def write_trellis_helper_scripts(
    dest_dir: str | pathlib.Path,
    *,
    port: int = 8790,
    default_res: int = 1024,
) -> None:
    """Write PowerShell 5.1-safe ``start.ps1`` / ``stop.ps1`` and stdlib-only ``generate.py`` helpers."""
    root = pathlib.Path(dest_dir)
    root.mkdir(parents=True, exist_ok=True)
    eff_port = int(port or 8790)
    eff_res = int(default_res) if int(default_res or 0) in (512, 1024, 1536) else 1024

    start_ps1 = (
        "param(\n"
        f"    [int]$Port = {eff_port},\n"
        f"    [int]$Resolution = {eff_res},\n"
        "    [int]$Gpu = 0\n"
        ")\n"
        "$ErrorActionPreference = 'Stop'\n"
        "$root = $PSScriptRoot\n"
        "$healthUrl = \"http://127.0.0.1:$Port/health\"\n"
        "try {\n"
        "    if ((Invoke-WebRequest -UseBasicParsing -Uri $healthUrl -TimeoutSec 2).Content.Trim() -eq 'ok') {\n"
        "        Write-Output \"TRELLIS already ready at http://127.0.0.1:$Port\"\n"
        "        exit 0\n"
        "    }\n"
        "} catch {}\n"
        "$exe = Join-Path $root 'runtime/trellis-server.exe'\n"
        "$logsDir = Join-Path $root 'logs'\n"
        "New-Item -ItemType Directory -Force -Path $logsDir | Out-Null\n"
        "$argsList = @('--host','127.0.0.1','--port',\"$Port\",'--models',(Join-Path $root 'models'),'--gpu',\"$Gpu\",'--res',\"$Resolution\")\n"
        "$process = Start-Process -FilePath $exe -ArgumentList $argsList -WorkingDirectory (Join-Path $root 'runtime') -WindowStyle Hidden -RedirectStandardOutput (Join-Path $logsDir 'server-out.log') -RedirectStandardError (Join-Path $logsDir 'server-error.log') -PassThru\n"
        "$process.Id | Set-Content -LiteralPath (Join-Path $root 'server.pid') -Encoding utf8\n"
        "for ($i = 0; $i -lt 30; $i++) {\n"
        "    Start-Sleep -Seconds 1\n"
        "    if ($process.HasExited) { throw 'TRELLIS server exited. Read logs/server-error.log' }\n"
        "    try {\n"
        "        if ((Invoke-WebRequest -UseBasicParsing -Uri $healthUrl -TimeoutSec 2).Content.Trim() -eq 'ok') {\n"
        "            Write-Output \"TRELLIS ready at http://127.0.0.1:$Port\"\n"
        "            exit 0\n"
        "        }\n"
        "    } catch {}\n"
        "}\n"
        "throw 'TRELLIS health check timed out'\n"
    )

    stop_ps1 = (
        "$ErrorActionPreference = 'Stop'\n"
        "$pidPath = Join-Path $PSScriptRoot 'server.pid'\n"
        "if (Test-Path -LiteralPath $pidPath) {\n"
        "    $serverProcessId = [int](Get-Content -LiteralPath $pidPath)\n"
        "    $process = Get-Process -Id $serverProcessId -ErrorAction SilentlyContinue\n"
        "    $expected = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot 'runtime/trellis-server.exe'))\n"
        "    if ($process -and $process.Path -eq $expected) { Stop-Process -Id $serverProcessId }\n"
        "    Remove-Item -LiteralPath $pidPath -Force\n"
        "}\n"
    )

    generate_py = (
        "import argparse, datetime, json, os, time, urllib.request, uuid\n"
        "from pathlib import Path\n\n"
        "p = argparse.ArgumentParser(description='Generate a 3D GLB mesh via the local TRELLIS.2 HTTP server.')\n"
        "p.add_argument('image', type=Path)\n"
        "p.add_argument('output', type=Path)\n"
        f"p.add_argument('--resolution', type=int, choices=[512, 1024, 1536], default={eff_res})\n"
        "p.add_argument('--seed', type=int, default=42)\n"
        f"p.add_argument('--port', type=int, default=int(os.environ.get('TRELLIS_PORT', '{eff_port}')))\n"
        "p.add_argument('--bg-removal', choices=['birefnet', 'threshold'], default='birefnet')\n"
        "p.add_argument('--uv', choices=['xatlas', 'box'], default='xatlas')\n"
        "p.add_argument('--webp', choices=['off', 'on'], default='off')\n"
        "p.add_argument('--overwrite', action='store_true')\n"
        "a = p.parse_args()\n"
        "if not a.image.is_file():\n"
        "    p.error('input image does not exist')\n"
        "if a.output.exists() and not a.overwrite:\n"
        "    p.error('output already exists; pass --overwrite or choose a new filename')\n"
        "started = datetime.datetime.now(datetime.timezone.utc).isoformat()\n"
        "boundary = 'AIconomyTrellis' + uuid.uuid4().hex\n"
        "body = bytearray()\n"
        "for key, value in [\n"
        "    ('seed', str(a.seed)),\n"
        "    ('resolution', str(a.resolution)),\n"
        "    ('bg_removal', a.bg_removal),\n"
        "    ('uv', a.uv),\n"
        "    ('webp', a.webp),\n"
        "]:\n"
        "    body.extend((\n"
        "        f'--{boundary}\\r\\nContent-Disposition: form-data; name=\"{key}\"\\r\\n\\r\\n{value}\\r\\n'\n"
        "    ).encode('utf-8'))\n"
        "body.extend((\n"
        "    f'--{boundary}\\r\\nContent-Disposition: form-data; name=\"image\"; filename=\"{a.image.name}\"\\r\\n'\n"
        "    'Content-Type: application/octet-stream\\r\\n\\r\\n'\n"
        ").encode('utf-8'))\n"
        "body.extend(a.image.read_bytes())\n"
        "body.extend(f'\\r\\n--{boundary}--\\r\\n'.encode('utf-8'))\n"
        "req = urllib.request.Request(\n"
        "    f'http://127.0.0.1:{a.port}/generate',\n"
        "    data=body,\n"
        "    headers={'Content-Type': f'multipart/form-data; boundary={boundary}'},\n"
        ")\n"
        "t0 = time.monotonic()\n"
        "report = {\n"
        "    'startedUtc': started,\n"
        "    'input': str(a.image.resolve()),\n"
        "    'output': str(a.output.resolve()),\n"
        "    'resolution': a.resolution,\n"
        "    'seed': a.seed,\n"
        "    'port': a.port,\n"
        "}\n"
        "try:\n"
        "    with urllib.request.urlopen(req, timeout=7200) as resp:\n"
        "        data = resp.read()\n"
        "    if data[:4] != b'glTF':\n"
        "        raise RuntimeError('Response was not a valid GLB file')\n"
        "    a.output.parent.mkdir(parents=True, exist_ok=True)\n"
        "    a.output.write_bytes(data)\n"
        "    report.update(status='complete', bytes=len(data))\n"
        "except Exception as exc:\n"
        "    report.update(status='failed', error=str(exc))\n"
        "    raise\n"
        "finally:\n"
        "    report['seconds'] = round(time.monotonic() - t0, 2)\n"
        "    a.output.with_suffix('.report.json').write_text(json.dumps(report, indent=2), encoding='utf-8')\n"
        "    print(json.dumps(report), flush=True)\n"
    )

    (root / "start.ps1").write_text(start_ps1, encoding="utf-8")
    (root / "stop.ps1").write_text(stop_ps1, encoding="utf-8")
    (root / "generate.py").write_text(generate_py, encoding="utf-8")


def install_trellis_local(
    tier_id: str,
    backend_id: str,
    dest_dir: str | pathlib.Path,
    *,
    lang: str = "en",
    port: int = 8790,
    cancel_event: threading.Event | None = None,
    progress_cb: Callable[[int, int, int, int, str, str, float], None] | None = None,
) -> tuple[bool, str, str]:
    """Download, verify (SHA-256), and install trellis.cpp runtime + GGUF model weights.

    ``progress_cb(bytes_done, bytes_total, file_idx, file_total, filename, phase_text, speed_mbps)``
    Returns ``(ok, installed_version_tag, message)``.
    """
    is_tr = lang == "tr"
    root = pathlib.Path(dest_dir)
    for sub in ("downloads", "runtime", "models", "output", "logs"):
        (root / sub).mkdir(parents=True, exist_ok=True)

    def _emit(
        b_done: int,
        b_tot: int,
        f_idx: int,
        f_tot: int,
        fname: str,
        phase: str,
        speed: float = 0.0,
    ) -> None:
        if callable(progress_cb):
            try:
                progress_cb(b_done, b_tot, f_idx, f_tot, fname, phase, speed)
            except Exception:
                pass

    try:
        _emit(
            0,
            1,
            0,
            11,
            "",
            "Model ve çalışma zamanı listesi alınıyor..." if is_tr else "Resolving release & model manifest...",
            0.0,
        )
        rel_tag, items = resolve_trellis_download_plan(tier_id, backend_id, root)
        if cancel_event is not None and cancel_event.is_set():
            return False, "", ("Kurulum iptal edildi." if is_tr else "Installation cancelled.")

        total_bytes = sum(max(1, it.expected_bytes) for it in items)
        total_files = len(items)

        # Check free disk space against only the remaining bytes not yet downloaded
        already_have = 0
        for it in items:
            if it.dest_path.is_file() and it.expected_bytes > 0 and it.dest_path.stat().st_size == it.expected_bytes:
                already_have += it.expected_bytes
            else:
                part = it.dest_path.with_suffix(it.dest_path.suffix + ".part")
                if part.is_file():
                    already_have += min(part.stat().st_size, it.expected_bytes or part.stat().st_size)

        need_bytes = max(0, total_bytes - already_have) + int(1.2 * (1024**3))
        free_bytes = get_free_disk_bytes(root)
        if free_bytes > 0 and free_bytes < need_bytes:
            need_gb = need_bytes / (1024**3)
            free_gb = free_bytes / (1024**3)
            msg = (
                f"Yetersiz disk alanı: ~{need_gb:.1f} GB gerekli, {free_gb:.1f} GB boş."
                if is_tr
                else f"Insufficient disk space: ~{need_gb:.1f} GB needed, {free_gb:.1f} GB free."
            )
            return False, "", msg

        opener = urllib.request.build_opener(_TrustedRedirectHandler())
        completed_bytes = 0
        speed_window_start = time.monotonic()
        speed_window_bytes = 0
        cur_speed_mbps = 0.0
        runtime_zip_path: pathlib.Path | None = None

        for idx, item in enumerate(items, start=1):
            if cancel_event is not None and cancel_event.is_set():
                return False, "", ("Kurulum iptal edildi (kaldığı yerden devam edilebilir)." if is_tr else "Installation cancelled (resumable).")

            item.dest_path.parent.mkdir(parents=True, exist_ok=True)
            item_est = max(1, item.expected_bytes)

            # Skip already-downloaded & hash-verified files
            if item.dest_path.is_file() and (
                item.expected_bytes <= 0 or item.dest_path.stat().st_size == item.expected_bytes
            ):
                if item.expected_sha256:
                    _emit(
                        completed_bytes,
                        total_bytes,
                        idx,
                        total_files,
                        item.label,
                        f"Mevcut dosya doğrulanıyor: {item.label}" if is_tr else f"Verifying existing file: {item.label}",
                        0.0,
                    )
                    if _sha256_file(item.dest_path, cancel_event) == item.expected_sha256:
                        completed_bytes += item_est
                        if item.is_runtime_zip:
                            runtime_zip_path = item.dest_path
                        continue
                else:
                    completed_bytes += item_est
                    if item.is_runtime_zip:
                        runtime_zip_path = item.dest_path
                    continue

            part_path = item.dest_path.with_suffix(item.dest_path.suffix + ".part")
            last_exc: Exception | None = None
            downloaded_ok = False

            for attempt in range(3):
                if cancel_event is not None and cancel_event.is_set():
                    return False, "", ("Kurulum iptal edildi (kaldığı yerden devam edilebilir)." if is_tr else "Installation cancelled (resumable).")
                try:
                    offset = part_path.stat().st_size if part_path.is_file() else 0
                    if item.expected_bytes > 0 and offset > item.expected_bytes:
                        part_path.unlink(missing_ok=True)
                        offset = 0
                    headers = {"User-Agent": _ua()}
                    if offset > 0:
                        headers["Range"] = f"bytes={offset}-"
                    req = urllib.request.Request(item.url, headers=headers)
                    with opener.open(req, timeout=60) as resp:
                        status_code = getattr(resp, "status", 200)
                        append_mode = bool(offset > 0 and status_code == 206)
                        if not append_mode:
                            offset = 0
                        cur_file_done = offset
                        with part_path.open("ab" if append_mode else "wb") as fh:
                            last_emit_ts = 0.0
                            while True:
                                if cancel_event is not None and cancel_event.is_set():
                                    return (
                                        False,
                                        "",
                                        (
                                            "Kurulum iptal edildi (kaldığı yerden devam edilebilir)."
                                            if is_tr
                                            else "Installation cancelled (resumable)."
                                        ),
                                    )
                                chunk = resp.read(1024 * 1024)
                                if not chunk:
                                    break
                                fh.write(chunk)
                                clen = len(chunk)
                                cur_file_done += clen
                                speed_window_bytes += clen
                                now = time.monotonic()
                                elapsed = now - speed_window_start
                                if elapsed >= 0.4:
                                    cur_speed_mbps = (speed_window_bytes / (1024 * 1024)) / elapsed
                                    speed_window_start = now
                                    speed_window_bytes = 0
                                if now - last_emit_ts >= 0.15:
                                    last_emit_ts = now
                                    _emit(
                                        min(total_bytes, completed_bytes + cur_file_done),
                                        total_bytes,
                                        idx,
                                        total_files,
                                        item.label,
                                        f"İndiriliyor: {item.label}" if is_tr else f"Downloading: {item.label}",
                                        cur_speed_mbps,
                                    )

                    if item.expected_bytes > 0 and part_path.stat().st_size != item.expected_bytes:
                        raise RuntimeError(
                            f"Size mismatch for {item.label}: got {part_path.stat().st_size}, expected {item.expected_bytes}"
                        )
                    if item.expected_sha256:
                        _emit(
                            min(total_bytes, completed_bytes + item_est),
                            total_bytes,
                            idx,
                            total_files,
                            item.label,
                            f"SHA-256 doğrulanıyor: {item.label}" if is_tr else f"Verifying SHA-256: {item.label}",
                            0.0,
                        )
                        actual_sha = _sha256_file(part_path, cancel_event)
                        if actual_sha != item.expected_sha256:
                            part_path.unlink(missing_ok=True)
                            raise RuntimeError(f"SHA-256 mismatch for {item.label}")

                    part_path.replace(item.dest_path)
                    completed_bytes += item_est
                    if item.is_runtime_zip:
                        runtime_zip_path = item.dest_path
                    downloaded_ok = True
                    break
                except InterruptedError:
                    return (
                        False,
                        "",
                        (
                            "Kurulum iptal edildi (kaldığı yerden devam edilebilir)."
                            if is_tr
                            else "Installation cancelled (resumable)."
                        ),
                    )
                except Exception as exc:
                    last_exc = exc
                    if attempt < 2:
                        time.sleep(2.0)

            if not downloaded_ok:
                err_txt = str(last_exc or "download error")
                return (
                    False,
                    "",
                    (f"{item.label} indirilemedi: {err_txt}" if is_tr else f"Failed to download {item.label}: {err_txt}"),
                )

        # Extract GPU runtime bundle safely into <dest>/runtime
        if runtime_zip_path is not None and runtime_zip_path.is_file():
            _emit(
                total_bytes,
                total_bytes,
                total_files,
                total_files,
                runtime_zip_path.name,
                "GPU çalışma zamanı çıkarılıyor..." if is_tr else "Extracting GPU runtime...",
                0.0,
            )
            _safe_extract_zip(runtime_zip_path, root / "runtime")
            try:
                runtime_zip_path.unlink(missing_ok=True)
            except OSError:
                pass

        srv_exe = root / "runtime" / "trellis-server.exe"
        if not srv_exe.is_file():
            return (
                False,
                "",
                (
                    f"trellis-server.exe bulunamadı: {srv_exe}"
                    if is_tr
                    else f"trellis-server.exe not found after extraction: {srv_exe}"
                ),
            )

        tier = TRELLIS_TIERS_BY_ID[tier_id]
        meta_doc = {
            "tier": tier.id,
            "backend": backend_id,
            "version": rel_tag,
            "default_res": tier.default_res,
            "models_dir": str(root / "models"),
            "runtime_dir": str(root / "runtime"),
            "installed_at": dt.datetime.now().isoformat(timespec="seconds"),
        }
        (root / TRELLIS_META_FILENAME).write_text(
            json.dumps(meta_doc, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        write_trellis_helper_scripts(root, port=port, default_res=tier.default_res)

        ver_tag = f"v{rel_tag.lstrip('vV')}"
        ok_msg = (
            f"TRELLIS ({tier.id.upper()} · {backend_id.upper()} · {ver_tag}) başarıyla kuruldu."
            if is_tr
            else f"TRELLIS ({tier.id.upper()} · {backend_id.upper()} · {ver_tag}) installed successfully."
        )
        _emit(total_bytes, total_bytes, total_files, total_files, "", ok_msg, 0.0)
        return True, ver_tag, ok_msg
    except InterruptedError:
        return (
            False,
            "",
            ("Kurulum iptal edildi (kaldığı yerden devam edilebilir)." if is_tr else "Installation cancelled (resumable)."),
        )
    except Exception as exc:
        return False, "", (f"TRELLIS kurulum hatası: {exc}" if is_tr else f"TRELLIS installation error: {exc}")
