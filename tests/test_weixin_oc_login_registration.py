import pytest

from astrbot.core.platform.sources.weixin_oc.login_registration import (
    WeixinOCLoginRegistration,
    poll_weixin_oc_login_once,
    weixin_oc_login_result,
)
from astrbot.core.platform.sources.weixin_oc.weixin_oc_client import (
    ILINK_APP_HEADERS,
    ILINK_BASE_INFO,
    WeixinOCClient,
)
from astrbot.dashboard.services.platform_service import PlatformService


def test_weixin_login_result_handles_verification_and_redirect():
    assert weixin_oc_login_result(
        {"status": "need_verifycode"},
        default_base_url="https://ilinkai.weixin.qq.com",
    )["status"] == "verification_required"
    assert weixin_oc_login_result(
        {"status": "scaned_but_redirect", "redirect_host": "ilink wx.qq.com"},
        default_base_url="https://ilinkai.weixin.qq.com",
    )["status"] == "error"
    assert weixin_oc_login_result(
        {"status": "scaned_but_redirect", "redirect_host": "ilink1.weixin.qq.com"},
        default_base_url="https://ilinkai.weixin.qq.com",
    )["redirect_host"] == "ilink1.weixin.qq.com"


def test_weixin_login_protocol_headers_and_base_info():
    client = WeixinOCClient(
        adapter_id="test",
        base_url="https://ilinkai.weixin.qq.com",
        cdn_base_url="https://cdn.example",
        api_timeout_ms=1000,
    )
    assert client._build_base_headers()["iLink-App-Id"] == ILINK_APP_HEADERS["iLink-App-Id"]
    assert ILINK_BASE_INFO == {
        "channel_version": "2.4.10",
        "bot_agent": "AstrBot",
    }


@pytest.mark.asyncio
async def test_weixin_login_poll_rejects_untrusted_redirect_host(monkeypatch):
    called = False

    def unexpected_client(**_kwargs):
        nonlocal called
        called = True
        raise AssertionError("untrusted host reached HTTP client")

    monkeypatch.setattr(
        "astrbot.core.platform.sources.weixin_oc.login_registration._client",
        unexpected_client,
    )
    with pytest.raises(ValueError, match="Invalid WeChat redirect host"):
        await poll_weixin_oc_login_once(
            platform_config={},
            qrcode="test-ticket",
            redirect_host="127.0.0.1",
        )
    assert not called


@pytest.mark.asyncio
async def test_weixin_login_poll_rejects_non_ascii_verification_code():
    with pytest.raises(ValueError, match="Invalid WeChat verification code"):
        await poll_weixin_oc_login_once(
            platform_config={},
            qrcode="test-ticket",
            verify_code="１２３４",
        )


@pytest.mark.asyncio
async def test_dashboard_weixin_login_uses_server_owned_qr_session(monkeypatch):
    service = PlatformService.__new__(PlatformService)
    service._weixin_logins = {}
    received_config = {}

    async def request_qr(config):
        received_config.update(config)
        return WeixinOCLoginRegistration(
            qrcode="ticket",
            qrcode_img_content="https://weixin.qq.com/qr",
            interval=1,
        )

    poll_calls = []

    async def poll_login(**kwargs):
        poll_calls.append(kwargs)
        return {
            "status": "pending",
            "qr_status": "scaned_but_redirect",
            "redirect_host": "ilink1.weixin.qq.com",
        }

    monkeypatch.setattr(
        "astrbot.dashboard.services.platform_service.request_weixin_oc_login_qr",
        request_qr,
    )
    monkeypatch.setattr(
        "astrbot.dashboard.services.platform_service.poll_weixin_oc_login_once",
        poll_login,
    )

    started = await service._handle_weixin_oc_registration(
        "start",
        {},
        {"id": "wx", "weixin_oc_base_url": "http://127.0.0.1"},
    )
    assert started["data"]["registration_code"] == "ticket"
    assert "weixin_oc_base_url" not in received_config

    await service._handle_weixin_oc_registration(
        "verify",
        {"registration_code": "ticket", "verify_code": "0042"},
        {"id": "wx"},
    )
    await service._handle_weixin_oc_registration(
        "poll",
        {"registration_code": "ticket"},
        {"id": "wx"},
    )
    polled = await service._handle_weixin_oc_registration(
        "poll",
        {"registration_code": "ticket"},
        {"id": "wx"},
    )
    assert polled["data"]["status"] == "pending"
    assert poll_calls[0]["redirect_host"] == ""
    assert poll_calls[0]["verify_code"] == "0042"
    assert poll_calls[1]["redirect_host"] == "ilink1.weixin.qq.com"
    assert poll_calls[1]["verify_code"] == ""
