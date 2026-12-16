import ssl

import pytest

from astrbot.core.utils import network_utils


def test_create_proxy_client_reuses_shared_ssl_context(
    monkeypatch: pytest.MonkeyPatch,
):
    captured_calls: list[dict] = []
    headers = {"X-Test-Header": "value"}

    class _FakeAsyncClient:
        def __init__(self, **kwargs):
            captured_calls.append(kwargs)

    monkeypatch.setattr(network_utils.httpx, "AsyncClient", _FakeAsyncClient)

    network_utils.create_proxy_client("OpenAI")
    network_utils.create_proxy_client("OpenAI", proxy="http://127.0.0.1:7890")
    network_utils.create_proxy_client("OpenAI", headers=headers)
    network_utils.create_proxy_client("OpenAI", proxy="")

    assert len(captured_calls) == 4
    assert "proxy" not in captured_calls[0]
    assert captured_calls[1]["proxy"] == "http://127.0.0.1:7890"
    assert captured_calls[2]["headers"] is headers
    assert "proxy" not in captured_calls[3]
    assert isinstance(captured_calls[0]["verify"], ssl.SSLContext)
    assert captured_calls[0]["verify"] is captured_calls[1]["verify"]
    assert captured_calls[1]["verify"] is captured_calls[2]["verify"]
    assert captured_calls[2]["verify"] is captured_calls[3]["verify"]


def test_create_proxy_client_allows_verify_override(
    monkeypatch: pytest.MonkeyPatch,
):
    captured_calls: list[dict] = []
    custom_verify = ssl.create_default_context()

    class _FakeAsyncClient:
        def __init__(self, **kwargs):
            captured_calls.append(kwargs)

    monkeypatch.setattr(network_utils.httpx, "AsyncClient", _FakeAsyncClient)

    network_utils.create_proxy_client("OpenAI", verify=custom_verify)

    assert len(captured_calls) == 1
    assert captured_calls[0]["verify"] is custom_verify


def test_is_connection_error_handles_cyclic_cause_chain():
    first = RuntimeError("first")
    second = RuntimeError("second")
    first.__cause__ = second
    second.__cause__ = first

    assert network_utils.is_connection_error(first) is False


def test_is_connection_error_finds_network_error_in_cause_chain():
    error = RuntimeError("provider request failed")
    error.__cause__ = OSError("socket closed")

    assert network_utils.is_connection_error(error) is True


def test_connection_failure_redacts_proxy_urls_and_reports_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    messages: list[str] = []
    monkeypatch.setattr(network_utils.logger, "error", messages.append)
    monkeypatch.setenv("http_proxy", "http://alice:secret@proxy.example:8080")
    monkeypatch.setenv("no_proxy", "api.example")

    network_utils.log_connection_failure(
        "Demo", OSError("connection to http://proxy.example:8080 failed")
    )
    network_utils.log_connection_failure(
        "Demo",
        OSError("connection failed"),
        "http://alice:secret@proxy.example:8080",
    )

    assert "HTTP_PROXY" in messages[0] and "NO_PROXY" in messages[0]
    assert "Provider proxy configured" in messages[1]
    assert "connection" in messages[0].lower()
    assert all(
        secret not in "\n".join(messages)
        for secret in ("alice", "secret", "proxy.example", "8080", "api.example")
    )
