"""Provider-neutral LLM calls for hosted and local MACE deployments, via LangChain."""

from threading import BoundedSemaphore
from typing import TypeVar

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.runnables import Runnable
from pydantic import BaseModel

try:
    from config import settings
except ImportError:  # package imports
    from backend.config import settings


MODEL = "claude-sonnet-5-6"
FAST_MODEL = "claude-haiku-4-5"
SMALL_CLUSTER_THRESHOLD = 6
MAX_TOKENS = 8192
# Claude Sonnet always thinks before it answers, and thinking counts toward the
# output limit. Without extra room, long replies are cut off.
CLAUDE_THINKING_TOKENS = 8000

_ollama_slots = BoundedSemaphore(settings.ollama_generation_workers)
_groq_slots = BoundedSemaphore(settings.groq_generation_workers)

SchemaT = TypeVar("SchemaT", bound=BaseModel)


class LLMOutputError(RuntimeError):
    """The provider answered, but not with output we can use."""


class TruncatedOutputError(LLMOutputError):
    """The reply stopped at the output-token limit."""


def validate_generation_config() -> None:
    provider = settings.llm_provider
    if provider not in {"anthropic", "ollama", "groq"}:
        raise RuntimeError("LLM_PROVIDER must be 'anthropic', 'ollama', or 'groq'.")
    if provider == "anthropic" and not settings.anthropic_api_key:
        raise RuntimeError("ANTHROPIC_API_KEY is not configured.")
    if provider == "groq" and not settings.groq_api_key:
        raise RuntimeError("GROQ_API_KEY is not configured.")


def generation_is_configured() -> bool:
    try:
        validate_generation_config()
    except RuntimeError:
        return False
    return True


def generation_worker_count(requested: int | None, cluster_count: int) -> int:
    workers = requested if requested is not None else settings.generation_workers
    cap = settings.generation_max_workers
    if settings.llm_provider == "ollama":
        cap = min(cap, settings.ollama_generation_workers)
    elif settings.llm_provider == "groq":
        cap = min(cap, settings.groq_generation_workers)
    return max(1, min(workers, cap, cluster_count or 1))


def model_for_cluster_size(size: int) -> str:
    if settings.llm_provider == "ollama":
        return settings.ollama_model
    if settings.llm_provider == "groq":
        return settings.groq_model
    return FAST_MODEL if size <= SMALL_CLUSTER_THRESHOLD else MODEL


def call_llm(prompt: str, model: str = MODEL, *, system: str | None = None,
             max_tokens: int | None = None, require_complete: bool = False) -> str:
    """Return the model's text reply.

    A reply cut off at the token limit is returned as-is, which suits chat.
    Pass ``require_complete`` to raise TruncatedOutputError instead.
    """
    validate_generation_config()
    limit = _output_limit(max_tokens)
    reply = _invoke(_chat_model(model, limit), _messages(prompt, system))
    if require_complete:
        _check_complete(reply, limit)
    if not reply.text.strip():
        raise LLMOutputError(
            f"{settings.llm_provider.capitalize()} returned an empty generation response."
        )
    return str(reply.text)


def call_llm_structured(prompt: str, schema: type[SchemaT], model: str = MODEL, *,
                        system: str | None = None, max_tokens: int | None = None) -> SchemaT:
    """Return the model's reply as a validated ``schema`` instance."""
    validate_generation_config()
    limit = _output_limit(max_tokens)
    # Claude and Ollama enforce a schema natively. On Groq that depends on the
    # model, while tool calling is widely supported.
    method = "function_calling" if settings.llm_provider == "groq" else "json_schema"
    structured = _chat_model(model, limit).with_structured_output(
        schema, method=method, include_raw=True
    )
    result = _invoke(structured, _messages(prompt, system))
    _check_complete(result["raw"], limit)
    if result["parsed"] is None:
        reason = result["parsing_error"] or "no structured output in the reply"
        raise LLMOutputError(f"Reply does not match {schema.__name__}: {str(reason)[:300]}")
    return result["parsed"]


