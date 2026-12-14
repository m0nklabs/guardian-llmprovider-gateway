"""The minted-key prefix must name the caller, not the host (guardian#231).

A key whose job is to bound one application's blast radius must not come out
with the operator's prefix, because then it is indistinguishable from the
principal's key in the store, in an audit, or in a log that groups by prefix.
"""

from __future__ import annotations

import pytest

from app.proxy import auth as auth_module
from scripts import generate_key as generate_key_module


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("a33-agent33", "a33_"),
        ("agent33", "agent33_"),
        ("a33", "a33_"),
        # The operator's own naming keeps its prefix: no regression for him.
        ("flip-main", "flip_"),
        ("Flip-Capture", "flip_"),
        # A name with no usable leading segment yields nothing to derive from.
        ("---", ""),
        ("", ""),
    ],
)
def test_prefix_is_derived_from_the_name(name, expected):
    derived = auth_module._derive_api_key_prefix(name)
    assert (f"{derived}_" if derived else "") == expected


def test_explicit_prefix_still_wins():
    assert auth_module._normalize_api_key_prefix("custom", "a33-agent33") == "custom_"


def test_no_prefix_and_no_derivable_name_is_refused():
    with pytest.raises(ValueError, match="prefix is required"):
        auth_module._normalize_api_key_prefix(None, "---")


def test_minting_a_named_key_does_not_use_the_operator_prefix(monkeypatch, tmp_path):
    """End to end on the runtime path: the key itself, not just the helper."""
    monkeypatch.setattr(auth_module, "load_api_keys", lambda: {})
    stored: dict = {}
    monkeypatch.setattr(auth_module, "save_api_keys", lambda keys: stored.update(keys))
    monkeypatch.setattr(auth_module, "register_secret", lambda _key: None)

    key = auth_module.generate_api_key("a33-agent33")

    assert key.startswith("a33_"), key
    assert not key.startswith("flip_")
    assert stored[key]["name"] == "a33-agent33"


def test_the_cli_derives_the_same_prefix():
    assert generate_key_module.normalize_prefix(None, "a33-agent33") == "a33_"
    assert generate_key_module.normalize_prefix(None, "flip-main") == "flip_"


def test_the_cli_refuses_a_name_it_cannot_derive_from():
    with pytest.raises(SystemExit):
        generate_key_module.normalize_prefix(None, "---")
