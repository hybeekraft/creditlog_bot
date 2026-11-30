import os
import sqlite3
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ["BOT_TOKEN"] = "123456:TEST_TOKEN_FOR_UNITTESTS"
os.environ["ADMIN_IDS"] = "111222333"
os.environ["DB_PATH"] = ":memory:"
os.environ["RESELLER_API_KEY"] = "test_key"
os.environ["RESELLER_BASE_URL"] = "https://api.renqis.online/api/reseller/v1"

import bot
import onchain
from reseller import ResellerClient, ResellerAPIError


class TestResellerClient(unittest.IsolatedAsyncioTestCase):
    async def test_get_products_parsing(self):
        client = ResellerClient(api_key="test_key")
        mock_response = [
            {
                "productId": "gemini-1",
                "name": "Gemini 18 Months",
                "description": "Activation link",
                "price": 0.72,
                "stock": 50,
            },
            {
                "id": "canva-pro",
                "title": "Canva Pro 1 Year",
                "cost": 1.50,
            }
        ]

        with patch.object(client, "_request", new=AsyncMock(return_value=mock_response)):
            products = await client.get_products()
            self.assertEqual(len(products), 2)
            self.assertEqual(products[0]["id"], "gemini-1")
            self.assertEqual(products[0]["name"], "Gemini 18 Months")
            self.assertEqual(products[0]["price_cents"], 72)
            self.assertEqual(products[0]["price_usd"], 0.72)
            self.assertEqual(products[0]["stock"], 50)

            self.assertEqual(products[1]["id"], "canva-pro")
            self.assertEqual(products[1]["price_cents"], 150)
            self.assertIsNone(products[1]["stock"])

    async def test_create_order_extracts_value(self):
        client = ResellerClient(api_key="test_key")
        mock_order_response = {
            "ok": True,
            "order": {
                "orderCode": "ORD-9988",
                "productId": "gemini-1",
                "value": "https://supplier.example.com/activate/token-abc123xyz"
            }
        }

        with patch.object(client, "_request", new=AsyncMock(return_value=mock_order_response)):
            order = await client.create_order("gemini-1", quantity=1)
            self.assertEqual(order["order_code"], "ORD-9988")
            self.assertEqual(order["value"], "https://supplier.example.com/activate/token-abc123xyz")

    async def test_get_balance(self):
        client = ResellerClient(api_key="test_key")
        mock_bal = {"balance": 45.50, "currency": "USD"}
        with patch.object(client, "_request", new=AsyncMock(return_value=mock_bal)):
            res = await client.get_balance()
            self.assertEqual(res["balance"], 45.50)
            self.assertEqual(res["currency"], "USD")

    async def test_missing_api_key_raises(self):
        client = ResellerClient(api_key="")
        with self.assertRaises(ResellerAPIError):
            await client.get_products()

    async def test_create_order_extracts_tokens_and_items_list(self):
        client = ResellerClient(api_key="test_key")
        mock_resp = {
            "order": {
                "id": "ORD-1234",
                "tokens": ["KEY-AAAA-BBBB", "KEY-CCCC-DDDD"]
            }
        }
        with patch.object(client, "_request", new=AsyncMock(return_value=mock_resp)):
            order = await client.create_order("canva-1", quantity=2)
            self.assertEqual(order["order_code"], "ORD-1234")
            self.assertEqual(order["value"], "KEY-AAAA-BBBB\nKEY-CCCC-DDDD")

    async def test_create_order_extracts_list_of_dicts(self):
        client = ResellerClient(api_key="test_key")
        mock_resp = {
            "order": {
                "id": "ORD-5678",
                "items": [{"code": "CODE-1111"}, {"pin": "PIN-2222"}]
            }
        }
        with patch.object(client, "_request", new=AsyncMock(return_value=mock_resp)):
            order = await client.create_order("card-1", quantity=2)
            self.assertEqual(order["order_code"], "ORD-5678")
            self.assertEqual(order["value"], "CODE-1111\nPIN-2222")


class TestSupplierRegistry(unittest.IsolatedAsyncioTestCase):
    def test_registry_register_and_get(self):
        from reseller import SupplierRegistry
        reg = SupplierRegistry()
        c1 = ResellerClient(base_url="https://api1.example.com", api_key="k1")
        c2 = ResellerClient(base_url="https://api2.example.com", api_key="k2")

        reg.register("gemini", c1, is_default=True)
        reg.register("streaming", c2)

        self.assertEqual(reg.get("gemini"), c1)
        self.assertEqual(reg.get("streaming"), c2)
        self.assertEqual(reg.get(), c1)  # default
        self.assertEqual(reg.default_name(), "gemini")

    def test_registry_from_env(self):
        from reseller import SupplierRegistry
        with patch.dict(os.environ, {
            "RESELLER_BASE_URL": "https://api-default.com",
            "RESELLER_API_KEY": "def_key",
            "SUPPLIER_VENDORB_URL": "https://api-vendorb.com",
            "SUPPLIER_VENDORB_KEY": "vendorb_key",
        }):
            reg = SupplierRegistry.from_env()
            self.assertIn("default", reg.list_suppliers())
            self.assertIn("vendorb", reg.list_suppliers())
            self.assertEqual(reg.get("vendorb").base_url, "https://api-vendorb.com")
            self.assertEqual(reg.get("vendorb").api_key, "vendorb_key")


