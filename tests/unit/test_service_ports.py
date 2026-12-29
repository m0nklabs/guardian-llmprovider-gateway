"""GuardianService listener ports: GUARDIAN_UI_PORT env override (B3).

The dashboard/UI listener used to be hardcoded to 11437, which made a test or
parallel instance fight the production port. Product requirement: installable
without port surgery.
"""

import pytest

from app.main import GuardianService


class TestUIPort:
    def test_default_ui_port_is_11437(self, monkeypatch):
        monkeypatch.delenv("GUARDIAN_UI_PORT", raising=False)
        assert GuardianService().ui_port == 11437

    def test_ui_port_env_override(self, monkeypatch):
        monkeypatch.setenv("GUARDIAN_UI_PORT", "12437")
        assert GuardianService().ui_port == 12437

    def test_ui_port_rejects_garbage(self, monkeypatch):
        monkeypatch.setenv("GUARDIAN_UI_PORT", "not-a-port")
        with pytest.raises(RuntimeError, match="GUARDIAN_UI_PORT"):
            GuardianService()

    def test_ui_port_rejects_out_of_range(self, monkeypatch):
        monkeypatch.setenv("GUARDIAN_UI_PORT", "70000")
        with pytest.raises(RuntimeError, match="GUARDIAN_UI_PORT"):
            GuardianService()


class TestUIHost:
    """The dashboard bind address was hardcoded to loopback.

    A LAN or container deployment needs the same dashboard without a source
    edit; a headless install keeps loopback. The default must not change.
    """

    def test_default_ui_host_is_loopback(self, monkeypatch):
        monkeypatch.delenv("GUARDIAN_UI_HOST", raising=False)
        assert GuardianService().ui_host == "127.0.0.1"

    def test_ui_host_env_override(self, monkeypatch):
        monkeypatch.setenv("GUARDIAN_UI_HOST", "0.0.0.0")
        assert GuardianService().ui_host == "0.0.0.0"

    def test_empty_ui_host_means_default(self, monkeypatch):
        monkeypatch.setenv("GUARDIAN_UI_HOST", "  ")
        assert GuardianService().ui_host == "127.0.0.1"

    def test_ui_host_rejects_garbage(self, monkeypatch):
        monkeypatch.setenv("GUARDIAN_UI_HOST", "not-an-address")
        with pytest.raises(RuntimeError, match="GUARDIAN_UI_HOST"):
            GuardianService()

    def test_ui_host_rejects_ipv6(self, monkeypatch):
        monkeypatch.setenv("GUARDIAN_UI_HOST", "::1")
        with pytest.raises(RuntimeError, match="GUARDIAN_UI_HOST"):
            GuardianService()


    def _app(self):
        """Minimal ASGI callable: uvicorn.Config accepts it and never runs it."""

        async def app(scope, receive, send):  # pragma: no cover - never called
            return None

        return app

    def test_ui_config_wiring_uses_the_configured_host(self, monkeypatch):
        # A passing ``ui_host`` attribute proves nothing if start() later hands
        # uvicorn a hardcoded loopback address, so assert the real config object.
        monkeypatch.setenv("GUARDIAN_UI_HOST", "0.0.0.0")
        monkeypatch.setenv("GUARDIAN_UI_PORT", "12437")

        config = GuardianService()._ui_config(self._app())

        assert config.host == "0.0.0.0"
        assert config.port == 12437

    def test_ui_config_wiring_keeps_loopback_by_default(self, monkeypatch):
        monkeypatch.delenv("GUARDIAN_UI_HOST", raising=False)
        monkeypatch.delenv("GUARDIAN_UI_PORT", raising=False)

        config = GuardianService()._ui_config(self._app())

        assert config.host == "127.0.0.1"
        assert config.port == 11437


