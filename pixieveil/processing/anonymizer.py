"""
DICOM Anonymizer Module

This module provides functionality for anonymizing DICOM datasets in compliance with
DICOM PS3.15 standards. It removes or replaces sensitive patient information while
maintaining the integrity of the medical imaging data.

Classes:
    Anonymizer: Handles DICOM dataset anonymization operations
"""

import hashlib
import hmac
import logging
import os
import secrets
from datetime import datetime
from pathlib import Path
from typing import Optional, Dict, Any, TypeVar
import pydicom
from pydicom.uid import generate_uid

from pixieveil.config import Settings

logger = logging.getLogger(__name__)

# anonymize() mutates and returns the exact same object it's given (e.g. a
# FileDataset read off disk) — a plain `Dataset -> Dataset` signature would
# widen that back to the base type on every call site's reassignment
# (`ds = anonymizer.anonymize(ds)`), losing FileDataset-specific attributes
# for the type checker even though nothing changes at runtime.
_DatasetT = TypeVar("_DatasetT", bound=pydicom.Dataset)


# Secret key for PSEUDO / PSEUDOUID. An unkeyed hash of a PatientID can be
# reversed by anyone who knows the ID format (hash every candidate national ID
# / MRN and compare), so pseudonyms are HMAC-SHA256 under a per-deployment key.
# Lose the key and new studies get different pseudonyms than old ones — back
# it up with the anontrail. anonymization.pseudonym_key_file overrides.
DEFAULT_KEY_PATH = Path("config/.pseudonym_key")
PSEUDONYM_HEX_CHARS = 16          # 64 bits: no collisions at any realistic patient count


def load_or_create_pseudonym_key(path: Path) -> bytes:
    """Read the pseudonymization key, creating a random one (0600) if the
    file does not exist. An existing but unusable file is an error, never
    silently replaced: that would change every pseudonym."""
    try:
        data = path.read_bytes().strip()
    except FileNotFoundError:
        path.parent.mkdir(parents=True, exist_ok=True)
        key = secrets.token_hex(32).encode("ascii")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(key)
        logger.warning("Created pseudonymization key %s — back it up together with "
                       "the anontrail; without it pseudonyms can't be reproduced", path)
        return key
    if len(data) < 32:
        raise ValueError(f"pseudonymization key {path} is shorter than 32 bytes")
    return data


# Secondary Capture family: rendered screens (dose reports, 3D snapshots,
# scanned documents) that typically carry patient demographics burned into
# the pixels, which tag-level anonymization cannot touch.
SECONDARY_CAPTURE_SOP_CLASSES = frozenset({
    "1.2.840.10008.5.1.4.1.1.7",       # Secondary Capture Image
    "1.2.840.10008.5.1.4.1.1.7.1",     # Multi-frame Single Bit SC
    "1.2.840.10008.5.1.4.1.1.7.2",     # Multi-frame Grayscale Byte SC
    "1.2.840.10008.5.1.4.1.1.7.3",     # Multi-frame Grayscale Word SC
    "1.2.840.10008.5.1.4.1.1.7.4",     # Multi-frame True Color SC
    "1.2.840.10008.5.1.4.1.1.104.1",   # Encapsulated PDF
})


def burned_in_risk(ds: pydicom.Dataset) -> Optional[str]:
    """Why *ds* may carry PHI burned into its pixels, or None.

    Used to keep such objects out of the DICOM/HTTP exports (the RHYTHM
    export already ships CT images only). Their header content is still
    available locally — e.g. ExamExtractor reads the RDSR content tree that
    Siemens attaches to its Dose Report Secondary Capture.
    """
    if str(getattr(ds, "BurnedInAnnotation", "") or "").upper() == "YES":
        return "BurnedInAnnotation is YES"
    sop = str(getattr(ds, "SOPClassUID", "") or "")
    if sop in SECONDARY_CAPTURE_SOP_CLASSES:
        return "secondary capture / document object"
    if str(getattr(ds, "Modality", "") or "").upper() in {"SC", "OT", "DOC"}:
        return f"modality {ds.Modality}"
    image_type = [str(v).upper() for v in (getattr(ds, "ImageType", None) or [])]
    if "SECONDARY" in image_type[:1] or "SCREEN SAVE" in " ".join(image_type):
        return "ImageType marks a secondary/screen image"
    return None


