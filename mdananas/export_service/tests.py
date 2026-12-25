import io
import json
from datetime import date, datetime
from decimal import Decimal
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase
from django.urls import reverse
from openpyxl import Workbook

from .views.ge_views import write_excel_csv
from .views.sl_views import import_report, prepare_changes, read_report, report_period, sql_row


def convert(workbook, filename, kind):
    source = io.BytesIO()
    workbook.save(source)
    source.name = filename
    source.seek(0)
    output = io.StringIO(newline='')
    write_excel_csv(source, kind, output)
    return output.getvalue()


class GeorgiaExcelTests(SimpleTestCase):
    def test_competitor_report_is_rejected_as_own_sales(self):
        book = Workbook()
        book.active.append(['დასახელება(ინგლისურად)', 'გენერიული დასახელება(ლათინურად)', 'თარიღი',
                            'საქონელი', 'რაოდენობა', 'თანხა', 'საწყობი'])
        book.active.append(['Pear', None, date(2026, 10, 1), 'Gerber Pear', 1, 12, 'Depo 8'])
        with self.assertRaisesMessage(ValueError, 'продажи конкурентов'):
            convert(book, 'Sales.xlsx', 'sales')

    def test_sales_preserves_historical_material_key_and_zero_price(self):
        book = Workbook()
        book.active.append(['დასახელება(ინგლისურად)', 'თარიღი', 'საქონელი', 'რაოდენობა', 'თანხა', 'საწყობი'])
        book.active.append(['Porridge', "'01/10/2026'", 'SKU "Apple"', 2, 0, 'склад '])
        self.assertEqual(convert(book, 'Sales.xlsx', 'sales'),
                         'eng;date;material;sales;value;store_ge\r\n'
                         'Porridge;\'01/10/2026\';"SKU ""Apple""";2;0;склад \r\n')

    def test_stock_uses_sheet_date_for_every_lot(self):
        book = Workbook()
        for title, count in [('03,10', 2), ('10,10', 1)]:
            sheet = book.active if title == '03,10' else book.create_sheet()
            sheet.title = title
            sheet.append(['დასახელება(ინგლისურად)', 'საქონელი', 'ვადა', 'საწყობი', 'რაოდენობა'])
            for lot in range(count):
                sheet.append(['Pear', 'SKU', date(2028, 1, 1 + lot), 'A', 1.5])
        self.assertEqual(convert(book, 'Stock 10.2026.xlsx', 'stock'),
                         'eng;material;store_ge;stock;date\r\n'
                         'Pear;SKU;A;1,5;03.10.2026\r\n'
                         'Pear;SKU;A;1,5;03.10.2026\r\n'
                         'Pear;SKU;A;1,5;10.10.2026\r\n')


