"""A stream must say how it ended, and how many keepalives it emitted (#221).

Three hypotheses about a 300 s client silence were wrong because no artefact recorded
either fact: the request was queued, the writer was alive, and there was no deadline. These
fields make the next occurrence decidable from the log instead of by argument.
"""

from __future__ import annotations

import asyncio
import logging

import httpx
import pytest

from app.gateway import streaming


class _FakeResponse:
    """Only what the iterator touches: a source of SSE lines and a request object."""

    def __init__(self, lines, delay_s: float = 0.0) -> None:
        self._lines = lines
        self._delay_s = delay_s
        self.request = httpx.Request("POST", "http://upstream/v1/chat/completions")

    async def aiter_lines(self):
        for line in self._lines:
            if self._delay_s:
                await asyncio.sleep(self._delay_s)
            yield line


def _watchdog(base_timeout_s: float = 60.0) -> streaming.StreamProgressWatchdog:
    return streaming.StreamProgressWatchdog(base_timeout_s=base_timeout_s)


def _summary(caplog) -> str:
    for record in caplog.records:
        if "stream closed" in record.getMessage():
            return record.getMessage()
    return ""


class TestEndReasonAndKeepalives:
    @pytest.mark.anyio
    async def test_a_completed_stream_reports_upstream_done(self, caplog):
        caplog.set_level(logging.INFO, logger="Guardian")
        response = _FakeResponse(["data: one", "", "data: two", ""])

        async for _ in streaming.iter_sse_lines_with_watchdog(
            response, _watchdog(), request_id="req-1"
        ):
            pass

        summary = _summary(caplog)
        assert "end_reason=upstream_done" in summary
        assert "keepalives_emitted=0" in summary
        assert "lines=4" in summary

    @pytest.mark.anyio
    async def test_a_silent_upstream_counts_its_keepalives(self, caplog):
        """The field that separates "writer alive, upstream quiet" from "writer dead"."""
        caplog.set_level(logging.INFO, logger="Guardian")
        # One line, then a long gap: the iterator must emit keepalives while it waits.
        response = _FakeResponse(["data: only"], delay_s=0.0)

        async def _slow_then_eof():
            yield "data: only"
            await asyncio.sleep(0.35)
            yield ""

        # Swap the source for a slow one without changing the code under test.
        response.aiter_lines = _slow_then_eof  # type: ignore[method-assign]

        async for _ in streaming.iter_sse_lines_with_watchdog(
            response, _watchdog(), request_id="req-2", heartbeat_interval_s=0.1
        ):
            pass

        summary = _summary(caplog)
        assert "end_reason=upstream_done" in summary
        assert "keepalives_emitted=" in summary
        emitted = int(summary.split("keepalives_emitted=")[1].split()[0])
        assert emitted >= 2, f"expected keepalives during the gap, got {summary!r}"

    @pytest.mark.anyio
    async def test_a_forged_newline_in_a_client_value_cannot_make_a_second_record(
        self, caplog
    ):
        """CodeQL found this on the first push: the four context values are client data.

        A model name carrying a newline would otherwise let a caller write their own log
        line, which is the injection `log_safety` exists to stop.
        """
        caplog.set_level(logging.INFO, logger="Guardian")
        response = _FakeResponse(["data: one"])

        async for _ in streaming.iter_sse_lines_with_watchdog(
            response,
            _watchdog(),
            request_id="req-4",
            model_name="evil\nINFO:Guardian:forged record",
        ):
            pass

        guarded = [r for r in caplog.records if "stream closed" in r.getMessage()]
        assert len(guarded) == 1, "one stream must produce exactly one summary record"
        summary = guarded[0].getMessage()
        assert "\n" not in summary
        assert "forged record" not in summary or summary.count("\n") == 0

    @pytest.mark.anyio
    async def test_a_keepalive_delivered_just_before_a_close_is_still_counted(self, caplog):
        """The review's finding: GeneratorExit lands at the yield it followed.

        A counter incremented after the yield never runs when the consumer closes on the
        value it just received, so the summary undercounted exactly the case it exists to
        measure — and reported zero for a keepalive the client demonstrably got.
        """
        caplog.set_level(logging.INFO, logger="Guardian")

        async def _silent_upstream():
            await asyncio.sleep(5.0)
            yield "data: never"

        response = _FakeResponse([])
        response.aiter_lines = _silent_upstream  # type: ignore[method-assign]

        agen = streaming.iter_sse_lines_with_watchdog(
            response, _watchdog(), request_id="req-5", heartbeat_interval_s=0.05
        )
        first = await agen.__anext__()
        assert first.startswith(": guardian-keepalive"), first
        await agen.aclose()

        summary = _summary(caplog)
        emitted = int(summary.split("keepalives_emitted=")[1].split()[0])
        assert emitted >= 1, f"a delivered keepalive must be counted: {summary!r}"
        assert "end_reason=client_disconnect" in summary

    @pytest.mark.anyio
    async def test_an_upstream_transport_timeout_is_not_called_a_stall(self, caplog):
        """The review's finding: the upstream's own ReadTimeout is not our watchdog firing."""
        caplog.set_level(logging.INFO, logger="Guardian")

        async def _raises():
            raise httpx.ReadTimeout("upstream gave up", request=None)
            yield  # pragma: no cover - unreachable, keeps this a generator

        response = _FakeResponse([])
        response.aiter_lines = _raises  # type: ignore[method-assign]

        with pytest.raises(httpx.ReadTimeout):
            async for _ in streaming.iter_sse_lines_with_watchdog(
                response, _watchdog(), request_id="req-6"
            ):
                pass

        summary = _summary(caplog)
        assert "end_reason=exception" in summary, summary

    @pytest.mark.anyio
    async def test_the_watchdog_firing_is_still_called_stalled(self, caplog):
        """The other half: our own stall must keep its name."""
        caplog.set_level(logging.INFO, logger="Guardian")

        async def _silent():
            await asyncio.sleep(5.0)
            yield "data: never"

        response = _FakeResponse([])
        response.aiter_lines = _silent  # type: ignore[method-assign]

        with pytest.raises(httpx.ReadTimeout):
            async for _ in streaming.iter_sse_lines_with_watchdog(
                response, _watchdog(base_timeout_s=0.05), request_id="req-7"
            ):
                pass

        summary = _summary(caplog)
        assert "end_reason=stalled" in summary, summary

    @pytest.mark.anyio
    async def test_a_client_that_stops_pulling_reports_client_disconnect(self, caplog):
        """The 05:40:26 case: the consumer abandons the stream before the upstream ends."""
        caplog.set_level(logging.INFO, logger="Guardian")
        response = _FakeResponse([f"data: {i}" for i in range(50)])

        agen = streaming.iter_sse_lines_with_watchdog(
            response, _watchdog(), request_id="req-3", heartbeat_interval_s=5.0
        )
        async for _ in agen:
            break
        await agen.aclose()

        summary = _summary(caplog)
        assert "end_reason=client_disconnect" in summary, summary
        assert "request_id=req-3" in summary
