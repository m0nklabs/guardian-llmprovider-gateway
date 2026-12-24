#!/usr/bin/env python3
"""
Mint, list, or audit API keys for Llama Guardian.
Does not require full app context.

Key-entry shape (``config/guardian.keys.yaml``)::

    <token>:
      name: my-app
      created_at: 1796...
      metadata: {...}          # descriptive fields only
      cloud_gateway_access: true
      allowed_models: [...]    # optional, top-level: the enforced allowlist

The gateway reads ``allowed_models`` from the TOP LEVEL of the key entry
(``app/proxy/auth.py``). It never reads it from ``metadata``, so a list buried
under ``metadata`` leaves the key unrestricted. This generator therefore:

* accepts ``--allowed-models MODEL[,MODEL...]`` (repeatable);
* lifts an ``allowed_models`` field out of a ``metadata_json`` object to the
  top level, keeping every other field under ``metadata``;
* validates the list (strings, stripped, blank entries dropped, deduped) and
  refuses to mint when a requested restriction leaves no usable model ID;
* treats malformed ``metadata_json`` as a hard error: nothing is written and
  the CLI exits non-zero;
* lists each key's EFFECTIVE restriction as auth sees it and flags keys that
  carry an ignored ``metadata.allowed_models``.
"""

import argparse
import json
import re
import secrets
import sys
import time
from pathlib import Path

import yaml

# Canonical Guardian API-key store (guardian.keys.yaml).
CONFIG_DIR = Path(__file__).parent.parent / "config"
API_KEYS_FILE = CONFIG_DIR / "guardian.keys.yaml"

def _normalize(entries):
    out = {}
    for token, raw in (entries or {}).items():
        if not isinstance(raw, dict):
            raw = {"name": token}
        entry = dict(raw)
        entry.setdefault("name", token)
        entry.setdefault("created_at", time.time())
        entry.setdefault("metadata", {})
        entry.setdefault("cloud_gateway_access", True)
        out[token] = entry
    return out

def load_keys():
    if not API_KEYS_FILE.exists():
        return {}
    try:
        with open(API_KEYS_FILE, 'r') as f:
            return _normalize(yaml.safe_load(f))
    except Exception:
        return {}

def save_keys(keys):
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    with open(API_KEYS_FILE, 'w') as f:
        yaml.safe_dump(keys, f, allow_unicode=True, sort_keys=False)

def derive_prefix(name):
    """The application prefix implied by a key's name, or "" when it has none.

    The name IS the application name, so the prefix is its full normalised
    slug: ``my-app`` becomes ``my-app_`` and ``open-webui`` becomes
    ``open-webui_``. No caller has to pass ``--prefix`` when the application
    name contains hyphens.
    """
    if not name:
        return ""
    slug = re.sub(r"[^a-z0-9]+", "-", str(name).strip().lower()).strip("-")
    if not slug:
        return ""
    return slug if re.match(r"^[a-z0-9][a-z0-9-]*$", slug) else ""

def normalize_prefix(prefix, name=None):
    """Explicit prefix wins; otherwise derive it from the key's name.

    There is no host-wide fallback: a caller that names neither must fail here
    rather than mint a key that looks like the operator's.
    """
    normalized = (prefix or "").strip().strip("_").lower()
    if not normalized:
        normalized = derive_prefix(name)
    if not normalized:
        raise SystemExit(
            "Error: a key prefix is required — pass --prefix, or use a name whose "
            "normalised slug identifies the application (e.g. 'my-app')"
        )
    return f"{normalized}_"

def normalize_allowed_models(raw):
    """Return a validated, stripped, deduped allowlist, or ``None`` for none.

    ``raw`` may be a single string (one public model ID) or an iterable of
    strings. Non-string entries raise ``ValueError``; blank entries are dropped
    and order-preserving duplicates removed. Supplying an allowlist that leaves
    no usable model ID raises ``ValueError`` instead of silently producing an
    unrestricted key.
    """
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = [raw]
    if isinstance(raw, (dict, bytes, bytearray)) or not isinstance(raw, (list, tuple)):
        raise ValueError(
            "allowed_models must be a string or a list of strings, "
            f"got {type(raw).__name__}"
        )
    cleaned = []
    for item in raw:
        if not isinstance(item, str):
            raise ValueError(
                f"allowed_models entries must be strings, got {type(item).__name__}"
            )
        value = item.strip()
        if value and value not in cleaned:
            cleaned.append(value)
    if not cleaned:
        raise ValueError("allowed_models was given but contains no usable model IDs")
    return cleaned

def parse_allowed_models_flag(values):
    """Parse repeatable ``--allowed-models`` values into one clean allowlist."""
    if not values:
        return None
    parts = []
    for value in values:
        parts.extend(value.split(","))
    return normalize_allowed_models(parts)

def _merge_allowed_models(*sources):
    merged = []
    for source in sources:
        for value in source or []:
            if value not in merged:
                merged.append(value)
    return merged or None

def effective_allowed_models(entry):
    """Return the allowlist auth enforces for *entry*, or ``None`` if unrestricted.

    Mirrors ``app.proxy.auth._normalize_key_entry``: only the entry's TOP-LEVEL
    ``allowed_models`` is consulted; ``metadata`` is never read for enforcement.
    """
    raw = entry.get("allowed_models") if isinstance(entry, dict) else None
    if raw is None:
        return None
    if not isinstance(raw, list):
        raw = [raw]
    cleaned = [str(value).strip() for value in raw if str(value).strip()]
    return cleaned or None

