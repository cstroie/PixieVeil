# Compliance notes

This is the project's own reading of where PixieVeil stands; it is not legal
advice. The deploying institution makes the final determination, normally
with its data protection officer and, where relevant, its regulatory or
clinical engineering function.

## Intended purpose

PixieVeil de-identifies CT/MR studies received from modalities, defaces head
scans, extracts acquisition and dose parameters into an exam record, and
transfers studies on an operator's request to a research PACS, an HTTP
endpoint, or the RHYTHM CT dose registry.

It is **not intended** for diagnosis, prevention, monitoring, prediction,
prognosis, treatment or alleviation of disease, nor for any decision about an
individual patient — including that patient's radiation exposure. Dose
values (CTDIvol, DLP, RDSR content) are extracted or estimated from DICOM
headers for population-level registry use.

## EU Medical Device Regulation (2017/745)

Software is a medical device only when its manufacturer intends it for a
medical purpose for individual patients (MDR Art. 2(1); MDCG 2019-11).
De-identification, defacing, data transfer and registry export are data
handling and research functions, so with the intended purpose above
PixieVeil is **not a medical device**.

What would change that: presenting dose values to inform a decision about a
particular patient (alerts on an individual's cumulative dose, dose-based
protocol choices for a patient, diagnostic display). Such features would
likely make it a medical device (Rule 11) and must not be added without a
regulatory assessment.

## EU AI Act (Regulation 2024/1689)

The nnU-Net defacing model is an AI system. It is not high-risk under
Art. 6(1) (it is not a safety component of, or itself, a medical device
requiring notified-body assessment) nor under Annex III, provided the
intended purpose above holds. It interacts with no natural person and
generates no content shown as authentic, so the transparency obligations do
not apply. Good practice kept anyway:

- the model's provenance and citation are documented (README, `/about`);
- the checkpoint is pinned by SHA-256 (`pixieveil/processing/model_integrity.py`);
- known failure modes are handled fail-closed: undetected or failed
  defacing blocks export (`defacing_failed` / `defacing_disabled`), and a
  CT/MR volume with no body-part information is treated as a head scan.

Check the current application dates of the Act's provisions; they have been
subject to amendment.

## GDPR

**The output is pseudonymized, not anonymous** (Art. 4(5), Recital 26): the
anontrail and the study records map it back to the original PatientID, and
`PSEUDO` values are reproducible with the deployment key. The deploying
institution is the controller; recipients of exports process personal data.

What PixieVeil provides (Art. 25, 32):

- DICOM PS3.15 Annex E baseline for every profile, applied recursively;
  keyed (HMAC-SHA256) pseudonyms; burned-in-risk objects kept out of exports;
  head-scan defacing;
- owner-only files (umask 077), no original identifiers in the application
  log, HTTPS-only outbound transfers, optional DICOM TLS and AE/peer
  allow-lists, an authenticated dashboard with CSP and an audit trail of
  every action and lookup;
- erasure support: **Erase patient link** on `/lookup` removes a patient's
  identifiers from the local records and the anontrail (Art. 17).

What the deploying institution must provide:

- a lawful basis (Art. 6) and an Art. 9(2) condition for health data — for
  research typically 9(2)(j) with the safeguards of Art. 89 and the national
  implementing law;
- a data protection impact assessment (Art. 35) — health data at scale;
- a controller/processor or joint-controller agreement with every recipient,
  including the RHYTHM operator (Art. 26/28), and a check on transfers
  outside the EEA (Chapter V);
- records of processing (Art. 30) and a documented retention period for the
  anontrail (`pixieveil.logrotate`), the study records and
  `storage.retain_after_export_days`;
- backups of `config/.pseudonym_key` and the anontrail, protected like
  patient data;
- network controls: firewall the DICOM port to the modalities, serve the
  dashboard over HTTPS (`http_server.secure_cookies: true`);
- a procedure for erasure requests that also covers RHYTHM and any other
  recipient (the Repository Study IDs are on `/lookup`);
- review of the output before it leaves the institution: automated
  de-identification can miss burned-in text or unusual content.
