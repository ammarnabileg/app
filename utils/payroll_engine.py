# -*- coding: utf-8 -*-
"""
Monthly Payroll Engine — instrument-based, attestation model.

Security principle: no figure is ever hand-entered.
  DOCUMENTS  -> punches, approved leaves, official holidays, weekly-off
                schedule, attendance excuses, manual punch corrections.
  COMPUTE    -> deterministic metrics derived only from those documents.
  ATTEST     -> approval snapshots the computed metrics (a signature).
                Any later document change makes the signature STALE.
  DISBURSE   -> payroll save is blocked unless every employee's signature
                is present and fresh.
"""

import calendar
import json
from datetime import date, datetime, timedelta

from utils.settings_utils import get_salary_settings_v2

MONEY_EPS = 0.0005
DAILY_RATE_DIVISOR = 30.0  # matches the existing comprehensive report's basis

# Fields that constitute an attested signature. Any drift = stale approval.
METRIC_FIELDS = ('required_days', 'actual_days', 'required_hours', 'actual_hours',
                 'partial_days', 'absent_days', 'sick_days', 'unpaid_days', 'excuse_days',
                 'weekly_off_days', 'holiday_days', 'late_mins', 'early_mins',
                 'presence_missing', 'hourly_perm_hours',
                 'ot_weekday_mins', 'ot_weekend_mins', 'ot_holiday_mins',
                 'unentitled_rest_days')

SICK_NAME_HINTS = ('مرض', 'sick')
_INTERNAL_WEIGHTS = frozenset(('late_w', 'early_w', 'ot_weekday_w', 'ot_weekend_w', 'ot_holiday_w',
                               'late_ws', 'early_ws', 'ot_weekday_ws', 'ot_weekend_ws', 'ot_holiday_ws',
                               'absent_f', 'unpaid_f'))

# مقاييسُ القانون: تُحسب مع الشهر ولا تدخل توقيعَ الاعتماد.
LAW_METRIC_FIELDS = ('late_actual_mins', 'early_actual_mins',
                     # الدقايق ÷ ساعات شفت اليوم نفسه: أجر الساعة لكل يوم بشفته (اتنقل من 8 لـ 6 في نص الشهر
                     # ← دقيقة النص الأول بأجر ساعة على 8، والتاني على 6). الفلوس = المجموع ÷ 60 × الأجر اليومي.
                     'late_w', 'early_w', 'ot_weekday_w', 'ot_weekend_w', 'ot_holiday_w',
                     # نفس الأوزان × (راتب اليوم ÷ متوسط الدورة) — لسياسة «الراتب الساري في اليوم».
                     'late_ws', 'early_ws', 'ot_weekday_ws', 'ot_weekend_ws', 'ot_holiday_ws',
                     'absent_f', 'unpaid_f',
                     'ot_days_over_2h', 'ot_weeks_over_3d', 'ot_days',
                     'ramadan_over_6h', 'paid_leave_days')

from utils.labor_law import (OT_DAY_MAX_MINS, OT_WEEK_MAX_DAYS,  # noqa: E402
                             OT_YEAR_MAX_HOURS, OT_YEAR_MAX_DAYS,
                             RAMADAN_DAY_HOURS, NURSING_MINUTES,
                             net_span_hours, ramadan_dates, nursing_on,
                             nursing_waive)


def _parse_dt(s):
    if not s:
        return None
    s = str(s).replace('T', ' ')[:19]
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M'):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _parse_d(s):
    if not s:
        return None
    try:
        return datetime.strptime(str(s)[:10], '%Y-%m-%d').date()
    except ValueError:
        return None


def _weekly_off_set(emp, default=None):
    """App convention day numbers (0=Sunday .. 6=Saturday = isoweekday % 7).

    `default` («5,6»): سياسة «أيام الراحة لو مش متسجلة للموظف» — بتتطبق بس لو الملف مافيهوش أي حاجة."""
    raw = emp['weekly_leave_selected_days'] if 'weekly_leave_selected_days' in emp.keys() else None
    days = set()
    if raw:
        for part in str(raw).split(','):
            part = part.strip()
            if part.isdigit():
                days.add(int(part) % 7)
    if days:
        return days
    if default and emp['weekly_leave_start'] is None:
        return {int(x) % 7 for x in str(default).split(',') if x.strip().isdigit()}
    try:
        start = int(emp['weekly_leave_start']) if emp['weekly_leave_start'] is not None else 5
    except (ValueError, TypeError):
        start = 5
    try:
        count = int(emp['weekly_leave_days']) if emp['weekly_leave_days'] is not None else 2
    except (ValueError, TypeError):
        count = 2
    count = max(0, min(count, 7))
    return {(start + i) % 7 for i in range(count)}


class _WeeklyOff:
    """أيام راحة الموظف في يوم بعينه: من تاريخها (utils/policies.record_weekly_off)، وإلا ملفه، وإلا السياسة."""

    def __init__(self, conn, default=None):
        try:
            from utils.policies import weekly_off_history
            self.hist = weekly_off_history(conn)
        except Exception:
            self.hist = {}
        self.default = default
        self._file = {}

    def on(self, emp, d):
        ds = d.isoformat() if hasattr(d, 'isoformat') else str(d)
        hit = None
        for eff, days in self.hist.get(emp['id'], ()):
            if eff <= ds:
                hit = days
        if hit is not None:
            return hit
        if emp['id'] not in self._file:
            self._file[emp['id']] = _weekly_off_set(emp, self.default)
        return self._file[emp['id']]


def _leave_kind(law_kind, name):
    """تصنيف نوع الإجازة: العمود الصريح `leave_types.law_kind` — والاسم بس لو العمود فاضي (أنواع قديمة)."""
    k = (law_kind or '').strip()
    if k:
        return k
    return 'sick' if _is_sick_type(name) else ''


def _is_sick_type(name):
    n = (name or '').lower()
    return any(h in n for h in SICK_NAME_HINTS)


def _t2m(t, default):
    try:
        h, mm = str(t or default)[:5].split(':')
        return int(h) * 60 + int(mm)
    except Exception:
        h, mm = default.split(':')
        return int(h) * 60 + int(mm)


def _charged_late_early(first_t, last_t, emp, sal):
    """
    Charged late/early minutes for one punched day, mirroring v3 semantics:
      - grace-gated trigger, but ACTUAL charge counted from shift start/end
      - policy converts the charge: warning->0, actual_time->minutes,
        quarter/half/full_day -> that fraction of the shift in minutes.
    Returns (late_charged, early_charged) ints.
    """
    keys = emp.keys()
    sh_start = _t2m(emp['shift_start'] if 'shift_start' in keys else None,
                    (emp['default_start_time'] if 'default_start_time' in keys
                     and emp['default_start_time'] else '08:00'))
    sh_end = _t2m(emp['shift_end'] if 'shift_end' in keys else None,
                  (emp['default_end_time'] if 'default_end_time' in keys
                   and emp['default_end_time'] else '16:00'))
    shift_mins = int(float(emp['hours_per_day'] or 8) * 60)
    grace_late = int(float(sal.get('grace_late_minutes', 10) or 10))
    grace_early = int(float(sal.get('early_departure_grace_minutes',
                                    sal.get('grace_early_minutes', 5)) or 5))
    pol_late = sal.get('late_arrival_policy', 'actual_time')
    pol_early = sal.get('early_departure_policy', 'actual_time')

    def convert(actual, policy):
        if policy == 'warning':
            return 0
        if policy == 'quarter_day':
            return int(shift_mins * 0.25)
        if policy == 'half_day':
            return int(shift_mins * 0.50)
        if policy == 'full_day':
            return shift_mins
        return int(actual)  # actual_time

    late = early = 0
    # سياسة «بعد السماح بيتحسب من»: بداية الشفت (كل الوقت) أو نهاية السماح (الزيادة بس).
    late_from = sh_start + (grace_late if str(sal.get('late_count_from', 'shift_start')) == 'grace_end' else 0)
    early_to = sh_end - (grace_early if str(sal.get('early_count_from', 'shift_end')) == 'grace_end' else 0)
    if first_t:
        fin = _t2m(first_t, '00:00')
        # بصمة واحدة بعد نص الشفت = بصمة انصراف والدخول هو الناقص — مش «دخول متأخر 9 ساعات».
        # عقوبتها «البصمة الناقصة» لوحدها، من غير تأخير فوقها.
        _end = sh_end + (24 * 60 if sh_end <= sh_start else 0)
        _fin = fin + (24 * 60 if sh_end <= sh_start and fin < sh_start - 6 * 60 else 0)
        if not last_t and _fin >= (sh_start + _end) / 2:
            first_t = None
    if first_t:
        if fin > sh_start + grace_late:
            late = convert(fin - late_from, pol_late)
    if last_t:
        lout = _t2m(last_t, '00:00')
        if lout < sh_end - grace_early:
            early = convert(early_to - lout, pol_early)
    return late, early


def _split_late_early(times, emp, sal):
    """الشفت المقسّم: التأخير والانصراف لكل فترة من بدايتها ونهايتها (بنفس السماح والسياسة).

    قبل كده كان بيتحسب من أول بصمة لبداية الشفت ومن آخر بصمة لنهاية الشفت كله — فاللي ماجاش الفترة
    التانية كان بيتحسب عليه «انصراف بدري» من نهاية الأولى لآخر اليوم (والراحة بينهم ضمنهم)، والتأخير
    في الفترة التانية ماكانش بيتشاف. الفترة اللي مالهاش بصمتين أصلًا = بصمة ناقصة (عقوبتها لوحدها)، مش انصراف."""
    periods = emp['periods'] if 'periods' in emp.keys() else []
    if not periods or not times:
        return 0, 0
    grace_late = int(float(sal.get('grace_late_minutes', 10) or 10))
    grace_early = int(float(sal.get('early_departure_grace_minutes', sal.get('grace_early_minutes', 5)) or 5))
    from_grace = str(sal.get('late_count_from', 'shift_start')) == 'grace_end'
    to_grace = str(sal.get('early_count_from', 'shift_end')) == 'grace_end'
    late = early = 0
    for i, per in enumerate(periods):
        if 2 * i + 1 >= len(times):
            break                                   # فترة من غير بصمتين: بصمة ناقصة، مش انصراف
        tin, tout = _t2m(times[2 * i], '00:00'), _t2m(times[2 * i + 1], '00:00')
        ps_, pe_ = _t2m(per['start_time'], '00:00'), _t2m(per['end_time'], '00:00')
        if tin > ps_ + grace_late:
            late += tin - ps_ - (grace_late if from_grace else 0)
        if tout < pe_ - grace_early:
            early += pe_ - tout - (grace_early if to_grace else 0)
    shift_mins = int(float(emp['hours_per_day'] or 8) * 60)

    def convert(m, policy):
        if not m:
            return 0
        return {'warning': 0, 'quarter_day': int(shift_mins * .25), 'half_day': int(shift_mins * .5),
                'full_day': shift_mins}.get(policy, int(m))
    return (convert(late, sal.get('late_arrival_policy', 'actual_time')),
            convert(early, sal.get('early_departure_policy', 'actual_time')))


def _actual_late(first_t, emp):
    """الدقائقُ من بداية الشفت إلى أوّل بصمة — للعرض بجوار المحتسَب."""
    if not first_t:
        return 0
    keys = emp.keys()
    sh_start = _t2m(emp['shift_start'] if 'shift_start' in keys else None,
                    (emp['default_start_time'] if 'default_start_time' in keys
                     and emp['default_start_time'] else '08:00'))
    return max(0, _t2m(first_t, '00:00') - sh_start)


def _actual_early(last_t, emp):
    """الدقائقُ من آخر بصمة إلى نهاية الشفت — الوقتُ الذي لم يُعمل فعلًا."""
    if not last_t:
        return 0
    keys = emp.keys()
    sh_end = _t2m(emp['shift_end'] if 'shift_end' in keys else None,
                  (emp['default_end_time'] if 'default_end_time' in keys
                   and emp['default_end_time'] else '16:00'))
    return max(0, sh_end - _t2m(last_t, '00:00'))


def _break_of(emp):
    try:
        return int(emp['break_minutes'] or 0) if 'break_minutes' in emp.keys() else 0
    except (TypeError, ValueError):
        return 0


def _emp_flex_mode(emp):
    """The explicit shift_types.flex_mode column is the ONLY source of
    flexibility. Names carry no behavior: legacy flexibly-named shifts were
    frozen into an explicit mode by a one-shot startup migration."""
    keys = emp.keys()
    fm = (emp['flex_mode'] if 'flex_mode' in keys else None) or 'none'
    return fm if fm in ('any_time', 'fixed_hours') else 'none'


