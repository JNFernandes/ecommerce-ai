"""``.env.example`` documents every setting the service reads, and its values are valid."""

import re
from pathlib import Path

from ecommerce_ai.infrastructure.settings import Settings

EXAMPLE = Path(__file__).resolve().parents[2] / ".env.example"


def _assigned_names() -> set[str]:
    return set(re.findall(r"^([A-Z][A-Z0-9_]*)=", EXAMPLE.read_text(encoding="utf-8"), re.M))


def test_should_list_every_setting_when_reading_the_env_example() -> None:
    expected = {name.upper() for name in Settings.model_fields}

    assert _assigned_names() == expected


def test_should_load_valid_settings_when_given_the_env_example() -> None:
    settings = Settings(_env_file=EXAMPLE)

    assert settings.user_daily_token_budget <= settings.daily_token_budget
    assert settings.anthropic_api_key is None
