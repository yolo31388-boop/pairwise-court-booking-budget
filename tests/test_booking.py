"""六个线上问题的回归测试。"""
import pytest

from fullstack import pipeline


@pytest.fixture(autouse=True)
def clean_state():
    pipeline.reset()
    pipeline.prepare([
        {"court_id": "C1", "name": "1号场"},
        {"court_id": "C2", "name": "2号场"},
        {"user_id": "team_a", "hours": 100},
        {"user_id": "team_b", "hours": 100},
        {"user_id": "carol", "hours": 2},
    ])
    yield
    pipeline.reset()


def book(user, court="C1", date="2026-12-12", start="18:00", hours=2, **kw):
    rec = {"op": "book", "user_id": user, "court_id": court,
           "date": date, "start": start, "hours": hours}
    rec.update(kw)
    return rec


# 问题 1：两个球队同一时段订到同一片场地
def test_no_double_booking_same_slot():
    [r1, r2] = pipeline.process([
        book("team_a"),
        book("team_b"),
    ])
    assert r1["ok"] is True
    assert r2["ok"] is False
    assert "conflict" in r2["error"]


def test_no_double_booking_partial_overlap():
    [r1, r2] = pipeline.process([
        book("team_a", start="18:00", hours=2),   # 18:00-20:00
        book("team_b", start="19:00", hours=2),   # 19:00-21:00 重叠
    ])
    assert r1["ok"] is True
    assert r2["ok"] is False


def test_different_courts_same_slot_ok():
    [r1, r2] = pipeline.process([
        book("team_a", court="C1"),
        book("team_b", court="C2"),
    ])
    assert r1["ok"] is True and r2["ok"] is True


# 问题 2：订两小时打到两个半，下一场在门口等 -> 场次间强制缓冲
def test_buffer_between_sessions():
    [r1, r2, r3] = pipeline.process([
        book("team_a", start="18:00", hours=2),   # 18:00-20:00
        book("team_b", start="20:00", hours=2),   # 紧贴上一场，被缓冲拒绝
        book("team_b", start="20:30", hours=2),   # 留 30 分钟缓冲，可以订
    ])
    assert r1["ok"] is True
    assert r2["ok"] is False
    assert r3["ok"] is True


def test_overtime_absorbed_by_buffer():
    [r1, r2] = pipeline.process([
        book("team_a", start="18:00", hours=2),
        book("team_b", start="20:30", hours=2),
    ])
    bid_a = r1["booking_ids"][0]
    # 实际打到 20:30（超时 30 分钟），缓冲刚好吸收，下一场 20:30 正常开场
    [out] = pipeline.process([
        {"op": "checkout", "booking_id": bid_a, "actual_end": "20:30"},
    ])
    assert out["ok"] is True
    assert out["overtime_minutes"] == 30
    assert out["absorbed_by_buffer"] is True


# 问题 3：改期之后原时段还显示已订
def test_reschedule_releases_original_slot():
    [r1] = pipeline.process([book("team_a", start="18:00")])
    bid = r1["booking_ids"][0]
    [r2] = pipeline.process([
        {"op": "reschedule", "booking_id": bid, "date": "2026-12-12", "start": "20:30"},
    ])
    assert r2["ok"] is True
    assert r2["released"] == {"date": "2026-12-12", "start": "18:00", "end": "20:00"}
    # 原时段现在可以被别人订到
    [r3] = pipeline.process([book("team_b", start="18:00")])
    assert r3["ok"] is True


def test_reschedule_to_occupied_slot_fails_and_keeps_original():
    [r1, r2] = pipeline.process([
        book("team_a", start="18:00"),
        book("team_b", start="20:30"),
    ])
    bid_a = r1["booking_ids"][0]
    [r3] = pipeline.process([
        {"op": "reschedule", "booking_id": bid_a, "date": "2026-12-12", "start": "20:30"},
    ])
    assert r3["ok"] is False
    # 改期失败，原时段仍归 team_a，别人订不到
    [r4] = pipeline.process([book("carol", start="18:00")])
    assert r4["ok"] is False


