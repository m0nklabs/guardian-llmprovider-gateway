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

Descriptor invariant (issue #169):
- Every path this module opens for a payload goes through
  :func:`_open_regular_file`: a single ``os.open`` with ``O_NOFOLLOW`` and
  ``O_NONBLOCK``, then ``fstat`` demanding a regular file.  A symlink, FIFO,
  device or directory is refused by *returning* a fail-open error reference —
  never by hanging (a FIFO makes a blocking ``open`` wait for a peer, so
  ``O_NONBLOCK`` is what lets the ``fstat`` check run at all) and never by
  writing through it.
- The decision — reuse byte-identical content, complete an interrupted write, or
  refuse a different payload — and the write itself happen on that **one**
  descriptor.  Validation and use are therefore the same object; a path cannot
  be swapped between two syscalls to redirect either of them.
- **Nothing is ever truncated.** An existing file is resumed at the number of
  payload bytes it verifiably holds.  Two writers can reach one name only when
  they carry the same bytes (the name is the digest), so their writes commute and
  a truncate could only discard bytes another writer had already published —
  which would break a reference that writer had already returned.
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


def _open_regular_file(target: Path, flags: int, *, mode: int = 0o600) -> int:
    """Open *target* and return a descriptor that is a **regular** file.

    Always adds two flags, for two different reasons:

    * ``O_NOFOLLOW`` — a symlink at the path is refused by the open itself
      (``ELOOP``), so the target of a link is never opened, read or written
      through;
    * ``O_NONBLOCK`` — a FIFO (or another non-regular file) planted at the path
      makes the *open* block, not the operation that follows: ``O_WRONLY`` on a
      FIFO waits for a reader and ``O_RDONLY`` for a writer.  A blocking open
      never returns, so the ``fstat`` validation below would never get its turn
      and capture would hang instead of failing open.  With ``O_NONBLOCK`` the
      open returns (``O_WRONLY`` on a reader-less FIFO raises ``ENXIO``) or
      succeeds, and ``fstat`` then refuses what is not a regular file.

    Order is the whole point: **open first, validate the descriptor**.  A check
    on the path before the open (``lstat``, ``Path.exists``, a size lookup) can
    be invalidated by anything able to write the directory, and the two syscalls
    then disagree — the descriptor cannot be swapped once it exists.  A
    descriptor that is not a regular file is closed and refused as ``OSError``,
    which every caller turns into the fail-open error reference: never an
    exception into inference, never a hang.
    """
    fd = os.open(str(target), flags | os.O_NOFOLLOW | os.O_NONBLOCK, mode)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{target} exists and is not a regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _verified_prefix_length(fd: int, raw: bytes) -> int:
    """How many leading bytes of *raw* the open file already holds (0..len(raw)).

    ``len(raw)`` means the file *is* this payload, byte for byte.  A smaller
    number means those bytes are this payload's own and the rest is missing — an
    interrupted write, or one still in progress (see
    :func:`_open_payload_target`).  Anything else raises
    :class:`MediaPayloadConflict`: a different byte at any position, a file
    longer than the payload, or one that grows while it is read.

    The comparison streams the descriptor in ``PAYLOAD_COMPARE_CHUNK`` chunks
    against a view of *raw*, so it costs one fixed-size buffer no matter what is
    on disk: the length it reports is the length it actually verified.
    """
    size = os.fstat(fd).st_size
    if size > len(raw):
        raise MediaPayloadConflict(
            f"the stored file holds {size} byte(s), more than this "
            f"{len(raw)}-byte payload"
        )
    os.lseek(fd, 0, os.SEEK_SET)
    expected = memoryview(raw)
    offset = 0
    while True:
        chunk = os.read(fd, PAYLOAD_COMPARE_CHUNK)
        if not chunk:
            break
        end = offset + len(chunk)
        if end > len(raw):
            raise MediaPayloadConflict(
                f"the stored file grew past this {len(raw)}-byte payload while "
                "it was being read"
            )
        if chunk != expected[offset:end]:
            raise MediaPayloadConflict("the stored file does not hold this payload")
        offset = end
    return offset


def _open_payload_target(
    target: Path, raw: bytes, config: CaptureConfig
) -> tuple[int, int]:
    """Open *target* for this payload; returns ``(fd, verified)``.

    ``verified`` is the number of leading payload bytes the file already holds,
    and it is what the caller must *resume from*:

    * ``0`` — this call created the file exclusively (``O_CREAT|O_EXCL``), so
      nothing of anyone else's was ever at that name;
    * ``len(raw)`` — the file already held exactly this payload: reuse it and
      touch no byte;
    * anything in between — a strict prefix of this payload, i.e. an interrupted
      write **or one still running** under the same name (two identical payloads
      under one ``(request_id, idx)`` reach the same content-addressed name).

    **Nothing is ever truncated here**, which is the whole point: a name is a
    digest, so a concurrent writer of it can only be writing these same bytes at
    these same offsets, and two writes of identical bytes commute.  Truncating
    instead would discard bytes another writer may already have published — and
    if this writer then failed, a reference another one had already returned
    would stop resolving (issue #171 review, round 4).  The file only ever grows,
    so resuming at the verified offset cannot leave a hole.
    """
    try:
        fd = _open_regular_file(
            target, os.O_RDWR | os.O_CREAT | os.O_EXCL, mode=config.file_mode
        )
        return fd, 0
    except FileExistsError:
        fd = _open_regular_file(target, os.O_RDWR)
    try:
        return fd, _verified_prefix_length(fd, raw)
    except BaseException:
        os.close(fd)
        raise


def _write_payload_from(fd: int, raw: bytes, offset: int, target: Path) -> None:
    """Write ``raw[offset:]`` at ``offset`` through *fd*; never truncate.

    Positional writes rather than ``lseek``+``write``: the offset is the one that
    was verified, so it cannot drift with the descriptor's own position, and a
    concurrent writer of the same bytes writes the same values to the same places.
    """
    view = memoryview(raw)
    position = offset
    while position < len(raw):
        written = os.pwrite(fd, view[position:], position)
        if written <= 0:
            raise OSError(f"short write to {target} at byte {position}")
        position += written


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
    umask: ``os.fchmod`` applies it to the descriptor that receives the payload
    *before* any payload byte is written, so neither a umask-masked create nor a
    pre-existing looser file can leave wider permissions behind.  A
    pathname-based ``chmod`` would let anything able to write ``media/`` swap the
    path for a symlink between the open and the mode change; the descriptor
    cannot be swapped once it exists.

    One descriptor decides the whole write (see :func:`_open_regular_file` and
    :func:`_open_payload_target`), so there is no window between "look" and
    "act" for a non-regular file to appear in, and **no truncation anywhere**:
    the writer resumes at the number of payload bytes the file already verifiably
    holds.  Bytes already in the file are this payload's own (the name is its
    digest, so a concurrent writer writes the same bytes at the same offsets),
    which makes resuming idempotent and makes discarding them pointless at best:

    * ``verified == len(raw)`` — the file already holds this payload: reuse it,
      re-apply only the configured mode, never a payload byte;
    * ``verified < len(raw)`` — write the missing tail at that offset, whether
      the gap is an interrupted write of this payload or one still in progress;
    * anything else is a payload this record does not describe: a
      :class:`MediaPayloadConflict`, and the caller records ``write_conflict``
      instead of destroying the file.  A symlink, FIFO, device or directory at
      the name is refused as ``OSError`` (``write_failed``) — and, because the
      open is non-blocking, refused by *returning*, never by hanging.
    """
    sha = hashlib.sha256(raw).hexdigest()
    filename = media_file_name(request_id, idx, sha, mime_type)
    rel = f"{MEDIA_SUBDIR}/{filename}"
    target = media_root / filename
    _ensure_media_dir(target.parent, config)
    fd, verified = _open_payload_target(target, raw, config)
    try:
        if verified == len(raw):
            try:
                os.fchmod(fd, config.file_mode)
            except OSError as exc:
                # The reference resolves (that is what the record promises), so a
                # mode that could not be repaired is logged, not recorded as a
                # dropped payload.
                logger.warning("Could not apply the media file mode: %s", exc)
            return rel, sha
        os.fchmod(fd, config.file_mode)
        _write_payload_from(fd, raw, verified, target)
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
