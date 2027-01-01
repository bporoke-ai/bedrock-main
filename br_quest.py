"""Логика br_quest для одного персонажа. Все отправки выполняет цикл клиента."""
from collections import deque
import json
import re
import secrets
import string
import struct
import time

BR_RPC_PICKED_UP_INTERACT = 413
HELPER_ID = 18
QUESTS = {"bank": "банковские услуги", "skin": "покупка скина", "shop": "шоппинг"}


def clean(text):
    return re.sub(r"\{[0-9a-fA-F]{6}\}", "", str(text)).strip()


def normalized(text):
    return " ".join(clean(text).casefold().replace("ё", "е").split()).rstrip(".!")


def pack_ui(screen, data):
    """Тело UI-пакета: uint16 экран, uint32 длина, JSON."""
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return struct.pack("<HI", screen, len(raw)) + raw


def unpack_ui(payload):
    if len(payload) < 6:
        return None, None
    screen, size = struct.unpack_from("<HI", payload)
    if size > len(payload) - 6:
        return None, None
    try:
        data = json.loads(payload[6:6 + size].decode("utf-8"))
    except (ValueError, RecursionError):
        return None, None
    return (screen, data) if isinstance(data, dict) else (None, None)


class QuestBot:
    def __init__(self, send_ui, send_rpc, send_command, log=print, *, clock=time.monotonic):
        self.send_ui_now = send_ui
        self.send_rpc = send_rpc
        self.send_command = send_command
        self.log, self.clock = log, clock
        self.reset()

    def reset(self):
        self.done = set()
        self.current = None
        self.pending = deque()
        self.wanted = None
        self.deadline = 0.0
        self.accept_left = 0
        self.accept_until = 0.0
        self.bank_step = self.bank_name = self.bank_pin = None
        self.shop = None
        self.shop_confirmed = self.shop_buying = self.shop_dialog_sent = False
        self.purchase_sent = False
        self.need_helper = False
        self.goal = self.error = self.result = None
        self.action = "Жду Помощника"

    def note(self, message):
        self.action = message
        self.log(f"[QUEST] {message}")

    def fail(self, reason):
        self.pending.clear()
        self.error = reason
        self.note(reason)

    def send_ui(self, screen, data, delay=0.15):
        # Relative delays keep the 15 shop changes spaced even after a pause.
        self.pending.append((delay, screen, data))
        if len(self.pending) == 1:
            self.send_at = self.clock() + delay

    def tick(self):
        if self.error:
            return
        now = self.clock()
        if self.wanted and now > self.deadline:
            self.fail(f"Меню «Квесты» не открылось за 10 с · {self.wanted}")
            return
        if self.pending and now >= self.send_at:
            _, screen, data = self.pending.popleft()
            if self.send_ui_now(screen, data) is False:
                self.fail(f"Не удалось отправить ответ в окно {screen}")
                return
            if screen == 181 and data.get("cmd") == 2:
                self.purchase_sent = True
            if self.pending:
                self.send_at = now + self.pending[0][0]

    def start(self, quest):
        """Запускать bank у Помощника, skin и shop через /quest."""
        done = self.done
        self.reset()
        self.done = done
        self.current = quest
        self.wanted = QUESTS[quest]
        self.deadline = self.clock() + 10
        self.note(f"Жду меню · {self.wanted}")
        if quest == "bank":
            self.interact_helper()
        elif self.send_command("/quest") is False:
            self.fail("Не удалось отправить /quest")

    def interact_helper(self):
        if self.send_rpc(BR_RPC_PICKED_UP_INTERACT, struct.pack("<i", HELPER_ID)) is False:
            self.fail("Помощник · не удалось отправить взаимодействие")
        elif self.need_helper:
            self.accept_left, self.accept_until = 2, self.clock() + 12
            self.note("Помощник · жду подтверждения сдачи задания")

    def finish(self, result):
        self.result = result
        self.done.add(QUESTS[self.current])
        self.pending.clear()
        self.accept_left = 0
        self.need_helper = False
        self.shop = None
        self.note(f"{QUESTS[self.current].capitalize()} · {result}")

    def on_ui_packet(self, payload):
        self.on_ui(*unpack_ui(payload))

    def on_ui(self, screen, data):
        if self.current is None or self.error or self.result or not isinstance(data, dict):
            return
        if screen == 10 and isinstance(data.get("c"), str):
            self.on_dialog(clean(data["c"]), str(data.get("s", "")))
        elif self.wanted:
            return  # Ignore stale rewards and HUD updates from the previous task.
        elif screen == 39 and data.get("o") == 1:
            self.on_goal(clean(data.get("mq") or ""))
        elif (screen == 31 and data.get("o") != 0 and data.get("c") != 1
              and normalized(data.get("h")) == "задание выполнено"
              and (self.need_helper or self.shop_confirmed or self.purchase_sent or self.bank_step == "created")):
            self.finish("награда получена")
            self.send_ui(31, {"c": 1}, delay=0.8)
        elif screen == 13 and self.shop:
            text = normalized(data.get("i", ""))
            if (self.shop == "одежды" and "покупкой новой одежды" in text
                    or self.shop == "аксессуаров" and "новый аксессуар добавлен" in text):
                self.shop_confirmed = True
                self.pending.clear()
                self.note("Покупка подтверждена")
        elif screen == 63 and data.get("c") != 1:
            self.on_npc(data)
        elif screen == 181 and self.shop:
            if data.get("o") == 0 or data.get("c") == 1:
                if any(gui == 181 for _, gui, _ in self.pending):
                    self.pending.clear()
                    self.note("Магазин закрыт · жду подтверждения покупки")
            else:
                self.buy()

    def on_goal(self, goal):
        low = normalized(goal)
        if not low or low == normalized(self.goal or ""):
            return
        self.goal = goal[:200]
        self.note(f"Цель · {self.goal}")
        self.accept_left = 0
        self.pending = deque(item for item in self.pending if item[1] != 63)
        self.need_helper = "вернуться к помощнику" in low
        if self.need_helper:
            self.shop = None
            self.pending = deque(item for item in self.pending if item[1] == 10)
            return
        if self.current == "bank":
            if "открыть счет в банке" in low and self.bank_step is None:
                self.bank_step = "menu"
            return
        kind = None
        if re.search(r"магазин\w* одежды|купить одежду", low):
            kind = "одежды"
        elif re.search(r"магазин\w* аксессуаров|купить аксессуар", low):
            kind = "аксессуаров"
        if kind and kind != self.shop:
            self.pending = deque(item for item in self.pending if item[1] != 181)
            self.shop = kind
            self.purchase_sent = False
            self.shop_confirmed = self.shop_buying = self.shop_dialog_sent = False

    def on_dialog(self, title, info):
        low = normalized(title)
        if self.wanted and "квесты" in low:
            self.pick_quest(info)
        elif self.bank_step:
            self.bank_dialog(low, info)
        elif (self.shop and not self.shop_confirmed and not self.shop_dialog_sent
              and f"магазин {self.shop}" in low):
            self.send_ui(10, {"r": 1, "i": "", "l": -1}, delay=0.75)
            self.shop_dialog_sent = True
            self.note("Магазин · подтверждаю выбор")

    def pick_quest(self, info):
        wanted, self.wanted = self.wanted, None
        if self.clock() > self.deadline:
            self.fail("Меню пришло слишком поздно")
            return
        for line in info.splitlines():
            plain = clean(line)
            label = plain.split("\t", 1)[0].strip()
            match = re.match(r"^([1-9][0-9]{0,3})\.\s*(.*)$", label)
            if not match or wanted not in normalized(match[2]):
                continue
            status = normalized(plain)
            if "недоступно" in status:
                self.fail(f"Недоступно · {label}")
            elif re.search(r"\bвыполнено\b", status) and not re.search(r"\bне выполнено\b", status):
                self.finish("уже выполнено")
                self.send_ui(10, {"r": 0, "i": "", "l": -1})
            else:
                self.send_ui(10, {"r": 1, "i": label, "l": int(match[1]) - 1})
                self.accept_left, self.accept_until = 2, self.clock() + 12
                self.note(f"Выбрано · {label}")
            return
        self.fail(f"В меню нет пункта «{wanted}»")

    def on_npc(self, data):
        buttons = data.get("b")
        if (self.accept_left and self.clock() <= self.accept_until
                and "помощник" in normalized(data.get("n", ""))
                and isinstance(buttons, list)
                and any(isinstance(b, dict) and b.get("bk") == 0 for b in buttons)
                and not any(gui == 63 for _, gui, _ in self.pending)):
            self.accept_left -= 1
            self.send_ui(63, {"bk": 0}, delay=1.5)

    def bank_dialog(self, title, info):
        response = None
        if self.bank_step == "menu" and title == "банк":
            for index, line in enumerate(info.splitlines()):
                if "открыть новый счет" in normalized(line):
                    response = {"r": 1, "i": line.split("\t", 1)[0].strip(), "l": index}
                    self.bank_step = "name"
                    break
        elif self.bank_step == "name" and "создание счета" in title:
            chars = string.ascii_letters + string.digits
            self.bank_name = "".join(secrets.choice(chars) for _ in range(4 + secrets.randbelow(3)))
            response = {"r": 1, "i": self.bank_name, "l": -1}
            self.bank_step = "complete"
        elif self.bank_step == "complete" and "счет создан" in title:
            pin = re.search(r"pin-код от счета:\s*([0-9]{4,8})\b", normalized(info))
            self.bank_pin = pin[1] if pin else None
            self.note("Игровой счёт создан")
            response = {"r": 1, "i": "", "l": -1}
            self.bank_step = "created"
        if response:
            self.send_ui(10, response)

    def buy(self):
        if self.shop_buying or self.shop_confirmed:
            return
        self.shop_buying = True
        if self.shop == "аксессуаров":
            # 15 переключений из br_quest зависят от порядка товаров.
            for _ in range(15):
                self.send_ui(181, {"cmd": 1, "direct": 1}, delay=0.18)
            self.send_ui(181, {"cmd": 2}, delay=0.69)
        else:
            self.send_ui(181, {"cmd": 2})
        self.note(f"Магазин {self.shop} · жду подтверждения покупки")
