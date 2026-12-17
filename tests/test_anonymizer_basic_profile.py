"""PS3.15 Annex E baseline: every profile, every nesting level.

The oracle is RHYTHM's vendored GDPR-strict.json: every attribute it marks
"must be removed" is populated with a unique sentinel, nested copies are
added, and after anonymization no sentinel may survive except the few a
profile deliberately keeps (descriptors / device type / dates under
RetainStudyDate).
"""
import json
from pathlib import Path

import pydicom
import pytest
from pydicom.datadict import dictionary_VR, tag_for_keyword
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import CTImageStorage, ExplicitVRLittleEndian

from pixieveil.config import Settings
from pixieveil.processing.anonymizer import Anonymizer

_ROOT = Path(__file__).resolve().parents[1]
_EXAMPLE = _ROOT / "config" / "settings.example.yaml"
_GDPR_STRICT = _ROOT / "reference" / "uploader" / "ct_upload_platform" / "GDPR-strict.json"

# every sentinel is unique per attribute, so a retained value can't be
# mistaken for a removed one
_SAMPLE_BY_VR = {"DA": "1971{n:04d}", "TM": "0{n:05d}", "DT": "1971{n:04d}010203",
                 "UI": "1.2.3.999.{n}", "AS": "{n:03d}Y", "DS": "7{n}", "IS": "7{n}"}

# What each profile may knowingly keep (Basic Profile retain options).
_ALLOWED = {
    "research": {"StudyDescription", "SeriesDescription", "ProtocolName", "Manufacturer",
                 "ManufacturerModelName", "StudyDate", "SeriesDate", "AcquisitionDate",
                 "ContentDate", "StudyTime", "SeriesTime", "AcquisitionTime", "ContentTime",
                 "AcquisitionDateTime", "CurveDate", "CurveTime", "OverlayDate", "OverlayTime",
                 "InstanceCoercionDateTime", "InstitutionName"},
    "gdpr": {"ProtocolName", "Manufacturer", "ManufacturerModelName"},
    "rhythm": set(),
}


def _rules():
    if not _GDPR_STRICT.exists():
        pytest.skip("reference/uploader submodule not checked out")
    return json.loads(_GDPR_STRICT.read_text())


def _sentinel(kw, vr, n):
    if vr in ("DA", "DT"):
        mm, dd = 1 + n // 28 % 12, 1 + n % 28
        return f"1971{mm:02d}{dd:02d}" + ("010203" if vr == "DT" else "")
    if vr in _SAMPLE_BY_VR:
        return _SAMPLE_BY_VR[vr].format(n=n)
    return f"SENT{n:03d}"


def _build(rules):
    ds = Dataset()
    ds.file_meta = FileMetaDataset()
    ds.file_meta.MediaStorageSOPClassUID = CTImageStorage
    ds.file_meta.MediaStorageSOPInstanceUID = "1.2.3.999.9001"
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    ds.SOPClassUID = CTImageStorage
    ds.SOPInstanceUID = "1.2.3.999.9001"
    ds.StudyInstanceUID = "1.2.3.999.9002"
    ds.SeriesInstanceUID = "1.2.3.999.9003"
    ds.Modality = "CT"
    sentinels = {}
    for n, (kw, act) in enumerate(sorted(rules.items())):
        if act is not None:
            continue
        tag = tag_for_keyword(kw)
        if tag is None:
            continue
        vr = dictionary_VR(tag)
        if vr in ("SQ", "OB", "OW", "UN", "US", "SS", "UL", "SL", "FL", "FD", "AT"):
            continue
        val = _sentinel(kw, vr, n)
        setattr(ds, kw, val)
        sentinels[kw] = val

    ref = Dataset()
    ref.ReferencedSOPClassUID = CTImageStorage
    ref.ReferencedSOPInstanceUID = "1.2.3.999.8001"
    ds.ReferencedImageSequence = [ref]
    item = Dataset()
    item.PersonName = "Doe^Nested"
    item.UID = "1.2.3.999.8002"
    item.DateTime = "19691231235959"
    item.PatientID = "NESTED-PID"
    item.StationName = "NESTED-STATION"
    ds.ContentSequence = [item]
    return ds, sentinels


