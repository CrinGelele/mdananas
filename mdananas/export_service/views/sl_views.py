import json
import logging
import re
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from hashlib import sha256
from pathlib import Path
from zipfile import BadZipFile

from django.core import signing
from django.db import DatabaseError, connections, transaction
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_http_methods
from openpyxl import load_workbook
from openpyxl.cell.cell import ERROR_CODES
from pyxlsb import open_workbook

from ..forms.sl_forms import FileUploadForm, REPORTS

logger = logging.getLogger(__name__)


DM_SHEET = 'Заводы (полный)'
DM_HEADERS = (
    'Категория - уровень 2', 'Поставщик', 'F4', 'Документ закупки', 'Материал',
    'F7', 'Бренд', 'Дата создания', 'Неделя ожидания',
)
COLUMNS = {
    'dm_by': (
        'Завод', *DM_HEADERS, 'Стоимость заказа на поставку нетто в валюте заказа на пост#',
        'Стоимость ПМ нетто в валюте заказа на поставку', '% выполнения',
    ),
    'dm_kz': ('Завод ООО', *DM_HEADERS, 'KZT', 'KZT1', '%'),
    'almacare': (
        'Склад', 'Заказ клиента#Дата', 'Контрагент', 'Клиент', 'Номенклатура',
        'Номенклатура#Артикул', 'Штрихкод', 'Кол-во заказано', 'Сумма заказа',
        'Кол-во отгружено', 'Сумма отгружено', '% выполнения',
        'Сумма заказа в закуп ценах', 'Сумма отгружено в закуп ценах',
    ),
    'semper': (
        'Клиент', 'Заказ клиента, Дата отгрузки', 'Номенклатура', 'Причина отмены',
        'Заказано Количество', 'Заказано Количество упаковок', 'Заказано Сумма',
        'Отгружено Количество', 'Отгружено Количество упаковок', 'Отгружено Сумма',
        'Отклонение Количество', 'Отклонение Количество упаковок', 'Отклонение Сумма',
        'Уровень выполнения заказа Соглашение', 'Уровень выполнения заказа Факт',
        'Уровень выполнения заказа (промо) Соглашение', 'Уровень выполнения заказа (промо) Факт',
        'Процент штрафа Соглашение', 'Процент штрафа Факт',
        'Процент штрафа (промо) Соглашение', 'Процент штрафа (промо) Факт',
        'Сумма штрафа Соглашение', 'Сумма штрафа Факт', 'Сумма штрафа (за опоздание)',
        'Сумма штрафа (за несвоевременное предоставление док)',
        'Сумма штрафа (за несоответствие цен в док)', 'Сумма штрафа (Итог)', 'Вина',
    ),
}
NUMERIC = {
    'dm_by': (10, 11, 12), 'dm_kz': (10, 11, 12),
    'almacare': (7, 8, 9, 10), 'semper': tuple(range(4, 13)),
}
REQUIRED = {
    'dm_by': (4, 5, 8, 9, 10, 11, 12), 'dm_kz': (4, 5, 8, 9, 10, 11, 12),
    'almacare': (1, 3, 5, 7), 'semper': (0, 1, 2, 3),
}

# Порядок совпадает с результатом read_report. Имена из файла в SQL не подставляются.
SQL_NAMES = {'almacare': 'Almacare', 'dm_by': 'DM_BY', 'dm_kz': 'DM_KZ', 'semper': 'Semper'}
DM_SQL_FIELDS = (
    'plant category_l2 supplier_code supplier_name purchase_document material material_name '
    'brand creation_date expected_week order_amount receipt_amount fulfillment_pct'
).split()
FIELDS = {
    'dm_by': DM_SQL_FIELDS, 'dm_kz': DM_SQL_FIELDS,
    'almacare': (
        'warehouse order_at counterparty client product_name sku barcode ordered_qty order_amount '
        'shipped_qty shipped_amount fulfillment_raw order_cost_raw shipped_cost_raw order_number'
    ).split(),
    'semper': (
        'client order_text sku cancel_reason ordered_qty ordered_packs order_amount shipped_qty '
        'shipped_packs shipped_amount deviation_qty deviation_packs deviation_amount '
        'fulfillment_target_raw fulfillment_actual_raw promo_target_raw promo_actual_raw '
        'penalty_pct_target_raw penalty_pct_actual_raw promo_penalty_pct_target_raw '
        'promo_penalty_pct_actual_raw penalty_target_raw penalty_actual_raw penalty_late_raw '
        'penalty_document_raw penalty_price_raw penalty_total_raw fault'
    ).split(),
}


