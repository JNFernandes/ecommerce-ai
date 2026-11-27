"""The harness is top of the stack and never shipped (US-09 T002)."""

import ast
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

from ecommerce_ai.evals.config import REPO_ROOT, ConfigError, EvalConfig, load_config

SRC = REPO_ROOT / "src" / "ecommerce_ai"


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
        elif isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
    return names


def test_should_not_import_evals_when_outside_the_evals_package() -> None:
    offenders = [
        str(path.relative_to(SRC))
        for path in SRC.rglob("*.py")
        if "evals" not in path.relative_to(SRC).parts
        and any(name.startswith("ecommerce_ai.evals") for name in _imports(path))
    ]
    assert offenders == []


def test_should_leave_the_evals_package_out_when_building_the_wheel(tmp_path: Path) -> None:
    uv = shutil.which("uv")
    assert uv is not None
    command = [uv, "build", "--wheel", "--offline", "-q", "-o", str(tmp_path)]
    subprocess.run(command, cwd=REPO_ROOT, check=True)  # noqa: S603 - fixed arguments, no shell
    (wheel,) = tmp_path.glob("*.whl")
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
    assert any(name.startswith("ecommerce_ai/") for name in names)
    assert [name for name in names if "/evals/" in name] == []


def test_should_keep_the_evals_package_out_when_building_the_image() -> None:
    ignored = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert "src/ecommerce_ai/evals" in ignored


def test_should_load_the_committed_config_when_it_is_valid() -> None:
    config = load_config()
    assert isinstance(config, EvalConfig)
    assert (config.fail_under, config.retry_failed, config.concurrency) == (0.9, 1, 3)
    assert config.require_tags == ("safety_critical",)


def test_should_name_the_file_when_the_config_is_invalid(tmp_path: Path) -> None:
    bad = tmp_path / "config.json"
    bad.write_text('{"model": ""}', encoding="utf-8")
    with pytest.raises(ConfigError, match=r"config\.json"):
        load_config(bad)
