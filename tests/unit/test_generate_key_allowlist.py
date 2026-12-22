"""Mint restricted Guardian keys where auth reads the restriction (issue #172).

``scripts/generate_key.py`` used to store a requested ``allowed_models`` under
``metadata`` while ``app/proxy/auth.py`` reads it only from the key entry's top
level, so a key minted as restricted came out unrestricted. These tests pin the
fixed contract:

* the generator writes ``allowed_models`` at the top level, whether it came
  from ``--allowed-models`` or from a ``metadata_json`` object;
* descriptive metadata (minus ``allowed_models``) stays under ``metadata``;
* a minted restricted key is enforced end to end: real ``verify_api_key`` reads
  it and the shared gate rejects an unlisted model with
  ``403 model_not_allowed``;
* the old metadata-shaped entry still does NOT restrict, so the auth read path
  can never silently start blessing that shape;
* ``--list`` shows the effective restriction as auth sees it and flags a
  restriction misplaced under ``metadata``.

Every test uses a temporary key store; the live ``config/guardian.keys.yaml``
is never read or written.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest
import yaml
from fastapi import HTTPException

from app.proxy import auth as auth_mod
from scripts import generate_key as gk

ALLOWED = [
    "openrouter/z-ai/glm-5.3-flash",
    "openrouter/deepseek/deepseek-v4.1-flash-1017",
]


@pytest.fixture
def store(tmp_path, monkeypatch):
    """Isolate both the generator and auth from the live key store."""
    keys_file = tmp_path / "guardian.keys.yaml"
    monkeypatch.setattr(gk, "API_KEYS_FILE", keys_file)
    monkeypatch.setattr(auth_mod, "API_KEYS_FILE", keys_file)
    monkeypatch.setattr(auth_mod, "LEGACY_APIKEYS_FILE", tmp_path / "no_legacy_api_keys.json")
    auth_mod._API_KEYS_CACHE.clear()
    yield keys_file
    auth_mod._API_KEYS_CACHE.clear()


def _entries(keys_file):
    return yaml.safe_load(keys_file.read_text())


def _request_with_key(token):
    request = MagicMock()
    request.state = MagicMock()
    creds = MagicMock()
    creds.credentials = token
    return request, creds


# ── storage shape ──────────────────────────────────────────────────────


def test_minting_restricted_key_writes_allowed_models_at_top_level(store):
    key = gk.generate_key(
        "my-app", {"note": "demo"}, prefix="my-app", allowed_models=ALLOWED
    )

    entry = _entries(store)[key]
    assert entry["allowed_models"] == ALLOWED
    assert entry["metadata"] == {"note": "demo"}
    assert "allowed_models" not in entry["metadata"]
    assert entry["cloud_gateway_access"] is True


def test_generate_key_lifts_embedded_metadata_allowed_models(store):
    key = gk.generate_key(
        "my-app",
        {"allowed_models": ALLOWED, "note": "demo"},
        prefix="my-app",
    )

    entry = _entries(store)[key]
    assert entry["allowed_models"] == ALLOWED
    assert entry["metadata"] == {"note": "demo"}


def test_cli_metadata_json_allowed_models_is_lifted_to_top_level(store):
    rc = gk.main(
        [
            "my-app",
            json.dumps({"allowed_models": ALLOWED, "note": "demo"}),
            "--prefix",
            "my-app",
        ]
    )

    assert rc == 0
    (key, entry), = _entries(store).items()
    assert entry["allowed_models"] == ALLOWED
    assert entry["metadata"] == {"note": "demo"}
    assert key.startswith("my-app_")


def test_cli_allowed_models_flag_is_comma_split_stripped_and_deduped(store):
    rc = gk.main(
        [
            "my-app",
            "--prefix",
            "my-app",
            "--allowed-models",
            " openrouter/z-ai/glm-5.3-flash , openrouter/deepseek/deepseek-v4.1-flash-1017 ",
            "--allowed-models",
            "openrouter/z-ai/glm-5.3-flash",
        ]
    )

    assert rc == 0
    entry = next(iter(_entries(store).values()))
    assert entry["allowed_models"] == ALLOWED
    assert entry["metadata"] == {}


def test_flag_and_metadata_allowed_models_are_merged(store):
    key = gk.generate_key(
        "my-app",
        {"allowed_models": [ALLOWED[0]], "note": "demo"},
        prefix="my-app",
        allowed_models=[ALLOWED[1], ALLOWED[0]],
    )

    entry = _entries(store)[key]
    assert entry["allowed_models"] == ALLOWED
    assert entry["metadata"] == {"note": "demo"}


def test_positional_metadata_only_still_lands_under_metadata(store):
    rc = gk.main(
        ["my-app", json.dumps({"note": "demo", "client": "x"}), "--prefix", "my-app"]
    )

    assert rc == 0
    entry = next(iter(_entries(store).values()))
    assert entry["metadata"] == {"note": "demo", "client": "x"}
    assert "allowed_models" not in entry


def test_minting_without_allowed_models_stays_unrestricted(store):
    key = gk.generate_key("plain-app", {"note": "x"}, prefix="plain-app")

    entry = _entries(store)[key]
    assert "allowed_models" not in entry
    assert entry["metadata"] == {"note": "x"}
    loaded = auth_mod.load_api_keys()[key]
    assert loaded.get("allowed_models") is None
    assert auth_mod.key_allows_model(loaded, "any/model") is True


# ── auth sees and enforces the minted restriction ──────────────────────


@pytest.mark.asyncio
async def test_minted_restricted_key_is_enforced_by_auth(store):
    key = gk.generate_key(
        "my-app", {"note": "demo"}, prefix="my-app", allowed_models=[ALLOWED[0]]
    )
    auth_mod._API_KEYS_CACHE.clear()
    request, creds = _request_with_key(key)

    assert await auth_mod.verify_api_key(request, creds) == "my-app"
    ctx = auth_mod.get_request_auth_context(request)
    assert ctx["allowed_models"] == [ALLOWED[0]]
    assert auth_mod.key_allows_model(ctx, ALLOWED[0]) is True

    with pytest.raises(HTTPException) as exc:
        auth_mod.enforce_key_model_allowed(request, "llama3.2-3b")
    assert exc.value.status_code == 403
    assert exc.value.detail["error"] == "model_not_allowed"
    assert exc.value.detail["model"] == "llama3.2-3b"

    # The listed model still passes the same gate.
    auth_mod.enforce_key_model_allowed(request, ALLOWED[0])


@pytest.mark.asyncio
async def test_metadata_shaped_allowed_models_does_not_restrict(store):
    """Pin #172's defect: auth must not start reading metadata as an allowlist."""
    token = "misplaced_0123456789abcdef0123456789abcdef"
    store.write_text(
        yaml.safe_dump(
            {
                token: {
                    "name": "misplaced",
                    "created_at": 1.0,
                    "metadata": {"allowed_models": ALLOWED},
                    "cloud_gateway_access": True,
                }
            },
            sort_keys=False,
        )
    )
    request, creds = _request_with_key(token)

    assert await auth_mod.verify_api_key(request, creds) == "misplaced"
    ctx = auth_mod.get_request_auth_context(request)
    assert ctx["allowed_models"] is None
    assert auth_mod.key_allows_model(ctx, "llama3.2-3b") is True
    # An entry carrying only the misplaced metadata field is unrestricted.
    auth_mod.enforce_key_model_allowed(request, "llama3.2-3b")


