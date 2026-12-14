import pytest

from app.inference.keep_alive import backend_family, loopback_model_url


@pytest.mark.parametrize(
    ("host", "expected"), [("localhost", "127.0.0.1"), ("127.0.0.1", "127.0.0.1"), ("::1", "::1")]
)
def test_loopback_endpoint_builds_from_components(host, expected):
    url = loopback_model_url(host, 11434, "/api/ps")
    assert (url.scheme, url.host, url.port, url.path) == ("http", expected, 11434, "/api/ps")


@pytest.mark.parametrize(("host", "port"), [("example.org", 11434), ("localhost", 0), ("localhost", 65536)])
def test_loopback_endpoint_refuses_nonlocal_or_invalid_endpoint(host, port):
    with pytest.raises(ValueError):
        loopback_model_url(host, port, "/api/ps")


def test_backend_family_rejects_non_http_or_invalid_ports():
    assert backend_family("ftp://localhost:11434") is None
    assert backend_family("http://localhost:65536") is None
