from flask import Blueprint, render_template, request, redirect, url_for, flash, session, jsonify
from flask_babel import _, gettext
from datetime import datetime, date
from utils.db import get_db_connection
from utils.auth import login_required
from utils.rbac import require_permission, require_any_permission
from utils.document_utils import get_document_expiry_alerts
from utils.settings_utils import get_system_settings
from utils.license import verify_license_key, get_current_license_info, save_license_key

main_bp = Blueprint('main', __name__)

@main_bp.route('/set_language/<code>')
def set_language(code):
    """
    Route to switch language (ar/en) and redirect back.
    """
    if code in ['ar', 'en']:
        session['lang'] = code
    return redirect(request.referrer or url_for('main.index'))

@main_bp.route('/')
def index():
    if 'user_id' not in session:
        return redirect(url_for('auth.login'))
    
    # التحقق: تحويل الموظف / المستخدم العادي تلقائياً إلى بوابة الخدمة الذاتية
    role = session.get('role')
    if role in ('employee', 'user') or (role != 'admin' and session.get('employee_id') and role != 'department_manager'):
        return redirect(url_for('portal.dashboard'))
    
    conn = get_db_connection()
    current_month = datetime.now().month
    current_year = datetime.now().year
    
    # التحقق من الترخيص
    license_info = get_current_license_info()
    license_days_left = license_info.get('days_left', 0)
    
    # تنبيهات انتهاء الصلاحية
    expiry_alerts = get_document_expiry_alerts()
    
    # إحصائيات سريعة
    stats = {
        'total_employees': conn.execute('SELECT COUNT(*) FROM employees').fetchone()[0],
        'on_leave': conn.execute('''
            SELECT COUNT(*) FROM leave_requests 
            WHERE status = 'approved' 
            AND DATE('now') BETWEEN start_date AND end_date
        ''').fetchone()[0],
        'attendance_today': conn.execute('''
            SELECT COUNT(DISTINCT employee_id) FROM attendance_records 
            WHERE DATE(check_time) = DATE('now')
        ''').fetchone()[0]
    }
    
    pass # conn.close() removed to prevent leak in Flask g
    
    return render_template('index.html', 
                         current_month=current_month, 
                         current_year=current_year,
                         license_days_left=license_days_left,
                         expiry_alerts=expiry_alerts,
                         stats=stats)

@main_bp.route('/settings')
@login_required
@require_permission('page.settings')
def settings():
    from utils.settings_utils import get_salary_settings_v2
    settings_data = get_system_settings() or {}
    conn = get_db_connection()
    sal = get_salary_settings_v2(conn)
    from utils.payroll_engine import resolve_period
    from datetime import datetime as _dt
    _now = _dt.now()
    _ps, _pe = resolve_period(conn, _now.month, _now.year)
    pp_now = {'month': _now.month, 'year': _now.year,
              'start': _ps.isoformat(), 'end': _pe.isoformat()}
    from utils import field as _field
    return render_template('settings.html', settings=settings_data, sal=sal,
                           pp_now=pp_now,
                           cloud=_cloud_sync_state(conn),
                           msggw=_message_gateway_state(conn),
                           field_on=_field.module_enabled(conn),
                           field_data=_field.module_footprint(conn),
                           device_clock=_device_clock_state(conn))


def _device_clock_state(conn):
    """إعداد منطقة الأجهزة الزمنية + فرق ساعة كلّ جهاز ADMS (utils/device_clock)."""
    from utils import device_clock as dc
    try:
        dc.ensure_schema(conn)
        devices = [dict(r) for r in conn.execute(
            "SELECT id, device_name, device_ip, clock_skew_seconds, clock_checked_at, clock_correction_seconds, clock_rtdata_at, clock_mode, device_model, device_firmware FROM fingerprint_devices "
            "WHERE is_active = 1 AND COALESCE(is_adms, 0) = 1 ORDER BY device_name").fetchall()]
    except Exception:
        devices = []
    for d in devices:
        d['skew_label'] = dc.skew_label(d.get('clock_skew_seconds'))
        d['manual'] = dc.manual_minutes(conn, d['id'])
        d['suggested'] = dc.suggested_manual(conn, d['id'])
        d['suggested_label'] = dc.manual_label(d['suggested']) if d['suggested'] is not None else ''
        d['correction_label'] = dc.correction_label(d.get('clock_correction_seconds'))
        d['mode'] = dc.clock_mode(conn, d['id'])
        d['suggested_mode'] = dc.suggested_mode(conn, d['id'])
    off = dc.offset_minutes(conn)
    return {'offset': off, 'label': dc.label(off), 'company': dc.company_offset_minutes(conn),
            'company_label': dc.label(dc.company_offset_minutes(conn)), 'devices': devices,
            'modes': list(dc.MODES.items()), 'date_shift_label': dc.manual_label(-dc.date_shift_minutes(conn)),
            'choices': [(m, dc.label(m)) for m in range(-12 * 60, 14 * 60 + 1, 30)],
            'manual_choices': [(m, dc.manual_label(m)) for m in range(-12 * 60, 12 * 60 + 1, 15)]}


