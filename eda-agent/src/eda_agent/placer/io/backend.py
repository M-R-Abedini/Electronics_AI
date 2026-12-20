# SPDX-License-Identifier: MIT
"""Dual KiCad backend seam: KiCad 10 SWIG (frozen) + KiCad 11/10.99 Headless IPC.

KiCad 11 (development line 10.99.x, targeted for Q1 2027) removes legacy SWIG
``pcbnew`` bindings and promotes headless ``kicad-cli api-server`` + protobuf
IPC across PCB, schematic, stackup, rules, and export jobs.

Architecture rules:
- ``Kicad10SwigBackend`` wraps the existing ``io/kicad.py`` + ``kicad_pcbnew_helper.py``
  adapter. SWIG helper growth is FROZEN: no new features are added to
  ``kicad_pcbnew_helper.py``.
- ``Kicad11IpcBackend`` targets **standard upstream KiCad 10.99 / 11 IPC**
  (zero fork-only protobuf lock-in) and isolates environment/socket paths so a
  10.99/11 server can run side-by-side with stock KiCad 10 on Windows.
- Placement and routing algorithms operate strictly on the ``Board`` IR and
  ``crates/placer-core``, remaining 100% identical across both backends.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from ..ir import Board
from ..toolchain import KiCad, ToolchainError, is_kicad11_ipc_series, kicad
from . import kicad as kicad_swig

BACKEND_ENV_VAR = "ELECTRONICS_AI_KICAD_BACKEND"
SWIG_FROZEN = True


@runtime_checkable
class KiCadBackend(Protocol):
    """Minimal backend contract separating EDA transport from placement/routing logic."""

    kind: str

    def capabilities(self) -> dict[str, Any]: ...

    def read_board(self, path: Path) -> Board: ...

    def write_board(
        self,
        src: Path,
        board: Board,
        dst: Path,
        *,
        strip_routing: bool = False,
        clean_silkscreen: bool = False,
    ) -> Path: ...

    def export_dsn(
        self,
        board_path: Path,
        plane_zones_json: Path,
        out_board: Path,
        out_dsn: Path,
        out_json: Path,
    ) -> str: ...

    def import_ses(
        self,
        board_path: Path,
        ses_path: Path,
        out_board: Path,
        out_json: Path,
    ) -> str: ...

    def refill_zones(self, board_path: Path, out_board: Path) -> str: ...


class Kicad10SwigBackend:
    """Stable KiCad 10.x backend backed by the frozen SWIG ``kicad_pcbnew_helper.py``."""

    kind: str = "kicad10_swig"

    def __init__(self, install: KiCad | None = None) -> None:
        self._install = install

    @property
    def install(self) -> KiCad:
        return self._install or kicad(allow_11_ipc=False)

    def capabilities(self) -> dict[str, Any]:
        inst = self.install
        return {
            "backend": self.kind,
            "swig_frozen": SWIG_FROZEN,
            "kicad_version": inst.version,
            "verified_patch": inst.verified_patch,
            "headless_pcb_ipc": False,
            "headless_sch_ipc": False,
            "native_dsn_job": False,
            "native_ses_import": False,
            "can_read_board": True,
            "can_write_board": True,
            "can_export_dsn": True,
            "can_import_ses": True,
        }

    def read_board(self, path: Path) -> Board:
        return kicad_swig.read_board(path)

    def write_board(
        self,
        src: Path,
        board: Board,
        dst: Path,
        *,
        strip_routing: bool = False,
        clean_silkscreen: bool = False,
    ) -> Path:
        return kicad_swig.write_board(
            src,
            board,
            dst,
            strip_routing=strip_routing,
            clean_silkscreen=clean_silkscreen,
        )

    def export_dsn(
        self,
        board_path: Path,
        plane_zones_json: Path,
        out_board: Path,
        out_dsn: Path,
        out_json: Path,
    ) -> str:
        return kicad_swig.run_helper(
            "prepare", board_path, plane_zones_json, out_board, out_dsn, out_json
        )

    def import_ses(
        self,
        board_path: Path,
        ses_path: Path,
        out_board: Path,
        out_json: Path,
    ) -> str:
        return kicad_swig.run_helper("finish", board_path, ses_path, out_board, out_json)

    def refill_zones(self, board_path: Path, out_board: Path) -> str:
        return kicad_swig.run_helper("refill", board_path, out_board)


def build_isolated_kicad_env(
    kicad_root: Path,
    sandbox_state_dir: Path,
    *,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Construct a DLL- and config-isolated environment for a side-by-side KiCad 10.99/11 install.

    Strips competing KiCad install directories from ``PATH`` and redirects
    ``APPDATA``/``LOCALAPPDATA``/``KICAD_CONFIG_HOME``/``XDG_CONFIG_HOME`` into
    ``sandbox_state_dir`` so running 10.99/11 cannot collide with stock KiCad 10.
    """
    src_env = dict(os.environ if base_env is None else base_env)
    kicad_bin = str((kicad_root / "bin").resolve())
    sep = os.pathsep
    old_path = src_env.get("PATH", "")
    filtered_path = [
        entry
        for entry in old_path.split(sep)
        if entry and "kicad" not in entry.lower()
    ]
    src_env["PATH"] = sep.join([kicad_bin, *filtered_path])

    for stale_key in list(src_env):
        if stale_key.upper().startswith("KICAD"):
            del src_env[stale_key]

    sandbox_state_dir.mkdir(parents=True, exist_ok=True)
    cfg_dir = sandbox_state_dir / "config"
    cache_dir = sandbox_state_dir / "cache"
    tmp_dir = sandbox_state_dir / "tmp"
    for d in (cfg_dir, cache_dir, tmp_dir):
        d.mkdir(parents=True, exist_ok=True)

    src_env["KICAD_CONFIG_HOME"] = str(cfg_dir)
    src_env["XDG_CONFIG_HOME"] = str(cfg_dir)
    src_env["XDG_CACHE_HOME"] = str(cache_dir)
    src_env["APPDATA"] = str(cfg_dir)
    src_env["LOCALAPPDATA"] = str(cache_dir)
    src_env["TMP"] = str(tmp_dir)
    src_env["TEMP"] = str(tmp_dir)
    return src_env


