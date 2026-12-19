"""Replay separate QQ image/text events through the real AstrBot pipeline."""
import asyncio
import base64
from io import BytesIO
import json
from pathlib import Path
import time

from PIL import Image
from astrbot.core.pipeline.preprocess_stage.stage import PreProcessStage

import qq_delivery as q


COLORS = {"red": (224, 35, 30), "blue": (28, 56, 223)}
ANSWER = "收到，你接着说。"
QUESTION = "品鉴一下"


def image_bytes(color):
    out = BytesIO()
    Image.new("RGB", (48, 48), COLORS[color]).save(out, "PNG")
    return out.getvalue()


def image_segment(color):
    url = "base64://" + base64.b64encode(image_bytes(color)).decode("ascii")
    return {"type": "image", "data": {"file": url}}


async def qq_event(adapter, group_id, number, *, sender=101, color=None, text=None,
                   mention=False, quote=False, image_url=None, self_id=42):
    segments = [{"type": "reply", "data": {"id": "9000"}}] if quote else []
    if mention:
        segments.append({"type": "at", "data": {"qq": "42"}})
    if image_url:
        segments.append({"type": "image", "data": {"file": "qq-fixture.png", "url": image_url}})
    if color:
        segments.append(image_segment(color))
    if text is not None:
        segments.append({"type": "text", "data": {"text": text}})
    raw = {"time": int(time.time()), "self_id": self_id, "post_type": "message", "message_type": "group",
           "sub_type": "normal", "group_id": group_id, "message_id": number, "user_id": sender,
           "sender": {"user_id": sender, "nickname": f"fixture-{sender}", "role": "member"},
           "message": segments, "raw_message": text or "", "font": 0}
    converted = await adapter.convert_message(q.Event(raw))
    assert converted is not None
    return adapter.create_event(converted)


async def capture_sends(ws, captures):
    async for raw in ws:
        payload = json.loads(raw)
        captures.append(payload)
        data = {"message_id": len(captures)}
        if payload.get("action") == "get_msg":
            data = {"time": int(time.time()), "self_id": 42, "message_type": "group",
                    "sub_type": "normal", "message_id": 9000, "user_id": 103,
                    "group_id": 12000, "sender": {"user_id": 103, "nickname": "photo"},
                    "message": [image_segment("blue")], "raw_message": ""}
        await ws.send(json.dumps({"status": "ok", "retcode": 0, "data": data, "echo": payload["echo"]}))


def image_color(data):
    with Image.open(BytesIO(base64.b64decode(data, validate=True))) as img:
        pixel = img.convert("RGB").getpixel((12, 12))
    return next((name for name, want in COLORS.items()
                 if sum(abs(x - y) for x, y in zip(pixel, want)) < 25), "unexpected")


def images_in(payload):
    colors = []
    for msg in payload.get("messages", []):
        parts = msg.get("content")
        if msg.get("role") != "user" or not isinstance(parts, list):
            continue
        for part in parts:
            if part.get("type") != "image_url":
                continue
            url = part["image_url"]["url"]
            assert url.startswith("data:image/")
            colors.append(image_color(url.partition(",")[2]))
    return colors


def saved_turn(history):
    texts = {"user": [], "assistant": []}
    for message in json.loads(history):
        role = message.get("role")
        if role not in texts:
            continue
        content = message.get("content")
        if isinstance(content, str):
            texts[role].append(content)
        elif isinstance(content, list):
            texts[role].extend(p.get("text", "") for p in content if p.get("type") == "text")
    return texts


