"""The API's contract: what it promises, who may call it, and what it says when asked wrongly.

The auth sweep walks the app's own OpenAPI schema rather than a hand-written list, so a route
added later is covered the day it appears.
"""

import pytest

from conftest import register

#: Paths that are meant to be reachable without a token.
PUBLIC = {
    "/api/v1/auth/register", "/api/v1/auth/login", "/api/v1/auth/google",
    "/api/v1/auth/password-reset/request", "/api/v1/auth/password-reset/confirm",
    "/api/v1/auth/phone/sign-up", "/api/v1/auth/phone/verify", "/api/v1/auth/phone/login",
    "/api/v1/auth/phone/resend", "/api/v1/auth/phone/password-reset/request",
    "/api/v1/auth/phone/password-reset/confirm",
    "/api/v1/health", "/health", "/api/v1/system/health",
}


def _routes(client):
    schema = client.app.openapi()
    for path, methods in schema["paths"].items():
        for method in methods:
            if method.lower() in ("get", "post", "patch", "delete", "put"):
                yield method.upper(), path


def test_the_openapi_schema_is_well_formed(make_client):
    schema = make_client().app.openapi()
    assert schema["openapi"].startswith("3.")
    assert schema["info"]["title"]
    assert schema["paths"], "no routes are documented"
    for path, methods in schema["paths"].items():
        for method, spec in methods.items():
            assert spec.get("responses"), f"{method.upper()} {path} documents no responses"


def test_every_route_that_is_not_public_refuses_an_anonymous_call(make_client):
    """Table 6-5, "Insecure API Endpoints": proved for every route the app exposes, not a sample."""
    client = make_client()
    unprotected = []
    for method, path in _routes(client):
        if path in PUBLIC:
            continue
        url = path.replace("{submission_id}", "1").replace("{id}", "1")
        response = client.request(method, url, json={})
        if response.status_code != 401:
            unprotected.append(f"{method} {path} -> {response.status_code}")
    assert not unprotected, "these answered without a token:\n  " + "\n  ".join(unprotected)


def test_a_junk_token_is_refused(make_client):
    client = make_client()
    for token in ("junk", "Bearer", "", "a.b.c"):
        answer = client.get("/api/v1/predictions", headers={"Authorization": f"Bearer {token}"})
        assert answer.status_code == 401


def test_one_account_cannot_read_or_delete_another_account_s_prediction(make_client, toy_bundle):
    """Tenant isolation, in the only form this app has: submissions belong to one user."""
    client = make_client(toy_bundle)
    mine = register(client, email="mine@example.com")
    theirs = register(client, email="theirs@example.com")

    created = client.post("/api/v1/predictions", json={"smiles": "NC(=O)c1ccccc1"}, headers=mine)
    assert created.status_code == 201, created.text
    submission_id = created.json()["id"]

    assert client.get(f"/api/v1/predictions/{submission_id}", headers=theirs).status_code == 404
    assert client.delete(f"/api/v1/predictions/{submission_id}", headers=theirs).status_code == 404
    assert client.get(f"/api/v1/predictions/{submission_id}", headers=mine).status_code == 200


@pytest.mark.parametrize("body, expected", [
    ({}, 422),                                   # nothing sent
    ({"smiles": ""}, 422),                       # empty
    ({"smiles": "   "}, 422),                    # whitespace
    ({"smiles": "C" * 5000}, 422),               # past SMILES_MAX
    ({"smiles": "ZZZTOP"}, 422),                 # a well-formed request, invalid chemistry
    ({"smiles": "[Na+].[Cl-]"}, 422),            # no carbon
    ({"smiles": 42}, 422),                       # wrong type
])
def test_bad_input_gets_the_right_status_code(make_client, body, expected):
    client = make_client()
    auth = register(client)
    assert client.post("/api/v1/predictions", json=body, headers=auth).status_code == expected


def test_an_error_body_always_explains_itself(make_client):
    client = make_client()
    auth = register(client)
    answer = client.post("/api/v1/predictions", json={"smiles": "ZZZTOP"}, headers=auth)
    detail = answer.json()["detail"]
    assert isinstance(detail, str) and len(detail) > 10, "the app shows this text to the user"


def test_a_missing_prediction_is_404_not_500(make_client):
    client = make_client()
    auth = register(client)
    assert client.get("/api/v1/predictions/999999", headers=auth).status_code == 404


def test_repeated_wrong_passwords_are_rate_limited(make_client):
    """Table 6-5, "Weak Passwords": guessing is slowed down, not just discouraged."""
    client = make_client()
    register(client)
    codes = [
        client.post("/api/v1/auth/login",
                    json={"email": "noor@example.com", "password": f"Wrong-guess{i}1"}).status_code
        for i in range(12)
    ]
    assert 429 in codes, f"no rate limit kicked in across 12 attempts: {sorted(set(codes))}"
    assert codes.count(401) >= 1, "the first few attempts should be ordinary failures"