def column_order(kind, top, header):
    columns = COLUMNS[kind]
    if kind == 'almacare':
        # Номер заказа и другие дополнительные поля есть только в новых выгрузках.
        names = [name.replace('#', '.') for name in columns]
        for name in names:
            if header.count(name) != 1:
                raise ValueError(f'Проверьте столбец «{name}» в отчёте Almacare.')
        result = [header.index(name) for name in names]
        if header.count('Заказ клиента.Номер') > 1:
            raise ValueError('В файле несколько столбцов с номером заказа.')
        return result

    if kind == 'semper':
        # В Excel сначала идёт артикул, в IDEAL сначала идёт заказ.
        names = list(top[:4])
        group = ''
        for title, detail in zip(top[4:23], header[4:23]):
            group = title or group
            names.append(f'{group} {detail}')
        names.extend(top[23:27])
        names.extend(header[27:28])
        if names != ['Клиент', 'Номенклатура.Артикул', columns[1], *columns[3:]]:
            raise ValueError('Проверьте первые две строки отчёта Semper с артикулами.')
        return [0, 2, 1, *range(3, 28)]

    # В SAP подписи сумм находятся на строку выше, у F4 и F7 нет подписей.
    expected = list(columns[:10])
    expected[3] = expected[6] = ''
    currency = ['KZT', 'KZT'] if kind == 'dm_kz' else ['', '']
    amounts = [name.replace('#', '.') for name in COLUMNS['dm_by'][10:]]
    if header[:13] != [*expected, *currency, '%'] or top[10:13] != amounts:
        raise ValueError(f'Проверьте страну и заголовки листа «{DM_SHEET}» в строках 5 и 6.')
    return range(13)


def cell_value(value, kind, index):
    if isinstance(value, str):
        value = value.strip() or None
    if value is None:
        return value
    if isinstance(value, bool) or value in ERROR_CODES:
        raise ValueError
    if index in NUMERIC[kind]:
        percent = kind.startswith('dm_') and index == 12
        raw = format(value, '.15g') if isinstance(value, float) else str(value).replace(',', '.')
        try:
            number = Decimal(raw)
            if not number.is_finite():
                raise ValueError
            scale = 15 if percent else 6
            rounded = number.quantize(Decimal(1).scaleb(-scale), rounding=ROUND_HALF_UP)
        except InvalidOperation as error:
            raise ValueError from error
        if (not percent and number != rounded) or len(rounded.as_tuple().digits) > 24:
            raise ValueError
        return rounded
    if isinstance(value, float):
        value = format(value, '.15g').replace('.', ',')
    if isinstance(value, datetime):
        if kind.startswith('dm_'):
            return value.strftime('%d.%m.%Y')
        return value.strftime('%d.%m.%Y %H:%M:%S')
    if isinstance(value, date):
        return value.strftime('%d.%m.%Y')
    text = str(value)
    short_code = (kind.startswith('dm_') and index in (4, 5)) or (
        kind == 'semper' and index == 2 or kind == 'almacare' and index == 5)
    if len(text.encode('utf-16-le')) > (256 if short_code else 510):
        raise ValueError
    return text


def check_date(value, pattern):
    try:
        parsed = datetime.strptime(value, pattern)
        if parsed.strftime('%d.%m.%Y') != value[:10]:
            raise ValueError
    except ValueError as error:
        raise ValueError(f'Проверьте дату «{value}».') from error


def validate_row(kind, row):
    if kind.startswith('dm_'):
        if (row[0] or '').endswith(' BY' if kind == 'dm_kz' else ' KZ'):
            raise ValueError('Страна завода не совпадает с выбранной страной.')
        if not re.fullmatch(r'(0[1-9]|[1-4]\d|5[0-3])\.\d{4}', row[9]):
            raise ValueError('Проверьте неделю ожидания. Пример — 04.2027.')
        if row[9].endswith('.0000'):
            raise ValueError('Проверьте год недели ожидания.')
        check_date(row[8], '%d.%m.%Y')
    elif kind == 'almacare':
        check_date(row[1], '%d.%m.%Y %H:%M:%S')
    else:
        order = re.fullmatch(r'Заказ клиента .+ от (.+), (.+)', row[1])
        if not order:
            raise ValueError('Проверьте заказ клиента и дату отгрузки.')
        check_date(order[1], '%d.%m.%Y %H:%M:%S')
        check_date(order[2], '%d.%m.%Y')


