from contextlib import closing
from functools import partial
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import argparse
from datetime import date
import json
import logging
import re
import sqlite3
import uuid
import webbrowser
from urllib.parse import parse_qs

ROOT = Path(__file__).resolve().parent
DB = ROOT / 'company.sqlite'
LOG = logging.getLogger('sql')
LINES = """
WITH current_lines AS (
    SELECT l.id,l.label,l.order_id,
           COALESCE((SELECT rl.quantity FROM revision_lines rl JOIN approved_revisions r ON r.id=rl.revision_id
                     WHERE rl.line_id=l.id ORDER BY r.version DESC LIMIT 1),l.quantity) AS quantity
    FROM order_lines l
), destinations AS (
    SELECT l.id,l.label,l.order_id,ds.site_id,ds.quantity
    FROM current_lines l JOIN destination_splits ds ON ds.line_id=l.id
    UNION ALL
    SELECT l.id,l.label,l.order_id,o.site_id,l.quantity
    FROM current_lines l JOIN orders o ON o.id=l.order_id
    WHERE NOT EXISTS (SELECT 1 FROM destination_splits ds WHERE ds.line_id=l.id)
)
SELECT d.id,d.label,d.order_id,d.site_id,s.label AS site,d.quantity,
       COALESCE((SELECT SUM(sl.quantity) FROM shipment_lines sl
                 JOIN shipments sh ON sh.id=sl.shipment_id
                 WHERE sl.line_id=d.id AND sh.site_id=d.site_id
                   AND sh.voided_at IS NULL{shipment_filter}),0) AS delivered
FROM destinations d JOIN sites s ON s.id=d.site_id
"""

def ensure_schema():
    # #57 外注の受領日を入れる列がなければ追加する
    with closing(sqlite3.connect(DB.as_uri() + '?mode=rw', uri=True)) as db:
        columns = {row[1] for row in db.execute('PRAGMA table_info(outsourcing)')}
        if 'received_on' not in columns:
            with db:
                db.execute('ALTER TABLE outsourcing ADD COLUMN received_on TEXT')

