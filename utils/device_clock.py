# -*- coding: utf-8 -*-
"""ساعة أجهزة ADMS: إيه اللي بنبعته لها، وقد إيه متقدّمة أو متأخّرة.

## المشكلة (أكتوبر 2026، جهاز AJE1262000048)

أمر الضبط `SET OPTIONS DateTime=<ثواني>` كان بيبعت `datetime.now().timestamp()`، وده توقيت غرينتش
محسوب من منطقة ويندوز. والجهاز بيضيف عليه المنطقة الزمنية **اللي جوه الجهاز نفسه**. فلو الجهاز بيضيف
مقدار غير اللي متوقّع (+4، أو توقيت صيفي في الفيرموير)، ساعته بتطلع ساعة قدّام، وكل بصماته بتتسجّل
بساعة زيادة — حتى والسيرفر وويندوز متظبطين.

## الحل

إعداد «المنطقة الزمنية» (`device_tz_offset_minutes`، الافتراضي منطقة الشركة = +3 للكويت) — وهو توقيت
الشركة، مش حاجة بنلفّ بيها على جهاز.
الرقم المبعوث = **الساعة الظاهرة على السيرفر** − المنطقة − **تعويض الجهاز**. فالجهاز بيطلع بنفس ساعة
السيرفر، مستقلًّا عن إعداد ويندوز.

**تعويض كل جهاز لوحده (تلقائي):** جهاز فيرمويره بيضيف أكتر من المتوقّع (توقيت صيفي مثلًا) بيفضل ساعة
قدّام بعد كل ضبط. فلو جه منه حدث «في المستقبل» **بعد** ضبط وقت أكّده الجهاز (فمش ضبط يدوي)، الفرق
يتحفظ تعويضًا للجهاز ده بس (`clock_correction_seconds`) ويتبعتله ضبط جديد على طول. الإعداد يفضل +3،
والأجهزة السليمة ما تتأثرش.

ومع كل حدث لحظي بيبعته الجهاز (بصمة/عملية) بنقيس الفرق بين وقت الحدث ووقت وصوله. حدث «في المستقبل»
= ساعة الجهاز متقدّمة أكيد (مفيش حدث بيحصل قبل ما يحصل)، فبيتسجّل ويظهر في الإعدادات.
"""
import calendar
import re
from datetime import datetime, timedelta

SETTING = 'device_tz_offset_minutes'
SKEW_MIN_SECONDS = 120          # أقل من دقيقتين = تأخير شبكة/تقريب، مش ساعة غلط
_DT = re.compile(r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})')


