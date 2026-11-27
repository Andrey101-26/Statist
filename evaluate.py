"""Reproducible HTTP evaluation; never touches the application database.

Run: python evaluate.py
Source quantities are quarterly aggregates, NOT historical transactions.
"""
import csv
import io
import json
import statistics
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter

from app import create_app

SOURCE = 'https://miloserdie-na-donu.ru/wp-content/uploads/2025/01/4_%D0%BA%D0%B2%D0%B0%D1%80%D1%82%D0%B0%D0%BB-2024.pdf'
ITEMS = [
    ('Мандарины', 'кг', 8000, 'Сочинская епархия'),
    ('Вода питьевая, 1,5 л', 'бут.', 2000, 'ООО «Аква-Дон»'),
    ('Соль', 'кг', 2000, 'Народный фронт'),
    ('Полотенца', 'кг', 400, 'Банк еды «Русь»'),
    ('Плавленый сыр', 'кг', 800, 'Банк еды «Русь»'),
    ('Шоколадные конфеты', 'кг', 1200, 'Банк еды «Русь»'),
]


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def evaluate():
    with tempfile.TemporaryDirectory(prefix='statist-evaluation-') as directory:
        app = create_app(Path(directory) / 'evaluation.sqlite3', testing=True)
        store = app.extensions['store']
        access = app.extensions['access']
        token = access.invite('coordinator', bootstrap=True)
        user = access.register(token, 'evaluation', 'evaluation-local-password')
        client = app.test_client()
        client.get('/login')
        with client.session_transaction() as session:
            session['user_id'] = user['id']
            csrf = session['csrf']
        with store.connection(write=True) as db:
            db.execute('INSERT INTO warehouses(name) VALUES(?)', ('Модельный склад',))
            db.executemany('INSERT INTO products(name,unit) VALUES(?,?)',
                           [(name, unit) for name, unit, _, _ in ITEMS])

        def post(path, **data):
            response = client.post(path, data={'csrf': csrf, **data})
            require(response.status_code == 302, f'{path}: HTTP {response.status_code}')
            return response

        for index, (_, _, quantity, donor) in enumerate(ITEMS, 1):
            post('/receipts/new', token=f'source-{index}', warehouse='1',
                 party=f'Модель на основе отчёта: {donor}', **{f'q_{index}': quantity})
        before = store.inventory()
        post('/receipts/new', token='source-2', warehouse='1',
             party='Повтор отправки формы', q_2=2000)
        require(store.inventory() == before, 'Duplicate receipt changed inventory')

        batch = {f'q_{i}': quantity // 100 for i, (_, _, quantity, _) in enumerate(ITEMS, 1)}
        times = []
        for number in range(100):
            started = perf_counter()
            response = post('/requests/new', token=f'model-{number}', warehouse='1',
                            party=f'Условный пункт {number + 1}', **batch)
            location = response.headers['Location']
            post(location + '/reserve')
            post(location + '/issue')
            require(client.get(location + '/document').status_code == 200, 'Document failed')
            times.append((perf_counter() - started) * 1000)
        before = store.inventory()
        post('/requests/1/issue')  # UI reports domain errors using a flash and redirect.
        require(store.inventory() == before, 'Repeated issue changed stock')
        require(store.query('SELECT COUNT(*) AS n FROM movements WHERE request_id=1')[0]['n'] == 6,
                'Repeated issue created movements')
        response = post('/requests/new', token='overstock', warehouse='1',
                        party='Условная заявка сверх запаса', q_2=1)
        location = response.headers['Location']
        post(location + '/reserve')
        require(store.request(int(location.split('/')[-1]))['status'] == 'draft', 'Overbooking allowed')
        require(store.inventory() == before, 'Failed reservation changed stock')
        require(all(r['on_hand'] == r['reserved'] == r['available'] == 0 for r in before), 'Balance mismatch')
        response = client.get('/reports/stock.csv')
        require(response.status_code == 200, 'CSV unavailable')
        rows = list(csv.reader(io.StringIO(response.data.decode('utf-8-sig')), delimiter=';'))
        require(len(rows) == 7 and all(row[3:6] == ['0', '0', '0'] for row in rows[1:]), 'CSV mismatch')
        issued = store.query('SELECT COUNT(*) AS n FROM requests WHERE status="issued"')[0]['n']
        require(issued == 100, 'Issued count mismatch')
        return dict(timestamp_utc=datetime.now(timezone.utc).isoformat(), source=SOURCE,
                    source_page=4, source_period='IV квартал 2024',
                    limitation='Объёмы опубликованные; склад, заявки и распределение модельные. Не история организации.',
                    issued_requests=issued, issued_lines=600, documents_checked=100,
                    safeguard_checks_passed=3, balance_discrepancies=0,
                    median_http_cycle_ms=round(statistics.median(times), 2),
                    p95_http_cycle_ms=round(sorted(times)[94], 2),
                    total_http_cycles_seconds=round(sum(times) / 1000, 3),
                    timing_scope='Локальный Flask test_client + SQLite; создание, резерв, выдача, документ. Без ввода человеком, браузера и сети.',
                    stock=before)


if __name__ == '__main__':
    result = evaluate()
    output = Path(__file__).parent / 'evaluation'
    output.mkdir(exist_ok=True)
    (output / 'results.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({key: value for key, value in result.items() if key != 'stock'}, ensure_ascii=False, indent=2))