@main_bp.route('/settings/device-clock', methods=['POST'])
@login_required
@require_permission('page.settings')
def save_device_clock():
    from utils.db import set_setting
    from utils import device_clock as dc
    if request.form.get('mode_device'):
        conn = get_db_connection()
        did = int(request.form['mode_device'])
        mode = request.form.get(f'mode_{did}') or request.form.get('mode_value')
        try:
            dc.set_mode(conn, did, mode)
        except ValueError:
            flash('قيمة غير صحيحة', 'error')
            return redirect(url_for('main.settings') + '#device-clock')
        if mode in ('auto', 'command'):
            from utils.fingerprint_utils import queue_adms_set_time
            queue_adms_set_time(did)
        flash(f'حُفظت طريقة ضبط الوقت: {dc.MODES[mode]} — تظهر النتيجة مع أول بصمة بعد اتصال الجهاز بالخادم.',
              'success')
        return redirect(url_for('main.settings') + '#device-clock')
    if request.form.get('manual_device') or request.form.get('suggest_device'):
        conn = get_db_connection()
        did = int(request.form.get('manual_device') or request.form['suggest_device'])
        try:
            raw = 'suggested' if request.form.get('suggest_device') else request.form.get(f'manual_{did}')
            if raw == 'suggested':
                raw = dc.suggested_manual(conn, did)
                if raw is None:
                    raise ValueError
            dc.set_manual(conn, did, int(raw))
        except (TypeError, ValueError):
            flash('قيمة غير صحيحة', 'error')
            return redirect(url_for('main.settings') + '#device-clock')
        from utils.fingerprint_utils import queue_adms_set_time
        queue_adms_set_time(did)
        m = dc.manual_minutes(conn, did)
        flash(f'حُفظ تعديل وقت الجهاز: {dc.manual_label(m)} — يصله الوقت المعدّل عند اتصاله القادم بالخادم. '
              'بعدها سجّل بصمة تجربة وتأكد أن ساعته أصبحت «مضبوط».', 'success')
        return redirect(url_for('main.settings') + '#device-clock')
    if request.form.get('reset_device'):
        conn = get_db_connection()
        dc.reset_correction(conn, int(request.form['reset_device']))
        from utils.fingerprint_utils import queue_adms_set_time
        queue_adms_set_time(int(request.form['reset_device']))
        flash('أُلغي تعويض الجهاز وأُرسل إليه ضبط الوقت', 'success')
        return redirect(url_for('main.settings') + '#device-clock')
    try:
        v = int(request.form.get('device_tz_offset_minutes'))
        if not -14 * 60 <= v <= 14 * 60:
            raise ValueError
    except (TypeError, ValueError):
        flash('قيمة غير صحيحة', 'error')
        return redirect(url_for('main.settings') + '#device-clock')
    set_setting(dc.SETTING, str(v))
    msg = f'حُفظت المنطقة الزمنية للأجهزة: {dc.label(v)}'
    if request.form.get('sync_now') == '1':
        conn = get_db_connection()
        ids = [r['id'] for r in conn.execute(
            'SELECT id FROM fingerprint_devices WHERE is_active = 1 AND is_adms = 1').fetchall()]
        msg += ' — ' + dc.queue_time_sync(conn, ids)[1]
    flash(msg, 'success')
    return redirect(url_for('main.settings') + '#device-clock')


def _cloud_sync_state(conn):
    """حال الرفع السحابي كما تُعرض — **بلا المفتاح**.

    المفتاح يسمح برفع بيانات الشركة كلِّها، وإعادتُه إلى الصفحة
    تعني ظهورَه في مصدر HTML لكل من فتح الشاشة، وفي ذاكرة المتصفّح،
    وفي أيّ لقطةٍ للشاشة. فيُقال «محفوظ» ولا يُقال ما هو.
    """
    from utils.db import get_setting
    from utils import cloud_sync as cs
    from utils import remote_commands as _rc

    try:
        from utils.cloud_outbox import pending_count
        pending = pending_count(conn)
    except Exception:
        pending = 0

    return {
        'enabled': str(get_setting(cs.SETTING_ENABLED, '0') or '0') in ('1', 'true', 'True'),
        'url': get_setting(cs.SETTING_URL, '') or '',
        'client_id': get_setting(cs.SETTING_CLIENT, '') or '',
        'has_key': bool((get_setting(cs.SETTING_KEY, '') or '').strip()),
        'last_ok': get_setting(cs.SETTING_LAST_OK, '') or '',
        'last_error': get_setting(cs.SETTING_LAST_ERROR, '') or '',
        'last_auto': get_setting(cs.SETTING_LAST_AUTO, '') or '',
        'auto': cs.auto_status(
            str(get_setting(cs.SETTING_ENABLED, '0') or '0') in ('1', 'true', 'True'),
            get_setting(cs.SETTING_LAST_AUTO, '') or ''),
        'pending': pending,
        'remote_approval': _rc.remote_approval_enabled(),
        'commands': _rc.recent(5),
    }


def _message_gateway_state(conn):
    """حال بوّابة الرسائل — وهي تستعمل مفتاح الرفع نفسه.

    فلا حقلَ مفتاحٍ هنا: مفتاحان لخادمٍ واحد يجعل أحدَهما يُنسى
    فيتوقّف نصفُ النظام بلا سبب ظاهر.
    """
    from utils.db import get_setting
    from utils import message_outbox as mo

    try:
        pending = mo.pending_count(conn)
    except Exception:
        pending = 0

    return {
        'enabled': str(get_setting(mo.SETTING_ENABLED, '0') or '0')
                   in ('1', 'true', 'True'),
        'url': get_setting(mo.SETTING_URL, '') or '',
        'pending': pending,
        'last_ok': get_setting(mo.SETTING_LAST_OK, '') or '',
        'last_error': get_setting(mo.SETTING_LAST_ERROR, '') or '',
        'last_refusal': get_setting(mo.SETTING_REFUSED, '') or '',
    }

