"""Page choices are UI defaults, not a protocol enum. Retain the present upper cap."""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from workshop_api.generation_routes import generation_router
from workshop_api.platform.metadata import Page


class ListService:
    async def list_jobs(self, _scope, page, page_size, keyword, source, phase):
        return {"page": page, "pageSize": page_size, "keyword": keyword, "source": source, "phase": phase}


async def identity(_request):
    return SimpleNamespace(
        nt="member", team_id="team", can_read=True, can_edit=True,
        is_admin=False, explicit_workspace=False, owns_active_team=True,
        admin_role_create_time=None, actor_user_id="actor",
    )


app = FastAPI()
app.include_router(generation_router(ListService(), identity))


@pytest.mark.parametrize("size", [1, 8, 9, 17, 18, 35, 36])
def test_existing_page_budget_no_longer_has_arbitrary_enum(size):
    with TestClient(app) as client:
        result = client.post("/api/workbench/v1/job/list", json={"page": 1, "pageSize": size, "keyword": "   "})
        assert result.status_code == 200, result.text
        assert result.json()["data"]["pageSize"] == size
        assert result.json()["data"]["keyword"] is None
    assert Page.model_validate({"pageSize": size}).pageSize == size


@pytest.mark.parametrize("size", [0, 37, True, "9"])
def test_page_count_remains_bounded_and_strict(size):
    with TestClient(app) as client:
        result = client.post("/api/workbench/v1/job/list", json={"page": 1, "pageSize": size})
        assert result.status_code == 422
    with pytest.raises(ValidationError):
        Page.model_validate({"pageSize": size})


def test_job_list_uses_normalized_nonempty_search():
    with TestClient(app) as client:
        result = client.post("/api/workbench/v1/job/list", json={"page": 1, "pageSize": 1, "keyword": " ABC "})
        assert result.status_code == 200
        assert result.json()["data"]["keyword"] == "ABC"