def _all_values(ds):
    out = []
    for elem in ds.iterall():
        if elem.VR == "SQ":
            continue
        v = elem.value
        out.extend(str(x) for x in v) if isinstance(v, (list, pydicom.multival.MultiValue)) \
            else out.append(str(v))
    return out


def _anonymize(profile):
    settings = Settings.load(_EXAMPLE)
    settings.anonymization["profile"] = profile
    return Anonymizer(settings)


@pytest.mark.parametrize("profile", ["research", "gdpr", "rhythm"])
def test_no_must_remove_value_survives(profile):
    ds, sentinels = _build(_rules())
    _anonymize(profile).anonymize(ds)
    values = set(_all_values(ds))
    survivors = {kw for kw, v in sentinels.items() if v in values} - _ALLOWED[profile]
    assert survivors == set(), f"{profile}: original values survive in {sorted(survivors)}"


@pytest.mark.parametrize("profile", ["research", "gdpr", "rhythm"])
def test_nested_identifiers_are_cleaned(profile):
    ds, _ = _build(_rules())
    _anonymize(profile).anonymize(ds)
    values = set(_all_values(ds))
    for original in ("1.2.3.999.8001", "1.2.3.999.8002", "Doe^Nested", "NESTED-PID",
                     "NESTED-STATION", "1.2.3.999.9001", "1.2.3.999.9002", "1.2.3.999.9003"):
        assert original not in values, f"{profile}: {original!r} survived"
    if profile != "research":
        assert "19691231235959" not in values


def test_references_stay_consistent_with_the_referenced_instance():
    a = _anonymize("gdpr")
    topogram = Dataset()
    topogram.SOPInstanceUID = "1.2.3.999.7001"
    slice_ = Dataset()
    slice_.SOPInstanceUID = "1.2.3.999.7002"
    ref = Dataset()
    ref.ReferencedSOPInstanceUID = "1.2.3.999.7001"
    slice_.ReferencedImageSequence = [ref]
    a.anonymize(topogram)
    a.anonymize(slice_)
    assert slice_.ReferencedImageSequence[0].ReferencedSOPInstanceUID == topogram.SOPInstanceUID


def test_nested_study_uid_follows_the_top_level_mapping():
    a = _anonymize("gdpr")
    ds = Dataset()
    ds.StudyInstanceUID = "1.2.3.999.6001"
    ev = Dataset()
    ev.StudyInstanceUID = "1.2.3.999.6001"
    ds.CurrentRequestedProcedureEvidenceSequence = [ev]
    a.anonymize(ds)
    assert ev.StudyInstanceUID == ds.StudyInstanceUID != "1.2.3.999.6001"


def test_coding_scheme_and_class_uids_are_kept():
    a = _anonymize("gdpr")
    ds = Dataset()
    code = Dataset()
    code.CodingSchemeUID = "2.16.840.1.113883.6.96"
    code.CodeValue = "113691"
    ds.ConceptNameCodeSequence = [code]
    ref = Dataset()
    ref.ReferencedSOPClassUID = CTImageStorage
    ds.ReferencedImageSequence = [ref]
    a.anonymize(ds)
    assert ds.ConceptNameCodeSequence[0].CodingSchemeUID == "2.16.840.1.113883.6.96"
    assert ds.ReferencedImageSequence[0].ReferencedSOPClassUID == CTImageStorage


def test_profile_owned_top_level_fields_follow_the_profile():
    # research keeps InstitutionName as a literal and PatientName pseudonymized
    a = _anonymize("research")
    ds = Dataset()
    ds.PatientName = "Doe^John"
    ds.InstitutionName = "Real Hospital"
    a.anonymize(ds)
    assert str(ds.PatientName).startswith("ANON-")
    assert ds.InstitutionName == "DEID_CENTER"


def test_instance_uids_are_not_cached():
    a = _anonymize("gdpr")
    before = len(a._pseudonym_map)
    for i in range(50):
        ds = Dataset()
        ds.SOPInstanceUID = f"1.2.3.999.5{i}"
        a.anonymize(ds)
    assert len(a._pseudonym_map) == before
    assert a.instance_uid("1.2.3.4") == a.instance_uid("1.2.3.4")
