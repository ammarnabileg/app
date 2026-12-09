# -*- coding: utf-8 -*-
"""تقارير الرواتب: إجمالي وتفصيلي للرواتب والإضافي والخصومات — من نفس كشف الرواتب
(compute_monthly_payroll؛ الشهر المقفول من المحفوظ) فالأرقام بتطابق الكشف والقسيمة.
"""
from collections import OrderedDict

KIND_AR = {'weekday': 'يوم عادي', 'weekend': 'راحة', 'holiday': 'عطلة رسمية'}


def _emp_meta(conn):
    out = {}
    for r in conn.execute('SELECT id, department, position FROM employees').fetchall():
        out[r['id']] = {'department': r['department'] or '—', 'position': r['position'] or ''}
    return out


def build(conn, month, year, dept=None, with_days=True):
    from utils.payroll_engine import compute_monthly_payroll, compute_employee_days
    data = compute_monthly_payroll(conn, int(month), int(year))
    meta = _emp_meta(conn)
    rows = []
    for r in data['rows']:
        m = meta.get(r['employee_id'], {'department': '—', 'position': ''})
        if dept and m['department'] != dept:
            continue
        rows.append((r, m))

    salaries, by_dept = [], OrderedDict()
    ot_sum, ot_days = [], []
    ded_codes = OrderedDict()
    ded_sum, ded_det = [], []
    T = {'basic': 0.0, 'basic_earned': 0.0, 'allowances': 0.0, 'overtime': 0.0, 'deductions': 0.0, 'net': 0.0}

    for r, m in rows:
        name = r.get('arabic_name') or r.get('name') or ''
        ot_amt = round(sum(a['amount'] for a in r['allowances'] if a.get('code') == 'overtime'), 3)
        other_allow = round(float(r['total_allowances'] or 0) - ot_amt, 3)
        be = r.get('basic_earned', r['basic'])
        s = {'employee_id': r['employee_id'], 'no': r['employee_number'], 'name': name, 'department': m['department'],
             'basic': round(float(r['basic'] or 0), 3), 'basic_earned': round(float(be or 0), 3),
             'allowances': other_allow, 'overtime': ot_amt,
             'deductions': round(float(r.get('deductions_ex_proration', r['total_deductions']) or 0), 3),
             'net': round(float(r['net'] or 0), 3)}
        salaries.append(s)
        dd = by_dept.setdefault(m['department'], {'department': m['department'], 'count': 0, 'basic': 0.0,
                                                  'basic_earned': 0.0, 'allowances': 0.0, 'overtime': 0.0,
                                                  'deductions': 0.0, 'net': 0.0})
        dd['count'] += 1
        for k in ('basic', 'basic_earned', 'allowances', 'overtime', 'deductions', 'net'):
            dd[k] += s[k]
            T[k] += s[k]

        od = r.get('ot_detail') or {}
        if ot_amt > 0.0005 or od:
            ot_sum.append({'no': r['employee_number'], 'name': name, 'department': m['department'],
                           'weekday_hours': round(od.get('weekday_hours', 0), 2), 'weekday_amount': od.get('weekday_amount', 0),
                           'weekend_hours': round(od.get('weekend_hours', 0), 2), 'weekend_amount': od.get('weekend_amount', 0),
                           'holiday_hours': round(od.get('holiday_hours', 0), 2), 'holiday_amount': od.get('holiday_amount', 0),
                           'hours': round(od.get('weekday_hours', 0) + od.get('weekend_hours', 0) + od.get('holiday_hours', 0), 2),
                           'amount': ot_amt})
            if with_days and ot_amt > 0.0005:
                try:
                    days = [x for x in compute_employee_days(conn, r['employee_id'], int(month), int(year))['days']
                            if (x.get('ot_mins') or 0) > 0]
                except Exception:
                    days = []
                # مبلغ كل يوم = نصيبه من مبلغ نوعه بالدقايق — فمجموع الأيام = مبلغ الإضافي في الكشف بالظبط.
                by_kind = {}
                for x in days:
                    by_kind.setdefault(x.get('ot_kind') or 'weekday', []).append(x)
                for kind, xs in by_kind.items():
                    tot_m = sum(x['ot_mins'] for x in xs) or 1
                    kamt = float(od.get(f'{kind}_amount', 0) or 0)
                    acc = 0.0
                    for i, x in enumerate(xs):
                        a = round(kamt * x['ot_mins'] / tot_m, 3) if i < len(xs) - 1 else round(kamt - acc, 3)
                        acc += a
                        ot_days.append({'no': r['employee_number'], 'name': name, 'date': x['date'],
                                        'kind': KIND_AR.get(kind, kind), 'minutes': x['ot_mins'],
                                        'hours': round(x['ot_mins'] / 60, 2),
                                        'check_out': str(x.get('check_out') or '')[:5], 'amount': a})

        per = OrderedDict()
        for x in r['deductions']:
            code = x.get('code') or 'other'
            label = x.get('name_ar') or code
            base = label.split(' (')[0].split(' — ')[0]
            ded_codes.setdefault(code, base)
            per[code] = round(per.get(code, 0) + float(x['amount'] or 0), 3)
            ex = x.get('explain') or []
            ded_det.append({'no': r['employee_number'], 'name': name, 'item': label, 'code': code,
                            'amount': round(float(x['amount'] or 0), 3),
                            'carried': round(float(x.get('deferred') or 0), 3),
                            'how': ex[0] if ex else ''})
        for u in r.get('unexecuted') or []:
            if float(u.get('remaining') or 0) > 0.0005 and not any(
                    d['code'] == u.get('code') and d['no'] == r['employee_number'] for d in ded_det):
                ded_det.append({'no': r['employee_number'], 'name': name, 'item': u.get('name_ar') or u.get('code'),
                                'code': u.get('code'), 'amount': 0.0, 'carried': round(float(u['remaining']), 3),
                                'how': 'احتُسب ولم يُخصم هذا الشهر — رُحّل رصيدًا'})
        if per:
            ded_sum.append({'no': r['employee_number'], 'name': name, 'department': m['department'],
                            'items': per, 'total': round(sum(per.values()), 3)})

    for d in by_dept.values():
        for k in ('basic', 'basic_earned', 'allowances', 'overtime', 'deductions', 'net'):
            d[k] = round(d[k], 3)
    ded_totals = OrderedDict((c, round(sum(r['items'].get(c, 0) for r in ded_sum), 3)) for c in ded_codes)
    ot_tot = {k: round(sum(r[k] for r in ot_sum), 3) for k in
              ('weekday_hours', 'weekday_amount', 'weekend_hours', 'weekend_amount', 'holiday_hours', 'holiday_amount',
               'hours', 'amount')}
    depts = sorted({m['department'] for m in meta.values()})
    return {'month': int(month), 'year': int(year), 'dept': dept or '', 'departments': depts,
            'period': data.get('period'), 'frozen': bool(data.get('frozen')),
            'salaries': salaries, 'by_dept': list(by_dept.values()), 'totals': {k: round(v, 3) for k, v in T.items()},
            'ot_summary': ot_sum, 'ot_totals': ot_tot, 'ot_days': ot_days,
            'ded_codes': ded_codes, 'ded_summary': ded_sum, 'ded_totals': ded_totals,
            'ded_detail': ded_det, 'ded_total': round(sum(ded_totals.values()), 3)}