def company_offset_minutes(conn=None):
    """منطقة الشركة (system_settings.timezone، الافتراضي Asia/Kuwait) بالدقائق في اللحظة دي."""
    tz = 'Asia/Kuwait'
    try:
        if conn is None:
            from utils.db import get_db_connection
            conn = get_db_connection()
        r = conn.execute('SELECT timezone FROM system_settings LIMIT 1').fetchone()
        if r and r[0]:
            tz = r[0]
    except Exception:
        pass
    try:
        from zoneinfo import ZoneInfo
        off = datetime.now(ZoneInfo(tz)).utcoffset()
        return int(off.total_seconds() // 60)
    except Exception:
        return 180


def offset_minutes(conn=None):
    """المنطقة الزمنية المتظبطة على الأجهزة (دقائق شرق غرينتش)."""
    try:
        from utils.db import get_setting
        raw = get_setting(SETTING, '')
        if raw not in (None, ''):
            v = int(float(raw))
            if -14 * 60 <= v <= 14 * 60:
                return v
    except Exception:
        pass
    return company_offset_minutes(conn)


def correction_seconds(conn, device_id):
    if not device_id:
        return 0
    try:
        ensure_schema(conn)
        r = conn.execute('SELECT clock_correction_seconds FROM fingerprint_devices WHERE id = ?',
                         (device_id,)).fetchone()
        return int(r[0] or 0) if r else 0
    except Exception:
        return 0


def manual_minutes(conn, device_id):
    """تعديل الوقت لهذا الجهاز (دقائق) — يحدده المسؤول من الإعدادات لجهاز ساعته متقدّمة أو متأخّرة بقدر ثابت
    (مثل جهاز منطقته الداخلية GMT+8: −300). يُطرح من الوقت المرسَل إليه في الطريقتين."""
    if not device_id:
        return 0
    try:
        ensure_schema(conn)
        r = conn.execute('SELECT clock_manual_offset_minutes FROM fingerprint_devices WHERE id = ?',
                         (device_id,)).fetchone()
        return int(r[0] or 0) if r else 0
    except Exception:
        return 0


def set_manual(conn, device_id, minutes):
    minutes = int(minutes)
    if not -14 * 60 <= minutes <= 14 * 60:
        raise ValueError('bad offset')
    ensure_schema(conn)
    conn.execute('UPDATE fingerprint_devices SET clock_manual_offset_minutes = ?, clock_correction_seconds = 0, '
                 'clock_skew_seconds = NULL WHERE id = ?', (minutes, device_id))
    conn.commit()


def suggested_manual(conn, device_id):
    """التعديل المقترح من الفرق المقاس: التعديل الحالي ناقص الفرق، مقرّبًا لأقرب ربع ساعة."""
    ensure_schema(conn)
    r = conn.execute('SELECT clock_skew_seconds, clock_manual_offset_minutes FROM fingerprint_devices WHERE id = ?',
                     (device_id,)).fetchone()
    if not r or r[0] is None or abs(r[0]) <= SKEW_MIN_SECONDS:
        return None
    return int(r[1] or 0) - int(round(r[0] / 60 / 15.0) * 15)


def device_epoch(now=None, offset=None, device_id=None, conn=None):
    """الرقم اللي بيتبعت في `SET OPTIONS DateTime=` — بحيث ساعة الجهاز = ساعة السيرفر الظاهرة."""
    now = now or datetime.now()
    offset = offset_minutes(conn) if offset is None else offset
    corr = 0
    if device_id:
        if conn is None:
            from utils.db import get_db_connection
            conn = get_db_connection()
        corr = correction_seconds(conn, device_id) - manual_minutes(conn, device_id) * 60
    return calendar.timegm(now.timetuple()) - offset * 60 - corr


def manual_label(minutes):
    """«بدون» أو «−5 ساعات» أو «+1:30»."""
    m = int(minutes or 0)
    if m == 0:
        return 'بدون تعديل'
    sign = '+' if m > 0 else '−'
    h, mm = divmod(abs(m), 60)
    return f'{sign}{h}:{mm:02d} ساعة' if mm else f'{sign}{h} ساعة'


def label(minutes):
    sign = '+' if minutes >= 0 else '-'
    m = abs(int(minutes))
    return f'GMT{sign}{m // 60}' + (f':{m % 60:02d}' if m % 60 else '')


# ------------------------------------------------------------ قياس فرق الساعة

def ensure_schema(conn):
    cols = {r[1] for r in conn.execute('PRAGMA table_info(fingerprint_devices)')}
    for c, t in (('clock_skew_seconds', 'INTEGER'), ('clock_checked_at', 'TEXT'),
                 ('clock_correction_seconds', 'INTEGER DEFAULT 0'), ('clock_ntp_at', 'TEXT'),
                 ('clock_rtdata_at', 'TEXT'), ('clock_manual_offset_minutes', 'INTEGER DEFAULT 0'),
                 ('clock_mode', "TEXT DEFAULT 'auto'"), ('device_model', 'TEXT'), ('device_firmware', 'TEXT')):
        if c not in cols:
            conn.execute(f'ALTER TABLE fingerprint_devices ADD COLUMN {c} {t}')


def record_skew(conn, device_id, raw_body, now=None):
    """من سطور ATTLOG/OPERLOG اللي لسه واصلة: أحدث وقت فيها ناقص وقت الوصول.

    بيتسجّل بس لو الحدث «في المستقبل» بأكتر من دقيقتين (ساعة الجهاز متقدّمة أكيد)، أو بيتصفّر لو
    الحدث لحظي ومظبوط (آخر حدث خلال دقيقتين). البصمات القديمة المتأخرة في الرفع ما بتأثرش. لا يرمي.
    """
    if not device_id or not raw_body:
        return None
    try:
        times = [datetime.strptime(t, '%Y-%m-%d %H:%M:%S') for t in _DT.findall(raw_body)]
        if not times:
            return None
        now = now or datetime.now()
        skew = int((max(times) - now).total_seconds())
        if skew > SKEW_MIN_SECONDS:
            value = skew
        elif abs(skew) <= SKEW_MIN_SECONDS:
            value = 0
        else:
            return None                  # رفع متأخر لبصمات قديمة — مش مقياس للساعة
        ensure_schema(conn)
        conn.execute('UPDATE fingerprint_devices SET clock_skew_seconds = ?, clock_checked_at = ? WHERE id = ?',
                     (value, now.strftime('%Y-%m-%d %H:%M:%S'), device_id))
        if value and sends_set_time(conn, device_id) is not False:
            learn_correction(conn, device_id, value)
        return value
    except Exception:
        return None


STEP = 900                      # التعويض بخطوات ربع ساعة (المناطق والتوقيت الصيفي كلها مضاعفاتها)
MAX_CORRECTION = 3 * 3600       # سقف: أكتر من كده يبقى حاجة تانية غلط، مش فيرموير بيزوّد ساعة
# ملحوظة: «OPLOG 108 … NTPService» معناه «إعداد NTP اتغيّر على الجهاز» مش «NTP شغّال» — جهاز
# AJE1262000033 بعته وNTP مقفول عليه (والمنطقة +3 والتوقيت الصيفي مقفول). فمش بنبني عليه حاجة.


def learn_correction(conn, device_id, skew):
    """الجهاز متقدّم بعد ضبطٍ أكّده ← الفرق تعويضٌ له، وضبطٌ جديد على طول. يُرجع التعويض الجديد أو None.

    مش بيتعلّم لو: مفيش ضبط وقت اتأكّد خلال ٢٤ ساعة (يبقى الفرق ممكن ضبط يدوي)، أو فيه ضبط لسه
    منتظر (التعويض اللي قبله لسه ما اتطبّقش).
    """
    step = int(round(skew / STEP)) * STEP
    if not step:
        return None
    confirmed = conn.execute(
        "SELECT 1 FROM adms_commands WHERE device_id = ? AND command_type = 'SET TIME' AND status = 'OK' "
        "AND updated_at >= datetime('now', '-1 day')", (device_id,)).fetchone()
    pending = conn.execute(
        "SELECT 1 FROM adms_commands WHERE device_id = ? AND command_type = 'SET TIME' "
        "AND status IN ('PENDING', 'SENT') AND created_at >= datetime('now', '-1 day')", (device_id,)).fetchone()
    if not confirmed or pending:
        return None
    current = correction_seconds(conn, device_id)
    if current:
        # بيتعلّم مرّة واحدة: لو بعد التعويض لسه فيه فرق (حد ظبطها بإيده، أو NTP)، بيظهر بس ومايتراكمش.
        # «إلغاء التعويض» من الإعدادات بيرجّعه يتعلّم من الأوّل.
        return None
    new = current + step
    if abs(new) > MAX_CORRECTION:
        return None
    conn.execute('UPDATE fingerprint_devices SET clock_correction_seconds = ? WHERE id = ?', (new, device_id))
    import json
    conn.execute("INSERT INTO adms_commands (device_id, command_type, payload, status) VALUES (?, 'SET TIME', ?, 'PENDING')",
                 (device_id, json.dumps(datetime.now().strftime('%Y-%m-%d %H:%M:%S'))))
    return new


def reset_correction(conn, device_id=None):
    ensure_schema(conn)
    if device_id:
        conn.execute('UPDATE fingerprint_devices SET clock_correction_seconds = 0 WHERE id = ?', (device_id,))
    else:
        conn.execute('UPDATE fingerprint_devices SET clock_correction_seconds = 0')
    conn.commit()


def correction_label(seconds):
    if not seconds:
        return '—'
    m = round(abs(seconds) / 60)
    h, mm = divmod(m, 60)
    span = (f'{h} ساعة' + (f' و{mm} دقيقة' if mm else '')) if h else f'{m} دقيقة'
    return ('−' if seconds > 0 else '+') + span


def skew_label(seconds):
    if seconds is None:
        return '—'
    if abs(seconds) <= SKEW_MIN_SECONDS:
        return 'مضبوط'
    m = round(abs(seconds) / 60)
    h, mm = divmod(m, 60)
    span = (f'{h} ساعة' + (f' و{mm} دقيقة' if mm else '')) if h else f'{m} دقيقة'
    return ('متقدّم ' if seconds > 0 else 'متأخر ') + span


# ------------------------------------------------------------ الجهاز بيسأل عن الوقت (Push 3.x)
#
# الأجهزة الأحدث (SpeedFace-V5L، PushVersion 3.1.6) بتسأل السيرفر بنفسها:
#     GET /iclock/rtdata?SN=…&type=time
# والسيرفر بيرد بالوقت **ومعاه منطقته صراحة**:
#     DateTime=<ثواني UTC>,ServerTZ=+0300
# فمفيش تخمين: الجهاز عارف الوقت وعارف المنطقة. وكان البرنامج معندوش الصفحة دي (404)، وبيبعت
# بدلها `SET OPTIONS DateTime=…` اللي الفيرموير ده بيفسّره بساعة زيادة — السجلّ (2026-10-11 16:26)
# بيّن الجهاز مظبوط ثم استلم الأمر وقفز ساعة في ٢٠ ثانية من غير ما حد يلمسه.
# فالجهاز اللي بيسأل بالطريقة دي **مابيتبعتلوش الأمر القديم خالص**.

RTDATA_DAYS = 7


def server_epoch(now=None, conn=None, device_id=None):
    """ثواني UTC من ساعة السيرفر الظاهرة ومنطقة الشركة، زائد «تعديل الوقت لهذا الجهاز» لو المسؤول حدّده."""
    now = now or datetime.now()
    manual = manual_minutes(conn, device_id) if (device_id and conn is not None) else 0
    return calendar.timegm(now.timetuple()) - offset_minutes(conn) * 60 + manual * 60


def server_tz(conn=None):
    """«+0300» — صيغة ServerTZ."""
    m = offset_minutes(conn)
    sign = '+' if m >= 0 else '-'
    return f'{sign}{abs(m) // 60:02d}{abs(m) % 60:02d}'


def time_reply(now=None, conn=None, device_id=None):
    return f'DateTime={server_epoch(now, conn, device_id)},ServerTZ={server_tz(conn)}'


def mark_rtdata(conn, device_id, now=None):
    if not device_id:
        return
    ensure_schema(conn)
    conn.execute('UPDATE fingerprint_devices SET clock_rtdata_at = ?, clock_correction_seconds = 0 WHERE id = ?',
                 ((now or datetime.now()).strftime('%Y-%m-%d %H:%M:%S'), device_id))
    conn.commit()


def uses_rtdata(conn, device_id):
    """الجهاز سأل عن الوقت بنفسه خلال آخر ٧ أيام؟ (يبقى الأمر القديم مايتبعتلوش)."""
    if not device_id:
        return False
    try:
        ensure_schema(conn)
        r = conn.execute("SELECT 1 FROM fingerprint_devices WHERE id = ? AND clock_rtdata_at >= ?",
                         (device_id, (datetime.now() - timedelta(days=RTDATA_DAYS)).strftime('%Y-%m-%d %H:%M:%S'))
                         ).fetchone()
        return bool(r)
    except Exception:
        return False



# ------------------------------------------------------------ طريقة ضبط الوقت لكل جهاز
#
# ديسمبر 2026، جهاز BZD5254400350 (EDC): فضل متقدّم ٥ ساعات حتى بعد ما وصله أمر ضبط بـ −5 (OK).
# فيرموير ZKTeco القديم بياخد الوقت من هيدر HTTP «Date» (غرينتش) مع كل اتصال ويزوّد عليه ٨ ساعات
# (توقيت الصين) — فأي ضبط بيتمسح مع أول اتصال بعده. الفرق = ٨ − منطقة الشركة (٥ للكويت).
# الحل لجهاز زي ده: نبعتله «Date» متأخّر بالفرق، فلما يزوّد الـ ٨ يطلع بتوقيت الشركة.
# (وصفه مطوّرين تانيين: dev.to «Solving the Undocumented ZKTeco ADMS Protocol»، و Ockersz/zkteco-adms-server.)

MODES = {
    'auto': 'تلقائي',
    'plus8': 'جهاز قديم بيزوّد 8 ساعات على وقت الخادم',
    'none': 'لا ترسل وقتًا للجهاز',
    'command': 'أرسل الوقت بأمر الضبط',
}
FIRMWARE_PLUS_MINUTES = 8 * 60


def clock_mode(conn, device_id):
    if not device_id:
        return 'auto'
    try:
        ensure_schema(conn)
        r = conn.execute('SELECT clock_mode FROM fingerprint_devices WHERE id = ?', (device_id,)).fetchone()
        return r[0] if r and r[0] in MODES else 'auto'
    except Exception:
        return 'auto'


def set_mode(conn, device_id, mode):
    """حفظ الطريقة. «بيزوّد 8» و«لا ترسل» بيصفّروا التعديل اليدوي والتعويض — عشان مايتجمعوش مع الهيدر."""
    if mode not in MODES:
        raise ValueError(mode)
    ensure_schema(conn)
    if mode in ('plus8', 'none'):
        conn.execute('UPDATE fingerprint_devices SET clock_mode = ?, clock_manual_offset_minutes = 0, '
                     'clock_correction_seconds = 0, clock_skew_seconds = NULL WHERE id = ?', (mode, device_id))
    else:
        conn.execute('UPDATE fingerprint_devices SET clock_mode = ?, clock_skew_seconds = NULL WHERE id = ?',
                     (mode, device_id))
    conn.commit()


def date_shift_minutes(conn=None):
    """قد إيه نأخّر هيدر Date للجهاز اللي بيزوّد 8 ساعات (300 للكويت)."""
    return FIRMWARE_PLUS_MINUTES - offset_minutes(conn)


def shifted_http_date(conn=None, now_utc=None):
    from email.utils import formatdate
    import time
    t = (now_utc.timestamp() if now_utc else time.time()) - date_shift_minutes(conn) * 60
    return formatdate(t, usegmt=True)


def sends_set_time(conn, device_id):
    """أمر SET OPTIONS DateTime يتبعت للجهاز ده؟ None = سيبها للمنطق التلقائي."""
    m = clock_mode(conn, device_id)
    if m in ('plus8', 'none'):
        return False
    if m == 'command':
        return True
    return None


def suggested_mode(conn, device_id):
    """في «تلقائي»: جهاز مابيسألش عن الوقت، ومتقدّم بالفرق ده بالظبط (±15 دقيقة) ← غالبًا بيزوّد 8."""
    try:
        ensure_schema(conn)
        r = conn.execute('SELECT clock_skew_seconds, clock_manual_offset_minutes FROM fingerprint_devices '
                         'WHERE id = ?', (device_id,)).fetchone()
    except Exception:
        return None
    if not r or r[0] is None or clock_mode(conn, device_id) != 'auto' or uses_rtdata(conn, device_id):
        return None
    if abs(int(r[0]) - date_shift_minutes(conn) * 60) <= 15 * 60:
        return 'plus8'
    return None


def remember_info(conn, device_id, info=None, model=None):
    """الفيرموير من INFO (أول خانة: «Ver 8.0.4.3-20190220»)، والموديل لو الجهاز بعته."""
    if not device_id:
        return
    ensure_schema(conn)
    fw = (str(info).split(',')[0].strip() if info else '') or None
    if fw:
        conn.execute('UPDATE fingerprint_devices SET device_firmware = ? WHERE id = ? '
                     'AND COALESCE(device_firmware, \'\') != ?', (fw[:80], device_id, fw[:80]))
    if model:
        conn.execute('UPDATE fingerprint_devices SET device_model = ? WHERE id = ? '
                     'AND COALESCE(device_model, \'\') != ?', (str(model)[:80], device_id, str(model)[:80]))


def sync_plan(conn, device_id):
    """الوقت بيوصل للجهاز إزاي؟ 'send' أمر ضبط، 'header' هيدر Date متأخّر، 'none' مايتبعتلوش، 'self' بيسأل بنفسه."""
    m = clock_mode(conn, device_id)
    if m == 'plus8':
        return 'header'
    if m == 'none':
        return 'none'
    if m == 'command' or manual_minutes(conn, device_id) or not uses_rtdata(conn, device_id):
        return 'send'
    return 'self'


def queue_time_sync(conn, device_ids):
    """زرار «تحديث الوقت لكل الأجهزة»: أمر ضبط بس للي محتاجه، ورسالة بتقول كل جهاز حصله إيه."""
    from utils.fingerprint_utils import queue_adms_set_time
    plans = {'send': [], 'header': [], 'none': [], 'self': []}
    for did in device_ids:
        p = sync_plan(conn, did)
        if p == 'send' and not queue_adms_set_time(did):
            continue
        plans[p].append(did)
    parts = []
    if plans['send']:
        parts.append(f"اتبعت أمر ضبط الوقت لـ {len(plans['send'])} جهاز (يوصل عند اتصاله القادم)")
    if plans['self']:
        parts.append(f"{len(plans['self'])} جهاز بياخد الوقت من الخادم بنفسه")
    if plans['header']:
        parts.append(f"{len(plans['header'])} جهاز قديم بيزوّد 8 ساعات: بياخد الوقت مع كل اتصال من غير أمر")
    if plans['none']:
        parts.append(f"{len(plans['none'])} جهاز مختار له «لا ترسل وقتًا»")
    return plans, ' — '.join(parts) or 'لا يوجد أجهزة'
