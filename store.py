"""SQLite storage and atomic inventory operations. Quantities are whole units."""

import json
import secrets
import sqlite3
from contextlib import contextmanager
from pathlib import Path


class DomainError(ValueError):
    pass


SCHEMA = """
CREATE TABLE IF NOT EXISTS warehouses (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, unit TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE,
    warehouse_id INTEGER NOT NULL REFERENCES warehouses(id),
    destination TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 2 CHECK(priority IN (1,2,3)),
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK(status IN ('draft','reserved','issued','cancelled')),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')));
CREATE TABLE IF NOT EXISTS request_lines (
    request_id INTEGER NOT NULL REFERENCES requests(id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    quantity INTEGER NOT NULL CHECK(quantity > 0),
    reserved_quantity INTEGER NOT NULL DEFAULT 0 CHECK(reserved_quantity>=0),
    issued_quantity INTEGER NOT NULL DEFAULT 0 CHECK(issued_quantity>=0),
    CHECK(reserved_quantity+issued_quantity<=quantity),
    PRIMARY KEY(request_id, product_id));
CREATE TABLE IF NOT EXISTS receipts (
    id INTEGER PRIMARY KEY, token TEXT NOT NULL UNIQUE,
    warehouse_id INTEGER NOT NULL REFERENCES warehouses(id),
    source TEXT NOT NULL, created_at TEXT NOT NULL
        DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')));
CREATE TABLE IF NOT EXISTS dispatches (
    id INTEGER PRIMARY KEY, request_id INTEGER NOT NULL REFERENCES requests(id),
    actor TEXT, created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')));
CREATE TABLE IF NOT EXISTS movements (
    id INTEGER PRIMARY KEY,
    warehouse_id INTEGER NOT NULL REFERENCES warehouses(id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    quantity INTEGER NOT NULL CHECK(quantity != 0),
    receipt_id INTEGER REFERENCES receipts(id),
    request_id INTEGER REFERENCES requests(id),
    dispatch_id INTEGER REFERENCES dispatches(id),
    CHECK((receipt_id IS NOT NULL AND request_id IS NULL AND dispatch_id IS NULL AND quantity > 0)
       OR (receipt_id IS NULL AND request_id IS NOT NULL AND dispatch_id IS NOT NULL AND quantity < 0)),
    UNIQUE(receipt_id, product_id), UNIQUE(dispatch_id, product_id));
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, request_id INTEGER REFERENCES requests(id),
    action TEXT NOT NULL, details TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%S','now')));
CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS allocation_plans (
    token TEXT PRIMARY KEY, warehouse_id INTEGER NOT NULL REFERENCES warehouses(id),
    strategy TEXT NOT NULL, actor TEXT NOT NULL, fingerprint TEXT NOT NULL,
    expires INTEGER NOT NULL, used INTEGER NOT NULL DEFAULT 0 CHECK(used IN (0,1)));
CREATE INDEX IF NOT EXISTS movements_stock ON movements(warehouse_id, product_id);
"""


