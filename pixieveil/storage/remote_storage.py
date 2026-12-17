"""
Remote Storage Module

This module provides functionality for uploading DICOM study archives to remote storage services.
It supports configurable remote storage endpoints with authentication.

Classes:
    RemoteStorage: Handles remote storage operations for DICOM study archives
"""

import logging
import asyncio

import aiohttp
from pathlib import Path
from typing import Optional

from pixieveil.config import Settings

from pixieveil.net import insecure_url_reason

logger = logging.getLogger(__name__)


class RemoteStorage:
    """
    Handles remote storage operations for DICOM study archives.

    This class provides functionality to upload DICOM study ZIP archives to
    a remote storage service. It supports configurable endpoints and
    authentication mechanisms.

    Attributes:
        settings (Settings): Application configuration settings
        base_url (str): Base URL for the remote storage service
        auth_token (str): Authentication token for remote storage access
        enabled (bool): True when a base_url is configured
    """

    def __init__(self, settings: Settings):
        """
        Initialize the RemoteStorage with application settings.

        Args:
            settings: Application configuration settings containing remote storage
                      configuration including base URL and authentication token
        """
        self.settings = settings
        http_cfg = settings.storage.get("remote_storage", {}).get("http", {})
        self.base_url = (http_cfg.get("base_url") or "").rstrip("/") or None
        self.auth_token = http_cfg.get("auth_token")
        # Mirrors DicomStorage.enabled so callers can check configuration up
        # front instead of relying on upload_file's tri-state None return.
        self.enabled: bool = bool(self.base_url)
        insecure = insecure_url_reason(self.base_url)
        if insecure:
            logger.error("HTTP export disabled: base_url %s", insecure)
            self.enabled = False

    async def upload_file(self, file_path: Path, remote_path: str) -> Optional[bool]:
        """
        Upload a file to remote storage.

        This method uploads a DICOM study ZIP archive to the configured remote storage service.
        It handles authentication and error reporting for the upload operation.

        Args:
            file_path (Path): Path to the local file to upload
            remote_path (str): Remote path where the file should be stored

        Returns:
            bool: True if upload was successful, False if upload failed,
                  None if remote storage is not configured

        Note:
            If remote storage is not configured (base_url is None), the method
            returns None to indicate that remote storage is disabled.
        """
        try:
            if not self.base_url:
                logger.warning("Remote storage not configured")
                return None

            # Read file content for upload
            if not file_path.exists():
                logger.error(f"File not found for upload: {file_path}")
                return False

            # Off the event loop: export ZIPs run to hundreds of MB.
            file_content = await asyncio.to_thread(file_path.read_bytes)

            async with aiohttp.ClientSession() as session:
                # Use FormData for multipart file upload
                form_data = aiohttp.FormData()
                form_data.add_field(
                    "file",
                    file_content,
                    filename=file_path.name,
                    content_type="application/zip"
                )
                form_data.add_field("remote_path", remote_path)

                async with session.post(
                    f"{self.base_url}/upload",
                    data=form_data,
                    # No token configured → no header (not "Bearer None").
                    headers=({"Authorization": f"Bearer {self.auth_token}"}
                             if self.auth_token else {}),
                ) as response:
                    # Any 2xx: upload endpoints commonly answer 201 Created.
                    if 200 <= response.status < 300:
                        logger.info(f"Successfully uploaded {file_path} to {remote_path}")
                        return True
                    else:
                        logger.error(f"Failed to upload {file_path}: {response.status}")
                        return False

        except FileNotFoundError as e:
            logger.error(f"File not found for upload: {e}")
            return False
        except Exception as e:
            logger.error(f"Error uploading {file_path}: {e}", exc_info=True)
            return False
