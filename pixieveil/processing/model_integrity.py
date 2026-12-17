"""Integrity check for the nnU-Net defacing model.

nnU-Net loads ``checkpoint_final.pth`` with ``torch.load(weights_only=False)``,
i.e. it unpickles it — a tampered checkpoint runs arbitrary code inside a
process that holds identifiable images. The model is fetched from a public
Google Drive folder with no signature, so every file nnU-Net reads is pinned
here by SHA-256 and checked before each inference run, and by ``install.py``
after download.

Stdlib only: ``install.py`` loads this file directly, before PixieVeil's
dependencies are installed.

The pins are the CT-DEFACE ``Dataset001_DEFACE`` release as downloaded in
2026-04 (files dated 2024-11-03). A deployment that deliberately uses another
model sets ``defacing.model_sha256`` (relative path -> hex digest) instead.
"""

import hashlib
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

MODEL_DATASET = "Dataset001_DEFACE"
MODEL_CONFIG_DIR = "nnUNetTrainer__nnUNetPlans__3d_fullres"

# Relative to <model_root>/Dataset001_DEFACE/nnUNetTrainer__nnUNetPlans__3d_fullres
MODEL_SHA256: dict[str, str] = {
    "plans.json":
        "f846656355b983726e566b43223ee491dd2eba632931ba710dcad0a24dc07654",
    "dataset.json":
        "6723dac4952223273ebaeae812543350a2a77412ead02d9b12157600199265dc",
    "fold_all/checkpoint_final.pth":
        "265afd7a1592cd4c43d093b40aa7fbe231a759ab900bba45a84798dfea90e1e5",
}

# (path, size, mtime_ns) -> digest, so the 250 MB checkpoint is hashed once
# per change, not once per series.
_digest_cache: dict[tuple[str, int, int], str] = {}


def sha256_of(path: Path) -> str:
    st = path.stat()
    key = (str(path.resolve()), st.st_size, st.st_mtime_ns)
    cached = _digest_cache.get(key)
    if cached:
        return cached
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    digest = h.hexdigest()
    _digest_cache[key] = digest
    return digest


def verify_model(model_folder: Path,
                 expected: dict[str, str] | None = None) -> list[str]:
    """Problems found in *model_folder* (the ``…3d_fullres`` directory);
    an empty list means every pinned file is present and matches."""
    pins = expected or MODEL_SHA256
    problems: list[str] = []
    for rel, want in sorted(pins.items()):
        path = model_folder / rel
        if not path.is_file():
            problems.append(f"{rel}: missing")
            continue
        try:
            got = sha256_of(path)
        except OSError as e:
            problems.append(f"{rel}: unreadable ({e})")
            continue
        if got.lower() != str(want).lower():
            problems.append(f"{rel}: sha256 {got} does not match the pinned {want}")
    return problems
