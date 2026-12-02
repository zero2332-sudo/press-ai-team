from contextlib import closing
from functools import partial
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import argparse
import json
import logging
import re
import sqlite3
import uuid
import webbrowser

ROOT = Path(__file__).resolve().parent
DB = ROOT / 'company.sqlite'
LOG = logging.getLogger('sql')
LINES = """
SELECT l.id,l.label,l.order_id,
       COALESCE((SELECT rl.quantity FROM revision_lines rl JOIN revisions r ON r.id=rl.revision_id
                 WHERE rl.line_id=l.id ORDER BY r.version DESC LIMIT 1),l.quantity) AS quantity,
       COALESCE((SELECT SUM(sl.quantity) FROM shipment_lines sl
                 JOIN shipments s ON s.id=sl.shipment_id WHERE sl.line_id=l.id),0) AS delivered
FROM order_lines l
"""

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
        if self.path == '/api/master':
            customers = self.rows(db, """SELECT c.id,c.name,
                                                ct.payment_days,ct.tax_mode
                                         FROM customers c
                                         LEFT JOIN customer_terms ct ON ct.customer_id=c.id
                                         ORDER BY c.name""")
            contacts = self.rows(db, """SELECT customer_id,name,email,role
                                        FROM customer_contacts
                                        ORDER BY id""")
            for customer in customers:
                customer['contacts'] = [
                    contact for contact in contacts
                    if contact['customer_id'] == customer['id']
                ]
            return {
                'customers': customers,
                'products': self.rows(db, 'SELECT id,name FROM products ORDER BY id'),
                'staff': self.rows(db, "SELECT id,name FROM staff WHERE department='production' ORDER BY id"),
                'sites': self.rows(db, 'SELECT id,customer_id,label FROM sites ORDER BY id'),
                'lots': self.rows(db, """SELECT il.id,il.lot_code,il.remaining,
                                                m.name AS material_name,
                                                m.sku,m.color,
                                                (il.lot_code || ' - ' || m.name || ' ' || m.color || ' ' || m.sku) AS name
                                         FROM inventory_lots il
                                         JOIN materials m ON m.id=il.material_id
                                         ORDER BY il.id"""),
            }
        if self.path == '/api/sales/orders':
            return self.rows(db, """SELECT o.*,c.name AS customer FROM orders o
                                    JOIN customers c ON c.id=o.customer_id ORDER BY o.number""")
        if self.path == '/api/production/jobs':
            return self.rows(db, """SELECT j.*,s.name AS owner FROM jobs j
                                    LEFT JOIN staff s ON s.id=j.owner_id ORDER BY j.id""")
        if match := re.fullmatch(r'/api/sales/orders/(\d+)', self.path):
            return self.rows(db, LINES + ' WHERE l.order_id=? ORDER BY l.id', (int(match[1]),))
        if match := re.fullmatch(r'/api/production/jobs/(\d+)', self.path):
            return self.rows(db, LINES + """ JOIN job_lines jl ON jl.line_id=l.id
                                              WHERE jl.job_id=? ORDER BY l.id""", (int(match[1]),))
        if match := re.fullmatch(r'/api/production/jobs/(\d+)/processes', self.path):
            return self.rows(db, """SELECT ps.id,ps.sequence,ps.state,
                                           pt.name AS process_name,
                                           m.name AS machine_name
                                    FROM process_steps ps
                                    JOIN process_types pt ON pt.id=ps.process_id
                                    LEFT JOIN machines m ON m.id=ps.machine_id
                                    WHERE ps.job_id=? ORDER BY ps.sequence,ps.id""",
                             (int(match[1]),))
        if match := re.fullmatch(r'/api/production/jobs/(\d+)/materials', self.path):
            return self.rows(db, """SELECT m.sku,m.name AS material_name,m.color,
                                           il.lot_code,il.remaining,
                                           ma.quantity AS reserved_quantity
                                    FROM material_allocations ma
                                    JOIN inventory_lots il ON il.id=ma.lot_id
                                    JOIN materials m ON m.id=il.material_id
                                    WHERE ma.job_id=? ORDER BY il.id""",
                             (int(match[1]),))
        raise LookupError('APIが見つかりません')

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
        if match := re.fullmatch(r'/api/production/jobs/(\d+)/reservations', self.path):
            return self.reserve_material(db, int(match[1]), data)
        if self.path == '/api/production/deliveries':
            return self.deliver(db, data)
        raise LookupError('APIが見つかりません')

    def create_order(self, db, data):
        title = str(data.get('title', ''))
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
        unapproved = self.query(db, """SELECT 1
                                       FROM job_lines jl
                                       WHERE jl.job_id=? AND NOT EXISTS (
                                           SELECT 1 FROM artwork_files af
                                           JOIN artwork_reviews ar ON ar.file_id=af.id
                                           WHERE af.line_id=jl.line_id
                                             AND ar.decision='approved'
                                       )
                                       LIMIT 1""", (job,)).fetchone()
        if unapproved:
            raise ValueError('原稿審査が未完了です。審査承認後に制作着手してください')
        owner = int(data.get('owner', 0))
        updated = self.query(db, "UPDATE jobs SET owner_id=?,status='in_progress' WHERE id=?", (owner,job))
        if not updated.rowcount:
            raise LookupError('作業指示が見つかりません')
        self.query(db, 'INSERT INTO job_events(job_id,state) VALUES(?,?)', (job,'in_progress'))
        return {'id': job}

    def reserve_material(self, db, job, data):
        if not self.query(db, 'SELECT 1 FROM jobs WHERE id=?', (job,)).fetchone():
            raise LookupError('作業指示が見つかりません')
        lot_id = int(data.get('lot', 0))
        quantity = int(data.get('quantity', 0))
        if quantity <= 0:
            raise ValueError('取り置き数は1以上で指定してください')
        lot = self.query(db, 'SELECT remaining FROM inventory_lots WHERE id=?', (lot_id,)).fetchone()
        if not lot:
            raise LookupError('入荷ロットが見つかりません')
        allocated = self.query(db,
                               'SELECT COALESCE(SUM(quantity),0) AS quantity FROM material_allocations WHERE lot_id=?',
                               (lot_id,)).fetchone()['quantity']
        if allocated + quantity > lot['remaining']:
            available = lot['remaining'] - allocated
            raise ValueError(f'取り置き可能数を超えています（ロット残数: {available}）')
        existing = self.query(db,
                              'SELECT quantity FROM material_allocations WHERE job_id=? AND lot_id=?',
                              (job, lot_id)).fetchone()
        if existing:
            self.query(db, 'UPDATE material_allocations SET quantity=? WHERE job_id=? AND lot_id=?',
                       (existing['quantity'] + quantity, job, lot_id))
        else:
            self.query(db, 'INSERT INTO material_allocations(job_id,lot_id,quantity) VALUES(?,?,?)',
                       (job, lot_id, quantity))
        return {'lot_id': lot_id, 'quantity': quantity}

    def deliver(self, db, data):
        job = int(data.get('job', 0))
        line = int(data.get('line', 0))
        quantity = int(data.get('quantity', 0))
        if not self.query(db, 'SELECT 1 FROM job_lines WHERE job_id=? AND line_id=?', (job,line)).fetchone():
            raise ValueError('作業対象の明細を指定してください')
        shipment = self.query(db, """INSERT INTO shipments(job_id,site_id,shipped_on,tracking,request_key)
                                     VALUES(?,?,?,?,?)""",
                              (job, int(data.get('site', 0)), str(data.get('shipped_on', '')),
                               str(data.get('tracking', '')), str(data.get('request_key', '')))).lastrowid
        self.query(db, 'INSERT INTO shipment_lines(shipment_id,line_id,quantity) VALUES(?,?,?)',
                   (shipment,line,quantity))
        return {'id': shipment}

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8000)
    parser.add_argument('--open', action='store_true', help='ブラウザでトップ画面を開く')
    args = parser.parse_args()
    if not DB.is_file():
        parser.error('server.py と同じフォルダに company.sqlite が必要です')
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
