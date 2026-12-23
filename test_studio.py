from datetime import datetime, timedelta
from decimal import Decimal as D
from unittest import TestCase, IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

import dialogs
import finance as fin
import loyalty as db
import loyalty_bot as bot
import marketing
import studio as st
from test_loyalty import PHONE, sheet
import test_loyalty


def table(columns, *data):
    ws = sheet(columns, *data)
    rows = ws.get_all_values.return_value
    ws.append_row.side_effect = lambda row, **kw: rows.append([str(v) for v in row])

    def update(range_name, values, raw=True):
        index = int(range_name[1:]) - 1
        col = ord(range_name[0]) - ord("A")
        rows[index][col:col+len(values[0])] = values[0]
    ws.update.side_effect = update
    return ws


class StudioTests(TestCase):
    def setUp(self):
        self.prices = table(st.PRICES, ["10x15","мат","12,50","1"])
        self.orders = table(st.ORDERS)
        self.draft = dict(format="10x15", paper="мат", copies=2, files=[["photo","a"],["document","b"]],
                          id="order", price=D("12.50"))
        self.tag = "abcdef1234567890"
        self.now = datetime.now(fin.MSK)
        self.txs = [dict(zip(db.TX, [PHONE, kind, amount, delta, self.now.isoformat(), "#"+self.tag]))
                    for kind, amount, delta in [("purchase","900","45"),("redeem","0","-100")]]
        self.client = {"turnover":D(900),"bonus_balance":D(145)}

    def test_orders(self):
        self.assertEqual(st.estimate(self.draft), 50)
        st.create(self.orders,self.prices,5,PHONE,self.draft)
        with self.assertRaises(db.Invalid):
            st.create(self.orders,self.prices,5,PHONE,self.draft)
        for stage in ["work","ready","done"]:
            row = st.transition(self.orders, "order",stage,1,True)
            self.assertEqual(row["status"],stage)
        self.assertFalse(st.get_order(self.orders,"order")[1]["originals"])

    def test_order_acl(self):
        st.create(self.orders,self.prices,5,PHONE,self.draft)
        for uid, target in [(5,"ready"),(6,"cancel")]:
            with self.assertRaises(db.Invalid):
                st.transition(self.orders,"order",target,uid,False)
        st.transition(self.orders,"order","cancel",5,False)
        with self.assertRaises(db.Invalid):
            st.transition(self.orders,"order","work",1,True)

    def test_price(self):
        self.prices.get_all_values.return_value[1][2] = ""
        with self.assertRaises(db.Invalid):
            st.create(self.orders,self.prices,5,PHONE,self.draft)
        self.draft["price"] = None
        st.create(self.orders,self.prices,5,PHONE,self.draft)
        with self.assertRaises(db.Invalid):
            st.transition(self.orders,"order","work",1,True)
        st.set_price(self.orders,"order","10.25",1)
        self.assertEqual(st.transition(self.orders,"order","work",1,True)["amount"],"10.25")

    def test_card(self):
        codes = {}
        token,img=st.card(codes,PHONE,"photo_himki_bot")
        self.assertTrue(img.read().startswith(b"\x89PNG"))
        self.assertEqual(st.scan(codes,token),PHONE)
        with self.assertRaises(db.Invalid):
            st.scan(codes,token)
        with self.assertRaises(db.Invalid):
            st.scan({"expired":(0,PHONE)},"expired")

    def test_refund(self):
        q = fin.refund_quote(self.client,self.txs,self.tag)
        self.assertEqual((q["turnover"],q["balance"]),(0,200))
        with self.assertRaises(db.Invalid):
            fin.refund_quote(self.client,self.txs+[dict(self.txs[0], type="refund")],self.tag)
        with self.assertRaises(db.Invalid):
            fin.refund_quote(dict(self.client,bonus_balance=D(0)),self.txs[:1],self.tag)

    def test_atomic_refund(self):
        doc=Mock()
        clients=sheet(db.CLIENT,[PHONE,"","","900","145","silver"])
        ledger=sheet(db.TX,*[list(row.values()) for row in self.txs])
        draft=dict(key=self.tag,number=PHONE,quote=fin.refund_quote(self.client,self.txs,self.tag),reason="Ошибка")
        fin.refund(doc,clients,ledger,draft,42)
        requests=doc.batch_update.call_args.args[0]["requests"]
        self.assertEqual(requests[0]["updateCells"]["rows"],[db.cells([0,200,"silver"])])
        self.assertEqual(requests[1]["appendCells"]["rows"][0]["values"][2]["userEnteredValue"]["numberValue"],-900)

    def test_report(self):
        report=fin.report(self.txs,"day",self.now.date())
        self.assertIn("900.00",report)
        self.assertIn("списано 100.00",report)
        reverse=dict(self.txs[0], type="refund", amount="-900", bonus_delta="55")
        self.assertFalse(fin.sales(self.txs+[reverse]))
        self.assertIn("вычетом возвратов 0.00",fin.report(self.txs+[reverse],"month",self.now.date()))

    def test_campaign(self):
        for age, expected in [(1,"welcome"),(7,"feedback"),(30,"balance"),(60,"offer")]:
            day=self.now.date()+timedelta(days=age)
            rule=marketing.campaign(day,self.client,self.txs[:1],{"consent":"on"},{"offer_60":"Привет"})
            self.assertEqual(rule[0],expected)
            self.assertIsNone(marketing.campaign(day,self.client,self.txs[:1],{"consent":"off"},{}))
        self.assertIsNone(marketing.campaign(day,self.client,self.txs[:1],{"consent":"on"},{}))
        self.assertEqual(marketing.campaign(day,self.client,[],{"consent":"on","birthday":day.strftime("%d.%m")},{})[0],"birthday")

    def test_birthday_award(self):
        doc = Mock()
        clients = table(db.CLIENT,[PHONE,"","","200","3","silver"])
        ledger = table(db.TX)
        config = table(st.CONFIG,["birthday_bonus","0"])
        self.assertFalse(marketing.birthday_award(doc,clients,ledger,PHONE,"2026",config))
        config.get_all_values.return_value[1][1] = "100"
        self.assertTrue(marketing.birthday_award(doc,clients,ledger,PHONE,"2026",config))
        ledger.append_row([PHONE,"birthday",0,100,db.utc(),"birthday-2026"])
        self.assertFalse(marketing.birthday_award(doc,clients,ledger,PHONE,"2026",config))
        doc.batch_update.assert_called_once()

    def test_prefs(self):
        ws=table(st.PREFS)
        st.preference(ws,5,birthday="01.01")
        self.assertEqual(st.preferences(ws)[5][1]["consent"],"off")
        st.preference(ws,5,consent="on")
        self.assertEqual(st.preferences(ws)[5][1]["birthday"],"01.01")
        st.preference(ws,5,consent="off")
        self.assertEqual(st.preferences(ws)[5][1]["consent"],"off")

    def test_reserve(self):
        ws=table(st.EVENTS)
        self.assertEqual(marketing.reserve(ws,5,"birthday","2026"),2)
        self.assertIsNone(marketing.reserve(ws,5,"birthday","2026"))


