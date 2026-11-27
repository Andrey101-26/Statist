"""Coordinator workflow for imported reports, separate from warehouse movements."""
import json
import secrets
from pathlib import Path

from flask import flash, g, redirect, render_template, request, url_for

from report_readers import ALIASES, UPLOAD_LIMIT, normalized, quantity, read_excel, read_photo
from store import DomainError


SCHEMA = """
CREATE TABLE IF NOT EXISTS report_templates(
    id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, aliases TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS imported_reports(
    id TEXT PRIMARY KEY, template_id INTEGER NOT NULL REFERENCES report_templates(id),
    owner INTEGER NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('stock','flow')),
    source TEXT NOT NULL, period TEXT NOT NULL, filename TEXT NOT NULL,
    rows TEXT NOT NULL, confirmed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    confirmed_at TEXT
);
"""

KINDS = {'stock': 'Остатки на дату', 'flow': 'Объёмы за период'}


def required(value, label, maximum=160):
    value = str(value or '').strip()
    if not 1 <= len(value) <= maximum:
        raise DomainError(f'{label}: укажите от 1 до {maximum} символов.')
    return value


def setup_imports(app, store):
    with store.connection(write=True) as db:
        db.executescript(SCHEMA)

    def owned_draft(report_id):
        result = store.query('SELECT * FROM imported_reports WHERE id=? AND owner=? AND confirmed=0',
                             (report_id, g.user['id']))
        if not result:
            raise DomainError('Черновик не найден или уже сохранён.')
        return result[0]

    def show(error=None, draft=None, report=None):
        templates = store.query('SELECT * FROM report_templates ORDER BY name')
        reports = store.query('SELECT id, source, kind, period, filename FROM imported_reports '
                              'WHERE confirmed=1 ORDER BY confirmed_at DESC, rowid DESC LIMIT 50')
        item = draft or report
        if item and isinstance(item['rows'], str):
            item['rows'] = json.loads(item['rows'])
        return render_template('report_import.html', title='Импорт отчётов', section='report_import',
                               defaults=ALIASES, templates=templates, reports=reports, kinds=KINDS,
                               error=error, draft=draft, report=report), 422 if error else 200

    @app.route('/report-import', methods=['GET', 'POST'])
    def report_import():
        if request.method == 'GET':
            if request.args.get('draft'):
                try:
                    return show(draft=owned_draft(request.args['draft']))
                except DomainError as exc:
                    return show(str(exc))
            if request.args.get('report'):
                rows = store.query('SELECT * FROM imported_reports WHERE id=? AND confirmed=1',
                                   (request.args['report'],))
                if rows:
                    return show(report=rows[0])
            return show()

        action = request.form.get('action')
        draft = None
        try:
            if action == 'template':
                name = required(request.form.get('name'), 'Название шаблона', 80)
                aliases = []
                for index, defaults in enumerate(ALIASES):
                    extra = request.form.get(f'alias{index}', '')
                    if len(extra) > 300:
                        raise DomainError('Список названий колонок слишком длинный.')
                    aliases.append(sorted({normalized(v) for v in (defaults+','+extra).split(',')} - {''}))
                with store.connection(write=True) as db:
                    result = db.execute('INSERT OR IGNORE INTO report_templates(name,aliases) VALUES(?,?)',
                                        (name, json.dumps(aliases, ensure_ascii=False)))
                    if not result.rowcount:
                        raise DomainError('Шаблон с таким названием уже есть.')
                flash('Шаблон создан.', 'success')
                return redirect(url_for('report_import'))

            if action == 'upload':
                templates = store.query('SELECT * FROM report_templates WHERE id=?', (request.form.get('template'),))
                if not templates:
                    raise DomainError('Сначала создайте и выберите шаблон.')
                template = templates[0]
                source = required(request.form.get('source'), 'Источник или склад', 100)
                period = required(request.form.get('period'), 'Период или дата', 40)
                kind = request.form.get('kind')
                if kind not in KINDS:
                    raise DomainError('Выберите тип отчёта.')
                file = request.files.get('file')
                if not file:
                    raise DomainError('Выберите файл.')
                filename = required(file.filename, 'Имя файла')
                extension = Path(filename).suffix.lower()
                if extension not in {'.xlsx', '.png', '.jpg', '.jpeg'}:
                    raise DomainError('Поддерживаются Excel .xlsx и фото .jpg или .png.')
                data = file.stream.read(UPLOAD_LIMIT + 1)
                if not data or len(data) > UPLOAD_LIMIT:
                    raise DomainError('Размер файла должен быть от 1 байта до 5 МБ.')
                aliases = json.loads(template['aliases'])
                rows = read_excel(data, aliases) if extension == '.xlsx' else read_photo(data, aliases, period)
                if not rows:
                    raise DomainError('Не найдено ни одной строки с данными.')
                report_id = secrets.token_hex(16)
                with store.connection(write=True) as db:
                    db.execute("DELETE FROM imported_reports WHERE owner=? AND confirmed=0 "
                               "AND created_at < datetime('now','-1 day')", (g.user['id'],))
                    db.execute('INSERT INTO imported_reports(id,template_id,owner,kind,source,period,filename,rows) '
                               'VALUES(?,?,?,?,?,?,?,?)',
                               (report_id,template['id'],g.user['id'],kind,source,period,filename,
                                json.dumps(rows, ensure_ascii=False)))
                return redirect(url_for('report_import', draft=report_id))

            if action == 'confirm':
                draft = owned_draft(request.form.get('id'))
                rows = json.loads(draft['rows'])
                for i,row in enumerate(rows):
                    for field in ('item','count','unit'):
                        row[field] = request.form.get(f'{field}{i}', '')[:160]
                    row['selected'] = request.form.get(f'use{i}') == '1'
                draft['rows'] = rows
                selected = [row for row in rows if row['selected']]
                if not selected:
                    raise DomainError('Отметьте хотя бы одну строку.')
                seen = set()
                for row in selected:
                    prefix = f"Строка {row['line']}"
                    row['item'] = required(row['item'], prefix + ', позиция')
                    row['unit'] = required(row['unit'], prefix + ', единица', 50)
                    row['count'] = quantity(row['count'])
                    key = (normalized(row['item']), normalized(row['unit']))
                    if key in seen:
                        raise DomainError(f'{prefix}: позиция и единица уже встречаются в отчёте.')
                    seen.add(key)
                    row['warning'] = ''
                with store.connection(write=True) as db:
                    changed = db.execute('UPDATE imported_reports SET rows=?,confirmed=1,confirmed_at=CURRENT_TIMESTAMP '
                                         'WHERE id=? AND owner=? AND confirmed=0',
                                         (json.dumps(selected, ensure_ascii=False),draft['id'],g.user['id']))
                    if not changed.rowcount:
                        raise DomainError('Отчёт уже сохранён.')
                flash('Отчёт сохранён.', 'success')
                return redirect(url_for('report_import', report=draft['id']))
            raise DomainError('Неизвестное действие.')
        except DomainError as exc:
            return show(str(exc), draft=draft)
