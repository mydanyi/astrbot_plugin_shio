"""Exercise dialogue retrieval against the installed AstrBot implementation."""

from types import SimpleNamespace

import pytest

from astrbot_plugin_shio.core.character_dialogue import prepare_character_dialogue
from astrbot_plugin_shio.core.dialogue_preparation import _plan_knowledge
from astrbot_plugin_shio.core.natural_context import official_reference


@pytest.mark.asyncio
@pytest.mark.parametrize("session_persona", [True, False])
async def test_persona_reference_uses_the_installed_resolver_contract(session_persona):
    umo = "test:GroupMessage:persona"
    persona = {"prompt": "The persona chosen by AstrBot."}
    conversation = SimpleNamespace(persona_id="old-conversation-id", updated_at=10)

    async def get_current_id(origin):
        assert origin == umo
        return "current"

    async def get_conversation(origin, cid):
        assert (origin, cid) == (umo, "current")
        return conversation

    async def resolve_session(*, umo, platform_name):
        assert (umo, platform_name) == ("test:GroupMessage:persona", "aiocqhttp")
        return "session-id", persona, False

    async def resolve_legacy(*, umo, platform_name, conversation_persona_id, provider_settings):
        assert (umo, platform_name) == ("test:GroupMessage:persona", "aiocqhttp")
        assert conversation_persona_id == "old-conversation-id"
        assert provider_settings == {"fixture": True}
        return conversation_persona_id, persona, None, False

    event = SimpleNamespace(unified_msg_origin=umo, get_platform_name=lambda: "aiocqhttp")
    context = SimpleNamespace(
        get_config=lambda **kwargs: {"provider_settings": {"fixture": True}},
        conversation_manager=SimpleNamespace(
            get_curr_conversation_id=get_current_id, get_conversation=get_conversation,
        ),
        persona_manager=SimpleNamespace(
            resolve_selected_persona=resolve_session if session_persona else resolve_legacy,
        ),
    )

    turn = await official_reference(context, event, cutoff=12)
    assert turn["persona"] == persona["prompt"]
    _, review_reference = await prepare_character_dialogue(
        {"enabled": True}, context=context, event=event,
        request=SimpleNamespace(conversation=conversation), review_enabled=True, master_style="",
    )
    assert persona["prompt"] in review_reference


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_knowledge_retrieval_uses_effective_session_config(enabled, monkeypatch):
    umo = "test:GroupMessage:knowledge"
    calls = []

    async def get_kb_by_name(name):
        assert name == "session-kb"
        return SimpleNamespace(kb=SimpleNamespace(doc_count=1, chunk_count=1))

    async def retrieve(**kwargs):
        calls.append(kwargs)
        return {"context_text": "A result from this session's knowledge base."}

    def get_config(*, umo: str):
        assert umo == "test:GroupMessage:knowledge"
        return {"kb_names": ["session-kb"] if enabled else []}

    try:
        from astrbot.core.tools import knowledge_base_tools
    except ImportError:
        pass
    else:
        async def session_get(*args, **kwargs):
            return {}

        monkeypatch.setattr(knowledge_base_tools.sp, "session_get", session_get)

    context = SimpleNamespace(
        get_config=get_config,
        kb_manager=SimpleNamespace(get_kb_by_name=get_kb_by_name, retrieve=retrieve),
    )

    async def run_bounded(call):
        return await call()

    part, notice, completed = await _plan_knowledge(
        "fixture query", [], context, SimpleNamespace(unified_msg_origin=umo), run_bounded
    )

    assert completed
    if enabled:
        assert notice == ""
        assert part.text.endswith("A result from this session's knowledge base.")
        assert part._no_save is True
        assert [call["kb_names"] for call in calls] == [["session-kb"]]
    else:
        assert part is None
        assert "未取得可用知识库结果" in notice
        assert calls == []