def _ot_round(mins, step):
    """Overtime rounding: floor to multiples of `step` minutes (0 = exact).
    القانونُ لا يعرف التقريب: الافتراضُ 0، وما فوقه يظهر في فحص القانون."""
    m = max(0, int(mins))
    if step and step > 0:
        m = (m // int(step)) * int(step)
    return m


def _presence_punches(times, ps, pe):
    """All punch times that fell inside the presence window [ps, pe]."""
    return [t for t in times if ps <= t <= pe]


def _presence_missing(times, ps, pe):
    """True when a presence window is set and NO punch fell inside it.
    Mirrors the original presence report: any punch with ps <= t <= pe is OK."""
    return not _presence_punches(times, ps, pe)


def metrics_signature(m):
    return tuple(round(float(m.get(f) or 0), 2) for f in METRIC_FIELDS)


PAYROLL_EMP_COLUMNS = """e.id, e.employee_number, e.name, e.arabic_name,
       e.department, e.position, e.salary, e.hire_date, e.end_of_service_date, e.is_active,
       e.weekly_leave_selected_days, e.weekly_leave_start, e.weekly_leave_days,
       e.default_start_time, e.default_end_time,
       COALESCE(st.hours_per_day, 8) AS hours_per_day,
       st.start_time AS shift_start, st.end_time AS shift_end,
       st.presence_start_time, st.presence_end_time,
       st.flex_mode, st.name AS shift_name, st.description AS shift_notes,
       COALESCE(st.is_split, 0) AS is_split,
       COALESCE(st.break_minutes, 0) AS break_minutes,
       e.nationality, e.gender, e.nursing_until, e.pay_type,
       e.shift_type, e.branch_location"""


def fetch_payroll_employees(conn, dept=None, employee_id=None, active_only=True, period=None):
    """THE single employees+shift source for the whole payroll engine and its
    routes. Every consumer (metrics, payroll, approval API, print, day
    drill-down) MUST use this instead of writing its own SELECT — duplicated
    column lists caused two real bugs (pages disagreeing on the same truth)."""
    # ساعات اليوم لموظف مالوش شفت: سياسة «ساعات اليوم لو الموظف مالوش شفت» (8 لو مش متحددة).
    try:
        from utils.policies import load as _lp
        _dh = float(_lp(conn).get('default_hours_per_day') or 8)
    except Exception:
        _dh = 8.0
    q = f"""SELECT {PAYROLL_EMP_COLUMNS.replace('COALESCE(st.hours_per_day, 8)', f'COALESCE(st.hours_per_day, {_dh:g})')}
            FROM employees e
            LEFT JOIN shift_types st ON st.name = e.shift_type
            WHERE 1 = 1"""
    params = []
    if period is not None:
        # Service-window rule: the DATE decides, not the flag.
        ps, pe = period
        q += (' AND DATE(e.hire_date) <= ?'
              ' AND (e.end_of_service_date IS NULL'
              '      OR DATE(e.end_of_service_date) >= ?)')
        params.extend([pe.isoformat(), ps.isoformat()])
    elif active_only:
        q += ' AND e.is_active = 1'
    if employee_id is not None:
        q += ' AND e.id = ?'
        params.append(int(employee_id))
    if dept:
        q += ' AND e.department = ?'
        params.append(dept)
    q += ' ORDER BY CAST(e.employee_number AS INTEGER), e.employee_number'
    return conn.execute(q, params).fetchall()


def resolve_period(conn, month, year):
    """
    Resolves the company payroll cycle for a labeled (month, year).
    system_settings.payroll_period_start_day (D, 1-28):
      D == 1 -> calendar month [1st .. last day of month]
      D  > 1 -> [day D of previous month .. day D-1 of labeled month]
    Read directly from DB (bypasses the settings cache) so a changed setting
    takes effect immediately and deterministically.
    """
    month = int(month)
    year = int(year)
    d = 1
    try:
        r = conn.execute("SELECT payroll_period_start_day FROM system_settings WHERE id = 1").fetchone()
        if r and r['payroll_period_start_day'] is not None:
            d = int(r['payroll_period_start_day'])
    except Exception:
        d = 1
    d = max(1, min(d, 28))
    if d == 1:
        start = date(year, month, 1)
        end = date(year, month, calendar.monthrange(year, month)[1])
    else:
        pm, py = (12, year - 1) if month == 1 else (month - 1, year)
        start = date(py, pm, d)
        end = date(year, month, d) - timedelta(days=1)
    return start, end


def compute_month_metrics(conn, month, year, employees=None, day_sink=None, period=None):
    """
    Deterministic monthly metrics per active employee, computed ONLY from
    documented sources. Returns {employee_id: metrics dict} with keys:
      required_days, required_hours  (scheduled minus weekly off / holidays
                                      / approved leaves / excuses)
      actual_days, actual_hours      (days with a valid first->last span;
                                      spans on off/holiday days still count)
      partial_days                   (scheduled days punched but with no
                                      valid span -> missing punch)
      absent_days                    (scheduled days with no punch at all)
      sick_days, unpaid_days         (working days inside approved leaves,
                                      classified by leave type / paid flag)
      excuse_days                    (working days covered by an excuse)

    `day_sink` (قائمة) — إن مُرِّرت، يُلحَق بها صفٌّ لكلّ يوم: ما أضافه
    **هذا اليومُ** إلى عدّادات الشهر.

    ## ولماذا بالفرق لا بإعادة الحساب

    يُؤخذ `m` قبل اليوم وبعده، والصفُّ هو الفرق. فلا يُكتب هنا فرعٌ
    ثانٍ يصنّف اليوم ويعدّه — نسختان من قاعدةٍ واحدة تفترقان يومًا.
    الفرقُ **هو** ما أضافه الفرعُ الحقيقيّ، فمجموعُ الأيّام يساوي الشهرَ
    بالبناء لا بالحرص. وبلا `day_sink` لا يتغيّر شيء: لا لقطة ولا ضمّ.

    والمالُ لا يُقسَم على الأيّام: البصمةُ الناقصة متدرّجةٌ بترتيبها
    في الشهر، وجزاءُ التواجد والإضافيّ مسقوفان شهريًّا، وشرائحُ
    المرضيّة تتبع أشهرًا سابقة. فلا رقمَ صحيحًا لليوم الواحد.
    """
    month = int(month)
    year = int(year)
    # period=(من، إلى): فترة مخصّصة (التقرير الشامل) بدل دورة الشهر — نفس الحساب بالظبط.
    p_start, p_end = period or resolve_period(conn, month, year)
    start_iso, end_iso = p_start.isoformat(), p_end.isoformat()

    if employees is None:
        employees = fetch_payroll_employees(conn, period=(p_start, p_end))
    sal = get_salary_settings_v2(conn, with_policies=False)
    from utils.policies import load as _load_policies
    _P = _load_policies(conn, sal)          # سياسات بتاريخ سريان: لكل يوم قيمته (utils/policies)
    _WO = _WeeklyOff(conn, _P.get('default_weekly_off', day=p_end))
    from utils.policies import approved_overtime as _ot_appr
    _OTA = _ot_appr(conn, start_iso, end_iso)

    def _ot_gate(mins, emp_id_, ds_, sd_):
        """الإضافي بعد سياسات اليوم: أقل حد، والموافقة (لو مطلوبة: لحد المعتمد لليوم ده)."""
        if mins <= 0:
            return 0
        if mins < float(sd_.get('overtime_min_minutes', 0) or 0):
            return 0
        _ap = _OTA.get((int(emp_id_), ds_))
        if str(sd_.get('overtime_requires_approval', '0')) == '1':
            return min(mins, _ap or 0)
        # الإضافي القصير (أقل من حد المراجعة) مابيضيعش ومابيتصرفش لوحده: محتاج تصنيف/موافقة
        # (لو التكليف ثابت). بيتصرف لو اتوافق عليه، وغير كده بيتسجل «محتاج مراجعة».
        if mins < float(sd_.get('overtime_review_minutes', 15) or 0):
            if _ap is not None:
                return min(mins, _ap)
            _OT_PEND[(int(emp_id_), ds_)] = int(mins)
            return 0
        return mins
    _OT_PEND = {}
    # الراتب الساري في كل يوم (سياسة «الراتب المستخدم»): معامل اليوم = راتبه ÷ متوسط الدورة.
    from utils.pay_history import salary_history as _sh_load, salary_on as _sal_on, period_salary as _psal
    _SH = _sh_load(conn, [e['id'] for e in employees])

    holidays = {
        r['date'][:10] for r in conn.execute(
            "SELECT date FROM official_holidays WHERE DATE(date) BETWEEN ? AND ?",
            (start_iso, end_iso)).fetchall()
    }

    # شفتُ كلّ يومٍ من تاريخ الشفتات، وبصماتُه (الليليُّ يملك صباح الغد) —
    # من utils/workday، المصدرِ نفسِه الذي يقرؤه عرضُ اليوم.
    from utils import workday as _wday
    _wdays = _wday.build(conn, employees, p_start, p_end, net_span_hours)

    # Approved leaves overlapping the month, with classification
    leave_rows = conn.execute('''
        SELECT lr.employee_id, lr.start_date, lr.end_date,
               COALESCE(lr.is_paid_leave, 0) AS is_paid,
               lt.name AS type_name, lt.law_kind AS law_kind,
               lr.leave_duration_type, lr.start_time, lr.end_time
        FROM leave_requests lr
        JOIN leave_types lt ON lt.id = lr.leave_type_id
        WHERE lr.status = 'approved'
          AND COALESCE(lr.is_deleted, 0) = 0
          AND NOT (DATE(lr.end_date) < ? OR DATE(lr.start_date) > ?)
    ''', (start_iso, end_iso)).fetchall()
    leaves_map = {}
    hperm_map = {}   # emp_id -> {date_iso: (hours, from, to)}
    for r in leave_rows:
        s, e = _parse_d(r['start_date']), _parse_d(r['end_date'])
        if not (s and e):
            continue
        if (r['leave_duration_type'] or '') == 'hourly':
            if r['start_time'] and r['end_time']:
                _h = max(0.0, (_t2m(r['end_time'], '00:00') - _t2m(r['start_time'], '00:00')) / 60.0)
                if _h > 0:
                    hperm_map.setdefault(r['employee_id'], {})[s.isoformat()] = \
                        (round(_h, 2), str(r['start_time'])[:5], str(r['end_time'])[:5])
            continue
        leaves_map.setdefault(r['employee_id'], []).append(
            (s, e, bool(r['is_paid']), _leave_kind(r['law_kind'], r['type_name']) == 'sick', r['type_name'],
             _leave_kind(r['law_kind'], r['type_name'])))

    # Excuses in the month
    exc_rows = conn.execute('''
        SELECT employee_id, date, side FROM attendance_excuses
        WHERE DATE(date) BETWEEN ? AND ?
    ''', (start_iso, end_iso)).fetchall()
    excuses_map = {}
    for r in exc_rows:
        excuses_map.setdefault(r['employee_id'], {})[str(r['date'])[:10]] = r['side']

    _ram = ramadan_dates(conn, p_start, p_end)

    _period_days = []
    _d = p_start
    while _d <= p_end:
        _period_days.append(_d)
        _d += timedelta(days=1)

    out = {}
    for emp in employees:
        emp_id = emp['id']
        _W = _wdays.get(emp_id, {'views': {}, 'rec': {}})
        _avg_sal = _psal(_SH.get(emp_id), emp['salary'], p_start, p_end)[0] or 0.0
        # المرضيّةُ تغلب ما تداخل معها (المادة 70): يومٌ مرضيٌّ داخل السنويّة
        # يُحسب مرضيًّا بشرائحه، ولا يُنقص رصيدَ السنويّة.
        emp_leaves = sorted(leaves_map.get(emp_id, []), key=lambda lv: not lv[3])
        emp_excuses = excuses_map.get(emp_id, {})
        hire_dt = _parse_d(emp['hire_date']) if 'hire_date' in emp.keys() else None
        eos_dt = (_parse_d(emp['end_of_service_date'])
                  if 'end_of_service_date' in emp.keys() else None)

        m = {f: 0 for f in METRIC_FIELDS}
        m['required_hours'] = 0.0
        m['actual_hours'] = 0.0
        # خارج التوقيع (METRIC_FIELDS) عمدًا: إضافتُها إليه تُبطل كلَّ اعتمادٍ
        # قائم. الفعليُّ يفصل أجرَ الوقت الذي لم يُعمل عن الجزاء فوقه،
        # والباقي تنبيهاتُ المادة 66.
        for _k in LAW_METRIC_FIELDS:
            m[_k] = 0
        _ot_week_days = {}
        _day_log = []
        emp_hperm = hperm_map.get(emp_id, {})
        _gl = int(float(sal.get('grace_late_minutes', 10) or 10))
        _ge = int(float(sal.get('early_departure_grace_minutes',
                                sal.get('grace_early_minutes', 5)) or 5))
        _ot_step = int(float(sal.get('overtime_round_to_minutes', 0) or 0))
        # اختياري: الإضافي يتخصم منه تأخير الصبح (اللي جه متأخر ساعة ومشي متأخر ساعة مالوش إضافي).
        _ot_net_late = str(sal.get('overtime_net_of_late', '0')).strip() == '1'

        _pend = None   # [ds, kind, note, rec, snap] — يوم ينتظر التفريغ
        _dayx = {}     # يوم ← {الراتب الساري، أساس أجر الساعة} — بيتحفظ مع أيام الكشف المعتمد

        def _flush(p):
            ds_, kind_, note_, rec_, snap_ = p
            delta = {}
            for k, v in m.items():
                if k in _INTERNAL_WEIGHTS:
                    continue                      # أوزان داخلية للفلوس — مش عدّادات يوم
                dv = v - snap_.get(k, 0)
                if dv:
                    delta[k] = round(dv, 4) if isinstance(dv, float) else dv
            day_sink.append({
                'employee_id': emp_id, 'date': ds_, 'kind': kind_, 'note': note_,
                'first': rec_[5][0] if rec_ else None,
                'last': (rec_[5][-1] if rec_ and rec_[2] else None),
                'punches': len(rec_[3]) if rec_ else 0,
                'span_hours': round(rec_[0], 4) if rec_ else 0.0,
                'delta': delta,
                'salary_on_day': (_dayx.get(ds_) or {}).get('salary'),
                'hour_basis': (_dayx.get(ds_) or {}).get('hours'),
            })

        for d in _period_days:
            # يُفرَّغ اليومُ السابق هنا: كلُّ فرعٍ ينتهي بـ`continue`، فرأسُ
            # الدورة هو الموضعُ الوحيد الذي يبلغه كلُّ يومٍ بعد انتهائه.
            if day_sink is not None and _pend is not None:
                _flush(_pend)
                _pend = None
            ds = d.isoformat()
            # شفتُ هذا اليوم (قد يختلف عن أمس): ساعاتُه وتوقيتُه ومرونتُه.
            ev = _W['views'].get(ds) or emp
            evk = ev.keys()
            hpd = float(ev['hours_per_day'] or 8)
            # سياسات اليوم ده (سماح، سياسة تأخير/انصراف، تقريب الإضافي…): تغيير يوم 15 بيسري من 15.
            if _P.rows:
                _sd = _P.day_view(sal, emp_id, d, emp['branch_location'] if 'branch_location' in emp.keys() else None)
                _gl = int(float(_sd.get('grace_late_minutes', 10) or 10))
                _ge = int(float(_sd.get('early_departure_grace_minutes', _sd.get('grace_early_minutes', 5)) or 5))
                _ot_step = int(float(_sd.get('overtime_round_to_minutes', 0) or 0))
                _ot_net_late = str(_sd.get('overtime_net_of_late', '0')).strip() == '1'
            else:
                _sd = sal
            # أجر الساعة: ساعات شفت اليوم، أو عدد ثابت (سياسة «أساس أجر الساعة»).
            _hr = (float(_sd.get('hourly_rate_fixed_hours', 8) or 8)
                   if str(_sd.get('hourly_rate_basis', 'shift')) == 'fixed' else hpd) or 8.0
            _sal_day = _sal_on(_SH.get(emp_id), emp['salary'], ds)
            _f = (_sal_day / _avg_sal) if _avg_sal else 1.0
            _dayx[ds] = {'salary': round(float(_sal_day or 0), 3), 'hours': _hr}
            flex = _emp_flex_mode(ev)
            pres_ps = ev['presence_start_time'] if 'presence_start_time' in evk else None
            pres_pe = ev['presence_end_time'] if 'presence_end_time' in evk else None
            pres_on = bool(pres_ps and pres_pe)
            _sh_s = _t2m(ev['shift_start'] if 'shift_start' in evk else None,
                         (ev['default_start_time'] if 'default_start_time' in evk
                          and ev['default_start_time'] else '08:00'))
            _sh_e = _t2m(ev['shift_end'] if 'shift_end' in evk else None,
                         (ev['default_end_time'] if 'default_end_time' in evk
                          and ev['default_end_time'] else '16:00'))
            rec = _W['rec'].get(ds)
            span = rec[0] if rec is not None else None
            if rec is not None and rec[4]:
                span = 0.0   # مقسّمٌ ناقص الفترات: بصمةٌ ناقصة، وساعاتُه تُضاف أدناه
            if day_sink is not None:
                _pend = [ds, 'outside', '', rec, dict(m)]

            if hire_dt and d < hire_dt:
                continue
            if eos_dt and d > eos_dt:
                continue
            _wk = (d - timedelta(days=(d.isoweekday() % 7))).isoformat()
            # الإجازة مع الراحة أو العطلة: حسب سياسة نوع الإجازة (utils/policies.leave_rules).
            # الافتراضي (أيام عمل، تستثني الراحة والعطلات) = الراحة والعطلة مقدَّمين زي ما كان.
            _is_rest = (d.isoweekday() % 7) in _WO.on(emp, d)
            _is_hol = ds in holidays
            leave_hit = next((lv for lv in emp_leaves if lv[0] <= d <= lv[1]), None)
            if leave_hit:
                _cal, _x_rest, _x_hol, _punch_work = _P.leave_rules(leave_hit[5], emp_id, d, emp['branch_location'] if 'branch_location' in emp.keys() else None)
                if (_is_rest and not _cal and _x_rest) or (_is_hol and not _cal and _x_hol):
                    if _pend is not None:
                        _pend[2] = 'in_leave:' + str(leave_hit[4] or '')
                    leave_hit = None                       # اليوم يفضل راحة/عطلة («داخل فترة إجازة»)
                elif _punch_work and span is not None and span > 0:
                    leave_hit = None                       # بصمة في يوم الإجازة = يوم شغل (سياسة)؛ نوعه الطبيعي زي ما هو
                else:
                    _is_rest = _is_hol = False             # اليوم إجازة
            if _is_rest:
                if _pend is not None: _pend[1] = 'rest'
                m['weekly_off_days'] += 1
                _worked = span is not None and span > 0
                if _worked:
                    m['actual_days'] += 1
                    m['actual_hours'] += span
                    _x = _ot_gate(_ot_round(span * 60, _ot_step), emp_id, ds, _sd)
                    m['ot_weekend_mins'] += _x
                    m['ot_weekend_w'] += _x / _hr
                    m['ot_weekend_ws'] += _x / _hr * _f
                _day_log.append((_wk, 'rest', _worked))
                continue
            if _is_hol:
                if _pend is not None: _pend[1] = 'holiday'
                m['holiday_days'] += 1
                _worked = span is not None and span > 0
                if _worked:
                    m['actual_days'] += 1
                    m['actual_hours'] += span
                    _x = _ot_gate(_ot_round(span * 60, _ot_step), emp_id, ds, _sd)
                    m['ot_holiday_mins'] += _x
                    m['ot_holiday_w'] += _x / _hr
                    m['ot_holiday_ws'] += _x / _hr * _f
                _day_log.append((_wk, 'rest', _worked))
                continue

            if leave_hit:
                _, _, is_paid, is_sick, _, _kind = leave_hit
                if _pend is not None:
                    _pend[1] = ('leave_sick' if is_sick
                                else 'leave_paid' if is_paid else 'leave_unpaid')
                    _pend[2] = str(leave_hit[4] or '')
                _day_log.append((_wk, 'work', bool(is_paid or is_sick)))
                if is_sick:
                    m['sick_days'] += 1
                elif not is_paid:
                    m['unpaid_days'] += 1
                    m['unpaid_f'] += _f
                else:
                    m['paid_leave_days'] += 1
                if span is not None and span > 0:
                    m['actual_days'] += 1
                    m['actual_hours'] += span
                continue  # not required either way

            punched = rec is not None
            exc_side = emp_excuses.get(ds, '__none__')
            excused = exc_side != '__none__'

            if excused and not punched:
                if _pend is not None: _pend[1] = 'excused'
                _day_log.append((_wk, 'work', True))
                # Whole-day excuse on an absent day -> not required at all
                m['excuse_days'] += 1
                continue
            # (side value used below for waivers)

            # A scheduled, required working day
            if _pend is not None:
                _pend[1] = 'work' if punched else 'absent'
            _day_log.append((_wk, 'work', punched))
            m['required_days'] += 1
            # رمضان: 6 ساعات في اليوم (المادة 64)؛ والرضاعة: ساعتان (المادة 25).
            _hpd_day = min(hpd, RAMADAN_DAY_HOURS) if ds in _ram else hpd
            if nursing_on(emp, d):
                _hpd_day = max(0.0, _hpd_day - NURSING_MINUTES / 60.0)
            m['required_hours'] += _hpd_day
            if ds in _ram and span and span > RAMADAN_DAY_HOURS:
                m['ramadan_over_6h'] += 1

            hp = emp_hperm.get(ds)

            if flex == 'any_time':
                # Any-Time contract: ANY punch = a full credited day.
                # No lateness, no early-leave, no missing-punch concept.
                if hp:
                    m['hourly_perm_hours'] += hp[0]
                if excused:
                    m['excuse_days'] += 1
                if punched:
                    m['actual_days'] += 1
                    m['actual_hours'] += hpd
                    if pres_on and not excused and _presence_missing(rec[3], pres_ps, pres_pe):
                        m['presence_missing'] += 1
                elif not excused:
                    m['absent_days'] += 1
                    m['absent_f'] += _f
                continue

            hp_touch_start = hp_touch_end = hp_cover_pres = False
            if hp:
                m['hourly_perm_hours'] += hp[0]
                m['required_hours'] -= min(hp[0], hpd)
                _pf = _t2m(_wday.rotate(ev, hp[1]), '00:00')
                _pt = _t2m(_wday.rotate(ev, hp[2]), '00:00')
                hp_touch_start = _pf <= _sh_s + _gl
                hp_touch_end = _pt >= _sh_e - _ge
                if pres_on:
                    hp_cover_pres = not (_pt <= _t2m(pres_ps, '00:00')
                                         or _pf >= _t2m(pres_pe, '00:00'))
            if span is not None and span > 0:
                m['actual_days'] += 1
                m['actual_hours'] += span
                _d_ot = 0
                if flex == 'none' and rec[2]:
                    _ot_raw = _t2m(rec[2], '00:00') - _sh_e
                    if _ot_net_late and rec[1]:
                        _ot_raw -= max(0, _t2m(rec[1], '00:00') - _sh_s)
                    if _ot_raw > 0:
                        _d_ot = _ot_round(_ot_raw, _ot_step)
                elif flex == 'fixed_hours' and span > hpd:
                    _d_ot = _ot_round((span - hpd) * 60, _ot_step)
                _d_ot = _ot_gate(_d_ot, emp_id, ds, _sd)
                if _d_ot > 0:
                    m['ot_weekday_mins'] += _d_ot
                    m['ot_weekday_w'] += _d_ot / _hr
                    m['ot_weekday_ws'] += _d_ot / _hr * _f
                    m['ot_days'] += 1
                    if _d_ot > OT_DAY_MAX_MINS:
                        m['ot_days_over_2h'] += 1
                    _ot_week_days[_wk] = _ot_week_days.get(_wk, 0) + 1
            if punched and flex == 'none':
                if ev['is_split'] if 'is_split' in ev.keys() else False:
                    lm, em = _split_late_early(rec[3], ev, _sd)
                else:
                    lm, em = _charged_late_early(rec[1], rec[2], ev, _sd)
                _hp_reduce = str(_sd.get('hourly_perm_effect', 'cancel')) == 'reduce'
                _hp_m = int(round(hp[0] * 60)) if hp else 0
                if exc_side == 'in':
                    lm = 0   # entry excuse waives lateness
                elif hp_touch_start:
                    lm = max(0, lm - _hp_m) if _hp_reduce else 0   # الاستئذان: يلغي أو يقلل بمدته (سياسة)
                if exc_side == 'out':
                    em = 0   # exit excuse waives early leave
                elif hp_touch_end:
                    em = max(0, em - _hp_m) if _hp_reduce else 0
                if nursing_on(emp, d):
                    lm, em = nursing_waive(lm, em)
                m['late_mins'] += lm
                m['early_mins'] += em
                m['late_w'] += lm / _hr
                m['early_w'] += em / _hr
                m['late_ws'] += lm / _hr * _f
                m['early_ws'] += em / _hr * _f
                if lm:
                    m['late_actual_mins'] += min(lm, _actual_late(rec[1], ev))
                if em:
                    m['early_actual_mins'] += min(em, _actual_early(rec[2], ev))
            if punched and pres_on and not excused and not hp_cover_pres \
                    and _presence_missing(rec[3], pres_ps, pres_pe):
                # A documented excuse for the day waives its presence
                # violation as well (fairness: one justification per day).
                m['presence_missing'] += 1
            if excused:
                # Punch-side excuse: the day IS worked/required; the excuse
                # only waives the punch deficiency. Hours stay as recorded,
                # and the day COUNTS as an actual worked day.
                m['excuse_days'] += 1
                if span is not None and span <= 0:
                    m['actual_days'] += 1
            elif span is None:
                m['absent_days'] += 1
                m['absent_f'] += _f
            elif span <= 0:
                m['partial_days'] += 1  # punched, but missing in/out
                if rec[4] and rec[0] > 0:
                    # فتراتُ المقسّم المكتملة عملٌ حقيقيّ: تُحسب ساعاتُها كعرض اليوم
                    m['actual_hours'] += rec[0]

        if day_sink is not None and _pend is not None:
            _flush(_pend)
            _pend = None
        m['required_hours'] = round(max(m['required_hours'], 0.0), 2)
        m['actual_hours'] = round(m['actual_hours'], 2)
        m['hourly_perm_hours'] = round(m['hourly_perm_hours'], 2)
        m['ot_weeks_over_3d'] = sum(1 for n in _ot_week_days.values()
                                    if n > OT_WEEK_MAX_DAYS)
        m['ot_pending_review'] = sorted((d_, n_) for (e_, d_), n_ in _OT_PEND.items() if e_ == emp_id)
        _credited_weeks = {w for (w, k, c) in _day_log if c}
        m['unentitled_rest_days'] = sum(
            1 for (w, k, c) in _day_log
            if k == 'rest' and not c and w not in _credited_weeks)
        out[emp_id] = m
    return out


def get_hours_approvals(conn, month, year):
    rows = conn.execute('''
        SELECT a.*, u.username AS approved_by_name
        FROM payroll_hours_approvals a
        LEFT JOIN users u ON u.id = a.approved_by
        WHERE a.month = ? AND a.year = ?
    ''', (int(month), int(year))).fetchall()
    return {r['employee_id']: dict(r) for r in rows}


def approval_state(appr_row, live_metrics, period_start_iso=None, period_end_iso=None):
    """Returns 'approved' | 'stale' | 'pending' for one employee.
    A signature is fresh only if BOTH the metric tuple and the attested
    period window match the current computation."""
    if not appr_row:
        return 'pending'
    keys = appr_row.keys()
    stored_ps = appr_row['period_start'] if 'period_start' in keys else None
    stored_pe = appr_row['period_end'] if 'period_end' in keys else None
    if period_start_iso and stored_ps and (
            str(stored_ps)[:10] != period_start_iso or str(stored_pe)[:10] != period_end_iso):
        return 'stale'
    stored = {
        'required_days': appr_row['required_days'], 'actual_days': appr_row['actual_days'],
        'required_hours': appr_row['required_hours'], 'actual_hours': appr_row['computed_hours'],
        'partial_days': appr_row['partial_days'], 'absent_days': appr_row['absent_days'],
        'sick_days': appr_row['sick_days'], 'unpaid_days': appr_row['unpaid_days'],
        'excuse_days': appr_row['excuse_days'],
        'weekly_off_days': appr_row['weekly_off_days'] if 'weekly_off_days' in keys else 0,
        'holiday_days': appr_row['holiday_days'] if 'holiday_days' in keys else 0,
        'late_mins': appr_row['late_mins'] if 'late_mins' in keys else 0,
        'early_mins': appr_row['early_mins'] if 'early_mins' in keys else 0,
        'presence_missing': appr_row['presence_missing'] if 'presence_missing' in keys else 0,
        'hourly_perm_hours': appr_row['hourly_perm_hours'] if 'hourly_perm_hours' in keys else 0,
        'ot_weekday_mins': appr_row['ot_weekday_mins'] if 'ot_weekday_mins' in keys else 0,
        'ot_weekend_mins': appr_row['ot_weekend_mins'] if 'ot_weekend_mins' in keys else 0,
        'ot_holiday_mins': appr_row['ot_holiday_mins'] if 'ot_holiday_mins' in keys else 0,
        'unentitled_rest_days': (appr_row['unentitled_rest_days']
                                 if 'unentitled_rest_days' in keys else 0),
    }
    return 'approved' if metrics_signature(stored) == metrics_signature(live_metrics) else 'stale'


def attest_hours(conn, month, year, items, user_id):
    """
    Attestation: snapshots SERVER-COMPUTED metrics for the given employees.
    `items` = [{'employee_id': int, 'notes': str?}, ...] — no numbers accepted.
    Returns count saved.
    """
    month = int(month)
    year = int(year)
    p_start, p_end = resolve_period(conn, month, year)
    metrics = compute_month_metrics(conn, month, year)
    saved = 0
    for it in items:
        emp_id = int(it['employee_id'])
        m = metrics.get(emp_id)
        if m is None:
            continue
        notes = (it.get('notes') or '').strip()
        conn.execute('''
            INSERT INTO payroll_hours_approvals
                (employee_id, month, year,
                 required_hours, computed_hours, approved_hours,
                 required_days, actual_days, partial_days, absent_days,
                 sick_days, unpaid_days, excuse_days,
                 weekly_off_days, holiday_days, late_mins, early_mins,
                 presence_missing, hourly_perm_hours,
                 ot_weekday_mins, ot_weekend_mins, ot_holiday_mins,
                 unentitled_rest_days,
                 period_start, period_end,
                 notes, approved_by, approved_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(employee_id, month, year) DO UPDATE SET
                required_hours = excluded.required_hours,
                computed_hours = excluded.computed_hours,
                approved_hours = excluded.approved_hours,
                required_days = excluded.required_days,
                actual_days = excluded.actual_days,
                partial_days = excluded.partial_days,
                absent_days = excluded.absent_days,
                sick_days = excluded.sick_days,
                unpaid_days = excluded.unpaid_days,
                excuse_days = excluded.excuse_days,
                weekly_off_days = excluded.weekly_off_days,
                holiday_days = excluded.holiday_days,
                late_mins = excluded.late_mins,
                early_mins = excluded.early_mins,
                presence_missing = excluded.presence_missing,
                hourly_perm_hours = excluded.hourly_perm_hours,
                ot_weekday_mins = excluded.ot_weekday_mins,
                ot_weekend_mins = excluded.ot_weekend_mins,
                ot_holiday_mins = excluded.ot_holiday_mins,
                unentitled_rest_days = excluded.unentitled_rest_days,
                period_start = excluded.period_start,
                period_end = excluded.period_end,
                notes = excluded.notes,
                approved_by = excluded.approved_by,
                approved_at = CURRENT_TIMESTAMP
        ''', (emp_id, month, year,
              m['required_hours'], m['actual_hours'], m['actual_hours'],
              m['required_days'], m['actual_days'], m['partial_days'],
              m['absent_days'], m['sick_days'], m['unpaid_days'], m['excuse_days'],
              m['weekly_off_days'], m['holiday_days'],
              m['late_mins'], m['early_mins'], m['presence_missing'],
              round(m['hourly_perm_hours'], 2),
              m['ot_weekday_mins'], m['ot_weekend_mins'], m['ot_holiday_mins'],
              m['unentitled_rest_days'],
              p_start.isoformat(), p_end.isoformat(),
              notes, user_id))
        # أيّامُ الإضافيّ: خارج التوقيع، تُحفظ لعدّ حدّ الـ90 يومًا في السنة.
        conn.execute('UPDATE payroll_hours_approvals SET ot_days = ? '
                     'WHERE employee_id = ? AND month = ? AND year = ?',
                     (m.get('ot_days', 0), emp_id, month, year))
        saved += 1
    return saved


def _sick_tiers(conn):
    """Kuwait sick-pay tiers for the sick leave type: [(start_day, end_day, pct)]."""
    rows = conn.execute("""
        SELECT t.start_day, t.end_day, t.payment_percentage, lt.name, lt.law_kind
        FROM leave_tiers t JOIN leave_types lt ON lt.id = t.leave_type_id
        ORDER BY t.start_day""").fetchall()
    return [(r['start_day'], r['end_day'], float(r['payment_percentage']))
            for r in rows if _leave_kind(r['law_kind'], r['name']) == 'sick']


def _tier_pct(tiers, position):
    for s, e, pct in tiers:
        if s <= position <= e:
            return pct
    return 0.0  # beyond the last tier -> unpaid


def _prior_sick_map(conn, employees, p_start, basis='calendar', count='working'):
    """Approved sick WORKING days per employee within the tier year window,
    up to (but excluding) the period start — the cumulative base for tiers.
    basis='calendar' -> Jan 1 of the period year.
    basis='hire'     -> each employee's latest hire anniversary <= p_start."""
    def _anniv(hire):
        h = _parse_d(hire)
        if not h:
            return date(p_start.year, 1, 1)
        try:
            a = h.replace(year=p_start.year)
        except ValueError:  # Feb 29
            a = date(p_start.year, 2, 28)
        return a if a <= p_start else a.replace(year=p_start.year - 1)

    ys_map = {}
    for e in employees:
        hire = e['hire_date'] if 'hire_date' in e.keys() else None
        ys_map[e['id']] = (_anniv(hire) if basis == 'hire'
                           else date(p_start.year, 1, 1))
    if not ys_map:
        # فترةٌ بلا موظّفين (كلُّهم عُيّنوا بعدها) — لا رصيدَ مرضيّ يُعدّ. كانت
        # `min()` تسقط هنا، فيسقط الكشفُ كلُّه بدل أن يكون فارغًا.
        return {}
    min_ys = min(ys_map.values())
    if p_start <= min_ys:
        return {}
    cutoff = (p_start - timedelta(days=1)).isoformat()
    hol = {r['date'][:10] for r in conn.execute(
        "SELECT date FROM official_holidays WHERE DATE(date) BETWEEN ? AND ?",
        (min_ys.isoformat(), cutoff)).fetchall()}
    rows = conn.execute("""
        SELECT lr.employee_id, lr.start_date, lr.end_date, lt.name AS type_name, lt.law_kind AS law_kind
        FROM leave_requests lr JOIN leave_types lt ON lt.id = lr.leave_type_id
        WHERE lr.status = 'approved'
          AND DATE(lr.start_date) <= ? AND DATE(lr.end_date) >= ?""",
        (cutoff, min_ys.isoformat())).fetchall()
    off_by_emp = {e['id']: _weekly_off_set(e) for e in employees}
    out = {}
    for r in rows:
        if _leave_kind(r['law_kind'], r['type_name']) != 'sick':
            continue
        emp_id = r['employee_id']
        off = off_by_emp.get(emp_id)
        if off is None:
            continue
        d, e = _parse_d(r['start_date']), _parse_d(r['end_date'])
        if not d or not e:
            continue
        d = max(d, ys_map.get(emp_id, min_ys))
        e = min(e, p_start - timedelta(days=1))
        while d <= e:
            if count == 'calendar' or ((d.isoweekday() % 7) not in off and d.isoformat() not in hol):
                out[emp_id] = out.get(emp_id, 0) + 1
            d += timedelta(days=1)
    return out


def _unexec(item, cut, reason, original=None):
    """بند اتحسب وجزء منه ماتنفّذش: الأصل، والمخصوم، والباقي، والسبب."""
    orig = round(float(original if original is not None else item['amount']), 3)
    cut = round(float(cut), 3)
    return {'code': item.get('code'), 'name_ar': item.get('name_ar'), 'source': item.get('source'),
            'tx_id': item.get('tx_id'), 'loan_id': item.get('loan_id'), 'reference': item.get('reference'),
            'original': orig, 'deducted': round(orig - cut, 3), 'remaining': cut, 'reason': reason}


_SRC_LABEL = {'employee': 'استثناء الموظف', 'group': 'سياسة المجموعة', 'company': 'سياسة الشركة',
              'legacy': 'صفحة الإعدادات', 'system': 'افتراضي النظام', 'leave_kind': 'سياسة نوع الإجازة',
              'item': 'سياسة البند'}


def policy_source(P, key, emp, day):
    """«القيمة — المصدر (من التاريخ)» للعرض في «كيف اتحسبت؟»."""
    from utils.policies import REGISTRY
    v, src, row = P.resolve(key, emp['id'], day, emp['branch_location'] if 'branch_location' in emp.keys() else None)
    meta = REGISTRY.get(key, {})
    shown = dict(meta.get('choices') or []).get(v, v)
    return f"{meta.get('label', key)}: {shown} — {_SRC_LABEL.get(src, src)}" + (
        f" من {row['effective_from']}" if row else '')


def _explain_items(allowances, deductions, P, emp, day, basic, daily_rate, day_wage, att, ot_detail,
                   late_f, ot_f, basis, custom_div, sal, pen_f=1.0):
    """«كيف اتحسبت؟» لكل بند محسوب: المعادلة بالأرقام، والسياسات اللي اتطبقت ومصدرها وتاريخها."""
    div = {'26': '26', '30': '30', 'working': 'أيام الجدول', 'custom': f'{custom_div:g}'}.get(basis, basis)
    rate = f"الأجر اليومي {daily_rate:.3f} = الأساسي {basic:.3f} ÷ {div}"
    src = lambda k: policy_source(P, k, emp, day)
    # الأجر المكتوب هو اللي اتحسب بيه البند فعلًا (من مبلغه وأيامه)، مش حساب تاني — عشان التفسير
    # مايقولش رقم والخصم بيقول رقم تاني.
    def _per(d):
        n = float(d.get('days') or 0)
        a = float(d.get('amount') or 0) + float(d.get('deferred') or 0) + float(d.get('capped_by_law') or 0)
        return a / n if n else day_wage
    def _base_note(f):
        return (f" = الأجر اليومي {daily_rate:.3f} × {f:.4f} (الأساسي + البدلات الداخلة ÷ الأساسي)"
                if abs(f - 1) > 1e-9 else '')
    for d in deductions + allowances:
        c, ex = d.get('code'), None
        if c == 'absence_deduction':
            _p = _per(d)
            ex = [f"{d.get('days', att.get('absent_days', 0))} يوم × أجر يوم {_p:.3f}" + _base_note(_p / daily_rate if daily_rate else 1), rate,
                  src('absence_deduction_base'), src('daily_rate_basis'), src('salary_day_basis')]
        elif c == 'unpaid_leave_deduction':
            _p = _per(d)
            ex = [f"{d.get('days')} يوم × أجر يوم {_p:.3f}" + _base_note(_p / daily_rate if daily_rate else 1), rate,
                  src('absence_deduction_base')]
        elif c in ('lateness_deduction', 'early_leave_deduction'):
            late = c == 'lateness_deduction'
            ex = [f"{att.get('late_mins' if late else 'early_mins', 0)} دقيقة ÷ 60 × أجر ساعة كل يوم (الأجر اليومي ÷ ساعات شفت اليوم)"
                  + (f" × {late_f:.4f} (البدلات الداخلة)" if abs(late_f - 1) > 1e-9 else ''), rate,
                  src('grace_late_minutes' if late else 'early_departure_grace_minutes'),
                  src('late_arrival_policy' if late else 'early_departure_policy'),
                  src('late_count_from' if late else 'early_count_from'), src('hourly_rate_basis'), src('late_wage_base')]
            if d.get('capped_by_law'):
                ex.append(f"اتخفض {d['capped_by_law']:.3f} بسقف الجزاءات — " + src('penalty_monthly_cap_days'))
        elif c == 'missing_punch_penalty':
            ex = [f"{d.get('days')} يوم ناقص البصمة ← أيام خصم حسب السياسة × أجر يوم {daily_rate * pen_f:.3f}"
                  + _base_note(pen_f), src('penalty_wage_base'),
                  src('missing_punch_policy'), src('missing_punch_penalty_1'), src('missing_punch_penalty_2'),
                  src('missing_punch_penalty_3')]
        elif c == 'overtime' and ot_detail:
            ex = [f"عادي {ot_detail['weekday_hours']:g} س = {ot_detail['weekday_amount']:.3f}، راحة {ot_detail['weekend_hours']:g} س = "
                  f"{ot_detail['weekend_amount']:.3f}، عطلة {ot_detail['holiday_hours']:g} س = {ot_detail['holiday_amount']:.3f}",
                  "كل ساعة × أجر ساعة يومها × المعامل" + (f" × {ot_f:.4f} (البدلات الداخلة)" if abs(ot_f - 1) > 1e-9 else ''),
                  rate, src('weekday_ot_multiplier'), src('weekend_ot_multiplier'), src('holiday_ot_multiplier'),
                  src('overtime_round_to_minutes'), src('overtime_min_minutes'), src('overtime_requires_approval'),
                  src('overtime_wage_base')]
        elif c == 'social_insurance_emp':
            ex = [f"الأجر الخاضع {d.get('base', 0):.3f} × النسبة" + (' (صندوق)' if d.get('fund_id') else ''),
                  src('pifss_subject'), src('pifss_wage_base')] + ([] if d.get('fund_id') else
                                                                   [src('pifss_employee_pct'), src('pifss_salary_cap')])
        elif c == 'loan_installment':
            ex = ['قسط السلفة الشهري' + (f" — اتأجل منه {d['deferred']:.3f} بحد السلف" if d.get('deferred') else ''),
                  src('loan_deduction_cap_pct'), src('loan_cap_wage_base')]
        elif c in ('pre_hire_days', 'post_service_days'):
            ex = [f"{d.get('days')} يوم × أجر يوم {_per(d):.3f}", rate, src('proration_basis')]
        if ex:
            if d.get('deferred') and c != 'loan_installment':
                ex.append(f"اترحّل منه {d['deferred']:.3f} (الصافي مايكفيش) — " + src('net_floor_order'))
            d['explain'] = ex


def _day_units(mins, live, mins_key, w_key, hpd_now):
    """الدقايق ← «أيام أجر» (×الأجر اليومي = المبلغ)، كل دقيقة على ساعات شفت يومها.

    الحساب الحي بيجمع دقايق÷ساعات اليوم (`*_w`). الأرقام المعتمدة (اعتماد الساعات) هي نفسها الحية
    لما الاعتماد سليم، فبنستخدم نفس الوزن؛ ولو مختلفة (اعتماد قديم) بنرجع لشفت الموظف الحالي."""
    if not mins:
        return 0.0
    lm, lw = live.get(mins_key, 0) or 0, live.get(w_key, 0) or 0
    if lm and lw and abs(lm - mins) < 1e-6:
        return lw / 60.0
    return mins / 60.0 / (hpd_now or 8.0)


def compute_monthly_payroll(conn, month, year, day_sink=None, period=None, live=False):
    """الشهر المعتمد (المقفول) بيرجع **المحفوظ** وقت الحفظ (payroll_runs.frozen_json) — نفس اللي
    في القسيمة وملف البنك — مش حساب جديد من بيانات اتغيرت بعدها. `live=True` (أو day_sink/period)
    = حساب من البيانات الحالية."""
    if not live and day_sink is None and period is None:
        _fz = frozen_payroll(conn, month, year)
        if _fz is not None:
            return _fz
    return _compute_monthly_payroll_live(conn, month, year, day_sink=day_sink, period=period)


def frozen_payroll(conn, month, year):
    try:
        r = conn.execute("SELECT status, frozen_json FROM payroll_runs WHERE month = ? AND year = ?",
                         (int(month), int(year))).fetchone()
    except Exception:
        return None
    if not r or r['status'] != 'approved' or not r['frozen_json']:
        return None
    d = json.loads(r['frozen_json'])
    d['frozen'] = True
    return d


def _compute_monthly_payroll_live(conn, month, year, day_sink=None, period=None):
    """
    Returns {month, year, rows, totals, hours_approval:{approved, stale, total}}.
    Hours shown for an APPROVED employee come from the attested snapshot;
    stale/pending employees show live figures with the appropriate flag.
    Loan remaining EXCLUDES this month's payroll-source payments (idempotent).
    """
    month = int(month)
    year = int(year)

    p_start, p_end = period or resolve_period(conn, month, year)
    employees = fetch_payroll_employees(conn, period=(p_start, p_end))
    sal = get_salary_settings_v2(conn, with_policies=False)
    from utils.policies import load as _load_policies
    _P = _load_policies(conn, sal)
    # قيم الفلوس (القاسم، المعاملات، السقوف، التأمينات): الساري آخر يوم في الدورة — للموظف لو ليه استثناء.
    _basis = str(_P.get('daily_rate_basis', day=p_end) or '26').strip()
    try:
        _custom_div = float(_P.get('daily_rate_custom_divisor', day=p_end) or 26) or 26.0
    except (TypeError, ValueError):
        _custom_div = 26.0
    _WO2 = _WeeklyOff(conn, _P.get('default_weekly_off', day=p_end))
    from utils.policies import pifss_funds as _pf_load
    _pifss_funds_at = _pf_load(conn, p_end)
    if _basis not in ('30', '26', 'working', 'custom'):
        _basis = '30'
    _holidays_set = {str(r['date'])[:10] for r in conn.execute(
        'SELECT date FROM official_holidays WHERE DATE(date) BETWEEN ? AND ?',
        (p_start.isoformat(), p_end.isoformat()))}
    _all_days = [p_start + timedelta(days=i)
                 for i in range((p_end - p_start).days + 1)]

    def _scheduled_days(emp_row, win_s=None, win_e=None):
        n = 0
        for _d in _all_days:
            if win_s and _d < win_s:
                continue
            if win_e and _d > win_e:
                continue
            if (_d.isoweekday() % 7) in _WO2.on(emp_row, _d):      # أيام الراحة السارية في اليوم
                continue
            if _d.isoformat() in _holidays_set:
                continue
            n += 1
        return n

    def _daily_rate_of(emp_row, basic_v):
        if basic_v <= MONEY_EPS:
            return 0.0
        if _basis == '26':
            return basic_v / 26.0
        if _basis == 'custom':
            return basic_v / _custom_div
        if _basis == 'working':
            sched = _scheduled_days(emp_row)
            return (basic_v / sched) if sched else 0.0
        return basic_v / DAILY_RATE_DIVISOR

    try:
        _dec = int(float(sal.get('rounding_display_decimals', 2) or 2))
    except (TypeError, ValueError):
        _dec = 2
    _dec = min(max(_dec, 0), 3)

    def _rnd(v):
        return round(float(v or 0), _dec)
    start_iso, end_iso = p_start.isoformat(), p_end.isoformat()
    metrics = compute_month_metrics(conn, month, year, employees, day_sink=day_sink, period=period)
    approvals = get_hours_approvals(conn, month, year)

    # Date-scoped: a fixed item applies only to periods its [start_date,
    # end_date] window overlaps. NULL start_date = in effect since before
    # any recorded history (grandfathers pre-existing rows); NULL end_date
    # = still in effect. This is the same overlap rule used for employee
    # hire/end-of-service windows — a benefit has a service life too.
    fixed_rows = conn.execute('''
        SELECT s.employee_id, s.calc_method, s.amount, s.percent_value,
               s.start_date, s.end_date,
               it.code, it.name_ar, it.name_en, it.kind, it.sort_order
        FROM employee_salary_items s
        JOIN payroll_item_types it ON it.id = s.item_type_id
        WHERE s.is_active = 1 AND it.is_active = 1
          AND COALESCE(s.start_date, '0001-01-01') <= ?
          AND (s.end_date IS NULL OR s.end_date >= ?)
        ORDER BY it.sort_order
    ''', (end_iso, start_iso)).fetchall()
    fixed_map = {}
    for r in fixed_rows:
        fixed_map.setdefault(r['employee_id'], []).append(r)

    tx_rows = conn.execute('''
        SELECT t.id AS tx_id, t.employee_id, t.amount, t.reason, t.reference,
               it.code, it.name_ar, it.name_en, it.kind, it.sort_order
        FROM payroll_transactions t
        JOIN payroll_item_types it ON it.id = t.item_type_id
        WHERE t.month = ? AND t.year = ? AND t.status = 'active'
        ORDER BY it.sort_order, t.id
    ''', (month, year)).fetchall()
    tx_map = {}
    for r in tx_rows:
        tx_map.setdefault(r['employee_id'], []).append(r)

    loan_rows = conn.execute('''
        SELECT l.id AS loan_id, l.employee_id, l.principal, l.monthly_installment,
               COALESCE(l.kind, 'loan') AS kind, l.reason AS reason,
               COALESCE(p.paid, 0) AS paid
        FROM employee_loans l
        LEFT JOIN (
            SELECT loan_id, SUM(amount) AS paid
            FROM loan_payments
            WHERE NOT (source = 'payroll' AND month = ? AND year = ?)
            GROUP BY loan_id
        ) p ON p.loan_id = l.id
        WHERE l.status IN ('active', 'settled')
          AND (l.start_year < ? OR (l.start_year = ? AND l.start_month <= ?))
    ''', (month, year, year, year, month)).fetchall()
    loans_map = {}
    for r in loan_rows:
        remaining = (r['principal'] or 0) - (r['paid'] or 0)
        if remaining > MONEY_EPS:
            inst = min(r['monthly_installment'] or 0, remaining)
            if inst > MONEY_EPS:
                loans_map.setdefault(r['employee_id'], []).append(
                    {'loan_id': r['loan_id'], 'amount': round(inst, 3), 'kind': r['kind'],
                     'reason': r['reason'], 'remaining': round(remaining - inst, 3)})

    sick_tiers = _sick_tiers(conn)
    # عدّ أيام الشرائح (منفصل عن الخصم): «أيام الشغل» زي ما كان، أو «تقويمي» — سياسة على نوع الإجازة.
    _sick_count = str(_P.get('sick_tier_count_basis', day=p_end, leave_kind='sick') or 'working')
    prior_sick = _prior_sick_map(conn, employees, p_start,
                                 sal.get('sick_tier_year_basis', 'calendar'), count=_sick_count)
    _sick_cal = {}
    if _sick_count == 'calendar' and sick_tiers:
        # ترتيب كل يوم مرضي في الدورة بالتقويم؛ الخصم بعد كده على أيام الشغل بس، كل يوم بشريحته.
        for r in conn.execute('''SELECT lr.employee_id, lr.start_date, lr.end_date, lt.name AS type_name, lt.law_kind
                                 FROM leave_requests lr JOIN leave_types lt ON lt.id = lr.leave_type_id
                                 WHERE lr.status = 'approved' AND DATE(lr.start_date) <= ? AND DATE(lr.end_date) >= ?
                                 ORDER BY lr.start_date''', (p_end.isoformat(), p_start.isoformat())).fetchall():
            if _leave_kind(r['law_kind'], r['type_name']) != 'sick':
                continue
            d_, e_ = max(_parse_d(r['start_date']), p_start), min(_parse_d(r['end_date']), p_end)
            while d_ <= e_:
                _sick_cal.setdefault(r['employee_id'], []).append(d_)
                d_ += timedelta(days=1)

    hpd_of = {e['id']: float(e['hours_per_day'] or 8) for e in employees}
    from utils.pay_history import salary_history, period_salary, monthly_equivalent
    _sal_hist = salary_history(conn, [e['id'] for e in employees])
    _n_period = (p_end - p_start).days + 1

    def _basis_divisor(emp_row):
        if _basis == '26':
            return 26.0
        if _basis == 'custom':
            return _custom_div
        if _basis == 'working':
            return float(_scheduled_days(emp_row) or 26)
        return DAILY_RATE_DIVISOR

    def _item_missing_days(emp_row, it):
        """أيّامُ الخدمة في الدورة التي لا يسري فيها البند (بدأ أو انتهى في وسطها)."""
        a = max(p_start, _parse_d(emp_row['hire_date']) or p_start)
        _eos = _parse_d(emp_row['end_of_service_date']) if 'end_of_service_date' in emp_row.keys() else None
        b = min(p_end, _eos or p_end)
        i_a = _parse_d(it['start_date']) if it['start_date'] else None
        i_b = _parse_d(it['end_date']) if it['end_date'] else None
        n = 0
        dd = a
        while dd <= b:
            if (i_a and dd < i_a) or (i_b and dd > i_b):
                n += 1
            dd += timedelta(days=1)
        return n
    from utils.labor_law import (is_kuwaiti, pifss_shares, ot_year_to_date_hours,
                                 ot_days_year_to_date, cap_loan_installments)
    _pen_cap_days = float(sal.get('penalty_monthly_cap_days', 5) or 0)
    _pifss_on = str(sal.get('pifss_enabled', '0')) == '1'
    rows = []
    totals = {'basic': 0.0, 'allowances': 0.0, 'deductions': 0.0,
              'net': 0.0, 'required_hours': 0.0, 'actual_hours': 0.0,
              'employer_pifss': 0.0, 'basic_earned': 0.0, 'deductions_ex_proration': 0.0,
              'company_cost': 0.0}
    n_approved = n_stale = 0

    for emp in employees:
        emp_id = emp['id']
        sal_e = (_P.day_view(sal, emp_id, p_end, emp['branch_location'] if 'branch_location' in emp.keys() else None)
                 if _P.rows else sal)
        _pifss_on_e = str(sal_e.get('pifss_enabled', '0')) == '1'
        _pen_cap_days = float(sal_e.get('penalty_monthly_cap_days', 5) or 0)
        # الأساسيُّ بتاريخ سريانه (زيادةٌ يوم 15 تُحسب من 15)، واليوميُّ × القاسم.
        _sal_period, salary_parts = period_salary(_sal_hist.get(emp_id), emp['salary'],
                                                  p_start, p_end)
        basic = monthly_equivalent(emp, _sal_period, _basis_divisor(emp))
        live = metrics.get(emp_id, {f: 0 for f in METRIC_FIELDS})
        appr = approvals.get(emp_id)
        state = approval_state(appr, live, start_iso, end_iso)
        if state == 'approved':
            n_approved += 1
            required_hours = round(float(appr['required_hours'] or 0), 2)
            actual_hours = round(float(appr['computed_hours'] or 0), 2)
        else:
            if state == 'stale':
                n_stale += 1
            required_hours = live['required_hours']
            actual_hours = live['actual_hours']

        allowances, deductions = [], []
        law_warnings = []
        ot_detail = None    # الإضافيُّ مفصّلًا بنوعه — لكشف الرواتب المطبوع
        penalties = []      # [(البند, الجزء الذي هو جزاءٌ لا أجرُ وقتٍ لم يُعمل)]
        # اللي اتحسب وماتخصمش (سقف/صافي مايكفيش) — مايتمسحش في صمت: بيتحفظ مع السطر، وعند اعتماد
        # الكشف بيتسجل رصيد للمراجعة (utils/deduction_balances).
        unexecuted = []
        for it in fixed_map.get(emp_id, []):
            if it['calc_method'] == 'percent_of_basic':
                amount = round(basic * float(it['percent_value'] or 0) / 100.0, 3)
            else:
                amount = round(float(it['amount'] or 0), 3)
            if amount <= MONEY_EPS:
                continue
            entry = {'code': it['code'], 'name_ar': it['name_ar'],
                     'name_en': it['name_en'], 'amount': amount, 'source': 'fixed'}
            if it['kind'] == 'earning':
                # بدلٌ بدأ أو انتهى في وسط الدورة: بقدر أيّامه (بالتقويم)
                _miss = _item_missing_days(emp, it)
                if _miss > 0:
                    entry['full_amount'] = amount
                    entry['item_missing_days'] = _miss
                    entry['amount'] = round(amount - amount * _miss / _n_period, 3)
            (allowances if it['kind'] == 'earning' else deductions).append(entry)

        for t in tx_map.get(emp_id, []):
            entry = {'code': t['code'], 'name_ar': t['name_ar'],
                     'name_en': t['name_en'],
                     'amount': round(float(t['amount'] or 0), 3), 'source': 'tx',
                     'tx_id': t['tx_id'], 'reference': t['reference']}
            (allowances if t['kind'] == 'earning' else deductions).append(entry)
            # الجزاء الإداري جزاء تأديبي: داخل سقف أجر 5 أيام في الشهر (م 38)، والزيادة بتترحّل رصيد.
            if t['code'] == 'admin_penalty' and str(sal_e.get('admin_penalty_in_cap', '1')) == '1':
                penalties.append((entry, entry['amount']))

        # --- Attendance-based deductions (from the attested figures) ---
        if state == 'approved':
            ak = appr.keys()
            att = {'absent_days': appr['absent_days'] or 0,
                   'unpaid_days': appr['unpaid_days'] or 0,
                   'sick_days': appr['sick_days'] or 0,
                   'partial_days': appr['partial_days'] or 0,
                   'late_mins': (appr['late_mins'] if 'late_mins' in ak else 0) or 0,
                   'early_mins': (appr['early_mins'] if 'early_mins' in ak else 0) or 0,
                   'presence_missing': (appr['presence_missing'] if 'presence_missing' in ak else 0) or 0}
        else:
            att = {'absent_days': live.get('absent_days', 0),
                   'unpaid_days': live.get('unpaid_days', 0),
                   'sick_days': live.get('sick_days', 0),
                   'partial_days': live.get('partial_days', 0),
                   'late_mins': live.get('late_mins', 0),
                   'early_mins': live.get('early_mins', 0),
                   'presence_missing': live.get('presence_missing', 0)}
        daily_rate = _daily_rate_of(emp, basic)
        # يومُ الغياب بالأجر كلّه (الأساسيّ والبدلاتُ الثابتة) أو بالأساسيّ وحده —
        # `absence_deduction_base`. الأجرُ في القانون يشمل البدلات.
        _fixed_monthly = sum(a.get('full_amount', a['amount']) for a in allowances
                             if a.get('source') == 'fixed')
        def _fx(calc, base, full=False):
            """البدلات الثابتة الداخلة في حساب (سياسة البند، وإلا سياسة الحساب: wage = كلها)."""
            return sum((a.get('full_amount', a['amount']) if full else a['amount']) for a in allowances
                       if a.get('source') == 'fixed' and _P.item_included(calc, a['code'], base, emp_id, p_end))
        _day_wage = daily_rate
        if basic > MONEY_EPS:
            _day_wage = daily_rate * (basic + _fx('absence', str(sal_e.get('absence_deduction_base', 'wage') or 'wage'),
                                                  True)) / basic
        # سياسات الأجر (utils/policies): راتب اليوم نفسه أو متوسط الدورة، وأساس التأخير والإضافي.
        _day_mode = str(sal_e.get('salary_day_basis', 'period_average')) == 'day'
        _wk = '_ws' if _day_mode else '_w'
        _late_f = ((basic + _fx('late', str(sal_e.get('late_wage_base', 'wage')), True)) / basic
                   if basic > MONEY_EPS else 1.0)
        _ot_f = ((basic + _fx('overtime', str(sal_e.get('overtime_wage_base', 'wage')), True)) / basic
                 if basic > MONEY_EPS else 1.0)
        # الجزاءات بالأيام (البصمة الناقصة، التواجد) وشرائح المرضية: بأجر اليوم الشامل زي الغياب (سياسة).
        _pen_f = ((basic + _fx('absence', str(sal_e.get('penalty_wage_base', 'wage')), True)) / basic
                  if basic > MONEY_EPS else 1.0)

        def _days_of(n, f_key):
            """أيام (غياب/بدون راتب) — براتب كل يوم لو السياسة كده والأرقام هي الحية."""
            if _day_mode and abs(live.get(f_key[:-2] + '_days', -1) - n) < 1e-9:
                return live.get(f_key, n)
            return n
        if daily_rate > MONEY_EPS:
            if att['absent_days'] > 0:
                deductions.append({'code': 'absence_deduction',
                                   'name_ar': f"خصم غياب ({att['absent_days']} يوم)",
                                   'name_en': f"Absence Deduction ({att['absent_days']} d)",
                                   'amount': round(_days_of(att['absent_days'], 'absent_f') * _day_wage, 3),
                                   'source': 'computed', 'days': att['absent_days']})
            if att['unpaid_days'] > 0:
                deductions.append({'code': 'unpaid_leave_deduction',
                                   'name_ar': f"خصم إجازة بدون راتب ({att['unpaid_days']} يوم)",
                                   'name_en': f"Unpaid Leave ({att['unpaid_days']} d)",
                                   'amount': round(_days_of(att['unpaid_days'], 'unpaid_f') * _day_wage, 3),
                                   'source': 'computed', 'days': att['unpaid_days']})
            hpd_now = float(emp['hours_per_day'] or 8)
            if att['late_mins'] > 0:
                _amt = daily_rate * _late_f * _day_units(att['late_mins'], live, 'late_mins', 'late' + _wk, hpd_now)
                _e = {'code': 'lateness_deduction',
                      'name_ar': f"خصم تأخير ({att['late_mins']} د)",
                      'name_en': f"Lateness ({att['late_mins']} min)",
                      'amount': round(_amt, 3), 'source': 'computed'}
                deductions.append(_e)
                _act = min(att['late_mins'], live.get('late_actual_mins', att['late_mins']))
                penalties.append((_e, max(0.0, _amt - _amt * _act / att['late_mins'])))
            if att['early_mins'] > 0:
                _amt = daily_rate * _late_f * _day_units(att['early_mins'], live, 'early_mins', 'early' + _wk, hpd_now)
                _e = {'code': 'early_leave_deduction',
                      'name_ar': f"خصم انصراف مبكر ({att['early_mins']} د)",
                      'name_en': f"Early Leave ({att['early_mins']} min)",
                      'amount': round(_amt, 3), 'source': 'computed'}
                deductions.append(_e)
                _act = min(att['early_mins'], live.get('early_actual_mins', att['early_mins']))
                penalties.append((_e, max(0.0, _amt - _amt * _act / att['early_mins'])))
            if att['partial_days'] > 0:
                mp = sal_e.get('missing_punch_policy', 'invalid')
                n = int(att['partial_days'])
                if mp == 'penalty_tiered':
                    p1 = float(sal_e.get('missing_punch_penalty_1', 0) or 0)
                    p2 = float(sal_e.get('missing_punch_penalty_2', 0.25) or 0)
                    p3 = float(sal_e.get('missing_punch_penalty_3', 1.0) or 0)
                    charged_days = (p1 if n >= 1 else 0) + (p2 if n >= 2 else 0) \
                                   + (p3 * max(0, n - 2))
                else:  # 'invalid' or 'zero_hours': the day is not a valid workday
                    charged_days = float(n)
                mp_amount = round(charged_days * daily_rate * _pen_f, 3)
                if mp_amount > MONEY_EPS:
                    _e = {'code': 'missing_punch_penalty',
                          'name_ar': f"عقوبة بصمة ناقصة ({n} يوم)",
                          'name_en': f"Missing Punch Penalty ({n} d)",
                          'amount': mp_amount, 'source': 'computed', 'days': n}
                    deductions.append(_e)
                    penalties.append((_e, mp_amount))
            pmp = sal_e.get('presence_missing_policy', 'warning')
            if att['presence_missing'] > 0 and pmp != 'warning':
                n = int(att['presence_missing'])
                if pmp == 'penalty_tiered':
                    q1 = float(sal_e.get('presence_penalty_1', 0) or 0)
                    q2 = float(sal_e.get('presence_penalty_2', 0.25) or 0)
                    q3 = float(sal_e.get('presence_penalty_3', 0.5) or 0)
                    charged_days = (q1 if n >= 1 else 0) + (q2 if n >= 2 else 0) \
                                   + (q3 * max(0, n - 2))
                else:  # deduct_fraction
                    frac = float(sal_e.get('presence_penalty_day_fraction', 0.25) or 0)
                    charged_days = frac * n
                cap = float(sal_e.get('presence_penalty_monthly_cap_days', 5) or 0)
                if cap > 0:
                    charged_days = min(charged_days, cap)
                pp_amount = round(charged_days * daily_rate * _pen_f, 3)
                if pp_amount > MONEY_EPS:
                    _e = {'code': 'presence_penalty',
                          'name_ar': f"جزاء بصمة تواجد ({n} يوم)",
                          'name_en': f"Presence Penalty ({n} d)",
                          'amount': pp_amount, 'source': 'computed', 'days': n}
                    deductions.append(_e)
                    penalties.append((_e, pp_amount))
            # سقفُ الجزاءات: ما فوق الوقت الفعليّ جزاءٌ، ومجموعُه في الشهر لا
            # يتجاوز أجرَ `penalty_monthly_cap_days` يومًا. يُخفَّض الأشدُّ
            # أوّلًا (التواجد، ثم البصمة الناقصة، ثم الانصراف، ثم التأخير)
            # ولا يُمسّ أجرُ الوقت الذي لم يُعمل.
            _pen_total = sum(p for _, p in penalties)
            _pen_cap = _pen_cap_days * daily_rate * _pen_f
            if _pen_cap_days > 0 and _pen_total > _pen_cap + MONEY_EPS:
                _excess = _pen_total - _pen_cap
                _order = {'admin_penalty': -1, 'presence_penalty': 0, 'missing_punch_penalty': 1,
                          'early_leave_deduction': 2, 'lateness_deduction': 3}
                for _e, _p in sorted(penalties, key=lambda t: _order.get(t[0]['code'], 9)):
                    _cut = min(_excess, _p)
                    if _cut <= 0:
                        continue
                    unexecuted.append(_unexec(_e, _cut, 'penalty_cap'))
                    _e['amount'] = round(_e['amount'] - _cut, 3)
                    _e['capped_by_law'] = round(_cut, 3)
                    _e['name_ar'] += ' — بعد سقف الجزاءات'
                    _e['name_en'] += ' — after penalty cap'
                    _excess -= _cut
                deductions[:] = [d for d in deductions if d['amount'] > MONEY_EPS]
                law_warnings.append({'code': 'penalty_capped',
                                     'n': _pen_cap_days,
                                     'amount': round(_pen_total - _pen_cap, 3)})
            # الجزء التأديبي من كل بند (فوق أجر الوقت اللي ماتشتغلش) — ده اللي بيروح صندوق الجزاءات (م 40).
            for _e, _p in penalties:
                _e['penalty_part'] = round(max(0.0, min(_e['amount'], _p - float(_e.get('capped_by_law') or 0))), 3)
            ot_src = appr if state == 'approved' else live
            akx = ot_src.keys() if hasattr(ot_src, 'keys') else ot_src
            def _g(k):
                try:
                    return int((ot_src[k] if k in akx else 0) or 0)
                except Exception:
                    return 0
            wk_h = _g('ot_weekday_mins') / 60.0
            we_h = _g('ot_weekend_mins') / 60.0
            ho_h = _g('ot_holiday_mins') / 60.0
            ot_total = wk_h + we_h + ho_h
            # حدودُ الإضافيّ (سقفُ الشهر والمادة 66) قيدٌ على التشغيل لا على
            # الأجر: الساعةُ التي اشتُغلت تُدفع كلُّها، والتجاوزُ تنبيه.
            cap = float(sal_e.get('overtime_cap_monthly_hours', 0) or 0)
            if cap > 0 and ot_total > cap + 1e-9:
                law_warnings.append({'code': 'ot_month_cap', 'n': cap,
                                     'hours': round(ot_total, 2)})
            if live.get('ot_days_over_2h', 0):
                law_warnings.append({'code': 'ot_day_2h', 'n': live['ot_days_over_2h']})
            if live.get('ot_pending_review'):
                law_warnings.append({'code': 'ot_pending_review', 'n': len(live['ot_pending_review']),
                                     'mins': sum(n for _, n in live['ot_pending_review'])})
            if live.get('ot_weeks_over_3d', 0):
                law_warnings.append({'code': 'ot_week_3d', 'n': live['ot_weeks_over_3d']})
            if wk_h > MONEY_EPS:
                _ytd = ot_year_to_date_hours(conn, emp_id, month, year) + wk_h
                if _ytd > OT_YEAR_MAX_HOURS:
                    law_warnings.append({'code': 'ot_year_180', 'hours': round(_ytd, 2)})
            if live.get('ot_days', 0):
                _ytd_d = ot_days_year_to_date(conn, emp_id, month, year) + live['ot_days']
                if _ytd_d > OT_YEAR_MAX_DAYS:
                    law_warnings.append({'code': 'ot_year_90d', 'n': _ytd_d})
            if live.get('ramadan_over_6h', 0):
                law_warnings.append({'code': 'ramadan_6h', 'n': live['ramadan_over_6h']})
            if ot_total > MONEY_EPS and daily_rate > MONEY_EPS:
                _hn = hpd_of.get(emp_id, 8.0)
                m_wk = float(sal_e.get('weekday_ot_multiplier', 1.25) or 0)
                m_we = float(sal_e.get('weekend_ot_multiplier', 1.5) or 0)
                m_ho = float(sal_e.get('holiday_ot_multiplier', 2.0) or 0)
                # كل ساعة إضافي بأجر ساعة يومها (شفت اليوم)، مش شفت آخر الشهر.
                _r = daily_rate * _ot_f
                # الإضافي دايمًا بالأجر الساري في يومه (زيادة في نص الشهر: الأيام بعدها بالراتب الجديد) —
                # مش بمتوسط الشهر، أيًّا كانت سياسة «الراتب المستخدم» للخصومات.
                _wd = '_ws'
                _wk_amt = round(_r * m_wk * _day_units(_g('ot_weekday_mins'), live, 'ot_weekday_mins', 'ot_weekday' + _wd, _hn), 3)
                _we_amt = round(_r * m_we * _day_units(_g('ot_weekend_mins'), live, 'ot_weekend_mins', 'ot_weekend' + _wd, _hn), 3)
                _ho_amt = _r * m_ho * _day_units(_g('ot_holiday_mins'), live, 'ot_holiday_mins', 'ot_holiday' + _wd, _hn)
                ot_amount = round(_wk_amt + _we_amt + _ho_amt, 3)
                ot_detail = {'weekday_hours': round(wk_h, 4), 'weekend_hours': round(we_h, 4),
                             'holiday_hours': round(ho_h, 4),
                             'weekday_amount': _wk_amt, 'weekend_amount': _we_amt,
                             # الباقي للعطلة: المجموعُ يساوي البندَ بالضبط رغم التقريب
                             'holiday_amount': round(ot_amount - _wk_amt - _we_amt, 3)}
                if ot_amount > MONEY_EPS:
                    allowances.append({'code': 'overtime',
                                       'name_ar': f"العمل الإضافي ({round(ot_total, 2)} س)",
                                       'name_en': f"Overtime ({round(ot_total, 2)} h)",
                                       'amount': ot_amount, 'source': 'computed'})
            # حالة مرض مزمن (سياسة على الموظف بقرار مكتوب): الأيام بتتعد ومابيتخصمش عنها.
            _chronic = str(_P.get('sick_chronic_case', emp_id, p_end) or 'none') == 'no_deduction'
            if att['sick_days'] > 0 and sick_tiers and not _chronic:
                prior = prior_sick.get(emp_id, 0)
                unpaid_fraction = 0.0
                _cal_days = _sick_cal.get(emp_id)
                if _cal_days:
                    _paid_n = 0
                    for i, d_ in enumerate(_cal_days, 1):
                        if _paid_n >= int(att['sick_days']):
                            break
                        if (d_.isoweekday() % 7) in _WO2.on(emp, d_) or d_.isoformat() in _holidays_set:
                            continue                       # بيتعد في الشريحة ومابيتخصمش
                        _paid_n += 1
                        unpaid_fraction += (1.0 - _tier_pct(sick_tiers, prior + i))
                else:
                    for i in range(1, int(att['sick_days']) + 1):
                        unpaid_fraction += (1.0 - _tier_pct(sick_tiers, prior + i))
                sick_ded = round(unpaid_fraction * daily_rate * _pen_f, 3)
                if sick_ded > MONEY_EPS:
                    deductions.append({'code': 'sick_tier_deduction',
                                       'name_ar': f"خصم شرائح الإجازة المرضية ({att['sick_days']} يوم)",
                                       'name_en': f"Sick Leave Tiers ({att['sick_days']} d)",
                                       'amount': sick_ded, 'source': 'computed'})

        _rest_src = appr if state == 'approved' else live
        _rk = _rest_src.keys() if hasattr(_rest_src, 'keys') else _rest_src
        _rest_n = int((_rest_src['unentitled_rest_days']
                       if 'unentitled_rest_days' in _rk else 0) or 0)
        if _basis != '30':
            _rest_n = 0   # rest days carry no price outside the calendar basis
        if _rest_n > 0 and daily_rate > MONEY_EPS:
            deductions.append({'code': 'rest_days_unentitled',
                               'name_ar': f'خصم أيام راحة غير مستحقة ({_rest_n} يوم)',
                               'name_en': f'Unearned rest days ({_rest_n} d)',
                               'amount': round(_rest_n * _day_wage, 3),
                               'source': 'computed', 'days': _rest_n})

        if daily_rate > MONEY_EPS:
            _h = _parse_d(emp['hire_date']) if 'hire_date' in emp.keys() else None
            _e = (_parse_d(emp['end_of_service_date'])
                  if 'end_of_service_date' in emp.keys() else None)
            # سياسة تناسب التعيين/الخروج (منفصلة عن قاسم الأجر اليومي): الافتراضي «بقاسم الأجر اليومي»
            # زي ما كان. «تقويمي» = أيام الدورة اللي بره الخدمة ÷ أيام الدورة. «أيام الجدول» = أيام الشغل
            # بره الخدمة ÷ أيام شغل الدورة. اللي مستحق الشهر كله ياخده كامل في كل الحالات.
            _pro = str(_P.get('proration_basis', emp['id'], p_end) or 'daily_rate')
            _pro_rate = daily_rate
            _cal = _basis == '30' if _pro == 'daily_rate' else _pro == 'calendar'
            if _cal:
                pre_days = (_h - p_start).days if _h and _h > p_start else 0
                post_days = (p_end - _e).days if _e and _e < p_end else 0
            else:
                pre_days = (_scheduled_days(emp, win_e=_h - timedelta(days=1))
                            if _h and _h > p_start else 0)
                post_days = (_scheduled_days(emp, win_s=_e + timedelta(days=1))
                             if _e and _e < p_end else 0)
            if _pro == 'calendar':
                _pro_rate = basic / len(_all_days)
            elif _pro == 'schedule':
                _sch = _scheduled_days(emp)
                _pro_rate = (basic / _sch) if _sch else daily_rate
            if pre_days > 0:
                deductions.append({'code': 'pre_hire_days',
                                   'name_ar': f'خصم ما قبل التعيين ({pre_days} يوم)',
                                   'name_en': f'Pre-hire days ({pre_days} d)',
                                   'amount': round(min(basic, pre_days * _pro_rate), 3),
                                   'source': 'computed', 'days': pre_days})
            if post_days > 0:
                deductions.append({'code': 'post_service_days',
                                   'name_ar': f'خصم ما بعد انتهاء الخدمة ({post_days} يوم)',
                                   'name_en': f'Post-service days ({post_days} d)',
                                   'amount': round(min(basic, post_days * _pro_rate), 3),
                                   'source': 'computed', 'days': post_days})
            # البدلاتُ الثابتة تُستحقّ عن أيّام الخدمة كالأساسيّ: من عُيّن في
            # منتصف الدورة أو انتهت خدمتُه فيها يأخذ منها بقدر أيّامه، بالقاسم
            # نفسِه (26 أو 30 أو أيّام الجدول). `full_amount` يبقى للعرض.
            _out_days = pre_days + post_days
            if _out_days > 0:
                _div = basic / _pro_rate
                for _it in allowances:
                    if _it.get('source') != 'fixed':
                        continue
                    _full = _it.get('full_amount', _it['amount'])
                    _cut = round(min(_it['amount'], _full / _div * _out_days), 3)
                    _it['full_amount'] = _full
                    _it['prorated_days'] = _out_days
                    _it['amount'] = round(_it['amount'] - _cut, 3)

        # لا أجرَ بلا يومٍ مستحقّ: من لم يعمل ولم يأخذ إجازةً مدفوعة ولا مرضيّة ولا
        # عذرًا طوال الدورة لا يُصرف له شيء — وإلّا بقي له بقاسم 26 وأسبوعٍ من
        # خمسة أيّام 4/26 من راتبه. ومجموعُ خصومات الأيّام لا يتجاوز ما استُحقّ.
        _day_codes = ('rest_days_unentitled', 'unpaid_leave_deduction', 'absence_deduction')
        if daily_rate > MONEY_EPS and (att['absent_days'] + att['unpaid_days']) > 0:
            # يومُ البصمة الناقصة حضورٌ (عليه جزاؤه لا غيابٌ)، فيُحسب مستحقًّا
            _credited = (live.get('actual_days', 0) + live.get('excuse_days', 0)
                         + live.get('sick_days', 0) + live.get('paid_leave_days', 0)
                         + live.get('partial_days', 0))
            _earned = (basic - sum(d_['amount'] for d_ in deductions
                                   if d_['code'] in ('pre_hire_days', 'post_service_days'))
                       + sum(a['amount'] for a in allowances if a.get('source') == 'fixed'))
            _earned = max(0.0, _earned)
            _dayded = [d_ for d_ in deductions if d_['code'] in _day_codes]
            _day_total = sum(d_['amount'] for d_ in _dayded)
            if _credited == 0:
                deductions[:] = [d_ for d_ in deductions if d_['code'] not in _day_codes]
                _n = att['absent_days'] + att['unpaid_days']
                deductions.append({'code': 'absence_deduction',
                                   'name_ar': f'لا أيّام مستحقّة في الدورة ({_n} يوم غياب/بدون راتب)',
                                   'name_en': f'No paid day in the period ({_n} d absent/unpaid)',
                                   'amount': round(_earned, 3), 'source': 'computed',
                                   'days': att['absent_days']})
                law_warnings.append({'code': 'nothing_earned', 'amount': round(_earned, 3)})
            elif _day_total > _earned + MONEY_EPS:
                _over = _day_total - _earned
                for d_ in sorted(_dayded, key=lambda x: _day_codes.index(x['code'])):
                    _cut = min(_over, d_['amount'])
                    d_['amount'] = round(d_['amount'] - _cut, 3)
                    _over -= _cut
                deductions[:] = [d_ for d_ in deductions
                                 if d_['code'] not in _day_codes or d_['amount'] > MONEY_EPS]

        employer_pifss = 0.0
        _nat = emp['nationality'] if 'nationality' in emp.keys() else None
        _subj_pol = str(sal_e.get('pifss_subject', 'kuwaiti'))
        from utils.labor_law import insurance_country as _ins_ctry
        _ctry = _ins_ctry(_nat)                     # KW، أو كود دولة خليجية، أو None
        _subject = (_subj_pol == 'all' or _ctry == 'KW'
                    or (_subj_pol == 'kuwaiti_gcc' and _ctry is not None))
        # شهر من غير أي أجر مستحق (الأساسي والبدلات اتخصموا كلهم): سياسة «بتتحسب/مابتتحسبش».
        _earned_any = (basic + sum(a['amount'] for a in allowances)
                       - sum(d_['amount'] for d_ in deductions if d_['code'] in (
                           'absence_deduction', 'unpaid_leave_deduction', 'pre_hire_days', 'post_service_days',
                           'rest_days_unentitled'))) > MONEY_EPS
        if not _earned_any and str(sal_e.get('pifss_zero_earned', 'charge')) == 'skip':
            _subject = False
            law_warnings.append({'code': 'pifss_skipped_zero', 'amount': 0})
        if _pifss_on_e and _subject:
            # الأجرُ الخاضع: الأساسي + البدلات الداخلة (سياسة الحساب أو البند)، مسقوفًا.
            _wage = basic + _fx('pifss', str(sal_e.get('pifss_wage_base', 'wage')))
            # صناديق دولة الموظف (مواطن خليجي: بنسب دولته — «مد الحماية»). «كل الموظفين» لغير الخليجي = صناديق الكويت.
            _fc = _ctry or 'KW'
            _funds = [f for f in _pifss_funds_at if (f.get('country') or 'KW') == _fc]
            if _fc != 'KW' and not _funds:
                law_warnings.append({'code': 'pifss_no_rates', 'country': _fc})
            elif _funds:
                # صناديق سارية: كل صندوق سطر لوحده بنسبه وسقفه (utils/policies.pifss_funds).
                for _fd in _funds:
                    _b = min(_wage, float(_fd['salary_cap'])) if _fd['salary_cap'] else _wage
                    _es = round(_b * float(_fd['employee_pct']) / 100.0, 3)
                    employer_pifss += round(_b * float(_fd['employer_pct']) / 100.0, 3)
                    if _es > MONEY_EPS:
                        deductions.append({'code': 'social_insurance_emp',
                                           'name_ar': f"التأمينات — {_fd['name']} ({_fd['employee_pct']:g}%)",
                                           'name_en': f"Social insurance — {_fd['name']} ({_fd['employee_pct']:g}%)",
                                           'amount': _es, 'source': 'computed', 'base': round(_b, 3),
                                           'fund_id': _fd['id']})
            else:
                _base, _emp_sh, employer_pifss = pifss_shares(_wage, sal_e)
                if _emp_sh > MONEY_EPS:
                    deductions.append({'code': 'social_insurance_emp',
                                       'name_ar': f'التأمينات الاجتماعية — حصة الموظف ({sal_e.get("pifss_employee_pct")}%)',
                                       'name_en': f'Social insurance — employee ({sal_e.get("pifss_employee_pct")}%)',
                                       'amount': _emp_sh, 'source': 'computed',
                                       'base': _base})

        # أقساطُ السلف لا تتجاوز 10% من الأجر (المادة 60)؛ الباقي يُرحَّل.
        # السلف واسترداد الصرف الزائد (دين على الموظف) — الاتنين أقساط من رصيد، وتحت حد المادة 59.
        _loans = [{'code': 'overpayment_installment' if ln.get('kind') == 'overpayment' else 'loan_installment',
                   'name_ar': ('قسط استرداد صرف زائد' + (f" — {ln['reason']}" if ln.get('reason') else ''))
                              if ln.get('kind') == 'overpayment' else 'قسط سلفة',
                   'name_en': 'Overpayment Recovery Installment' if ln.get('kind') == 'overpayment' else 'Loan Installment',
                   'amount': ln['amount'], 'source': 'loan', 'loan_id': ln['loan_id'],
                   'balance_after': ln.get('remaining')} for ln in loans_map.get(emp_id, [])]
        # بنود «استرداد صرف زائد» المتسجلة يدوي للشهر: داخل نفس الحد (سياسة)، والباقي بيترحّل رصيد.
        _debt_tx = ([d_ for d_ in deductions if d_.get('source') == 'tx' and d_['code'] == 'overpayment_recovery']
                    if str(sal_e.get('debt_cap_includes_overpayment', '1')) == '1' else [])
        for d_ in _debt_tx:
            deductions.remove(d_)
        _loan_wage = basic + _fx('loan_cap', str(sal_e.get('loan_cap_wage_base', 'wage')))
        _capped = _loans + _debt_tx
        _deferred = cap_loan_installments(_capped, _loan_wage, sal_e)
        for _ln in _capped:
            if _ln.get('deferred', 0) > MONEY_EPS:
                unexecuted.append(_unexec(_ln, _ln['deferred'], 'loan_cap' if _ln.get('source') == 'loan' else 'debt_cap',
                                          original=_ln['amount'] + _ln['deferred']))
        if _deferred > MONEY_EPS:
            law_warnings.append({'code': 'loan_capped', 'amount': _deferred,
                                 'n': sal_e.get('loan_deduction_cap_pct', 10)})
        deductions.extend(i for i in _capped if i['amount'] > MONEY_EPS)

        # الصافي لا ينزل تحت الصفر: يُرحَّل ما زاد — السلفُ أوّلًا، ثم الحركاتُ
        # اليدويّة، ثم الجزاءات، ثم الباقي — ويظهر تنبيهًا بمقداره.
        _net_raw = basic + sum(a['amount'] for a in allowances) - sum(d_['amount'] for d_ in deductions)
        if _net_raw < -MONEY_EPS:
            _short = -_net_raw
            # الترتيب من سياسة «أولوية الترحيل» (الافتراضي: السلف ← اليدوي ← الجزاءات ← الباقي).
            _ord = {'loans_tx_penalties': ('loan', 'tx', 'pen'), 'penalties_tx_loans': ('pen', 'tx', 'loan'),
                    'tx_loans_penalties': ('tx', 'loan', 'pen')}.get(str(sal_e.get('net_floor_order', 'loans_tx_penalties')),
                                                                     ('loan', 'tx', 'pen'))
            def _rank(d_):
                g = ('loan' if d_.get('source') == 'loan' else 'tx' if d_.get('source') == 'tx'
                     else 'pen' if d_['code'] in ('missing_punch_penalty', 'presence_penalty') else None)
                return _ord.index(g) if g in _ord else 3
            # خصومات الوقت (غياب، بدون راتب، تأخير/انصراف، أيام خارج الخدمة، راحة غير مستحقة، شرائح المرضية)
            # معناها إن الأجر ده مااستُحقش أصلًا — عمرها ما تترحّل ولا تبقى دين. اللي بيترحّل بس البنود اللي
            # بتتحصّل: السلف، واليدوي، والجزاءات، وحصة الموظف في التأمينات (بتبقى رصيد عليه).
            _time = ('absence_deduction', 'unpaid_leave_deduction', 'lateness_deduction', 'early_leave_deduction',
                     'pre_hire_days', 'post_service_days', 'rest_days_unentitled', 'sick_tier_deduction')
            for d_ in sorted((x for x in deductions if x['code'] not in _time), key=_rank):
                if _short <= MONEY_EPS:
                    break
                _cut = min(_short, d_['amount'])
                if _cut > MONEY_EPS:
                    unexecuted.append(_unexec(d_, _cut, 'net_floor'))
                d_['deferred'] = round(d_.get('deferred', 0) + _cut, 3)
                d_['amount'] = round(d_['amount'] - _cut, 3)
                _short -= _cut
            deductions[:] = [d_ for d_ in deductions if d_['amount'] > MONEY_EPS]
            law_warnings.append({'code': 'net_floor', 'amount': round(-_net_raw, 3)})

        _explain_items(allowances, deductions, _P, emp, p_end, basic, daily_rate,
                       locals().get('_day_wage', daily_rate), att if 'att' in locals() else {},
                       ot_detail, locals().get('_late_f', 1.0), locals().get('_ot_f', 1.0), _basis, _custom_div, sal_e,
                       pen_f=locals().get('_pen_f', 1.0))
        for _it in allowances:
            _it['amount'] = _rnd(_it['amount'])
        if ot_detail:
            # التفصيلُ بدقّة العرض نفسِها، والباقي للعطلة: مجموعُه = بندُ الإضافيّ.
            _ot_item = sum(a['amount'] for a in allowances if a['code'] == 'overtime')
            ot_detail['weekday_amount'] = _rnd(ot_detail['weekday_amount'])
            ot_detail['weekend_amount'] = _rnd(ot_detail['weekend_amount'])
            ot_detail['holiday_amount'] = _rnd(_ot_item - ot_detail['weekday_amount']
                                               - ot_detail['weekend_amount'])
        for _it in deductions:
            _it['amount'] = _rnd(_it['amount'])
        basic = _rnd(basic)
        total_allow = _rnd(sum(a['amount'] for a in allowances))
        total_ded = _rnd(sum(d['amount'] for d in deductions))
        net = _rnd(basic + total_allow - total_ded)
        # للعرض المحاسبي (الصافي هو هو): الأساسي المستحق عن أيام الخدمة، وخصومات من غير بنود التناسب،
        # وتكلفة الشركة = الإجمالي المستحق + حصة الشركة في التأمينات.
        _prorate = _rnd(sum(d_['amount'] for d_ in deductions if d_['code'] in ('pre_hire_days', 'post_service_days')))
        basic_earned = _rnd(basic - _prorate)

        rows.append({'employee_id': emp_id,
                     'employee_number': emp['employee_number'],
                     'name': emp['name'], 'arabic_name': emp['arabic_name'],
                     'required_hours': required_hours,
                     'actual_hours': actual_hours,
                     'hours_diff': round(actual_hours - required_hours, 2),
                     'hours_state': state,
                     'hours_approved': state == 'approved',
                     'basic': basic,
                     'allowances': allowances, 'deductions': deductions,
                     'total_allowances': total_allow,
                     'total_deductions': total_ded, 'net': net,
                     'employer_pifss': _rnd(employer_pifss),
                     'basic_earned': basic_earned, 'proration': _prorate,
                     'deductions_ex_proration': _rnd(total_ded - _prorate),
                     'company_cost': _rnd(basic_earned + total_allow + employer_pifss),
                     'daily_rate': round(daily_rate, 6),
                     'salary_parts': salary_parts,
                     'pay_type': (emp['pay_type'] if 'pay_type' in emp.keys() else None) or 'monthly',
                     'ot_detail': ot_detail,
                     'unexecuted': unexecuted,
                     'law_warnings': law_warnings})
        totals['employer_pifss'] += employer_pifss

        totals['basic'] += basic
        totals['basic_earned'] += basic_earned
        totals['deductions_ex_proration'] += total_ded - _prorate
        totals['company_cost'] += basic_earned + total_allow + employer_pifss
        totals['allowances'] += total_allow
        totals['deductions'] += total_ded
        totals['net'] += net
        totals['required_hours'] += required_hours
        totals['actual_hours'] += actual_hours

    for k in totals:
        if k in ('basic', 'allowances', 'deductions', 'net', 'employer_pifss', 'basic_earned',
                 'deductions_ex_proration', 'company_cost'):
            totals[k] = _rnd(totals[k])
        else:
            totals[k] = round(totals[k], 2)

    return {'month': month, 'year': year, 'rows': rows, 'totals': totals,
            'period': {'start': start_iso, 'end': end_iso},
            'hours_approval': {'approved': n_approved, 'stale': n_stale,
                               'total': len(rows)}}


class RunLockedError(Exception):
    """Raised when modifying a finally-approved (locked) payroll run."""
    def __init__(self, run):
        self.run = dict(run)
        super().__init__('payroll run is locked')


class OvertimeCapError(Exception):
    """الإضافي عدّى حد الشهر وسياسة الشركة «يمنع الحفظ لحد المراجعة»."""


class HoursNotApprovedError(Exception):
    """Raised when saving payroll with missing or stale hour attestations."""
    def __init__(self, missing):
        self.missing = missing  # [{'employee_id','employee_number','name','arabic_name','reason'}]
        super().__init__(f"{len(missing)} employees without fresh approved hours")


def save_monthly_payroll(conn, month, year, user_id):
    """
    Snapshots payroll into payroll_runs / payroll_run_lines and records loan
    installments (source='payroll'). Idempotent per month. GATED: every active
    employee must hold a FRESH hours attestation.
    """
    month = int(month)
    year = int(year)
    cur = conn.cursor()

    existing = cur.execute('SELECT * FROM payroll_runs WHERE month = ? AND year = ?',
                           (month, year)).fetchone()
    if existing and existing['status'] == 'approved':
        raise RunLockedError(existing)

    # الأيّامُ من الحساب **نفسِه** الذي يُحفظ سطرُه — لا من حسابٍ
    # ثانٍ بعده، فلا يفترقان ولو تغيّرت بصمةٌ بين الاثنين.
    day_rows = []
    data_check = compute_monthly_payroll(conn, month, year, day_sink=day_rows)
    missing = [{'employee_id': r['employee_id'],
                'employee_number': r['employee_number'],
                'name': r['name'], 'arabic_name': r['arabic_name'],
                'reason': r['hours_state']}
               for r in data_check['rows'] if r['hours_state'] != 'approved']
    if missing:
        raise HoursNotApprovedError(missing)
    # سياسة «لو الإضافي عدّى حد الشهر» = يمنع الحفظ: الساعات مابتضيعش، بس الكشف مابيتحفظش لحد المراجعة.
    try:
        from utils.policies import load as _lpc
        if str(_lpc(conn).get('overtime_cap_action', day=resolve_period(conn, month, year)[1])) == 'block':
            over = [r['employee_number'] for r in data_check['rows']
                    if any(w.get('code') == 'ot_month_cap' for w in r.get('law_warnings', []))]
            if over:
                raise OvertimeCapError(over)
    except OvertimeCapError:
        raise
    except Exception:
        pass

    if existing:
        cur.execute('DELETE FROM payroll_run_lines WHERE run_id = ?', (existing['id'],))
        cur.execute('DELETE FROM payroll_run_days WHERE run_id = ?', (existing['id'],))
    cur.execute("DELETE FROM loan_payments WHERE source = 'payroll' AND month = ? AND year = ?",
                (month, year))
    cur.execute('''UPDATE employee_loans SET status = 'active'
                   WHERE status = 'settled'
                     AND principal > COALESCE((SELECT SUM(amount) FROM loan_payments
                                               WHERE loan_id = employee_loans.id), 0) + ?''',
                (MONEY_EPS,))

    data = data_check
    t = data['totals']

    if existing:
        # Re-save keeps the SAME run row so the unlock audit trail
        # (unlocked_by / unlocked_at / unlock_reason) survives; the final
        # approval is cleared because this is a new, unapproved version.
        cur.execute('''UPDATE payroll_runs
                       SET status = 'saved', employees_count = ?, total_basic = ?,
                           total_allowances = ?, total_deductions = ?, total_net = ?,
                           period_start = ?, period_end = ?, created_by = ?,
                           created_at = CURRENT_TIMESTAMP,
                           approved_by = NULL, approved_at = NULL
                       WHERE id = ?''',
                    (len(data['rows']), t['basic'], t['allowances'],
                     t['deductions'], t['net'],
                     data['period']['start'], data['period']['end'], user_id,
                     existing['id']))
        run_id = existing['id']
    else:
        cur.execute('''INSERT INTO payroll_runs
                       (month, year, status, employees_count, total_basic,
                        total_allowances, total_deductions, total_net,
                        period_start, period_end, created_by)
                       VALUES (?, ?, 'saved', ?, ?, ?, ?, ?, ?, ?, ?)''',
                    (month, year, len(data['rows']), t['basic'], t['allowances'],
                     t['deductions'], t['net'],
                     data['period']['start'], data['period']['end'], user_id))
        run_id = cur.lastrowid
    # نسخة الكشف كاملة زي ما اتحفظ: الشهر المعتمد بيتعرض منها في كل الصفحات (compute_monthly_payroll).
    cur.execute('UPDATE payroll_runs SET frozen_json = ?, needs_resave = 0 WHERE id = ?',
                (json.dumps(data, default=str), run_id))

    for row in data['rows']:
        cur.execute('''INSERT INTO payroll_run_lines
                       (run_id, employee_id, basic, required_hours, actual_hours,
                        total_allowances, total_deductions, net, details_json)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                    (run_id, row['employee_id'], row['basic'],
                     row['required_hours'], row['actual_hours'],
                     row['total_allowances'], row['total_deductions'], row['net'],
                     json.dumps({'allowances': row['allowances'],
                                 'deductions': row['deductions'],
                                 'unexecuted': row.get('unexecuted', []),
                                 'employer_pifss': row.get('employer_pifss', 0),
                                 'law_warnings': row.get('law_warnings', [])},
                                ensure_ascii=False)))
        for d in row['deductions']:
            if d.get('source') == 'loan':
                cur.execute('''INSERT INTO loan_payments
                               (loan_id, month, year, amount, source, created_by)
                               VALUES (?, ?, ?, ?, 'payroll', ?)''',
                            (d['loan_id'], month, year, d['amount'], user_id))

    # سطرٌ لكلّ يومٍ عدّه المحرّك. و«خارج الخدمة» (قبل التعيين أو بعد
    # نهاية الخدمة) لا يُكتب: لم يُعدَّ أصلًا، وصفُّه صفرٌ لا يقول شيئًا.
    in_run = {row['employee_id'] for row in data['rows']}
    for dr in day_rows:
        if dr['kind'] == 'outside' or dr['employee_id'] not in in_run:
            continue
        dl = dr['delta']
        cur.execute('''INSERT INTO payroll_run_days
                       (run_id, employee_id, day, kind, note, first_punch,
                        last_punch, punches, span_hours, required_hours,
                        actual_hours, late_mins, early_mins, ot_mins,
                        presence_missing, delta_json, salary_on_day, hour_basis)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                    (run_id, dr['employee_id'], dr['date'], dr['kind'], dr['note'],
                     dr['first'], dr['last'], dr['punches'], dr['span_hours'],
                     dl.get('required_hours', 0), dl.get('actual_hours', 0),
                     dl.get('late_mins', 0), dl.get('early_mins', 0),
                     dl.get('ot_weekday_mins', 0) + dl.get('ot_weekend_mins', 0)
                     + dl.get('ot_holiday_mins', 0),
                     dl.get('presence_missing', 0),
                     json.dumps(dl, ensure_ascii=False), dr.get('salary_on_day'), dr.get('hour_basis')))

    cur.execute('''UPDATE employee_loans SET status = 'settled'
                   WHERE status = 'active'
                     AND principal <= COALESCE((SELECT SUM(amount) FROM loan_payments
                                                WHERE loan_id = employee_loans.id), 0) + ?''',
                (MONEY_EPS,))

    return {'run_id': run_id, 'employees_count': len(data['rows']), 'totals': t}


def is_period_locked(conn, month, year):
    """CLOSED = the payroll run of that labeled month is finally approved."""
    r = conn.execute('SELECT status FROM payroll_runs WHERE month = ? AND year = ?',
                     (int(month), int(year))).fetchone()
    return bool(r and r['status'] == 'approved')


def date_period_locked(conn, d):
    """True when calendar date `d` falls inside a CLOSED payroll period."""
    if isinstance(d, str):
        d = _parse_d(d)
    if not d:
        return False
    probe = d.replace(day=1)
    for cand in ((probe.month, probe.year),
                 (1 if probe.month == 12 else probe.month + 1,
                  probe.year + 1 if probe.month == 12 else probe.year)):
        ps, pe = resolve_period(conn, cand[0], cand[1])
        if ps <= d <= pe:
            return is_period_locked(conn, cand[0], cand[1])
    return False


def _sha(payload):
    import hashlib
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def _canon(obj):
    import json
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def post_to_ledger(conn, month, year, user_id, note=None):
    """Immutable ledger posting of a finally-approved run; globally hash-chained
    so any later edit to any stored byte breaks verification."""
    run = conn.execute('SELECT * FROM payroll_runs WHERE month = ? AND year = ?',
                       (int(month), int(year))).fetchone()
    if not run or run['status'] != 'approved':
        raise ValueError('post_requires_locked_run')
    # ترحيل واحد ساري للشهر: لو اترحّل ومااتعكسش، مايترحّلش تاني (الرواتب المستحقة ماتتضاعفش).
    act = active_posting(conn, month, year)
    if act:
        return act['id']
    lines = conn.execute(
        """SELECT l.*, e.employee_number, e.name, e.arabic_name
           FROM payroll_run_lines l
           JOIN employees e ON e.id = l.employee_id
           WHERE l.run_id = ?
           ORDER BY CAST(e.employee_number AS INTEGER), e.employee_number""",
        (run['id'],)).fetchall()
    prev = conn.execute('SELECT chain_hash FROM payroll_ledger_postings '
                        'ORDER BY id DESC LIMIT 1').fetchone()
    prev_hash = prev['chain_hash'] if prev else ''
    line_rows, line_hashes = [], []
    for l in lines:
        payload = _canon({'emp': l['employee_id'], 'no': l['employee_number'],
                          'basic': l['basic'], 'allow': l['total_allowances'],
                          'ded': l['total_deductions'], 'net': l['net'],
                          'details': l['details_json']})
        h = _sha(payload)
        line_hashes.append(h)
        line_rows.append((l['employee_id'], l['employee_number'], l['name'],
                          l['arabic_name'], l['basic'], l['total_allowances'],
                          l['total_deductions'], l['net'], l['details_json'], h))
    entry = _canon({'m': int(month), 'y': int(year),
                    'ps': run['period_start'], 'pe': run['period_end'],
                    'n': len(lines), 'basic': run['total_basic'],
                    'allow': run['total_allowances'], 'ded': run['total_deductions'],
                    'net': run['total_net'], 'lines': line_hashes,
                    'note': note or ''})
    entry_hash = _sha(entry)
    chain_hash = _sha(prev_hash + entry_hash)
    cur = conn.execute(
        """INSERT INTO payroll_ledger_postings
           (month, year, period_start, period_end, run_id, note, employees_count,
            total_basic, total_allowances, total_deductions, total_net,
            entry_hash, prev_hash, chain_hash, posted_by)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (int(month), int(year), run['period_start'], run['period_end'], run['id'],
         note, len(lines), run['total_basic'], run['total_allowances'],
         run['total_deductions'], run['total_net'],
         entry_hash, prev_hash, chain_hash, user_id))
    pid = cur.lastrowid
    for r in line_rows:
        conn.execute(
            """INSERT INTO payroll_ledger_lines
               (posting_id, employee_id, employee_number, name, arabic_name,
                basic, total_allowances, total_deductions, net, details_json, line_hash)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", (pid,) + r)
    # القيد المحاسبي نفسه (الحسابات والمدين والدائن) بيتحفظ مع الترحيل — من نفس الكشف المحفوظ.
    try:
        from utils.payroll_journal import build as _jb
        fz = frozen_payroll(conn, month, year)
        if fz:
            conn.execute('UPDATE payroll_ledger_postings SET journal_json = ? WHERE id = ?',
                         (json.dumps(_jb(conn, fz['rows'], run['period_end']), ensure_ascii=False), pid))
    except Exception:
        pass
    conn.commit()
    return pid


def active_posting(conn, month, year):
    """آخر ترحيل للشهر لسه ماتعكسش (أو None)."""
    for p in conn.execute('SELECT * FROM payroll_ledger_postings WHERE month = ? AND year = ? ORDER BY id DESC',
                          (int(month), int(year))).fetchall():
        if p['reverses_id']:
            return None                     # آخر حركة عكس → مفيش ترحيل ساري
        return p
    return None


def reverse_posting(conn, month, year, user_id, reason=''):
    """فتح الشهر: قيد عكسي في نفس السلسلة (بالسالب)، مش مسح — والدفتر يفضل متحقق منه."""
    p = active_posting(conn, month, year)
    if not p:
        return None
    prev = conn.execute('SELECT chain_hash FROM payroll_ledger_postings ORDER BY id DESC LIMIT 1').fetchone()
    prev_hash = prev['chain_hash'] if prev else ''
    neg = lambda v: (-float(v or 0)) + 0.0          # + 0.0: مايطلعش -0.0 فيبوّظ الهاش
    note = f"عكس ترحيل #{p['id']}: {reason}".strip()
    line_rows, hashes = [], []
    for l in conn.execute('SELECT * FROM payroll_ledger_lines WHERE posting_id = ? ORDER BY id', (p['id'],)).fetchall():
        payload = _canon({'emp': l['employee_id'], 'no': l['employee_number'], 'basic': neg(l['basic']),
                          'allow': neg(l['total_allowances']), 'ded': neg(l['total_deductions']),
                          'net': neg(l['net']), 'details': l['details_json']})
        h = _sha(payload)
        hashes.append(h)
        line_rows.append((l['employee_id'], l['employee_number'], l['name'], l['arabic_name'], neg(l['basic']),
                          neg(l['total_allowances']), neg(l['total_deductions']), neg(l['net']), l['details_json'], h))
    entry = _canon({'m': p['month'], 'y': p['year'], 'ps': p['period_start'], 'pe': p['period_end'],
                    'n': p['employees_count'], 'basic': neg(p['total_basic']), 'allow': neg(p['total_allowances']),
                    'ded': neg(p['total_deductions']), 'net': neg(p['total_net']), 'lines': hashes, 'note': note})
    eh = _sha(entry)
    cur = conn.execute("""INSERT INTO payroll_ledger_postings
           (month, year, period_start, period_end, run_id, note, employees_count, total_basic, total_allowances,
            total_deductions, total_net, entry_hash, prev_hash, chain_hash, posted_by, reverses_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (p['month'], p['year'], p['period_start'], p['period_end'], p['run_id'], note, p['employees_count'],
         neg(p['total_basic']), neg(p['total_allowances']), neg(p['total_deductions']), neg(p['total_net']),
         eh, prev_hash, _sha(prev_hash + eh), user_id, p['id']))
    rid = cur.lastrowid
    for r in line_rows:
        conn.execute("""INSERT INTO payroll_ledger_lines (posting_id, employee_id, employee_number, name, arabic_name,
                        basic, total_allowances, total_deductions, net, details_json, line_hash)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", (rid,) + r)
    return rid


def verify_ledger(conn):
    """Recompute every hash and the whole chain; (ok, first_broken_id)."""
    prev = ''
    for p in conn.execute('SELECT * FROM payroll_ledger_postings ORDER BY id'):
        hashes = []
        for l in conn.execute('SELECT * FROM payroll_ledger_lines '
                              'WHERE posting_id = ? ORDER BY id', (p['id'],)):
            payload = _canon({'emp': l['employee_id'], 'no': l['employee_number'],
                              'basic': l['basic'], 'allow': l['total_allowances'],
                              'ded': l['total_deductions'], 'net': l['net'],
                              'details': l['details_json']})
            h = _sha(payload)
            if h != l['line_hash']:
                return False, p['id']
            hashes.append(h)
        entry = _canon({'m': p['month'], 'y': p['year'],
                        'ps': p['period_start'], 'pe': p['period_end'],
                        'n': p['employees_count'], 'basic': p['total_basic'],
                        'allow': p['total_allowances'], 'ded': p['total_deductions'],
                        'net': p['total_net'], 'lines': hashes,
                        'note': p['note'] or ''})
        if _sha(entry) != p['entry_hash']:
            return False, p['id']
        if _sha(prev + p['entry_hash']) != p['chain_hash'] or (p['prev_hash'] or '') != prev:
            return False, p['id']
        prev = p['chain_hash']
    return True, None

def lock_run(conn, month, year, user_id):
    """Final approval: locks the saved run against any re-save."""
    run = conn.execute('SELECT * FROM payroll_runs WHERE month = ? AND year = ?',
                       (int(month), int(year))).fetchone()
    if not run:
        raise ValueError('run_not_found')
    if run['status'] == 'approved':
        raise RunLockedError(run)
    # اتفتح بعد آخر حفظ؟ لازم يتحفظ تاني (بالتصحيح) قبل القفل — وإلا هيتقفل على الأرقام القديمة.
    if 'needs_resave' in run.keys() and run['needs_resave']:
        raise ValueError('resave_required')
    conn.execute("""UPDATE payroll_runs
                    SET status = 'approved', approved_by = ?, approved_at = CURRENT_TIMESTAMP
                    WHERE id = ?""", (user_id, run['id']))
    # نسخة السياسات اللي اتبنى عليها الكشف (utils/policies): تعديل بعد كده مابيغيّرش الشهر المقفول.
    try:
        from utils.policies import snapshot_json
        conn.execute('UPDATE payroll_runs SET policy_snapshot = ? WHERE id = ?',
                     (snapshot_json(conn, str(run['period_start'] or '')[:10], str(run['period_end'] or '')[:10]),
                      run['id']))
    except Exception:
        pass
    # الخصومات اللي ماتنفّذتش بتتسجل أرصدة عند الاعتماد بس (utils/deduction_balances).
    from utils.deduction_balances import record_for_run
    record_for_run(conn, run['id'], user_id)
    from utils import penalty_fund
    penalty_fund.record_for_run(conn, run['id'], user_id)
    if publish_mode(conn) == 'on_lock':
        conn.execute('UPDATE payroll_runs SET published_at = CURRENT_TIMESTAMP, published_by = ? WHERE id = ?',
                     (user_id, run['id']))
    return run['id']


def publish_mode(conn):
    try:
        from utils.policies import load as _ld
        return str(_ld(conn).get('payslip_publish') or 'on_lock')
    except Exception:
        return 'on_lock'


def publish_run(conn, month, year, user_id):
    """نشر القسائم للموظفين (سياسة «بزرار نشر»): الكشف لازم يكون معتمد ومقفول."""
    run = conn.execute('SELECT * FROM payroll_runs WHERE month = ? AND year = ?', (int(month), int(year))).fetchone()
    if not run or run['status'] != 'approved':
        raise ValueError('publish_requires_locked_run')
    conn.execute('UPDATE payroll_runs SET published_at = CURRENT_TIMESTAMP, published_by = ? WHERE id = ?',
                 (user_id, run['id']))
    return run['id']


def is_published(conn, run):
    """القسيمة ظاهرة للموظف؟ معتمد + (منشور، أو سياسة «مع الاعتماد» لكشوف قديمة قبل عمود النشر)."""
    if not run or run['status'] != 'approved':
        return False
    if 'published_at' in run.keys() and run['published_at']:
        return True
    return publish_mode(conn) == 'on_lock'


def unlock_run(conn, month, year, user_id, reason):
    """Documented un-approval: reason is mandatory and recorded."""
    reason = (reason or '').strip()
    try:
        from utils.policies import load as _ld
        _min = int(float(_ld(conn).get('unlock_reason_min_chars') or 10))
    except Exception:
        _min = 10
    if len(reason) < _min:
        raise ValueError('reason_required')
    run = conn.execute('SELECT * FROM payroll_runs WHERE month = ? AND year = ?',
                       (int(month), int(year))).fetchone()
    if not run:
        raise ValueError('run_not_found')
    if run['status'] != 'approved':
        raise ValueError('not_locked')
    conn.execute("""UPDATE payroll_runs
                    SET status = 'saved', unlocked_by = ?, unlocked_at = CURRENT_TIMESTAMP,
                        unlock_reason = ?, needs_resave = 1, published_at = NULL, published_by = NULL
                    WHERE id = ?""", (user_id, reason, run['id']))
    from utils.deduction_balances import reverse_for_run
    reverse_for_run(conn, run['id'], user_id, reason)
    from utils import penalty_fund
    penalty_fund.reverse_for_run(conn, run['id'], user_id, reason)
    reverse_posting(conn, month, year, user_id, reason)
    return run['id']


# Fields worth an audit trail, grouped so the employee file can show
# "what changed about pay" separately from "what changed about their file".
AUDIT_FIELDS = {
    'salary': 'pay', 'department': 'org', 'position': 'org',
    'manager_id': 'org', 'shift_type': 'work', 'employment_status': 'work',
    'contract_type': 'work', 'contract_start_date': 'work',
    'contract_end_date': 'work', 'grade_level': 'work',
    'branch_location': 'work', 'is_active': 'status',
    'end_of_service_date': 'status', 'hire_date': 'status',
    'previous_leave_balance': 'leave', 'weekly_leave_selected_days': 'work',
    'bank_iban': 'bank', 'bank_account_number': 'bank', 'bank_name': 'bank',
    'name': 'identity', 'arabic_name': 'identity', 'employee_number': 'identity',
    'national_id': 'identity', 'phone': 'contact', 'email': 'contact',
    'cost_center': 'org', 'payment_method': 'bank',
}


def log_employee_changes(conn, employee_id, before, after, user_id=None,
                         source='edit', note=None):
    """Record field-level changes for one employee.

    `before` and `after` are dict-like snapshots. Only fields listed in
    AUDIT_FIELDS are tracked, and only when the value actually changed —
    an audit log full of no-op rows is worse than none, because it buries
    the real events.
    """
    def norm(v):
        if v is None:
            return ''
        if isinstance(v, float) and v.is_integer():
            return str(int(v))
        return str(v).strip()

    rows = []
    for field, category in AUDIT_FIELDS.items():
        try:
            old_v = before[field] if field in before.keys() else None
        except (TypeError, AttributeError):
            old_v = (before or {}).get(field)
        try:
            new_v = after[field] if field in after.keys() else None
        except (TypeError, AttributeError):
            new_v = (after or {}).get(field)
        if norm(old_v) == norm(new_v):
            continue
        rows.append((employee_id, field, norm(old_v), norm(new_v),
                     category, source, note, user_id))
    if rows:
        conn.executemany(
            """INSERT INTO employee_audit_log
               (employee_id, field, old_value, new_value, category,
                source, note, changed_by)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""", rows)
    return len(rows)


def log_employee_event(conn, employee_id, field, old_value, new_value,
                       category, user_id=None, source='system', note=None):
    """Record a single non-column event (allowance added, loan issued, ...)."""
    conn.execute(
        """INSERT INTO employee_audit_log
           (employee_id, field, old_value, new_value, category,
            source, note, changed_by)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (employee_id, field, old_value, new_value, category, source,
         note, user_id))


def fetch_shift_periods(conn, shift_type_id):
    """فترات الشفت المقسّم مرتّبةً. قائمة فارغة للشفت العادي."""
    if not shift_type_id:
        return []
    try:
        return [dict(r) for r in conn.execute(
            "SELECT seq, start_time, end_time FROM shift_periods "
            "WHERE shift_type_id = ? ORDER BY seq", (shift_type_id,)).fetchall()]
    except Exception:
        return []


def auto_break_times(times, periods):
    """الشفت المقسّم بـ«خصم الراحة تلقائي»: لو أول بصمة قبل نهاية أول فترة وآخر بصمة بعد بداية آخر فترة،
    بنكمّل البصمات بحدود الراحات (نهاية كل فترة وبداية اللي بعدها) — فالراحة بتتخصم من الساعات،
    والتأخير بيتحسب من بداية أول فترة، والانصراف/الإضافي من نهاية آخر فترة. غير كده: None.
    """
    if not times or len(times) < 2 or not periods or len(periods) < 2:
        return None
    m = lambda t: int(str(t)[:2]) * 60 + int(str(t)[3:5])
    first, last = times[0], times[-1]
    if not (m(first) < m(periods[0]['end_time']) and m(last) > m(periods[-1]['start_time']) and m(last) > m(first)):
        return None
    out = [first]
    for a, b in zip(periods, periods[1:]):
        out += [str(a['end_time'])[:5], str(b['start_time'])[:5]]
    out.append(last)
    return out


def compute_split_day(times, periods):
    """ساعات يومٍ في شفت مقسّم، ومدى اكتمال بصماته.

    الشفت المقسّم يوجب بصمتين لكل فترة. وحساب المدى من أول بصمة إلى آخرها
    — وهو ما يفعله الشفت العادي — يحتسب فترة الراحة عملًا: موظف يداوم
    10-14 ثم 17-22 مداه 12 ساعة بينما عمله 9، فتُدفع ثلاث ساعات لم تُعمل،
    وتدخل احتساب العمل الإضافي.

    فتُطابَق البصمات أزواجًا بالترتيب: كل زوج فترة، وتُجمع الفروق.

    يُرجع (الساعات، عدد الأزواج الكاملة، عدد الفترات المطلوبة).
    """
    need = len(periods) if periods else 1
    if not times:
        return 0.0, 0, need

    def m(t):
        h, mi = t.split(':')[:2]
        return int(h) * 60 + int(mi)

    total = 0
    pairs = 0
    for i in range(0, len(times) - 1, 2):
        a, b = m(times[i]), m(times[i + 1])
        if b > a:
            total += b - a
            pairs += 1
    return round(total / 60.0, 2), pairs, need


def fetch_fixed_earnings(conn, employee_id, basic, as_of=None):
    """Fixed recurring earning items in effect for one employee AS OF a
    date (default: today). Single source reused by EOS wage calc (as of
    the termination date), the employee profile (as of today), and
    anywhere else a 'qualifying wage' breakdown is needed."""
    if as_of is None:
        from datetime import date as _date
        as_of = _date.today().isoformat()
    elif hasattr(as_of, 'isoformat'):
        as_of = as_of.isoformat()
    else:
        as_of = str(as_of)[:10]
    out = []
    for it in conn.execute("""
            SELECT esi.calc_method, esi.amount, esi.percent_value,
                   it.code, it.name_ar, it.name_en
            FROM employee_salary_items esi
            JOIN payroll_item_types it ON it.id = esi.item_type_id
            WHERE esi.employee_id = ? AND COALESCE(esi.is_active, 1) = 1
              AND it.kind = 'earning' AND it.species = 'fixed'
              AND COALESCE(esi.start_date, '0001-01-01') <= ?
              AND (esi.end_date IS NULL OR esi.end_date >= ?)""",
            (employee_id, as_of, as_of)).fetchall():
        amt = (basic * float(it['percent_value'] or 0) / 100.0
               if it['calc_method'] == 'percent_of_basic'
               else float(it['amount'] or 0))
        out.append({'code': it['code'], 'name_ar': it['name_ar'],
                    'name_en': it['name_en'], 'amount': round(amt, 3)})
    return out


def fetch_employee_loans_detail(conn, employee_id):
    """Full loan list with installments and payment history — the one
    query both the financial-history screen and the employee profile use,
    so 'what they owe' never drifts between the two."""
    loans = []
    for ln in conn.execute("""SELECT * FROM employee_loans
                             WHERE employee_id = ? ORDER BY id""",
                          (employee_id,)).fetchall():
        pays = [dict(p) for p in conn.execute(
            """SELECT month, year, amount, source, created_at
               FROM loan_payments WHERE loan_id = ?
               ORDER BY year, month""", (ln['id'],)).fetchall()]
        paid = round(sum(p['amount'] or 0 for p in pays), 3)
        loans.append({'id': ln['id'], 'principal': ln['principal'],
                      'installment': ln['monthly_installment'],
                      'start': f"{ln['start_month']}/{ln['start_year']}",
                      'reason': ln['reason'], 'status': ln['status'],
                      'paid': paid,
                      'remaining': round((ln['principal'] or 0) - paid, 3),
                      'payments': pays})
    return loans


def compute_employee_days(conn, employee_id, month, year, raw_ot=False):
    """
    Day-by-day breakdown for ONE employee across the payroll period.
    Single source used by the drill-down API and the print report.
    Returns {'employee': {...}, 'period': {...}, 'days': [...]} or None.
    """
    rows = fetch_payroll_employees(conn, employee_id=employee_id, active_only=False)
    emp = rows[0] if rows else None
    if not emp:
        return None
    sal = get_salary_settings_v2(conn, with_policies=False)

    p_start, p_end = resolve_period(conn, month, year)
    start_iso, end_iso = p_start.isoformat(), p_end.isoformat()
    hire_dt = _parse_d(emp['hire_date'])
    eos_dt = (_parse_d(emp['end_of_service_date'])
              if 'end_of_service_date' in emp.keys() else None)
    from utils.policies import load as _lp_d
    _Pd = _lp_d(conn, sal)
    _WOd = _WeeklyOff(conn, _Pd.get('default_weekly_off', day=p_end))
    from utils.policies import approved_overtime as _ot_appr_d
    _OTAd = _ot_appr_d(conn, start_iso, end_iso)

    # شفتُ كلّ يومٍ وبصماتُه من المصدر نفسِه الذي يقرؤه الحسابُ الشهريّ.
    from utils import workday as _wday
    _W = _wday.build(conn, [emp], p_start, p_end, net_span_hours).get(emp['id'],
                                                                       {'views': {}, 'rec': {}})
    manual = {str(r['check_time'])[:16] for r in conn.execute(
        "SELECT check_time FROM attendance_records WHERE employee_id = ? "
        "AND COALESCE(source, 'device') = 'manual' AND DATE(check_time) BETWEEN ? AND ?",
        (emp['id'], (p_start - timedelta(days=1)).isoformat(),
         (p_end + timedelta(days=1)).isoformat())).fetchall()}

    holidays = {r['date'][:10]: r['name'] for r in conn.execute(
        "SELECT date, name FROM official_holidays WHERE DATE(date) BETWEEN ? AND ?",
        (start_iso, end_iso)).fetchall()}

    leaves = []
    hperms = {}
    for r in conn.execute('''
        SELECT lr.start_date, lr.end_date, COALESCE(lr.is_paid_leave,0) AS is_paid,
               lr.reason AS leave_reason, lt.name AS type_name, lt.law_kind AS law_kind,
               lr.leave_duration_type, lr.start_time, lr.end_time
        FROM leave_requests lr JOIN leave_types lt ON lt.id = lr.leave_type_id
        WHERE lr.employee_id = ? AND lr.status = 'approved'
          AND COALESCE(lr.is_deleted, 0) = 0
          AND NOT (DATE(lr.end_date) < ? OR DATE(lr.start_date) > ?)''',
        (emp['id'], start_iso, end_iso)).fetchall():
        s, e = _parse_d(r['start_date']), _parse_d(r['end_date'])
        if not (s and e):
            continue
        if (r['leave_duration_type'] or '') == 'hourly':
            if r['start_time'] and r['end_time']:
                _h = max(0.0, (_t2m(r['end_time'], '00:00') - _t2m(r['start_time'], '00:00')) / 60.0)
                if _h > 0:
                    hperms[s.isoformat()] = {'hours': round(_h, 2),
                                             'from': str(r['start_time'])[:5],
                                             'to': str(r['end_time'])[:5],
                                             'reason': r['leave_reason']}
            continue
        leaves.append((s, e, bool(r['is_paid']), r['type_name'], r['leave_reason'],
                       _leave_kind(r['law_kind'], r['type_name'])))
    leaves.sort(key=lambda lv: lv[5] != 'sick')

    excuses = {str(r['date'])[:10]: {'reason': r['reason'], 'type': r['type'],
                                     'side': r['side'], 'by': r['by_name']}
               for r in conn.execute('''SELECT ae.date, ae.reason, ae.type, ae.side,
                                               u.username AS by_name
                                        FROM attendance_excuses ae
                                        LEFT JOIN users u ON u.id = ae.created_by
                                        WHERE ae.employee_id = ? AND DATE(ae.date) BETWEEN ? AND ?''',
                                     (emp['id'], start_iso, end_iso)).fetchall()}

    days = []
    any_presence = False
    d = p_start
    while d <= p_end:
        ds = d.isoformat()
        ev = _W['views'].get(ds) or emp
        flex = _emp_flex_mode(ev)
        pres_ps = ev['presence_start_time'] if 'presence_start_time' in ev.keys() else None
        pres_pe = ev['presence_end_time'] if 'presence_end_time' in ev.keys() else None
        pres_on = bool(pres_ps and pres_pe)
        any_presence = any_presence or pres_on
        wrec = _W['rec'].get(ds)
        times = list(wrec[3]) if wrec else []          # بالساعة المُدارة للحساب
        real = list(wrec[5]) if wrec else []           # وبالحقيقيّة للعرض
        first_t = wrec[1] if wrec else None
        last_t = wrec[2] if wrec else None
        span_h = round(wrec[0], 2) if wrec else 0.0
        split_incomplete = bool(wrec and wrec[4])
        recs = times
        has_manual = bool(wrec) and any(t.strftime('%Y-%m-%d %H:%M') in manual for t in wrec[6])

        leave_hit = next((lv for lv in leaves if lv[0] <= d <= lv[1]), None)
        # نفس قاعدة حساب الشهر: سياسة نوع الإجازة مع الراحة والعطلة والبصمة (utils/policies.leave_rules).
        _is_rest = (d.isoweekday() % 7) in _WOd.on(emp, d)
        _is_hol = ds in holidays
        _leave_day, _in_leave = bool(leave_hit), False
        if leave_hit:
            _cal, _xr, _xh, _pw = _Pd.leave_rules(leave_hit[5], employee_id, d,
                                                  emp['branch_location'] if 'branch_location' in emp.keys() else None)
            if (_is_rest and not _cal and _xr) or (_is_hol and not _cal and _xh):
                _leave_day, _in_leave = False, True        # «ر — داخل فترة إجازة»
            elif _pw and wrec and (wrec[0] or 0) > 0:
                _leave_day = False                          # بصمة = يوم شغل (سياسة)
        exc = excuses.get(ds)

        hp = hperms.get(ds)
        if eos_dt and d > eos_dt:
            recs = []
            times = real = []
            first_t = last_t = None
            span_h = 0.0
        d_ot = 0
        d_ot_kind = None
        d_late = d_early = 0
        _grp = emp['branch_location'] if 'branch_location' in emp.keys() else None
        _sdd = _Pd.day_view(sal, employee_id, d, _grp)      # سياسات اليوم ده — زي حساب الشهر
        if recs and flex == 'none':
            if ev['is_split'] if 'is_split' in ev.keys() else False:
                d_late, d_early = _split_late_early(times, ev, _sdd)
            else:
                d_late, d_early = _charged_late_early(first_t, last_t, ev, _sdd)
            if exc and exc.get('side') == 'in':
                d_late = 0
            if exc and exc.get('side') == 'out':
                d_early = 0
            if hp:
                _pf = _t2m(_wday.rotate(ev, hp['from']), '00:00')
                _pt = _t2m(_wday.rotate(ev, hp['to']), '00:00')
                _shs = _t2m(ev['shift_start'], (ev['default_start_time'] or '08:00'))
                _she = _t2m(ev['shift_end'], (ev['default_end_time'] or '16:00'))
                _gl = int(float(_sdd.get('grace_late_minutes', 10) or 10))
                _ge = int(float(_sdd.get('early_departure_grace_minutes',
                                         _sdd.get('grace_early_minutes', 5)) or 5))
                _red = str(_sdd.get('hourly_perm_effect', 'cancel')) == 'reduce'
                _hm = int(round(hp['hours'] * 60))
                if _pf <= _shs + _gl:
                    d_late = max(0, d_late - _hm) if _red else 0
                if _pt >= _she - _ge:
                    d_early = max(0, d_early - _hm) if _red else 0
            if nursing_on(emp, d):
                d_late, d_early = nursing_waive(d_late, d_early)

        if hire_dt and d < hire_dt:
            status = 'not_hired'
        elif eos_dt and d > eos_dt:
            status = 'ended'
        elif leave_hit and _leave_day:
            status = 'leave_sick' if leave_hit[5] == 'sick' else (
                'leave_paid' if leave_hit[2] else 'leave_unpaid')
        elif _is_rest:
            status = 'weekly_off'
        elif _is_hol:
            status = 'holiday'
        elif exc and not recs:
            status = 'excused'
        elif not recs:
            status = 'absent'
        elif split_incomplete:
            # بصمات ناقصة في شفت مقسّم: يوم جزئي تسري عليه سياسة البصمة
            # الناقصة المتدرّجة نفسها، لا يوم حضور كامل.
            status = 'partial'
        elif span_h > 0:
            status = 'present'
        else:
            status = 'partial'

        if flex == 'any_time' and status in ('present', 'partial'):
            # Any-Time contract: the punched day is a full credited day
            status = 'present'
            span_h = float(ev['hours_per_day'] or 8)

        _ot_step_d = int(float(sal.get('overtime_round_to_minutes', 0) or 0))
        _ot_net_late_d = str(sal.get('overtime_net_of_late', '0')).strip() == '1'
        if recs and span_h > 0:
            if status == 'weekly_off':
                d_ot = _ot_round(span_h * 60, _ot_step_d); d_ot_kind = 'weekend'
            elif status == 'holiday':
                d_ot = _ot_round(span_h * 60, _ot_step_d); d_ot_kind = 'holiday'
            elif status in ('present', 'partial') and flex != 'any_time':
                if flex == 'none' and last_t:
                    _she2 = _t2m(ev['shift_end'], (ev['default_end_time'] or '16:00'))
                    _raw = _t2m(last_t, '00:00') - _she2
                    if _ot_net_late_d and first_t:
                        _raw -= max(0, _t2m(first_t, '00:00')
                                    - _t2m(ev['shift_start'], (ev['default_start_time'] or '08:00')))
                    if _raw > 0:
                        d_ot = _ot_round(_raw, _ot_step_d); d_ot_kind = 'weekday'
                elif flex == 'fixed_hours':
                    _hpdx = float(ev['hours_per_day'] or 8)
                    if span_h > _hpdx:
                        d_ot = _ot_round((span_h - _hpdx) * 60, _ot_step_d); d_ot_kind = 'weekday'

        if d_ot:
            # نفس بوابة الإضافي في حساب الشهر: أقل حد والموافقة (utils/policies).
            if d_ot < float(_Pd.get('overtime_min_minutes', employee_id, d) or 0):
                d_ot = 0
            elif not raw_ot and str(_Pd.get('overtime_requires_approval', employee_id, d)) == '1':
                d_ot = min(d_ot, _OTAd.get((int(employee_id), ds), 0))
        _hp_pres = False
        if hp and pres_on:
            _pf = _t2m(_wday.rotate(ev, hp['from']), '00:00')
            _pt = _t2m(_wday.rotate(ev, hp['to']), '00:00')
            _hp_pres = not (_pt <= _t2m(pres_ps, '00:00') or _pf >= _t2m(pres_pe, '00:00'))
        p_missing = bool(pres_on and recs and not exc and not _hp_pres
                         and status in ('present', 'partial')
                         and _presence_missing(times, pres_ps, pres_pe))
        p_in = p_out = None
        if pres_on and recs and status in ('present', 'partial'):
            _pw = _presence_punches(times, pres_ps, pres_pe)
            if _pw:
                # نافذةُ التواجد بالساعة المُدارة؛ والعرضُ بالوقت الحقيقيّ
                p_in = real[times.index(_pw[0])]
                p_out = real[times.index(_pw[-1])] if _pw[-1] != _pw[0] else None
        days.append({'date': ds, 'weekday': d.isoweekday() % 7,
                     'status': status, 'presence_missing': p_missing,
                     'presence_in': p_in, 'presence_out': p_out,
                     'hourly_perm': hp,
                     'ot_mins': d_ot, 'ot_kind': d_ot_kind,
                     'holiday_name': holidays.get(ds),
                     'leave_type': leave_hit[3] if leave_hit else None,
                     'leave_kind': leave_hit[5] if leave_hit else None,
                     'in_leave': _in_leave,   # راحة/عطلة جوه فترة إجازة — مابتتحسبش منها (سياسة النوع)
                     'leave_reason': leave_hit[4] if leave_hit else None,
                     'excuse': exc,
                     'check_in': (real[0] if real else None) or '--',
                     'check_out': (real[-1] if real and last_t else None) or '--',
                     'shift_name': ev['shift_name'] if 'shift_name' in ev.keys() else None,
                     'hours': span_h, 'punch_count': len(recs),
                     'late_mins': d_late, 'early_mins': d_early,
                     # التأخيرُ الفعليّ بجوار المحتسَب: سياسةُ «ربع يوم» تجعل
                     # تأخيرَ 13 دقيقة «120 د» — والرقمان معًا يشرحان نفسيهما.
                     'late_actual': _actual_late(first_t, ev) if d_late else 0,
                     'late_policy': _sdd.get('late_arrival_policy', 'actual_time') if d_late else None,
                     'has_manual': has_manual})
        d += timedelta(days=1)

    return {'presence_required': any_presence,
            'employee': {'id': emp['id'], 'name': emp['name'],
                         'arabic_name': emp['arabic_name'],
                         'employee_number': emp['employee_number'],
                         'department': emp['department'] or '',
                         'position': emp['position'] or ''},
            'period': {'start': start_iso, 'end': end_iso},
            'days': _rest_flag_days(days)}


def _rest_flag_days(days):
    """Post-pass: flag weekly_off/holiday rows whose week earned no credit."""
    cred = set()
    for _dd in days:
        _wd = _parse_d(_dd['date'])
        _wkk = (_wd - timedelta(days=(_wd.isoweekday() % 7))).isoformat()
        _dd['_wk'] = _wkk
        if _dd['status'] in ('present', 'partial', 'excused',
                             'leave_sick', 'leave_paid') \
           or (_dd['status'] in ('weekly_off', 'holiday')
               and (_dd.get('hours') or 0) > 0):
            cred.add(_wkk)
    for _dd in days:
        _dd['rest_unpaid'] = (_dd['status'] in ('weekly_off', 'holiday')
                              and (_dd.get('hours') or 0) <= 0
                              and _dd['_wk'] not in cred)
        _dd.pop('_wk', None)
    return days
