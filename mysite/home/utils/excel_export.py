from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
import unicodedata
from urllib.parse import quote

from django.http import HttpResponse
from django.utils import timezone
import openpyxl
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter

from .fee_calculation import BILLABLE_STATUSES, calculate_session_fee


def _display_width(value):
    val = str(value) if value is not None else ''
    width = 0
    for ch in val:
        ea = unicodedata.east_asian_width(ch)
        width += 2 if ea in ('W', 'F') else 1
    return width


def _style_sheet(ws, money_headers=None, date_headers=None):
    ws.freeze_panes = 'A2'
    header_font = Font(bold=True)
    header_align = Alignment(horizontal='center')
    headers = [cell.value for cell in ws[1]] if ws.max_row >= 1 else []
    money_headers = set(money_headers or [])
    date_headers = set(date_headers or [])

    for cell in ws[1]:
        cell.font = header_font
        cell.alignment = header_align

    for col_idx, header in enumerate(headers, start=1):
        col_letter = get_column_letter(col_idx)
        max_w = 0
        for row_idx in range(1, ws.max_row + 1):
            cell = ws.cell(row=row_idx, column=col_idx)
            if row_idx >= 2 and cell.value not in (None, ''):
                if header in money_headers:
                    cell.number_format = '#,##0.00'
                elif header in date_headers:
                    cell.number_format = 'yyyy-mm-dd'
            max_w = max(max_w, _display_width(cell.value))
        ws.column_dimensions[col_letter].width = min(max(max_w + 3, 10), 48)


def _safe_cell_value(val):
    """防 Excel 公式注入：对以公式引导符开头的字符串前置单引号。"""
    if isinstance(val, str) and val and val[0] in ('=', '+', '-', '@', '\t', '\r'):
        return "'" + val
    return val


def _write_table_sheet(wb, title, headers, rows, total_row=None, money_headers=None, date_headers=None):
    ws = wb.create_sheet(title=title[:31])
    ws.append(headers)
    if not rows:
        ws.append(['没有找到符合条件的记录'])
        _style_sheet(ws)
        return ws

    for r in rows:
        ws.append([_safe_cell_value(r.get(h, '')) for h in headers])

    if total_row is not None:
        ws.append([_safe_cell_value(total_row.get(h, '')) for h in headers])
        last_row = ws.max_row
        bold = Font(bold=True)
        for col_idx in range(1, len(headers) + 1):
            ws.cell(row=last_row, column=col_idx).font = bold

    _style_sheet(ws, money_headers=money_headers, date_headers=date_headers)
    return ws


def _excel_response(wb, filename_utf8, ascii_fallback='report.xlsx'):
    output = BytesIO()
    wb.save(output)
    output.seek(0)
    response = HttpResponse(
        output.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    encoded = quote(filename_utf8)
    response['Content-Disposition'] = f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded}'
    return response


def _sanitize_dt(val):
    if isinstance(val, datetime):
        if timezone.is_aware(val):
            val = timezone.localtime(val)
        return val.strftime('%Y-%m-%d %H:%M:%S')
    if isinstance(val, date):
        return val
    return val


