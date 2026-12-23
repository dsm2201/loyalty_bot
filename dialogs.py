"""Диалоги фотопечати и управления ателье."""
from asyncio import to_thread
from datetime import datetime
import json
import secrets
from telegram import InlineKeyboardMarkup as K

import finance as fin
import loyalty as db
import studio as st
from studio import button as btn


def staff_menu(owner):
    rows = [btn("📦 Очередь печати", "queue:0"), btn("Считать код карты", "scan")]
    if owner:
        rows.append(btn("📊 Отчёты", "report:day"))
        rows.append(btn("💌 Предложение через 60 дней", "offer"))
    return K(rows)


def owner_menu():
    return K([btn("Сегодня", "report:day"), btn("Последние 7 дней", "report:week"),
              btn("С начала месяца", "report:month")])


def upload_prompt(d):
    count = len(d["files"])
    total = st.estimate(d)
    price = "Цена по согласованию" if total is None else f"Итого {total:.2f} ₽"
    return (f"{d['format']} · {d['paper']}\nПолучено файлов {count} · по {d['copies']} экз.\n{price}\n\n"
            "Пришлите фотографии файлами без сжатия, до 20 за заказ. Дождитесь загрузки всех файлов. "
            "Проверьте количество перед отправкой. Оригиналы будут доступны сотрудникам ателье. "
            "Отмена — /cancel.")


async def file(message, data):
    d = data["print"]
    if len(d["files"]) >= 20:
        raise db.Invalid("В заказе уже 20 файлов. Оформите оставшиеся отдельно.")
    if message.document and (message.document.mime_type or "") in ("image/jpeg", "image/png", "image/heic", "image/webp", "application/pdf"):
        source, item = "document", message.document
    elif message.photo:
        source, item = "photo", message.photo[-1]
    else:
        raise db.Invalid("Пришлите JPEG, PNG, HEIC, WebP или PDF.")
    d["files"].append([source, item.file_id])
    note = "Telegram сжимает фото. Для печати лучше отправлять их как файл.\n" if source == "photo" else ""
    await message.reply_text(note + upload_prompt(d), reply_markup=K([
        btn("Подтвердить заказ", f"submit:{d['id']}:{len(d['files'])}"), btn("Отмена", "abandon:"+d["id"])]))


