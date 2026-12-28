"""Pure boundary checks for canonical file identities and stateless cut tokens."""

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

from workshop_api.platform.editor import render_cache_scope
from workshop_api.platform.file_ops import manifest_keys
from workshop_api.platform.garbage import _owned_asset_key, _safe_key
from workshop_api.platform.surface_cut import _decode_preview, _encode_preview


def test_manifest_exact_keys_and_private_cache_identity():
    assert manifest_keys(
        {
            "model": {"key": "a"},
            "views": {"front": {"key": "b"}},
            "extras": [{"key": "c"}],
            "dependencies": [{"key": "d", "sourceAssetId": "not-a-key"}],
        }
    ) == {"a", "b", "c", "d"}
    assert UUID(render_cache_scope("TEAM1")).version == 5
    assert render_cache_scope("TEAM1") == render_cache_scope("TEAM1")
    assert render_cache_scope("TEAM1") != render_cache_scope("TEAM2")


def test_gc_cannot_delete_other_asset_key_or_traversal():
    asset = uuid4()
    path = f"robotic_workshop/3d_workbench/TEAM1/2026/12/28/assets/{asset}/candidate/{uuid4()}/model.glb"
    assert _safe_key(path)
    assert _owned_asset_key(path, asset)
    assert not _owned_asset_key(path, uuid4())
    assert not _safe_key(path.replace("/model.glb", "/../model.glb"))


def test_stateless_preview_receipt_is_bound_to_actor_team_asset_revision_and_expiry():
    key = b"fixture-secret-not-used-in-production"
    target = SimpleNamespace(assetId=uuid4(), expectedRevision=3)
    p = SimpleNamespace(nt="one", team_id="TEAM1")
    payload = {
        "asset": str(target.assetId),
        "actor": p.nt,
        "team": p.team_id,
        "revision": 3,
        "expiry": datetime.now(timezone.utc).timestamp() + 60,
        "recipe": {"sourceSha256": "a" * 64},
        "derived": "b" * 64,
        "faces": 16,
    }
    token = _encode_preview(key, payload)
    assert _decode_preview(key, token, p, target) == payload
    for wrong_actor, wrong_target, wrong_token in (
        (SimpleNamespace(nt="two", team_id="TEAM1"), target, token),
        (SimpleNamespace(nt="one", team_id="TEAM2"), target, token),
        (p, SimpleNamespace(assetId=target.assetId, expectedRevision=4), token),
        (p, target, token[:-1] + ("1" if token[-1] != "1" else "2")),
        (p, target, _encode_preview(key, {**payload, "expiry": 0})),
    ):
        with pytest.raises(HTTPException) as failure:
            _decode_preview(key, wrong_token, wrong_actor, wrong_target)
        assert failure.value.status_code == 409