# ---------------------------------------------------------------------------
# DICOM PS3.15 Annex E (Basic Application Level Confidentiality Profile)
# baseline, applied by every profile on top of its own field strategies and
# recursively, inside every sequence item.
# ---------------------------------------------------------------------------

# Identifying attributes no PixieVeil profile has a use for: deleted wherever
# they occur. Top-level attributes a profile names explicitly (PatientName,
# InstitutionName, ...) are left to the profile. Device identity
# (Manufacturer/model) and ProtocolName/descriptions are retained, as the
# Basic Profile's "Retain Device Identity"/"Retain Descriptors" options do;
# a profile can still strip them with RemoveTags.
BASIC_PROFILE_REMOVE = frozenset({
    # patient
    "OtherPatientNames", "OtherPatientIDs", "OtherPatientIDsSequence",
    "PatientBirthName", "PatientMotherBirthName", "PatientBirthTime",
    "MedicalRecordLocator", "PatientAddress", "PatientTelephoneNumbers",
    "PatientTelecomInformation", "PatientComments", "PatientState",
    "AdditionalPatientHistory", "Allergies", "EthnicGroup", "Occupation",
    "SmokingStatus", "MilitaryRank", "BranchOfService",
    "PatientReligiousPreference", "PatientInsurancePlanCodeSequence",
    "InsurancePlanIdentification", "IssuerOfPatientID",
    "IssuerOfPatientIDQualifiersSequence", "ResponsiblePerson",
    "ResponsiblePersonRole", "ResponsibleOrganization", "CountryOfResidence",
    "RegionOfResidence", "MedicalAlerts", "SpecialNeeds", "LastMenstrualDate",
    "PatientInstitutionResidence", "CurrentPatientLocation", "AssignedLocation",
    "ReferencedPatientSequence", "ReferencedPatientAliasSequence",
    "ReferencedPatientPhotoSequence", "PatientPrimaryLanguageCodeSequence",
    # visit / order / request
    "AdmissionID", "IssuerOfAdmissionIDSequence", "ServiceEpisodeID",
    "ServiceEpisodeDescription", "VisitComments", "ReferencedVisitSequence",
    "AdmittingDiagnosesDescription", "AdmittingDiagnosesCodeSequence",
    "PlacerOrderNumberImagingServiceRequest",
    "FillerOrderNumberImagingServiceRequest", "OrderEnteredBy",
    "OrderEntererLocation", "OrderCallbackPhoneNumber",
    "OrderCallbackTelecomInformation", "RequestingPhysician",
    "RequestingPhysicianIdentificationSequence", "RequestingService",
    "ReasonForStudy", "ReasonForTheRequestedProcedure",
    "RequestedProcedureLocation", "RequestedProcedureComments",
    "ImagingServiceRequestComments", "RequestAttributesSequence",
    "ScheduledProcedureStepLocation", "ScheduledStationName",
    "ScheduledStationAETitle", "ScheduledPerformingPhysicianName",
    "ScheduledPerformingPhysicianIdentificationSequence",
    "PerformedLocation", "PerformedStationName", "PerformedStationAETitle",
    "PerformedProcedureStepID", "CommentsOnThePerformedProcedureStep",
    # staff
    "ReferringPhysicianAddress", "ReferringPhysicianTelephoneNumbers",
    "ReferringPhysicianIdentificationSequence", "ConsultingPhysicianName",
    "ConsultingPhysicianIdentificationSequence", "PhysiciansOfRecord",
    "PhysiciansOfRecordIdentificationSequence",
    "PerformingPhysicianIdentificationSequence", "NameOfPhysiciansReadingStudy",
    "PhysiciansReadingStudyIdentificationSequence",
    "OperatorIdentificationSequence", "VerifyingObserverIdentificationCodeSequence",
    "PersonIdentificationCodeSequence", "PersonAddress", "PersonTelephoneNumbers",
    "PersonTelecomInformation", "InstitutionAddress",
    "InstitutionalDepartmentName", "InstitutionalDepartmentTypeCodeSequence",
    "InstitutionCodeSequence",
    # device / site identity
    "StationName", "DeviceSerialNumber", "DetectorID", "GantryID", "PlateID",
    "CassetteID", "DeviceUID", "SourceSerialNumber", "TimezoneOffsetFromUTC",
    # free text
    "StudyComments", "ImageComments", "FrameComments", "AcquisitionComments",
    "Impressions", "InterpretationText", "InterpretationDiagnosisDescription",
    "ResultsComments", "TextComments", "TopicAuthor", "TopicKeywords",
    "TopicSubject", "TopicTitle", "AuthorObserverSequence", "ROIName",
    "ROIDescription", "ROIObservationLabel", "ROIInterpreter",
    "ParticipantSequence", "ContributingEquipmentSequence",
    "DigitalSignaturesSequence", "OriginalAttributesSequence",
    "ModifiedAttributesSequence", "ClinicalTrialSponsorName",
    "ClinicalTrialProtocolID",
})