def workbook(rep, company=''):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    wb = Workbook()
    head = PatternFill('solid', fgColor='1F5C4A')
    hf = Font(bold=True, color='FFFFFF')
    tf = Font(bold=True)
    tfill = PatternFill('solid', fgColor='E3F0EA')
    thin = Side(style='thin', color='CCCCCC')
    title = f"{company} — {rep['month']:02d}/{rep['year']}" + (f" — {rep['dept']}" if rep['dept'] else '')

    def sheet(ws, name, cols, rows, total=None, widths=None):
        ws.title = name
        ws.sheet_view.rightToLeft = True
        ws.append([f'{title} — {name}'])
        ws.cell(1, 1).font = Font(bold=True, size=12)
        ws.append([c for c, _ in cols])
        for c in ws[2]:
            c.fill, c.font = head, hf
            c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        for r in rows:
            ws.append([r.get(k) if isinstance(r, dict) else r[i] for i, (_, k) in enumerate(cols)])
        if total:
            ws.append(total)
            for c in ws[ws.max_row]:
                c.font, c.fill = tf, tfill
        for row in ws.iter_rows(min_row=2):
            for c in row:
                c.border = Border(top=thin, bottom=thin, left=thin, right=thin)
                if isinstance(c.value, float):
                    c.number_format = '#,##0.000'
        for i, w in enumerate(widths or [], 1):
            ws.column_dimensions[ws.cell(2, i).column_letter].width = w
        ws.freeze_panes = 'A3'

    t = rep['totals']
    sheet(wb.active, 'الرواتب', [('رقم', 'no'), ('الاسم', 'name'), ('القسم', 'department'), ('الأساسي', 'basic'),
                                 ('الأساسي المستحق', 'basic_earned'), ('البدلات', 'allowances'), ('الإضافي', 'overtime'),
                                 ('الخصومات', 'deductions'), ('الصافي', 'net')], rep['salaries'],
          ['', 'الإجمالي', '', t['basic'], t['basic_earned'], t['allowances'], t['overtime'], t['deductions'], t['net']],
          [9, 26, 16, 12, 14, 12, 12, 12, 12])
    sheet(wb.create_sheet(), 'الرواتب حسب القسم', [('القسم', 'department'), ('عدد الموظفين', 'count'), ('الأساسي', 'basic'),
                                                   ('الأساسي المستحق', 'basic_earned'), ('البدلات', 'allowances'),
                                                   ('الإضافي', 'overtime'), ('الخصومات', 'deductions'), ('الصافي', 'net')],
          rep['by_dept'], ['الإجمالي', len(rep['salaries']), t['basic'], t['basic_earned'], t['allowances'], t['overtime'],
                           t['deductions'], t['net']], [20, 12, 12, 14, 12, 12, 12, 12])
    o = rep['ot_totals']
    sheet(wb.create_sheet(), 'الإضافي إجمالي', [('رقم', 'no'), ('الاسم', 'name'), ('القسم', 'department'),
                                                ('عادي (س)', 'weekday_hours'), ('عادي (مبلغ)', 'weekday_amount'),
                                                ('راحة (س)', 'weekend_hours'), ('راحة (مبلغ)', 'weekend_amount'),
                                                ('عطلة (س)', 'holiday_hours'), ('عطلة (مبلغ)', 'holiday_amount'),
                                                ('إجمالي الساعات', 'hours'), ('إجمالي المبلغ', 'amount')], rep['ot_summary'],
          ['', 'الإجمالي', '', o['weekday_hours'], o['weekday_amount'], o['weekend_hours'], o['weekend_amount'],
           o['holiday_hours'], o['holiday_amount'], o['hours'], o['amount']], [9, 26, 16, 10, 12, 10, 12, 10, 12, 13, 13])
    sheet(wb.create_sheet(), 'الإضافي تفصيلي', [('رقم', 'no'), ('الاسم', 'name'), ('اليوم', 'date'), ('النوع', 'kind'),
                                                ('الخروج', 'check_out'), ('الدقائق', 'minutes'), ('الساعات', 'hours'),
                                                ('المبلغ', 'amount')], rep['ot_days'],
          ['', 'الإجمالي', '', '', '', sum(x['minutes'] for x in rep['ot_days']),
           round(sum(x['hours'] for x in rep['ot_days']), 2), round(sum(x['amount'] for x in rep['ot_days']), 3)],
          [9, 26, 12, 12, 9, 10, 10, 12])
    codes = list(rep['ded_codes'].items())
    rows = [[r['no'], r['name'], r['department']] + [r['items'].get(c, 0.0) for c, _ in codes] + [r['total']]
            for r in rep['ded_summary']]
    cols = [('رقم', 0), ('الاسم', 1), ('القسم', 2)] + [(lbl, 3 + i) for i, (_, lbl) in enumerate(codes)] + [('الإجمالي', 3 + len(codes))]
    sheet(wb.create_sheet(), 'الخصومات إجمالي', cols, rows,
          ['', 'الإجمالي', ''] + [rep['ded_totals'][c] for c, _ in codes] + [rep['ded_total']],
          [9, 26, 16] + [14] * len(codes) + [12])
    sheet(wb.create_sheet(), 'الخصومات تفصيلي', [('رقم', 'no'), ('الاسم', 'name'), ('البند', 'item'), ('المخصوم', 'amount'),
                                                 ('المرحّل', 'carried'), ('طريقة الاحتساب', 'how')], rep['ded_detail'],
          ['', 'الإجمالي', '', round(sum(x['amount'] for x in rep['ded_detail']), 3),
           round(sum(x['carried'] for x in rep['ded_detail']), 3), ''], [9, 26, 34, 12, 12, 70])
    return wb
