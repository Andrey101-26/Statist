import sqlite3
import tempfile
import unittest
from pathlib import Path

from allocation import Planner
from catalogs import import_catalog, parse_csv
from store import DomainError, Store


class AllocationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'plan.sqlite3')
        with self.store.connection(write=True) as db:
            db.execute("INSERT INTO warehouses(name) VALUES('Склад')")
            db.executemany('INSERT INTO products(name,unit) VALUES(?,?)', [('Одеяло', 'шт.'), ('Вода', 'бут.')])
        self.store.receive(1, 'Модельный сбор', {1: 20, 2: 5}, 'receipt')
        self.one = self.store.create_request(1, 'Пункт А', {1: 15}, 'a', priority=1)
        self.two = self.store.create_request(1, 'Пункт Б', {1: 15}, 'b', priority=3)
        self.planner = Planner(self.store)

    def tearDown(self):
        self.tmp.cleanup()

    def grants(self, strategy):
        plan = self.planner.preview(1, strategy, 'coordinator')
        return plan, {r['request_id']: r['grant'] for r in plan['rows']}

    def test_strategies_explain_different_grants_without_changing_stock(self):
        before = self.store.inventory()
        self.assertEqual(self.grants('fifo')[1], {self.one: 15, self.two: 5})
        self.assertEqual(self.grants('priority')[1], {self.one: 5, self.two: 15})
        self.assertEqual(self.grants('proportional')[1], {self.one: 10, self.two: 10})
        self.assertEqual(self.store.inventory(), before)

    def test_integer_remainder_is_conserved(self):
        third = self.store.create_request(1, 'Пункт В', {1: 15}, 'c')
        grants = self.grants('proportional')[1]
        self.assertEqual(grants, {self.one: 7, self.two: 7, third: 6})
        self.assertEqual(sum(grants.values()), 20)

    def test_partial_delivery_can_be_completed_after_replenishment(self):
        plan, _ = self.grants('fifo')
        self.assertEqual(self.planner.confirm(plan['token'], 'coordinator'), 2)
        self.assertEqual(self.store.request(self.two)['label'], 'Частичный резерв')
        self.store.transition(self.two, 'issue', actor='worker')
        request = self.store.request(self.two)
        self.assertEqual((request['issued'], request['remaining'], request['reserved']), (5, 10, 0))
        self.assertEqual(request['label'], 'Частично передана')
        before = self.store.inventory()
        with self.assertRaises(DomainError):
            self.store.transition(self.two, 'issue')
        self.assertEqual(self.store.inventory(), before)
        self.store.receive(1, 'Следующий сбор', {1: 10}, 'receipt-2')
        self.store.transition(self.two, 'reserve')
        self.store.transition(self.two, 'issue')
        request = self.store.request(self.two)
        self.assertEqual(request['status'], 'issued')
        self.assertEqual(request['issued'], 15)
        self.assertEqual(len(request['dispatches']), 2)
        self.assertEqual(self.store.query('SELECT SUM(-quantity) AS n FROM movements WHERE request_id=?',
                                          (self.two,))[0]['n'], 15)

    def test_cancel_keeps_actual_deliveries_and_releases_reserve(self):
        plan, _ = self.grants('fifo')
        self.planner.confirm(plan['token'], 'coordinator')
        self.store.transition(self.two, 'issue')
        self.store.receive(1, 'Сбор', {1: 10}, 'next')
        self.store.transition(self.two, 'reserve')
        self.store.transition(self.two, 'cancel')
        r = self.store.request(self.two)
        self.assertEqual((r['issued'], r['reserved']), (5, 0))
        self.assertEqual(r['label'], 'Отменена (часть передана)')

    def test_stale_foreign_expired_and_repeated_plans_do_not_change_stock(self):
        plan, _ = self.grants('fifo')
        before = self.store.inventory()
        with self.assertRaises(DomainError):
            self.planner.confirm(plan['token'], 'different-user')
        self.assertEqual(self.store.inventory(), before)
        self.store.receive(1, 'Сбор', {1: 1}, 'new')
        before = self.store.inventory()
        with self.assertRaisesRegex(DomainError, 'изменились'):
            self.planner.confirm(plan['token'], 'coordinator')
        self.assertEqual(self.store.inventory(), before)
        plan, _ = self.grants('fifo')
        with self.store.connection(write=True) as db:
            db.execute('UPDATE allocation_plans SET expires=0 WHERE token=?', (plan['token'],))
        with self.assertRaises(DomainError):
            self.planner.confirm(plan['token'], 'coordinator')
        plan, _ = self.grants('fifo')
        self.planner.confirm(plan['token'], 'coordinator')
        before = self.store.inventory()
        with self.assertRaises(DomainError):
            self.planner.confirm(plan['token'], 'coordinator')
        self.assertEqual(self.store.inventory(), before)

    def test_existing_reserves_are_not_reallocated_and_units_are_independent(self):
        self.store.transition(self.one, 'reserve')
        third = self.store.create_request(1, 'Пункт В', {2: 10}, 'water')
        plan, grants = self.grants('fifo')
        self.assertEqual(grants, {self.two: 5, third: 5})
        self.planner.confirm(plan['token'], 'coordinator')
        self.assertEqual(self.store.request(self.one)['reserved'], 15)
        self.assertTrue(all(r['available'] >= 0 for r in self.store.inventory()))

    def test_safe_unit_aliases_but_no_unit_or_product_guessing(self):
        rows = parse_csv('Наименование;Единица\n  ОДЕЯЛО  ;штук\n'.encode(), 'products')
        self.assertEqual(import_catalog(self.store, 'products', rows, 'coordinator'), (0, 1))
        with self.assertRaises(DomainError):
            import_catalog(self.store, 'products', [('Новый', 'шт.'), ('Одеяло', 'коробка')], 'coordinator')
        self.assertEqual(len(self.store.catalog('products')), 2)
        import_catalog(self.store, 'products', [('Сайра', 'банка'), ('Консервы рыбные', 'бан.')], 'coordinator')
        self.assertEqual(len(self.store.catalog('products')), 4)
        with self.assertRaisesRegex(DomainError, 'повторяется'):
            parse_csv('Наименование;Единица\nОдеяло;шт\n ОДЕЯЛО ;шт.\n'.encode(), 'products')
        with self.assertRaises(DomainError):
            parse_csv(b'"unfinished', 'products')


