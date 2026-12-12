from flask import Blueprint, request, Response, render_template, jsonify
from datetime import datetime
import logging
import os
import json
import sqlite3
import re
from utils.db import get_db_connection, DATA_DIR
from utils.auth import login_required
from utils.rbac import require_permission
from utils.fingerprint_utils import queue_adms_set_time

# Import the Oracle sync helper
try:
    from utils.oracle_db import insert_attendance_to_oracle
    ORACLE_ENABLED = True
except ImportError:
    ORACLE_ENABLED = False
    print(" [ADMS] oracledb module not found. Oracle sync disabled.")

# Configure logging to shared log file
# لوج ليه حدّ ويشتغل على ويندوز (utils/safe_log) — كان FileHandler عادي ووصل مئات الميجات.
from utils.safe_log import SafeRotatingHandler as RotatingFileHandler, shrink as _shrink
LOG_FILE = os.path.join(DATA_DIR, 'fingerprint_sync.log')
logger = logging.getLogger('adms')
if not logger.handlers:
    # 10MB per file, 5 backups
    fh = RotatingFileHandler(LOG_FILE, max_bytes=20 * 1024 * 1024, backups=3)
    fh.setFormatter(logging.Formatter('%(asctime)s - [ADMS] - %(levelname)s - %(message)s'))
    logger.addHandler(fh)
    logger.setLevel(logging.INFO)

# Protocol logger for raw data investigation
adms_protocol_logger = logging.getLogger('adms_protocol')
if not adms_protocol_logger.handlers:
    # Dedicated log for raw protocol data
    PROTO_LOG = os.path.join(DATA_DIR, 'adms_protocol.log')
    pfh = RotatingFileHandler(PROTO_LOG, max_bytes=50 * 1024 * 1024, backups=3)
    pfh.setFormatter(logging.Formatter('%(asctime)s - %(message)s'))
    adms_protocol_logger.addHandler(pfh)
    adms_protocol_logger.setLevel(logging.INFO)

adms_bp = Blueprint('adms_mgr', __name__)


def device_addr():
    """عنوان الجهاز كما وصل — لا عنوان الوسيط الذي نقله.

    في التركيب المحلي يكلّم الجهازُ النظامَ مباشرةً، فـ`remote_addr`
    هو عنوانه. أما في النشر السحابي فأمامنا وسيط (Traefik أو Plesk)،
    و`remote_addr` يصير عنوانَ الوسيط — واحدًا لكل الأجهزة.

    وهذا المسار يستعمل العنوان في التعرّف على الجهاز (بديلًا عن رقمه
    التسلسلي) وفي تسجيله في قائمة الاكتشاف. فقراءة عنوان الوسيط
    تعني: بديلًا ميتًا لا يطابق جهازًا أبدًا، وعنوانًا واحدًا يُكتب
    لكل الأجهزة في صفوفها — و`device_ip` عمودٌ فريد.

    يُقرأ بقدر ما أُعلن من وسطاء (HR_TRUSTED_PROXY_HOPS)، لا من
    الترويسة كما جاءت: من يرسل الطلب يستطيع كتابتها، وهي هنا مفتاح
    تعرّفٍ على جهاز.
    """
    try:
        from utils.net import client_ip
        return client_ip(request)
    except Exception:
        return request.remote_addr


def resolve_device(conn, sn):
    """صفُّ الجهاز الذي يكلّمنا — أو None.

    مُحلِّلٌ واحد لكل المسارات. كان لكل مسارٍ بحثُه الخاصّ — تسعةٌ في
    هذا الملف، كلٌّ يختلف عن الآخر قليلًا: بعضها بالاسم ثم العنوان،
    وبعضها بالعنوان ثم الاسم، وبعضها بالاسم وحده. فصار جهازٌ يُعرَف
    في مسار البصمات ولا يُعرَف في مسار الأوامر — وهو بالضبط ما وقع:
    البصمات تصل والأوامر لا تُسلَّم.

    والترتيب: الرقم التسلسلي أولًا لأنه هوية الجهاز الثابتة، ثم
    العنوان لأن الأجهزة القائمة قد تكون مسجَّلةً به أو باسمٍ وصفيّ.

    **ويُثبَّت الرقم التسلسلي على الجهاز حين يُطابَق بعنوانه**:
    المطابقة بالعنوان هشّة — يتغيّر بإعادة تشغيل الشبكة، ويتشارك
    عملاء خلف NAT عنوانًا واحدًا. فتُحفظ الهوية الصحيحة أول مرة،
    ولا يعود الجهاز معتمدًا على عنوانه.
    """
    if not sn or sn == 'healthcheck':
        return None

    row = conn.execute(
        'SELECT * FROM fingerprint_devices WHERE device_name = ?', (sn,)).fetchone()
    if row:
        return row

    addr = device_addr()
    if not addr:
        return None

    # المطابقة بالعنوان لجهاز قديم مسجّل باسم وصفي بس — وبشرط إن العنوان ده لجهاز واحد، وإن الجهاز ده
    # لسه مااتثبّتش على رقم تسلسلي تاني. خلف وسيط (Apache/Traefik) كل الأجهزة بتوصل بعنوان واحد
    # (172.25.0.1)، فجهاز جديد لسه مااتعتمدش كان بيتطابق على الجهاز القديم ويغيّر اسمه — فبصماته
    # تتسجّل على جهاز غيره.
    rows = conn.execute(
        'SELECT * FROM fingerprint_devices WHERE device_ip = ?', (addr,)).fetchall()
    if len(rows) != 1:
        return None
    row = rows[0]
    if _is_pinned(row, sn):
        return None

    try:
        if not row['device_name'] or row['device_name'] != sn:
            conn.execute('UPDATE fingerprint_devices SET device_name = ?, serial_number = ? WHERE id = ?',
                         (sn, sn, row['id']))
            conn.commit()
            logger.info(
                f"ADMS identity pinned | SN={sn} | device_id={row['id']} — "
                f"طُوبِق بعنوانه فثُبِّت رقمه التسلسلي في اسمه، فلا يعتمد "
                f"على عنوانٍ متغيّر بعد اليوم.")
    except Exception:
        pass

    return row


_SERIAL_RE = __import__('re').compile(r'^[A-Z0-9]{8,}$')


def _is_pinned(row, sn):
    """الجهاز ده متثبّت على رقم تسلسلي غير `sn`؟ (serial_number محفوظ، أو اسمه نفسه رقم تسلسلي)"""
    keys = row.keys()
    ser = (row['serial_number'] if 'serial_number' in keys else None) or ''
    if ser and ser != sn:
        return True
    name = (row['device_name'] or '').strip()
    return bool(name) and name != sn and bool(_SERIAL_RE.match(name))


_unknown_seen = {}
UNKNOWN_LOG_EVERY_SECONDS = 300


def _note_unknown_device(sn, conn=None):
    """يسجّل أن جهازًا يسأل عن أوامره ولا صفَّ له — مرّةً كل خمس دقائق.

    ويقول كم أمرًا ينتظر: «١٢ أمرًا معلَّقًا وجهازٌ لا نعرفه» جملةٌ
    تشخّص نفسها، وهي ما كان غائبًا تمامًا.
    """
    if not sn or sn == 'healthcheck':
        return

    import time as _t
    now = _t.time()
    last = _unknown_seen.get(sn, 0)
    if now - last < UNKNOWN_LOG_EVERY_SECONDS:
        return
    _unknown_seen[sn] = now

    pending = '?'
    try:
        if conn is not None:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM adms_commands WHERE status = 'PENDING'"
            ).fetchone()
            pending = row['c'] if row and hasattr(row, 'keys') else (row[0] if row else 0)
    except Exception:
        pass

    # سلسلة العناوين كما وصلت، لا العنوان المستخلص وحده.
    #
    # عدد الوسطاء أمام المستأجر (HR_TRUSTED_PROXY_HOPS) لا يُعرف من
    # الشيفرة: يختلف باختلاف المستضيف — Plesk أو Traefik، وربما
    # وسيطٌ آخر أمامه. ورقمٌ أقلّ من الواقع يجعل العنوان المقروء
    # عنوانَ وسيط، وأكبرُ منه يجعله عنوانًا يكتبه المرسل. فتُطبع
    # السلسلة مرةً ليُضبط الرقم على ما وصل فعلًا لا على تخمين.
    chain = request.headers.get('X-Forwarded-For') or '—'

    logger.warning(
        f"ADMS unknown device asking for commands | SN={sn} | ip={device_addr()} | "
        f"remote={request.remote_addr} | xff={chain} | "
        f"pending_commands={pending} — لا جهاز مسجَّل بهذا الرقم التسلسلي، "
        f"فلن يُسلَّم إليه أي أمر. اكتب الرقم التسلسلي في اسم الجهاز "
        f"(device_name) أو اعتمده من شاشة ADMS.")


