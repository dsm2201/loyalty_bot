from decimal import Decimal as D
from types import SimpleNamespace
import unittest
from unittest.mock import patch, AsyncMock, Mock

import loyalty as db
import loyalty_bot as bot


PHONE = "79000000001"


def sheet(columns, *rows):
    ws = Mock()
    ws.get_all_values.return_value = [columns, *rows]
    ws.row_values.return_value = columns
    ws.col_values.return_value = []
    ws.col_count = 6
    ws.id = 7
    return ws


class Ledger(unittest.TestCase):
    def setUp(self):
        self.client = dict(turnover=D("0"), bonus_balance=D("200"))

    def test_phone(self):
        for value in ["+7 (900) 000-00-01", "89000000001", "9000000001", PHONE]:
            self.assertEqual(db.phone(value), PHONE)
        for value in ["", "777", "900000001", "x9000000001", "19000000001"]:
            with self.assertRaises(db.Invalid):
                db.phone(value)

    def test_wrong_amounts(self):
        for value in ("nan", "-100", "inf", "1.009", "1e2", "0", "99999999999"):
            with self.assertRaises(db.Invalid):
                db.money(value, positive=True)
        self.assertEqual(db.money("50,11"), D("50.11"))

    def test_limits(self):
        for turnover, cap in [(9999,100), (10000,200), (29999,200), (30000,300)]:
            self.assertEqual(db.limit(D(turnover), D(1000), D(1000)), cap)
        self.assertEqual(db.limit(D(0), D(500), D("123.49")), D("12.34"))
        self.assertEqual(db.limit(D(0), D(2), D(500)), 2)

    def test_checkout(self):
        result = db.quote(self.client, "1000", "100")
        self.assertEqual(result["paid"], 900)
        self.assertEqual(result["balance"], 145)
        self.assertEqual(result["earned"], 45)
        for bad in ("-10", "100.01", "201", "NaN"):
            with self.assertRaises(db.Invalid):
                db.quote(self.client, "1000", bad)

    def test_promotion(self):
        self.client["turnover"] = D("9900")
        result = db.quote(self.client, "100", 0)
        self.assertEqual(result["level"], "gold")
        self.assertEqual(result["earned"], 7)
        self.assertEqual(db.quote(self.client, "100", 10)["level"], "silver")

    def test_dupe(self):
        with self.assertRaises(db.Invalid):
            db.find(sheet(db.CLIENT, [PHONE], ["89000000001"]), PHONE)

    def test_links(self):
        ws = sheet(db.LINK, ["3", "", "", PHONE, "yesterday"])
        self.assertEqual(db.verified(ws), {})
        user = SimpleNamespace(id=3, username=None, first_name="Имя")
        db.link(ws, user, PHONE)
        self.assertEqual(ws.update.call_args.kwargs["range_name"], "A2:F2")
        ws = sheet(db.LINK + ["verified_at"], ["4", "", "", PHONE, "", "now"])
        with self.assertRaises(db.Invalid):
            db.link(ws, user, PHONE)

    def test_unknown_header(self):
        with self.assertRaises(db.Invalid):
            db.find(sheet(["name", "phone"]), PHONE)


