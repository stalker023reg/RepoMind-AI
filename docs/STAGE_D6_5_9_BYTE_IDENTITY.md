# Stage D6.5.9: Final Manifest Byte-Identity Correction

## 1. Overview & Context

Stage D6.5.9 provides the final byte-identity correction for RepoMind AI's Hacksgiving 2026 application packaging.

In Stage D6.5.8, independent review verified:
- ZIP archive is valid and CRC verification passed (0 errors).
- All 61 internal manifest entries correctly matched the archived project files.
- The external and internal manifest entries were functionally identical.

However, a subtle byte-level discrepancy occurred:
- On Windows, `Path.write_text()` translates newline characters (`\n`) to platform CRLF (`\r\n`, `0x0D 0x0A`).
- Conversely, `zipfile.ZipFile.writestr()` received raw UTF-8 encoded bytes with bare LF (`\n`, `0x0A`).
- Consequently, the external sidecar manifest had CRLF line endings (61 extra bytes) and a different SHA-256 hash compared to the embedded archive manifest inside the ZIP.

Stage D6.5.9 eliminates this discrepancy by generating the manifest as immutable binary bytes once and writing the identical byte sequence to both the ZIP archive and the external file.

---

## 2. Technical Solution: Binary Byte-Identity Enforcement

1. **Single-Source Byte Generation:**
   - Manifest entries are formatted using POSIX newline separators (`\n`) and encoded to raw `bytes` via `.encode("utf-8")`.
2. **Binary Disk Writing (`Path.write_bytes`):**
   - The external sidecar file `D6_5_9_archive_manifest.sha256` is written strictly via `write_bytes(manifest_bytes)`, completely avoiding text-mode newline translation.
3. **Identical ZIP Embedding:**
   - The embedded archive manifest is written into `D6_5_9_audit.zip` using the exact same `manifest_bytes`.
4. **Explicit Byte-Identity Verification Check:**
   - Automated check confirms:
     ```python
     assert external_manifest_path.read_bytes() == zf.read("D6_5_9_archive_manifest.sha256")
     assert sha256(external) == sha256(embedded)
     assert len(external_bytes) == len(embedded_bytes)
     ```

---

## 3. Two-Manifest Architecture

- **Archive Manifest (`D6_5_9_archive_manifest.sha256`):**
  - Stored inside `D6_5_9_audit.zip` at the archive root.
  - Also stored as an external sidecar file in the workspace root.
  - **Byte-for-byte identical** inside and outside the ZIP (same byte size, same SHA-256).
  - Lists all 62 project files (source, tests, documentation, configuration).
  - Does not list itself.
- **Release Manifest (`D6_5_9_release_manifest.sha256`):**
  - Stored in the project workspace root.
  - Contains SHA-256 hashes for:
    1. `D6_5_9_audit.zip`
    2. `D6_5_9_final_report.txt`
    3. `D6_5_9_archive_manifest.sha256`
  - Does not list itself.

---

## 4. Rebuild Pipeline Sequence

1. Freeze the source-file list (62 project files).
2. Generate internal manifest once as binary bytes.
3. Write identical manifest bytes to external sidecar `D6_5_9_archive_manifest.sha256`.
4. Build `D6_5_9_audit.zip` with those exact manifest bytes (fixed ZipInfo timestamps).
5. Verify ZIP CRC (`testzip()`).
6. Extract ZIP to a clean temporary directory.
7. Verify all 62 manifest entries against extracted files.
8. Verify byte-identity between external and embedded manifests.
9. Calculate final ZIP SHA-256 and byte size.
10. Generate `D6_5_9_final_report.txt` using actual embedded manifest size and SHA-256.
11. Generate `D6_5_9_release_manifest.sha256` with final ZIP, report, and manifest hashes.
12. Independently verify all external release manifest entries.

---

## 5. Scope & Invariants

- **Production Source Code:** Completely untouched (`repomind/pipeline/static_executor.py`, `repomind/pipeline/artifact_reconciler.py`, `repomind/memory/store.py`, `repomind/pipeline/orchestrator.py`, etc.).
- **Strictly Offline:** Zero live network requests; zero live Sprites; zero Worker code execution.
- **No Git Commits:** Repository history preserved without commits.
- **Stage D6.6:** NOT started.
