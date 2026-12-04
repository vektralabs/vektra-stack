"""Unit tests for LitellmProvider (ADR-0008)."""

from unittest.mock import AsyncMock, MagicMock, patch

from vektra_core.providers.litellm_provider import LitellmProvider
from vektra_shared.config import LLMConfig
from vektra_shared.types import CompletionResponse, Message


def _make_config(**kwargs) -> LLMConfig:
    defaults = {
        "VEKTRA_LLM_PROVIDER": "ollama/llama3",
        "VEKTRA_LLM_FALLBACK_TIMEOUT_MS": 5000,
    }
    defaults.update(kwargs)
    return LLMConfig.model_validate(defaults)


def _mock_usage():
    u = MagicMock()
    u.prompt_tokens = 10
    u.completion_tokens = 20
    u.total_tokens = 30
    return u


def _mock_completion_response(content: str = "Hello!") -> MagicMock:
    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].message.content = content
    resp.model = "ollama/llama3"
    resp.usage = _mock_usage()
    return resp


async def test_complete_returns_completion_response():
    config = _make_config()
    provider = LitellmProvider(config)
    messages = [Message(role="user", content="Hi")]

    mock_resp = _mock_completion_response("Hello from LLM!")

    with patch(
        "vektra_core.providers.litellm_provider.litellm.acompletion",
        new=AsyncMock(return_value=mock_resp),
    ):
        result = await provider.complete(messages, model="ollama/llama3")

    assert isinstance(result, CompletionResponse)
    assert result.content == "Hello from LLM!"
    assert result.model == "ollama/llama3"
    assert result.prompt_tokens == 10
    assert result.total_tokens == 30


async def test_stream_yields_chunks():
    config = _make_config()
    provider = LitellmProvider(config)
    messages = [Message(role="user", content="Tell me something")]

    # Build a fake async response that yields streaming chunks
    async def _fake_stream_response(*args, **kwargs):
        for text, finish in [("Hello", None), (" world", None), ("", "stop")]:
            chunk = MagicMock()
            chunk.choices = [MagicMock()]
            chunk.choices[0].delta = MagicMock()
            chunk.choices[0].delta.content = text
            chunk.choices[0].finish_reason = finish
            chunk.model = "ollama/llama3"
            yield chunk

    with patch(
        "vektra_core.providers.litellm_provider.litellm.acompletion",
        new=AsyncMock(return_value=_fake_stream_response()),
    ):
        stream = await provider.stream(messages, model="ollama/llama3")
        chunks = [c async for c in stream]

    assert len(chunks) == 3
    assert chunks[0].content == "Hello"
    assert chunks[0].done is False
    assert chunks[0].model == "ollama/llama3"
    assert chunks[1].content == " world"
    assert chunks[1].model == "ollama/llama3"
    assert chunks[2].done is True
    # the finish reason is carried through: "length" with no text is a spent max_tokens
    assert [c.finish_reason for c in chunks] == [None, None, "stop"]


async def test_stream_model_fallback_when_missing():
    """When streaming chunks lack .model, fall back to the passed model param."""
    config = _make_config()
    provider = LitellmProvider(config)
    messages = [Message(role="user", content="Hi")]

    async def _fake_stream_no_model(*args, **kwargs):
        for text, finish in [("hi", None), ("", "stop")]:
            chunk = MagicMock(spec=["choices"])  # no .model attribute
            chunk.choices = [MagicMock()]
            chunk.choices[0].delta = MagicMock()
            chunk.choices[0].delta.content = text
            chunk.choices[0].finish_reason = finish
            yield chunk

    with patch(
        "vektra_core.providers.litellm_provider.litellm.acompletion",
        new=AsyncMock(return_value=_fake_stream_no_model()),
    ):
        stream = await provider.stream(messages, model="custom/model")
        chunks = [c async for c in stream]

    # Falls back to the model param since chunks have no .model
    assert chunks[0].model == "custom/model"


async def test_health_check_healthy():
    config = _make_config()
    provider = LitellmProvider(config)
    mock_resp = _mock_completion_response("ok")

    with patch(
        "vektra_core.providers.litellm_provider.litellm.acompletion",
        new=AsyncMock(return_value=mock_resp),
    ):
        status = await provider.health_check()

    assert status.status == "healthy"
    assert status.latency_ms is not None
    assert status.latency_ms >= 0


async def test_health_check_unhealthy():
    config = _make_config()
    provider = LitellmProvider(config)

    with patch(
        "vektra_core.providers.litellm_provider.litellm.acompletion",
        new=AsyncMock(side_effect=ConnectionError("LLM unreachable")),
    ):
        status = await provider.health_check()

    assert status.status == "unhealthy"
    assert "LLM unreachable" in (status.message or "")


