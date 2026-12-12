# -*- coding: utf-8 -*-
"""«طريقة ضبط الوقت» لكل جهاز (utils/device_clock): جهاز BZD5254400350 فضل متقدّم ٥ ساعات بعد أمر ضبط
وصله — فيرمويره بياخد الوقت من هيدر Date ويزوّد ٨ ساعات. فالجهاز ده بياخد Date متأخّر بالفرق."""
import importlib
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from tests.test_device_access import env  # noqa: F401
from tests.test_device_clock import adms, _sent_epoch  # noqa: F401

DID = 2


def _date(c, sn='SNADMS1'):
    """None = مفيش Date من التطبيق (waitress بيحط الوقت الحالي في التشغيل الحقيقي)."""
    h = c.get(f'/iclock/getrequest?SN={sn}').headers.get('Date')
    return parsedate_to_datetime(h) if h else None


def test_plus8_device_gets_a_date_header_late_by_the_difference(adms):
    c, con = adms
    from utils import device_clock as dc
    now = datetime.now(timezone.utc)
    assert _date(c) is None                                    # «تلقائي»: Date عادي من waitress
    dc.set_mode(con, DID, 'plus8')
    shifted = _date(c)
    assert abs((now - shifted).total_seconds() - 5 * 3600) < 5
    # الجهاز بيزوّد ٨ ساعات ← بيطلع بتوقيت الكويت (+3)
    assert abs(((shifted + timedelta(hours=8)) - (now + timedelta(hours=3))).total_seconds()) < 5


def test_other_devices_keep_the_normal_date(adms):
    c, con = adms
    from utils import device_clock as dc
    dc.set_mode(con, DID, 'plus8')
    assert _date(c, 'OTHER_SN') is None


def test_plus8_and_none_skip_set_time_and_reset_the_manual_offset(adms):
    c, con = adms
    from utils import device_clock as dc
    from utils.fingerprint_utils import queue_adms_set_time
    dc.set_manual(con, DID, -600)
    for mode in ('plus8', 'none'):
        dc.set_mode(con, DID, mode)
        assert dc.manual_minutes(con, DID) == 0
        queue_adms_set_time(DID)
        body = c.get('/iclock/getrequest?SN=SNADMS1').get_data(as_text=True)
        assert 'SET OPTIONS DateTime' not in body
    assert {r[0] for r in con.execute("SELECT status FROM adms_commands WHERE command_type='SET TIME'")} == {'SKIPPED'}


def test_command_mode_sends_set_time_even_to_a_self_syncing_device(adms):
    c, con = adms
    from utils import device_clock as dc
    c.get('/iclock/rtdata?SN=SNADMS1&type=time')
    dc.set_mode(con, DID, 'command')
    from utils.fingerprint_utils import queue_adms_set_time
    queue_adms_set_time(DID)
    assert _sent_epoch(c, con)


def test_a_device_ahead_by_exactly_the_firmware_difference_is_suggested_plus8(adms):
    c, con = adms
    from utils import device_clock as dc
    con.execute('UPDATE fingerprint_devices SET clock_skew_seconds = ? WHERE id = ?', (5 * 3600 + 40, DID))
    assert dc.suggested_mode(con, DID) == 'plus8'
    con.execute('UPDATE fingerprint_devices SET clock_skew_seconds = 3600 WHERE id = ?', (DID,))
    assert dc.suggested_mode(con, DID) is None


def test_no_auto_correction_is_learned_in_plus8(adms):
    c, con = adms
    from utils import device_clock as dc
    dc.set_mode(con, DID, 'plus8')
    future = (datetime.now() + timedelta(hours=5)).strftime('%Y-%m-%d %H:%M:%S')
    dc.record_skew(con, DID, f'1\t{future}\t0\t1')
    assert dc.correction_seconds(con, DID) == 0


def test_firmware_is_remembered_from_info(adms):
    c, con = adms
    c.get('/iclock/getrequest?SN=SNADMS1&INFO=Ver%208.0.4.3-20190220,10,5,100,192.168.1.5,10,7,12,0,111')
    assert con.execute('SELECT device_firmware FROM fingerprint_devices WHERE id=?', (DID,)).fetchone()[0] \
        == 'Ver 8.0.4.3-20190220'


def test_settings_page_saves_the_mode(env, adms):
    db, da, con = env
    import utils.auth as auth
    importlib.reload(auth)
    auth.get_current_license_info = lambda: {'ok': True}
    import app as A
    importlib.reload(A)
    A.app.before_request_funcs[None] = [f for f in A.app.before_request_funcs.get(None, [])
                                        if f.__name__ not in ('check_license_globally', 'enforce_plan_features')]
    c = A.app.test_client()
    uid = con.execute("SELECT id FROM users WHERE username = 'admin'").fetchone()[0]
    with c.session_transaction() as s:
        s.update({'user_id': uid, 'role': 'admin', 'username': 'admin'})
    r = c.post('/settings/device-clock', data={'mode_device': str(DID), f'mode_{DID}': 'plus8'})
    assert r.status_code == 302
    from utils import device_clock as dc
    assert dc.clock_mode(con, DID) == 'plus8'
    html = c.get('/settings').get_data(as_text=True)
    assert 'جهاز قديم بيزوّد 8 ساعات' in html
    assert c.post('/settings/device-clock', data={'mode_device': str(DID), f'mode_{DID}': 'x'}).status_code == 302
    assert dc.clock_mode(con, DID) == 'plus8'


def test_sync_all_button_follows_each_device_mode(adms):
    c, con = adms
    from utils import device_clock as dc
    con.execute("DELETE FROM adms_commands"); con.commit()
    plans, msg = dc.queue_time_sync(con, [DID])
    assert plans['send'] == [DID] and 'أمر ضبط' in msg
    con.execute("DELETE FROM adms_commands"); con.commit()
    dc.set_mode(con, DID, 'plus8')
    plans, msg = dc.queue_time_sync(con, [DID])
    assert plans['header'] == [DID] and 'بيزوّد 8' in msg
    assert not con.execute("SELECT 1 FROM adms_commands WHERE command_type='SET TIME'").fetchone()
