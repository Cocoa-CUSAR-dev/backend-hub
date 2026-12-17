"""Rules for a photo someone uploads: what is accepted, judged by its bytes.

Shared by every photo upload (farm photos, task-form photos) so they can't
disagree on the formats or the size limit. Storing goes through the R2
client and db.storage; this module only decides what a photo is.
"""

MAX_IMAGE_BYTES = 5 * 1024 * 1024
# How long a signed link to a private photo works.
IMAGE_URL_SECONDS = 60 * 60

TOO_BIG = "รูปต้องมีขนาดไม่เกิน 5 MB"
WRONG_TYPE = "รองรับเฉพาะไฟล์ JPG, PNG หรือ WEBP"


def image_type(data: bytes) -> tuple[str, str] | None:
    """(mime type, extension) from the file's first bytes, for the formats
    accepted. The name and the client's claimed type are not trusted."""
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    return None