def test_count_tokens_returns_int():
    config = _make_config()
    provider = LitellmProvider(config)

    with patch(
        "vektra_core.providers.litellm_provider.litellm.token_counter", return_value=42
    ):
        result = provider.count_tokens("hello world", model="ollama/llama3")

    assert result == 42


def test_count_tokens_fallback_on_error():
    config = _make_config()
    provider = LitellmProvider(config)

    with patch(
        "vektra_core.providers.litellm_provider.litellm.token_counter",
        side_effect=Exception("model not found"),
    ):
        result = provider.count_tokens("hello world", model="unknown/model")

    # Fallback: len("hello world") // 4 = 11 // 4 = 2
    assert result >= 1


def test_model_name_property():
    config = _make_config(**{"VEKTRA_LLM_PROVIDER": "openai/gpt-4o"})
    provider = LitellmProvider(config)
    assert provider.model_name == "openai/gpt-4o"


# --- BUG-030: OpenAI models newer than the pinned litellm --------------------------------

_MAX_TOKENS_REFUSED = (
    "OpenAIException - Unsupported parameter: 'max_tokens' is not supported with this "
    "model. Use 'max_completion_tokens' instead."
)
_TEMPERATURE_REFUSED = (
    "OpenAIException - Unsupported value: 'temperature' does not support 0.7 with this "
    "model. Only the default (1) value is supported."
)


def _bad_request(message: str):
    import litellm

    return litellm.BadRequestError(
        message=message, model="gpt-6-luna", llm_provider="openai"
    )


class _ReasoningModel:
    """A fake OpenAI endpoint that refuses max_tokens and any temperature, as gpt-6-luna does."""

    def __init__(self, stream_chunks=None):
        self.calls: list[dict] = []
        self._stream_chunks = stream_chunks

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if "max_tokens" in kwargs:
            raise _bad_request(_MAX_TOKENS_REFUSED)
        if "temperature" in kwargs:
            raise _bad_request(_TEMPERATURE_REFUSED)
        if kwargs.get("stream"):
            return self._stream_chunks()
        return _mock_completion_response("ok")


async def test_a_reasoning_openai_model_gets_max_completion_tokens_and_no_temperature():
    provider = LitellmProvider(_make_config(VEKTRA_LLM_PROVIDER="openai/gpt-6-luna"))
    fake = _ReasoningModel()
    messages = [Message(role="user", content="Hi")]
    with patch("vektra_core.providers.litellm_provider.litellm.acompletion", new=fake):
        result = await provider.complete(
            messages, model="openai/gpt-6-luna", temperature=0.2, max_tokens=400, seed=7
        )
        assert result.content == "ok"
        last = fake.calls[-1]
        assert last["max_completion_tokens"] == 400 and "max_tokens" not in last
        assert "temperature" not in last and last["seed"] == 7
        # learned once: the next call goes through on the first attempt
        before = len(fake.calls)
        await provider.complete(messages, model="openai/gpt-6-luna", max_tokens=100)
        assert len(fake.calls) == before + 1


async def test_a_reasoning_openai_model_streams_after_the_adaptation():
    async def chunks():
        for text, finish in [("o", None), ("k", "stop")]:
            chunk = MagicMock()
            chunk.choices = [MagicMock()]
            chunk.choices[0].delta.content = text
            chunk.choices[0].finish_reason = finish
            chunk.model = "gpt-6-luna"
            yield chunk

    provider = LitellmProvider(_make_config(VEKTRA_LLM_PROVIDER="openai/gpt-6-luna"))
    fake = _ReasoningModel(stream_chunks=chunks)
    with patch("vektra_core.providers.litellm_provider.litellm.acompletion", new=fake):
        stream = await provider.stream(
            [Message(role="user", content="Hi")],
            model="openai/gpt-6-luna",
            max_tokens=50,
        )
        text = "".join([c.content async for c in stream])
    assert text == "ok"
    assert (
        fake.calls[-1]["max_completion_tokens"] == 50
        and fake.calls[-1]["stream"] is True
    )


async def test_a_model_that_accepts_the_parameters_gets_them_unchanged():
    """vLLM, Anthropic, Ollama and the OpenAI models litellm knows: one call, as before."""
    provider = LitellmProvider(_make_config())
    mock = AsyncMock(return_value=_mock_completion_response())
    with patch("vektra_core.providers.litellm_provider.litellm.acompletion", new=mock):
        await provider.complete(
            [Message(role="user", content="Hi")],
            model="ollama/llama3",
            temperature=0.7,
            max_tokens=64,
        )
    mock.assert_awaited_once()
    kwargs = mock.await_args.kwargs
    assert kwargs["max_tokens"] == 64 and kwargs["temperature"] == 0.7
    assert "max_completion_tokens" not in kwargs


