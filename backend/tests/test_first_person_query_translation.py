"""Unit and contract tests for default-off first-person retrieval query translation."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

import services.translation.query_translation as qt_module
from app.config import settings
from app.orchestrator_utils import _TRANSLATION_CACHE, _translate_cached
from app.pipeline.stages.first_person_bridge import FirstPersonBridgeStage
from services.first_person_pipeline import FirstPersonPipeline
from tests.test_first_person_bridge import _container, _ctx, fp_pipeline  # noqa: F401

_HINDI_ANGER = "क्रोध को कैसे शांत करें?"
_TELUGU_ANGER = "కోపాన్ని ఎలా నియంత్రించాలి?"
_HINGLISH_MUKTHI = "Mukthi kya hai?"
_TENGLISH_BS = "Beautiful State gurinchi cheppandi"


@pytest.fixture(autouse=True)
def _clean_translation_state(monkeypatch):
    qt_module.RETRIEVAL_TRANSLATION_CACHE.clear()
    _TRANSLATION_CACHE.clear()


def test_default_flag_is_enabled():
    assert settings.first_person_query_translation_enabled is True


@pytest.mark.asyncio
async def test_flag_off_is_byte_identical_no_extra_translation_or_policy_change(
    monkeypatch,
    fp_pipeline,  # noqa: F811
):
    monkeypatch.setattr(settings, "first_person_query_translation_enabled", False)
    pipeline = FirstPersonPipeline(store=MagicMock(), redis_client=None)
    base_fp = pipeline._serving_policy_components("both", "disabled")
    assert "query_translation" not in base_fp

    container = _container()
    container.llm = MagicMock()
    container.llm.generate = AsyncMock(return_value="How do I calm anger?")
    container.translation = MagicMock()
    container.translation.translate_text = AsyncMock(return_value="How do I calm anger?")

    ctx = _ctx(container, msg=_HINDI_ANGER, lang="hi", is_indic=True)
    ctx.state["user_msg_en"] = _HINDI_ANGER
    await FirstPersonBridgeStage().run(ctx)

    container.translation.translate_text.assert_not_awaited()
    container.llm.generate.assert_not_awaited()
    assert fp_pipeline.execute.call_args.kwargs["retrieval_query"] == _HINDI_ANGER
    assert fp_pipeline.execute.call_args.kwargs["query"] == _HINDI_ANGER


def test_flag_on_changes_serving_policy_components(monkeypatch):
    pipeline = FirstPersonPipeline(store=MagicMock(), redis_client=None)
    monkeypatch.setattr(settings, "first_person_query_translation_enabled", False)
    off_fp = pipeline._serving_policy_components("both", "disabled")
    monkeypatch.setattr(settings, "first_person_query_translation_enabled", True)
    on_fp = pipeline._serving_policy_components("both", "disabled")

    assert off_fp != on_fp
    assert on_fp.get("query_translation") == "v1"


@pytest.mark.asyncio
async def test_flag_on_translates_raw_hindi_via_llm_fallback_and_preserves_query(
    monkeypatch,
    fp_pipeline,  # noqa: F811
):
    monkeypatch.setattr(settings, "first_person_query_translation_enabled", True)
    container = _container()

    class _NoopTranslationProvider:
        async def translate_text(self, **kwargs):
            return kwargs["text"]

    container.translation = _NoopTranslationProvider()
    container.llm = MagicMock()
    container.llm.generate = AsyncMock(return_value="How to calm anger?")

    ctx = _ctx(container, msg=_HINDI_ANGER, lang="hi", is_indic=True)
    ctx.state["user_msg_en"] = _HINDI_ANGER
    res = await FirstPersonBridgeStage().run(ctx)

    assert res is not None
    container.llm.generate.assert_awaited_once()
    call_kwargs = fp_pipeline.execute.call_args.kwargs
    assert call_kwargs["query"] == _HINDI_ANGER
    assert call_kwargs["retrieval_query"] == "How to calm anger?"
    assert ctx.user_msg == _HINDI_ANGER


@pytest.mark.asyncio
async def test_flag_on_translates_telugu_via_translation_provider_when_healthy(
    monkeypatch,
    fp_pipeline,  # noqa: F811
):
    monkeypatch.setattr(settings, "first_person_query_translation_enabled", True)
    container = _container()
    container.translation = MagicMock()
    container.translation.translate_text = AsyncMock(return_value="How do I control anger?")
    container.llm = MagicMock()
    container.llm.generate = AsyncMock(return_value="should not be needed")

    ctx = _ctx(container, msg=_TELUGU_ANGER, lang="te", is_indic=True)
    ctx.state["user_msg_en"] = _TELUGU_ANGER
    await FirstPersonBridgeStage().run(ctx)

    container.translation.translate_text.assert_awaited_once()
    container.llm.generate.assert_not_awaited()
    assert fp_pipeline.execute.call_args.kwargs["retrieval_query"] == "How do I control anger?"


@pytest.mark.asyncio
async def test_flag_on_falls_back_to_llm_when_translation_provider_returns_noop(
    monkeypatch,
    fp_pipeline,  # noqa: F811
):
    monkeypatch.setattr(settings, "first_person_query_translation_enabled", True)
    container = _container()
    container.translation = MagicMock()
    container.translation.translate_text = AsyncMock(return_value=_TELUGU_ANGER)
    container.llm = MagicMock()
    container.llm.generate = AsyncMock(return_value="How do I control anger?")

    ctx = _ctx(container, msg=_TELUGU_ANGER, lang="te", is_indic=True)
    ctx.state["user_msg_en"] = _TELUGU_ANGER
    await FirstPersonBridgeStage().run(ctx)

    container.translation.translate_text.assert_awaited_once()
    container.llm.generate.assert_awaited_once()
    assert fp_pipeline.execute.call_args.kwargs["retrieval_query"] == "How do I control anger?"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_msg", "expected_en"),
    [
        (_HINGLISH_MUKTHI, "What is Mukthi?"),
        (_TENGLISH_BS, "Tell me about the Beautiful State"),
        ("Mera mann shaant nahi rehta", "My mind does not stay peaceful"),
        ("Nenu eppudu bhayapadutunnanu", "Why am I always afraid?"),
        ("Kopathai eppadi kattupaduthuvathu?", "How do I control anger?"),
    ],
)
async def test_flag_on_translates_romanized_indic_without_wordlists(
    monkeypatch,
    fp_pipeline,  # noqa: F811
    raw_msg,
    expected_en,
):
    monkeypatch.setattr(settings, "first_person_query_translation_enabled", True)
    container = _container()
    container.translation = None
    container.llm = MagicMock()
    container.llm.generate = AsyncMock(return_value=expected_en)

    ctx = _ctx(container, msg=raw_msg, lang="en", is_indic=False)
    ctx.state["user_msg_en"] = raw_msg
    await FirstPersonBridgeStage().run(ctx)

    container.llm.generate.assert_awaited_once()
    call_kwargs = fp_pipeline.execute.call_args.kwargs
    assert call_kwargs["query"] == raw_msg
    assert call_kwargs["retrieval_query"] == expected_en


@pytest.mark.asyncio
async def test_flag_on_unchanged_sentinel_keeps_rare_english_verbatim(
    monkeypatch,
    fp_pipeline,  # noqa: F811
):
    monkeypatch.setattr(settings, "first_person_query_translation_enabled", True)
    rare_en = "Why do I feel unworthiness?"
    container = _container()
    container.translation = None
    container.llm = MagicMock()
    container.llm.generate = AsyncMock(return_value="UNCHANGED")

    ctx = _ctx(container, msg=rare_en, lang="en", is_indic=False)
    ctx.state["user_msg_en"] = rare_en
    await FirstPersonBridgeStage().run(ctx)

    assert fp_pipeline.execute.call_args.kwargs["retrieval_query"] == rare_en
    assert fp_pipeline.execute.call_args.kwargs["query"] == rare_en


@pytest.mark.asyncio
async def test_flag_on_makes_zero_calls_for_english_even_in_hindi_ui(
    monkeypatch,
    fp_pipeline,  # noqa: F811
):
    monkeypatch.setattr(settings, "first_person_query_translation_enabled", True)
    container = _container()
    container.translation = MagicMock()
    container.translation.translate_text = AsyncMock(return_value="should not run")
    container.llm = MagicMock()
    container.llm.generate = AsyncMock(return_value="should not run")

    ctx = _ctx(container, msg="What is suffering?", lang="hi", is_indic=True)
    ctx.state["user_msg_en"] = "What is suffering?"
    await FirstPersonBridgeStage().run(ctx)

    container.translation.translate_text.assert_not_awaited()
    container.llm.generate.assert_not_awaited()
    assert fp_pipeline.execute.call_args.kwargs["retrieval_query"] == "What is suffering?"


@pytest.mark.asyncio
async def test_flag_on_timeout_and_invalid_output_fail_open(
    monkeypatch,
    fp_pipeline,  # noqa: F811
):
    monkeypatch.setattr(settings, "first_person_query_translation_enabled", True)
    monkeypatch.setattr(settings, "first_person_translation_timeout_s", 0.05)

    async def _slow_generate(**kwargs):
        await asyncio.sleep(1.0)
        return "too late"

    container = _container()
    container.llm = MagicMock()
    container.llm.generate = AsyncMock(side_effect=_slow_generate)

    ctx = _ctx(container, msg=_HINDI_ANGER, lang="hi", is_indic=True)
    ctx.state["user_msg_en"] = _HINDI_ANGER
    await FirstPersonBridgeStage().run(ctx)
    assert fp_pipeline.execute.call_args.kwargs["retrieval_query"] == _HINDI_ANGER

    # Invalid non-Latin return also fails open.
    monkeypatch.setattr(settings, "first_person_translation_timeout_s", 5.0)
    container.llm.generate = AsyncMock(return_value=_HINDI_ANGER)
    await FirstPersonBridgeStage().run(ctx)
    assert fp_pipeline.execute.call_args.kwargs["retrieval_query"] == _HINDI_ANGER


@pytest.mark.asyncio
async def test_translate_cached_does_not_cache_noop_non_latin_fallback():
    svc = MagicMock()
    svc.translate_text = AsyncMock(side_effect=[_HINDI_ANGER, "How to calm anger?"])

    first = await _translate_cached(
        svc, text=_HINDI_ANGER, source_lang="hi", target_lang="en", timeout=2.0
    )
    second = await _translate_cached(
        svc, text=_HINDI_ANGER, source_lang="hi", target_lang="en", timeout=2.0
    )
    third = await _translate_cached(
        svc, text=_HINDI_ANGER, source_lang="hi", target_lang="en", timeout=2.0
    )

    assert first == _HINDI_ANGER
    assert second == "How to calm anger?"
    assert third == "How to calm anger?"
    assert svc.translate_text.await_count == 2