import re
def device_gate(conn, sn):
    """بوّابة قبول الجهاز: مسجَّل؟ وضمن حدّ الرخصة؟

    كان هذا المسار يقبل أي جهاز يرسل، بلا تحقق من تسجيله ولا من حدّ
    الرخصة — بينما `fingerprint_sync` وحده يحترم الحدّ. أي أن المسار الذي
    تصل منه البصمات فعلًا كان بلا فرض.

    والفرض هنا بالرفض الصريح لا بالتجاهل الصامت: كان `LIMIT n` يتجاهل
    الأجهزة الزائدة، فتبدو للعميل عاملةً وبصماتها تضيع بلا رسالة — وهو
    أسوأ من المنع لأنه يظهر كعطل لا كحدّ ترخيص.

    يُرجع (مسموح، سبب_الرفض، صف_الجهاز).
    """
    if not sn:
        return False, 'no_serial', None

    # فحص الصحة ليس جهازًا: تسجيله في المرفوضين كل ثلاثين ثانية يغرق
    # الجدول والسجلّ فيخفي محاولات الأجهزة الحقيقية — وهو ما ضلّل التشخيص
    # فعلًا عند عميل.
    if sn == 'healthcheck':
        return False, 'healthcheck', None

    # المطابقة بالرقم التسلسلي أولًا ثم بعنوان IP: الأجهزة القائمة قد
    # تكون مسجَّلة باسم وصفي أو بعنوانها لا برقمها التسلسلي، لأن المسار
    # قبل هذه البوّابة كان يقبل `device_ip = ? OR device_name = ?`.
    # الاقتصار على الاسم يرفض أجهزةً عاملة عند كل عميل قائم — وهو ما وقع
    # فعلًا بعد التحديث.
    row = resolve_device(conn, sn)

    if not row:
        # غير مسجَّل: يُرفض ويُسجَّل. الرقم التسلسلي مطبوع على الجهاز
        # وقابل للتخمين، فقبول أي رقم يعني قبول بصمات ملفّقة.
        try:
            conn.execute(
                "INSERT INTO adms_rejected_devices (serial, remote_ip, reason) "
                "VALUES (?, ?, 'unregistered')",
                (sn, device_addr()))
            conn.commit()
        except Exception:
            pass
        return False, 'unregistered', None

    if not row['is_active']:
        return False, 'inactive', row

    # حدّ الرخصة: يُحتسب بترتيب التسجيل، فالأجهزة القائمة لا تُقطع
    # بأثر رجعي عند تقليص الحدّ — قطع بصمات موظفين عاملين يعني رواتب
    # خاطئة، وهو أسوأ من فقد رسوم اشتراك.
    try:
        from utils.license import get_effective_max_devices
        limit = get_effective_max_devices()
    except Exception:
        limit = 0

    if limit > 0:
        allowed = [r['id'] for r in conn.execute(
            "SELECT id FROM fingerprint_devices WHERE is_active = 1 "
            "ORDER BY created_at ASC LIMIT ?", (limit,)).fetchall()]
        if row['id'] not in allowed:
            try:
                conn.execute(
                    "INSERT INTO adms_rejected_devices (serial, remote_ip, reason) "
                    "VALUES (?, ?, 'over_license_limit')",
                    (sn, device_addr()))
                conn.commit()
            except Exception:
                pass
            return False, 'over_license_limit', row

    return True, None, row


def parse_zk_kv(text):
    """Robust ZK Key=Value parser using regex."""
    matches = re.findall(r'(\w+)=((?:(?!\s+\w+=).)*)', text)
    return {k: v.strip() for k, v in matches}