# ── validation ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "allowed",
    [
        [],
        ["  ", ""],
        [123],
        {"model": ALLOWED[0]},
        "   ",
    ],
)
def test_unusable_allowed_models_is_refused_without_writing(store, allowed):
    with pytest.raises(SystemExit):
        gk.generate_key("my-app", prefix="my-app", allowed_models=allowed)
    assert not store.exists()


def test_cli_rejects_empty_allowed_models_without_writing(store):
    with pytest.raises(SystemExit):
        gk.main(["my-app", "--prefix", "my-app", "--allowed-models", " , "])
    assert not store.exists()


def test_cli_malformed_metadata_json_is_fatal_and_writes_nothing(store, capsys):
    with pytest.raises(SystemExit) as exc:
        gk.main(
            [
                "my-app",
                '{"allowed_models": ["openrouter/z-ai/glm-5.3-flash"],}',
                "--prefix",
                "my-app",
            ]
        )

    assert exc.value.code != 0
    assert not store.exists()
    captured = capsys.readouterr()
    assert "metadata_json is not valid JSON" in captured.err
    assert "Generated successfully" not in captured.out


# ── --list: effective restriction and misplaced-metadata audit ─────────


def test_list_shows_effective_restriction_and_flags_misplaced_metadata(store, capsys):
    store.write_text(
        yaml.safe_dump(
            {
                "restricted_aaaa": {
                    "name": "restricted",
                    "created_at": 1.0,
                    "metadata": {"note": "x"},
                    "cloud_gateway_access": True,
                    "allowed_models": [ALLOWED[0]],
                },
                "unrestricted_bbbb": {
                    "name": "unrestricted",
                    "created_at": 1.0,
                    "metadata": {},
                    "cloud_gateway_access": True,
                },
                "misplaced_cccc": {
                    "name": "misplaced",
                    "created_at": 1.0,
                    "metadata": {"allowed_models": ALLOWED},
                    "cloud_gateway_access": True,
                },
            },
            sort_keys=False,
        )
    )

    gk.list_keys()
    out = capsys.readouterr().out
    lines = out.splitlines()

    restricted_line = next(line for line in lines if line.startswith("restricted"))
    unrestricted_line = next(line for line in lines if line.startswith("unrestricted"))
    misplaced_line = next(line for line in lines if line.startswith("misplaced"))

    assert ALLOWED[0] in restricted_line
    assert "unrestricted" in unrestricted_line
    assert "unrestricted" in misplaced_line
    assert "metadata.allowed_models ignored" in misplaced_line
    assert ALLOWED[0] not in misplaced_line.split("  [")[0]
    assert "WARNING: 1 key(s)" in out
    assert "metadata.allowed_models" in out
    assert "Move allowed_models to the key entry's top level to enforce it." in out
    assert "metadata copy is ignored and should be deleted" not in out


