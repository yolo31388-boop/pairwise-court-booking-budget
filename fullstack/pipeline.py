"""场馆场地预订业务流水线。

对外接口（保持现有约定）：
- prepare(items)：可选的批量预处理，用于登记场地 / 会员卡。
- process(batch, options=None)：处理一批业务记录，返回与 batch 等长的结果列表。
- reset()：清理跨批状态。

本实现针对以下线上问题逐一修复：

1. 两个球队同一时段订到同一片场地
   -> 订场前做冲突检测：同一场地的有效订单（待支付/已确认）时段
      不得重叠，重叠即拒绝，后到者拿不到场地。

2. 订了两小时实际打到两个半小时，下一场只能在门口等
   -> 场次之间强制 BUFFER_MINUTES 分钟缓冲（清场/换场时间），
      订场冲突检测把缓冲计入；超时在场在缓冲内被吸收，
      不会顶到下一场的开场时间。

3. 改期之后原时段还显示已订
   -> 改期是一个原子操作：先校验新时段可用，再一次性更新订单，
      原时段随订单迁移立即释放，不会出现"新旧都占"。

4. 退款到账了，场地却没释放
   -> 取消是一个原子操作：退款（会员卡时长退回）与释放场地
      在同一状态迁移内完成，不存在只退不放。

5. 会员卡扣了时长，订单还显示未支付
   -> 会员卡支付先校验余额，再在同一操作中扣时长并把订单
      置为已支付；任一步失败则都不发生，杜绝"扣了钱没改单"。

6. 周末黄金时段被同一个人连订四周，现场一个人没来
   -> 两道闸：a) 黄金时段（周末晚间）同一用户连订周数设上限；
      b) 爽约累计达到上限后，自动取消该用户全部未来订单并退款。

记录格式（process 的 batch 元素，均为 dict，按 "op" 分发）：

- {"op": "register_court", "court_id": "C1", "name": ...?}
- {"op": "register_card", "user_id": "u1", "hours": 10}
- {"op": "book", "user_id", "court_id", "date": "YYYY-MM-DD",
   "start": "HH:MM", "hours": 2, "recurring_weeks": 1?}
- {"op": "pay", "booking_id", "method": "membership_card"}
- {"op": "reschedule", "booking_id", "date", "start", "hours"?}
- {"op": "cancel", "booking_id"}
- {"op": "checkout", "booking_id", "actual_end": "HH:MM"}
- {"op": "no_show", "booking_id"}

每个结果都是 dict，至少包含 {"ok": bool, "op": ...}；失败时含 "error"。
"""

from datetime import date as _date

# ---- 业务常量 ---------------------------------------------------------------

BUFFER_MINUTES = 30          # 场次间缓冲：清场/换场时间（修复问题 2）
PRIME_MAX_RECURRING_WEEKS = 2  # 黄金时段同一用户最多连订周数（修复问题 6）
MAX_RECURRING_WEEKS = 8      # 非黄金时段连订上限，防止无限占位
NO_SHOW_LIMIT = 2            # 累计爽约达到该次数即取消未来订单（修复问题 6）
PRIME_START = 18 * 60        # 黄金时段：周末 18:00-21:00 开场
PRIME_END = 21 * 60

ACTIVE_STATUSES = ("pending_payment", "confirmed")

# ---- 跨批状态（reset 清理） --------------------------------------------------

_STATE = None


def _state():
    global _STATE
    if _STATE is None:
        _STATE = {
            "courts": {},     # court_id -> {"court_id", "name"}
            "cards": {},      # user_id -> 剩余时长（小时）
            "bookings": {},   # booking_id -> booking dict
            "no_shows": {},   # user_id -> 累计爽约次数
            "seq": 0,
        }
    return _STATE


def reset():
    """清理跨批状态。"""
    global _STATE
    _STATE = None


# ---- 工具 -------------------------------------------------------------------


def _parse_time(value):
    """"HH:MM" -> 分钟数；非法输入抛 ValueError。"""
    if isinstance(value, (int, float)):
        return int(value)
    parts = str(value).strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"invalid time: {value!r}")
    h, m = int(parts[0]), int(parts[1])
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError(f"invalid time: {value!r}")
    return h * 60 + m


