"""Unit tests for SSE stream probing, multimodal detection, and payload normalization."""

import io
import json
import unittest

from llm_fallback_proxy.probing import (
    completion_kind,
    prepare_payload,
    probe_stream,
    request_has_image,
    sse_line_kind,
)


def _sse_stream(lines):
    raw = b"".join(line if isinstance(line, bytes) else line.encode("utf-8") for line in lines)
    return io.BytesIO(raw)


class TestMultimodalDetection(unittest.TestCase):
    def test_plain_text_message_returns_false(self):
        body = {"messages": [{"role": "user", "content": "Write a parser in Python"}]}
        self.assertFalse(request_has_image(body))

    def test_detects_openai_image_url(self):
        body = {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Describe this"},
                        {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}},
                    ],
                }
            ]
        }
        self.assertTrue(request_has_image(body))

    def test_detects_input_image_and_anthropic_image_blocks(self):
        self.assertTrue(request_has_image({"input": [{"input_image": "https://example.com/x.jpg"}]}))
        self.assertTrue(request_has_image({"messages": [{"content": [{"image": {"base64": "..."}}]}]}))

    def test_detects_data_uri_image_string(self):
        body = {"messages": [{"role": "user", "content": "  data:image/png;base64,iVBORw0KGgo="}]}
        self.assertTrue(request_has_image(body))


class TestPayloadNormalization(unittest.TestCase):
    def test_rewrites_model_without_mutating_original(self):
        orig = {"model": "tier-free", "messages": [], "max_tokens": 32}
        out = prepare_payload(orig, {"model": "target-model"})
        self.assertEqual(out["model"], "target-model")
        self.assertEqual(orig["model"], "tier-free")

    def test_strip_reasoning_removes_reasoning_fields(self):
        orig = {"model": "t", "reasoning_effort": "high", "reasoning": {"effort": "high"}}
        out = prepare_payload(orig, {"model": "m", "strip_reasoning": True})
        self.assertNotIn("reasoning_effort", out)
        self.assertNotIn("reasoning", out)

    def test_min_max_tokens_clamps_both_token_fields_without_touching_bools(self):
        orig = {"model": "t", "max_tokens": 16, "max_completion_tokens": 500}
        out = prepare_payload(orig, {"model": "m", "min_max_tokens": 64})
        self.assertEqual(out["max_tokens"], 64)
        self.assertEqual(out["max_completion_tokens"], 500)

        orig_bool = {"model": "t", "max_tokens": True}
        out_bool = prepare_payload(orig_bool, {"model": "m", "min_max_tokens": 64})
        self.assertIs(out_bool["max_tokens"], True)

    def test_min_reasoning_effort_upgrades_none_and_minimal_only(self):
        for low_val in ("none", "minimal"):
            out = prepare_payload(
                {"model": "t", "reasoning_effort": low_val},
                {"model": "m", "min_reasoning_effort": "low"},
            )
            self.assertEqual(out["reasoning_effort"], "low")

        out_high = prepare_payload(
            {"model": "t", "reasoning_effort": "high"},
            {"model": "m", "min_reasoning_effort": "low"},
        )
        self.assertEqual(out_high["reasoning_effort"], "high")


