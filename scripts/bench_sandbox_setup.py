#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Phase 0 Isolated Windows Sandbox & 100% Unseen Blind Board Corpus Setup.

Sets up:
1. ``~/.electronics_ai/bench_tools/backplane_kicad/`` — isolated Backplane_KiCad
   10.99.0-bp.13.5 Windows prebuilt zip (never touches stock KiCad 10).
2. ``~/.electronics_ai/bench_tools/kistack/`` — shallow clone of
   BackplaneWorks/kistack pinned for sandboxed Track A2 evaluation.
3. ``~/.electronics_ai/bench_corpus/blind_u1/`` — 6 completely UNSEEN real
   production KiCad 8/9 OSHW boards (zero overlap with corpus.py, Backplane,
   or kistack) for Phase 0 head-to-head discovery.
4. ``~/.electronics_ai/bench_corpus/blind_u2_sealed/`` — 5 completely UNSEEN
   holdout KiCad 8/9 boards, SHA-256 hashed & sealed (never inspected until
   Phase 1B/2 final validation).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "eda-agent" / "src"))

from eda_agent.placer.io.backend import Kicad11IpcBackend, build_isolated_kicad_env  # noqa: E402
from eda_agent.placer.toolchain import kicad, sha256_file  # noqa: E402

BENCH_ROOT = Path.home() / ".electronics_ai" / "bench_tools"
CORPUS_ROOT = Path.home() / ".electronics_ai" / "bench_corpus"

BACKPLANE_KICAD_TAG = "backplane-kicad-v10.99.0-bp.13.5"
BACKPLANE_KICAD_ASSET = "backplane-kicad-windows-x86_64-10.99.0-bp.13.5.zip"
BACKPLANE_KICAD_URL = (
    f"https://github.com/BackplaneWorks/Backplane_KiCad/releases/download/"
    f"{BACKPLANE_KICAD_TAG}/{BACKPLANE_KICAD_ASSET}"
)
KISTACK_REPO = "https://github.com/BackplaneWorks/kistack.git"


@dataclass(frozen=True)
class UnseenBoardSpec:
    board_id: str
    split: str  # "blind_u1" | "blind_u2_sealed"
    domain: str
    repo: str
    pcb_relpath: str
    pro_relpath: str | None = None
    dru_relpath: str | None = None
    sch_relpath: str | None = None


