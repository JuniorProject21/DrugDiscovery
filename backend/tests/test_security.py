"""The mitigations claimed in Table 6-5 of the report, proved rather than asserted.

One test per row where a test is possible. The names are written so the test output reads as
evidence: a reader can match each line here to a row of that table.
"""

import logging

import pytest

from conftest import register


@pytest.fixture
def client(make_client):
    """A server with no model loaded: enough for everything here except the two tests that
    actually predict, which ask for a toy bundle of their own."""
    return make_client()

INJECTION_STRINGS = [
    "'; DROP TABLE users; --",
    "' OR '1'='1",
    "1; DELETE FROM submissions WHERE 1=1; --",
    "c1ccccc1'); DROP TABLE molecules; --",
    "\\'; UPDATE users SET password_hash='x' WHERE '1'='1",
    "' UNION SELECT password_hash FROM users --",
]


# ---------- Row 1: weak passwords ----------

@pytest.mark.parametrize("password", ["password123", "Password", "12345678", "qwertyuiop"])
def test_weak_passwords_are_refused_at_sign_up(client, password):
    answer = client.post("/api/v1/auth/register", json={
        "email": "new@example.com", "password": password, "full_name": "New"})
    assert answer.status_code == 422
    assert "password" in answer.json()["detail"].lower()


def test_password_guessing_is_rate_limited(client):
    register(client)
    codes = [client.post("/api/v1/auth/login",
                         json={"email": "noor@example.com", "password": f"Guess-number{i}1"}).status_code
             for i in range(12)]
    assert 429 in codes


def test_a_stored_password_is_salted_and_hashed(client):
    """Two accounts with the same password must not have the same hash."""
    from app.data.models import User

    register(client, email="one@example.com", password="Same-password11")
    register(client, email="two@example.com", password="Same-password11")
    with client.app.state.container.session_factory() as session:
        hashes = [u.password_hash for u in session.query(User).all()]
    assert len(set(hashes)) == len(hashes), "identical passwords produced identical hashes"
    assert all(h.startswith("$2") for h in hashes), "not a bcrypt hash"
    assert all("Same-password11" not in h for h in hashes)


# ---------- Row 2: SQL injection ----------

@pytest.mark.parametrize("payload", INJECTION_STRINGS)
def test_injection_through_the_smiles_field_changes_nothing(client, payload, toy_bundle, make_client):
    """The SMILES box is the text field Table 6-5 names. Two things must hold: the string is
    refused as chemistry, and the database is untouched afterwards."""
    from app.data.models import User

    predicting = make_client(toy_bundle)
    auth = register(predicting)
    before = predicting.get("/api/v1/predictions", headers=auth).json()["items"]

    answer = predicting.post("/api/v1/predictions", json={"smiles": payload}, headers=auth)
    assert answer.status_code == 422, "an injection string must not be accepted as a molecule"

    with predicting.app.state.container.session_factory() as session:
        assert session.query(User).count() == 1, "the users table is still there with its row"
    after = predicting.get("/api/v1/predictions", headers=auth).json()["items"]
    assert len(after) == len(before)


@pytest.mark.parametrize("payload", INJECTION_STRINGS[:3])
def test_injection_through_the_search_and_login_fields_changes_nothing(client, payload):
    from app.data.models import User

    register(client)
    client.post("/api/v1/auth/login", json={"email": payload, "password": payload})
    client.post("/api/v1/auth/phone/login", json={"phone": payload, "password": payload})
    with client.app.state.container.session_factory() as session:
        assert session.query(User).count() == 1


