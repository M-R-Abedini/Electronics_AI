# SPDX-License-Identifier: MIT
"""Locate and fingerprint the external tools the placer depends on.

Every run report records the exact tool versions and hashes (architecture
4.6), so this module is the single place that knows where KiCad, Java and the
pinned Freerouting jar live.  Nothing here is cached across processes.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from dataclasses import dataclass
from functools import cache
from pathlib import Path

# Freerouting 2.5.0 release jar.  A different build is accepted only after the
# F0a experiment table has been repeated with it (architecture 7.3).
FREEROUTING_VERSION = "2.5.0"
FREEROUTING_SHA256 = "f6f51bb02245e8e717f9359bd260cc9c5c0b1bc0acc8b7cb2cd5b8ffeb5de3c7"
KICAD_VERSION = "10.0.8"

REPO_ROOT = Path(__file__).resolve().parents[4]
RUNTIME_DIR = REPO_ROOT / ".runtime"


class ToolchainError(RuntimeError):
    """A required external tool is missing or is not the pinned build."""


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
def kicad() -> KiCad:
    root = _kicad_root()
    cli = root / "bin" / ("kicad-cli.exe" if os.name == "nt" else "kicad-cli")
    if not cli.is_file():
        cli = root / "bin" / "kicad-cli.exe"
    python = root / "bin" / ("python.exe" if os.name == "nt" else "python3")
    if not python.is_file():
        python = root / "bin" / "python.exe"
    if not python.is_file():
        raise ToolchainError(f"KiCad bundled Python missing: {python}")
    out = subprocess.run([str(cli), "version"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                         timeout=60, check=False)
    version = out.stdout.strip()
    if version != KICAD_VERSION:
        raise ToolchainError(f"KiCad {KICAD_VERSION} required, found {version or 'unknown'}")
    return KiCad(root=root, python=python, cli=cli, version=version)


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


def _java() -> Path:
    for cand in _java_candidates():
        if cand.is_file():
            return cand
    raise ToolchainError(
        "Java not found; install JDK 21+ (or OpenJDK 25 via pixi) or set ELECTRONICS_AI_JAVA"
    )


def _freerouting_jar_candidates() -> list[Path]:
    """Candidate Freerouting JAR locations across env, repo runtime, plugin data, and user caches."""
    jar_name = f"freerouting-{FREEROUTING_VERSION}.jar"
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
            "place freerouting-2.5.0.jar in ~/.electronics_ai/tools/freerouting/ or set ELECTRONICS_AI_FREEROUTING_JAR"
        )
    digest = sha256_file(jar)
    if digest != FREEROUTING_SHA256:
        raise ToolchainError(f"Freerouting jar SHA-256 mismatch at {jar}: {digest}")
    java = _java()
    out = subprocess.run([str(java), "-version"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                         timeout=60, check=False)
    first = (out.stderr or out.stdout).splitlines()[:1]
    return Freerouting(jar=jar, java=java, java_version=first[0] if first else "unknown", sha256=digest)


def readiness_report(*, probe: bool = True) -> dict[str, object]:
    """Read-only diagnostic of all KiCad placer prerequisites (works across Claude Code, Codex, Antigravity)."""
    import importlib.util

    checks: dict[str, dict[str, object]] = {}
    remediation: list[str] = []

    try:
        if probe:
            kc = kicad()
            checks["kicad"] = {"ok": True, "version": kc.version, "root": str(kc.root)}
        else:
            root = _kicad_root()
            checks["kicad"] = {"ok": True, "version": "unprobed", "root": str(root)}
    except ToolchainError as exc:
        checks["kicad"] = {"ok": False, "error": str(exc)}
        remediation.append("Install KiCad 10.0.8 or set ELECTRONICS_AI_KICAD to its install root.")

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
            java = _java()
            checks["freerouting"] = {
                "ok": True,
                "version": FREEROUTING_VERSION,
                "jar": str(jar),
                "java": str(java),
                "java_version": "unprobed",
            }
    except ToolchainError as exc:
        checks["freerouting"] = {"ok": False, "error": str(exc)}
        remediation.append(
            "Place freerouting-2.5.0.jar in ~/.electronics_ai/tools/freerouting/ "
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
        "note": "Only needed for live editing in an open KiCad window; file-based placer__* works without it.",
    }
    if not has_kicad_ipc:
        remediation.append("Optional live KiCad IPC: pip install kicad-python and enable Preferences -> Plugins -> Enable KiCad API.")

    overall = bool(checks["kicad"]["ok"] and checks["freerouting"]["ok"])
    return {
        "overall": "green" if (overall and checks["placer_core"]["ok"]) else ("yellow" if overall else "red"),
        "ready_for_routing": overall,
        "checks": checks,
        "remediation": remediation,
    }
