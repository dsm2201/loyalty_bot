import os
import json
import asyncio
import secrets
from datetime import datetime, timedelta, timezone
from functools import wraps
import loyalty as db
import dialogs
import finance as fin
import studio as st
import marketing

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    KeyboardButton,
)

from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import gspread
from gspread.auth import service_account_from_dict


# === ENV НАСТРОЙКИ ===
BOT_TOKEN = os.getenv("BOT_TOKEN")
ADMIN_IDS = [int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()]

BASE_STAFF = tuple(ADMIN_IDS)
OWNER = None
CRM = None

GSSERVICEJSON = os.getenv("GSSERVICEJSON")  # JSON ключ сервис-аккаунта
GSSHEETID = os.getenv("GSSHEETID")          # ID таблицы в Google Sheets

PORT = int(os.getenv("PORT", "10000"))
BASE_URL = os.getenv("BASE_URL")
YANDEX_REVIEW_URL = "https://yandex.ru/maps/org/fotokhimki/1218432835/reviews/?ll=37.404888%2C55.902289&z=14"

# Ожидаемые листы:
# Sheet "clients": phone | name | created_at | turnover | bonus_balance | level
# Sheet "transactions": phone | type | amount | bonus_delta | ts | comment

GSCLIENT = None
GS_SHEET = None
CLIENTS_WS = None
TX_WS = None
TG_LINKS_WS = None  # лист для связок user_id <-> phone


# === GOOGLE SHEETS ===

def init_gs():
    """Инициализация Google Sheets (вызывать перед операциями)."""
    global GSCLIENT, GS_SHEET, CLIENTS_WS, TX_WS, TG_LINKS_WS
    if GSCLIENT is not None:
        return

    if not GSSERVICEJSON or not GSSHEETID:
        print("No GS creds in env (GSSERVICEJSON/GSSHEETID)")
        return

    info = json.loads(GSSERVICEJSON)
    client = service_account_from_dict(info)
    sheet = client.open_by_key(GSSHEETID)

    try:
        tg_links_ws = sheet.worksheet("tg_links")
    except gspread.exceptions.WorksheetNotFound:
        tg_links_ws = sheet.add_worksheet("tg_links", rows=1000, cols=6)
        tg_links_ws.append_row(db.LINK + ["verified_at"], value_input_option="RAW")
        
    try:
        clients_ws = sheet.worksheet("clients")
    except gspread.exceptions.WorksheetNotFound:
        clients_ws = sheet.add_worksheet("clients", rows=1000, cols=10)
        clients_ws.append_row(
            ["phone", "name", "created_at", "turnover", "bonus_balance", "level"],
            value_input_option="RAW",
        )

    try:
        tx_ws = sheet.worksheet("transactions")
    except gspread.exceptions.WorksheetNotFound:
        tx_ws = sheet.add_worksheet("transactions", rows=2000, cols=10)
        tx_ws.append_row(
            ["phone", "type", "amount", "bonus_delta", "ts", "comment"],
            value_input_option="RAW",
        )

    GSCLIENT = client
    GS_SHEET = sheet
    CLIENTS_WS = clients_ws
    TX_WS = tx_ws
    TG_LINKS_WS = tg_links_ws

    print("Google Sheets initialized", flush=True)


def guarded(handler):
    @wraps(handler)
    async def wrapped(update, context):
        if not update.effective_chat or update.effective_chat.type != "private":
            return
        try:
            await handler(update, context)
        except db.Invalid as exc:
            await update.effective_message.reply_text(str(exc))
        except Exception as exc:
            print("Handler error:", handler.__name__, type(exc).__name__, flush=True)
            await update.effective_message.reply_text(
                "Не удалось завершить действие. Перед повтором операции проверьте историю. /start")
    return wrapped