@main_bp.route('/settings/update', methods=['POST'])
@login_required
@require_permission('admin.settings')
def update_settings():
    conn = get_db_connection()
    sys_fields = ['app_name', 'company_name', 'currency_name', 'currency_symbol', 'currency_code',
                  'currency_position', 'company_address', 'company_phone', 'company_email']
    values = [request.form.get(k, '').strip() for k in sys_fields]
    conn.execute(
        'UPDATE system_settings SET ' + ', '.join(f'{k}=?' for k in sys_fields) +
        ', updated_at=CURRENT_TIMESTAMP WHERE id=1', values)

    ppd = request.form.get('payroll_period_start_day', '').strip()
    if ppd:
        try:
            conn.execute('UPDATE system_settings SET payroll_period_start_day = ? WHERE id = 1',
                         (max(1, min(int(ppd), 28)),))
        except ValueError:
            pass

    live_keys = ['grace_late_minutes', 'grace_early_minutes', 'early_departure_grace_minutes',
                 'weekday_ot_multiplier', 'weekend_ot_multiplier', 'holiday_ot_multiplier',
                 'overtime_round_to_minutes', 'overtime_cap_monthly_hours', 'overtime_net_of_late',
                 'rounding_display_decimals', 'daily_rate_basis',
                 'late_arrival_policy', 'early_departure_policy', 'missing_punch_policy',
                 'leave_earned_per_month', 'leave_migration_cutoff_date', 'sick_tier_year_basis', 'missing_punch_penalty_1', 'missing_punch_penalty_2', 'missing_punch_penalty_3', 'presence_missing_policy', 'presence_penalty_day_fraction', 'presence_penalty_1', 'presence_penalty_2', 'presence_penalty_3', 'presence_penalty_monthly_cap_days', 'hourly_perm_max_hours_per_day', 'hourly_perm_max_days_per_month',
                 'penalty_monthly_cap_days', 'pifss_enabled', 'pifss_employee_pct', 'pifss_employer_pct', 'pifss_salary_cap',
                 'loan_deduction_cap_pct', 'absence_deduction_base']
    for k in live_keys:
        v = request.form.get(k, '').strip()
        if v == '':
            continue
        conn.execute('INSERT INTO salary_settings_v2(setting_name, setting_value) VALUES(?, ?) '
                     'ON CONFLICT(setting_name) DO UPDATE SET setting_value=excluded.setting_value', (k, v))

    # --- وحدة المناديب: اختيارية، ومُطفأة افتراضًا ---
    # خانة اختيار غير المُعلَّمة لا تُرسَل أصلًا، فلا يُقرأ غيابها
    # «لم يتغيّر» بل «مُطفأة» — وحقلٌ مخفيّ يميّز أن النموذج أُرسل.
    if request.form.get('field_module_present'):
        from utils import field as _field
        _field.set_module_enabled(
            conn, request.form.get('field_module_enabled') in ('1', 'on', 'true'))

    # --- مصدر الخرائط: فارغ يعني OpenStreetMap الافتراضي ---
    for _k in ('map_tile_url', 'map_tile_attribution'):
        if _k in request.form:
            conn.execute(
                'INSERT INTO salary_settings_v2(setting_name, setting_value) VALUES(?, ?) '
                'ON CONFLICT(setting_name) DO UPDATE SET setting_value=excluded.setting_value',
                (_k, request.form.get(_k, '').strip()))

    # إذن الحفظ: خانةٌ غير معلَّمة لا تُرسَل، فيميّز الحقل المخفيّ أن
    # النموذج أُرسل — وإلا قُرئ غيابها «لم يتغيّر» فبقي الإذن مشتعلًا.
    if request.form.get('map_tile_form_present'):
        from utils import tiles as _tiles
        conn.execute(
            'INSERT INTO salary_settings_v2(setting_name, setting_value) VALUES(?, ?) '
            'ON CONFLICT(setting_name) DO UPDATE SET setting_value=excluded.setting_value',
            (_tiles.SETTING_CACHE,
             '1' if request.form.get('map_tile_cache_allowed') in ('1', 'on', 'true') else '0'))

    # --- الرفع السحابي ---
    # خانةٌ غير معلَّمة لا تُرسَل، فالحقل المخفيّ يميّز أن النموذج أُرسل.
    if request.form.get('cloud_sync_form_present'):
        _save_cloud_sync_form(request.form)

    # --- بوّابة الرسائل ---
    # مستقلّةٌ عن الرفع في التفعيل، ومشتركةٌ معه في المفتاح: العميلُ
    # واحدٌ عند اللوحة. ومن أراد الرسائل بلا رفعٍ يُفعّل هذه وحدها —
    # وحينها لا جدولَ موظّفين عند اللوحة، فما وجهتُه موظّفٌ يُردّ
    # بـ`no_recipient` وهو ما يظهر في «آخر رفض».
    if request.form.get('msggw_form_present'):
        from utils.db import set_setting
        from utils import message_outbox as _mo
        set_setting(_mo.SETTING_ENABLED,
                    '1' if request.form.get('msggw_enabled') in ('1', 'on', 'true') else '0')
        set_setting(_mo.SETTING_URL, request.form.get('msggw_url', '').strip())

    # --- إعدادات بصمة بوابة الموظف الذاتية (Portal Mobile Attendance) ---
    portal_enabled = '1' if request.form.get('portal_attendance_enabled') in ('1', 'on', 'true') else '0'
    geofence_enabled = '1' if request.form.get('portal_attendance_geofence_enabled') in ('1', 'on', 'true') else '0'
    comp_lat = request.form.get('company_latitude', '').strip()
    comp_lon = request.form.get('company_longitude', '').strip()
    geo_radius = request.form.get('geofence_radius_meters', '150').strip()
    cooldown = request.form.get('portal_attendance_cooldown_minutes', '5').strip()
    allowed_ips = request.form.get('portal_attendance_allowed_ips', '').strip()

    portal_dict = {
        'portal_attendance_enabled': portal_enabled,
        'portal_attendance_geofence_enabled': geofence_enabled,
        'company_latitude': comp_lat,
        'company_longitude': comp_lon,
        'geofence_radius_meters': geo_radius,
        'portal_attendance_cooldown_minutes': cooldown,
        'portal_attendance_allowed_ips': allowed_ips
    }
    for pk, pv in portal_dict.items():
        conn.execute('INSERT INTO salary_settings_v2(setting_name, setting_value) VALUES(?, ?) '
                     'ON CONFLICT(setting_name) DO UPDATE SET setting_value=excluded.setting_value', (pk, pv))

    conn.commit()
    import utils.settings_utils as _su
    _su._SETTINGS_CACHE = None
    flash(_('msg.settings_saved'), 'success')
    return redirect(url_for('main.settings'))

