"""
PixieVeil Application Entry Point
=================================

This module is the executable entry point for the **PixieVeil** DICOM
processing service. It is responsible for:

* Loading the application configuration via :class:`pixieveil.config.settings.Settings`.
* Initialising structured, rotating‑file logging based on the configuration.
* Instantiating core services – the :class:`~pixieveil.storage.storage_manager.StorageManager`,
  the :class:`~pixieveil.dicom_server.server.DicomServer`, and the
  :class:`~pixieveil.dashboard.server.Dashboard`.
* Starting the services concurrently and handling graceful shutdown on
  cancellation, keyboard interrupt, or unexpected errors.
"""

import argparse
import asyncio
import logging
import os
import signal
import sys
from pathlib import Path
from logging.handlers import RotatingFileHandler
from typing import List
from pixieveil.config import Settings
from pixieveil.dicom_server.server import DicomServer
from pixieveil.dashboard.server import Dashboard
from pixieveil.storage.storage_manager import StorageManager


# Owner-only by default: everything PixieVeil writes — study sidecars with
# original PatientIDs, the anontrail, logs, raw images in temp_path, export
# ZIPs — is patient data. Override with PIXIEVEIL_UMASK (octal, e.g. 027 to
# let a partner tool in the service's group read data/export).
DEFAULT_UMASK = 0o077


def apply_private_umask() -> int:
    """Set the process umask (PIXIEVEIL_UMASK or 077) and return it."""
    raw = os.environ.get("PIXIEVEIL_UMASK", "").strip()
    try:
        mask = int(raw, 8) if raw else DEFAULT_UMASK
    except ValueError:
        mask = DEFAULT_UMASK
    os.umask(mask)
    return mask


def tighten_permissions(paths: list[Path], umask: int) -> None:
    """Remove group/other bits the umask forbids from existing data
    directories and log files (created before this was enforced). Files
    inside a 0700 directory are unreachable for other users anyway."""
    log = logging.getLogger(__name__)
    for path in paths:
        try:
            if not path.exists():
                continue
            mode = path.stat().st_mode & 0o777
            wanted = mode & ~umask
            if wanted != mode:
                path.chmod(wanted)
                log.info("Tightened permissions on %s (%o -> %o)", path, mode, wanted)
        except OSError as e:
            log.warning("Could not tighten permissions on %s: %s", path, e)


def setup_logging(settings: Settings) -> None:
    """
    Configure the root logger according to the ``logging`` section of the
    :class:`~pixieveil.config.settings.Settings` instance.

    The function creates a rotating file handler (default 5 MiB per file,
    keeping three backups) and a stream handler that writes to ``stderr``.
    Log level, format and the log file path are all driven by the user‑
    supplied configuration, allowing the application to be customised
    without code changes.
    """
    log_cfg = settings.logging
    log_path = Path(log_cfg.get("file", "pixieveil.log"))
    # Ensure the directory for the log file exists to avoid FileNotFoundError
    log_path.parent.mkdir(parents=True, exist_ok=True)

    # Explicit annotation: without it mypy joins the two concrete Handler
    # subclasses in this list literal to `object` instead of their real
    # common base `logging.Handler`, and rejects the basicConfig() call
    # below.
    handlers: List[logging.Handler] = [
        logging.StreamHandler(),
        RotatingFileHandler(
            filename=log_path,
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        ),
    ]

    logging.basicConfig(
        level=log_cfg.get("level", "INFO"),
        format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
        handlers=handlers,
        force=True,
    )


def check_defacing_requirements() -> None:
    """
    Verify all runtime requirements for defacing are satisfied.

    Checks Python version (>= 3.12), PyTorch, and nnUNetv2.
    Calls sys.exit with a descriptive message on the first unmet requirement.
    """
    if sys.version_info < (3, 12):
        sys.exit(
            f"Defacing requires Python >= 3.12 (running {sys.version.split()[0]})"
        )
    log = logging.getLogger(__name__)
    try:
        import torch
        log.info("Torch: %s", torch.__version__)
    except ImportError:
        sys.exit("Defacing requires PyTorch — install it and retry.")
    try:
        import nnunetv2
        version = getattr(nnunetv2, "__version__", None) or getattr(nnunetv2, "VERSION", "unknown")
        log.info("nnUNetv2: %s", version)
    except ImportError:
        sys.exit("Defacing requires nnUNetv2 — install it and retry.")


