"""
DICOM Server Module

This module provides the DICOM server functionality for receiving and
processing DICOM images from medical imaging devices.

Classes:
    DicomServer: Main DICOM server class handling C-ECHO and C-STORE operations
"""

import asyncio
import ipaddress
import logging
import socket
import ssl

import pynetdicom
from pynetdicom import AE, evt
# pynetdicom.sop_class builds these names at import time via
# globals()[name] = sop_class (see _generate_sop_classes in its source) —
# real attributes at runtime (confirmed), but invisible to mypy's static
# analysis since there's no way for it to see through that metaprogramming.
from pynetdicom.sop_class import (  # type: ignore[attr-defined]
    Verification,
    CTImageStorage,
    MRImageStorage,
    SecondaryCaptureImageStorage,
    XRayRadiationDoseSRStorage
)

from pixieveil.config.settings import Settings
from pixieveil.storage.storage_manager import StorageManager
from pixieveil.dicom_server.handlers import CStoreSCPHandler

logger = logging.getLogger(__name__)

# Storage SOP classes accepted at association negotiation; anything else is
# refused up front. Also listed on the dashboard's /about page.
# RDSR (Radiation Dose Structured Report) — without it, a scanner's dose
# report is refused at negotiation and never transferred, regardless of
# series numbering; see integrations/rhythm/DATA_REQUIREMENTS.md.
SUPPORTED_STORAGE_SOP_CLASSES = (
    CTImageStorage,
    MRImageStorage,
    SecondaryCaptureImageStorage,
    XRayRadiationDoseSRStorage,
)


