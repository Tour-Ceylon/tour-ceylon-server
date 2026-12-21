from app.config.settings import Settings

R2_VARS = [
    "R2_ACCOUNT_ID",
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
    "R2_BUCKET",
    "R2_PUBLIC_BASE_URL",
    "STORAGE_KEY_PREFIX",
]


def _clean_settings(monkeypatch) -> Settings:
    for name in R2_VARS:
        monkeypatch.delenv(name, raising=False)
    # Ignore any local .env so the test only sees defaults.
    return Settings(_env_file=None)


def test_settings_load_without_r2_env(monkeypatch):
    settings = _clean_settings(monkeypatch)

    assert settings.R2_ACCOUNT_ID is None
    assert settings.R2_ACCESS_KEY_ID is None
    assert settings.R2_SECRET_ACCESS_KEY is None
    assert settings.R2_BUCKET is None
    assert settings.R2_PUBLIC_BASE_URL is None


def test_storage_key_prefix_defaults_to_tour_ceylon(monkeypatch):
    assert _clean_settings(monkeypatch).STORAGE_KEY_PREFIX == "tour-ceylon"


def test_r2_settings_read_from_env(monkeypatch):
    monkeypatch.setenv("R2_BUCKET", "my-bucket")
    monkeypatch.setenv("STORAGE_KEY_PREFIX", "custom")
    settings = Settings(_env_file=None)

    assert settings.R2_BUCKET == "my-bucket"
    assert settings.STORAGE_KEY_PREFIX == "custom"