class Store:
    def __init__(self, path):
        self.path = str(path)
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as db:
            db.executescript(SCHEMA)
        self._upgrade()

    def _upgrade(self):
        """Preserve v0.2 stock, reservations and deliveries in one migration transaction."""
        with self.connection(write=True) as db:
            columns = {r['name'] for r in db.execute('PRAGMA table_info(request_lines)')}
            if 'reserved_quantity' not in columns:
                db.execute('ALTER TABLE request_lines ADD COLUMN reserved_quantity INTEGER NOT NULL DEFAULT 0 CHECK(reserved_quantity>=0)')
                db.execute('ALTER TABLE request_lines ADD COLUMN issued_quantity INTEGER NOT NULL DEFAULT 0 CHECK(issued_quantity>=0)')
                db.execute("UPDATE request_lines SET reserved_quantity=quantity WHERE request_id IN (SELECT id FROM requests WHERE status='reserved')")
                db.execute("UPDATE request_lines SET issued_quantity=quantity WHERE request_id IN (SELECT id FROM requests WHERE status='issued')")
            if 'priority' not in {r['name'] for r in db.execute('PRAGMA table_info(requests)')}:
                db.execute('ALTER TABLE requests ADD COLUMN priority INTEGER NOT NULL DEFAULT 2 CHECK(priority IN (1,2,3))')
            if 'dispatch_id' not in {r['name'] for r in db.execute('PRAGMA table_info(movements)')}:
                db.execute("INSERT INTO dispatches(id,request_id,actor,created_at) SELECT DISTINCT m.request_id,m.request_id,'legacy',"
                           "COALESCE((SELECT MAX(created_at) FROM events e WHERE e.request_id=m.request_id AND e.action='Передача помощи'),strftime('%Y-%m-%d %H:%M:%S','now')) "
                           'FROM movements m WHERE m.request_id IS NOT NULL')
                start = SCHEMA.index('CREATE TABLE IF NOT EXISTS movements (')
                end = SCHEMA.index('CREATE TABLE IF NOT EXISTS events', start)
                db.execute(SCHEMA[start:end].strip().replace('IF NOT EXISTS movements', 'movements_v2'))
                db.execute('INSERT INTO movements_v2(id,warehouse_id,product_id,quantity,receipt_id,request_id,dispatch_id) '
                           'SELECT id,warehouse_id,product_id,quantity,receipt_id,request_id,request_id FROM movements')
                db.execute('DROP TABLE movements')
                db.execute('ALTER TABLE movements_v2 RENAME TO movements')
                db.execute('CREATE INDEX movements_stock ON movements(warehouse_id,product_id)')
            # Older databases cannot acquire a table-level CHECK via ALTER TABLE.
            for operation in ('INSERT', 'UPDATE'):
                db.execute(f'''CREATE TRIGGER IF NOT EXISTS request_line_guard_{operation.lower()}
                    BEFORE {operation} ON request_lines
                    WHEN NEW.reserved_quantity+NEW.issued_quantity>NEW.quantity
                    BEGIN SELECT RAISE(ABORT,'Allocation exceeds requested quantity'); END''')

    @contextmanager
    def connection(self, write=False):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys = ON')
        try:
            # Stable read snapshots; serialize writers before stock checks.
            db.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def query(self, sql, args=()):
        with self.connection() as db:
            return [dict(row) for row in db.execute(sql, args)]

    def catalog(self, table):
        if table not in ('products', 'warehouses'):
            raise ValueError('Unknown catalog')
        return self.query(f'SELECT * FROM {table} ORDER BY name')

    def session_secret(self):
        """Keep signed sessions valid across server restarts and workers."""
        with self.connection(write=True) as db:
            db.execute('INSERT OR IGNORE INTO metadata(key,value) VALUES(?,?)',
                       ('session_secret', secrets.token_hex(32)))
            return db.execute('SELECT value FROM metadata WHERE key=?',
                              ('session_secret',)).fetchone()['value']

    @staticmethod
    def _text(value, label, limit=160):
        value = str(value).strip()
        if not value or len(value) > limit:
            raise DomainError(f'{label}: введите от 1 до {limit} символов.')
        return value

    @staticmethod
    def _lines(db, lines):
        if not lines:
            raise DomainError('Укажите количество хотя бы одного товара.')
        checked = {}
        for product, quantity in lines.items():
            if type(quantity) is not int or not 1 <= quantity <= 1_000_000:
                raise DomainError('Количество должно быть целым числом от 1 до 1 000 000.')
            if not db.execute('SELECT 1 FROM products WHERE id=?', (product,)).fetchone():
                raise DomainError('Товар отсутствует в справочнике.')
            checked[product] = quantity
        return checked

    @staticmethod
    def _warehouse(db, warehouse):
        if not db.execute('SELECT 1 FROM warehouses WHERE id=?', (warehouse,)).fetchone():
            raise DomainError('Выберите существующий склад.')

    @staticmethod
    def _event(db, action, details, request_id=None):
        db.execute('INSERT INTO events(request_id,action,details) VALUES(?,?,?)',
                   (request_id, action, json.dumps(details, ensure_ascii=False)))

    @staticmethod
    def _balance(db, warehouse, product):
        on_hand = db.execute('SELECT COALESCE(SUM(quantity),0) FROM movements '
                             'WHERE warehouse_id=? AND product_id=?', (warehouse, product)).fetchone()[0]
        reserved = db.execute('SELECT COALESCE(SUM(l.reserved_quantity),0) FROM request_lines l '
                              'JOIN requests r ON r.id=l.request_id WHERE '
                              'r.warehouse_id=? AND l.product_id=?',
                              (warehouse, product)).fetchone()[0]
        return on_hand, reserved

    def inventory(self):
        with self.connection() as db:
            rows = []
            for warehouse in db.execute('SELECT * FROM warehouses ORDER BY name').fetchall():
                for product in db.execute('SELECT * FROM products ORDER BY name').fetchall():
                    on_hand, reserved = self._balance(db, warehouse['id'], product['id'])
                    rows.append(dict(warehouse=warehouse['name'], warehouse_id=warehouse['id'],
                                     product=product['name'], product_id=product['id'], unit=product['unit'],
                                     on_hand=on_hand, reserved=reserved, available=on_hand-reserved))
            return rows

    def receive(self, warehouse, source, lines, token, actor=None):
        source = self._text(source, 'Источник поступления')
        token = self._text(token, 'Идентификатор операции', 64)
        with self.connection(write=True) as db:
            existing = db.execute('SELECT id FROM receipts WHERE token=?', (token,)).fetchone()
            if existing:
                return existing['id']
            self._warehouse(db, warehouse)
            lines = self._lines(db, lines)
            receipt_id = db.execute('INSERT INTO receipts(token,warehouse_id,source) VALUES(?,?,?)',
                                     (token, warehouse, source)).lastrowid
            for product, quantity in lines.items():
                db.execute('INSERT INTO movements(warehouse_id,product_id,quantity,receipt_id) '
                           'VALUES(?,?,?,?)', (warehouse, product, quantity, receipt_id))
            self._event(db, 'Поступление', {'номер': receipt_id, 'источник': source,
                                          'позиции': lines, 'оператор': actor})
            return receipt_id

    def create_request(self, warehouse, destination, lines, code, note='', actor=None, priority=2):
        destination = self._text(destination, 'Получатель или пункт передачи')
        code = self._text(code, 'Идентификатор заявки', 64)
        if len(note) > 500:
            raise DomainError('Примечание должно содержать не более 500 символов.')
        if type(priority) is not int or priority not in (1,2,3):
            raise DomainError('Выберите приоритет: низкий, обычный или высокий.')
        with self.connection(write=True) as db:
            existing = db.execute('SELECT id FROM requests WHERE code=?', (code,)).fetchone()
            if existing:
                return existing['id']
            self._warehouse(db, warehouse)
            lines = self._lines(db, lines)
            request_id = db.execute('INSERT INTO requests(code,warehouse_id,destination,note,priority) '
                                    'VALUES(?,?,?,?,?)', (code, warehouse, destination, note.strip(), priority)).lastrowid
            db.executemany('INSERT INTO request_lines(request_id,product_id,quantity) VALUES(?,?,?)',
                           [(request_id, product, quantity) for product, quantity in lines.items()])
            self._event(db, 'Создание заявки', {'получатель': destination, 'оператор': actor, 'приоритет': priority}, request_id)
            return request_id

    def request(self, request_id):
        rows = self.query('SELECT r.*,w.name AS warehouse FROM requests r '
                          'JOIN warehouses w ON w.id=r.warehouse_id WHERE r.id=?', (request_id,))
        if not rows:
            return None
        result = rows[0]
        with self.connection() as db:
            result['lines'] = []
            for line in db.execute('SELECT l.*,p.name,p.unit FROM request_lines l '
                                    'JOIN products p ON p.id=l.product_id WHERE request_id=?', (request_id,)):
                on_hand, reserved = self._balance(db, result['warehouse_id'], line['product_id'])
                available = on_hand-reserved
                remaining = line['quantity'] - line['reserved_quantity'] - line['issued_quantity']
                result['lines'].append(dict(line, available=available,
                    remaining=remaining, shortage=max(0, remaining-available)))
        result['events'] = self.query('SELECT * FROM events WHERE request_id=? ORDER BY id', (request_id,))
        result['dispatches'] = self.query('SELECT * FROM dispatches WHERE request_id=? ORDER BY id', (request_id,))
        result['reserved'] = sum(l['reserved_quantity'] for l in result['lines'])
        result['issued'] = sum(l['issued_quantity'] for l in result['lines'])
        result['remaining'] = sum(l['remaining'] for l in result['lines'])
        result['label'] = self.request_label(result)
        return result

    @staticmethod
    def request_label(row):
        if row['status'] == 'cancelled':
            return 'Отменена (часть передана)' if row.get('issued', 0) else 'Отменена'
        if row['status'] == 'issued':
            return 'Передана'
        if row['status'] == 'reserved':
            return 'Частичный резерв' if row.get('remaining', 0) else 'В резерве'
        return 'Частично передана' if row.get('issued', 0) else 'Ожидает резерва'

    def transition(self, request_id, action, actor=None):
        with self.connection(write=True) as db:
            request = db.execute('SELECT * FROM requests WHERE id=?', (request_id,)).fetchone()
            if not request:
                raise DomainError('Заявка не найдена.')
            status = request['status']
            lines = db.execute('SELECT l.*,p.name FROM request_lines l JOIN products p '
                               'ON p.id=l.product_id WHERE request_id=?', (request_id,)).fetchall()
            if action == 'reserve' and status in ('draft', 'reserved'):
                deficits = []
                pending = [(line, line['quantity']-line['reserved_quantity']-line['issued_quantity']) for line in lines]
                if not any(quantity for _, quantity in pending):
                    raise DomainError('Весь состав заявки уже зарезервирован или передан.')
                for line, quantity in pending:
                    on_hand, reserved = self._balance(db, request['warehouse_id'], line['product_id'])
                    if on_hand-reserved < quantity:
                        deficits.append(f'{line["name"]}: не хватает {quantity-(on_hand-reserved)}')
                if deficits:
                    raise DomainError('Резерв не создан. ' + '; '.join(deficits) + '.')
                for line, quantity in pending:
                    db.execute('UPDATE request_lines SET reserved_quantity=reserved_quantity+? WHERE request_id=? AND product_id=?',
                               (quantity, request_id, line['product_id']))
                new_status, title = 'reserved', 'Резервирование'
            elif action == 'issue' and status == 'reserved':
                if not any(line['reserved_quantity'] for line in lines):
                    raise DomainError('Нет зарезервированных товаров для передачи.')
                dispatch = db.execute('INSERT INTO dispatches(request_id,actor) VALUES(?,?)', (request_id, actor)).lastrowid
                for line in lines:
                    quantity = line['reserved_quantity']
                    if not quantity:
                        continue
                    on_hand, reserved = self._balance(db, request['warehouse_id'], line['product_id'])
                    if on_hand < reserved:
                        raise DomainError('Остатки не согласованы с резервами. Выдача остановлена.')
                    db.execute('INSERT INTO movements(warehouse_id,product_id,quantity,request_id,dispatch_id) '
                               'VALUES(?,?,?,?,?)', (request['warehouse_id'], line['product_id'], -quantity, request_id, dispatch))
                    db.execute('UPDATE request_lines SET issued_quantity=issued_quantity+reserved_quantity,reserved_quantity=0 '
                               'WHERE request_id=? AND product_id=?', (request_id, line['product_id']))
                complete = all(line['issued_quantity']+line['reserved_quantity'] == line['quantity'] for line in lines)
                new_status, title = ('issued' if complete else 'draft'), 'Передача помощи'
            elif action == 'cancel' and status in ('draft', 'reserved'):
                db.execute('UPDATE request_lines SET reserved_quantity=0 WHERE request_id=?', (request_id,))
                new_status, title = 'cancelled', 'Отмена заявки'
            else:
                raise DomainError('Действие недоступно для текущего статуса заявки. Обновите страницу.')
            db.execute('UPDATE requests SET status=? WHERE id=?', (new_status, request_id))
            self._event(db, title, {'из': status, 'в': new_status, 'оператор': actor}, request_id)

    def seed_demo(self):
        """Explicit opt-in seed. No real recipient or donor data."""
        with self.connection(write=True) as db:
            if db.execute('SELECT 1 FROM warehouses').fetchone():
                raise DomainError('Демо заполняется только в новой пустой базе.')
            db.executemany('INSERT INTO warehouses(name) VALUES(?)', [('Учебный склад «Центральный»',),
                                                                       ('Учебный склад «Северный»',)])
            db.executemany('INSERT INTO products(name,unit) VALUES(?,?)', [
                ('Вода питьевая, 1,5 л', 'бут.'), ('Крупа гречневая, 1 кг', 'упак.'),
                ('Консервы рыбные, 250 г', 'бан.'), ('Одеяло', 'шт.'), ('Набор гигиены', 'набор')])
            db.execute('INSERT INTO metadata VALUES("demo","1")')
        self.receive(1, 'Вымышленный сбор №1', {1: 120, 2: 80, 3: 60, 4: 15, 5: 30}, 'demo-receipt-1')
        self.receive(2, 'Вымышленный сбор №2', {1: 40, 2: 25, 3: 20, 4: 5, 5: 10}, 'demo-receipt-2')
        request_id = self.create_request(1, 'Учебный пункт передачи «А»', {1: 20, 2: 10, 5: 5}, 'demo-request-1')
        self.transition(request_id, 'reserve')
        self.create_request(1, 'Учебный пункт передачи «Б»', {4: 25, 5: 10}, 'demo-request-2',
                            'Пример дефицита: одеял на выбранном складе недостаточно.')
