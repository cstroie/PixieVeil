"""Owner-only file permissions and identifier-free logging.

Study sidecars carry original PatientIDs, the log used to carry original
StudyInstanceUIDs — both must stay unreadable to other local users.
"""
import logging
import os
import stat

import pytest

from pixieveil.cli import DEFAULT_UMASK, apply_private_umask, tighten_permissions
from pixieveil.redact import uid_ref

from .conftest import write_minimal_dicom


@pytest.fixture
def restore_umask():
    old = os.umask(0o022)
    os.umask(old)
    yield
    os.umask(old)


def test_default_umask_is_owner_only(monkeypatch, restore_umask):
    monkeypatch.delenv("PIXIEVEIL_UMASK", raising=False)
    assert apply_private_umask() == DEFAULT_UMASK == 0o077


def test_umask_override(monkeypatch, restore_umask):
    monkeypatch.setenv("PIXIEVEIL_UMASK", "027")
    assert apply_private_umask() == 0o027


def test_bad_override_falls_back(monkeypatch, restore_umask):
    monkeypatch.setenv("PIXIEVEIL_UMASK", "rwx")
    assert apply_private_umask() == 0o077


def test_tighten_existing_paths(tmp_path):
    d = tmp_path / "dicom"
    d.mkdir()
    d.chmod(0o775)
    f = tmp_path / "pixieveil.log"
    f.write_text("x")
    f.chmod(0o664)
    tighten_permissions([d, f, tmp_path / "missing"], 0o077)
    assert stat.S_IMODE(d.stat().st_mode) == 0o700
    assert stat.S_IMODE(f.stat().st_mode) == 0o600


def test_uid_ref_is_stable_one_way_and_short():
    uid = "1.2.840.113619.2.55.3.1234"
    assert uid_ref(uid) == uid_ref(uid)
    assert uid not in uid_ref(uid)
    assert uid_ref(uid).startswith("uid#") and len(uid_ref(uid)) == 12
    assert uid_ref(None) == uid_ref("") == "uid#-"


def test_processing_an_image_logs_no_original_identifiers(storage_manager, tmp_path, caplog):
    raw = tmp_path / "in.dcm"
    write_minimal_dicom(raw, StudyInstanceUID="1.2.3.4.5.6.7.777",
                        SeriesInstanceUID="1.2.3.4.5.6.7.888",
                        PatientID="PATIENT-ID-424242", PatientName="Doe^Jane")
    with caplog.at_level(logging.DEBUG):
        storage_manager.process_image(raw, "img-1")
    text = caplog.text
    assert "1.2.3.4.5.6.7.777" not in text
    assert "1.2.3.4.5.6.7.888" not in text
    assert "PATIENT-ID-424242" not in text
    assert "Doe" not in text
