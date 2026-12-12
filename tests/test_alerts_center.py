"""مركز الإشعارات (/alerts): كل التنبيهات في صفحة واحدة."""
from datetime import date, timedelta

from tests.test_eos_kuwait_reasons import env, web  # noqa: F401


def test_page_lists_every_issue_type(web):
    c, conn = web
    from utils import device_access as da
    # موقوف بالغلط وبيبصم
    conn.execute("UPDATE employees SET is_active=0 WHERE id=1")
    da.record_ignored(conn, 1, 1, (date.today() - timedelta(days=2)).isoformat() + ' 15:00:00')
    # إنهاء خدمة مكرر + تاريخ نهاية قبل التعيين
    for _ in range(2):
        conn.execute("INSERT INTO end_of_service_records (employee_id, termination_date, reason, years_of_service,"
                     " reward_amount, net_payout) VALUES (2,'2015-01-01','resignation',1,0,0)")
    conn.execute("UPDATE employees SET is_active=0, end_of_service_date='2015-01-01' WHERE id=2")
    # موقوف من غير إنهاء خدمة (مش بيبصم)
    conn.execute("UPDATE employees SET is_active=0 WHERE id=3")
    conn.commit()
    html = c.get('/alerts').get_data(as_text=True)
    assert 'مركز الإشعارات' in html
    assert 'لسه شغال: فعّله وارجع بصماته' in html
    assert 'سجلات إنهاء خدمة' in html
    assert 'تاريخ إنهاء الخدمة قبل تاريخ التعيين' in html
    assert 'موقوف من غير إنهاء خدمة' in html
    assert 'إشعاراتي' in html
    d = c.get('/api/alerts/count').get_json()
    assert d['success'] and d['total'] >= 4 and d['urgent'] >= 2


def test_clean_database_shows_no_alerts(web):
    c, conn = web
    d = c.get('/api/alerts/count').get_json()
    assert d['total'] == 0
    assert 'مفيش تنبيهات' in c.get('/alerts').get_data(as_text=True)


def test_link_in_layout(web):
    c, conn = web
    html = c.get('/eos/list').get_data(as_text=True)
    assert 'alertsCenterBadge' in html and '/alerts' in html
