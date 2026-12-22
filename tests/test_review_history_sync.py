"""History synchronization for the final agent observation.

The hook plumbing (fences, run tokens, extras) is covered elsewhere; the
defect under test is only what happens to ``run_context.messages`` once
the turn carries a final observation.
"""

import json
from types import SimpleNamespace

import pytest

from astrbot.core.agent.message import (
    Message,
    TextPart,
    ThinkPart,
    dump_messages_with_checkpoints,
)
from astrbot.api.event import MessageChain
from astrbot.core.message.components import Image, Plain
from astrbot.core.provider.entities import LLMResponse
from astrbot_plugin_shio.main import _FinalReviewOutcome
from astrbot_plugin_shio.core.sys001 import (
    SYS001_FINAL_AGENT_OBSERVATION_EXTRA,
    SYS001_LIFECYCLE_EXTRA,
    FinalAgentObservation,
    TurnLifecycle,
)

from test_dialogue_preparation import cfg, mk, turn

pytestmark = pytest.mark.asyncio

TOOL_CALL = {
    "id": "x",
    "type": "function",
    "function": {"name": "lookup", "arguments": "{}"},
}

DRAFT = [ThinkPart(think="old reasoning"), TextPart(text="raw")]


def dump(messages):
    return json.dumps(
        dump_messages_with_checkpoints(list(messages)),
        default=str,
        ensure_ascii=False,
    )


def prepare(messages, observation, stored_context=None):
    plugin = mk(config=cfg(prep="off"))
    event = turn()
    event.set_extra(SYS001_LIFECYCLE_EXTRA, TurnLifecycle())
    run = SimpleNamespace(messages=list(messages))
    event.set_extra("shio.sys001.agent_run_token", object())
    event.set_extra(
        "shio.sys001.agent_run_context",
        run if stored_context is None else stored_context,
    )
    event.set_extra(SYS001_FINAL_AGENT_OBSERVATION_EXTRA, observation)
    return plugin, event, run


async def observe(plugin, event, run, response):
    await plugin.observe_main_agent_done(event, run, response)


async def test_final_text_replaces_draft_tail_only():
    messages = [
        Message(role="user", content=[TextPart(text="question")]),
        Message(role="assistant", content=[TextPart(text="raw")]),
        Message(role="assistant", content=list(DRAFT)),
    ]
    response = LLMResponse(role="assistant", completion_text="reviewed")
    plugin, event, run = prepare(
        messages, FinalAgentObservation("final_text", response)
    )
    head_before = dump(run.messages[:2])

    await observe(plugin, event, run, response)

    after = dump(run.messages)
    assert "reviewed" in after
    assert "old reasoning" not in after
    assert dump(run.messages[:2]) == head_before
    assert after.count('"raw"') == 1


async def test_review_exhausted_drops_tail_and_keeps_history():
    messages = [
        Message(role="user", content=[TextPart(text="question")]),
        Message(role="assistant", content=[], tool_calls=[TOOL_CALL]),
        Message(role="tool", content=[TextPart(text="tool result")], tool_call_id="x"),
        Message(role="assistant", content=[TextPart(text="raw")]),
    ]
    response = LLMResponse(role="assistant", completion_text="")
    plugin, event, run = prepare(
        messages, FinalAgentObservation("review_exhausted", response)
    )
    head_before = dump(run.messages[:3])

    await observe(plugin, event, run, response)

    after = dump(run.messages)
    assert '"raw"' not in after
    assert "tool result" in after
    assert dump(run.messages[:3]) == head_before


