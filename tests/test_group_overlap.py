import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
import unittest

from test_r36_ambient_batching import MAIN, SCOPE, _Inbound, _plugin, _close_window


class Inbound(_Inbound):
    def __init__(self, number, **kwargs):
        super().__init__(str(number), "消息" + str(number), **kwargs)
        self.result = SimpleNamespace(
            chain=[MAIN.Plain(self._text)], result_content_type=MAIN.ResultContentType.LLM_RESULT
        )
        self.stopped = False

    def get_result(self):
        return self.result

    def stop_event(self):
        self.stopped = True

    def clear_result(self):
        self.result = None

    def final(self):
        self.set_extra(MAIN.SYS001_FINAL_AGENT_OBSERVATION_EXTRA,
                       MAIN.FinalAgentObservation("final_text", object()))


class GroupOverlap(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.plugin = _plugin()
        self.plugin.config["sys001"]["group"]["continuous_window_seconds"] = 5
        self.tasks = []

    def start(self, event):
        async def request():
            return [r async for r in self.plugin.request_event_bound_reply(event)]
        task = asyncio.create_task(request())
        self.tasks.append(task)
        return task

    async def asyncTearDown(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def waiting(self, count):
        for _ in range(100):
            state = self.plugin._batch_scopes.get(SCOPE)
            if state and len(state.waiting) == count:
                return state
            await asyncio.sleep(0)
        self.fail("batch not admitted")

    async def close_window(self):
        await _close_window(self.plugin)
        self.plugin._batch_scopes[SCOPE].wakeup = asyncio.Event()

    async def admit(self, event):
        task = self.start(event)
        await self.waiting(1)
        await self.close_window()
        self.assertEqual(len(await asyncio.wait_for(task, 0.5)), 1)

    async def test_window_decreases_and_resets_on_next_batch(self):
        for number, expected in enumerate([3, 2, 1, 1], 1):
            item = Inbound(number)
            self.start(item)
            state = await self.waiting(number)
            self.assertAlmostEqual(state.waiting_deadline - asyncio.get_running_loop().time(),
                                   expected, delta=0.15)
        await self.close_window()
        await asyncio.gather(*self.tasks)
        await self.plugin.record_standard_send(item)
        self.start(Inbound(5))
        state = await self.waiting(1)
        self.assertAlmostEqual(state.waiting_deadline - asyncio.get_running_loop().time(),
                               3, delta=0.15)

    async def test_next_request_can_prepare_but_not_send_before_previous_image(self):
        a, b = Inbound(1), Inbound(2)
        await self.admit(a)
        waiting = self.start(b)
        await self.waiting(1)
        await self.close_window()
        await self.plugin.guard_agent_result(a)
        await asyncio.sleep(0)
        self.assertFalse(waiting.done())
        a.result.chain = [MAIN.Image(file="fixture.png")]
        a.set_extra(MAIN.SYS001_FINAL_AGENT_OBSERVATION_EXTRA,
                    MAIN.FinalAgentObservation("final_image", SimpleNamespace(completion_text="")))
        await self.plugin.guard_agent_result(a)
        await self.plugin.guard_agent_result(a)
        self.assertEqual(len(await asyncio.wait_for(waiting, 0.5)), 1)
        b.final()
        ready = asyncio.create_task(self.plugin.guard_agent_result(b))
        self.tasks.append(ready)
        await asyncio.sleep(0)
        self.assertFalse(ready.done())
        await self.plugin.record_standard_send(a)
        await asyncio.wait_for(ready, 0.5)
        self.assertFalse(b.stopped)
        await self.plugin.record_standard_send(b)
        self.assertNotIn(SCOPE, self.plugin._batch_scopes)

    async def test_cancel_previous_delivery_unblocks_next(self):
        a, b = Inbound(1), Inbound(2)
        await self.admit(a)
        a.final()
        await self.plugin.guard_agent_result(a)
        await self.admit(b)
        b.final()
        ready = asyncio.create_task(self.plugin.guard_agent_result(b))
        self.tasks.append(ready)
        await asyncio.sleep(0)
        self.assertFalse(ready.done())
        self.plugin._retire_batch_event(a)
        await asyncio.wait_for(ready, 0.5)
        await self.plugin.record_standard_send(b)
        self.assertFalse(self.plugin._batch_scopes)

    async def test_sender_change_does_not_shorten_another_persons_window(self):
        a, b = Inbound(1), Inbound(2)
        b.get_sender_id = lambda: "203"
        self.start(a)
        await self.waiting(1)
        self.start(b)
        state = await self.waiting(2)
        self.assertAlmostEqual(state.waiting[-1].wait_until - asyncio.get_running_loop().time(),
                               3, delta=0.15)
        self.assertEqual(state.waiting_deadline, state.waiting[0].wait_until)

    async def test_disabled_window_and_duplicate_ids_keep_delivery_fence_until_reload(self):
        self.plugin.config["sys001"]["group"]["continuous_window_enabled"] = False
        a, b = Inbound(2), Inbound(2)
        self.assertEqual(len(await asyncio.wait_for(self.start(a), 0.4)), 1)
        a.final()
        await self.plugin.guard_agent_result(a)
        self.assertEqual(len(await asyncio.wait_for(self.start(b), 0.4)), 1)
        b.final()
        blocked = asyncio.create_task(self.plugin.guard_agent_result(b))
        self.tasks.append(blocked)
        await asyncio.sleep(0)
        self.assertFalse(blocked.done())
        self.plugin._close_reply_work()
        await asyncio.wait_for(blocked, 0.4)
        self.assertTrue(b.stopped)
        self.assertIsNone(b.result)

    async def test_natural_decision_overlaps_send_but_cooldown_applies_after_delivery(self):
        self.plugin = _plugin(natural=True)
        self.plugin.config["sys001"]["group"]["natural_reply_cooldown_seconds"] = 45
        self.plugin._decide_natural_participation = AsyncMock(return_value="REPLY")
        self.plugin._persist_natural_state = AsyncMock(return_value=True)
        self.plugin._natural_gate_allows = AsyncMock(side_effect=[True, True, False])
        a, b = Inbound(5, directed=False), Inbound(6, directed=False)
        await self.admit(a)
        a.final()
        a.set_extra("shio.sys001.natural_reply_pending", {
            "scope": SCOPE, "generation": a.get_extra("shio.sys001.generation"),
            "message_id": "5", "final_text": "测试"
        })
        await self.plugin.guard_agent_result(a)
        second = self.start(b)
        await self.waiting(1)
        await self.close_window()
        for _ in range(50):
            if self.plugin._decide_natural_participation.await_count == 2:
                break
            await asyncio.sleep(0)
        self.assertEqual(self.plugin._decide_natural_participation.await_count, 2)
        self.assertFalse(second.done())
        await self.plugin.record_standard_send(a)
        self.assertEqual(await asyncio.wait_for(second, 0.4), [])
        self.plugin._persist_natural_state.assert_awaited_once()
        self.assertFalse(self.plugin._batch_scopes)
