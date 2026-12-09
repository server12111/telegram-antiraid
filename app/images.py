from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO

import imagehash
from PIL import Image, UnidentifiedImageError

MAX_AVATAR_BYTES = 262_144


@dataclass(frozen=True)
class Fingerprint:
    sha256: str
    phash: str
    dhash: str


def fingerprint(data: bytes) -> Fingerprint | None:
    if not 0 < len(data) <= MAX_AVATAR_BYTES:
        return None
    try:
        with Image.open(BytesIO(data), formats=("JPEG", "PNG", "WEBP")) as image:
            if image.width * image.height > 1024 * 1024 or getattr(
                image, "is_animated", False
            ):
                return None
            return Fingerprint(
                sha256(data).hexdigest(),
                str(imagehash.phash(image)),
                str(imagehash.dhash(image)),
            )
    except (Image.DecompressionBombError, UnidentifiedImageError, OSError, ValueError):
        return None


def similar(left: Fingerprint, right: Fingerprint) -> bool:
    if left.sha256 == right.sha256:
        return True
    distances = (
        (int(first, 16) ^ int(second, 16)).bit_count()
        for first, second in (
            (left.phash, right.phash),
            (left.dhash, right.dhash),
        )
    )
    return all(distance <= 4 for distance in distances)


def avatar_cluster_members(candidates: list[dict]) -> list[int]:
    from numpy import fill_diagonal, ones
    from sklearn.cluster import DBSCAN

    if len(candidates) < 3:
        return []
    fingerprints = [
        Fingerprint(r["sha256"], r["phash"], r["dhash"]) for r in candidates
    ]
    distances = ones((len(candidates), len(candidates)))
    fill_diagonal(distances, 0)
    for i, left in enumerate(candidates):
        for j, right in enumerate(candidates[:i]):
            if left["bucket"] == right["bucket"] and similar(
                fingerprints[i], fingerprints[j]
            ):
                distances[i, j] = distances[j, i] = 0
    model = DBSCAN(eps=0.5, min_samples=3, metric="precomputed").fit(distances)
    return [candidates[index]["user_id"] for index in model.core_sample_indices_]
