"""Deterministic allocation strategies and a snapshot-checked confirmation service."""

import hashlib
import json
import secrets
import time
from abc import ABC, abstractmethod

from store import DomainError


class AllocationStrategy(ABC):
    @abstractmethod
    def allocate(self, demands, available):
        """Return integer grants by request id; demands contain only unmet need."""


class FifoStrategy(AllocationStrategy):
    def allocate(self, demands, available):
        grants = {}
        for row in sorted(demands, key=lambda r: (r['created_at'], r['id'])):
            grants[row['id']] = min(available, row['need'])
            available -= grants[row['id']]
        return grants


class PriorityStrategy(FifoStrategy):
    def allocate(self, demands, available):
        grants = {}
        for row in sorted(demands, key=lambda r: (-r['priority'], r['created_at'], r['id'])):
            grants[row['id']] = min(available, row['need'])
            available -= grants[row['id']]
        return grants


class ProportionalStrategy(AllocationStrategy):
    def allocate(self, demands, available):
        total = sum(row['need'] for row in demands)
        supply = min(available, total)
        if not total:
            return {}
        divisions = {r['id']: divmod(supply * r['need'], total) for r in demands}
        grants = {key: value[0] for key, value in divisions.items()}
        remaining = supply - sum(grants.values())
        # Largest remainder; ties use creation order and id. No floating-point rounding.
        order = sorted(demands, key=lambda r: (-divisions[r['id']][1], r['created_at'], r['id']))
        for row in order[:remaining]:
            grants[row['id']] += 1
        return grants


STRATEGIES = {
    'fifo': ('По очереди поступления', FifoStrategy()),
    'proportional': ('Пропорционально потребности', ProportionalStrategy()),
    'priority': ('По приоритету заявки', PriorityStrategy()),
}


class Planner:
    def __init__(self, store):
        self.store = store

    def _calculate(self, db, warehouse, strategy):
        if strategy not in STRATEGIES:
            raise DomainError('Выберите существующее правило распределения.')
        self.store._warehouse(db, warehouse)
        requests = [dict(r) for r in db.execute(
            "SELECT * FROM requests WHERE warehouse_id=? AND status IN ('draft','reserved') ORDER BY id", (warehouse,))]
        lines = [dict(r) for r in db.execute(
            "SELECT l.*,p.name,p.unit FROM request_lines l JOIN requests r ON r.id=l.request_id "
            "JOIN products p ON p.id=l.product_id WHERE r.warehouse_id=? "
            "AND r.status IN ('draft','reserved') ORDER BY l.request_id,l.product_id", (warehouse,))]
        products = sorted({line['product_id'] for line in lines})
        balances = {p: self.store._balance(db, warehouse, p) for p in products}
        snapshot = json.dumps([warehouse, strategy, requests, lines, balances], ensure_ascii=False, sort_keys=True)
        fingerprint = hashlib.sha256(snapshot.encode()).hexdigest()
        output = []
        for product in products:
            related = [line for line in lines if line['product_id'] == product]
            by_request = {line['request_id']: line for line in related}
            demands = []
            for r in requests:
                line = by_request.get(r['id'])
                if line:
                    need = line['quantity'] - line['reserved_quantity'] - line['issued_quantity']
                    if need:
                        demands.append(dict(r, need=need))
            on_hand, reserved = balances[product]
            available = on_hand - reserved
            if available < 0:
                raise DomainError('Обнаружен отрицательный доступный остаток. Расчёт остановлен.')
            grants = STRATEGIES[strategy][1].allocate(demands, available)
            for r in demands:
                line = by_request[r['id']]
                granted = grants.get(r['id'], 0)
                output.append(dict(request_id=r['id'], destination=r['destination'], priority=r['priority'],
                                   product_id=product, product=line['name'], unit=line['unit'],
                                   need=r['need'], available=available, grant=granted, deficit=r['need']-granted))
        return fingerprint, output

    def preview(self, warehouse, strategy, actor):
        with self.store.connection(write=True) as db:
            fingerprint, rows = self._calculate(db, warehouse, strategy)
            token = secrets.token_urlsafe(32)
            db.execute('INSERT INTO allocation_plans(token,warehouse_id,strategy,actor,fingerprint,expires) '
                       'VALUES(?,?,?,?,?,?)', (token, warehouse, strategy, actor, fingerprint, int(time.time())+900))
        return dict(token=token, rows=rows, warehouse_id=warehouse, strategy=strategy,
                    has_grants=any(r['grant'] for r in rows))

    def confirm(self, token, actor):
        with self.store.connection(write=True) as db:
            plan = db.execute('SELECT * FROM allocation_plans WHERE token=? AND actor=?', (token, actor)).fetchone()
            if not plan or plan['used'] or plan['expires'] <= int(time.time()):
                raise DomainError('План недоступен, уже подтверждён или устарел. Рассчитайте новый.')
            fingerprint, rows = self._calculate(db, plan['warehouse_id'], plan['strategy'])
            if fingerprint != plan['fingerprint']:
                raise DomainError('Остатки или заявки изменились после расчёта. Ничего не зарезервировано. Рассчитайте новый план.')
            granted = [r for r in rows if r['grant'] > 0]
            if not granted:
                raise DomainError('В плане нет доступных товаров для резервирования.')
            affected = sorted({r['request_id'] for r in granted})
            for line in granted:
                db.execute('UPDATE request_lines SET reserved_quantity=reserved_quantity+? '
                           'WHERE request_id=? AND product_id=?',
                           (line['grant'], line['request_id'], line['product_id']))
            for request_id in affected:
                db.execute("UPDATE requests SET status='reserved' WHERE id=?", (request_id,))
                self.store._event(db, 'Резервирование по плану', {
                    'правило': STRATEGIES[plan['strategy']][0], 'оператор': actor,
                    'позиции': {str(r['product_id']): r['grant'] for r in granted if r['request_id'] == request_id}}, request_id)
            db.execute('UPDATE allocation_plans SET used=1 WHERE token=?', (token,))
        return len(affected)
