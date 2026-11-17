# -*- coding: utf-8 -*-
"""قفل الشهر المعتمد على مستوى قاعدة البيانات: أي إضافة أو تعديل أو حذف لعذر، أو عطلة رسمية، أو موافقة
إضافي، أو إجازة معتمدة، يومه جوه دورة كشف معتمد (payroll_runs.status = 'approved') — بيترفض من القاعدة
نفسها. كده المنع شغال من كل الشاشات والبوابة والأوامر البعيدة، مش من شاشة الرواتب بس. لازم الشهر
يتفتح بسبب الأول (unlock_run).
"""
MSG = 'period_locked'
TEXT = 'الشهر ده معتمد ومقفول — افتح الشهر بسبب من شاشة الرواتب الأول (period_locked)'


def _hit(a, b):
    return (f"EXISTS (SELECT 1 FROM payroll_runs WHERE status = 'approved' AND period_start IS NOT NULL "
            f"AND DATE(period_start) <= DATE({b}) AND DATE(period_end) >= DATE({a}))")


def _guard(name, table, when, event):
    return (f"CREATE TRIGGER IF NOT EXISTS {name} BEFORE {event} ON {table} FOR EACH ROW WHEN {when} "
            f"BEGIN SELECT RAISE(ABORT, '{TEXT}'); END")


def ensure_triggers(conn):
    stmts = []
    for table, col in (('attendance_excuses', 'date'), ('official_holidays', 'date'),
                       ('overtime_approvals', 'work_date')):
        stmts += [_guard(f'lock_{table}_ins', table, _hit(f'NEW.{col}', f'NEW.{col}'), 'INSERT'),
                  _guard(f'lock_{table}_upd', table,
                         f"({_hit(f'NEW.{col}', f'NEW.{col}')} OR {_hit(f'OLD.{col}', f'OLD.{col}')})", 'UPDATE'),
                  _guard(f'lock_{table}_del', table, _hit(f'OLD.{col}', f'OLD.{col}'), 'DELETE')]
    lr_new, lr_old = _hit('NEW.start_date', 'NEW.end_date'), _hit('OLD.start_date', 'OLD.end_date')
    stmts += [
        _guard('lock_leave_ins', 'leave_requests', f"NEW.status = 'approved' AND {lr_new}", 'INSERT'),
        _guard('lock_leave_upd', 'leave_requests',
               "(OLD.status IS NOT NEW.status OR OLD.start_date IS NOT NEW.start_date OR OLD.end_date IS NOT NEW.end_date "
               "OR OLD.leave_type_id IS NOT NEW.leave_type_id OR OLD.is_paid_leave IS NOT NEW.is_paid_leave) AND "
               f"((NEW.status = 'approved' AND {lr_new}) OR (OLD.status = 'approved' AND {lr_old}))", 'UPDATE'),
        _guard('lock_leave_del', 'leave_requests', f"OLD.status = 'approved' AND {lr_old}", 'DELETE'),
    ]
    for s in stmts:
        try:
            conn.execute(s)
        except Exception as e:  # جدول مش موجود في نسخة قديمة
            if 'no such table' not in str(e):
                raise


def is_lock_error(e):
    return MSG in str(e)
