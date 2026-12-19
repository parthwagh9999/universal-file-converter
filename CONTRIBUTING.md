# Contributing to Universal File Converter

Thank you for helping improve **Universal File Converter**! We welcome bug reports, format adapters, fidelity improvements, UI enhancements, packaging fixes, documentation, and regression tests.

## Licensing Agreement

By contributing to this repository, you agree that your contributions will be licensed under **GNU Affero General Public License v3.0 or later (`AGPL-3.0-or-later`)** as specified in [LICENSE](LICENSE) and [app/__init__.py](app/__init__.py).

Also review [docs/ENGINE_LICENSING.md](docs/ENGINE_LICENSING.md) before adding any new Python dependency or external engine integration:

- New dependencies **must** use an OSI-approved license compatible with `AGPL-3.0-or-later` and `PySide6` (`LGPL-3.0`).
- **Never** add proprietary, non-redistributable, or `--enable-nonfree` binary dependencies.
- Update `THIRD_PARTY_LICENSES.md` and `SBOM.json` whenever dependencies change.

## Development Setup

1. Clone the repository and create a Python 3.12+ virtual environment:

   ```bash
   python -m venv .venv
   # Windows:
   .venv\Scripts\activate
   # Linux / macOS:
   source .venv/bin/activate
   ```

2. Install dependencies:

   ```bash
   pip install -r requirements.txt
   ```

3. Launch the app locally:
   - Windows: `run_debug.bat` (or `.venv\Scripts\python.exe -m app.main`)
   - Linux: `./run.sh`
   - macOS: `./run.command`

## Architectural & Quality Rules

Please read [docs/ADR-001-architecture.md](docs/ADR-001-architecture.md) and [docs/DEVELOPER_GUIDE.md](docs/DEVELOPER_GUIDE.md) before making architectural changes:

1. **Strict Module Separation**:
   - `ui/` must contain **zero** conversion logic; communicate only through `core/` services.
   - `adapters/` declare `FormatSpec`s and `ConversionRoute`s and delegate heavy work to `engines/`.
   - `core/` remains independent of PySide6 UI widgets.
2. **Honest Fidelity & No Fake Routes**:
   - Every `ConversionRoute` registered by an adapter must have a real, working implementation.
   - Never register aliases as separate distinct extensions.
   - Never silently rasterize vector/document text, silently drop alpha/ICC/EXIF/streams/subtitles, or silently substitute missing fonts without warning/preflight handling.
   - Use `FidelityLevel` (`LOSSLESS`, `HIGH_FIDELITY`, `LOSSY`, `PARTIAL`, `UNSUPPORTED`) accurately.
3. **Security & Privacy Non-Negotiables** (see [SECURITY.md](SECURITY.md)):
   - Original source files are **strictly read-only**; all intermediate work stays in the per-job `work_dir`.
   - Never use `shell=True`—use `security/subprocess_safe.py`.
   - Extract archives only via `security/archive_safe.py` (zip-slip & zip-bomb guards).
   - Validate paths via `security/validation.py`.
   - Parse untrusted XML with `defusedxml`; never call `pickle.load()` or `yaml.load()` (use `yaml.safe_load()`).
   - Zero telemetry or automatic outbound network calls.

## Testing Requirements

Run the full test suite before opening a pull request:

```bash
# Offscreen Qt GUI tests work headlessly on Linux/CI with QT_QPA_PLATFORM=offscreen
pytest -v
```

For new format adapters or bug fixes:

1. Add programmatic, legally redistributable test fixtures (no copyrighted sample files).
2. Verify output files independently (not just exit codes or file existence).
3. Verify original-file SHA-256 immutability.
4. Regenerate format coverage documentation if routes changed (`python tools/generate_coverage_report.py`).

## Pull Request Checklist

- [ ] Code adheres to project formatting and type hints.
- [ ] All `pytest` suites pass (including `tests/test_security.py`, `tests/test_fidelity.py`, and `tests/test_ui.py`).
- [ ] No real-world user files, secrets, or proprietary test fixtures are committed.
- [ ] Documentation, `CHANGELOG.md`, and `THIRD_PARTY_LICENSES.md` / `SBOM.json` (if dependencies changed) are updated.