class DicomServer:
    """
    DICOM server for receiving and processing DICOM images.

    This class implements a DICOM server that can receive medical imaging
    data from DICOM-compliant devices. It supports:
    - C-ECHO operations for connection verification
    - C-STORE operations for receiving DICOM images
    - Asynchronous operation to avoid blocking the main event loop
    - Graceful startup and shutdown procedures

    Attributes:
        settings (Settings): Application configuration settings
        storage_manager (StorageManager): Storage manager for image processing
        ae (AE): Association Entity from pynetdicom
        ae_port (int): Port number for the DICOM server
        server_task (asyncio.Task): Background task for the server
        c_store_handler (CStoreSCPHandler): Handler for C-STORE requests
    """

    def __init__(self, settings: Settings, storage_manager: StorageManager):
        """
        Initialize the DicomServer with application settings and storage manager.

        Args:
            settings: Application configuration settings containing DICOM server
                      configuration (port, AE title, etc.)
            storage_manager: Storage manager instance for handling received images
        """
        self.settings = settings
        self.storage_manager = storage_manager
        self.ae = None
        cfg = settings.dicom_server
        self.ae_port = cfg.get("port", 11112)
        # "" / "0.0.0.0" = every interface (the old, unconditional behaviour)
        ip = str(cfg.get("ip", "") or "")
        self.ae_ip = "" if ip == "0.0.0.0" else ip
        # Access control: only these calling AE titles / peer addresses may
        # associate. Empty = anyone on the network (warned at start).
        self.allowed_calling_aets: list[str] = [
            str(a).strip() for a in (cfg.get("allowed_calling_aets") or []) if str(a).strip()]
        self.allowed_peers = [ipaddress.ip_network(str(n), strict=False)
                              for n in (cfg.get("allowed_peers") or [])]
        self.require_called_aet = bool(cfg.get("require_called_aet", False))
        self.tls: dict = cfg.get("tls") or {}
        self.server_task = None
        self.c_store_handler = CStoreSCPHandler(settings, storage_manager)

    async def start(self):
        """
        Start the DICOM server.

        This method initializes the DICOM Association Entity, adds supported
        presentation contexts, and starts the server in a background thread
        to avoid blocking the asyncio event loop.

        Raises:
            Exception: If the server fails to start
        """
        logger.debug("Starting DICOM server...")

        # Probe the port before handing off to the executor thread so a bind
        # failure surfaces immediately as an OSError in this coroutine.
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((self.ae_ip, self.ae_port))
        except OSError as e:
            probe.close()
            logger.error(f"DICOM server cannot bind to port {self.ae_port} — address already in use: {e}")
            raise
        finally:
            probe.close()

        self.ae = AE(ae_title=self.settings.dicom_server["ae_title"])
        self.ae.port = self.ae_port
        if self.allowed_calling_aets:
            self.ae.require_calling_aet = self.allowed_calling_aets
        self.ae.require_called_aet = self.require_called_aet
        if not self.allowed_calling_aets and not self.allowed_peers:
            logger.warning(
                "DICOM server accepts associations from any host and AE title — set "
                "dicom_server.allowed_calling_aets and/or allowed_peers to restrict it")
        self._ssl_context = self._build_ssl_context()

        # Add supported contexts
        self.ae.add_supported_context(Verification)
        for sop_class in SUPPORTED_STORAGE_SOP_CLASSES:
            self.ae.add_supported_context(sop_class)

        # Register event handlers using proper API
        handlers = [
            (evt.EVT_REQUESTED, self.handle_requested),
            (evt.EVT_C_ECHO, self.handle_echo),
            (evt.EVT_C_STORE, self.handle_c_store)
        ]

        # Start the server in a separate thread to avoid blocking the event loop
        loop = asyncio.get_running_loop()
        self.server_task = loop.run_in_executor(
            None,
            self.start_blocking_server,
            handlers  # Pass handlers to server starter
        )

    def start_blocking_server(self, handlers):
        """
        Start the DICOM server (blocking call).

        This method starts the DICOM server in a blocking manner. It should
        be called from a thread executor to avoid blocking the main event loop.

        Args:
            handlers: List of event handlers for DICOM operations

        Raises:
            Exception: If the server fails to start
        """
        try:
            logger.info("DICOM server running on %s:%d%s", self.ae_ip or "*", self.ae_port,
                        " (TLS)" if self._ssl_context else "")
            self.ae.start_server((self.ae_ip, self.ae_port), evt_handlers=handlers,
                                 ssl_context=self._ssl_context)
            logger.info("DICOM server stopped")
        except Exception as e:
            logger.error(f"Failed to start DICOM server: {e}")
            raise

    def _build_ssl_context(self) -> ssl.SSLContext | None:
        """DICOM TLS (PS3.15 Annex B) when ``dicom_server.tls`` names a
        certificate and key; ``ca_file`` + ``require_client_cert`` add mutual
        authentication of the modality."""
        if not self.tls.get("cert_file"):
            return None
        ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(self.tls["cert_file"], self.tls.get("key_file"))
        if self.tls.get("ca_file"):
            ctx.load_verify_locations(self.tls["ca_file"])
        ctx.verify_mode = (ssl.CERT_REQUIRED if self.tls.get("require_client_cert")
                           else ssl.CERT_NONE)
        return ctx

    def peer_allowed(self, address: str) -> bool:
        if not self.allowed_peers:
            return True
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            return False
        return any(ip in net for net in self.allowed_peers)

    def handle_requested(self, event):
        """EVT_REQUESTED: reject an association from a peer address outside
        ``allowed_peers`` before any negotiation (calling AE titles are
        enforced by pynetdicom through ``require_calling_aet``)."""
        address = event.assoc.requestor.address
        if not self.peer_allowed(address):
            primitive = getattr(event.assoc.requestor, "primitive", None)
            calling = getattr(primitive, "calling_ae_title", "") or ""
            logger.warning("Rejected DICOM association from %s (AE %s): not in allowed_peers",
                           address, str(calling).strip() or "?")
            # rejected-permanent, service-user, no-reason-given
            event.assoc.acse.send_reject(0x01, 0x01, 0x01)

    async def stop(self):
        """
        Stop the DICOM server gracefully.

        This method performs a graceful shutdown of the DICOM server,
        including stopping the background task and shutting down the
        Association Entity.

        The shutdown sequence:
        1. Cancel the server task (which is blocked in start_server)
        2. Call ae.shutdown() from within the server thread to unblock start_server
        3. Wait for task completion with timeout
        4. Clean up resources
        """
        logger.debug("Stopping DICOM server...")
        try:
            if self.server_task and not self.server_task.done():
                # First, request shutdown from within the server thread
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, self.stop_server)

                # Then wait for the task to complete with timeout
                try:
                    await asyncio.wait_for(self.server_task, timeout=5.0)
                except asyncio.TimeoutError:
                    logger.warning("DICOM server task did not complete within 5 second timeout")
                finally:
                    self.server_task = None

            if self.ae:
                self.ae = None
                logger.info("DICOM server stopped")
        except Exception as e:
            logger.error(f"Error stopping DICOM server: {e}")
            raise

    def stop_server(self):
        """
        Stop the DICOM server from within its own thread.

        This method is called from the executor thread to properly
        shut down the pynetdicom Association Entity. It must be called
        from the same thread that started the server to avoid deadlocks.
        """
        if self.ae:
            try:
                self.ae.shutdown()
                logger.debug("DICOM server shutdown from server thread")
            except Exception as e:
                logger.error(f"Error during DICOM server shutdown: {e}")

    def handle_echo(self, event: "pynetdicom.events.Event") -> int:
        """
        Handle C-ECHO requests.

        This method handles C-ECHO requests, which are used to verify
        that the DICOM server is responsive and available.

        Args:
            event: The C-ECHO event object

        Returns:
            int: DICOM status code (0x0000 for success)
        """
        logger.debug("Received C-ECHO request")
        return 0x0000  # Success

    def handle_c_store(self, event: "pynetdicom.events.Event") -> int:
        """
        Handle C-STORE requests.

        This method handles C-STORE requests, which are used to receive
        DICOM images from medical imaging devices. It delegates the
        actual processing to the CStoreSCPHandler.

        Args:
            event: The C-STORE event object containing the DICOM dataset

        Returns:
            int: DICOM status code (0x0000 for success, 0x0106 for out of resources)
        """
        logger.debug("Received C-STORE request")
        try:
            # Use the C-STORE handler to process the request
            return self.c_store_handler.handle_c_store(
                event.assoc,
                event.context,
                {"dataset": event.dataset, "file_meta": event.file_meta}
            )
        except Exception as e:
            logger.error(f"Error handling C-STORE request: {e}")
            return 0x0106  # Out of resources