# Identifiers that may also appear inside sequence items (request/reference
# macros): cleared there, while their top-level copy follows the profile.
NESTED_CLEAR = frozenset({
    "PatientID", "AccessionNumber", "StudyID", "InstitutionName",
    "PatientBirthDate", "RequestedProcedureID", "ScheduledProcedureStepID",
})

# UI-VR attributes holding fixed, non-identifying constants (coding schemes,
# templates, implementations) — every other *UID identifies an instance and
# is remapped, so references inside sequences stay consistent with the
# remapped originals instead of pointing back at the source PACS.
CONSTANT_UIDS = frozenset({
    "CodingSchemeUID", "ContextUID", "MappingResourceUID",
    "ImplementationClassUID", "PrivateInformationCreatorUID",
    "TemplateExtensionOrganizationUID", "TemplateExtensionCreatorUID",
    "ContextGroupExtensionCreatorUID", "SpecimenUID",
})
FRAME_OF_REFERENCE_UIDS = frozenset({
    "FrameOfReferenceUID", "ReferencedFrameOfReferenceUID",
    "RelatedFrameOfReferenceUID",
})
# Top-level attributes anonymize_study_series_fields() has already mapped.
_PROFILE_MAPPED_UIDS = frozenset({
    "StudyInstanceUID", "SeriesInstanceUID", "FrameOfReferenceUID", "SOPInstanceUID",
})
_NON_TAG_PROFILE_FIELDS = frozenset({
    "KeepPrivateTags", "PixelBlackout", "RetainStudyDate", "RemoveTags",
})


def _is_instance_uid(keyword: str) -> bool:
    return (keyword.endswith("UID") and "Class" not in keyword
            and "Syntax" not in keyword and keyword not in CONSTANT_UIDS)


