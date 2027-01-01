from datetime import datetime, timezone
from types import SimpleNamespace
import json

import pytest
from astrbot.core.agent.message import TextPart
from astrbot.core.provider.entities import ProviderRequest
from astrbot_plugin_shio.core.dialogue_preparation import prepare_dialogue_turn
from astrbot_plugin_shio.core.sys001 import TurnSnapshot

pytestmark = pytest.mark.asyncio


async def prepare(text, *, origin="direct", count=1, image=False, quote=False,
                  other=False, stale=False, custom=False, at=True, prompt=None):
    turn = TurnSnapshot(
        platform_id="qq", scope="qq:GroupMessage:g1", account_id="bot", sender_id="42",
        sender_name="测试成员", self_id="bot", message_id="m",
        created_at=datetime.now(timezone.utc), message_text=text, is_private=False,
        is_master=True, at_self=at, reply_to_self=quote, origin=origin,
        at_targets=("bot", "someone") if other else (("bot",) if at else ()),
        reply_message_id="q" if quote else "",
    )
    extras = {}
    ev = SimpleNamespace(unified_msg_origin=turn.scope, get_extra=extras.get,
                         get_platform_name=lambda: "aiocqhttp")
    extras["shio.sys001.batch"] = tuple(
        SimpleNamespace(event=ev, snapshot=turn, followup_images=("photo",) if image else (),
                        component_facts=({"type":"at","target_id":"bot"},{"type":"plain","text":text}))
        for _ in range(count))
    rag = TextPart(text="<RAG-Faiss-Memory>\n记忆 #1 / Memory #1 (Importance: 0.6)\n旧电脑配置\n</RAG-Faiss-Memory>").mark_as_temp()
    req = ProviderRequest(prompt=prompt or text, system_prompt="原人格", contexts=[{"role":"user","content":"上文"}],
                          extra_user_content_parts=[rag, TextPart(text="其它内容").mark_as_temp()])
    calls = []

    async def persona(**kwargs):
        return "a", {"prompt":"完整角色"}, None, False

    async def invoke(prompt):
        calls.append(prompt)
        return SimpleNamespace(completion_text=json.dumps(
            {"scene":"personal_recall","keep_memories":[1],"knowledge_query":""}))

    ctx = SimpleNamespace(get_config=lambda **kw: {},
                          persona_manager=SimpleNamespace(resolve_selected_persona=persona))
    cfg = {"enabled":True}
    if custom:
        cfg["prompt"] = "自定义的场景准备要求"
    guidance = await prepare_dialogue_turn(
        cfg, context=ctx, event=ev, request=req, snapshot=turn, master_style="Master",
        invoke=invoke, run_bounded=lambda op: op(), is_current=lambda: not stale)
    assert req.system_prompt == "原人格" and req.contexts[0]["content"] == "上文"
    return calls, guidance, "\n".join(p.text for p in req.extra_user_content_parts)


@pytest.mark.parametrize("text", ["醒醒，小家伙", "你好呀！", "早上好", "晚安啦～", "在吗？", "嗨", "晚上好！"])
async def test_standalone_greeting_needs_no_auxiliary_round(text):
    calls, guidance, content = await prepare(text)
    assert not calls and guidance
    assert "本轮回复对象" in content and text in content and "Master" in content
    assert "旧电脑配置" not in content and "其它内容" in content


@pytest.mark.parametrize("text, options", [
    ("醒醒，昨天我说了什么", {}), ("小团子", {}), ("在吗，查下天气", {}),
    ("早上好", {"count":2}), ("你好", {"image":True}), ("嗨", {"quote":True}),
    ("晚安", {"other":True}), ("在吗", {"at":False}), ("醒醒", {"custom":True}),
    ("你好", {"origin":"natural"}), ("你好", {"prompt":"你好 帮我找资料"}),
    ("你还记得我的外号吗", {}), ("抱抱我", {}), ("谁负责整理资料", {}),
])
async def test_nontrivial_turns_still_use_preparation(text, options):
    calls, guidance, content = await prepare(text, **options)
    assert len(calls)==1 and "完整角色" in calls[0] and "旧电脑配置" in calls[0]
    assert "旧电脑配置" in content and "回忆" in guidance


async def test_retired_greeting_cannot_mutate_request():
    _, guidance, content = await prepare("你好", stale=True)
    assert not guidance and "旧电脑配置" in content and "本轮回复对象" not in content
