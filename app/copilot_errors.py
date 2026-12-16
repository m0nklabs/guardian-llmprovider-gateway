"""Credential-safe OpenAI errors and narrowly forwarded retry guidance."""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import timezone
from email.utils import format_datetime, parsedate_to_datetime


# Upstream exception messages and arbitrary response headers can contain tokens
# or prompts. Only a syntactically valid Retry-After value crosses this boundary.
def retry_after(value: object) -> str | None:
    """Return an HTTP delay/date, never arbitrary header content."""
    if not isinstance(value, str) or not value or len(value) > 128:
        return None
    if "\r" in value or "\n" in value:
        return None
    value = value.strip()
    if re.fullmatch(r"[0-9]{1,10}", value):
        return value
    try:
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            return None
        # Normalization can overflow even when parsing succeeds. HTTP date names
        # are locale-independent; do not use process-locale strftime names.
        expected = format_datetime(parsed.astimezone(timezone.utc), usegmt=True)
    except (TypeError, ValueError, OverflowError):
        return None
    # Only IMF-fixdate is forwarded; parsing a liberal mail date is insufficient.
    return value if value == expected else None


# A parameter rejection may name only a field from this bounded vocabulary.
# The SDK message is untrusted data: it is parsed for a parameter name and its
# wording, model ID and any embedded data never reach the client.
KNOWN_PARAMETERS = frozenset({
    "temperature", "top_p", "top_k", "seed", "presence_penalty",
    "frequency_penalty", "max_tokens", "max_completion_tokens",
    "reasoning_effort", "stop", "logprobs", "top_logprobs", "user",
    "stream_options", "response_format", "tools", "tool_choice",
    "parallel_tool_calls", "n",
})

# What the caller can do instead, stated once and independently of SDK text.
# A reasoning model refuses sampling controls while reasoning is active, so
# "supported" here means the accepted value of the same control or its absence.
_SUPPORTED_ALTERNATIVE = {
    "temperature": "Only temperature=1 is accepted while reasoning is active; send temperature=1 or omit the parameter.",
    "top_p": "top_p is accepted only when reasoning_effort resolves to 'none'; otherwise omit top_p.",
    "logprobs": "logprobs is accepted only when reasoning_effort resolves to 'none'; otherwise omit logprobs.",
    "top_logprobs": "top_logprobs is accepted only when reasoning_effort resolves to 'none'; otherwise omit top_logprobs.",
    "reasoning_effort": "Send a reasoning_effort value advertised in /v1/models capabilities.supports.reasoning_effort.",
    "presence_penalty": "This model family has no presence_penalty control; omit the parameter.",
    "frequency_penalty": "This model family has no frequency_penalty control; omit the parameter.",
    "stop": "This model family has no stop-sequence control; omit the parameter.",
}
_DEFAULT_ALTERNATIVE = (
    "Omit the parameter; /v1/models lists the request fields this bridge accepts."
)

# Message shapes raised by LiteLLM's OpenAI chat and Responses parameter
# validation. Each pattern yields either a named parameter or a list of names.
_SETTING_PARAMETER = re.compile(r"Setting\s+`([A-Za-z0-9_.-]{1,64})`\s+is not supported")
_ASSIGNED_WHILE_REASONING = re.compile(
    r"\b([a-z][a-z0-9_]{1,63})\s*=\s*[^\s,]+\s+while\s+reasoning\s+is\s+active")
_ONLY_SUPPORTS_LIST = re.compile(
    r"only\s+supports\s+([a-z0-9_]+(?:\s*,\s*[a-z0-9_]+)*)\s+when\s+reasoning")
_REASONING_EFFORT_REJECTED = re.compile(
    r"reasoning_effort=[^\s,]+\s+is\s+not\s+supported")


@dataclass(frozen=True)
class ParameterRejection:
    """A rejected request parameter and a bounded, actionable explanation."""

    param: str | None
    message: str


def is_unsupported_params_error(error: BaseException) -> bool:
    """Recognize LiteLLM's UnsupportedParamsError by class name, not by import.

    The bridge runs in the LiteLLM environment but every unit test runs without
    it, and a subclass (for example a provider-specific one) must match too.
    """
    return any(base.__name__ == "UnsupportedParamsError" for base in type(error).__mro__)


def _bounded(name: str | None) -> str | None:
    """Return the name only when it belongs to the known request vocabulary."""
    if not isinstance(name, str):
        return None
    candidate = name.strip().strip("`'\"").lower()
    return candidate if candidate in KNOWN_PARAMETERS else None