def make_isolated_socket_uri(prefix: str = "eai-kicad11", *, state_dir: Path | None = None) -> str:
    """Return a unique per-process IPC socket URI that will not collide with stock KiCad."""
    token = f"{prefix}-{os.getpid()}-{uuid.uuid4().hex[:10]}.sock"
    base = (state_dir / "tmp") if state_dir is not None else Path(tempfile.gettempdir())
    return f"ipc://{base / token}"


@dataclass
class HeadlessApiServer:
    """Handle for a running ``kicad-cli api-server`` subprocess."""

    process: subprocess.Popen[str]
    socket_uri: str
    cli: Path
    state_dir: Path

    def stop(self, timeout_s: float = 10.0) -> None:
        if self.process.poll() is not None:
            return
        self.process.terminate()
        try:
            self.process.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=5.0)


class Kicad11IpcBackend:
    """Upstream KiCad 10.99 / 11 headless IPC backend (zero fork-only lock-in).

    Phase 0 provides version/capability probing and Windows-isolated
    ``kicad-cli api-server`` lifecycle management. Full PCB read/write +
    ``RunBoardJobExportSpecctraDsn`` + Python ``ses_ipc_import`` completes in Phase 2.
    """

    kind: str = "kicad11_ipc"

    def __init__(self, cli_path: str | Path | None = None) -> None:
        self._cli_override = Path(cli_path).resolve() if cli_path else None
        self._cached_probe: dict[str, Any] | None = None

    def _resolve_cli(self) -> tuple[Path, Path]:
        if self._cli_override is not None:
            cli = self._cli_override
            if not cli.is_file():
                raise ToolchainError(f"KiCad 11/10.99 kicad-cli not found: {cli}")
            return cli, cli.parent.parent
        inst = kicad(allow_11_ipc=True)
        if not inst.ipc_api_server_capable:
            raise ToolchainError(
                f"Kicad11IpcBackend requires KiCad 10.99+ / 11.x, found {inst.version}"
            )
        return inst.cli, inst.root

    def probe_cli(self, *, state_dir: Path | None = None) -> dict[str, Any]:
        """Probe ``kicad-cli version`` and ``kicad-cli api-server --help`` in an isolated env."""
        cli, root = self._resolve_cli()
        with tempfile.TemporaryDirectory(prefix="eai_k11_probe_") as tmp:
            env = build_isolated_kicad_env(root, state_dir or Path(tmp))
            v_res = subprocess.run(
                [str(cli), "version"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
                check=False,
            )
            version = (v_res.stdout or "").strip()
            h_res = subprocess.run(
                [str(cli), "api-server", "--help"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
                env=env,
                check=False,
            )
            help_text = (h_res.stdout or "") + "\n" + (h_res.stderr or "")
            has_api_server = h_res.returncode == 0 and "api-server" in help_text.lower()
            has_describe = "--describe" in help_text
            info = {
                "ok": v_res.returncode == 0 and is_kicad11_ipc_series(version) and has_api_server,
                "version": version,
                "cli": str(cli),
                "root": str(root),
                "has_api_server": has_api_server,
                "has_describe_flag": has_describe,
                "supports_socket_flag": "--socket" in help_text or "--api-socket" in help_text,
            }
            self._cached_probe = info
            return info

    def start_api_server(
        self,
        *,
        state_dir: Path,
        socket_uri: str | None = None,
        extra_args: list[str] | None = None,
    ) -> HeadlessApiServer:
        """Spawn an isolated ``kicad-cli api-server`` process bound to a unique socket."""
        cli, root = self._resolve_cli()
        env = build_isolated_kicad_env(root, state_dir)
        sock_uri = socket_uri or make_isolated_socket_uri(state_dir=state_dir)
        # kicad-cli api-server --socket expects a filesystem path (it prepends ipc:// itself)
        cli_sock_arg = sock_uri.removeprefix("ipc://")
        if not sock_uri.startswith("ipc://"):
            sock_uri = f"ipc://{sock_uri}"
        cmd = [str(cli), "api-server", "--socket", cli_sock_arg, *(extra_args or [])]
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        return HeadlessApiServer(process=proc, socket_uri=sock_uri, cli=cli, state_dir=state_dir)

    def capabilities(self) -> dict[str, Any]:
        from . import kicad11_ipc

        probe = self._cached_probe or self.probe_cli()
        has_srv = bool(probe.get("has_api_server"))
        has_ipc_py = kicad11_ipc.find_ipc_python() is not None
        has_desc = kicad11_ipc.find_api_desc(Path(probe["root"])) is not None if probe.get("root") else False
        ready = has_srv and has_ipc_py and has_desc
        return {
            "backend": self.kind,
            "swig_frozen": SWIG_FROZEN,
            "kicad_version": probe.get("version"),
            "headless_pcb_ipc": has_srv,
            "headless_sch_ipc": has_srv,
            "native_dsn_job": ready,
            "native_ses_import": ready,
            "can_read_board": ready,
            "can_write_board": ready,
            "can_export_dsn": ready,
            "can_import_ses": ready,
        }

    def read_board(self, path: Path) -> Board:
        from . import kicad11_ipc

        cli, _root = self._resolve_cli()
        data = kicad11_ipc.run_ipc_op(
            "read_board",
            {"cli_path": str(cli), "board_path": str(Path(path).resolve())},
        )
        return kicad11_ipc.dict_to_board_ir(data)

    def write_board(
        self,
        src: Path,
        board: Board,
        dst: Path,
        *,
        strip_routing: bool = False,
        clean_silkscreen: bool = False,
    ) -> Path:
        from . import kicad11_ipc

        _ = clean_silkscreen  # Reserved for silkscreen cleanup pass
        cli, _root = self._resolve_cli()
        poses = {
            fp.ref: {"x": fp.x, "y": fp.y, "rotation": fp.rotation, "side": fp.side}
            for fp in board.footprints
        }
        out_dst = Path(dst).resolve()
        kicad11_ipc.run_ipc_op(
            "write_board",
            {
                "cli_path": str(cli),
                "board_path": str(Path(src).resolve()),
                "out_board": str(out_dst),
                "poses": poses,
                "strip_routing": strip_routing,
            },
        )
        return out_dst

    def export_dsn(
        self,
        board_path: Path,
        plane_zones_json: Path,
        out_board: Path,
        out_dsn: Path,
        out_json: Path,
    ) -> str:
        import json

        from . import kicad11_ipc

        _ = plane_zones_json
        cli, _root = self._resolve_cli()
        res = kicad11_ipc.run_ipc_op(
            "export_dsn",
            {
                "cli_path": str(cli),
                "board_path": str(Path(board_path).resolve()),
                "out_board": str(Path(out_board).resolve()),
                "out_dsn": str(Path(out_dsn).resolve()),
            },
        )
        Path(out_json).write_text(json.dumps(res, indent=2), encoding="utf-8")
        return json.dumps(res)

    def import_ses(
        self,
        board_path: Path,
        ses_path: Path,
        out_board: Path,
        out_json: Path,
    ) -> str:
        import json

        from . import kicad11_ipc

        cli, _root = self._resolve_cli()
        res = kicad11_ipc.run_ipc_op(
            "import_ses",
            {
                "cli_path": str(cli),
                "board_path": str(Path(board_path).resolve()),
                "ses_path": str(Path(ses_path).resolve()),
                "out_board": str(Path(out_board).resolve()),
                "replace_unlocked": True,
                "refill_zones": True,
            },
        )
        Path(out_json).write_text(json.dumps(res, indent=2), encoding="utf-8")
        return json.dumps(res)

    def refill_zones(self, board_path: Path, out_board: Path) -> str:
        import json

        from . import kicad11_ipc

        cli, _root = self._resolve_cli()
        res = kicad11_ipc.run_ipc_op(
            "refill_zones",
            {
                "cli_path": str(cli),
                "board_path": str(Path(board_path).resolve()),
                "out_board": str(Path(out_board).resolve()),
            },
        )
        return json.dumps(res)


def is_kicad11_ga_version(version: str) -> bool:
    """Return True when ``version`` is KiCad 11.0+ GA (stable major >= 11, excluding 10.99 nightly and RCs)."""
    raw = str(version or "").strip()
    lower = raw.lower()
    if any(tag in lower for tag in ("-rc", "-alpha", "-beta", "-dev")):
        return False
    parts = [p for p in raw.split(".") if p.isdigit()]
    if not parts:
        return False
    return int(parts[0]) >= 11


def backend_switch_readiness(install: KiCad | None = None) -> dict[str, Any]:
    """Report KiCad 11.0 GA default-switch readiness while preserving ``Kicad10SwigBackend``."""
    inst = install or kicad(allow_11_ipc=True)
    ga = is_kicad11_ga_version(inst.version)
    default_kind = "kicad11_ipc" if (ga or inst.ipc_api_server_capable) else "kicad10_swig"
    return {
        "installed_version": inst.version,
        "is_kicad11_ga": ga,
        "ipc_api_server_capable": inst.ipc_api_server_capable,
        "default_backend": default_kind,
        "legacy_swig_preserved": True,
        "swig_frozen": SWIG_FROZEN,
        "env_override": BACKEND_ENV_VAR,
        "supported_modes": ("auto", "kicad11_ipc", "kicad10_swig"),
    }


def select_backend(
    kind: str | None = None,
    *,
    cli_path: str | Path | None = None,
) -> KiCadBackend:
    """Resolve the active KiCad backend (``auto`` | ``kicad10_swig`` | ``kicad11_ipc``).

    On KiCad 11.0+ GA (or an IPC-capable 10.99 server), ``auto`` defaults to
    ``Kicad11IpcBackend`` while keeping ``Kicad10SwigBackend`` available as the legacy path.
    """
    mode = (kind or os.environ.get(BACKEND_ENV_VAR) or "auto").strip().lower()
    if mode == "kicad10_swig":
        return Kicad10SwigBackend()
    if mode == "kicad11_ipc":
        return Kicad11IpcBackend(cli_path=cli_path)
    if mode != "auto":
        raise ValueError(
            f"Unknown KiCad backend {mode!r}; expected 'auto', 'kicad10_swig', or 'kicad11_ipc'"
        )
    if cli_path is not None:
        return Kicad11IpcBackend(cli_path=cli_path)
    inst = kicad(allow_11_ipc=True)
    if is_kicad11_ga_version(inst.version) or inst.ipc_api_server_capable:
        return Kicad11IpcBackend(cli_path=inst.cli)
    return Kicad10SwigBackend(install=inst)
