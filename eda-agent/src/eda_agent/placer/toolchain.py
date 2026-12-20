# SPDX-License-Identifier: MIT
"""Locate and fingerprint the external tools the placer depends on.

Every run report records the exact tool versions and hashes (architecture
4.6), so this module is the single place that knows where KiCad, Java and the
pinned Freerouting jar live.  Nothing here is cached across processes.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from functools import cache
from pathlib import Path

FREEROUTING_VERSION = "2.6.0"
FREEROUTING_SHA256 = "a2929fe37767a71d119f52ac99a1615a9aa2b0538742fa514ddafd72a7785729"
FREEROUTING_JAR = f"freerouting-{FREEROUTING_VERSION}.jar"
JAVA_MIN_MAJOR = 25
KICAD_VERSION = "10.0.9"
KICAD_MIN_VERIFIED = (10, 0, 8)
KICAD_VERIFIED_VERSIONS = frozenset({"10.0.8", "10.0.9"})

REPO_ROOT = Path(__file__).resolve().parents[4]
RUNTIME_DIR = REPO_ROOT / ".runtime"


class ToolchainError(RuntimeError):
    """A required external tool is missing or is not the pinned build."""


def parse_semver(raw: str) -> tuple[int, int, int] | None:
    """Parse leading ``major.minor.patch`` from a KiCad version string."""
    m = re.match(r"^\s*(\d+)\.(\d+)\.(\d+)", str(raw or ""))
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def is_kicad11_ipc_series(version: str) -> bool:
    """True for upstream KiCad 10.99.x (KiCad 11 dev) and KiCad 11+."""
    ver = parse_semver(version)
    if ver is None:
        return False
    return ver[0] >= 11 or (ver[0] == 10 and ver[1] >= 99)


def is_verified_kicad10_patch(version: str) -> bool:
    """True for any stable KiCad 10.x release >= KICAD_MIN_VERIFIED (10.0.8+, excluding 10.99 dev)."""
    ver = parse_semver(version)
    if ver is None or is_kicad11_ipc_series(version):
        return False
    return ver[0] == 10 and ver >= KICAD_MIN_VERIFIED


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


@dataclass(frozen=True)
class KiCad:
    root: Path
    python: Path
    cli: Path
    version: str
    verified_patch: bool = True
    major: int = 10
    ipc_api_server_capable: bool = False


@dataclass(frozen=True)
class Freerouting:
    jar: Path
    java: Path
    java_version: str
    sha256: str
    version: str = FREEROUTING_VERSION


def _safe_which(cmd: str) -> str | None:
    try:
        return shutil.which(cmd)
    except (AttributeError, OSError):
        return None


def _kicad_root() -> Path:
    env = os.environ.get("ELECTRONICS_AI_KICAD")
    candidates = [Path(env)] if env else []
    candidates.append(Path(r"C:\Program Files\KiCad\10.0"))
    for root in candidates:
        if (root / "bin" / "kicad-cli.exe").is_file() or (root / "bin" / "kicad-cli").is_file():
            return root
    cli = _safe_which("kicad-cli")
    if cli:
        return Path(cli).resolve().parents[1]
    raise ToolchainError("KiCad 10 not found; set ELECTRONICS_AI_KICAD to its install folder")


@cache
def kicad(*, allow_11_ipc: bool = False) -> KiCad:
    root = _kicad_root()
    cli = root / "bin" / ("kicad-cli.exe" if os.name == "nt" else "kicad-cli")
    if not cli.is_file():
        cli = root / "bin" / "kicad-cli.exe"
    python = root / "bin" / ("python.exe" if os.name == "nt" else "python3")
    if not python.is_file():
        python = root / "bin" / "python.exe"
    out = subprocess.run([str(cli), "version"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                         timeout=60, check=False)
    version = out.stdout.strip()
    ver = parse_semver(version)
    if ver is None:
        raise ToolchainError(f"KiCad 10.x required, found unparseable version {version or 'unknown'}")
    is_11 = is_kicad11_ipc_series(version)
    if is_11 and "-" not in version:
        # KiCad 11 RCs print plain "11.0.0" for `kicad-cli version` and put "-rc1" in `--format about`.
        about = subprocess.run(
            [str(cli), "version", "--format", "about"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        m_about = re.search(r"(?m)^\s*Version:\s*([^\s,]+)", about.stdout or "")
        if m_about and parse_semver(m_about.group(1)) is not None:
            version = m_about.group(1).strip()
    if is_11:
        if not allow_11_ipc:
            raise ToolchainError(
                f"KiCad {version} detected (KiCad 11 / 10.99 series removed SWIG pcbnew); "
                "use KiCad 10.x for the SWIG backend or opt into Kicad11IpcBackend via "
                "ELECTRONICS_AI_KICAD_BACKEND=kicad11_ipc"
            )
        return KiCad(
            root=root,
            python=python if python.is_file() else cli,
            cli=cli,
            version=version,
            verified_patch=False,
            major=ver[0],
            ipc_api_server_capable=True,
        )
    if ver[0] != 10:
        raise ToolchainError(f"KiCad 10.x required (verified: {KICAD_VERSION}), found {version}")
    if not python.is_file():
        raise ToolchainError(f"KiCad bundled Python missing: {python}")
    return KiCad(
        root=root,
        python=python,
        cli=cli,
        version=version,
        verified_patch=is_verified_kicad10_patch(version),
        major=ver[0],
        ipc_api_server_capable=False,
    )


def ngspice_runtime() -> dict[str, object]:
    """Discover KiCad's bundled ngspice shared library (Windows DLL / POSIX SO) or CLI."""
    cli = _safe_which("ngspice")
    dll_path: Path | None = None
    try:
        root = _kicad_root()
        for rel in ("bin/ngspice.dll", "lib/libngspice.so", "lib/libngspice.dylib"):
            cand = root / rel
            if cand.is_file():
                dll_path = cand
                break
    except ToolchainError:
        pass
    return {
        "ok": bool(dll_path or cli),
        "dll": str(dll_path) if dll_path else None,
        "cli": cli,
        "mode": "kicad_dll_subprocess" if dll_path else ("cli" if cli else "missing"),
    }