@adms_bp.route('/cdata', methods=['GET', 'POST'])
def cdata():
    """
    Device sending data (Logs, User info, etc.)
    """
    sn = request.args.get('SN')
    table = request.args.get('table')
    
    # Get raw data for logging as suggested by user
    raw_data = request.get_data(as_text=True)
    
    # Record raw data to a separate file for investigation
    if raw_data:
        adms_protocol_logger.info(f"Table: {table} | SN: {sn} | IP: {device_addr()}\n{_shrink(raw_data)}")
        # Print to console for real-time debugging as requested
        print(f"\n[ADMS DATA] Received from {sn} (Table: {table}, IP: {device_addr()}):\n{raw_data[:200]}...\n")

    # بوّابة القبول — بعد تسجيل الاكتشاف لا قبله.
    #
    # الجهاز المجهول يجب أن يظهر في قائمة الاكتشاف (pending_adms_devices)
    # ليعتمده المستخدم من شاشة ADMS. البوّابة كانت ترجع قبل الوصول إلى
    # ذلك السطر، فاختفى الجهاز من القائمة تمامًا ولم يعد ممكنًا إضافته
    # إطلاقًا — أي أن الحماية عطّلت الوظيفة التي تجعلها قابلة للاستخدام.
    #
    # فالمنع الآن مقصور على كتابة بيانات الحضور والمستخدمين، والاكتشاف
    # يمضي: يُرى الجهاز، ويُعتمد بقرار، ثم تُقبل بياناته.
    _gate_ok = True
    _gate_dev = None
    _gate_reason = None
    try:
        _gconn = get_db_connection()
        _gate_ok, _gate_reason, _gate_dev = device_gate(_gconn, sn)
        if not _gate_ok and _gate_reason != 'healthcheck':
            logger.warning(
                f"ADMS pending | SN={sn} | reason={_gate_reason} | "
                f"ip={device_addr()} — الجهاز في قائمة الاكتشاف بانتظار الاعتماد")
    except Exception as _ge:
        logger.error(f"device_gate error: {_ge}")

    # DEBUG LOGGING (existing, now using the already fetched raw_data)
    logger.info(f"CDATA Received | SN: {sn} | Table: {table}")
    logger.info(f"Params: {request.args}")
    logger.debug(f"Body Preview: {raw_data[:500]}") # Show more
    try:
        
        # 1. Update/Add Device to Pending List (Discovery)
        # فحص الصحة ليس جهازًا فلا يدخل قائمة الاكتشاف: ظهوره فيها كل
        # ثلاثين ثانية يوهم المستخدم بجهاز ينتظر الاعتماد.
        if sn and sn != 'healthcheck':
            conn = get_db_connection()
            # Update last activity
            conn.execute('''
                INSERT INTO pending_adms_devices (device_sn, ip_address, last_activity)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(device_sn) DO UPDATE SET
                ip_address = excluded.ip_address,
                last_activity = CURRENT_TIMESTAMP
            ''', (sn, device_addr()))

            # الاكتشاف تمّ: الجهاز صار مرئيًّا في شاشة ADMS ليُعتمد.
            # وبياناته لا تُكتب قبل الاعتماد، فلا تدخل بصمات ملفّقة بمجرّد
            # معرفة رقم تسلسلي مطبوع على الجهاز.
            if not _gate_ok:
                conn.commit()
                return "OK"

            
            # Also update fingerprint_devices if exists (Heartbeat)
            # الجهاز اللي اتصل بس (بالـ id من البوّابة) — مش كل الأجهزة اللي ليها نفس العنوان خلف الوسيط.
            if _gate_dev is not None:
                conn.execute('''
                    UPDATE fingerprint_devices
                    SET last_sync_time = CURRENT_TIMESTAMP,
                        last_activity = CURRENT_TIMESTAMP,
                        is_active = 1
                    WHERE id = ?
                ''', (_gate_dev['id'],))
            
            # جهازٌ يتصل عبر بروتوكول ADMS هو جهاز ADMS بحكم اتصاله، فتُضبط
            # الراية تلقائيًّا. كانت تُضبط من خانة اختيار في نموذج الإضافة
            # وحدها، فأي جهاز يُعتمد بدونها يبقى is_adms = 0 — ودالة إرسال
            # المستخدمين تشترطها، فتجد صفر أجهزة وترجع صامتةً بلا أمر
            # واحد. أي أن الإضافة تنجح والإرسال لا يعمل بلا رسالة خطأ.
            try:
                conn.execute(
                    'UPDATE fingerprint_devices SET is_adms = 1 '
                    'WHERE device_name = ? AND COALESCE(is_adms, 0) = 0', (sn,))
            except Exception:
                pass

            # 1a. Automatic Time Sync (Maintenance)
            device_row = resolve_device(conn, sn)
            device_id = device_row['id'] if device_row else None

            # فرق ساعة الجهاز من أحداثه اللحظيّة (utils/device_clock) — يظهر في الإعدادات.
            if device_id and _gate_ok and table in ('ATTLOG', 'OPERLOG') and raw_data:
                from utils import device_clock
                device_clock.record_skew(conn, device_id, raw_data)
            
            from utils import device_clock as _dc
            # جهاز بيسأل عن الوقت بنفسه (/iclock/rtdata): مالوش لازمة أمر ضبط يومي — كان بيتحط
            # كل يوم ويتلغي (SKIPPED) أول ما يتبعت.
            if device_id and not _dc.uses_rtdata(conn, device_id):
                # Check if we sent a SET TIME command in the last 24 hours
                last_time_cmd = conn.execute('''
                    SELECT 1 FROM adms_commands 
                    WHERE device_id = ? AND command_type = 'SET TIME'
                    AND created_at > datetime('now', '-1 day')
                ''', (device_id,)).fetchone()
                
                if not last_time_cmd:
                    logger.info(f" [ADMS] Queuing Automatic Time Sync for Device ID: {device_id}")
                    now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                    conn.execute('''
                        INSERT INTO adms_commands (device_id, command_type, payload, status)
                        VALUES (?, 'SET TIME', ?, 'PENDING')
                    ''', (device_id, json.dumps(now_str)))

            # 1b. Command Cleanup (Maintenance) — كل أمر خلصان (أيًّا كانت حالته) عدّى عليه أسبوع،
            # مرة كل ١٠ دقايق. كان «OK» و«FAILED» بالظبط بس، فالباقي بيتراكم (utils/adms_queue).
            from utils import adms_queue
            adms_queue.cleanup(conn)

            conn.commit()
            pass # conn.close() removed to prevent leak in Flask g

        if table == 'ATTLOG':
            # Attendance Log
            # ... (Existing ATTLOG logic)
            # Format: ID\tTime\tState\tVerify\n...
            data = request.get_data(as_text=True)
            lines = data.split('\n')
            
            conn = get_db_connection()
            
            # Find device ID
            device = resolve_device(conn, sn)
            device_id = device['id'] if device else 0

            # الموقوفون: بصمتُهم بعد إيقافهم لا تدخل الحضور، ويُعاد للجهاز أمرُ حذفهم
            # (utils/device_access). كان الموقوفُ يبصم ويظهر في التقارير.
            try:
                from utils import device_access as _da
                _da.ensure_schema(conn)
                _blocked = _da.blocked_map(conn)
                _restr = _da.restriction_map(conn)
            except Exception as _e:
                logger.warning(f'blocked map failed: {_e}')
                _da, _blocked, _restr = None, {}, {}

            for line in lines:
                if not line.strip(): continue
                parts = line.split('\t')
                if len(parts) >= 4:
                    user_id = parts[0]
                    time_str = parts[1]
                    status = parts[2]
                    verify = parts[3]
                    
                    emp = conn.execute('SELECT id FROM employees WHERE employee_number = ?', (user_id,)).fetchone()
                    emp_id = emp['id'] if emp else 0

                    if emp_id and _blocked and _da.is_blocked_punch(_blocked, user_id, time_str):
                        _da.record_ignored(conn, emp_id, device_id, time_str)
                        if device_id:
                            _da.adms_block(conn, device_id, user_id)
                        continue

                    # محصورٌ في أجهزة فرعه: بصمتُه هنا لا تُحسب، ويُعاد تعطيلُه على الجهاز.
                    if emp_id and _restr and _da.is_wrong_device_punch(_restr, user_id, device_id, time_str):
                        _da.record_ignored(conn, emp_id, device_id, time_str, _da.WRONG_DEVICE_REASON)
                        if device_id:
                            _da.adms_restrict(conn, device_id, user_id)
                        continue

                    if not emp_id:
                        # رقمٌ ليس موظّفًا بعد: تُحفظ بصمتُه وتدخل الحضورَ حين يُضاف.
                        try:
                            from utils import pending_punches as _pp
                            _pp.record(conn, device_id, user_id, time_str, status, verify, source='adms')
                        except Exception as _pe:
                            logger.warning(f'pending punch: {_pe}')
                        continue

                    if emp_id:
                        # Duplicate Prevention: Check if this exact record already exists
                        exists = conn.execute('''
                            SELECT 1 FROM attendance_records 
                            WHERE employee_id = ? AND check_time = ?
                        ''', (emp_id, time_str)).fetchone()
                        
                        if not exists:
                            conn.execute('''
                                INSERT INTO attendance_records (employee_id, device_id, check_time, check_type, verify_code)
                                VALUES (?, ?, ?, ?, ?)
                            ''', (emp_id, device_id, time_str, status, verify))
                            
                            # أوراكل: الـtrigger على جدول الحضور حطّها في الطابور (utils/oracle_db).
            
            conn.commit()
            if ORACLE_ENABLED:
                from utils.oracle_db import wake as _oracle_wake
                _oracle_wake()          # تتبعت لأوراكل في ثواني
            pass # conn.close() removed to prevent leak in Flask g
            return "OK"
            
            conn.commit()
            pass # conn.close() removed to prevent leak in Flask g
            return "OK"
            
        # [EXISTING ATTLOG BLOCK ENDS HERE, INSERTING OPERLOG BEFORE BIODATA OR AFTER]
        
        elif table == 'OPERLOG':
            # Operation Log (Contains Users, FP, Face in some firmwares)
            # Format: USER PIN=1 Name=...
            # Format: BIOPHOTO PIN=...
            # Format: BIODATA ...
            data = request.get_data(as_text=True)
            lines = data.split('\n')
            
            conn = get_db_connection()
            device = resolve_device(conn, sn)
            device_id = device['id'] if device else 0
            
            if device_id:
                for line in lines:
                    if 'PIN=' in line: # generic check
                        # Parse KV
                        # Regex to capture Key=Value where Value can contain spaces but stops before next Key=
                        # Pattern: Word=Value (until next Word= or end)
                        # Clean prefix identifiers like "USER " or "BIOPHOTO " if attached without =
                        clean_line = line.replace('USER PIN=', 'PIN=').replace('BIOPHOTO PIN=', 'PIN=')
                        
                        # Fallback simple split if clean replacement worked
                        # But standard regex is safer for "Name=First Last Pri=..."
                        matches = re.findall(r'(\w+)=((?:(?!\s+\w+=).)*)', clean_line)
                        info = {k: v.strip() for k, v in matches}
                        
                        _head = line.lstrip().split(' ', 1)[0].upper()
                        if 'PIN' in info and _head in ('BIOPHOTO', 'USERPIC') and info.get('Content'):
                            # صورة الموظّف من SpeedFace بتيجي جوه OPERLOG («BIOPHOTO PIN=… Content=…»)
                            # وكانت بتضيع، فصفحة الموظّف تقول «صورة غير متوفرة».
                            try:
                                conn.execute('INSERT OR REPLACE INTO user_photos (device_sn, pin, photo_data) '
                                             'VALUES (?, ?, ?)', (sn, info['PIN'], info['Content']))
                            except Exception as e:
                                logger.error(f"OPERLOG photo Save Error: {e}", exc_info=True)
                            continue
                        if 'PIN' in info and line.lstrip().startswith('FP ') and info.get('TMP'):
                            # بصمةٌ بالصيغة القديمة (ردُّ DATA QUERY FINGERTMP): بلا إصدارٍ في
                            # السطر — فبإصدار الجهاز إن عُرف.
                            try:
                                from utils import biometric_templates as bio
                                bio.save(conn, info['PIN'], int(info.get('FID') or 0), info['TMP'],
                                         template_type=1, major_ver=bio.device_versions(device).get(1),
                                         valid=int(info.get('Valid') or 1), device_sn=sn)
                            except Exception as e:
                                logger.error(f"OPERLOG FP Save Error: {e}", exc_info=True)
                            continue
                        if 'PIN' in info:
                            # Check if it contains Name (User Info)
                            if 'Name' in info or 'Pri' in info:
                                try:
                                    # 1. Update Fingerprint Users
                                    conn.execute('''
                                        INSERT OR REPLACE INTO fingerprint_users 
                                        (user_id, device_id, name, privilege, password, group_id, card_number, created_at)
                                        VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                                    ''', (
                                        info.get('PIN'),
                                        device_id,
                                        info.get('Name', ''),
                                        info.get('Pri', 0),
                                        info.get('Passwd', ''),
                                        info.get('Grp', ''),
                                        info.get('Card', '')
                                    ))
                                    
                                    # 2. Update Main Employees Table (Auto-Sync)
                                    # Ensure record exists so attendance can be logged
                                    #
                                    # فوق حدّ الاشتراك: يُنشأ غيرَ نشط — البصمةُ
                                    # تجد صاحبها ولا تُرفض. والموجودُ لا يتغيّر
                                    # نشاطُه (ON CONFLICT لا يلمس is_active).
                                    try:
                                        from utils.plan_limits import can_activate
                                        _new_active = 1 if can_activate(conn)[0] else 0
                                    except Exception:
                                        _new_active = 1
                                    # مُسح «من النظام فقط»: يبقى على الجهاز ولا يُعاد إنشاؤه.
                                    from utils.sensitive_ops import deleted_pins as _deleted_pins
                                    _existed = conn.execute('SELECT id FROM employees WHERE employee_number = ?',
                                                            (info.get('PIN'),)).fetchone()
                                    if str(info.get('PIN') or '').strip() not in _deleted_pins(conn): conn.execute('''
                                        INSERT INTO employees (
                                            employee_number, name, department, position, 
                                            hire_date, salary, default_start_time, default_end_time, 
                                            is_active, password, group_id, card_number, privilege
                                        ) VALUES (?, ?, 'General', 'Employee', CURRENT_DATE, 0, '09:00', '17:00', ?, ?, ?, ?, ?)
                                        ON CONFLICT(employee_number) DO UPDATE SET
                                        card_number = excluded.card_number,
                                        privilege = excluded.privilege
                                    ''', (
                                        info.get('PIN'),
                                        info.get('Name', 'New User'),
                                        _new_active,
                                        info.get('Passwd', ''),
                                        info.get('Grp', ''),
                                        info.get('Card', 0),
                                        info.get('Pri', 0)
                                    ))
                                    if not _existed:
                                        _new = conn.execute('SELECT id FROM employees WHERE employee_number = ?',
                                                            (info.get('PIN'),)).fetchone()
                                        if _new:
                                            # «موظف جديد على جهاز كذا — كمّل بياناته»، وبصماتُه قبل
                                            # إضافته تدخل حضورَه.
                                            from utils import device_new_employees, pending_punches
                                            device_new_employees.record(conn, _new['id'], device_id)
                                            pending_punches.adopt(conn, [info.get('PIN')])
                                    
                                except Exception as e:
                                    logger.error(f"OPERLOG User Save Error: {e}", exc_info=True)
                                    
            conn.commit()
            pass # conn.close() removed to prevent leak in Flask g
            return "OK"

        elif table == 'BIODATA' or table == 'biodata':
            data = request.get_data(as_text=True)
            # سطرٌ لكلّ بصمة — والجهازُ يرسل عدّةَ أسطر في الطلب الواحد (كانت تُقرأ كلُّها
            # قاموسًا واحدًا فلا يُحفظ إلّا آخرُها).
            conn = get_db_connection()
            saved = 0
            try:
                from utils import biometric_templates as bio
                _dev = resolve_device(conn, sn)
                for line in data.splitlines():
                    matches = re.findall(r'(\w+)=((?:(?!\s+\w+=).)*)', line.replace('BIODATA ', ''))
                    info = {k: v.strip() for k, v in matches}
                    pin = info.get('Pin') or info.get('PIN')
                    tmp = info.get('Tmp') or info.get('TMP') or info.get('Template')
                    if not (pin and tmp):
                        continue
                    try:
                        # نسخةٌ لكلّ (إصبع، نوع، إصدار): بصمةُ هذا الجهاز لا تمحو نسخةَ
                        # جهازٍ بإصدارٍ آخر، ووجهُه (Type=9) لا يمحو الإصبعَ 0.
                        btype = int(info.get('Type') or 1)
                        bio.save(conn, pin, int(info.get('No') or info.get('Index') or 0), tmp,
                                 template_type=btype, major_ver=info.get('MajorVer'),
                                 minor_ver=info.get('MinorVer'), fmt=info.get('Format'),
                                 valid=int(info.get('Valid') or 1), duress=int(info.get('Duress') or 0),
                                 device_sn=sn)
                        # والجهازُ أبلغ بإصداره: يُرفع إليه بعد ذلك ما يقرؤه وحده.
                        if _dev:
                            bio.remember_version(conn, _dev['id'], btype, info.get('MajorVer'))
                        saved += 1
                    except sqlite3.OperationalError as e:
                        if 'locked' not in str(e):
                            logger.error(f"Template Save Error ({pin}): {e}", exc_info=True)
                            continue
                        # القاعدة مشغولة: مانقولش للجهاز OK — بيبعت الدفعة كلها تاني بعد شوية.
                        # كان بيكمّل ويرد OK فالبصمات دي بتضيع.
                        conn.rollback()
                        logger.warning(f"BIODATA from {sn}: database busy — device will resend | "
                                       f"شغّال دلوقتي: {_busy_threads()}")
                        return "ERROR"
                    except Exception as e:
                        logger.error(f"Template Save Error ({pin}): {e}", exc_info=True)
                conn.commit()
                if saved:
                    print(f" [ADMS] Saved {saved} BIODATA record(s)")
            finally:
                pass # conn.close() removed to prevent leak in Flask g
            return "OK"

        elif table == 'USERINFO':
            # User Info
            # Format: PIN=1 Name=...
            data = request.get_data(as_text=True)
            
            # Cleanup prefix if exists "USERINFO "
            data = data.replace('USERINFO ', '').replace('USER ', '')
            
            info = parse_zk_kv(data)
            
            if 'PIN' in info:
                conn = get_db_connection()
                try:
                    # Find Device
                    device = resolve_device(conn, sn)
                    device_id = device['id'] if device else 0
                    
                    if device_id:
                        conn.execute('''
                            INSERT OR REPLACE INTO fingerprint_users 
                            (user_id, device_id, name, privilege, password, group_id, card_number, created_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                        ''', (
                            info.get('PIN'),
                            device_id,
                            info.get('Name', ''),
                            info.get('Pri', 0),
                            info.get('Passwd', ''),
                            info.get('Grp', ''),
                            info.get('Card', '')
                        ))
                        conn.commit()
                except Exception as e:
                    logger.error(f"UserInfo Save Error: {e}", exc_info=True)
                finally:
                    pass # conn.close() removed to prevent leak in Flask g
            
            return "OK"
            
        elif table == 'USERFACE' or table == 'FACE':
            data = str(request.get_data(as_text=True))
            def parse_kv(text):
                res = {}
                tokens = text.split() 
                for token in tokens:
                    if '=' in token:
                        k, v = token.split('=', 1)
                        res[k] = v
                return res

            if data.startswith('USERFACE ') or data.startswith('FACE '):
                data = data.split(' ', 1)[1]
            
            info = parse_kv(data)
            
            if 'PIN' in info and any(k.lower() == 'tmp' for k in info):
                # Find the actual template key
                tmp_key = next((k for k in info if k.lower() == 'tmp'), None)
                if tmp_key:
                    conn = get_db_connection()
                    try:
                        conn.execute('''
                            INSERT OR REPLACE INTO fingerprint_faces 
                            (device_sn, pin, face_id, valid, template_data)
                            VALUES (?, ?, ?, ?, ?)
                        ''', (
                            sn,
                            info.get('PIN'),
                            info.get('FID', info.get('FaceID', 0)),
                            info.get('Valid', 1),
                            info.get(tmp_key)
                        ))
                        # والوجهُ كالإصبع: نسخةٌ بإصدار وجه هذا الجهاز (INFO) جنب نسخ الأجهزة الأخرى.
                        _save_face_template(conn, sn, info.get('PIN'), info.get('FID', info.get('FaceID', 0)),
                                            info.get(tmp_key), info.get('Valid', 1))
                        conn.commit()
                    except Exception as e:
                        logger.error(f"Face Save Error: {e}", exc_info=True)
                    finally:
                        pass # conn.close() removed to prevent leak in Flask g
            return "OK"

        elif table in ['PHOTO', 'USERPIC', 'BIOPHOTO']:
            data = request.get_data(as_text=True)
            # Use regex for robust key=value parsing even with long content
            matches = re.findall(r'(\w+)=((?:(?!\s+\w+=).)*)', data)
            info = {k: v.strip() for k, v in matches}
            
            pin = info.get('PIN') or info.get('pin')
            # Look for image content in various keys (Content, Photo, Tmp)
            photo_data = info.get('Content') or info.get('Photo') or info.get('Tmp')
            
            if pin and photo_data:
                conn = get_db_connection()
                try:
                    conn.execute('''
                        INSERT OR REPLACE INTO user_photos 
                        (device_sn, pin, photo_data)
                        VALUES (?, ?, ?)
                    ''', (sn, pin, photo_data))
                    conn.commit()
                    print(f" [ADMS] Saved photo for PIN: {pin} (Table: {table})")
                except Exception as e:
                    logger.error(f"Photo Save Error: {e}", exc_info=True)
                finally:
                    pass # conn.close() removed to prevent leak in Flask g
            return "OK"
            
        return "OK"
    except Exception as e:
        logger.error(f"ADMS Error: {e}" + (f" | شغّال دلوقتي: {_busy_threads()}" if 'locked' in str(e) else ''),
                     exc_info=True)
        return "ERROR"

