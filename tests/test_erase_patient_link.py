"""GDPR erasure: unlink a patient from their studies, records and the trail."""
import asyncio
import gzip
import json

from .conftest import write_minimal_dicom
from .test_dashboard import _calls, make_dashboard
from .conftest import make_settings
from .test_storage_manager import register_study


def _trail(sm, records, name=None, gz=False):
    path = sm.anontrail_path if name is None else sm.anontrail_path.parent / name
    text = "".join(json.dumps(r) + "\n" for r in records)
    if gz:
        with gzip.open(path, "wt") as f:
            f.write(text)
    else:
        path.write_text(text)
    return path


def _rec(pid, study):
    return {"original": {"patient_id": pid, "study_uid": study, "series_uid": "s"},
            "anonymized": {"patient_id": "X"}}


def _setup(sm):
    sc1 = register_study(sm, 1, "archived")
    sc2 = register_study(sm, 2, "ready")
    sc3 = register_study(sm, 3, "ready")
    sc1.original_patient_id = sc2.original_patient_id = "PAT-1"
    sc3.original_patient_id = "PAT-2"
    sc1.add_series("orig-series-1", 1, "anon-1")
    sm.study_manager._base_path = sm.base_path
    for sc in (sc1, sc2, sc3):
        sc.save(sm.base_path)
    write_minimal_dicom(sm.base_path / "0002" / "0001" / "a.dcm")
    (sm.base_path / "0002" / ".received_sops").write_text("k\n")
    return sc1, sc2, sc3


def test_erases_records_and_trail(storage_manager):
    sm = storage_manager
    sc1, sc2, sc3 = _setup(sm)
    o1, o2, o3 = sc1.original_study_uid, sc2.original_study_uid, sc3.original_study_uid
    live = _trail(sm, [_rec("PAT-1", o1), _rec("pat-1", o2), _rec("PAT-2", o3)])
    old = _trail(sm, [_rec("PAT-1", o1), _rec("PAT-2", o3)], name="anontrail.jsonl.1.gz", gz=True)

    r = asyncio.run(sm.erase_patient_link("pat-1", actor="admin"))

    assert r["ok"] and r["studies"] == [1, 2] and r["trail_records_removed"] == 3
    for sc in (sc1, sc2):
        on_disk = json.loads((sm.base_path / f"{sc.study_number:04d}.state.json").read_text())
        blob = json.dumps(on_disk)
        assert "PAT-1" not in blob and o1 not in blob and o2 not in blob
        assert "orig-series-1" not in blob
        assert on_disk["link_erased_at"] and on_disk["original_patient_id"] == ""
        assert on_disk["audit"][-1]["action"] == "erase_patient_link"
    assert "PAT-2" in (sm.base_path / "0003.state.json").read_text()
    assert [json.loads(x)["original"]["patient_id"] for x in live.read_text().splitlines()] == ["PAT-2"]
    with gzip.open(old, "rt") as f:
        assert [json.loads(x)["original"]["patient_id"] for x in f] == ["PAT-2"]
    assert oct(live.stat().st_mode & 0o777) == "0o600"
    assert not (sm.base_path / "0002" / ".received_sops").exists()
    # the anonymized data is kept
    assert (sm.base_path / "0002" / "0001" / "a.dcm").exists()
    # in-memory state follows: archived study still found by number, old key gone
    assert sm.find_sidecar_by_number(1).original_study_uid == "erased-0001"
    assert sm.study_manager.get_study_number(o1) is None


def test_refused_while_processing(storage_manager):
    sm = storage_manager
    sc1, sc2, _ = _setup(sm)
    sc2.status = "defacing"
    r = asyncio.run(sm.erase_patient_link("PAT-1"))
    assert not r["ok"] and "0002" in r["message"]
    assert sc1.original_patient_id == "PAT-1"      # all-or-nothing


def test_refused_with_rhythm_job_in_flight(storage_manager):
    sm = storage_manager
    sc1, _, _ = _setup(sm)
    sc1.rhythm_job_id, sc1.rhythm_status = "job-1", "PROCESSING"
    assert not asyncio.run(sm.erase_patient_link("PAT-1"))["ok"]


def test_unknown_patient(storage_manager):
    assert not asyncio.run(storage_manager.erase_patient_link("nobody"))["ok"]


def test_api_requires_confirm_and_admin(tmp_path):
    d = make_dashboard(make_settings(tmp_path))
    (s1, _), (s2, body) = _calls(
        d, ("POST", "/api/lookup/erase", {"json": {"patient_id": "x"}}),
        ("POST", "/api/lookup/erase", {"json": {"patient_id": "nobody", "confirm": True}}))
    assert s1 == 400
    assert s2 == 409 and body["ok"] is False


def test_api_requires_login(tmp_path):
    d = make_dashboard(make_settings(tmp_path))
    (status, _), = _calls(d, ("POST", "/api/lookup/erase",
                              {"json": {"patient_id": "x", "confirm": True}}), auth=False)
    assert status == 401


def test_erased_records_reload_after_restart(storage_manager):
    from pixieveil.processing.study_manager import StudyManager
    sm = storage_manager
    _setup(sm)
    asyncio.run(sm.erase_patient_link("PAT-1"))
    fresh = StudyManager(sm.settings)
    fresh.initialize_from_sidecars(sm.base_path)
    sc = fresh.get_sidecar_by_number(1)
    assert sc.original_study_uid == "erased-0001" and sc.link_erased_at
    assert fresh.get_sidecar_by_number(3).original_patient_id == "PAT-2"
