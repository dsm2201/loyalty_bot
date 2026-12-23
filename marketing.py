"""Добровольные напоминания. Один запуск в день по московскому времени."""
import asyncio
from collections import defaultdict
from datetime import datetime
import finance
import loyalty as db
import studio as st


def campaign(today, client, purchases, prefs, config):
    if prefs.get("consent") != "on":
        return None
    if prefs.get("birthday") == today.strftime("%d.%m"):
        return "birthday", str(today.year), "С днём рождения! Пусть впереди будет много моментов, которые захочется сохранить на фото. Ваша команда ФотоХимки 📸"
    if not purchases:
        return None
    recent = max(purchases, key=lambda row: row["ts"])
    day = finance.local_day(recent["ts"])
    age = (today - day).days
    cycle = day.isoformat()
    balance = client["bonus_balance"]
    total = client["turnover"]
    gap = (10000 if total < 10000 else 30000) - total
    if age == 7:
        return "feedback", cycle, "Как прошёл ваш визит в ФотоХимки? Поделитесь впечатлениями о качестве и обслуживании."
    if age == 30 and balance > 0:
        return "balance", cycle, f"На вашем счёте {balance:.2f} бонусов. При следующем заказе покажите карту из личного кабинета, чтобы использовать их."
    if age == 60:
        offer = config.get("offer_60", "").strip() or (
            "Хотите напечатать любимые фотографии? Откройте «Печать фотографий» в личном кабинете. "
            "Выберите формат и бумагу, а мастер уточнит детали до печати. Ваш баланс — {balance} бонусов.")
        return "offer", cycle, offer.replace("{balance}", f"{balance:.2f}")[:3000]
    if age == 1 and len(purchases) == 1:
        return "welcome", cycle, f"Спасибо за первую покупку! Баланс — {balance:.2f} бонусов. В личном кабинете можно открыть карту, посмотреть историю и заказать печать."
    if age == 2 and 0 < gap <= 500:
        return "level", str(int(total + gap)), f"До следующего уровня осталось {gap:.2f} ₽ оплаченных покупок. Новая ставка — {7 if total < 10000 else 10}%."
    return None


def audience(tabs, clients, ledger, links, today):
    prefs = st.preferences(tabs["prefs"])
    if not any(row["consent"] == "on" for _, row in prefs.values()):
        return []
    config = {r["key"]: r.get("value", "") for _, r in db.records(tabs["config"], st.CONFIG)}
    sent = set()
    for _, row in db.records(tabs["events"], st.EVENTS):
        sent.add((row["user_id"], row["campaign"], row["cycle"]))
    history = defaultdict(list)
    for row in finance.sales([r for _, r in db.records(ledger, db.TX)]):
        history[db.phone_key(row["phone"])].append(row)
    profiles = defaultdict(list)
    for _, row in db.records(clients, db.CLIENT):
        profiles[db.phone_key(row["phone"])].append(row)
    result = []
    for uid, number in db.verified(links).items():
        if uid not in prefs or len(profiles[number]) != 1:
            continue
        row = profiles[number][0]
        try:
            profile = {k: db.money(row[k] or 0) for k in ("bonus_balance", "turnover")}
            offer = campaign(today, profile, history[number], prefs[uid][1], config)
        except (ValueError, KeyError):
            continue
        if offer and (str(uid), *offer[:2]) not in sent:
            result.append((uid, number, *offer))
    return result


def reserve(ws, uid, kind, cycle):
    key = [str(uid), kind, cycle]
    ws.append_row([*key, "reserved", db.utc()], value_input_option="RAW")
    matches = [i for i, r in db.records(ws, st.EVENTS)
               if [r[k] for k in st.EVENTS[:3]] == key]
    return matches[0] if len(matches) == 1 else None


@db.serialized
def birthday_award(doc, clients, ledger, number, cycle, config):
    """Только фиксированный одобренный подарок и не более одного за год."""
    settings = {row["key"]: row.get("value", "") for _, row in db.records(config, st.CONFIG)}
    if settings.get("birthday_bonus") != "100":
        return False
    tag = "birthday-" + cycle
    if any(row.get("comment") == tag for row in db.history(ledger, number)):
        return False
    client = db.find(clients, number)
    if not client:
        return False
    doc.batch_update({"requests": [
        {"updateCells": {"start": {"sheetId": clients.id, "rowIndex": client["_index"]-1, "columnIndex": 4},
                         "rows": [db.cells([client["bonus_balance"] + 100])], "fields": "userEnteredValue"}},
        {"appendCells": {"sheetId": ledger.id, "fields": "userEnteredValue",
                         "rows": [db.cells([number, "birthday", 0, 100, db.utc(), tag])]}}
    ]})
    return True


async def run(bot, tabs, clients, ledger, links, review, doc=None):
    today = datetime.now(finance.MSK).date()
    ws = tabs["events"]
    for uid, number, kind, cycle, text in await asyncio.to_thread(audience, tabs, clients, ledger, links, today):
        index = await asyncio.to_thread(reserve, ws, uid, kind, cycle)
        if not index:
            continue
        state = "skipped"
        try:
            mapping = await asyncio.to_thread(db.verified, links)
            prefs = await asyncio.to_thread(st.preferences, tabs["prefs"])
            if mapping.get(uid) == number and prefs.get(uid, (None, {}))[1].get("consent") == "on":
                if kind == "birthday" and doc and await asyncio.to_thread(
                        birthday_award, doc, clients, ledger, number, cycle, tabs["config"]):
                    text += "\n\nМы начислили вам 100 праздничных бонусов."
                first = [st.B("Оставить отзыв", url=review)] if kind == "feedback" else [st.B("Личный кабинет", callback_data="cabinet_open")]
                await bot.send_message(chat_id=uid, text=text, reply_markup=st.K([first, st.button("Отписаться", "off")]))
                state = "sent"
        except Exception as exc:
            state = "error_" + type(exc).__name__
        await asyncio.to_thread(ws.update, range_name=f"D{index}", values=[[state]], raw=True)
        await asyncio.sleep(4)