class TestCompletionAndSSEProbing(unittest.TestCase):
    def test_completion_kind_variants(self):
        self.assertEqual(completion_kind({"choices": [{"message": {"content": "ok"}}]}), "ok")
        self.assertEqual(completion_kind({"choices": [{"message": {"tool_calls": [{"id": "1"}]}}]}), "ok")
        self.assertEqual(completion_kind({"choices": [{"message": {"reasoning_content": "thinking"}}]}), "ok")
        self.assertEqual(completion_kind({"error": None, "choices": [{"message": {"content": "ok"}}]}), "ok")
        self.assertEqual(completion_kind({"error": {"message": "rate limit"}}), "body_error")
        self.assertEqual(completion_kind({"choices": [{"message": {"content": ""}}]}), "empty_completion")
        self.assertEqual(completion_kind({"choices": []}), "empty_completion")

    def test_sse_line_kind_classification(self):
        self.assertEqual(sse_line_kind(b": keepalive\n"), "framing")
        self.assertEqual(sse_line_kind(b"data: [DONE]\n"), "done")
        self.assertEqual(sse_line_kind(b'data: {"error": {"message": "boom"}}\n'), "stream_error")
        self.assertEqual(
            sse_line_kind(b'data: {"error": null, "choices": [{"delta": {"content": "hi"}}]}\n'),
            "output",
        )
        self.assertEqual(
            sse_line_kind(b'data: {"choices": [{"delta": {"tool_calls": [{"index": 0}]}}]}\n'),
            "output",
        )
        self.assertEqual(
            sse_line_kind(b'data: {"choices": [{"delta": {"reasoning_content": "step 1"}}]}\n'),
            "reasoning",
        )
        self.assertEqual(sse_line_kind(b"data: {not-json}\n"), "other")

    def test_probe_stream_commits_on_first_content_chunk(self):
        resp = _sse_stream([
            ": comment\n",
            'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n',
            'data: {"choices":[{"delta":{"content":"Hello"}}]}\n\n',
            "data: [DONE]\n\n",
        ])
        buffered, status, terminal = probe_stream(resp)
        self.assertEqual(status, "ok")
        self.assertIsNone(terminal)
        self.assertTrue(any(b"Hello" in line for line in buffered))

    def test_probe_stream_rejects_empty_stream_and_stream_error(self):
        empty = _sse_stream([
            'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n',
            "data: [DONE]\n\n",
        ])
        _, status, _ = probe_stream(empty)
        self.assertEqual(status, "empty_stream")

        errored = _sse_stream([
            'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n',
            'data: {"error":{"message":"upstream overloaded"}}\n\n',
        ])
        _, status_err, _ = probe_stream(errored)
        self.assertEqual(status_err, "stream_error")

    def test_probe_stream_commits_long_and_short_reasoning_streams(self):
        chunk = 'data: {"choices":[{"delta":{"reasoning":"thought"}}]}\n\n'
        long_stream = _sse_stream([chunk] * 5 + ['data: {"choices":[{"delta":{"content":"ans"}}]}\n\n'])
        buffered, status, terminal = probe_stream(long_stream, reasoning_lines=4)
        self.assertEqual(status, "ok")
        self.assertIsNone(terminal)
        self.assertEqual(sum(1 for line in buffered if b'"reasoning"' in line), 4)
        self.assertFalse(any(b'"ans"' in line for line in buffered))

        short_stream = _sse_stream([chunk, chunk, "data: [DONE]\n\n"])
        _, short_status, short_terminal = probe_stream(short_stream, reasoning_lines=12)
        self.assertEqual(short_status, "ok")
        self.assertEqual(short_terminal, "ok")

    def test_probe_stream_ignores_null_error_field(self):
        payload = json.dumps({"error": None, "choices": [{"delta": {"content": "ok"}}]})
        resp = _sse_stream([f"data: {payload}\n\n", "data: [DONE]\n\n"])
        _, status, _ = probe_stream(resp)
        self.assertEqual(status, "ok")

    def test_probe_stream_rejects_truncated_reasoning_without_done_and_oversized_lines(self):
        truncated = _sse_stream([
            'data: {"choices":[{"delta":{"reasoning":"partial"}}]}\n\n',
        ])
        _, status, _ = probe_stream(truncated, reasoning_lines=12)
        self.assertEqual(status, "empty_stream")

        multiline = _sse_stream([
            'data: {"choices":[\n',
            'data: {"delta":{"content":"split-ok"}}]}\n',
            "\n",
        ])
        _, ml_status, _ = probe_stream(multiline)
        self.assertEqual(ml_status, "ok")

        huge = _sse_stream([b"data: " + b"x" * 200 + b"\n\n"])
        _, huge_status, _ = probe_stream(huge, max_line_bytes=64)
        self.assertEqual(huge_status, "read_error")

    def test_probe_stream_rejects_output_truncated_before_blank_line(self):
        # Upstream drops connection right after data: line without the SSE blank-line terminator.
        partial_event = _sse_stream(['data: {"choices":[{"delta":{"content":"cut"}}]}\n'])
        _, status, _ = probe_stream(partial_event)
        self.assertEqual(status, "empty_stream")

        # Whitespace-only line is NOT an SSE blank-line event delimiter.
        space_only_line = _sse_stream(['data: {"choices":[{"delta":{"content":"cut"}}]}\n', "   \n"])
        _, space_status, _ = probe_stream(space_only_line)
        self.assertEqual(space_status, "empty_stream")

    def test_sse_event_parser_bounds_unterminated_multiline_events(self):
        from llm_fallback_proxy.probing import SSEEventParser

        parser = SSEEventParser(max_event_bytes=32, max_event_lines=5)
        self.assertIsNone(parser.feed(b"data: " + b"a" * 20 + b"\n"))
        self.assertEqual(parser.feed(b"data: " + b"b" * 20 + b"\n"), "overflow")


if __name__ == "__main__":
    unittest.main()
