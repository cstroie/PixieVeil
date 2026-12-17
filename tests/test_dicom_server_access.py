"""DICOM SCP access control over real loopback associations.

DicomServer.start() now binds the configured ``dicom_server.ip`` (here
127.0.0.1), so these drive the real server: calling-AE allow-list, peer
address allow-list, and DICOM TLS with a throwaway self-signed certificate.
"""
import asyncio
import shutil
import socket
import ssl
import subprocess
import time

import pytest
from pynetdicom import AE
from pynetdicom.sop_class import Verification

from pixieveil.config import Settings
from pixieveil.dicom_server.server import DicomServer
from pixieveil.storage.storage_manager import StorageManager

from .conftest import make_settings


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _run_server(tmp_path, **cfg):
    """Start a real DicomServer in its own loop thread; return (port, stop)."""
    port = _free_port()
    sm = StorageManager(make_settings(tmp_path))
    server = DicomServer(Settings(dicom_server={"ae_title": "PIXIEVEIL", "ip": "127.0.0.1",
                                                "port": port, **cfg}), sm)
    loop = asyncio.new_event_loop()
    loop.run_until_complete(server.start())
    for _ in range(100):                       # wait for the listener
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                break
        time.sleep(0.05)

    def stop():
        loop.run_until_complete(server.stop())
        loop.close()
    return port, server, stop


def _echo(port, calling="MODALITY", tls_args=None):
    ae = AE(ae_title=calling)
    ae.add_requested_context(Verification)
    ae.acse_timeout = ae.network_timeout = 5
    assoc = ae.associate("127.0.0.1", port, ae_title="PIXIEVEIL", tls_args=tls_args)
    ok = assoc.is_established
    if ok:
        status = assoc.send_c_echo()
        ok = bool(status) and status.Status == 0x0000
        assoc.release()
    return ok, assoc.is_rejected


class TestConfig:
    def test_all_interfaces_spelled_either_way(self, tmp_path):
        sm = StorageManager(make_settings(tmp_path))
        assert DicomServer(Settings(dicom_server={"ip": "0.0.0.0"}), sm).ae_ip == ""
        assert DicomServer(Settings(dicom_server={}), sm).ae_ip == ""
        assert DicomServer(Settings(dicom_server={"ip": "10.1.2.3"}), sm).ae_ip == "10.1.2.3"

    def test_peer_allowed(self, tmp_path):
        sm = StorageManager(make_settings(tmp_path))
        s = DicomServer(Settings(dicom_server={"allowed_peers": ["10.0.0.0/8", "192.168.1.7"]}), sm)
        assert s.peer_allowed("10.20.30.40")
        assert s.peer_allowed("192.168.1.7")
        assert not s.peer_allowed("192.168.1.8")
        assert not s.peer_allowed("not-an-ip")
        assert DicomServer(Settings(dicom_server={}), sm).peer_allowed("8.8.8.8")


class TestLoopback:
    def test_binds_only_the_configured_address(self, tmp_path):
        port, server, stop = _run_server(tmp_path)
        try:
            assert server.ae_ip == "127.0.0.1"
            assert _echo(port)[0]
        finally:
            stop()

    def test_calling_ae_allow_list(self, tmp_path):
        port, _, stop = _run_server(tmp_path, allowed_calling_aets=["MODALITY"])
        try:
            assert _echo(port, "MODALITY")[0] is True
            ok, rejected = _echo(port, "INTRUDER")
            assert ok is False and rejected is True
        finally:
            stop()

    def test_peer_allow_list_rejects_other_addresses(self, tmp_path):
        port, _, stop = _run_server(tmp_path, allowed_peers=["10.0.0.0/8"])
        try:
            ok, _ = _echo(port)
            assert ok is False      # refused before negotiation (reject/abort)
        finally:
            stop()

    def test_peer_allow_list_accepts_listed_address(self, tmp_path):
        port, _, stop = _run_server(tmp_path, allowed_peers=["127.0.0.0/8"])
        try:
            assert _echo(port)[0] is True
        finally:
            stop()

    @pytest.mark.skipif(not shutil.which("openssl"), reason="openssl not installed")
    def test_tls(self, tmp_path):
        cert, key = tmp_path / "c.pem", tmp_path / "k.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                        "-keyout", str(key), "-out", str(cert), "-days", "1",
                        "-subj", "/CN=localhost"], check=True, capture_output=True)
        port, server, stop = _run_server(tmp_path, tls={"cert_file": str(cert),
                                                        "key_file": str(key)})
        try:
            ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=str(cert))
            ctx.check_hostname = False
            assert _echo(port, tls_args=(ctx, None))[0] is True
            # a plain-TCP client gets nowhere
            assert _echo(port)[0] is False
        finally:
            stop()