@pytest.mark.asyncio
async def test_list_effective_column_mirrors_auth_normalization(store, capsys):
    store.write_text(
        yaml.safe_dump(
            {
                "norm_aaaa": {
                    "name": "norm",
                    "created_at": 1.0,
                    "metadata": {},
                    "cloud_gateway_access": True,
                    "allowed_models": ["  " + ALLOWED[0] + "  ", ""],
                }
            },
            sort_keys=False,
        )
    )

    token = "norm_aaaa"
    request, creds = _request_with_key(token)
    assert await auth_mod.verify_api_key(request, creds) == "norm"
    ctx = auth_mod.get_request_auth_context(request)
    assert ctx["allowed_models"] == [ALLOWED[0]]

    gk.list_keys()
    out = capsys.readouterr().out
    line = next(row for row in out.splitlines() if row.startswith("norm"))
    assert line.endswith(", ".join(ctx["allowed_models"]))
    assert line.count(ALLOWED[0]) == 1
    assert "unrestricted" not in line


def test_list_guidance_depends_on_whether_restriction_is_enforced(store, capsys):
    store.write_text(
        yaml.safe_dump(
            {
                "both_dddd": {
                    "name": "both",
                    "created_at": 1.0,
                    "metadata": {"allowed_models": ALLOWED},
                    "cloud_gateway_access": True,
                    "allowed_models": [ALLOWED[0]],
                }
            },
            sort_keys=False,
        )
    )

    gk.list_keys()
    out = capsys.readouterr().out
    line = next(row for row in out.splitlines() if row.startswith("both"))
    assert ALLOWED[0] in line
    assert "metadata.allowed_models ignored" in line
    assert "effective in auth:" in out and ALLOWED[0] in out
    assert "metadata copy is ignored and should be deleted" in out
    assert "Move allowed_models to the key entry's top level to enforce it." not in out