class GeorgiaMappingTests(SimpleTestCase):
    def post_mapping(self, cu_id):
        return self.client.post(reverse('ge_page'), {
            'form_name': 'sku_map', 'pivot_id': 1, 'root_cu_id': cu_id,
        }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')

    def test_refuses_standalone_ge_card_creation(self):
        response = self.client.post(reverse('ge_page'), {
            'form_name': 'sku_ref', 'root_sku_id': 1,
            'translation': 'Fruit bar', 'shipment': 'RU',
        }, HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(response.status_code, 400)

    @patch('export_service.views.ge_views.GE_PIVOT_SKU.objects.filter')
    def test_saves_only_cu_without_a_ge_card(self, find_pivot):
        pivot = find_pivot.return_value
        pivot.filter.return_value.update.return_value = 1

        self.assertEqual(self.post_mapping(2).json()['status'], 'success')
        find_pivot.assert_called_once_with(pk=1)
        pivot.filter.assert_called_once_with(root_cu_id=None)
        pivot.filter.return_value.update.assert_called_once_with(root_cu_id=2)

    @patch('export_service.views.ge_views.GE_PIVOT_SKU.objects.filter')
    def test_retry_accepts_only_the_existing_cu(self, find_pivot):
        pivot = find_pivot.return_value
        pivot.filter.return_value.update.return_value = 0
        pivot.filter.return_value.exists.return_value = True
        self.assertEqual(self.post_mapping(2).json()['status'], 'success')
        pivot.filter.assert_called_with(root_cu_id=2)

        pivot.filter.return_value.exists.return_value = False
        self.assertEqual(self.post_mapping(3).status_code, 400)
        pivot.filter.assert_called_with(root_cu_id=3)


def read_book(book, kind):
    file = io.BytesIO()
    book.save(file)
    file.name = 'Отчёт.XLSX'
    return read_report(file, kind)


def dm_book(country):
    book = Workbook()
    sheet = book.create_sheet('Заводы (полный)')
    sheet['K5'] = 'Стоимость заказа на поставку нетто в валюте заказа на пост.'
    sheet['L5'] = 'Стоимость ПМ нетто в валюте заказа на поставку'
    sheet['M5'] = '% выполнения'
    plant = 'Завод ООО' if country == 'KZ' else 'Завод'
    currency = 'KZT' if country == 'KZ' else None
    sheet.append([plant, 'Категория - уровень 2', 'Поставщик', None, 'Документ закупки',
                  'Материал', None, 'Бренд', 'Дата создания', 'Неделя ожидания', currency, currency, '%'])
    sheet.append([f'Магазин {country}', 'Питание', '001', 'Поставщик', 123, '004', 'Каша',
                  'Semper', '25.01.2027', '05.2027', '20,50', 0, 0])
    return book


class ServiceLevelExcelTests(SimpleTestCase):
    def test_dm_reads_hidden_rows_and_keeps_zero_receipts(self):
        for country in ('BY', 'KZ'):
            with self.subTest(country=country):
                book = dm_book(country)
                book.worksheets[1].row_dimensions[7].hidden = True
                book.worksheets[1].append([None] * 13)
                row, = read_book(book, 'dm_' + country.lower())
                self.assertEqual(row[4:6], ('123', '004'))
                self.assertEqual(row[9:], ('05.2027', Decimal('20.50'), 0, 0))
                self.assertTrue(all(isinstance(value, Decimal) for value in row[10:]))

    def test_dm_preserves_decimal_precision_and_rejects_lossy_amounts(self):
        book = dm_book('BY')
        sheet = book.worksheets[1]
        sheet['K7'], sheet['L7'], sheet['M7'] = '123456789012345678,123456', '0,000001', '66,666666666666667'
        row, = read_book(book, 'dm_by')
        self.assertEqual(row[10:], (Decimal('123456789012345678.123456'), Decimal('0.000001'),
                                    Decimal('66.666666666666667')))
        for value in ['0,0000001', '1000000000000000000']:
            sheet['K7'] = value
            with self.assertRaisesMessage(ValueError, 'Строка 7'):
                read_book(book, 'dm_by')

    def test_dm_rejects_wrong_country_and_shifted_headers(self):
        book = dm_book('BY')
        with self.assertRaisesMessage(ValueError, 'страну'):
            read_book(book, 'dm_kz')
        book.worksheets[1]['E6'] = 'Материал'
        with self.assertRaisesMessage(ValueError, 'заголовки'):
            read_book(book, 'dm_by')

    def test_dm_reports_invalid_values_with_the_row_number(self):
        for cell, value in [('E7', None), ('F7', ' '), ('I7', '31.02.2027'), ('J7', '54.2027'),
                            ('J7', '01.0000'), ('K7', 'NaN'), ('L7', 'ошибка'), ('M7', None)]:
            with self.subTest(cell=cell):
                book = dm_book('KZ')
                book.worksheets[1][cell] = value
                with self.assertRaisesMessage(ValueError, 'Строка 7'):
                    read_book(book, 'dm_kz')

    def test_dm_rejects_empty_report(self):
        book = dm_book('BY')
        book.worksheets[1].delete_rows(7)
        with self.assertRaisesMessage(ValueError, 'нет строк'):
            read_book(book, 'dm_by')

    def test_almacare_selects_columns_by_name_and_skips_totals(self):
        book = Workbook()
        sheet = book.active
        for _ in range(5):
            sheet.append([])
        sheet.append(['Склад', 'Заказ клиента.Дата', 'Контрагент', 'Клиент', 'Номенклатура',
                      'Номенклатура.Артикул ', 'Штрихкод', 'Заказ клиента.Номер', 'Кол-во заказано',
                      'Сумма заказа', 'Кол-во отгружено', 'Сумма отгружено', '% выполнения',
                      'Сумма заказа в закуп ценах', 'Сумма отгружено в закуп ценах'])
        sheet.append(['Склад', '01.07.2026 7:35:15', 'Сеть', 'Магазин ', 'Каша', 'A1', None, '0001-000123', 12])
        sheet.append(['Итого'])
        row, = read_book(book, 'almacare')
        self.assertEqual(row[1:6], ('01.07.2026 7:35:15', 'Сеть', 'Магазин', 'Каша', 'A1'))
        self.assertEqual(row[6:11], (None, 12, None, None, None))
        self.assertEqual(row[14], '0001-000123')
        sheet.delete_cols(8)
        old_row, = read_book(book, 'almacare')
        self.assertEqual(old_row, (*row[:14], None))

    def test_semper_separates_order_from_numeric_sku_and_keeps_negative_shipment(self):
        book = Workbook()
        sheet = book.active
        sheet.append(['Клиент', 'Номенклатура.Артикул', 'Заказ клиента, Дата отгрузки', 'Причина отмены',
                      'Заказано', None, None, 'Отгружено', None, None, 'Отклонение', None, None,
                      'Уровень выполнения заказа', None, 'Уровень выполнения заказа (промо)', None,
                      'Процент штрафа', None, 'Процент штрафа (промо)', None, 'Сумма штрафа', None,
                      'Сумма штрафа (за опоздание)', 'Сумма штрафа (за несвоевременное предоставление док)',
                      'Сумма штрафа (за несоответствие цен в док)', 'Сумма штрафа (Итог)'])
        sheet.append([None] * 4 + ['Количество', 'Количество упаковок', 'Сумма'] * 3
                     + ['Соглашение', 'Факт'] * 5 + [None] * 4 + ['Вина'])
        order = 'Заказ клиента Т-001 от 01.06.2026 10:00:00, 03.06.2026'
        sheet.append(['Клиент', 12345, order, 'Недопоставка', None, None, None, -6, -1.43, -15.5, 6, 1.43, 15.5,
                      None, 'Деление на 0'])
        sheet.append(['Итого', None, None, None, 999])
        row, = read_book(book, 'semper')
        self.assertEqual(row[1:3], (order, '12345'))
        self.assertEqual(row[7:13], tuple(map(Decimal, ('-6', '-1.43', '-15.5', '6', '1.43', '15.5'))))
        self.assertEqual(row[14], 'Деление на 0')
        sheet['B3'] = None
        with self.assertRaisesMessage(ValueError, 'Строка 3'):
            read_book(book, 'semper')


def dm(document='123', received=0, week='49.2026'):
    return ('Магазин', 'Питание', '1', 'Поставщик', document, '002', 'Каша', 'Semper',
            '01.12.2026', week, Decimal('100.000000'), Decimal(received).quantize(Decimal('0.000001')),
            Decimal(received).quantize(Decimal('1e-15')))


def almacare(sku='A1', stamp='01.07.2026 7:30:00', client='Магазин', shipped=1, number=None):
    return ('Склад', stamp, 'Сеть', client, 'Каша', sku, '001', 1, 100, shipped, 100 * shipped,
            None, None, None, number)


class ServiceLevelImportTests(SimpleTestCase):
    def test_dm_keeps_missing_positions_and_updates_receipts(self):
        for kind in ['dm_kz', 'dm_by']:
            old, received, new = dm(), dm(received=100), dm('124', week='50.2026')
            self.assertEqual(prepare_changes(kind, [received, new], [old, dm('125')]),
                             ([new], [(old, received)]))
            self.assertEqual(prepare_changes(kind, [received], [received, new]), ([], []))
            with self.assertRaisesMessage(ValueError, 'приёмка'):
                prepare_changes(kind, [old], [received])
            with self.assertRaisesMessage(ValueError, 'повторяется'):
                prepare_changes(kind, [old, received], [])

    def test_weeks_are_sorted_across_years(self):
        rows = [dm(week='01.2027'), dm(week='53.2026')]
        self.assertEqual(report_period('dm_by', rows), '53.2026, 01.2027')

    def test_almacare_matches_barcode_only_for_the_same_order(self):
        old, changed = almacare(), almacare(sku='A2')
        missing = almacare(client='Другой магазин')
        later = almacare(stamp='31.07.2026 12:00:01')
        self.assertEqual(prepare_changes('almacare', [changed, later], [old, missing]),
                         ([later], [(old, changed)]))
        with self.assertRaisesMessage(ValueError, 'версию'):
            prepare_changes('almacare', [old], [changed, later])
        with self.assertRaisesMessage(ValueError, 'штрихкод'):
            prepare_changes('almacare', [changed, old], [])

    def test_almacare_normalizes_hour_and_rejects_a_stale_decrease(self):
        current = almacare()
        equivalent = almacare(stamp='01.07.2026 07:30:00')
        self.assertEqual(prepare_changes('almacare', [current], [equivalent]), ([], []))
        with self.assertRaisesMessage(ValueError, 'версию'):
            prepare_changes('almacare', [almacare(shipped=0)], [current])

    def test_almacare_old_file_can_only_fill_in_a_missing_order_number(self):
        old, numbered = almacare(), almacare(number='0001-001')
        later = almacare(stamp='01.08.2026 12:00:00')
        self.assertEqual(prepare_changes('almacare', [numbered], [old, later]), ([], [(old, numbered)]))
        self.assertEqual(prepare_changes('almacare', [old], [numbered, later]), ([], []))
        with self.assertRaisesMessage(ValueError, 'номера заказа'):
            prepare_changes('almacare', [almacare(number='0001-002')], [numbered, later])
        for changed in (almacare(shipped=2, number='0001-001'), almacare(sku='A2', number='0001-001')):
            with self.assertRaisesMessage(ValueError, 'версию'):
                prepare_changes('almacare', [changed], [old, later])

    @patch('export_service.views.sl_views.transaction.atomic')
    @patch('export_service.views.sl_views.connections')
    def test_almacare_counts_order_numbers_added_to_existing_rows(self, connections, atomic):
        cursor = connections['ideal'].cursor.return_value.__enter__.return_value
        old = almacare()
        cursor.fetchall.return_value = [(9, old[0], datetime(2026, 7, 1, 7, 30), *old[2:])]
        cursor.fetchone.return_value = (1, 1)
        rows = [almacare(number='0001-001'), almacare(client='Другой магазин', number='0001-002')]
        preview = import_report('almacare', rows)
        self.assertEqual(preview['order_numbers_added'], 1)
        result = import_report('almacare', rows, preview['confirmation'])
        self.assertEqual(result['order_numbers_added'], 1)
        payload, added, updated = cursor.execute.call_args.args[1]
        new, existing = json.loads(payload)
        self.assertEqual((added, updated), (1, 1))
        self.assertIsNone(new['target_id'])
        self.assertEqual(existing['target_id'], 9)
        self.assertEqual(existing['order_number'], '0001-001')
        self.assertEqual(existing['order_at'], '2026-07-01T07:30:00')

    @patch('export_service.views.sl_views.transaction.atomic')
    @patch('export_service.views.sl_views.connections')
    def test_almacare_keeps_original_text_when_adding_order_numbers(self, connections, atomic):
        cursor = connections['ideal'].cursor.return_value.__enter__.return_value
        rows = [almacare(sku='A1', number='0001-001'),
                almacare(sku='A2', client='Магазин 2', number='0001-002')]
        cursor.fetchall.return_value = [
            (pk, row[0], datetime(2026, 7, 1, 7, 30), ' Сеть', row[3], 'Каша ', *row[5:11], '', None, None, None)
            for pk, row in enumerate(rows, 1)
        ]
        cursor.fetchone.return_value = (0, 2)
        preview = import_report('almacare', rows)
        self.assertEqual(preview['order_numbers_added'], 2)
        import_report('almacare', rows, preview['confirmation'])
        payload, added, updated = cursor.execute.call_args.args[1]
        self.assertEqual((added, updated), (0, 2))
        for pk, item in enumerate(json.loads(payload), 1):
            self.assertEqual(item['target_id'], pk)
            self.assertEqual(item['counterparty'], ' Сеть')
            self.assertEqual(item['product_name'], 'Каша ')
            self.assertEqual(item['fulfillment_raw'], '')
            self.assertEqual(item['order_number'], rows[pk - 1][14])

        changed = (*rows[0][:2], 'Другая сеть', *rows[0][3:])
        with self.assertRaisesMessage(ValueError, 'реквизиты'):
            import_report('almacare', [changed])

    @patch('export_service.views.sl_views.transaction.atomic')
    @patch('export_service.views.sl_views.connections')
    def test_dm_keeps_original_supplier_when_receipt_changes(self, connections, atomic):
        cursor = connections['ideal'].cursor.return_value.__enter__.return_value
        old = dm()
        cursor.fetchall.return_value = [
            (42, *old[:3], ' Поставщик', *old[4:8], date(2026, 12, 1), *old[9:])
        ]
        cursor.fetchone.return_value = (0, 1)
        rows = [dm(received=95)]
        for kind in ('dm_by', 'dm_kz'):
            preview = import_report(kind, rows)
            import_report(kind, rows, preview['confirmation'])
            item, = json.loads(cursor.execute.call_args.args[1][0])
            self.assertEqual(item['supplier_name'], ' Поставщик')
            self.assertEqual(item['receipt_amount'], '95.000000')
            self.assertEqual(item['creation_date'], '2026-12-01')

    def test_semper_keeps_two_different_lines_of_one_order(self):
        order = 'Заказ клиента Т-001 от 01.06.2026 09:00:00, 03.06.2026'
        key = ('Клиент', order, '001', 'Причина')
        a, b = (*key, 10), (*key, 20)
        self.assertEqual(prepare_changes('semper', [a, b], []), ([a, b], []))
        self.assertEqual(prepare_changes('semper', [a, b], [a]), ([b], []))
        repeat = ('Клиент', order.replace(' 09:', ' 9:'), '001', 'Причина', 10)
        self.assertEqual(prepare_changes('semper', [repeat], [a, b]), ([], []))
        with self.assertRaises(ValueError):
            prepare_changes('semper', [a, a], [])
        with self.assertRaises(ValueError):
            prepare_changes('semper', [b], [a])
        record = sql_row('semper', (*a, *([None] * 23)))
        self.assertEqual(record['order_at'], '2026-06-01T09:00:00')
        self.assertEqual(record['shipment_date'], '2026-06-03')

    @patch('export_service.views.sl_views.transaction.atomic')
    @patch('export_service.views.sl_views.connections')
    def test_confirmation_cannot_apply_another_file_or_stale_preview(self, connections, atomic):
        cursor = connections['ideal'].cursor.return_value.__enter__.return_value
        cursor.fetchall.return_value = []
        token = import_report('dm_kz', [dm()])['confirmation']
        with self.assertRaisesMessage(ValueError, 'изменились'):
            import_report('dm_kz', [dm('other')], token)
        cursor.fetchall.return_value = [(42, *dm())]
        with self.assertRaisesMessage(ValueError, 'изменились'):
            import_report('dm_kz', [dm()], token)
        for call in cursor.execute.call_args_list:
            self.assertTrue(call.args[0].startswith('SELECT'))

    @patch('export_service.views.sl_views.transaction.atomic')
    @patch('export_service.views.sl_views.connections')
    def test_preview_is_read_only_and_approved_write_uses_parameters(self, connections, atomic):
        cursor = connections['ideal'].cursor.return_value.__enter__.return_value
        old = dm()
        cursor.fetchall.return_value = [(42, *old[:8], date(2026, 12, 1), *old[9:])]
        cursor.fetchone.return_value = (1, 1)
        rows = [dm('0124'), dm(received='95.125')]
        preview = import_report('dm_by', rows)
        self.assertEqual(cursor.execute.call_count, 1)
        self.assertIn('FROM [08_SL].[SL_DATA_DM_BY]', cursor.execute.call_args.args[0])
        self.assertEqual((preview['added'], preview['updated']), (1, 1))
        result = import_report('dm_by', rows, preview['confirmation'])
        self.assertFalse(result['confirmation'])
        self.assertIn('TABLOCKX', cursor.execute.call_args_list[1].args[0])
        sql, params = cursor.execute.call_args.args
        self.assertEqual(sql, 'EXEC [08_SL].[SL_PROC_MERGE_DM_BY] %s, %s, %s')
        self.assertEqual(params[1:], [1, 1])
        new, update = json.loads(params[0])
        self.assertIsNone(new['target_id'])
        self.assertEqual(new['purchase_document'], '0124')
        self.assertEqual(new['fulfillment_pct'], '0.000000000000000')
        self.assertEqual(update['target_id'], 42)
        self.assertEqual(update['creation_date'], '2026-12-01')
        self.assertEqual(update['receipt_amount'], '95.125000')
        self.assertEqual(update['fulfillment_pct'], '95.125000000000000')
        cursor.fetchone.return_value = (1, 0)
        with self.assertRaisesMessage(ValueError, 'Количество записанных строк'):
            import_report('dm_by', rows, preview['confirmation'])

    def test_page_has_four_uploads_and_rejects_unknown_report(self):
        url = reverse('sl_page')
        self.assertEqual(url, '/export/sl/')
        self.assertContains(self.client.get(url), 'type="file"', count=4)
        file = SimpleUploadedFile('test.xlsx', b'not a workbook')
        response = self.client.post(url, {'form_name': 'other', 'file': file})
        self.assertEqual(response.status_code, 400)
