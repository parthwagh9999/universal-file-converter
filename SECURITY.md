# Security Policy

## Local-First Security & Privacy Guarantees

Universal File Converter is designed from the ground up as an offline, local-first desktop application:

- **Zero Telemetry & Zero Automatic Network Calls**: User files, filenames, conversion history, and diagnostic metadata never leave your machine automatically.
- **Original File Immutability**: Source files are never modified in place. All conversions execute inside isolated per-job temporary working directories (`security/temp_isolation.py`) and write to explicit output paths.
- **Safe Subprocess Invocation**: External engines (e.g., `ffmpeg`, `7z`, `soffice`, `gs`, `ebook-convert`, `pandoc`) are invoked strictly via argument lists without `shell=True`, with clean environments, explicit timeouts, and hidden console windows on Windows (`security/subprocess_safe.py`).
- **Archive & Path Hardening**: Archive extractors enforce zip-slip path traversal prevention, symlink/junction escape checks, compression-ratio / zip-bomb detection, and extracted byte/depth limits (`security/archive_safe.py`, `security/validation.py`).
- **Untrusted Input Screening**: Dangerous active or serialized payloads (VBA macros, PDF JavaScript/launch actions, SVG `<script>`/XXE entities, Python `pickle`/`marshal` opcodes) are inspected statically without executing untrusted code (`security/dangerous_files.py`). In particular, `pickle` files are inspected via `pickletools` only and `pickle.load()` is never called.

## Supported Versions

Security fixes are applied to the latest release branch and `main` development branch.

| Version | Supported |
| ------- | --------- |
| `0.1.x` / `main` | Yes |

## Reporting a Vulnerability

**Please do not report security vulnerabilities through public GitHub issues.**

If you discover a security issue—such as path traversal, zip-slip bypass, arbitrary code execution via a malformed input file, command injection in an external engine wrapper, or sensitive data leakage in logs—please report it privately:

1. Use **GitHub Private Vulnerability Reporting** ("Report a vulnerability" under the repository's **Security** tab), or
2. Contact the maintainers privately with:
   - Affected file/module and engine (e.g., `adapters/`, `engines/`, `security/`).
   - Minimal non-malicious proof-of-concept or steps to reproduce.
   - Expected vs. actual behavior and potential impact.
   - Environment details (OS, Python version, optional engine versions).

### Response Commitments

- **Acknowledgment**: Within 72 hours of receiving a report.
- **Triage & Assessment**: Within 7 calendar days, including severity classification and affected format/engine scope.
- **Remediation & Advisory**: Coordinated patch release and regression test in `tests/test_security.py` prior to public disclosure.

## Hardening Guidelines for Contributors

All contributions touching file parsing, archives, XML, or external CLI tools must:

1. Validate input/output paths through `security/validation.py`.
2. Execute external binaries exclusively through `security/subprocess_safe.py`.
3. Extract archives exclusively through `security/archive_safe.py`.
4. Parse untrusted XML with `defusedxml` (never `xml.etree.ElementTree` on untrusted documents without hardening).
5. Never invoke `pickle.load`, `yaml.load` (use `yaml.safe_load`), `eval`, `exec`, or `shell=True`.
6. Never log raw file contents or full sensitive local paths in default diagnostics.
