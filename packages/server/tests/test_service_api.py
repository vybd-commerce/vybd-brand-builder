"""vybd-agent's service API: service token + act-as, structured brief fields, tick, advance."""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from server.config import Settings
from server.main import create_app
from server.models import BriefVersion

TOKEN = "svc-test-token"
CRON = "cron-test-secret"

FULL = {
    "one_liner": "Small-batch hot sauce made with Kerala chillies.",
    "customer": "Home cooks in their 30s who like heat and buy from farmers markets.",
    "problem": "Supermarket hot sauces taste of vinegar, not chilli.",
    "alternative": "They buy imported sauces or make their own badly.",
    "positioning": "The hot sauce that tastes of the chilli, not the bottle.",
    "product_price": "Three sauces at 8 to 10 pounds a bottle.",
    "channels": ["Farmers markets", "Instagram"],
    "competitors": ["Encona", "Hot Ones sauces"],
    "goals": "Sell 500 bottles in the first three months.",
    "name_directions": ["Kerala Fire", "Ghost Leaf"],
}


@pytest.fixture
def svc_client(services) -> TestClient:
    services.settings = Settings(admin_emails=frozenset(), service_token=TOKEN, cron_secret=CRON)
    return TestClient(create_app(services=services))


def svc_headers(act_as: str | None = None) -> dict:
    h = {"Authorization": f"Bearer {TOKEN}"}
    if act_as:
        h["X-Vybd-Act-As"] = act_as
    return h


@pytest.fixture
def actor(svc_client) -> dict:
    email = f"agent-{uuid.uuid4().hex[:8]}@example.com"
    r = svc_client.post("/v1/service/users", json={"email": email, "display_name": "Asha"},
                        headers=svc_headers())
    assert r.status_code == 200, r.text
    uid = r.json()["data"]["user"]["id"]
    r = svc_client.post("/v1/brands", json={"name": "Kerala Fire"}, headers=svc_headers(uid))
    assert r.status_code == 201, r.text
    return {"user_id": uid, "email": email, "brand_id": r.json()["data"]["brand"]["id"],
            "headers": svc_headers(uid)}


@pytest.mark.db
def test_service_auth_rejects_bad_tokens_and_unknown_act_as(svc_client) -> None:
    body = {"email": "x@example.com"}
    assert svc_client.post("/v1/service/users", json=body).status_code == 401
    bad = {"Authorization": "Bearer nope"}
    assert svc_client.post("/v1/service/users", json=body, headers=bad).status_code == 401
    r = svc_client.get(f"/v1/brands/{uuid.uuid4()}/brief?format=fields",
                       headers=svc_headers(str(uuid.uuid4())))
    assert r.status_code == 404
    r = svc_client.get("/v1/brands", headers=svc_headers("not-a-uuid"))
    assert r.status_code == 404


@pytest.mark.db
def test_service_token_disabled_when_unset(client) -> None:
    r = client.post("/v1/service/users", json={"email": "x@example.com"},
                    headers={"Authorization": "Bearer "})
    assert r.status_code == 401


@pytest.mark.db
def test_upsert_user_is_idempotent(svc_client) -> None:
    email = f"Same-{uuid.uuid4().hex[:6]}@Example.com"
    a = svc_client.post("/v1/service/users", json={"email": email}, headers=svc_headers())
    b = svc_client.post("/v1/service/users", json={"email": email.lower(), "display_name": "B"},
                        headers=svc_headers())
    assert a.status_code == b.status_code == 200
    ua, ub = a.json()["data"]["user"], b.json()["data"]["user"]
    assert ua["id"] == ub["id"] and ua["display_name"] == ub["display_name"]


@pytest.mark.db
def test_brief_fields_round_trip_and_versions(svc_client, actor, session_factory) -> None:
    bid, h = actor["brand_id"], actor["headers"]
    r = svc_client.get(f"/v1/brands/{bid}/brief?format=fields", headers=h)
    assert r.json()["data"] == {"version": 0, "fields": {}}

    r = svc_client.put(f"/v1/brands/{bid}/brief/fields", headers=h,
                       json={"fields": {"one_liner": FULL["one_liner"],
                                        "product_price": FULL["product_price"],
                                        "channels": FULL["channels"]}, "source": "mcp"})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["version"] == 1

    fields = svc_client.get(f"/v1/brands/{bid}/brief?format=fields", headers=h).json()["data"]
    assert fields["version"] == 1
    assert fields["fields"] == {"one_liner": FULL["one_liner"],
                                "product_price": FULL["product_price"],
                                "channels": FULL["channels"]}

    # Replace one section, clear another.
    r = svc_client.put(f"/v1/brands/{bid}/brief/fields", headers=h,
                       json={"fields": {"one_liner": "Hot sauce, gently.", "channels": ""},
                             "source": "mcp"})
    assert r.json()["data"]["version"] == 2
    fields = svc_client.get(f"/v1/brands/{bid}/brief?format=fields", headers=h).json()["data"]
    assert fields["fields"] == {"one_liner": "Hot sauce, gently.",
                                "product_price": FULL["product_price"]}

    with session_factory() as s:
        rows = s.scalars(select(BriefVersion).where(BriefVersion.brand_id == uuid.UUID(bid))
                         .order_by(BriefVersion.version)).all()
    assert [(v.version, v.source) for v in rows] == [(1, "mcp"), (2, "mcp")]