def parse_rows(rows, kind):
    header_size = 2 if kind == 'semper' else 6
    headers = [[str(value or '').strip() for value in next(rows, ())] for _ in range(header_size)]
    order = column_order(kind, *headers[-2:])
    # В первых книгах Almacare номера заказа ещё не было.
    number_col = None
    if kind == 'almacare' and 'Заказ клиента.Номер' in headers[-1]:
        number_col = headers[-1].index('Заказ клиента.Номер')
    result = []
    for line, raw in enumerate(rows, header_size + 1):
        if all(value is None or not str(value).strip() for value in raw) or str(raw[0]).strip() == 'Итого':
            continue
        row = []
        for index, source in enumerate(order):
            column = COLUMNS[kind][index].replace('#', '.')
            try:
                value = cell_value(raw[source], kind, index)
            except (ValueError, IndexError) as error:
                raise ValueError(f'Строка {line}. Проверьте значение в столбце «{column}».') from error
            if value is None and index in REQUIRED[kind]:
                raise ValueError(f'Строка {line}. Заполните «{column}».')
            row.append(value)
        try:
            validate_row(kind, row)
        except ValueError as error:
            raise ValueError(f'Строка {line}. {error}') from error
        if kind == 'almacare':
            try:
                number = cell_value(raw[number_col], kind, 14) if number_col is not None else None
            except (IndexError, ValueError) as error:
                raise ValueError(f'Строка {line}. Проверьте номер заказа.') from error
            row.append(number)
        result.append(tuple(row))
    if not result:
        raise ValueError('В файле нет строк для загрузки.')
    return result


def read_report(file, kind):
    if kind not in COLUMNS:
        raise ValueError('Неизвестный отчёт Service Level.')
    suffix = Path(file.name).suffix.lower()
    dm = kind.startswith('dm_')
    file.seek(0)
    try:
        if dm and suffix == '.xlsb':
            with open_workbook(file) as book:
                if DM_SHEET not in book.sheets:
                    raise ValueError(f'В файле нет листа «{DM_SHEET}».')
                with book.get_sheet(DM_SHEET) as sheet:
                    return parse_rows((tuple(cell.v for cell in row) for row in sheet.rows()), kind)
        if suffix != '.xlsx':
            raise ValueError('Выберите файл .xlsx или .xlsb.' if dm else 'Выберите файл .xlsx.')
        book = load_workbook(file, read_only=True, data_only=True, keep_links=False)
        try:
            if dm and DM_SHEET not in book.sheetnames:
                raise ValueError(f'В файле нет листа «{DM_SHEET}».')
            sheet = book[DM_SHEET] if dm else book.worksheets[0]
            return parse_rows(sheet.values, kind)
        finally:
            book.close()
    except (BadZipFile, OSError, KeyError, IndexError, SyntaxError) as error:
        raise ValueError('Не удалось прочитать файл Excel. Проверьте формат и содержимое.') from error


def report_period(kind, rows):
    if kind.startswith('dm_'):
        weeks = {row[9] for row in rows}
        return ', '.join(sorted(weeks, key=lambda week: (week[3:], week[:2])))
    dates = {row[1][:10] if kind == 'almacare' else row[1][-10:] for row in rows}
    dates = sorted(dates, key=lambda day: (day[6:], day[3:5], day[:2]))
    return dates[0] if len(dates) == 1 else f'{dates[0]} – {dates[-1]}'


def position(kind, row):
    if kind == 'almacare':
        # Время в разных книгах бывает как 7:35:15 и как 07:35:15.
        stamp = datetime.strptime(row[1], '%d.%m.%Y %H:%M:%S')
        return row[3].casefold(), stamp, row[5].casefold()
    return row[4].casefold(), row[5].casefold()  # Документ закупки и материал


def semper_key(row):
    # Пробелы и ведущий ноль в часах не создают новую позицию.
    client, order, sku, reason = (' '.join(value.split()).casefold() for value in row[:4])
    order = re.sub(r' (\d):', r' 0\1:', order)
    return client, order, sku, reason


