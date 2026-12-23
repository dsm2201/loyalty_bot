"""Отчёты и компенсирующие операции, без удаления истории."""
import re
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import loyalty as db

MSK = timezone(timedelta(hours=3))


def local_day(stamp):
    t = datetime.fromisoformat(stamp)
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(MSK).date()


def receipt(row):
    m = re.search(r"#([0-9a-f]{16})\b", row.get("comment", ""))
    return m.group(1) if m else None


def sales(rows):
    refunded = {receipt(r) for r in rows if r["type"] == "refund" and receipt(r)}
    return [r for r in rows if r["type"] == "purchase" and
            receipt(r) not in refunded and db.phone_key(r["phone"])]


def report(rows, period, today):
    start = {"day": today, "week": today-timedelta(days=6), "month": today.replace(day=1)}[period]
    visits = Counter()
    previous = set()
    revenue = refunds = earned = used = restored = revoked = Decimal(0)
    skipped = count = refund_count = 0
    for row in rows:
        try:
            day = local_day(row["ts"])
            amount = db.money(row["amount"] or 0)
            delta = db.money(row["bonus_delta"] or 0)
        except (ValueError, KeyError):
            skipped += 1
            continue
        phone = db.phone_key(row["phone"])
        kind = row["type"]
        if day < start and phone and kind == "purchase":
            previous.add(phone)
        if not start <= day <= today:
            continue
        if kind == "purchase":
            revenue += amount
            count += 1
            if phone:
                visits[phone] += 1
        if kind == "refund":
            refunds -= amount
            refund_count += 1
            restored += db.money(row["comment"].split("restore=")[-1].split()[0]) if "restore=" in row["comment"] else 0
            revoked += db.money(row["comment"].split("revoke=")[-1].split()[0]) if "revoke=" in row["comment"] else 0
        elif delta > 0:
            earned += delta
        else:
            used -= delta
    returning = len(set(visits) & previous)
    return (f"📊 {start:%d.%m.%Y} — {today:%d.%m.%Y} · Москва\n\n"
            f"Выручка за вычетом возвратов {revenue-refunds:.2f} ₽\n"
            f"Чеки {count} · продажи {revenue:.2f} ₽\n"
            f"Средний чек до возвратов {revenue/(count or 1):.2f} ₽\n"
            f"Возвраты {refund_count} · {refunds:.2f} ₽\n\n"
            f"Клиенты с корректным номером {len(visits)}\n"
            f"Новые {len(visits)-returning} · покупали ранее {returning}\n"
            f"Повторно за период {sum(v>1 for v in visits.values())}\n\n"
            f"Бонусы · начислено {earned:.2f} · списано {used:.2f}\n"
            f"При возвратах · восстановлено {restored:.2f} · отменено {revoked:.2f}"
            + (f"\nПроверьте журнал, некорректных строк {skipped}" if skipped else ""))


def refund_quote(client, rows, key):
    matches = [r for r in rows if key and receipt(r) == key]
    if Counter(r["type"] for r in matches) not in ({"purchase": 1}, {"purchase": 1, "redeem": 1}):
        raise db.Invalid("Чек уже возвращён или не найден. Проверьте историю.")
    sale = next(r for r in matches if r["type"] == "purchase")
    paid = db.money(sale["amount"], positive=True)
    restore = -sum((db.money(r["bonus_delta"]) for r in matches if r["type"] == "redeem"), Decimal(0))
    revoke = db.money(sale["bonus_delta"])
    turnover = client["turnover"] - paid
    balance = client["bonus_balance"] + restore - revoke
    if min(turnover, balance, restore, revoke) < 0:
        raise db.Invalid("Возврат требует ручной сверки. Возможно, бонусы уже использованы.")
    return dict(paid=paid, restore=restore, revoke=revoke, turnover=turnover, balance=balance)


@db.serialized
def refund(doc, clients, ledger, draft, actor):
    key, number = draft["key"], draft["number"]
    client = db.find(clients, number)
    if not client:
        raise db.Invalid("Нет профиля для возврата.")
    q = refund_quote(client, db.history(ledger, number), key)
    if q != draft["quote"]:
        raise db.Invalid("Баланс изменился, откройте чек заново.")
    note = (f"Возврат #{key} restore={q['restore']} revoke={q['revoke']} "
            f"actor={actor} {draft['reason']}")
    doc.batch_update({"requests": [
        {"updateCells": {"start": {"sheetId": clients.id, "rowIndex": client["_index"] - 1, "columnIndex": 3},
                         "rows": [db.cells([q["turnover"], q["balance"], db.level(q["turnover"])[0]])],
                         "fields": "userEnteredValue"}},
        {"appendCells": {"sheetId": ledger.id, "fields": "userEnteredValue",
                         "rows": [db.cells([number, "refund", -q["paid"], q["restore"]-q["revoke"],
                                            db.utc(), note])]}}
    ]})