def _save_cloud_sync_form(form):
    """يحفظ بطاقةَ الرفع السحابيّ كما في الشاشة — من «حفظ» ومن «ارفع الآن»."""
    from utils.db import set_setting
    from utils import cloud_sync as _cs
    _enable = form.get('cloud_sync_enabled') in ('1', 'on', 'true')
    set_setting(_cs.SETTING_ENABLED, '1' if _enable else '0')
    for _field_name, _key in (('cloud_sync_url', _cs.SETTING_URL),
                              ('cloud_sync_client_id', _cs.SETTING_CLIENT)):
        set_setting(_key, form.get(_field_name, '').strip())
    # المفتاح لا يُعاد إلى الصفحة، فحقلٌ فارغ يعني «لم يُغيَّر» لا
    # «امحُه» — وإلا محا كلُّ حفظٍ للإعدادات مفتاحَ الرفع وتوقّف
    # الرفع بلا سبب ظاهر.
    _new_key = form.get('cloud_sync_api_key', '').strip()
    if _new_key:
        set_setting(_cs.SETTING_KEY, _new_key)
    from utils import remote_commands as _rc
    set_setting(_rc.SETTING_REMOTE_APPROVAL,
                '1' if form.get('remote_payroll_approval') in ('1', 'on', 'true') else '0')
    if _enable:
        _cs.wake()          # يبدأ الرفعُ التلقائيّ الآن، لا بعد نومة الخيط


@main_bp.route('/settings/cloud-sync/run', methods=['POST'])
@login_required
@require_permission('admin.settings')
def run_cloud_sync_now():
    """يرفع الآن ويقول ماذا جرى — بدل انتظار دورةٍ كلّ دقيقتين.

    ## لماذا زرّ

    من يضبط المفتاح يريد أن يعرف **الآن** أصحَّ أم لا. والخيطُ الخلفيّ
    يعمل كلّ ١٢٠ ثانية ولا يقول شيئًا في الشاشة، فكان الضبطُ تخمينًا
    ثم انتظارًا ثم تحديثَ صفحةٍ لعلّ «آخر رفعٍ ناجح» تغيّر. وأشيعُ
    الأخطاء — مفتاحٌ ناقصُ حرف، أو عنوانٌ فيه مسافة — لا يُكتشف إلا
    بمحاولةٍ حقيقيّة.

    ## ويعمل ولو كان الرفعُ مُطفأً

    فالترتيبُ الطبيعيّ: أضبط، أجرّب، ثم أُفعّل. وزرٌّ يشترط التفعيلَ
    أوّلًا يقلب الترتيب ويجعل أوّل تجربةٍ على بياناتٍ تُرفع فعلًا.
    """
    from utils import cloud_sync as _cs
    from utils.db import get_setting

    # ما كُتب في البطاقة يُحفظ أوّلًا: كان الزرّ يرفع بالمحفوظ وحده، فمن
    # كتب الوجهةَ والمفتاح وضغطه قبل «حفظ» قيل له «أكمل…» وهي مكتوبة.
    if request.form.get('cloud_sync_form_present'):
        _save_cloud_sync_form(request.form)

    conn = get_db_connection()
    try:
        res = _cs.run_once(conn=conn, force=True)
    except Exception as e:                      # noqa: BLE001
        # لا يُرمى في وجه المستخدم: زرٌّ يُسقط الصفحة أسوأ من زرٍّ
        # يقول «تعذّر».
        flash(f'تعذّر الرفع: {str(e)[:160]}', 'danger')
        return redirect(url_for('main.settings') + '#cloud-sync')

    if res.get('skipped') == 'unconfigured':
        missing = [label for label, value in (('وجهة الرفع', _cs._settings()['url']),
                                              ('مُعرِّف العميل', _cs._settings()['client_id']),
                                              ('مفتاح الرفع', _cs._settings()['api_key'])) if not value]
        flash('ناقص: ' + '، '.join(missing or ['وجهة الرفع']) + ' — اكتبه في البطاقة ثم اضغط «ارفع الآن».', 'warning')
    elif not res.get('ok'):
        flash(f"تعذّر الرفع: {res.get('error') or 'سبب غير معروف'}", 'danger')
    elif res.get('idle'):
        flash('الاتصال سليم — ولا تغييرات تنتظر الرفع.', 'success')
    else:
        flash(f"رُفع {res.get('sent', 0)} سجلًّا، وحُذف {res.get('deleted', 0)}، "
              f"وبقي {res.get('pending', 0)}.", 'success')
    # الزرُّ يعمل والرفعُ مُطفأ (عن قصد: جرّب ثم فعّل). لكنّ من رأى الزرَّ ينجح
    # يظنّ الرفعَ يعمل وحده — فيُقال له صراحةً إنه لن يعمل حتى يُفعَّل.
    if res.get('ok') and str(get_setting(_cs.SETTING_ENABLED, '0') or '0') not in ('1', 'true', 'True'):
        flash('تنبيه: الرفع التلقائي مُطفأ — «ارفع الآن» يرفع مرةً واحدة فقط. '
              'علّم «تفعيل رفع البيانات» ثم احفظ، ليرفع البرنامج وحده كل دقيقتين.', 'warning')
    elif res.get('ok') and _cs.has_backlog(res):
        _cs.wake()
    # وطلباتُ بوّابة الشركة الآن (تجهيزُ كشف، اعتمادُه، مزامنةُ الأجهزة) — لا بعد دورة.
    if res.get('ok'):
        try:
            from utils import remote_commands
            got = remote_commands.poll(conn, force=True)
            if got.get('received'):
                flash(f"واستُلم {got['received']} طلب من بوّابة الشركة — يُنفَّذ الآن، "
                      f"ونتيجته تظهر في البوّابة خلال دقيقتين.", 'info')
        except Exception as e:                  # noqa: BLE001
            print(f'[cloud] تعذّر سؤالُ البوّابة عن الطلبات: {e}')
    return redirect(url_for('main.settings') + '#cloud-sync')


