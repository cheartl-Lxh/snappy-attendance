from decimal import Decimal
from django.db import transaction


BILLABLE_STATUSES = ('present', 'late')


def _extract_rule_price(rule):
    price = getattr(rule, 'price_per_student', None)
    if price is None or price == Decimal('0.00'):
        price = getattr(rule, 'rate_per_hour', None)
    return Decimal(str(price or '0.00')).quantize(Decimal('0.01'))


def select_price_per_student(rate_rules, tier_count, session_date=None):
    """纯函数：根据单节课定档人数与生效日期匹配单人单价（元/人/节）。

    - tier_count <= 0 时返回 Decimal('0.00')，不做兜底计费。
    - 优先匹配 effective_from <= session_date <= effective_to 的规则。
    - 若历史课次早于所有已配置规则的生效起始日（如今天刚录入规则来算上月课次），
      自动回退到最早生效的一批规则，避免误算为 ¥0.00。
    - 同一档位调价时取最新 effective_from（及最新 id）。
    - 若定档人数高于所有已配档位上限，取最高人数档位。
    """
    if tier_count is None or tier_count <= 0:
        return Decimal('0.00')

    rules_list = list(rate_rules)
    if not rules_list:
        return Decimal('0.00')

    eligible = []
    for rule in rules_list:
        eff_from = getattr(rule, 'effective_from', None)
        eff_to = getattr(rule, 'effective_to', None)
        if session_date is not None:
            if eff_from is not None and eff_from > session_date:
                continue
            if eff_to is not None and eff_to < session_date:
                continue
        eligible.append(rule)

    if not eligible:
        # 回退到未失效（或最早生效日期）的一组规则，兼容先录历史课次、后配规则的场景
        open_rules = [
            r for r in rules_list
            if session_date is None or getattr(r, 'effective_to', None) is None or getattr(r, 'effective_to', None) >= session_date
        ]
        pool = open_rules or rules_list
        earliest_date = min(getattr(r, 'effective_from', None) for r in pool if getattr(r, 'effective_from', None) is not None) if any(getattr(r, 'effective_from', None) is not None for r in pool) else None
        eligible = [r for r in pool if earliest_date is None or getattr(r, 'effective_from', None) == earliest_date]

    # 按生效日期倒序、id倒序，优先匹配最新规则
    eligible.sort(
        key=lambda r: (
            getattr(r, 'effective_from', None) or 0,
            getattr(r, 'id', 0) or 0,
        ),
        reverse=True,
    )

    for rule in eligible:
        if rule.min_students <= tier_count <= rule.max_students:
            return _extract_rule_price(rule)

    highest_rule = max(
        eligible,
        key=lambda r: (
            r.max_students,
            getattr(r, 'effective_from', None) or 0,
            getattr(r, 'id', 0) or 0,
        ),
    )
    return _extract_rule_price(highest_rule)


def compute_session_billing(tier_count, billable_count, unit_price):
    """纯函数：按定档单价与实际计费签到人数计算本节总额。

    只有签到的人计费；无人签到（billable_count <= 0）返回 0.00。
    """
    if billable_count is None or billable_count <= 0:
        return Decimal('0.00')
    price = Decimal(str(unit_price or '0.00')).quantize(Decimal('0.01'))
    if price <= Decimal('0.00'):
        return Decimal('0.00')
    return (price * Decimal(billable_count)).quantize(Decimal('0.01'))


def _get_applicable_rate(session, tier_count):
    """兼容旧调用签名：返回给定定档人数与课次日期适用的每人单价。"""
    rules = list(session.course.rate_rules.all())
    return select_price_per_student(rules, tier_count, session_date=session.date)


def calculate_session_fee(session, force_recompute_tier=False):
    """计算并持久化单节课费用（一节课一个单价，独立按本节定档）。

    规则：
    1. 一节课一个单价：同一课程下的不同课次/班次各自独立定档（例如第1节3人→180，第2节10人→140）。
    2. 请假人数过多仍按原档位：若设置了 session.tier_student_count（原班人数），或本节有请假/缺席记录，
       均计入本节定档人数；实际计费只收已签到/迟到且非试听的学生。
    3. 补录不改变已定单价：已有有效单价快照时沿用原单价，仅更新计费人数与总额。
    4. 试听与无人签到均为 0 元，不做任何兜底计费。
    """
    from ..models import Attendance, SessionFee

    with transaction.atomic():
        existing_fee = SessionFee.objects.filter(session=session).first()
        records = list(session.attendance_records.select_related('student').all())

        non_trial_records = [r for r in records if not r.is_trial]
        billable_records = [r for r in non_trial_records if r.status in BILLABLE_STATUSES]
        billable_count = len(billable_records)
        session_non_trial_count = len(non_trial_records)

        explicit_tier = getattr(session, 'tier_student_count', None)

        if explicit_tier and explicit_tier > 0:
            tier_count = max(explicit_tier, session_non_trial_count)
            unit_price = _get_applicable_rate(session, tier_count)
        elif (
            existing_fee is not None
            and not force_recompute_tier
            and existing_fee.enrolled_count > 0
            and existing_fee.applicable_rate > Decimal('0.00')
        ):
            tier_count = existing_fee.enrolled_count
            unit_price = Decimal(str(existing_fee.applicable_rate)).quantize(Decimal('0.01'))
        else:
            tier_count = session_non_trial_count
            unit_price = _get_applicable_rate(session, tier_count)

        total_fee = compute_session_billing(tier_count, billable_count, unit_price)

        changed_records = []
        for r in records:
            if r.status in BILLABLE_STATUSES and not r.is_trial:
                target_price = unit_price
                target_fee = unit_price
            else:
                target_price = Decimal('0.00')
                target_fee = Decimal('0.00')
            if r.unit_price != target_price or r.calculated_fee != target_fee:
                r.unit_price = target_price
                r.calculated_fee = target_fee
                changed_records.append(r)

        if changed_records:
            Attendance.objects.bulk_update(changed_records, ['unit_price', 'calculated_fee'])

        if billable_count == 0:
            notes = f"定档人数: {tier_count}人, 无计费签到记录, 总费用: ¥0.00"
        else:
            trial_count = sum(1 for r in records if r.is_trial and r.status in BILLABLE_STATUSES)
            leave_count = sum(1 for r in non_trial_records if r.status not in BILLABLE_STATUSES)
            extra = []
            if leave_count:
                extra.append(f"请假/缺席: {leave_count}人")
            if trial_count:
                extra.append(f"试听免费: {trial_count}人")
            extra_note = f", {', '.join(extra)}" if extra else ""
            notes = (
                f"定档人数: {tier_count}人, 单价: ¥{unit_price}/人/节, "
                f"计费签到: {billable_count}人{extra_note}, 总费用: ¥{total_fee}"
            )

        SessionFee.objects.update_or_create(
            session=session,
            defaults={
                'enrolled_count': tier_count,
                'attendance_count': billable_count,
                'applicable_rate': unit_price,
                'calculated_fee': total_fee,
                'notes': notes,
            },
        )
        return float(total_fee)