# 100% UNSEEN boards selected from pcbparts-mcp BOARDS.md (KiCad 8/9).
# Verified zero overlap with corpus.py, Backplane routebench, or kistack lab.
UNSEEN_BOARDS: tuple[UnseenBoardSpec, ...] = (
    # --- Set U1: 6 UNSEEN boards for Phase 0 Head-to-Head Discovery ---
    UnseenBoardSpec(
        board_id="glasgow_fpga",
        split="blind_u1",
        domain="fpga_usb2_level_shifters",
        repo="GlasgowEmbedded/glasgow",
        pcb_relpath="hardware/boards/glasgow/glasgow.kicad_pcb",
        pro_relpath="hardware/boards/glasgow/glasgow.kicad_pro",
        sch_relpath="hardware/boards/glasgow/glasgow.kicad_sch",
    ),
    UnseenBoardSpec(
        board_id="ch32v305_uac2_dac",
        split="blind_u1",
        domain="mixed_signal_audio_usb",
        repo="a5632645/CH32V305-UAC2",
        pcb_relpath="hardware_v1/HSDAC.kicad_pcb",
        pro_relpath="hardware_v1/HSDAC.kicad_pro",
        sch_relpath="hardware_v1/HSDAC.kicad_sch",
    ),
    UnseenBoardSpec(
        board_id="adum3165_usb_isolator",
        split="blind_u1",
        domain="hv_isolation_hs_usb_dcdc",
        repo="acha666/ADUMx165_USB_Isolator",
        pcb_relpath="ADUMx165_USB_Isolator.kicad_pcb",
        pro_relpath="ADUMx165_USB_Isolator.kicad_pro",
        sch_relpath="ADUMx165_USB_Isolator.kicad_sch",
    ),
    UnseenBoardSpec(
        board_id="antmicro_usbc_pd",
        split="blind_u1",
        domain="power_smps_usbc_pd",
        repo="antmicro/usb-c-power-adapter",
        pcb_relpath="usb-c-power-adapter.kicad_pcb",
        pro_relpath="usb-c-power-adapter.kicad_pro",
        sch_relpath="usb-c-power-adapter.kicad_sch",
    ),
    UnseenBoardSpec(
        board_id="electroniccats_catsniffer",
        split="blind_u1",
        domain="rf_multiband_wireless",
        repo="ElectronicCats/CatSniffer",
        pcb_relpath="hardware/CatSniffer.kicad_pcb",
        pro_relpath="hardware/CatSniffer.kicad_pro",
        sch_relpath="hardware/CatSniffer.kicad_sch",
    ),
    UnseenBoardSpec(
        board_id="cardio_ecg_frontend",
        split="blind_u1",
        domain="precision_analog_afe",
        repo="card-io-ecg/card-io-hw",
        pcb_relpath="frontend/frontend.kicad_pcb",
        pro_relpath="frontend/frontend.kicad_pro",
        sch_relpath="frontend/frontend.kicad_sch",
    ),
    # --- Set U2: 5 UNSEEN SEALED holdout boards (hashed only; opened ONLY after Phase 1B/2!) ---
    UnseenBoardSpec(
        board_id="antmicro_lvds_adapter",
        split="blind_u2_sealed",
        domain="high_speed_mipi_lvds",
        repo="antmicro/cm4-baseboard-lvds-adapter",
        pcb_relpath="cm4-lvds-adapter.kicad_pcb",
        pro_relpath="cm4-lvds-adapter.kicad_pro",
    ),
    UnseenBoardSpec(
        board_id="libresolar_bms_c1",
        split="blind_u2_sealed",
        domain="power_bms_wireless",
        repo="LibreSolar/bms-c1",
        pcb_relpath="kicad/bms-c1.kicad_pcb",
        pro_relpath="kicad/bms-c1.kicad_pro",
    ),
    UnseenBoardSpec(
        board_id="daniestevez_adf4158",
        split="blind_u2_sealed",
        domain="rf_10ghz_controlled_z",
        repo="daniestevez/ADF4158_PCB",
        pcb_relpath="ADF4158_PCB.kicad_pcb",
        pro_relpath="ADF4158_PCB.kicad_pro",
    ),
    UnseenBoardSpec(
        board_id="dangerousprototypes_buspirate6",
        split="blind_u2_sealed",
        domain="dense_mixed_digital",
        repo="DangerousPrototypes/BusPirate5-hardware",
        pcb_relpath="bus_pirate_pcb/6-REV2B/6-REV2b.kicad_pcb",
        pro_relpath="bus_pirate_pcb/6-REV2B/6-REV2b.kicad_pro",
    ),
    UnseenBoardSpec(
        board_id="hugoyhu_sl21a_hub",
        split="blind_u2_sealed",
        domain="usb_hub_edge_connectors",
        repo="Hugoyhu/SL2.1A-Type-C-Hub",
        pcb_relpath="USB 2.0 Hub.kicad_pcb",
        pro_relpath="USB 2.0 Hub.kicad_pro",
    ),
)


def _github_default_branch(repo: str) -> str:
    url = f"https://api.github.com/repos/{repo}"
    req = urllib.request.Request(url, headers={"User-Agent": "electronics-ai-bench"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        return str(data.get("default_branch") or "main")


def _download_file(url: str, dst: Path) -> bool:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "electronics-ai-bench"})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp, open(tmp, "wb") as out:
            shutil.copyfileobj(resp, out, length=1024 * 1024)
        tmp.replace(dst)
        return True
    except Exception as exc:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        print(f"  [warn] download failed {url}: {exc}", flush=True)
        return False