class LegacyMigrationTests(unittest.TestCase):
    def test_old_reserve_delivery_and_balances_survive_repeated_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'old.sqlite3'
            db = sqlite3.connect(path)
            db.executescript('''
                CREATE TABLE warehouses(id INTEGER PRIMARY KEY,name TEXT UNIQUE);
                CREATE TABLE products(id INTEGER PRIMARY KEY,name TEXT UNIQUE,unit TEXT);
                CREATE TABLE requests(id INTEGER PRIMARY KEY,code TEXT UNIQUE,warehouse_id INTEGER,
                    destination TEXT,note TEXT DEFAULT '',status TEXT DEFAULT 'draft',created_at TEXT DEFAULT '2026-11-19');
                CREATE TABLE request_lines(request_id INTEGER,product_id INTEGER,quantity INTEGER,PRIMARY KEY(request_id,product_id));
                CREATE TABLE receipts(id INTEGER PRIMARY KEY,token TEXT UNIQUE,warehouse_id INTEGER,source TEXT,created_at TEXT);
                CREATE TABLE movements(id INTEGER PRIMARY KEY,warehouse_id INTEGER,product_id INTEGER,quantity INTEGER,
                    receipt_id INTEGER,request_id INTEGER,UNIQUE(receipt_id,product_id),UNIQUE(request_id,product_id));
                INSERT INTO warehouses VALUES(1,'Склад');
                INSERT INTO products VALUES(1,'Вода','бут.');
                INSERT INTO requests(id,code,warehouse_id,destination,status) VALUES(1,'a',1,'А','reserved'),(2,'b',1,'Б','issued');
                INSERT INTO request_lines VALUES(1,1,20),(2,1,5);
                INSERT INTO receipts VALUES(1,'r',1,'Источник','2026-11-19');
                INSERT INTO movements VALUES(1,1,1,120,1,NULL),(2,1,1,-5,NULL,2);
            ''')
            db.close()
            for _ in range(2):
                store = Store(path)
                balance = store.inventory()[0]
                self.assertEqual((balance['on_hand'], balance['reserved'], balance['available']), (115, 20, 95))
                self.assertEqual(store.request(2)['issued'], 5)
                self.assertEqual(len(store.request(2)['dispatches']), 1)
            store.transition(1, 'issue')
            self.assertEqual(store.inventory()[0]['on_hand'], 95)
