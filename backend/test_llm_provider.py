"""
Tests for the LangChain provider layer and microservice generation.

The real LangChain clients run against a local HTTP server that answers in each
provider's wire format, so no API keys or network access are needed.
"""

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import llm_provider
import pipeline_runner
from generate_services import GeneratedService, generate_service_files
from llm_provider import LLMOutputError, TruncatedOutputError, call_llm

PROVIDERS = ["anthropic", "groq", "ollama"]

SERVICE = {
    "main_py": "from fastapi import FastAPI\napp = FastAPI()",
    "logic_py": "def add(a, b):\n    return a + b",
    "requirements_txt": "fastapi\nuvicorn",
    "dockerfile": "FROM python:3.12-slim",
}
FILES = {
    "main.py": SERVICE["main_py"],
    "logic.py": SERVICE["logic_py"],
    "requirements.txt": SERVICE["requirements_txt"],
    "Dockerfile": SERVICE["dockerfile"],
}
SERVICE_AS_TEXT = "\n".join(f"### {name}\n```\n{body}\n```" for name, body in FILES.items())


# ─── Fake provider server ─────────────────────────────────

class FakeServer:
    """Answers queued (status, body) replies in order and records each request."""

    def __init__(self):
        self.replies = []
        self.requests = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers["Content-Length"])
                fake.requests.append((self.path, json.loads(self.rfile.read(length))))
                status, body = fake.replies.pop(0)
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, args=(0.01,), daemon=True).start()

    def close(self):
        self.http.shutdown()
        self.http.server_close()


@pytest.fixture
def server():
    fake = FakeServer()
    yield fake
    fake.close()


@pytest.fixture
def use(server, monkeypatch):
    """Point every provider at the fake server and select one of them."""
    settings = llm_provider.settings
    monkeypatch.setattr(settings, "anthropic_api_key", "test-key")
    monkeypatch.setattr(settings, "groq_api_key", "test-key")
    monkeypatch.setattr(settings, "groq_base_url", f"{server.url}/openai/v1")
    monkeypatch.setattr(settings, "groq_model", "groq-model")
    monkeypatch.setattr(settings, "groq_max_tokens", 4096)
    monkeypatch.setattr(settings, "ollama_base_url", server.url)
    monkeypatch.setattr(settings, "ollama_model", "ollama-model")
    monkeypatch.setenv("ANTHROPIC_API_URL", server.url)
    return lambda provider: monkeypatch.setattr(settings, "llm_provider", provider)


def text_reply(provider, text, truncated=False):
    if provider == "anthropic":
        return 200, _anthropic([{"type": "text", "text": text}],
                               "max_tokens" if truncated else "end_turn")
    if provider == "groq":
        return 200, _groq({"content": text}, "length" if truncated else "stop")
    return 200, _ollama(text, "length" if truncated else "stop")


def structured_reply(provider, fields, truncated=False):
    if provider == "anthropic":
        return text_reply(provider, json.dumps(fields), truncated)
    if provider == "groq":
        call = {"id": "t1", "type": "function",
                "function": {"name": "GeneratedService", "arguments": json.dumps(fields)}}
        return 200, _groq({"content": None, "tool_calls": [call]},
                          "length" if truncated else "tool_calls")
    return 200, _ollama(json.dumps(fields), "length" if truncated else "stop")


