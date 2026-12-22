"""Offline-only inventory. Deliberately has no database or object-storage client."""

import argparse
import json
import re
from collections import Counter
from pathlib import Path

MAX_FIXTURE_BYTES = 32 * 1024 * 1024
DIGEST = re.compile(r"[0-9a-fA-F]{64}")
SOURCES = {"image", "text", "assembly", "urdf", "library", "upload", "demo"}
GEOMETRY = (
    "digest", "sourceFile", "sourceDigest", "dimensions", "sourceDimensions",
    "controls", "links", "locked", "source",
)


class InvalidFixture(ValueError):
    """A fixture is invalid; no project content is exposed."""


def obj(value):
    if not isinstance(value, dict):
        raise InvalidFixture()
    return value


def array(value):
    if not isinstance(value, list):
        raise InvalidFixture()
    return value


def identifier(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise InvalidFixture()
    return value


def version(value):
    if type(value) is not int or value < 1:
        raise InvalidFixture()
    return value


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InvalidFixture()
        result[key] = value
    return result


def refs(item):
    for key in ("manifest", "snapshot"):
        if key not in item:
            continue
        scene = item[key]
        if key == "snapshot" and isinstance(scene, list):
            yield from (
                (identifier(obj(node).get("asset")), version(node.get("version")))
                for node in scene
            )
        else:
            scene = obj(scene)
            if type(scene.get("schemaVersion")) is not int or scene["schemaVersion"] != 1:
                raise InvalidFixture()
            for node in array(scene.get("instances")):
                node = obj(node)
                yield identifier(node.get("assetId")), version(node.get("assetVersion"))


def compatible_geometry(current, historical):
    for asset in (current, historical):
        values = [asset.get("digest")]
        if asset.get("sourceFile"):
            values.append(asset.get("sourceDigest"))
        if any(not isinstance(digest, str) or not DIGEST.fullmatch(digest) for digest in values):
            return None
    return all(current.get(k) == historical.get(k) for k in GEOMETRY)


def inventory(fixture):
    """Report counts only. Metadata matching is not an object-integrity attestation."""
    fixture = obj(fixture)
    if set(fixture) != {"projects"}:
        raise InvalidFixture()
    projects = set()
    counts, sources = Counter(), Counter()
    for row in array(fixture["projects"]):
        row = obj(row)
        if set(row) != {"id", "body"}:
            raise InvalidFixture()
        key = identifier(row["id"])
        if key in projects:
            raise InvalidFixture()
        projects.add(key)
        project = obj(row["body"])
        current, historical, pinned = {}, {}, []
        for asset in array(project.get("assets")):
            asset = obj(asset)
            ident = identifier(asset.get("id"))
            if ident in current:
                raise InvalidFixture()
            version(asset.get("version"))
            current[ident] = asset
            source = asset.get("source")
            sources[source if isinstance(source, str) and source in SOURCES else "other"] += 1
            counts["assets"] += 1
            if asset.get("deleted"):
                counts["soft_deleted_assets"] += 1
            if "manifest" in asset or "snapshot" in asset:
                counts["assembly_records"] += 1
            pinned.extend(refs(asset))
        for ident, versions in obj(project.get("history", {})).items():
            for key_version, item in obj(versions).items():
                item = obj(item)
                v = version(item.get("version"))
                if item.get("id") != ident or key_version != str(v):
                    raise InvalidFixture()
                historical[ident, v] = item
                counts["historical_versions"] += 1
                latest = current.get(ident)
                if latest is None:
                    counts["orphan_history"] += 1
                elif v >= latest["version"]:
                    counts["inconsistent_history"] += 1
                else:
                    same = compatible_geometry(latest, item)
                    if same is None:
                        counts["unverified_historical_geometry"] += 1
                    elif not same:
                        counts["divergent_historical_geometry"] += 1
                pinned.extend(refs(item))
        for ident, v in pinned:
            counts["pinned_references"] += 1
            latest = current.get(ident)
            if latest is None or (v != latest["version"] and (ident, v) not in historical):
                counts["unresolved_pinned_references"] += 1
            elif latest["version"] != v:
                counts["references_to_historical_versions"] += 1
            if latest and latest.get("deleted"):
                counts["references_to_soft_deleted_assets"] += 1
        stacks = [array(project.get("nodes", []))]
        for key in ("undo", "redo"):
            stacks.extend(array(project.get(key, [])))
        for stack in stacks:
            for node in array(stack):
                ident = identifier(obj(node).get("asset"))
                counts["legacy_scene_references"] += 1
                if ident not in current:
                    counts["unresolved_legacy_scene_references"] += 1
        for job in obj(project.get("jobs", {})).values():
            job = obj(job)
            counts["legacy_jobs"] += 1
            status = job.get("status")
            if status == "pending":
                counts["legacy_active_jobs"] += 1
            elif status == "ready":
                counts["legacy_pending_review_jobs"] += 1
            elif status not in ("failed", "saved", "discarded"):
                counts["unrecognized_legacy_job_status"] += 1
    return {
        "mode": "offline_inventory_only",
        "projects": len(projects),
        "counts": dict(sorted(counts.items())),
        "asset_sources": dict(sorted(sources.items())),
        "cutover_approved": False,
        "required_review": [
            "verified official event/team mappings",
            "object existence and integrity",
            "preservation of pinned versions and active jobs",
        ],
    }


def rejected_constant(_):
    raise InvalidFixture()


def main(argv=None):
    parser = argparse.ArgumentParser(description="Inventory a synthetic or disposable fixture.")
    parser.add_argument("--fixture", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        with args.fixture.open("rb") as file:
            raw = file.read(MAX_FIXTURE_BYTES + 1)
        if len(raw) > MAX_FIXTURE_BYTES:
            raise InvalidFixture()
        result = inventory(json.loads(
            raw, object_pairs_hook=unique_pairs, parse_constant=rejected_constant,
        ))
    except (OSError, ValueError, OverflowError, RecursionError):
        print(json.dumps({"error": "Invalid or unavailable offline fixture"}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