class Dialog(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.doc = Mock()
        self.c = sheet(db.CLIENT, ["89000000001", "Тест", "", "0", "200", "silver"])
        self.t = sheet(db.TX)
        self.t.id = 9
        self.links = sheet(db.LINK)
        self.enterContext(patch.multiple(bot, GS_SHEET=self.doc, CLIENTS_WS=self.c, TX_WS=self.t,
                                         TG_LINKS_WS=self.links, ADMIN_IDS=[42]))
        self.u = SimpleNamespace(id=42, full_name="Тест", username="fake", first_name="Тест")
        self.msg = AsyncMock()
        self.query = AsyncMock()
        self.query.message = self.msg
        self.update = SimpleNamespace(effective_user=self.u, effective_message=self.msg, message=self.msg,
                                      effective_chat=SimpleNamespace(type="private"), callback_query=self.query)
        self.ctx = SimpleNamespace(user_data={}, bot=AsyncMock())

    async def write(self, text):
        self.msg.text = text
        await bot.handle_text(self.update, self.ctx)

    async def click(self, data):
        self.query.data = data
        await bot.button(self.update, self.ctx)

    async def prepare(self):
        await bot.admin(self.update, self.ctx)
        await self.write(PHONE)
        await self.click("admin_purchase:" + self.ctx.user_data["session"])
        await self.write("1000")
        await self.write("100")
        return "admin_ok:" + self.ctx.user_data["draft"]["id"]

    async def test_atomic_confirmation(self):
        key = await self.prepare()
        self.doc.batch_update.assert_not_called()
        await self.click(key)
        await self.click(key)
        self.doc.batch_update.assert_called_once()
        requests = self.doc.batch_update.call_args.args[0]["requests"]
        self.assertEqual(len(requests), 2)
        update = requests[0]["updateCells"]
        self.assertEqual(update["start"], {"sheetId":7, "rowIndex":1, "columnIndex":3})
        self.assertEqual(update["rows"][0], db.cells([900,145,"silver"]))
        rows = requests[1]["appendCells"]["rows"]
        self.assertEqual([r["values"][3]["userEnteredValue"]["numberValue"] for r in rows], [-100,45])

    async def test_no_false_success(self):
        key = await self.prepare()
        self.doc.batch_update.side_effect = TimeoutError()
        await self.click(key)
        self.ctx.bot.send_message.assert_not_awaited()
        self.assertIn("проверьте историю", self.msg.reply_text.call_args.args[0])

    async def test_cancel(self):
        key = await self.prepare()
        await bot.cancel(self.update, self.ctx)
        await self.click(key)
        self.doc.batch_update.assert_not_called()

    async def test_stale(self):
        key = await self.prepare()
        self.c.get_all_values.return_value[1][4] = "199"
        await self.click(key)
        self.doc.batch_update.assert_not_called()

    async def test_review(self):
        await bot.admin(self.update, self.ctx)
        await self.write(PHONE)
        await self.click("admin_bonus_review:" + self.ctx.user_data["session"])
        key = "admin_ok:" + self.ctx.user_data["draft"]["id"]
        self.t.get_all_values.return_value.append([PHONE, "promo_review", "0", "100", "", ""])
        await self.click(key)
        self.doc.batch_update.assert_not_called()

    async def test_wrong_contact(self):
        await self.click("cabinet_open")
        await self.write(PHONE)
        self.msg.contact = SimpleNamespace(user_id=99, phone_number=PHONE)
        await bot.contact(self.update, self.ctx)
        self.c.get_all_values.assert_not_called()
        self.links.append_row.assert_not_called()

    async def test_contact_ok(self):
        await self.click("cabinet_open")
        self.msg.contact = SimpleNamespace(user_id=42, phone_number=PHONE)
        self.links.append_row.side_effect = lambda row, **kw: self.links.get_all_values.return_value.extend([row])
        self.links.get_all_values.return_value = [db.LINK + ["verified_at"]]
        await bot.contact(self.update, self.ctx)
        self.assertIn("200.00", self.msg.reply_text.call_args.args[0])

    async def test_private(self):
        self.update.effective_chat.type = "group"
        await bot.admin(self.update, self.ctx)
        self.msg.reply_text.assert_not_awaited()

    async def test_only_admin(self):
        key = await self.prepare()
        self.u.id = 77
        await self.click(key)
        self.doc.batch_update.assert_not_called()

    async def test_failed_file(self):
        self.links.get_all_values.return_value = [db.LINK + ["verified_at"], ["42","","",PHONE,"","ok"]]
        await self.click("send_file")
        self.msg.forward.side_effect = RuntimeError()
        await bot.handle_file(self.update, self.ctx)
        self.assertIn("не доставлен", self.msg.reply_text.call_args.args[0])

    def test_webhook(self):
        with patch.object(bot, "init_gs"), patch.object(bot, "BASE_URL", "https://example.org/"), \
                patch.object(bot, "BOT_TOKEN", "1234:test"), patch.object(bot.Application, "run_webhook", autospec=True) as run:
            bot.main()
        args = run.call_args.kwargs
        self.assertEqual(args["webhook_url"], "https://example.org/telegram")
        self.assertTrue(args["secret_token"])
