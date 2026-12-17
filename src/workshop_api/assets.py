"""Asset validation, source preservation and interaction mesh selection."""

import base64
import hashlib
import logging
import re
import unicodedata
import uuid

from fastapi import HTTPException

from .render_client import worker
from .store import get, put


def find(items, id):
    for item in items:
        if item["id"] == id:
            return item
    raise HTTPException(404, "Object not found in this project.")


def path(key, a):
    folder = "assemblies" if a["source"] == "assembly" else "assets"
    return key.rsplit("/", 1)[0] + "/" + folder + "/" + a.get("objectId", a["id"]) + "/"


def name_for(s, value, skip=""):
    name = unicodedata.normalize("NFKC", value).strip()
    if not 1 <= len(name) <= 64 or re.search(r'[\\/<>:*?"|\x00-\x1f]', name):
        raise HTTPException(422, "Enter a valid model name.")
    if any(
        a["name"].casefold() == name.casefold() and a["id"] != skip and not a.get("deleted")
        for a in s["assets"]
    ):
        raise HTTPException(409, "This name is already in use in the project.")
    return name


def asset(key, s, name, data, source, calibrated=False):
    a = dict(
        id=uuid.uuid4().hex,
        name=name_for(s, name),
        source=source,
        locked=source in ("library", "assembly"),
        calibrated=calibrated,
        version=1,
    )
    if source == "image" and not data.startswith(b"glTF"):
        raise HTTPException(422, "Image or video reconstruction must return a GLB file.")
    if source == "urdf" or (source in ("text", "library") and not data.startswith(b"glTF")):
        original = data
        data = worker("urdf", {"file": original})
        a.update(worker("rig", {"file": original}))
        zipped = original.startswith(b"PK")
        suffix, mime = ("zip", "application/zip") if zipped else ("urdf", "application/xml")
        a["sourceFile"] = "source." + suffix
        a["sourceDigest"] = hashlib.sha256(original).hexdigest()
        save_file(key, a, data)
        a["sourceDimensions"] = a["dimensions"].copy()
        put(path(key, a) + a["sourceFile"], original, mime)
    else:
        save_file(key, a, data)
    s["assets"].append(a)
    return a


def save_file(key, a, data):
    info = worker("inspect", {"asset": data}, interactionProxy=True)
    a["dimensions"] = info["dimensions"]
    a.pop("proxyDigest", None)
    if info.get("proxy"):
        try:
            proxy = base64.b64decode(info["proxy"], validate=True)
            if proxy.startswith(b"glTF") and len(proxy) < len(data):
                put(path(key, a) + "interaction.glb", proxy)
                a["proxyDigest"] = hashlib.sha256(proxy).hexdigest()
        except Exception:
            logging.getLogger(__name__).exception("Optional interaction GLB not saved")
    a["digest"] = hashlib.sha256(data).hexdigest()
    put(path(key, a) + "model.glb", data)


def interaction_file(key, a):
    if a.get("proxyDigest"):
        try:
            data = get(path(key, a) + "interaction.glb")
            if hashlib.sha256(data).hexdigest() == a["proxyDigest"]:
                return data
        except Exception:
            logging.getLogger(__name__).warning("Interaction GLB unavailable")
    return None


def files(key, s, preview=False):
    result = {}
    for id in dict.fromkeys(n["asset"] for n in s["nodes"]):
        a = find(s["assets"], id)
        data = interaction_file(key, a) if preview else None
        if data is None:
            data = get(path(key, a) + "model.glb")
            if hashlib.sha256(data).hexdigest() != a["digest"]:
                raise HTTPException(409, "The asset has changed. Reload it.")
        result[id] = data
        if sum(map(len, result.values())) > 64 * 1024**2:
            raise HTTPException(413, "The scene is too large.")
    return result


def node(a, x=0):
    return dict(id=uuid.uuid4().hex, asset=a["id"], position=[x, 0, 0], rotation=[0, 0, 0])


def visible_asset(s, id):
    a = find(s["assets"], id)
    if a.get("deleted"):
        raise HTTPException(404, "Object not found in this project.")
    return a