@pytest.mark.db
def test_full_fields_make_brief_eligible_then_run_via_service(svc_client, actor) -> None:
    bid, h = actor["brand_id"], actor["headers"]
    r = svc_client.get(f"/v1/brands/{bid}/score", headers=h)
    assert r.json()["data"]["score"]["eligible"] is False
    assert "product_price" in r.json()["data"]["score"]["missing"]

    r = svc_client.put(f"/v1/brands/{bid}/brief/fields", headers=h,
                       json={"fields": FULL, "source": "mcp"})
    assert r.json()["data"]["eligible"] is True
    assert svc_client.get(f"/v1/brands/{bid}/score", headers=h).json()["data"]["score"][
        "eligible"] is True

    # Service-submitted runs skip admin approval.
    r = svc_client.post(f"/v1/brands/{bid}/runs", headers=h)
    assert r.status_code == 201, r.text
    run = r.json()["data"]["run"]
    assert run["status"] == "queued" and run["completed_steps"] == []

    # Drive it to completion the way vybd-agent does.
    for _ in range(10):
        run = svc_client.post(f"/v1/runs/{run['id']}/advance?budget_s=200",
                              headers=h).json()["data"]["run"]
        if run["status"] == "completed":
            break
    assert run["status"] == "completed", run
    assert run["completed_steps"][-1] == "report"

    report = svc_client.get(f"/v1/runs/{run['id']}/report", headers=h)
    assert report.status_code == 200 and report.json()["data"]["report_md"]
    props = svc_client.get(f"/v1/brands/{bid}/proposals?status=pending", headers=h)
    items = props.json()["data"]["proposals"]
    assert items and all(p["origin_ref"] == run["id"] and p["value"] == p["text"]
                         for p in items)
    assert all(p["field"] != "product" and p["field"] != "price" for p in items)

    before = svc_client.get(f"/v1/brands/{bid}/brief?format=fields", headers=h).json()["data"]
    r = svc_client.post(f"/v1/brands/{bid}/proposals/{items[0]['id']}/accept", headers=h)
    assert r.status_code == 200, r.text
    after = svc_client.get(f"/v1/brands/{bid}/brief?format=fields", headers=h).json()["data"]
    assert after["version"] == before["version"] + 1


@pytest.mark.db
def test_other_users_brand_is_hidden_from_act_as(svc_client, actor) -> None:
    other = svc_client.post("/v1/service/users", json={"email": f"o-{uuid.uuid4().hex[:6]}@x.io"},
                            headers=svc_headers()).json()["data"]["user"]["id"]
    r = svc_client.get(f"/v1/brands/{actor['brand_id']}/brief?format=fields",
                       headers=svc_headers(other))
    assert r.status_code == 404


@pytest.mark.db
def test_internal_tick_requires_cron_secret(svc_client) -> None:
    assert svc_client.post("/internal/tick").status_code == 401
    bad = {"Authorization": "Bearer nope"}
    assert svc_client.post("/internal/tick", headers=bad).status_code == 401
    r = svc_client.post("/internal/tick", headers={"Authorization": f"Bearer {CRON}"})
    assert r.status_code == 200, r.text
    assert set(r.json()["data"]) == {"ran", "yielded", "budget_spent"}


@pytest.mark.db
def test_internal_tick_disabled_without_secret(client) -> None:
    assert client.post("/internal/tick", headers={"Authorization": "Bearer "}).status_code == 401


@pytest.mark.db
def test_brand_owner_handoff_preserves_brief_and_switches_access(svc_client, actor) -> None:
    brand_id = actor["brand_id"]
    brief_path = f"/v1/brands/{brand_id}/brief"
    response = svc_client.put(
        f"{brief_path}/fields", headers=actor["headers"],
        json={"fields": FULL, "source": "mcp"},
    )
    assert response.status_code == 200, response.text

    response = svc_client.post(f"/v1/brands/{brand_id}/runs", headers=actor["headers"])
    assert response.status_code == 201, response.text
    run_id = response.json()["data"]["run"]["id"]

    response = svc_client.post(
        "/v1/service/users", json={"email": f"next-{uuid.uuid4().hex}@example.com"},
        headers=svc_headers(),
    )
    assert response.status_code == 200, response.text
    next_owner = response.json()["data"]["user"]["id"]
    path = f"/v1/service/brands/{brand_id}/owner"
    body = {
        "transfer_id": str(uuid.uuid4()),
        "previous_transfer_id": None,
        "expected_owner_id": actor["user_id"],
        "new_owner_id": next_owner,
    }

    assert svc_client.put(path, json=body).status_code == 401
    stale = {**body, "expected_owner_id": str(uuid.uuid4())}
    assert svc_client.put(path, json=stale, headers=svc_headers()).status_code == 409
    missing = {**body, "new_owner_id": str(uuid.uuid4())}
    assert svc_client.put(path, json=missing, headers=svc_headers()).status_code == 404

    for _ in range(2):
        response = svc_client.put(path, json=body, headers=svc_headers())
        assert response.status_code == 200, response.text
        assert response.json()["data"] == {"owner_id": next_owner}

    assert svc_client.get(brief_path, headers=actor["headers"]).status_code == 404
    result = svc_client.get(f"{brief_path}?format=fields", headers=svc_headers(next_owner))
    assert result.status_code == 200, result.text
    assert result.json()["data"] == {"version": 1, "fields": FULL}
    assert svc_client.get(f"/v1/runs/{run_id}", headers=actor["headers"]).status_code == 404
    result = svc_client.get(f"/v1/runs/{run_id}", headers=svc_headers(next_owner))
    assert result.status_code == 200, result.text
    assert result.json()["data"]["run"]["id"] == run_id

    reverse = {
        "transfer_id": str(uuid.uuid4()),
        "previous_transfer_id": body["transfer_id"],
        "expected_owner_id": next_owner,
        "new_owner_id": actor["user_id"],
    }
    assert svc_client.put(path, json=reverse, headers=svc_headers()).status_code == 200
    assert svc_client.put(path, json=body, headers=svc_headers()).status_code == 409