class TestGuestCheckoutAndPurchases(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        bot.db = sqlite3.connect(":memory:", isolation_level=None)
        bot.db.row_factory = sqlite3.Row
        bot.db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS users(
          id INTEGER PRIMARY KEY,
          lang TEXT DEFAULT 'en',
          currency TEXT DEFAULT 'USD',
          created TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS products(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          name TEXT NOT NULL,
          description TEXT DEFAULT '',
          price INTEGER NOT NULL,
          active INTEGER DEFAULT 1,
          supplier_product_id TEXT DEFAULT NULL,
          supplier_price INTEGER DEFAULT NULL,
          auto_fulfill INTEGER DEFAULT 0,
          margin INTEGER DEFAULT NULL,
          fixed_price INTEGER DEFAULT 0,
          category TEXT DEFAULT 'AI Tools',
          supplier TEXT DEFAULT 'default',
          supplier_stock INTEGER DEFAULT NULL,
          delivery_type TEXT DEFAULT 'auto');
        CREATE TABLE IF NOT EXISTS stock(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          product_id INTEGER NOT NULL,
          payload TEXT NOT NULL,
          sold INTEGER DEFAULT 0);
        CREATE INDEX IF NOT EXISTS idx_stock ON stock(product_id, sold);
        CREATE TABLE IF NOT EXISTS orders(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          user_id INTEGER,
          product_id INTEGER,
          product_name TEXT,
          price INTEGER,
          quantity INTEGER DEFAULT 1,
          payload TEXT,
          refunded INTEGER DEFAULT 0,
          supplier_order_id TEXT DEFAULT NULL,
          supplier TEXT DEFAULT 'default',
          payment_method TEXT DEFAULT NULL,
          txid TEXT DEFAULT NULL,
          expected_amount TEXT DEFAULT NULL,
          invoice_id TEXT DEFAULT NULL,
          status TEXT DEFAULT 'completed',
          created TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS custom_emojis(
          key TEXT PRIMARY KEY,
          emoji_id TEXT NOT NULL,
          created TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS settings(
          key TEXT PRIMARY KEY,
          value TEXT);
        """)
        bot.set_setting("fulfillment_mode", "instant")

    async def test_guest_checkout_direct_supplier_fulfillment(self):
        pid = bot.db.execute("""
            INSERT INTO products(name, price, active, supplier_product_id, auto_fulfill)
            VALUES('Gemini 18 Months', 100, 1, 'gemini-18m', 1)
        """).lastrowid

        # Insert pending order for guest user 5001
        oid = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, status) VALUES(5001, ?, 'Gemini 18 Months', 100, 'pending')",
            (pid,)
        ).lastrowid

        mock_bot = AsyncMock()
        mock_order = {
            "order_code": "SUP-7788",
            "value": "https://supplier.example/code-xyz",
            "quantity": 1,
            "raw": {}
        }

        with patch.object(bot.reseller, "create_order", new=AsyncMock(return_value=mock_order)):
            payload, err = await bot.fulfill_order(mock_bot, oid)
            self.assertIsNone(err)
            self.assertEqual(payload, "https://supplier.example/code-xyz")

            # Check database order record is completed
            o = bot.db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
            self.assertEqual(o["status"], "completed")
            self.assertEqual(o["payload"], "https://supplier.example/code-xyz")
            self.assertEqual(o["supplier_order_id"], "SUP-7788")

    async def test_guest_checkout_direct_local_stock(self):
        pid = bot.db.execute("INSERT INTO products(name, price, active, auto_fulfill) VALUES('Local Card', 200, 1, 0)").lastrowid
        bot.db.execute("INSERT INTO stock(product_id, payload) VALUES(?, 'GIFT-CARD-999')", (pid,))

        oid = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, status) VALUES(6001, ?, 'Local Card', 200, 'pending')",
            (pid,)
        ).lastrowid

        mock_bot = AsyncMock()
        payload, err = await bot.fulfill_order(mock_bot, oid)
        self.assertIsNone(err)
        self.assertEqual(payload, "GIFT-CARD-999")

        # Check stock is sold
        s = bot.db.execute("SELECT sold FROM stock WHERE product_id=?", (pid,)).fetchone()
        self.assertEqual(s["sold"], 1)

        # Check order record
        o = bot.db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        self.assertEqual(o["status"], "completed")
        self.assertEqual(o["payload"], "GIFT-CARD-999")

    async def test_view_recent_purchases(self):
        # Insert completed orders for user 7001
        bot.db.execute("""
            INSERT INTO orders(user_id, product_id, product_name, price, payload, status)
            VALUES(7001, 1, 'ChatGPT Plus', 500, 'KEY-111-222', 'completed')
        """)
        bot.db.execute("""
            INSERT INTO orders(user_id, product_id, product_name, price, payload, status)
            VALUES(7001, 2, 'Gemini Advanced', 700, 'LINK-333-444', 'completed')
        """)

        mock_event = MagicMock()
        mock_event.from_user.id = 7001
        mock_event.answer = AsyncMock()

        await bot.recent_purchases(mock_event)

        mock_event.answer.assert_called_once()
        text = mock_event.answer.call_args[0][0]
        self.assertTrue("Recent Orders" in text or "Recent Purchases" in text)
        self.assertIn("KEY-111-222", text)
        self.assertIn("LINK-333-444", text)

    async def test_admin_supplier_sync(self):
        mock_products = [
            {"id": "prod-1", "name": "Item 1", "description": "Desc 1", "price_cents": 100, "stock": 10},
            {"id": "prod-2", "name": "Item 2", "description": "Desc 2", "price_cents": 200, "stock": 20},
        ]
        mock_msg = AsyncMock()
        mock_cmd = MagicMock()
        mock_cmd.args = "25"

        with patch.object(bot.reseller, "get_products", new=AsyncMock(return_value=mock_products)):
            await bot.admin_supplier_sync(mock_msg, mock_cmd)

            p1 = bot.db.execute("SELECT * FROM products WHERE supplier_product_id='prod-1'").fetchone()
            self.assertIsNotNone(p1)
            self.assertEqual(p1["price"], 125)
            self.assertEqual(p1["auto_fulfill"], 1)

            p2 = bot.db.execute("SELECT * FROM products WHERE supplier_product_id='prod-2'").fetchone()
            self.assertIsNotNone(p2)
            self.assertEqual(p2["price"], 250)
            self.assertEqual(p2["auto_fulfill"], 1)

    def test_parse_profit_margin(self):
        self.assertEqual(bot.parse_profit_margin("45%"), 45)
        self.assertEqual(bot.parse_profit_margin("45"), 45)
        self.assertEqual(bot.parse_profit_margin(""), 45)
        self.assertEqual(bot.parse_profit_margin(None, default=30), 30)
        self.assertEqual(bot.parse_profit_margin("0%"), 0)
        self.assertEqual(bot.parse_profit_margin("100%"), 100)

    def test_manual_crypto_details_and_detection(self):
        with patch.object(bot, "BINANCE_PAY_ID", "12345678"), \
             patch.object(bot, "CRYPTO_USDT_BEP20", "0x123abc"), \
             patch.object(bot, "CRYPTO_USDT_TRC20", "T123xyz"):
            self.assertTrue(bot.has_manual_crypto())
            details = bot.manual_crypto_details()
            self.assertIn("12345678", details)
            self.assertIn("0x123abc", details)
            self.assertIn("T123xyz", details)

    async def test_admin_supplier_sync_percentage_string(self):
        mock_products = [
            {"id": "gemini-test", "name": "Gemini Pro", "description": "", "price_cents": 100, "stock": 10},
        ]
        mock_msg = AsyncMock()
        mock_cmd = MagicMock()
        mock_cmd.args = "45%"

        with patch.object(bot.reseller, "get_products", new=AsyncMock(return_value=mock_products)):
            await bot.admin_supplier_sync(mock_msg, mock_cmd)

            p = bot.db.execute("SELECT * FROM products WHERE supplier_product_id='gemini-test'").fetchone()
            self.assertIsNotNone(p)
            self.assertEqual(p["price"], 145)  # 100 cents + 45% = 145 cents ($1.45)

    async def test_admin_setmargin(self):
        pid = bot.db.execute("""
            INSERT INTO products(name, price, supplier_price, active)
            VALUES('Gemini Ultra', 100, 100, 1)
        """).lastrowid

        mock_msg = AsyncMock()
        mock_cmd = MagicMock()
        mock_cmd.args = f"{pid} 60%"

        await bot.admin_setmargin(mock_msg, mock_cmd)

        p = bot.db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        self.assertEqual(p["margin"], 60)
        self.assertEqual(p["price"], 160)  # 100 cents * 1.60 = 160 cents ($1.60)
        mock_msg.answer.assert_called_once()
        self.assertIn("60%", mock_msg.answer.call_args[0][0])
        self.assertIn("$1.60", mock_msg.answer.call_args[0][0])

    async def test_admin_supplier_sync_preserves_custom_margin(self):
        # Insert product with custom margin of 80%
        bot.db.execute("""
            INSERT INTO products(name, price, supplier_product_id, supplier_price, margin, active)
            VALUES('Custom Item', 180, 'prod-custom', 100, 80, 1)
        """)

        mock_products = [
            {"id": "prod-custom", "name": "Custom Item", "description": "", "price_cents": 100, "stock": 5},
            {"id": "prod-standard", "name": "Standard Item", "description": "", "price_cents": 100, "stock": 5},
        ]
        mock_msg = AsyncMock()
        mock_cmd = MagicMock()
        mock_cmd.args = "25%"  # Global sync margin is 25%

        with patch.object(bot.reseller, "get_products", new=AsyncMock(return_value=mock_products)):
            await bot.admin_supplier_sync(mock_msg, mock_cmd)

            # Custom item should retain 80% margin
            p_custom = bot.db.execute("SELECT * FROM products WHERE supplier_product_id='prod-custom'").fetchone()
            self.assertEqual(p_custom["margin"], 80)
            self.assertEqual(p_custom["price"], 180)  # Preserved 80%!

            # Standard item uses global 25% margin
            p_standard = bot.db.execute("SELECT * FROM products WHERE supplier_product_id='prod-standard'").fetchone()
            self.assertIsNone(p_standard["margin"])
            self.assertEqual(p_standard["price"], 125)  # 100 * 1.25

    async def test_admin_setprice_sticks_after_sync(self):
        # Insert a supplier product with original cost 100 ($1.00) and selling price 145 ($1.45)
        pid = bot.db.execute("""
            INSERT INTO products(name, price, supplier_product_id, supplier_price, margin, active)
            VALUES('Stick Item', 145, 'prod-stick', 100, NULL, 1)
        """).lastrowid

        # Admin explicitly overrides the price to $2.00 (implied 100% margin)
        mock_msg = AsyncMock()
        mock_cmd = MagicMock()
        mock_cmd.args = f"{pid} 2.00"
        await bot.admin_setprice(mock_msg, mock_cmd)

        p_before_sync = bot.db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        self.assertEqual(p_before_sync["price"], 200)
        self.assertEqual(p_before_sync["margin"], 100)

        # Run general sync with default 25% markup
        mock_products = [
            {"id": "prod-stick", "name": "Stick Item", "description": "", "price_cents": 100, "stock": 5},
        ]
        mock_sync_msg = AsyncMock()
        mock_sync_cmd = MagicMock()
        mock_sync_cmd.args = "25%"
        with patch.object(bot.reseller, "get_products", new=AsyncMock(return_value=mock_products)):
            await bot.admin_supplier_sync(mock_sync_msg, mock_sync_cmd)

            # Price must stick to $2.00 (200 cents) instead of reverting to 125 ($1.25)
            p_after_sync = bot.db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
            self.assertEqual(p_after_sync["price"], 200)
            self.assertEqual(p_after_sync["margin"], 100)

    async def test_fixed_price_preserves_retail_and_adjusts_margin_when_supplier_price_changes(self):
        # 1. Product setup: Supplier cost $1.00 (100 cents)
        pid = bot.db.execute("""
            INSERT INTO products(name, price, supplier_product_id, supplier_price, margin, active)
            VALUES('Fixed Price Product', 150, 'sp-fixed-1', 100, 50, 1)
        """).lastrowid

        # 2. Admin sets a fixed price of $2.50 (250 cents)
        mock_msg = AsyncMock()
        mock_cmd = MagicMock()
        mock_cmd.args = f"{pid} $2.50"
        await bot.admin_setprice(mock_msg, mock_cmd)

        p = bot.db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        self.assertEqual(p["price"], 250)
        self.assertEqual(p["fixed_price"], 1)
        self.assertEqual(p["margin"], 150)  # (250 - 100) / 100 = 150%

        # 3. Supplier price increases from $1.00 (100 cents) to $1.25 (125 cents)
        mock_products = [
            {"id": "sp-fixed-1", "name": "Fixed Price Product", "description": "", "price_cents": 125, "stock": 10},
        ]
        with patch.object(bot.reseller, "get_products", new=AsyncMock(return_value=mock_products)):
            await bot.perform_supplier_sync()

        # Fixed price MUST stay at $2.50 (250 cents). It must NOT move towards the old margin!
        p_after_sync = bot.db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        self.assertEqual(p_after_sync["price"], 250)
        # Margin adjusts to the fixed price: (250 - 125) / 125 = 100%
        self.assertEqual(p_after_sync["margin"], 100)
        self.assertEqual(p_after_sync["supplier_price"], 125)
        self.assertEqual(p_after_sync["fixed_price"], 1)

        # 4. Supplier price increases further to $2.00 (200 cents)
        mock_products_higher = [
            {"id": "sp-fixed-1", "name": "Fixed Price Product", "description": "", "price_cents": 200, "stock": 10},
        ]
        with patch.object(bot.reseller, "get_products", new=AsyncMock(return_value=mock_products_higher)):
            await bot.perform_supplier_sync()

        p_after_sync2 = bot.db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        self.assertEqual(p_after_sync2["price"], 250)
        # Margin adjusts to the fixed price: (250 - 200) / 200 = 25%
        self.assertEqual(p_after_sync2["margin"], 25)
        self.assertEqual(p_after_sync2["supplier_price"], 200)
        self.assertEqual(p_after_sync2["fixed_price"], 1)

        # 5. Admin switches product to margin mode via /setmargin 50%
        mock_cmd.args = f"{pid} 50%"
        await bot.admin_setmargin(mock_msg, mock_cmd)
        p_margin_mode = bot.db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        self.assertEqual(p_margin_mode["fixed_price"], 0)
        self.assertEqual(p_margin_mode["margin"], 50)
        self.assertEqual(p_margin_mode["price"], 300)  # 200 * 1.50 = 300

        # Now when supplier price changes to 220 cents in margin mode, price follows the 50% margin
        mock_products_margin = [
            {"id": "sp-fixed-1", "name": "Fixed Price Product", "description": "", "price_cents": 220, "stock": 10},
        ]
        with patch.object(bot.reseller, "get_products", new=AsyncMock(return_value=mock_products_margin)):
            await bot.perform_supplier_sync()

        p_after_margin_sync = bot.db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        self.assertEqual(p_after_margin_sync["price"], 330)  # 220 * 1.50 = 330
        self.assertEqual(p_after_margin_sync["margin"], 50)
        self.assertEqual(p_after_margin_sync["fixed_price"], 0)

    async def test_admin_clearprices_wipes_all_overrides(self):
        # Insert two products with fixed manual prices and custom margins
        pid1 = bot.db.execute("""
            INSERT INTO products(name, price, supplier_product_id, supplier_price, margin, fixed_price, active)
            VALUES('Item One', 500, 'sp-1', 200, 150, 1, 1)
        """).lastrowid
        pid2 = bot.db.execute("""
            INSERT INTO products(name, price, supplier_product_id, supplier_price, margin, fixed_price, active)
            VALUES('Item Two', 800, 'sp-2', 400, 100, 1, 1)
        """).lastrowid

        mock_msg = AsyncMock()
        mock_msg.from_user.id = 12345
        mock_cmd = MagicMock()
        mock_cmd.args = ""

        with patch.object(bot, "get_default_margin", return_value=45):
            await bot.admin_clearprices(mock_msg, mock_cmd)

        p1 = bot.db.execute("SELECT * FROM products WHERE id=?", (pid1,)).fetchone()
        p2 = bot.db.execute("SELECT * FROM products WHERE id=?", (pid2,)).fetchone()

        # Both should have fixed_price = 0 and margin = NULL
        self.assertEqual(p1["fixed_price"], 0)
        self.assertIsNone(p1["margin"])
        self.assertEqual(p1["price"], 290)  # 200 * 1.45 = 290

        self.assertEqual(p2["fixed_price"], 0)
        self.assertIsNone(p2["margin"])
        self.assertEqual(p2["price"], 580)  # 400 * 1.45 = 580

        # Message answer should confirm clearing
        self.assertTrue(mock_msg.answer.called)
        self.assertIn("All Manual Price Overrides Cleared", mock_msg.answer.call_args[0][0])

    async def test_admin_clearprices_single_product(self):
        pid = bot.db.execute("""
            INSERT INTO products(name, price, supplier_product_id, supplier_price, margin, fixed_price, active)
            VALUES('Single Reset Item', 999, 'sp-single', 300, 233, 1, 1)
        """).lastrowid

        mock_msg = AsyncMock()
        mock_msg.from_user.id = 12345
        mock_cmd = MagicMock()
        mock_cmd.args = str(pid)

        with patch.object(bot, "get_default_margin", return_value=50):
            await bot.admin_clearprices(mock_msg, mock_cmd)

        p = bot.db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        self.assertEqual(p["fixed_price"], 0)
        self.assertIsNone(p["margin"])
        self.assertEqual(p["price"], 450)  # 300 * 1.50 = 450
        self.assertIn("Reset Product", mock_msg.answer.call_args[0][0])

    async def test_admin_clearcache_purges_unlinked_and_syncs_from_supplier_api(self):
        # Insert an unlinked cached product
        bot.db.execute("INSERT INTO products(name, price, active, delivery_type) VALUES('Cached Manual Item', 500, 1, 'manual')")
        # Insert a delisted product no longer in supplier API
        bot.db.execute("INSERT INTO products(name, price, supplier_product_id, supplier, auto_fulfill, active, delivery_type) VALUES('Old Delisted', 300, 'sp-delisted-999', 'default', 1, 1, 'auto')")

        mock_products = [
            {"id": "sp-live-1", "name": "Live Supplier Item", "description": "Desc", "price_cents": 200, "stock": 10},
        ]
        mock_msg = AsyncMock()
        mock_msg.from_user.id = 12345
        mock_cmd = MagicMock()
        mock_cmd.args = ""

        with patch.object(bot.reseller, "get_products", new=AsyncMock(return_value=mock_products)):
            await bot.admin_clearcache(mock_msg, mock_cmd)

        # Unlinked cached manual item must be wiped
        unlinked = bot.db.execute("SELECT * FROM products WHERE name='Cached Manual Item'").fetchone()
        self.assertIsNone(unlinked)

        # Delisted item must be purged
        delisted = bot.db.execute("SELECT * FROM products WHERE supplier_product_id='sp-delisted-999'").fetchone()
        self.assertIsNone(delisted)

        # Live supplier item must exist
        live = bot.db.execute("SELECT * FROM products WHERE supplier_product_id='sp-live-1'").fetchone()
        self.assertIsNotNone(live)
        self.assertEqual(live["active"], 1)
        self.assertIn("Cache Cleared & Supplier API Synced", mock_msg.answer.call_args[0][0])

    def test_category_detection_and_icons(self):
        self.assertEqual(bot.detect_category("Codex API 10M Tokens 1 Day"), "Codex API")
        self.assertEqual(bot.detect_category("Gemini 18 Months"), "Gemini")
        self.assertEqual(bot.detect_category("Duolingo Super 12 Months"), "Education")
        self.assertEqual(bot.detect_category("ChatGPT Plus 1 Month"), "ChatGPT")
        self.assertEqual(bot.detect_category("Unknown Item"), "AI Tools")

        icon_codex = bot.get_product_icon("Codex API 10M")
        self.assertEqual(icon_codex, "🟢")
        icon_gemini = bot.get_product_icon("Gemini 18 Months")
        self.assertEqual(icon_gemini, "✨")

    def test_home_kb_layout(self):
        bot.db.execute("INSERT INTO products(name, price, active) VALUES('Gemini 18 Months', 72, 1)")
        bot.db.execute("INSERT INTO products(name, price, active) VALUES('Duolingo Super 12 Months', 90, 1)")
        markup = bot.home_kb(uid=1001)

        # Check top 2 products with badges and styles
        gemini_btn = next(b for row in markup.inline_keyboard for b in row if "Gemini 18 Months" in b.text)
        self.assertIn("1️⃣ Gemini 18 Months · $0.72", gemini_btn.text)
        self.assertEqual(gemini_btn.style, "success")

        duo_btn = next(b for row in markup.inline_keyboard for b in row if "Duolingo" in b.text)
        self.assertIn("🦉 Duolingo Super 12 Months · $0.90", duo_btn.text)
        self.assertEqual(duo_btn.style, "success")

        shop_btn = next(b for row in markup.inline_keyboard for b in row if "Shop" in b.text)
        self.assertEqual(shop_btn.style, "success")

        orders_btn = next(b for row in markup.inline_keyboard for b in row if "Order" in b.text)
        self.assertEqual(orders_btn.style, "success")

        lang_btn = next(b for row in markup.inline_keyboard for b in row if "Language" in b.text)
        self.assertEqual(lang_btn.style, "primary")

        back_support = next(b for row in markup.inline_keyboard for b in row if "Support" in b.text)
        self.assertEqual(back_support.style, "primary")

        # Row 3: News button and Currency button beside each other
        news_btn = next(b for row in markup.inline_keyboard for b in row if "News" in b.text)
        self.assertEqual(news_btn.style, "primary")
        self.assertEqual(news_btn.url, bot.CHANNEL_URL)

        currency_btn = next(b for row in markup.inline_keyboard for b in row if "Currency" in b.text)
        self.assertEqual(currency_btn.style, "primary")
        self.assertEqual(currency_btn.callback_data, "currency")

        news_row = next(row for row in markup.inline_keyboard if any("News" in b.text for b in row))
        self.assertEqual(len(news_row), 2)
        self.assertTrue(any("News" in b.text for b in news_row))
        self.assertTrue(any("Currency" in b.text for b in news_row))

    async def test_currency_menu_and_switching(self):
        user_id = 9988
        bot.get_user(user_id)
        self.assertEqual(bot.get_user_currency(user_id), "USD")

        # 1. Open currency menu
        c_open = AsyncMock()
        c_open.from_user.id = user_id
        c_open.data = "currency"
        c_open.message = AsyncMock()

        with patch.object(bot, "edit", new=AsyncMock()) as mock_edit:
            await bot.currency_menu(c_open)
            mock_edit.assert_awaited_once()
            args = mock_edit.call_args[0]
            menu_markup = args[2]
            currency_texts = [b.text for row in menu_markup.inline_keyboard for b in row]
            self.assertTrue(any("USD" in t for t in currency_texts))
            self.assertTrue(any("NGN" in t for t in currency_texts))

        # 2. Switch currency to NGN
        c_set = AsyncMock()
        c_set.from_user.id = user_id
        c_set.data = "setcurrency:NGN"
        c_set.answer = AsyncMock()

        with patch.object(bot, "edit", new=AsyncMock()) as mock_edit_set:
            await bot.set_currency(c_set)
            self.assertEqual(bot.get_user_currency(user_id), "NGN")
            c_set.answer.assert_awaited_once()
            mock_edit_set.assert_awaited_once()

        # 3. Verify prices in home_kb, product list, product card, order summary, and order history are formatted in NGN
        bot.set_usd_ngn_rate(1500)
        bot.db.execute("INSERT OR REPLACE INTO products(id, name, price, active, auto_fulfill) VALUES(991, 'Gemini 18 Months', 100, 1, 1)")
        home_markup = bot.home_kb(uid=user_id)
        gemini_btn = next(b for row in home_markup.inline_keyboard for b in row if "Gemini 18 Months" in b.text)
        self.assertIn("₦1,500", gemini_btn.text)

        p = bot.db.execute("SELECT * FROM products WHERE id=991").fetchone()
        prods_text, prods_markup = bot.render_product_list(uid=user_id, prods=[p], page=1, cb_prefix="cat:gemini", ctx_prefix="c_gemini", back_cb="home")
        prod_btn = next(b for row in prods_markup.inline_keyboard for b in row if "Gemini 18 Months" in b.text)
        self.assertIn("₦1,500", prod_btn.text)

        card_text, card_markup = bot.render_product_card(uid=user_id, p=p, ctx="home")
        self.assertIn("₦1,500", card_text)
        self.assertNotIn("$1.00 USD", card_text)

        summary_text, summary_markup = bot.render_order_summary(uid=user_id, p=p, qty=2, ctx="home")
        self.assertIn("₦3,000", summary_text)

        # 4. Switch back to USD
        c_set_usd = AsyncMock()
        c_set_usd.from_user.id = user_id
        c_set_usd.data = "setcurrency:USD"
        c_set_usd.answer = AsyncMock()

        with patch.object(bot, "edit", new=AsyncMock()):
            await bot.set_currency(c_set_usd)
            self.assertEqual(bot.get_user_currency(user_id), "USD")

        home_markup_usd = bot.home_kb(uid=user_id)
        gemini_btn_usd = next(b for row in home_markup_usd.inline_keyboard for b in row if "Gemini 18 Months" in b.text)
        self.assertIn("$1.00", gemini_btn_usd.text)

    async def test_cmd_currency(self):
        m = AsyncMock()
        m.from_user.id = 5544
        m.from_user.language_code = "en"
        m.answer = AsyncMock()

        await bot.cmd_currency(m)
        m.answer.assert_awaited_once()
        args, kwargs = m.answer.call_args
        self.assertIn("currency", args[0].lower())
        markup = kwargs["reply_markup"]
        btn_datas = [b.callback_data for row in markup.inline_keyboard for b in row]
        self.assertIn("setcurrency:USD", btn_datas)
        self.assertIn("setcurrency:NGN", btn_datas)

    def test_format_user_price_helpers(self):
        bot.set_usd_ngn_rate(1450)
        self.assertEqual(bot.format_price(100, "USD"), "$1.00")
        self.assertEqual(bot.format_price(100, "NGN"), "₦1,450")
        self.assertEqual(bot.format_price(72, "NGN"), "₦1,044")

        uid = 7766
        bot.get_user(uid)
        self.assertEqual(bot.format_user_price(100, uid), "$1.00")
        bot.db.execute("UPDATE users SET currency='NGN' WHERE id=?", (uid,))
        self.assertEqual(bot.format_user_price(100, uid), "₦1,450")

    def test_categories_kb_grid(self):
        markup = bot.categories_kb(uid=1001)
        grid_rows = markup.inline_keyboard[:-2]  # excluding Search/All items and Back
        # Each category row should have 3 columns and primary (blue) style
        for row in grid_rows:
            self.assertEqual(len(row), 3)
            for b in row:
                self.assertEqual(b.style, "primary")

        search_btn = next(b for row in markup.inline_keyboard for b in row if "Search" in b.text)
        self.assertEqual(search_btn.style, "primary")

        all_btn = next(b for row in markup.inline_keyboard for b in row if "All items" in b.text)
        self.assertEqual(all_btn.style, "primary")

        back_btn = next(b for row in markup.inline_keyboard for b in row if "Back" in b.text)
        self.assertEqual(back_btn.style, "danger")

    def test_render_product_card_quantity_buttons(self):
        # Stock of 7: buttons for 1, 5, All 7, and Custom Qty
        pid = bot.db.execute("INSERT INTO products(name, description, price, active, auto_fulfill) VALUES('Codex API 10M Tokens 1 Day', 'Codex API key.', 360, 1, 0)").lastrowid
        for i in range(7):
            bot.db.execute("INSERT INTO stock(product_id, payload) VALUES(?, ?)", (pid, f"KEY-{i}"))

        p = bot.db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        text, markup = bot.render_product_card(uid=1001, p=p, ctx="c_codex_1")

        self.assertIn("Item: <b>Codex API 10M Tokens 1 Day</b>", text)
        self.assertIn("Price: 3.60 USD", text)
        self.assertIn("In stock: 7 pcs", text)

        row1_texts = [b.text for b in markup.inline_keyboard[0]]
        self.assertEqual(row1_texts, ["1", "5", "All 7"])
        for b in markup.inline_keyboard[0]:
            self.assertEqual(b.style, "success")  # Green buttons

        row2_texts = [b.text for b in markup.inline_keyboard[1]]
        self.assertEqual(row2_texts, ["✏️ Custom Qty"])
        self.assertEqual(markup.inline_keyboard[1][0].style, "primary")  # Blue button

        row3_texts = [b.text for b in markup.inline_keyboard[2]]
        self.assertEqual(row3_texts, ["🔄 Refresh", "↩️ Back"])
        self.assertEqual(markup.inline_keyboard[2][0].style, "primary")  # Blue button
        self.assertEqual(markup.inline_keyboard[2][1].style, "danger")   # Red button

    def test_render_product_list_styles(self):
        pid1 = bot.db.execute("INSERT INTO products(name, price, active) VALUES('Prod A', 100, 1)").lastrowid
        p1 = bot.db.execute("SELECT * FROM products WHERE id=?", (pid1,)).fetchone()

        pid_oos = bot.db.execute("INSERT INTO products(name, price, active, auto_fulfill, supplier_product_id, supplier_stock) VALUES('Prod OOS', 200, 1, 1, 'oos-1', 0)").lastrowid
        p_oos = bot.db.execute("SELECT * FROM products WHERE id=?", (pid_oos,)).fetchone()

        pid_in = bot.db.execute("INSERT INTO products(name, price, active, auto_fulfill, supplier_product_id, supplier_stock) VALUES('Prod InStock', 300, 1, 1, 'in-1', 25)").lastrowid
        p_in = bot.db.execute("SELECT * FROM products WHERE id=?", (pid_in,)).fetchone()

        _, markup = bot.render_product_list(
            uid=1001, prods=[p1, p_oos, p_in], page=1, cb_prefix="allprods", ctx_prefix="all", back_cb="home", avail_only=0
        )
        # Prod A: in stock, success (green) with ✅
        btn_a = markup.inline_keyboard[0][0]
        self.assertEqual(btn_a.style, "success")
        self.assertTrue(btn_a.text.endswith("✅"))

        # Prod InStock: in stock, success (green) with ✅
        btn_in = markup.inline_keyboard[1][0]
        self.assertEqual(btn_in.style, "success")
        self.assertTrue(btn_in.text.endswith("✅"))

        # Prod OOS: out of stock at supplier, danger (red) with ⛔ (placed at the end)
        btn_oos = markup.inline_keyboard[2][0]
        self.assertEqual(btn_oos.style, "danger")
        self.assertTrue(btn_oos.text.endswith("⛔"))

        # Filter toggle row: "Available only" (green)
        filter_row = markup.inline_keyboard[-2]
        self.assertEqual(filter_row[0].text, "✅ Available only")
        self.assertEqual(filter_row[0].style, "success")
        self.assertEqual(filter_row[0].callback_data, "allprods:1:1")

        # Refresh: primary (blue), Back: danger (red)
        bottom_row = markup.inline_keyboard[-1]
        self.assertEqual(bottom_row[0].style, "primary")
        self.assertEqual(bottom_row[1].style, "danger")

    def test_render_product_list_available_only_filter(self):
        pid_avail = bot.db.execute("INSERT INTO products(name, price, active, auto_fulfill, supplier_product_id, supplier_stock) VALUES('Available Item', 100, 1, 1, 'avail-1', 10)").lastrowid
        p_avail = bot.db.execute("SELECT * FROM products WHERE id=?", (pid_avail,)).fetchone()

        pid_oos = bot.db.execute("INSERT INTO products(name, price, active, auto_fulfill, supplier_product_id, supplier_stock) VALUES('OOS Item', 200, 1, 1, 'oos-2', 0)").lastrowid
        p_oos = bot.db.execute("SELECT * FROM products WHERE id=?", (pid_oos,)).fetchone()

        # With avail_only=1, only p_avail should be displayed
        _, markup = bot.render_product_list(
            uid=1001, prods=[p_avail, p_oos], page=1, cb_prefix="allprods", ctx_prefix="all", back_cb="home", avail_only=1
        )
        # Only 1 product item rendered
        self.assertEqual(len(markup.inline_keyboard), 3)  # product row, filter toggle row, refresh/back row
        item_btn = markup.inline_keyboard[0][0]
        self.assertIn("Available Item", item_btn.text)
        self.assertTrue(item_btn.text.endswith("✅"))

        # Toggle button should now offer "Show all products" with primary style
        toggle_btn = markup.inline_keyboard[1][0]
        self.assertEqual(toggle_btn.text, "📦 Show all products")
        self.assertEqual(toggle_btn.style, "primary")
        self.assertEqual(toggle_btn.callback_data, "allprods:1:0")

        # Back navigation from product card preserves avail_only
        _, card_markup = bot.render_product_card(1001, p_avail, ctx="all_1_1")
        back_btn = card_markup.inline_keyboard[-1][1]
        self.assertEqual(back_btn.callback_data, "allprods:1:1")

    async def test_multi_quantity_supplier_fulfillment(self):
        pid = bot.db.execute("""
            INSERT INTO products(name, price, active, supplier_product_id, auto_fulfill)
            VALUES('Codex 10M', 360, 1, 'codex-10m', 1)
        """).lastrowid

        oid = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, quantity, status) VALUES(5002, ?, 'Codex 10M', 1080, 3, 'pending')",
            (pid,)
        ).lastrowid

        mock_bot = AsyncMock()
        mock_order = {
            "order_code": "SUP-9999",
            "value": "KEY-1\nKEY-2\nKEY-3",
            "quantity": 3,
        }

        with patch.object(bot.reseller, "create_order", new=AsyncMock(return_value=mock_order)) as mock_create:
            payload, err = await bot.fulfill_order(mock_bot, oid)
            self.assertIsNone(err)
            self.assertEqual(payload, "KEY-1\nKEY-2\nKEY-3")
            mock_create.assert_called_once_with(product_id="codex-10m", quantity=3)

            o = bot.db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
            self.assertEqual(o["status"], "completed")
            self.assertEqual(o["quantity"], 3)

    async def test_multi_quantity_local_stock_fulfillment(self):
        pid = bot.db.execute("INSERT INTO products(name, price, active, auto_fulfill) VALUES('Local Keys', 100, 1, 0)").lastrowid
        bot.db.execute("INSERT INTO stock(product_id, payload) VALUES(?, 'KEY-AAA')", (pid,))
        bot.db.execute("INSERT INTO stock(product_id, payload) VALUES(?, 'KEY-BBB')", (pid,))
        bot.db.execute("INSERT INTO stock(product_id, payload) VALUES(?, 'KEY-CCC')", (pid,))

        oid = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, quantity, status) VALUES(6002, ?, 'Local Keys', 300, 3, 'pending')",
            (pid,)
        ).lastrowid

        mock_bot = AsyncMock()
        payload, err = await bot.fulfill_order(mock_bot, oid)
        self.assertIsNone(err)
        self.assertEqual(payload, "KEY-AAA\nKEY-BBB\nKEY-CCC")

        # Verify all 3 stock rows are marked sold
        sold_count = bot.db.execute("SELECT COUNT(*) FROM stock WHERE product_id=? AND sold=1", (pid,)).fetchone()[0]
        self.assertEqual(sold_count, 3)

    async def test_custom_emoji_lookup_and_button_rendering(self):
        # Insert custom emoji for chatgpt
        bot.db.execute("INSERT OR REPLACE INTO custom_emojis(key, emoji_id) VALUES('chatgpt', '5368324170671202288')")
        self.assertEqual(bot.get_custom_emoji_id("chatgpt"), "5368324170671202288")

        markup = bot.categories_kb(uid=1001)
        chatgpt_btn = next(b for row in markup.inline_keyboard for b in row if "ChatGPT" in b.text)
        self.assertEqual(chatgpt_btn.icon_custom_emoji_id, "5368324170671202288")
        self.assertEqual(chatgpt_btn.style, "primary")

    async def test_admin_setemoji_command_with_entity(self):
        mock_msg = AsyncMock()
        mock_cmd = MagicMock()
        mock_cmd.args = "gemini"

        mock_entity = MagicMock()
        mock_entity.type = "custom_emoji"
        mock_entity.custom_emoji_id = 998877665544
        mock_msg.entities = [mock_entity]

        await bot.admin_setemoji(mock_msg, mock_cmd)
        saved = bot.get_custom_emoji_id("gemini")
        self.assertEqual(saved, "998877665544")
        mock_msg.answer.assert_called_once()
        self.assertIn("998877665544", mock_msg.answer.call_args[0][0])

    async def test_admin_setemoji_command_numeric_id(self):
        mock_msg = AsyncMock()
        mock_cmd = MagicMock()
        mock_cmd.args = "duolingo 1234567890123"
        mock_msg.entities = []

        await bot.admin_setemoji(mock_msg, mock_cmd)
        saved = bot.get_custom_emoji_id("duolingo")
        self.assertEqual(saved, "1234567890123")

    async def test_multi_supplier_fulfillment_routing(self):
        # Register a second supplier 'streaming_hub'
        mock_vendor = ResellerClient(base_url="https://api.vendor.com", api_key="vkey")
        mock_vendor.create_order = AsyncMock(return_value={"order_code": "V-77", "value": "NETFLIX-KEY-123"})
        bot.supplier_registry.register("streaming_hub", mock_vendor)

        # Create product linked to streaming_hub
        pid = bot.db.execute("""
            INSERT INTO products(name, price, active, supplier_product_id, supplier, auto_fulfill)
            VALUES('Netflix 1M', 1000, 1, 'net-45', 'streaming_hub', 1)
        """).lastrowid

        oid = bot.db.execute("""
            INSERT INTO orders(user_id, product_id, product_name, price, status, quantity)
            VALUES(1001, ?, 'Netflix 1M', 1000, 'pending', 1)
        """, (pid,)).lastrowid

        mock_bot = AsyncMock()
        payload, err = await bot.fulfill_order(mock_bot, oid)
        self.assertIsNone(err)
        self.assertEqual(payload, "NETFLIX-KEY-123")
        mock_vendor.create_order.assert_called_once_with(product_id="net-45", quantity=1)

        # Check order record was updated with supplier
        ord_row = bot.db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        self.assertEqual(ord_row["status"], "completed")
        self.assertEqual(ord_row["supplier"], "streaming_hub")
        self.assertEqual(ord_row["supplier_order_id"], "V-77")

    def test_render_order_summary_and_color_buttons(self):
        pid = bot.db.execute(
            "INSERT INTO products(name, price, active, category) VALUES('Gemini AI Pro 5TB 18M', 325, 1, 'Gemini')"
        ).lastrowid
        p = bot.db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()

        text, markup = bot.render_order_summary(uid=1001, p=p, qty=1, ctx="shop")
        self.assertIn("🧾 <b>Order Summary</b>", text)
        self.assertIn("Gemini AI Pro 5TB 18M", text)
        self.assertIn("Qty:</b> 1", text)
        self.assertIn("Price:</b> $3.25 each", text)
        self.assertIn("Total:</b> $3.25 USDT", text)
        self.assertNotIn("Buy more & save:", text)

        # Buttons verification
        flat_btns = [b for row in markup.inline_keyboard for b in row]
        pay_dir_btn = next(b for b in flat_btns if "Pay Directly" in b.text)
        back_btn = next(b for b in flat_btns if "Back" in b.text)
        cancel_btn = next(b for b in flat_btns if "Cancel" in b.text)

        self.assertEqual(pay_dir_btn.style, "success")  # Green
        self.assertEqual(back_btn.style, "primary")     # Blue
        self.assertEqual(cancel_btn.style, "danger")    # Red

    def test_render_payment_methods_and_color_buttons(self):
        pid = bot.db.execute(
            "INSERT INTO products(name, price, active) VALUES('Test Product', 500, 1)"
        ).lastrowid
        p = bot.db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()

        text, markup = bot.render_payment_methods(uid=1001, p=p, qty=2, ctx="shop")
        self.assertIn("Choose a payment method:", text)

        flat_btns = [b for row in markup.inline_keyboard for b in row]
        labels = [b.text for b in flat_btns]
        self.assertFalse(any("CryptoPay" in lbl or "Crypto Bot" in lbl for lbl in labels))
        self.assertFalse(any(b.callback_data and "cryptobot" in b.callback_data.lower() for b in flat_btns))
        self.assertTrue(any("Binance Pay (USDT only)" in lbl for lbl in labels))
        self.assertTrue(any("USDT (TRC20 / BEP20)" in lbl for lbl in labels))
        self.assertTrue(any("Don't have crypto?" in lbl for lbl in labels))
        self.assertTrue(any("Back" in lbl for lbl in labels))

        # Check styles matching design
        self.assertEqual(markup.inline_keyboard[0][0].style, "success")  # Binance Pay green
        self.assertEqual(markup.inline_keyboard[1][0].style, "success")  # USDT green
        self.assertEqual(markup.inline_keyboard[2][0].style, "primary")  # Don't have crypto blue
        self.assertEqual(markup.inline_keyboard[3][0].style, "danger")   # Back red

    async def test_admin_approve_and_reject_order(self):
        pid = bot.db.execute(
            "INSERT INTO products(name, price, active, auto_fulfill) VALUES('Digital Item', 300, 1, 0)"
        ).lastrowid
        bot.db.execute("INSERT INTO stock(product_id, payload) VALUES(?, 'KEY-XYZ-999')", (pid,))

        oid = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, quantity, status, payment_method, txid) "
            "VALUES(777, ?, 'Digital Item', 300, 1, 'pending', 'binance', 'TX123456')",
            (pid,)
        ).lastrowid

        mock_msg = AsyncMock()
        mock_msg.from_user.id = 111222333  # In ADMIN_IDS
        mock_msg.text = f"/approve_{oid}"
        mock_msg.bot = AsyncMock()

        await bot.admin_approve_order(mock_msg)
        o = bot.db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        self.assertEqual(o["status"], "completed")
        self.assertEqual(o["payload"], "KEY-XYZ-999")
        mock_msg.bot.send_message.assert_called_once()
        self.assertEqual(mock_msg.bot.send_message.call_args[0][0], 777)

        # Test Reject Order
        oid2 = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, quantity, status, payment_method) "
            "VALUES(888, ?, 'Digital Item', 300, 1, 'pending', 'trc20')",
            (pid,)
        ).lastrowid
        mock_msg2 = AsyncMock()
        mock_msg2.from_user.id = 111222333
        mock_msg2.text = f"/reject_{oid2}"
        mock_msg2.bot = AsyncMock()

        await bot.admin_reject_order(mock_msg2)
        o2 = bot.db.execute("SELECT * FROM orders WHERE id=?", (oid2,)).fetchone()
        self.assertEqual(o2["status"], "rejected")

    async def test_crypto_payment_screens(self):
        pid = bot.db.execute(
            "INSERT INTO products(name, price, active, auto_fulfill, supplier_product_id) "
            "VALUES('Gemini AI Pro 5TB 18M', 325, 1, 1, 'gem-1')"
        ).lastrowid

        # 1. Binance Pay
        mock_c = AsyncMock()
        mock_c.from_user.id = 555
        mock_c.data = f"pay_opt:binance:{pid}:1:shop"
        mock_c.message = AsyncMock()
        with patch("bot.edit", new=AsyncMock()) as mock_edit:
            await bot.on_pay_option_selected(mock_c)
            mock_edit.assert_called_once()
            call_text = mock_edit.call_args[0][1]
            call_kb = mock_edit.call_args[0][2]
            self.assertIn("🟡 <b>Binance Pay</b>", call_text)
            self.assertIn("3.25 USDT", call_text)
            self.assertIn(bot.BINANCE_PAY_ID, call_text)
            self.assertIn("💸 <b>Step 1:</b>", call_text)
            self.assertIn("Delivery is instant once verified by admin.", call_text)

        # 2. BEP20
        mock_c.data = f"pay_opt:bep20:{pid}:1:shop"
        with patch("bot.edit", new=AsyncMock()) as mock_edit:
            await bot.on_pay_option_selected(mock_c)
            mock_edit.assert_called_once()
            call_text = mock_edit.call_args[0][1]
            self.assertIn("🟠 <b>USDT BEP20 (BEP20)</b>", call_text)
            self.assertIn(bot.CRYPTO_USDT_BEP20, call_text)
            self.assertIn("extra decimals are your unique order ID", call_text)
            self.assertIn("Do not round the amount (e.g. 3.25)", call_text)
            self.assertIn("Delivery is instant once the transaction is confirmed on-chain", call_text)

        # 3. TRC20
        mock_c.data = f"pay_opt:trc20:{pid}:1:shop"
        with patch("bot.edit", new=AsyncMock()) as mock_edit:
            await bot.on_pay_option_selected(mock_c)
            mock_edit.assert_called_once()
            call_text = mock_edit.call_args[0][1]
            self.assertIn("🔴 <b>USDT TRC20 (TRC20)</b>", call_text)
            self.assertIn(bot.CRYPTO_USDT_TRC20, call_text)
            self.assertIn("extra decimals are your unique order ID", call_text)
            self.assertIn("Send only USDT on TRC20 (Tron)", call_text)
            self.assertIn("Delivery is instant once the transaction is confirmed on-chain", call_text)

    async def test_admin_supplier_sync_color_coded_report_and_stock_reconciliation(self):
        # Existing product linked to supplier
        bot.db.execute("""
            INSERT INTO products(name, price, supplier_product_id, auto_fulfill, active, delivery_type, supplier_stock)
            VALUES('Old Delisted Product', 500, 'old-99', 1, 1, 'auto', 5)
        """)
        # Manual product
        bot.db.execute("""
            INSERT INTO products(name, price, auto_fulfill, active, delivery_type)
            VALUES('Cursor Pro 1M', 1500, 0, 1, 'manual')
        """)

        # Feed only returns new product (so old-99 should be marked out of stock)
        mock_products = [
            {"id": "new-1", "name": "New In-Stock Item", "description": "", "price_cents": 200, "stock": 15},
        ]
        mock_msg = AsyncMock()
        mock_cmd = MagicMock()
        mock_cmd.args = "50%"

        with patch.object(bot.reseller, "get_products", new=AsyncMock(return_value=mock_products)):
            await bot.admin_supplier_sync(mock_msg, mock_cmd)

            # Check that old-99 was marked out of stock and inactive
            p_old = bot.db.execute("SELECT * FROM products WHERE supplier_product_id='old-99'").fetchone()
            self.assertEqual(p_old["supplier_stock"], 0)
            self.assertEqual(p_old["active"], 0)

            # Check new product was inserted with active stock
            p_new = bot.db.execute("SELECT * FROM products WHERE supplier_product_id='new-1'").fetchone()
            self.assertIsNotNone(p_new)
            self.assertEqual(p_new["active"], 1)
            self.assertEqual(p_new["supplier_stock"], 15)

            # Verify response message contains color coded sections
            resp = mock_msg.answer.call_args[0][0]
            self.assertIn("🟢 <b>In Stock (Auto-Fulfill):</b>", resp)
            self.assertIn("🟡 <b>Manual / Assisted Services:</b>", resp)
            self.assertIn("🔴 <b>Out of Stock / Unavailable:</b>", resp)

    async def test_manual_order_fulfillment_and_deliver_command(self):
        # Create manual product
        pid = bot.db.execute("""
            INSERT INTO products(name, price, active, auto_fulfill, delivery_type)
            VALUES('iCloud 2TB 3M', 1150, 1, 0, 'manual')
        """).lastrowid

        oid = bot.db.execute("""
            INSERT INTO orders(user_id, product_id, product_name, price, status)
            VALUES(9001, ?, 'iCloud 2TB 3M', 1150, 'pending')
        """, (pid,)).lastrowid

        mock_bot = AsyncMock()
        payload, err = await bot.fulfill_order(mock_bot, oid)
        self.assertIsNone(err)
        self.assertEqual(payload, "MANUAL_PENDING")

        ord_rec = bot.db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        self.assertEqual(ord_rec["status"], "manual_pending")

        # Now test /deliver command
        mock_msg = AsyncMock()
        mock_msg.bot = mock_bot
        mock_cmd = MagicMock()
        mock_cmd.args = f"{oid} https://apple.com/family-invite-link"

        await bot.admin_deliver(mock_msg, mock_cmd)

        ord_delivered = bot.db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        self.assertEqual(ord_delivered["status"], "completed")
        self.assertEqual(ord_delivered["payload"], "https://apple.com/family-invite-link")
        self.assertEqual(mock_bot.send_message.call_count, 2)
        self.assertEqual(mock_bot.send_message.call_args_list[1][0][0], 9001)

    async def test_admin_products_color_coded_badges(self):
        bot.db.execute("DELETE FROM products")
        bot.db.execute("INSERT INTO products(name, price, active, auto_fulfill, supplier_product_id, supplier_stock, delivery_type) VALUES('Auto In-Stock', 100, 1, 1, 'p1', 5, 'auto')")
        bot.db.execute("INSERT INTO products(name, price, active, auto_fulfill, delivery_type) VALUES('Manual Service', 200, 1, 0, 'manual')")
        bot.db.execute("INSERT INTO products(name, price, active, auto_fulfill, supplier_product_id, supplier_stock, delivery_type) VALUES('Auto Out Of Stock', 300, 0, 1, 'p3', 0, 'auto')")

        mock_msg = AsyncMock()
        await bot.admin_products(mock_msg)
        text = mock_msg.answer.call_args[0][0]
        self.assertIn("🟢 [AUTO (5 pcs)]", text)
        self.assertIn("🟡 [MANUAL]", text)
        self.assertIn("🔴 [OUT OF STOCK]", text)


    async def test_perform_supplier_sync_and_reconciliation(self):
        bot.db.execute("DELETE FROM products")
        # Existing item to be updated
        bot.db.execute("INSERT INTO products(id, name, price, supplier_product_id, supplier, auto_fulfill, active, delivery_type, supplier_stock) VALUES(1, 'Old Item', 100, 'sp-1', 'default', 1, 1, 'auto', 10)")
        # Product not in feed to be marked out of stock
        bot.db.execute("INSERT INTO products(id, name, price, supplier_product_id, supplier, auto_fulfill, active, delivery_type, supplier_stock) VALUES(2, 'Delisted Item', 200, 'sp-delisted', 'default', 1, 1, 'auto', 5)")

        mock_products = [
            {"id": "sp-1", "name": "Updated Item", "description": "Desc", "price_cents": 1000, "stock": 25},
            {"id": "sp-2", "name": "New Feed Item", "description": "New Desc", "price_cents": 500, "stock": 0},
        ]
        mock_client = AsyncMock()
        mock_client.api_key = "test_key"
        mock_client.get_products = AsyncMock(return_value=mock_products)

        with patch.object(bot.supplier_registry, "get", return_value=mock_client), \
             patch.object(bot.supplier_registry, "list_suppliers", return_value={"default": mock_client}):
            added, updated, total, errors = await bot.perform_supplier_sync(target_suppliers=["default"], markup=50)

        self.assertEqual(len(errors), 0)
        self.assertEqual(added, 1)
        self.assertEqual(updated, 1)
        self.assertEqual(total, 2)

        # Check updated item
        p1 = bot.db.execute("SELECT * FROM products WHERE id=1").fetchone()
        self.assertEqual(p1["name"], "Updated Item")
        self.assertEqual(p1["supplier_stock"], 25)
        self.assertEqual(p1["price"], 1500)  # 1000 * 1.50
        self.assertEqual(p1["active"], 1)

        # Check delisted item marked out-of-stock
        p2 = bot.db.execute("SELECT * FROM products WHERE id=2").fetchone()
        self.assertEqual(p2["supplier_stock"], 0)
        self.assertEqual(p2["active"], 0)

        # Check new item inserted with stock 0 marked inactive
        p3 = bot.db.execute("SELECT * FROM products WHERE supplier_product_id='sp-2'").fetchone()
        self.assertIsNotNone(p3)
        self.assertEqual(p3["supplier_stock"], 0)
        self.assertEqual(p3["active"], 0)

    def test_catalog_buttons_green_available_and_red_out_of_stock(self):
        bot.db.execute("DELETE FROM products")
        bot.db.execute("INSERT INTO products(id, name, price, active, auto_fulfill, supplier_product_id, supplier_stock, delivery_type) VALUES(1, 'Prime Video 6 Months', 300, 1, 1, 'pv1', 20, 'auto')")
        bot.db.execute("INSERT INTO products(id, name, price, active, auto_fulfill, supplier_product_id, supplier_stock, delivery_type) VALUES(2, 'Snapchat Plus+ 6 Months', 800, 1, 0, NULL, 0, 'manual')")

        prods = bot.db.execute("SELECT * FROM products ORDER BY id").fetchall()

        # Render all products (avail_only=0)
        text_all, kb_all = bot.render_product_list(1001, prods, page=1, cb_prefix="allprods", ctx_prefix="all", back_cb="shop", avail_only=0)
        buttons = [row[0] for row in kb_all.inline_keyboard if row[0].callback_data.startswith("p:")]
        self.assertEqual(len(buttons), 2)

        # Product 1 is available -> green style 'success' and '✅'
        self.assertEqual(buttons[0].style, "success")
        self.assertIn("✅", buttons[0].text)

        # Product 2 is out of stock -> red style 'danger' and '⛔'
        self.assertEqual(buttons[1].style, "danger")
        self.assertIn("⛔", buttons[1].text)

        # Render available only (avail_only=1)
        text_avail, kb_avail = bot.render_product_list(1001, prods, page=1, cb_prefix="allprods", ctx_prefix="all", back_cb="shop", avail_only=1)
        avail_buttons = [row[0] for row in kb_avail.inline_keyboard if row[0].callback_data.startswith("p:")]
        self.assertEqual(len(avail_buttons), 1)
        self.assertIn("Prime Video 6 Months", avail_buttons[0].text)
        self.assertEqual(avail_buttons[0].style, "success")

    async def test_checkout_blocks_out_of_stock_item(self):
        bot.db.execute("DELETE FROM products")
        bot.db.execute("INSERT INTO products(id, name, price, active, auto_fulfill, supplier_product_id, supplier_stock, delivery_type) VALUES(99, 'Out of Stock Game', 500, 1, 1, 'game99', 0, 'auto')")

        mock_cb = AsyncMock()
        mock_cb.from_user.id = 1001
        mock_cb.data = "buyqty:99:1:shop"

        await bot.on_buy_qty(mock_cb)
        mock_cb.answer.assert_called_once_with(bot.t(1001, "out_of_stock"), show_alert=True)


    def test_catalog_alphabetical_and_out_of_stock_at_last_pages(self):
        bot.db.execute("DELETE FROM products")
        # In stock products: Zebra, Apple, Mango
        bot.db.execute("INSERT INTO products(id, name, price, active, auto_fulfill, supplier_product_id, supplier_stock, delivery_type) VALUES(1, 'Zebra VPN', 100, 1, 1, 'z1', 10, 'auto')")
        bot.db.execute("INSERT INTO products(id, name, price, active, auto_fulfill, supplier_product_id, supplier_stock, delivery_type) VALUES(2, 'Apple TV', 200, 1, 1, 'a1', 5, 'auto')")
        bot.db.execute("INSERT INTO products(id, name, price, active, auto_fulfill, supplier_product_id, supplier_stock, delivery_type) VALUES(3, 'Mango Music', 300, 1, 1, 'm1', 8, 'auto')")
        # Out of stock products: Banana (OOS), Zulu (OOS)
        bot.db.execute("INSERT INTO products(id, name, price, active, auto_fulfill, supplier_product_id, supplier_stock, delivery_type) VALUES(4, 'Zulu AI', 400, 0, 1, 'zu1', 0, 'auto')")
        bot.db.execute("INSERT INTO products(id, name, price, active, auto_fulfill, supplier_product_id, supplier_stock, delivery_type) VALUES(5, 'Banana Pro', 500, 0, 1, 'b1', 0, 'auto')")

        prods = bot.db.execute("SELECT * FROM products ORDER BY id").fetchall()
        sorted_prods = bot.sort_catalog_products(prods)

        names = [p["name"] for p in sorted_prods]
        # In-stock items should be first, sorted A-Z: Apple TV, Mango Music, Zebra VPN
        self.assertEqual(names[:3], ["Apple TV", "Mango Music", "Zebra VPN"])
        # Out-of-stock items should follow at the end, sorted A-Z: Banana Pro, Zulu AI
        self.assertEqual(names[3:], ["Banana Pro", "Zulu AI"])

        # Check render_product_list pagination with small PAGE_SIZE simulation (e.g. 2 per page)
        with patch.object(bot, "PAGE_SIZE", 2):
            # Page 1: Apple TV, Mango Music (both in-stock, success)
            _, kb_p1 = bot.render_product_list(1001, prods, page=1, cb_prefix="allprods", ctx_prefix="all", back_cb="shop")
            btns_p1 = [row[0] for row in kb_p1.inline_keyboard if row[0].callback_data.startswith("p:")]
            self.assertEqual([b.style for b in btns_p1], ["success", "success"])
            self.assertIn("Apple TV", btns_p1[0].text)
            self.assertIn("Mango Music", btns_p1[1].text)

            # Page 3 (last page): Zulu AI (out-of-stock, danger)
            _, kb_p3 = bot.render_product_list(1001, prods, page=3, cb_prefix="allprods", ctx_prefix="all", back_cb="shop")
            btns_p3 = [row[0] for row in kb_p3.inline_keyboard if row[0].callback_data.startswith("p:")]
            self.assertEqual(len(btns_p3), 1)
            self.assertEqual(btns_p3[0].style, "danger")
            self.assertIn("Zulu AI", btns_p3[0].text)
            self.assertIn("⛔", btns_p3[0].text)


class TestBotCommands(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        bot.db.execute("DELETE FROM orders")
        bot.db.execute("DELETE FROM products")
        bot.db.execute("DELETE FROM users")

    async def test_cmd_start_and_menu(self):
        msg = MagicMock()
        msg.from_user.id = 555
        msg.from_user.language_code = "en"
        msg.answer = AsyncMock()

        await bot.start(msg)
        msg.answer.assert_called_once()
        args, kwargs = msg.answer.call_args
        self.assertIn("Welcome", args[0])
        self.assertIsNotNone(kwargs.get("reply_markup"))

    async def test_cmd_shop(self):
        msg = MagicMock()
        msg.from_user.id = 555
        msg.from_user.language_code = "en"
        msg.answer = AsyncMock()

        await bot.cmd_shop(msg)
        msg.answer.assert_called_once()
        args, kwargs = msg.answer.call_args
        self.assertIn("category", args[0].lower())
        self.assertIsNotNone(kwargs.get("reply_markup"))

    async def test_cmd_order_history(self):
        msg = MagicMock()
        msg.from_user.id = 555
        msg.answer = AsyncMock()

        await bot.recent_purchases(msg)
        msg.answer.assert_called_once()
        args, _ = msg.answer.call_args
        self.assertIn("haven't made any orders yet", args[0])

    async def test_cmd_support(self):
        msg = MagicMock()
        msg.from_user.id = 555
        msg.from_user.language_code = "en"
        msg.answer = AsyncMock()

        await bot.cmd_support(msg)
        msg.answer.assert_called_once()
        args, kwargs = msg.answer.call_args
        self.assertIn("Support", args[0])
        self.assertIsNotNone(kwargs.get("reply_markup"))


class TestOnChainVerification(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        bot.db.execute("DELETE FROM orders")
        bot.db.execute("DELETE FROM products")
        bot.db.execute("DELETE FROM stock")

    async def test_verify_bep20_usdt_success(self):
        import onchain
        self.assertEqual(len(onchain.USDT_BEP20_CONTRACT), 42)
        valid_hash = "0x" + "a" * 64
        recipient = "0xe37301d1cb7E1d479a1F1A78d6A2EAed317412Db"
        # 10 USDT with 18 decimals in hex = 10 * 10^18
        amount_hex = hex(10 * 10**18)
        recipient_padded = "0x" + "0" * 24 + recipient[2:].lower()

        mock_receipt = {
            "status": "0x1",
            "logs": [
                {
                    "address": onchain.USDT_BEP20_CONTRACT,
                    "topics": [
                        "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef",
                        "0x" + "0" * 64,
                        recipient_padded
                    ],
                    "data": amount_hex
                }
            ]
        }

        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.json = AsyncMock(return_value={"result": mock_receipt})
        cm = AsyncMock()
        cm.__aenter__.return_value = mock_resp
        mock_session = MagicMock()
        mock_session.closed = False
        mock_session.post.return_value = cm

        ok, msg, amt = await onchain.verify_bep20_usdt(valid_hash, recipient, 10.0, session=mock_session)
        self.assertTrue(ok)
        self.assertEqual(amt, 10.0)

    async def test_verify_trc20_usdt_success(self):
        import onchain
        valid_hash = "b" * 64
        recipient = "TUaDYfZ2fBRXSRDm9d6kN9j2J7bi7ZsBLW"
        mock_data = {
            "data": [
                {
                    "event_name": "Transfer",
                    "contract_address": onchain.USDT_TRC20_CONTRACT,
                    "result": {
                        "from": "TOriginWallet123",
                        "to": recipient,
                        "value": "15000000"  # 15 USDT with 6 decimals
                    }
                }
            ]
        }

        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.json = AsyncMock(return_value=mock_data)
        cm = AsyncMock()
        cm.__aenter__.return_value = mock_resp
        mock_session = MagicMock()
        mock_session.closed = False
        mock_session.get.return_value = cm

        ok, msg, amt = await onchain.verify_trc20_usdt(valid_hash, recipient, 15.0, session=mock_session)
        self.assertTrue(ok)
        self.assertEqual(amt, 15.0)

    async def test_verify_trc20_usdt_hex_recipient_match(self):
        import onchain
        valid_hash = "c" * 64
        recipient = "TUaDYfZ2fBRXSRDm9d6kN9j2J7bi7ZsBLW"
        # TronGrid returns 0x-prefixed hex in result.to
        hex_to = "0xcc114714f45ca4b7c9247509687c1b04b81cbfca"
        mock_data = {
            "data": [
                {
                    "event_name": "Transfer",
                    "contract_address": onchain.USDT_TRC20_CONTRACT,
                    "result": {
                        "from": "0xOriginWallet123",
                        "to": hex_to,
                        "value": "20000000"  # 20 USDT
                    }
                }
            ]
        }
        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.json = AsyncMock(return_value=mock_data)
        cm = AsyncMock()
        cm.__aenter__.return_value = mock_resp
        mock_session = MagicMock()
        mock_session.closed = False
        mock_session.get.return_value = cm

        ok, msg, amt = await onchain.verify_trc20_usdt(valid_hash, recipient, 20.0, session=mock_session)
        self.assertTrue(ok)
        self.assertEqual(amt, 20.0)

    async def test_check_and_fulfill_onchain_auto_fulfills(self):
        # Create product with local stock
        bot.db.execute("INSERT INTO products(id, name, price, active, auto_fulfill, delivery_type) VALUES(99, 'Test Pro', 500, 1, 0, 'auto')")
        bot.db.execute("INSERT INTO stock(product_id, payload, sold) VALUES(99, 'KEY-AUTO-123', 0)")
        bot.db.execute("INSERT INTO orders(id, user_id, product_id, product_name, price, status, payment_method) VALUES(501, 777, 99, 'Test Pro', 500, 'pending', 'USDT BEP20')")

        valid_hash = "0x" + "c" * 64
        with patch("onchain.verify_bep20_usdt", new=AsyncMock(return_value=(True, "Verified", 5.0))):
            mock_bot = AsyncMock()
            ok, res = await bot.check_and_fulfill_onchain(501, valid_hash, 777, mock_bot)
            self.assertTrue(ok)
            self.assertEqual(res, "VERIFIED_AND_DELIVERED")

            # Check order is completed with payload
            o = bot.db.execute("SELECT * FROM orders WHERE id=501").fetchone()
            self.assertEqual(o["status"], "completed")
            self.assertEqual(o["payload"], "KEY-AUTO-123")

            # Prevent replay attack with uppercase / lowercase txid
            bot.db.execute("INSERT INTO orders(id, user_id, product_id, product_name, price, status, payment_method) VALUES(502, 888, 99, 'Test Pro', 500, 'pending', 'USDT BEP20')")
            ok2, res2 = await bot.check_and_fulfill_onchain(502, valid_hash.upper(), 888, mock_bot)
            self.assertFalse(ok2)
            self.assertIn("already claimed", res2)




class TestFulfillmentStrategyModelAAndB(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        bot.db.execute("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)")
        bot.db.execute("DELETE FROM settings")

    async def test_model_b_fallback_when_supplier_balance_empty(self):
        bot.db.execute("INSERT OR REPLACE INTO products(id, name, price, active, auto_fulfill, supplier_product_id, supplier_price) VALUES(91, 'Supplier Item A', 1000, 1, 1, 'sup-91', 650)")
        cur = bot.db.execute("INSERT INTO orders(user_id, product_id, product_name, price, quantity, status) VALUES(333, 91, 'Supplier Item A', 1000, 1, 'pending')")
        oid = cur.lastrowid

        bot.set_setting("fulfillment_mode", "auto")

        # Mock supplier balance to be 0.0 (empty top-up account)
        with patch.object(bot.reseller, "get_balance", new=AsyncMock(return_value={"balance": 0.0, "currency": "USD"})), \
             patch("bot.notify_admins", new=AsyncMock()) as mock_notify:
            mock_bot = AsyncMock()
            payload, err = await bot.fulfill_order(mock_bot, oid, force_supplier=False)

            # Automated fulfillment must be PAUSED
            self.assertEqual(payload, "MANUAL_PENDING")
            self.assertIsNone(err)

            # Order status set to manual_pending
            o = bot.db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
            self.assertEqual(o["status"], "manual_pending")

            # Admin notified with Model B instructions
            self.assertTrue(mock_notify.called)
            notify_text = mock_notify.call_args[0][1]
            self.assertIn("Model B Active", notify_text)
            self.assertIn("6.50", notify_text)
            self.assertIn(f"/approve_{oid}", notify_text)

    async def test_admin_approve_forces_supplier_purchase_after_topup(self):
        bot.db.execute("INSERT OR REPLACE INTO products(id, name, price, active, auto_fulfill, supplier_product_id) VALUES(92, 'Supplier Item B', 1000, 1, 1, 'sup-92')")
        cur = bot.db.execute("INSERT INTO orders(user_id, product_id, product_name, price, quantity, status) VALUES(333, 92, 'Supplier Item B', 1000, 1, 'manual_pending')")
        oid = cur.lastrowid

        m = MagicMock()
        m.text = f"/approve_{oid}"
        m.from_user.id = 111222333  # admin id
        m.bot = AsyncMock()
        m.answer = AsyncMock()

        # Admin tops up, so now supplier API order succeeds
        with patch.object(bot.reseller, "create_order", new=AsyncMock(return_value={"order_code": "ORD-123", "value": "DELIVERED-KEY-999"})):
            await bot.admin_approve_order(m)

            o = bot.db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
            self.assertEqual(o["status"], "completed")
            self.assertEqual(o["payload"], "DELIVERED-KEY-999")
            self.assertTrue(m.bot.send_message.called)
            delivered_text = m.bot.send_message.call_args[0][1]
            self.assertIn("DELIVERED-KEY-999", delivered_text)

    async def test_admin_mode_command_toggle(self):
        m = MagicMock()
        m.answer = AsyncMock()

        # Switch to manual
        cmd = MagicMock()
        cmd.args = "manual"
        await bot.admin_mode(m, cmd)
        self.assertEqual(bot.get_setting("fulfillment_mode"), "manual")

        # Switch to auto
        cmd.args = "auto"
        await bot.admin_mode(m, cmd)
        self.assertEqual(bot.get_setting("fulfillment_mode"), "auto")

        # Switch to instant
        cmd.args = "instant"
        await bot.admin_mode(m, cmd)
        self.assertEqual(bot.get_setting("fulfillment_mode"), "instant")


class TestForceSubscriptionGate(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        bot.db.execute("CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT)")
        bot.db.execute("DELETE FROM settings")

    def test_render_fsub_gate_formatting(self):
        channels = ["@Aristocrticc", "@geminiupdate"]
        text, markup = bot.render_fsub_gate(channels)
        self.assertIn("Free join required for use bot, please join.", text)
        self.assertIn("1️⃣ <b>Channel:</b> @Aristocrticc", text)
        self.assertIn("2️⃣ <b>Group:</b> @geminiupdate", text)
        self.assertIn("Check Membership", text)

        buttons = [b for row in markup.inline_keyboard for b in row]
        self.assertEqual(len(buttons), 3)
        self.assertEqual(buttons[0].text, "📢 Join Channel")
        self.assertEqual(buttons[0].url, "https://t.me/Aristocrticc")
        self.assertEqual(buttons[1].text, "💬 Join Group")
        self.assertEqual(buttons[1].url, "https://t.me/geminiupdate")
        self.assertEqual(buttons[2].text, "✅ Check Membership")
        self.assertEqual(buttons[2].callback_data, "check_fsub")

    async def test_admin_is_exempt_from_fsub(self):
        mock_bot = AsyncMock()
        admin_id = list(bot.ADMIN_IDS)[0] if bot.ADMIN_IDS else 99999
        with patch.object(bot, "ADMIN_IDS", {admin_id}), \
             patch.object(bot, "get_fsub_channels", return_value=["@Aristocrticc"]):
            passed, missing = await bot.check_user_fsub(mock_bot, admin_id)
            self.assertTrue(passed)
            self.assertEqual(missing, [])
            mock_bot.get_chat_member.assert_not_called()

    async def test_non_member_fails_fsub(self):
        mock_bot = AsyncMock()
        mock_member = MagicMock()
        mock_member.status = "left"
        mock_bot.get_chat_member.return_value = mock_member

        with patch.object(bot, "ADMIN_IDS", set()), \
             patch.object(bot, "is_fsub_enabled", return_value=True), \
             patch.object(bot, "get_fsub_channels", return_value=["@Aristocrticc"]):
            passed, missing = await bot.check_user_fsub(mock_bot, 123456)
            self.assertFalse(passed)
            self.assertEqual(missing, ["@Aristocrticc"])

    async def test_active_member_passes_fsub(self):
        mock_bot = AsyncMock()
        mock_member = MagicMock()
        mock_member.status = "member"
        mock_bot.get_chat_member.return_value = mock_member

        with patch.object(bot, "ADMIN_IDS", set()), \
             patch.object(bot, "is_fsub_enabled", return_value=True), \
             patch.object(bot, "get_fsub_channels", return_value=["@Aristocrticc"]):
            passed, missing = await bot.check_user_fsub(mock_bot, 123456)
            self.assertTrue(passed)
            self.assertEqual(missing, [])

    async def test_on_check_fsub_callback(self):
        c = MagicMock()
        c.from_user.id = 123456
        c.from_user.language_code = "en"
        c.bot = AsyncMock()
        c.answer = AsyncMock()

        # 1. Not joined yet
        with patch("bot.check_user_fsub", new=AsyncMock(return_value=(False, ["@Aristocrticc"]))), \
             patch("bot.edit", new=AsyncMock()) as mock_edit:
            await bot.on_check_fsub(c)
            self.assertTrue(c.answer.called)
            self.assertIn("not joined", c.answer.call_args[0][0].lower())
            self.assertTrue(mock_edit.called)

        # 2. Joined
        with patch("bot.check_user_fsub", new=AsyncMock(return_value=(True, []))), \
             patch("bot.edit", new=AsyncMock()) as mock_edit:
            await bot.on_check_fsub(c)
            self.assertTrue(c.answer.called)
            self.assertIn("verified", c.answer.call_args[0][0].lower())
            self.assertTrue(mock_edit.called)

    async def test_admin_fsub_management_commands(self):
        m = MagicMock()
        m.answer = AsyncMock()

        # View status
        await bot.admin_fsub(m, None)
        self.assertIn("Force-Subscribe", m.answer.call_args[0][0])

        # Enable / Disable
        cmd = MagicMock()
        cmd.args = "off"
        await bot.admin_fsub(m, cmd)
        self.assertEqual(bot.get_setting("fsub_enabled"), "0")

        cmd.args = "on"
        await bot.admin_fsub(m, cmd)
        self.assertEqual(bot.get_setting("fsub_enabled"), "1")

        # Set channels
        cmd.args = "set @chan1,@chan2"
        await bot.admin_fsub(m, cmd)
        self.assertEqual(bot.get_fsub_channels(), ["@chan1", "@chan2"])

        # Add channel
        cmd.args = "add @chan3"
        await bot.admin_fsub(m, cmd)
        self.assertIn("@chan3", bot.get_fsub_channels())

        # Remove channel
        cmd.args = "remove @chan1"
        await bot.admin_fsub(m, cmd)
        self.assertNotIn("@chan1", bot.get_fsub_channels())

    def test_chunk_lines_preserves_tags(self):
        sample_lines = [f"#{i}. <b>Item {i}</b> · $10.00" for i in range(100)]
        chunks = bot.chunk_lines(sample_lines, max_chars=500)
        self.assertTrue(len(chunks) > 1)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 600)
            self.assertEqual(chunk.count("<b>"), chunk.count("</b>"))

    async def test_search_special_chars_and_length(self):
        m = AsyncMock()
        m.from_user.id = 99999
        m.text = "ChatGPT: Plus_Edition / Extra long query text that exceeds limits"
        bot.pending_inputs[99999] = {"action": "search"}
        await bot.handle_user_text_input(m)
        self.assertTrue(m.answer.called)

    async def test_admin_backup_command(self):
        m = AsyncMock()
        m.answer_document = AsyncMock()
        await bot.admin_backup(m)
        self.assertTrue(m.answer_document.called)
        args, kwargs = m.answer_document.call_args
        doc = args[0]
        self.assertTrue(doc.filename.startswith("creditlog_"))
        self.assertTrue(doc.filename.endswith(".db"))
        self.assertIn("Database Backup", kwargs.get("caption", ""))

    async def test_rate_command_and_helpers(self):
        m = AsyncMock()
        cmd = MagicMock()
        cmd.args = ""
        await bot.admin_setrate(m, cmd)
        self.assertTrue(m.answer.called)

        cmd.args = "1650"
        await bot.admin_setrate(m, cmd)
        self.assertEqual(bot.get_usd_ngn_rate(), 1650)

    async def test_render_payment_methods_with_bank(self):
        p = {"id": 1, "name": "Item 1", "price": 1000, "category": "AI Tools"}
        bot.set_setting("bank_name", "Kuda")
        bot.set_setting("bank_account_number", "1234567890")
        bot.set_setting("bank_account_name", "CreditLog Kuda")

        text, markup = bot.render_payment_methods(12345, p, 1, "shop")
        buttons = [b.text for row in markup.inline_keyboard for b in row]
        self.assertTrue(any("Don't have crypto?" in b for b in buttons))

        text_fiat, markup_fiat = bot.render_fiat_payment_methods(12345, p, 1, "shop")
        fiat_buttons = [b.text for row in markup_fiat.inline_keyboard for b in row]
        self.assertTrue(any("Direct Bank Transfer" in b for b in fiat_buttons))

    async def test_manual_delivery_product_checkout_not_blocked(self):
        # Insert a manual assisted setup product with 0 local stock rows
        cur = bot.db.execute(
            "INSERT INTO products(name, description, price, delivery_type, auto_fulfill, active) VALUES(?,?,?,?,?,?)",
            ("Test Assisted Service", "Assisted manual setup", 5000, "manual", 0, 1)
        )
        pid = cur.lastrowid
        p = bot.db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()

        # 1. Product card should render 1, 5, 10
        card_text, card_kb = bot.render_product_card(12345, p, "shop")
        self.assertIn("Manual / Assisted Delivery", card_text)
        qty_btn_texts = [b.text for row in card_kb.inline_keyboard for b in row]
        self.assertIn("1", qty_btn_texts)
        self.assertIn("5", qty_btn_texts)
        self.assertIn("10", qty_btn_texts)

        # 2. start_checkout should not block with out of stock
        event = AsyncMock()
        event.answer = AsyncMock()
        event.message = AsyncMock()
        with patch.object(bot, "render_order_summary", return_value=("Summary", bot.InlineKeyboardMarkup(inline_keyboard=[]))):
            await bot.start_checkout(event, 12345, p, 5, "shop")
            self.assertTrue(event.answer.called)
            # Ensure it didn't call answer with "Not enough stock"
            called_args = event.answer.call_args[0] if event.answer.call_args else ()
            if called_args:
                self.assertNotIn("Not enough stock", called_args[0])

    async def test_payment_callbacks_repeat_click_on_manual_pending(self):
        cur = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, quantity, payment_method, status, txid) VALUES(?,?,?,?,?,?,'manual_pending',?)",
            (12345, 1, "Manual Item", 1000, 1, "bank", "REF_REPEAT_123")
        )
        oid = cur.lastrowid

        c = AsyncMock()
        c.data = f"chk_manual:{oid}"
        c.from_user.id = 12345
        c.answer = AsyncMock()

        with patch.object(bot, "fulfill_order") as mock_fulfill:
            await bot.on_check_manual_status(c)
            # Must NOT call fulfill_order again
            self.assertFalse(mock_fulfill.called)
            c.answer.assert_called_with("⏳ Payment received! Your order is currently pending fulfillment by support.", show_alert=True)

    async def test_payment_callbacks_rejected_or_refunded(self):
        cur = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, quantity, payment_method, status, txid) VALUES(?,?,?,?,?,?,'rejected',?)",
            (12345, 1, "Item", 1000, 1, "bank", "REF_REJ_123")
        )
        oid = cur.lastrowid

        c = AsyncMock()
        c.data = f"chk_manual:{oid}"
        c.from_user.id = 12345
        c.answer = AsyncMock()

        await bot.on_check_manual_status(c)
        c.answer.assert_called_with("⚠️ This order was cancelled or refunded. Please contact support.", show_alert=True)

    async def test_admin_commands_empty_args_do_not_crash(self):
        m = AsyncMock()
        m.answer = AsyncMock()
        cmd = AsyncMock()
        cmd.args = None

        await bot.admin_refund(m, cmd)
        m.answer.assert_called_with("Usage: /refund <order_id>")

        await bot.admin_toggle(m, cmd)
        m.answer.assert_called_with("Usage: /toggle <product_id>")

        await bot.admin_setprice(m, cmd)
        self.assertIn("Usage: /setprice", m.answer.call_args[0][0])

        await bot.admin_setmargin(m, cmd)
        self.assertIn("Usage: /setmargin", m.answer.call_args[0][0])

        await bot.admin_supplier_link(m, cmd)
        self.assertIn("Usage: /s_link", m.answer.call_args[0][0])

        await bot.admin_supplier_unlink(m, cmd)
        self.assertIn("Usage: /s_unlink", m.answer.call_args[0][0])

    async def test_recent_purchases_includes_manual_pending(self):
        cur = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, quantity, payment_method, status) VALUES(?,?,?,?,?,?,'manual_pending')",
            (99999, 1, "Assisted Subscription", 2500, 1, "bank")
        )
        oid = cur.lastrowid

        event = AsyncMock()
        event.from_user.id = 99999
        event.bot = AsyncMock()
        event.answer = AsyncMock()

        with patch.object(bot, "check_user_fsub", new=AsyncMock(return_value=(True, []))):
            await bot.recent_purchases(event)
            self.assertTrue(event.answer.called)
            ans_text = event.answer.call_args[0][0]
            self.assertIn(f"Order #{oid}", ans_text)
            self.assertIn("Processing / Awaiting support delivery", ans_text)

    def test_manual_delivery_products_not_blocked_when_stock_none(self):
        bot.db.execute("DELETE FROM products")
        bot.db.execute("INSERT INTO products(id, name, price, active, auto_fulfill, supplier_product_id, supplier_stock, delivery_type) VALUES(101, 'Cursor Pro 1M', 1500, 1, 0, NULL, NULL, 'manual')")
        p = bot.db.execute("SELECT * FROM products WHERE id=101").fetchone()
        self.assertTrue(bot.is_product_available(p))

    def test_manual_delivery_out_of_stock_when_stock_zero(self):
        bot.db.execute("DELETE FROM products")
        bot.db.execute("INSERT INTO products(id, name, price, active, auto_fulfill, supplier_product_id, supplier_stock, delivery_type) VALUES(102, 'Snapchat Plus 6M', 800, 1, 0, NULL, 0, 'manual')")
        p = bot.db.execute("SELECT * FROM products WHERE id=102").fetchone()
        self.assertFalse(bot.is_product_available(p))

    async def test_check_and_fulfill_onchain_manual_pending(self):
        bot.db.execute("DELETE FROM products")
        bot.db.execute("INSERT INTO products(id, name, price, active, auto_fulfill, supplier_product_id, supplier_stock, delivery_type) VALUES(201, 'Manual Assisted Setup', 1000, 1, 0, NULL, NULL, 'manual')")
        cur = bot.db.execute("INSERT INTO orders(user_id, product_id, product_name, price, quantity, payment_method, status) VALUES(3333, 201, 'Manual Assisted Setup', 1000, 1, 'bep20', 'pending')")
        oid = cur.lastrowid

        mock_bot = AsyncMock()
        with patch.object(bot.onchain, "verify_bep20_usdt", new=AsyncMock(return_value=(True, "Verified", 10.0))):
            verified, result = await bot.check_and_fulfill_onchain(oid, "0xhash123", 3333, mock_bot)
            self.assertTrue(verified)
            self.assertEqual(result, "MANUAL_PENDING")
            o = bot.db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
            self.assertEqual(o["status"], "manual_pending")

    async def test_cancel_order_clears_pending_inputs(self):
        cur = bot.db.execute("INSERT INTO orders(user_id, product_id, product_name, price, quantity, payment_method, status) VALUES(4444, 1, 'Item', 1000, 1, 'bep20', 'pending')")
        oid = cur.lastrowid
        bot.pending_inputs[4444] = {"action": "txid", "oid": oid}

        c = AsyncMock()
        c.from_user.id = 4444
        c.data = f"cancel_order:{oid}"
        c.message.edit_text = AsyncMock()

        await bot.on_cancel_order(c)
        self.assertNotIn(4444, bot.pending_inputs)
        o = bot.db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        self.assertEqual(o["status"], "cancelled")

    async def test_admin_refund_sets_status_and_notifies_user(self):
        cur = bot.db.execute("INSERT INTO orders(user_id, product_id, product_name, price, quantity, payment_method, status, refunded) VALUES(5555, 1, 'Refundable Item', 1000, 1, 'bank', 'completed', 0)")
        oid = cur.lastrowid

        m = AsyncMock()
        cmd = AsyncMock()
        cmd.args = str(oid)
        m.bot.send_message = AsyncMock()

        await bot.admin_refund(m, cmd)
        o = bot.db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        self.assertEqual(o["refunded"], 1)
        self.assertEqual(o["status"], "refunded")
        self.assertTrue(m.bot.send_message.called)
        self.assertEqual(m.bot.send_message.call_args[0][0], 5555)
        self.assertIn("Refund Processed", m.bot.send_message.call_args[0][1])

    async def test_admin_mode_forced_instant_displays_model_a(self):
        bot.set_setting("fulfillment_mode", "instant")
        m = AsyncMock()
        cmd = AsyncMock()
        cmd.args = None

        with patch.object(bot.reseller, "get_balance", new=AsyncMock(return_value={"balance": 0.0})):
            await bot.admin_mode(m, cmd)
            self.assertTrue(m.answer.called)
            ans = m.answer.call_args[0][0]
            self.assertIn("INSTANT", ans)
            self.assertIn("Model A (Instant Auto-Delivery)", ans)

    async def test_admin_approve_order_blocked_when_refunded_or_cancelled(self):
        cur = bot.db.execute("INSERT INTO orders(user_id, product_id, product_name, price, quantity, payment_method, status, refunded) VALUES(7771, 1, 'Refunded Item', 500, 1, 'bep20', 'refunded', 1)")
        oid = cur.lastrowid
        m = AsyncMock()
        cmd = AsyncMock()
        cmd.args = str(oid)
        await bot.admin_approve_order(m, cmd)
        self.assertTrue(m.answer.called)
        self.assertIn("refunded or cancelled", m.answer.call_args[0][0])

    async def test_admin_reject_order_blocked_when_completed(self):
        cur = bot.db.execute("INSERT INTO orders(user_id, product_id, product_name, price, quantity, payment_method, status, refunded, payload) VALUES(7772, 1, 'Done Item', 500, 1, 'bep20', 'completed', 0, 'CREDENTIALS')")
        oid = cur.lastrowid
        m = AsyncMock()
        cmd = AsyncMock()
        cmd.args = str(oid)
        await bot.admin_reject_order(m, cmd)
        self.assertTrue(m.answer.called)
        self.assertIn("already completed", m.answer.call_args[0][0])

    async def test_admin_deliver_blocked_when_refunded_or_cancelled(self):
        cur = bot.db.execute("INSERT INTO orders(user_id, product_id, product_name, price, quantity, payment_method, status, refunded) VALUES(7773, 1, 'Cancelled Item', 500, 1, 'bep20', 'cancelled', 0)")
        oid = cur.lastrowid
        m = AsyncMock()
        cmd = AsyncMock()
        cmd.args = f"{oid} my-token-123"
        await bot.admin_deliver(m, cmd)
        self.assertTrue(m.answer.called)
        self.assertIn("refunded or cancelled", m.answer.call_args[0][0])


class TestOnchainVerification(unittest.IsolatedAsyncioTestCase):
    def test_tron_base58_to_hex_variants(self):
        addr = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
        variants = onchain.tron_base58_to_hex_variants(addr)
        self.assertTrue(len(variants) >= 1)
        self.assertIn(addr.lower(), variants)

    async def test_verify_bep20_usdt_invalid_hash_format(self):
        valid, msg, amt = await onchain.verify_bep20_usdt("0x123", "0x55d398326f99059fF775485246999027B3197955", 10.0)
        self.assertFalse(valid)
        self.assertIn("Invalid BEP-20 transaction hash", msg)
        self.assertIsNone(amt)

    async def test_verify_bep20_usdt_invalid_recipient_address(self):
        dummy_hash = "0x" + "a" * 64
        valid, msg, amt = await onchain.verify_bep20_usdt(dummy_hash, "not-a-wallet", 10.0)
        self.assertFalse(valid)
        self.assertIn("misconfigured", msg)
        self.assertIsNone(amt)

    async def test_verify_trc20_usdt_invalid_hash_format(self):
        valid, msg, amt = await onchain.verify_trc20_usdt("123", "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t", 10.0)
        self.assertFalse(valid)
        self.assertIn("Invalid TRC-20 transaction hash", msg)
        self.assertIsNone(amt)

    async def test_verify_trc20_usdt_invalid_recipient_address(self):
        dummy_hash = "a" * 64
        valid, msg, amt = await onchain.verify_trc20_usdt(dummy_hash, "0xInvalidTronAddress", 10.0)
        self.assertFalse(valid)
        self.assertIn("misconfigured", msg)
        self.assertIsNone(amt)

    async def test_verify_trc20_usdt_success_with_hex_contract_and_to_address(self):
        recipient = "TUaDYfZ2fBRXSRDm9d6kN9j2J7bi7ZsBLW"
        recipient_hex = onchain.tron_base58_to_hex_variants(recipient)[1]  # 0x-hex format
        mock_event_data = {
            "data": [
                {
                    "event_name": "Transfer",
                    "contract_address": "41a614f803b6fd780986a42c78ec9c7f77e6ded13c",  # Hex contract
                    "result": {
                        "to": recipient_hex,
                        "value": "15000000"  # 15 USDT
                    }
                }
            ]
        }

        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.json = AsyncMock(return_value=mock_event_data)

        session = AsyncMock()
        session.closed = False
        session.get = MagicMock(return_value=AsyncMock(__aenter__=AsyncMock(return_value=mock_resp), __aexit__=AsyncMock()))

        dummy_hash = "c" * 64
        valid, msg, amt = await onchain.verify_trc20_usdt(dummy_hash, recipient, 15.0, session=session)
        self.assertTrue(valid)
        self.assertEqual(amt, 15.0)
        self.assertIn("successfully", msg)

    def test_safe_int_env(self):
        with patch.dict(os.environ, {"TEST_INT_EMPTY": "", "TEST_INT_VALID": "2000", "TEST_INT_BAD": "abc"}):
            self.assertEqual(bot.safe_int_env("TEST_INT_EMPTY", 1450), 1450)
            self.assertEqual(bot.safe_int_env("TEST_INT_VALID", 1450), 2000)
            self.assertEqual(bot.safe_int_env("TEST_INT_BAD", 1450), 1450)
            self.assertEqual(bot.safe_int_env("NON_EXISTENT_KEY", 1450), 1450)

    def test_early_helpers_defined(self):
        self.assertEqual(bot.esc("<script>"), "&lt;script&gt;")
        self.assertEqual(bot.usd(1250), "$12.50")

    def test_recent_purchases_query(self):
        test_uid = 999888777
        bot.db.execute("INSERT INTO users(id) VALUES(?) ON CONFLICT DO NOTHING", (test_uid,))
        bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, status) VALUES (?, 1, 'Failed Item', 500, 'failed')",
            (test_uid,)
        )
        bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, status) VALUES (?, 1, 'Pending Item', 500, 'manual_pending')",
            (test_uid,)
        )
        rows = bot.db.execute(
            "SELECT * FROM orders WHERE user_id=? AND status IN ('completed', 'manual_pending', 'paid', 'failed') ORDER BY id DESC LIMIT 10",
            (test_uid,)
        ).fetchall()
        self.assertEqual(len(rows), 2)
        statuses = [r["status"] for r in rows]
        self.assertIn("failed", statuses)
        self.assertIn("manual_pending", statuses)
        bot.db.execute("DELETE FROM orders WHERE user_id=?", (test_uid,))


    async def test_admin_addproduct_price_validation(self):
        m = AsyncMock()
        cmd = AsyncMock()
        cmd.args = "0.00 Bad Item | desc"
        await bot.admin_addproduct(m, cmd)
        self.assertTrue(m.answer.called)
        self.assertIn("Price must be greater than", m.answer.call_args[0][0])

        cmd.args = "-5.00 Bad Negative Item"
        await bot.admin_addproduct(m, cmd)
        self.assertIn("Price must be greater than", m.answer.call_args[0][0])

    async def test_handle_user_text_input_txid_blocked_for_completed_or_refunded(self):
        cur = bot.db.execute("INSERT INTO orders(user_id, product_id, product_name, price, quantity, payment_method, status, refunded) VALUES(6601, 1, 'Done Item', 500, 1, 'binance', 'completed', 0)")
        oid1 = cur.lastrowid
        cur2 = bot.db.execute("INSERT INTO orders(user_id, product_id, product_name, price, quantity, payment_method, status, refunded) VALUES(6602, 1, 'Cancelled Item', 500, 1, 'binance', 'cancelled', 0)")
        oid2 = cur2.lastrowid

        m1 = AsyncMock()
        m1.from_user.id = 6601
        m1.text = "TXID_TEST_COMPLETED"
        bot.pending_inputs[6601] = {"action": "txid", "oid": oid1}
        await bot.handle_user_text_input(m1)
        self.assertTrue(m1.answer.called)
        self.assertIn("already completed", m1.answer.call_args[0][0])

        m2 = AsyncMock()
        m2.from_user.id = 6602
        m2.text = "TXID_TEST_CANCELLED"
        bot.pending_inputs[6602] = {"action": "txid", "oid": oid2}
        await bot.handle_user_text_input(m2)
        self.assertTrue(m2.answer.called)
        self.assertIn("cancelled or refunded", m2.answer.call_args[0][0])

    async def test_admin_broadcast_html_fallback(self):
        m = AsyncMock()
        cmd = AsyncMock()
        cmd.args = "Test <unclosed tag & message"
        bot.db.execute("INSERT INTO users(id) VALUES(11001) ON CONFLICT DO NOTHING")
        # First send fails (simulating HTML parse error), second succeeds with parse_mode=None
        send_mock = AsyncMock(side_effect=[Exception("Can't parse entities: unclosed tag"), None])
        m.bot.send_message = send_mock
        await bot.admin_broadcast(m, cmd)
        self.assertTrue(m.answer.called)
        self.assertIn("Broadcast completed", m.answer.call_args[0][0])
        bot.db.execute("DELETE FROM users WHERE id=11001")

    async def test_admin_broadcaster_pause_and_play(self):
        m = AsyncMock()
        cmd = AsyncMock()

        # 1. Start enabled
        bot.set_setting("broadcaster_enabled", "1")
        self.assertTrue(bot.is_broadcaster_enabled())

        # 2. Pause via admin_pause_broadcaster
        await bot.admin_pause_broadcaster(m, cmd)
        self.assertFalse(bot.is_broadcaster_enabled())
        self.assertIn("Paused", m.answer.call_args[0][0])

        # 3. Status shows paused
        cmd.args = "status"
        await bot.admin_broadcast(m, cmd)
        self.assertIn("Paused", m.answer.call_args[0][0])

        # 4. Resume via admin_play_broadcaster
        await bot.admin_play_broadcaster(m, cmd)
        self.assertTrue(bot.is_broadcaster_enabled())
        self.assertIn("Resumed", m.answer.call_args[0][0])

        # 5. Empty args shows status
        cmd.args = None
        await bot.admin_broadcast(m, cmd)
        self.assertIn("Active", m.answer.call_args[0][0])

        # 6. Pause via /broadcast pause arg
        cmd.args = "pause"
        await bot.admin_broadcast(m, cmd)
        self.assertFalse(bot.is_broadcaster_enabled())
        self.assertIn("Paused", m.answer.call_args[0][0])

        # 7. Resume via /broadcast play arg
        cmd.args = "play"
        await bot.admin_broadcast(m, cmd)
        self.assertTrue(bot.is_broadcaster_enabled())
        self.assertIn("Resumed", m.answer.call_args[0][0])

        # 8. Toggle via /broadcast toggle arg
        cmd.args = "toggle"
        await bot.admin_broadcast(m, cmd)
        self.assertFalse(bot.is_broadcaster_enabled())
        cmd.args = "toggle"
        await bot.admin_broadcast(m, cmd)
        self.assertTrue(bot.is_broadcaster_enabled())

    def test_render_admin_help_includes_start(self):
        text, markup = bot.render_admin_help()
        self.assertIn("/start", text)
        self.assertIn("/admin", text)

    async def test_admin_mode_fulfillment(self):
        m = AsyncMock()
        cmd = AsyncMock()
        
        # Test switching to manual
        cmd.args = "manual"
        await bot.admin_mode(m, cmd)
        self.assertIn("MODEL B", m.answer.call_args[0][0])
        self.assertEqual(bot.get_setting("fulfillment_mode"), "manual")

        # Test switching to instant
        cmd.args = "instant"
        await bot.admin_mode(m, cmd)
        self.assertIn("MODEL A", m.answer.call_args[0][0])
        self.assertEqual(bot.get_setting("fulfillment_mode"), "instant")

        # Test switching to auto
        cmd.args = "auto"
        await bot.admin_mode(m, cmd)
        self.assertIn("AUTO", m.answer.call_args[0][0])
        self.assertEqual(bot.get_setting("fulfillment_mode"), "auto")

        # Test viewing status
        cmd.args = ""
        mock_sup = AsyncMock()
        mock_sup.get_balance = AsyncMock(return_value={"balance": 50.0})
        with patch.object(bot.supplier_registry, "get", return_value=mock_sup):
            await bot.admin_mode(m, cmd)
            self.assertIn("Store Fulfillment Strategy", m.answer.call_args[0][0])
            self.assertIn("$50.00 USDT", m.answer.call_args[0][0])

    async def test_admin_supplier_orders(self):
        m = AsyncMock()
        cmd = AsyncMock()
        cmd.args = ""

        mock_client = AsyncMock()
        mock_client.api_key = "test_key"
        mock_client.get_orders = AsyncMock(return_value=[
            {"orderCode": "ORD-101", "productId": "Netflix 1M", "price": "$12.00"}
        ])

        with patch.object(bot.supplier_registry, "get", return_value=mock_client):
            await bot.admin_supplier_orders(m, cmd)
            self.assertTrue(m.answer.called)
            text = m.answer.call_args[0][0]
            self.assertIn("Recent Supplier Orders", text)
            self.assertIn("ORD-101", text)
            self.assertIn("Netflix 1M", text)

        # Test with named supplier
        cmd.args = "custom_hub"
        with patch.object(bot.supplier_registry, "get", return_value=mock_client):
            await bot.admin_supplier_orders(m, cmd)
            text2 = m.answer.call_args[0][0]
            self.assertIn("custom_hub", text2)

    async def test_admin_supplier_info_and_defaults(self):
        m = AsyncMock()
        mock_sup = AsyncMock()
        mock_sup.base_url = "https://api.supplier.example"
        mock_sup.api_key = "test_key"
        mock_sup.get_balance = AsyncMock(return_value={"balance": 12.5, "currency": "USD"})
        mock_sup.get_info = AsyncMock(return_value={"email": "admin@example.com"})

        with patch.object(bot.supplier_registry, "list_suppliers", return_value={"default": mock_sup}):
            # Overview without args
            await bot.admin_supplier_info(m)
            self.assertTrue(m.answer.called)
            text = m.answer.call_args[0][0]
            self.assertIn("🌐 <b>Supplier API Status</b>", text)
            self.assertIn("$12.50 USD", text)

            # Details with valid supplier name
            cmd = AsyncMock()
            cmd.args = "default"
            await bot.admin_supplier_info(m, cmd)
            text = m.answer.call_args[0][0]
            self.assertIn("🌐 <b>Supplier API Status</b>", text)
            self.assertIn("$12.50 USD", text)

            # Query with invalid supplier name
            cmd.args = "unknown_supplier"
            await bot.admin_supplier_info(m, cmd)
            text = m.answer.call_args[0][0]
            self.assertIn("not found in registry", text)
            self.assertIn("unknown_supplier", text)

        # Verify command=None resilience for setrate and setbank
        m.reset_mock()
        await bot.admin_setrate(m)
        self.assertIn("USD / NGN Exchange Rate", m.answer.call_args[0][0])

        m.reset_mock()
        await bot.admin_setbank(m)
        self.assertIn("Direct Bank Transfer Status", m.answer.call_args[0][0])

    def test_usd_formatting_resilience(self):
        self.assertEqual(bot.usd(100), "$1.00")
        self.assertEqual(bot.usd(1250), "$12.50")
        self.assertEqual(bot.usd(0), "$0.00")
        self.assertEqual(bot.usd(None), "$0.00")
        self.assertEqual(bot.usd(""), "$0.00")
        self.assertEqual(bot.usd("invalid"), "$0.00")
        self.assertEqual(bot.usd("500"), "$5.00")

    async def test_pending_inputs_retention(self):
        uid = 99881
        m = AsyncMock()
        m.from_user.id = uid

        # 1. Test search with invalid characters keeps state
        bot.pending_inputs[uid] = {"action": "search"}
        m.text = "???@@@"
        await bot.handle_user_text_input(m)
        self.assertIn("valid search keyword", m.answer.call_args[0][0])
        self.assertIn(uid, bot.pending_inputs)
        self.assertEqual(bot.pending_inputs[uid]["action"], "search")

        # 2. Test txid with empty string or duplicate keeps state
        oid = bot.db.execute("INSERT INTO orders(user_id, product_id, product_name, price, status) VALUES(?,?,?,?,?)",
                             (uid, 1, "Item", 1000, "pending")).lastrowid
        bot.pending_inputs[uid] = {"action": "txid", "oid": oid}
        m.text = "   "
        await bot.handle_user_text_input(m)
        self.assertIn("valid transaction reference", m.answer.call_args[0][0])
        self.assertIn(uid, bot.pending_inputs)

        # Insert conflicting completed order with existing txid
        bot.db.execute("INSERT INTO orders(user_id, product_id, product_name, price, status, txid) VALUES(?,?,?,?,?,?)",
                       (99882, 1, "Item 2", 1000, "completed", "REPLAY_TX_123"))
        m.text = "REPLAY_TX_123"
        await bot.handle_user_text_input(m)
        self.assertIn("already submitted", m.answer.call_args[0][0])
        self.assertIn(uid, bot.pending_inputs)
        bot.pending_inputs.pop(uid, None)

    def test_parse_currency_amount(self):
        # Set known exchange rate
        bot.set_usd_ngn_rate(1450)

        # 1. USD formats
        cents, curr, val = bot.parse_currency_amount("$12.50")
        self.assertEqual(cents, 1250)
        self.assertEqual(curr, "USD")
        self.assertEqual(val, 12.50)

        cents, curr, val = bot.parse_currency_amount("12.50 USD")
        self.assertEqual(cents, 1250)
        self.assertEqual(curr, "USD")

        cents, curr, val = bot.parse_currency_amount("12.50 usd")
        self.assertEqual(cents, 1250)

        cents, curr, val = bot.parse_currency_amount("12.50", default_curr="USD")
        self.assertEqual(cents, 1250)
        self.assertEqual(curr, "USD")

        # 2. NGN formats (14,500 NGN at 1450 = 1000 cents = $10.00)
        cents, curr, val = bot.parse_currency_amount("₦14,500")
        self.assertEqual(cents, 1000)
        self.assertEqual(curr, "NGN")
        self.assertEqual(val, 14500.0)

        cents, curr, val = bot.parse_currency_amount("14500 NGN")
        self.assertEqual(cents, 1000)
        self.assertEqual(curr, "NGN")

        cents, curr, val = bot.parse_currency_amount("14500 NAIRA")
        self.assertEqual(cents, 1000)
        self.assertEqual(curr, "NGN")

        cents, curr, val = bot.parse_currency_amount("N14500")
        self.assertEqual(cents, 1000)
        self.assertEqual(curr, "NGN")

        # Fallback to default_curr when no explicit symbol
        cents, curr, val = bot.parse_currency_amount("14500", default_curr="NGN")
        self.assertEqual(cents, 1000)
        self.assertEqual(curr, "NGN")

        cents, curr, val = bot.parse_currency_amount("14500", default_curr="USD")
        self.assertEqual(cents, 1450000)
        self.assertEqual(curr, "USD")

        # 3. Invalid inputs
        with self.assertRaises(ValueError):
            bot.parse_currency_amount("")
        with self.assertRaises(ValueError):
            bot.parse_currency_amount("0")
        with self.assertRaises(ValueError):
            bot.parse_currency_amount("-15")
        with self.assertRaises(ValueError):
            bot.parse_currency_amount("invalid_price")

    async def test_admin_setprice_multi_currency(self):
        bot.set_usd_ngn_rate(1450)
        admin_id = 111222333
        bot.db.execute("INSERT OR REPLACE INTO users(id, currency, lang) VALUES(?, 'USD', 'en')", (admin_id,))
        pid = bot.db.execute("INSERT INTO products(name, description, price, category, active) VALUES('Test Sub', 'Desc', 500, 'AI Tools', 1)").lastrowid

        m = AsyncMock()
        m.from_user.id = admin_id
        cmd = AsyncMock()

        # Set price in NGN: 14,500 NGN -> 1000 cents ($10.00)
        cmd.args = f"{pid} 14500 NGN"
        await bot.admin_setprice(m, cmd)
        p = bot.db.execute("SELECT price FROM products WHERE id=?", (pid,)).fetchone()
        self.assertEqual(p["price"], 1000)
        text = m.answer.call_args[0][0]
        self.assertIn("$10.00", text)
        self.assertNotIn("₦14,500", text)

        # Set price using symbol ₦
        m.reset_mock()
        cmd.args = f"{pid} ₦29000"
        await bot.admin_setprice(m, cmd)
        p = bot.db.execute("SELECT price FROM products WHERE id=?", (pid,)).fetchone()
        self.assertEqual(p["price"], 2000)
        text = m.answer.call_args[0][0]
        self.assertIn("$20.00", text)
        self.assertNotIn("₦29,000", text)

        # Set price with admin's currency set to NGN and no explicit symbol
        bot.db.execute("UPDATE users SET currency='NGN' WHERE id=?", (admin_id,))
        m.reset_mock()
        cmd.args = f"{pid} 14500"
        await bot.admin_setprice(m, cmd)
        p = bot.db.execute("SELECT price FROM products WHERE id=?", (pid,)).fetchone()
        self.assertEqual(p["price"], 1000)
        text_ngn_admin = m.answer.call_args[0][0]
        self.assertIn("₦14,500", text_ngn_admin)
        self.assertNotIn("$10.00", text_ngn_admin)

        # Set price in USD explicitly even if admin currency is NGN -> shown in admin's active currency (NGN)
        m.reset_mock()
        cmd.args = f"{pid} $5.00"
        await bot.admin_setprice(m, cmd)
        p = bot.db.execute("SELECT price FROM products WHERE id=?", (pid,)).fetchone()
        self.assertEqual(p["price"], 500)
        text_usd_admin_ngn = m.answer.call_args[0][0]
        self.assertIn("₦7,250", text_usd_admin_ngn)
        self.assertNotIn("$5.00", text_usd_admin_ngn)

    async def test_admin_addproduct_multi_currency(self):
        bot.set_usd_ngn_rate(1450)
        admin_id = 111222333
        bot.db.execute("INSERT OR REPLACE INTO users(id, currency, lang) VALUES(?, 'USD', 'en')", (admin_id,))

        m = AsyncMock()
        m.from_user.id = admin_id
        cmd = AsyncMock()

        # Add product in USD
        cmd.args = "$15.00 ChatGPT Plus Account | Full access"
        await bot.admin_addproduct(m, cmd)
        p1 = bot.db.execute("SELECT * FROM products WHERE name='ChatGPT Plus Account'").fetchone()
        self.assertIsNotNone(p1)
        self.assertEqual(p1["price"], 1500)
        text1 = m.answer.call_args[0][0]
        self.assertIn("$15.00", text1)
        self.assertNotIn("₦21,750", text1)

        # Add product in NGN (admin currency is USD -> displayed in USD)
        m.reset_mock()
        cmd.args = "14500 NGN Netflix Premium 1M | UHD 4K"
        await bot.admin_addproduct(m, cmd)
        p2 = bot.db.execute("SELECT * FROM products WHERE name='Netflix Premium 1M'").fetchone()
        self.assertIsNotNone(p2)
        self.assertEqual(p2["price"], 1000)
        text2 = m.answer.call_args[0][0]
        self.assertIn("$10.00", text2)
        self.assertNotIn("₦14,500", text2)

    async def test_admin_views_in_chosen_currency(self):
        bot.set_usd_ngn_rate(1450)
        admin_id = 111222333

        # Test admin products with USD active
        bot.db.execute("INSERT OR REPLACE INTO users(id, currency, lang) VALUES(?, 'USD', 'en')", (admin_id,))
        m = AsyncMock()
        m.from_user.id = admin_id
        await bot.admin_products(m)
        text_usd = m.answer.call_args[0][0]
        self.assertIn("Currency: USD", text_usd)

        # Test admin products with NGN active
        bot.db.execute("UPDATE users SET currency='NGN' WHERE id=?", (admin_id,))
        m.reset_mock()
        await bot.admin_products(m)
        text_ngn = m.answer.call_args[0][0]
        self.assertIn("Currency: NGN", text_ngn)

        # Test admin stats in NGN
        m.reset_mock()
        await bot.admin_stats(m)
        text_stats = m.answer.call_args[0][0]
        self.assertIn("Total revenue:", text_stats)
        self.assertIn("₦", text_stats)
        self.assertNotIn("USD", text_stats)

        # Test admin stats in USD
        bot.db.execute("UPDATE users SET currency='USD' WHERE id=?", (admin_id,))
        m.reset_mock()
        await bot.admin_stats(m)
        text_stats_usd = m.answer.call_args[0][0]
        self.assertIn("Total revenue:", text_stats_usd)
        self.assertIn("$", text_stats_usd)
        self.assertNotIn("₦", text_stats_usd)

    async def test_custom_qty_and_payment_screens_currency_sync(self):
        bot.set_usd_ngn_rate(1450)
        uid = 556677
        bot.db.execute("INSERT OR REPLACE INTO users(id, currency, lang) VALUES(?, 'NGN', 'en')", (uid,))
        pid = bot.db.execute("INSERT INTO products(name, description, price, category, active) VALUES('Sync Item', 'Desc', 1000, 'AI Tools', 1)").lastrowid

        # 1. Custom Qty
        c = AsyncMock()
        c.from_user.id = uid
        c.data = f"cqty:{pid}:shop"
        await bot.on_custom_qty(c)
        msg_text = c.message.answer.call_args[0][0]
        self.assertIn("💵 <b>Unit Price:</b> ₦14,500", msg_text)

        # 2. Manual Pay Info
        oid = bot.db.execute("INSERT INTO orders(user_id, product_id, product_name, price, status) VALUES(?,?,?,?,?)",
                             (uid, pid, "Sync Item", 1000, "pending")).lastrowid
        c.reset_mock()
        c.data = f"manual_pay:{oid}"
        await bot.manual_pay_info(c)
        pay_info_text = c.edit_text.call_args[0][0] if c.edit_text.called else (c.message.edit_text.call_args[0][0] if c.message.edit_text.called else "")
        self.assertIn("Amount: <b>₦14,500</b>", pay_info_text)
        self.assertNotIn("$10.00", pay_info_text)

    async def test_admin_refund_resilience(self):
        m = AsyncMock()
        await bot.admin_refund(m)
        self.assertIn("Usage: /refund", m.answer.call_args[0][0])

    def test_format_price_resilience(self):
        bot.set_usd_ngn_rate(1450)
        # None inputs
        self.assertEqual(bot.format_price(None, "USD"), "$0.00")
        self.assertEqual(bot.format_price(None, "NGN"), "₦0")
        # Invalid string inputs
        self.assertEqual(bot.format_price("invalid", "USD"), "$0.00")
        self.assertEqual(bot.format_price("not_a_number", "NGN"), "₦0")
        # Valid numbers
        self.assertEqual(bot.format_price(1000, "USD"), "$10.00")
        self.assertEqual(bot.format_price(1000, "NGN"), "₦14,500")

    def test_category_with_underscores_back_navigation(self):
        uid = 998877
        bot.db.execute("INSERT OR REPLACE INTO users(id, currency, lang) VALUES(?, 'USD', 'en')", (uid,))
        pid = bot.db.execute("INSERT INTO products(name, description, price, category, active) VALUES('Runway Gen-3', 'Desc', 2500, 'Video AI', 1)").lastrowid
        p = bot.db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()

        # 1. Underscored category navigation: ctx="c_video_ai_0_1"
        _, kb1 = bot.render_product_card(uid, p, "c_video_ai_0_1")
        back_btns1 = [b.callback_data for row in kb1.inline_keyboard for b in row if "Back" in b.text]
        self.assertEqual(back_btns1, ["cat:video_ai:1:0"])

        # 2. Underscored category with page 2 and filter: ctx="c_ai_tools_1_2"
        _, kb2 = bot.render_product_card(uid, p, "c_ai_tools_1_2")
        back_btns2 = [b.callback_data for row in kb2.inline_keyboard for b in row if "Back" in b.text]
        self.assertEqual(back_btns2, ["cat:ai_tools:2:1"])

        # 3. Underscored search term: ctx="s_gift_card_0_1"
        _, kb3 = bot.render_product_card(uid, p, "s_gift_card_0_1")
        back_btns3 = [b.callback_data for row in kb3.inline_keyboard for b in row if "Back" in b.text]
        self.assertEqual(back_btns3, ["srch:gift_card:1:0"])

        # 4. All products: ctx="all_0_1"
        _, kb4 = bot.render_product_card(uid, p, "all_0_1")
        back_btns4 = [b.callback_data for row in kb4.inline_keyboard for b in row if "Back" in b.text]
        self.assertEqual(back_btns4, ["allprods:1:0"])

    async def test_on_category_and_allprods_resilience(self):
        uid = 998877
        bot.db.execute("INSERT OR REPLACE INTO users(id, currency, lang) VALUES(?, 'USD', 'en')", (uid,))
        c = AsyncMock()
        c.from_user.id = uid
        c.bot = AsyncMock()

        with patch.object(bot, "check_user_fsub", new=AsyncMock(return_value=(True, []))), \
             patch.object(bot, "edit", new=AsyncMock()) as mock_edit:
            # Underscored category valid
            c.data = "cat:video_ai:1:0"
            await bot.on_category(c)
            self.assertTrue(mock_edit.called)

            # Defensive against non-digit page/avail
            mock_edit.reset_mock()
            c.data = "cat:video_ai:foo:bar"
            await bot.on_category(c)
            self.assertTrue(mock_edit.called)

            # Defensive allprods against non-digit
            mock_edit.reset_mock()
            c.data = "allprods:bad:input"
            await bot.on_all_prods(c)
            self.assertTrue(mock_edit.called)

    async def test_admin_addproduct_leading_currency_code(self):
        bot.set_usd_ngn_rate(1450)
        admin_id = 111222333
        bot.db.execute("INSERT OR REPLACE INTO users(id, currency, lang) VALUES(?, 'USD', 'en')", (admin_id,))

        m = AsyncMock()
        m.from_user.id = admin_id
        cmd = AsyncMock()

        # 1. Prefix currency code: NGN 14500
        cmd.args = "NGN 14500 Runway AI 1 Month | Fast generation"
        await bot.admin_addproduct(m, cmd)
        p1 = bot.db.execute("SELECT * FROM products WHERE name='Runway AI 1 Month'").fetchone()
        self.assertIsNotNone(p1)
        self.assertEqual(p1["price"], 1000)
        self.assertEqual(p1["fixed_price"], 1)

        # 2. Prefix currency code: USD 12.50
        m.reset_mock()
        cmd.args = "USD 12.50 Midjourney Pro | Unlimited"
        await bot.admin_addproduct(m, cmd)
        p2 = bot.db.execute("SELECT * FROM products WHERE name='Midjourney Pro'").fetchone()
        self.assertIsNotNone(p2)
        self.assertEqual(p2["price"], 1250)

        # 3. Leading symbol with space: $ 25.00
        m.reset_mock()
        cmd.args = "$ 25.00 Claude Pro Team | 5 Seats"
        await bot.admin_addproduct(m, cmd)
        p3 = bot.db.execute("SELECT * FROM products WHERE name='Claude Pro Team'").fetchone()
        self.assertIsNotNone(p3)
        self.assertEqual(p3["price"], 2500)

    async def test_product_card_and_order_summary_strict_currency(self):
        bot.set_usd_ngn_rate(1450)
        uid = 887766
        bot.db.execute("INSERT OR REPLACE INTO users(id, currency, lang) VALUES(?, 'NGN', 'en')", (uid,))
        pid = bot.db.execute("INSERT INTO products(name, description, price, category, active) VALUES('Strict NGN Item', 'Full test', 1000, 'AI Tools', 1)").lastrowid
        p = bot.db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()

        # Product card text for NGN user
        card_text, _ = bot.render_product_card(uid, p, "shop")
        self.assertIn("₦14,500", card_text)
        self.assertNotIn("$10.00", card_text)
        self.assertNotIn("USD", card_text)

        # Order summary text for NGN user
        summary_text, _ = bot.render_order_summary(uid, p, qty=2, ctx="shop")
        self.assertIn("₦14,500", summary_text)
        self.assertIn("₦29,000", summary_text)
        self.assertNotIn("$10.00", summary_text)
        self.assertNotIn("$20.00", summary_text)
        self.assertNotIn("USDT", summary_text)

    async def test_manual_onchain_check_status_feedback(self):
        uid = 887766
        bot.db.execute("INSERT OR REPLACE INTO users(id, currency, lang) VALUES(?, 'USD', 'en')", (uid,))
        pid = bot.db.execute("INSERT INTO products(name, description, price, category, active) VALUES('Crypto Item', 'Desc', 1000, 'AI Tools', 1)").lastrowid
        oid = bot.db.execute("INSERT INTO orders(user_id, product_id, product_name, price, status, payment_method, txid) VALUES(?,?,?,?,'pending','usdt_bep20','0xabc123')",
                             (uid, pid, "Crypto Item", 1000)).lastrowid

        c = AsyncMock()
        c.from_user.id = uid
        c.bot = AsyncMock()
        c.data = f"check_manual:{oid}"

        # 1. When verification fails with specific error (e.g. wrong wallet)
        with patch("bot.check_and_fulfill_onchain", new=AsyncMock(return_value=(False, "Deposit was sent to wrong recipient wallet"))):
            await bot.on_check_manual_status(c)
            alert_text = c.answer.call_args[0][0]
            self.assertIn("Deposit was sent to wrong recipient wallet", alert_text)

        # 2. When verification fails because tx reverted
        c.reset_mock()
        with patch("bot.check_and_fulfill_onchain", new=AsyncMock(return_value=(False, "Transaction failed / reverted on blockchain."))):
            await bot.on_check_manual_status(c)
            alert_text2 = c.answer.call_args[0][0]
            self.assertIn("Transaction failed / reverted on blockchain.", alert_text2)

    async def test_order_callbacks_idor_unauthorized_rejection(self):
        owner_id = 111111
        attacker_id = 999999
        admin_id = 111222333

        cur = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, quantity, status, payment_method) VALUES(?, 1, 'Secured Item', 1000, 1, 'pending', 'bep20')",
            (owner_id,)
        )
        oid = cur.lastrowid

        # 1. on_check_manual_status
        c = AsyncMock()
        c.from_user.id = attacker_id
        c.data = f"chk_manual:{oid}"
        await bot.on_check_manual_status(c)
        c.answer.assert_called_with("⚠️ Unauthorized access to this order.", show_alert=True)

        # 2. on_cancel_order
        c.reset_mock()
        c.from_user.id = attacker_id
        c.data = f"cancel_order:{oid}"
        await bot.on_cancel_order(c)
        c.answer.assert_called_with("⚠️ Unauthorized access to this order.", show_alert=True)
        # Verify order was not cancelled
        o = bot.db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        self.assertEqual(o["status"], "pending")

        # 3. on_submit_tx
        c.reset_mock()
        c.from_user.id = attacker_id
        c.data = f"submit_tx:{oid}"
        await bot.on_submit_tx(c)
        c.answer.assert_called_with("⚠️ Unauthorized access to this order.", show_alert=True)
        self.assertNotIn(attacker_id, bot.pending_inputs)

        # 5. check_bachs_payment_callback
        c.reset_mock()
        c.from_user.id = attacker_id
        c.data = f"chk_bachs:{oid}:chk_test123"
        await bot.check_bachs_payment_callback(c)
        c.answer.assert_called_with("⚠️ Unauthorized access to this order.", show_alert=True)

        # 6. manual_pay_info
        c.reset_mock()
        c.from_user.id = attacker_id
        c.data = f"manual_pay:{oid}"
        await bot.manual_pay_info(c)
        c.answer.assert_called_with("⚠️ Unauthorized access to this order.", show_alert=True)

        # 7. text input txid with attacker ID
        bot.pending_inputs[attacker_id] = {"action": "txid", "oid": oid}
        m = AsyncMock()
        m.from_user.id = attacker_id
        m.text = "0xhash123"
        await bot.handle_user_text_input(m)
        m.answer.assert_called_with("⚠️ Unauthorized access to this order.")

        # 8. Admin bypasses and is allowed
        c.reset_mock()
        c.from_user.id = admin_id
        c.data = f"cancel_order:{oid}"
        c.message.edit_text = AsyncMock()
        await bot.on_cancel_order(c)
        c.answer.assert_any_call("❌ Order cancelled.", show_alert=True)
        o_admin = bot.db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        self.assertEqual(o_admin["status"], "cancelled")

    async def test_order_callbacks_malformed_data_handling(self):
        c = AsyncMock()
        c.from_user.id = 111111

        for bad_cb, handler in [
            ("chk_bachs:abc", bot.check_bachs_payment_callback),
            ("chk_bachs:1", bot.check_bachs_payment_callback),
            ("cancel_order:abc", bot.on_cancel_order),
            ("submit_tx:abc", bot.on_submit_tx),
            ("chk_manual:abc", bot.on_check_manual_status),
            ("manual_pay:abc", bot.manual_pay_info),
        ]:
            c.reset_mock()
            c.data = bad_cb
            await handler(c)
            self.assertTrue(c.answer.called)
            alert_text = c.answer.call_args[0][0]
            self.assertIn("Invalid", alert_text)

    async def test_admin_commands_resilience_without_command_object(self):
        m = AsyncMock()

        # admin_setemoji with command=None
        await bot.admin_setemoji(m, command=None)
        self.assertTrue(m.answer.called)
        self.assertIn("Usage", m.answer.call_args[0][0])

        # admin_del_emoji with command=None
        m.reset_mock()
        await bot.admin_del_emoji(m, command=None)
        self.assertTrue(m.answer.called)
        self.assertIn("Usage: /delemoji", m.answer.call_args[0][0])

        # admin_supplier_link with command=None
        m.reset_mock()
        await bot.admin_supplier_link(m, command=None)
        self.assertTrue(m.answer.called)
        self.assertIn("Usage: /s_link", m.answer.call_args[0][0])

        # admin_supplier_unlink with command=None
        m.reset_mock()
        await bot.admin_supplier_unlink(m, command=None)
        self.assertTrue(m.answer.called)
        self.assertIn("Usage: /s_unlink", m.answer.call_args[0][0])

    async def test_bep20_usdt_multiple_transfers_accumulated(self):
        recipient = "0x55d398326f99059fF775485246999027B3197955".lower()
        padded_recipient = "0x" + "0" * 24 + recipient[2:]
        transfer_topic = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

        # 5 USDT in hex (18 decimals): 5 * 10^18
        val_hex_5 = hex(5 * 10**18)

        mock_receipt = {
            "status": "0x1",
            "logs": [
                {
                    "address": onchain.USDT_BEP20_CONTRACT,
                    "topics": [transfer_topic, "0x" + "0" * 64, padded_recipient],
                    "data": val_hex_5,
                },
                {
                    "address": onchain.USDT_BEP20_CONTRACT,
                    "topics": [transfer_topic, "0x" + "0" * 64, padded_recipient],
                    "data": val_hex_5,
                }
            ]
        }

        mock_resp = AsyncMock()
        mock_resp.status = 200
        mock_resp.json = AsyncMock(return_value={"result": mock_receipt})

        session = AsyncMock()
        session.closed = False
        session.post = MagicMock(return_value=AsyncMock(__aenter__=AsyncMock(return_value=mock_resp), __aexit__=AsyncMock()))

        dummy_hash = "0x" + "b" * 64
        valid, msg, amt = await onchain.verify_bep20_usdt(dummy_hash, recipient, 10.0, session=session)
        self.assertTrue(valid)
        self.assertAlmostEqual(amt, 10.0)
        self.assertIn("successfully", msg)

    async def test_verify_trc20_usdt_events_404_fallback_to_direct_tx(self):
        recipient = "TUaDYfZ2fBRXSRDm9d6kN9j2J7bi7ZsBLW"
        recipient_hex = onchain.tron_base58_to_hex_variants(recipient)[1]  # 0x...
        padded_to = "0x" + "0" * 24 + recipient_hex[2:]

        # Mock events endpoint returning 404
        events_resp = AsyncMock()
        events_resp.status = 404

        # Mock direct node tx info returning success with transfer log
        tx_info_resp = AsyncMock()
        tx_info_resp.status = 200
        transfer_topic = "ddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
        # 20 USDT in hex (6 decimals): 20 * 1,000,000 = 20,000,000 = 0x1312d00
        tx_info_resp.json = AsyncMock(return_value={
            "receipt": {"result": "SUCCESS"},
            "log": [
                {
                    "address": onchain.USDT_TRC20_CONTRACT.lower(),
                    "topics": [transfer_topic, "0" * 64, padded_to],
                    "data": hex(20 * 1_000_000)
                }
            ]
        })

        session = AsyncMock()
        session.closed = False
        session.get = MagicMock(return_value=AsyncMock(__aenter__=AsyncMock(return_value=events_resp), __aexit__=AsyncMock()))
        session.post = MagicMock(return_value=AsyncMock(__aenter__=AsyncMock(return_value=tx_info_resp), __aexit__=AsyncMock()))

        dummy_hash = "d" * 64
        valid, msg, amt = await onchain.verify_trc20_usdt(dummy_hash, recipient, 20.0, session=session)
        self.assertTrue(valid)
        self.assertEqual(amt, 20.0)
        self.assertIn("successfully", msg)


class TestBugFixesAndEdgeCases(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        bot.db = sqlite3.connect(":memory:", isolation_level=None)
        bot.db.row_factory = sqlite3.Row
        bot.db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS users(
          id INTEGER PRIMARY KEY,
          lang TEXT DEFAULT 'en',
          currency TEXT DEFAULT 'USD',
          created TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS products(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          name TEXT NOT NULL,
          description TEXT DEFAULT '',
          price INTEGER NOT NULL,
          active INTEGER DEFAULT 1,
          supplier_product_id TEXT DEFAULT NULL,
          supplier_price INTEGER DEFAULT NULL,
          auto_fulfill INTEGER DEFAULT 0,
          margin INTEGER DEFAULT NULL,
          fixed_price INTEGER DEFAULT 0,
          category TEXT DEFAULT 'AI Tools',
          supplier TEXT DEFAULT 'default',
          supplier_stock INTEGER DEFAULT NULL,
          delivery_type TEXT DEFAULT 'auto');
        CREATE TABLE IF NOT EXISTS stock(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          product_id INTEGER NOT NULL,
          payload TEXT NOT NULL,
          sold INTEGER DEFAULT 0);
        CREATE INDEX IF NOT EXISTS idx_stock ON stock(product_id, sold);
        CREATE TABLE IF NOT EXISTS orders(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          user_id INTEGER,
          product_id INTEGER,
          product_name TEXT,
          price INTEGER,
          quantity INTEGER DEFAULT 1,
          payload TEXT,
          refunded INTEGER DEFAULT 0,
          supplier_order_id TEXT DEFAULT NULL,
          supplier TEXT DEFAULT 'default',
          payment_method TEXT DEFAULT NULL,
          txid TEXT DEFAULT NULL,
          expected_amount TEXT DEFAULT NULL,
          invoice_id TEXT DEFAULT NULL,
          status TEXT DEFAULT 'completed',
          created TEXT DEFAULT CURRENT_TIMESTAMP);
        CREATE TABLE IF NOT EXISTS settings(
          key TEXT PRIMARY KEY,
          value TEXT);
        CREATE TABLE IF NOT EXISTS custom_emojis(
          key TEXT PRIMARY KEY,
          emoji_id TEXT NOT NULL,
          created TEXT DEFAULT CURRENT_TIMESTAMP);
        """)

    async def test_fulfill_order_edge_cases(self):
        bot_mock = AsyncMock()
        # 1. Non-existent order
        res, err = await bot.fulfill_order(bot_mock, 999999)
        self.assertIsNone(res)
        self.assertEqual(err, "out_of_stock")

        # 2. Already completed order with payload
        pid = bot.db.execute("INSERT INTO products(name, description, price, active) VALUES('Prod', 'Desc', 500, 1)").lastrowid
        oid_comp = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, status, payload) VALUES(1, ?, 'Prod', 500, 'completed', 'SAVED_KEY_123')",
            (pid,)
        ).lastrowid
        res, err = await bot.fulfill_order(bot_mock, oid_comp)
        self.assertEqual(res, "SAVED_KEY_123")
        self.assertIsNone(err)

        # 3. Cancelled order
        oid_canc = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, status) VALUES(1, ?, 'Prod', 500, 'cancelled')",
            (pid,)
        ).lastrowid
        res, err = await bot.fulfill_order(bot_mock, oid_canc)
        self.assertIsNone(res)
        self.assertEqual(err, "order_cancelled")

        # 4. Refunded order
        oid_ref = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, status, refunded) VALUES(1, ?, 'Prod', 500, 'pending', 1)",
            (pid,)
        ).lastrowid
        res, err = await bot.fulfill_order(bot_mock, oid_ref)
        self.assertIsNone(res)
        self.assertEqual(err, "order_cancelled")

    async def test_callback_validation_malformed_inputs(self):
        c = AsyncMock()
        c.from_user.id = 12345
        c.message = AsyncMock()

        # cat: with missing key
        c.data = "cat:"
        with patch("bot.check_user_fsub", new=AsyncMock(return_value=(True, []))):
            await bot.on_category(c)
            c.answer.assert_called_with("⚠️ Invalid category callback data.", show_alert=True)

        # p: with non-digit
        c.reset_mock()
        c.data = "p:invalid"
        await bot.on_product(c)
        c.answer.assert_called_with("⚠️ Invalid product callback data.", show_alert=True)

        # summary: with invalid parts
        c.reset_mock()
        c.data = "summary:abc:123"
        await bot.on_summary_back(c)
        c.answer.assert_called_with("⚠️ Invalid callback data.", show_alert=True)

        # pay_dir: with invalid parts
        c.reset_mock()
        c.data = "pay_dir:1:bad"
        await bot.on_pay_directly(c)
        c.answer.assert_called_with("⚠️ Invalid callback data.", show_alert=True)

        # pay_opt: with invalid parts
        c.reset_mock()
        c.data = "pay_opt:usdt:bad:bad:shop"
        await bot.on_pay_option_selected(c)
        c.answer.assert_called_with("⚠️ Invalid callback data.", show_alert=True)

        # buyqty: with invalid parts
        c.reset_mock()
        c.data = "buyqty:abc:def:shop"
        await bot.on_buy_qty(c)
        c.answer.assert_called_with("⚠️ Invalid callback data.", show_alert=True)

        # buy: with non-digit
        c.reset_mock()
        c.data = "buy:invalid"
        await bot.buy(c)
        c.answer.assert_called_with("⚠️ Invalid callback data.", show_alert=True)

        # cqty: with non-digit
        c.reset_mock()
        c.data = "cqty:not_a_num"
        await bot.on_custom_qty(c)
        c.answer.assert_called_with("⚠️ Invalid callback data.", show_alert=True)

        # setlang: with no code
        c.reset_mock()
        c.data = "setlang"
        await bot.set_lang(c)
        c.answer.assert_called_with("⚠️ Invalid language callback data.", show_alert=True)

        # setcurrency: with no code
        c.reset_mock()
        c.data = "setcurrency"
        await bot.set_currency(c)
        c.answer.assert_called_with("⚠️ Invalid currency callback data.", show_alert=True)

    async def test_html_escaping_in_delivery_and_notifications(self):
        admin_id = 111222333
        m = AsyncMock()
        m.from_user.id = admin_id
        m.bot = AsyncMock()

        # Add order
        pid = bot.db.execute("INSERT INTO products(name, description, price, active) VALUES('Escape Test', 'Desc', 500, 1)").lastrowid
        oid = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, status) VALUES(999, ?, 'Escape Test', 500, 'pending')",
            (pid,)
        ).lastrowid

        # 1. admin_deliver with send_message error containing HTML tag characters <TelegramBadRequest>
        m.bot.send_message = AsyncMock(side_effect=Exception("<TelegramBadRequest: user blocked>"))
        cmd = AsyncMock()
        cmd.args = f"{oid} DELIVERED_CONTENT_TEST"
        await bot.admin_deliver(m, cmd)
        delivered_ans = m.answer.call_args[0][0]
        self.assertIn("&lt;TelegramBadRequest: user blocked&gt;", delivered_ans)
        self.assertNotIn("<TelegramBadRequest: user blocked>", delivered_ans)

        # 2. admin_approve_order with user send_message exception containing <BotBlocked>
        oid_appr = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, status) VALUES(999, ?, 'Escape Test 2', 500, 'pending')",
            (pid,)
        ).lastrowid
        with patch("bot.fulfill_order", new=AsyncMock(return_value=("SECRET_KEY_999", None))):
            m.reset_mock()
            m.bot.send_message = AsyncMock(side_effect=Exception("<BotBlocked: user deactivated>"))
            cmd.args = str(oid_appr)
            await bot.admin_approve_order(m, cmd)
            appr_ans = m.answer.call_args[0][0]
            self.assertIn("&lt;BotBlocked: user deactivated&gt;", appr_ans)
            self.assertNotIn("<BotBlocked: user deactivated>", appr_ans)

    async def test_show_alert_truncation_limits(self):
        c = AsyncMock()
        c.from_user.id = 12345
        c.bot = AsyncMock()

        # Onchain manual status long result
        oid = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, status, payment_method, txid) VALUES(12345, 1, 'P', 100, 'pending', 'usdt_bep20', '0x123')",
        ).lastrowid
        c.data = f"chk_manual:{oid}"
        long_result = "X" * 350
        with patch("bot.check_and_fulfill_onchain", new=AsyncMock(return_value=(False, long_result))):
            await bot.on_check_manual_status(c)
            alert_text = c.answer.call_args[0][0]
            self.assertLessEqual(len(alert_text), 200)
            self.assertTrue(alert_text.startswith("⏳ "))

    async def test_admin_supplier_info_format(self):
        m = AsyncMock()
        m.from_user.id = 111222333
        mock_info = {
            "ok": True,
            "ownerUserId": 1569053301,
            "store": "Gemini Pro Store",
            "apiVersion": "v1",
            "ordersEnabled": True,
            "note": "Orders use your store balance and return delivered digital goods."
        }
        mock_bal = {"balance": 0.0, "currency": "USD"}

        with patch.object(bot.reseller, "get_balance", new=AsyncMock(return_value=mock_bal)), \
             patch.object(bot.reseller, "get_info", new=AsyncMock(return_value=mock_info)):
            await bot.admin_supplier_info(m)
            ans = m.answer.call_args[0][0]
            self.assertIn("🌐 <b>Supplier API Status</b>", ans)
            self.assertIn(f"Base URL: {bot.reseller.base_url}", ans)
            self.assertIn("API Key: Set (✓)", ans)
            self.assertIn("Supplier Balance: $0.00 USD", ans)
            self.assertIn("<b>Account Info:</b>", ans)
            self.assertIn('<pre><code class="language-json">', ans)
            self.assertIn('&quot;store&quot;: &quot;Gemini Pro Store&quot;', ans)

    async def test_callback_quantity_bounds_validation(self):
        c = AsyncMock()
        c.from_user.id = 12345
        c.message = AsyncMock()

        # 1. buyqty with 0
        c.data = "buyqty:1:0:shop"
        await bot.on_buy_qty(c)
        c.answer.assert_called_with("⚠️ Invalid quantity.", show_alert=True)

        # 2. buyqty with > 1000
        c.reset_mock()
        c.data = "buyqty:1:1001:shop"
        await bot.on_buy_qty(c)
        c.answer.assert_called_with("⚠️ Invalid quantity.", show_alert=True)

        # 3. summary with 0
        c.reset_mock()
        c.data = "summary:1:0:shop"
        await bot.on_summary_back(c)
        c.answer.assert_called_with("⚠️ Invalid quantity.", show_alert=True)

        # 4. pay_dir with 0
        c.reset_mock()
        c.data = "pay_dir:1:0:shop"
        await bot.on_pay_directly(c)
        c.answer.assert_called_with("⚠️ Invalid quantity.", show_alert=True)

        # 5. pay_opt with 0
        c.reset_mock()
        c.data = "pay_opt:bep20:1:0:shop"
        await bot.on_pay_option_selected(c)
        c.answer.assert_called_with("⚠️ Invalid quantity.", show_alert=True)

    async def test_admin_approve_and_reject_with_bot_username(self):
        admin_id = 111222333
        m = AsyncMock()
        m.from_user.id = admin_id
        m.bot = AsyncMock()

        pid = bot.db.execute("INSERT INTO products(name, description, price, active) VALUES('Appr Test', 'Desc', 500, 1)").lastrowid
        oid = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, status) VALUES(999, ?, 'Appr Test', 500, 'pending')",
            (pid,)
        ).lastrowid

        # 1. /approve_<oid>@CreditLogBot
        m.text = f"/approve_{oid}@CreditLogBot"
        with patch("bot.fulfill_order", new=AsyncMock(return_value=("KEY_APPR", None))):
            await bot.admin_approve_order(m)
            ans = m.answer.call_args[0][0]
            self.assertIn(f"Order #{oid} approved", ans)

        # 2. /reject_<oid>@CreditLogBot
        oid_rej = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, status) VALUES(999, ?, 'Appr Test', 500, 'pending')",
            (pid,)
        ).lastrowid
        m.reset_mock()
        m.text = f"/reject_{oid_rej}@CreditLogBot"
        await bot.admin_reject_order(m)
        ans = m.answer.call_args[0][0]
        self.assertIn(f"Order #{oid_rej} marked as rejected", ans)

    async def test_txid_length_limit(self):
        m = AsyncMock()
        m.from_user.id = 55555
        m.text = "A" * 150
        bot.pending_inputs[55555] = {"action": "txid", "oid": 1}
        await bot.handle_user_text_input(m)
        ans = m.answer.call_args[0][0]
        self.assertIn("cannot exceed 128 characters", ans)

    async def test_onchain_hex_validation(self):
        from onchain import verify_bep20_usdt, verify_trc20_usdt
        # BEP20 with non-hex char 'g'
        valid, msg, _ = await verify_bep20_usdt("0x" + "g" * 64, "0x1111111111111111111111111111111111111111", 10.0)
        self.assertFalse(valid)
        self.assertIn("Invalid BEP-20 transaction hash format", msg)

        # TRC20 with non-hex char 'z'
        valid, msg, _ = await verify_trc20_usdt("z" * 64, "T111111111111111111111111111111111", 10.0)
        self.assertFalse(valid)
        self.assertIn("Invalid TRC-20 transaction hash format", msg)

    async def test_cancel_order_status_guards(self):
        pid = bot.db.execute("INSERT INTO products(name, description, price, active) VALUES('Cancel Test Prod', 'Desc', 500, 1)").lastrowid
        
        # 1. Non-pending order (completed)
        oid_comp = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, status) VALUES(777, ?, 'Cancel Test Prod', 500, 'completed')",
            (pid,)
        ).lastrowid
        c = AsyncMock()
        c.from_user.id = 777
        c.data = f"cancel_order:{oid_comp}"
        await bot.on_cancel_order(c)
        c.answer.assert_called_with("⚠️ This order cannot be cancelled (status: completed).", show_alert=True)

        # 2. Non-pending order (paid)
        oid_paid = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, status) VALUES(777, ?, 'Cancel Test Prod', 500, 'paid')",
            (pid,)
        ).lastrowid
        c.reset_mock()
        c.data = f"cancel_order:{oid_paid}"
        await bot.on_cancel_order(c)
        c.answer.assert_called_with("⚠️ This order cannot be cancelled (status: paid).", show_alert=True)

        # 3. Pending order successfully cancelled
        oid_pend = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, status) VALUES(777, ?, 'Cancel Test Prod', 500, 'pending')",
            (pid,)
        ).lastrowid
        c3 = AsyncMock()
        c3.from_user.id = 777
        c3.data = f"cancel_order:{oid_pend}"
        c3.message.edit_text = AsyncMock()
        await bot.on_cancel_order(c3)
        c3.answer.assert_any_call("❌ Order cancelled.", show_alert=True)
        o_res = bot.db.execute("SELECT status FROM orders WHERE id=?", (oid_pend,)).fetchone()
        self.assertEqual(o_res["status"], "cancelled")

    async def test_recent_purchases_failed_status_display(self):
        pid = bot.db.execute("INSERT INTO products(name, description, price, active) VALUES('Failed Test Prod', 'Desc', 500, 1)").lastrowid
        oid_failed = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, status) VALUES(8888, ?, 'Failed Test Prod', 500, 'failed')",
            (pid,)
        ).lastrowid
        
        m = AsyncMock()
        m.from_user.id = 8888
        m.bot = AsyncMock()
        with patch("bot.check_user_fsub", new=AsyncMock(return_value=(True, []))):
            await bot.recent_purchases(m)
            ans = m.answer.call_args[0][0]
            self.assertIn("🔴", ans)
            self.assertIn("Delivery issue — Please contact support", ans)

    async def test_generate_catalog_csv_fallback_when_openpyxl_missing(self):
        import generate_catalog_excel
        with patch("generate_catalog_excel.HAS_OPENPYXL", False), \
             patch("generate_catalog_excel.get_db_path", return_value=":memory:"):
            # Provide empty or mocked supplier
            with patch("generate_catalog_excel.SupplierRegistry.from_env") as mock_reg:
                mock_client = AsyncMock()
                mock_client.api_key = "test_key"
                mock_client.get_products = AsyncMock(return_value=[])
                mock_reg.return_value.get.return_value = mock_client
                mock_reg.return_value.close_all = AsyncMock()
                
                out_path = await generate_catalog_excel.build_catalog_excel(":memory:")
                self.assertTrue(out_path.endswith(".csv"))
                self.assertTrue(os.path.exists(out_path))
                # Clean up generated test csv
                try:
                    os.remove(out_path)
                except Exception:
                    pass

    async def test_on_submit_tx_status_guards(self):
        pid = bot.db.execute("INSERT INTO products(name, description, price, active) VALUES('SubmitTx Prod', 'Desc', 500, 1)").lastrowid
        
        # 1. Order is completed
        oid_comp = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, status) VALUES(333, ?, 'SubmitTx Prod', 500, 'completed')",
            (pid,)
        ).lastrowid
        c = AsyncMock()
        c.from_user.id = 333
        c.data = f"submit_tx:{oid_comp}"
        await bot.on_submit_tx(c)
        c.answer.assert_called_with("✅ This order is already completed.", show_alert=True)

        # 2. Order is cancelled
        oid_canc = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, status) VALUES(333, ?, 'SubmitTx Prod', 500, 'cancelled')",
            (pid,)
        ).lastrowid
        c.reset_mock()
        c.data = f"submit_tx:{oid_canc}"
        await bot.on_submit_tx(c)
        c.answer.assert_called_with("⚠️ This order cannot accept payments (status: cancelled).", show_alert=True)

    async def test_admin_approve_and_fulfill_guards_completed_orders(self):
        pid = bot.db.execute("INSERT INTO products(name, description, price, active, auto_fulfill, supplier_product_id) VALUES('Double Appr Prod', 'Desc', 500, 1, 1, 'SUPP_99')",).lastrowid
        oid = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, status, payload) VALUES(444, ?, 'Double Appr Prod', 500, 'completed', '')",
            (pid,)
        ).lastrowid

        # Admin approve should not re-fulfill an already completed order even if payload is empty
        m = AsyncMock()
        m.from_user.id = next(iter(bot.ADMIN_IDS)) if bot.ADMIN_IDS else 999999
        m.text = f"/approve_{oid}"
        with patch("bot.fulfill_order", new=AsyncMock()) as mock_fulfill:
            await bot.admin_approve_order(m)
            m.answer.assert_called_with(f"Order #{oid} is already completed.")
            mock_fulfill.assert_not_called()

        # Direct fulfill_order call on completed order returns immediately
        with patch.object(bot.reseller, "create_order", new=AsyncMock()) as mock_create:
            payload, err = await bot.fulfill_order(AsyncMock(), oid)
            self.assertEqual(payload, "COMPLETED")
            self.assertIsNone(err)
            mock_create.assert_not_called()

    async def test_terminal_order_status_guards_across_payment_handlers(self):
        pid = bot.db.execute("INSERT INTO products(name, description, price, active) VALUES('Terminal Prod', 'Desc', 500, 1)").lastrowid
        
        # Test that rejected order is blocked across callbacks
        oid_rej = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, status) VALUES(555, ?, 'Terminal Prod', 500, 'rejected')",
            (pid,)
        ).lastrowid

        c = AsyncMock()
        c.from_user.id = 555

        # Manual status check on rejected order
        c.data = f"chk_manual:{oid_rej}"
        await bot.on_check_manual_status(c)
        c.answer.assert_called_with("⚠️ This order was cancelled or refunded. Please contact support.", show_alert=True)

        # Manual status check on cancelled order
        oid_canc = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, status) VALUES(555, ?, 'Terminal Prod', 500, 'cancelled')",
            (pid,)
        ).lastrowid
        c.reset_mock()
        c.data = f"chk_manual:{oid_canc}"
        await bot.on_check_manual_status(c)
        c.answer.assert_called_with("⚠️ This order was cancelled or refunded. Please contact support.", show_alert=True)


