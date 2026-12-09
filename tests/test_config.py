import pytest
from pydantic import ValidationError

from app.config import Settings


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("  7234567890 ", {7234567890}),
        ("123456789, 987654321", {123456789, 987654321}),
        ("123456789 987654321", {123456789, 987654321}),
        ("[123456789, 987654321]", {123456789, 987654321}),
        ('["123456789", "123456789"]', {123456789}),
        ("[]", set()),
        ("", set()),
    ],
)
def test_service_admin_ids_from_host_environment(monkeypatch, raw, expected):
    monkeypatch.setenv("SERVICE_ADMIN_IDS", raw)
    assert Settings(_env_file=None).service_admin_ids == expected


def test_service_admin_id_from_dotenv(monkeypatch, tmp_path):
    monkeypatch.delenv("SERVICE_ADMIN_IDS", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text('SERVICE_ADMIN_IDS="7234567890"\n', encoding="utf-8")
    assert Settings(_env_file=env_file).service_admin_ids == {7234567890}


@pytest.mark.parametrize(
    "raw",
    ["@handle", "0", "-123456789", "[true]", "[42.0]", "[12,", "4503599627370496"],
)
def test_invalid_service_admin_ids_are_rejected(monkeypatch, raw):
    monkeypatch.setenv("SERVICE_ADMIN_IDS", raw)
    with pytest.raises(ValidationError) as error:
        Settings(_env_file=None)
    assert error.value.errors()[0]["loc"][0] == "service_admin_ids"
