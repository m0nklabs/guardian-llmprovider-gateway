"""Engine-suffix routing for local models — ``<model-id>@<engine>``.

Caretaker owns the local model catalogue and may declare **engine variants**
per model in its ``models:`` block, e.g.::

    models:
      qwen4-35b-a3b:
        brand: qwen
        engines:
          strata: {context: 262144}

Guardian shows and routes those variants. The local provider document maps each
engine to its own OpenAI-compatible API base (the same shape as ``base_url``)::

    engine_urls:
      llama:  http://127.0.0.1:11440/v1
      strata: http://127.0.0.1:11460/v1

Contract (operator decision, 2026-12-08):

* the separator is ``@`` at the end of the id, and only the **last** ``@`` can
  start a suffix: ``a@b@strata`` selects model ``a@b`` on engine ``strata``;
* a tail is a suffix only when it names a **configured** engine. Otherwise the
  whole string is the model id, so ``naam@vllm`` keeps the pre-existing
  ``404 model_not_served`` path instead of silently falling back to
  ``base_url``;
* a BARE name is served by its catalogue entry's ``default_engine`` (or its
  only variant, or a flat ``kind``) — caretaker's own rule, so the two sides
  cannot disagree — and that resolved engine decides both the upstream hop and
  the caretaker activation route: llama keeps ``/ensure``, every other engine
  has its own ``/<engine>/ensure`` surface (caretaker #53, one route per
  engine, never a fallback chain);
* without ``engine_urls`` nothing changes: no suffix ids are advertised and
  every request is routed exactly as before;
* the suffix is stripped before the upstream hop — an engine never sees it;
* the route line reports where the engine decision came from —
  ``engine_source=suffix|catalogue|fallback`` — without changing the chosen
  engine or URL, when ``engine_urls`` is configured (without it the feature is
  off and no route line is emitted, exactly as before). A fallback for a model
  that is not the historical flat llama model (declared variants, a
  ``default_engine``/``kind`` expectation, or a route elsewhere earlier in this
  process) is a warning naming the model and the expected engines; the
  historical flat llama model's fallback stays quiet;
* an ``engine_urls`` value must be a **real API base**, not merely a string
  that starts with ``http``: an ``http``/``https`` scheme, a non-empty host, a
  parseable port, and none of the parts that mean nothing in a base URL
  (userinfo, query, fragment). A value that fails is refused with a warning —
  that engine is not routable at all, instead of being advertised and then
  failing on the first request. The ``/v1`` API suffix is normalized away from
  the parsed **path**; a host that happens to be named ``v1`` is a host.

The provider document is read from the live ``CONFIG`` mapping, so
``POST /api/config/reload`` applies without a restart. Everything here is
fail-open for *this feature only*: an unreadable or invalid ``engine_urls``
block means "no engine routing", never a broken local path.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from app.paths import local_models_file

logger = logging.getLogger("Guardian.EngineRouting")

#: Separator between the advertised model id and the engine name.
SUFFIX_SEPARATOR = "@"

#: The engine a model is served by when its entry declares none: caretaker's
#: historical flat llama model, and the engine its plain ``POST /ensure`` drives
#: (caretaker #53: exactly one control route per engine).
DEFAULT_ENGINE = "llama"

#: Where a request's engine decision came from, as reported by the route line.
ENGINE_SOURCE_SUFFIX = "suffix"
ENGINE_SOURCE_CATALOGUE = "catalogue"
ENGINE_SOURCE_FALLBACK = "fallback"

#: Last non-default engine each model routed to in this process lifetime.
#: Only a non-default engine is recorded: the fallback warning exists for a
#: model that routed elsewhere earlier and now lands on the default engine,
#: never for the historical flat llama model that has always been on it.
_routed_engines: dict[str, str] = {}

#: Provider documents are ``config/providers/<name>.settings.yaml``.
_PROVIDER_DOCUMENT_SUFFIX = ".settings.yaml"

#: An engine name is a config key that ends up in a public model id: it must
#: not contain the separator (or anything else that would split the id).
_ENGINE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

#: Transport schemes an engine API base may use.
_ENGINE_URL_SCHEMES = frozenset({"http", "https"})

#: Provider-name sets already warned about as ambiguous (log once per set).
_ambiguous_warned: set[tuple[str, ...]] = set()


# ── configuration read ───────────────────────────────────────────────


def _providers_section() -> Mapping[str, Any]:
    """Return the provider documents of the live configuration."""
    from app.config_loader import CONFIG  # local import: avoids an import cycle

    providers = CONFIG.get("providers")
    return providers if isinstance(providers, Mapping) else {}


def _owner_provider_name() -> str | None:
    """Name of the provider document that owns the local model registry."""
    try:
        name = local_models_file().name
    except Exception as exc:  # noqa: BLE001 — discovery must never break
        logger.debug("could not resolve the local registry document: %s", exc)
        return None
    if not name:
        return None
    if name.endswith(_PROVIDER_DOCUMENT_SUFFIX):
        name = name[: -len(_PROVIDER_DOCUMENT_SUFFIX)]
    return name or None


def clean_engine_name(value: Any) -> str:
    """A log-safe rendering of an engine name (never the URL)."""
    if isinstance(value, str):
        return value.strip()[:64]
    return type(value).__name__


def _engine_url_rejection(url: str) -> str | None:
    """Why *url* cannot be an engine API base, or ``None`` when it can.

    An engine base is **published**: discovery advertises ``<model>@<engine>``
    and inference builds an upstream hop from it, so a value that is only a
    string starting with ``http`` turns a configuration typo into a request-time
    failure on a model the operator was told was available. Everything the
    string itself can settle is settled here — the scheme, a real host, a
    parseable port, and the parts that carry no meaning in an API base
    (userinfo, query, fragment).

    The returned reason is safe to log: it never contains the value, which is
    what keeps a credential inside a malformed URL out of the log.
    """
    if not url:
        return "the URL is empty"
    if any(char.isspace() for char in url):
        return "the URL contains whitespace"
    if "?" in url or "#" in url:
        return "an API base must not carry a query or fragment"
    try:
        parts = urlsplit(url)
    except ValueError:
        return "the URL cannot be parsed"
    scheme = (parts.scheme or "").lower()
    if scheme not in _ENGINE_URL_SCHEMES:
        if not scheme:
            return "the URL has no scheme (expected http or https)"
        # ``urlsplit`` only accepts a scheme token here, so echoing it is
        # bounded and diagnostic — it is the scheme, never the URL.
        return f"scheme '{scheme[:16]}' is not http or https"
    if parts.username or parts.password or "@" in (parts.netloc or ""):
        return "a URL with userinfo is not an API base"
    if not parts.hostname:
        return "the URL has no host"
    try:
        _ = parts.port  # the accessor is the check: a bad port raises ValueError
    except ValueError:
        return "the port is not a number"
    return None


def parse_engine_urls(raw: Any) -> dict[str, str]:
    """Return ``{engine: base_url}`` from an ``engine_urls:`` block.

    Invalid entries are skipped with a warning (fail-open for this feature):
    the engine simply has no configured URL and is therefore not routable — not
    advertised by discovery, not selectable by a suffix, never a half-built map
    or an exception on the request path. A value is only accepted when it is a
    usable API base (:func:`_engine_url_rejection`), because a hostless or
    otherwise unusable one would otherwise surface as a failed request long
    after the configuration looked fine.
    The configured URL is never echoed into the log — only the engine name and
    the reason.
    """
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        logger.warning(
            "engine_urls must be a mapping of engine -> API base URL; ignoring %s",
            type(raw).__name__,
        )
        return {}

    urls: dict[str, str] = {}
    for engine, value in raw.items():
        name = engine.strip() if isinstance(engine, str) else ""
        if not name or not _ENGINE_NAME_PATTERN.match(name):
            logger.warning(
                "engine_urls entry ignored: engine name %r is not a plain id",
                clean_engine_name(engine),
            )
            continue
        if not isinstance(value, str):
            logger.warning(
                "engine_urls entry ignored: engine '%s' — the URL is not a "
                "string (%s); engine-suffix routing stays off for that engine",
                name,
                type(value).__name__,
            )
            continue
        url = value.strip()
        reason = _engine_url_rejection(url)
        if reason is not None:
            logger.warning(
                "engine_urls entry ignored: engine '%s' — %s; "
                "engine-suffix routing stays off for that engine",
                name,
                reason,
            )
            continue
        urls[name] = url.rstrip("/")
    return urls


def configured_engine_urls() -> dict[str, str]:
    """Engine URL map of the local provider (empty when not configured).

    The document that owns the local model registry wins. When that document
    carries no ``engine_urls`` key at all, a single provider declaring one is
    still unambiguous (the provider file may have been renamed). Ambiguous
    declarations are refused: two engine maps cannot both own a bare
    ``@engine`` suffix, so the feature stays off until exactly one remains.
    """
    documents = _providers_section()
    owner = _owner_provider_name()
    owner_document = documents.get(owner) if owner else None
    if isinstance(owner_document, Mapping) and "engine_urls" in owner_document:
        return parse_engine_urls(owner_document.get("engine_urls"))

    declared: list[tuple[str, dict[str, str]]] = []
    for name, document in documents.items():
        if not isinstance(document, Mapping):
            continue
        urls = parse_engine_urls(document.get("engine_urls"))
        if urls:
            declared.append((str(name), urls))
    if len(declared) == 1:
        return declared[0][1]
    if len(declared) > 1:
        names = tuple(sorted(name for name, _ in declared))
        if names not in _ambiguous_warned:
            _ambiguous_warned.add(names)
            logger.warning(
                "engine_urls is declared by more than one provider (%s); "
                "engine-suffix routing stays disabled until one of them owns it",
                ", ".join(names),
            )
    return {}


# ── model-side declaration ───────────────────────────────────────────


def declared_engines(model_entry: Any) -> tuple[str, ...]:
    """Engine names a caretaker model entry declares in its ``engines:`` block.

    Accepts the mapping form (``{engine: {...}}``) and the list form; anything
    else declares nothing. Names keep their declaration order, deduped.
    """
    if not isinstance(model_entry, Mapping):
        return ()
    raw = model_entry.get("engines")
    if isinstance(raw, Mapping):
        candidates: Collection[Any] = list(raw.keys())
    elif isinstance(raw, (list, tuple, set, frozenset)):
        candidates = list(raw)
    else:
        return ()
    names: list[str] = []
    for candidate in candidates:
        name = candidate.strip() if isinstance(candidate, str) else ""
        if name and name not in names:
            names.append(name)
    return tuple(names)


def model_engines(models: Any, model_name: str | None) -> tuple[str, ...]:
    """Declared engines of one model, safe for missing/opaque managers."""
    if not model_name or not isinstance(models, Mapping):
        return ()
    return declared_engines(models.get(model_name))


def note_routed_engine(model_name: Any, engine: Any) -> None:
    """Remember that ``model_name`` routed to a non-default engine.

    Process-lifetime only: the fallback warning distinguishes a model that
    routed elsewhere earlier from one that was always the historical flat llama
    model. A default-engine route is not recorded, because falling back to
    ``DEFAULT_ENGINE`` is not "elsewhere".
    """
    if not isinstance(model_name, str) or not model_name:
        return
    if not isinstance(engine, str) or not engine or engine == DEFAULT_ENGINE:
        return
    _routed_engines[model_name] = engine


def routed_elsewhere(model_name: Any) -> str | None:
    """The non-default engine ``model_name`` last routed to, or ``None``."""
    if not isinstance(model_name, str) or not model_name:
        return None
    return _routed_engines.get(model_name)


def fallback_expected_engines(model_name: Any, model_entry: Any) -> tuple[str, ...]:
    """Engines a fallback request should have routed to, in declaration order.

    A model that is not the historical flat llama model carries an expectation:
    the variants its ``engines:`` block declares, its ``default_engine``, a flat
    ``kind`` declaration, or the engine it routed to earlier in this process's
    lifetime. A partial entry can carry ``default_engine`` without an
    ``engines:`` block (the registry adopts engine fields independently), so
    ``default_engine`` is read directly as well. The historical flat llama model
    declares none and has no route history, so it returns an empty tuple and no
    warning is emitted for it.

    The names are raw configuration values here; the logging caller is
    responsible for sanitizing them before they reach a log line.
    """
    expected: list[str] = []
    for name in declared_engines(model_entry):
        if name not in expected:
            expected.append(name)
    if isinstance(model_entry, Mapping):
        for value in (model_entry.get("default_engine"), model_entry.get("kind")):
            if not isinstance(value, str):
                continue
            name = value.strip()
            if name and name != DEFAULT_ENGINE and name not in expected:
                expected.append(name)
    previous = routed_elsewhere(model_name)
    if previous is not None and previous not in expected:
        expected.append(previous)
    return tuple(expected)


def catalog_entry(manager: Any, model_name: str | None) -> Any:
    """The catalogue entry of ``model_name``, safe for missing/opaque managers.

    The engine a BARE name resolves to lives on that model's entry, so both the
    request hotpath and the caretaker activation read it from the bound model
    manager. A manager without a ``models`` mapping (a test double, an unbound
    runtime) declares no engine instead of raising on the request path.
    """
    models = getattr(manager, "models", None)
    if not model_name or not isinstance(models, Mapping):
        return None
    return models.get(model_name)


# ── suffix selection ─────────────────────────────────────────────────


def split_engine_suffix(
    model_id: str, known_engines: Collection[str]
) -> tuple[str, str | None]:
    """Split ``<model-id>@<engine>`` at its LAST ``@``.

    Returns ``(model_id, None)`` when there is no suffix: no ``@``, no known
    engine at the tail, an empty model part (``"@strata"``) or an empty engine
    part. The caller then treats the returned value as the model id exactly as
    before — an unknown tail is never a silent engine selection.
    """
    if not isinstance(model_id, str) or not known_engines:
        return model_id, None
    if SUFFIX_SEPARATOR not in model_id:
        return model_id, None
    name, separator, engine = model_id.rpartition(SUFFIX_SEPARATOR)
    if separator and name and engine in known_engines:
        return name, engine
    return model_id, None


def engine_target_url(engine_base_url: str) -> str:
    """The proxy-target form of an engine API base (``…/v1`` → ``…``).

    ``engine_urls`` values have the same shape as a provider ``base_url`` — an
    OpenAI-compatible API base, normally ending in ``/v1``. The local transport
    builder appends ``/v1/{path}`` itself, so the API suffix is normalized away
    here instead of being duplicated on the wire.

    The value is re-validated through the same check the map is built with, so
    this normalization can never manufacture a target out of an unusable URL —
    a caller that skipped :func:`parse_engine_urls` gets the empty base, which
    the ``/v1`` builder already refuses as ``502 invalid_base_url``, instead of
    a hop to a nonsense destination. The same holds for its *result*: the API
    suffix is stripped from the parsed **path**, never from the string, because
    a root base may legitimately be a single-label host named ``v1``
    (``http://v1``) and a string suffix test would cut the authority there.
    """
    base = (engine_base_url or "").strip().rstrip("/")
    reason = _engine_url_rejection(base)
    if reason is None:
        parts = urlsplit(base)
        path = parts.path.rstrip("/")
        if path.endswith("/v1"):
            path = path[: -len("/v1")].rstrip("/")
        base = urlunsplit((parts.scheme, parts.netloc, path, "", ""))
        # Validate what this function returns, not only what it was given: the
        # output is what the ``/v1`` builder hops to.
        reason = _engine_url_rejection(base)
    if reason is not None:
        logger.error(
            "refusing an engine target URL: %s (the engine is not routable)", reason
        )
        return ""
    return base


# ── the engine a request / activation targets ────────────────────────


@dataclass(frozen=True)
class EngineResolution:
    """The engine a request targets and where that choice came from.

    ``engine`` keeps :func:`resolved_engine`'s meaning: a configured engine
    name, or ``None`` for the historical llama default (the plain ``base_url``
    hop). ``source`` names the decision for the route line:
    :data:`ENGINE_SOURCE_SUFFIX` (explicit ``@<engine>``),
    :data:`ENGINE_SOURCE_CATALOGUE` (the model entry chose, including a
    deliberate ``llama``), or :data:`ENGINE_SOURCE_FALLBACK` (the entry named
    no usable configured engine, so the default serves it).
    """

    engine: str | None
    source: str

    @property
    def effective_engine(self) -> str:
        """The engine name to report (``llama`` for the ``None`` default)."""
        return self.engine or DEFAULT_ENGINE


def engine_resolution(
    model_entry: Any,
    known_engines: Collection[str],
    *,
    selected: str | None = None,
) -> EngineResolution:
    """The engine that serves a request and where that decision came from.

    ``selected`` is the variant an ``@<engine>`` suffix already picked
    (:func:`split_engine_suffix` — the id is parsed exactly once). Without a
    suffix the catalogue decides, mirroring caretaker's own
    ``_default_engine`` rule (``caretaker/manager_llamacpp.py``) so the two
    sides cannot disagree about who serves a BARE name:

    - an ``engines`` entry (mapping **or** list form — :func:`declared_engines`
      normalizes both): its ``default_engine``, otherwise its only variant
      (a single variant is its own default — the reason caretaker lets the
      field be omitted with one variant);
    - a flat entry: its own ``kind`` discriminator, when the registry carries
      one (``kind: strata`` is a strata entry with no ``engines`` block);
    - anything else: ``None``, the historical llama model whose hop is
      ``base_url`` and whose activation is caretaker's plain ``/ensure``.

    Only a **configured** engine is returned (a key of ``engine_urls``), the
    same rule a suffix follows: without the field nothing is routable, so a
    configuration that never adopted engine routing keeps exactly today's
    behaviour. A value that is not a plain engine id is ignored as well — the
    name reaches a caretaker control **path**, so it is validated here, once.

    ``source`` is reporting only: ``engine`` is exactly what
    :func:`resolved_engine` returned before the source existed, so the routing
    decision and the URL chosen stay unchanged. A deliberate catalogue
    ``llama`` is ``ENGINE_SOURCE_CATALOGUE`` even when ``llama`` is not listed
    in ``engine_urls``; the default hop is what the catalogue asked for.
    """
    if selected:
        return EngineResolution(engine=selected, source=ENGINE_SOURCE_SUFFIX)
    if not isinstance(model_entry, Mapping):
        return EngineResolution(engine=None, source=ENGINE_SOURCE_FALLBACK)
    declared = declared_engines(model_entry)
    candidate: str | None = None
    if declared:
        configured = model_entry.get("default_engine")
        if isinstance(configured, str) and configured.strip():
            candidate = configured.strip()
        elif len(declared) == 1:
            candidate = declared[0]
    else:
        kind = model_entry.get("kind")
        if isinstance(kind, str) and kind.strip():
            candidate = kind.strip()
    if not candidate or not _ENGINE_NAME_PATTERN.match(candidate):
        return EngineResolution(engine=None, source=ENGINE_SOURCE_FALLBACK)
    if candidate == DEFAULT_ENGINE:
        return EngineResolution(
            engine=candidate if candidate in known_engines else None,
            source=ENGINE_SOURCE_CATALOGUE,
        )
    if candidate in known_engines:
        return EngineResolution(engine=candidate, source=ENGINE_SOURCE_CATALOGUE)
    return EngineResolution(engine=None, source=ENGINE_SOURCE_FALLBACK)


def resolved_engine(
    model_entry: Any,
    known_engines: Collection[str],
    *,
    selected: str | None = None,
) -> str | None:
    """The engine that serves a request, from ONE resolution.

    Wrapper around :func:`engine_resolution` for callers that only need the
    engine name; see there for the resolution rule and the source names.
    """
    return engine_resolution(model_entry, known_engines, selected=selected).engine


def caretaker_ensure_path(engine: str | None) -> str:
    """The caretaker control-API path that activates a model on ``engine``.

    One route per engine (caretaker #53): the plain ``/ensure`` drives llama and
    every other engine has its own ``/<engine>/ensure`` surface which owns that
    engine exclusively. The choice is made ONCE from the resolved engine — a
    fallback chain (``/ensure``, then ``/<engine>/ensure``) would activate two
    engines and hide the real refusal.

    ``None`` (no engine resolved: the feature is off, or the entry declares
    none) and ``llama`` keep ``/ensure``. An unusable name is treated the same
    way on purpose: caretaker then answers its typed ``409`` naming the route
    that can serve the model, which is the safe, pre-existing failure — never a
    guessed path and never a local fallback.
    """
    if not engine or engine == DEFAULT_ENGINE:
        return "/ensure"
    if not _ENGINE_NAME_PATTERN.match(engine):
        return "/ensure"
    return f"/{engine}/ensure"


def caretaker_release_path(engine: str | None) -> str:
    """The caretaker control-API path that releases ``engine``'s engine.

    The mirror of :func:`caretaker_ensure_path`, for the same reason: exactly one
    release route per engine. llama's release is the pre-existing ``/unload``;
    every other engine owns ``/<engine>/release`` (caretaker's Strata surface:
    "stop the engine, freeing its VRAM; idempotent"). ``None`` — no engine
    resolved — keeps llama's route, exactly like the ensure path.

    An unusable engine name raises instead of falling back to ``/unload``: a
    release is destructive, so a malformed name must never unload llama on its
    way to a route that does not exist. Only a resolved engine (one of
    ``engine_urls``, see :func:`resolved_engine`) reaches here in practice.
    """
    if not engine or engine == DEFAULT_ENGINE:
        return "/unload"
    if not _ENGINE_NAME_PATTERN.match(engine):
        raise ValueError(
            f"refusing to build a release path for engine {clean_engine_name(engine)!r}"
        )
    return f"/{engine}/release"


class EngineVariantNotServed(LookupError):
    """The selected engine is configured, but this model does not serve it."""

    def __init__(self, *, engine: str, model: str) -> None:
        self.engine = engine
        self.model = model
        super().__init__(
            f"Model '{model}' does not declare engine '{engine}'"
        )


def served_engine_url(
    engine: str,
    canonical_model: str,
    model_entry: Any,
    engine_urls: Mapping[str, str],
) -> str:
    """Return the engine's base URL when *canonical_model* declares that variant.

    Raises :class:`EngineVariantNotServed` when the engine has no configured
    URL or the model does not declare it — the caller turns that into the
    established ``404 model_not_served`` shape, never a default-engine fallback.
    """
    base_url = engine_urls.get(engine) if isinstance(engine_urls, Mapping) else None
    if not base_url or engine not in declared_engines(model_entry):
        raise EngineVariantNotServed(engine=engine, model=canonical_model)
    return base_url
