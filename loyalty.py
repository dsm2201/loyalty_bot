"""Правила бонусной программы и запись чека в Google Sheets."""
import re
from threading import RLock
from functools import wraps
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_EVEN


_ledger_lock = RLock()


def serialized(fn):
    @wraps(fn)
    def locked(*args, **kwargs):
        with _ledger_lock:
            return fn(*args, **kwargs)
    return locked


class Invalid(ValueError):
    """Безопасное для показа пользователю описание ошибки."""


def phone_key(value):
    raw = str(value).strip()
    if not re.fullmatch(r"\+?[0-9 ()\-]+", raw):
        return None
    digits = re.sub("[^0-9]", "", raw)
    if len(digits) == 11 and digits[0] in "78":
        digits = digits[1:]
    return "7" + digits if len(digits) == 10 and not digits.startswith("0") else None


def phone(value):
    result = phone_key(value)
    if not result:
        raise Invalid("Проверьте номер. Нужны 10 цифр или 11 цифр с 7 или 8 в начале.")
    return result


def money(value, *, positive=False):
    text = str(value).strip().replace(",", ".")
    if not re.fullmatch(r"-?[0-9]{1,10}(?:\.[0-9]{1,2})?", text):
        raise Invalid("Укажите сумму в рублях, например 450 или 450,50.")
    number = Decimal(text)
    if positive and number <= 0:
        raise Invalid("Сумма должна быть больше нуля.")
    return number


def level(turnover):
    if turnover >= 30000:
        return "platinum", Decimal("0.10"), Decimal("0.30")
    if turnover >= 10000:
        return "gold", Decimal("0.07"), Decimal("0.20")
    return "silver", Decimal("0.05"), Decimal("0.10")


def limit(turnover, balance, total):
    return min(balance, (total * level(turnover)[2]).quantize(Decimal("0.01"), rounding=ROUND_DOWN))


def utc():
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")


def records(ws, columns):
    rows = ws.get_all_values()
    if not rows or rows[0][:len(columns)] != columns:
        raise Invalid("Заголовки таблицы изменились. Обратитесь к администратору.")
    return [(i, dict(zip(columns, row))) for i, row in enumerate(rows[1:], 2) if any(row)]


CLIENT = "phone name created_at turnover bonus_balance level".split()
TX = "phone type amount bonus_delta ts comment".split()
LINK = "user_id username first_name phone created_at".split()


def find(ws, number):
    key = phone(number)
    matches = [(i, row) for i, row in records(ws, CLIENT) if phone_key(row.get("phone")) == key]
    if len(matches) > 1:
        raise Invalid("Дубли профиля. Попросите администратора проверить таблицу.")
    if not matches:
        return None
    index, row = matches[0]
    row["_index"] = index
    for name in ("turnover", "bonus_balance"):
        row[name] = money(row.get(name) or 0)
        if row[name] < 0:
            raise Invalid("Нужно проверить баланс в таблице.")
    row["level"] = level(row["turnover"])[0]
    return row


def verified(ws):
    rows = ws.get_all_values()
    if not rows or rows[0][:5] != LINK:
        raise Invalid("Не удалось проверить привязку номера.")
    if len(rows[0]) < 6:
        return {}
    if rows[0][5] != "verified_at":
        raise Invalid("Проверьте столбец F листа tg_links.")
    result = {}
    for row in rows[1:]:
        if len(row) < 6 or not row[5] or not row[0].isdigit():
            continue
        key = phone(row[3])
        uid = int(row[0])
        if uid in result or key in result.values():
            raise Invalid("Обнаружена повторная привязка. Обратитесь к администратору.")
        result[uid] = key
    return result


def link(ws, user, number):
    key = phone(number)
    mapping = verified(ws)
    if key in mapping.values() and mapping.get(user.id) != key:
        raise Invalid("Номер привязан к другому аккаунту. Обратитесь в ателье.")
    if mapping.get(user.id) == key:
        return
    matches = [i for i, r in records(ws, LINK) if r["user_id"] == str(user.id)]
    if len(matches) > 1:
        raise Invalid("Нужно проверить привязку в ателье.")
    if len(ws.row_values(1)) < 6:
        if ws.col_count < 6:
            ws.add_cols(6 - ws.col_count)
        if ws.col_values(6):
            raise Invalid("Проверьте столбец F листа tg_links.")
        ws.update(range_name="F1", values=[["verified_at"]], raw=True)
    now = utc()
    values = [str(user.id), user.username or "", user.first_name or "", key, now, now]
    if matches:
        values[4] = ws.cell(matches[0], 5).value or now
        ws.update(range_name=f"A{matches[0]}:F{matches[0]}", values=[values], raw=True)
    else:
        ws.append_row(values, value_input_option="RAW")


def history(ws, number):
    key = phone(number)
    rows = [r for _, r in records(ws, TX) if phone_key(r["phone"]) == key]
    return sorted(reversed(rows), key=lambda r: r.get("ts", ""), reverse=True)


def cells(values):
    return {"values": [{"userEnteredValue": {"stringValue": v} if isinstance(v, str)
                        else {"numberValue": float(v)}} for v in values]}



def quote(client, total, spend, review=False):
    turnover, balance = client["turnover"], client["bonus_balance"]
    if review:
        paid, earned = Decimal(0), Decimal(100)
        spend = Decimal(0)
    else:
        total, spend = money(total, positive=True), money(spend)
        maximum = limit(turnover, balance, total)
        if not 0 <= spend <= maximum:
            raise Invalid(f"Можно списать от 0 до {maximum:.2f} бонусов.")
        paid = total - spend
        rate = level(turnover + paid)[1]
        earned = (paid * rate).quantize(Decimal(1), rounding=ROUND_HALF_EVEN)
    return dict(paid=paid, earned=earned, spend=spend, turnover=turnover + paid,
                balance=balance - spend + earned, level=level(turnover + paid)[0])


@serialized
def commit(doc, clients, transactions, draft):
    """Перечитываем профиль и записываем баланс и журнал одним batchUpdate."""
    key = draft["phone"]
    client = find(clients, key)
    if not client or (client["turnover"], client["bonus_balance"]) != draft["before"]:
        raise Invalid("Данные клиента изменились. Откройте /admin и проверьте чек заново.")
    txs = history(transactions, key)
    tag = "#" + draft["id"]
    if any(tag in r.get("comment", "") for r in txs):
        raise Invalid("Операция уже записана.")
    review = draft["review"]
    if review and any(r["type"] == "promo_review" for r in txs):
        raise Invalid("Бонус за отзыв уже начислен по этому номеру.")
    result = quote(client, draft["total"], draft["spend"], review)
    if result != draft["result"]:
        raise Invalid("Расчёт изменился. Откройте /admin заново.")
    now = utc()
    tag += " actor=" + str(draft.get("actor", ""))
    rows = []
    if result["spend"]:
        rows.append(cells([key, "redeem", 0, -result["spend"], now, "Списание " + tag]))
    rows.append(cells([key, "promo_review" if review else "purchase", result["paid"],
                       result["earned"], now, ("Отзыв " if review else "Покупка ") + tag]))
    doc.batch_update({"requests": [
        {"updateCells": {"start": {"sheetId": clients.id, "rowIndex": client["_index"] - 1,
                                   "columnIndex": 3},
                         "rows": [cells([result["turnover"], result["balance"], result["level"]])],
                         "fields": "userEnteredValue"}},
        {"appendCells": {"sheetId": transactions.id, "rows": rows, "fields": "userEnteredValue"}}
    ]})
    return result