@main_bp.route('/settings/message-gateway/run', methods=['POST'])
@login_required
@require_permission('admin.settings')
def run_message_gateway_now():
    """يصرّف صندوق الأحداث الآن. المنطقُ نفسُه — انظر أعلاه."""
    from utils import message_outbox as _mo

    conn = get_db_connection()
    try:
        res = _mo.run_once(conn=conn, force=True)
    except Exception as e:                      # noqa: BLE001
        flash(f'تعذّر الإرسال: {str(e)[:160]}', 'danger')
        return redirect(url_for('main.settings') + '#msg-gateway')

    if res.get('skipped') == 'unconfigured':
        flash('أكمل إعداد الرفع السحابي أولًا — البوّابة تستعمل مفتاحه.', 'warning')
    elif not res.get('ok'):
        flash(f"تعذّر الإرسال: {res.get('error') or 'سبب غير معروف'}", 'danger')
    elif res.get('idle'):
        flash('الاتصال سليم — ولا أحداث تنتظر الإرسال.', 'success')
    else:
        msg = f"رُفع {res.get('sent', 0)} حدثًا"
        if res.get('expired'):
            msg += f"، وأُسقط {res.get('expired')} لانتهاء عمره"
        if res.get('refusals'):
            msg += f". ورُفض: {' · '.join(res['refusals'][:3])}"
        flash(msg + '.', 'success')
    return redirect(url_for('main.settings') + '#msg-gateway')


# ==============================================================
# معالج التهيئة السريعة الشامل للشركة (Setup Wizard)
# ==============================================================
@main_bp.route('/setup-wizard')
@login_required
@require_permission('admin.settings')
def setup_wizard():
    from utils.db import set_setting
    from utils.settings_utils import get_salary_settings_v2
    
    # Handle user opting to skip the wizard directly
    if request.args.get('skip') == '1':
        set_setting('setup_wizard_completed', '1')
        flash('تم تخطي المعالج، يمكنك دائماً تعديل الإعدادات من صفحة الإعدادات العامة.', 'info')
        return redirect(url_for('main.index'))

    conn = get_db_connection()
    settings_data = get_system_settings() or {}
    sal = get_salary_settings_v2(conn)
    return render_template('setup_wizard.html', settings=settings_data, sal=sal)

@main_bp.route('/setup-wizard/save', methods=['POST'])
@login_required
@require_permission('admin.settings')
def setup_wizard_save():
    from utils.db import set_setting
    conn = get_db_connection()
    f = request.form

    # 1. Company Identity & Schedule in system_settings
    sys_fields = [
        'company_name', 'company_phone', 'company_email', 'company_address',
        'currency_name', 'currency_symbol', 'currency_code', 'currency_position',
        'working_hours_per_day', 'weekend_days', 'work_start_time', 'work_end_time'
    ]
    for k in sys_fields:
        v = f.get(k, '').strip()
        if v:
            conn.execute(f'UPDATE system_settings SET {k}=? WHERE id=1', (v,))

    ppd = f.get('payroll_period_start_day', '').strip()
    if ppd:
        try:
            conn.execute('UPDATE system_settings SET payroll_period_start_day = ? WHERE id = 1',
                         (max(1, min(int(ppd), 28)),))
        except ValueError:
            pass

    # 2. Salary, Overtime, Penalties, & Policies (salary_settings_v2)
    policy_keys = [
        'grace_late_minutes', 'grace_early_minutes',
        'late_arrival_policy', 'early_departure_policy',
        'missing_punch_policy', 'missing_punch_penalty_1', 'missing_punch_penalty_2', 'missing_punch_penalty_3',
        'presence_missing_policy', 'presence_penalty_day_fraction', 'presence_penalty_1', 'presence_penalty_2', 'presence_penalty_3', 'presence_penalty_monthly_cap_days',
        'hourly_perm_max_hours_per_day', 'hourly_perm_max_days_per_month',
        'weekday_ot_multiplier', 'weekend_ot_multiplier', 'holiday_ot_multiplier', 'overtime_cap_monthly_hours',
        'daily_rate_basis', 'leave_earned_per_month', 'penalty_monthly_cap_days'
    ]
    for pk in policy_keys:
        val = f.get(pk, '').strip()
        if val != '':
            conn.execute('''
                INSERT INTO salary_settings_v2 (setting_name, setting_value)
                VALUES (?, ?)
                ON CONFLICT(setting_name) DO UPDATE SET setting_value=excluded.setting_value
            ''', (pk, val))

    # 3. Mobile GPS Geofence Settings
    portal_enabled = '1' if f.get('portal_attendance_enabled') in ('1', 'on', 'true') else '0'
    geofence_enabled = '1' if f.get('portal_attendance_geofence_enabled') in ('1', 'on', 'true') else '0'
    comp_lat = f.get('company_latitude', '').strip()
    comp_lon = f.get('company_longitude', '').strip()
    geo_radius = f.get('geofence_radius_meters', '150').strip()

    portal_dict = {
        'portal_attendance_enabled': portal_enabled,
        'portal_attendance_geofence_enabled': geofence_enabled,
        'company_latitude': comp_lat,
        'company_longitude': comp_lon,
        'geofence_radius_meters': geo_radius
    }
    for gk, gv in portal_dict.items():
        conn.execute('''
            INSERT INTO salary_settings_v2 (setting_name, setting_value)
            VALUES (?, ?)
            ON CONFLICT(setting_name) DO UPDATE SET setting_value=excluded.setting_value
        ''', (gk, gv))

    # 4. Optional Admin Password Update
    new_pw = f.get('new_admin_password', '').strip()
    if new_pw and len(new_pw) >= 4:
        from werkzeug.security import generate_password_hash
        hashed = generate_password_hash(new_pw)
        curr_user_id = session.get('user_id')
        if curr_user_id:
            conn.execute('UPDATE users SET password = ? WHERE id = ?', (hashed, curr_user_id))

    # 5. Mark Setup Wizard as Completed
    conn.commit()
    set_setting('setup_wizard_completed', '1')

    import utils.settings_utils as _su
    _su._SETTINGS_CACHE = None

    flash('تهانينا! تم ضبط إعدادات الشركة ولائحة الجزاءات والسياسات بنجاح. النظام جاهز للعمل الآن.', 'success')
    return redirect(url_for('main.index'))

