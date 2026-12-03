#!/usr/bin/env python3
"""Download Alibaba's open-source SenseVoiceSmall (sherpa-onnx int8 ONNX) for Atlas.

Dependency-free (stdlib only). Fetches the official sherpa-onnx release package
and extracts ``model.int8.onnx`` + ``tokens.txt`` into ``models/sense-voice-small/``
(or ``--dest`` / ``ATLAS_SENSEVOICE_DIR``). Skips files already present and
verifies every downloaded file is non-empty.

Usage:
    python3 scripts/download_sensevoice.py [--dest DIR] [--force]

Sources (tried in order):
  1. GitHub Releases tar.bz2 (official k2-fsa/sherpa-onnx asr-models release)
  2. hf-mirror.com per-file mirror (China-friendly)
  3. huggingface.co per-file direct
"""
from __future__ import annotations

import argparse
import os
import shutil
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

RELEASE_NAME = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"
GITHUB_TARBALL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
    f"{RELEASE_NAME}.tar.bz2"
)
HF_REPO = f"csukuangfj/{RELEASE_NAME}"
FILE_MIRRORS = (
    f"https://hf-mirror.com/{HF_REPO}/resolve/main",
    f"https://huggingface.co/{HF_REPO}/resolve/main",
)
WANTED = ("model.int8.onnx", "tokens.txt")
MIN_BYTES = {"model.int8.onnx": 1_000_000, "tokens.txt": 1_000}


def _default_dest() -> Path:
    env = os.environ.get("ATLAS_SENSEVOICE_DIR", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    return REPO_ROOT / "models" / "sense-voice-small"


def _present(dest: Path) -> bool:
    return all((dest / name).is_file() and (dest / name).stat().st_size >= MIN_BYTES[name]
               for name in WANTED)


def _fetch(url: str, out_path: Path) -> None:
    """Stream a URL to disk with a simple progress line; atomic rename on success."""
    req = urllib.request.Request(url, headers={"User-Agent": "atlas-sensevoice-downloader/1.0"})
    tmp_fd, tmp_name = tempfile.mkstemp(dir=str(out_path.parent), prefix=".dl-", suffix=".part")
    os.close(tmp_fd)
    tmp = Path(tmp_name)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp, open(tmp, "wb") as fh:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            while True:
                chunk = resp.read(1024 * 512)
                if not chunk:
                    break
                fh.write(chunk)
                done += len(chunk)
                if total:
                    pct = done * 100 // total
                    print(f"\r  {out_path.name}: {done / 1e6:.1f}/{total / 1e6:.1f} MB ({pct}%)",
                          end="", flush=True)
                else:
                    print(f"\r  {out_path.name}: {done / 1e6:.1f} MB", end="", flush=True)
        print()
        if tmp.stat().st_size < MIN_BYTES.get(out_path.name, 1):
            raise RuntimeError(f"downloaded file too small: {tmp.stat().st_size} bytes")
        shutil.move(str(tmp), str(out_path))
    finally:
        if tmp.exists():
            tmp.unlink()


def _from_tarball(dest: Path) -> bool:
    """Stream-extract only the two wanted members from the official tar.bz2."""
    print(f"[1/3] GitHub Releases: {GITHUB_TARBALL}")
    req = urllib.request.Request(GITHUB_TARBALL,
                                 headers={"User-Agent": "atlas-sensevoice-downloader/1.0"})
    got: set[str] = set()
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            with tarfile.open(fileobj=resp, mode="r|bz2") as tar:
                for member in tar:
                    name = Path(member.name).name
                    if name not in WANTED or not member.isfile():
                        continue
                    target = dest / name
                    tmp_fd, tmp_name = tempfile.mkstemp(dir=str(dest), prefix=".dl-", suffix=".part")
                    os.close(tmp_fd)
                    try:
                        with tar.extractfile(member) as src, open(tmp_name, "wb") as out:
                            shutil.copyfileobj(src, out, length=1024 * 512)
                        if Path(tmp_name).stat().st_size < MIN_BYTES[name]:
                            raise RuntimeError(f"extracted {name} too small")
                        shutil.move(tmp_name, str(target))
                    finally:
                        if Path(tmp_name).exists():
                            Path(tmp_name).unlink()
                    got.add(name)
                    print(f"  extracted {name} ({target.stat().st_size / 1e6:.1f} MB)")
                    if got == set(WANTED):
                        break
    except Exception as exc:  # noqa: BLE001 - fall through to mirrors
        print(f"  tarball source failed: {type(exc).__name__}: {exc}")
        return False
    return got == set(WANTED)


def _from_mirrors(dest: Path) -> bool:
    for i, base in enumerate(FILE_MIRRORS, start=2):
        print(f"[{i}/3] Per-file mirror: {base}")
        try:
            for name in WANTED:
                target = dest / name
                if target.is_file() and target.stat().st_size >= MIN_BYTES[name]:
                    print(f"  {name}: already present, skip")
                    continue
                _fetch(f"{base}/{name}", target)
            return True
        except Exception as exc:  # noqa: BLE001 - try next mirror
            print(f"  mirror failed: {type(exc).__name__}: {exc}")
    return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dest", default=None, help="target dir (default: ATLAS_SENSEVOICE_DIR or models/sense-voice-small)")
    ap.add_argument("--force", action="store_true", help="re-download even if files exist")
    args = ap.parse_args(argv)

    dest = Path(args.dest).expanduser().resolve() if args.dest else _default_dest()
    dest.mkdir(parents=True, exist_ok=True)
    if not args.force and _present(dest):
        print(f"SenseVoiceSmall already present in {dest} — nothing to do.")
        for name in WANTED:
            print(f"  {name}: {(dest / name).stat().st_size / 1e6:.2f} MB")
        return 0

    ok = _from_tarball(dest) or _from_mirrors(dest)
    if not ok or not _present(dest):
        print("ERROR: could not obtain model.int8.onnx + tokens.txt from any source.", file=sys.stderr)
        return 1
    print(f"SenseVoiceSmall ready in {dest}")
    for name in WANTED:
        print(f"  {name}: {(dest / name).stat().st_size / 1e6:.2f} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())