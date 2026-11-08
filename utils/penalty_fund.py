# -*- coding: utf-8 -*-
"""سجل صندوق حصيلة الجزاءات (المادة 40): كل جزاء تأديبي اتخصم فعلًا — الموظف، والمبلغ، والسبب، والشهر.
بيتسجل عند اعتماد الكشف وبيتعكس (سجل، مش مسح) عند فتح الشهر. خصم الغياب والصرف الزائد مش جزاءات
ومابيدخلوش هنا. المبلغ هو `penalty_part` من سطر الكشف (الجزء اللي فوق أجر الوقت اللي ماتشتغلش).
"""
import json

PENALTY_CODES = ('admin_penalty', 'missing_punch_penalty', 'presence_penalty')


def ensure_schema(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS penalty_fund_register (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id INTEGER NOT NULL, employee_id INTEGER NOT NULL, month INTEGER, year INTEGER,
        code TEXT, name TEXT, reason TEXT, amount REAL NOT NULL,
        status TEXT DEFAULT 'recorded', created_by INTEGER, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        reversed_by INTEGER, reversed_at TEXT, reverse_reason TEXT)''')


def _part(d):
    a = float(d.get('amount') or 0)
    if d.get('penalty_part') is not None:
        return min(a, float(d['penalty_part'] or 0))
    return a if d.get('code') in PENALTY_CODES else 0.0


def record_for_run(conn, run_id, user_id=None):
    ensure_schema(conn)
    if conn.execute("SELECT 1 FROM penalty_fund_register WHERE run_id = ? AND status = 'recorded'",
                    (run_id,)).fetchone():
        return 0
    run = conn.execute('SELECT month, year FROM payroll_runs WHERE id = ?', (run_id,)).fetchone()
    if not run:
        return 0
    n = 0
    for line in conn.execute('SELECT employee_id, details_json FROM payroll_run_lines WHERE run_id = ?',
                             (run_id,)).fetchall():
        try:
            ded = (json.loads(line['details_json'] or '{}') or {}).get('deductions') or []
        except ValueError:
            ded = []
        for d in ded:
            amt = round(_part(d), 3)
            if amt <= 0.0005:
                continue
            conn.execute('''INSERT INTO penalty_fund_register (run_id, employee_id, month, year, code, name, reason,
                            amount, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                         (run_id, line['employee_id'], run['month'], run['year'], d.get('code'), d.get('name_ar'),
                          d.get('reference') or d.get('name_ar'), amt, user_id))
            n += 1
    return n


def reverse_for_run(conn, run_id, user_id=None, reason=''):
    ensure_schema(conn)
    cur = conn.execute("""UPDATE penalty_fund_register SET status = 'reversed', reversed_by = ?,
                          reversed_at = CURRENT_TIMESTAMP, reverse_reason = ? WHERE run_id = ? AND status = 'recorded'""",
                       (user_id, reason, run_id))
    return cur.rowcount


def listing(conn, month=None, year=None):
    ensure_schema(conn)
    q, a = 'SELECT * FROM penalty_fund_register', []
    if month and year:
        q, a = q + ' WHERE month = ? AND year = ?', [month, year]
    return [dict(r) for r in conn.execute(q + ' ORDER BY id', a).fetchall()]


def balance(conn):
    ensure_schema(conn)
    r = conn.execute("SELECT COALESCE(SUM(amount), 0) AS t FROM penalty_fund_register WHERE status = 'recorded'").fetchone()
    return round(float(r['t'] or 0), 3)
