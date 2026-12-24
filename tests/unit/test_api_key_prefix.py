"""The minted-key prefix is the caller's full application name.

A key whose job is to bound one application's blast radius must not come out
with another application's prefix. The default prefix is the full normalised
name (operator decision 2026-12-24), superseding the first-segment rule.
"""

from __future__ import annotations

import pytest

from app.proxy import auth as auth_module
from scripts import generate_key as generate_key_module


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("a33-agent33", "a33-agent33_"),
        ("my-app", "my-app_"),
        ("open-webui", "open-webui_"),
        ("hermes-tests", "hermes-tests_"),
        ("agent33", "agent33_"),
        ("a33", "a33_"),
        ("flip-main", "flip-main_"),
        ("hydroponics", "hydroponics_"),
        ("ChatBox", "chatbox_"),
        ("Flip-Capture", "flip-capture_"),
        # A name with no usable slug yields nothing to derive from.
        ("---", ""),
        ("", ""),
    ],
)
def test_prefix_is_derived_from_the_name(name, expected):
    derived = auth_module._derive_api_key_prefix(name)
    assert (f"{derived}_" if derived else "") == expected


def test_explicit_prefix_still_wins():
    assert auth_module._normalize_api_key_prefix("custom", "a33-agent33") == "custom_"


@pytest.mark.parametrize("name", ["---", ""])
def test_no_prefix_and_no_derivable_name_is_refused(name):
    with pytest.raises(ValueError, match="prefix is required"):
        auth_module._normalize_api_key_prefix(None, name)


def test_minting_a_named_key_does_not_use_the_operator_prefix(monkeypatch, tmp_path):
    """End to end on the runtime path: the key itself, not just the helper."""
    monkeypatch.setattr(auth_module, "load_api_keys", lambda: {})
    stored: dict = {}
    monkeypatch.setattr(auth_module, "save_api_keys", lambda keys: stored.update(keys))
    monkeypatch.setattr(auth_module, "register_secret", lambda _key: None)

    key = auth_module.generate_api_key("a33-agent33")

    assert key.startswith("a33-agent33_"), key
    assert not key.startswith("flip_")
    assert stored[key]["name"] == "a33-agent33"


def test_the_cli_derives_the_same_prefix():
    assert generate_key_module.normalize_prefix(None, "a33-agent33") == "a33-agent33_"
    assert generate_key_module.normalize_prefix(None, "my-app") == "my-app_"
    assert generate_key_module.normalize_prefix(None, "open-webui") == "open-webui_"
    assert generate_key_module.normalize_prefix(None, "flip-main") == "flip-main_"


def test_the_cli_explicit_prefix_still_wins():
    assert generate_key_module.normalize_prefix("custom", "a33-agent33") == "custom_"


@pytest.mark.parametrize("name", ["---", ""])
def test_the_cli_refuses_a_name_it_cannot_derive_from(name):
    with pytest.raises(SystemExit):
        generate_key_module.normalize_prefix(None, name)


@pytest.mark.asyncio
async def test_admin_mint_returns_400_for_an_underivable_prefix(monkeypatch):
    """The handler translates the ValueError; it must not surface as a 500.

    PR-Piet's finding on the first head: a name that cannot yield a prefix and
    no explicit prefix raised straight out of generate_api_key().
    """
    from fastapi import HTTPException
    from app.gateway import admin_api

    class _Req:
        async def json(self):
            return {"name": "---"}

    monkeypatch.setattr(
        admin_api, "resolve_mint_grant",
        lambda *a, **k: type("G", (), {"metadata": {}, "cloud_gateway_access": True})(),
    )
    monkeypatch.setattr(admin_api, "_generate_api_key", auth_module.generate_api_key)

    with pytest.raises(HTTPException) as excinfo:
        await admin_api.create_api_key(_Req(), "tester")
    assert excinfo.value.status_code == 400
    assert "prefix is required" in str(excinfo.value.detail)


@pytest.mark.asyncio
async def test_dashboard_mint_returns_400_for_an_underivable_prefix(monkeypatch):
    """Same translation on the dashboard surface (app/main.py)."""
    from fastapi import HTTPException
    from app import main as main_module
    from app.gateway import admin_api

    class _Req:
        async def json(self):
            return {"name": "---"}

    monkeypatch.setattr(main_module, "load_api_keys", lambda: {})
    monkeypatch.setattr(
        admin_api, "resolve_mint_grant",
        lambda *a, **k: type("G", (), {"metadata": {}, "cloud_gateway_access": True})(),
    )

    with pytest.raises(HTTPException) as excinfo:
        await main_module.create_api_key_ui(_Req(), _client_id="tester")
    assert excinfo.value.status_code == 400
    assert "prefix is required" in str(excinfo.value.detail)