class TestDirectBankTransfer(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Reset settings
        bot.db.execute("DELETE FROM settings WHERE key LIKE 'bank_%'")

    def tearDown(self):
        bot.db.execute("DELETE FROM settings WHERE key LIKE 'bank_%'")

    def test_bank_configuration_helpers(self):
        # Unconfigured by default (empty account number)
        self.assertFalse(bot.is_bank_configured())
        details = bot.get_bank_details()
        self.assertEqual(details["account_number"], "")
        self.assertEqual(details["bank_name"], "OPay")
        self.assertEqual(details["account_name"], "CreditLog Store")

        # Configure valid 10-digit account
        bot.set_setting("bank_name", "OPay")
        bot.set_setting("bank_account_number", "8123456789")
        bot.set_setting("bank_account_name", "Adebayo Olawale")
        self.assertTrue(bot.is_bank_configured())
        details = bot.get_bank_details()
        self.assertEqual(details["bank_name"], "OPay")
        self.assertEqual(details["account_number"], "8123456789")
        self.assertEqual(details["account_name"], "Adebayo Olawale")

        # Fallback when bank_accounts setting is empty list "[]"
        bot.set_setting("bank_accounts", "[]")
        self.assertTrue(bot.is_bank_configured())
        self.assertEqual(len(bot.get_bank_accounts()), 1)
        self.assertEqual(bot.get_bank_accounts()[0]["account_number"], "8123456789")

    async def test_admin_setbank_help_and_view(self):
        m = AsyncMock()
        admin_id = next(iter(bot.ADMIN_IDS)) if bot.ADMIN_IDS else 999999
        m.from_user.id = admin_id

        # No args -> returns status & usage instructions
        cmd = MagicMock()
        cmd.args = ""
        await bot.admin_setbank(m, cmd)
        self.assertIn("Direct Bank Transfer Status", m.answer.call_args[0][0])
        self.assertIn("/setbank &lt;Bank Name&gt; | &lt;Account Number&gt; | &lt;Account Name&gt;", m.answer.call_args[0][0])

        # /bank alias
        m.reset_mock()
        await bot.admin_view_bank(m, cmd)
        self.assertIn("Direct Bank Transfer Status", m.answer.call_args[0][0])

    async def test_admin_setbank_validation(self):
        m = AsyncMock()
        admin_id = next(iter(bot.ADMIN_IDS)) if bot.ADMIN_IDS else 999999
        m.from_user.id = admin_id

        # Less than 3 parts
        cmd = MagicMock()
        cmd.args = "OPay | 8123456789"
        await bot.admin_setbank(m, cmd)
        self.assertIn("Please provide all 3 parts", m.answer.call_args[0][0])

        # Account number too short (< 8 digits)
        m.reset_mock()
        cmd.args = "OPay | 12345 | Adebayo Olawale"
        await bot.admin_setbank(m, cmd)
        self.assertIn("Account number must contain at least 8 digits", m.answer.call_args[0][0])

    async def test_admin_setbank_success(self):
        m = AsyncMock()
        admin_id = next(iter(bot.ADMIN_IDS)) if bot.ADMIN_IDS else 999999
        m.from_user.id = admin_id

        cmd = MagicMock()
        cmd.args = "PalmPay | 9012345678 | CreditLog Store Nig"
        await bot.admin_setbank(m, cmd)
        self.assertIn("Direct Bank Transfer Configured Successfully", m.answer.call_args[0][0])
        self.assertTrue(bot.is_bank_configured())
        details = bot.get_bank_details()
        self.assertEqual(details["bank_name"], "PalmPay")
        self.assertEqual(details["account_number"], "9012345678")
        self.assertEqual(details["account_name"], "CreditLog Store Nig")

    def test_render_payment_methods_includes_bank_when_configured(self):
        pid = bot.db.execute("INSERT INTO products(name, description, price, active) VALUES('Bank Prod', 'Desc', 1000, 1)").lastrowid
        p = bot.db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()

        # When unconfigured
        bot.set_setting("bank_name", "")
        bot.set_setting("bank_account_number", "")
        bot.set_setting("bank_account_name", "")
        _, kb_unconf = bot.render_fiat_payment_methods(123, p, 1, "shop")
        buttons_unconf = [b.callback_data for row in kb_unconf.inline_keyboard for b in row if b.callback_data]
        self.assertFalse(any(b.startswith("pay_opt:bank:") for b in buttons_unconf))

        # When configured
        bot.set_setting("bank_name", "Kuda")
        bot.set_setting("bank_account_number", "2012345678")
        bot.set_setting("bank_account_name", "CreditLog Kuda")
        _, kb_conf = bot.render_fiat_payment_methods(123, p, 1, "shop")
        buttons_conf = [b.callback_data for row in kb_conf.inline_keyboard for b in row if b.callback_data]
        self.assertTrue(any(b.startswith("pay_opt:bank:") for b in buttons_conf))

        # Also verify main payment method menu has pay_fiat routing button
        _, kb_main = bot.render_payment_methods(123, p, 1, "shop")
        main_cbs = [b.callback_data for row in kb_main.inline_keyboard for b in row if b.callback_data]
        self.assertTrue(any(b.startswith("pay_fiat:") for b in main_cbs))

    async def test_on_pay_option_selected_bank_order_creation(self):
        bot.set_setting("bank_name", "OPay")
        bot.set_setting("bank_account_number", "8123456789")
        bot.set_setting("bank_account_name", "CreditLog OPay")

        pid = bot.db.execute("INSERT INTO products(name, description, price, active) VALUES('Bank Flow Prod', 'Desc', 500, 1)").lastrowid
        c = AsyncMock()
        c.from_user.id = 777888
        c.from_user.username = "bankbuyer"
        c.data = f"pay_opt:bank:{pid}:1:shop"

        with patch("bot.edit", new=AsyncMock()) as mock_edit:
            await bot.on_pay_option_selected(c)
            mock_edit.assert_called_once()
            text_arg = mock_edit.call_args[0][1]
            self.assertIn("Direct Bank Transfer (Naira)", text_arg)
            self.assertIn("8123456789", text_arg)
            self.assertIn("CreditLog OPay", text_arg)

        # Verify order in DB
        o = bot.db.execute("SELECT * FROM orders WHERE user_id=777888 AND product_id=? ORDER BY id DESC", (pid,)).fetchone()
        self.assertIsNotNone(o)
        self.assertEqual(o["payment_method"], "bank")
        self.assertEqual(o["status"], "pending")
        self.assertEqual(o["invoice_id"], f"BANK-{o['id']}")
        self.assertTrue(o["expected_amount"].endswith("NGN"))

    async def test_bank_transfer_submission_and_admin_notification(self):
        bot.set_setting("bank_name", "OPay")
        bot.set_setting("bank_account_number", "8123456789")
        bot.set_setting("bank_account_name", "CreditLog OPay")

        pid = bot.db.execute("INSERT INTO products(name, description, price, active) VALUES('Bank Sub Prod', 'Desc', 500, 1)").lastrowid
        oid = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, payment_method, status, expected_amount) VALUES(888999, ?, 'Bank Sub Prod', 500, 'bank', 'pending', '₦7,250 NGN')",
            (pid,)
        ).lastrowid

        # 1. Tap Submit Transfer Reference
        c = AsyncMock()
        c.from_user.id = 888999
        c.data = f"submit_tx:{oid}"
        await bot.on_submit_tx(c)
        self.assertEqual(bot.pending_inputs.get(888999), {"action": "txid", "oid": oid})
        c.message.answer.assert_called_once()
        self.assertIn("Submit Bank Transfer Reference", c.message.answer.call_args[0][0])

        # 2. Check manual status without submitting reference gives tailored hint
        c.reset_mock()
        c.data = f"chk_manual:{oid}"
        await bot.on_check_manual_status(c)
        c.answer.assert_called_with("⚠️ Please tap 'Submit Transfer Reference / Name' first so we can verify your payment.", show_alert=True)

        # 3. User sends sender name & reference in chat
        m = AsyncMock()
        m.from_user.id = 888999
        m.from_user.username = "bankbuyer"
        m.text = "Tunde Bakare / OPay Session 123456789"
        m.bot = AsyncMock()

        with patch("bot.notify_admins", new=AsyncMock()) as mock_notify:
            await bot.handle_user_text_input(m)
            m.answer.assert_called_once()
            self.assertIn("Transfer Reference Received", m.answer.call_args[0][0])
            mock_notify.assert_called_once()

        # Verify DB updated
        o_updated = bot.db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        self.assertEqual(o_updated["txid"], "Tunde Bakare / OPay Session 123456789")

    async def test_admin_setbank_disable_and_clear(self):
        m = AsyncMock()
        admin_id = next(iter(bot.ADMIN_IDS)) if bot.ADMIN_IDS else 999999
        m.from_user.id = admin_id
        cmd = MagicMock()

        # Set up an account
        cmd.args = "OPay | 8123456789 | Adebayo Olawale"
        await bot.admin_setbank(m, cmd)
        self.assertTrue(bot.is_bank_configured())

        # 1. /setbank off disables bank transfer
        m.reset_mock()
        cmd.args = "off"
        await bot.admin_setbank(m, cmd)
        self.assertIn("Direct Bank Transfer Disabled", m.answer.call_args[0][0])
        self.assertFalse(bot.is_bank_configured())

        # Re-enable
        cmd.args = "Kuda | 2012345678 | Adebayo Olawale"
        await bot.admin_setbank(m, cmd)
        self.assertTrue(bot.is_bank_configured())

        # 2. /delbank all disables bank transfer
        m.reset_mock()
        cmd.args = "all"
        await bot.admin_delbank(m, cmd)
        self.assertIn("All Direct Bank Transfer Accounts Removed", m.answer.call_args[0][0])
        self.assertFalse(bot.is_bank_configured())

    async def test_admin_multi_bank_management(self):
        m = AsyncMock()
        admin_id = next(iter(bot.ADMIN_IDS)) if bot.ADMIN_IDS else 999999
        m.from_user.id = admin_id
        cmd = MagicMock()

        # 1. Set primary account
        cmd.args = "OPay | 8123456789 | Adebayo Olawale"
        await bot.admin_setbank(m, cmd)
        self.assertEqual(len(bot.get_bank_accounts()), 1)

        # 2. Add second account via /addbank
        m.reset_mock()
        cmd.args = "PalmPay | 9012345678 | Adebayo PalmPay"
        await bot.admin_addbank(m, cmd)
        self.assertIn("Bank Account #2 Added Successfully", m.answer.call_args[0][0])
        self.assertEqual(len(bot.get_bank_accounts()), 2)

        # 3. Add third account via /addbank
        m.reset_mock()
        cmd.args = "Kuda Bank | 2012345678 | Adebayo Kuda"
        await bot.admin_addbank(m, cmd)
        self.assertIn("Bank Account #3 Added Successfully", m.answer.call_args[0][0])
        accounts = bot.get_bank_accounts()
        self.assertEqual(len(accounts), 3)

        # 4. View all accounts via /bank
        m.reset_mock()
        cmd.args = ""
        await bot.admin_view_bank(m, cmd)
        view_text = m.answer.call_args[0][0]
        self.assertIn("Active (3 Accounts)", view_text)
        self.assertIn("OPay", view_text)
        self.assertIn("PalmPay", view_text)
        self.assertIn("Kuda Bank", view_text)

        # 5. Remove account #2 via /delbank 2
        m.reset_mock()
        cmd.args = "2"
        await bot.admin_delbank(m, cmd)
        self.assertIn("Removed Bank Account #2", m.answer.call_args[0][0])
        accounts = bot.get_bank_accounts()
        self.assertEqual(len(accounts), 2)
        self.assertEqual(accounts[0]["bank_name"], "OPay")
        self.assertEqual(accounts[1]["bank_name"], "Kuda Bank")

        # 6. Update account #2 via /setbank 2 | ...
        m.reset_mock()
        cmd.args = "2 | Moniepoint | 6012345678 | Adebayo Moniepoint"
        await bot.admin_setbank(m, cmd)
        self.assertIn("Direct Bank Transfer Configured Successfully", m.answer.call_args[0][0])
        accounts = bot.get_bank_accounts()
        self.assertEqual(accounts[1]["bank_name"], "Moniepoint")
        self.assertEqual(accounts[1]["account_number"], "6012345678")

    async def test_multi_bank_checkout_instructions(self):
        # Configure 2 bank accounts
        bot.save_bank_accounts([
            {"bank_name": "OPay", "account_number": "8123456789", "account_name": "CreditLog OPay"},
            {"bank_name": "PalmPay", "account_number": "9012345678", "account_name": "CreditLog PalmPay"},
        ])

        pid = bot.db.execute("INSERT INTO products(name, description, price, active) VALUES('MultiBank Prod', 'Desc', 500, 1)").lastrowid

        # 1. Fiat menu displays both bank names
        p = bot.db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()
        _, kb_fiat = bot.render_fiat_payment_methods(123, p, 1, "shop")
        btns = [b for row in kb_fiat.inline_keyboard for b in row]
        bank_btn = next(b for b in btns if b.callback_data and b.callback_data.startswith("pay_opt:bank:"))
        self.assertIn("OPay, PalmPay", bank_btn.text)

        # 2. Checkout selection shows all accounts with individual copy tags
        c = AsyncMock()
        c.from_user.id = 445566
        c.data = f"pay_opt:bank:{pid}:1:shop"
        with patch("bot.edit", new=AsyncMock()) as mock_edit:
            await bot.on_pay_option_selected(c)
            mock_edit.assert_called_once()
            text_arg = mock_edit.call_args[0][1]
            self.assertIn("Account #1 (OPay):", text_arg)
            self.assertIn("8123456789", text_arg)
            self.assertIn("Account #2 (PalmPay):", text_arg)
            self.assertIn("9012345678", text_arg)
            self.assertIn("to ANY of the accounts above", text_arg)

    async def test_on_pay_usdt_network_submenu(self):
        pid = bot.db.execute("INSERT INTO products(name, description, price, active) VALUES('Network Item', 'Desc', 500, 1)").lastrowid
        c = AsyncMock()
        c.from_user.id = 112233
        c.data = f"pay_usdt_net:{pid}:1:shop"
        with patch("bot.edit", new=AsyncMock()) as mock_edit:
            await bot.on_pay_usdt_network(c)
            mock_edit.assert_called_once()
            text_arg, markup_arg = mock_edit.call_args[0][1], mock_edit.call_args[0][2]
            self.assertIn("Choose USDT network:", text_arg)
            # Verify row 0 is TRC20, row 1 is BEP20, row 2 is Back
            self.assertIn("TRC20", markup_arg.inline_keyboard[0][0].text)
            self.assertIn("BEP20", markup_arg.inline_keyboard[1][0].text)
            self.assertIn("Back", markup_arg.inline_keyboard[2][0].text)
            self.assertEqual(markup_arg.inline_keyboard[0][0].style, "success")
            self.assertEqual(markup_arg.inline_keyboard[1][0].style, "success")
            self.assertEqual(markup_arg.inline_keyboard[2][0].style, "danger")
            self.assertTrue(markup_arg.inline_keyboard[2][0].callback_data.startswith(f"pay_dir:{pid}:1:shop"))

    async def test_on_pay_fiat_submenu(self):
        pid = bot.db.execute("INSERT INTO products(name, description, price, active) VALUES('Fiat Item', 'Desc', 1000, 1)").lastrowid
        c = AsyncMock()
        c.from_user.id = 112233
        c.data = f"pay_fiat:{pid}:1:shop"

        # Case 1: unconfigured -> alert
        bot.set_setting("bank_name", "")
        bot.set_setting("bank_account_number", "")
        bot.set_setting("bank_account_name", "")
        bot.set_setting("bachs_api_key", "")
        await bot.on_pay_fiat(c)
        c.answer.assert_called_with("⚠️ Local / fiat payment methods are currently being set up. Please select Binance Pay or USDT.", show_alert=True)

        # Case 2: configured -> opens submenu
        bot.set_setting("bank_name", "Kuda")
        bot.set_setting("bank_account_number", "1234567890")
        bot.set_setting("bank_account_name", "Store Account")
        c.reset_mock()
        with patch("bot.edit", new=AsyncMock()) as mock_edit:
            await bot.on_pay_fiat(c)
            mock_edit.assert_called_once()
            text_arg, markup_arg = mock_edit.call_args[0][1], mock_edit.call_args[0][2]
            self.assertIn("Don't have crypto? Pay with Card or Bank Transfer:", text_arg)
            btns = [b for row in markup_arg.inline_keyboard for b in row]
            self.assertTrue(any("Direct Bank Transfer" in b.text for b in btns))

    async def test_cryptobot_payment_method_rejected(self):
        pid = bot.db.execute("INSERT INTO products(name, description, price, active) VALUES('Removed CB Item', 'Desc', 1000, 1)").lastrowid
        c = AsyncMock()
        c.from_user.id = 998877
        c.data = f"pay_opt:cryptobot:{pid}:1:shop"
        before_count = bot.db.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        await bot.on_pay_option_selected(c)
        after_count = bot.db.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        self.assertEqual(before_count, after_count)
        c.answer.assert_called_with("⚠️ This payment method is no longer available. Please choose another payment method.", show_alert=True)

    async def test_admin_get_and_set_emoji(self):
        m = AsyncMock()
        m.from_user.id = 111222333  # admin
        m.entities = []
        m.reply_to_message = None

        # 1. /getemoji with no emoji shows guide
        await bot.admin_get_emoji(m)
        m.answer.assert_called_once()
        self.assertIn("How to find a Custom Emoji ID", m.answer.call_args[0][0])

        # 2. /getemoji with custom emoji entity
        m.reset_mock()
        mock_ent = MagicMock()
        mock_ent.type = "custom_emoji"
        mock_ent.custom_emoji_id = "5368324170671232287"
        m.entities = [mock_ent]
        await bot.admin_get_emoji(m)
        m.answer.assert_called_once()
        self.assertIn("5368324170671232287", m.answer.call_args[0][0])
        self.assertIn("/setemoji trc20 5368324170671232287", m.answer.call_args[0][0])

        # 3. Set trc20 emoji
        m.reset_mock()
        cmd = MagicMock()
        cmd.args = "trc20 5368324170671232287"
        m.entities = []
        await bot.admin_setemoji(m, cmd)
        m.answer.assert_called_once()
        self.assertIn("Brand emoji for <b>trc20</b> updated!", m.answer.call_args[0][0])
        self.assertEqual(bot.get_custom_emoji_id("trc20"), "5368324170671232287")