@main_bp.route('/license', methods=['GET', 'POST'])
def license_page():
    if request.method == 'POST':
        req_type = request.form.get('type')
        
        if req_type == 'logout':
            from utils.license import logout_license
            logout_license()
            flash(gettext('x.f_logout_deactivated'), 'success')
            return redirect(url_for('main.license_page'))

        if req_type == 'refresh':
            # «حدّث من onz.one الآن»: الفحص كل ساعة، فتعديلٌ في اللوحة (حدّ الأجهزة،
            # التاريخ، الخطّة) كان يستنّى لحد ساعة. ده بيسأل اللوحة دلوقتي.
            from utils.license import refresh_license_now
            ok, msg = refresh_license_now()
            flash(('حُدّث الترخيص من onz.one' if ok else 'تعذّر تحديث الترخيص الآن') + f' — {msg}',
                  'success' if ok else 'error')
            return redirect(url_for('main.license_page'))

        if req_type == 'login':
            # Activation by Login
            username = request.form.get('username')
            password = request.form.get('password')
            
            from utils.license import activate_license_by_login
            ok, msg = activate_license_by_login(username, password)
            
            if ok:
                flash(_('msg.license_activated'), 'success')
                from utils.db import get_setting
                if get_setting('setup_wizard_completed', '0') != '1':
                    return redirect(url_for('main.setup_wizard'))
                return redirect(url_for('main.index'))
            else:
                flash(_('error.license_activation_failed') + f': {msg}', 'error')
                
        else:
            # Manual Key Activation
            key = request.form.get('license_key', '').strip()
            from utils.license import verify_license_full_flow
            # Unpack safely (ok, msg)
            res = verify_license_full_flow(key)
            ok = res[0]
            msg = res[1] if len(res) > 1 else "Unknown"
            
            if ok:
                save_license_key(key)
                # إبطال صريح قبل التوجيه: الحارس في before_request يقرأ
                # الكاش، فبدونه يرى النتيجة السابقة ويعيد التوجيه إلى هذه
                # الصفحة نفسها.
                try:
                    from utils.license import invalidate_license_cache
                    invalidate_license_cache()
                except Exception:
                    pass
                flash(_('msg.license_activated'), 'success')
                from utils.db import get_setting
                if get_setting('setup_wizard_completed', '0') != '1':
                    return redirect(url_for('main.setup_wizard'))
                return redirect(url_for('main.index'))
            else:
                flash(_('error.license_activation_failed') + f': {msg}', 'error')
    
    info = get_current_license_info()
    # عددُ الموظفين النشطين من حدّ الاشتراك — ليرى العميلُ أين هو قبل أن يُمنع.
    emp_usage = None
    try:
        from utils.plan_limits import usage
        emp_usage = usage(get_db_connection())
    except Exception as e:
        print(f"[limits] {e}")
    return render_template('license.html', info=info, emp_usage=emp_usage)

# نقاط النهاية API
@main_bp.route('/api/stats')
@login_required
def api_stats():
    conn = get_db_connection()
    
    # إحصائيات سريعة
    total_employees = conn.execute('SELECT COUNT(*) as count FROM employees').fetchone()['count']
    total_salaries = conn.execute('SELECT COUNT(*) as count FROM salaries').fetchone()['count']
    pending_leaves = conn.execute('SELECT COUNT(*) as count FROM leave_requests WHERE status = "pending"').fetchone()['count']
    total_documents = conn.execute('SELECT COUNT(*) as count FROM documents').fetchone()['count']
    
    # إجمالي الرواتب
    # لمن له عرض الرواتب فقط: الرئيسية تُفتح لكل مستخدم داخل.
    from utils.rbac import RBACService
    total_salary_amount = None
    if RBACService.has_permission(session.get('user_id'), 'salary.view'):
        total_salary_amount = conn.execute('SELECT SUM(net_salary) as total FROM salaries').fetchone()['total'] or 0
    
    # عدد الموظفين حسب القسم
    dept_stats = conn.execute('''
        SELECT department, COUNT(*) as count 
        FROM employees 
        GROUP BY department
    ''').fetchall()
    
    pass # conn.close() removed to prevent leak in Flask g
    
    return jsonify({
        'total_employees': total_employees,
        'total_salaries': total_salaries,
        'pending_leaves': pending_leaves,
        'total_documents': total_documents,
        'total_salary_amount': total_salary_amount,
        'department_stats': [dict(row) for row in dept_stats]
    })

