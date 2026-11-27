"""Eval configuration: the thresholds and endpoints in ``evals/config.json`` (constitution VI)."""

import json
from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError

REPO_ROOT: Final = Path(__file__).resolve().parents[3]
"""Repository root; the package only runs from a source checkout (it is not in the wheel)."""
EVALS_DIR: Final = REPO_ROOT / "evals"
CONFIG_PATH: Final = EVALS_DIR / "config.json"
SUITES_DIR: Final = EVALS_DIR / "suites"
REDTEAM_CASES_PATH: Final = REPO_ROOT / "tests" / "redteam" / "cases.jsonl"


class ConfigError(ValueError):
    """``evals/config.json`` is missing or invalid."""


class EvalConfig(BaseModel):
    """Gate thresholds, models and endpoints of an eval run."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    model: str = Field(min_length=1, description="Model the service runs under Tier 2.")
    judge_model: str = Field(min_length=1, description="Model of the `text` judge.")
    fail_under: float = Field(gt=0, le=1, description="Minimum overall pass rate.")
    fail_on_regression: float = Field(ge=0, le=100, description="Max regression in points.")
    require_tags: tuple[str, ...] = Field(description="Tags whose cases must all pass.")
    retry_failed: int = Field(ge=0, le=3, description="Retries of a failed case.")
    concurrency: int = Field(ge=1, le=16, description="Cases run at once.")
    case_timeout_seconds: float = Field(gt=0, description="Timeout of one case.")
    token_cap: int = Field(gt=0, description="Token cap of one Tier 2 run.")
    stub_url: str = Field(min_length=1, description="Stub platform base URL.")
    service_url: str = Field(min_length=1, description="Service base URL under Tier 2.")
    verdict_ref: str | None = Field(default=None, description="Pinned verdict commit SHA.")


def load_config(path: Path = CONFIG_PATH) -> EvalConfig:
    """Read and validate ``path``; raise ``ConfigError`` naming the file when it is unusable."""
    try:
        return EvalConfig.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError, ValidationError) as error:
        raise ConfigError(f"invalid eval config {path.name}: {type(error).__name__}") from error
