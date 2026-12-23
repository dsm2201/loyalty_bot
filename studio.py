"""Заказы фотопечати, карта клиента и рабочая очередь."""
import io
import json
import secrets
import time
import qrcode
from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup as K
import loyalty as db

PRICES = "format paper price enabled".split()
ORDERS = "id created user_id phone format paper copies files amount status updated actor originals".split()
PREFS = "user_id consent birthday updated".split()
EVENTS = "user_id campaign cycle status ts".split()
CONFIG = "key value".split()
STAGES = {"new": "Принят", "work": "В работе", "ready": "Готов", "done": "Выдан", "cancel": "Отменён"}
NEXT = {"new": "work", "work": "ready", "ready": "done"}
START_PRICES = [[size, paper, "", "1"] for size in ["10×15", "15×21", "20×30"] for paper in ["Матовая", "Глянцевая"]]


def button(text, value):
    return [B(text, callback_data="s:" + value)]


def table(doc, tabs, name, columns, initial=()):
    ws = tabs.get(name) or doc.add_worksheet(name, rows=1000, cols=len(columns))
    header = ws.row_values(1)
    if not header:
        ws.update(range_name="A1", values=[columns, *initial], raw=True)
    elif header[:len(columns)] != columns:
        raise db.Invalid(f"Проверьте заголовок {name}.")
    return ws


def setup(doc):
    tabs = {t.title: t for t in doc.worksheets()}
    return {key: table(doc, tabs, name, cols, initial) for key, name, cols, initial in [
        ("prices", "print_prices", PRICES, START_PRICES),
        ("orders", "print_orders", ORDERS, []),
        ("prefs", "messages", PREFS, []),
        ("events", "message_log", EVENTS, []),
        ("config", "studio_settings", CONFIG, [["offer_60", ""], ["birthday_bonus", "100"], ["owner_id", ""], ["staff_id", ""]])
    ]}


def prices(ws):
    result = {}
    for _, row in db.records(ws, PRICES):
        if row.get("enabled") not in ("1", "TRUE"):
            continue
        key = (row["format"].strip(), row["paper"].strip())
        if key in result or not all(0 < len(s) <= 35 for s in key):
            raise db.Invalid("Проверьте форматы и бумагу в print_prices.")
        result[key] = db.money(row["price"], positive=True) if row.get("price") else None
    if not result:
        raise db.Invalid("Печать временно недоступна. Свяжитесь с ателье.")
    return result


def card(codes, number, username):
    now = time.monotonic()
    for code, (expiry, key) in list(codes.items()):
        if expiry <= now or key == number:
            del codes[code]
    while True:
        code = str(secrets.randbelow(90000000) + 10000000)
        if code not in codes:
            break
    codes[code] = (now + 300, number)
    image = io.BytesIO()
    qrcode.make(f"https://t.me/{username}?start=card_{code}").save(image, format="PNG")
    image.seek(0)
    return code, image


def scan(codes, code):
    expiry, number = codes.pop(code, (0, None))
    if expiry <= time.monotonic() or not number:
        raise db.Invalid("Код недействителен. Попросите клиента открыть новую карту.")
    return number


def estimate(draft):
    unit = draft["price"]
    count = draft["copies"] * len(draft["files"])
    return None if unit is None else unit * count


def details(row):
    amount = row.get("amount")
    cost = f"{amount} ₽" if amount else "Стоимость согласует сотрудник до печати"
    return (f"📷 Заказ {row['id']} · {STAGES[row['status']]}\n"
            f"{row['format']} · {row['paper']}\n"
            f"Файлов {row['files']} · по {row['copies']} экз.\n{cost}")


def create(ws, catalog, uid, number, draft):
    if not draft.get("files") or not 1 <= draft["copies"] <= 999:
        raise db.Invalid("Проверьте количество и фотографии.")
    key = draft["format"], draft["paper"]
    if prices(catalog).get(key, False) != draft["price"]:
        raise db.Invalid("Прайс изменился. Оформите заказ заново.")
    if any(r["id"] == draft["id"] for _, r in db.records(ws, ORDERS)):
        raise db.Invalid("Этот заказ уже принят. Откройте «Мои заказы».")
    now = db.utc()
    amount = estimate(draft)
    values = [draft["id"], now, str(uid), number, *key, draft["copies"], len(draft["files"]),
              str(amount) if amount is not None else "", "new", now, str(uid), json.dumps(draft["files"])]
    ws.append_row(values, value_input_option="RAW")
    return dict(zip(ORDERS, values))


