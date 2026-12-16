#!/usr/bin/env python3
"""
Simple script to generate API keys for Llama Guardian.
Does not require full app context.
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

    ``a33-agent33`` belongs to ``a33`` and ``flip-main`` to ``flip``, so the
    host owner's own naming keeps producing ``flip_`` keys while any other
    caller gets its own prefix without passing a flag.
    """
    if not name:
        return ""
    slug = re.sub(r"[^a-z0-9]+", "-", str(name).strip().lower()).strip("-")
    if not slug:
        return ""
    head = slug.split("-", 1)[0]
    return head if re.match(r"^[a-z0-9][a-z0-9-]*$", head) else ""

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
            "leading segment identifies the application (e.g. 'a33-agent33')"
        )
    return f"{normalized}_"

def generate_key(name, metadata=None, prefix=None):
    if not name:
        print("Error: Name required")
        sys.exit(1)

    prefix = normalize_prefix(prefix, name)
    token = secrets.token_hex(16)
    api_key = f"{prefix}{token}"
    
    keys = load_keys()
    
    # Check duplicate names (optional but nice)
    for k, v in keys.items():
        if v.get('name') == name:
            print(f"Warning: Name '{name}' already exists for key {k[:10]}...")
    
    keys[api_key] = {
        "name": name,
        "created_at": time.time(),
        "metadata": metadata or {},
        "cloud_gateway_access": True,
    }
    
    save_keys(keys)
    print("\n✅ Generated successfully!")
    print(f"Name: {name}")
    print(f"Prefix: {prefix}")
    print(f"Key:  {api_key}")
    print(f"File: {API_KEYS_FILE}")
    return api_key

def list_keys():
    keys = load_keys()
    if not keys:
        print("No keys found.")
        return
        
    print(f"{'NAME':<20} {'KEY (PREFIX)':<40} {'CREATED'}")
    print("-" * 80)
    for k, v in keys.items():
        name = v.get('name', 'Unknown')
        created = time.ctime(v.get('created_at', 0))
        print(f"{name:<20} {k:<40} {created}")

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Generate or list Guardian API keys.")
    parser.add_argument("name", nargs="?", help="Key name to persist")
    parser.add_argument("metadata_json", nargs="?", help="Optional metadata JSON")
    parser.add_argument("--prefix", default=None, help="Key prefix without trailing underscore (default: derived from the name")
    parser.add_argument("--list", action="store_true", help="List existing keys")
    args = parser.parse_args()

    if args.list:
        list_keys()
    else:
        if not args.name:
            parser.error("name is required unless --list is used")

        name = args.name
        meta = {}
        if args.metadata_json:
            try:
                meta = json.loads(args.metadata_json)
            except json.JSONDecodeError:
                print("Warning: Metadata is not valid JSON, ignoring")

        generate_key(name, meta, prefix=args.prefix)
