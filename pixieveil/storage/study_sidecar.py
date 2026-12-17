"""
Persistent JSON sidecar for per-study state.

One file per study, stored as ``<base_path>/<NNNN>.json`` (sibling of the
study directory).  Writes are atomic: the payload is written to a ``.tmp``
sibling and then renamed over the real file — rename(2) is atomic on Linux so
a crash mid-write leaves either the old version or the new version intact,
never a partial file.

Layout::

    data/dicom/
      0001/           ← study directory
        0001/         ← series directories
        0002/
      0001.json       ← sidecar (this module)
      0002/
      0002.json
"""

import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional

logger = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="microseconds")


def migrate_legacy_sidecar_names(base_path: Path) -> int:
    """Rename pre-rename sidecars in *base_path* to the current scheme:

        ``<NNNN>.json``       → ``<NNNN>.state.json``   (this module)
        ``<NNNN>_exam.json``  → ``<NNNN>.exam.json``    (ExamSidecar)

    Idempotent — only renames when the target name is free — so it is safe
    to call on every startup. Returns the number of files renamed.
    """
    if not base_path.exists():
        return 0
    renamed = 0
    for p in sorted(base_path.iterdir()):
        if not p.is_file() or p.suffix != ".json":
            continue
        stem = p.stem
        target: Path | None = None
        if len(stem) == 4 and stem.isdigit():
            target = p.with_name(f"{stem}.state.json")
        elif len(stem) == 9 and stem.endswith("_exam") and stem[:4].isdigit():
            target = p.with_name(f"{stem[:4]}.exam.json")
        if target is not None and not target.exists():
            p.rename(target)
            renamed += 1
    if renamed:
        logger.info("Migrated %d legacy sidecar filename(s) under %s", renamed, base_path)
    return renamed


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class SeriesRecord:
    series_number: int
    anonymized_series_uid: str
    is_head: bool = False
    is_topogram: bool = False
    defaced: bool = False
    defaced_at: Optional[str] = None


