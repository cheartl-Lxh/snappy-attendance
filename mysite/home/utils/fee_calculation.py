from decimal import Decimal
from django.db import transaction


BILLABLE_STATUSES = ('present', 'late')


def select_price_per_student(rate_rules, enrolled_count, session_date=None):
    """纯函数：根据班级正式报名人数与生效日期匹配单人单价（元/人/节）。

    - enrolled_count <= 0 时返回 Decimal('0.00')，不做兜底计费。
    - 仅匹配 effective_from <= session_date <= effective_to 的规则。
    - 同一档位调价时取最新 effective_from（及最新 id）。
    - 若报名人数高于所有已配档位上限，取最高人数档位。
    """
    if enrolled_count is None or enrolled_count <= 0:
        return Decimal('0.00')

    eligible = []
    for rule in rate_rules:
        eff_from = getattr(rule, 'effective_from', None)
        eff_to = getattr(rule, 'effective_to', None)
        if session_date is not None:
            if eff_from is not None and eff_from > session_date:
                continue
            if eff_to is not None and eff_to < session_date:
                continue
        eligible.append(rule)

    if not eligible:
        return Decimal('0.00')

    # 按生效日期倒序、id倒序，优先匹配最新规则
    eligible.sort(
        key=lambda r: (
            getattr(r, 'effective_from', None) or 0,
            getattr(r, 'id', 0) or 0,
        ),
        reverse=True,
    )

    for rule in eligible:
        if rule.min_students <= enrolled_count <= rule.max_students:
            price = getattr(rule, 'price_per_student', None)
            if price is None or price == Decimal('0.00'):
                price = getattr(rule, 'rate_per_hour', None)
            return Decimal(str(price or '0.00')).quantize(Decimal('0.01'))

    # 人数超过最大档位时，使用上限最高档位
    highest_rule = max(
        eligible,
        key=lambda r: (
            r.max_students,
            getattr(r, 'effective_from', None) or 0,
            getattr(r, 'id', 0) or 0,
        ),
    )
    price = getattr(highest_rule, 'price_per_student', None)
    if price is None or price == Decimal('0.00'):
        price = getattr(highest_rule, 'rate_per_hour', None)
    return Decimal(str(price or '0.00')).quantize(Decimal('0.01'))


def compute_session_billing(enrolled_count, billable_count, unit_price):
    """纯函数：按定档单价与实际计费签到人数计算本节总额。

    只有签到的人计费；无人签到（billable_count <= 0）返回 0.00。
    """
    if billable_count is None or billable_count <= 0:
        return Decimal('0.00')
    price = Decimal(str(unit_price or '0.00')).quantize(Decimal('0.01'))
    if price <= Decimal('0.00'):
        return Decimal('0.00')
    return (price * Decimal(billable_count)).quantize(Decimal('0.01'))


def _get_applicable_rate(session, enrolled_count):
    """兼容旧调用签名：返回给定人数与课次日期适用的每人单价。"""
    rules = list(session.course.rate_rules.all())
    return select_price_per_student(rules, enrolled_count, session_date=session.date)


def calculate_session_fee(session, force_recompute_tier=False):
    """计算并持久化单次课费用（定档人数按班级正式报名人数，补录不改已定单价）。

    规则：
    1. 档位依据为班级当前正式报名人数（不含试听与已退班），非当天出勤人数。
    2. 插班/退班仅影响新课次，已计算过的课次保留 SessionFee 快照单价，不追溯修改。
    3. 只有已签到/迟到且非试听的学生计费；缺席/请假/试听均为 0 元。
    4. 无计费签到人数时总费用为 0 元，不做任何兜底计费。
    """
    from ..models import SessionFee

    with transaction.atomic():
        existing_fee = SessionFee.objects.filter(session=session).first()
        records = list(session.attendance_records.select_related('student').all())

        billable_records = [
            r for r in records
            if r.status in BILLABLE_STATUSES and not r.is_trial
        ]
        billable_count = len(billable_records)

        if (
            existing_fee is not None
            and not force_recompute_tier
            and existing_fee.enrolled_count > 0
            and existing_fee.applicable_rate > Decimal('0.00')
        ):
            enrolled_count = existing_fee.enrolled_count
            unit_price = Decimal(str(existing_fee.applicable_rate)).quantize(Decimal('0.01'))
        else:
            enrolled_count = session.course.active_regular_enrollment_count()
            unit_price = _get_applicable_rate(session, enrolled_count)

        total_fee = compute_session_billing(enrolled_count, billable_count, unit_price)

        # 回填每条签到记录的锁定单价与应交金额
        for r in records:
            if r.status in BILLABLE_STATUSES and not r.is_trial:
                r.unit_price = unit_price
                r.calculated_fee = unit_price
            else:
                r.unit_price = Decimal('0.00')
                r.calculated_fee = Decimal('0.00')
            r.save(update_fields=['unit_price', 'calculated_fee'])

        if billable_count == 0:
            notes = f"定档人数: {enrolled_count}人, 无计费签到记录, 总费用: ¥0.00"
        else:
            trial_count = sum(1 for r in records if r.is_trial and r.status in BILLABLE_STATUSES)
            trial_note = f", 试听免费: {trial_count}人" if trial_count else ""
            notes = (
                f"定档人数: {enrolled_count}人, 单价: ¥{unit_price}/人/节, "
                f"计费签到: {billable_count}人{trial_note}, 总费用: ¥{total_fee}"
            )

        SessionFee.objects.update_or_create(
            session=session,
            defaults={
                'enrolled_count': enrolled_count,
                'attendance_count': billable_count,
                'applicable_rate': unit_price,
                'calculated_fee': total_fee,
                'notes': notes,
            },
        )
        return float(total_fee)