def _save_face_template(conn, sn, pin, fid, tmp, valid=1):
    """وجهٌ بالأشعّة تحت الحمراء (FACE) → fingerprint_templates نوع 2 بإصدار وجه الجهاز."""
    if not (pin and tmp):
        return
    from utils import biometric_templates as bio
    dev = resolve_device(conn, sn)
    ver = bio.device_versions(dev).get(2) if dev else None
    bio.save(conn, pin, int(fid or 0), tmp, template_type=2, major_ver=ver,
             valid=int(valid or 1), device_sn=sn)


def _kv_line(line):
    """«biodata pin=1\tno=0\t...» → ({مفتاح بأحرف صغيرة: قيمة}). يقبل الفاصلَ مسافةً أيضًا."""
    line = line.strip()
    if not line:
        return {}
    head = line.split(None, 1)
    if head and '=' not in head[0] and len(head) > 1:
        line = head[1]
    parts = line.split('\t') if '\t' in line else re.findall(r'\w+=(?:(?!\s+\w+=).)*', line)
    out = {}
    for p in parts:
        if '=' in p:
            k, v = p.split('=', 1)
            out[k.strip().lower()] = v.strip()
    return out


@adms_bp.route('/querydata', methods=['GET', 'POST'])
def querydata():
    """ردُّ الجهاز على «DATA QUERY …» في البروتوكول الأحدث (SpeedFace وأمثاله).

    الأجهزةُ القديمة تردّ على /cdata (BIODATA أو سطور FP في OPERLOG)، والأحدثُ هنا:
    /iclock/querydata?SN=…&type=tabledata&tablename=biodata&count=…&packcnt=…&packidx=…
    وكان هذا العنوانُ غيرَ موجود — فتضيع بصماتُ ووجوهُ هذه الأجهزة كلُّها.
    """
    sn = request.args.get('SN')
    table = (request.args.get('tablename') or request.args.get('table') or '').strip().lower()
    raw = request.get_data(as_text=True) or ''
    if raw:
        adms_protocol_logger.info(f"QUERYDATA: {table} | SN: {sn} | IP: {device_addr()}\n{_shrink(raw)}")
    conn = get_db_connection()
    try:
        ok, _reason, _dev = device_gate(conn, sn)
    except Exception:
        ok = False
    if not ok:
        return "OK"
    from utils import biometric_templates as bio
    device = resolve_device(conn, sn)
    device_id = device['id'] if device else None
    versions = bio.device_versions(device) if device else {}
    saved = 0
    for line in raw.splitlines():
        info = _kv_line(line)
        pin = info.get('pin')
        tmp = info.get('tmp') or info.get('template')
        try:
            if table == 'biodata' and pin and tmp:
                btype = int(info.get('type') or 1)
                bio.save(conn, pin, int(info.get('no') or info.get('index') or 0), tmp, template_type=btype,
                         major_ver=info.get('majorver'), minor_ver=info.get('minorver'), fmt=info.get('format'),
                         valid=int(info.get('valid') or 1), duress=int(info.get('duress') or 0), device_sn=sn)
                if device_id:
                    bio.remember_version(conn, device_id, btype, info.get('majorver'))
                saved += 1
            elif table in ('fingertmp', 'templatev10') and pin and tmp:
                bio.save(conn, pin, int(info.get('fid') or info.get('fingerid') or 0), tmp, template_type=1,
                         major_ver=versions.get(1), valid=int(info.get('valid') or 1), device_sn=sn)
                saved += 1
            elif table in ('face', 'userface') and pin and tmp:
                _save_face_template(conn, sn, pin, info.get('fid') or 0, tmp, info.get('valid') or 1)
                saved += 1
            elif table in ('user', 'userinfo') and pin and device_id:
                # المستخدمون: إلى fingerprint_users — ومزامنةُ المستخدمين تُنشئ منهم الموظّفين.
                conn.execute('''INSERT OR REPLACE INTO fingerprint_users
                    (user_id, device_id, name, privilege, password, group_id, card_number, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)''',
                             (pin, device_id, info.get('name', ''), info.get('pri') or info.get('privilege') or 0,
                              info.get('passwd', ''), info.get('grp', ''), info.get('cardno') or info.get('card') or ''))
                saved += 1
        except Exception as e:
            logger.error(f"querydata {table} save error ({pin}): {e}", exc_info=True)
    conn.commit()
    if saved:
        print(f" [ADMS] querydata {table}: saved {saved} row(s) from {sn}")
    return "OK"


