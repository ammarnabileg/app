"""تنبيه: موظف موقوف أو منتهية خدمته لسه بيبصم.

الحالة اللي حصلت: موظف اتوقف من شاشة التعديل بالغلط (من غير إنهاء خدمة)
وفضل ييجي ويبصم شهر ونص، والسيستم بيرمي بصماته في `ignored_punches` من غير
ما حد يعرف. وموظفين خلصت خدمتهم وفضلوا على الجهاز يبصموا.

هنا بيتجمّع المرفوض «موظف موقوف» لكل موظف (آخر 60 يوم، اللي ماتراجعش)،
ويتصنّف عشان المسؤول يعرف يعمل إيه:

- `no_eos`: موقوف ومالوش إنهاء خدمة ← غالبًا اتوقف بالغلط؛ لو شغال فعّله.
- `before_eos`: بصمات قبل آخر يوم خدمة ليه ← أيام شغل بتضيع عليه.
- `after_eos`: بيبصم بعد إنهاء خدمته ← لسه متسجّل على الجهاز، امسحه.
"""
from datetime import date, timedelta

STOPPED_REASON = 'موظف موقوف'
WINDOW_DAYS = 60

KIND_TEXT = {
    'no_eos': 'موقوف من غير إنهاء خدمة ولسه بيبصم — لو لسه شغال فعّله وارجع بصماته',
    'before_eos': 'بصماته قبل آخر يوم خدمة ليه بتترمي — أيام شغل مش متحسبة',
    'after_eos': 'بيبصم بعد إنهاء خدمته — لسه متسجّل على جهاز البصمة، امسحه منه',
}


def ensure_schema(conn):
    from utils import device_access as da
    da.ensure_schema(conn)
    cols = {r[1] for r in conn.execute('PRAGMA table_info(ignored_punches)')}
    if 'reviewed' not in cols:
        conn.execute('ALTER TABLE ignored_punches ADD COLUMN reviewed INTEGER DEFAULT 0')


def _rows(conn, employee_id=None, today=None):
    since = ((today or date.today()) - timedelta(days=WINDOW_DAYS)).isoformat()
    sql = '''SELECT i.id, i.employee_id, i.check_time, i.device_id, d.device_name
               FROM ignored_punches i
               LEFT JOIN fingerprint_devices d ON d.id = i.device_id
              WHERE i.reason = ? AND COALESCE(i.reviewed, 0) = 0
                AND date(i.check_time) >= ? AND date(i.check_time) <= date('now', '+1 day')'''
    args = [STOPPED_REASON, since]
    if employee_id is not None:
        sql += ' AND i.employee_id = ?'
        args.append(employee_id)
    return conn.execute(sql + ' ORDER BY i.check_time', args).fetchall()


def _classify(emp, has_record, day):
    eos = (emp['end_of_service_date'] or '').strip()
    if not eos and not has_record:
        return 'no_eos'
    if eos and day <= eos:
        return 'before_eos'
    return 'after_eos'


def pending(conn, today=None):
    """قائمة لكل موظف: العدد، الأيام، أول وآخر بصمة، الأجهزة، والحالة."""
    ensure_schema(conn)
    by_emp = {}
    for r in _rows(conn, today=today):
        by_emp.setdefault(r['employee_id'], []).append(r)
    out = []
    for emp_id, rows in by_emp.items():
        emp = conn.execute('SELECT id, employee_number, name, is_active, end_of_service_date '
                           'FROM employees WHERE id = ?', (emp_id,)).fetchone()
        if not emp:
            continue
        has_record = bool(conn.execute('SELECT 1 FROM end_of_service_records WHERE employee_id = ?',
                                       (emp_id,)).fetchone()) if _has_eos_table(conn) else False
        kinds = {_classify(emp, has_record, str(r['check_time'])[:10]) for r in rows}
        kind = 'no_eos' if 'no_eos' in kinds else ('before_eos' if 'before_eos' in kinds else 'after_eos')
        out.append({
            'id': emp_id, 'number': emp['employee_number'], 'name': emp['name'],
            'kind': kind, 'text': KIND_TEXT[kind],
            'count': len(rows), 'days': len({str(r['check_time'])[:10] for r in rows}),
            'first': str(rows[0]['check_time'])[:16], 'last': str(rows[-1]['check_time'])[:16],
            'devices': sorted({r['device_name'] or str(r['device_id'] or '') for r in rows} - {''}),
            'end_of_service_date': emp['end_of_service_date'] or '',
            'can_accept': kind in ('no_eos', 'before_eos'),
            'last_id': max(r['id'] for r in rows),
        })
    order = {'no_eos': 0, 'before_eos': 1, 'after_eos': 2}
    out.sort(key=lambda x: (order[x['kind']], x['last']), reverse=False)
    return out


def _has_eos_table(conn):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                             "AND name='end_of_service_records'").fetchone())


def dismiss(conn, employee_id):
    """«تم»: البصمات دي اتراجعت؛ تفضل مرفوضة ومايتنبّهش عليها تاني."""
    ensure_schema(conn)
    cur = conn.execute('UPDATE ignored_punches SET reviewed = 1 WHERE employee_id = ? AND reason = ? '
                       'AND COALESCE(reviewed, 0) = 0', (employee_id, STOPPED_REASON))
    return cur.rowcount


def accept_ids(conn, employee_id):
    """البصمات اللي ينفع ترجع للحضور: كلها لموظف مالوش إنهاء خدمة، أو اللي لحد آخر يوم خدمته."""
    ensure_schema(conn)
    emp = conn.execute('SELECT end_of_service_date FROM employees WHERE id = ?', (employee_id,)).fetchone()
    if not emp:
        return []
    eos = (emp['end_of_service_date'] or '').strip()
    sql = 'SELECT id FROM ignored_punches WHERE employee_id = ? AND reason = ?'
    args = [employee_id, STOPPED_REASON]
    if eos:
        sql += ' AND date(check_time) <= ?'
        args.append(eos)
    return [r[0] for r in conn.execute(sql, args)]