class DialogTests(IsolatedAsyncioTestCase):
    def setUp(self):
        test_loyalty.Dialog.setUp(self)
        self.enterContext(patch.object(bot,"BASE_STAFF",(42,)))
        self.tabs=dict(config=table(st.CONFIG,["owner_id","43"]), orders=table(st.ORDERS), prices=table(st.PRICES,["10x15","мат","20","1"]),
                       prefs=table(st.PREFS), events=table(st.EVENTS))
        self.links.get_all_values.return_value=[db.LINK+["verified_at"],["42","","",PHONE,"","now"]]
        self.crm=dialogs.Studio(self.doc,self.c,self.t,self.links,[42],43,self.tabs)
        self.enterContext(patch.multiple(bot,CRM=self.crm,OWNER=43))
        self.ctx.bot_data={}

    click=test_loyalty.Dialog.click
    write=test_loyalty.Dialog.write

    async def test_roles(self):
        await self.click("s:report:day")
        self.t.get_all_values.assert_not_called()
        self.assertIn("владельцу",self.msg.reply_text.call_args.args[0])
        self.u.id=43
        await self.click("s:report:day")
        self.t.get_all_values.assert_called_once()

    async def test_print(self):
        await self.click("s:print")
        key=self.ctx.user_data["print"]["id"]
        await self.click(f"s:size:{key}:0")
        await self.click(f"s:paper:{key}:0")
        await self.write("3")
        self.msg.document=None
        self.msg.photo=[Mock(file_id="photo")]
        await bot.handle_file(self.update,self.ctx)
        await self.click(f"s:submit:{key}:1")
        self.assertEqual(st.get_order(self.tabs["orders"],key)[1]["amount"],"60")
        await self.click(f"s:submit:{key}:1")
        self.tabs["orders"].append_row.assert_called_once()

    async def test_qr(self):
        self.ctx.bot.username="photo_himki_bot"
        await self.click("s:card")
        code=next(iter(self.ctx.bot_data["codes"]))
        await self.click("s:scan")
        await self.write(code)
        self.assertEqual(self.ctx.user_data["admin_client_phone"],PHONE)

    async def test_no_consent(self):
        self.tabs["config"]=table(st.CONFIG)
        await marketing.run(AsyncMock(),self.tabs,self.c,self.t,self.links,"https://example.org")
        self.tabs["events"].append_row.assert_not_called()


    def test_application(self):
        with patch.object(bot, "init_gs"), patch.object(bot, "BASE_URL", "https://example.org/"), \
                patch.object(bot, "BOT_TOKEN", "1234:test"), patch.object(bot.Application, "run_webhook", autospec=True) as run, \
                patch.object(st, "setup", return_value=self.tabs), patch.object(bot, "ADMIN_IDS", [42]):
            bot.main()
        app = run.call_args.args[0]
        self.assertIn(43,bot.CRM.staff)
        self.assertTrue(any(job.callback == bot.reminders for job in app.job_queue.jobs()))

    async def test_switch_price(self):
        st.create(self.tabs["orders"],self.tabs["prices"],5,PHONE,dict(
            format="10x15",paper="мат",copies=1,files=[["photo","a"]],id="ab",price=D(20)))
        self.u.id=6
        await self.click("s:files:ab")
        self.msg.reply_photo.assert_not_awaited()
        await self.click("s:move:ab:work")
        self.assertEqual(st.get_order(self.tabs["orders"],"ab")[1]["status"],"new")

    async def test_offer(self):
        self.tabs["config"].append_row(["offer_60",""])
        await self.click("s:editoffer")
        self.assertNotIn("mode", self.ctx.user_data)
        self.u.id=43
        await self.click("s:editoffer")
        await self.write("Баланс {balance}")
        key = self.ctx.user_data["token"]
        await self.click("s:saveoffer:"+key)
        self.assertEqual(self.tabs["config"].get_all_values.return_value[-1][1],"Баланс {balance}")
        await self.click("s:pauseoffer")
        self.assertEqual(self.tabs["config"].get_all_values.return_value[-1][1],"")
