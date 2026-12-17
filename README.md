# PixieVeil

PixieVeil is a DICOM anonymization server. It receives DICOM images from medical modalities via C-STORE, anonymizes them according to DICOM PS3.15 standards, organizes them into a numbered study/series/image hierarchy, and holds completed studies ready for a manual export to a remote DICOM node, an HTTP endpoint, or the RHYTHM CT upload platform. A built-in web dashboard provides real-time processing metrics and is where each study's export is triggered.

> **Intended purpose.** De-identification, defacing and transfer of CT/MR studies for research and population-level dose-registry submission. PixieVeil is **not a medical device**: it is not intended for diagnosis, treatment, monitoring, or decisions about an individual patient, including that patient's radiation dose. Its output is **pseudonymized** personal data. See [COMPLIANCE.md](COMPLIANCE.md).

## Features

- **DICOM SCP** — Receives CT, MR, and Secondary Capture images via C-STORE (pynetdicom). Verifies connectivity with C-ECHO.
- **Anonymization** — Removes or replaces patient demographics, institution data, dates, private tags, and overlay groups. Maintains consistent UIDs and patient IDs across all files in the same study.
- **Audit trail** — Writes a JSONL log (`anontrail.jsonl` by default) that records the original-to-anonymized UID and patient-ID mappings for every processed image, enabling re-identification if needed.
- **Series filtering** — Configurable exclusion of modalities (e.g. SR, PR, RT), optional filtering to original-acquisition series only, and attribute-based include/exclude rules using regular expressions.
- **Study lifecycle management** — Detects study completion by inactivity timeout, runs exam extraction and defacing, then holds the study `ready` for a manual export from the dashboard. Persistent JSON sidecars survive crashes and enable re-queueing on restart.
- **Defacing** — Optional nnU-Net-based facial-feature removal for CT/MR head scans. Runs asynchronously after anonymization; uses CUDA/MPS/CPU with automatic fallback. Per-series progress is persisted in the sidecar so a crash mid-defacing resumes from where it left off.
- **Remote export** — Three configurable transports, all manual (a Send/Upload click on the `/studies` page): DICOM C-STORE (individual `.dcm` files to a PACS/DICOM node), HTTP multipart ZIP upload with Bearer-token auth, and the RHYTHM CT upload platform. A study can go to more than one; the first successful export does the retain-or-delete bookkeeping. Omit all to keep archives local.
- **RHYTHM upload** — Pushes a per-study CT-only ZIP to the [RHYTHM](https://github.com/jsfakian/rhythm) platform over its v2 resumable chunked-upload API (server-assigned Repository Study ID). Builds the v2 batch manifest from the exam sidecar with code tables ported from the RHYTHM server, verifies each chunk with SHA-256, and polls the async ingest job to completion before finalising. Requires the `rhythm` anonymization profile and a per-study image-quality value. A `GET /api/studies/{n}/rhythm-manifest` endpoint previews/downloads the manifest for validating against RHYTHM's own schema first.
- **Storage quota enforcement** — Automatically removes the oldest completed studies when disk usage exceeds the configured `max_storage_gb` limit, targeting 75 % utilisation.
- **Post-export retention** — Optional: keep already-anonymized studies locally for a configurable number of days after export instead of deleting them immediately, then purge automatically once the window elapses.
- **RHYTHM exam-data extraction** — On every completed study, writes a `<study_number>_exam.json` sidecar with whatever RHYTHM CT-protocol-registry exam-entry fields can be derived from the DICOM headers (contrast, patient age, dose, scanner, and — via curated lookup tables under `integrations/rhythm/` — clinical indication and protocol type/group). Fields it can't determine are left `null` with an explanatory note.
- **Web dashboard** — `aiohttp`-based HTTP server with a `/stats` JSON API and a live dashboard page that polls metrics periodically.
- **Structured logging** — Rotating file + console logging with a configurable level and path.

## Architecture

```
Modality ──C-STORE──► DicomServer
                           │
                      CStoreSCPHandler
                           │
                      StorageManager.save_temp_image()
                           │
                      StorageManager.process_image()
                        ├─ validate
                        ├─ SeriesFilter.should_filter()
                        ├─ Anonymizer.anonymize()
                        ├─ StudyManager.add_image_to_study()
                        └─ move to base_path/<study>/<series>/<image>.dcm
                           │
                  (background loop — asyncio.create_task per completed study)
                  StorageManager._process_study()
                        ├─ Defacer.deface_series()        [optional, in thread]
                        ├─ DicomStorage.send_study()      [DICOM export, in thread]
                        └─ ZipManager.create_zip()        [HTTP export, in thread]
                             └─ RemoteStorage.upload_file()
```

All services run concurrently in a single asyncio event loop. Blocking I/O (ZIP creation, file reads) is offloaded to a thread pool via `asyncio.to_thread`.

## Requirements

- Python 3.12+
- pynetdicom >= 2.0.0
- pydicom >= 2.0.0
- aiohttp >= 3.0.0
- pyyaml, pydantic
- **Defacing only:** torch 2.4+, nnunetv2, gdown (installed automatically by `install.py`)
- Or just Docker + Compose, which bundles all of the above (see [Docker](#docker))

## Installation

```bash
git clone https://github.com/cstroie/PixieVeil
cd PixieVeil
./install
```

`./install` builds a `.python` virtualenv (Python 3.12), installs PixieVeil into it, and runs `install.py`, which interactively configures defacing (disabled / CPU / CUDA), installs the required packages, downloads the nnUNet model, and verifies the environment. See [INSTALL.md](INSTALL.md) for prerequisites, systemd/OpenRC service setup, and CLI flags, or [QUICKSTART.md](QUICKSTART.md) for a shorter walkthrough.

### Docker

A prebuilt CPU image (with nnU-Net defacing support) is published to GitHub Container Registry:

```bash
docker pull ghcr.io/cstroie/pixieveil:cpu
```

Or build it yourself with Compose:

```bash
docker compose up -d --build        # VARIANT=cpu|cu126 for a defacing-capable image
docker compose logs pixieveil       # one-time /setup code, then open :8070
```

See [INSTALL.md](INSTALL.md#docker) for image variants, GPU, volumes and upgrades.

## Configuration

All configuration lives in `config/settings.yaml`. Copy `config/settings.example.yaml` as a starting point.

```yaml
# DICOM Server Settings
dicom_server:
  ae_title: "PIXIEVEIL"
  port: 4070
  ip: "0.0.0.0"

# Storage Settings
storage:
  base_path: "./data/dicom"     # Organized study tree
  temp_path: "./data/tmp"       # Incoming image staging area
  max_storage_gb: 100
  # Optional: keep a local copy of each already-anonymized study for N days
  # after a successful export instead of deleting it immediately (e.g. for
  # auditing or harvesting real acquisition parameters). Stored under
  # retain_path (default: a "retained" dir next to base_path) and outside
  # max_storage_gb accounting.
  # retain_after_export_days: 14
  # retain_path: "./data/retained"
  # Optional remote export — omit entire block to keep archives local.
  # DICOM C-STORE takes priority over HTTP ZIP upload if both are configured.
  # remote_storage:
  #   dicom:
  #     host: "192.168.1.100"
  #     port: 104
  #     ae_title: "ORTHANC"
  #     calling_ae: "PIXIEVEIL_SCU"   # defaults to dicom_server.ae_title
  #   http:
  #     base_url: "https://your-storage-server"
  #     auth_token: "your-bearer-token"

# HTTP Dashboard
http_server:
  port: 8070
  ip: "0.0.0.0"

# Study completion
study:
  completion_timeout: 120          # seconds of inactivity before a study is considered done
  completion_check_interval: 30    # how often (seconds) to check for completed studies
  max_study_size_mb: 4000

# Series filtering
series_filter:
  exclude_modalities: ["PR", "RT"]
  only_original_series: true
# include:
#   SeriesDescription: "(?i)topogram"
# exclude:
#   SeriesDescription: "(?i)dose\\s+report"
#   ImageType: "^DERIVED"

# Defacing (optional — requires PyTorch + nnUNetv2, set up via install.py)
defacing:
  enabled: false
  device: "cuda"             # "cuda", "mps" (Apple Silicon), or "cpu"
                             # falls back to cpu automatically if the device is unavailable
  keep_backup: false         # true keeps the undefaced series as <series>_pre_deface/ (debugging only)
  rotation_mode: "iop"       # "none" to skip; anything else applies IOP-based transpose (recommended)
  mask_dilation_mm: 2.0      # grow the face mask by this many mm before applying; eliminates skin-edge residue
  model_dir: ./data/nnUNet
  #body_parts: [CUSTOMREGION]            # added to the built-in head/face list
  #series_description_pattern: "(?i)..."  # added to the built-in patterns

# Anonymization Settings
anonymization:
  profile: "research"   # Active profile: research or gdpr
  profiles:
    research:
      # Research profile: pseudonymized data with preserved study dates
      PatientName: PSEUDO
      PatientID: PSEUDO
      PatientBirthDate: CLEAR
      PatientAge: KEEP
      PatientSex: KEEP
      InstitutionName: DEID_CENTER
      StudyID: RESEARCH
      StudyInstanceUID: PSEUDOUID
      StudyDescription: KEEP
      SeriesInstanceUID: PSEUDOUID
      SeriesDescription: KEEP
      FrameOfReferenceUID: PSEUDOUID
      ReferringPhysicianName: CLEAR
      OperatorsName: CLEAR
      PerformingPhysicianName: CLEAR
      AccessionNumber: CLEAR
      KeepPrivateTags: false
      PixelBlackout: false
      RetainStudyDate: true
    gdpr:
      # GDPR profile: fully anonymized with strong data protection
      PatientName: ANON
      PatientID: PSEUDO
      PatientBirthDate: CLEAR
      PatientAge: CLEAR
      PatientSex: CLEAR
      InstitutionName: CLEAR
      StudyID: STUDY
      StudyInstanceUID: NEWUID
      StudyDescription: CLEAR
      SeriesInstanceUID: NEWUID
      SeriesDescription: CLEAR
      FrameOfReferenceUID: NEWUID
      ReferringPhysicianName: CLEAR
      OperatorsName: CLEAR
      PerformingPhysicianName: CLEAR
      AccessionNumber: CLEAR
      KeepPrivateTags: false
      PixelBlackout: false
      RetainStudyDate: false

# Logging
logging:
  level: "INFO"
  file: "./data/log/pixieveil.log"
  anontrail: "./data/log/anontrail.jsonl"
```

### Remote export

Two export transports are supported under `storage.remote_storage`. DICOM C-STORE takes priority if both are configured.

#### DICOM C-STORE

Sends individual `.dcm` files to a PACS or DICOM node (Orthanc, DCM4CHEE, etc.) after each study completes. The local study directory is removed on success.

```yaml
storage:
  remote_storage:
    dicom:
      host: "192.168.1.100"
      port: 104
      ae_title: "ORTHANC"          # called AE title (remote node)
      calling_ae: "PIXIEVEIL_SCU"  # our AE title (defaults to dicom_server.ae_title)
```

#### HTTP ZIP upload

Zips the completed study and uploads it via `POST {base_url}/upload` as a multipart form with fields `file` (the ZIP) and `remote_path` (the filename). A `Bearer` token is sent in the `Authorization` header. The ZIP and local study directory are removed on success.

```yaml
storage:
  remote_storage:
    http:
      base_url: "https://your-storage-server"
      auth_token: "your-bearer-token"
```

If neither block is present, archives are kept locally and no upload is attempted.

### Series Filtering

Series filtering runs before anonymization. A series is dropped if any filter criterion matches.

#### Modality exclusion

```yaml
series_filter:
  exclude_modalities: ["SR", "PR", "RT"]
```

Any image whose `Modality` tag matches an entry in the list is discarded.

#### Original-series filter

```yaml
series_filter:
  only_original_series: true
```

When `true`, only series whose `ImageType` first value is `ORIGINAL` are kept. Series with `DERIVED` as the first value (thin reconstructions, MPRs, dose reports, etc.) are discarded.

#### Attribute-based include / exclude rules

Rules are DICOM keyword → regular-expression pairs.

```yaml
series_filter:
  include:
    SeriesDescription: "(?i)topogram"
  exclude:
    SeriesDescription: "(?i)dose\\s+report"
    ImageType: "^DERIVED"
```

Evaluation order for each image:

1. **Include first** — if any `include` rule matches, the series is kept unconditionally (even if an `exclude` rule also matches).
2. **Then exclude** — if any `exclude` rule matches (and no include rule matched), the series is discarded.
3. **Default** — if no rule matches, the series is kept.

For multi-value attributes (e.g. `ImageType` is `CS` with several values such as `ORIGINAL\PRIMARY\AXIAL\…`), each individual value is tested against the pattern independently.

Both sections are optional; omitting them (or leaving them empty) disables that rule set.

### Anonymization Profiles

PixieVeil uses **profile-based anonymization** where each profile defines how DICOM fields should be transformed. Three built-in profiles are provided: `research`, `gdpr` and `rhythm`.

> **Pseudonymized, not anonymous.** Under every profile the output is *pseudonymized* data in the sense of GDPR Art. 4(5): the anontrail and the study records (`<NNNN>.state.json`) map it back to the original PatientID, and `PSEUDO` values are reproducible with the deployment key. GDPR still applies to the exported data, and the recipient processes personal data. Treat the anontrail, the state records and `config/.pseudonym_key` as patient data.

#### Field Transformation Strategies

Each field in a profile can use one of these transformation strategies:

| Strategy | Example | Behavior |
|---|---|---|
| `KEEP` | `PatientAge: KEEP` | Retain the original value without modification |
| `CLEAR` or `null` | `PatientBirthDate: CLEAR` | Set the field to an empty string |
| `PSEUDO` | `PatientID: PSEUDO` | Replace with a deterministic pseudonym: HMAC-SHA256 of the value under a per-deployment secret key (`config/.pseudonym_key`, created on first start, mode 0600), 16 hex characters. Same value → same pseudonym across files and sessions, but it can't be reversed by hashing candidate IDs without the key. Back the key up with the anontrail |
| `PSEUDOUID` | `StudyInstanceUID: PSEUDOUID` | As `PSEUDO` (keyed), but produces a DICOM-conformant `2.25.` UID; preserves study/series hierarchy (same original UID → same mapped UID across all files in the study) |
| `NEWUID` | `StudyInstanceUID: NEWUID` | Generate a fresh random DICOM UID; consistent within a processing session but may differ across sessions |
| Literal string | `PatientName: ANON` or `InstitutionName: DEID_CENTER` | Replace all instances with the specified fixed text |

#### Basic Profile baseline (all profiles)

Before a profile's own field strategies matter, every profile applies a baseline modelled on the DICOM PS3.15 Annex E *Basic Application Level Confidentiality Profile*, **recursively inside every sequence item**:

- **Removed** at any depth: other patient names/IDs, birth name/time, addresses, telephone/telecom, comments and free-text history, allergies, ethnic group, occupation, insurance, admission/visit/order identifiers, requesting and consulting physicians, physicians reading/of record and their identification sequences, institution address/department/code, station name, device serial number, detector/gantry/plate IDs, timezone offset, image/frame/acquisition/study comments, ROI names, contributing-equipment, original/modified-attributes and digital-signature sequences.
- **Person names** (every PN attribute) are emptied, except the top-level ones the profile manages (`PatientName`, physician/operator names).
- **Instance UIDs** are remapped at any depth with the same mapping as the top-level ones, so references (e.g. a slice's `ReferencedImageSequence` to its topogram, the RDSR's irradiation events) stay consistent instead of pointing back at the source PACS. Coding-scheme/class/transfer-syntax UIDs are kept.
- **Dates and times** (every DA/TM/DT at any depth) are replaced with the processing date/time unless the profile sets `RetainStudyDate: true`.
- **Private tags** are removed (unless `KeepPrivateTags: true`), as are overlay, curve and waveform groups.

Retained on purpose (Annex E's *Retain Device Identity* / *Retain Descriptors* options): `Manufacturer`, `ManufacturerModelName`, `ProtocolName`, and the descriptions a profile keeps. `PatientAge`/`PatientSize`/`PatientWeight` and the acquisition technique stay, since dose research needs them.

**Pixels are not cleaned.** Objects that may carry burned-in text — Secondary Captures such as the rendered CT Dose Report, encapsulated documents, anything with `BurnedInAnnotation=YES` — are kept locally but left out of DICOM and HTTP exports (`anonymization.export_burned_in_risk: true` to override). `BurnedInAnnotation` is only set to `NO` when `PixelBlackout` really zeroed the pixels.

#### Research Profile

Pseudonymized data for longitudinal research:
- **PatientID / PatientName** → keyed pseudonyms (`ANON-<pseudonym>` for the name)
- **Institution** → generic name `"DEID_CENTER"`
- **Study/Series/Frame-of-reference UIDs** → keyed pseudo-UIDs (same original → same UID across sessions)
- **Dates** → preserved (`RetainStudyDate: true`)
- **Age, sex, descriptions, protocol name** → kept
- **Birth date, physicians, operators, accession number** → cleared

#### GDPR Profile

Stricter pseudonymization (still not anonymization — see above):
- **Patient name** → generic `"ANON"`; **Patient ID** → keyed pseudonym (for the anontrail)
- **Institution, age, sex, study/series descriptions** → cleared
- **Study/Series/Frame-of-reference UIDs** → fresh UIDs (consistent within a session, so a study keeps its hierarchy)
- **Dates** → replaced with the processing date
- **Protocol name** → removed (`RemoveTags`)

#### RHYTHM Profile

Required for RHYTHM export: passes RHYTHM's GDPR-strict ingest validator (`reference/uploader/ct_upload_platform/GDPR-strict.json`). Like `gdpr`, plus `RemoveTags` deletes every attribute that validator requires absent — all dates/times, device identity, descriptions, `PatientName`, `PatientID` — keeping age, weight and size for the dose record.

#### Understanding Pseudonym vs. NEWUID

**`PSEUDO`/`PSEUDOUID` (deterministic):**
- HMAC-SHA256 under the deployment key: same original value → same pseudonym, across sessions
- Not reversible without the key (unlike a plain hash of a guessable ID)
- Research profile uses this for patient consistency

**`NEWUID` (random):**
- Generates a random UID on first encounter and reuses it for the same original *within the current session*
- May differ if the same study is processed in separate sessions

#### Always-Handled Fields

The following are handled the same way regardless of profile:
- **SOPInstanceUID** → keyed new UID per image (deterministic under the key, so references to it can be remapped)
- **PatientName** → after the profile strategy runs, a non-empty result is prefixed with `ANON-`
- **Sensitive tags** (ClinicalTrial*, MilitaryRank, RequestAttributesSequence, etc.) → removed
- Everything in the Basic Profile baseline above

## Storage layout

Anonymized images are stored under `base_path` in a four-digit padded hierarchy:

```
base_path/
  0001/           ← study directory
    0001/         ← series directory
      0001.dcm
      0002.dcm
    0002/
      0001.dcm
  0001.json       ← study sidecar (persistent state, crash recovery)
  0002/
    ...
  0001.zip        ← created on study completion (HTTP export only)
```

Each study sidecar tracks status (`receiving → complete → defacing → archived`), per-series head/topogram classification, defacing progress, and how the study was exported (`archived_via: "dicom" | "http" | null`). On restart, studies that did not finish processing are automatically re-queued. Studies kept locally (`archived_via: null`) are re-queued for export if a remote transport is now configured.

## Audit trail

Every successfully anonymized image appends one JSON object to the audit trail file (configured via `logging.anontrail`, default `./data/log/anontrail.jsonl`). The file uses [JSON Lines](https://jsonlines.org/) format — one record per line — so it remains appendable and parseable even if the process is interrupted mid-run.

### Purpose

The audit trail is the only link between anonymized data and its origin. It enables:
- Tracing an anonymized study number back to the original patient and study
- Verifying that the correct anonymization was applied to a given image
- Responding to subject-access or erasure requests (any profile — see also `/lookup`)

**Erasure requests.** On `/lookup` (admin), search the patient's original PatientID and use **Erase patient link**: it removes that PatientID (original and pseudonymized) and the original Study/Series UIDs from every matching study record, and the patient's records from the anontrail — live and rotated files, `.gz` included. The anonymized images, exam records and RHYTHM IDs stay, but nothing on this server links them to the person any more. RHYTHM and any other recipient are not contacted: the page shows the RHYTHM Repository Study IDs to include in the request to them.

**The file should be stored separately from the anonymized data and access-controlled accordingly.**

### Record format

```json
{
  "timestamp": "2024-06-01T14:23:11.045321",
  "image_id": "a1b2c3d4-e5f6-7890-abcd-ef1234567890",
  "original": {
    "study_uid":  "1.2.840.113619.2.55.3.604688119.971.1234567890.1",
    "series_uid": "1.2.840.113619.2.55.3.604688119.971.1234567890.2",
    "patient_id": "PATIENT123"
  },
  "anonymized": {
    "study_uid":    "2.25.301485614158495553034519261808",
    "series_uid":   "2.25.187263948576123049857612304985",
    "patient_id":   "a3f8b2c1d4e567890abcdef1234567890",
    "study_number": "0001",
    "series_number": "0002"
  }
}
```

| Field | Description |
|---|---|
| `timestamp` | ISO-8601 wall-clock time when the image was processed |
| `image_id` | Internal UUID assigned on reception (transient; not stored in the DICOM file) |
| `original.study_uid` | Original DICOM `StudyInstanceUID` as received from the modality |
| `original.series_uid` | Original DICOM `SeriesInstanceUID` |
| `original.patient_id` | Original DICOM `PatientID` (`"UNKNOWN"` if the tag was absent) |
| `anonymized.study_uid` | Anonymized `StudyInstanceUID` written into the stored DICOM file |
| `anonymized.series_uid` | Anonymized `SeriesInstanceUID` written into the stored DICOM file |
| `anonymized.patient_id` | Anonymized `PatientID` written into the stored DICOM file |
| `anonymized.study_number` | Four-digit storage folder name under `base_path` (e.g. `0001`) |
| `anonymized.series_number` | Four-digit series subfolder name (e.g. `0002`) |

### Querying the trail

Find all records for a specific original patient:

```bash
grep '"patient_id": "PATIENT123"' anontrail.jsonl | jq .
```

Find the storage location of a known original study UID:

```bash
jq 'select(.original.study_uid == "1.2.840...") | .anonymized.study_number' anontrail.jsonl
```

## Dashboard

The web dashboard is available at `http://<http_server.ip>:<http_server.port>/` once the application is running. Every page and API route except `/login` and `/health` needs a signed-in user. Users are created with `python -m pixieveil.auth add <name> [--admin]` (there is no self-registration), and admins can manage them on `/users`. Scripts authenticate with a per-user API token (`python -m pixieveil.auth token-add <name> <label>`, or **API tokens** in the account menu), sent as `Authorization: Bearer pv_…`. See [USERS.md](USERS.md). Scanners, protocols and their RHYTHM mapping are managed on `/protocols`: see [PROTOCOLS.md](PROTOCOLS.md). Admins can change the routine settings (RHYTHM connection, retention, series filter, defacing) on `/settings`: see [SETTINGS.md](SETTINGS.md). The RHYTHM API (upload, scanners, protocols, how to get the token) is summarized in [RHYTHM_API.md](RHYTHM_API.md).

| Endpoint | Description |
|---|---|
| `GET /` | Dashboard HTML page |
| `GET /stats` | JSON metrics snapshot |
| `GET /health` | `{"status": "ok"}` health check |

The `/stats` response contains counters grouped into sections: **Processed**, **Reception**, **Storage**, **Export**, **Performance**, **Defacing**, and **Errors**.

## Running

```bash
python pixieveil.py
```

Stop with `Ctrl-C`. All services shut down gracefully with a 10-second timeout. Under Docker the server starts with the container (`docker compose up -d`) and stops with `docker compose stop`.

## Supported DICOM SOP Classes

- Verification (C-ECHO)
- CT Image Storage
- MR Image Storage
- Secondary Capture Image Storage

## Acknowledgements

**Defacing pipeline** is based on [CT-DEFACE](https://github.com/jsfakian/CT-DEFACE) by jsfakian, which itself is derived from [CTA-DEFACE](https://github.com/CCI-Bonn/CTA-DEFACE) (CCI Bonn). The underlying segmentation model is nnU-Net; please cite:

> Isensee F, Jaeger PF, Kohl SAA, Petersen J, Maier-Hein KH. nnU-Net: a self-configuring method for deep learning-based biomedical image segmentation. *Nat Methods.* 2021;18(2):203–211. doi:10.1038/s41592-020-01008-z

The CT-DEFACE tool is described in:

> Mahmutoglu MA, Rastogi A, Schell M, Foltyn-Dumitru M, Baumgartner M, Maier-Hein KH, Deike-Hofmann K, Radbruch A, Bendszus M, Brugnara G, Vollmuth P. Deep learning-based defacing tool for CT angiography: CTA-DEFACE. *Eur Radiol Exp.* 2024;8(1):111. doi:10.1186/s41747-024-00510-9

**Anonymization profiles** are inspired by [dicom_anonymization](https://github.com/jsfakian/dicom_anonymization) by jsfakian (MIT License), which introduced the JSON-profile approach, deterministic salted pseudonymisation (implemented here as a keyed HMAC), and the GDPR-strict profile concept adopted here.