def _find_repo_kicad_files(repo: str, branch: str, hint_pcb: str) -> dict[str, str]:
    """Locate exact .kicad_pcb / .kicad_pro / .kicad_dru paths via GitHub git tree API."""
    url = f"https://api.github.com/repos/{repo}/git/trees/{branch}?recursive=1"
    req = urllib.request.Request(url, headers={"User-Agent": "electronics-ai-bench"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        tree = json.loads(resp.read().decode("utf-8")).get("tree", [])
    paths = [item["path"] for item in tree if item.get("type") == "blob"]
    found: dict[str, str] = {}

    if hint_pcb in paths:
        found["pcb"] = hint_pcb
    else:
        stem = Path(hint_pcb).stem.lower()
        pcbs = [p for p in paths if p.lower().endswith(".kicad_pcb")]
        exact = [p for p in pcbs if Path(p).stem.lower() == stem]
        if exact:
            found["pcb"] = exact[0]
        elif pcbs:
            found["pcb"] = sorted(pcbs, key=len)[0]

    if "pcb" in found:
        pcb_p = Path(found["pcb"])
        parent_str = pcb_p.parent.as_posix()
        stem_base = pcb_p.stem
        for ext, key in ((".kicad_pro", "pro"), (".kicad_dru", "dru"), (".kicad_sch", "sch")):
            cand = f"{parent_str}/{stem_base}{ext}" if parent_str != "." else f"{stem_base}{ext}"
            if cand in paths:
                found[key] = cand
    return found


def fetch_unseen_corpus(*, splits: tuple[str, ...] = ("blind_u1", "blind_u2_sealed")) -> dict[str, list[dict]]:
    results: dict[str, list[dict]] = {s: [] for s in splits}
    for spec in UNSEEN_BOARDS:
        if spec.split not in splits:
            continue
        board_dir = CORPUS_ROOT / spec.split / spec.board_id
        print(f"[corpus] {spec.split}/{spec.board_id} ({spec.repo})...", flush=True)
        try:
            branch = _github_default_branch(spec.repo)
            rel_map = _find_repo_kicad_files(spec.repo, branch, spec.pcb_relpath)
        except Exception as exc:
            print(f"  [error] repo lookup failed for {spec.repo}: {exc}", flush=True)
            results[spec.split].append({"board_id": spec.board_id, "ok": False, "error": str(exc)})
            continue

        if "pcb" not in rel_map:
            print(f"  [error] no .kicad_pcb found in {spec.repo}", flush=True)
            results[spec.split].append({"board_id": spec.board_id, "ok": False, "error": "no .kicad_pcb in repo"})
            continue

        saved: dict[str, str] = {}
        ok = True
        for key, rel in rel_map.items():
            encoded_rel = urllib.request.quote(rel, safe="/")
            raw_url = f"https://raw.githubusercontent.com/{spec.repo}/{branch}/{encoded_rel}"
            dst = board_dir / Path(rel).name
            if dst.is_file() and dst.stat().st_size > 100:
                saved[key] = str(dst)
                continue
            if _download_file(raw_url, dst):
                saved[key] = str(dst)
            elif key == "pcb":
                ok = False

        rec: dict = {
            "board_id": spec.board_id,
            "domain": spec.domain,
            "repo": spec.repo,
            "branch": branch,
            "ok": ok and "pcb" in saved,
            "files": saved,
        }
        if rec["ok"]:
            rec["pcb_sha256"] = sha256_file(saved["pcb"])
            rec["pcb_bytes"] = Path(saved["pcb"]).stat().st_size
        results[spec.split].append(rec)

    for split_name, rows in results.items():
        manifest_path = CORPUS_ROOT / split_name / "manifest.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(
            json.dumps(
                {
                    "split": split_name,
                    "sealed": split_name == "blind_u2_sealed",
                    "note": (
                        "SEALED HOLDOUT: DO NOT INSPECT OR TUNE AGAINST UNTIL PHASE 1B/2 FINAL VALIDATION."
                        if split_name == "blind_u2_sealed"
                        else "100% UNSEEN Phase 0 head-to-head discovery corpus."
                    ),
                    "boards": rows,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        ok_cnt = sum(1 for r in rows if r.get("ok"))
        print(f"[corpus] {split_name}: {ok_cnt}/{len(rows)} boards ready -> {manifest_path}", flush=True)
    return results


def install_kistack() -> Path:
    dst = BENCH_ROOT / "kistack"
    if not (dst / ".git").exists():
        dst.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "clone", "--depth", "1", KISTACK_REPO, str(dst)],
            check=True,
        )
    return dst


def find_backplane_kicad_cli(root: Path) -> Path | None:
    if not root.is_dir():
        return None
    for cand in root.rglob("kicad-cli.exe"):
        return cand
    return None


def install_backplane_kicad(*, download: bool = True) -> Path | None:
    dst = BENCH_ROOT / "backplane_kicad"
    existing = find_backplane_kicad_cli(dst)
    if existing:
        print(f"[sandbox] Backplane_KiCad already present: {existing}", flush=True)
        return existing
    if not download:
        return None
    zip_path = BENCH_ROOT / BACKPLANE_KICAD_ASSET
    # Remove corrupted/truncated zip if smaller than 500 MB
    if zip_path.is_file() and zip_path.stat().st_size < 500 * 1024 * 1024:
        zip_path.unlink(missing_ok=True)
    if not zip_path.is_file():
        zip_path.parent.mkdir(parents=True, exist_ok=True)
        print(f"[sandbox] Downloading {BACKPLANE_KICAD_URL} (~826 MB) via curl...", flush=True)
        curl_exe = shutil.which("curl.exe") or shutil.which("curl")
        if curl_exe:
            tmp_zip = zip_path.with_suffix(".zip.part")
            res = None
            for attempt in range(1, 8):
                res = subprocess.run(
                    [
                        curl_exe, "-fL", "--retry", "10", "--retry-all-errors", "--retry-delay", "5",
                        "-C", "-", "-o", str(tmp_zip), BACKPLANE_KICAD_URL,
                    ],
                    check=False,
                )
                if res.returncode == 0 and tmp_zip.is_file() and tmp_zip.stat().st_size >= 500 * 1024 * 1024:
                    break
                print(f"  [warn] curl attempt {attempt} ended (rc={res.returncode}); resuming...", flush=True)
            if res is None or res.returncode != 0 or not tmp_zip.is_file() or tmp_zip.stat().st_size < 500 * 1024 * 1024:
                print(f"  [warn] curl download failed after retries (rc={getattr(res, 'returncode', -1)})", flush=True)
                return None
            tmp_zip.replace(zip_path)
        elif not _download_file(BACKPLANE_KICAD_URL, zip_path):
            return None
    print(f"[sandbox] Extracting {zip_path} -> {dst}...", flush=True)
    dst.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as zf:
        zf.extractall(dst)
    return find_backplane_kicad_cli(dst)


def verify_windows_isolation() -> dict:
    """Day-1 Gate: verify stock KiCad 10 and isolated 10.99 sandbox do not collide."""
    stock = kicad(allow_11_ipc=False)
    report: dict = {
        "stock_kicad10": {"ok": True, "version": stock.version, "cli": str(stock.cli)},
        "backplane_kicad": {"ok": False},
    }
    bp_cli = find_backplane_kicad_cli(BENCH_ROOT / "backplane_kicad")
    if bp_cli is None:
        report["backplane_kicad"] = {
            "ok": False,
            "reason": "Backplane_KiCad not installed yet; run with --install-backplane-kicad",
        }
        return report

    backend11 = Kicad11IpcBackend(cli_path=bp_cli)
    state_dir = BENCH_ROOT / "sandbox_state"
    probe = backend11.probe_cli(state_dir=state_dir)
    # Also confirm stock KiCad 10 still responds cleanly after sandbox probe
    stock_check = subprocess.run(
        [str(stock.cli), "version"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    report["backplane_kicad"] = probe
    report["stock_after_probe_ok"] = stock_check.returncode == 0 and stock_check.stdout.strip() == stock.version
    report["isolated_env_verified"] = (
        "kicad\\10.0" not in build_isolated_kicad_env(bp_cli.parent.parent, state_dir)["PATH"].lower()
    )
    report["ok"] = bool(probe.get("ok") and report["stock_after_probe_ok"] and report["isolated_env_verified"])
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Setup Phase 0 isolated Windows sandbox and unseen blind corpus.")
    parser.add_argument("--fetch-corpus", action="store_true", help="Download Set U1 and seal Set U2 unseen boards")
    parser.add_argument("--install-kistack", action="store_true", help="Shallow clone BackplaneWorks/kistack to sandbox")
    parser.add_argument("--install-backplane-kicad", action="store_true", help="Download/extract Backplane_KiCad 10.99 zip")
    parser.add_argument("--verify-windows-isolation", action="store_true", help="Run Day-1 Windows isolation smoke test")
    parser.add_argument("--all", action="store_true", help="Run corpus fetch, kistack, Backplane_KiCad, and verification")
    args = parser.parse_args()

    if args.all or args.fetch_corpus:
        fetch_unseen_corpus()
    if args.all or args.install_kistack:
        kpath = install_kistack()
        print(f"[sandbox] kistack ready at {kpath}", flush=True)
    if args.all or args.install_backplane_kicad:
        bp = install_backplane_kicad(download=True)
        print(f"[sandbox] Backplane_KiCad cli: {bp}", flush=True)
    if args.all or args.verify_windows_isolation:
        rep = verify_windows_isolation()
        print(json.dumps(rep, indent=2), flush=True)
        return 0 if rep.get("ok") else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
