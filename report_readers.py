"""Read untrusted documents into candidate rows; never change inventory."""
import csv
import io
import os
import re
import shutil
import subprocess
import zipfile
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from PIL import Image, ImageOps

from store import DomainError

LIMIT = 150
UPLOAD_LIMIT = 5 * 1024 * 1024
ALIASES = (
    'позиция,товар,название,наименование,наименование помощи,продукт,item,product,commodity',
    'количество,кол-во,объём,объем,остаток,факт,quantity,amount,balance,stock',
    'единица,ед,ед изм,ед. изм.,единица измерения,unit,uom',
)


def normalized(value):
    return re.sub(r'[^\w]+', ' ', str(value or '').lower().replace('ё', 'е')).strip()


def is_total(value):
    return normalized(value).split(' ', 1)[0] in {'итого', 'всего', 'total', 'subtotal'}


def quantity(value):
    try:
        raw = re.sub(r'\s+', '', str(value)).replace(',', '.')
        if not re.fullmatch(r'\d{1,13}(?:\.\d{1,6})?', raw):
            raise ValueError
        number = Decimal(raw)
        if not number.is_finite() or not 0 <= number <= 10**12 or number.as_tuple().exponent < -6:
            raise ValueError
        return format(number, 'f')
    except (InvalidOperation, ValueError):
        raise DomainError('Количество должно быть числом от 0 до 1 трлн, до 6 знаков после запятой.') from None


def read_excel(data, aliases):
    from openpyxl import load_workbook
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = archive.infolist()
            if len(members) > 1000 or sum(m.file_size for m in members) > 30 * 1024 * 1024:
                raise DomainError('Содержимое Excel-файла слишком большое.')
        book = load_workbook(io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
        try:
            matches = []
            for sheet in book.worksheets[:20]:
                for row_no, row in enumerate(sheet.iter_rows(max_row=20, max_col=40, values_only=True), 1):
                    names = list(map(normalized, row))
                    columns = [[i for i, label in enumerate(names) if label in group] for group in aliases]
                    if all(len(c) == 1 for c in columns) and len({c[0] for c in columns}) == 3:
                        matches.append((sheet, row_no, [c[0] for c in columns]))
                        break
            if len(matches) != 1:
                raise DomainError('Нужен один лист с однозначными колонками товара, количества и единицы. Уточните названия в шаблоне.')
            sheet, start, columns = matches[0]
            result = []
            for n, row in enumerate(sheet.iter_rows(min_row=start + 1, max_col=max(columns) + 1, values_only=True), start+1):
                if n > 2000:
                    raise DomainError('Слишком длинный лист. Оставьте только нужную таблицу.')
                cells = [row[i] for i in columns]
                if not any(value is not None and value != '' for value in cells) or is_total(cells[0]):
                    continue
                result.append(candidate(cells, n))
                if len(result) > LIMIT:
                    raise DomainError(f'Импортируйте не более {LIMIT} строк за раз.')
            return result
        finally:
            book.close()
    except DomainError:
        raise
    except Exception:
        raise DomainError('Не удалось прочитать файл. Сохраните таблицу в формате .xlsx.') from None


def candidate(cells, line, warning=''):
    item, count, unit = [str(v if v is not None else '').strip()[:160] for v in cells]
    try:
        count = quantity(count)
    except DomainError:
        count = ''
        warning = 'Проверьте количество.'
    if not item or not unit:
        warning = 'Заполните пропущенные поля.'
    return dict(item=item, count=count, unit=unit, line=line, warning=warning)


@lru_cache(maxsize=1)
def ocr_engine():
    from rapidocr_onnxruntime import RapidOCR
    return RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)