def test_a_renamed_compound_cannot_carry_sql_into_the_database(client, toy_bundle, make_client):
    """Rename is the one place a user's free text is stored, so it is the one worth checking."""
    from app.data.models import User

    predicting = make_client(toy_bundle)
    auth = register(predicting)
    created = predicting.post("/api/v1/predictions", json={"smiles": "NC(=O)c1ccccc1"}, headers=auth)
    submission_id = created.json()["id"]

    predicting.patch(f"/api/v1/predictions/{submission_id}",
                     json={"name": "'; DROP TABLE users; --"}, headers=auth)

    with predicting.app.state.container.session_factory() as session:
        assert session.query(User).count() == 1, "the users table survived"
    stored = predicting.get(f"/api/v1/predictions/{submission_id}", headers=auth)
    assert stored.status_code == 200
    assert stored.json()["name"] == "'; DROP TABLE users; --", "stored as text, not executed"


# ---------- Row 3: insecure API endpoints ----------
# The sweep over every route lives in test_api_contract.py; this is the single clearest case.

def test_the_model_cannot_be_reached_without_a_token(make_client, toy_bundle):
    client = make_client(toy_bundle)
    assert client.post("/api/v1/predictions", json={"smiles": "CCO"}).status_code == 401
    assert client.post("/api/v1/predictions/batch", json={"smiles": ["CCO"]}).status_code == 401


# ---------- Row 4: session hijacking ----------

def test_every_sign_in_issues_a_new_token(client):
    register(client)
    first = client.post("/api/v1/auth/login",
                        json={"email": "noor@example.com", "password": "Correct-horse9"}).json()["access_token"]
    second = client.post("/api/v1/auth/login",
                         json={"email": "noor@example.com", "password": "Correct-horse9"}).json()["access_token"]
    assert first != second, "the same token was handed out twice"


def test_a_token_from_another_secret_is_refused(client):
    """A forged token signed with the wrong key must not be accepted."""
    import jwt

    forged = jwt.encode({"sub": "1", "exp": 9999999999}, "not-the-servers-secret", algorithm="HS256")
    assert client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {forged}"}).status_code == 401


def test_an_expired_token_is_refused(client):
    import jwt

    secret = client.app.state.container.settings.jwt_secret
    expired = jwt.encode({"sub": "1", "iat": 0, "exp": 1}, secret, algorithm="HS256")
    assert client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {expired}"}).status_code == 401


# ---------- Row 5: insecure data storage ----------

def test_no_response_ever_contains_a_password_or_a_hash(client):
    auth = register(client)
    for path in ("/api/v1/auth/me", "/api/v1/predictions"):
        body = client.get(path, headers=auth).text
        assert "Correct-horse9" not in body
        assert "$2b$" not in body and "password_hash" not in body


# ---------- Row 6: denial of service ----------

def test_one_account_cannot_run_unlimited_batches(make_client, toy_bundle):
    """Batch is the most expensive thing the server does, so it has the tightest cap."""
    client = make_client(toy_bundle)
    auth = register(client)
    codes = [client.post("/api/v1/predictions/batch",
                         json={"smiles": ["CCO"], "save": False}, headers=auth).status_code
             for _ in range(12)]
    assert 429 in codes, f"no cap on repeated batches: {sorted(set(codes))}"


def test_a_very_long_input_is_rejected_before_the_model_sees_it(client):
    auth = register(client)
    answer = client.post("/api/v1/predictions", json={"smiles": "C" * 100_000}, headers=auth)
    assert answer.status_code == 422, "a huge string must be refused by the schema, not parsed"


# ---------- Row 7: insufficient logging ----------

def test_a_refused_sign_in_is_logged_as_a_warning(client, caplog):
    register(client)
    with caplog.at_level(logging.WARNING, logger="inhibitai.audit"):
        client.post("/api/v1/auth/login", json={"email": "noor@example.com", "password": "Wrong-password1"})
    assert any("auth.failed" in record.getMessage() for record in caplog.records), \
        "a failed sign-in left no trace in the log"


def test_the_log_never_contains_a_password_or_a_token(client, caplog):
    with caplog.at_level(logging.INFO, logger="inhibitai.audit"):
        auth = register(client, password="Secret-password1")
        client.get("/api/v1/predictions", headers=auth)
    written = "\n".join(r.getMessage() for r in caplog.records)
    assert "Secret-password1" not in written
    assert auth["Authorization"].split()[1] not in written
