"""Common multipart model validation, without storage side effects."""

import re
import unicodedata

from fastapi import HTTPException, UploadFile

from .assets import URDF_SOURCE_TYPES, urdf_source_suffix
from .schemas import MAX_UPLOAD_BYTES


def read_upload(file: UploadFile):
    _, dot, extension = (file.filename or "").lower().rpartition(".")
    if not dot or extension not in ("glb", *URDF_SOURCE_TYPES):
        raise HTTPException(
            415,
            "Upload a GLB, standalone URDF, or ZIP or 7z with one URDF and its dependencies.",
        )
    data = file.file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(413)
    content = "glb" if data.startswith(b"glTF") else urdf_source_suffix(data)
    if extension != content:
        raise HTTPException(422, "The model content does not match its file extension.")
    return extension, data


def display_name(name):
    return re.sub(
        r"(?:\.(?:zip|urdf|glb|7z))+$",
        "",
        unicodedata.normalize("NFKC", name).strip(),
        flags=re.IGNORECASE,
    )
