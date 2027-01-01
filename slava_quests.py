"""Per-character bridge between the Slava worker and the three br_quest tasks."""
import math
from queue import Empty, SimpleQueue
import re
import struct
import time

from br_quest import BR_RPC_PICKED_UP_INTERACT, HELPER_ID, QUESTS, QuestBot, normalized
from story_gps import point, route_snapshot

ORDER = tuple(QUESTS)
SCREENS = {10, 13, 31, 39, 63, 181}


def public_text(value):
    """Keep the game account PIN out of the Telegram interface and status files."""
    text = str(value)
    if re.search(r"\b(?:pin|пин)\b", text, re.I):
        return "[данные игрового PIN скрыты]"
    return text


def helper_position(api, position):
    candidates = []
    for label in api.getall3dtextlabels().values():
        if (label.get("attached_player_id", 65535) != 65535
                or label.get("attached_vehicle_id", 65535) != 65535
                or not re.search(r"\bпомощник\b", normalized(label.get("text", "")))):
            continue
        target = point([label.get(k) for k in ("x", "y", "z")])
        if target and abs(target[2] - position[2]) < 6:
            # Text floats above the NPC. Keep the character on the ground.
            candidates.append((*target[:2], position[2]))
    return min(candidates, key=lambda p: math.dist(p, position), default=None)