class TestBachsPaymentGateway(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        bot.db.execute("DELETE FROM settings WHERE key LIKE 'bachs_%'")

    def tearDown(self):
        bot.db.execute("DELETE FROM settings WHERE key LIKE 'bachs_%'")

    async def test_bachs_configuration_helpers_and_admin_commands(self):
        # 1. Initially unconfigured
        self.assertFalse(bot.is_bachs_configured())
        self.assertEqual(bot.get_bachs_key(), "")
        self.assertEqual(bot.get_bachs_currency(), "USD")

        # 2. View without args shows status
        m = AsyncMock()
        admin_id = next(iter(bot.ADMIN_IDS)) if bot.ADMIN_IDS else 999999
        m.from_user.id = admin_id
        cmd = MagicMock()
        cmd.args = ""
        await bot.admin_setbachs(m, cmd)
        m.answer.assert_called_once()
        self.assertIn("Bachs Payment Gateway Status:</b> 🔴", m.answer.call_args[0][0])

        # 3. Configure live key
        m.reset_mock()
        cmd.args = "sk_live_1234567890abcdef"
        await bot.admin_setbachs(m, cmd)
        self.assertIn("Bachs API Key Updated!", m.answer.call_args[0][0])
        self.assertTrue(bot.is_bachs_configured())
        self.assertEqual(bot.get_bachs_key(), "sk_live_1234567890abcdef")
        self.assertEqual(bot.get_bachs_base_url(), "https://api.bachs.io")

        # 4. Configure sandbox key
        m.reset_mock()
        cmd.args = "sk_sandbox_testkey123456"
        await bot.admin_setbachs(m, cmd)
        self.assertTrue(bot.is_bachs_configured())
        self.assertEqual(bot.get_bachs_base_url(), "https://sandbox-api.bachs.io")

        # 5. /bachs alias calls admin_setbachs
        m.reset_mock()
        cmd.args = ""
        await bot.admin_view_bachs(m, cmd)
        self.assertIn("Bachs Payment Gateway Status:</b> 🟢", m.answer.call_args[0][0])
        self.assertIn("Sandbox", m.answer.call_args[0][0])

        # 6. Currency switcher /bachscurrency
        m.reset_mock()
        cmd.args = "NGN"
        await bot.admin_bachs_currency(m, cmd)
        self.assertIn("Bachs checkout currency updated to <b>NGN</b>", m.answer.call_args[0][0])
        self.assertEqual(bot.get_bachs_currency(), "NGN")

        m.reset_mock()
        cmd.args = "INVALID_CURR"
        await bot.admin_bachs_currency(m, cmd)
        self.assertIn("Bachs Currency Setting:", m.answer.call_args[0][0])
        self.assertEqual(bot.get_bachs_currency(), "NGN")

        # 7. Subcommands via /bachs: /bachs currency USD
        m.reset_mock()
        cmd.command = "bachs"
        cmd.args = "currency USD"
        await bot.admin_setbachs(m, cmd)
        self.assertEqual(bot.get_bachs_currency(), "USD")
        self.assertTrue(bot.is_bachs_configured())

        # 8. Subcommands via /bachs: /bachs status (doesn't overwrite key)
        m.reset_mock()
        cmd.args = "status"
        await bot.admin_setbachs(m, cmd)
        self.assertIn("Bachs Payment Gateway Status:</b> 🟢", m.answer.call_args[0][0])
        self.assertEqual(bot.get_bachs_key(), "sk_sandbox_testkey123456")

        # 9. Unknown text via /bachs rejected without overwriting key
        m.reset_mock()
        cmd.args = "random_typo"
        await bot.admin_setbachs(m, cmd)
        self.assertIn("Unknown Bachs command option", m.answer.call_args[0][0])
        self.assertEqual(bot.get_bachs_key(), "sk_sandbox_testkey123456")

    def test_render_fiat_payment_methods_with_bachs(self):
        pid = bot.db.execute("INSERT INTO products(name, description, price, active) VALUES('Bachs Item', 'Desc', 1000, 1)").lastrowid
        p = bot.db.execute("SELECT * FROM products WHERE id=?", (pid,)).fetchone()

        # Unconfigured -> no bachs button
        bot.set_setting("bachs_api_key", "")
        _, kb_unconf = bot.render_fiat_payment_methods(123, p, 1, "shop")
        btns_unconf = [b.callback_data for row in kb_unconf.inline_keyboard for b in row if b.callback_data]
        self.assertFalse(any(b.startswith("pay_opt:bachs:") for b in btns_unconf))

        # Configured with USD
        bot.set_setting("bachs_api_key", "sk_live_1234567890")
        bot.set_setting("bachs_currency", "USD")
        _, kb_usd = bot.render_fiat_payment_methods(123, p, 1, "shop")
        btns_usd = [b for row in kb_usd.inline_keyboard for b in row]
        bachs_btn_usd = next(b for b in btns_usd if b.callback_data and b.callback_data.startswith("pay_opt:bachs:"))
        self.assertIn("$10.00 USD", bachs_btn_usd.text)

        # Configured with NGN
        bot.set_setting("bachs_currency", "NGN")
        _, kb_ngn = bot.render_fiat_payment_methods(123, p, 1, "shop")
        btns_ngn = [b for row in kb_ngn.inline_keyboard for b in row]
        bachs_btn_ngn = next(b for b in btns_ngn if b.callback_data and b.callback_data.startswith("pay_opt:bachs:"))
        self.assertIn("NGN", bachs_btn_ngn.text)

    async def test_initialize_and_verify_bachs_transaction(self):
        # 1. Unconfigured fails cleanly
        bot.set_setting("bachs_api_key", "")
        ok, res = await bot.initialize_bachs_transaction(1, 1000, "Prod")
        self.assertFalse(ok)
        self.assertIn("not configured", res["error"])

        ok_v, res_v = await bot.verify_bachs_transaction("chk_123")
        self.assertFalse(ok_v)
        self.assertIn("not configured", res_v["error"])

        # 2. Configured successful creation
        bot.set_setting("bachs_api_key", "sk_sandbox_testkey123")
        bot.set_setting("bachs_currency", "USD")

        mock_post_resp = MagicMock()
        mock_post_resp.status = 201
        mock_post_resp.json = AsyncMock(return_value={
            "checkout_id": "chk_bachs_sess_1",
            "checkout_url": "https://sandbox-checkout.bachs.io/c/sess_1",
            "status": "open",
            "amount": "10.00"
        })

        mock_session_post = MagicMock()
        mock_session_post.__aenter__ = AsyncMock(return_value=mock_post_resp)
        mock_session_post.__aexit__ = AsyncMock(return_value=None)

        with patch("aiohttp.ClientSession.post", return_value=mock_session_post):
            ok, res = await bot.initialize_bachs_transaction(42, 1000, "Test Item", uid=999, qty=1)
            self.assertTrue(ok)
            self.assertEqual(res["checkout_id"], "chk_bachs_sess_1")
            self.assertEqual(res["checkout_url"], "https://sandbox-checkout.bachs.io/c/sess_1")

        # 3. Successful verification
        mock_get_resp = MagicMock()
        mock_get_resp.status = 200
        mock_get_resp.json = AsyncMock(return_value={
            "checkout_id": "chk_bachs_sess_1",
            "status": "completed",
            "amount": "10.00",
            "currency": "USD"
        })

        mock_session_get = MagicMock()
        mock_session_get.__aenter__ = AsyncMock(return_value=mock_get_resp)
        mock_session_get.__aexit__ = AsyncMock(return_value=None)

        with patch("aiohttp.ClientSession.get", return_value=mock_session_get):
            is_paid, data = await bot.verify_bachs_transaction("chk_bachs_sess_1")
            self.assertTrue(is_paid)
            self.assertEqual(data["status"], "completed")

    async def test_bachs_checkout_selection(self):
        bot.set_setting("bachs_api_key", "sk_sandbox_1234567890")
        pid = bot.db.execute("INSERT INTO products(name, description, price, active) VALUES('Bachs Flow Item', 'Desc', 500, 1)").lastrowid

        c = AsyncMock()
        c.from_user.id = 556677
        c.from_user.username = "bachsbuyer"
        c.data = f"pay_opt:bachs:{pid}:1:shop"

        mock_init = (True, {
            "checkout_id": "chk_flw_123",
            "checkout_url": "https://sandbox-checkout.bachs.io/c/flw_123",
            "status": "open",
            "amount": "5.00"
        })

        with patch("bot.initialize_bachs_transaction", new=AsyncMock(return_value=mock_init)), \
             patch("bot.edit", new=AsyncMock()) as mock_edit:
            await bot.on_pay_option_selected(c)
            mock_edit.assert_called_once()
            text_arg, markup_arg = mock_edit.call_args[0][1], mock_edit.call_args[0][2]
            self.assertIn("Online Payment via Bachs", text_arg)
            btns = [b for row in markup_arg.inline_keyboard for b in row]
            pay_url_btn = next(b for b in btns if b.url)
            self.assertEqual(pay_url_btn.url, "https://sandbox-checkout.bachs.io/c/flw_123")
            check_status_btn = next(b for b in btns if b.callback_data and b.callback_data.startswith("chk_bachs:"))
            self.assertIn("chk_flw_123", check_status_btn.callback_data)

        # Verify DB order
        o = bot.db.execute("SELECT * FROM orders WHERE user_id=556677 AND product_id=? ORDER BY id DESC", (pid,)).fetchone()
        self.assertIsNotNone(o)
        self.assertEqual(o["payment_method"], "bachs")
        self.assertEqual(o["status"], "pending")
        self.assertEqual(o["invoice_id"], "chk_flw_123")
        self.assertEqual(o["txid"], "chk_flw_123")

    async def test_bachs_callback_verification_and_fulfillment(self):
        pid = bot.db.execute("INSERT INTO products(name, description, price, active) VALUES('Bachs Fulfill Item', 'Desc', 500, 1)").lastrowid
        oid = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, payment_method, status, invoice_id, txid) VALUES(667788, ?, 'Bachs Fulfill Item', 500, 'bachs', 'pending', 'chk_cb_test', 'chk_cb_test')",
            (pid,)
        ).lastrowid

        c = AsyncMock()
        c.from_user.id = 667788
        c.from_user.username = "bachscbuser"
        c.data = f"chk_bachs:{oid}:chk_cb_test"
        c.message = AsyncMock()
        c.bot = AsyncMock()

        # 1. Still pending on Bachs
        with patch("bot.verify_bachs_transaction", new=AsyncMock(return_value=(False, {"status": "open"}))):
            await bot.check_bachs_payment_callback(c)
            c.answer.assert_called_with("⏳ Payment is still pending on Bachs. Please complete payment on the checkout page, then tap again.", show_alert=True)

        # 2. Completed on Bachs -> triggers fulfillment
        c.reset_mock()
        with patch("bot.verify_bachs_transaction", new=AsyncMock(return_value=(True, {"status": "completed", "amount": 5.0}))), \
             patch("bot.fulfill_order", new=AsyncMock(return_value=("SECRET_KEY_123", None))) as mock_fulfill, \
             patch("bot.notify_admins", new=AsyncMock()) as mock_notify:
            await bot.check_bachs_payment_callback(c)
            mock_fulfill.assert_called_once()
            mock_notify.assert_called_once()
            c.message.answer.assert_called_once()
            self.assertIn("SECRET_KEY_123", c.message.answer.call_args[0][0])

        # Verify DB order is paid
        o = bot.db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        self.assertEqual(o["status"], "paid")

        # 3. Mismatched or Null Invoice ID guard
        oid_no_inv = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, payment_method, status) VALUES(667788, ?, 'Bachs Fulfill Item', 500, 'bachs', 'pending')",
            (pid,)
        ).lastrowid
        c.reset_mock()
        c.data = f"chk_bachs:{oid_no_inv}:chk_cb_test"
        await bot.check_bachs_payment_callback(c)
        c.answer.assert_called_with("⚠️ Invoice ID does not match this order.", show_alert=True)

        # 4. Replay attack: new order with same checkout_id tries to claim already used payment
        oid_new = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, payment_method, status, invoice_id) VALUES(667788, ?, 'Bachs Fulfill Item', 500, 'bachs', 'pending', 'chk_cb_test')",
            (pid,)
        ).lastrowid

        c.reset_mock()
        c.data = f"chk_bachs:{oid_new}:chk_cb_test"
        await bot.check_bachs_payment_callback(c)
        c.answer.assert_called_with(f"⚠️ This payment was already claimed for Order #{oid}.", show_alert=True)

        # 5. Terminal status guard: rejected or cancelled order is blocked
        oid_canc = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, payment_method, status) VALUES(667788, ?, 'Bachs Fulfill Item', 500, 'bachs', 'cancelled')",
            (pid,)
        ).lastrowid

        c.reset_mock()
        c.data = f"chk_bachs:{oid_canc}:chk_new_ref"
        await bot.check_bachs_payment_callback(c)
        c.answer.assert_called_with("⚠️ This order was cancelled or refunded. Please contact support.", show_alert=True)

    async def test_bachs_callback_underpaid_rejected(self):
        pid = bot.db.execute("INSERT INTO products(name, description, price, active) VALUES('Bachs Underpay Item', 'Desc', 1000, 1)").lastrowid
        oid = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, payment_method, status, invoice_id, txid) VALUES(667788, ?, 'Bachs Underpay Item', 1000, 'bachs', 'pending', 'chk_underpay', 'chk_underpay')",
            (pid,)
        ).lastrowid

        c = AsyncMock()
        c.from_user.id = 667788
        c.data = f"chk_bachs:{oid}:chk_underpay"
        c.message = AsyncMock()

        # Buyer pays $2.00 on a $10.00 order
        with patch("bot.verify_bachs_transaction", new=AsyncMock(return_value=(True, {"status": "completed", "amount": 2.0, "currency": "USD"}))):
            await bot.check_bachs_payment_callback(c)
            self.assertTrue(c.answer.called)
            self.assertIn("does not match expected total", c.answer.call_args[0][0])

        # Verify order remains pending
        o = bot.db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        self.assertEqual(o["status"], "pending")

    async def test_admin_reject_order_reports_user_messaging_failure(self):
        pid = bot.db.execute("INSERT INTO products(name, price, active) VALUES('Reject Test Item', 500, 1)").lastrowid
        oid = bot.db.execute("INSERT INTO orders(user_id, product_id, product_name, price, status) VALUES(999888, ?, 'Reject Test Item', 500, 'pending')", (pid,)).lastrowid

        m = AsyncMock()
        m.from_user.id = 111222333
        m.text = f"/reject_{oid}"
        m.bot = AsyncMock()
        m.bot.send_message.side_effect = Exception("Forbidden: bot was blocked by the user")

        await bot.admin_reject_order(m)
        self.assertTrue(m.answer.called)
        ans = m.answer.call_args[0][0]
        self.assertIn(f"Order #{oid} marked as rejected", ans)
        self.assertIn("Could not notify user", ans)
        self.assertIn("bot was blocked", ans)


    async def test_bachs_disable_and_delbachs(self):
        # Configure live key
        bot.set_setting("bachs_api_key", "sk_live_1234567890abcdef")
        self.assertTrue(bot.is_bachs_configured())

        # 1. /setbachs off
        m = AsyncMock()
        m.from_user.id = 111222333
        cmd = MagicMock()
        cmd.command = "setbachs"
        cmd.args = "off"
        await bot.admin_setbachs(m, cmd)
        self.assertFalse(bot.is_bachs_configured())
        self.assertIn("Disabled", m.answer.call_args[0][0])

        # 2. /delbachs
        bot.set_setting("bachs_api_key", "sk_live_1234567890abcdef")
        self.assertTrue(bot.is_bachs_configured())
        cmd.command = "delbachs"
        cmd.args = ""
        await bot.admin_setbachs(m, cmd)
        self.assertFalse(bot.is_bachs_configured())

        # Cleanup
        bot.set_setting("bachs_api_key", "")

    async def test_bachs_pause_and_play(self):
        # 1. Setup valid live key
        bot.set_setting("bachs_api_key", "sk_live_1234567890abcdef")
        self.assertTrue(bot.is_bachs_enabled())
        self.assertTrue(bot.is_bachs_configured())

        # 2. Pause via /bachspause
        m = AsyncMock()
        cmd = MagicMock()
        await bot.admin_pause_bachs(m, cmd)
        self.assertFalse(bot.is_bachs_enabled())
        self.assertFalse(bot.is_bachs_configured())
        self.assertIn("Paused", m.answer.call_args[0][0])

        # 3. Status shows paused
        m.reset_mock()
        cmd.args = ""
        await bot.admin_view_bachs(m, cmd)
        self.assertIn("Paused", m.answer.call_args[0][0])

        # 4. Resume via /bachsplay
        m.reset_mock()
        await bot.admin_play_bachs(m, cmd)
        self.assertTrue(bot.is_bachs_enabled())
        self.assertTrue(bot.is_bachs_configured())
        self.assertIn("Resumed", m.answer.call_args[0][0])

        # 5. Pause via /bachs pause arg
        m.reset_mock()
        cmd.args = "pause"
        await bot.admin_setbachs(m, cmd)
        self.assertFalse(bot.is_bachs_configured())
        self.assertIn("Paused", m.answer.call_args[0][0])

        # 6. Resume via /bachs play arg
        m.reset_mock()
        cmd.args = "play"
        await bot.admin_setbachs(m, cmd)
        self.assertTrue(bot.is_bachs_configured())
        self.assertIn("Resumed", m.answer.call_args[0][0])

        # 7. Toggle
        m.reset_mock()
        cmd.args = "toggle"
        await bot.admin_setbachs(m, cmd)
        self.assertFalse(bot.is_bachs_configured())
        m.reset_mock()
        cmd.args = "toggle"
        await bot.admin_setbachs(m, cmd)
        self.assertTrue(bot.is_bachs_configured())

        # 8. Resume without key warns
        bot.set_setting("bachs_api_key", "")
        bot.set_setting("bachs_enabled", "0")
        m.reset_mock()
        await bot.admin_play_bachs(m, cmd)
        self.assertIn("Cannot resume", m.answer.call_args[0][0])

    async def test_start_deep_linking(self):
        # Setup product and order
        pid = bot.db.execute("INSERT INTO products(name, description, price, active) VALUES('Start Deep Link Test', 'Desc', 200, 1)").lastrowid
        oid = bot.db.execute("INSERT INTO orders(user_id, product_id, product_name, price, payload, status) VALUES(555, ?, 'Start Deep Link Test', 200, 'KEY-DEEP-LINK-1', 'completed')", (pid,)).lastrowid

        # 1. /start order_<id> for completed order
        m = AsyncMock()
        m.from_user.id = 555
        m.from_user.language_code = "en"
        m.text = f"/start order_{oid}"
        cmd = MagicMock()
        cmd.args = f"order_{oid}"
        await bot.start(m, cmd)
        self.assertTrue(m.answer.called)
        self.assertIn("KEY-DEEP-LINK-1", m.answer.call_args[0][0])

        # 2. /start p_<pid> for product card
        m2 = AsyncMock()
        m2.from_user.id = 555
        m2.from_user.language_code = "en"
        m2.text = f"/start p_{pid}"
        cmd2 = MagicMock()
        cmd2.args = f"p_{pid}"
        await bot.start(m2, cmd2)
        self.assertTrue(m2.answer.called)
        self.assertIn("Start Deep Link Test", m2.answer.call_args[0][0])

    async def test_txid_url_and_hash_cleaning(self):
        pid = bot.db.execute("INSERT INTO products(name, price, active) VALUES('Hash Clean Item', 100, 1)").lastrowid
        oid = bot.db.execute("INSERT INTO orders(user_id, product_id, product_name, price, status, payment_method) VALUES(666, ?, 'Hash Clean Item', 100, 'pending', 'bep20')", (pid,)).lastrowid

        # Set user input state
        bot.pending_inputs[666] = {"action": "txid", "oid": oid}

        m = AsyncMock()
        m.from_user.id = 666
        m.from_user.username = "cleaner"
        raw_hash = "11223344556677889900aabbccddeeff11223344556677889900aabbccddeeff"
        m.text = f"https://bscscan.com/tx/0x{raw_hash}"

        with patch("bot.check_and_fulfill_onchain", new_callable=AsyncMock) as mock_check:
            mock_check.return_value = (False, "Still confirming")
            await bot.handle_user_text_input(m)

        # Confirm the txid saved to DB was cleaned to raw 64-char hash
        o = bot.db.execute("SELECT txid FROM orders WHERE id=?", (oid,)).fetchone()
        self.assertEqual(o["txid"], raw_hash)

    async def test_reseller_dict_and_data_payload_parsing(self):
        from reseller import ResellerClient
        client = ResellerClient(base_url="https://fake-api.com", api_key="test_key")

        # Case 1: single dict with key
        with patch.object(client, "_request", new_callable=AsyncMock) as mock_req:
            mock_req.return_value = {"ok": True, "order": {"orderCode": "ORD1", "value": {"code": "PROMO-XYZ-123"}}}
            res = await client.create_order("pid1", 1)
            self.assertEqual(res["value"], "PROMO-XYZ-123")
            self.assertEqual(res["order_code"], "ORD1")

        # Case 2: data field as list of items
        with patch.object(client, "_request", new_callable=AsyncMock) as mock_req:
            mock_req.return_value = {"ok": True, "orderCode": "ORD2", "data": ["KEY-A", "KEY-B"]}
            res = await client.create_order("pid1", 2)
            self.assertEqual(res["value"], "KEY-A\nKEY-B")
            self.assertEqual(res["order_code"], "ORD2")

    def test_featured_products_helpers_and_non_deletion(self):
        bot.db.execute("INSERT OR REPLACE INTO products(id, name, price, active) VALUES(1, 'Prod A', 100, 1)")
        bot.db.execute("INSERT OR REPLACE INTO products(id, name, price, active) VALUES(2, 'Prod B', 200, 1)")
        bot.db.execute("INSERT OR REPLACE INTO products(id, name, price, active) VALUES(3, 'Prod C', 300, 1)")

        # Set specific featured products
        bot.set_featured_product_ids([3, 1])
        self.assertEqual(bot.get_featured_product_ids(), [3, 1])

        prods = bot.get_featured_products()
        self.assertEqual(len(prods), 2)
        self.assertEqual(prods[0]["id"], 3)
        self.assertEqual(prods[1]["id"], 1)

        # Add another product
        self.assertTrue(bot.add_featured_product_id(2))
        self.assertEqual(bot.get_featured_product_ids(), [3, 1, 2])

        # Remove featured product 1 - ensure it does NOT delete it from products catalogue
        self.assertTrue(bot.remove_featured_product_id(1))
        self.assertEqual(bot.get_featured_product_ids(), [3, 2])
        p1 = bot.db.execute("SELECT * FROM products WHERE id=1").fetchone()
        self.assertIsNotNone(p1, "Product 1 must remain in catalogue when unfeatured")
        self.assertEqual(p1["name"], "Prod A")

        # Clear all
        bot.set_featured_product_ids([])
        self.assertEqual(bot.get_featured_product_ids(), [])
        self.assertEqual(bot.get_featured_products(), [])

    def test_home_kb_with_custom_featured_and_clear(self):
        bot.db.execute("INSERT OR REPLACE INTO products(id, name, price, active) VALUES(10, 'Custom VPN', 500, 1)")
        bot.db.execute("INSERT OR REPLACE INTO products(id, name, price, active) VALUES(20, 'Custom AI', 1000, 1)")

        bot.set_featured_product_ids([20, 10])
        markup = bot.home_kb(uid=1001)

        # Verify buttons appear in chosen order (20 then 10)
        btn_texts = [b.text for row in markup.inline_keyboard for b in row]
        self.assertTrue(any("Custom AI" in t for t in btn_texts))
        self.assertTrue(any("Custom VPN" in t for t in btn_texts))

        feat_btns = [b for row in markup.inline_keyboard for b in row if b.callback_data and b.callback_data.startswith("p:")]
        self.assertEqual(len(feat_btns), 2)
        self.assertEqual(feat_btns[0].callback_data, "p:20:home")
        self.assertEqual(feat_btns[1].callback_data, "p:10:home")

        # Clear all featured products
        bot.set_featured_product_ids([])
        markup_empty = bot.home_kb(uid=1001)
        feat_empty = [b for row in markup_empty.inline_keyboard for b in row if b.callback_data and b.callback_data.startswith("p:")]
        self.assertEqual(len(feat_empty), 0, "No product buttons should appear on homepage when featured is cleared")

    async def test_admin_featured_command_and_callbacks(self):
        bot.db.execute("INSERT OR REPLACE INTO products(id, name, price, active) VALUES(101, 'Test Item 1', 100, 1)")
        bot.db.execute("INSERT OR REPLACE INTO products(id, name, price, active) VALUES(102, 'Test Item 2', 200, 1)")

        admin_id = list(bot.ADMIN_IDS)[0] if bot.ADMIN_IDS else 12345
        bot.ADMIN_IDS.add(admin_id)

        # 1. /featured (view)
        m = AsyncMock()
        m.from_user.id = admin_id
        m.text = "/featured"
        cmd = bot.CommandObject(prefix="/", command="featured", args="")
        await bot.admin_featured_cmd(m, cmd)
        m.answer.assert_called()
        self.assertIn("Homepage Featured Products", m.answer.call_args[0][0])

        # 2. /featured set 101, 102
        cmd_set = bot.CommandObject(prefix="/", command="featured", args="set 101, 102")
        await bot.admin_featured_cmd(m, cmd_set)
        self.assertEqual(bot.get_featured_product_ids(), [101, 102])

        # Verify resequencing preserves and remaps featured product IDs
        remap = bot.resequence_product_ids(bot.db)
        if 101 in remap and 102 in remap:
            self.assertEqual(bot.get_featured_product_ids(), [remap[101], remap[102]])
            # Re-seed test IDs for remainder of callback tests
            bot.db.execute("INSERT OR REPLACE INTO products(id, name, price, active) VALUES(101, 'Test Item 1', 100, 1)")
            bot.db.execute("INSERT OR REPLACE INTO products(id, name, price, active) VALUES(102, 'Test Item 2', 200, 1)")
            bot.set_featured_product_ids([101, 102])

        # 3. /featured remove 101
        cmd_rm = bot.CommandObject(prefix="/", command="featured", args="remove 101")
        await bot.admin_featured_cmd(m, cmd_rm)
        self.assertEqual(bot.get_featured_product_ids(), [102])
        self.assertIsNotNone(bot.db.execute("SELECT * FROM products WHERE id=101").fetchone())

        # 4. /featured add 101
        cmd_add = bot.CommandObject(prefix="/", command="featured", args="add 101")
        await bot.admin_featured_cmd(m, cmd_add)
        self.assertEqual(bot.get_featured_product_ids(), [102, 101])

        # 5. /featured clear
        cmd_clr = bot.CommandObject(prefix="/", command="featured", args="clear")
        await bot.admin_featured_cmd(m, cmd_clr)
        self.assertEqual(bot.get_featured_product_ids(), [])

        # 5b. Multi-add and multi-remove
        cmd_multi = bot.CommandObject(prefix="/", command="featured", args="add 101, 102")
        await bot.admin_featured_cmd(m, cmd_multi)
        self.assertEqual(bot.get_featured_product_ids(), [101, 102])

        cmd_multi_rm = bot.CommandObject(prefix="/", command="featured", args="remove 101 102")
        await bot.admin_featured_cmd(m, cmd_multi_rm)
        self.assertEqual(bot.get_featured_product_ids(), [])

        # 6. Test callbacks
        c = AsyncMock()
        c.from_user.id = admin_id
        c.message.edit_text = AsyncMock()
        c.answer = AsyncMock()

        # Pick 101 via callback
        c.data = "admin_f_pick:101:1"
        await bot.cb_admin_featured_pick(c)
        self.assertEqual(bot.get_featured_product_ids(), [101])

        # Delete 101 via callback
        c.data = "admin_f_del:101"
        await bot.cb_admin_featured_del(c)
        self.assertEqual(bot.get_featured_product_ids(), [])

        # Admin menu callback
        c.data = "admin_menu"
        await bot.cb_admin_menu(c)
        c.answer.assert_called()

        # Non-admin rejection
        c_bad = AsyncMock()
        c_bad.from_user.id = 9999999
        c_bad.data = "admin_featured"
        c_bad.answer = AsyncMock()
        await bot.cb_admin_featured(c_bad)
        c_bad.answer.assert_called_with("Unauthorized", show_alert=True)