class Anonymizer:
    """
    Handles DICOM dataset anonymization operations using profile-based configuration.

    This class provides comprehensive DICOM field anonymization compliant with
    DICOM PS3.15 standards. It removes or replaces sensitive patient information
    while maintaining the integrity of the medical imaging data.

    Anonymization behavior is driven by profiles defined in the configuration.
    Each profile specifies how individual DICOM fields should be handled.

    The anonymization process includes:
    - Patient information replacement/removal per profile
    - Study/Series information anonymization per profile
    - Institution and physician information handling per profile
    - Date/time anonymization (optionally preserved per profile)
    - Sensitive tag removal
    - Private tag removal (optional per profile)
    - Overlay data removal
    - Pixel data blackout (optional per profile)

    Attributes:
        settings (Settings): Application configuration settings
        profile (AnonymizationProfile): The active anonymization profile
    """

    def __init__(self, settings: Settings, profile_name: Optional[str] = None):
        """
        Initialize the Anonymizer with application settings and profile.

        Args:
            settings: Application configuration settings
            profile_name (str, optional): Name of the profile to use. If None,
                                        uses the default profile from settings.

        Raises:
            ValueError: If the specified profile does not exist
        """
        self.settings = settings
        self.profile = settings.get_anonymization_profile(profile_name)

        anon_cfg = settings.anonymization or {}
        self._legacy_unkeyed = bool(anon_cfg.get("legacy_unkeyed_pseudonyms", False))
        if self._legacy_unkeyed:
            self._key = b""
            logger.warning("anonymization.legacy_unkeyed_pseudonyms is on: pseudonyms are an "
                           "unkeyed 32-bit hash and can be reversed by brute force")
        else:
            key_file = anon_cfg.get("pseudonym_key_file")
            self._key = load_or_create_pseudonym_key(Path(key_file) if key_file
                                                     else DEFAULT_KEY_PATH)

        # Mappings to ensure consistency across studies and series
        self._pseudonym_map: Dict[str, str] = {}  # original value -> pseudonym for "PSEUDO"
        self._study_uid_map: Dict[str, str] = {}  # original StudyInstanceUID -> anonymized UID
        self._series_uid_map: Dict[str, str] = {}  # original SeriesInstanceUID -> anonymized UID
        # original FrameOfReferenceUID -> anonymized: one value per original,
        # so every slice of a series keeps sharing its frame of reference
        self._for_uid_map: Dict[str, str] = {}
        # Profile fields that name DICOM attributes: their top-level copy is
        # governed by the profile, not by the Basic Profile baseline.
        self._profile_fields = frozenset(
            k for k in type(self.profile).model_fields if k not in _NON_TAG_PROFILE_FIELDS
        )

        logger.info(f"Anonymizer initialized with profile: {profile_name or settings.anonymization.get('profile', 'research')}")

    def current_date(self) -> str:
        """
        Get current date in DICOM format (YYYYMMDD).

        Returns:
            str: Current date formatted as YYYYMMDD
        """
        return datetime.now().strftime("%Y%m%d")

    def current_time(self) -> str:
        """
        Get current time in DICOM format (HHMMSS).

        Returns:
            str: Current time formatted as HHMMSS
        """
        return datetime.now().strftime("%H%M%S")

    def generate_new_uid(self, prefix: str = "2.25.") -> str:
        """
        Generate a new DICOM UID with the specified prefix.

        Args:
            prefix (str): Prefix for the generated UID (default: "2.25.")

        Returns:
            str: Newly generated DICOM UID
        """
        return generate_uid(prefix=prefix)

    def generate_pseudonym(self, original_value: str) -> str:
        """
        Generate a consistent pseudonym from an original value using deterministic hashing.

        This ensures that the same original value always maps to the same pseudonym,
        which is critical for maintaining consistency across multiple files.

        Args:
            original_value (str): The original value to pseudonymize

        Returns:
            str: A deterministic pseudonym based on the original value
        """
        original_str = str(original_value)
        if original_str not in self._pseudonym_map:
            if self._legacy_unkeyed:
                digest = hashlib.sha256(original_str.encode()).hexdigest()[:8]
            else:
                digest = self._mac(b"pseudo", original_str)[:PSEUDONYM_HEX_CHARS]
            self._pseudonym_map[original_str] = digest.upper()
        return self._pseudonym_map[original_str]

    def _mac(self, domain: bytes, value: str) -> str:
        """HMAC-SHA256 of *value* under the deployment key, domain-separated
        so a pseudonym and a pseudo-UID of the same input are unrelated."""
        return hmac.new(self._key, domain + b"\0" + value.encode(), hashlib.sha256).hexdigest()

    def generate_pseudonym_uid(self, original_uid: str) -> str:
        """
        Generate a consistent pseudonym UID from an original UID.

        Args:
            original_uid (str): The original UID to pseudonymize

        Returns:
            str: A deterministic pseudonym UID
        """
        original_str = str(original_uid)
        key = "uid:" + original_str      # own namespace in the shared map
        if key not in self._pseudonym_map:
            if self._legacy_unkeyed:
                hash_int = int(hashlib.sha256(original_str.encode()).hexdigest()[:15], 16)
            else:
                # 2.25.<128-bit int>: the UUID-derived UID form, ≤ 44 chars
                hash_int = int(self._mac(b"uid", original_str)[:32], 16)
            self._pseudonym_map[key] = f"2.25.{hash_int}"
        return self._pseudonym_map[key]

    def apply_field_value_strategy(self, original_value: Any, strategy: Optional[str],
                                   field_name: str = "") -> Optional[str]:
        """
        Apply a field value strategy to transform an original value.

        Strategies:
        - None: return None (field should be cleared)
        - "PSEUDO": return deterministic pseudonym
        - "NEWUID": return new generated UID
        - "KEEP": return original value unchanged
        - "CLEAR": return empty string
        - string literal: return the strategy string as-is

        Args:
            original_value: The original DICOM field value
            strategy: The strategy to apply (see above)
            field_name: Name of field for logging (optional)

        Returns:
            Optional[str]: The transformed value, or None to clear the field
        """
        if strategy is None:
            return None
        elif strategy.upper() == "PSEUDO":
            return self.generate_pseudonym(original_value)
        elif strategy.upper() == "PSEUDOUID":
            return self.generate_pseudonym_uid(original_value)
        elif strategy.upper() == "NEWUID":
            return self.generate_new_uid()
        elif strategy.upper() == "KEEP":
            return original_value
        elif strategy.upper() == "CLEAR":
            return ""
        else:
            # Literal string value
            return str(strategy)

    def set_field(self, ds: pydicom.Dataset, field_name: str, value: Optional[str]) -> None:
        """
        Set a DICOM field to a value, or clear it if value is None.

        Args:
            ds: The DICOM dataset
            field_name: Name of the field to set
            value: The value to set, or None to clear
        """
        if field_name not in ds:
            return

        if value is None:
            setattr(ds, field_name, "")
        else:
            setattr(ds, field_name, value)

    def apply_uid_mapping(self, original_uid: str, mapping_dict: Dict[str, str],
                          strategy: Optional[str]) -> str:
        """
        Apply UID mapping strategy with proper consistency handling.

        Args:
            original_uid: The original UID
            mapping_dict: Dictionary to store mappings for consistency
            strategy: Strategy to apply

        Returns:
            str: The mapped/generated UID
        """
        if original_uid not in mapping_dict:
            new_value = self.apply_field_value_strategy(original_uid, strategy, field_name="UID")
            mapping_dict[original_uid] = new_value if new_value is not None else ""
        return mapping_dict[original_uid]

    def anonymize(self, ds: _DatasetT) -> _DatasetT:
        """
        Comprehensive DICOM field anonymization using the active profile.

        This method performs anonymization of a DICOM dataset according to the
        active profile configuration, removing or replacing sensitive information
        while maintaining data integrity for medical imaging purposes.

        The anonymization process includes:
        - Patient information anonymization (name, ID, demographics)
        - Study/Series information anonymization (UIDs, descriptions)
        - Institution and physician information removal/replacement
        - Date/time fields anonymization (optionally preserved per profile)
        - Sensitive tag removal
        - Private tag removal (if configured)
        - Overlay data removal
        - Pixel data blackout (if configured)
        - Burned-in annotation handling

        Args:
            ds (pydicom.Dataset): The DICOM dataset to anonymize

        Returns:
            pydicom.Dataset: The anonymized DICOM dataset

        Note:
            This method modifies the dataset in-place and also returns it
            for method chaining convenience.
        """
        # Apply profile-based field transformations
        self.anonymize_patient_fields(ds)
        self.anonymize_study_series_fields(ds)
        self.anonymize_institution_physician_fields(ds)
        self.anonymize_dates(ds)
        self.remove_sensitive_tags(ds)
        self.basic_profile_cleanup(ds)
        self.handle_private_tags(ds)
        self.remove_overlays(ds)
        self.handle_pixel_blackout(ds)
        # Final pass: delete every tag the profile lists for outright removal.
        # Runs last so it wins over anonymize_dates()'s date substitution —
        # the rhythm profile needs StudyDate/etc. *absent*, not replaced.
        self.strip_tags(ds)

        # Burned In Annotation: only claim "NO" when the pixels really were
        # cleaned. Otherwise keep what the modality said — overwriting a
        # "YES" would hide burned-in PHI from every downstream check
        # (including burned_in_risk(), which keeps such objects out of
        # exports).
        if self.profile.PixelBlackout and "PixelData" in ds:
            ds.BurnedInAnnotation = "NO"

        logger.debug(f"Successfully anonymized image using profile with PixelBlackout={self.profile.PixelBlackout}")
        return ds

    def anonymize_patient_fields(self, ds: pydicom.Dataset) -> None:
        """
        Apply profile strategy to patient information fields.

        Never clear PatientAge, PatientSize, or PatientWeight as they are
        often needed for research and are not directly identifiable.
        Always clear other patient identifiers that are not explicitly handled
        by the profile to ensure no residual identifiable information remains.
        """
        # PatientName
        if "PatientName" in ds:
            new_value = self.apply_field_value_strategy(ds.PatientName, self.profile.PatientName)
            if new_value and str(new_value).strip():
                new_value = f"ANON-{new_value}"
            self.set_field(ds, "PatientName", new_value)

        # PatientID
        if "PatientID" in ds:
            original_id = str(ds.PatientID)
            new_value = self.apply_field_value_strategy(original_id, self.profile.PatientID)
            self.set_field(ds, "PatientID", new_value)

        # PatientBirthDate
        if "PatientBirthDate" in ds:
            new_value = self.apply_field_value_strategy(ds.PatientBirthDate, self.profile.PatientBirthDate)
            self.set_field(ds, "PatientBirthDate", new_value)

        # PatientAge
        if "PatientAge" in ds:
            new_value = self.apply_field_value_strategy(ds.PatientAge, self.profile.PatientAge)
            self.set_field(ds, "PatientAge", new_value)

        # PatientSex
        if "PatientSex" in ds:
            new_value = self.apply_field_value_strategy(ds.PatientSex, self.profile.PatientSex)
            self.set_field(ds, "PatientSex", new_value)

        # Always clear other patient identifiers
        if "OtherPatientIDs" in ds:
            ds.OtherPatientIDs = ""
        if "PatientAddress" in ds:
            ds.PatientAddress = ""

    def anonymize_study_series_fields(self, ds: pydicom.Dataset) -> None:
        """Apply profile strategy to study and series information fields."""
        # StudyInstanceUID with mapping
        if "StudyInstanceUID" in ds:
            original_uid = str(ds.StudyInstanceUID)
            new_uid = self.apply_uid_mapping(original_uid, self._study_uid_map,
                                              self.profile.StudyInstanceUID)
            ds.StudyInstanceUID = new_uid

        # SeriesInstanceUID with mapping
        if "SeriesInstanceUID" in ds:
            original_uid = str(ds.SeriesInstanceUID)
            new_uid = self.apply_uid_mapping(original_uid, self._series_uid_map,
                                              self.profile.SeriesInstanceUID)
            ds.SeriesInstanceUID = new_uid

        # FrameOfReferenceUID
        if "FrameOfReferenceUID" in ds:
            for_uid = self.apply_uid_mapping(str(ds.FrameOfReferenceUID), self._for_uid_map,
                                             self.profile.FrameOfReferenceUID)
            if for_uid:
                ds.FrameOfReferenceUID = for_uid
            else:
                del ds.FrameOfReferenceUID

        # SOPInstanceUID - always generate new, and keep the file-meta copy
        # in sync (pydicom's save_as does not; otherwise the saved file's
        # MediaStorageSOPInstanceUID leaks the original SOP Instance UID).
        if "SOPInstanceUID" in ds:
            # Keyed and deterministic (not random) so a ReferencedSOPInstanceUID
            # elsewhere — e.g. a slice pointing at its topogram — is remapped
            # to the same new value by basic_profile_cleanup().
            ds.SOPInstanceUID = self.instance_uid(str(ds.SOPInstanceUID))
            file_meta = getattr(ds, "file_meta", None)
            if file_meta is not None and "MediaStorageSOPInstanceUID" in file_meta:
                file_meta.MediaStorageSOPInstanceUID = ds.SOPInstanceUID

        # StudyID
        if "StudyID" in ds:
            new_value = self.apply_field_value_strategy(ds.StudyID, self.profile.StudyID)
            self.set_field(ds, "StudyID", new_value)

        # AccessionNumber
        if "AccessionNumber" in ds:
            new_value = self.apply_field_value_strategy(ds.AccessionNumber,
                                                         self.profile.AccessionNumber)
            self.set_field(ds, "AccessionNumber", new_value)

        # StudyDescription
        if "StudyDescription" in ds:
            new_value = self.apply_field_value_strategy(ds.StudyDescription,
                                                         self.profile.StudyDescription)
            self.set_field(ds, "StudyDescription", new_value)

        #  SeriesDescription
        if "SeriesDescription" in ds:
            new_value = self.apply_field_value_strategy(ds.SeriesDescription,
                                                         self.profile.SeriesDescription)
            self.set_field(ds, "SeriesDescription", new_value)

    def anonymize_institution_physician_fields(self, ds: pydicom.Dataset) -> None:
        """Apply profile strategy to institution and physician information fields."""
        # InstitutionName
        if "InstitutionName" in ds:
            new_value = self.apply_field_value_strategy(ds.InstitutionName,
                                                         self.profile.InstitutionName)
            self.set_field(ds, "InstitutionName", new_value)

        # ReferringPhysicianName
        if "ReferringPhysicianName" in ds:
            new_value = self.apply_field_value_strategy(ds.ReferringPhysicianName,
                                                         self.profile.ReferringPhysicianName)
            self.set_field(ds, "ReferringPhysicianName", new_value)

        # OperatorsName
        if "OperatorsName" in ds:
            new_value = self.apply_field_value_strategy(ds.OperatorsName,
                                                         self.profile.OperatorsName)
            self.set_field(ds, "OperatorsName", new_value)

        # PerformingPhysicianName
        if "PerformingPhysicianName" in ds:
            new_value = self.apply_field_value_strategy(ds.PerformingPhysicianName,
                                                         self.profile.PerformingPhysicianName)
            self.set_field(ds, "PerformingPhysicianName", new_value)

        # InstitutionAddress - always clear
        if "InstitutionAddress" in ds:
            ds.InstitutionAddress = ""

    def anonymize_dates(self, ds: pydicom.Dataset) -> None:
        """Apply profile strategy to date/time fields."""
        current_date = self.current_date()
        current_time = self.current_time()

        # Instance creation dates - always anonymize
        if "InstanceCreationDate" in ds:
            ds.InstanceCreationDate = current_date
        if "InstanceCreationTime" in ds:
            ds.InstanceCreationTime = current_time

        # Content dates - always anonymize
        if "ContentDate" in ds:
            ds.ContentDate = current_date

        # Study dates - configurable per profile
        if not self.profile.RetainStudyDate:
            if "StudyDate" in ds:
                ds.StudyDate = current_date
            if "StudyTime" in ds:
                ds.StudyTime = current_time

        # Acquisition dates - always anonymize (only kept if RetainStudyDate is true)
        if not self.profile.RetainStudyDate:
            if "AcquisitionDate" in ds:
                ds.AcquisitionDate = current_date
            if "AcquisitionDateTime" in ds:
                ds.AcquisitionDateTime = current_date + current_time
            if "SeriesTime" in ds:
                ds.SeriesTime = current_time

    def instance_uid(self, original_uid: str) -> str:
        """Keyed, deterministic replacement for an instance UID that has no
        profile strategy of its own (SOP Instance, Irradiation Event, ...)."""
        if not self._legacy_unkeyed:
            # deterministic: no cache, which would grow with every image the
            # long-running server ever sees
            return f"2.25.{int(self._mac(b'inst', original_uid)[:32], 16)}"
        key = "inst:" + original_uid
        if key not in self._pseudonym_map:
            self._pseudonym_map[key] = self.generate_new_uid()
        return self._pseudonym_map[key]

    def _map_any_uid(self, keyword: str, original: str) -> str:
        if not original:
            return original
        if keyword == "StudyInstanceUID":
            return self.apply_uid_mapping(original, self._study_uid_map,
                                          self.profile.StudyInstanceUID)
        if keyword == "SeriesInstanceUID":
            return self.apply_uid_mapping(original, self._series_uid_map,
                                          self.profile.SeriesInstanceUID)
        if keyword in FRAME_OF_REFERENCE_UIDS:
            return self.apply_uid_mapping(original, self._for_uid_map,
                                          self.profile.FrameOfReferenceUID)
        return self.instance_uid(original)

    def basic_profile_cleanup(self, ds: pydicom.Dataset) -> None:
        """PS3.15 Annex E baseline for every profile, applied recursively.

        - deletes ``BASIC_PROFILE_REMOVE`` attributes at any depth (top-level
          ones a profile names explicitly are left to the profile);
        - empties every person name (PN) except the profile-managed top-level
          ones, and the ``NESTED_CLEAR`` identifiers inside sequences;
        - remaps every instance UID at any depth (references included)
          consistently with the top-level mapping;
        - unless the profile retains dates, replaces every remaining date /
          time / datetime, at any depth, like ``anonymize_dates()`` does.
        """
        self._clean_level(ds, top=True)

    def _clean_level(self, ds: pydicom.Dataset, top: bool) -> None:
        now_date, now_time = self.current_date(), self.current_time()
        for elem in list(ds):
            kw = elem.keyword
            profile_owned = top and kw in self._profile_fields
            if kw in BASIC_PROFILE_REMOVE and not profile_owned:
                del ds[elem.tag]
                continue
            if elem.VR == "SQ":
                for item in elem.value or []:
                    self._clean_level(item, top=False)
                continue
            if elem.value in (None, "", b""):
                continue
            if elem.VR == "PN":
                if not profile_owned:
                    elem.value = ""
                continue
            if not top and kw in NESTED_CLEAR:
                elem.value = ""
                continue
            if elem.VR == "UI" and kw and _is_instance_uid(kw):
                if top and kw in _PROFILE_MAPPED_UIDS:
                    continue
                if elem.VM > 1:
                    elem.value = [self._map_any_uid(kw, str(v)) for v in elem.value]
                else:
                    elem.value = self._map_any_uid(kw, str(elem.value))
                continue
            if (elem.VR in ("DA", "TM", "DT") and not self.profile.RetainStudyDate
                    and not profile_owned):
                elem.value = {"DA": now_date, "TM": now_time,
                              "DT": now_date + now_time}[elem.VR]

    def remove_sensitive_tags(self, ds: pydicom.Dataset) -> None:
        """Remove highly sensitive DICOM tags."""
        tags_to_remove = [
            "OtherPatientIDsSequence", "PatientTelephoneNumbers", "MilitaryRank",
            "RequestAttributesSequence", "ClinicalTrialSponsorName", "ClinicalTrialProtocolID"
        ]
        for tag in tags_to_remove:
            if tag in ds:
                del ds[tag]

    def handle_private_tags(self, ds: pydicom.Dataset) -> None:
        """Remove private tags if configured."""
        if not self.profile.KeepPrivateTags:
            ds.remove_private_tags()

    def remove_overlays(self, ds: pydicom.Dataset) -> None:
        """Remove overlay (60xx), curve (50xx) and waveform/audio (54xx) group
        data.

        None of these belong in a de-identified research CT — overlay planes
        in particular are a known burned-in-PHI vector — and RHYTHM's
        GDPR-strict validator rejects any of them unconditionally. Covers the
        full 60xx/50xx repeating-group ranges, not just the first few.
        """
        doomed = [
            tag for tag in ds.keys()
            if 0x6000 <= tag.group <= 0x60FF          # overlays
            or 0x5000 <= tag.group <= 0x50FF          # curves
            or tag.group in (0x5400, 0x5402, 0x5409)  # waveform / audio
        ]
        for tag in doomed:
            del ds[tag]

    def strip_tags(self, ds: pydicom.Dataset) -> None:
        """Delete every DICOM keyword listed in the profile's ``RemoveTags``.

        Missing tags are skipped. Runs as the last step of ``anonymize()`` so
        it overrides any earlier substitution — the ``rhythm`` profile relies
        on this to leave RHYTHM's GDPR-strict "must be removed" tags genuinely
        absent rather than replaced with a placeholder date/value.
        """
        for keyword in self.profile.RemoveTags:
            # hasattr rather than `in`: a bogus keyword in the config raises
            # cleanly here instead of spamming a pydicom warning per file.
            if hasattr(ds, keyword):
                delattr(ds, keyword)

    def handle_pixel_blackout(self, ds: pydicom.Dataset) -> None:
        """Blackout pixel data if configured.

        Deliberately does not catch its own exceptions: PixelBlackout is a
        privacy control, and a failure here must fail the whole anonymize()
        call (StorageManager.process_image already drops an image whose
        anonymization raised) rather than silently ship pixel data that was
        never actually redacted.
        """
        if self.profile.PixelBlackout and "PixelData" in ds:
            ds.pixel_array[:] = 0
            ds.PixelData = ds.pixel_array.tobytes()

    def get_patient_id_mapping(self, original_patient_id: str) -> Optional[str]:
        """
        Get the anonymized Patient ID for an original Patient ID (if using PSEUDO).

        Args:
            original_patient_id (str): The original patient ID

        Returns:
            Optional[str]: The anonymized patient ID if mapped, None otherwise
        """
        original_str = str(original_patient_id)
        return self._pseudonym_map.get(original_str)

    def get_study_uid_mapping(self, original_study_uid: str) -> Optional[str]:
        """
        Get the anonymized Study Instance UID mapping.

        Args:
            original_study_uid (str): The original Study Instance UID

        Returns:
            Optional[str]: The anonymized Study Instance UID if mapped, None otherwise
        """
        return self._study_uid_map.get(str(original_study_uid))

    def get_series_uid_mapping(self, original_series_uid: str) -> Optional[str]:
        """
        Get the anonymized Series Instance UID mapping.

        Args:
            original_series_uid (str): The original Series Instance UID

        Returns:
            Optional[str]: The anonymized Series Instance UID if mapped, None otherwise
        """
        return self._series_uid_map.get(str(original_series_uid))