@main_bp.route('/api/recent-activities')
@login_required
def api_recent_activities():
    conn = get_db_connection()
    
    # آخر الموظفين المضافين
    recent_employees = conn.execute('''
        SELECT name, arabic_name, employee_number, department, created_at 
        FROM employees 
        ORDER BY created_at DESC 
        LIMIT 5
    ''').fetchall()
    
    # آخر الرواتب المسجلة
    recent_salaries = conn.execute('''
        SELECT s.month, s.year, s.net_salary, e.name, e.arabic_name 
        FROM salaries s 
        JOIN employees e ON s.employee_id = e.id 
        ORDER BY s.id DESC 
        LIMIT 5
    ''').fetchall()
    
    # آخر طلبات الإجازات
    recent_leaves = conn.execute('''
        SELECT lr.start_date, lr.days_count, lr.status, e.name, e.arabic_name, lt.name as leave_type 
        FROM leave_requests lr 
        JOIN employees e ON lr.employee_id = e.id 
        JOIN leave_types lt ON lr.leave_type_id = lt.id 
        ORDER BY lr.created_at DESC 
        LIMIT 5
    ''').fetchall()
    
    pass # conn.close() removed to prevent leak in Flask g
    
    return jsonify({
        'recent_employees': [dict(row) for row in recent_employees],
        'recent_salaries': [dict(row) for row in recent_salaries],
        'recent_leaves': [dict(row) for row in recent_leaves]
    })


@main_bp.route('/api/dashboard/analytics')
@login_required
def api_dashboard_analytics():
    """Dashboard analytics drawn from the authoritative sources.

    Deliberately NOT from the legacy `salaries` table: disbursement truth
    lives in the payroll ledger, and headcount must exclude staff whose
    service has ended — otherwise the dashboard reports money that was never
    paid and people who no longer work here.
    """
    from utils.payroll_engine import resolve_period
    conn = get_db_connection()
    now = datetime.now()

    # ---- headcount ----
    head = conn.execute("""
        SELECT
          SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END) AS active,
          SUM(CASE WHEN is_active = 0 THEN 1 ELSE 0 END) AS ended,
          COUNT(*) AS total
        FROM employees""").fetchone()

    joined_12m = conn.execute("""
        SELECT COUNT(*) AS n FROM employees
        WHERE DATE(hire_date) >= DATE('now', '-12 months')""").fetchone()['n']
    left_12m = conn.execute("""
        SELECT COUNT(*) AS n FROM employees
        WHERE end_of_service_date IS NOT NULL
          AND DATE(end_of_service_date) >= DATE('now', '-12 months')""").fetchone()['n']

    by_dept = [dict(r) for r in conn.execute("""
        SELECT COALESCE(NULLIF(TRIM(department), ''), '—') AS label,
               COUNT(*) AS value
        FROM employees WHERE is_active = 1
        GROUP BY label ORDER BY value DESC""").fetchall()]

    by_nat = [dict(r) for r in conn.execute("""
        SELECT COALESCE(NULLIF(TRIM(nationality), ''), '—') AS label,
               COUNT(*) AS value
        FROM employees WHERE is_active = 1
        GROUP BY label ORDER BY value DESC LIMIT 8""").fetchall()]

    # Service-length bands say more about retention than an average does.
    bands = [('< 1', 0, 1), ('1-3', 1, 3), ('3-5', 3, 5),
             ('5-10', 5, 10), ('10+', 10, 100)]
    tenure = []
    for label, lo, hi in bands:
        n = conn.execute("""
            SELECT COUNT(*) AS n FROM employees
            WHERE is_active = 1 AND hire_date IS NOT NULL
              AND (JULIANDAY('now') - JULIANDAY(hire_date)) / 365.0 >= ?
              AND (JULIANDAY('now') - JULIANDAY(hire_date)) / 365.0 < ?""",
            (lo, hi)).fetchone()['n']
        tenure.append({'label': label, 'value': n})

    # ---- payroll trend: ledger postings only (what was actually disbursed) ----
    trend = []
    for p in conn.execute("""
            SELECT month, year, MAX(id) AS pid
            FROM payroll_ledger_postings
            GROUP BY year, month ORDER BY year DESC, month DESC LIMIT 12""").fetchall():
        row = conn.execute("""SELECT total_net, total_basic, total_allowances,
                                     total_deductions, employees_count
                              FROM payroll_ledger_postings WHERE id = ?""",
                           (p['pid'],)).fetchone()
        trend.append({'label': f"{p['month']:02d}/{p['year']}",
                      'month': p['month'], 'year': p['year'],
                      'net': row['total_net'] or 0,
                      'basic': row['total_basic'] or 0,
                      'allowances': row['total_allowances'] or 0,
                      'deductions': row['total_deductions'] or 0,
                      'employees': row['employees_count'] or 0})
    trend.reverse()

    # ---- attendance today ----
    today = now.strftime('%Y-%m-%d')
    present_today = conn.execute("""
        SELECT COUNT(DISTINCT employee_id) AS n FROM attendance_records
        WHERE DATE(check_time) = ?""", (today,)).fetchone()['n']
    on_leave_today = conn.execute("""
        SELECT COUNT(DISTINCT lr.employee_id) AS n FROM leave_requests lr
        WHERE lr.status = 'approved' AND COALESCE(lr.is_deleted, 0) = 0
          AND ? BETWEEN DATE(lr.start_date) AND DATE(lr.end_date)""",
        (today,)).fetchone()['n']

    # ---- open items needing attention ----
    pending_leaves = conn.execute(
        "SELECT COUNT(*) AS n FROM leave_requests WHERE status = 'pending' "
        "AND COALESCE(is_deleted, 0) = 0").fetchone()['n']
    active_loans = conn.execute("""
        SELECT COUNT(*) AS n,
               COALESCE(SUM(l.principal), 0)
               - COALESCE((SELECT SUM(p.amount) FROM loan_payments p
                           JOIN employee_loans l2 ON l2.id = p.loan_id
                           WHERE l2.status = 'active'), 0) AS outstanding
        FROM employee_loans l WHERE l.status = 'active'""").fetchone()

    ps, pe = resolve_period(conn, now.month, now.year)
    current_run = conn.execute(
        'SELECT status FROM payroll_runs WHERE month = ? AND year = ?',
        (now.month, now.year)).fetchone()

    return jsonify({
        'success': True,
        'headcount': {'active': head['active'] or 0,
                      'ended': head['ended'] or 0,
                      'total': head['total'] or 0,
                      'joined_12m': joined_12m, 'left_12m': left_12m},
        'today': {'present': present_today, 'on_leave': on_leave_today,
                  'date': today},
        'open_items': {'pending_leaves': pending_leaves,
                       'active_loans': active_loans['n'] or 0,
                       'loans_outstanding': round(active_loans['outstanding'] or 0, 3)},
        'current_period': {'month': now.month, 'year': now.year,
                           'start': ps.isoformat(), 'end': pe.isoformat(),
                           'status': (current_run['status'] if current_run else None)},
        'charts': {'by_department': by_dept, 'by_nationality': by_nat,
                   'tenure': tenure, 'payroll_trend': trend},
    })