async def test_empty_meme_cleanup_does_not_remove_an_unrelated_assistant_tail():
    messages = [Message(role="assistant", content=[TextPart(text="An earlier reply.")])]
    response = LLMResponse(role="assistant", completion_text='{"meme_id":""}')
    plugin, event, run = prepare(messages, None)
    event.set_extra("meme_manager_semantic_mode", "tool")
    before = dump(run.messages)

    await plugin.observe_final_agent_response(event, response)
    await observe(plugin, event, run, response)

    assert response.completion_text == ""
    assert dump(run.messages) == before


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("Skills 规则：本轮是当前主请求。\n内部说明\n最终回复：\n“等你好点我再和你说。”", "等你好点我再和你说。"),
        ("Skills 规则：本轮是当前主请求。\n最终回复：\n“没闭合", "刚才那句没组织好，你再说一遍好吗？"),
        ("好，我看看。\n]<]minimax", "好，我看看。"),
        ("]<]minimax", "刚才没能完成操作，请再试一次。"),
        ("普通文本里包含 <tool_call> 示例。", "普通文本里包含 <tool_call> 示例。"),
    ],
)
async def test_public_reply_filter_keeps_chain_media_and_syncs_history(raw, expected):
    image = Image.fromURL("https://example.invalid/fixture.png")
    response = LLMResponse(
        role="assistant", completion_text=raw, result_chain=MessageChain([Plain(raw), image]),
    )
    messages = [Message(role="assistant", content=[TextPart(text=raw)])]
    plugin, event, run = prepare(messages, None)

    async def review(event, snapshot, draft):
        assert draft == expected
        return _FinalReviewOutcome(draft)

    plugin._review_final_text = review
    await plugin.observe_final_agent_response(event, response)
    await observe(plugin, event, run, response)

    assert response.completion_text == expected
    assert response.result_chain.chain[0].text == expected
    assert response.result_chain.chain[1] is image
    assert run.messages[-1].content[0].text == expected


async def test_public_filter_applies_to_review_replacement():
    response = LLMResponse(role="assistant", completion_text="草稿")
    plugin, event, _ = prepare([], None)

    async def review(event, snapshot, draft):
        return _FinalReviewOutcome("改好了。\n]<]minimax")

    plugin._review_final_text = review
    await plugin.observe_final_agent_response(event, response)
    assert response.completion_text == "改好了。"


async def test_tool_meme_cleanup_removes_extra_tail_only_from_actual_chain():
    raw = '等你好点我再和你说。'
    response = LLMResponse(
        role="assistant", completion_text=raw,
        result_chain=MessageChain([Plain(raw), Plain('{"meme_id":""}')]),
    )
    plugin, event, _ = prepare([], None)
    event.set_extra("meme_manager_semantic_mode", "tool")

    await plugin.observe_final_agent_response(event, response)

    assert response.completion_text == raw
    assert [part.text for part in response.result_chain.chain] == [raw]


async def test_tool_meme_with_empty_completion_and_prepared_image_counts_as_final_image():
    image = Image.fromURL("https://example.invalid/fixture.png")
    response = LLMResponse(
        role="assistant", completion_text="",
        result_chain=MessageChain([Plain('{"meme_id":""}'), image]),
    )
    plugin, event, _ = prepare([], None)
    event.set_extra("meme_manager_semantic_mode", "tool")
    event.set_extra("meme_manager_semantic_selected_ids", ["fixture"])

    await plugin.observe_final_agent_response(event, response)

    assert response.result_chain.chain == [image]
    observation = event.get_extra(SYS001_FINAL_AGENT_OBSERVATION_EXTRA)
    assert observation.outcome == "final_image"


@pytest.mark.parametrize(
    "response,stored_context,tail",
    [
        (
            LLMResponse(role="assistant", completion_text="raw"),
            None,
            Message(role="assistant", content=list(DRAFT)),
        ),
        (
            LLMResponse(role="assistant", completion_text="reviewed"),
            object(),
            Message(role="assistant", content=list(DRAFT)),
        ),
        (
            LLMResponse(role="assistant", completion_text="reviewed"),
            None,
            Message(role="assistant", content=[], tool_calls=[TOOL_CALL]),
        ),
    ],
    ids=["identical_raw", "foreign_run_context", "tool_call_tail"],
)
async def test_preservation_leaves_messages_untouched(response, stored_context, tail):
    messages = [
        Message(role="user", content=[TextPart(text="question")]),
        tail,
    ]
    plugin, event, run = prepare(
        messages,
        FinalAgentObservation("final_text", response),
        stored_context=stored_context,
    )
    before = dump(run.messages)

    await observe(plugin, event, run, response)

    assert dump(run.messages) == before
