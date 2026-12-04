"""Media extraction for raw capture — images stored out-of-band with WAL refs.

Raw capture (since 2026-08-26) stores *everything* Guardian sees, but binary
image payloads must not bloat the JSONL WAL: a single base64 image can be
larger than a rotation window.  Instead, image content blocks are extracted
from request messages, written as individual files beneath the capture root
(``media/``), and replaced in the event with a reference block:

.. code-block:: json

    {"type": "image_media", "image_media": {
        "path": "media/<request_id>_<idx>_<sha256><ext>",
        "sha256": "<hex>", "mime_type": "image/png", "size_bytes": 123,
        "width": 800, "height": 600
    }}

The ``path`` is relative to the capture root, so Keanu resolves it against
the same root that holds the WAL files.  This keeps the WAL compact while
remaining fully replayable — the reference carries the integrity hash.

Naming invariant (issue #169):
- A media file name is a **content address**: ``<request_id>_<idx>_<sha256>``
  (see :func:`media_file_name`).  The digest the reference records is the
  digest the name carries, so two different payloads can never share a path and
  the same bytes always map to the same file.  Before #169 the name was only
  ``<request_id>_<idx>``, which silently truncated an earlier payload — the WAL
  kept a ``sha256`` that could never resolve again — whenever a request id was
  replayed or one request carried two images at the same block index.
- An existing target is never truncated blindly: byte-identical payloads are
  reused as stored, an interrupted write of *this* payload is completed, and a
  file with other bytes is refused with a ``write_conflict`` error reference.
  The record says "a payload was dropped" rather than pretending both were
  stored.
- Readers validate a name structurally (one component under ``media/``, charset
  ``A-Za-z0-9._+-``), never by shape, so the pre-#169 names in the archive keep
  resolving.

Fail-open invariants:
- Base64 image bytes are NEVER written into the WAL.
- A failing decode/write produces a reference with an ``error`` marker
  instead of the raw data; capture never blocks inference.
- Non-data URLs (e.g. ``https://...`` image references) are left untouched —
  they contain no payload bytes and are already what the client sent.

Permission invariant (issue #49):
- The media directory and every media file get an explicit mode taken from the
  capture configuration (``CaptureConfig.directory_mode``/``file_mode``, the
  same pair the WAL writer uses), never from the process umask.  The mode is
  therefore read from the config object at the call site — this module contains
  no mode literal — and a caller that forgets to pass ``config`` fails loudly
  instead of silently inheriting the umask.
- Files are created with that mode through ``os.open(..., O_CREAT, mode)`` and
  the mode is re-applied with ``os.fchmod`` to the open descriptor *before* any
  payload byte is written: no window in which media exists with umask-derived
  permissions, no pathname race on the mode change, and a pre-existing looser
  file is tightened on rewrite.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import stat
from pathlib import Path
from typing import Any

from app.capture.config import CaptureConfig
from app.capture.data_url import parse_data_url
from app.capture.redactor import _try_extract_image_dimensions

logger = logging.getLogger("Guardian.Capture.Media")

# MIME → file extension map (kept minimal; unknown types get ".bin").
_MIME_EXT = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}

MEDIA_SUBDIR = "media"

#: Bytes per ``read`` when an existing target is compared with the payload that
#: is about to be written (#169).  Fixed, so a hostile or merely huge file at a
#: content-addressed path can never make the writer allocate more than this on
#: top of the payload it already holds.
PAYLOAD_COMPARE_CHUNK = 1 << 20


class MediaPayloadConflict(OSError):
    """A *different* payload already occupies the path this payload owns.

    Raised instead of truncating the file.  The caller records a
    ``write_conflict`` error reference, which says "this payload was dropped"
    rather than leaving two payloads to fight over one record.
    """


def _extension_for(mime_type: str) -> str:
    return _MIME_EXT.get((mime_type or "").lower(), ".bin")


def media_file_name(request_id: str, idx: int, digest: str, mime_type: str) -> str:
    """The content-addressed file name for one payload (the naming contract).

    ``<request_id>_<idx>_<sha256><ext>``, where *digest* is the hex SHA-256 of
    the payload's bytes — the same digest the reference records.  Because the
    digest is part of the name:

    * the same bytes under the same ``(request_id, idx)`` always map to the same
      name, so a retry, a replay, or the same image twice in one request reuses
      the stored file instead of duplicating it (and never truncates it);
    * different bytes map to different names, so a second payload cannot take
      the first one's file and strand its record's ``sha256``.

    ``<ext>`` is the MIME-derived extension (``.png``, ``.jpg``, ``.gif``,
    ``.webp``, else ``.bin``), so it is ``.png`` — not ``.<ext>`` — in a real
    name.

    ``request_id`` is a server-minted UUID and the digest is lowercase hex, so
    the name stays inside the readers' contract (``scripts/archive_capture.py``
    ``safe_media_name``: one component directly under ``media/``, characters
    ``A-Za-z0-9._+-``, no leading dot, well under 200 characters).
    """
    return f"{request_id}_{idx}_{digest}{_extension_for(mime_type)}"


def _classify_existing_payload(target: Path, raw: bytes) -> str:
    """What is already stored at *target*: ``"absent"``, ``"same"`` or ``"prefix"``.

    The path is opened **once** with ``O_NOFOLLOW`` and everything happens on
    that descriptor.  An ``lstat``-then-``open`` pair would leave a window in
    which anything able to write the media directory swaps the regular file for
    a symlink: the check would pass and the read would follow the link (a link
    to an endless device being the worst case).  Here the open itself refuses a
    link, ``fstat`` validates the inode that was actually opened, and only a
    **regular** file is read — a symlink, a FIFO or a directory raises
    ``OSError`` and the caller records the fail-open reference, exactly as a
    refused ``O_NOFOLLOW`` open on the write path does.

    The comparison is a stream against the payload this writer already holds, so
    the memory it can cost is one fixed-size chunk no matter what is on disk: a
    file larger than the payload is refused from ``fstat`` without being read,
    and one that grows while it is read is refused at the byte where it stops
    being a prefix.  ``"same"`` means the stored bytes *are* ``raw`` (the file is
    then reused, never rewritten); ``"prefix"`` means an interrupted write of
    this very payload (crash, ENOSPC, kill), to be completed.  Anything else
    raises :class:`MediaPayloadConflict`.
    """
    try:
        # ``O_NOFOLLOW`` refuses a symlink at the target (ELOOP) and
        # ``O_NONBLOCK`` keeps a planted FIFO from blocking the open; neither
        # affects reading a regular file.  Both refusals surface as ``OSError``,
        # which the caller records as ``write_failed``.
        fd = os.open(str(target), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return "absent"
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"{target} exists and is not a regular file")
        if info.st_size > len(raw):
            raise MediaPayloadConflict(
                f"{target} holds {info.st_size} byte(s), more than this "
                f"{len(raw)}-byte payload"
            )
        expected = memoryview(raw)
        offset = 0
        while True:
            chunk = os.read(fd, PAYLOAD_COMPARE_CHUNK)
            if not chunk:
                break
            end = offset + len(chunk)
            if end > len(raw):
                raise MediaPayloadConflict(
                    f"{target} grew past this {len(raw)}-byte payload while it "
                    "was being read"
                )
            if chunk != expected[offset:end]:
                raise MediaPayloadConflict(
                    f"{target} holds bytes that are not this payload"
                )
            offset = end
        return "same" if offset == len(raw) else "prefix"
    finally:
        os.close(fd)


def _apply_file_mode(target: Path, config: CaptureConfig) -> None:
    """Apply the configured mode to an existing regular file via its descriptor.

    Used when the payload is already stored byte for byte — there is nothing to
    write, but issue #49 makes the configured mode authoritative, so a file that
    drifted is repaired.  ``fchmod`` on the descriptor cannot be redirected by a
    symlink swapped in after the open, and ``O_NOFOLLOW`` refuses one outright.
    """
    fd = os.open(str(target), os.O_WRONLY | os.O_NOFOLLOW)
    try:
        os.fchmod(fd, config.file_mode)
    finally:
        os.close(fd)


def _ensure_media_dir(media_root: Path, config: CaptureConfig) -> None:
    """Create ``media_root`` (if needed) at the configured directory mode.

    ``mkdir(mode=...)`` is masked by the process umask and never touches an
    existing directory, so the explicit ``chmod`` is what makes the configured
    mode authoritative — it also repairs a directory that drifted (the live
    ``data/capture/media`` was ``0755``).
    """
    media_root.mkdir(parents=True, exist_ok=True, mode=config.directory_mode)
    os.chmod(media_root, config.directory_mode)


def ensure_media_directory(capture_root: Path, config: CaptureConfig) -> bool:
    """Enforce the configured mode on ``<capture_root>/media`` (issue #49).

    Called when the capture writer starts, so a directory that drifted (the
    live tree was ``0755``) is corrected without waiting for the next image.
    Deliberately **directory-only**: existing media *files* are never
    bulk-chmoded by the service.  Rewriting already-captured user data is an
    operator-audited one-shot (see the operator runbook's capture section).

    Returns ``True`` when the media directory exists and was checked.
    """
    media_root = Path(capture_root) / MEDIA_SUBDIR
    if not media_root.is_dir():
        return False
    _ensure_media_dir(media_root, config)
    return True


def _write_media_file(
    media_root: Path,
    request_id: str,
    idx: int,
    raw: bytes,
    mime_type: str,
    config: CaptureConfig,
) -> tuple[str, str]:
    """Write one media payload; returns (relative_path, sha256).

    The file mode comes from configuration (``config.file_mode``), not from the
    umask: the descriptor is created with that mode and ``os.fchmod`` applies it
    to *that descriptor* before any payload byte is written.  ``O_CREAT``'s mode
    is umask-masked (it can only come out stricter) and ``fchmod`` cannot be
    redirected by a symlink swapped in after the open, so neither the create
    window nor a pre-existing looser file can leave wider permissions behind.
    ``O_NOFOLLOW`` refuses a symlinked target outright; the caller records a
    fail-open error reference instead of writing through it.

    The name is a content address (:func:`media_file_name`), which is what makes
    the ``O_TRUNC`` below safe — it can only ever truncate *this* payload's own
    file.  The one case a second write reaches an existing target is therefore
    handled by content, not by hope:

    * the payload is already stored byte for byte (a retry, a replay, or the same
      image twice under one ``(request_id, idx)``) — the file is left alone, only
      the configured mode is re-applied, and no byte is rewritten;
    * the file is a strict prefix of the payload — an interrupted write of this
      payload (crash, ENOSPC, kill between truncate and the last byte), which is
      repaired by finishing the write;
    * the file holds anything else — bytes this record does not describe.  That
      needs a SHA-256 collision to arise from two payloads, but the check does
      not rely on the assumption: it raises :class:`MediaPayloadConflict` and the
      caller records ``write_conflict`` instead of destroying the file.

    The existence check is not atomic with the ``os.open`` that follows it.
    Guardian has exactly one writer for a capture tree, and a concurrent second
    writer of the *same* name could only be writing the same payload (the name
    carries the digest), so the window changes no bytes; bytes written by
    something other than this writer are outside the contract and are what the
    check detects.
    """
    sha = hashlib.sha256(raw).hexdigest()
    filename = media_file_name(request_id, idx, sha, mime_type)
    rel = f"{MEDIA_SUBDIR}/{filename}"
    target = media_root / filename
    _ensure_media_dir(target.parent, config)
    existing = _classify_existing_payload(target, raw)
    if existing == "same":
        # Already stored exactly as this record describes it.  Leave the bytes
        # alone (a needless rewrite of a good copy can only introduce a partial
        # one) and enforce the configured mode.  Failing to tighten the mode is
        # logged, not recorded as a dropped payload: the reference resolves,
        # which is what the record promises.
        try:
            _apply_file_mode(target, config)
        except OSError as exc:
            logger.warning("Could not apply the media file mode: %s", exc)
        return rel, sha
    # "prefix" is this payload's own interrupted write — the fall-through below
    # completes it.  "absent" is the ordinary first write.
    fd = os.open(
        str(target),
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
        config.file_mode,
    )
    try:
        # Apply the mode to the descriptor that receives the payload: a
        # pathname-based chmod would let a group-writable directory swap the
        # path for a symlink between open() and the mode change, granting
        # access to an unrelated file instead.
        os.fchmod(fd, config.file_mode)
        view = memoryview(raw)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError(f"short write to {target}")
            view = view[written:]
    finally:
        os.close(fd)
    return rel, sha


def _image_metadata_for(
    raw: bytes, mime_type: str
) -> dict[str, Any]:
    """Build the metadata dict (dimensions best-effort)."""
    dims = _try_extract_image_dimensions(raw, mime_type)
    meta: dict[str, Any] = {"mime_type": mime_type, "size_bytes": len(raw)}
    if dims:
        meta["width"] = dims[0]
        meta["height"] = dims[1]
    return meta


def _store_image(
    raw: bytes,
    media_root: Path,
    request_id: str,
    idx: int,
    mime_type: str,
    config: CaptureConfig,
) -> dict[str, Any]:
    """Store one decoded payload and build the content block that references it.

    One place for the two producers (OpenAI ``image_url`` and Anthropic
    ``image``) so they cannot drift, in particular about *why* a payload is
    missing: every failure is fail-open and carries an ``error`` marker without a
    ``path``, so no reader resolves it and no archiver moves anything on its
    behalf.  ``write_conflict`` means a different payload already owns the
    content-addressed name; ``write_failed`` covers every other I/O refusal.
    """
    try:
        rel, sha = _write_media_file(
            media_root, request_id, idx, raw, mime_type, config
        )
    except MediaPayloadConflict as exc:
        logger.warning(
            "Refusing to overwrite a different payload (fail-open): %s", exc
        )
        return {"type": "image_media", "image_media": {"error": "write_conflict"}}
    except OSError as exc:
        logger.warning("Failed to write media file (fail-open): %s", exc)
        return {"type": "image_media", "image_media": {"error": "write_failed"}}
    return {
        "type": "image_media",
        "image_media": {
            "path": rel,
            "sha256": sha,
            **_image_metadata_for(raw, mime_type),
        },
    }


def _handle_openai_image_url(
    block: dict[str, Any],
    media_root: Path,
    request_id: str,
    idx: int,
    config: CaptureConfig,
) -> dict[str, Any]:
    """Extract an OpenAI ``image_url`` block's data-URL payload."""
    image_url = block.get("image_url")
    if not isinstance(image_url, dict):
        image_url = {"url": str(image_url) if image_url else ""}
    url = str(image_url.get("url", ""))
    if not url.startswith("data:"):
        # Remote URL — no payload to extract; pass through unchanged.
        return block
    parsed = parse_data_url(url)
    if parsed is None:
        return {"type": "image_media", "image_media": {"error": "malformed_data_url"}}
    mime_type, payload = parsed
    try:
        raw = base64.b64decode(payload)
    except Exception:
        logger.debug("Failed to decode image base64 — error reference only")
        return {"type": "image_media", "image_media": {"error": "decode_failed"}}
    return _store_image(raw, media_root, request_id, idx, mime_type, config)


def _handle_anthropic_image(
    block: dict[str, Any],
    media_root: Path,
    request_id: str,
    idx: int,
    config: CaptureConfig,
) -> dict[str, Any]:
    """Extract an Anthropic ``image`` block's base64 ``source.data`` payload."""
    source = block.get("source")
    if not isinstance(source, dict):
        return block
    if source.get("type") not in ("base64",):
        # URL-type sources carry no payload — pass through.
        return block
    data_str = source.get("data", "")
    mime_type = str(source.get("media_type", "image/png"))
    try:
        raw = base64.b64decode(data_str)
    except Exception:
        logger.debug("Failed to decode Anthropic image base64 — error reference only")
        return {"type": "image_media", "image_media": {"error": "decode_failed"}}
    return _store_image(raw, media_root, request_id, idx, mime_type, config)


def extract_media_from_messages(
    messages: Any,
    capture_root: Path,
    request_id: str,
    config: CaptureConfig,
) -> Any:
    """Replace image content blocks in request messages with media references.

    Walks ``messages`` (OpenAI chat format, as captured) and replaces every
    data-bearing image block with an ``image_media`` reference.  Returns the
    (possibly unchanged) messages.  ``messages`` may be ``None`` or a list of
    dicts; non-list input is returned as-is.

    ``config`` supplies the capture permissions (``file_mode`` for the files,
    ``directory_mode`` for ``media/``) so the media tree never inherits the
    ambient umask.  It is required, not defaulted: a caller that cannot supply
    the configured modes must fail rather than silently fall back to the umask.
    """
    if not isinstance(messages, list):
        return messages
    media_root = Path(capture_root) / MEDIA_SUBDIR
    result: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            result.append(msg)
            continue
        content = msg.get("content")
        if isinstance(content, list):
            new_blocks: list[Any] = []
            for idx, block in enumerate(content):
                if not isinstance(block, dict):
                    new_blocks.append(block)
                    continue
                block_type = block.get("type")
                if block_type == "image_url":
                    new_blocks.append(
                        _handle_openai_image_url(
                            block, media_root, request_id, idx, config
                        )
                    )
                elif block_type == "image":
                    new_blocks.append(
                        _handle_anthropic_image(
                            block, media_root, request_id, idx, config
                        )
                    )
                else:
                    new_blocks.append(block)
            new_msg = dict(msg)
            new_msg["content"] = new_blocks
            result.append(new_msg)
        else:
            result.append(msg)
    return result


def is_media_reference(block: Any) -> bool:
    """True when a content block is an ``image_media`` reference."""
    return (
        isinstance(block, dict)
        and block.get("type") == "image_media"
        and isinstance(block.get("image_media"), dict)
    )