async def main():
    await q.db_helper.initialize()
    await q.sp.initialize()
    config = q.settings()
    config["provider_ltm_settings"].update(group_icl_enable=True, image_caption=False)
    config["provider_settings"]["unsupported_streaming_strategy"] = "turn_off"
    config["provider_settings"]["image_compress_enabled"] = True
    Path("data/config").mkdir(parents=True, exist_ok=True)
    Path("data/config/astrbot_plugin_shio_config.json").write_text(json.dumps({"sys001": {
        "ingress": {"group_allowed_scopes": []},
        "group": {"continuous_window_enabled": True, "continuous_window_seconds": 1,
                  "natural_participation_enabled": False, "natural_participation_probability": 100,
                  "natural_reply_cooldown_seconds": 0},
        "presentation": {"text_component_mode": "single"},
        "final_review": {"mode": "off"},
    }}), encoding="utf-8")
    queue = asyncio.Queue()
    adapter = q.AiocqhttpAdapter({"id": "fixture-qq", "ws_reverse_host": "127.0.0.1",
                                   "ws_reverse_port": 18081}, config["platform_settings"], queue)
    bot_task = asyncio.create_task(adapter.bot.run_task("127.0.0.1", 18081))
    endpoint = q.Endpoint()
    download_started = asyncio.Event()
    finish_download = asyncio.Event()

    async def serve_image(request):
        name = request.match_info["name"]
        if name == "missing":
            raise q.web.HTTPNotFound()
        if name == "slow":
            download_started.set()
            await finish_download.wait()
        return q.web.Response(body=image_bytes("red"), content_type="image/png")

    app = q.web.Application()
    app.router.add_post("/v1/chat/completions", endpoint.handle)
    app.router.add_get("/image/{name}", serve_image)
    server = q.web.AppRunner(app)
    await server.setup()
    await q.web.TCPSite(server, "127.0.0.1", 18082).start()
    provider = q.ProviderOpenAIOfficial({"id": "fixture", "type": "openai_chat_completion",
        "key": ["fixture-key"], "model": "fixture", "api_base": "http://127.0.0.1:18082/v1",
        "modalities": ["text", "image", "tool_use"], "max_context_tokens": 0}, config["provider_settings"])
    failures = []
    shio = None
    try:
        context = q.FixtureContext(config, provider, adapter, queue)
        manager = q.PluginManager(context, config)
        for name in ("astrbot_plugin_shio", "astrbot"):
            loaded, error = await manager.load(specified_dir_name=name)
            assert loaded, error
        shio = next(entry.star_cls for entry in q.star_registry if entry.root_dir_name == "astrbot_plugin_shio")
        pc = q.PipelineContext(astrbot_config=config, plugin_manager=manager, astrbot_config_id="fixture")
        scheduler = q.PipelineScheduler(pc)
        scheduler.stages = [q.WakingCheckStage(), PreProcessStage(), q.ProcessStage(),
                            q.ResultDecorateStage(), q.RespondStage()]
        for stage in scheduler.stages:
            await stage.initialize(pc)
        async with await q.peer_connect() as ws:
            captures = []
            receiver = asyncio.create_task(capture_sends(ws, captures))
            try:
                cases = [
                    ("natural_image_then_text", ["red"]),
                    ("direct_image_then_text", ["red"]),
                    ("different_sender", []),
                    ("different_group", []),
                    ("different_bot", []),
                    ("expired_image", []),
                    ("future_image", []),
                    ("text_only_provider", []),
                    ("current_image_has_priority", ["blue"]),
                    ("quoted_image_has_priority", ["blue"]),
                    ("without_text_batch_delay", ["red"]),
                    ("same_sender_batch", ["red"]),
                    ("different_sender_owns_batch", []),
                    ("download_finishes_during_batch", ["red"]),
                    ("download_failed", []),
                    ("two_recent_images", ["red", "blue"]),
                ]
                for streaming in (False, True):
                    config["provider_settings"]["streaming_response"] = streaming
                    await scheduler.stages[2].initialize(pc)
                    for i, (name, expected) in enumerate(cases):
                        group_id = 12000 + 1000 * int(streaming) + 10 * i
                        natural = name == "natural_image_then_text"
                        current_image = name == "current_image_has_priority"
                        quote = name == "quoted_image_has_priority"
                        sender = 102 if name in {"different_sender", "different_sender_owns_batch"} else 101
                        shio.config["sys001"]["group"].update(
                            continuous_window_enabled=name != "without_text_batch_delay",
                            natural_participation_enabled=natural,
                            natural_group_scopes=[str(group_id)],
                        )
                        provider.provider_config["modalities"] = (
                            ["text"] if name == "text_only_provider" else ["text", "image", "tool_use"]
                        )
                        endpoint.requests.clear()
                        endpoint.responses.clear()
                        captures.clear()
                        late = name == "download_finishes_during_batch"
                        source = {"download_finishes_during_batch": "slow", "download_failed": "missing",
                                  "natural_image_then_text": "normal"}.get(name)
                        image_url = f"http://127.0.0.1:18082/image/{source}" if source else None
                        first = await qq_event(adapter, group_id, group_id + 1, color=None if source else "red",
                                               image_url=image_url, self_id=43 if name == "different_bot" else 42)
                        if name == "expired_image":
                            first.created_at -= 2
                        download_started.clear()
                        finish_download.clear()
                        first_task = asyncio.create_task(scheduler.execute(first))
                        if late:
                            await asyncio.wait_for(download_started.wait(), 5)
                        else:
                            await asyncio.wait_for(first_task, 10)
                        if name == "two_recent_images":
                            second = await qq_event(adapter, group_id, group_id + 3, color="blue")
                            await asyncio.wait_for(scheduler.execute(second), 10)
                        silent_image = not endpoint.requests and not q.text_bubbles(captures)
                        if name in {"same_sender_batch", "different_sender_owns_batch"}:
                            ambient = await qq_event(adapter, group_id, group_id + 3, text="补充一句")
                            ambient_task = asyncio.create_task(scheduler.execute(ambient))
                            await asyncio.sleep(0.08)
                        else:
                            ambient_task = None
                        follow = await qq_event(adapter, group_id + int(name == "different_group"), group_id + 2,
                            sender=sender, color="blue" if current_image else None, text=QUESTION,
                            mention=not natural, quote=quote)
                        if name == "future_image":
                            follow.created_at = first.created_at - 0.5
                        endpoint.responses = ([{"role": "assistant", "content": '{"decision":"REPLY"}'}] if natural else [])
                        endpoint.responses.append({"role": "assistant", "content": ANSWER})
                        reply_task = asyncio.create_task(scheduler.execute(follow))
                        if late:
                            await asyncio.sleep(0.08)
                            finish_download.set()
                        tasks = [first_task, reply_task] + ([ambient_task] if ambient_task else [])
                        await asyncio.wait_for(asyncio.gather(*tasks), 15)
                        received = [images_in(req) for req in endpoint.requests]
                        cid = await context.conversation_manager.get_curr_conversation_id(follow.unified_msg_origin)
                        convo = await context.conversation_manager.get_conversation(follow.unified_msg_origin, cid)
                        history = convo.history if convo else "[]"
                        # Explicit current/quoted images retain their official history behavior.
                        saved = saved_turn(history)
                        saved_only_conversation = (QUESTION in ''.join(saved["user"]) and ANSWER in saved["assistant"]
                            and (current_image or quote or ('image_url' not in history and 'data:image/' not in history)))
                        same_transport = endpoint.requests and bool(endpoint.requests[-1].get("stream")) == streaming
                        ok = (silent_image and received == ([[], expected] if natural else [expected])
                              and q.text_bubbles(captures) == [ANSWER] and saved_only_conversation
                              and bool(same_transport) and not endpoint.responses)
                        if name == "without_text_batch_delay":
                            endpoint.requests.clear()
                            captures.clear()
                            endpoint.responses = [{"role": "assistant", "content": ANSWER}]
                            repeat = await qq_event(adapter, group_id, group_id + 3, text="另外说一句", mention=True)
                            same_window = 0 <= repeat.created_at - first.created_at <= 1
                            await asyncio.wait_for(scheduler.execute(repeat), 15)
                            no_reuse = same_window and [images_in(r) for r in endpoint.requests] == [[]]
                            ok = ok and no_reuse
                        else:
                            no_reuse = None
                        print("QQ_IMAGE_CASE " + json.dumps({"case": name, "stream": streaming,
                            "image_did_not_trigger": silent_image, "provider_images": received,
                            "no_history_attachment": saved_only_conversation, "no_reuse": no_reuse,
                            "ok": ok}), flush=True)
                        if not ok:
                            failures.append((name, streaming))
            finally:
                receiver.cancel()
                await asyncio.gather(receiver, return_exceptions=True)
    finally:
        if shio is not None:
            await shio.terminate()
        await provider.client.close()
        bot_task.cancel()
        await asyncio.gather(bot_task, return_exceptions=True)
        await server.cleanup()
        await q.db_helper.engine.dispose()
    assert not failures, failures
    print("QQ_IMAGE_FOLLOWUP_PASS", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