@adms_bp.route('/getrequest', methods=['GET'])
def get_request():
    """
    Device asking for commands.
    Url: /iclock/getrequest?SN=...
    """
    sn = request.args.get('SN')
    conn = get_db_connection()
    
    # نفس مُحلِّل بقيّة المسارات — لا بحثٌ خاصّ بهذا المسار.
    #
    # كان له بحثه: بالاسم إن جاء الرقم التسلسلي، وإلا بالعنوان. فكان
    # جهازٌ يُعرَف في مسار البصمات ولا يُعرَف هنا — فتصل بصماته ولا
    # يُسلَّم إليه أمر. والمُحلِّل الموحَّد يثبّت رقمه التسلسلي أيضًا
    # حين يطابقه بعنوانه، فلا يبقى معتمدًا على عنوانٍ متغيّر.
    device = resolve_device(conn, sn)

    # جهازٌ لم يرسل رقمه التسلسلي أصلًا: لا يبقى إلا عنوانه.
    if not device and not sn:
        device = conn.execute(
            'SELECT * FROM fingerprint_devices WHERE device_ip = ?',
            (device_addr(),)).fetchone()

    # جهازٌ يسأل ولا نعرفه: يُسجَّل بالرقم التسلسلي.
    #
    # كان هذا المسار يرجع "OK" في صمتٍ تامّ — لا سطر في السجلّ ولا
    # أثر. فالمسؤول يضغط «أرسل الوقت»، فتقول له الشاشة «تمت
    # الجدولة» بصدق، ويبقى الأمر في الطابور إلى الأبد لأن الجهاز
    # الذي يسأل غير مربوط بصفٍّ في `fingerprint_devices`. ولا شيء
    # في النظام كلّه يقول ذلك.
    #
    # والسجلّ يحمل الرقم التسلسلي عمدًا: هو نفسه ما يجب أن يُكتب في
    # اسم الجهاز ليُطابَق، فيصير السطر تشخيصًا وحلًّا معًا.
    #
    # ومرّة كل خمس دقائق لكل رقم: الجهاز يسأل كل ثوانٍ، وسطرٌ عند كل
    # سؤال يغرق السجلّ فيخفي ما نبحث عنه — وهو الداء نفسه الذي نعالجه.
    if not device:
        _note_unknown_device(sn, conn)

    # INFO: الجهازُ يذكر إصدارَ خوارزميّة البصمة والوجه عنده — لنرفع إليه ما يقرؤه.
    if device and request.args.get('INFO'):
        try:
            from utils import device_clock as _dcl
            _dcl.remember_info(conn, device['id'], request.args.get('INFO'),
                               request.args.get('DeviceType') or request.args.get('devicetype'))
        except Exception as e:
            logger.warning(f'INFO firmware: {e}')
        try:
            from utils import biometric_templates as bio
            for _t, _v in bio.parse_info(request.args.get('INFO')).items():
                bio.remember_version(conn, device['id'], _t, _v)
            conn.commit()
        except Exception as e:
            logger.warning(f'INFO parse: {e}')

    commands = []
    if device:
        # ممنوعين طلبنا بصماتهم قبل المسح: لو وصلت يتمسحوا دلوقتي (utils/device_access).
        try:
            from utils import device_access as _da_w
            _da_w.adms_restrict_pending(conn, device['id'])
        except Exception as _e:
            logger.warning(f'restrict pending failed: {_e}')
        # أوامر اتبعتت ومارجعش ردّها (الجهاز اتقفل أو الشبكة قطعت) ترجع للطابور — ٣ مرات بالكتير.
        _requeue_unanswered(conn, device['id'])
        # Fetch pending commands — لحد ADMS_COMMANDS_PER_POLL أمر (كانت ١٠: رفع ٣٠٠٠ موظف ببصماتهم
        # لجهاز جديد كان بياخد ساعات)، ومن غير ما الرد يعدّي ADMS_MAX_REPLY_BYTES.
        rows = conn.execute('''
            SELECT id, command_type, payload FROM adms_commands 
            WHERE device_id = ? AND status = 'PENDING'
            ORDER BY id ASC LIMIT ?
        ''', (device['id'], _commands_per_poll())).fetchall()
        _reply_bytes = 0
        _off = None
        
        for row in rows:
            cmd_id = row['id']
            cmd_type = row['command_type']
            payload = json.loads(row['payload'])
            
            # Construct ZK protocol string
            # DATA UPDATE USER PIN=...
            cmd_str = ""
            # موظّفٌ ممنوعٌ على الجهاز ده («مين يبصم فين»): مايترفعش عليه — أيًّا كان مصدرُ الأمر
            # (حفظ الموظّف، رفعٌ للجهاز، استرجاع...). أجهزة ADMS بتتجاهل Enabled=0، فبيتمسح منها.
            if cmd_type in ('DATA UPDATE USERINFO', 'DATA UPDATE FINGERTMP', 'DATA UPDATE FACE',
                            'DATA UPDATE BIODATA', 'ADD_USER') and isinstance(payload, dict):
                try:
                    from utils import device_access as _da
                    _pin = payload.get('PIN') or payload.get('Pin')
                    if payload.get('_lock'):
                        raise StopIteration         # أمر القفل نفسه (utils/device_access.adms_lock_commands)
                    if _off is None:
                        # مرة واحدة في الطلب: الممنوعين على الجهاز ده، والموقوفين.
                        _off = (_da.restriction_map(conn), _da.blocked_map(conn))
                    _blocked_now = str(_pin or '').strip() in _off[1]
                    if _pin and (_da.denied_on(_off[0], _pin, device['id']) or _blocked_now):
                        conn.execute("UPDATE adms_commands SET status = 'SKIPPED', updated_at = CURRENT_TIMESTAMP "
                                     "WHERE id = ?", (cmd_id,))
                        if cmd_type in ('DATA UPDATE USERINFO', 'ADD_USER'):
                            _da.adms_restrict(conn, device['id'], _pin)
                        adms_protocol_logger.info(f"{cmd_type} skipped | SN: {sn} | PIN {_pin} "
                                                  f"{'موقوف' if _blocked_now else 'ممنوع على الجهاز ده'} — بتتمسح بصماته بدل كده")
                        continue
                except StopIteration:
                    pass
                except Exception as _e:
                    logger.warning(f'device rules check failed: {_e}')

            if cmd_type == 'DATA UPDATE USERINFO':
                pin = payload.get('PIN')
                parts = [f"PIN={pin}"]
                if 'Name' in payload: parts.append(f"Name={payload['Name']}")
                if 'Pri' in payload: parts.append(f"Pri={payload['Pri']}")
                if 'Passwd' in payload: parts.append(f"Passwd={payload['Passwd']}")
                if 'Card' in payload: parts.append(f"Card={payload['Card']}")
                if 'Grp' in payload: parts.append(f"Grp={payload['Grp']}")
                
                # Enabled=0 مع بتّ «معطّل» في Pri: الموظّفُ الموقوف يبقى ببصماته ولا يبصم.
                parts.append(f"Enabled={0 if str(payload.get('Enabled', 1)) in ('0', 'False', 'false') else 1}")
                cmd_str = f"C:{cmd_id}:DATA UPDATE USERINFO\t" + "\t".join(parts)
            
            elif cmd_type == 'DATA UPDATE FINGERTMP':
                pin = payload.get('PIN')
                fid = payload.get('FingerID') or payload.get('FID')
                size = payload.get('Size')
                tmp = payload.get('TMP') or payload.get('Template')
                # ZKTeco standard: Pin, FingerID/FID, Size, Valid, Template/TMP, Type
                parts = [
                    f"Pin={pin}",
                    f"FingerID={fid}",
                    f"Size={size}",
                    f"Valid=1",
                    f"Template={tmp}",
                    "Type=1"
                ]
                cmd_str = f"C:{cmd_id}:DATA UPDATE FINGERTMP\t" + "\t".join(parts)
            
            elif cmd_type == 'DATA UPDATE FACE':
                pin = payload.get('PIN')
                fmt = payload.get('Format')
                size = payload.get('Size')
                tmp = payload.get('TMP') or payload.get('Template')
                # بمفاتيح البروتوكول ومعها رقمُ الوجه (FID): الوجهُ بالأشعّة تحت الحمراء عدّةُ قوالب
                # (0..11)، وكانت تُرسل كلُّها بلا رقمٍ فيكتب بعضُها فوق بعض.
                fid = payload.get('FID', payload.get('FaceID', 0)) or 0
                cmd_str = (f"C:{cmd_id}:DATA UPDATE FACE\tPIN={pin}\tFID={fid}\tSIZE={size or len(tmp or '')}"
                           f"\tVALID=1\tTMP={tmp}")

            elif cmd_type == 'DATA UPDATE BIODATA':
                pin = payload.get('PIN')
                no = payload.get('FingerID') or payload.get('FID') or payload.get('No')
                size = payload.get('Size')
                tmp = payload.get('TMP') or payload.get('Template')
                # النوعُ والإصدار كما حُفظا من الجهاز (وجهٌ Type=9 كان يُرسَل بصمةَ إصبع).
                btype = payload.get('Type') or 1
                major = payload.get('MajorVer') or 13
                minor = payload.get('MinorVer') or 0
                fmt = payload.get('Format') or 0
                cmd_str = (f"C:{cmd_id}:DATA UPDATE BIODATA\tPin={pin}\tNo={no}\tIndex=0\tValid=1\tDuress=0"
                           f"\tType={btype}\tMajorVer={major}\tMinorVer={minor}\tFormat={fmt}\tTmp={tmp}")

            elif cmd_type == 'DATA DELETE USERINFO':
                 cmd_str = f"C:{cmd_id}:DATA DELETE USERINFO PIN={payload.get('PIN')}"

            elif cmd_type in ('DATA DELETE BIODATA', 'DATA DELETE FINGERTMP', 'DATA DELETE FACE'):
                 # مسح بصمات موظف بس (هو بيفضل متسجّل): «DATA DELETE BIODATA Pin=365».
                 cmd_str = f"C:{cmd_id}:{cmd_type} " + "\t".join(f"{k}={v}" for k, v in payload.items())
            
            elif (cmd_type == 'SET TIME'
                  and __import__('utils.device_clock', fromlist=['x']).sends_set_time(conn, device['id']) is False):
                 # «طريقة ضبط الوقت» للجهاز: بيزوّد 8 ساعات (بياخد وقته من هيدر Date) أو «لا ترسل وقتًا».
                 conn.execute("UPDATE adms_commands SET status = 'SKIPPED', updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                              (cmd_id,))
                 adms_protocol_logger.info(f"SET TIME skipped | SN: {sn} | طريقة ضبط الوقت للجهاز")
                 continue

            elif (cmd_type == 'SET TIME' and _clock_self_sync(conn, device['id'])
                  and not __import__('utils.device_clock', fromlist=['x']).sends_set_time(conn, device['id'])
                  and not __import__('utils.device_clock', fromlist=['x']).manual_minutes(conn, device['id'])):
                 # الجهاز بيسأل عن الوقت بنفسه (/iclock/rtdata) — الأمر القديم بيقدّمه ساعة: مايتبعتش.
                 # إلا لو المسؤول حدّد له «تعديل وقت» يدوي: ساعتها بيتبعتله الأمر بالوقت المعدّل، لأن
                 # أجهزة زي BZD مابتسألش عن الوقت تاني بعد أول مرة (حتى بعد إعادة التشغيل).
                 conn.execute("UPDATE adms_commands SET status = 'SKIPPED', updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                              (cmd_id,))
                 adms_protocol_logger.info(f"SET TIME skipped | SN: {sn} | الجهاز بياخد وقته من /iclock/rtdata")
                 continue

            elif cmd_type == 'SET TIME':
                 # الوقت يُحسب لحظة الإرسال لا لحظة إضافة الأمر للطابور.
                 #
                 # كان يُخزَّن في الحمولة عند الإدراج، والأمر ينتظر حتى
                 # يسأل عنه الجهاز — وقد يتأخّر دقائق أو ساعات إن كان
                 # مفصولًا. فتصل الساعةُ قديمةً ويضبط الجهاز نفسه عليها،
                 # وساعته هي مصدر طوابع الحضور: انحرافها يزيح الأجر
                 # تأخيرًا وهميًّا أو عملًا إضافيًّا وهميًّا.
                 # Use standard ADMS format for time sync: SET OPTIONS DateTime=UnixTimestamp
                 #
                 # الرقم = الساعة الظاهرة على السيرفر − «المنطقة الزمنية على الأجهزة» (الإعدادات)،
                 # لا `now().timestamp()`: ذاك يعتمد على منطقة ويندوز، والجهاز بيضيف منطقته هو —
                 # فجهازٌ بيضيف غير المتوقّع كان يطلع ساعة قدّام وكلّ بصماته بساعة زيادة (utils/device_clock).
                 from utils import device_clock
                 unix_time = device_clock.device_epoch(device_id=device['id'], conn=conn)
                 cmd_str = f"C:{cmd_id}:SET OPTIONS DateTime={unix_time}"
                 adms_protocol_logger.info(
                     f"SET TIME sent | SN: {sn} | {cmd_str} | server={datetime.now():%Y-%m-%d %H:%M:%S} "
                     f"zone={device_clock.label(device_clock.offset_minutes(conn))} "
                     f"correction={device_clock.correction_seconds(conn, device['id'])}s")
            
            elif cmd_type.startswith('DATA QUERY'):
                # Many DATA QUERY commands (USERINFO, FINGERTMP) can take PIN=... or other params
                params = []
                if isinstance(payload, dict):
                    for k, v in payload.items():
                        params.append(f"{k}={v}")
                
                param_str = " ".join(params)
                if param_str:
                    # Switch back to space based on tester results
                    cmd_str = f"C:{cmd_id}:{cmd_type} {param_str}"
                else:
                    cmd_str = f"C:{cmd_id}:{cmd_type}"

            # LEGACY / FALLBACK Support
            elif cmd_type == 'ADD_USER':
                pin = payload.get('PIN')
                name = payload.get('Name', '')
                pri = payload.get('Pri', 0)
                passwd = payload.get('Passwd', '')
                card = payload.get('Card', '0')
                
                parts = [f"PIN={pin}", f"Name={name}", f"Pri={pri}", "Enabled=1"]
                if passwd: parts.append(f"Passwd={passwd}")
                if card: parts.append(f"Card={card}")
                
                cmd_str = f"C:{cmd_id}:DATA UPDATE USERINFO\t" + "\t".join(parts)
            elif cmd_type == 'DELETE_USER':
                 cmd_str = f"C:{cmd_id}:DATA DELETE USERINFO PIN={payload.get('PIN')}"
            else:
                 cmd_str = f"C:{cmd_id}:{cmd_type}"
            
            _size = len(cmd_str.encode('utf-8')) + 1
            if commands and _reply_bytes + _size > ADMS_MAX_REPLY_BYTES:
                break                       # الباقي في السؤال الجاي
            _reply_bytes += _size
            commands.append(cmd_str)
            
            # Update status to SENT
            conn.execute('UPDATE adms_commands SET status = "SENT", attempts = COALESCE(attempts, 0) + 1, '
                         'updated_at = CURRENT_TIMESTAMP WHERE id = ?', (cmd_id,))
        if commands:
            print(f" [ADMS] Sending {len(commands)} command(s) to {sn} ({_reply_bytes // 1024} KB)")
            
        conn.commit()
    
    pass # conn.close() removed to prevent leak in Flask g
    
    if commands:
        return "\n".join(commands)
    
    return "OK"

ADMS_COMMANDS_PER_POLL = 1000
ADMS_MAX_REPLY_BYTES = 2 * 1024 * 1024     # رد واحد للجهاز مايعدّيش ٢ ميجا (صور ووشوش)
ADMS_RESEND_AFTER_MIN = 15
ADMS_MAX_ATTEMPTS = 3


def _busy_threads():
    """أسماء الخيوط الشغّالة — مع «database is locked» بتقول مين كان ماسك القاعدة (مزامنة، تعطيل…)."""
    import threading
    names = [t.name for t in threading.enumerate()
             if t.name != 'MainThread' and not t.name.startswith(('waitress', 'Dummy', 'pydevd'))]
    return ', '.join(names[:12]) or '—'


def _commands_per_poll():
    """عدد الأوامر في الرد الواحد — من الإعداد adms_commands_per_poll لو موجود."""
    try:
        from utils.db import get_setting
        v = int(float(get_setting('adms_commands_per_poll', '') or ADMS_COMMANDS_PER_POLL))
        return max(1, min(v, 5000))
    except Exception:
        return ADMS_COMMANDS_PER_POLL


def _requeue_unanswered(conn, device_id):
    """أمر اتبعت (SENT) ومارجعش ردّه في ربع ساعة: يرجع PENDING ويتبعت تاني، ٣ مرات بالكتير،
    وبعدها FAILED. مع ١٠٠٠ أمر في الرد، لو الجهاز اتقفل في النص مايضيعوش."""
    try:
        # قراءة الأول — الكتابة بس لو فيه أوامر فعلًا (كل سؤال من الجهاز كان بيكتب حتى لو مفيش حاجة).
        if not conn.execute(f"""SELECT 1 FROM adms_commands WHERE device_id = ? AND status = 'SENT'
                                AND updated_at < datetime('now', '-{ADMS_RESEND_AFTER_MIN} minutes') LIMIT 1""",
                            (device_id,)).fetchone():
            return
        conn.execute(f"""UPDATE adms_commands SET status = 'FAILED (no reply)', updated_at = CURRENT_TIMESTAMP
                         WHERE device_id = ? AND status = 'SENT' AND COALESCE(attempts, 1) >= ?
                           AND updated_at < datetime('now', '-{ADMS_RESEND_AFTER_MIN} minutes')""",
                     (device_id, ADMS_MAX_ATTEMPTS))
        conn.execute(f"""UPDATE adms_commands SET status = 'PENDING'
                         WHERE device_id = ? AND status = 'SENT' AND COALESCE(attempts, 1) < ?
                           AND updated_at < datetime('now', '-{ADMS_RESEND_AFTER_MIN} minutes')""",
                     (device_id, ADMS_MAX_ATTEMPTS))
    except Exception as e:
        logger.warning(f'requeue unanswered failed: {e} | شغّال دلوقتي: {_busy_threads()}')


@adms_bp.route('/devicecmd', methods=['POST'])
def device_cmd():
    """
    Device reporting command result.
    """
    try:
        data = request.get_data(as_text=True)
        if not data:
            return "OK"

        print(f" [ADMS] Received Command Results: {data}")
        
        # Split by newline (standard for multiple results)
        # Some devices also use & to separate lines? Usually \n
        results = data.strip().split('\n')
        
        conn = get_db_connection()
        for res_line in results:
            if not res_line.strip(): continue
            
            # Parse ID=1&Return=0
            params = {}
            for part in res_line.strip().split('&'):
                if '=' in part:
                    k, v = part.split('=', 1)
                    params[k] = v
            
            cmd_id = params.get('ID')
            ret_val = params.get('Return')
            
            if cmd_id and ret_val:
                status = 'OK' if ret_val == '0' else 'FAILED'
                display_status = status if status == 'OK' else f"FAILED (Code: {ret_val})"
                
                print(f" [ADMS] Updating Command {cmd_id} result: {display_status}")
                conn.execute('UPDATE adms_commands SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?', 
                             (display_status, cmd_id))
        
        conn.commit()
        pass # conn.close() removed to prevent leak in Flask g
        return "OK"
    except Exception as e:
        logger.error(f"CMD Error: {e}", exc_info=True)
        return "ERROR"

def _clock_self_sync(conn, device_id):
    from utils import device_clock
    return device_clock.uses_rtdata(conn, device_id)


@adms_bp.after_request
def _shift_date_header(resp):
    """جهاز «بيزوّد 8 ساعات»: بياخد وقته من هيدر Date — فنبعتهوله متأخّر بالفرق (utils/device_clock)."""
    sn = request.args.get('SN')
    if not sn:
        return resp
    try:
        from utils import device_clock as dcl
        conn = get_db_connection()
        dcl.ensure_schema(conn)
        r = conn.execute("SELECT id FROM fingerprint_devices WHERE device_name = ? AND clock_mode = 'plus8'",
                         (sn,)).fetchone()
        if r:
            resp.headers['Date'] = dcl.shifted_http_date(conn)
    except Exception as e:
        logger.warning(f'Date header shift: {e}')
    return resp


@adms_bp.route('/rtdata', methods=['GET', 'POST'])
def rtdata():
    """Push 3.x: الجهاز بيسأل عن الوقت بنفسه — `?type=time` ← `DateTime=<UTC>,ServerTZ=+0300` (utils/device_clock).

    كانت الصفحة دي مش موجودة (404)، فالأجهزة الأحدث كانت بتعتمد على أمر SET OPTIONS اللي فيرمويرها
    بيفسّره بساعة زيادة.
    """
    from utils import device_clock
    sn = request.args.get('SN')
    kind = (request.args.get('type') or '').strip().lower()
    adms_protocol_logger.info(f"RTDATA: {kind or '-'} | SN: {sn} | IP: {device_addr()} | args={dict(request.args)}")
    if kind != 'time':
        return 'OK'
    conn = get_db_connection()
    try:
        ok, _reason, dev = device_gate(conn, sn)
    except Exception:
        ok, dev = False, None
    reply = device_clock.time_reply(conn=conn, device_id=dev['id'] if (ok and dev is not None) else None)
    if ok and dev is not None:
        device_clock.mark_rtdata(conn, dev['id'])
    adms_protocol_logger.info(f"RTDATA reply | SN: {sn} | {reply} | server={datetime.now():%Y-%m-%d %H:%M:%S}")
    return reply


@adms_bp.route('/registry', methods=['POST', 'GET'])
def registry():
    return "Registry=OK"

@adms_bp.route('/adms/commands')
@login_required
@require_permission('attendance.devices')
def adms_commands_view():
    """View to list ADMS commands"""
    return render_template('adms_commands.html')

@adms_bp.route('/api/adms/commands')
@login_required
@require_permission('attendance.devices')
def get_adms_commands_api():
    """API to fetch ADMS commands for the table"""
    limit = request.args.get('limit', 100, type=int)
    offset = request.args.get('offset', 0, type=int)
    
    conn = get_db_connection()
    # Join with fingerprint_devices to get device names
    query = '''
        SELECT c.*, d.device_name, d.device_ip
        FROM adms_commands c
        LEFT JOIN fingerprint_devices d ON c.device_id = d.id
        ORDER BY c.created_at DESC
        LIMIT ? OFFSET ?
    '''
    rows = conn.execute(query, (limit, offset)).fetchall()
    
    commands = []
    for row in rows:
        commands.append({
            'id': row['id'],
            'device_name': row['device_name'] or 'Unknown',
            'device_ip': row['device_ip'] or 'N/A',
            'command_type': row['command_type'],
            'payload': row['payload'],
            'status': row['status'],
            'created_at': row['created_at'],
            'updated_at': row['updated_at']
        })
    
    total_row = conn.execute('SELECT COUNT(*) as count FROM adms_commands').fetchone()
    total = total_row['count'] if total_row else 0
    pass # conn.close() removed to prevent leak in Flask g
    
    return jsonify({
        'success': True,
        'commands': commands,
        'total': total
    })

@adms_bp.route('/api/adms/commands/clear', methods=['POST'])
@login_required
@require_permission('attendance.edit')
def clear_adms_commands():
    """Clear all ADMS commands"""
    conn = get_db_connection()
    conn.execute('DELETE FROM adms_commands')
    conn.commit()
    pass # conn.close() removed to prevent leak in Flask g
    return jsonify({'success': True, 'message': 'تم مسح جميع الأوامر بنجاح'})

@adms_bp.route('/api/adms/sync_time_all', methods=['POST'])
@login_required
@require_permission('attendance.edit')
def sync_time_all_adms_devices():
    """Queue SET TIME commands for all active ADMS devices"""
    from utils.fingerprint_utils import queue_adms_set_time
    
    conn = get_db_connection()
    try:
        devices = conn.execute('SELECT id FROM fingerprint_devices WHERE is_active = 1 AND is_adms = 1').fetchall()
        if not devices:
            return jsonify({'success': False, 'message': 'لا يوجد أجهزة ADMS نشطة'})
            
        count = 0
        for device in devices:
            if queue_adms_set_time(device['id']):
                count += 1
                
        return jsonify({'success': True, 'message': f'تمت جدولة تحديث الوقت لـ {count} أجهزة'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'خطأ: {str(e)}'})
    finally:
        pass # conn.close() removed to prevent leak in Flask g
@adms_bp.route('/api/adms/sync_all_to_device/<int:device_id>', methods=['POST'])
@login_required
@require_permission('attendance.edit')
def sync_all_to_adms_device(device_id):
    """Queue all active employees to a specific ADMS device"""
    from utils.fingerprint_utils import queue_adms_user_update
    
    conn = get_db_connection()
    try:
        # Check if device is ADMS
        device = conn.execute('SELECT id, is_adms FROM fingerprint_devices WHERE id = ?', (device_id,)).fetchone()
        if not device or not device['is_adms']:
            return jsonify({'success': False, 'message': 'الجهاز غير موجود أو ليس بنظام ADMS'})
        
        # Get all active employees
        employees = conn.execute('SELECT employee_number, name, privilege, password, group_id, card_number FROM employees WHERE is_active = 1').fetchall()
        
        if not employees:
            return jsonify({'success': False, 'message': 'لا يوجد موظفين نشطين للمزامنة'})
        
        # We manually queue for THIS specific device instead of all devices
        cursor = conn.cursor()
        count = 0
        for emp in employees:
            # Reusing payload logic from queue_adms_user_update but restricted to one device
            pin = str(emp['employee_number'])
            name = str(emp['name'])
            
            user_payload = {
                'PIN': pin,
                'Name': name,
                'Pri': int(emp['privilege'] or 0),
                'Passwd': str(emp['password'] or ''),
                'Card': str(emp['card_number'] or '0'),
                'Grp': str(emp['group_id'] or '1')
            }
            
            # 1. User Info
            cursor.execute('''
                INSERT INTO adms_commands (device_id, command_type, payload, status)
                VALUES (?, ?, ?, 'PENDING')
            ''', (device_id, 'DATA UPDATE USERINFO', json.dumps(user_payload)))
            count += 1
            
            # 2. البصمات والوجه — من جداول ADMS الحقيقيّة (كانت من جداول غير موجودة
            # فيُرسَل الموظّفُ بلا بصماته). انظر adms_template_commands.
            from utils.fingerprint_utils import adms_template_commands
            for cmd_type, payload in adms_template_commands(conn, pin, device_id):
                cursor.execute('''
                    INSERT INTO adms_commands (device_id, command_type, payload, status)
                    VALUES (?, ?, ?, 'PENDING')
                ''', (device_id, cmd_type, payload))

        conn.commit()
        return jsonify({'success': True, 'message': f'تمت جدولة {count} موظف للمزامنة لهذا الجهاز'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'خطأ أثناء الجدولة: {str(e)}'})
    finally:
        pass # conn.close() removed to prevent leak in Flask g
