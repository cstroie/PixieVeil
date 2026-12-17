"""
DICOM Storage Module

Sends anonymized (and optionally defaced) DICOM files to a remote DICOM node
via C-STORE.  All files in a study directory are sent in a single association
for efficiency.  All standard storage SOP classes are negotiated.
Pre-deface backup directories (_pre_deface) are skipped.

Configuration (under storage.remote_storage.dicom in settings.yaml)::

    dicom:
      host: "127.0.0.1"
      port: 4070
      ae_title: "ORTHANC"        # called AE title (remote node)
      calling_ae: "PIXIEVEIL"    # our AE title; defaults to dicom_server.ae_title
"""

import asyncio
import logging
from pathlib import Path
from typing import Callable, Optional

import pydicom
from pynetdicom import AE, StoragePresentationContexts

from pixieveil.config import Settings

# progress(done, total) — called after each file; must be cheap/thread-safe.
ProgressFn = Callable[[int, int], None]

logger = logging.getLogger(__name__)


class DicomStorage:
    """
    Sends a study directory to a remote DICOM node via C-STORE.

    ``send_study`` is a coroutine that offloads the blocking pynetdicom call
    to a thread pool, keeping the asyncio event loop free.
    """

    def __init__(self, settings: Settings):
        cfg = settings.storage.get("remote_storage", {}).get("dicom", {})
        self.host: Optional[str] = cfg.get("host")
        self.port: Optional[int] = cfg.get("port")
        self.ae_title: str = cfg.get("ae_title", "ANY-SCP")
        self.calling_ae: str = cfg.get(
            "calling_ae",
            settings.dicom_server.get("ae_title", "PIXIEVEIL"),
        )
        self.enabled: bool = bool(self.host and self.port)

    async def send_study(self, study_dir: Path,
                         progress: Optional[ProgressFn] = None,
                         exclude: Optional[Callable[[Path], bool]] = None) -> bool:
        """
        Send all DICOM files in *study_dir* to the configured remote node.

        Skips ``*_pre_deface`` sub-directories.  Runs the blocking pynetdicom
        call in a thread pool so the event loop stays free.

        Returns True if every file was sent successfully, False otherwise.
        *progress*, if given, is called as ``progress(done, total)`` after
        each file (from the worker thread). *exclude*, if given, is called
        with each candidate file; True leaves it out (e.g. objects that may
        carry burned-in PHI).
        """
        if not self.enabled:
            return False
        return await asyncio.to_thread(self._send_study_sync, study_dir, progress, exclude)

    def _send_study_sync(self, study_dir: Path,
                         progress: Optional[ProgressFn] = None,
                         exclude: Optional[Callable[[Path], bool]] = None) -> bool:
        """Blocking C-STORE transfer — runs in a thread pool."""
        if self.host is None or self.port is None:
            # send_study() already guards on self.enabled before offloading
            # here, so this only fires on a direct call bypassing that
            # guard — but it also narrows the Optional types below for the
            # type checker, which can't see across the two methods.
            logger.warning("DICOM export is not configured")
            return False

        dcm_files = [
            f for f in sorted(study_dir.rglob("*.dcm"))
            if f.is_file()
            and not any(part.endswith("_pre_deface") for part in f.parts)
            and not (exclude is not None and exclude(f))
        ]
        if not dcm_files:
            logger.warning("No DICOM files to send in %s", study_dir)
            return False

        ae = AE(ae_title=self.calling_ae)
        ae.requested_contexts = StoragePresentationContexts

        logger.info(
            "Connecting to DICOM node %s:%d (AE=%s) to send %d files from %s",
            self.host, self.port, self.ae_title, len(dcm_files), study_dir,
        )

        assoc = ae.associate(self.host, self.port, ae_title=self.ae_title)
        if not assoc.is_established:
            logger.error(
                "Failed to associate with %s:%d (AE=%s)",
                self.host, self.port, self.ae_title,
            )
            return False

        errors = 0
        total = len(dcm_files)
        try:
            for done, dcm_path in enumerate(dcm_files, start=1):
                if progress is not None and done > 1:
                    progress(done - 1, total)
                try:
                    ds = pydicom.dcmread(str(dcm_path))
                except Exception as exc:
                    logger.error("Cannot read %s: %s", dcm_path, exc)
                    errors += 1
                    continue

                try:
                    status = assoc.send_c_store(ds)
                except (ValueError, RuntimeError) as exc:
                    # pynetdicom raises — rather than returning a status —
                    # when the peer accepted no presentation context for this
                    # object (e.g. a PACS that takes CT but refuses the RDSR
                    # / Dose Report SC) or the association dropped. Count it
                    # and keep going so the rest of the study still arrives.
                    logger.error("C-STORE failed for %s: %s", dcm_path.name, exc)
                    errors += 1
                    if not assoc.is_established:
                        logger.error("Association lost — aborting send of %s", study_dir)
                        errors += total - done
                        break
                    continue
                if status and status.Status == 0x0000:
                    logger.debug("C-STORE OK: %s", dcm_path.name)
                elif status is None:
                    # %04X below can't format a string — a bare "no
                    # response" fallback here used to raise inside the
                    # logging call itself, masking the real error.
                    logger.error("C-STORE failed for %s: no response", dcm_path.name)
                    errors += 1
                else:
                    logger.error(
                        "C-STORE failed for %s: status=0x%04X", dcm_path.name, status.Status
                    )
                    errors += 1
            if progress is not None:
                progress(total, total)
        finally:
            assoc.release()

        if errors:
            logger.error(
                "DICOM send for %s finished with %d error(s) out of %d files",
                study_dir, errors, len(dcm_files),
            )
            return False

        logger.info(
            "DICOM send complete: %d files sent to %s:%d",
            len(dcm_files), self.host, self.port,
        )
        return True