class SlavaQuests:
    """Network callbacks only enqueue events. Movement and replies run on the worker."""

    def __init__(self, api, log, *, clock=time.monotonic):
        self.api, self.log, self.clock = api, log, clock
        self.events = SimpleQueue()
        self.bot = QuestBot(api.send_json, self._interact, api.sendchat, log, clock=clock)
        self.index = 0
        self.results = {}
        self.markers = {}
        self.helper = None
        self.move_id = self.destination = self.interacted = None
        self.interior = api.getbotinterior()
        self.next_scan = 0
        self.paused_at = None
        self.waiting = None
        self.ready_at = clock()

    def _interact(self, rpc, payload):
        if rpc != BR_RPC_PICKED_UP_INTERACT or payload != struct.pack("<i", HELPER_ID):
            raise ValueError("Unexpected quest interaction")
        return self.api.pickup_interact(HELPER_ID)

    @property
    def completed(self):
        return self.index == len(ORDER)

    def receive(self, screen, data):
        if screen in SCREENS:
            self.events.put((screen, data))

    def marker(self, key, xyz):
        self.events.put((key, point(xyz)))

    def stop_move(self):
        if self.move_id is not None:
            self.api.StopMoveToCoord(self.move_id)
        self.destination = self.move_id = None

    def _clear_path(self):
        self.stop_move()
        self.interacted = None
        self.markers.clear()
        self.next_scan = 0

    def pause(self, value):
        if value and self.paused_at is None:
            self.paused_at = self.clock()
            self.stop_move()
        elif not value and self.paused_at is not None:
            elapsed = self.clock() - self.paused_at
            self.paused_at = None
            self.bot.deadline += elapsed
            self.bot.accept_until += elapsed
            if self.bot.pending:
                self.bot.send_at += elapsed

    def _read_events(self):
        fresh_markers = {}
        while True:
            try:
                key, value = self.events.get_nowait()
            except Empty:
                break
            if isinstance(key, str):
                if value:
                    self.markers[key] = value
                    fresh_markers[key] = value
                else:
                    self.markers.pop(key, None)
                    fresh_markers.pop(key, None)
                continue
            before = self.bot.goal
            self.bot.on_ui(key, value)
            if self.bot.goal != before:
                self.stop_move()
                self.interacted = None
                if before:
                    # The server can send the new checkpoint just before its HUD label.
                    self.markers = fresh_markers
                fresh_markers = {}
                self.next_scan = 0
            if self.bot.result or self.bot.error:
                self.stop_move()

    def _target(self, position, helper):
        if helper and self.clock() >= self.next_scan:
            self.next_scan = self.clock() + 0.5
            current = helper_position(self.api, position)
            if current is not None:
                self.helper = current
        if helper and self.helper and self.interior == 0:
            return self.helper
        for key in ("checkpoint", "race"):
            if key in self.markers:
                return self.markers[key]
        options = set(self.markers.values())
        return options.pop() if len(options) == 1 else None

    def interact_here(self):
        """Explicit interaction from the player's card when there is no label."""
        if self.paused_at is not None or self.bot.error or self.bot.result:
            return False
        if self.bot.current is None and self.index == 0:
            if self.interior == 0:
                self.helper = point(self.api.getbotposition())
            self.bot.start("bank")
        elif self.bot.need_helper:
            self.bot.interact_helper()
        else:
            self.api.pickup_interact(HELPER_ID)
        return True

    def _walk(self, frozen):
        bot = self.bot
        helper = bot.current is None or bot.need_helper
        if bot.wanted or bot.pending or (not helper and not bot.goal):
            return
        if (frozen is True or self.api.getbotsyncstate() != "onfoot"
                or bot.bank_step in ("name", "complete")
                or (bot.shop_buying and not helper and not bot.shop_confirmed)):
            self.stop_move()
            return
        position = point(self.api.getbotposition())
        if not position:
            return
        target = self._target(position, helper)
        if not target:
            self.stop_move()
            self.waiting = ("Жду метку или надпись «Помощник». Если уже рядом, нажмите «Взаимодействие»."
                            if helper else "Жду метку задания от сервера")
            return
        if self.destination and math.dist(self.destination, target) > 0.5:
            self.stop_move()
        if math.dist(position, target) > (1.5 if helper else 0.8):
            if self.api.getbottargetposition() is None:
                self.move_id = self.api.MoveToCoord(*target, mode="walk", randomization=0,
                                                     completion_distance=0.5, stop_on_dialog=True)
                self.destination = target
            self.waiting = "Иду к Помощнику" if helper else "Иду к метке задания"
            return
        self.stop_move()
        if self.api.getbottargetposition() is not None:
            return
        key = (bot.goal, target, self.interior)
        if self.interacted == key:
            return
        self.interacted = key
        if helper and self.interior == 0:
            self.helper = target
            self.interact_here()
        elif bot.bank_step == "menu" or bot.shop and not bot.shop_confirmed:
            self.api.pickup_interact(HELPER_ID)
            bot.note("У метки · жду окно взаимодействия")

    def tick(self, frozen=False):
        if self.completed or self.bot.error or self.paused_at is not None or not self.api.session.connected:
            return
        self.waiting = None
        if self.interior != self.api.getbotinterior():
            self.interior = self.api.getbotinterior()
            self._clear_path()
        self._read_events()
        bot = self.bot
        bot.tick()
        if bot.error:
            self.stop_move()
            return
        if bot.result:
            if not bot.pending:
                self.results[QUESTS[bot.current]] = bot.result
                self.index += 1
                self._clear_path()
                self.ready_at = self.clock() + 0.5
                if not self.completed:
                    bot.reset()
            return
        if self.clock() < self.ready_at:
            return
        if self.index and bot.current is None:
            bot.start(ORDER[self.index])
        else:
            self._walk(frozen)

    def snapshot(self):
        key = ORDER[min(self.index, len(ORDER) - 1)]
        action = self.waiting or self.bot.action
        if self.paused_at is not None:
            action = "Пауза квестов"
        if self.completed:
            action = "Все три задания подтверждены"
        return dict(stage=min(self.index + 1, len(ORDER)), total=len(ORDER),
                    title=QUESTS[key].capitalize(), goal=self.bot.goal,
                    action=action, completed=self.completed, results=dict(self.results),
                    blocked=self.bot.error, paused=self.paused_at is not None)

    def route(self):
        if self.destination:
            return route_snapshot("quest", [self.destination], 0, self.destination, self.api.getbotposition())
