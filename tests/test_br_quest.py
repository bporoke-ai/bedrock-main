"""Offline checks for the supplied br_quest flow, including real PyRakBR dispatch."""
import json
import os
from pathlib import Path
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import main
import rakbot
from br_quest import QUESTS, QuestBot, pack_ui, unpack_ui
from slava_quests import SlavaQuests, public_text
from story_log import format_story_log

ENGINE = Path(os.environ.get("RAKBOT_TEST_ENGINE", rakbot.ENGINE))
MENU = ("{ff8800}1. Банковские услуги\tДоступно\n"
        "2. Покупка скина\tНе выполнено\n3. Шоппинг\tДоступно")
NPC = {"n": "Помощник", "b": [{"bk": 0, "bn": "Продолжить"}]}
REWARD = {"o": 1, "h": "Задание выполнено"}


class QuestTests(unittest.TestCase):
    def setUp(self):
        self.now = 10
        self.api = Mock()
        self.api.session.connected = True
        self.api.getbotposition.return_value = (10, 10, 2)
        self.api.getbotinterior.return_value = 0
        self.api.getbottargetposition.return_value = None
        self.api.getbotsyncstate.return_value = "onfoot"
        self.api.getall3dtextlabels.return_value = {1: dict(text="{ffff00}Помощник", x=10, y=10, z=3)}
        self.api.MoveToCoord.return_value = 12
        self.log = []
        self.run = SlavaQuests(self.api, self.log.append, clock=lambda: self.now)
        self.bot = self.run.bot

    def tick(self, dt=0):
        self.now += dt
        self.run.tick()

    def screen(self, screen, **data):
        self.run.receive(screen, data)
        self.tick()

    def select(self, index):
        self.screen(10, c="Квесты", s=MENU)
        self.tick(.2)
        gui, reply = self.api.send_json.call_args.args
        self.assertEqual((gui, reply["l"], reply["r"]), (10, index, 1))

    def submit(self):
        self.screen(39, o=1, mq="Вернуться к Помощнику")
        self.screen(63, **NPC)
        self.tick(1.6)
        self.api.send_json.assert_called_with(63, {"bk": 0})
        self.screen(31, **REWARD)
        self.assertFalse(self.run.completed)
        self.tick(.9)
        self.api.send_json.assert_called_with(31, {"c": 1})
        self.tick(.6)

    def test_full_chain_and_delays(self):
        self.tick()
        self.api.pickup_interact.assert_called_once_with(18)
        self.screen(31, **REWARD)
        self.assertEqual(self.run.index, 0)
        self.select(0)
        self.screen(63, n="Другой NPC", b=NPC["b"])
        self.assertFalse(self.bot.pending)
        for _ in range(2):
            self.screen(63, **NPC)
            self.screen(63, **NPC)
            self.assertEqual(len(self.bot.pending), 1)
            self.tick(1.6)
            self.api.send_json.assert_called_with(63, {"bk": 0})
        self.screen(63, **NPC)
        self.assertFalse(self.bot.pending)
        self.screen(39, o=1, mq="Открыть счёт в банке")
        self.screen(10, c="Банк", s="Баланс\n{ffffff}Открыть новый счет")
        self.tick(.2)
        self.api.send_json.assert_called_with(10, {"r": 1, "i": "{ffffff}Открыть новый счет", "l": 1})
        self.screen(10, c="Создание счёта")
        self.tick(.2)
        self.assertRegex(self.api.send_json.call_args.args[1]["i"], "^[a-zA-Z0-9]{4,6}$")
        self.screen(10, c="Счёт создан", s="{ffffff}PIN-код от счета: 9137")
        self.tick(.2)
        self.assertEqual(self.bot.bank_pin, "9137")
        self.assertNotIn("9137", str(self.run.snapshot()) + str(self.log) + public_text("PIN-код от счета: 9137"))
        self.submit()
        self.api.sendchat.assert_called_once_with("/quest")
        self.select(1)
        self.screen(39, o=1, mq="Посетить магазин одежды")
        self.screen(39, o=1, mq="Купить одежду")
        for _ in range(2):
            self.screen(181, o=1)
        self.tick(.2)
        self.api.send_json.assert_called_with(181, {"cmd": 2})
        self.screen(10, c="Магазин одежды")
        self.tick(.8)
        self.api.send_json.assert_called_with(10, {"r": 1, "i": "", "l": -1})
        self.screen(13, i="Поздравляем с покупкой новой одежды")
        self.screen(181, o=1)
        self.assertFalse(self.bot.pending)
        self.submit()
        self.select(2)
        self.screen(31, **REWARD)
        self.assertFalse(self.run.completed)
        self.screen(39, o=1, mq="Купить товар в магазине аксессуаров")
        self.screen(181, o=1)
        self.api.send_json.reset_mock()
        for _ in range(15):
            self.tick(.19)
        self.assertEqual([call.args for call in self.api.send_json.call_args_list],
                         [(181, {"cmd": 1, "direct": 1})] * 15)
        self.tick(.70)
        self.api.send_json.assert_called_with(181, {"cmd": 2})
        self.screen(13, i="Новый аксессуар добавлен")
        self.submit()
        self.assertTrue(self.run.completed)
        self.assertEqual(list(self.run.results), list(QUESTS.values()))
        self.assertEqual(self.api.sendchat.call_count, 2)

    def test_packet_codec_and_unavailable(self):
        payload = pack_ui(10, {"c": "Квесты", "s": MENU.replace("Доступно", "Недоступно")})
        self.assertEqual(unpack_ui(payload)[0], 10)
        for broken in (payload[:-1], payload[:3], b"\0" * 7, b"\x01\x00\x02\0\0\0[]"):
            self.assertEqual(unpack_ui(broken), (None, None))
        self.tick()
        self.bot.on_ui_packet(payload)
        self.assertIn("Недоступно", self.run.snapshot()["blocked"])
        self.assertFalse(self.run.completed)
        self.api.send_json.assert_not_called()

    def test_closed_shop_cancels_pending_purchase(self):
        self.bot.start("shop")
        self.select(2)
        self.screen(39, o=1, mq="Купить аксессуар")
        self.screen(181, o=1)
        self.api.send_json.reset_mock()
        self.tick(.2)
        self.screen(181, c=1)
        for _ in range(20):
            self.tick(1)
        self.assertEqual(self.api.send_json.call_count, 1)
        self.assertFalse(self.run.completed)

    def test_lost_connection_pause_and_deadline(self):
        self.tick()
        self.run.pause(True)
        self.tick(20)
        self.run.pause(False)
        self.tick()
        self.assertFalse(self.bot.error)
        self.api.session.connected = False
        self.screen(10, c="Квесты", s=MENU)
        self.tick(12)
        self.api.send_json.assert_not_called()
        self.api.session.connected = True
        self.tick()
        self.assertTrue(self.bot.error)
        self.assertFalse(self.run.completed)

    def test_missing_and_ambiguous_marker_then_fresh_target(self):
        self.api.getall3dtextlabels.return_value = {5: dict(text="Дядя Слава", x=10, y=10, z=3)}
        self.run.marker("icon:1", [25, 30, 2])
        self.run.marker("icon:2", [20, 40, 2])
        self.tick()
        self.api.pickup_interact.assert_not_called()
        self.api.MoveToCoord.assert_not_called()
        self.run.marker("checkpoint", [20, 25, 2])
        self.tick()
        self.assertEqual(self.api.MoveToCoord.call_args.args, (20, 25, 2))
        self.run.marker("checkpoint", None)
        self.tick()
        self.api.StopMoveToCoord.assert_called_once_with(12)
        self.assertIn("Помощник", self.run.snapshot()["action"])

    def test_stale_menu_does_not_finish_next_quest(self):
        self.tick()
        self.screen(10, c="Квесты", s=MENU.replace("Доступно", "Выполнено"))
        self.tick(.3)
        self.tick(.6)
        self.screen(31, **REWARD)
        self.assertEqual(self.run.index, 1)
        self.tick(11)
        self.assertTrue(self.bot.error)
        self.assertFalse(self.run.completed)

    def test_standalone_rpc_and_bank_state_is_per_character(self):
        rpc = Mock()
        other = QuestBot(Mock(), rpc, Mock(), self.log.append)
        other.start("bank")
        rpc.assert_called_once_with(413, struct.pack("<i", 18))
        self.assertIsNone(self.bot.wanted)

    def test_queue_requires_three_confirmations(self):
        details = dict(story_reward={"amount": 20000}, tutorial="completed",
                       story_progress={"completed": True})
        entry = dict(quest_mode="after", process=SimpleNamespace(status_snapshot=details))
        self.assertTrue(main.story_account_completed({"process": entry["process"]}))
        self.assertFalse(main.story_account_completed(entry))
        details["post_quests"] = self.run.snapshot()
        self.assertFalse(main.story_account_completed(entry))
        self.assertIn("/quest 1/3", main.tutorial_summary(details, True))
        details["post_quests"]["completed"] = True
        self.assertTrue(main.story_account_completed(entry))
        self.assertIn("Все три задания", format_story_log(1, {"nick": "Test_User"}, details, False))


