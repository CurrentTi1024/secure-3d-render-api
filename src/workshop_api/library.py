"""Provision approved, project-scoped Robot Library models as an operator."""

import argparse
import hashlib
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from .assets import asset
from .schemas import MAX_UPLOAD_BYTES
from .store import project, staging_objects


class Entry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=64)
    category: Literal["arm", "gripper", "part"]
    file: str
    sha256: str = Field(pattern="^[0-9a-f]{64}$")


def provision(key: str, manifest: Path):
    if not re.fullmatch(r"[0-9]{4}/[a-zA-Z0-9_-]{1,64}/[a-zA-Z0-9_-]{1,64}", key):
        raise ValueError("Use YYYY/team/project.")
    manifest = manifest.resolve(strict=True)
    with manifest.open("rb") as source:
        raw = source.read(128 * 1024 + 1)
    if len(raw) > 128 * 1024:
        raise ValueError("Manifest exceeds 128 KiB.")
    entries = TypeAdapter(list[Entry]).validate_json(raw)
    if not 1 <= len(entries) <= 100:
        raise ValueError("Provide 1 to 100 entries per manifest.")
    with project(key) as state:
        revision = state["revision"]
    with staging_objects() as staged:
        published = []
        for row in entries:
            path = (manifest.parent / row.file).resolve(strict=True)
            suf = path.suffix.lower()
            if (
                Path(row.file).is_absolute()
                or not path.is_relative_to(manifest.parent)
                or suf not in (".glb", ".urdf", ".zip")
            ):
                raise ValueError("Use a GLB, URDF or ZIP under the manifest directory.")
            with path.open("rb") as blob:
                data = blob.read(MAX_UPLOAD_BYTES + 1)
            if len(data) > MAX_UPLOAD_BYTES:
                raise ValueError(f"{path.name} exceeds 32 MiB.")
            if hashlib.sha256(data).hexdigest() != row.sha256:
                raise ValueError(f"{path.name} has an unexpected SHA-256 digest.")
            actual = (
                ".glb"
                if data.startswith(b"glTF")
                else ".zip"
                if data.startswith(b"PK")
                else ".urdf"
            )
            if suf != actual:
                raise ValueError(f"Model content does not match the extension: {path.name}.")
            fingerprint = [row.name, row.category, row.sha256]
            if any(item.get("libraryEntry") == fingerprint for item in state["assets"]):
                continue
            item = asset(key, state, row.name, data, "library", calibrated=True)
            item.update(category=row.category, libraryEntry=fingerprint)
            published.append(item)
        if published:
            with project(key, revision) as current:
                current["assets"].extend(published)
                staged.clear()
        return len(published)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project")
    parser.add_argument("manifest", type=Path)
    args = parser.parse_args()
    print(f"Published {provision(args.project, args.manifest)} library assets.")


if __name__ == "__main__":
    main()