def _output_limit(max_tokens: int | None) -> int:
    if settings.llm_provider == "groq":
        return min(max_tokens or settings.groq_max_tokens, settings.groq_max_tokens)
    limit = max_tokens or MAX_TOKENS
    if settings.llm_provider == "anthropic":
        limit += CLAUDE_THINKING_TOKENS
    return limit


def _chat_model(model: str, limit: int) -> BaseChatModel:
    # Provider packages are imported on use, so a deployment only loads its own.
    if settings.llm_provider == "ollama":
        from langchain_ollama import ChatOllama

        return ChatOllama(
            model=settings.ollama_model,
            base_url=settings.ollama_base_url,
            num_predict=limit,
            client_kwargs={"timeout": 600.0},
        )
    if settings.llm_provider == "groq":
        from langchain_groq import ChatGroq

        return ChatGroq(
            model=settings.groq_model,
            api_key=settings.groq_api_key,
            # The Groq client appends /openai/v1 to the base URL itself.
            base_url=settings.groq_base_url.removesuffix("/openai/v1"),
            max_tokens=limit,
            temperature=0.1,
            timeout=180.0,
            # Report rate limits right away instead of sleeping inside the request.
            max_retries=0,
        )

    from langchain_anthropic import ChatAnthropic

    return ChatAnthropic(model=model, api_key=settings.anthropic_api_key, max_tokens=limit)


def _messages(prompt: str, system: str | None) -> list[dict[str, str]]:
    messages = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": prompt})
    return messages


def _invoke(runnable: Runnable, messages: list[dict[str, str]]):
    if settings.llm_provider == "ollama":
        return _invoke_ollama(runnable, messages)
    if settings.llm_provider == "groq":
        return _invoke_groq(runnable, messages)
    return runnable.invoke(messages)


def _invoke_ollama(runnable: Runnable, messages: list[dict[str, str]]):
    import httpx
    import ollama

    try:
        with _ollama_slots:
            return runnable.invoke(messages)
    except (httpx.HTTPError, ConnectionError, ollama.ResponseError) as exc:
        raise RuntimeError(
            f"Cannot communicate with Ollama at {settings.ollama_base_url}: {exc}"
        ) from exc


def _invoke_groq(runnable: Runnable, messages: list[dict[str, str]]):
    import groq

    try:
        with _groq_slots:
            return runnable.invoke(messages)
    except groq.RateLimitError as exc:
        raise RuntimeError(
            "Groq's free rate limit was reached. Wait for it to reset, then retry."
        ) from exc
    except groq.BadRequestError as exc:
        # Groq answers 400 when the model writes a malformed or cut-off tool
        # call, and when GROQ_MODEL has no tool support, so callers may retry
        # these as plain text.
        raise LLMOutputError(f"Groq returned HTTP 400: {_groq_detail(exc)}") from exc
    except groq.APIStatusError as exc:
        raise RuntimeError(
            f"Groq returned HTTP {exc.status_code}: {_groq_detail(exc)}"
        ) from exc
    except groq.APITimeoutError as exc:
        raise RuntimeError("Groq generation timed out after 180 seconds.") from exc
    except groq.APIConnectionError as exc:
        raise RuntimeError(
            f"Cannot communicate with Groq at {settings.groq_base_url}: {exc}"
        ) from exc


def _groq_detail(exc) -> str:
    try:
        detail = exc.body["error"]["message"]
    except (KeyError, TypeError):
        detail = exc.response.text
    return str(detail)[:1000]


def _check_complete(reply: AIMessage, limit: int) -> None:
    metadata = reply.response_metadata
    reason = (
        metadata.get("stop_reason")       # Anthropic
        or metadata.get("finish_reason")  # Groq
        or metadata.get("done_reason")    # Ollama
    )
    if reason in {"max_tokens", "length"}:
        hint = " Raise GROQ_MAX_TOKENS to allow more." if settings.llm_provider == "groq" else ""
        raise TruncatedOutputError(
            f"The model hit its {limit}-token output limit before finishing.{hint}"
        )