class TelegramTests(unittest.IsolatedAsyncioTestCase):
    async def test_buttons_reuse_launch_and_keep_old_mode(self):
        buttons = {b.callback_data for row in main.menu().inline_keyboard for b in row}
        self.assertIn("mode:slava_quest", buttons)
        self.assertIn("mode:slava", buttons)
        self.assertIn("mode:slava_reg", buttons)
        ctx = SimpleNamespace(user_data={}, bot_data={}, args=[])
        chat = SimpleNamespace(type="private", send_message=AsyncMock())
        msg = SimpleNamespace(text="", delete=AsyncMock())
        update = SimpleNamespace(effective_user=SimpleNamespace(id=42), effective_message=msg,
                                 effective_chat=chat, message=msg, callback_query=None)

        async def click(action):
            update.callback_query = SimpleNamespace(data=action, answer=AsyncMock())
            await main.button_callback(update, ctx)
            update.callback_query = None

        with (patch.dict(os.environ, {"BOT_OWNER_ID": "42"}, clear=True),
              patch.object(main, "show_screen", AsyncMock()) as screen,
              patch.object(main, "proxy_enabled", return_value=False),
              patch.object(main, "run_batch", AsyncMock()) as run):
            await click("mode:slava_quest")
            buttons = {b.callback_data for row in screen.call_args.kwargs["reply_markup"].inline_keyboard for b in row}
            self.assertIn("quests:slava_reg", buttons)
            self.assertIn("quests:slava", buttons)
            self.assertIn("quests:only", buttons)
            for option, kind, expected in (("slava_reg", "existing", "after"),
                                            ("slava", "auto", "after"), ("only", "existing", "only")):
                await click("quests:" + option)
                for value in ("80.66.82.19:7030", "1" if kind == "auto" else "Sample_User: example-pass"):
                    msg.text = value
                    await main.receive_text(update, ctx)
                await ctx.bot_data["launch_task"]
                self.assertEqual(run.await_args.args[4], kind)
                self.assertEqual(run.await_args.kwargs["quest_mode"], expected)
                self.assertTrue(run.await_args.kwargs["sequential_finish"])
            await click("mode:slava")
            self.assertNotIn("quest_mode", ctx.user_data)

    async def test_report_excludes_incomplete_and_existing_logins(self):
        progress = SimpleNamespace(chat=SimpleNamespace(type="private"), reply_document=AsyncMock())
        entries = {}
        for nick, done in [("Done_One", True), ("Still_Playing", False)]:
            status = dict(story_reward={"amount": 20000},
                          post_quests=dict(completed=done, results={q: "готово" for q in QUESTS}))
            entries[nick] = dict(nick=nick, mode="existing", quest_mode="after", password="private",
                                 process=SimpleNamespace(status_snapshot=status))
        await main.send_story_batch_report(progress, entries, "192.0.2.1", 7777)
        data = json.loads(progress.reply_document.await_args.kwargs["document"].getvalue())
        self.assertEqual([a["nick"] for a in data], ["Done_One"])
        self.assertNotIn("password", data[0])
        self.assertEqual(len(data[0]["quests"]), 3)