# 问题 4：退款到账了，场地却没释放 -> 退款与释放原子完成
def test_cancel_refunds_and_releases_atomically():
    [r1] = pipeline.process([book("team_a", start="18:00")])
    bid = r1["booking_ids"][0]
    pipeline.process([{"op": "pay", "booking_id": bid, "method": "membership_card"}])
    [r2] = pipeline.process([{"op": "cancel", "booking_id": bid}])
    assert r2["ok"] is True
    assert r2["refunded_hours"] == 2.0
    assert r2["card_hours"] == 100.0          # 退款已到账
    assert r2["booking"]["status"] == "cancelled"
    # 场地同步释放：同一时段立刻可订
    [r3] = pipeline.process([book("team_b", start="18:00")])
    assert r3["ok"] is True


# 问题 5：会员卡扣了时长，订单还显示未支付 -> 扣卡与改单原子完成
def test_card_payment_consistent_with_order():
    [r1] = pipeline.process([book("team_a", start="18:00")])
    bid = r1["booking_ids"][0]
    [r2] = pipeline.process([{"op": "pay", "booking_id": bid, "method": "membership_card"}])
    assert r2["ok"] is True
    assert r2["booking"]["paid"] is True
    assert r2["booking"]["status"] == "confirmed"
    assert r2["card_hours"] == 98.0           # 扣了 2 小时，订单同步已支付


def test_card_payment_insufficient_balance_no_partial_state():
    [r1] = pipeline.process([book("carol", start="18:00", hours=5)])
    bid = r1["booking_ids"][0]
    [r2] = pipeline.process([{"op": "pay", "booking_id": bid, "method": "membership_card"}])
    assert r2["ok"] is False                  # carol 只有 2 小时，订 5 小时付不起
    # 卡没扣、单没改：不允许"扣了时长订单还未支付"的中间态
    [r3] = pipeline.process([{"op": "pay", "booking_id": bid, "method": "membership_card"}])
    assert r3["ok"] is False
    assert r3["error"].startswith("insufficient")


# 问题 6：同一人连订周末黄金时段四周且不到场
def test_prime_time_recurring_limited():
    # 2026-12-12 是周六，18:00 属于黄金时段；连订 4 周被拒绝
    [r1] = pipeline.process([book("team_a", date="2026-12-12", start="18:00",
                                  recurring_weeks=4)])
    assert r1["ok"] is False
    assert "prime" in r1["error"]
    # 上限内（2 周）可以订
    [r2] = pipeline.process([book("team_a", date="2026-12-12", start="18:00",
                                  recurring_weeks=2)])
    assert r2["ok"] is True
    assert len(r2["booking_ids"]) == 2
    # 已持有 2 周黄金时段，再订第 3 周也被拒
    [r3] = pipeline.process([book("team_a", date="2026-12-26", start="18:00")])
    assert r3["ok"] is False


def test_no_show_auto_cancels_future_bookings():
    # 非黄金时段连订 4 周
    [r1] = pipeline.process([book("team_a", date="2026-12-14", start="12:00",
                                  recurring_weeks=4)])
    assert r1["ok"] is True
    ids = r1["booking_ids"]
    for bid in ids:
        pipeline.process([{"op": "pay", "booking_id": bid, "method": "membership_card"}])
    # 连续两场爽约，达到上限
    [n1] = pipeline.process([{"op": "no_show", "booking_id": ids[0]}])
    assert n1["ok"] is True and "auto_cancelled" not in n1
    [n2] = pipeline.process([{"op": "no_show", "booking_id": ids[1]}])
    assert n2["ok"] is True
    # 剩余未来订单被自动取消
    assert set(n2["auto_cancelled"]) == {ids[2], ids[3]}
    # 取消后时段释放，别人可以订
    [r2] = pipeline.process([book("team_b", date="2026-12-28", start="12:00")])
    assert r2["ok"] is True


# 接口约定
def test_interface_contract():
    assert pipeline.process([]) == []
    out = pipeline.process([book("team_a")])
    assert len(out) == 1
    pipeline.reset()
    pipeline.prepare([{"court_id": "C1"}, {"user_id": "team_a", "hours": 100}])
    out2 = pipeline.process([book("team_a")])
    assert len(out2) == 1 and out2[0]["ok"] is True