class TestProxyPort:
    """The plain-HTTP listener was the last port that could not be moved.

    The dashboard got ``GUARDIAN_UI_PORT`` for exactly this reason; a staging
    instance, a blue/green restart or an end-to-end smoke test still had to
    claim the production port 11434 as long as the proxy listener was fixed.
    """

    def test_default_proxy_listener_is_11434_all_interfaces(self, monkeypatch):
        monkeypatch.delenv("GUARDIAN_PROXY_PORT", raising=False)
        monkeypatch.delenv("GUARDIAN_PROXY_HOST", raising=False)
        monkeypatch.delenv("GUARDIAN_TLS_CERTFILE", raising=False)
        monkeypatch.delenv("GUARDIAN_TLS_KEYFILE", raising=False)
        service = GuardianService()
        assert service.proxy_config.port == 11434
        assert service.proxy_config.host == "0.0.0.0"

    def test_proxy_port_env_override(self, monkeypatch):
        monkeypatch.delenv("GUARDIAN_TLS_CERTFILE", raising=False)
        monkeypatch.delenv("GUARDIAN_TLS_KEYFILE", raising=False)
        monkeypatch.setenv("GUARDIAN_PROXY_PORT", "18199")
        assert GuardianService().proxy_config.port == 18199

    def test_proxy_host_env_override(self, monkeypatch):
        monkeypatch.delenv("GUARDIAN_TLS_CERTFILE", raising=False)
        monkeypatch.delenv("GUARDIAN_TLS_KEYFILE", raising=False)
        monkeypatch.setenv("GUARDIAN_PROXY_HOST", "127.0.0.1")
        assert GuardianService().proxy_config.host == "127.0.0.1"

    def test_proxy_websocket_frame_cap_covers_realtime_ceiling(self, monkeypatch):
        monkeypatch.delenv("GUARDIAN_TLS_CERTFILE", raising=False)
        monkeypatch.delenv("GUARDIAN_TLS_KEYFILE", raising=False)
        from app.config_loader import (
            REALTIME_MAX_MESSAGE_BYTES_LIMIT,
            load_realtime_config,
        )

        service = GuardianService()
        assert service.proxy_config.ws_max_size == REALTIME_MAX_MESSAGE_BYTES_LIMIT
        assert load_realtime_config(
            {"realtime": {"max_message_bytes": REALTIME_MAX_MESSAGE_BYTES_LIMIT}}
        )["max_message_bytes"] == REALTIME_MAX_MESSAGE_BYTES_LIMIT

    def test_proxy_port_rejects_garbage(self, monkeypatch):
        monkeypatch.delenv("GUARDIAN_TLS_CERTFILE", raising=False)
        monkeypatch.delenv("GUARDIAN_TLS_KEYFILE", raising=False)
        monkeypatch.setenv("GUARDIAN_PROXY_PORT", "not-a-port")
        with pytest.raises(RuntimeError, match="GUARDIAN_PROXY_PORT"):
            GuardianService()

    def test_proxy_port_rejects_out_of_range(self, monkeypatch):
        monkeypatch.delenv("GUARDIAN_TLS_CERTFILE", raising=False)
        monkeypatch.delenv("GUARDIAN_TLS_KEYFILE", raising=False)
        monkeypatch.setenv("GUARDIAN_PROXY_PORT", "70000")
        with pytest.raises(RuntimeError, match="GUARDIAN_PROXY_PORT"):
            GuardianService()

    def test_proxy_host_rejects_empty(self, monkeypatch):
        monkeypatch.delenv("GUARDIAN_TLS_CERTFILE", raising=False)
        monkeypatch.delenv("GUARDIAN_TLS_KEYFILE", raising=False)
        monkeypatch.setenv("GUARDIAN_PROXY_HOST", "   ")
        with pytest.raises(RuntimeError, match="GUARDIAN_PROXY_HOST"):
            GuardianService()

    def test_tls_still_wins_over_the_plain_overrides(self, monkeypatch, tmp_path):
        """A TLS deployment must keep behaving exactly as before."""
        cert = tmp_path / "c.crt"
        key = tmp_path / "c.key"
        cert.write_text("x")
        key.write_text("y")
        monkeypatch.setenv("GUARDIAN_TLS_CERTFILE", str(cert))
        monkeypatch.setenv("GUARDIAN_TLS_KEYFILE", str(key))
        monkeypatch.setenv("GUARDIAN_TLS_HOST", "127.0.0.1")
        monkeypatch.setenv("GUARDIAN_TLS_PORT", "11435")
        # A hostile/ignored plain override must not leak into a TLS listener.
        monkeypatch.setenv("GUARDIAN_PROXY_HOST", "")
        monkeypatch.setenv("GUARDIAN_PROXY_PORT", "not-a-port")
        service = GuardianService()
        assert service.proxy_config.port == 11435
        assert service.proxy_config.host == "127.0.0.1"
