TEMPLATES = {
    'report_import.html': '''{% extends 'base.html' %}{% block body %}
<div class="heading"><div><h1>Импорт отчётов</h1>
<p class="intro muted">Загрузите Excel или фото и проверьте, как данные разложены по шаблону.</p></div></div>
{% if error %}<div class="notice error" role="alert">{{ error }}</div>{% endif %}
{% if draft or report %}
{% set view = draft or report %}
<section class="panel"><div class="panel-head"><h2>{{ 'Проверка черновика' if draft else 'Сохранённый отчёт' }}</h2>
<a href="{{ url_for('report_import') }}">К списку отчётов</a></div>
<p>{{ view.source }} · {{ view.period }} · {{ kinds[view.kind] }}</p>
{% if draft %}<p>Сверьте строки с исходным документом. Снимите отметки со строк, которые не нужно сохранять.</p>
<form method="post"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="action" value="confirm"><input type="hidden" name="id" value="{{ view.id }}">{% endif %}
<div class="table-wrap" style="overflow-x:auto"><table><thead><tr>
{% if draft %}<th>Выбрать</th>{% endif %}<th>Позиция</th><th>Количество</th><th>Единица</th>{% if draft %}<th>Проверка</th>{% endif %}
</tr></thead><tbody>
{% for row in view.rows %}<tr>
{% if draft %}<td><input type="checkbox" name="use{{ loop.index0 }}" value="1" aria-label="Включить строку {{ loop.index }}"{% if row.selected is not defined or row.selected %} checked{% endif %}></td>
<td><input name="item{{ loop.index0 }}" maxlength="160" aria-label="Позиция в строке {{ loop.index }}" value="{{ row.item }}"></td>
<td><input name="count{{ loop.index0 }}" inputmode="decimal" maxlength="40" aria-label="Количество в строке {{ loop.index }}" value="{{ row.count }}"></td>
<td><input name="unit{{ loop.index0 }}" maxlength="50" aria-label="Единица в строке {{ loop.index }}" value="{{ row.unit }}"></td>
<td>{{ row.warning }}</td>
{% else %}<td>{{ row.item }}</td><td>{{ row.count }}</td><td>{{ row.unit }}</td>{% endif %}</tr>{% endfor %}
</tbody></table></div>
{% if draft %}<p><button>Подтвердить и сохранить</button></p></form>{% endif %}
</section>
{% else %}
<div class="grid2"><section class="panel"><h2>Шаблон</h2>
<p>Для каждой строки нужны позиция, количество и единица измерения. Если у колонок другие названия, добавьте их через запятую.</p>
<form method="post"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="action" value="template">
<p><label>Название <input name="name" required maxlength="80" placeholder="Например, складская ведомость"></label></p>
{% for label, hint in [('Позиция','Например, Номенклатура'),('Количество','Например, Остаток на конец'),('Единица','Например, Ед. учёта')] %}
<p><label>{{ label }} <input name="alias{{ loop.index0 }}" maxlength="300" placeholder="{{ hint }}"></label></p>{% endfor %}
<button>Создать шаблон</button></form></section>
<section class="panel"><h2>Загрузка</h2>
{% if templates %}<form method="post" enctype="multipart/form-data"><input type="hidden" name="csrf" value="{{ csrf }}"><input type="hidden" name="action" value="upload">
<p><label>Шаблон <select name="template" required>{% for entry in templates %}<option value="{{ entry.id }}">{{ entry.name }}</option>{% endfor %}</select></label></p>
<p><label>Источник или склад <input name="source" required maxlength="100"></label></p>
<p><label>Период или дата <input name="period" required maxlength="40" placeholder="Например, 2024"></label></p>
<p><label>Тип отчёта <select name="kind">{% for key,label in kinds.items() %}<option value="{{ key }}">{{ label }}</option>{% endfor %}</select></label></p>
<p><label>Файл <input type="file" name="file" accept=".xlsx,.png,.jpg,.jpeg" required></label></p>
<p class="muted">Excel .xlsx или чёткое фото PNG/JPEG, до 5 МБ. Отчёты сохраняются отдельно от складских операций.</p>
<button>Распознать и проверить</button></form>{% else %}<p>Создайте шаблон, чтобы загрузить первый файл.</p>{% endif %}</section></div>
<section class="panel"><h2>Сохранённые отчёты</h2>
{% if reports %}<ul>{% for entry in reports %}<li><a href="{{ url_for('report_import',report=entry.id) }}">{{ entry.source }} · {{ entry.period }} · {{ kinds[entry.kind] }}</a></li>{% endfor %}</ul>
{% else %}<p>Отчётов пока нет.</p>{% endif %}</section>
{% endif %}
{% endblock %}'''
}
