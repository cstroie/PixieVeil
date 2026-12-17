"""Shared fixtures for the StorageManager / StudyManager test suite.

Everything here is offline: DICOM export (dicom_storage/remote_storage) and
defacing stay disabled unless a test explicitly configures them, so no test
makes a network call, needs a GPU, or needs nnU-Net installed.
"""

from pathlib import Path

import pydicom
import pytest
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, SecondaryCaptureImageStorage, generate_uid

from pixieveil.config import Settings
from pixieveil.storage.storage_manager import StorageManager


def make_settings(tmp_path: Path, **overrides) -> Settings:
    """A minimal Settings instance rooted under tmp_path. dicom/http export
    and defacing are left unconfigured (disabled) unless overridden."""
    base = {
        "storage": {
            "base_path": str(tmp_path / "data"),
            "temp_path": str(tmp_path / "tmp"),
        },
        "logging": {"anontrail": str(tmp_path / "anontrail.jsonl")},
    }
    base.update(overrides)
    return Settings(**base)


@pytest.fixture(autouse=True)
def _isolate_users_file(tmp_path, monkeypatch):
    """Keep every Dashboard off the developer's real config/users.yaml and
    config/.session_secret (the default users-file location is repo-relative)."""
    from pixieveil.auth import user_store

    monkeypatch.setattr(user_store, "DEFAULT_PATH", tmp_path / "auth" / "users.yaml")


@pytest.fixture(autouse=True)
def _isolate_pseudonym_key(tmp_path, monkeypatch):
    """Never create/read the developer's real config/.pseudonym_key."""
    from pixieveil.processing import anonymizer

    monkeypatch.setattr(anonymizer, "DEFAULT_KEY_PATH", tmp_path / "keys" / ".pseudonym_key")


@pytest.fixture(autouse=True)
def _isolate_protocol_catalog(tmp_path, monkeypatch):
    """Keep every test off the developer's real config/protocols.yaml and the
    legacy lookup files it is migrated from.

    RhythmStorage resolves an unconfigured catalog path to
    ``protocol_catalog.DEFAULT_PATH`` — repo-relative — and, when that is
    absent, migrates ``config/rhythm_protocols.yaml`` +
    ``integrations/rhythm/*_lookup.yaml`` into it. Point all three at missing
    paths under tmp_path; a missing catalog is a valid empty one.
    """
    from pixieveil.processing import protocol_catalog

    monkeypatch.setattr(protocol_catalog, "DEFAULT_PATH", tmp_path / "no_protocols.yaml")
    monkeypatch.setattr(protocol_catalog, "LEGACY_PROTOCOL_MAP",
                        tmp_path / "no_rhythm_protocols.yaml")
    monkeypatch.setattr(protocol_catalog, "LEGACY_LOOKUP_DIR", tmp_path / "no_lookup_dir")


@pytest.fixture
def storage_manager(tmp_path) -> StorageManager:
    return StorageManager(make_settings(tmp_path))


def write_minimal_dicom(path: Path, **attrs) -> None:
    """Write a tiny-but-valid .dcm file so path-touching code (dcmread/
    save_as, rglob("*.dcm")) has something real to operate on."""
    file_meta = FileMetaDataset()
    file_meta.MediaStorageSOPClassUID = SecondaryCaptureImageStorage
    file_meta.MediaStorageSOPInstanceUID = generate_uid()
    file_meta.TransferSyntaxUID = ExplicitVRLittleEndian

    ds = FileDataset(str(path), {}, file_meta=file_meta, preamble=b"\0" * 128)
    # A real DICOM file always carries SOPClassUID/SOPInstanceUID at the
    # dataset level too (normally identical to file_meta's Media Storage
    # copies) — code that reads them directly off the dataset (e.g.
    # DicomStorage's C-STORE loop, CStoreSCPHandler.validate_dicom) needs
    # them present, not just the file_meta copies.
    ds.SOPClassUID = file_meta.MediaStorageSOPClassUID
    ds.SOPInstanceUID = file_meta.MediaStorageSOPInstanceUID
    ds.Modality = attrs.pop("Modality", "CT")
    for key, value in attrs.items():
        setattr(ds, key, value)

    path.parent.mkdir(parents=True, exist_ok=True)
    ds.save_as(str(path), enforce_file_format=True, little_endian=True, implicit_vr=False)


def read_dicom(path: Path) -> "pydicom.Dataset":
    return pydicom.dcmread(str(path))


@pytest.fixture(autouse=True)
def _reset_defacing_cancel():
    """Defacer's shutdown switch is class-level; never leak it between tests."""
    from pixieveil.processing.defacer import Defacer

    Defacer.reset_cancel()
    yield
    Defacer.reset_cancel()
