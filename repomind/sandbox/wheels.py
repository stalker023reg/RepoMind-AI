"""SHA-256 wheel verification and offline worker installation for Path A (Stage D5.3)."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from repomind.sandbox.client import SpritesClientProtocol
from repomind.sandbox.models import WORKER_TOOLS_VENV, WORKER_WHEELS_DIR

_LOCK_LINE_RE = re.compile(
    r"^([A-Za-z0-9_.-]+)==([^\s]+)\s+--hash=sha256:([0-9a-f]{64})$"
)

DEFAULT_MAX_WHEEL_BUNDLE_BYTES = 100 * 1024 * 1024  # 100 MB hard ceiling


class WheelVerificationError(ValueError):
    """Raised when wheel files fail lockfile completeness, size, or SHA-256 checks."""


@dataclass(frozen=True)
class WheelLockEntry:
    """Single pinned package entry from requirements-worker.lock."""

    name: str
    version: str
    sha256: str

    @property
    def normalized_name(self) -> str:
        return self.name.lower().replace("-", "_").replace(".", "_")


@dataclass(frozen=True)
class VerifiedWheelFile:
    """Verified wheel binary ready for offline Control-Plane upload."""

    filename: str
    package_name: str
    version: str
    sha256: str
    data: bytes


@dataclass(frozen=True)
class WheelBundle:
    """Complete set of SHA-256-verified wheels + lockfile content."""

    lock_entries: tuple[WheelLockEntry, ...]
    lockfile_bytes: bytes
    wheels: tuple[VerifiedWheelFile, ...]
    total_bytes: int


def parse_lockfile(lock_path: Path) -> list[WheelLockEntry]:
    """Parse pinned ==version and --hash=sha256:... entries from a lockfile."""
    if not lock_path.is_file():
        raise WheelVerificationError(f"Lockfile not found: {lock_path}")
    entries: list[WheelLockEntry] = []
    for raw_line in lock_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _LOCK_LINE_RE.match(line)
        if not match:
            raise WheelVerificationError(f"Malformed lockfile entry (expected ==ver --hash=sha256:...): {line!r}")
        entries.append(
            WheelLockEntry(
                name=match.group(1),
                version=match.group(2),
                sha256=match.group(3),
            )
        )
    if not entries:
        raise WheelVerificationError(f"Lockfile contains zero pinned packages: {lock_path}")
    return entries


def _wheel_pkg_and_version(filename: str) -> tuple[str, str]:
    if not filename.endswith(".whl"):
        raise WheelVerificationError(f"Non-wheel file in wheel directory: {filename!r}")
    parts = filename[:-4].split("-")
    if len(parts) < 5:
        raise WheelVerificationError(f"Invalid wheel filename format: {filename!r}")
    return parts[0].lower().replace("-", "_").replace(".", "_"), parts[1]


class WheelBundleManager:
    """Verifies local PyPI wheels against SHA-256 lockfile and uploads them offline."""

    def __init__(self, max_total_bytes: int = DEFAULT_MAX_WHEEL_BUNDLE_BYTES) -> None:
        self.max_total_bytes = max_total_bytes

    def verify_local_wheels(self, *, wheel_dir: Path, lock_path: Path) -> WheelBundle:
        """Verify every wheel in wheel_dir matches lock_path SHA-256 with no extras or gaps."""
        entries = parse_lockfile(lock_path)
        expected_by_key = {(e.normalized_name, e.version): e for e in entries}
        if not wheel_dir.is_dir():
            raise WheelVerificationError(f"Wheel directory not found: {wheel_dir}")

        verified_wheels: list[VerifiedWheelFile] = []
        seen_keys: set[tuple[str, str]] = set()
        total_bytes = 0

        for path in sorted(wheel_dir.iterdir()):
            if not path.is_file():
                continue
            if path.name == "wheel-manifest.json":
                # This single metadata file is validated by the D6 composition layer.
                # Every other non-wheel file remains a hard error.
                continue
            pkg_norm, ver = _wheel_pkg_and_version(path.name)
            key = (pkg_norm, ver)
            if key not in expected_by_key:
                raise WheelVerificationError(f"Untrusted/unexpected wheel not in lockfile: {path.name}")
            if key in seen_keys:
                raise WheelVerificationError(f"Duplicate wheel for {pkg_norm}=={ver}: {path.name}")

            data = path.read_bytes()
            total_bytes += len(data)
            if total_bytes > self.max_total_bytes:
                raise WheelVerificationError(
                    f"Wheel bundle size {total_bytes} exceeds limit {self.max_total_bytes}"
                )

            actual_sha = hashlib.sha256(data).hexdigest()
            expected_entry = expected_by_key[key]
            if actual_sha != expected_entry.sha256:
                raise WheelVerificationError(
                    f"SHA-256 mismatch for {path.name}: expected {expected_entry.sha256}, got {actual_sha}"
                )

            seen_keys.add(key)
            verified_wheels.append(
                VerifiedWheelFile(
                    filename=path.name,
                    package_name=expected_entry.name,
                    version=expected_entry.version,
                    sha256=actual_sha,
                    data=data,
                )
            )

        missing = set(expected_by_key.keys()) - seen_keys
        if missing:
            missing_str = ", ".join(f"{k[0]}=={k[1]}" for k in sorted(missing))
            raise WheelVerificationError(f"Missing required lockfile wheels: {missing_str}")

        return WheelBundle(
            lock_entries=tuple(entries),
            lockfile_bytes=lock_path.read_bytes(),
            wheels=tuple(verified_wheels),
            total_bytes=total_bytes,
        )

    @staticmethod
    def build_offline_install_command(
        *,
        venv_path: str = WORKER_TOOLS_VENV,
        wheel_dir: str = WORKER_WHEELS_DIR,
        lock_path: str = f"{WORKER_WHEELS_DIR}/requirements-worker.lock",
    ) -> list[str]:
        """Return offline pip installation command enforcing --require-hashes --no-index."""
        script = (
            f"python3 -m venv {venv_path} && "
            f"{venv_path}/bin/pip install --require-hashes --no-index "
            f"--find-links {wheel_dir} -r {lock_path}"
        )
        return ["sh", "-c", script]

    @staticmethod
    def build_offline_verify_command(venv_path: str = WORKER_TOOLS_VENV) -> list[str]:
        """Return offline tool version verification command."""
        script = (
            f"{venv_path}/bin/ruff --version && "
            f"{venv_path}/bin/bandit --version && "
            f"{venv_path}/bin/mypy --version && "
            f"{venv_path}/bin/pytest --version"
        )
        return ["sh", "-c", script]

    async def upload_verified_wheels(
        self,
        *,
        client: SpritesClientProtocol,
        sprite_name: str,
        bundle: WheelBundle,
        policy_verified: bool,
        remote_wheel_dir: str = WORKER_WHEELS_DIR,
    ) -> int:
        """Upload SHA-256-verified wheels to Worker ONLY after deny-all policy is verified."""
        if not policy_verified:
            from repomind.sandbox.transfer import TransferSecurityError

            raise TransferSecurityError(
                "Fail-closed: refusing to upload wheels before deny-all policy verification"
            )
        await client.write_file(
            sprite_name,
            f"{remote_wheel_dir}/requirements-worker.lock",
            bundle.lockfile_bytes,
        )
        for wheel in bundle.wheels:
            await client.write_file(
                sprite_name,
                f"{remote_wheel_dir}/{wheel.filename}",
                wheel.data,
            )
        return len(bundle.wheels)