def misplaced_allowed_models(entry):
    """Return a truthy ``metadata.allowed_models`` that auth ignores, or ``None``."""
    metadata = entry.get("metadata") if isinstance(entry, dict) else None
    if isinstance(metadata, dict):
        value = metadata.get("allowed_models")
        if value:
            return value
    return None

def generate_key(name, metadata=None, prefix=None, allowed_models=None):
    """Mint one key and persist it; return the token.

    ``metadata`` is descriptive and stored under ``metadata``. An
    ``allowed_models`` field inside it is lifted to the top level (the only
    place auth reads it), as is the first-class ``allowed_models`` argument;
    the two sources are validated and merged.
    """
    if not name:
        print("Error: Name required")
        sys.exit(1)
    if metadata is not None and not isinstance(metadata, dict):
        raise SystemExit("Error: metadata must be a mapping")

    meta = dict(metadata or {})
    embedded = meta.pop("allowed_models", None)
    try:
        embedded_clean = (
            normalize_allowed_models(embedded) if embedded is not None else None
        )
        explicit_clean = (
            normalize_allowed_models(allowed_models) if allowed_models is not None else None
        )
    except ValueError as exc:
        raise SystemExit(f"Error: {exc}") from None
    allowed = _merge_allowed_models(embedded_clean, explicit_clean)

    prefix = normalize_prefix(prefix, name)
    token = secrets.token_hex(16)
    api_key = f"{prefix}{token}"
    
    keys = load_keys()
    
    # Check duplicate names (optional but nice)
    for k, v in keys.items():
        if v.get('name') == name:
            print(f"Warning: Name '{name}' already exists for key {k[:10]}...")
    
    entry = {
        "name": name,
        "created_at": time.time(),
        "metadata": meta,
        "cloud_gateway_access": True,
    }
    if allowed:
        entry["allowed_models"] = allowed
    keys[api_key] = entry

    save_keys(keys)
    print("\n✅ Generated successfully!")
    print(f"Name: {name}")
    print(f"Prefix: {prefix}")
    print(f"Key:  {api_key}")
    print(f"File: {API_KEYS_FILE}")
    print(f"Allowed models: {', '.join(allowed) if allowed else 'unrestricted'}")
    return api_key

def list_keys():
    keys = load_keys()
    if not keys:
        print("No keys found.")
        return

    print(f"{'NAME':<20} {'KEY':<44} {'CREATED':<26} {'ALLOWED MODELS (effective)'}")
    print("-" * 120)
    misplaced = []
    for k, v in keys.items():
        name = v.get('name', 'Unknown')
        created = time.ctime(v.get('created_at', 0))
        effective = effective_allowed_models(v)
        shown = ", ".join(effective) if effective else "unrestricted"
        stray = misplaced_allowed_models(v)
        if stray:
            misplaced.append((name, k, stray))
            shown += "  [metadata.allowed_models ignored]"
        print(f"{name:<20} {k:<44} {created:<26} {shown}")

    if misplaced:
        print()
        print(
            f"WARNING: {len(misplaced)} key(s) carry allowed_models under metadata, "
            "where auth never reads it:"
        )
        for name, k, stray in misplaced:
            effective = effective_allowed_models(keys[k])
            if effective:
                shown = ", ".join(effective)
                guidance = (
                    "    The top-level allowed_models is already enforced; this "
                    "metadata copy is ignored and should be deleted."
                )
            else:
                shown = "UNRESTRICTED"
                guidance = "    Move allowed_models to the key entry's top level to enforce it."
            print(f"  - {name} ({k}): metadata.allowed_models={stray!r}; effective in auth: {shown}")
            print(guidance)

def build_parser():
    parser = argparse.ArgumentParser(
        description="Generate, list, or audit Guardian API keys.",
        epilog=(
            "allowed_models is enforced only at the top level of a key entry. "
            "Use --allowed-models MODEL[,MODEL...] (repeatable), or include "
            "'allowed_models' in metadata_json and it is lifted out; every other "
            "metadata field stays under metadata."
        ),
    )
    parser.add_argument("name", nargs="?", help="Key name to persist")
    parser.add_argument(
        "metadata_json",
        nargs="?",
        help=(
            "Optional metadata JSON object (descriptive fields; an allowed_models "
            "field is lifted to the top level)"
        ),
    )
    parser.add_argument(
        "--prefix",
        default=None,
        help=(
            "Key prefix without trailing underscore (default: the full normalised "
            "name)"
        ),
    )
    parser.add_argument(
        "--allowed-models",
        action="append",
        default=None,
        metavar="MODEL[,MODEL...]",
        help=(
            "Restrict the key to these exact public model IDs (comma-separated; "
            "repeatable). Written at the top level of the key entry, where auth reads it."
        ),
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help=(
            "List existing keys with the effective allowlist auth enforces and "
            "flag restrictions misplaced under metadata"
        ),
    )
    return parser

def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.list:
        list_keys()
        return 0
    if not args.name:
        parser.error("name is required unless --list is used")

    meta = {}
    if args.metadata_json:
        try:
            parsed = json.loads(args.metadata_json)
        except json.JSONDecodeError as exc:
            parser.error(
                f"metadata_json is not valid JSON: {exc.msg} "
                f"(line {exc.lineno}, column {exc.colno}); no key was written"
            )
        else:
            if not isinstance(parsed, dict):
                parser.error("metadata_json must be a JSON object; no key was written")
            meta = parsed

    try:
        allowed_models = parse_allowed_models_flag(args.allowed_models)
    except ValueError as exc:
        parser.error(str(exc))

    generate_key(args.name, meta, prefix=args.prefix, allowed_models=allowed_models)
    return 0

if __name__ == "__main__":
    sys.exit(main())