@unittest.skipUnless((ENGINE / "bot.py").exists(), "cached PyRakBR required")
class WorkerTests(unittest.TestCase):
    def play(self, mode):
        from slava_worker import worker
        headless = rakbot.ensure_engine_runtime(ENGINE)
        from samp.api import BotAPI
        from samp.interfaces import build_json_packet, parse_json_payload
        from samp.packets import PacketBuilder
        from slava_source.scripts.tutorial import GOALS

        ticks = 0
        client = None
        handle = rakbot.BotProcessHandle()
        snapshots, commands, purchases = [], [], []
        selected = None
        bank_stage = 0
        switches = 0

        def ui(gui, **data):
            client.handler._handle_by_type(parse_json_payload(build_json_packet(gui, data)[1:]))

        def connect(api):
            nonlocal client
            client = api.session
            client.connected = True
            client._init_game_received.set()
            client.registration.status = lambda: {"state": "authenticated"}
            client._sender = Mock()
            client.sync.start()
            player = client.players.bot
            player.set_onfoot()
            player.update_position(10, 10, 2)
            client._emit_callback("onSpawn")
            client._emit_callback("OnSetPosition", 10, 10, 2)
            client.stream._handle_label_create(dict(label_id=5, x=10, y=10, z=3, text="Помощник"))
            if mode != "only":
                ui(39, o=1, mq=GOALS[-1])
                ui(13, o=1, i="Получено 20.000 ₽")
            return True

        def step(_):
            nonlocal ticks, selected, bank_stage, switches
            ticks += 1
            if ticks > 160:
                handle.terminate()
                return
            snapshots.append(json.loads(profile.with_name("status.json").read_text()))
            if ticks == 3 and mode != "only":
                client._emit_callback("OnSetMoney", 20000)
            for call in client._sender.send.call_args_list:
                raw = call.args[0]
                if raw == PacketBuilder.rpc_build("picked_up_interact", 18):
                    if selected is None:
                        ui(10, c="Квесты", s=MENU)
                    else:
                        ui(31, **REWARD)
                elif raw == PacketBuilder.rpc_build("server_command", "/quest"):
                    commands.append("/quest")
                    ui(10, c="Квесты", s=MENU)
                elif raw[:1] == b"\x1b":
                    packet = parse_json_payload(raw[1:])
                    gui, data = packet["interface_id"], packet["json"]
                    if gui == 10 and data["l"] >= 0 and "Открыть" not in data["i"]:
                        selected = data["l"]
                        if selected == 0:
                            ui(39, o=1, mq="Открыть счёт в банке")
                            ui(10, c="Банк", s="{ffffff}Открыть новый счет")
                        else:
                            ui(39, o=1, mq="Купить одежду" if selected == 1 else "Купить товар в магазине аксессуаров")
                            ui(181, o=1)
                    elif gui == 10 and selected == 0:
                        bank_stage += 1
                        if bank_stage == 1:
                            ui(10, c="Создание счета")
                        elif bank_stage == 2:
                            ui(10, c="Счет создан", s="{ffffff}PIN-код от счета: 9137")
                        elif bank_stage == 3:
                            ui(39, o=1, mq="Вернуться к Помощнику")
                    elif gui == 181 and data.get("cmd") == 1:
                        switches += 1
                    elif gui == 181 and data.get("cmd") == 2:
                        purchases.append(selected)
                        ui(13, i="Поздравляем с покупкой новой одежды" if selected == 1
                           else "Новый аксессуар добавлен")
                        ui(39, o=1, mq="Вернуться к Помощнику")
            client._sender.reset_mock()

        with (tempfile.TemporaryDirectory() as directory,
              patch.object(BotAPI, "connect", connect),
              patch.object(headless, "_load_scripts"), patch.object(headless, "close"),
              patch("time.monotonic", new=lambda: 100 + ticks * 0.2),
              patch.object(handle, "wait_loop", step),
              patch("socket.socket.connect", side_effect=AssertionError),
              patch("socket.socket.sendto", side_effect=AssertionError)):
            profile = Path(directory) / "account.json"
            profile.write_text(json.dumps(dict(ip="192.0.2.1", port=7777, nick="Test_Player", password="test-pass")))
            result = worker(profile, "existing", engine=ENGINE, source_story=True, handle=handle, quest_mode=mode)
            final = json.loads(profile.with_name("status.json").read_text())
        self.assertEqual((result, final["tutorial"]), (0, "completed"),
                         (final["failure"], final["post_quests"], final["tutorial_trace"][-12:]))
        self.assertNotIn("9137", json.dumps(snapshots + [final]))
        if mode is None:
            self.assertFalse(commands)
            self.assertIsNone(final["post_quests"])
            return
        if mode == "after":
            self.assertTrue(any(s["story_reward"] and s["tutorial"] != "completed" for s in snapshots))
            self.assertTrue(all(not s["post_quests"] for s in snapshots[:3]))
        self.assertTrue(all(s["tutorial"] != "completed" for s in snapshots))
        self.assertTrue(final["post_quests"]["completed"])
        self.assertEqual(list(final["post_quests"]["results"]), list(QUESTS.values()))
        self.assertEqual((commands, purchases, switches), (["/quest", "/quest"], [1, 2], 15))

    def test_existing_mode_still_stops_at_gift(self):
        self.play(None)

    def test_from_confirmed_gift_through_all_three_tasks(self):
        self.play("after")

    def test_quests_only_without_a_second_tutorial(self):
        self.play("only")


if __name__ == "__main__":
    unittest.main()