async def test_any_other_bad_request_is_raised_without_a_retry():
    import litellm
    import pytest

    provider = LitellmProvider(_make_config(VEKTRA_LLM_PROVIDER="openai/gpt-6-luna"))
    mock = AsyncMock(
        side_effect=_bad_request("OpenAIException - context_length_exceeded")
    )
    with patch("vektra_core.providers.litellm_provider.litellm.acompletion", new=mock):
        with pytest.raises(litellm.BadRequestError):
            await provider.complete(
                [Message(role="user", content="Hi")],
                model="openai/gpt-6-luna",
                max_tokens=10,
            )
    mock.assert_awaited_once()


async def test_a_refusal_after_the_adaptation_is_raised_not_looped():
    """The same refusal again after adapting means the adaptation did not help: raise."""
    import litellm
    import pytest

    provider = LitellmProvider(_make_config(VEKTRA_LLM_PROVIDER="openai/gpt-6-luna"))
    mock = AsyncMock(side_effect=_bad_request(_MAX_TOKENS_REFUSED))
    with patch("vektra_core.providers.litellm_provider.litellm.acompletion", new=mock):
        with pytest.raises(litellm.BadRequestError):
            await provider.complete(
                [Message(role="user", content="Hi")],
                model="openai/gpt-6-luna",
                max_tokens=10,
            )
    assert mock.await_count == 2


async def test_a_temperature_range_error_is_not_taken_for_a_default_only_refusal():
    """Review: only the default-only refusal drops temperature; a range error is raised as is."""
    import litellm
    import pytest

    provider = LitellmProvider(_make_config(VEKTRA_LLM_PROVIDER="openai/gpt-6-luna"))
    mock = AsyncMock(
        side_effect=_bad_request(
            "OpenAIException - Unsupported value: 'temperature' must be between 0 and 2."
        )
    )
    with patch("vektra_core.providers.litellm_provider.litellm.acompletion", new=mock):
        with pytest.raises(litellm.BadRequestError):
            await provider.complete(
                [Message(role="user", content="Hi")],
                model="openai/gpt-6-luna",
                temperature=5,
            )
    mock.assert_awaited_once()
    sent = mock.await_args.kwargs
    assert sent["temperature"] == 5 and "max_completion_tokens" not in sent
    assert provider._adaptations["openai/gpt-6-luna"] == set()


async def test_a_max_tokens_refusal_without_the_replacement_hint_is_raised():
    import litellm
    import pytest

    provider = LitellmProvider(_make_config(VEKTRA_LLM_PROVIDER="openai/gpt-6-luna"))
    mock = AsyncMock(
        side_effect=_bad_request(
            "OpenAIException - Unsupported parameter: 'max_tokens'."
        )
    )
    with patch("vektra_core.providers.litellm_provider.litellm.acompletion", new=mock):
        with pytest.raises(litellm.BadRequestError):
            await provider.complete(
                [Message(role="user", content="Hi")],
                model="openai/gpt-6-luna",
                max_tokens=9,
            )
    mock.assert_awaited_once()
    sent = mock.await_args.kwargs
    assert sent["max_tokens"] == 9 and "max_completion_tokens" not in sent
    assert provider._adaptations["openai/gpt-6-luna"] == set()


async def test_calls_in_flight_when_the_first_refusal_lands_still_adapt():
    """Review: two calls send max_tokens before either refusal returns; both must recover."""
    import asyncio

    provider = LitellmProvider(_make_config(VEKTRA_LLM_PROVIDER="openai/gpt-6-luna"))
    both_sent = asyncio.Event()
    sent = 0

    async def fake(**kwargs):
        nonlocal sent
        if "max_tokens" in kwargs:
            sent += 1
            if sent == 2:
                both_sent.set()
            await both_sent.wait()
            raise _bad_request(_MAX_TOKENS_REFUSED)
        return _mock_completion_response("ok")

    messages = [Message(role="user", content="Hi")]
    with patch("vektra_core.providers.litellm_provider.litellm.acompletion", new=fake):
        a, b = await asyncio.gather(
            provider.complete(messages, model="openai/gpt-6-luna", max_tokens=10),
            provider.complete(messages, model="openai/gpt-6-luna", max_tokens=10),
        )
    assert a.content == b.content == "ok"