def _extract_param(message: str, request_keys: Iterable[str] | None) -> str | None:
    stripped = message.strip()
    # Some SDK wrappers raise with only the parameter name as the message.
    if _bounded(stripped):
        return _bounded(stripped)
    match = _SETTING_PARAMETER.search(message)
    if match:
        return _bounded(match.group(1))
    match = _ASSIGNED_WHILE_REASONING.search(message)
    if match:
        return _bounded(match.group(1))
    if _REASONING_EFFORT_REJECTED.search(message):
        return "reasoning_effort"
    match = _ONLY_SUPPORTS_LIST.search(message)
    if match:
        candidates = [name.strip() for name in match.group(1).split(",")]
        candidates = [name for name in candidates if _bounded(name)]
        requested = {str(key).lower() for key in request_keys or ()}
        if requested:
            named = [name for name in candidates if name in requested]
            if len(named) == 1:
                return named[0]
            return None
        if len(candidates) == 1:
            return candidates[0]
    return None


def describe_unsupported_parameter(error: BaseException,
                                   request_keys: Iterable[str] | None = None) -> ParameterRejection | None:
    """Map an SDK parameter rejection onto a bounded client-facing description.

    Returns ``None`` for every other exception. Messages come from this module's
    static vocabulary and never quote the SDK's text, so no stack trace, model
    endpoint or credential can ride along.
    """
    if not is_unsupported_params_error(error):
        return None
    param = _extract_param(str(error), request_keys)
    if param is None:
        return ParameterRejection(
            None,
            "The model rejected a request parameter that the bridge could not attribute. "
            + _DEFAULT_ALTERNATIVE,
        )
    guidance = _SUPPORTED_ALTERNATIVE.get(param, _DEFAULT_ALTERNATIVE)
    return ParameterRejection(param, f"Parameter '{param}' is not supported by this model. {guidance}")


def error_status(error: BaseException) -> int:
    """Classify by structured status/type, never by credential-bearing text."""
    if is_unsupported_params_error(error):
        # The caller's parameter choice is the cause even when the SDK's
        # generic chat validation reports its own internal 500.
        return 400
    code = getattr(error, "status_code", None)
    if isinstance(code, int) and not isinstance(code, bool) and 400 <= code <= 599:
        return code
    if isinstance(error, TimeoutError):
        return 504
    # httpx timeouts do not inherit the built-in TimeoutError.
    import httpx

    return 504 if isinstance(error, httpx.TimeoutException) else 502


def error_payload(error: BaseException, request_keys: Iterable[str] | None = None) -> dict:
    """Describe failure without quoting the provider's exception or body."""
    rejection = describe_unsupported_parameter(error, request_keys)
    if rejection is not None:
        return {"error": {"message": rejection.message, "type": "invalid_request_error",
                          "param": rejection.param, "code": "unsupported_parameter"}}
    status = error_status(error)
    if status == 429:
        kind, code, message = "rate_limit_error", "rate_limit_exceeded", "Copilot rate limit reached; retry at the caller."
    elif status in (401, 403):
        kind, code, message = "authentication_error", "upstream_authentication_failed", "Copilot upstream authentication failed."
    elif status == 504:
        kind, code, message = "timeout_error", "upstream_timeout", "Copilot upstream timed out."
    elif status < 500:
        kind, code, message = "invalid_request_error", "upstream_request_rejected", "Copilot upstream rejected the request."
    else:
        kind, code, message = "api_error", "upstream_error", "Copilot upstream request failed."
    return {"error": {"message": message, "type": kind, "param": None, "code": code}}


def error_headers(error: BaseException) -> dict[str, str]:
    """Forward only validated Retry-After on a rate limit or unavailable service."""
    if error_status(error) not in (429, 503):
        return {}
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", None)
    accepted = retry_after(
        headers.get("retry-after", headers.get("Retry-After"))) \
        if isinstance(headers, Mapping) else None
    if accepted is None:
        # _invoke attaches its captured hint at the exception level; a
        # reconstructed response with unrelated headers must not hide it.
        error_headers_map = getattr(error, "headers", None)
        accepted = retry_after(
            error_headers_map.get("retry-after",
                                  error_headers_map.get("Retry-After"))) \
            if isinstance(error_headers_map, Mapping) else None
    return {"Retry-After": accepted} if accepted is not None else {}