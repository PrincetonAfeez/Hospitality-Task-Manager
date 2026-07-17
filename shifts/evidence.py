"""Server-side validation of evidence payloads.

Evidence is the audit substrate for food-safety and cash controls, so the kind
declared by the client has to be backed by an artifact that actually supports
it. Before this module existed, attach_evidence() stamped every artifact
VALIDATED on arrival, which meant a task requiring a PHOTO could be satisfied by
posting kind="photo" with a text note and no file at all.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from django.conf import settings

from .enums import EvidenceKind, EvidenceStatus

logger = logging.getLogger(__name__)

#: HEIC is the iPhone camera default, and iPhones are what a floor runs on.
#: Pillow cannot decode it alone, so the allowlist advertised a format every
#: upload would be rejected for; pillow-heif registers the opener.
try:  # pragma: no cover - exercised implicitly by every HEIF upload
    import pillow_heif

    pillow_heif.register_heif_opener()
except ImportError:  # pragma: no cover
    logger.warning("pillow-heif is not installed; HEIC/HEIF evidence will be rejected.")

_MIME_BY_FORMAT = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "WEBP": "image/webp",
    "HEIF": "image/heic",
}


@dataclass(frozen=True)
class EvidenceCheck:
    status: str
    failure_reason: str = ""
    content_type: str = ""

    @property
    def ok(self) -> bool:
        return self.status == EvidenceStatus.VALIDATED


def _reject(reason: str) -> EvidenceCheck:
    return EvidenceCheck(status=EvidenceStatus.FAILED, failure_reason=reason)


def _validate_image(file) -> EvidenceCheck:
    """Confirm the upload is genuinely a decodable image of an allowed format.

    Trusting the browser-supplied content type would let any file through by
    relabelling it, so the bytes are decoded rather than the header believed.
    """
    size = getattr(file, "size", 0) or 0
    if size == 0:
        return _reject("Empty upload.")
    if size > settings.EVIDENCE_MAX_BYTES:
        return _reject(
            f"File is {size} bytes; the limit is {settings.EVIDENCE_MAX_BYTES} bytes."
        )
    try:
        from PIL import Image, UnidentifiedImageError
        from PIL.Image import DecompressionBombError
    except ImportError:  # pragma: no cover - Pillow is a hard requirement
        logger.warning("Pillow unavailable; accepting image evidence unverified.")
        return EvidenceCheck(status=EvidenceStatus.VALIDATED)

    try:
        file.seek(0)
        with Image.open(file) as img:
            fmt = (img.format or "").upper()
            pixels = (img.width or 0) * (img.height or 0)
            # A few hundred KB of PNG can declare a multi-gigapixel canvas.
            # Pillow's own default only warns; refuse outright.
            if pixels > settings.EVIDENCE_MAX_PIXELS:
                return _reject(
                    f"Image declares {pixels} pixels; the limit is "
                    f"{settings.EVIDENCE_MAX_PIXELS}."
                )
            img.verify()
    except DecompressionBombError:
        return _reject("Image is too large to decode safely.")
    except (UnidentifiedImageError, OSError, ValueError):
        return _reject("Upload is not a readable image.")
    finally:
        try:
            file.seek(0)
        except (OSError, ValueError):
            pass

    if fmt not in settings.EVIDENCE_ALLOWED_IMAGE_FORMATS:
        allowed = ", ".join(sorted(settings.EVIDENCE_ALLOWED_IMAGE_FORMATS))
        return _reject(f"Image format {fmt or 'unknown'} is not allowed. Allowed: {allowed}.")
    return EvidenceCheck(status=EvidenceStatus.VALIDATED, content_type=_MIME_BY_FORMAT.get(fmt, f"image/{fmt.lower()}"))


def validate_evidence(*, kind: str, file=None, numeric_value=None, text_value: str = "") -> EvidenceCheck:
    """Decide whether an artifact substantiates the kind it claims to be."""
    if kind not in EvidenceKind.values:
        return _reject(f"Unknown evidence kind: {kind!r}.")

    if kind == EvidenceKind.PHOTO:
        if file is None:
            return _reject("Photo evidence requires an image file.")
        return _validate_image(file)

    if kind in (EvidenceKind.TEMPERATURE, EvidenceKind.NUMERIC):
        if numeric_value is None:
            return _reject(f"{EvidenceKind(kind).label} evidence requires a numeric reading.")
        return EvidenceCheck(status=EvidenceStatus.VALIDATED)

    if kind == EvidenceKind.TEXT:
        if not (text_value or "").strip():
            return _reject("Text evidence requires a note.")
        return EvidenceCheck(status=EvidenceStatus.VALIDATED)

    if kind == EvidenceKind.SIGN_OFF:
        # Authority is checked by the caller (a manager tier is required);
        # here we only assert the artifact carries an attributable statement.
        if not (text_value or "").strip():
            return _reject("Sign-off requires a statement.")
        return EvidenceCheck(status=EvidenceStatus.VALIDATED)

    return _reject(f"Unhandled evidence kind: {kind!r}.")