def _java_candidates() -> list[Path]:
    """Candidate Java executable locations across pixi, JAVA_HOME, user tools, and standard JDKs."""
    exe = "java.exe" if os.name == "nt" else "java"
    out: list[Path] = []
    env = os.environ.get("ELECTRONICS_AI_JAVA")
    if env:
        out.append(Path(env))
    for root_var in ("CONDA_PREFIX", "JAVA_HOME"):
        val = os.environ.get(root_var)
        if val:
            base = Path(val)
            for rel in (f"Library/bin/{exe}", f"Library/lib/jvm/bin/{exe}", f"bin/{exe}"):
                out.append(base / rel)
    found = _safe_which("java")
    if found:
        out.append(Path(found))
    # Shared user-scope tool caches (work identically across Claude Code, Codex, and Antigravity)
    tool_roots = [
        REPO_ROOT / ".pixi" / "envs" / "default",
        Path.home() / ".electronics_ai" / "tools",
    ]
    if os.environ.get("ELECTRONICS_AI_PLUGIN_DATA"):
        tool_roots.append(Path(os.environ["ELECTRONICS_AI_PLUGIN_DATA"]) / "tools")
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        tool_roots.append(Path(local_app) / "Electronics_AI" / "tools")
        tool_roots.append(Path(local_app) / "ElectronicsAI" / "tools")
    for tr in tool_roots:
        for rel in (f"Library/bin/{exe}", f"bin/{exe}"):
            out.append(tr / rel)
        if tr.is_dir():
            for child in sorted(tr.iterdir(), reverse=True):
                if child.is_dir() and any(tok in child.name.lower() for tok in ("jdk", "jre", "java", "temurin", "openjdk")):
                    out.append(child / "bin" / exe)
    if os.name == "nt":
        for vendor_dir in (
            Path(r"C:\Program Files\Eclipse Adoptium"),
            Path(r"C:\Program Files\Java"),
            Path(r"C:\Program Files\Microsoft"),
            Path(r"C:\Program Files\BellSoft"),
            Path(r"C:\Program Files\Zulu"),
        ):
            if vendor_dir.is_dir():
                for child in sorted(vendor_dir.iterdir(), reverse=True):
                    if child.is_dir():
                        out.append(child / "bin" / exe)
    return out


