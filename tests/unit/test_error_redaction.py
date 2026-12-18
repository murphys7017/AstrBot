from astrbot.core.utils.error_redaction import (
    redact_sensitive_text,
    safe_error,
    sanitize_control_chars,
)


def test_redact_sensitive_text_hides_api_keys_and_media_rkeys():
    text = (
        "message=sk-abcdefghijklmnopqrstuvwxyz "
        "url=https://example.test/file?rkey=temporary-value&file_size=1"
    )

    redacted = redact_sensitive_text(text)

    assert "sk-abcdefghijklmnopqrstuvwxyz" not in redacted
    assert "rkey=temporary-value" not in redacted
    assert "[REDACTED]" in redacted


def test_redact_sensitive_text_hides_hyphenated_sk_tokens():
    token = "sk-cp-example-token-with-hyphens-123456"

    redacted = redact_sensitive_text(f"command failed: {token}")

    assert token not in redacted
    assert redacted == "command failed: [REDACTED]"


def test_redact_sensitive_text_hides_modern_provider_keys_and_complete_bearer_tokens():
    keys = (
        "sk-abcdefghijklmnopqrstuvwxyz",
        "sk-proj-abcdefghijklmnopqrstuvwxyz123456",
        "sk-ant-api03-abcdefghijklmnopqrstuvwxyz",
    )
    for key in keys:
        redacted = redact_sensitive_text(f"provider rejected key {key}")
        assert key not in redacted
        assert redacted == "provider rejected key [REDACTED]"

    assert redact_sensitive_text("sk-abc is not a complete API key") == (
        "sk-abc is not a complete API key"
    )

    for prefix in ("Bearer ", "Authorization: Bearer "):
        token = "abc+/._~-token=="
        redacted = redact_sensitive_text(f"{prefix}{token}")
        assert token not in redacted
        assert redacted == f"{prefix}[REDACTED]"


def test_safe_error_redacts_provider_credentials():
    error = RuntimeError(
        "HTTP 401 Authorization: Bearer abc123token "
        "https://provider.test/rerank?api_key=secret-value"
    )

    summary = safe_error("", error)

    assert summary.startswith("HTTP 401 Authorization: Bearer [REDACTED]")
    assert "api_key=secret-value" not in summary


def test_redacts_bearer_tokens_with_embedded_equals():
    message = safe_error(
        "",
        "api_key=Bearer first=secret&key=value\nBearer second=secret",
    )

    assert "first=secret" not in message
    assert "second=secret" not in message
    assert "Bearer [REDACTED]" in message


def test_sanitize_control_chars_escapes_terminal_controls_and_newlines():
    assert sanitize_control_chars("bell\a\x1b[31m\r\nnext") == (
        "bell\\x07\\x1b[31m\\x0d\\x0anext"
    )


def test_sanitize_control_chars_can_preserve_structural_newlines():
    assert sanitize_control_chars("traceback\nValueError: bell\a", preserve_newlines=True) == (
        "traceback\nValueError: bell\\x07"
    )
