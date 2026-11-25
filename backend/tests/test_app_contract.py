"""The contract between the Android app and this server.

Both suites can be green while the app is broken: the app's models live in Kotlin and nothing
has ever checked that they still match the JSON this server sends. These tests read the app's
own `ApiModels.kt`, pull out each wire field, and compare it with the server's OpenAPI schema.

The direction that matters most is app <- server. A Kotlin field with no default that the
server does not send is a crash on the next response, not a warning.
"""

import re
from pathlib import Path

import pytest

from app.config import Settings
from app.main import create_app

APP_MODELS = (Path(__file__).resolve().parents[2] / "android" / "app" / "src" / "main" /
              "java" / "com" / "inhibitai" / "app" / "data" / "remote" / "ApiModels.kt")

pytestmark = pytest.mark.skipif(not APP_MODELS.exists(), reason="the Android sources are not here")

#: Kotlin data class -> the schema the server documents for it.
PAIRS = {
    "SubmissionDto": "SubmissionOut",
    "PredictionDto": "PredictionOut",
    "UserDto": "UserOut",
    "ValidateResponse": "ValidateResponse",
    "BatchResponseDto": "BatchResponse",
    "BatchRowDto": "BatchRow",
    "ExplanationDto": "ExplanationResponse",
    "FragmentDto": "FragmentOut",
    "ModelInfoDto": "ModelInfo",
    "TokenResponse": "TokenResponse",
    "MessageResponse": "MessageResponse",
}

#: Fields the server always sends that the app has no use for. Listed rather than ignored
#: silently, so a field added later shows up as a decision to make.
IGNORED_ON_PURPOSE = {
    "UserDto": {"created_at"},                  # the app never shows when an account was made
    "PredictionDto": {"score_std"},             # the spread between model components; not on any screen
    "ModelInfoDto": {"ensemble_size", "featurizer", "predicts_pic50", "target"},  # Profile shows only the version
    "TokenResponse": {"expires_in"},            # the app waits for a 401 rather than tracking the clock
}

FIELD = re.compile(
    r"""(?:@SerialName\("(?P<wire>[^"]+)"\)\s*)?val\s+(?P<name>\w+)\s*:\s*[^=,\n]+(?P<default>=)?""")


def kotlin_classes() -> dict[str, dict[str, bool]]:
    """Each data class in ApiModels.kt -> {wire field name: has a default}."""
    source = APP_MODELS.read_text(encoding="utf-8")
    classes: dict[str, dict[str, bool]] = {}
    for match in re.finditer(r"data class (\w+)\(((?:[^()]|\([^()]*\))*)\)", source, re.S):
        name, body = match.group(1), match.group(2)
        # Comments first: a // line can hold the word "val" and would be read as a field.
        body = "\n".join(line.split("//")[0] for line in body.split("\n"))
        fields = {}
        for found in FIELD.finditer(body):
            fields[found.group("wire") or found.group("name")] = bool(found.group("default"))
        classes[name] = fields
    return classes


@pytest.fixture(scope="module")
def schemas() -> dict:
    app = create_app(Settings(_env_file=None, jwt_secret="x" * 32, preload_model=False,
                              allow_stub_model=True, pubchem_lookup=False))
    return app.openapi()["components"]["schemas"]


@pytest.fixture(scope="module")
def kotlin() -> dict:
    return kotlin_classes()


def test_the_app_models_file_was_understood(kotlin):
    """If the parser silently found nothing, every other test here would pass for free."""
    assert len(kotlin) > 20, "ApiModels.kt should hold more than twenty data classes"
    assert kotlin["SubmissionDto"]["canonical_smiles"] is False
    assert kotlin["SubmissionDto"]["cached"] is True, "`cached` has a default in the app"


@pytest.mark.parametrize("dto, schema_name", PAIRS.items())
def test_every_field_the_app_requires_is_one_the_server_sends(dto, schema_name, kotlin, schemas):
    """A Kotlin field without a default must exist in the server's schema, or parsing fails."""
    required_by_app = {field for field, has_default in kotlin[dto].items() if not has_default}
    sent_by_server = set(schemas[schema_name]["properties"])
    missing = required_by_app - sent_by_server
    assert not missing, (
        f"{dto} needs {sorted(missing)}, which {schema_name} does not send. "
        "The app would fail to parse this response.")


@pytest.mark.parametrize("dto, schema_name", PAIRS.items())
def test_the_app_knows_about_every_field_the_server_requires(dto, schema_name, kotlin, schemas):
    """The other direction: a field the server always sends that the app has never heard of is
    not a crash, but it is something the backend offers and the screen never shows. The ones
    below are deliberate; anything new has to be looked at."""
    always_sent = set(schemas[schema_name].get("required", []))
    unknown = always_sent - set(kotlin[dto]) - IGNORED_ON_PURPOSE.get(dto, set())
    assert not unknown, (
        f"{schema_name} always sends {sorted(unknown)} and {dto} ignores it. Either show it in "
        f"the app or add it to IGNORED_ON_PURPOSE with a reason.")


def test_the_calibrated_flag_survives_the_whole_way(kotlin, schemas):
    """It decides whether a score may be shown as a percentage, so it has to reach the app."""
    assert "calibrated" in schemas["PredictionOut"]["properties"]
    assert "calibrated" in kotlin["PredictionDto"]


def test_the_endpoints_the_app_calls_all_exist(schemas):
    """Every path in the app's Retrofit interface must be a path this server serves."""
    api = (APP_MODELS.parent / "InhibitApi.kt").read_text(encoding="utf-8")
    called = set(re.findall(r'@(?:GET|POST|PATCH|DELETE|PUT)\("([^"]+)"\)', api))
    app = create_app(Settings(_env_file=None, jwt_secret="x" * 32, preload_model=False,
                              allow_stub_model=True, pubchem_lookup=False))
    served = set(app.openapi()["paths"])
    missing = []
    for path in called:
        # Retrofit writes {id}; the server writes its own parameter names.
        pattern = "^/" + re.sub(r"\{[^}]+\}", r"\\{[^}]+\\}", path) + "$"
        if not any(re.match(pattern, served_path) for served_path in served):
            missing.append(path)
    assert not missing, f"the app calls paths this server does not serve: {sorted(missing)}"