def export_full_report(
    queryset=None,
    course_id=None,
    start_date=None,
    end_date=None,
    student_id=None,
    include_rules=True,
    include_time_slots=True,
    include_per_session=True,
    include_student_share=True,
    user_is_admin=False,
):
    """统一导出接口：基于纯 openpyxl 生成包含汇总、学生汇总、分课次明细及单价规则的多表 Excel。"""
    from ..models import AttendanceRateRule, CourseTimeSlot, Session, Student

    if queryset is None:
        queryset = Session.objects.all().order_by('-date', '-session_number')
        if student_id:
            queryset = queryset.filter(attendance_records__student_id=student_id).distinct()
        if course_id:
            queryset = queryset.filter(course_id=course_id)
        if start_date and end_date:
            queryset = queryset.filter(date__range=[start_date, end_date])

    sessions = list(
        queryset.select_related('course', 'fee_calculation').prefetch_related('attendance_records__student')
    )

    summary_rows = []
    detailed_rows = []
    per_session_rows = {}
    course_ids = set()

    for session in sessions:
        course_ids.add(session.course_id)
        fee_info = getattr(session, 'fee_calculation', None)
        if not fee_info:
            calculate_session_fee(session)
            session.refresh_from_db()
            fee_info = getattr(session, 'fee_calculation', None)

        records = list(session.attendance_records.all())
        billable_count = sum(1 for r in records if r.status in BILLABLE_STATUSES and not r.is_trial)
        trial_count = sum(1 for r in records if r.status in BILLABLE_STATUSES and r.is_trial)
        enrolled_count = fee_info.enrolled_count if fee_info else session.course.active_regular_enrollment_count()
        unit_price = float(fee_info.applicable_rate if fee_info else Decimal('0.00'))
        total_session_fee = float(fee_info.calculated_fee if fee_info else Decimal('0.00'))

        summary_rows.append({
            '课程名称': session.course.course_name,
            '上课日期': session.date,
            '课次编号': session.session_number,
            '定档报名人数': enrolled_count,
            '计费签到人数': billable_count,
            '试听人数': trial_count,
            '每人单价(元/节)': unit_price,
            '本节总费用(元)': total_session_fee,
            '计算时间': _sanitize_dt(fee_info.calculation_time) if fee_info else '',
        })

        sid = session.id
        per_session_rows[sid] = []
        for rec in records:
            if rec.status in BILLABLE_STATUSES and not rec.is_trial:
                personal_fee = float(rec.calculated_fee if rec.calculated_fee is not None else Decimal(str(unit_price)))
            else:
                personal_fee = 0.0

            row = {
                '会话ID': sid,
                '课程名称': session.course.course_name,
                '上课日期': session.date,
                '课次': session.session_number,
                '学号': rec.student.student_no or '',
                '学生姓名': rec.student.name,
                '试听': '是' if rec.is_trial else '否',
                '签到状态': rec.get_status_display(),
                '记录时间': _sanitize_dt(rec.timestamp or rec.date),
                '适用单价(元)': float(rec.unit_price if rec.unit_price is not None else (0.0 if rec.is_trial else unit_price)),
                '学生应交费用(元)': personal_fee,
            }
            detailed_rows.append(row)
            per_session_rows[sid].append(row)

    wb = openpyxl.Workbook()
    # 删除默认空 Sheet
    wb.remove(wb.active)

    summary_headers = [
        '课程名称', '上课日期', '课次编号', '定档报名人数',
        '计费签到人数', '试听人数', '每人单价(元/节)', '本节总费用(元)', '计算时间',
    ]
    total_fee_sum = round(sum(r['本节总费用(元)'] for r in summary_rows), 2)
    _write_table_sheet(
        wb,
        '课时费汇总',
        summary_headers,
        summary_rows,
        total_row={'课程名称': '总计', '本节总费用(元)': total_fee_sum} if summary_rows else None,
        money_headers={'每人单价(元/节)', '本节总费用(元)'},
        date_headers={'上课日期'},
    )

    # 按学生汇总
    if detailed_rows:
        agg = defaultdict(lambda: {'学号': '', '学生姓名': '', '计费次数': 0, '学生应交费用(元)': 0.0})
        for r in detailed_rows:
            key = (r['学号'], r['学生姓名'])
            agg[key]['学号'] = r['学号']
            agg[key]['学生姓名'] = r['学生姓名']
            if r['学生应交费用(元)'] > 0:
                agg[key]['计费次数'] += 1
            agg[key]['学生应交费用(元)'] = round(agg[key]['学生应交费用(元)'] + r['学生应交费用(元)'], 2)

        student_agg_rows = sorted(agg.values(), key=lambda x: (-x['学生应交费用(元)'], x['学生姓名']))
        total_student_sum = round(sum(r['学生应交费用(元)'] for r in student_agg_rows), 2)
        _write_table_sheet(
            wb,
            '学生费用汇总',
            ['学号', '学生姓名', '计费次数', '学生应交费用(元)'],
            student_agg_rows,
            total_row={'学号': '总计', '学生应交费用(元)': total_student_sum},
            money_headers={'学生应交费用(元)'},
        )

    if include_per_session:
        sess_headers = [
            '会话ID', '课程名称', '上课日期', '课次', '学号',
            '学生姓名', '试听', '签到状态', '记录时间', '适用单价(元)', '学生应交费用(元)',
        ]
        for sid, rows in per_session_rows.items():
            if not rows:
                continue
            sess_sum = round(sum(r['学生应交费用(元)'] for r in rows), 2)
            _write_table_sheet(
                wb,
                f'session_{sid}',
                sess_headers,
                rows,
                total_row={'会话ID': '总计', '学生应交费用(元)': sess_sum},
                money_headers={'适用单价(元)', '学生应交费用(元)'},
                date_headers={'上课日期'},
            )

    if include_rules and course_ids:
        rule_rows = [
            {
                '课程ID': rule.course_id,
                '课程名称': rule.course.course_name,
                '最小人数': rule.min_students,
                '最大人数': rule.max_students,
                '单人单价(元/人/节)': float(rule.price_per_student),
                '生效日期': rule.effective_from,
                '失效日期': rule.effective_to or '',
            }
            for rule in AttendanceRateRule.objects.filter(course_id__in=course_ids).select_related('course').order_by('course_id', 'min_students', '-effective_from')
        ]
        if rule_rows:
            _write_table_sheet(
                wb,
                '单价规则',
                ['课程ID', '课程名称', '最小人数', '最大人数', '单人单价(元/人/节)', '生效日期', '失效日期'],
                rule_rows,
                money_headers={'单人单价(元/人/节)'},
                date_headers={'生效日期', '失效日期'},
            )

    if include_time_slots and course_ids:
        slot_rows = [
            {
                '课程ID': slot.course_id,
                '课程名称': slot.course.course_name,
                '开始时间': slot.start_time.strftime('%H:%M'),
                '结束时间': slot.end_time.strftime('%H:%M'),
                '时段名称': slot.slot_name or '',
                '顺序': slot.order,
            }
            for slot in CourseTimeSlot.objects.filter(course_id__in=course_ids).select_related('course').order_by('course_id', 'order')
        ]
        if slot_rows:
            _write_table_sheet(
                wb,
                '时间段配置',
                ['课程ID', '课程名称', '开始时间', '结束时间', '时段名称', '顺序'],
                slot_rows,
            )

    if include_student_share and student_id:
        student = Student.objects.filter(id=student_id).first()
        if student:
            share_rows = [r for r in detailed_rows if r['学生姓名'] == student.name and (not r['学号'] or r['学号'] == (student.student_no or ''))]
            total_share = round(sum(r['学生应交费用(元)'] for r in share_rows), 2)
            _write_table_sheet(
                wb,
                '学生个人明细',
                ['课程名称', '上课日期', '课次', '试听', '签到状态', '适用单价(元)', '学生应交费用(元)'],
                share_rows,
                total_row={'课程名称': f'总计 ({student.name})', '学生应交费用(元)': total_share} if share_rows else None,
                money_headers={'适用单价(元)', '学生应交费用(元)'},
                date_headers={'上课日期'},
            )
            filename = f"学生费用_{student.name}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
            return _excel_response(wb, filename, ascii_fallback='student_fee_report.xlsx')

    filename = f"考勤计费报表_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    return _excel_response(wb, filename, ascii_fallback='attendance_billing_report.xlsx')


