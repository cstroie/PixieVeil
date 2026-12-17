"""Log-safe references to original (pre-anonymization) identifiers.

Original Study/Series/SOP Instance UIDs and Patient IDs link straight back to
the source PACS record, so they never go into the application log (which is
rotated, copied into bug reports and readable by operators). Log the study
number where one exists; otherwise ``uid_ref()`` gives a short, stable,
one-way tag that still lets lines about the same object be correlated.
"""

import hashlib


def uid_ref(value: object) -> str:
    """``"1.2.840…"`` → ``"uid#3fa9c2d1"`` (sha256 prefix; one-way)."""
    if value is None or value == "":
        return "uid#-"
    return "uid#" + hashlib.sha256(str(value).encode()).hexdigest()[:8]
