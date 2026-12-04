from threading import Event
from time import sleep
from unittest import TestCase
from unittest.mock import patch

from event_coordination.bot.model import Reply
from event_coordination.bot.telegram import TelegramError, TickScheduler, poll
from event_coordination.chats.reminders import chain_ticks


class DummyAssistant:
    def handle(self, incoming):
        return Reply("ok")


class SequenceClient:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def call(self, method, params=None, *, timeout=15):
        self.calls.append((method, params or {}, timeout))
        if method != "getUpdates":
            return True
        if not self.outcomes:
            raise TelegramError(401)
        item = self.outcomes.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class BackgroundTickTest(TestCase):
    def run_poll(self, client, tick, wait=0.02):
        with patch("event_coordination.bot.telegram.sleep", lambda _seconds: None):
            with self.assertRaises(TelegramError) as caught:
                poll(client, DummyAssistant(), 10, tick=tick, tick_wait=wait)
        self.assertEqual(caught.exception.status, 401)

    def test_tick_runs_when_get_updates_returns_429(self):
        seen = Event()
        client = SequenceClient([TelegramError(429, retry_after=0), TelegramError(401)])
        self.run_poll(client, seen.set)
        self.assertTrue(seen.is_set())
        self.assertGreaterEqual(sum(name == "getUpdates" for name, *_ in client.calls), 1)

    def test_tick_runs_when_get_updates_returns_500(self):
        seen = Event()
        client = SequenceClient([TelegramError(500), TelegramError(401)])
        self.run_poll(client, seen.set)
        self.assertTrue(seen.is_set())

    def test_tick_runs_on_network_polling_error(self):
        seen = Event()
        client = SequenceClient([TelegramError(0), TelegramError(401)])
        self.run_poll(client, seen.set)
        self.assertTrue(seen.is_set())

    def test_successful_polling_still_delivers_and_ticks(self):
        seen = Event()
        client = SequenceClient([[], TelegramError(401)])
        self.run_poll(client, seen.set)
        self.assertTrue(seen.is_set())
        self.assertEqual(client.calls[0][0], "getUpdates")

    def test_tick_error_does_not_stop_polling(self):
        client = SequenceClient([[], [], TelegramError(401)])

        def boom():
            raise RuntimeError("tick exploded")

        self.run_poll(client, boom)
        self.assertGreaterEqual(sum(name == "getUpdates" for name, *_ in client.calls), 2)

    def test_one_tick_step_error_does_not_block_the_rest(self):
        seen = []

        def fail():
            seen.append("fail")
            raise RuntimeError("step")

        chain_ticks(fail, lambda: seen.append("ok"))()
        self.assertEqual(seen, ["fail", "ok"])

    def test_overlapping_ticks_are_skipped(self):
        started = Event()
        release = Event()
        running = []

        def tick():
            running.append(1)
            started.set()
            release.wait(timeout=2)

        scheduler = TickScheduler(tick, wait=0.02).start()
        self.assertTrue(started.wait(timeout=2))
        sleep(0.08)
        self.assertEqual(running, [1])
        release.set()
        scheduler.stop()
        self.assertFalse(scheduler.alive)

    def test_long_tick_does_not_start_another_in_parallel(self):
        busy = Event()
        concurrent = []

        def tick():
            if not busy.wait(timeout=0):
                busy.set()
                sleep(0.08)
                busy.clear()
            else:
                concurrent.append(1)

        scheduler = TickScheduler(tick, wait=0.02).start()
        sleep(0.05)
        scheduler.stop()
        self.assertEqual(concurrent, [])

    def test_stop_ends_background_work(self):
        ticks = []
        scheduler = TickScheduler(lambda: ticks.append(1), wait=0.02).start()
        self.assertTrue(scheduler.alive)
        sleep(0.05)
        scheduler.stop()
        self.assertFalse(scheduler.alive)
        frozen = list(ticks)
        sleep(0.06)
        self.assertEqual(ticks, frozen)
        self.assertGreaterEqual(len(frozen), 1)