def semper_additions(rows, existing):
    # Один заказ может содержать несколько строк с одним и тем же артикулом.
    # Без номера строки нельзя заменять одну из них по сумме или количеству.
    saved = defaultdict(set)
    incoming = defaultdict(set)
    for row in existing:
        saved[semper_key(row)].add(row[4:])
    for row in rows:
        group = incoming[semper_key(row)]
        if row[4:] in group:
            raise ValueError(f'В файле Semper повторяется {row[1]}, артикул {row[2]}.')
        group.add(row[4:])

    added = []
    for row in rows:
        key = semper_key(row)
        if row[4:] in saved[key]:
            continue
        if not saved[key].issubset(incoming[key]):
            raise ValueError(f'Проверьте {row[1]}, артикул {row[2]}. В базе уже есть другая строка.')
        added.append(row)
    return added


def index_rows(kind, rows):
    positions, barcodes = {}, {}
    for row in rows:
        key = position(kind, row)
        if key in positions:
            raise ValueError(f'Позиция повторяется. Проверьте {row[1] if kind == "almacare" else row[4]}, '
                             f'артикул {key[-1]}.')
        positions[key] = row
        if kind == 'almacare' and row[6]:
            barcode = key[:2] + (row[6],)
            if barcode in barcodes:
                raise ValueError(f'В заказе {row[1]} повторяется штрихкод {row[6]}. Проверьте артикулы.')
            barcodes[barcode] = row
    return positions, barcodes


def match_almacare(key, row, saved, barcodes, incoming):
    old = saved.get(key)
    # Если изменился только артикул, узнаём позицию по клиенту, времени и EAN.
    by_ean = barcodes.get(key[:2] + (row[6],))
    if by_ean and old != by_ean:
        same_details = by_ean[:1] + by_ean[2:5] + by_ean[6:14] == row[:1] + row[2:5] + row[6:14]
        if old or position('almacare', by_ean) in incoming or not same_details:
            raise ValueError(f'Проверьте смену артикула для штрихкода {row[6]} в заказе {row[1]}.')
        return by_ean
    if old and (old[0], old[2], old[4:7]) != (row[0], row[2], row[4:7]):
        raise ValueError(f'Изменились реквизиты заказа {row[1]}, артикул {row[5]}.')
    return old


def check_almacare_period(incoming, saved, updates):
    # У Almacare нет даты формирования отчёта. Дата последнего заказа —
    # только признак возможного повтора старой выгрузки.
    last_file = max(key[1] for key in incoming)
    last_saved = max(key[1] for key in saved)
    if last_file > last_saved:
        return
    for old, new in updates:
        # В старых выгрузках номера заказа не было. Его можно добавить без изменения остальных полей.
        if old[14] is None and new[14] and old[:14] == new[:14]:
            continue
        decrease = any((new[i] or 0) < (old[i] or 0) for i in (7, 8, 9, 10))
        if last_file < last_saved or old[5] != new[5] or decrease:
            raise ValueError('В базе уже есть данные Almacare за этот период. Проверьте версию выгрузки.')


def prepare_changes(kind, rows, existing):
    if kind == 'semper':
        return semper_additions(rows, existing), []

    saved, barcodes = index_rows(kind, existing)
    incoming, _ = index_rows(kind, rows)
    added, updates = [], []
    for key, row in incoming.items():
        if kind == 'almacare':
            old = match_almacare(key, row, saved, barcodes, incoming)
            if old:
                if old[14] and row[14] and old[14] != row[14]:
                    raise ValueError(f'Разные номера заказа у клиента {row[3]} за {row[1]}.')
                row = (row[0], old[1], *row[2:14], row[14] or old[14])
        else:
            old = saved.get(key)
            if old and old[:11] != row[:11]:
                raise ValueError(f'Изменился заказ {row[4]}, материал {row[5]}. Проверьте выгрузку.')
            if old and row[11] == old[11] and abs(row[12] - old[12]) <= Decimal('1e-12'):
                row = old
            if old and row[11] < old[11]:
                raise ValueError(f'В базе приёмка выше, чем в файле. Проверьте версию отчёта, '
                                 f'заказ {row[4]}, материал {row[5]}.')

        if old is None:
            added.append(row)
        elif row != old:
            updates.append((old, row))

    if kind == 'almacare' and updates:
        check_almacare_period(incoming, saved, updates)
    return added, updates


