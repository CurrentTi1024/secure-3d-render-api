"""Provision approved, project-scoped Robot Library models as an operator."""

import argparse
import hashlib
import re
import unicodedata
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from .assets import URDF_SOURCE_TYPES, asset, urdf_source_suffix
from .library_taxonomy import BUILTIN_CATEGORIES, registered, search_key
from .schemas import MAX_UPLOAD_BYTES
from .store import project, staging_objects
from .vendor_metadata import UNCLASSIFIED_ID, VENDOR_PATTERN


class Entry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=64)
    category: str = Field(
        min_length=1,
        max_length=64,
        pattern=rf"^(?:{'|'.join(BUILTIN_CATEGORIES)}|custom-[a-z0-9]+(?:-[a-z0-9]+)*)$",
    )
    file: str
    sha256: str = Field(pattern="^[0-9a-f]{64}$")
    vendor: str | None = Field(default=None, pattern=VENDOR_PATTERN)
    vendorName: str | None = Field(default=None, max_length=80)

    @model_validator(mode="after")
    def validate_vendor(self):
        if self.vendor is None and self.vendorName is None:
            return self
        label = unicodedata.normalize("NFKC", self.vendorName or "").strip()
        if self.vendor in (None, UNCLASSIFIED_ID) or not label or not label.isprintable():
            raise ValueError("Provide both a stable vendor ID and a printable vendor name.")
        self.vendorName = label
        return self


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
        categories = BUILTIN_CATEGORIES.keys() | registered(state, "category").keys()
        approved_vendors = registered(state, "vendor")
    for entry in entries:
        if entry.category not in categories:
            raise ValueError("Use a library category defined for this project.")
        if entry.vendor in approved_vendors:
            official_label = approved_vendors[entry.vendor]
            if search_key(entry.vendorName) != search_key(official_label):
                raise ValueError("Vendor name does not match the registered vendor.")
            entry.vendorName = official_label
    with staging_objects() as staged:
        published = []
        updated = {}
        for row in entries:
            path = (manifest.parent / row.file).resolve(strict=True)
            suf = path.suffix.lower()
            if (
                Path(row.file).is_absolute()
                or not path.is_relative_to(manifest.parent)
                or suf[1:] not in ("glb", *URDF_SOURCE_TYPES)
            ):
                raise ValueError("Use a GLB, URDF, ZIP or 7z under the manifest directory.")
            with path.open("rb") as blob:
                data = blob.read(MAX_UPLOAD_BYTES + 1)
            if len(data) > MAX_UPLOAD_BYTES:
                raise ValueError(f"{path.name} exceeds 32 MiB.")
            if hashlib.sha256(data).hexdigest() != row.sha256:
                raise ValueError(f"{path.name} has an unexpected SHA-256 digest.")
            actual = ".glb" if data.startswith(b"glTF") else "." + urdf_source_suffix(data)
            if suf != actual:
                raise ValueError(f"Model content does not match the extension: {path.name}.")
            fingerprint = [row.name, row.category, row.sha256]
            # The original approved model name and bytes identify the asset;
            # taxonomy corrections must not generate a duplicate model.
            existing = next(
                (
                    item
                    for item in state["assets"]
                    if item["source"] == "library"
                    and isinstance(entry := item.get("libraryEntry"), list)
                    and len(entry) == 3
                    and entry[0] == row.name
                    and entry[2] == row.sha256
                ),
                None,
            )
            vendor_fields = (
                {"vendor": row.vendor, "vendorName": row.vendorName} if row.vendor else {}
            )
            fields = dict(category=row.category, libraryEntry=fingerprint, **vendor_fields)
            if existing is not None:
                if any(existing.get(field) != value for field, value in fields.items()):
                    existing.update(fields)
                    updated.setdefault(existing["id"], {}).update(fields)
                continue
            item = asset(key, state, row.name, data, "library", calibrated=True)
            item.update(fields)
            published.append(item)
        if published or updated:
            with project(key, revision) as current:
                for item in current["assets"]:
                    if item["id"] in updated:
                        item.update(updated[item["id"]])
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