class TestAuditBugFixes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.orig_admin_ids = bot.ADMIN_IDS
        self.orig_db = bot.db
        bot.db = sqlite3.connect(":memory:", isolation_level=None)
        bot.db.row_factory = sqlite3.Row
        bot.db.executescript("""
        CREATE TABLE IF NOT EXISTS users(
          id INTEGER PRIMARY KEY,
          lang TEXT DEFAULT 'en',
          currency TEXT DEFAULT 'USD');
        CREATE TABLE IF NOT EXISTS products(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          name TEXT NOT NULL,
          description TEXT DEFAULT '',
          price INTEGER NOT NULL,
          active INTEGER DEFAULT 1,
          supplier_product_id TEXT DEFAULT NULL,
          supplier_price INTEGER DEFAULT NULL,
          auto_fulfill INTEGER DEFAULT 0,
          margin INTEGER DEFAULT NULL,
          fixed_price INTEGER DEFAULT 0,
          category TEXT DEFAULT 'AI Tools',
          supplier TEXT DEFAULT 'default',
          supplier_stock INTEGER DEFAULT NULL,
          delivery_type TEXT DEFAULT 'auto');
        CREATE TABLE IF NOT EXISTS orders(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          user_id INTEGER NOT NULL,
          product_id INTEGER NOT NULL,
          product_name TEXT NOT NULL,
          price INTEGER NOT NULL,
          status TEXT DEFAULT 'pending',
          payload TEXT DEFAULT '',
          created TEXT DEFAULT CURRENT_TIMESTAMP,
          refunded INTEGER DEFAULT 0,
          supplier_order_id TEXT DEFAULT NULL,
          supplier TEXT DEFAULT 'default',
          invoice_id TEXT DEFAULT NULL,
          quantity INTEGER DEFAULT 1,
          payment_method TEXT DEFAULT NULL,
          txid TEXT DEFAULT NULL,
          expected_amount TEXT DEFAULT NULL);
        CREATE TABLE IF NOT EXISTS settings(
          key TEXT PRIMARY KEY,
          value TEXT NOT NULL);
        """)
        bot.ADMIN_IDS = {123456}

    def tearDown(self):
        bot.ADMIN_IDS = self.orig_admin_ids
        bot.db = self.orig_db

    async def test_concurrent_order_fulfillment_prevents_duplicate_supplier_calls(self):
        import asyncio
        pid = bot.db.execute(
            "INSERT INTO products(name, price, active, auto_fulfill, supplier_product_id, supplier_price) VALUES('Race Product', 1000, 1, 1, 'SUPP_RACE', 500)"
        ).lastrowid
        oid = bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, status) VALUES(555, ?, 'Race Product', 1000, 'paid')",
            (pid,)
        ).lastrowid

        call_count = 0
        async def slow_create_order(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            await asyncio.sleep(0.05)
            return {"ok": True, "value": "TOKEN_RACE_PASS", "order_code": "SUPP_ORD_99"}

        bot_mock = AsyncMock()
        with patch.object(bot.reseller, "create_order", side_effect=slow_create_order):
            with patch("bot.check_supplier_balance_sufficient", return_value=(True, 100.0)):
                res1, res2 = await asyncio.gather(
                    bot.fulfill_order(bot_mock, oid),
                    bot.fulfill_order(bot_mock, oid)
                )

        # Both calls should succeed with payload
        self.assertEqual(res1[0], "TOKEN_RACE_PASS")
        self.assertEqual(res2[0], "TOKEN_RACE_PASS")
        # Critical: Supplier API must only be called once, not twice
        self.assertEqual(call_count, 1)

    async def test_fsub_set_escapes_special_characters(self):
        m = AsyncMock()
        m.from_user.id = 123456
        cmd = AsyncMock()
        cmd.args = "set <dangerous_channel>,@valid_channel"
        await bot.admin_fsub(m, cmd)
        m.answer.assert_called_once()
        sent_text = m.answer.call_args[0][0]
        self.assertNotIn("<dangerous_channel>", sent_text)
        self.assertIn("&lt;dangerous_channel&gt;", sent_text)

    async def test_setprice_and_setmargin_trigger_catalog_refresh(self):
        pid = bot.db.execute(
            "INSERT INTO products(name, price, active, supplier_price) VALUES('Test Refresh Item', 1000, 1, 600)"
        ).lastrowid
        m = AsyncMock()
        m.from_user.id = 123456

        with patch("bot.trigger_catalog_refresh") as mock_refresh:
            cmd_price = AsyncMock()
            cmd_price.args = f"{pid} 15.00 USD"
            await bot.admin_setprice(m, cmd_price)
            mock_refresh.assert_called()

        with patch("bot.trigger_catalog_refresh") as mock_refresh:
            cmd_margin = AsyncMock()
            cmd_margin.args = f"{pid} 50%"
            await bot.admin_setmargin(m, cmd_margin)
            mock_refresh.assert_called()

    async def test_retail_catalog_seeding_and_idempotency(self):
        from retail_catalog import seed_retail_catalog, RETAIL_CATALOG_ITEMS
        self.assertGreaterEqual(len(RETAIL_CATALOG_ITEMS), 270)
        # Calling seed_retail_catalog should be safe and idempotent
        inserted = seed_retail_catalog(bot.db)
        # Second run must insert 0 duplicates
        inserted_again = seed_retail_catalog(bot.db)
        self.assertEqual(inserted_again, 0)

    async def test_category_management_commands(self):
        m = AsyncMock()
        m.from_user.id = 123456

        # 1. List categories
        await bot.admin_list_categories(m)
        self.assertTrue(m.answer.called)
        list_output = m.answer.call_args[0][0]
        self.assertIn("Store Categories", list_output)

        # 2. Add category
        cmd_add = AsyncMock()
        cmd_add.args = "TestBrand 🎯"
        await bot.admin_add_category(m, cmd_add)
        self.assertTrue(any("TestBrand" in str(arg) for arg in m.answer.call_args[0]))
        self.assertIn("testbrand", bot.CAT_BY_KEY)

        # 3. Del category
        cmd_del = AsyncMock()
        cmd_del.args = "testbrand"
        await bot.admin_del_category(m, cmd_del)
        self.assertTrue(any("removed" in str(arg).lower() for arg in m.answer.call_args[0]))
        self.assertNotIn("testbrand", bot.CAT_BY_KEY)

    async def test_category_guides_all_pages_and_admin_commands(self):
        admin_id = 123456
        uid = 998878
        bot.ADMIN_IDS.add(admin_id)
        bot.db.execute("INSERT OR REPLACE INTO users(id, currency, lang) VALUES(?, 'USD', 'en')", (uid,))
        bot.reload_categories()

        # Default ChatGPT Insight Guide is seeded on migration and appears on ALL pages of chatgpt
        chatgpt_guide = bot.get_category_guide("chatgpt")
        self.assertIn("Insight Guide", chatgpt_guide)
        for i in range(1, 18):
            bot.db.execute(
                "INSERT INTO products(name, price, category, active, auto_fulfill, supplier_product_id, supplier_stock) VALUES(?, ?, ?, 1, 1, ?, 5)",
                (f"ChatGPT Test Item {i:02d}", 500 + i, "ChatGPT", f"sp_{i}"),
            )
        bot.db.commit()

        c = AsyncMock()
        c.from_user.id = uid
        c.bot = AsyncMock()
        with patch.object(bot, "check_user_fsub", new=AsyncMock(return_value=(True, []))), \
             patch.object(bot, "edit", new=AsyncMock()) as mock_edit:
            c.data = "cat:chatgpt:1:0"
            await bot.on_category(c)
            p1_text = mock_edit.call_args[0][1]
            self.assertIn("Insight Guide", p1_text)

            c.data = "cat:chatgpt:2:0"
            await bot.on_category(c)
            p2_text = mock_edit.call_args[0][1]
            self.assertIn("Insight Guide", p2_text)

            c.data = "cat:chatgpt:1:1"
            await bot.on_category(c)
            avail_text = mock_edit.call_args[0][1]
            self.assertIn("Insight Guide", avail_text)

            # Unrelated category without a guide stays unchanged
            c.data = "cat:grok:1:0"
            await bot.on_category(c)
            grok_text = mock_edit.call_args[0][1]
            self.assertNotIn("Insight Guide", grok_text)

        # Inline /setguide updates an arbitrary category and escapes plain '&' / '<' safely
        m = AsyncMock()
        m.from_user.id = admin_id
        m.entities = []
        m.reply_to_message = None
        m.text = "/setguide grok SuperGrok Notice: 10 < 20 & fast"
        cmd_set = AsyncMock()
        cmd_set.args = "grok SuperGrok Notice: 10 < 20 & fast"
        await bot.admin_set_guide(m, cmd_set)
        self.assertEqual(bot.get_category_guide("grok"), "SuperGrok Notice: 10 &lt; 20 &amp; fast")

        # Interactive /setguide <key> then formatted multi-line message via pending_inputs
        from aiogram.types import MessageEntity
        m_prompt = AsyncMock()
        m_prompt.from_user.id = admin_id
        m_prompt.entities = []
        m_prompt.reply_to_message = None
        m_prompt.text = "/setguide claude"
        cmd_prompt = AsyncMock()
        cmd_prompt.args = "claude"
        await bot.admin_set_guide(m_prompt, cmd_prompt)
        self.assertEqual(bot.pending_inputs.get(admin_id, {}).get("action"), "set_cat_guide")

        m_body = AsyncMock()
        m_body.from_user.id = admin_id
        m_body.text = "Claude Guide\nWorks on web & mobile."
        m_body.html_text = "<b>Claude Guide</b>\nWorks on web &amp; mobile."
        m_body.entities = [MessageEntity(type="bold", offset=0, length=12)]
        await bot.handle_user_text_input(m_body)
        self.assertNotIn(admin_id, bot.pending_inputs)
        self.assertEqual(bot.get_category_guide("claude"), "<b>Claude Guide</b>\nWorks on web &amp; mobile.")

        # /guides lists configured category guides
        m_list = AsyncMock()
        m_list.from_user.id = admin_id
        await bot.admin_list_guides(m_list)
        guides_out = m_list.answer.call_args[0][0]
        self.assertIn("chatgpt", guides_out)
        self.assertIn("grok", guides_out)
        self.assertIn("claude", guides_out)

        # /delguide removes a guide (including ChatGPT) and persists deletion across reload_categories
        m_del = AsyncMock()
        m_del.from_user.id = admin_id
        cmd_del_g = AsyncMock()
        cmd_del_g.args = "chatgpt"
        await bot.admin_del_guide(m_del, cmd_del_g)
        self.assertEqual(bot.get_category_guide("chatgpt"), "")
        bot.reload_categories()
        self.assertEqual(bot.get_category_guide("chatgpt"), "")

        # Two-word category name + reply-to-message preserves formatted entities
        m_reply_src = AsyncMock()
        m_reply_src.text = "Video AI Note & Tips"
        m_reply_src.entities = [MessageEntity(type="bold", offset=0, length=8)]
        m_reply_cmd = AsyncMock()
        m_reply_cmd.from_user.id = admin_id
        m_reply_cmd.entities = []
        m_reply_cmd.text = "/setguide Video AI"
        m_reply_cmd.reply_to_message = m_reply_src
        cmd_vid = AsyncMock()
        cmd_vid.args = "Video AI"
        await bot.admin_set_guide(m_reply_cmd, cmd_vid)
        self.assertEqual(bot.get_category_guide("video_ai"), "<b>Video AI</b> Note &amp; Tips")

        # Raw valid HTML + rollback if Telegram rejects preview formatting
        from aiogram.exceptions import TelegramBadRequest
        m_html = AsyncMock()
        m_html.from_user.id = admin_id
        m_html.entities = []
        m_html.reply_to_message = None
        m_html.text = "/setguide gemini <b>Gemini Pro</b>\nReliable & fast."
        cmd_gem = AsyncMock()
        cmd_gem.args = "gemini <b>Gemini Pro</b>\nReliable & fast."
        await bot.admin_set_guide(m_html, cmd_gem)
        self.assertEqual(bot.get_category_guide("gemini"), "<b>Gemini Pro</b>\nReliable &amp; fast.")

        m_bad = AsyncMock()
        m_bad.from_user.id = admin_id
        m_bad.entities = []
        m_bad.reply_to_message = None
        m_bad.text = '/setguide gemini <a href="bad-url">broken</a>'
        m_bad.answer = AsyncMock(side_effect=[TelegramBadRequest(method=MagicMock(), message="can't parse entities"), None])
        cmd_bad = AsyncMock()
        cmd_bad.args = 'gemini <a href="bad-url">broken</a>'
        await bot.admin_set_guide(m_bad, cmd_bad)
        self.assertEqual(bot.get_category_guide("gemini"), "<b>Gemini Pro</b>\nReliable &amp; fast.")
        bot.pending_inputs.pop(admin_id, None)

        # Reply-to-message & inline rich entities preserve formatting cleanly across emojis
        m_reply_src = AsyncMock()
        m_reply_src.text = "ℹ️ Gemini Guide\nWorks fast."
        m_reply_src.entities = [MessageEntity(type="bold", offset=3, length=12)]
        m_reply_src.caption = None
        m_reply_src.caption_entities = None

        m_reply_cmd = AsyncMock()
        m_reply_cmd.from_user.id = admin_id
        m_reply_cmd.text = "/setguide gemini"
        m_reply_cmd.entities = [MessageEntity(type="bot_command", offset=0, length=9)]
        m_reply_cmd.reply_to_message = m_reply_src
        cmd_reply = AsyncMock()
        cmd_reply.args = "gemini"
        await bot.admin_set_guide(m_reply_cmd, cmd_reply)
        self.assertEqual(bot.get_category_guide("gemini"), "ℹ️ <b>Gemini Guide</b>\nWorks fast.")

        m_inline_rich = AsyncMock()
        m_inline_rich.from_user.id = admin_id
        m_inline_rich.reply_to_message = None
        m_inline_rich.text = "/setguide Video AI Fast & Reliable"
        m_inline_rich.entities = [
            MessageEntity(type="bot_command", offset=0, length=9),
            MessageEntity(type="bold", offset=19, length=4),
        ]
        cmd_inline_rich = AsyncMock()
        cmd_inline_rich.args = "Video AI Fast & Reliable"
        await bot.admin_set_guide(m_inline_rich, cmd_inline_rich)
        self.assertEqual(bot.get_category_guide("video_ai"), "<b>Fast</b> &amp; Reliable")
        bot.pending_inputs.pop(admin_id, None)


class TestRetailCrawlerAndDeduplication(unittest.IsolatedAsyncioTestCase):
    def test_parse_catalog_button(self):
        from crawl_retail_details import parse_catalog_button

        # In stock sample
        b1 = "Gemini Plus 6 Months [No card] · $0.90 ✅"
        p1 = parse_catalog_button(b1)
        self.assertEqual(p1["name"], "Gemini Plus 6 Months [No card]")
        self.assertEqual(p1["price_usd"], 0.90)
        self.assertTrue(p1["is_in_stock"])
        self.assertEqual(p1["stock"], 10)

        # Out of stock sample
        b2 = "Gemini Plus 12 Months · $1.30 ⛔"
        p2 = parse_catalog_button(b2)
        self.assertEqual(p2["name"], "Gemini Plus 12 Months")
        self.assertEqual(p2["price_usd"], 1.30)
        self.assertFalse(p2["is_in_stock"])
        self.assertEqual(p2["stock"], 0)

        # High price token pack sample
        b3 = "Claude API 500M Tokens 6D · $23.00 ✅"
        p3 = parse_catalog_button(b3)
        self.assertEqual(p3["name"], "Claude API 500M Tokens 6D")
        self.assertEqual(p3["price_usd"], 23.00)
        self.assertTrue(p3["is_in_stock"])

    def test_parse_catalog_button_ignores_name_dollar_amounts(self):
        from crawl_retail_details import parse_catalog_button

        p1 = parse_catalog_button("Grok API $100 1M · $7.40 ✅")
        self.assertEqual(p1["name"], "Grok API $100 1M")
        self.assertEqual(p1["price_usd"], 7.40)

        p2 = parse_catalog_button("Grok API $100 1M ✅")
        self.assertEqual(p2["name"], "Grok API $100 1M")
        self.assertIsNone(p2["price_usd"])

        p3 = parse_catalog_button("Claude API 500M Tokens 6D · .00 ✅")
        self.assertIsNone(p3["price_usd"])

    def test_parse_detail_text_dollar_price_and_menu_detection(self):
        from crawl_retail_details import parse_detail_text, is_menu_screen_text

        parsed = parse_detail_text("Item: **Grok API $100 1M**\nDescription: Key only\nPrice: $7.40\nIn stock: 2")
        self.assertEqual(parsed["item_name"], "Grok API $100 1M")
        self.assertEqual(parsed["price_usd"], 7.40)
        self.assertEqual(parsed["stock"], 2)
        self.assertFalse(is_menu_screen_text("Item: X\nPrice: 1.0\nIn stock: 1"))
        self.assertTrue(is_menu_screen_text("✨ **Welcome to Gemini Pro Store**\n\nChoose a section below:"))
        self.assertTrue(is_menu_screen_text("🛍 **Choose a category**\nSelect a section or open the full catalog:"))

    def test_sync_retail_catalog_details_handles_tuple_and_ignores_menu_garbage(self):
        import json, tempfile
        from retail_catalog import sync_retail_catalog_details

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute("""
            CREATE TABLE products (
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, description TEXT, price INTEGER,
                supplier_product_id TEXT, supplier_price INTEGER, auto_fulfill INTEGER,
                active INTEGER, category TEXT, supplier TEXT, supplier_stock INTEGER,
                delivery_type TEXT, margin INTEGER, fixed_price INTEGER
            )
        """)
        conn.execute("""
            INSERT INTO products(name, description, price, supplier_product_id, supplier_price,
                                 auto_fulfill, active, category, supplier, supplier_stock,
                                 delivery_type, margin, fixed_price)
            VALUES('iLovePDF Premium 1 Year', 'Valid PDF Desc', 116, '108', 80, 1, 1, 'Productivity', 'default', 64, 'auto', 45, 0)
        """)
        conn.commit()

        payload = {
            "ilovepdfpremium1year": {
                "item_name": "iLovePDF Premium 1 Year",
                "description": "🛍 **Choose a category**\nSelect a section or open the full catalog:",
                "price_usd": None,
                "stock": 0,
            },
            "newretailtest": {
                "item_name": "New Retail Test",
                "description": "Valid test product details",
                "price_usd": 2.0,
                "stock": 5,
            },
            "New Retail Test": {
                "item_name": "New Retail Test",
                "description": "Even longer valid test product details for second key",
                "price_usd": 2.0,
                "stock": 5,
            },
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
            json.dump(payload, tf)
            tf_path = tf.name

        try:
            sync_retail_catalog_details(conn, json_path=tf_path)
            row = conn.execute("SELECT description, active, supplier_stock FROM products WHERE id=1").fetchone()
            self.assertEqual(row["description"], "Valid PDF Desc")
            self.assertEqual(row["active"], 1)
            self.assertEqual(row["supplier_stock"], 64)
        finally:
            conn.close()
            if os.path.exists(tf_path):
                os.remove(tf_path)

    async def test_run_retail_crawler_catches_revoked_session_and_disconnects(self):
        import crawl_retail_details
        import broadcaster.broadcaster as bc

        fake_client = AsyncMock()
        fake_client.connect = AsyncMock()
        fake_client.is_user_authorized = AsyncMock(
            side_effect=RuntimeError("The authorization key (session file) was used under two different IP addresses simultaneously")
        )
        fake_client.disconnect = AsyncMock()

        with patch.dict(os.environ, {
            "TELEGRAM_API_ID": "12345",
            "TELEGRAM_API_HASH": "abc123",
            "TELEGRAM_STRING_SESSION": "dummy_session_string",
        }):
            with patch.object(bc, "get_active_client", return_value=None):
                with patch("telethon.sessions.StringSession", return_value=MagicMock()):
                    with patch("telethon.TelegramClient", return_value=fake_client):
                        res = await crawl_retail_details.run_retail_crawler(db_path=":memory:")

        self.assertFalse(res["success"])
        self.assertIn("revoked", res["error"].lower())
        fake_client.disconnect.assert_awaited_once()

    async def test_perform_supplier_sync_keeps_distinct_price_variants_and_collapses_same_price(self):
        bot.db.execute("DELETE FROM products")
        bot.db.commit()

        mock_products = [
            {"id": "63", "name": "ChatGPT Plus 1M Apple Pay", "description": "Valid desc", "price_cents": 499, "stock": 14},
            {"id": "380", "name": "ChatGPT Plus 1M Apple Pay\u2063", "description": "Valid desc", "price_cents": 489, "stock": 3},
            {"id": "381", "name": "ChatGPT Plus 1M Apple Pay\u2062", "description": "Valid desc", "price_cents": 499, "stock": 1},
        ]
        mock_client = AsyncMock()
        mock_client.api_key = "test_key"
        mock_client.get_products = AsyncMock(return_value=mock_products)

        with patch.object(bot.supplier_registry, "get", return_value=mock_client), \
             patch.object(bot.supplier_registry, "list_suppliers", return_value={"default": mock_client}):
            added1, _, _, _ = await bot.perform_supplier_sync(target_suppliers=["default"], markup=45)
            added2, updated2, _, _ = await bot.perform_supplier_sync(target_suppliers=["default"], markup=45)

        # Same-price clone (499 vs 499) collapsed to 1; distinct-price variant (489) kept separately
        self.assertEqual(added1, 2)
        self.assertEqual(added2, 0)
        self.assertEqual(updated2, 2)
        rows = bot.db.execute("SELECT supplier_product_id, supplier_price FROM products WHERE name LIKE 'ChatGPT Plus 1M Apple Pay%' ORDER BY supplier_price").fetchall()
        self.assertEqual([(r["supplier_product_id"], r["supplier_price"]) for r in rows], [("380", 489), ("63", 499)])
        self.assertEqual(bot.deduplicate_products_in_db(bot.db), 0)
        cat_rows = bot.get_products_for_category("chatgpt")
        self.assertEqual(len([r for r in cat_rows if "apple pay" in r["name"].lower()]), 2)

    async def test_login_session_qr_with_2fa_and_phone_resend(self):
        from telethon import errors as tl_errors
        import broadcaster.login_session as ls

        fake_sent = MagicMock()
        fake_sent.phone_code_hash = "hash1"
        fake_sent.type = MagicMock()
        fake_sent.type.__class__.__name__ = "SentCodeTypeApp"
        fake_sent.next_type = MagicMock()
        fake_sent.next_type.__class__.__name__ = "SentCodeTypeSms"

        fake_qr = AsyncMock()
        fake_qr.url = "tg://login?token=test_token_123"
        fake_qr.wait = AsyncMock(side_effect=tl_errors.SessionPasswordNeededError(request=None))

        fake_client = AsyncMock()
        fake_client.qr_login = AsyncMock(return_value=fake_qr)
        fake_client.sign_in = AsyncMock(return_value=True)
        fake_client.send_code_request = AsyncMock(return_value=fake_sent)

        # Verify QR login completes 2FA and cleans up temporary PNG
        with patch("builtins.print"), patch("broadcaster.login_session.render_qr_code", return_value=None) as mock_render:
            ok = await ls.login_with_qr(fake_client, password_fn=lambda _: "secret_2fa")
        self.assertTrue(ok)
        mock_render.assert_called()
        fake_client.sign_in.assert_awaited_with(password="secret_2fa")

        # Verify phone login switches cleanly to QR when user enters 'q'
        prompts = iter(["+2349035903917", "q"])
        with patch("builtins.print"):
            switched = await ls.login_with_phone(fake_client, input_fn=lambda _: next(prompts))
        self.assertIs(switched, False)
        self.assertIn("Telegram in-app message", ls.describe_sent_code_type(fake_sent.type))

    def test_is_product_button_rejects_balance_and_menu_buttons(self):
        from crawl_retail_details import is_product_button

        self.assertFalse(is_product_button("💰 Balance: $0.00", None))
        self.assertFalse(is_product_button("Top Up ($5.00)", None))
        self.assertTrue(is_product_button("Gemini Plus 6 Months [No card] · $0.90 ✅", None))
        self.assertTrue(is_product_button("Unknown Label", b"itm:42"))

    async def test_open_catalog_follows_new_messages_even_when_old_markup_remains(self):
        import crawl_retail_details

        def _make_btn(text, data=None):
            b = MagicMock()
            b.text = text
            b.data = data
            return b

        def _make_msg(mid, texts_and_data, out=False):
            m = AsyncMock()
            m.id = mid
            m.out = out
            m.text = ""
            m.message = ""
            m.raw_text = ""
            row = MagicMock()
            row.buttons = [_make_btn(t, d) for t, d in texts_and_data]
            m.reply_markup = MagicMock()
            m.reply_markup.rows = [row] if texts_and_data else []
            m.click = AsyncMock()
            return m

        sent_start = _make_msg(100, [], out=True)
        sent_start.reply_markup = None
        welcome_msg = _make_msg(101, [("🛍 Shop", b"shop"), ("💰 Balance: $0.00", b"bal")])
        categories_msg = _make_msg(102, [("📦 All items", b"all")])
        catalog_msg = _make_msg(103, [("Prod A · $1.00 ✅", b"itm:1"), ("1/2", b"pg:1"), ("▶️", b"pg:2")])

        fake_client = AsyncMock()
        fake_client.send_message = AsyncMock(return_value=sent_start)

        step = {"n": 0}
        async def fake_get_messages(bot, limit=None, ids=None):
            if ids is not None:
                if ids == 101:
                    return welcome_msg  # still has reply_markup even though bot sent new #102!
                if ids == 102:
                    return categories_msg
                return catalog_msg
            if step["n"] == 0:
                step["n"] += 1
                return [welcome_msg]
            if step["n"] == 1:
                step["n"] += 1
                return [categories_msg]
            return [catalog_msg]

        fake_client.get_messages = AsyncMock(side_effect=fake_get_messages)

        with patch("asyncio.sleep", new=AsyncMock()):
            res_msg = await crawl_retail_details.open_catalog(fake_client, MagicMock())

        self.assertEqual(res_msg.id, 103)

    async def test_run_retail_crawler_fails_on_non_catalog_menu_screen(self):
        import crawl_retail_details
        import broadcaster.broadcaster as bc

        def _make_btn(text, data=None):
            b = MagicMock()
            b.text = text
            b.data = data
            return b

        row = MagicMock()
        row.buttons = [_make_btn("🛍 Shop", b"shop"), _make_btn("💰 Balance: $0.00", b"bal")]
        menu_msg = MagicMock()
        menu_msg.id = 76004
        menu_msg.text = "✨ Welcome"
        menu_msg.reply_markup = MagicMock()
        menu_msg.reply_markup.rows = [row]

        fake_client = AsyncMock()
        fake_client.is_connected = MagicMock(return_value=True)
        fake_client.get_entity = AsyncMock(return_value=MagicMock())
        fake_client.get_messages = AsyncMock(return_value=menu_msg)

        with patch.object(bc, "get_active_client", return_value=fake_client):
            with patch.object(crawl_retail_details, "open_catalog", new=AsyncMock(return_value=menu_msg)):
                res = await crawl_retail_details.run_retail_crawler(db_path=":memory:")

        self.assertFalse(res["success"])
        self.assertIn("catalog", res["error"].lower())

    async def test_pagination_ignores_concurrent_restock_broadcast(self):
        import crawl_retail_details

        def _make_btn(text, data=None):
            b = MagicMock()
            b.text = text
            b.data = data
            return b

        def _make_msg(mid, text, buttons):
            m = AsyncMock()
            m.id = mid
            m.out = False
            m.text = text
            row = MagicMock()
            row.buttons = [_make_btn(t, d) for t, d in buttons]
            m.reply_markup = MagicMock()
            m.reply_markup.rows = [row]
            return m

        page3 = _make_msg(76011, "✨ Choose a product", [("Prod 3 · $1.00 ✅", b"itm:3"), ("3/19", b"pg:3"), ("▶️", b"pg:4")])
        page4 = _make_msg(76011, "✨ Choose a product", [("Prod 4 · $2.00 ✅", b"itm:4"), ("4/19", b"pg:4"), ("▶️", b"pg:5")])
        broadcast = _make_msg(76012, "🔥 Restocked!\n\nMuse AI\n💵 Price: 0.40 USD", [("🛍 Open item", b"url")])

        fake_client = AsyncMock()
        async def fake_get_messages(bot, limit=None, ids=None):
            if ids == 76011:
                return page4
            return [broadcast]
        fake_client.get_messages = AsyncMock(side_effect=fake_get_messages)

        with patch("asyncio.sleep", new=AsyncMock()):
            nxt = await crawl_retail_details._wait_for_menu_transition(
                fake_client, MagicMock(), page3, crawl_retail_details._button_signature(page3), in_place_only=True
            )
        self.assertEqual(nxt.id, 76011)
        self.assertIn("4/19", crawl_retail_details._button_signature(nxt))

    async def test_pagination_retries_stalled_page_and_marks_incomplete(self):
        import crawl_retail_details
        import broadcaster.broadcaster as bc

        def _make_btn(text, data=None):
            b = MagicMock()
            b.text = text
            b.data = data
            return b

        def _make_msg(mid, buttons):
            m = AsyncMock()
            m.id = mid
            m.out = False
            m.text = "✨ Choose a product"
            m.message = m.text
            m.raw_text = m.text
            row = MagicMock()
            row.buttons = [_make_btn(t, d) for t, d in buttons]
            m.reply_markup = MagicMock()
            m.reply_markup.rows = [row]
            m.click = AsyncMock()
            return m

        import tempfile, json
        page1 = _make_msg(76020, [("Prod 1 · $1.00 ✅", b"itm:1"), ("1/19", b"pg:1"), ("▶️", b"pg:2")])
        fake_client = AsyncMock()
        fake_client.is_connected = MagicMock(return_value=True)
        fake_client.get_entity = AsyncMock(return_value=MagicMock())
        fake_client.get_messages = AsyncMock(return_value=page1)

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
            json.dump({"prod1": {"description": "A" * 40, "price_usd": 1.0, "stock": 10}}, tf)
            tmp_json = tf.name

        try:
            with patch("asyncio.sleep", new=AsyncMock()), \
                 patch.object(crawl_retail_details, "DETAILS_JSON", crawl_retail_details.Path(tmp_json)), \
                 patch.object(bc, "get_active_client", return_value=fake_client), \
                 patch.object(crawl_retail_details, "open_catalog", new=AsyncMock(return_value=page1)), \
                 patch.object(crawl_retail_details, "update_db_product", return_value=(1, False)), \
                 patch.object(crawl_retail_details, "_persist_cache"), \
                 patch.object(crawl_retail_details, "update_retail_catalog_py"):
                res = await crawl_retail_details.run_retail_crawler(db_path=":memory:")
        finally:
            if os.path.exists(tmp_json):
                os.remove(tmp_json)

        self.assertEqual(res["pages_scanned"], 1)
        self.assertTrue(res.get("incomplete"))

    async def test_recover_to_catalog_page_handles_broadcast_and_new_message(self):
        import crawl_retail_details

        def _make_btn(text, data=None):
            b = MagicMock()
            b.text = text
            b.data = data
            return b

        def _make_msg(mid, text, buttons):
            m = AsyncMock()
            m.id = mid
            m.out = False
            m.text = text
            m.message = text
            m.raw_text = text
            row = MagicMock()
            row.buttons = [_make_btn(t, d) for t, d in buttons]
            m.reply_markup = MagicMock()
            m.reply_markup.rows = [row]
            m.click = AsyncMock()
            return m

        detail_msg = _make_msg(76030, "Item: Prod 1\nPrice: $1.00\nIn stock: 3", [("🔙 Back", b"back")])
        broadcast = _make_msg(76031, "🔥 Restocked!\n\nMuse AI\n💵 Price: 0.40 USD", [("🛍 Open item", b"url")])
        recovered_cat = _make_msg(76032, "✨ Choose a product", [("Prod 1 · $1.00 ✅", b"itm:1"), ("1/19", b"pg:1"), ("▶️", b"pg:2")])

        fake_client = AsyncMock()
        async def fake_get_messages(bot, limit=None, ids=None):
            if ids is not None:
                return detail_msg  # still shows detail screen in place because bot sent a new catalog msg
            return [broadcast, recovered_cat]

        fake_client.get_messages = AsyncMock(side_effect=fake_get_messages)
        with patch("asyncio.sleep", new=AsyncMock()):
            cat_msg = await crawl_retail_details._recover_to_catalog_page(fake_client, MagicMock(), 76030, detail_msg)

        self.assertEqual(cat_msg.id, 76032)
        self.assertTrue(crawl_retail_details._has_catalog_pagination(cat_msg))

    async def test_admin_crawl_retail_updates_page_2_and_skips_when_locked(self):
        m = AsyncMock()
        m.from_user.id = next(iter(bot.ADMIN_IDS))
        status_msg = AsyncMock()
        m.answer = AsyncMock(return_value=status_msg)

        async def fake_crawler(db_path=None, progress_cb=None, force_refresh_all=False):
            if progress_cb is not None:
                await progress_cb(1, 19, "Scanning page 1/19")
                await progress_cb(2, 19, "Scanning page 2/19")
            return {"success": True, "total_scraped": 291, "new_items": 0, "updated_items": 15, "pages_scanned": 2, "total_pages": 19, "incomplete": True}

        cmd = MagicMock()
        cmd.args = ""
        with patch("crawl_retail_details.run_retail_crawler", side_effect=fake_crawler), \
             patch.object(bot, "deduplicate_products_in_db"), \
             patch.object(bot, "resequence_product_ids"), \
             patch.object(bot, "trigger_catalog_refresh"):
            await bot.admin_crawl_retail(m, cmd)

        edits = [call.args[0] for call in status_msg.edit_text.await_args_list]
        self.assertTrue(any("Page 2/19" in txt for txt in edits))
        self.assertIn("2/19", edits[-1])
        self.assertIn("Stopped Early", edits[-1])

    async def test_detail_scrape_handles_none_recovered_cat_msg_without_crash(self):
        import tempfile, json
        import crawl_retail_details
        import broadcaster.broadcaster as bc

        def _make_btn(text, data=None):
            b = MagicMock()
            b.text = text
            b.data = data
            return b

        def _make_msg(mid, buttons):
            m = AsyncMock()
            m.id = mid
            m.out = False
            m.text = "✨ Choose a product"
            m.message = m.text
            m.raw_text = m.text
            row = MagicMock()
            row.buttons = [_make_btn(t, d) for t, d in buttons]
            m.reply_markup = MagicMock()
            m.reply_markup.rows = [row]
            m.click = AsyncMock()
            return m

        page1 = _make_msg(76040, [("Prod X · $2.50 ✅", b"itm:x"), ("1/1", b"pg:1")])
        fake_client = AsyncMock()
        fake_client.is_connected = MagicMock(return_value=True)
        fake_client.get_entity = AsyncMock(return_value=MagicMock())
        fake_client.get_messages = AsyncMock(return_value=page1)

        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
            json.dump({}, tf)
            tmp_json = tf.name

        try:
            with self.assertLogs("retail_crawler", level="INFO") as log_cm, \
                 patch("asyncio.sleep", new=AsyncMock()), \
                 patch.object(crawl_retail_details, "DETAILS_JSON", crawl_retail_details.Path(tmp_json)), \
                 patch.object(bc, "get_active_client", return_value=fake_client), \
                 patch.object(crawl_retail_details, "open_catalog", new=AsyncMock(return_value=page1)), \
                 patch.object(crawl_retail_details, "_recover_to_catalog_page", new=AsyncMock(return_value=None)), \
                 patch.object(crawl_retail_details, "update_db_product", return_value=(1, False)) as mock_upd, \
                 patch.object(crawl_retail_details, "_persist_cache"), \
                 patch.object(crawl_retail_details, "update_retail_catalog_py"):
                fake_client.get_messages = AsyncMock(side_effect=[page1] + [None] * 20)
                res = await crawl_retail_details.run_retail_crawler(db_path=":memory:", force_refresh_all=True)
        finally:
            if os.path.exists(tmp_json):
                os.remove(tmp_json)

        self.assertTrue(res["success"])
        self.assertTrue(mock_upd.called)
        self.assertFalse(any("NoneType" in rec for rec in log_cm.output))

    def test_detect_category_gemini_google_ai(self):
        self.assertEqual(bot.detect_category("Google AI Pro 12M CDK V2"), "Gemini")
        self.assertEqual(bot.detect_category("AntiGravity Argon/Hydro 3M Solo FAM"), "Gemini")
        self.assertEqual(bot.detect_category("Gemini Plus 6 Months [No card]"), "Gemini")
        self.assertEqual(bot.detect_category("100$ API Claude 30D"), "Claude")

    def test_deduplicate_products_in_db(self):
        conn = sqlite3.connect(":memory:")
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE products (
                id INTEGER PRIMARY KEY,
                name TEXT,
                description TEXT,
                price INTEGER,
                supplier_price INTEGER,
                auto_fulfill INTEGER,
                active INTEGER,
                supplier TEXT,
                supplier_stock INTEGER,
                margin INTEGER,
                fixed_price INTEGER
            )
        """)
        cur.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, product_id INTEGER)")

        # Insert duplicate products: 1 auto-fulfill and 1 retail manual
        cur.execute("""
            INSERT INTO products VALUES (1, '100$ API Claude 30D', 'Short', 362, 250, 1, 1, 'default', 20, 45, 0)
        """)
        cur.execute("""
            INSERT INTO products VALUES (2, '100$ API Claude 30D', 'Detailed rich description for 100$ Claude', 362, 250, 0, 1, 'renqis_retail', 10, 45, 0)
        """)
        cur.execute("INSERT INTO orders VALUES (10, 2)")
        conn.commit()

        deleted = bot.deduplicate_products_in_db(conn)
        self.assertEqual(deleted, 1)

        # Verify only 1 product remains (canonical ID 1) with rich description copied
        remaining = cur.execute("SELECT id, name, description, supplier, auto_fulfill FROM products").fetchall()
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0][0], 1)
        self.assertEqual(remaining[0][2], "Detailed rich description for 100$ Claude")
        self.assertEqual(remaining[0][3], "default")
        self.assertEqual(remaining[0][4], 1)

        # Verify order FK updated from 2 to 1
        order = cur.execute("SELECT product_id FROM orders WHERE id=10").fetchone()
        self.assertEqual(order[0], 1)
        conn.close()

    def test_get_products_for_category_deduplication(self):
        # Setup temporary mock rows in bot.db
        orig_prods = bot.db.execute("SELECT * FROM products").fetchall()
        try:
            bot.db.execute("DELETE FROM products WHERE name LIKE 'Test Dup Item%'")
            bot.db.execute("""
                INSERT INTO products (name, price, category, active, auto_fulfill, supplier, supplier_stock)
                VALUES ('Test Dup Item', 500, 'Claude', 1, 1, 'default', 10)
            """)
            bot.db.execute("""
                INSERT INTO products (name, price, category, active, auto_fulfill, supplier, supplier_stock)
                VALUES ('Test Dup Item', 500, 'Claude', 1, 0, 'renqis_retail', 10)
            """)
            bot.db.commit()

            prods = bot.get_products_for_category("claude")
            dup_matches = [p for p in prods if p["name"] == "Test Dup Item"]
            # Deduplication should return exactly 1 instance, preferring default/auto_fulfill
            self.assertEqual(len(dup_matches), 1)
            self.assertEqual(dup_matches[0]["supplier"], "default")
            self.assertEqual(dup_matches[0]["auto_fulfill"], 1)
        finally:
            bot.db.execute("DELETE FROM products WHERE name LIKE 'Test Dup Item%'")
            bot.db.commit()

    async def test_admin_approve_order_with_direct_payload(self):
        pid = bot.db.execute("INSERT INTO products(name, price, active, auto_fulfill) VALUES('Direct Deliver Item', 1000, 1, 0)").lastrowid
        oid = bot.db.execute("INSERT INTO orders(user_id, product_id, product_name, price, status) VALUES(888111, ?, 'Direct Deliver Item', 1000, 'manual_pending')", (pid,)).lastrowid
        bot.db.commit()

        m = AsyncMock()
        m.from_user.id = 111222333
        m.text = f"/approve_{oid} https://setup.link/token123"
        m.bot = AsyncMock()

        await bot.admin_approve_order(m)
        self.assertTrue(m.answer.called)
        self.assertIn("approved and delivered", m.answer.call_args[0][0])
        m.bot.send_message.assert_called_once()
        self.assertIn("https://setup.link/token123", m.bot.send_message.call_args[0][1])

        # Verify order in DB
        o = bot.db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        self.assertEqual(o["status"], "completed")
        self.assertEqual(o["payload"], "https://setup.link/token123")

    async def test_onchain_manual_pending_unified_notification(self):
        pid = bot.db.execute("INSERT INTO products(name, price, active, auto_fulfill, delivery_type) VALUES('Retail Item Test', 800, 1, 0, 'manual')").lastrowid
        oid = bot.db.execute("INSERT INTO orders(user_id, product_id, product_name, price, payment_method, status) VALUES(5004324075, ?, 'Retail Item Test', 800, 'trc20', 'pending')", (pid,)).lastrowid
        bot.db.commit()

        mock_bot = AsyncMock()
        mock_chat = MagicMock()
        mock_chat.username = "Ominiknowette"
        mock_bot.get_chat.return_value = mock_chat

        with patch.object(bot, "CRYPTO_USDT_TRC20", "TX12345678901234567890123456789012"):
            with patch("bot.onchain.verify_trc20_usdt", new=AsyncMock(return_value=(True, "Verified", 8.00))):
                with patch.object(bot, "notify_admins", new=AsyncMock()) as mock_notify:
                    ok, res = await bot.check_and_fulfill_onchain(
                        oid=oid,
                        txid="88932434c51cb295911ccbbd6bc5422d87bf94839841930073745eb275d98a29",
                        uid=5004324075,
                        bot_instance=mock_bot
                    )
                    self.assertTrue(ok)
                    self.assertEqual(res, "MANUAL_PENDING")
                    # Exactly one notification to admins
                    self.assertEqual(mock_notify.call_count, 1)
                    notif_fn = mock_notify.call_args[0][1]
                    msg_text = notif_fn(111222333)
                    self.assertIn("🔔 <b>New Order Payment Verified!</b>", msg_text)
                    self.assertIn("@Ominiknowette", msg_text)
                    self.assertIn(f"Order:</b> #{oid}", msg_text)
                    self.assertIn(f"/approve_{oid}", msg_text)
                    self.assertIn(f"/reject_{oid}", msg_text)
                    self.assertIn("TxID / Sender:</b> <code>88932434c51cb", msg_text)

    async def test_buyqty_blocks_exceeding_supplier_stock(self):
        pid = bot.db.execute("INSERT INTO products(name, price, active, auto_fulfill, supplier_stock) VALUES('Low Stock Prod', 500, 1, 0, 2)").lastrowid
        bot.db.commit()

        c = AsyncMock()
        c.from_user.id = 123456
        c.data = f"buyqty:{pid}:5:shop"

        await bot.on_buy_qty(c)
        self.assertTrue(c.answer.called)
        self.assertIn("Only 2 unit(s) available in stock", c.answer.call_args[0][0])

    async def test_web_api_bachs_order_creation_returns_checkout_url(self):
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        from web_api import register_web_routes

        pid = bot.db.execute("INSERT INTO products(name, description, price, active, delivery_type) VALUES('Web Bachs Test', 'Desc', 1200, 1, 'manual')").lastrowid
        bot.db.commit()
        captured = {}

        async def fake_init_bachs(order_id, total, name, email, uid, qty, success_url_override=None, cancel_url_override=None):
            captured["success_url"] = success_url_override
            captured["cancel_url"] = cancel_url_override
            return True, {
                "checkout_id": "cs_web_bachs_123",
                "checkout_url": "https://checkout.bachs.io/c/cs_web_bachs_123",
                "status": "open",
                "amount": "12.00",
                "currency": "USD",
            }

        app = web.Application()
        with patch.dict(os.environ, {"CREDITLOG_BACKEND_SECRET": "test-web-secret", "WEB_SUCCESS_URL": "", "WEB_CANCEL_URL": "", "WEB_STORE_URL": "https://creditlog.com"}):
            register_web_routes(app, vars(bot))
            client = TestClient(TestServer(app))
            await client.start_server()
            try:
                with patch.object(bot, "initialize_bachs_transaction", side_effect=fake_init_bachs):
                    res = await client.post("/api/orders/create", headers={"X-CreditLog-Backend-Secret": "test-web-secret"}, json={
                        "productId": pid, "quantity": 1, "customerName": "Web Buyer",
                        "customerEmail": "webbuyer@example.com", "customerPhone": "+2348000000000",
                        "gateway": "bachs", "currency": "USD",
                    })
                data = await res.json()
                self.assertEqual(res.status, 201)
                self.assertEqual(data["order"]["checkoutUrl"], "https://checkout.bachs.io/c/cs_web_bachs_123")
                self.assertTrue(captured["success_url"].startswith("https://creditlog.com/success.html?orderId="))
                self.assertEqual(captured["cancel_url"], "https://creditlog.com/payment.html")
            finally:
                await client.close()
                bot.db.execute("DELETE FROM orders WHERE product_id=?", (pid,))
                bot.db.execute("DELETE FROM products WHERE id=?", (pid,))
                bot.db.commit()

    async def test_reseller_zero_stock_not_treated_as_none(self):
        client = ResellerClient(api_key="test_key")
        with patch.object(client, "_request", new=AsyncMock(return_value=[{"productId": "1", "name": "Zero Stock", "price": 5.0, "stock": 0}])):
            prods = await client.get_products()
        self.assertEqual(prods[0]["stock"], 0)
        with patch.object(client, "_request", new=AsyncMock(return_value={"product": {"productId": "1", "name": "Zero Stock", "price": 5.0, "stock": 0}})):
            prod = await client.get_product("1")
        self.assertEqual(prod["stock"], 0)

    async def test_sync_retail_catalog_details_does_not_overwrite_api_stock_or_price(self):
        import tempfile, json
        bot.db.execute("DELETE FROM products")
        bot.db.execute(
            "INSERT INTO products(name, description, price, supplier_product_id, supplier_price, auto_fulfill, active, category, supplier, supplier_stock, delivery_type, margin, fixed_price) "
            "VALUES('CapCut Pro Personal 1 Month', 'Short', 363, '90', 250, 1, 0, 'CapCut', 'default', 0, 'auto', 45, 0)"
        )
        bot.db.execute(
            "INSERT INTO products(name, description, price, supplier_product_id, supplier_price, auto_fulfill, active, category, supplier, supplier_stock, delivery_type, margin, fixed_price) "
            "VALUES('Canva Pro Admin (500 Invitations)', 'Short', 914, '405', 630, 1, 1, 'Design', 'default', 3, 'auto', 45, 0)"
        )
        bot.db.commit()

        from retail_catalog import sync_retail_catalog_details
        payload = {
            "capcutpropersonal1month": {"item_name": "CapCut Pro Personal 1 Month", "description": "Richer CapCut retail description text", "price_usd": 2.5, "stock": 10},
            "canvaproadmin500invitations": {"item_name": "Canva Pro Admin (500 Invitations)", "description": "Richer Canva retail description text", "price_usd": 7.0, "stock": 0},
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
            json.dump(payload, tf)
            tf_path = tf.name
        try:
            sync_retail_catalog_details(bot.db, json_path=tf_path)
        finally:
            if os.path.exists(tf_path):
                os.remove(tf_path)

        cap = bot.db.execute("SELECT active, supplier_stock, supplier_price, description FROM products WHERE supplier_product_id='90'").fetchone()
        canva = bot.db.execute("SELECT active, supplier_stock, supplier_price, description FROM products WHERE supplier_product_id='405'").fetchone()
        self.assertEqual((cap["active"], cap["supplier_stock"], cap["supplier_price"]), (0, 0, 250))
        self.assertEqual(cap["description"], "Richer CapCut retail description text")
        self.assertEqual((canva["active"], canva["supplier_stock"], canva["supplier_price"]), (1, 3, 630))
        self.assertEqual(canva["description"], "Richer Canva retail description text")

    async def test_checkout_and_web_api_block_when_live_supplier_stock_drops_to_zero(self):
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        from web_api import register_web_routes
        import crawl_retail_details

        bot.db.execute("DELETE FROM products")
        pid_retail = bot.db.execute(
            "INSERT INTO products(name, description, price, supplier_product_id, supplier_price, auto_fulfill, active, category, supplier, supplier_stock, delivery_type) "
            "VALUES('AntiGravity Argon/Hydrogen 3M FAM', 'Desc', 725, 'renqis_retail_1', 500, 0, 1, 'Gemini', 'renqis_retail', 10, 'manual')"
        ).lastrowid
        pid_api = bot.db.execute(
            "INSERT INTO products(name, description, price, supplier_product_id, supplier_price, auto_fulfill, active, category, supplier, supplier_stock, delivery_type) "
            "VALUES('ChatGPT Business CDK | Your Own Email', 'Desc', 2175, '456', 1500, 1, 1, 'ChatGPT', 'default', 10, 'auto')"
        ).lastrowid
        bot.db.commit()

        # 1. Retail checkout blocked when live supplier bot returns stock=0
        c = AsyncMock()
        c.from_user.id = 999
        c.data = f"buyqty:{pid_retail}:1:shop"
        c.message = AsyncMock()
        bot._live_stock_cache.clear() if hasattr(bot, "_live_stock_cache") else None
        with patch.object(crawl_retail_details, "check_live_retail_item_stock", new=AsyncMock(return_value={"in_stock": False, "stock": 0, "price_usd": 5.0})):
            await bot.on_buy_qty(c)
        self.assertTrue(c.answer.called)
        row_r = bot.db.execute("SELECT active, supplier_stock FROM products WHERE id=?", (pid_retail,)).fetchone()
        self.assertEqual((row_r["active"], row_r["supplier_stock"]), (0, 0))

        # 2. Payment screen & Web API blocked when Reseller API get_product returns stock=0
        mock_sup = AsyncMock()
        mock_sup.api_key = "live_key"
        mock_sup.get_product = AsyncMock(return_value={"id": "456", "name": "ChatGPT Business CDK", "price_cents": 1500, "price_usd": 15.0, "stock": 0})
        bot._live_stock_cache.clear() if hasattr(bot, "_live_stock_cache") else None
        app = web.Application()
        with patch.dict(os.environ, {"CREDITLOG_BACKEND_SECRET": "test-web-secret"}), \
             patch.object(bot.supplier_registry, "get", return_value=mock_sup):
            register_web_routes(app, vars(bot))
            client = TestClient(TestServer(app))
            await client.start_server()
            try:
                res = await client.post("/api/orders/create", headers={"X-CreditLog-Backend-Secret": "test-web-secret"}, json={
                    "productId": pid_api, "quantity": 1, "customerName": "Buyer",
                    "customerEmail": "buyer@example.com", "customerPhone": "+2348000000000",
                    "gateway": "bachs", "currency": "USD",
                })
                self.assertEqual(res.status, 409)
            finally:
                await client.close()
        row_a = bot.db.execute("SELECT active, supplier_stock FROM products WHERE id=?", (pid_api,)).fetchone()
        self.assertEqual((row_a["active"], row_a["supplier_stock"]), (0, 0))

    async def test_bulk_sale_pricing_tiers_floor_telegram_and_web_api(self):
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        from web_api import register_web_routes

        uid = 998899
        admin_id = 123456
        bot.ADMIN_IDS.add(admin_id)
        bot.db.execute("INSERT OR REPLACE INTO users(id, currency, lang) VALUES(?, 'USD', 'en')", (uid,))
        bot.db.execute("DELETE FROM products")
        bot.set_usd_ngn_rate(1500)

        # 1. Redeem-link product gets default 10+ (-$0.02), 20+ (-$0.04), 50+ (-$0.05) tiers
        pid_redeem = bot.db.execute(
            "INSERT INTO products(name, description, price, supplier_product_id, supplier_price, auto_fulfill, active, category, supplier, supplier_stock, delivery_type) "
            "VALUES('ElevenLabs Redeem 131K Credits', 'Redeem link', 435, '292', 300, 1, 1, 'ElevenLabs', 'default', 60, 'auto')"
        ).lastrowid
        # 2. Redeem-link product with finite stock=31 hides 50 qty button
        pid_redeem_31 = bot.db.execute(
            "INSERT INTO products(name, description, price, supplier_product_id, supplier_price, auto_fulfill, active, category, supplier, supplier_stock, delivery_type) "
            "VALUES('MiniMax Redeem 131K', 'Redeem link', 377, '344', 260, 1, 1, 'AI Tools', 'default', 31, 'auto')"
        ).lastrowid
        # 3. Tight-margin redeem-link product clamped cleanly at supplier_price wholesale floor ($1.00 = 100c)
        pid_tight = bot.db.execute(
            "INSERT INTO products(name, description, price, supplier_product_id, supplier_price, auto_fulfill, active, category, supplier, supplier_stock, delivery_type) "
            "VALUES('Tight Margin Redeem Link', 'Tight floor test', 102, '999', 100, 1, 1, 'AI Tools', 'default', 80, 'auto')"
        ).lastrowid
        # 4. Non-redeem product (including 'LinkedIn') must NOT get bulk tiers or 'Buy more & save'
        pid_normal = bot.db.execute(
            "INSERT INTO products(name, description, price, supplier_product_id, supplier_price, auto_fulfill, active, category, supplier, supplier_stock, delivery_type) "
            "VALUES('LinkedIn Career 3M', 'Career plan', 145, '38', 100, 1, 1, 'Social', 'default', 50, 'auto')"
        ).lastrowid
        bot.db.commit()

        p_redeem = bot.db.execute("SELECT * FROM products WHERE id=?", (pid_redeem,)).fetchone()
        p_redeem_31 = bot.db.execute("SELECT * FROM products WHERE id=?", (pid_redeem_31,)).fetchone()
        p_tight = bot.db.execute("SELECT * FROM products WHERE id=?", (pid_tight,)).fetchone()
        p_normal = bot.db.execute("SELECT * FROM products WHERE id=?", (pid_normal,)).fetchone()

        # Verify wholesale floor & per-tier math
        calc_10 = bot.calculate_bulk_order_price(p_redeem, 10)
        self.assertEqual((calc_10["unit_cents"], calc_10["total_cents"], calc_10["discount_total_cents"]), (433, 4330, 20))
        calc_20 = bot.calculate_bulk_order_price(p_redeem, 20)
        self.assertEqual((calc_20["unit_cents"], calc_20["total_cents"], calc_20["discount_total_cents"]), (431, 8620, 80))
        calc_50 = bot.calculate_bulk_order_price(p_redeem, 50)
        self.assertEqual((calc_50["unit_cents"], calc_50["total_cents"], calc_50["discount_total_cents"]), (430, 21500, 250))

        # Cost floor prevents 102c - 5c = 97c (< 100c wholesale cost)
        calc_tight_50 = bot.calculate_bulk_order_price(p_tight, 50)
        self.assertEqual((calc_tight_50["unit_cents"], calc_tight_50["total_cents"], calc_tight_50["discount_total_cents"]), (100, 5000, 100))

        # Normal/LinkedIn product has zero bulk discount and hides 'Buy more & save'
        calc_norm_50 = bot.calculate_bulk_order_price(p_normal, 50)
        self.assertEqual((calc_norm_50["unit_cents"], calc_norm_50["total_cents"], calc_norm_50["discount_total_cents"]), (145, 7250, 0))
        norm_summary, _ = bot.render_order_summary(uid, p_normal, 20, "shop")
        self.assertNotIn("Buy more", norm_summary)

        # Product card qty buttons include 20 & 50 when stock=60, only 20 when stock=31, and only 1/5/10 on non-redeem
        card_60, kb_60 = bot.render_product_card(uid, p_redeem, "shop")
        btns_60 = [b.text for row in kb_60.inline_keyboard for b in row]
        for q_lbl in ("1", "5", "10", "20", "50"):
            self.assertIn(q_lbl, btns_60)
        self.assertIn("10+", card_60)

        _, kb_31 = bot.render_product_card(uid, p_redeem_31, "shop")
        btns_31 = [b.text for row in kb_31.inline_keyboard for b in row]
        for q_lbl in ("1", "5", "10", "20"):
            self.assertIn(q_lbl, btns_31)
        self.assertNotIn("50", btns_31)

        _, kb_norm = bot.render_product_card(uid, p_normal, "shop")
        btns_norm = [b.text for row in kb_norm.inline_keyboard for b in row]
        self.assertNotIn("20", btns_norm)
        self.assertNotIn("50", btns_norm)

        # Telegram summary, fiat methods, and payment order creation all charge exact discounted total
        summary_20, _ = bot.render_order_summary(uid, p_redeem, 20, "shop")
        self.assertIn("$86.20 USDT", summary_20)
        self.assertIn("Buy more &amp; save:", summary_20)

        with patch.object(bot, "is_bank_configured", return_value=True), \
             patch.object(bot, "get_bank_accounts", return_value=[{"bank_name": "OPay", "account_number": "1234567890", "account_name": "CreditLog"}]), \
             patch.object(bot, "is_bachs_configured", return_value=False):
            _, fiat_kb = bot.render_fiat_payment_methods(uid, p_redeem, 20, "shop")
        fiat_text = " ".join(b.text for row in fiat_kb.inline_keyboard for b in row)
        self.assertIn(f"₦{round(86.20 * 1500):,}", fiat_text)

        c_pay = AsyncMock()
        c_pay.from_user.id = uid
        c_pay.data = f"pay_opt:binance:{pid_redeem}:20:shop"
        c_pay.answer = AsyncMock()
        c_pay.message = AsyncMock()
        bot._live_stock_cache.clear() if hasattr(bot, "_live_stock_cache") else None
        mock_sup = AsyncMock()
        mock_sup.api_key = "live_key"
        mock_sup.get_product = AsyncMock(return_value={"id": "292", "name": "ElevenLabs Redeem 131K Credits", "price_cents": 300, "price_usd": 3.0, "stock": 60})
        with patch.object(bot.supplier_registry, "get", return_value=mock_sup), \
             patch.object(bot, "edit", new=AsyncMock()):
            await bot.on_pay_option_selected(c_pay)
        ord_tg = bot.db.execute("SELECT price, quantity FROM orders WHERE product_id=? ORDER BY id DESC LIMIT 1", (pid_redeem,)).fetchone()
        self.assertEqual((ord_tg["price"], ord_tg["quantity"]), (8620, 20))

        # Admin /setbulk supports % off (and respects cost floor) & /delbulk disables defaults cleanly
        m_adm = AsyncMock()
        m_adm.from_user.id = admin_id
        cmd_pct = AsyncMock()
        cmd_pct.args = f"{pid_redeem} 10:10% 20:50%"
        await bot.admin_set_bulk(m_adm, cmd_pct)
        p_redeem_pct = bot.db.execute("SELECT * FROM products WHERE id=?", (pid_redeem,)).fetchone()
        # 10% off 435 = 392c (>= 300c); 50% off 435 = 218c -> clamped at 300c wholesale cost
        self.assertEqual(bot.calculate_bulk_order_price(p_redeem_pct, 10)["unit_cents"], 392)
        self.assertEqual(bot.calculate_bulk_order_price(p_redeem_pct, 20)["unit_cents"], 300)

        # Web API /api/products/{id}, /api/orders/quote, and /api/orders/create stay in sync
        app = web.Application()
        with patch.dict(os.environ, {"CREDITLOG_BACKEND_SECRET": "test-web-secret"}), \
             patch.object(bot.supplier_registry, "get", return_value=mock_sup):
            register_web_routes(app, vars(bot))
            client = TestClient(TestServer(app))
            await client.start_server()
            try:
                res_prod = await client.get(f"/api/products/{pid_redeem}", headers={"X-CreditLog-Backend-Secret": "test-web-secret"})
                d_prod = await res_prod.json()
                self.assertEqual(res_prod.status, 200)
                self.assertEqual([t["minQty"] for t in d_prod["data"]["bulkTiers"]], [10, 20])

                res_quote = await client.post("/api/orders/quote", headers={"X-CreditLog-Backend-Secret": "test-web-secret"}, json={
                    "productId": pid_redeem, "quantity": 10, "currency": "USD"
                })
                d_quote = await res_quote.json()
                self.assertEqual(res_quote.status, 200)
                self.assertEqual(d_quote["unitPriceUsd"], 3.92)
                self.assertEqual(d_quote["totalUsd"], 39.20)
                self.assertTrue(d_quote["bulkDiscountApplied"])

                res_ord = await client.post("/api/orders/create", headers={"X-CreditLog-Backend-Secret": "test-web-secret"}, json={
                    "productId": pid_redeem, "quantity": 10, "customerName": "Bulk Buyer",
                    "customerEmail": "bulk@example.com", "customerPhone": "+2348000000000",
                    "gateway": "binance", "currency": "USD",
                })
                d_ord = await res_ord.json()
                self.assertEqual(res_ord.status, 201)
                self.assertEqual(d_ord["order"]["totalUsd"], 39.20)
            finally:
                await client.close()

        # /delbulk permanently removes bulk discount even on a redeem-link SKU
        cmd_delb = AsyncMock()
        cmd_delb.args = str(pid_redeem)
        await bot.admin_del_bulk(m_adm, cmd_delb)
        p_redeem_cleared = bot.db.execute("SELECT * FROM products WHERE id=?", (pid_redeem,)).fetchone()
        self.assertEqual(bot.get_product_bulk_tiers(p_redeem_cleared), [])
        self.assertEqual(bot.calculate_bulk_order_price(p_redeem_cleared, 50)["total_cents"], 435 * 50)

    async def test_full_crawl_and_sync_prune_stale_cache_and_hide_delisted_skus(self):
        import tempfile, json
        import crawl_retail_details
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        from web_api import register_web_routes

        uid = 998901
        bot.db.execute("INSERT OR REPLACE INTO users(id, currency, lang) VALUES(?, 'USD', 'en')", (uid,))
        bot.db.execute("DELETE FROM orders")
        bot.db.execute("DELETE FROM products")

        # Live retail SKU (will be seen)
        pid_live_retail = bot.db.execute(
            "INSERT INTO products(name, description, price, supplier_product_id, supplier_price, auto_fulfill, active, category, supplier, supplier_stock, delivery_type) "
            "VALUES('Live Retail Tool', 'Desc', 435, 'renqis_retail_liveretailtool', 300, 0, 1, 'AI Tools', 'renqis_retail', 5, 'manual')"
        ).lastrowid
        # Stale retail SKU with NO orders -> must be deleted
        pid_stale_no_orders = bot.db.execute(
            "INSERT INTO products(name, description, price, supplier_product_id, supplier_price, auto_fulfill, active, category, supplier, supplier_stock, delivery_type) "
            "VALUES('Old Removed SKU', 'Old', 500, 'renqis_retail_oldremovedsku', 350, 0, 0, 'AI Tools', 'renqis_retail', 0, 'manual')"
        ).lastrowid
        # Stale retail SKU WITH historical order -> must be preserved in DB with delisted=1, hidden from shop
        pid_stale_with_order = bot.db.execute(
            "INSERT INTO products(name, description, price, supplier_product_id, supplier_price, auto_fulfill, active, category, supplier, supplier_stock, delivery_type) "
            "VALUES('Legacy Ordered SKU', 'Old', 500, 'renqis_retail_legacyorderedsku', 350, 0, 1, 'AI Tools', 'renqis_retail', 5, 'manual')"
        ).lastrowid
        bot.db.execute(
            "INSERT INTO orders(user_id, product_id, product_name, price, status) VALUES(?, ?, 'Legacy Ordered SKU', 500, 'completed')",
            (uid, pid_stale_with_order),
        )
        # API SKU still in feed (out of stock = 0 -> kept visible with delisted=0)
        pid_api_oos = bot.db.execute(
            "INSERT INTO products(name, description, price, supplier_product_id, supplier_price, auto_fulfill, active, category, supplier, supplier_stock, delivery_type) "
            "VALUES('ChatGPT Go 1M', 'OOS API item', 609, '200', 420, 1, 0, 'ChatGPT', 'default', 0, 'auto')"
        ).lastrowid
        # Delisted API SKU with NO orders and NOT on retail bot -> deleted on full API sync
        pid_api_dead = bot.db.execute(
            "INSERT INTO products(name, description, price, supplier_product_id, supplier_price, auto_fulfill, active, category, supplier, supplier_stock, delivery_type) "
            "VALUES('Deleted API Item', 'Dead', 300, '9999', 200, 1, 1, 'AI Tools', 'default', 5, 'auto')"
        ).lastrowid
        bot.db.commit()

        # Simulate stale keys inside details_cache alongside the live key
        details_cache = {
            "liveretailtool": {"item_name": "Live Retail Tool", "price_usd": 3.0, "stock": 5, "page": "1/20"},
            "oldremovedsku": {"item_name": "Old Removed SKU", "price_usd": 3.5, "stock": 0, "page": "14/19"},
            "legacyorderedsku": {"item_name": "Legacy Ordered SKU", "price_usd": 3.5, "stock": 0, "page": "2/19"},
        }
        seen_cache_keys = {"liveretailtool"}
        seen_norms = {"liveretailtool", "chatgptgo1m"}
        seen_db_ids = {pid_live_retail, pid_api_oos}

        crawl_retail_details.prune_stale_retail_catalog(
            details_cache, seen_cache_keys, seen_norms, seen_db_ids, conn=bot.db, min_seen=1
        )
        self.assertEqual(set(details_cache.keys()), {"liveretailtool"})
        self.assertIsNone(bot.db.execute("SELECT id FROM products WHERE id=?", (pid_stale_no_orders,)).fetchone())
        legacy_row = bot.db.execute("SELECT active, supplier_stock, delisted FROM products WHERE id=?", (pid_stale_with_order,)).fetchone()
        self.assertEqual((legacy_row["active"], legacy_row["supplier_stock"], legacy_row["delisted"]), (0, 0, 1))

        # Full API sync (>= 20 items) deletes dead API SKU without orders while keeping live OOS API SKU
        live_feed = [{"id": "200", "name": "ChatGPT Go 1M", "description": "OOS API item", "price_cents": 420, "stock": 0}] + [
            {"id": str(300 + i), "name": f"Filler API {i}", "description": "Desc", "price_cents": 200, "stock": 1}
            for i in range(25)
        ]
        mock_sup = AsyncMock()
        mock_sup.api_key = "test_key"
        mock_sup.get_products = AsyncMock(return_value=live_feed)
        with patch.object(bot.supplier_registry, "get", return_value=mock_sup), \
             patch.object(bot.supplier_registry, "list_suppliers", return_value={"default": mock_sup}), \
             patch("retail_catalog.sync_retail_catalog_details", return_value=(0, 0)):
            await bot.perform_supplier_sync(target_suppliers=["default"], markup=45)

        self.assertIsNone(bot.db.execute("SELECT id FROM products WHERE name='Deleted API Item'").fetchone())
        oos_row = bot.db.execute("SELECT id, active, supplier_stock, delisted FROM products WHERE supplier_product_id='200'").fetchone()
        self.assertIsNotNone(oos_row)
        self.assertEqual((oos_row["active"], oos_row["supplier_stock"], oos_row["delisted"]), (0, 0, 0))
        legacy_row2 = bot.db.execute("SELECT id, active, delisted FROM products WHERE name='Legacy Ordered SKU'").fetchone()
        self.assertIsNotNone(legacy_row2)
        self.assertEqual((legacy_row2["active"], legacy_row2["delisted"]), (0, 1))
        legacy_id_now = legacy_row2["id"]

        # Buyer views (All items page 1 & page 2, category, Web API) hide delisted=1 SKU but keep live OOS SKU
        c = AsyncMock()
        c.from_user.id = uid
        with patch.object(bot, "edit", new=AsyncMock()) as mock_edit:
            c.data = "allprods:1:0"
            await bot.on_all_prods(c)
            p1_btns = [b.text for row in mock_edit.call_args[0][2].inline_keyboard for b in row]
            c.data = "allprods:2:0"
            await bot.on_all_prods(c)
            p2_btns = [b.text for row in mock_edit.call_args[0][2].inline_keyboard for b in row]
            self.assertFalse(any("Legacy Ordered SKU" in t for t in p1_btns + p2_btns))
            self.assertTrue(any("ChatGPT Go 1M" in t for t in p2_btns))

        chatgpt_prods = bot.get_products_for_category("chatgpt")
        self.assertTrue(any(p["name"] == "ChatGPT Go 1M" for p in chatgpt_prods))

        ai_prods = bot.get_products_for_category("ai_tools")
        self.assertFalse(any(p["id"] == legacy_id_now for p in ai_prods))

        app = web.Application()
        with patch.dict(os.environ, {"CREDITLOG_BACKEND_SECRET": "test-web-secret"}):
            register_web_routes(app, vars(bot))
            client = TestClient(TestServer(app))
            await client.start_server()
            try:
                res = await client.get("/api/products", headers={"X-CreditLog-Backend-Secret": "test-web-secret"})
                data = await res.json()
                self.assertEqual(res.status, 200)
                self.assertFalse(any(item["botProductId"] == legacy_id_now for item in data.get("data", [])))
            finally:
                await client.close()

    async def test_web_api_phone_validation_international_e164_per_country(self):
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        from web_api import register_web_routes

        pid = bot.db.execute(
            "INSERT INTO products(name, description, price, active, delivery_type) VALUES('Phone Check Item', 'Desc', 1000, 1, 'manual')"
        ).lastrowid
        bot.db.commit()
        app = web.Application()
        with patch.dict(os.environ, {"CREDITLOG_BACKEND_SECRET": "test-web-secret"}):
            register_web_routes(app, vars(bot))
            client = TestClient(TestServer(app))
            await client.start_server()
            try:
                base = {
                    "productId": pid, "quantity": 1, "customerName": "Phone Buyer",
                    "customerEmail": "phonebuyer@example.com", "gateway": "binance", "currency": "USD",
                }
                for bad in (
                    "", "08000000000", "2348000000000", "+034800000000",
                    "+2341234", "+234801234567899", "+234800abc000",
                    "+99912345678", "+2341000000000", "+447700900077",
                ):
                    res = await client.post("/api/orders/create", headers={"X-CreditLog-Backend-Secret": "test-web-secret"}, json={**base, "customerPhone": bad})
                    self.assertEqual(res.status, 422, f"Expected 422 for phone {bad!r}")

                wa_bad = await client.post("/api/orders/create", headers={"X-CreditLog-Backend-Secret": "test-web-secret"}, json={
                    **base, "customerPhone": "+2348012345678", "deliveryChannel": "WhatsApp", "deliveryContact": "2348001112222",
                })
                self.assertEqual(wa_bad.status, 422)

                for raw_phone, raw_wa, expected_phone, expected_wa in (
                    ("+234 800-000-0000", "+234 800-111-2222", "+2348000000000", "+2348001112222"),
                    ("+44 7712 345678", "+1 (415) 555-2671", "+447712345678", "+14155552671"),
                    ("+62 812-3456-78901", "+49 1512 3456789", "+62812345678901", "+4915123456789"),
                ):
                    good = await client.post("/api/orders/create", headers={"X-CreditLog-Backend-Secret": "test-web-secret"}, json={
                        **base, "customerPhone": raw_phone, "deliveryChannel": "WhatsApp", "deliveryContact": raw_wa,
                    })
                    self.assertEqual(good.status, 201, f"Expected 201 for {raw_phone!r} / {raw_wa!r}")
                    data = await good.json()
                    self.assertEqual(data["order"]["customerPhone"], expected_phone)
                    self.assertEqual(data["order"]["deliveryContact"], expected_wa)
            finally:
                await client.close()
                bot.db.execute("DELETE FROM orders WHERE product_id=?", (pid,))
                bot.db.execute("DELETE FROM products WHERE id=?", (pid,))
                bot.db.commit()

    async def test_web_api_full_bot_and_reseller_settings_management(self):
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        from web_api import register_web_routes

        pid = bot.db.execute(
            "INSERT INTO products(name, description, price, active, delivery_type) VALUES('Bulk Settings Test SKU', 'Desc', 2000, 1, 'manual')"
        ).lastrowid
        bot.db.commit()

        saved_keys = [
            "profit_margin", "usd_ngn_rate", "bachs_enabled", "bachs_base_url",
            "bachs_currency", "bachs_callback_url", "bachs_api_key", "fsub_channels",
            "fsub_enabled", "fsub_check_admin", "fulfillment_mode", "featured_products",
            "broadcaster_enabled", "low_stock", "auto_crawler_enabled",
            "crawler_interval_minutes", "binance_pay_id", "crypto_usdt_trc20",
            "crypto_usdt_bep20", "support_url", "channel_url", "web_price_tiers",
            "web_category_multipliers", "web_product_overrides",
            "web_low_balance_threshold",
        ]
        prev_settings = {k: bot.get_setting(k, None) for k in saved_keys}
        prev_banks = bot.get_bank_accounts()
        prev_globals = (
            bot.BINANCE_PAY_ID, bot.CRYPTO_USDT_TRC20, bot.CRYPTO_USDT_BEP20,
            bot.SUPPORT_URL, bot.CHANNEL_URL, bot.LOW_STOCK,
        )

        app = web.Application()
        env = {
            "CREDITLOG_BACKEND_SECRET": "test-web-secret",
            "WEB_ADMIN_USERNAME": "owner@creditlog.test",
            "WEB_ADMIN_PASSWORD": "StrongOwnerPassword123",
        }
        with patch.dict(os.environ, env):
            register_web_routes(app, vars(bot))
            client = TestClient(TestServer(app))
            await client.start_server()
            try:
                sec = {"X-CreditLog-Backend-Secret": "test-web-secret"}
                login_res = await client.post("/api/admin/login", headers=sec, json={
                    "username": "owner@creditlog.test", "password": "StrongOwnerPassword123",
                })
                self.assertEqual(login_res.status, 200)
                token = (await login_res.json())["token"]
                auth = {**sec, "Authorization": f"Bearer {token}"}

                # Store, payments, and bot automation settings round-trip
                post_settings = await client.post("/api/admin/settings", headers=auth, json={
                    "fulfillment_mode": "manual",
                    "low_stock": 9,
                    "support_url": "https://t.me/test_support_desk",
                    "channel_url": "https://t.me/test_channel_feed",
                    "binance_pay_id": "99887766",
                    "crypto_usdt_trc20": "TTestWallet123",
                    "crypto_usdt_bep20": "0xTestBep20",
                    "bachs_enabled": True,
                    "bachs_api_key": "sk_test_keep_me",
                    "bachs_currency": "NGN",
                    "fsub_enabled": True,
                    "fsub_check_admin": True,
                    "fsub_channels": "@chan1,@chan2",
                    "broadcaster_enabled": False,
                    "auto_crawler_enabled": False,
                    "crawler_interval_minutes": 90,
                    "bankAccounts": [{"bank_name": "OPay", "account_number": "1234567890", "account_name": "CreditLog Ltd"}],
                })
                self.assertEqual(post_settings.status, 200)
                s_body = (await post_settings.json())["settings"]
                self.assertEqual(s_body["fulfillment_mode"], "manual")
                self.assertEqual(s_body["low_stock"], 9)
                self.assertEqual(s_body["binancePayId"], "99887766")
                self.assertEqual(s_body["cryptoUsdtTrc20"], "TTestWallet123")
                self.assertEqual(s_body["auto_crawler_enabled"], "0")
                self.assertEqual(s_body["crawler_interval_minutes"], 90)
                self.assertEqual(s_body["fsub_check_admin"], "1")
                self.assertEqual(len(s_body["bankAccounts"]), 1)
                self.assertEqual(bot.BINANCE_PAY_ID, "99887766")
                self.assertEqual(bot.LOW_STOCK, 9)

                # Blank bachs_api_key must not overwrite existing secret unless clear flag is sent
                keep_res = await client.post("/api/admin/settings", headers=auth, json={"bachs_api_key": ""})
                self.assertEqual(keep_res.status, 200)
                self.assertEqual(bot.get_bachs_key(), "sk_test_keep_me")
                clear_res = await client.post("/api/admin/settings", headers=auth, json={"clear_bachs_api_key": True})
                self.assertEqual(clear_res.status, 200)
                self.assertEqual(bot.get_setting("bachs_api_key", ""), "")

                # Reseller tiers, multipliers, overrides persistence
                res_post = await client.post("/api/admin/reseller/settings", headers=auth, json={
                    "markupPercent": 35,
                    "usdToNgnRate": 1620,
                    "lowBalanceThreshold": 12.5,
                    "autoFulfill": False,
                    "priceTiers": [{"id": "tier_1", "label": "Micro", "min": 0, "max": 5, "multiplier": 2.2}],
                    "categoryMultipliers": {"ai": 1.85, "gaming": 1.45},
                    "productOverrides": {str(pid): 1.95},
                })
                self.assertEqual(res_post.status, 200)
                with patch.object(bot.supplier_registry, "get_all_balances", new=AsyncMock(return_value={"default": {"balance": 100.0, "currency": "USD"}})):
                    res_get = await client.get("/api/admin/reseller/status", headers=auth)
                self.assertEqual(res_get.status, 200)
                rs = (await res_get.json())["settings"]
                self.assertEqual(rs["lowBalanceThreshold"], 12.5)
                self.assertFalse(rs["autoFulfill"])
                self.assertEqual(rs["priceTiers"][0]["label"], "Micro")
                self.assertEqual(rs["categoryMultipliers"]["ai"], 1.85)
                self.assertEqual(rs["productOverrides"][str(pid)], 1.95)

                # Category with guideText + reload_categories
                cat_res = await client.post("/api/admin/categories", headers=auth, json={
                    "key": "guide_test_cat", "name": "Guide Test", "icon": "📘", "sortOrder": 99,
                    "guideText": "Instant redeem instructions for buyers.",
                })
                self.assertEqual(cat_res.status, 200)
                cats = (await cat_res.json())["categories"]
                match_cat = next(c for c in cats if c["key"] == "guide_test_cat")
                self.assertEqual(match_cat["guideText"], "Instant redeem instructions for buyers.")
                self.assertTrue(any(c[0] == "guide_test_cat" for c in bot.CATEGORIES))
                cat_del = await client.delete("/api/admin/categories?key=guide_test_cat", headers=auth)
                self.assertEqual(cat_del.status, 200)

                # Custom brand emojis CRUD
                em_post = await client.post("/api/admin/emojis", headers=auth, json={"key": "testbrand", "emojiId": "5368324170671202286"})
                self.assertEqual(em_post.status, 200)
                self.assertTrue(any(e["key"] == "testbrand" for e in (await em_post.json())["emojis"]))
                em_del = await client.delete("/api/admin/emojis?key=testbrand", headers=auth)
                self.assertEqual(em_del.status, 200)

                # Bulk discount tiers CRUD
                bulk_post = await client.post("/api/admin/bulk-tiers", headers=auth, json={"productId": pid, "spec": "10:-$0.05 20:10%"})
                self.assertEqual(bulk_post.status, 200)
                b_item = (await bulk_post.json())["item"]
                self.assertEqual(len(b_item["tiers"]), 2)
                bulk_del = await client.delete(f"/api/admin/bulk-tiers?productId={pid}", headers=auth)
                self.assertEqual(bulk_del.status, 200)

                # RBAC + Export checks
                usr_post = await client.post("/api/admin/users", headers=auth, json={
                    "username": "mgr@creditlog.test", "password": "ManagerPassword123", "role": "manager",
                })
                self.assertEqual(usr_post.status, 200)
                mgr_login = await client.post("/api/admin/login", headers=sec, json={
                    "username": "mgr@creditlog.test", "password": "ManagerPassword123",
                })
                mgr_auth = {**sec, "Authorization": f"Bearer {(await mgr_login.json())['token']}"}
                self.assertEqual((await client.get("/api/admin/users", headers=mgr_auth)).status, 403)
                csv_res = await client.get("/api/admin/export/products.csv", headers=auth)
                self.assertEqual(csv_res.status, 200)
                self.assertIn("Bulk Settings Test SKU", await csv_res.text())
            finally:
                await client.close()
                bot.db.execute("DELETE FROM products WHERE id=?", (pid,))
                bot.db.execute("DELETE FROM web_admins WHERE lower(username) IN ('owner@creditlog.test','mgr@creditlog.test')")
                bot.db.execute("DELETE FROM categories WHERE key='guide_test_cat'")
                bot.db.execute("DELETE FROM custom_emojis WHERE key='testbrand'")
                for k, old in prev_settings.items():
                    if old is None:
                        bot.db.execute("DELETE FROM settings WHERE key=?", (k,))
                    else:
                        bot.set_setting(k, old)
                bot.save_bank_accounts(prev_banks)
                (bot.BINANCE_PAY_ID, bot.CRYPTO_USDT_TRC20, bot.CRYPTO_USDT_BEP20,
                 bot.SUPPORT_URL, bot.CHANNEL_URL, bot.LOW_STOCK) = prev_globals
                bot.reload_categories()
                bot.db.commit()


if __name__ == "__main__":
    unittest.main()


