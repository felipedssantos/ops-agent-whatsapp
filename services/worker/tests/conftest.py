import os
from urllib.parse import urlparse

import pytest

# Mesmo guard de services/api/tests/conftest.py (imagens separadas, sem import cruzado).
DEFAULT_TEST_DATABASE_URL = "postgresql://ops:ops_dev_password@localhost:5432/ops_agent"
ALLOWED_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
ALLOWED_SCHEMES = frozenset({"postgres", "postgresql"})


def validate_test_database_url(url: str, *, test_env: str | None = None) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in ALLOWED_SCHEMES:
        raise ValueError(
            f"TEST_DATABASE_URL scheme inválido: {parsed.scheme!r}. "
            "Use 'postgresql://' ou 'postgres://'."
        )

    allowed_hosts = set(ALLOWED_LOCAL_HOSTS)
    if test_env == "docker":
        allowed_hosts.add("postgres")

    host = (parsed.hostname or "").lower()
    if host not in allowed_hosts:
        raise ValueError(
            f"TEST_DATABASE_URL aponta para host não-local ({host!r}). "
            f"Hosts permitidos: {sorted(allowed_hosts)}."
        )

    return url


def pytest_configure(config: pytest.Config) -> None:
    test_db_url = os.getenv("TEST_DATABASE_URL", DEFAULT_TEST_DATABASE_URL)
    test_env = os.getenv("TEST_ENV")
    try:
        validate_test_database_url(test_db_url, test_env=test_env)
    except ValueError as exc:
        raise pytest.UsageError(str(exc)) from exc
