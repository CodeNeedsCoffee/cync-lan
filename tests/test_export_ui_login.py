"""Cync login typed into the export page instead of CYNC_ACCOUNT_USERNAME / CYNC_ACCOUNT_PASSWORD env vars."""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from cync_lan import cloud_api, exporter


def make_api():
    api = object.__new__(cloud_api.CyncCloudAPI)
    api.lp = "t"
    api.api_timeout = 5
    api._check_session = AsyncMock()
    api._send_tkn_post = AsyncMock(return_value=True)
    api.token_cache = SimpleNamespace(access_token="tok")
    return api


@pytest.fixture
def no_env_creds(monkeypatch):
    monkeypatch.setattr(cloud_api, "CYNC_ACCOUNT_USERNAME", None)
    monkeypatch.setattr(cloud_api, "CYNC_ACCOUNT_PASSWORD", None)
    monkeypatch.setattr(cloud_api, "CYNC_EXPORT_SOURCE", None)


def _session(api):
    post = AsyncMock(return_value=SimpleNamespace(raise_for_status=lambda: None))
    api.http_session = SimpleNamespace(post=post)
    return post


async def test_request_otp_uses_the_given_email(no_env_creds):
    api = make_api()
    post = _session(api)
    assert await api.request_otp(email="me@example.com") is True
    assert post.await_args.kwargs["json"]["email"] == "me@example.com"


async def test_request_otp_without_any_email_fails(no_env_creds):
    api = make_api()
    post = _session(api)
    assert await api.request_otp() is False
    post.assert_not_awaited()


async def test_send_otp_uses_the_given_login(no_env_creds, caplog):
    caplog.set_level(logging.DEBUG)
    api = make_api()
    assert await api.send_otp("123456", email="me@example.com", password="hunter2-and-more-than-16") is True
    sent = api._send_tkn_post.await_args.args[1]
    assert sent["email"] == "me@example.com" and sent["password"] == "hunter2-and-more"  # the app sends 16 chars
    assert "hunter2" not in caplog.text


async def test_env_login_still_works(monkeypatch):
    monkeypatch.setattr(cloud_api, "CYNC_ACCOUNT_USERNAME", "env@example.com")
    monkeypatch.setattr(cloud_api, "CYNC_ACCOUNT_PASSWORD", "envpw")
    api = make_api()
    assert await api.send_otp("123456") is True
    assert api._send_tkn_post.await_args.args[1]["email"] == "env@example.com"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(exporter, "CYNC_HASS_APP", False)
    monkeypatch.setattr(exporter, "CYNC_EXPORT_TOKEN", "t")
    monkeypatch.setattr(exporter, "CYNC_EXPORT_SOURCE", None)
    return TestClient(exporter.app, base_url="http://10.0.0.5:23778", headers={"Authorization": "Bearer t"})


def test_request_code_endpoint_passes_the_email(client):
    exporter.g.cloud_api = SimpleNamespace(request_otp=AsyncMock(return_value=True))
    assert client.post("/api/export/otp/request", json={"email": "me@example.com"}).json()["success"] is True
    assert exporter.g.cloud_api.request_otp.await_args.kwargs["email"] == "me@example.com"


def test_submit_endpoint_passes_the_login_and_never_logs_the_password(client, caplog):
    caplog.set_level(logging.DEBUG)
    exporter.g.cloud_api = SimpleNamespace(send_otp=AsyncMock(return_value=True),
                                           export_config_file=AsyncMock(return_value=True))
    body = client.post("/api/export/otp/submit",
                       json={"otp": "123456", "email": "me@example.com", "password": "s3cr3t-pw"}).json()
    assert body["success"] is True
    kwargs = exporter.g.cloud_api.send_otp.await_args.kwargs
    assert kwargs["email"] == "me@example.com" and kwargs["password"] == "s3cr3t-pw"
    assert "s3cr3t-pw" not in caplog.text


def test_start_without_saved_login_or_env_asks_for_sign_in(client, monkeypatch):
    monkeypatch.setattr(exporter, "CYNC_ACCOUNT_USERNAME", None)
    exporter.g.cloud_api = SimpleNamespace(check_token=AsyncMock(return_value=False), request_otp=AsyncMock())
    body = client.post("/api/export/start").json()
    assert body["success"] is False and body["needs_login"] is True
    exporter.g.cloud_api.request_otp.assert_not_awaited()


def test_status_reports_a_saved_login(client):
    exporter.g.cloud_api = SimpleNamespace(check_token=AsyncMock(return_value=True))
    assert client.get("/api/export/status").json() == {"logged_in": True, "source_file": False}


def test_status_needs_the_page_token(client):
    assert client.get("/api/export/status", headers={"Authorization": "Bearer wrong"}).status_code == 401


async def test_export_server_stop_cancels_its_task_without_mqtt(monkeypatch):
    """With MQTT off, stop() left the start task running to completion, so the supervisor saw the exporter
    'exit unexpectedly' and the process exited 1 on every SIGTERM."""
    import asyncio

    monkeypatch.setattr(exporter.g, "mqtt_client", None)
    srv = object.__new__(exporter.ExportServer)
    srv.lp = "t:"
    srv.uvi_server = SimpleNamespace(shutdown=AsyncMock())
    srv.start_task = asyncio.create_task(asyncio.sleep(30))
    await srv.stop()
    await asyncio.gather(srv.start_task, return_exceptions=True)
    assert srv.start_task.cancelled()