class Handler(SimpleHTTPRequestHandler):
    def query(self, db, sql, params=()):
        if self.server.sql_logging:
            LOG.info('%s %s %s %s', self.command, self.path, ' '.join(sql.split()),
                     json.dumps(params, ensure_ascii=False))
        return db.execute(sql, params)

    def rows(self, db, sql, params=()):
        return [dict(row) for row in self.query(db, sql, params)]

    def send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.startswith('/api/'):
            self.run_api()
        else:
            super().do_GET()

    def do_POST(self):
        self.run_api()

    def run_api(self):
        try:
            with closing(sqlite3.connect(DB.as_uri() + '?mode=rw', uri=True)) as db:
                db.row_factory = sqlite3.Row
                db.execute('PRAGMA foreign_keys = ON')
                with db:
                    result = self.read(db) if self.command == 'GET' else self.write(db)
            self.send_json(result)
        except LookupError as error:
            self.send_json({'error': str(error)}, HTTPStatus.NOT_FOUND)
        except (ValueError, TypeError, sqlite3.IntegrityError) as error:
            self.send_json({'error': str(error)}, HTTPStatus.BAD_REQUEST)
        except sqlite3.Error:
            LOG.exception('Database operation failed')
            self.send_json({'error': 'DB処理に失敗しました'}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def read(self, db):
        path, _, query_string = self.path.partition('?')
        query = parse_qs(query_string)
        if path == '/api/master':
            return {
                'customers': self.rows(db, 'SELECT id,name FROM customers ORDER BY name'),
                'products': self.rows(db, 'SELECT id,name FROM products WHERE active=1 ORDER BY id'),
                'staff': self.rows(db, "SELECT id,name FROM staff WHERE department='production' AND active=1 ORDER BY id"),
                'sites': self.rows(db, 'SELECT id,customer_id,label FROM sites ORDER BY id'),
            }
        if path == '/api/sales/orders':
            return self.rows(db, """SELECT o.*,c.name AS customer FROM orders o
                                    JOIN customers c ON c.id=o.customer_id ORDER BY o.number""")
        if path == '/api/production/jobs':
            # #58 外注の戻り遅れ(戻り予定日を過ぎて、まだ戻っていない)だけに絞り込む
            overdue = ''
            if query.get('filter') == ['outsourcing-overdue']:
                overdue = """ WHERE EXISTS (
                                  SELECT 1 FROM outsourcing o
                                  WHERE o.job_id=j.id AND o.promised_on < date('now','localtime')
                                    AND COALESCE(o.state,'') != 'returned')"""
            # #10 取消済みの注文を含む作業は「取消」で表示
            return self.rows(db, """SELECT j.id,j.number,j.title,j.owner_id,j.due_on,s.name AS owner,
                                    CASE WHEN EXISTS(SELECT 1 FROM job_lines jl JOIN order_lines l ON l.id=jl.line_id
                                         JOIN orders o ON o.id=l.order_id WHERE jl.job_id=j.id AND o.status='cancelled')
                                         THEN 'cancelled' ELSE j.status END AS status
                                    FROM jobs j LEFT JOIN staff s ON s.id=j.owner_id""" + overdue + ' ORDER BY j.id')
        if match := re.fullmatch(r'/api/sales/orders/(\d+)', path):
            return self.line_rows(db, ' WHERE d.order_id=? ORDER BY d.id,d.site_id',
                                  (int(match[1]),))
        if match := re.fullmatch(r'/api/production/jobs/(\d+)', path):
            job_id = int(match[1])
            return self.line_rows(db, """ WHERE EXISTS (
                                          SELECT 1 FROM job_lines jl
                                          WHERE jl.line_id=d.id AND jl.job_id=?)
                                          ORDER BY d.id,d.site_id""", (job_id,), job_id)
        if match := re.fullmatch(r'/api/production/jobs/(\d+)/outsourcing', path):
            # #57 外注の受領状況
            job_id = int(match[1])
            if not self.query(db, 'SELECT 1 FROM jobs WHERE id=?', (job_id,)).fetchone():
                raise LookupError('作業指示が見つかりません')
            return self.rows(db, """SELECT o.id,o.reference,o.ordered_on,o.promised_on,
                                           o.state,o.received_on,v.name AS vendor
                                    FROM outsourcing o LEFT JOIN vendors v ON v.id=o.vendor_id
                                    WHERE o.job_id=? ORDER BY o.id""", (job_id,))
        # #16 取引条件が未登録の顧客だけ絞り込める顧客一覧
        if path == '/api/sales/customers':
            sql = """SELECT c.id,c.code,c.name,t.payment_days,t.tax_mode FROM customers c
                     LEFT JOIN customer_terms t ON t.customer_id=c.id"""
            if query.get('noterms') == ['1']:
                sql += ' WHERE t.id IS NULL'
            return self.rows(db, sql + ' ORDER BY c.code')
        # #13 #14 顧客カード(取引条件と連絡先。連絡先は役割で絞り込める)
        if match := re.fullmatch(r'/api/sales/customers/(\d+)', path):
            customer = self.query(db, 'SELECT id,code,name FROM customers WHERE id=?', (int(match[1]),)).fetchone()
            if not customer:
                raise LookupError('顧客が見つかりません')
            role = query.get('role', [''])[0]
            sql, args = 'SELECT name,email,role FROM customer_contacts WHERE customer_id=?', [customer['id']]
            if role:
                sql += ' AND role=?'
                args.append(role)
            return {
                'customer': dict(customer),
                'terms': self.rows(db, 'SELECT payment_days,tax_mode FROM customer_terms WHERE customer_id=?', (customer['id'],)),
                'contacts': self.rows(db, sql + ' ORDER BY id', args),
                'roles': [row['role'] for row in self.query(db, """SELECT DISTINCT role FROM customer_contacts
                                                                    WHERE role IS NOT NULL ORDER BY role""")],
            }
        # #17 見積一覧に明細数と合計金額
        if path == '/api/sales/quotes':
            return self.rows(db, """SELECT q.id,q.number,q.title,q.expires_on,q.status,c.name AS customer,
                                    (SELECT COUNT(*) FROM quote_lines ql WHERE ql.quote_id=q.id) AS line_count,
                                    COALESCE((SELECT SUM(ql.quantity*ql.unit_price) FROM quote_lines ql
                                              WHERE ql.quote_id=q.id),0) AS total
                                    FROM quotes q JOIN customers c ON c.id=q.customer_id ORDER BY q.number""")
        raise LookupError('APIが見つかりません')

    def line_rows(self, db, where, params, job_id=None):
        shipment_filter = ' AND sh.job_id=?' if job_id is not None else ''
        query = LINES.format(shipment_filter=shipment_filter) + where
        query_params = ((job_id,) if job_id is not None else ()) + params
        return self.rows(db, query, query_params)

    def write(self, db):
        size = int(self.headers.get('Content-Length', '0'))
        if size < 0 or size > 65536:
            raise ValueError('リクエストサイズが範囲外です')
        data = json.loads(self.rfile.read(size) or b'{}')
        if not isinstance(data, dict):
            raise ValueError('入力形式が不正です')
        if self.path == '/api/sales/orders':
            return self.create_order(db, data)
        if match := re.fullmatch(r'/api/sales/orders/(\d+)/confirm', self.path):
            return self.confirm_order(db, int(match[1]))
        if match := re.fullmatch(r'/api/production/jobs/(\d+)/assign', self.path):
            return self.assign(db, int(match[1]), data)
        if match := re.fullmatch(r'/api/production/outsourcing/(\d+)/receive', self.path):
            return self.receive_outsourcing(db, int(match[1]), data)
        if self.path == '/api/production/deliveries':
            return self.deliver(db, data)
        if match := re.fullmatch(r'/api/sales/customers/(\d+)/terms', self.path):
            return self.save_terms(db, int(match[1]), data)
        if match := re.fullmatch(r'/api/sales/quotes/(\d+)/extend', self.path):
            return self.extend_quote(db, int(match[1]), data)
        raise LookupError('APIが見つかりません')

    def create_order(self, db, data):
        title = str(data.get('title', '')).strip()
        if not title:
            raise ValueError('件名を入力してください')
        customer = int(data.get('customer', 0))
        product = int(data.get('product', 0))
        quantity = int(data.get('quantity', 0))
        site = self.query(db, 'SELECT id FROM sites WHERE customer_id=? ORDER BY id LIMIT 1', (customer,)).fetchone()
        if not site:
            raise ValueError('取引先の納品先がありません')
        number = 'ORD-' + uuid.uuid4().hex[:8].upper()
        order = self.query(db, """INSERT INTO orders(number,customer_id,title,due_on,site_id)
                                  VALUES(?,?,?,?,?)""",
                           (number, customer, title, str(data.get('due_on', '')), site['id'])).lastrowid
        line = self.query(db, """INSERT INTO order_lines(order_id,product_id,label,quantity)
                                 VALUES(?,?,?,?)""", (order, product, title, quantity)).lastrowid
        revision = self.query(db, 'INSERT INTO revisions(order_id,version,reason) VALUES(?,1,?)',
                              (order, '初版')).lastrowid
        self.query(db, 'INSERT INTO revision_lines(revision_id,line_id,quantity) VALUES(?,?,?)',
                   (revision, line, quantity))
        self.query(db, 'INSERT INTO order_events(order_id,state) VALUES(?,?)', (order,'draft'))
        return {'id': order, 'number': number}

    def confirm_order(self, db, order_id):
        order = self.query(db, 'SELECT * FROM orders WHERE id=?', (order_id,)).fetchone()
        if not order:
            raise LookupError('受注が見つかりません')
        if order['status'] != 'draft':
            raise ValueError('確定できるのは下書きだけです')
        self.query(db, "UPDATE orders SET status='confirmed' WHERE id=?", (order_id,))
        self.query(db, 'UPDATE revisions SET approved_at=CURRENT_TIMESTAMP WHERE order_id=? AND version=1', (order_id,))
        self.query(db, 'INSERT INTO order_events(order_id,state) VALUES(?,?)', (order_id,'confirmed'))
        job = self.query(db, 'INSERT INTO jobs(number,title,due_on) VALUES(?,?,?)',
                         ('JOB-' + order['number'][4:], order['title'], order['due_on'])).lastrowid
        self.query(db, 'INSERT INTO job_lines SELECT ?,id,quantity FROM order_lines WHERE order_id=?', (job, order_id))
        self.query(db, 'INSERT INTO job_events(job_id,state) VALUES(?,?)', (job,'queued'))
        return {'job_id': job}

    def assign(self, db, job, data):
        owner = int(data.get('owner', 0))
        updated = self.query(db, "UPDATE jobs SET owner_id=?,status='in_progress' WHERE id=?", (owner,job))
        if not updated.rowcount:
            raise LookupError('作業指示が見つかりません')
        self.query(db, 'INSERT INTO job_events(job_id,state) VALUES(?,?)', (job,'in_progress'))
        return {'id': job}

    def receive_outsourcing(self, db, outsourcing_id, data):
        # #57 外注の受領日を登録する(二重登録はエラー)
        received_on = str(data.get('received_on', '')).strip()
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', received_on):
            raise ValueError('受領日を入力してください')
        try:
            date.fromisoformat(received_on)
        except ValueError as error:
            raise ValueError('受領日が不正です') from error
        updated = self.query(db, """UPDATE outsourcing
                                    SET received_on=?,state='returned'
                                    WHERE id=? AND received_on IS NULL
                                      AND COALESCE(state,'')!='returned'""",
                             (received_on, outsourcing_id))
        if not updated.rowcount:
            exists = self.query(db, 'SELECT 1 FROM outsourcing WHERE id=?',
                                (outsourcing_id,)).fetchone()
            if not exists:
                raise LookupError('外注記録が見つかりません')
            raise ValueError('この外注は受領登録済みです')
        return {'id': outsourcing_id, 'received_on': received_on, 'state': 'returned'}

    def deliver(self, db, data):
        job = int(data.get('job', 0))
        line = int(data.get('line', 0))
        quantity = int(data.get('quantity', 0))
        if not self.query(db, 'SELECT 1 FROM job_lines WHERE job_id=? AND line_id=?', (job,line)).fetchone():
            raise ValueError('作業対象の明細を指定してください')
        # #8 同じ登録が2回届いたら、最初の1件だけ
        key = str(data.get('request_key', ''))
        if key:
            same = self.query(db, 'SELECT id FROM shipments WHERE request_key=?', (key,)).fetchone()
            if same:
                return {'id': same['id']}
        # #10 取消済みの注文には納品させない
        order = self.query(db, """SELECT o.status FROM order_lines l JOIN orders o ON o.id=l.order_id
                                  WHERE l.id=?""", (line,)).fetchone()
        if order['status'] == 'cancelled':
            raise ValueError('取消済みの注文には納品を登録できません')
        # #6 その注文のお客さまの住所だけ
        site = int(data.get('site', 0))
        if not self.query(db, """SELECT 1 FROM sites s JOIN orders o ON o.customer_id=s.customer_id
                                 JOIN order_lines l ON l.order_id=o.id WHERE s.id=? AND l.id=?""",
                          (site, line)).fetchone():
            raise ValueError('この注文をしたお客さまの納品先を選んでください')
        # #7 残りを超える納品は記録しない
        row = self.query(db, """SELECT
            COALESCE((SELECT rl.quantity FROM revision_lines rl JOIN approved_revisions r ON r.id=rl.revision_id
                      WHERE rl.line_id=l.id ORDER BY r.version DESC LIMIT 1),l.quantity) AS quantity,
            COALESCE((SELECT SUM(sl.quantity) FROM shipment_lines sl JOIN shipments s ON s.id=sl.shipment_id
                      WHERE sl.line_id=l.id AND s.voided_at IS NULL),0) AS delivered
            FROM order_lines l WHERE l.id=?""", (line,)).fetchone()
        if quantity > row['quantity'] - row['delivered']:
            raise ValueError(f"納品数({quantity})が残数({row['quantity'] - row['delivered']})を超えています")
        shipment = self.query(db, """INSERT INTO shipments(job_id,site_id,shipped_on,tracking,request_key)
                                     VALUES(?,?,?,?,?)""",
                              (job, int(data.get('site', 0)), str(data.get('shipped_on', '')),
                               str(data.get('tracking', '')), str(data.get('request_key', '')))).lastrowid
        self.query(db, 'INSERT INTO shipment_lines(shipment_id,line_id,quantity) VALUES(?,?,?)',
                   (shipment,line,quantity))
        return {'id': shipment}

    def save_terms(self, db, customer_id, data):
        # #15 支払いまでの日数は0以上の整数だけ受け付ける
        if not self.query(db, 'SELECT 1 FROM customers WHERE id=?', (customer_id,)).fetchone():
            raise LookupError('顧客が見つかりません')
        days = str(data.get('payment_days', '')).strip()
        if not re.fullmatch(r'\d{1,3}', days):
            raise ValueError('支払いまでの日数は0以上の整数で入力してください')
        tax = str(data.get('tax_mode', '外税'))
        if tax not in ('外税', '内税'):
            raise ValueError('税区分は「外税」か「内税」を選んでください')
        terms = self.query(db, 'SELECT id FROM customer_terms WHERE customer_id=?', (customer_id,)).fetchone()
        if terms:
            self.query(db, 'UPDATE customer_terms SET payment_days=?,tax_mode=? WHERE id=?', (int(days), tax, terms['id']))
            return {'id': terms['id']}
        return {'id': self.query(db, 'INSERT INTO customer_terms(customer_id,payment_days,tax_mode) VALUES(?,?,?)',
                                 (customer_id, int(days), tax)).lastrowid}

    def extend_quote(self, db, quote_id, data):
        # #18 下書き見積の有効期限だけを後ろに延ばす(見積番号は変えない)
        quote = self.query(db, 'SELECT * FROM quotes WHERE id=?', (quote_id,)).fetchone()
        if not quote:
            raise LookupError('見積が見つかりません')
        if quote['status'] != 'draft':
            raise ValueError('期限を延長できるのは下書きの見積だけです')
        expires = str(data.get('expires_on', ''))
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', expires):
            raise ValueError('新しい有効期限を日付で入力してください')
        if quote['expires_on'] and expires <= quote['expires_on']:
            raise ValueError(f"有効期限は今の期限({quote['expires_on']})より後の日付にしてください")
        self.query(db, 'UPDATE quotes SET expires_on=? WHERE id=?', (expires, quote_id))
        return {'id': quote_id, 'number': quote['number'], 'expires_on': expires}

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8000)
    parser.add_argument('--open', action='store_true', help='ブラウザでトップ画面を開く')
    args = parser.parse_args()
    if not DB.is_file():
        parser.error('server.py と同じフォルダに company.sqlite が必要です')
    ensure_schema()
    logging.basicConfig(filename=ROOT / 'sql.log', encoding='utf-8', level=logging.INFO,
                        format='%(asctime)s %(levelname)s %(message)s')
    handler = partial(Handler, directory=str(ROOT / 'web'))
    with ThreadingHTTPServer(('127.0.0.1', args.port), handler) as server:
        server.sql_logging = True
        url = f'http://127.0.0.1:{server.server_port}/'
        print(url, flush=True)
        if args.open:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass

if __name__ == '__main__':
    main()