def _java(*, probe: bool = True) -> tuple[Path, str]:
    for cand in dict.fromkeys(_java_candidates()):
        if not cand.is_file():
            continue
        if not probe:
            return cand, "unprobed"
        try:
            result = subprocess.run(
                [str(cand), "-version"], stdin=subprocess.DEVNULL, capture_output=True,
                text=True, timeout=10, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if result.returncode == 0:
            version = re.search(
                r'^(?:openjdk|java) version "(\d+)[^\r\n]*',
                result.stderr + "\n" + result.stdout,
                re.MULTILINE,
            )
            if version and int(version[1]) >= JAVA_MIN_MAJOR:
                return cand, version[0]
    raise ToolchainError(
        f"Java {JAVA_MIN_MAJOR}+ not found; install OpenJDK via pixi or set ELECTRONICS_AI_JAVA"
    )


def _freerouting_jar_candidates() -> list[Path]:
    """Candidate Freerouting JAR locations across env, repo runtime, plugin data, and user caches."""
    jar_name = FREEROUTING_JAR
    out: list[Path] = []
    env = os.environ.get("ELECTRONICS_AI_FREEROUTING_JAR")
    if env:
        out.append(Path(env))
    out.append(RUNTIME_DIR / "tools" / "freerouting" / jar_name)
    if os.environ.get("ELECTRONICS_AI_PLUGIN_DATA"):
        out.append(Path(os.environ["ELECTRONICS_AI_PLUGIN_DATA"]) / "tools" / "freerouting" / jar_name)
    out.append(Path.home() / ".electronics_ai" / "tools" / "freerouting" / jar_name)
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        out.append(Path(local_app) / "Electronics_AI" / "tools" / "freerouting" / jar_name)
        out.append(Path(local_app) / "ElectronicsAI" / "tools" / "freerouting" / jar_name)
    return out


@cache
def freerouting() -> Freerouting:
    jar: Path | None = None
    for cand in _freerouting_jar_candidates():
        if cand.is_file():
            jar = cand
            break
    if jar is None:
        searched = ", ".join(str(c) for c in _freerouting_jar_candidates())
        raise ToolchainError(
            f"Freerouting {FREEROUTING_VERSION} jar missing (searched: {searched}); "
            f"place {FREEROUTING_JAR} in ~/.electronics_ai/tools/freerouting/ or set ELECTRONICS_AI_FREEROUTING_JAR"
        )
    digest = sha256_file(jar)
    if digest != FREEROUTING_SHA256:
        raise ToolchainError(f"Freerouting jar SHA-256 mismatch at {jar}: {digest}")
    java, java_version = _java()
    return Freerouting(jar=jar, java=java, java_version=java_version, sha256=digest)


def readiness_report(*, probe: bool = True) -> dict[str, object]:
    """Read-only diagnostic of all KiCad placer prerequisites (works across Claude Code, Codex, Antigravity)."""
    import importlib.util

    checks: dict[str, dict[str, object]] = {}
    remediation: list[str] = []

    try:
        if probe:
            kc = kicad()
            checks["kicad"] = {
                "ok": True,
                "version": kc.version,
                "verified_patch": kc.verified_patch,
                "ipc_api_server_capable": kc.ipc_api_server_capable,
                "root": str(kc.root),
            }
            if not kc.verified_patch:
                min_ver = ".".join(str(x) for x in KICAD_MIN_VERIFIED)
                remediation.append(
                    f"KiCad patch {kc.version} is older than minimum verified {min_ver}; "
                    "upgrade to KiCad 10.0.8+ or run a one-board DRC + SES smoke check before trusting production results."
                )
        else:
            root = _kicad_root()
            checks["kicad"] = {"ok": True, "version": "unprobed", "root": str(root)}
    except ToolchainError as exc:
        checks["kicad"] = {"ok": False, "error": str(exc)}
        remediation.append("Install KiCad 10.x (>= 10.0.8) or set ELECTRONICS_AI_KICAD to its install root.")

    try:
        if probe:
            fr = freerouting()
            checks["freerouting"] = {
                "ok": True,
                "version": fr.version,
                "jar": str(fr.jar),
                "java": str(fr.java),
                "java_version": fr.java_version,
            }
        else:
            jar = next((c for c in _freerouting_jar_candidates() if c.is_file()), None)
            if jar is None:
                raise ToolchainError(f"Freerouting {FREEROUTING_VERSION} jar missing")
            digest = sha256_file(jar)
            if digest != FREEROUTING_SHA256:
                raise ToolchainError(f"Freerouting jar SHA-256 mismatch at {jar}: {digest}")
            java, java_version = _java(probe=False)
            checks["freerouting"] = {
                "ok": True,
                "version": FREEROUTING_VERSION,
                "jar": str(jar),
                "java": str(java),
                "java_version": java_version,
            }
    except ToolchainError as exc:
        checks["freerouting"] = {"ok": False, "error": str(exc)}
        remediation.append(
            f"Place {FREEROUTING_JAR} in ~/.electronics_ai/tools/freerouting/ "
            "(or set ELECTRONICS_AI_FREEROUTING_JAR and ELECTRONICS_AI_JAVA)."
        )

    try:
        import placer_core  # noqa: F401
        checks["placer_core"] = {"ok": True, "backend": "rust"}
    except (ImportError, OSError):
        checks["placer_core"] = {"ok": False, "backend": "python_fallback"}
        remediation.append("Build Rust acceleration: maturin develop --release -m crates/placer-core/Cargo.toml")

    has_kicad_ipc = importlib.util.find_spec("kipy") is not None
    checks["kicad_ipc_client"] = {
        "ok": has_kicad_ipc,
        "optional": True,
        "note": "Only needed for live editing or KiCad 11 IPC api-server; file-based placer__* works without it.",
    }
    if not has_kicad_ipc:
        remediation.append("Optional live KiCad IPC: pip install kicad-python and enable Preferences -> Plugins -> Enable KiCad API.")

    checks["ngspice"] = {**ngspice_runtime(), "optional": True}

    overall = bool(checks["kicad"]["ok"] and checks["freerouting"]["ok"])
    return {
        "overall": "green" if (overall and checks["placer_core"]["ok"]) else ("yellow" if overall else "red"),
        "ready_for_routing": overall,
        "checks": checks,
        "remediation": remediation,
    }