def profile(number, name=""):
    client = db.find(CLIENTS_WS, number)
    if not client:
        if db.history(TX_WS, number):
            raise db.Invalid("В истории есть операции без профиля. Попросите администратора сверить номер.")
        CLIENTS_WS.append_row([number, name, db.utc(), 0, 0, "silver"], value_input_option="RAW")
        client = db.find(CLIENTS_WS, number)
    return client


async def cabinet(message, context, user):
    context.user_data.clear()
    number = (await asyncio.to_thread(db.verified, TG_LINKS_WS)).get(user.id)
    if not number:
        context.user_data["contact"] = True
        await message.reply_text(
            "Подтвердите свой номер кнопкой Telegram. Он нужен для поиска или создания бонусного счёта. "
            "Обычные сообщения с номером не открывают кабинет. Отмена — /cancel.",
            reply_markup=ReplyKeyboardMarkup([[KeyboardButton("Поделиться номером", request_contact=True)]],
                                            resize_keyboard=True, one_time_keyboard=True))
        return
    client = await asyncio.to_thread(profile, number, user.full_name or "")
    await message.reply_text(format_client_cabinet(client, number), reply_markup=get_cabinet_keyboard())


@guarded
async def contact(update, context):
    user, card = update.effective_user, update.message.contact
    if not context.user_data.get("contact") or not card or card.user_id != user.id:
        raise db.Invalid("Поделитесь своим контактом через кнопку в личном кабинете.")
    number = db.phone(card.phone_number)
    existing = await asyncio.to_thread(db.find, CLIENTS_WS, number)
    if not existing and await asyncio.to_thread(db.history, TX_WS, number):
        raise db.Invalid("Есть операции без профиля. Обратитесь в ателье для сверки номера.")
    await asyncio.to_thread(db.link, TG_LINKS_WS, user, number)
    await update.message.reply_text("Номер подтверждён.", reply_markup=get_client_reply_keyboard())
    await cabinet(update.message, context, user)


@guarded
async def cancel(update, context):
    context.user_data.clear()
    await update.message.reply_text("Ввод отменён. Принятые заказы можно отменить через «Мои заказы» до начала печати.", reply_markup=get_client_reply_keyboard())


async def show_history(message, number, count):
    rows = (await asyncio.to_thread(db.history, TX_WS, number))[:count]
    if not rows:
        await message.reply_text("По этому счёту пока нет операций.")
        return
    labels = {"purchase": "Покупка", "redeem": "Списание", "promo_review": "Отзыв", "refund": "Возврат", "birthday": "День рождения"}
    result = ["История операций · Москва"]
    for row in rows:
        try:
            stamp = datetime.fromisoformat(row["ts"])
            if not stamp.tzinfo:
                stamp = stamp.replace(tzinfo=timezone.utc)
            date = stamp.astimezone(timezone(timedelta(hours=3))).strftime("%d.%m.%Y %H:%M")
        except ValueError:
            date = "Дата неизвестна"
        label = labels.get(row["type"], "Операция")
        paid = db.money(row["amount"] or 0)
        bonus = db.money(row["bonus_delta"] or 0)
        result.append(f"{date} · {label} {paid:.2f} ₽ · {bonus:+.2f} бонусов")
    await message.reply_text("\n".join(result))



def describe_level(level: str) -> str:
    """Описание уровня для клиента (мотивационный текст)."""
    if level == "platinum":
        return (
            "Ваш уровень: Платинум ✨\n"
            "Вы — VIP гость нашего фото-ателье: 10% от каждой покупки возвращаются к Вам в виде бонусов.\n"
            "Бонусами можно оплатить до 30% суммы следующей покупки."
        )
    elif level == "gold":
        return (
            "Ваш уровень: Золото ⭐️\n"
            "Вы уже в числе наших любимых клиентов: 7% от каждой покупки возвращаются на бонусный счёт.\n"
            "Бонусами можно оплатить до 20% суммы следующей покупки."
        )
    else:
        return (
            "Ваш уровень: Серебро 💎\n"
            "С каждого заказа Вы получаете 5% в виде бонусов.\n"
            "Бонусами можно оплатить до 10% суммы следующей покупки."
        )


