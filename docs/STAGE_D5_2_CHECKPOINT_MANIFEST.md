# Stage D5.2 — Clean Worker Checkpoint Manifest

**Checkpoint Name:** `repomind-worker-golden-v1`  
**Target Platform:** Sprites Linux (`x86_64`, Python `3.13`, `manylinux2014_x86_64`)  
**Lockfile Source:** `scripts/requirements-worker.lock` (Official PyPI, resolved via `pip install --dry-run --report`)

---

## 1. Pinned Python Dependencies (`--require-hashes --no-deps`)

| Package | Pinned Version | Wheel SHA-256 (`pypi.org`) | Role |
| :--- | :---: | :--- | :--- |
| `ruff` | `0.17.6` | `aa3b08254a732acba246891089a152c47c5733dc36b8ecb76ce8602f8326e5e4` | Stage B `python.ruff` |
| `bandit` | `1.9.4` | `f89ffa663767f5a0585ea075f01020207e966a9c0f2b9ef56a57c7963a3f6f8e` | Stage B `python.bandit` |
| `mypy` | `2.4.1` | `1fb70621535c22fd4b1a0450d37ed1d6c5eb39656a1cebfb189084c12de54ba` | Stage B `python.mypy` |
| `pytest` | `9.2.0` | `07acdcf88ec174f907dc01af70bf52d49b014bbab03faeeade31c96b18c2e588` | Stage B `python.pytest` |
| `ast_serialize` | `0.13.1` | `9f99786e0d62082a5b121b3437f3167562133711df22128de1e9886f57f0b226` | Transitive (`mypy`) |
| `colorama` | `0.4.6` | `4f1d9991f5acc0ca119f9d443620b77f9d6b33703e51011c16baf57afb285fc6` | Transitive (`bandit`) |
| `iniconfig` | `2.3.1` | `9121e2c1fdb355232495be3194c8dfe87ccc2d5dee45947b78e68f499790d7a7` | Transitive (`pytest`) |
| `librt` | `0.17.0` | `e3dad4792d84979f5f1aaa46d22cd062b15f4551bcadc7d2b695d42aac971bf` | Transitive (`mypy`) |
| `markdown-it-py` | `4.3.0` | `7aa1511a46c39138de78d9eba92ce47e63124d8003fc98b3a351909e04239efa` | Transitive (`rich`) |
| `mdurl` | `0.1.2` | `84008a41e51615a49fc9966191ff91509e3c40b939176e643fd50a5c2196b8f8` | Transitive (`markdown-it-py`) |
| `mypy_extensions` | `1.2.0` | `993e7a20aa5671eb41a7132cf555af30062da99729601601b9a8382b11cae768` | Transitive (`mypy`) |
| `packaging` | `26.4` | `81383611a09c1bc0b08b76e0fd5829d7c6824c65b27a6aee339da133f4233ea2` | Transitive (`pytest`) |
| `pathspec` | `1.1.1` | `a00ce642f577bf7f473932318056212bc4f8bfdf53128c78bbd5af0b9b20b189` | Transitive (`mypy`) |
| `pluggy` | `1.7.0` | `7dd7b0d8832ba3cb632c306926ded123429211b83641b35dc5c41ad2d34f9bec` | Transitive (`pytest`) |
| `Pygments` | `2.21.0` | `2363c69b61c4a97c838da3b130dcd6468f4848992b21a82f2a63ec34377137d` | Transitive (`pytest`, `rich`) |
| `PyYAML` | `6.0.4` | `50588147ab2c6a59b5f990a4905db80899a6c2bd197e046a6201f1e67587e794` | Transitive (`bandit`) |
| `rich` | `15.0.0` | `33bd4ef74232fb73fe9279a257718407f169c09b78a87ad3d296f548e27de0bb` | Transitive (`bandit`) |
| `stevedore` | `5.10.0` | `47c48dc09e75933106c1bba0a7690eef3b5acecdb807df6d47cc40b2532fa927` | Transitive (`bandit`) |
| `typing_extensions` | `4.16.0` | `481caa481374e813c1b176ada14e97f1f67a4539ce9cfeb3f350d78d6370c2e8` | Transitive (`mypy`) |

---

## 2. Clean-State & Secret-Absence Assertions (Verified Before Checkpoint)

- [ ] `/workspace` file count == `0`
- [ ] Zero `cs2-instant-alert` files or repository dependencies
- [ ] Zero `/tmp/requirements-worker.lock`, `/tmp/*`, `~/.cache/pip`, `~/.cache/uv`, shell history
- [ ] Zero secrets in `env` (`TOKEN|KEY|SECRET|PASS|CREDENTIAL|AUTH`) or `~/.sprites`, `~/.fly`, `~/.ssh`, `.env*`
- [ ] `deny-all` (`{"domain": "*", "action": "deny"}`) verified via `get_network_policy()` **before** `create_checkpoint`
- [ ] Offline `--version` and binary `sha256sum` recorded under active `deny-all`
