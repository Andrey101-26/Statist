import io
import json
import tempfile
import unittest
from pathlib import Path

from app import create_app


EXAMPLES = Path(__file__).resolve().parents[1] / 'import_examples'


class ReportImportTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.app = create_app(Path(work.name) / 'reports.sqlite3', testing=True)
        self.store = self.app.extensions['store']
        self.client = self.app.test_client()
        access = self.app.extensions['access']
        user = access.register(access.invite('coordinator', bootstrap=True),
                               'coordinator', 'report-test-password')
        self.client.get('/login')
        with self.client.session_transaction() as session:
            session['user_id'] = user['id']
            self.csrf = session['csrf']
        result = self.client.post('/report-import', data=dict(
            csrf=self.csrf, action='template', name='Тестовый шаблон'))
        self.assertEqual(result.status_code, 302)

    def upload(self, filename, period, kind):
        response = self.client.post('/report-import', data=dict(
            csrf=self.csrf, action='upload', source='Открытый отчёт', template='1',
            period=period, kind=kind,
            file=(io.BytesIO((EXAMPLES / filename).read_bytes()), filename)))
        self.assertEqual(response.status_code, 302, response.get_data(as_text=True))
        self.assertEqual(self.client.get(response.location).status_code, 200)
        return self.store.query('SELECT * FROM imported_reports')[0]

    def test_excel_preview_edit_and_confirm(self):
        draft = self.upload('miloserdie-2024-q4.xlsx', '2024-Q4', 'flow')
        self.assertEqual(draft['confirmed'], 0)
        rows = json.loads(draft['rows'])
        self.assertEqual(len(rows), 6)
        self.assertEqual(rows[1]['count'], '2000')
        form = dict(csrf=self.csrf, action='confirm', id=draft['id'],
                    use1='1', item1=rows[1]['item'], count1='2001', unit1='бут.')
        self.assertEqual(self.client.post('/report-import', data=form).status_code, 302)
        saved = self.store.query('SELECT * FROM imported_reports')[0]
        self.assertEqual(saved['confirmed'], 1)
        self.assertEqual([r['count'] for r in json.loads(saved['rows'])], ['2001'])
        self.assertEqual(self.client.post('/report-import', data=form).status_code, 422)
        self.assertEqual(self.store.query('SELECT * FROM movements'), [])

    def test_image_reads_quantities_for_selected_year(self):
        draft = self.upload('wfp-stock-table.png', '2024', 'stock')
        rows = json.loads(draft['rows'])
        self.assertEqual([row['count'] for row in rows], ['119.2','915.7','85.7','137.7','46.5'])
        self.assertTrue(all(row['unit'] == 'тыс. т' for row in rows))

    def test_import_requires_coordinator(self):
        guest = self.app.test_client()
        self.assertIn('/login', guest.get('/report-import').location)