def _anthropic(content, stop_reason):
    return {"id": "m1", "type": "message", "role": "assistant", "model": "claude",
            "content": content, "stop_reason": stop_reason, "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1}}


def _groq(message, finish_reason):
    return {"id": "c1", "object": "chat.completion", "created": 0, "model": "groq-model",
            "choices": [{"index": 0, "finish_reason": finish_reason,
                         "message": {"role": "assistant", **message}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}


def _ollama(content, done_reason):
    return {"model": "ollama-model", "created_at": "2026-01-01T00:00:00Z",
            "message": {"role": "assistant", "content": content},
            "done": True, "done_reason": done_reason}


# ─── Text calls ───────────────────────────────────────────

class TestCallLLM:

    @pytest.mark.parametrize("provider, path, model, limit", [
        ("anthropic", "/v1/messages", "claude-haiku-4-5", 1024 + llm_provider.CLAUDE_THINKING_TOKENS),
        ("groq", "/openai/v1/chat/completions", "groq-model", 1024),
        ("ollama", "/api/chat", "ollama-model", 1024),
    ])
    def test_sends_prompt_system_model_and_limit(self, use, server, provider, path, model, limit):
        use(provider)
        server.replies = [text_reply(provider, "hello")]

        assert call_llm("hi", "claude-haiku-4-5", system="be brief", max_tokens=1024) == "hello"

        sent_path, body = server.requests[0]
        assert sent_path == path
        assert body["model"] == model
        assert body.get("max_tokens") == limit or body["options"]["num_predict"] == limit
        assert body["messages"][-1] == {"role": "user", "content": "hi"}
        if provider == "anthropic":
            assert body["system"] == "be brief"
        else:
            assert body["messages"][0] == {"role": "system", "content": "be brief"}

    def test_groq_limit_is_capped_by_settings(self, use, server):
        use("groq")
        server.replies = [text_reply("groq", "hello")]
        call_llm("hi", max_tokens=99999)
        assert server.requests[0][1]["max_tokens"] == 4096

    @pytest.mark.parametrize("provider", PROVIDERS)
    def test_cut_off_chat_answer_is_still_returned(self, use, server, provider):
        use(provider)
        server.replies = [text_reply(provider, "half an ans", truncated=True)]
        assert call_llm("hi") == "half an ans"

    @pytest.mark.parametrize("provider", PROVIDERS)
    def test_empty_reply_is_an_error(self, use, server, provider):
        use(provider)
        server.replies = [text_reply(provider, "  ")]
        with pytest.raises(RuntimeError, match="empty generation response"):
            call_llm("hi")


class TestProviderErrors:

    def test_groq_rate_limit_is_reported_without_retrying(self, use, server):
        use("groq")
        server.replies = [(429, {"error": {"message": "slow down"}})]
        with pytest.raises(RuntimeError, match="free rate limit was reached"):
            generate_service_files("prompt")
        assert len(server.requests) == 1

    def test_groq_http_error_includes_the_provider_message(self, use, server):
        use("groq")
        server.replies = [(401, {"error": {"message": "Invalid API Key"}})]
        with pytest.raises(RuntimeError, match="Groq returned HTTP 401: Invalid API Key"):
            call_llm("hi")

    def test_groq_timeout(self, use):
        import groq
        import httpx
        use("groq")

        class TimesOut:
            def invoke(self, messages):
                raise groq.APITimeoutError(request=httpx.Request("POST", "http://groq"))

        with pytest.raises(RuntimeError, match="timed out after 180 seconds"):
            llm_provider._invoke(TimesOut(), [])

    @pytest.mark.parametrize("provider, setting", [
        ("groq", "groq_base_url"), ("ollama", "ollama_base_url"),
    ])
    def test_unreachable_provider(self, use, server, monkeypatch, provider, setting):
        use(provider)
        monkeypatch.setattr(llm_provider.settings, setting, "http://127.0.0.1:1")
        with pytest.raises(RuntimeError, match=f"Cannot communicate with {provider.capitalize()}"):
            call_llm("hi")


# ─── Generating a service ─────────────────────────────────

class TestGenerateServiceFiles:

    @pytest.mark.parametrize("provider", PROVIDERS)
    def test_structured_reply_becomes_files(self, use, server, provider):
        use(provider)
        server.replies = [structured_reply(provider, SERVICE)]
        assert generate_service_files("prompt") == FILES
        assert len(server.requests) == 1
        assert "requirements_txt" in json.dumps(server.requests[0][1])  # the schema was sent

    @pytest.mark.parametrize("provider", PROVIDERS)
    def test_cut_off_reply_is_an_error(self, use, server, provider):
        use(provider)
        partial = {"main_py": SERVICE["main_py"]}
        server.replies = [structured_reply(provider, partial, truncated=True)]
        with pytest.raises(TruncatedOutputError, match="output limit"):
            generate_service_files("prompt")
        assert len(server.requests) == 1

    @pytest.mark.parametrize("provider", PROVIDERS)
    def test_missing_file_falls_back_to_text(self, use, server, provider):
        use(provider)
        incomplete = {k: v for k, v in SERVICE.items() if k != "dockerfile"}
        server.replies = [structured_reply(provider, incomplete),
                          text_reply(provider, SERVICE_AS_TEXT)]
        assert generate_service_files("prompt") == FILES
        retry = server.requests[1][1]
        assert "### Dockerfile" in retry["messages"][-1]["content"]
        assert "requirements_txt" not in json.dumps(retry)

    def test_groq_rejected_tool_call_falls_back_to_text(self, use, server):
        use("groq")
        rejected = {"error": {"message": "Failed to call a function", "code": "tool_use_failed"}}
        server.replies = [(400, rejected), text_reply("groq", SERVICE_AS_TEXT)]
        assert generate_service_files("prompt") == FILES

    def test_incomplete_text_reply_names_the_missing_files(self, use, server):
        use("groq")
        server.replies = [structured_reply("groq", {}),
                          text_reply("groq", "### main.py\nx = 1\n### logic.py\ny = 2")]
        with pytest.raises(LLMOutputError, match="missing requirements.txt, Dockerfile"):
            generate_service_files("prompt")

    def test_cut_off_text_reply_is_an_error(self, use, server):
        use("groq")
        server.replies = [structured_reply("groq", {}),
                          text_reply("groq", SERVICE_AS_TEXT, truncated=True)]
        with pytest.raises(TruncatedOutputError, match="GROQ_MAX_TOKENS"):
            generate_service_files("prompt")


class TestGeneratedService:

    def test_strips_markdown_fence_around_a_file(self):
        service = GeneratedService(**{**SERVICE, "logic_py": "```python\nx = 1\n```"})
        assert service.files()["logic.py"] == "x = 1"

    def test_keeps_fences_inside_a_file(self):
        body = '"""\n```\nexample\n```\n"""'
        assert GeneratedService(**{**SERVICE, "logic_py": body}).files()["logic.py"] == body

    @pytest.mark.parametrize("blank", ["", "  \n", "```\n```"])
    def test_rejects_blank_file(self, blank):
        with pytest.raises(ValueError, match="file is empty"):
            GeneratedService(**{**SERVICE, "dockerfile": blank})


# ─── Pipeline step 4 ──────────────────────────────────────

class TestPipelineGeneration:

    def test_cut_off_cluster_is_not_checkpointed_and_batch_continues(
            self, use, server, tmp_path, monkeypatch):
        use("groq")
        monkeypatch.setattr(pipeline_runner, "SERVICES_DIR", tmp_path / "services")
        (tmp_path / "billing.py").write_text("def add(a, b):\n    return a + b\n")
        cluster = {"suggested_service": "billing", "size": 1, "community_id": 0,
                   "members": [{"function": "billing.add", "module": "billing"}]}
        clusters = {"cluster_0": cluster, "cluster_1": cluster}

        server.replies = [structured_reply("groq", {"main_py": "x"}, truncated=True),
                          structured_reply("groq", SERVICE)]
        first = pipeline_runner.step4_generate(str(tmp_path), clusters)

        assert [r["status"] for r in first] == ["error", "generated"]
        assert "output limit" in first[0]["error"]
        assert not (tmp_path / "services" / "cluster_0_billing").exists()

        # The failed cluster is tried again; the finished one is not.
        server.replies = [structured_reply("groq", SERVICE)]
        second = pipeline_runner.step4_generate(str(tmp_path), clusters)

        assert [r["status"] for r in second] == ["generated", "skipped"]
        saved = tmp_path / "services" / "cluster_0_billing"
        assert {f.name: f.read_text() for f in saved.iterdir()
                if f.name != "_checkpoint.json"} == FILES