def format_client_cabinet(client, phone: str) -> str:
    """Текст личного кабинета для клиента."""
    name = (client.get("name") or "Клиент")[:120]
    level = client.get("level", "silver")
    turnover = db.money(client["turnover"])
    bonus = db.money(client["bonus_balance"])

    lvl_text = describe_level(level)

    # сколько до следующего уровня
    if level == "platinum":
        next_level_line = "Вы уже на максимальном уровне программы лояльности - ПЛАТИНУМ."
    elif level == "gold":
        need = max(0, 30000 - turnover)
        next_level_line = f"Следующий уровень — ПЛАТИНУМ (осталось потратить {need:.2f} рублей)."
    else:  # silver
        need = max(0, 10000 - turnover)
        next_level_line = f"Следующий уровень — ЗОЛОТО (осталось потратить {need:.2f} рублей)."

    threshold = 30000 if turnover >= 10000 else 10000
    filled = min(10, int(turnover * 10 / threshold))
    bar = "▰" * filled + "▱" * (10 - filled)
    text = (
        f"{name}, добро пожаловать в ваш личный кабинет программы лояльности 📸\n\n"
        f"Телефон: {phone}\n"
        f"Всего покупок на сумму: {turnover:.2f}₽\n"
        f"Бонусный счёт: {bonus:.2f} бонусов\n\n"
        f"{lvl_text}\n"
        "Начисление рассчитывается с суммы после списания бонусов.\n"
        f"{bar} {min(100, int(turnover*100/threshold))}%\n{next_level_line}\n\n"
        "Каждая печать фото, ксерокс, скан или другая услуга в ателье — это ещё один шаг к новым бонусам.\n"
        "Вы можете копить их и списывать частично за услуги 😉"
    )
    return text

def get_cabinet_keyboard() -> InlineKeyboardMarkup:
    keyboard = [
        st.button("🖨 Печать фотографий", "print"),
        st.button("📦 Мои заказы", "mine"),
        st.button("🎫 Показать карту", "card"),
        st.button("🔔 Напоминания и день рождения", "settings"),
        [InlineKeyboardButton("📜 История", callback_data="history")],
        [InlineKeyboardButton("📸 Перейти в канал", url="https://t.me/photo_himki_life")],
        [InlineKeyboardButton("📂 Отправить файл", callback_data="send_file")],
        [InlineKeyboardButton("💬 Оставить отзыв — +100 бонусов", callback_data="leave_review")],
    ]
    return InlineKeyboardMarkup(keyboard)

def get_client_reply_keyboard() -> ReplyKeyboardMarkup:
    buttons = [[KeyboardButton("Личный кабинет")]]
    return ReplyKeyboardMarkup(buttons, resize_keyboard=True)

# === HANDLERS ===

