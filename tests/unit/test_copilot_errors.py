from app.copilot_errors import error_headers, error_payload, error_status


def test_error_headers_falls_back_to_exception_level_hint():
    """A reconstructed response with unrelated headers must not hide the
    Retry-After hint that _invoke captured at the exception level (review
    finding on PR #106, head be8f4ab)."""
    class Response:
        headers = {"Content-Type": "application/json"}

    class StatusError(Exception):
        status_code = 429
        response = Response()
        headers = {"Retry-After": "7"}

    assert error_headers(StatusError("rate limited")) == {"Retry-After": "7"}

    class Hintless(Exception):
        status_code = 429
        response = Response()

    assert error_headers(Hintless("rate limited")) == {}

    class InvalidHint(Exception):
        status_code = 503
        response = Response()
        headers = {"Retry-After": "not-a-number"}

    assert error_headers(InvalidHint("unavailable")) == {}


# ---------------------------------------------------------------------------
# Parameter rejections must be diagnosable. The SDK's class name is the
# structural signal; its message is untrusted text that supplies at most a
# bounded parameter name.
# ---------------------------------------------------------------------------

def sdk_error(message, status_code=400, **attributes):
    """Stand-in for litellm.exceptions.UnsupportedParamsError (name is the contract)."""
    cls = type("UnsupportedParamsError", (Exception,), {})
    exc = cls(message)
    exc.status_code = status_code
    for key, value in attributes.items():
        setattr(exc, key, value)
    return exc


TEMPERATURE_MESSAGE = (
    "litellm.UnsupportedParamsError: gpt-6.1-sol doesn't support temperature=0 while "
    "reasoning is active. Only temperature=1 is supported unless reasoning.effort resolves "
    "to 'none', either set explicitly on the request or declared as the model's "
    "default_reasoning_effort. To drop unsupported params set `litellm.drop_params = True`"
)


def test_temperature_rejection_names_parameter_and_supported_value():
    payload = error_payload(sdk_error(TEMPERATURE_MESSAGE))
    error = payload["error"]
    assert error["code"] == "unsupported_parameter"
    assert error["type"] == "invalid_request_error"
    assert error["param"] == "temperature"
    assert "temperature" in error["message"]
    assert "temperature=1" in error["message"]
    # The SDK's own wording never reaches the client.
    assert "litellm" not in error["message"]
    assert "drop_params" not in error["message"]
    assert "gpt-6.1-sol" not in error["message"]
    assert error_status(sdk_error(TEMPERATURE_MESSAGE)) == 400


def test_bare_parameter_name_is_mapped():
    error = error_payload(sdk_error("temperature"))["error"]
    assert error["param"] == "temperature"
    assert error["code"] == "unsupported_parameter"
    assert "temperature=1" in error["message"]


def test_each_sdk_message_shape_yields_the_rejected_parameter():
    cases = {
        "litellm.UnsupportedParamsError: Setting `presence_penalty` is not supported by "
        "openai, gpt-6.1-sol. To drop it from the call, set `litellm.drop_params = True`.": "presence_penalty",
        "litellm.UnsupportedParamsError: gpt-6.1-sol only supports top_p when reasoning.effort "
        "resolves to 'none'. To drop unsupported params set `litellm.drop_params = True`": "top_p",
        "reasoning_effort=max is not supported for this model.": "reasoning_effort",
    }
    for message, expected in cases.items():
        payload = error_payload(sdk_error(message))["error"]
        assert payload["param"] == expected, message
        assert payload["code"] == "unsupported_parameter"


def test_list_shaped_message_uses_the_requested_parameter_as_context():
    message = ("litellm.UnsupportedParamsError: gpt-6.1-sol only supports logprobs, top_p, "
               "top_logprobs when reasoning_effort resolves to 'none'.")
    # Without the request there is no honest single answer.
    assert error_payload(sdk_error(message))["error"]["param"] is None
    assert error_payload(sdk_error(message), request_keys={"top_p"})["error"]["param"] == "top_p"
    assert error_payload(sdk_error(message), request_keys={"top_logprobs"})["error"]["param"] == "top_logprobs"


def test_rejection_text_is_bounded_and_credential_safe():
    hostile = ("litellm.UnsupportedParamsError: Setting `temperature` is not supported by "
               "openai. api_key=sk-live-SECRET http://copilot.invalid/v1\nTraceback: secret")
    message = error_payload(sdk_error(hostile))["error"]["message"]
    assert "sk-live-SECRET" not in message
    assert "copilot.invalid" not in message
    assert "\n" not in message
    # Unknown parameter names are never echoed.
    unknown = error_payload(sdk_error("Setting `x-custom-header-value` is not supported"))["error"]
    assert unknown["param"] is None
    assert "x-custom-header-value" not in unknown["message"]


def test_unrelated_exception_keeps_the_existing_error_shape():
    payload = error_payload(RuntimeError("temperature"))["error"]
    assert payload["code"] != "unsupported_parameter"
    assert payload["param"] is None


def test_unsupported_parameter_status_is_400_even_when_the_sdk_reports_500():
    assert error_status(sdk_error(TEMPERATURE_MESSAGE, status_code=500)) == 400
