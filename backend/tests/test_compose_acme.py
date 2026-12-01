"""The staging directory the certificate dialog's test runs against.

Read as text, like the other compose tests, so this runs wherever the repo is
checked out. The line sits in each file's shared env anchor, so the backend
and the worker both get it.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from app.core.config import Settings

REPO_ROOT = Path(__file__).resolve().parents[2]
STAGING = "https://acme-staging-v02.api.letsencrypt.org/directory"


def test_the_staging_directory_defaults_to_lets_encrypt_staging() -> None:
    assert Settings().acme_staging_directory_url == STAGING


@pytest.mark.parametrize(
    "compose_file", ["docker-compose.yml", "docker-compose.dev.yml", "docker-compose.ha.yml"]
)
def test_every_compose_file_passes_the_staging_directory(compose_file: str) -> None:
    path = REPO_ROOT / compose_file
    if not path.exists():  # pragma: no cover - partial checkout
        pytest.skip(f"{compose_file} not present")
    line = f"ACME_STAGING_DIRECTORY_URL: ${{ACME_STAGING_DIRECTORY_URL:-{STAGING}}}"
    assert line in path.read_text(encoding="utf-8")