@guarded
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Приветствие клиента."""
    context.user_data.clear()

    if getattr(context, "args", None) and context.args[0].startswith("card_"):
        await refresh_roles()
        if update.effective_user.id not in ADMIN_IDS:
            raise db.Invalid("Показать этот код нужно сотруднику ателье.")
        number = st.scan(context.bot_data.setdefault("codes", {}), context.args[0][5:])
        await show_profile(update, context, number)
        return
    inline_kb = [
        [InlineKeyboardButton("🔐 Открыть личный кабинет", callback_data="cabinet_open")],
        [InlineKeyboardButton("Обработка персональных данных", callback_data="pdn_info")],
        [InlineKeyboardButton("Политика конфиденциальности", callback_data="privacy_policy")],
    ]

    text = (
        "Привет! Я бот программы лояльности фото-ателье.\n\n"
        "Каждый ваш визит — это не только красивые снимки и распечатки, "
        "но и бонусы, которые возвращаются к вам.\n\n"
        "Нажмите кнопку «Открыть личный кабинет», чтобы узнать свой уровень и количество бонусов.\n\n"
        "Для входа потребуется подтвердить свой номер через Telegram. "
        "Перед отправкой контакта ознакомьтесь с информацией об обработке данных."
    )

    if update.message:
        await update.message.reply_text(
            text,
            reply_markup=InlineKeyboardMarkup(inline_kb),
        )
        # липкая клавиатура только для не‑админов
        await update.message.reply_text(
            "При первом входе подтвердите номер через кнопку Telegram.",
            reply_markup=get_client_reply_keyboard(),
        )
    else:
        await update.callback_query.message.reply_text(
            text,
            reply_markup=InlineKeyboardMarkup(inline_kb),
        )
        await update.callback_query.message.reply_text(
             "При первом входе подтвердите номер через кнопку Telegram.",
            reply_markup=get_client_reply_keyboard(),
        )

def roles(ws):
    config = {r["key"]: r.get("value", "") for _, r in db.records(ws, st.CONFIG)}
    owner = int(os.getenv("OWNER_ID") or config.get("owner_id") or 0) or None
    extra = int(config.get("staff_id") or 0)
    staff = list(dict.fromkeys(i for i in (*BASE_STAFF, owner, extra) if i and i > 0))
    return owner, staff


async def refresh_roles():
    global OWNER
    if CRM:
        owner, staff = await asyncio.to_thread(roles, CRM.tabs["config"])
        OWNER = CRM.owner = owner
        ADMIN_IDS[:] = staff


@guarded
async def admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await refresh_roles()
    user = update.effective_user
    context.user_data.clear()
    if user.id not in ADMIN_IDS:
        await update.message.reply_text("⛔️ Доступ запрещён.")
        return
    await update.message.reply_text(
        ("🔑 Владелец.\n" if user.id == OWNER else "🔑 Рабочая касса.\n")
        + "Отправьте номер клиента из 10 цифр или с префиксом +7 или 8. Отмена — /cancel.",
        reply_markup=dialogs.staff_menu(user.id == OWNER) if CRM else None
    )
    context.user_data["admin_mode"] = True
    context.user_data["admin_step"] = "await_phone"

async def preview(message, context, review=False, spend=0):
    data = context.user_data
    number = data["admin_client_phone"]
    client = await asyncio.to_thread(db.find, CLIENTS_WS, number)
    if not client:
        raise db.Invalid("Профиль не найден. Откройте /admin.")
    total = data.get("total", 0)
    result = db.quote(client, total, spend, review)
    code = secrets.token_hex(8)
    data["draft"] = dict(id=code, phone=number, review=review, total=total, spend=spend,
                         before=(client["turnover"], client["bonus_balance"]), result=result)
    data["admin_step"] = "confirm"
    summary = ("Проверенный отзыв · +100 бонусов" if review else
               f"Чек {total:.2f} ₽ · списать {spend:.2f}\nК оплате {result['paid']:.2f} ₽"
               f" · начислить {result['earned']:.0f}")
    await message.reply_text(
        f"Клиент {number}\n{summary}\nБаланс после операции {result['balance']:.2f}\nПодтвердить?",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("Подтвердить", callback_data="admin_ok:" + code),
            InlineKeyboardButton("Отменить", callback_data="admin_cancel:" + code)]]))


async def checkout(query, context, action):
    data = context.user_data
    operation, _, key = action.partition(":")
    if operation in ("admin_ok", "admin_cancel"):
        draft = data.get("draft")
        if not draft or draft["id"] != key or data.get("admin_step") != "confirm":
            raise db.Invalid("Чек уже обработан или устарел. Откройте /admin.")
        data.clear()
        if operation == "admin_cancel":
            await query.edit_message_text("Операция отменена. Новый клиент — /admin.")
            return
        draft["actor"] = query.from_user.id
        result = await asyncio.to_thread(db.commit, GS_SHEET, CLIENTS_WS, TX_WS, draft)
        summary = (f"Фото Химки · {'Отзыв' if draft['review'] else 'Покупка'}\n"
                   f"Оплачено {result['paid']:.2f} ₽ · списано {result['spend']:.2f}\n"
                   f"Начислено {result['earned']:.0f} · баланс {result['balance']:.2f}")
        await query.edit_message_text(f"✅ Записано для {draft['phone']}\n{summary}\nНовая операция — /admin.")
        try:
            links = await asyncio.to_thread(db.verified, TG_LINKS_WS)
            for uid, number in links.items():
                if number == draft["phone"]:
                    await context.bot.send_message(chat_id=uid, text=summary)
        except Exception as exc:
            print("Notification error:", type(exc).__name__)
            await query.message.reply_text("Чек записан, но уведомление не доставлено.")
        return
    if not key or data.get("session") != key or data.get("admin_step") != "menu":
        raise db.Invalid("Это меню устарело. Откройте /admin.")
    if operation == "admin_history":
        await show_history(query.message, data["admin_client_phone"], 20)
    elif operation == "admin_bonus_review":
        rows = await asyncio.to_thread(db.history, TX_WS, data["admin_client_phone"])
        if any(r["type"] == "promo_review" for r in rows):
            raise db.Invalid("Бонус за отзыв по этому номеру уже выдавался.")
        await preview(query.message, context, review=True)
    elif operation == "admin_purchase":
        data["admin_step"] = "total"
        await query.edit_message_text(f"Клиент {data['admin_client_phone']}. Введите полную сумму чека до списания бонусов. Отмена — /cancel.")




@guarded
async def button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработка нажатий на Inline-кнопки."""
    query = update.callback_query
    await query.answer()
    data = query.data
    user = update.effective_user
    if not isinstance(data, str):
        return
    if CRM and (data.startswith("admin_") or data.startswith("s:") and
                data.split(":")[1] in ("queue", "view", "files", "move", "report", "price", "scan", "returns", "reason", "refund", "offer", "editoffer", "saveoffer", "pauseoffer")):
        await refresh_roles()
    if data.startswith("s:"):
        if not CRM:
            raise db.Invalid("Раздел временно недоступен. Попробуйте позже.")
        await CRM.callback(update, context, data[2:])
        return
    if data.startswith("admin_"):
        if user.id not in ADMIN_IDS or not context.user_data.get("admin_mode"):
            raise db.Invalid("Доступ закрыт. Для входа сотрудника используйте /admin.")
        await checkout(query, context, data)
        return
    if data == "cabinet_open":
        await cabinet(query.message, context, user)
        return

    if data == "pdn_info":
        await query.message.reply_text(
            "Обработка персональных данных:\n\n"
            "Отправляя номер телефона и используя бота программы лояльности, "
            "вы даёте согласие на обработку ваших персональных данных в целях ведения "
            "программы лояльности, учёта покупок, начисления и списания бонусов, "
            "а также для обратной связи по услугам фото-ателье.\n\n"
            "Для этого используем номер телефона, имя, Telegram ID и ник, историю покупок и бонусов. "
            "При отправке файлов их получают сотрудники ателье."
        )
        return

    if data == "privacy_policy":
        await query.message.reply_text(
            "Политика конфиденциальности:\n\n"
            "Мы храним имя, номер телефона, Telegram ID/ник и историю операций по бонусам "
            "в защищённых сервисах (в том числе Google Sheets) с ограниченным доступом. "
            "Данные используются только для работы программы лояльности «Фото Химки», "
            "отображения кабинета и истории покупок. Сервис работает на Render. "
            "Для печати сохраняются параметры заказа и ссылки на файлы Telegram до выдачи или отмены. "
            "Копии в чатах остаются. День и месяц рождения и согласие на рассылки указываются добровольно. "
            "Для уточнения или удаления данных обратитесь в ателье."
        )
        return

    # История операций
    if data not in ("history", "send_file", "leave_review"):
        return
    number = (await asyncio.to_thread(db.verified, TG_LINKS_WS)).get(user.id)
    if not number:
        await cabinet(query.message, context, user)
        return
    context.user_data.clear()
    if data == "history":
        await show_history(query.message, number, 10)
        return
    if data == "send_file":
        context.user_data["upload"] = "file"
        await query.message.reply_text(
            "Пришлите сюда файл или фото, которое вы хотите передать мастеру. "
            "Мы перешлём его администратору."
        )
        return
        
    if data == "leave_review":
        context.user_data["upload"] = "review"
        await query.message.reply_text(
            f"Если вы уже оставили отзыв о «Фото Химки», отправьте его скриншот для проверки.\n"
            f"{YANDEX_REVIEW_URL}\nПосле проверки сотрудник может начислить 100 бонусов один раз. "
            "Оценка на решение не влияет. Отмена — /cancel."
        )
        return