def get_order(ws, key):
    rows = [(i, r) for i, r in db.records(ws, ORDERS) if r["id"] == key]
    if len(rows) != 1:
        raise db.Invalid("Заказ не найден.")
    return rows[0]


def transition(ws, key, target, uid, staff):
    index, row = get_order(ws, key)
    previous = row["status"]
    if not staff and (row["user_id"] != str(uid) or target != "cancel" or previous != "new"):
        raise db.Invalid("Этот заказ уже нельзя отменить через бота.")
    if target != NEXT.get(previous) and not (target == "cancel" and previous in ("new", "work")):
        raise db.Invalid("Статус изменился. Откройте очередь заново.")
    if target == "work" and not row.get("amount"):
        raise db.Invalid("Сначала согласуйте стоимость с клиентом и укажите сумму через кнопку заказа.")
    values = [target, db.utc(), str(uid)]
    if target in ("cancel", "done"):
        values.append("")
    ws.update(range_name=f"J{index}", values=[values], raw=True)
    row["status"] = target
    return row


def set_price(ws, key, value, uid):
    index, row = get_order(ws, key)
    if row["status"] != "new" or row.get("amount"):
        raise db.Invalid("Сумма уже указана или заказ закрыт.")
    row["amount"] = str(db.money(value, positive=True))
    ws.update(range_name=f"I{index}", values=[[row["amount"], "new", db.utc(), str(uid)]], raw=True)
    return row


def controls(row, staff):
    status, key = row["status"], row["id"]
    buttons = []
    if staff and status in NEXT:
        if status == "new" and not row.get("amount"):
            buttons.append(button("Ввести согласованную цену", "price:" + key))
        else:
            target = NEXT[status]
            buttons.append(button("→ " + STAGES[target], f"move:{key}:{target}"))
        buttons.append(button("Скачать оригиналы", "files:" + key))
    if status == "new" or staff and status == "work":
        buttons.append(button("Отменить заказ", "drop:" + key))
    return K(buttons) if buttons else None


def order_list(ws, uid, staff, page):
    rows = [r for _, r in reversed(db.records(ws, ORDERS))
            if (r["status"] in NEXT if staff else r["user_id"] == str(uid))]
    scope = "queue" if staff else "mine"
    items = [button(f"{r['id']} · {r['format']} · {STAGES[r['status']]}", f"view:{scope}:{r['id']}")
             for r in rows[page*8:page*8+8]]
    if page:
        items.append(button("Назад", f"{scope}:{page-1}"))
    if len(rows) > page*8+8:
        items.append(button("Далее", f"{scope}:{page+1}"))
    return f"{'Заказы в работе' if staff else 'Мои заказы'} · {len(rows)}", K(items) if items else None


def preferences(ws):
    return {int(r["user_id"]): (i, r) for i, r in db.records(ws, PREFS)}


def preference(ws, uid, consent=None, birthday=None):
    idx, row = preferences(ws).get(uid, (None, {}))
    values = [str(uid), consent if consent is not None else row.get("consent", "off"),
              birthday if birthday is not None else row.get("birthday", ""), db.utc()]
    if idx:
        ws.update(range_name=f"A{idx}", values=[values], raw=True)
    else:
        ws.append_row(values, value_input_option="RAW")
    return dict(zip(PREFS, values))


def settings(row):
    enabled = row.get("consent") == "on"
    birthday = row.get("birthday") or "не задан"
    return (f"Напоминания · {'включены' if enabled else 'отключены'}\nДень рождения · {birthday}\n\n"
            "Можно получать просьбу об отзыве, новости ателье, персональные предложения, поздравления "
            "и напоминания о балансе. Уведомления о заказах и чеках приходят отдельно.",
            K([button("Отключить" if enabled else "Согласен получать сообщения", "off" if enabled else "on"),
               button("Указать день рождения", "birthday"), button("Удалить дату", "erase")]))



def update_offer(ws, text):
    matches = [i for i, row in db.records(ws, CONFIG) if row["key"] == "offer_60"]
    if len(matches) != 1:
        raise db.Invalid("Проверьте строку offer_60 в studio_settings.")
    ws.update(range_name=f"B{matches[0]}", values=[[text]], raw=True)