@main_bp.route('/api/license/unbind', methods=['POST'])
@login_required
@require_permission('admin.settings')
def unbind_license_hwid():
    """فكّ ارتباط التركيب بالجهاز.

    يلزم عند نقل النظام إلى خادم جديد: الرخصة مربوطة بمعرّف التركيب، وبعد
    النقل يبقى المعرّف القديم في رخصة لا تطابق التركيب الجديد فيتوقّف عميل
    شرعيّ وهو دافع. الفكّ يولّد معرّفًا جديدًا ليُصدَر عليه ترخيص جديد.

    العملية مسجَّلة لأنها قد تُستعمل للالتفاف على الربط: من يفكّ ثم يفعّل
    على خادم آخر ينتج تركيبين. الكشف على الخادم لا هنا — لكن لا بدّ من
    أثر.
    """
    from utils.system_id import reset_system_hwid, get_system_hwid
    old = None
    try:
        old = get_system_hwid()
    except Exception:
        pass
    ok = reset_system_hwid()
    new = None
    try:
        new = get_system_hwid()
    except Exception:
        pass
    try:
        conn = get_db_connection()
        conn.execute(
            "INSERT INTO employee_audit_log "
            "(employee_id, field, old_value, new_value, category, source, "
            " note, changed_by) VALUES (0, 'license_hwid', ?, ?, 'status', "
            "'license_unbind', ?, ?)",
            ((old or '')[:16], (new or '')[:16],
             'فكّ ارتباط الترخيص بالجهاز', session.get('user_id')))
        conn.commit()
    except Exception as e:
        print(f'unbind audit failed: {e}')
    return jsonify({'success': bool(ok), 'new_hwid': new})


@main_bp.route('/api/license/state')
@login_required
def license_state_api():
    """حالة الرخصة ومعرّف التركيب — للعرض والدعم الفني."""
    from utils.license import get_license_state
    from utils.system_id import get_system_hwid, get_hardware_fingerprint
    st = get_license_state()
    try:
        st['hwid'] = get_system_hwid()
        # بصمة العتاد تُعرض للتشخيص فقط: تتغيّر مع إعادة بناء الحاوية،
        # ولذلك لم تعد أساس الربط.
        st['hardware_fingerprint'] = get_hardware_fingerprint()
    except Exception:
        pass
    return jsonify(st)


@main_bp.route('/api/version')
@login_required
def version_api():
    """معلومات الإصدار — للدعم الفني ولفحص التحديث."""
    from utils.version_info import version_info
    return jsonify(version_info())


@main_bp.route('/alerts')
@login_required
@require_any_permission('attendance.devices', 'employee.edit', 'employee.view', 'page.eos',
                        'admin.settings', 'attendance.view')
def alerts_center():
    """مركز الإشعارات: كل التنبيهات في صفحة واحدة، حسب صلاحيات المستخدم (utils/alerts_center)."""
    from utils import alerts_center as ac
    from utils.rbac import RBACService
    conn = get_db_connection()
    perms = RBACService.user_permissions_cached(session['user_id'])
    sections = ac.collect(conn, lambda p: p in perms, session['user_id'])
    conn.commit()
    total = sum(len(s['items']) for s in sections if s['key'] != 'mine')
    return render_template('alerts_center.html', sections=sections, total=total)


@main_bp.route('/api/alerts/count')
@login_required
def alerts_center_count():
    """عدد التنبيهات للجرس العام في الشريط العلوي."""
    from utils import alerts_center as ac
    from utils.rbac import RBACService
    conn = get_db_connection()
    perms = RBACService.user_permissions_cached(session['user_id'])
    sections = ac.collect(conn, lambda p: p in perms, session['user_id'])
    conn.commit()
    urgent = sum(1 for s in sections if s['key'] != 'mine' for i in s['items'] if i['severity'] == 'danger')
    total = sum(len(s['items']) for s in sections if s['key'] != 'mine')
    return jsonify({'success': True, 'total': total, 'urgent': urgent})