def export_monthly_bills_excel(month_str, summaries, grand_total):
    """导出月度学生账单（汇总表 + 逐次明细表）。"""
    wb = openpyxl.Workbook()
    wb.remove(wb.active)

    summary_rows = []
    detail_rows = []
    for entry in summaries:
        st = entry['student']
        summary_rows.append({
            '月份': month_str,
            '学号': st.student_no or '',
            '学生姓名': st.name,
            '联系电话': st.phone or '',
            '涉及课程': entry['courses_display'],
            '计费次数': entry['billable_count'],
            '试听次数': entry['trial_count'],
            '缺席/请假次数': entry['non_billable_count'],
            '本月应交总额(元)': entry['total_amount_float'],
        })
        for item in entry['items']:
            detail_rows.append({
                '月份': month_str,
                '学号': st.student_no or '',
                '学生姓名': st.name,
                '课程名称': item['course_name'],
                '上课日期': item['date'],
                '课次': item['session_number'],
                '定档人数': item['enrolled_count'],
                '单价(元/人/节)': item['unit_price'],
                '状态': item['status_label'],
                '试听': '是' if item['is_trial'] else '否',
                '应交金额(元)': item['amount'],
            })

    _write_table_sheet(
        wb,
        '月度学生账单汇总',
        ['月份', '学号', '学生姓名', '联系电话', '涉及课程', '计费次数', '试听次数', '缺席/请假次数', '本月应交总额(元)'],
        summary_rows,
        total_row={'月份': '合计', '本月应交总额(元)': round(grand_total, 2)} if summary_rows else None,
        money_headers={'本月应交总额(元)'},
    )

    _write_table_sheet(
        wb,
        '月度上课计费明细',
        ['月份', '学号', '学生姓名', '课程名称', '上课日期', '课次', '定档人数', '单价(元/人/节)', '状态', '试听', '应交金额(元)'],
        detail_rows,
        total_row={'月份': '合计', '应交金额(元)': round(grand_total, 2)} if detail_rows else None,
        money_headers={'单价(元/人/节)', '应交金额(元)'},
        date_headers={'上课日期'},
    )

    filename = f"月度账单_{month_str}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    return _excel_response(wb, filename, ascii_fallback=f'monthly_bills_{month_str}.xlsx')


def export_sessions_to_excel(course_id=None, start_date=None, end_date=None):
    return export_full_report(course_id=course_id, start_date=start_date, end_date=end_date, include_per_session=True, user_is_admin=True)


def export_detailed_attendance_to_excel(session_id):
    from ..models import Session
    qs = Session.objects.filter(id=session_id)
    return export_full_report(queryset=qs, include_per_session=True, user_is_admin=True)


def export_sessions_queryset_to_excel(queryset):
    return export_full_report(queryset=queryset, include_per_session=True, user_is_admin=True)


def export_student_fee_summary(student_id, course_id=None, start_date=None, end_date=None):
    return export_full_report(
        course_id=course_id,
        start_date=start_date,
        end_date=end_date,
        student_id=student_id,
        include_student_share=True,
        user_is_admin=True,
    )