@guarded
async def handle_file(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user

    if context.user_data.get("mode") == "upload":
        await dialogs.file(update.message, context.user_data)
        return
    mode = context.user_data.get("upload")
    if not mode:
        raise db.Invalid("Сначала выберите отправку файла или отзыва в личном кабинете.")
    number = (await asyncio.to_thread(db.verified, TG_LINKS_WS)).get(user.id)
    if not number:
        raise db.Invalid("Подтвердите номер в личном кабинете.")
    label = "Скриншот отзыва" if mode == "review" else "Файл для мастера"
    delivered = False
    for admin_id in ADMIN_IDS:
        try:
            await update.effective_message.forward(chat_id=admin_id)
            delivered = True
            await context.bot.send_message(chat_id=admin_id, text=f"{label} · {number} · @{user.username or '—'}")
        except Exception as exc:
            print("Forward error:", type(exc).__name__)
    if not delivered:
        raise db.Invalid("Файл не доставлен. Повторите отправку или свяжитесь с ателье.")
    context.user_data.pop("upload", None)
    await update.message.reply_text("Скриншот передан на проверку." if mode == "review" else "Файл передан мастеру.")

async def show_profile(update, context, number):
    data = context.user_data
    data.clear()
    client = await asyncio.to_thread(profile, number)
    data["admin_mode"] = True
    key = secrets.token_hex(8)
    data.update(admin_client_phone=number, session=key, admin_step="menu")
    keyboard = [[InlineKeyboardButton(label, callback_data=action + ":" + key)] for label, action in (
        ("🧾 Покупка / списание", "admin_purchase"),
        ("📜 История", "admin_history"),
        ("🎁 Проверенный отзыв +100", "admin_bonus_review"))]
    if update.effective_user.id == OWNER and CRM:
        keyboard.append(st.button("↩ Полный возврат", "returns:" + key + ":0"))
    await update.message.reply_text(
        f"{client.get('name') or 'Клиент'} · {number}\nУровень {client['level']}\n"
        f"Оборот {client['turnover']:.2f} ₽ · баланс {client['bonus_balance']:.2f}",
        reply_markup=InlineKeyboardMarkup(keyboard))
    return


@guarded
async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Обработка текстовых сообщений (телефон, суммы и т.д.)."""
    text = (update.message.text or "").strip()
    user = update.effective_user

    # Быстрая кнопка с reply‑клавиатуры
    data = context.user_data
    if text == "Личный кабинет":
        await cabinet(update.message, context, user)
        return
    if CRM and (data.get("admin_mode") or data.get("mode") in ("price", "reason", "scan", "offer")):
        await refresh_roles()
    if data.get("mode") == "scan" and user.id in ADMIN_IDS:
        number = st.scan(context.bot_data.setdefault("codes", {}), text)
        await show_profile(update, context, number)
        return
    if data.get("mode") and CRM:
        await CRM.text(update, context)
        return
    if data.get("contact"):
        raise db.Invalid("Воспользуйтесь кнопкой «Поделиться номером». Ввод номера текстом не подходит.")
    if data.get("admin_mode") and user.id in ADMIN_IDS:
        step = data["admin_step"]
        if step == "await_phone":
            number = db.phone(text)
            await show_profile(update, context, number)
            return
        if step == "total":
            total = db.money(text, positive=True)
            client = await asyncio.to_thread(db.find, CLIENTS_WS, data["admin_client_phone"])
            if not client:
                raise db.Invalid("Клиент не найден. Повторите /admin.")
            maximum = db.limit(client["turnover"], client["bonus_balance"], total)
            data["total"] = total
            if not maximum:
                await preview(update.message, context)
                return
            data["admin_step"] = "spend"
            await update.message.reply_text(
                f"Чек {total:.2f} ₽. Доступно до {maximum:.2f} бонусов. "
                "Введите сумму списания или 0, если клиент платит полностью.")
            return
        if step == "spend":
            await preview(update.message, context, spend=db.money(text))
            return
        await update.message.reply_text("Используйте кнопки текущего меню или /cancel.")
        return
    await update.message.reply_text(
        "Сообщение не распознано.\n\n"
        "Клиент: используйте /start, чтобы открыть личный кабинет.\n"
        "Админ: используйте /admin для работы с клиентами."
    )


# === MAIN ===

@guarded
async def identity(update, context):
    uid = update.effective_user.id
    role = "владелец" if uid == OWNER else "касса" if uid in ADMIN_IDS else "клиент"
    await update.message.reply_text(f"Ваш Telegram ID — {uid}\nДоступ — {role}.")


async def reminders(context):
    await marketing.run(context.bot, CRM.tabs, CLIENTS_WS, TX_WS, TG_LINKS_WS, YANDEX_REVIEW_URL, GS_SHEET)


def main():
    global OWNER, CRM
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is not set in environment")

    if not BASE_URL:
        raise RuntimeError("BASE_URL is not set in environment")

    init_gs()
    if GS_SHEET is None:
        raise RuntimeError("Google Sheets is not configured")

    try:
        tabs = st.setup(GS_SHEET)
        OWNER, staff = roles(tabs["config"])
        ADMIN_IDS[:] = staff
        CRM = dialogs.Studio(GS_SHEET, CLIENTS_WS, TX_WS, TG_LINKS_WS, ADMIN_IDS, OWNER, tabs)
        print("Studio ready", flush=True)
    except Exception as exc:
        print("Studio unavailable:", type(exc).__name__, flush=True)

    application = Application.builder().token(BOT_TOKEN).build()

    if CRM:
        application.job_queue.run_daily(reminders, time=datetime.min.replace(hour=8, tzinfo=timezone.utc).timetz())
        now = datetime.now(fin.MSK)
        if now.hour == 11 and now.minute < 30:
            application.job_queue.run_once(reminders, when=10)
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("cancel", cancel))
    application.add_handler(MessageHandler(filters.CONTACT, contact))
    application.add_handler(CommandHandler("admin", admin))
    application.add_handler(CommandHandler("id", identity))
    application.add_handler(CallbackQueryHandler(button))
    application.add_handler(MessageHandler(
        (filters.PHOTO | filters.Document.ALL | filters.VIDEO) & ~filters.COMMAND,
        handle_file,
    ))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

    # URL, по которому Telegram будет стучаться
    webhook_path = "telegram"
    webhook_url = f"{BASE_URL.rstrip('/')}/{webhook_path}"
    print("Starting loyalty bot with webhook...", flush=True)
    application.run_webhook(
        listen="0.0.0.0",
        port=PORT,
        url_path=webhook_path,
        webhook_url=webhook_url,
        secret_token=os.getenv("WEBHOOK_SECRET") or secrets.token_urlsafe(32),
    )


if __name__ == "__main__":
    main()
