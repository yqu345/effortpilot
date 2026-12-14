import json
import unittest
from unittest.mock import patch

from effortpilot.meter import Observation, StreamMeter


def observe(body):
    meter = StreamMeter("application/json; charset=UTF-8")
    data = json.dumps(body).encode()
    meter.feed(data[:7])
    meter.feed(data[7:])
    return meter.finish()


def event(body):
    return b"data: " + json.dumps(body, ensure_ascii=False).encode() + b"\r\n\r\n"


class MeterTests(unittest.TestCase):
    def test_responses_json_reads_only_metadata(self):
        result = observe({
            "object": "response", "model": "vendor/model-v1", "status": "completed",
            "reasoning": {"effort": "max"}, "service_tier": "priority",
            "usage": {"input_tokens": 200, "output_tokens": 27,
                      "input_tokens_details": {"cached_tokens": 110, "cache_write_tokens": 30}},
            "output": [{"text": "unrelated text", "usage": {"input_tokens": 999}}],
        })
        self.assertEqual(result, Observation(model="vendor/model-v1", effort="max", completed=True,
                                             input_tokens=200, output_tokens=27, cached_tokens=110,
                                             cache_write_tokens=30, service_tier="priority"))

    def test_chat_json_counts_and_explicit_zero(self):
        result = observe({
            "object": "chat.completion", "model": "demo-model", "reasoning_effort": "medium",
            "usage": {"prompt_tokens": 32, "completion_tokens": 5,
                      "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 8}},
        })
        self.assertEqual(result, Observation(model="demo-model", effort="medium", completed=True,
                                             input_tokens=32, output_tokens=5, cached_tokens=0,
                                             cache_write_tokens=8))

    def test_stream_across_any_boundary_and_released_buffers(self):
        payload = (
            b"\xef\xbb\xbf: ping\r\n\r\n"
            + event({"type": "response.created", "response": {"model": "模型-A", "service_tier": "default"}})
            + event({"type": "response.output_text.delta", "delta": "私人内容", "model": "wrong"})
            + b"event: response.completed\r\ndata: {\"response\":{\r\n"
              b"data: \"reasoning\":{\"effort\":\"high\"}, \"usage\":{\"output_tokens\":15}}}\r\n\r\n"
        )
        expected = Observation(model="模型-A", effort="high", service_tier="default",
                               output_tokens=15, completed=True)
        for size in (1, 2, 3, 5, 11, 17, 71, len(payload)):
            meter = StreamMeter("Text/Event-Stream; charset=utf-8")
            for index in range(0, len(payload), size):
                meter.feed(payload[index:index + size])
            self.assertEqual(meter.finish(), expected, size)
            self.assertFalse(meter._buffer)
            self.assertEqual(meter.finish(), expected)

    def test_chat_final_usage_and_done(self):
        meter = StreamMeter("text/event-stream")
        meter.feed(event({"object": "chat.completion.chunk", "model": "m",
                          "choices": [{"delta": {"content": "text"}, "finish_reason": None}]}))
        meter.feed(event({"choices": [], "usage": {"prompt_tokens": 103, "completion_tokens": 19,
                                                   "prompt_tokens_details": {"cached_tokens": 97}}}))
        meter.feed(b"data: [DONE]")
        self.assertEqual(meter.finish(), Observation(model="m", input_tokens=103, output_tokens=19,
                                                     cached_tokens=97, completed=True))

    def test_incomplete_or_truncated_stream_does_not_imply_success(self):
        for payload in (
            event({"type": "response.incomplete", "response": {"status": "incomplete"}}),
            event({"object": "chat.completion.chunk", "choices": [{"finish_reason": None}]}),
            event({"type": "response.created", "response": {}}) + b"data: [DONE]\n\n",
            b"data: {truncated",
        ):
            meter = StreamMeter("text/event-stream")
            meter.feed(payload)
            self.assertEqual(meter.finish(), Observation())

    def test_malformed_values_are_not_inferred(self):
        result = observe({"model": [], "service_tier": "wrong tier", "reasoning": {"effort": {}},
                          "usage": {"input_tokens": True, "output_tokens": -1, "total_tokens": 1000,
                                    "input_tokens_details": {"cached_tokens": "9"},
                                    "output_tokens_details": {"reasoning_tokens": 900}}})
        self.assertEqual(result, Observation())

    def test_oversize_json_ignored_and_sse_recovers_after_large_event(self):
        with patch("effortpilot.meter._LIMIT", 128):
            body = {"model": "ignore", "message": "x" * 150000}
            self.assertEqual(observe(body), Observation())
            meter = StreamMeter("text/event-stream")
            meter.feed(event(body) + b"data: not-json\n\n" + event({"type": "response.completed",
                                                                  "response": {"model": "m"}}))
            self.assertEqual(meter.finish(), Observation(model="m", completed=True))


class RejectionTests(unittest.TestCase):
    error = {"type": "invalid_request_error", "code": "unsupported_value", "param": "reasoning.effort",
             "message": "Unsupported value: 'ultra'. Supported values are: 'low', 'medium', and 'high'."}

    def test_only_explicit_allowed_values(self):
        self.assertEqual(observe({"error": self.error}),
                         Observation(rejected_effort=True, allowed_levels=("low", "medium", "high")))
        error = {**self.error, "message": "Unsupported value: 'high'. Try reducing effort."}
        self.assertEqual(observe({"error": error}), Observation(rejected_effort=True))
        error.update(param="reasoning_effort", allowed_values=["low", "low", "high", [], "other"])
        self.assertEqual(observe({"error": error}),
                         Observation(rejected_effort=True, allowed_levels=("low", "high")))

    def test_response_failed_and_direct_sse_error(self):
        error = {"param": "input[3].reasoning.effort", "code": "invalid_value",
                 "details": {"supported_values": ["high"]}}
        for obj in ({"type": "response.failed", "response": {"error": error}},
                    {"type": "error", **error}, {"error": error}):
            meter = StreamMeter("text/event-stream")
            meter.feed(event(obj) + b"data: [DONE]\n\n")
            self.assertEqual(meter.finish(), Observation(rejected_effort=True, allowed_levels=("high",)))

    def test_generic_errors_auth_and_message_only_never_reject_effort(self):
        for difference in ({"param": "reasoning"}, {"param": "temperature"}, {"param": None},
                           {"code": "invalid_api_key"}, {"code": "rate_limit_exceeded"},
                           {"type": "authentication_error"}, {"code": None}):
            self.assertEqual(observe({"error": {**self.error, **difference}}), Observation())
        self.assertEqual(observe({"error": {"message": "reasoning.effort unsupported: allowed values: low"}}),
                         Observation())