@dataclass
class StudySidecar:
    """
    Persistent state for one study.

    ``status`` lifecycle::

        receiving → complete → defacing → ready → archived

    - ``receiving``  images still arriving
    - ``complete``   inactivity timeout fired; ready to deface
    - ``defacing``   defacing in progress (crash here → re-run on restart,
                     skipping series already marked ``defaced: true``)
    - ``ready``      processing finished; sits in ``base_path`` awaiting a
                     manual send/upload action from the ``/studies``
                     dashboard — exports are never triggered automatically
    - ``archived``   a manual export succeeded; terminal state

    ``archived_via`` is set when the study is archived:
    - ``"dicom"``   sent via C-STORE to a DICOM node
    - ``"http"``    uploaded as a ZIP via HTTP
    - ``"rhythm"``  uploaded to the RHYTHM platform (v2 chunked batch API)
    - ``None``      archived without a remote export (kept locally only)

    The ``rhythm_*`` fields track a RHYTHM upload's async server-side job
    (RHYTHM assigns the Repository Study ID out-of-band): ``rhythm_batch``
    is the batch id the upload was grouped under, ``rhythm_status`` is the
    last observed job state (``uploaded``/``COMPLETE``/``PARTIAL``/
    ``FAILED``/``failed``). They are set on every attempt, success or not,
    so the dashboard can show progress or the failure reason.
    """

    study_number: int
    status: str                  # receiving | complete | defacing | ready | archived
    original_study_uid: str
    original_patient_id: str
    anonymized_study_uid: str
    anonymized_patient_id: str
    received_at: str
    last_received_at: str
    series: Dict[str, SeriesRecord] = field(default_factory=dict)
    archived_via: Optional[str] = None   # "dicom" | "http" | "rhythm" | None

    # RHYTHM upload job tracking (see StorageManager.manual_upload_rhythm).
    # All optional with a default so sidecars written before this existed
    # still load via from_dict's cls(**data).
    rhythm_batch: Optional[str] = None
    rhythm_session_id: Optional[str] = None
    rhythm_job_id: Optional[str] = None
    rhythm_job_status_url: Optional[str] = None
    rhythm_status: Optional[str] = None
    # Set once the export ZIP has been written to export_path/<NNNN>.zip
    # (always, for HTTP/RHYTHM): the sha256/size RHYTHM verified, reused
    # verbatim in export_path/<NNNN>.json so it stays truthful without
    # re-zipping.
    rhythm_zip_sha256: Optional[str] = None
    rhythm_zip_size: Optional[int] = None
    # RHYTHM's own identifiers for the ingested study, fetched once the job
    # reaches COMPLETE (RhythmStorage.fetch_study_ids). The Repository Study
    # ID is what a data-erasure request to RHYTHM must name; together with
    # original_patient_id above it is the patient -> RHYTHM correspondence,
    # kept after the study's files are purged.
    rhythm_repository_study_id: Optional[str] = None
    rhythm_orthanc_study_id: Optional[str] = None
    # One entry per upload attempt, oldest first — the rhythm_* fields above
    # only describe the latest. Keys: started_at, updated_at, batch,
    # session_id, job_id, status, zip_sha256, zip_size,
    # repository_study_id, orthanc_study_id.
    rhythm_uploads: list = field(default_factory=list)

    # Retention. ``exported_at`` is stamped when the study is first
    # successfully exported by any method (for RHYTHM: when the ingest job
    # reaches COMPLETE). ``enforce_retention_purge`` removes the study
    # directory, the ``export_path/<NNNN>.{zip,json}`` pair and the
    # ``pixieveil_deface_<NNNN>_*`` scratch dirs ``retain_after_export_days``
    # later — but keeps this ``.state.json`` and the ``.exam.json`` beside it
    # as the permanent record. ``purged_at`` marks that that has happened;
    # a study with ``purged_at`` set has no directory on disk.
    exported_at: Optional[str] = None
    purged_at: Optional[str] = None

    # Attribution. ``exported_by`` is the dashboard user who first
    # successfully started an export (for RHYTHM: queued the upload; for
    # mark_exported: the API-token owner). ``audit`` is an append-only list
    # of ``{"at", "user", "action", "ok", "detail"}`` entries, one per
    # dashboard action on this study (see StorageManager.record_audit).
    exported_by: Optional[str] = None
    audit: list = field(default_factory=list)

    # Re-sends. Anonymization gives every received image fresh UIDs, so a
    # modality sending the same study again would otherwise land a second
    # copy of each slice beside the first. Images already seen in a study
    # that is still receiving, and any image for a study past 'receiving',
    # are dropped (see StudyManager.admit_image) and counted here.
    # ``reopened_at`` is stamped by the deliberate "allow re-receive" action
    # (StorageManager.reopen_study), which accepts the next send as a
    # fresh copy.
    resends_dropped: int = 0
    last_resend_at: Optional[str] = None
    reopened_at: Optional[str] = None

    # Deleted from the dashboard (StorageManager.delete_study): files, export
    # pair and exam record are gone; this record stays (status "deleted") so
    # the study number is never reused and /lookup still resolves it.
    deleted_at: Optional[str] = None
    # Set by "Erase patient link" (GDPR erasure): original_patient_id,
    # anonymized_patient_id and every original UID were removed from this
    # record and from the anontrail; original_study_uid / series keys are
    # then "erased-<NNNN>[-<SSSS>]" placeholders.
    link_erased_at: Optional[str] = None

    # ------------------------------------------------------------------
    # Construction helpers

    @classmethod
    def create(cls, study_number: int,
               original_study_uid: str, original_patient_id: str,
               anonymized_study_uid: str, anonymized_patient_id: str) -> "StudySidecar":
        now = _now_iso()
        return cls(
            study_number=study_number,
            status="receiving",
            original_study_uid=original_study_uid,
            original_patient_id=original_patient_id,
            anonymized_study_uid=anonymized_study_uid,
            anonymized_patient_id=anonymized_patient_id,
            received_at=now,
            last_received_at=now,
        )

    # ------------------------------------------------------------------
    # Mutation helpers (all mutate in place; caller must call save())

    def touch(self) -> None:
        self.last_received_at = _now_iso()

    def add_series(self, original_series_uid: str, series_number: int,
                   anonymized_series_uid: str) -> None:
        if original_series_uid not in self.series:
            self.series[original_series_uid] = SeriesRecord(
                series_number=series_number,
                anonymized_series_uid=anonymized_series_uid,
            )
        self.touch()

    def set_series_classification(self, original_series_uid: str,
                                   is_head: bool, is_topogram: bool) -> None:
        rec = self.series.get(original_series_uid)
        if rec is not None:
            rec.is_head = is_head
            rec.is_topogram = is_topogram

    def mark_series_defaced(self, original_series_uid: str) -> None:
        rec = self.series.get(original_series_uid)
        if rec is not None:
            rec.defaced = True
            rec.defaced_at = _now_iso()

    def is_series_defaced(self, original_series_uid: str) -> bool:
        rec = self.series.get(original_series_uid)
        return rec.defaced if rec is not None else False

    def get_series_uid_for_number(self, series_number: int) -> Optional[str]:
        """Reverse lookup: series_number → original_series_uid."""
        for uid, rec in self.series.items():
            if rec.series_number == series_number:
                return uid
        return None

    def has_undefaced_head_series(self) -> bool:
        """True if any series classified as a head scan never got defaced.

        Used after a defacing pass to tell "genuinely done" from "some
        series failed to deface" — those must not look the same, since the
        latter means a study could be exported with a patient's face still
        in the pixel data.
        """
        return any(rec.is_head and not rec.defaced for rec in self.series.values())

    # ------------------------------------------------------------------
    # Serialisation

    def to_dict(self) -> dict:
        d = asdict(self)
        return d

    @classmethod
    def from_dict(cls, data: dict) -> "StudySidecar":
        series_raw = data.pop("series", {})
        obj = cls(**data)
        obj.series = {uid: SeriesRecord(**rec) for uid, rec in series_raw.items()}
        return obj

    # ------------------------------------------------------------------
    # I/O

    @staticmethod
    def path_for(base_path: Path, study_number: int) -> Path:
        return base_path / f"{study_number:04d}.state.json"

    def save(self, base_path: Path) -> None:
        """Atomically write this sidecar to disk."""
        path = self.path_for(base_path, self.study_number)
        tmp = path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(self.to_dict(), indent=2))
            tmp.rename(path)
            logger.debug("Saved sidecar %s (status=%s)", path.name, self.status)
        except Exception:
            logger.exception("Failed to write sidecar %s", path)
            tmp.unlink(missing_ok=True)
            raise

    @classmethod
    def load(cls, path: Path) -> "StudySidecar":
        data = json.loads(path.read_text())
        return cls.from_dict(data)

    @classmethod
    def load_all(cls, base_path: Path) -> Dict[str, "StudySidecar"]:
        """
        Load every ``????.state.json`` sidecar under *base_path*.

        Returns a dict keyed by ``original_study_uid``.  Corrupt files are
        skipped with a warning so a single bad sidecar does not block startup.
        Legacy ``<NNNN>.json`` / ``<NNNN>_exam.json`` names are migrated to
        the current scheme first.
        """
        migrate_legacy_sidecar_names(base_path)
        sidecars: Dict[str, "StudySidecar"] = {}
        for p in sorted(base_path.glob("????.state.json")):
            try:
                sc = cls.load(p)
                sidecars[sc.original_study_uid] = sc
                logger.debug("Loaded sidecar %s (status=%s)", p.name, sc.status)
            except Exception:
                logger.warning("Corrupt or unreadable sidecar %s — skipping", p, exc_info=True)
        return sidecars
