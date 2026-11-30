"""Build a deterministic offline wheel bundle on its declared target platform.

Run only in a Linux x86_64 CPython 3.13 build environment. Package hashes are
read from requirements-worker.lock; this script creates no hashes or placeholder
wheel contents itself.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import re
import subprocess
import sys
from pathlib import Path

_LOCK_LINE_RE = re.compile(
    r"^([A-Za-z0-9_.-]+)==([^\s]+)\s+--hash=sha256:([0-9a-f]{64})$"
)


def _read_lock(lock_path: Path, parser: argparse.ArgumentParser) -> dict[tuple[str, str], str]:
    expected: dict[tuple[str, str], str] = {}
    for raw_line in lock_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _LOCK_LINE_RE.fullmatch(line)
        if match is None:
            parser.error(f"Malformed hashed lock entry: {line!r}")
        name, version, sha256 = match.groups()
        key = (re.sub(r"[-_.]+", "_", name).lower(), version)
        if key in expected:
            parser.error(f"Duplicate package in worker lock: {name}=={version}")
        expected[key] = sha256
    if not expected:
        parser.error("Worker lock has no hash-pinned packages")
    return expected


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--lock", type=Path, default=Path("scripts/requirements-worker.lock")
    )
    parser.add_argument("--output", type=Path, default=Path("scripts/worker-wheels"))
    args = parser.parse_args()
    if sys.platform != "linux" or platform.machine().lower() not in {"x86_64", "amd64"}:
        parser.error(
            "Build must run on Linux x86_64; cross-platform wheels are not fabricated"
        )
    if sys.version_info[:2] != (3, 13):
        parser.error("Build must run under CPython 3.13 to match the Worker lock")
    if not args.lock.is_file():
        parser.error(f"Worker lock does not exist: {args.lock}")
    expected = _read_lock(args.lock, parser)
    args.output.mkdir(parents=True, exist_ok=True)
    command = [
        sys.executable,
        "-m",
        "pip",
        "download",
        "--require-hashes",
        "--no-deps",
        "--only-binary=:all:",
        "--dest",
        str(args.output.resolve()),
        "-r",
        str(args.lock.resolve()),
    ]
    subprocess.run(command, check=True)
    wheels = []
    seen: set[tuple[str, str]] = set()
    for path in sorted(args.output.iterdir(), key=lambda item: item.name.encode("utf-8")):
        if path.name == "wheel-manifest.json":
            continue
        if path.is_symlink() or not path.is_file() or not path.name.endswith(".whl"):
            parser.error(f"Unexpected non-wheel entry in bundle output: {path.name}")
        parts = path.name[:-4].split("-")
        if len(parts) < 5:
            parser.error(f"Invalid wheel filename: {path.name}")
        key = (re.sub(r"[-_.]+", "_", parts[0]).lower(), parts[1])
        if key not in expected:
            parser.error(f"Unexpected wheel not present in lock: {path.name}")
        if key in seen:
            parser.error(f"Duplicate wheel for {key[0]}=={key[1]}")
        data = path.read_bytes()
        actual_sha = hashlib.sha256(data).hexdigest()
        if actual_sha != expected[key]:
            parser.error(f"Wheel hash does not match lock entry: {path.name}")
        seen.add(key)
        wheels.append(
            {
                "filename": path.name,
                "size_bytes": len(data),
                "sha256": actual_sha,
            }
        )
    if not wheels:
        parser.error("pip produced no wheels; refusing to emit an empty manifest")
    missing = sorted(set(expected) - seen)
    if missing:
        parser.error(f"Missing locked wheel(s): {', '.join(f'{name}=={version}' for name, version in missing)}")
    manifest = {
        "schema_version": 1,
        "target": "linux-x86_64-cp313",
        "lock_sha256": hashlib.sha256(args.lock.read_bytes()).hexdigest(),
        "wheels": wheels,
    }
    manifest_path = args.output / "wheel-manifest.json"
    temp_path = manifest_path.with_suffix(".json.tmp")
    temp_path.write_text(
        json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        + "\n",
        encoding="utf-8",
    )
    temp_path.replace(manifest_path)
    print(f"Wrote {manifest_path} with {len(wheels)} wheels")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
