"""GUI & headless CLI entrypoint for the Universal File Converter."""

from __future__ import annotations

import argparse
import getpass
import hashlib
import logging
import multiprocessing
import os
import sys

from app import APP_ID, APP_NAME, APP_VERSION
from app.config import AppConfig
from app.logging_setup import setup_logging
from core.jobs import JobManager
from core.orchestrator import ConversionOrchestrator


def single_instance_server_name() -> str:
    """Return a per-user deterministic local socket name for single-instance GUI locking."""
    try:
        user = getpass.getuser()
    except Exception:
        user = "default"
    digest = hashlib.sha256(user.encode("utf-8", errors="replace")).hexdigest()[:10]
    return f"{APP_ID}-{digest}"


def _single_instance_enabled() -> bool:
    if os.environ.get("UFC_ALLOW_MULTIPLE") == "1":
        return False
    if os.environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
        return False
    return True


def try_activate_existing_instance(server_name: str) -> bool:
    """If another GUI instance is already listening, signal it to raise and return True."""
    try:
        from PySide6.QtNetwork import QLocalSocket
    except ImportError:
        return False

    sock = QLocalSocket()
    sock.connectToServer(server_name)
    if not sock.waitForConnected(200):
        return False
    try:
        sock.write(b"RAISE\n")
        sock.flush()
        sock.waitForBytesWritten(200)
    finally:
        sock.disconnectFromServer()
        sock.close()
    return True


def build_runtime(
    config: AppConfig | None = None,
    console_logs: bool = False,
    verbose: bool = False,
) -> tuple[AppConfig, ConversionOrchestrator, JobManager]:
    """Initialize local-first config, logging, orchestrator, and job pool."""
    cfg = config or AppConfig()
    cfg.ensure_dirs()
    level = logging.DEBUG if verbose else logging.INFO
    setup_logging(cfg.logs_dir, level=level, console=console_logs)

    orchestrator = ConversionOrchestrator(config=cfg, auto_discover=True)
    job_manager = JobManager(orchestrator)

    # Wire watch-folder manager cleanly (only starts if user explicitly enabled it)
    orchestrator.watch_manager.set_submit_callback(
        lambda src, ext, out_dir, opts: job_manager.submit(src, ext, out_dir, opts)
    )
    if orchestrator.preferences.get().watch_folders_enabled and orchestrator.watch_manager.is_enabled:
        orchestrator.watch_manager.start()

    return cfg, orchestrator, job_manager


def _run_headless_info(orchestrator: ConversionOrchestrator) -> int:
    coverage = orchestrator.registry.get_coverage_report(orchestrator.get_engine_statuses())
    print(f"{APP_NAME} v{APP_VERSION} ({APP_ID})")
    print(f"Adapters: {coverage['adapters_count']} ({', '.join(coverage['adapters'])})")
    print(f"Unique canonical formats: {coverage['unique_canonical_formats']}")
    print(f"Unique convertible extensions: {coverage['unique_convertible_extensions']}")
    print(f"Total implemented routes: {coverage['total_implemented_routes']}")
    print(f"Available routes now: {coverage['available_routes_now']}")
    return 0


def _launch_gui(cfg: AppConfig, orchestrator: ConversionOrchestrator, job_manager: JobManager) -> int:
    from PySide6.QtNetwork import QLocalServer
    from PySide6.QtWidgets import QApplication

    qt_app = QApplication.instance() or QApplication(sys.argv)
    qt_app.setApplicationName(APP_NAME)
    qt_app.setApplicationVersion(APP_VERSION)
    qt_app.setOrganizationName("UniversalFileConverter")

    local_server: QLocalServer | None = None
    try:
        from ui.main_window import MainWindow  # type: ignore

        window = MainWindow(orchestrator=orchestrator, job_manager=job_manager, config=cfg)

        if _single_instance_enabled():
            server_name = single_instance_server_name()
            local_server = QLocalServer(qt_app)
            if not local_server.listen(server_name):
                QLocalServer.removeServer(server_name)
                local_server.listen(server_name)

            def _on_new_instance_connection() -> None:
                while local_server is not None and local_server.hasPendingConnections():
                    conn = local_server.nextPendingConnection()
                    if conn is not None:
                        conn.waitForReadyRead(100)
                        conn.close()
                window.showNormal()
                window.raise_()
                window.activateWindow()

            local_server.newConnection.connect(_on_new_instance_connection)

        window.show()
        code = qt_app.exec()
    finally:
        if local_server is not None:
            local_server.close()
        orchestrator.watch_manager.stop()
        job_manager.shutdown(wait=True)
    return int(code)


def main(argv: list[str] | None = None) -> int:
    multiprocessing.freeze_support()

    parser = argparse.ArgumentParser(prog="universal-file-converter", description=APP_NAME)
    parser.add_argument("--verbose", action="store_true", help="Enable verbose debug logging")
    parser.add_argument("--console", action="store_true", help="Mirror logs to stdout/stderr")
    parser.add_argument("--info", action="store_true", help="Print engine & coverage summary and exit")
    args = parser.parse_args(argv)

    if not args.info and _single_instance_enabled():
        from PySide6.QtWidgets import QApplication

        _ = QApplication.instance() or QApplication(sys.argv)
        if try_activate_existing_instance(single_instance_server_name()):
            return 0

    cfg, orchestrator, job_manager = build_runtime(
        console_logs=args.console or args.info,
        verbose=args.verbose,
    )

    if args.info:
        try:
            return _run_headless_info(orchestrator)
        finally:
            orchestrator.watch_manager.stop()
            job_manager.shutdown(wait=True)

    return _launch_gui(cfg, orchestrator, job_manager)


if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())