async def main() -> None:
    """
    Main application entry point.

    This function initializes all application services, starts them,
    and manages their lifecycle. The services started include:
    - DICOM server for receiving DICOM images
    - Dashboard web interface
    - Storage manager for processing and archiving images

    The function runs all services concurrently and handles graceful
    shutdown when interrupted (SIGINT/SIGTERM) or cancelled.
    """
    umask = apply_private_umask()

    # Load settings
    settings = Settings.load()

    # Setup logging with settings
    setup_logging(settings)

    # Get module logger after logging is configured
    logger = logging.getLogger(__name__)
    logger.info("Starting PixieVeil application")

    storage_cfg = settings.storage
    log_file = Path(settings.logging.get("file", "pixieveil.log"))
    data_dirs = [Path(storage_cfg.get("base_path", "./data/dicom")),
                 Path(storage_cfg.get("temp_path", "./data/tmp")),
                 log_file.parent,
                 Path(settings.logging.get("anontrail", "anontrail.jsonl")).parent]
    if storage_cfg.get("export_path"):
        data_dirs.append(Path(storage_cfg["export_path"]))
    else:
        data_dirs.append(Path(storage_cfg.get("base_path", "./data/dicom")).parent / "export")
    log_files = (sorted(log_file.parent.glob(log_file.name + "*"))
                 if log_file.parent.exists() else [])
    tighten_permissions(data_dirs + log_files, umask)

    # Create service instances
    storage_manager = StorageManager(settings)
    dicom_server = DicomServer(settings, storage_manager)
    dashboard = Dashboard(settings, storage_manager)

    # SIGTERM has no default asyncio handling (it kills the process
    # immediately), so route it through the same graceful-shutdown path as
    # Ctrl-C/KeyboardInterrupt.
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)

    try:
        # Start the background study‑completion checker first
        await storage_manager.start()

        # Both start() methods return quickly (they bind ports / launch threads).
        # Await them directly so startup errors surface immediately.
        await dashboard.start()
        await dicom_server.start()

        # Wait indefinitely until stopped (SIGINT/SIGTERM) or cancelled
        await stop_event.wait()
    except (asyncio.CancelledError, KeyboardInterrupt):
        logger.info("Shutdown requested by user / cancellation")
    except OSError:
        logger.error("Cannot start: a required address/port is already in use — exiting")
        sys.exit(1)
    except Exception:
        logger.exception("Unexpected error – shutting down")
    finally:
        logger.info("Stopping services...")
        # Wait for services to stop with timeouts to prevent hanging
        try:
            await asyncio.wait_for(
                asyncio.gather(
                    dicom_server.stop(),
                    dashboard.stop(),
                    return_exceptions=True
                ),
                timeout=10.0
            )
        except asyncio.TimeoutError:
            logger.error("Failed to stop services within 10 second timeout")

        # Stop storage manager with timeout
        try:
            await asyncio.wait_for(storage_manager.stop(), timeout=5.0)
        except asyncio.TimeoutError:
            logger.error("Storage manager did not stop within 5 second timeout")


def run() -> None:
    """Sync entry point for the ``pixieveil`` console script."""
    parser = argparse.ArgumentParser(description="PixieVeil - DICOM anonymization server")
    parser.add_argument(
        "--pidfile",
        metavar="PATH",
        help="Write the process PID to this file on startup and remove it on "
             "clean shutdown; enables the pixieveil control script to find "
             "and signal this process",
    )
    args = parser.parse_args()

    _settings = Settings.load()
    if _settings.defacing.get("enabled", False):
        check_defacing_requirements()

    if args.pidfile:
        with open(args.pidfile, "w") as f:
            f.write(str(os.getpid()))

    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.basicConfig(level=logging.INFO)
        logging.getLogger(__name__).info("Application shutdown by user")
    finally:
        if args.pidfile:
            try:
                os.remove(args.pidfile)
            except FileNotFoundError:
                pass
