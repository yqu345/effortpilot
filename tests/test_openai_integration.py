"""Optional smoke tests of the real SDK's serialized requests, entirely offline."""

import json
import unittest

from effortpilot.sdk import instrument

try:
    import openai

    if hasattr(openai, "DefaultHttpx2Client"):
        import httpx2 as httpx
    else:
        import httpx
except ModuleNotFoundError:
    openai = None

OPTIONS = {"api_key": "dummy", "base_url": "https://example.invalid/v1", "max_retries": 0}
RESPONSE = {"model": "demo-model", "input": "写一个去重函数", "reasoning": {"summary": "auto"}}
CHAT = {"model": "demo-model", "messages": [{"role": "user", "content": "翻译成英文：早安"}]}


@unittest.skipUnless(openai, "optional OpenAI SDK or dependencies are not installed")
class OpenAIIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.requests = []
        self.transport = httpx.MockTransport(self.respond)

    def respond(self, request):
        self.requests.append((request.url.path, json.loads(request.content)))
        if request.url.path == "/v1/responses":
            return httpx.Response(200, json={"id": "resp_mock", "object": "response", "output": []})
        return httpx.Response(200, json={"id": "chat_mock", "object": "chat.completion", "choices": []})

    def check_requests(self):
        self.assertEqual(self.requests, [
            ("/v1/responses", {**RESPONSE, "reasoning": {"summary": "auto", "effort": "medium"}}),
            ("/v1/chat/completions", {**CHAT, "reasoning_effort": "low"}),
        ])

    def test_openai(self):
        http = httpx.Client(transport=self.transport, trust_env=False)
        with openai.OpenAI(**OPTIONS, http_client=http) as client:
            instrument(client)
            self.assertEqual(client.responses.create(**RESPONSE).id, "resp_mock")
            self.assertEqual(client.chat.completions.create(**CHAT).id, "chat_mock")
        self.check_requests()

    async def test_openai_async(self):
        http = httpx.AsyncClient(transport=self.transport, trust_env=False)
        async with openai.AsyncOpenAI(**OPTIONS, http_client=http) as client:
            instrument(client)
            self.assertEqual((await client.responses.create(**RESPONSE)).id, "resp_mock")
            self.assertEqual((await client.chat.completions.create(**CHAT)).id, "chat_mock")
        self.check_requests()