class Studio:
    def __init__(self, doc, clients, ledger, links, staff, owner, tabs):
        self.doc, self.clients, self.ledger, self.links = doc, clients, ledger, links
        self.staff, self.owner, self.tabs = staff, owner, tabs
        self.orders = tabs["orders"]

    async def verified(self, uid):
        number = (await to_thread(db.verified, self.links)).get(uid)
        if not number:
            raise db.Invalid("Подтвердите номер в личном кабинете через /start.")
        return number

    async def announce(self, ctx, row, to_staff):
        failed = 0
        recipients = self.staff if to_staff else [int(row["user_id"])]
        for recipient in recipients:
            try:
                suffix = f"\nТелефон {row['phone']}" if to_staff else ""
                await ctx.bot.send_message(chat_id=recipient, text=st.details(row)+suffix,
                                           reply_markup=st.controls(row, to_staff))
            except Exception:
                failed += 1
        return failed

    async def text(self, update, ctx):
        msg, uid, data = update.message, update.effective_user.id, ctx.user_data
        value = msg.text.strip()
        mode = data["mode"]
        if mode == "copies":
            if not value.isascii() or not value.isdigit() or not 1 <= int(value) <= 999:
                raise db.Invalid("Введите целое число от 1 до 999.")
            d = data["print"]
            d.update(copies=int(value), files=[])
            data["mode"] = "upload"
            await msg.reply_text(upload_prompt(d))
        elif mode == "birthday":
            try:
                birthday = datetime.strptime(value+".2000", "%d.%m.%Y").strftime("%d.%m")
            except ValueError:
                raise db.Invalid("Укажите день и месяц, например 08.05.")
            await self.verified(uid)
            await to_thread(st.preference, self.tabs["prefs"], uid, birthday=birthday)
            data.clear()
            await msg.reply_text("Дата сохранена. Поздравления приходят только при включённых сообщениях.")
        elif mode == "price" and uid in self.staff:
            row = await to_thread(st.set_price, self.orders, data["price"], value, uid)
            data.clear()
            await msg.reply_text(st.details(row), reply_markup=st.controls(row, True))
            if await self.announce(ctx, row, False):
                await msg.reply_text("Не удалось уведомить клиента. Свяжитесь с ним до печати.")
        elif mode == "offer" and uid == self.owner:
            if not 1 <= len(value) <= 2500:
                raise db.Invalid("От 1 до 2500 символов.")
            code = secrets.token_hex(6)
            data.update(mode="final", offer=value, token=code)
            await msg.reply_text("Пример для клиента с 150 бонусами\n\n" + value.replace("{balance}", "150.00"),
                                 reply_markup=K([btn("Сохранить без отправки сейчас", "saveoffer:" + code)]))
        elif mode == "reason" and uid == self.owner:
            draft = data["refund"]
            if not 3 <= len(value) <= 160:
                raise db.Invalid("Укажите причину от 3 до 160 символов.")
            draft.update(reason=value, token=secrets.token_hex(8))
            q = draft["quote"]
            data["mode"] = "final"
            await msg.reply_text(f"Возврат по чеку #{draft['key']} · {draft['number']}\n"
                                 f"Вернуть {q['paid']:.2f} ₽ отдельно через кассу.\n"
                                 f"Восстановить {q['restore']:.2f} бонусов, отменить {q['revoke']:.2f}.\n"
                                 f"Причина — {value}\nБот меняет только журнал и бонусный счёт.",
                                 reply_markup=K([btn("Подтвердить полный возврат", "refund:"+draft["token"])]))
        else:
            await msg.reply_text("Используйте кнопки сообщения или /cancel.")

    async def callback(self, update, ctx, command):
        uid, msg, data = update.effective_user.id, update.callback_query.message, ctx.user_data
        action, *args = command.split(":")
        staff = uid in self.staff
        if action in ("report", "returns", "reason", "refund", "offer", "editoffer", "saveoffer", "pauseoffer"):
            if uid != self.owner:
                raise db.Invalid("Эта функция доступна владельцу.")
            await self.management(msg, data, uid, action, args)
            return
        if action in ("queue", "price", "files", "scan") and not staff:
            raise db.Invalid("Только для сотрудников.")
        if action == "scan":
            data.clear()
            data["mode"] = "scan"
            await msg.reply_text("Введите восемь цифр под QR-кодом покупателя. Отмена — /cancel.")
        elif action in ("queue", "mine"):
            text, markup = await to_thread(st.order_list, self.orders, uid, action == "queue", int(args[0]))
            await msg.reply_text(text, reply_markup=markup)
        elif action in ("view", "drop", "move", "price", "files"):
            key = args[1] if action == "view" else args[0]
            _, row = await to_thread(st.get_order, self.orders, key)
            as_staff = staff and not (action == "view" and args[0] == "mine")
            if not as_staff and row["user_id"] != str(uid):
                raise db.Invalid("Этот заказ недоступен.")
            if action == "view":
                await msg.reply_text(st.details(row) + (f"\nТелефон {row['phone']}" if as_staff else ""),
                                     reply_markup=st.controls(row, as_staff))
            elif action == "files":
                if not row.get("originals"):
                    raise db.Invalid("Ссылки на файлы уже удалены.")
                for kind, file_id in json.loads(row["originals"]):
                    send = msg.reply_document if kind == "document" else msg.reply_photo
                    await send(file_id, caption=f"Заказ {key}")
            elif action == "price":
                data.clear()
                data.update(mode="price", price=key)
                await msg.reply_text(f"Заказ {key}. Введите согласованную с клиентом сумму в рублях. Отмена — /cancel.")
            elif action == "drop":
                await msg.reply_text(f"Отменить заказ {key}?", reply_markup=K([btn("Да, отменить", f"move:{key}:cancel")]))
            elif action == "move":
                row = await to_thread(st.transition, self.orders, key, args[1], uid, as_staff)
                await msg.reply_text(st.details(row), reply_markup=st.controls(row, as_staff))
                if await self.announce(ctx, row, not as_staff):
                    await msg.reply_text("Статус записан. Не все уведомления доставлены.")
        elif action == "off":
            await to_thread(st.preference, self.tabs["prefs"], uid, consent="off")
            await msg.reply_text("Напоминания и предложения отключены.")
        else:
            number = await self.verified(uid)
            if action == "card":
                code, img = st.card(ctx.bot_data.setdefault("codes", {}), number, ctx.bot.username)
                await msg.reply_photo(img, caption=f"Карта ФотоХимки · {code}\nПокажите на кассе. Код действует 5 минут и только один раз.")
            elif action in ("settings", "on", "erase"):
                ws = self.tabs["prefs"]
                if action == "settings":
                    row = (await to_thread(st.preferences, ws)).get(uid, (None, {}))[1]
                else:
                    row = await to_thread(st.preference, ws, uid, consent="on" if action=="on" else None,
                                          birthday="" if action=="erase" else None)
                text, keyboard = st.settings(row)
                await msg.reply_text(text, reply_markup=keyboard)
            elif action == "birthday":
                data.clear()
                data["mode"] = "birthday"
                await msg.reply_text("Для поздравления укажите только день и месяц рождения, например 08.05. Отмена — /cancel.")
            else:
                await self.print_flow(msg, ctx, number, uid, action, args)

    async def print_flow(self, msg, ctx, number, uid, action, args):
        data = ctx.user_data
        if action == "print":
            catalog = await to_thread(st.prices, self.tabs["prices"])
            data.clear()
            key = secrets.token_hex(5)
            data["print"] = {"id": key, "catalog": catalog, "number": number}
            sizes = list(dict.fromkeys(k[0] for k in catalog))
            await msg.reply_text("Выберите формат отпечатка.", reply_markup=K(
                [btn(size, f"size:{key}:{i}") for i, size in enumerate(sizes)]))
            return
        d = data.get("print")
        if not d or not args or args[0] != d["id"] or number != d["number"]:
            raise db.Invalid("Черновик недоступен. Откройте печать заново.")
        key = d["id"]
        catalog = d["catalog"]
        if action == "size" and "format" not in d:
            d["format"] = list(dict.fromkeys(k[0] for k in catalog))[int(args[1])]
            buttons = []
            for i, ((size, paper), price) in enumerate(catalog.items()):
                if size == d["format"]:
                    label = f"{paper} · {price:.2f} ₽/шт." if price else paper+" · по запросу"
                    buttons.append(btn(label, f"paper:{key}:{i}"))
            await msg.reply_text("Выберите бумагу.", reply_markup=K(buttons))
        elif action == "paper" and "paper" not in d:
            option = list(catalog)[int(args[1])]
            if option[0] != d.get("format"):
                raise db.Invalid("Выберите бумагу для текущего формата.")
            d.update(paper=option[1], price=catalog[option])
            data["mode"] = "copies"
            await msg.reply_text("Сколько экземпляров каждой фотографии напечатать? Введите число от 1 до 999.")
        elif action == "abandon":
            data.clear()
            await msg.reply_text("Черновик удалён.")
        elif action == "submit" and data.get("mode") == "upload":
            if int(args[1]) != len(d["files"]):
                raise db.Invalid("Количество изменилось. Нажмите подтверждение в последнем сообщении.")
            row = await to_thread(st.create, self.orders, self.tabs["prices"], uid, number, d)
            data.clear()
            failed = await self.announce(ctx, row, True)
            await msg.reply_text(st.details(row), reply_markup=st.controls(row, False))
            if failed == len(self.staff):
                await msg.reply_text("Заказ записан. Не удалось оповестить мастера, свяжитесь с ателье.")
        else:
            raise db.Invalid("Этот шаг уже пройден. Для выхода используйте /cancel.")

    async def management(self, msg, data, uid, action, args):
        if action == "offer":
            config = dict((row["key"], row.get("value", "")) for _, row in await to_thread(db.records, self.tabs["config"], st.CONFIG))
            body = config.get("offer_60") or "Выключено"
            await msg.reply_text("Предложение через 60 дней без покупок · только по согласию\n\n" + body[:2500],
                                 reply_markup=K([btn("Задать текст", "editoffer"), btn("Выключить", "pauseoffer")]))
        elif action == "editoffer":
            data.clear()
            data["mode"] = "offer"
            await msg.reply_text("Введите текст. Вместо {balance} бот подставит баланс клиента. Отмена — /cancel.")
        elif action in ("saveoffer", "pauseoffer"):
            if action == "saveoffer" and (not args or data.get("token") != args[0] or not data.get("offer")):
                raise db.Invalid("Черновик устарел.")
            text = data["offer"] if action == "saveoffer" else ""
            await to_thread(st.update_offer, self.tabs["config"], text)
            data.clear()
            await msg.reply_text("Предложение сохранено." if text else "Предложение отключено.")
        elif action == "report":
            rows = await to_thread(db.records, self.ledger, db.TX)
            await msg.reply_text(fin.report([r for _,r in rows], args[0], datetime.now(fin.MSK).date()),
                                 reply_markup=owner_menu())
        elif action == "refund":
            draft = data.get("refund")
            if not draft or data.get("mode") != "final" or draft.get("token") != args[0]:
                raise db.Invalid("Подтверждение устарело.")
            data.clear()
            await to_thread(fin.refund, self.doc, self.clients, self.ledger, draft, uid)
            await msg.reply_text("Возврат отражён в программе лояльности. Деньги возвращаются через кассу.")
        else:
            if not data.get("session") or data["session"] != args[0] or data.get("admin_step") != "menu":
                raise db.Invalid("Откройте клиента через /admin заново.")
            number = data["admin_client_phone"]
            rows = await to_thread(db.history, self.ledger, number)
            if action == "returns":
                sales = [r for r in fin.sales(rows) if fin.receipt(r)]
                page = int(args[1])
                keys = [btn(f"{r['ts'][:10]} · {r['amount']} ₽ · {fin.receipt(r)[-5:]}",
                            f"reason:{args[0]}:{fin.receipt(r)}") for r in sales[page*8:page*8+8]]
                if len(sales) > page*8+8:
                    keys.append(btn("Далее", f"returns:{args[0]}:{page+1}"))
                await msg.reply_text("Выберите оплаченный чек. Старые операции без ID сверяются вручную."
                                     if keys else "Нет чеков с ID для возврата.", reply_markup=K(keys) if keys else None)
            else:
                client = await to_thread(db.find, self.clients, number)
                quote = fin.refund_quote(client, rows, args[1])
                data.clear()
                data.update(mode="reason", refund=dict(number=number, key=args[1], quote=quote))
                await msg.reply_text("Введите причину полного возврата или /cancel.")