def _fmt_time(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _parse_date(value):
    if isinstance(value, _date):
        return value
    return _date.fromisoformat(str(value).strip())


def _is_prime(day, start_min):
    """周末（周六/周日）晚间开场视为黄金时段。"""
    return day.weekday() >= 5 and PRIME_START <= start_min < PRIME_END


def _booking_view(b):
    return {
        "booking_id": b["booking_id"],
        "user_id": b["user_id"],
        "court_id": b["court_id"],
        "date": b["date"].isoformat(),
        "start": _fmt_time(b["start"]),
        "end": _fmt_time(b["end"]),
        "hours": b["hours"],
        "status": b["status"],
        "paid": b["paid"],
        "prime": b["prime"],
    }


def _overlaps(a_start, a_end, b_start, b_end):
    """时段冲突判定，含缓冲时间（修复问题 1、2）。"""
    return a_start < b_end + BUFFER_MINUTES and b_start < a_end + BUFFER_MINUTES


def _find_conflict(st, court_id, day, start, end, exclude_id=None):
    for b in st["bookings"].values():
        if b["booking_id"] == exclude_id:
            continue
        if b["status"] not in ACTIVE_STATUSES:
            continue
        if b["court_id"] != court_id or b["date"] != day:
            continue
        if _overlaps(start, end, b["start"], b["end"]):
            return b
    return None


def _user_prime_weeks(st, user_id):
    """该用户已持有（有效订单）的黄金时段 周 集合：{(iso_year, iso_week)}。"""
    weeks = set()
    for b in st["bookings"].values():
        if b["user_id"] != user_id or b["status"] not in ACTIVE_STATUSES:
            continue
        if b["prime"]:
            iso = b["date"].isocalendar()
            weeks.add((iso[0], iso[1]))
    return weeks


def _new_booking(st, user_id, court_id, day, start, hours):
    st["seq"] += 1
    booking = {
        "booking_id": f"B{st['seq']:04d}",
        "user_id": user_id,
        "court_id": court_id,
        "date": day,
        "start": start,
        "end": start + int(round(hours * 60)),
        "hours": hours,
        "status": "pending_payment",
        "paid": False,
        "payment_method": None,
        "prime": _is_prime(day, start),
    }
    st["bookings"][booking["booking_id"]] = booking
    return booking


# ---- 各操作 -----------------------------------------------------------------


def _op_register_court(rec, st):
    court_id = rec.get("court_id")
    if not court_id:
        return {"ok": False, "error": "missing court_id"}
    st["courts"][court_id] = {"court_id": court_id, "name": rec.get("name", court_id)}
    return {"ok": True, "court_id": court_id}


def _op_register_card(rec, st):
    user_id = rec.get("user_id")
    hours = rec.get("hours")
    if not user_id or hours is None:
        return {"ok": False, "error": "missing user_id or hours"}
    st["cards"][user_id] = st["cards"].get(user_id, 0.0) + float(hours)
    return {"ok": True, "user_id": user_id, "card_hours": st["cards"][user_id]}


def _op_book(rec, st):
    user_id = rec.get("user_id")
    court_id = rec.get("court_id")
    try:
        day = _parse_date(rec.get("date"))
        start = _parse_time(rec.get("start"))
    except (TypeError, ValueError) as exc:
        return {"ok": False, "error": f"invalid date/start: {exc}"}
    hours = rec.get("hours", rec.get("duration_hours"))
    if not user_id or not court_id or hours is None:
        return {"ok": False, "error": "missing user_id/court_id/hours"}
    hours = float(hours)
    if hours <= 0:
        return {"ok": False, "error": "hours must be positive"}
    if court_id not in st["courts"]:
        return {"ok": False, "error": f"unknown court: {court_id}"}

    recurring = int(rec.get("recurring_weeks") or 1)
    if recurring < 1:
        return {"ok": False, "error": "recurring_weeks must be >= 1"}
    if recurring > MAX_RECURRING_WEEKS:
        return {"ok": False, "error": f"recurring_weeks exceeds limit {MAX_RECURRING_WEEKS}"}

    prime = _is_prime(day, start)
    if prime and recurring > PRIME_MAX_RECURRING_WEEKS:
        # 修复问题 6：黄金时段限制连订，防止个别人长期垄断
        return {
            "ok": False,
            "error": (
                f"prime slot recurring limited to {PRIME_MAX_RECURRING_WEEKS} weeks, "
                f"got {recurring}"
            ),
        }

    end = start + int(round(hours * 60))

    # 修复问题 6：同一用户持有黄金时段的周数也设上限（含本次连订）
    if prime:
        held = _user_prime_weeks(st, user_id)
        incoming = set()
        for w in range(recurring):
            iso = _date.fromordinal(day.toordinal() + 7 * w).isocalendar()
            incoming.add((iso[0], iso[1]))
        if len(held | incoming) > PRIME_MAX_RECURRING_WEEKS:
            return {
                "ok": False,
                "error": (
                    f"user already holds prime slots in {len(held)} week(s); "
                    f"limit is {PRIME_MAX_RECURRING_WEEKS}"
                ),
            }

    # 修复问题 1：逐周做冲突检测（含缓冲），任何一周冲突则整单拒绝，
    # 不会出现"部分成功"导致两队撞场。
    slots = []
    for w in range(recurring):
        d = _date.fromordinal(day.toordinal() + 7 * w)
        conflict = _find_conflict(st, court_id, d, start, end)
        if conflict is not None:
            return {
                "ok": False,
                "error": (
                    f"time conflict on {d.isoformat()} with "
                    f"{conflict['booking_id']} "
                    f"({_fmt_time(conflict['start'])}-{_fmt_time(conflict['end'])}, "
                    f"buffer {BUFFER_MINUTES}min)"
                ),
            }
        slots.append(d)

    bookings = [_new_booking(st, user_id, court_id, d, start, hours) for d in slots]
    return {
        "ok": True,
        "bookings": [_booking_view(b) for b in bookings],
        "booking_ids": [b["booking_id"] for b in bookings],
    }


def _op_pay(rec, st):
    booking = st["bookings"].get(rec.get("booking_id"))
    if booking is None:
        return {"ok": False, "error": "booking not found"}
    if booking["status"] not in ACTIVE_STATUSES:
        return {"ok": False, "error": f"cannot pay booking in status {booking['status']}"}
    if booking["paid"]:
        return {"ok": False, "error": "booking already paid"}

    method = rec.get("method", "membership_card")
    if method == "membership_card":
        user_id = booking["user_id"]
        balance = st["cards"].get(user_id, 0.0)
        cost = booking["hours"]
        if balance < cost:
            # 余额不足：什么都不发生，订单保持未支付，卡也不扣
            return {
                "ok": False,
                "error": f"insufficient card hours: need {cost}, have {balance}",
            }
        # 修复问题 5：扣卡与置为已支付在同一状态迁移内完成
        st["cards"][user_id] = balance - cost
        booking["paid"] = True
        booking["payment_method"] = "membership_card"
        booking["status"] = "confirmed"
        return {
            "ok": True,
            "booking": _booking_view(booking),
            "card_hours": st["cards"][user_id],
        }
    return {"ok": False, "error": f"unsupported payment method: {method}"}


def _op_reschedule(rec, st):
    booking = st["bookings"].get(rec.get("booking_id"))
    if booking is None:
        return {"ok": False, "error": "booking not found"}
    if booking["status"] not in ACTIVE_STATUSES:
        return {"ok": False, "error": f"cannot reschedule booking in status {booking['status']}"}
    try:
        day = _parse_date(rec.get("date"))
        start = _parse_time(rec.get("start"))
    except (TypeError, ValueError) as exc:
        return {"ok": False, "error": f"invalid date/start: {exc}"}
    hours = float(rec.get("hours", booking["hours"]))
    end = start + int(round(hours * 60))

    # 先确认新时段可用（排除自身），再迁移 —— 原子改期
    conflict = _find_conflict(st, booking["court_id"], day, start, end,
                              exclude_id=booking["booking_id"])
    if conflict is not None:
        return {
            "ok": False,
            "error": (
                f"time conflict on {day.isoformat()} with {conflict['booking_id']} "
                f"({_fmt_time(conflict['start'])}-{_fmt_time(conflict['end'])}, "
                f"buffer {BUFFER_MINUTES}min)"
            ),
        }

    # 修复问题 3：订单整体迁移，原时段立即释放，不会残留"已订"
    released = {
        "date": booking["date"].isoformat(),
        "start": _fmt_time(booking["start"]),
        "end": _fmt_time(booking["end"]),
    }
    booking["date"] = day
    booking["start"] = start
    booking["end"] = end
    booking["hours"] = hours
    booking["prime"] = _is_prime(day, start)
    return {"ok": True, "booking": _booking_view(booking), "released": released}


def _refund(booking, st):
    """已支付订单退款（会员卡时长原路退回）。与状态变更同处一个操作内。"""
    if booking["paid"] and booking["payment_method"] == "membership_card":
        user_id = booking["user_id"]
        st["cards"][user_id] = st["cards"].get(user_id, 0.0) + booking["hours"]
        booking["paid"] = False
        return st["cards"][user_id]
    return None


def _op_cancel(rec, st):
    booking = st["bookings"].get(rec.get("booking_id"))
    if booking is None:
        return {"ok": False, "error": "booking not found"}
    if booking["status"] not in ACTIVE_STATUSES:
        return {"ok": False, "error": f"cannot cancel booking in status {booking['status']}"}
    # 修复问题 4：退款与释放场地在同一操作中完成 —— 状态一旦变为
    # cancelled，冲突检测即不再占用该时段，退款同步到账。
    refunded_to = _refund(booking, st)
    booking["status"] = "cancelled"
    result = {
        "ok": True,
        "booking": _booking_view(booking),
        "released": {
            "date": booking["date"].isoformat(),
            "start": _fmt_time(booking["start"]),
            "end": _fmt_time(booking["end"]),
        },
    }
    if refunded_to is not None:
        result["refunded_hours"] = booking["hours"]
        result["card_hours"] = refunded_to
    return result


def _op_checkout(rec, st):
    booking = st["bookings"].get(rec.get("booking_id"))
    if booking is None:
        return {"ok": False, "error": "booking not found"}
    if booking["status"] not in ACTIVE_STATUSES:
        return {"ok": False, "error": f"cannot checkout booking in status {booking['status']}"}
    try:
        actual_end = _parse_time(rec.get("actual_end"))
    except (TypeError, ValueError) as exc:
        return {"ok": False, "error": f"invalid actual_end: {exc}"}

    overtime = max(0, actual_end - booking["end"])
    booking["status"] = "completed"
    booking["actual_end"] = actual_end
    result = {"ok": True, "booking": _booking_view(booking), "overtime_minutes": overtime}
    if overtime:
        # 修复问题 2：缓冲时间吸收超时，下一场无需在门口等；
        # 超出缓冲才标记为严重超时（可用于计费/警告）。
        result["absorbed_by_buffer"] = overtime <= BUFFER_MINUTES
        if overtime > BUFFER_MINUTES:
            result["warning"] = (
                f"overtime {overtime}min exceeds buffer {BUFFER_MINUTES}min"
            )
    return result


def _op_no_show(rec, st):
    booking = st["bookings"].get(rec.get("booking_id"))
    if booking is None:
        return {"ok": False, "error": "booking not found"}
    if booking["status"] not in ACTIVE_STATUSES:
        return {"ok": False, "error": f"cannot mark no-show in status {booking['status']}"}
    booking["status"] = "no_show"
    user_id = booking["user_id"]
    st["no_shows"][user_id] = st["no_shows"].get(user_id, 0) + 1
    count = st["no_shows"][user_id]

    result = {"ok": True, "booking": _booking_view(booking), "no_show_count": count}
    if count >= NO_SHOW_LIMIT:
        # 修复问题 6：累计爽约达上限，自动取消该用户全部未来有效订单并退款
        cancelled = []
        for b in st["bookings"].values():
            if b["user_id"] == user_id and b["status"] in ACTIVE_STATUSES:
                _refund(b, st)
                b["status"] = "cancelled"
                cancelled.append(b["booking_id"])
        result["auto_cancelled"] = cancelled
    return result


_OPS = {
    "register_court": _op_register_court,
    "register_card": _op_register_card,
    "book": _op_book,
    "pay": _op_pay,
    "reschedule": _op_reschedule,
    "cancel": _op_cancel,
    "checkout": _op_checkout,
    "no_show": _op_no_show,
}


# ---- 对外接口 ---------------------------------------------------------------


def prepare(items):
    """可选的批量预处理：登记场地 / 会员卡等基础数据。

    items 中 {"court_id": ...} 视为场地，{"user_id", "hours"} 视为会员卡，
    也接受显式 {"op": "register_court" | "register_card", ...} 形式。
    """
    st = _state()
    count = 0
    for item in items or []:
        rec = dict(item)
        op = rec.get("op")
        if op in ("register_court", "register_card"):
            pass
        elif "card_hours" in rec or ("user_id" in rec and "hours" in rec):
            rec = {"op": "register_card", "user_id": rec["user_id"],
                   "hours": rec.get("hours", rec.get("card_hours"))}
        elif "court_id" in rec:
            rec = {"op": "register_court", "court_id": rec["court_id"],
                   "name": rec.get("name")}
        else:
            continue
        handler = _OPS.get(rec["op"])
        if handler is not None and handler(rec, st).get("ok"):
            count += 1
    return {"ok": True, "prepared": count}


def process(batch, options=None):
    """处理一批业务记录，返回与 batch 等长的结果列表。"""
    st = _state()
    results = []
    for rec in batch or []:
        if not isinstance(rec, dict):
            results.append({"ok": False, "error": "record must be a dict"})
            continue
        op = rec.get("op")
        handler = _OPS.get(op)
        if handler is None:
            results.append({"ok": False, "op": op, "error": f"unknown op: {op}"})
            continue
        try:
            result = handler(rec, st)
        except Exception as exc:  # 单条失败不影响整批
            results.append({"ok": False, "op": op, "error": f"{type(exc).__name__}: {exc}"})
            continue
        result.setdefault("op", op)
        results.append(result)
    return results