def sql_row(kind, row, target_id=None):
    record = dict(zip(FIELDS[kind], row, strict=True))
    record['target_id'] = target_id
    if kind.startswith('dm_'):
        record['creation_date'] = datetime.strptime(row[8], '%d.%m.%Y').date().isoformat()
    elif kind == 'almacare':
        record['order_at'] = position(kind, row)[1].isoformat()
    else:
        stamp, day = row[1].rsplit(' от ', 1)[1].rsplit(', ', 1)
        record['order_at'] = datetime.strptime(stamp, '%d.%m.%Y %H:%M:%S').isoformat()
        record['shipment_date'] = datetime.strptime(day, '%d.%m.%Y').date().isoformat()
    return record


def import_report(kind, rows, confirmation=''):
    name = SQL_NAMES[kind]
    fields = ', '.join(f'[{field}]' for field in FIELDS[kind])
    # При подтверждении держим блокировку от повторной сверки до конца записи.
    lock = ' WITH (TABLOCKX, HOLDLOCK)' if confirmation else ''
    with transaction.atomic(using='ideal'), connections['ideal'].cursor() as cursor:
        cursor.execute(f'SELECT id, {fields} FROM [08_SL].[SL_DATA_{name}]{lock}')
        existing = []
        targets = {}
        for pk, *values in cursor.fetchall():
            row = tuple(cell_value(value, kind, i) for i, value in enumerate(values))
            existing.append(row)
            if confirmation and kind != 'semper':
                targets[row] = pk, values
        added, updates = prepare_changes(kind, rows, existing)
        # Подписываем и прежние значения. Разрешение относится к одному составу изменений.
        digest = sha256(repr((kind, rows, added, updates)).encode()).hexdigest()
        signer = signing.TimestampSigner(salt='export_service.sl.ideal')
        if confirmation:
            try:
                previous = signer.unsign(confirmation, max_age=900)
            except signing.BadSignature:
                previous = None
            if previous != digest:
                raise ValueError('Данные изменились или время проверки истекло. Выберите файл ещё раз.')
            changes = [sql_row(kind, row) for row in added]
            for old, row in updates:
                pk, original = targets[old]
                record = sql_row(kind, row, pk)
                # Для сверки с Excel убираем пробелы, но процедура сравнивает текст с оригиналом в IDEAL.
                for field, before, raw in zip(FIELDS[kind], old, original, strict=True):
                    if isinstance(raw, str) and record[field] == before:
                        record[field] = raw
                changes.append(record)
            payload = json.dumps(changes, ensure_ascii=False, default=lambda n: format(n, 'f'), allow_nan=False)
            cursor.execute(f'EXEC [08_SL].[SL_PROC_MERGE_{name}] %s, %s, %s',
                           [payload, len(added), len(updates)])
            if tuple(cursor.fetchone()) != (len(added), len(updates)):
                raise ValueError('Количество записанных строк отличается от предварительной проверки.')

    return {
        'added': len(added), 'updated': len(updates),
        'unchanged': len(rows) - len(added) - len(updates),
        'sku_changes': sum(old[5] != row[5] for old, row in updates) if kind == 'almacare' else 0,
        'order_numbers_added': sum(1 for old, row in updates if old[14] is None and row[14])
                               if kind == 'almacare' else 0,
        'decreases': sum((row[9] or 0) < (old[9] or 0) for old, row in updates) if kind == 'almacare' else 0,
        'confirmation': signer.sign(digest) if not confirmation and (added or updates) else '',
    }


@require_http_methods(['GET', 'POST'])
def sl_page(request):
    if request.method == 'GET':
        return render(request, 'export_service/sl_page.html', {'reports': REPORTS})

    form = FileUploadForm(request.POST, request.FILES)
    if not form.is_valid() or len(request.FILES.getlist('file')) != 1:
        return JsonResponse({'message': 'Выберите один файл и вид отчёта.'}, status=400)

    data = form.cleaned_data
    kind = data['form_name']
    try:
        rows = read_report(data['file'], kind)
        period = report_period(kind, rows)
        result = import_report(kind, rows, data['confirmation'])
    except ValueError as error:
        return JsonResponse({'message': str(error)[:400]}, status=400)
    except DatabaseError:
        logger.exception('Ошибка загрузки Service Level (%s)', kind)
        return JsonResponse({'message': 'Не удалось завершить операцию в IDEAL. Обратитесь к инженеру данных.'},
                            status=500)

    return JsonResponse({'period': period, **result})
