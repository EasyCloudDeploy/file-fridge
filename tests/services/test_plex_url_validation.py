"""SSRF validation for Plex URL settings."""

import pytest

from app.services.instance_config_service import instance_config_service


@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254",
        "https://169.254.169.254",
        "http://0.0.0.0",
        "http://[::]",
        "https://user:pass@plex.local",
        "https://plex.local?foo=bar",
    ],
)
def test_validate_plex_url_rejects_ssrf_vectors(url: str):
    with pytest.raises(ValueError):
        instance_config_service._validate_plex_url(url)


def test_validate_plex_url_allows_loopback_http():
    assert (
        instance_config_service._validate_plex_url("http://127.0.0.1:32400")
        == "http://127.0.0.1:32400"
    )