def photo_lines(data):
    with Image.open(io.BytesIO(data), formats=['JPEG', 'PNG']) as image:
        if image.width * image.height > 20_000_000:
            raise DomainError('Фото слишком большое. Уменьшите его размер.')
        image = ImageOps.exif_transpose(image).convert('RGB')
        image.thumbnail((2400, 2400))
        output = io.BytesIO()
        image.save(output, 'PNG')
    tesseract = os.environ.get('STATIST_TESSERACT') or shutil.which('tesseract')
    if tesseract:
        return tesseract_lines(output.getvalue(), tesseract)
    words, _ = ocr_engine()(output.getvalue(), text_score=0.40)
    entries = []
    for box, value, score in words or []:
        ys = [p[1] for p in box]
        entries.append((sum(ys)/4, min(p[0] for p in box), max(ys)-min(ys), value, score))
    groups = []
    for y,x,height,value,score in sorted(entries):
        if not groups or abs(groups[-1][0]-y) > max(7, height * 0.55):
            groups.append((y, []))
        groups[-1][1].append((x,value,score))
    return [sorted(line) for _,line in groups]


def tesseract_lines(data, executable):
    """Group nearby words into cells, preserving the gaps between columns."""
    result = subprocess.run(
        [executable, 'stdin', 'stdout', '-l', 'eng+rus', '--psm', '6', 'tsv'],
        input=data, capture_output=True, timeout=30, check=True,
        env={**os.environ, 'OMP_THREAD_LIMIT': '1'},
    )
    rows = {}
    records = csv.reader(io.StringIO(result.stdout.decode('utf-8')), delimiter='\t', quoting=csv.QUOTE_NONE)
    next(records, None)
    for word in records:
        if len(word) < 12 or word[0] != '5' or not word[11].strip():
            continue
        value = word[11].strip()
        x, y, width, height = map(int, word[6:10])
        score = float(word[10]) / 100
        key = tuple(word[2:5])
        rows.setdefault(key, []).append((x,y,width,height,value,score))
    lines = []
    for words in sorted(rows.values(), key=lambda row: min(v[1] for v in row)):
        cells = []
        previous_right = -100
        for x,_,width,height,value,score in sorted(words):
            if cells and x-previous_right < max(10,height * .8):
                start, text, previous_score = cells[-1]
                cells[-1] = (start, text+' '+value, min(score, previous_score))
            else:
                cells.append((x,value,score))
            previous_right = x+width
        lines.append(cells)
    return lines


def read_photo(data, aliases, year):
    try:
        lines = photo_lines(data)
    except DomainError:
        raise
    except (OSError, ValueError, ImportError, Image.DecompressionBombError, subprocess.SubprocessError):
        raise DomainError('Не удалось распознать фото. Загрузите чёткий PNG или JPEG.') from None
    result = []
    # WFP publishes two years, each with a physical and a monetary column.
    detected_years = [v for line in lines for _,v,_ in line if re.fullmatch(r'20\d\d',v)]
    wfp_layout = len(detected_years) == 2 and any(
        'thousand' in v.lower() for line in lines for _,v,_ in line
    )
    if wfp_layout and year not in detected_years:
        raise DomainError('Укажите период, который есть в заголовке фото, например 2024.')
    columns = None
    if not wfp_layout:
        for i, line in enumerate(lines):
            names = [normalized(v) for _,v,_ in line]
            indexes = [[j for j,n in enumerate(names) if n in group] for group in aliases]
            if all(len(idx) == 1 for idx in indexes) and len({idx[0] for idx in indexes}) == 3:
                columns = [idx[0] for idx in indexes]
                lines = lines[i+1:]
                break
        if columns is None:
            raise DomainError('На фото не определены колонки. Выберите шаблон с такими заголовками и переснимите таблицу целиком.')
    for i,line in enumerate(lines, 1):
        values = [v for _,v,_ in line]
        if not values or is_total(values[0]):
            continue
        if wfp_layout:
            if len(values) != 5 or not re.search(r'[A-Za-z]',values[0]):
                continue
            cells = (values[0], values[1 + detected_years.index(year)*2].replace(' ', ''), 'тыс. т')
        else:
            if len(values) != 3 or is_total(values[columns[0]]):
                # A split or missing cell must not shift numbers into the wrong field.
                if len(values) != 3:
                    result.append(candidate((' / '.join(values), '', ''), i, 'Уточните разбиение строки.'))
                continue
            cells = [values[j] for j in columns]
        warning = 'Низкая уверенность OCR, проверьте строку.' if min(score for _,_,score in line) < .85 else ''
        result.append(candidate(cells,i,warning))
    if len(result) > LIMIT:
        raise DomainError(f'Импортируйте не более {LIMIT} строк за раз.')
    return result
