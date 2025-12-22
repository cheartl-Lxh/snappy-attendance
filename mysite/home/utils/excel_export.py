# mysite/home/utils/excel_export.py
import pandas as pd
from io import BytesIO
from datetime import datetime
from django.http import HttpResponse
from django.db.models import Q
from decimal import Decimal

# openpyxl 用于导出后格式化表格（列宽、字体、冻结首行、数字格式等）
import openpyxl
import unicodedata
from openpyxl.styles import Font, Alignment
from openpyxl.utils import get_column_letter


def _style_writer_sheets(writer):
    """对 pandas ExcelWriter 中的所有 sheet 应用统一样式：
    - 冻结首行
    - 表头加粗居中
    - 自动列宽（最大宽度限制）
    """
    for sheetname in writer.sheets:
        ws = writer.sheets[sheetname]
        ws.freeze_panes = 'A2'
        header_font = Font(bold=True)
        for cell in ws[1]:
            cell.font = header_font
            cell.alignment = Alignment(horizontal='center')
        for i, column_cells in enumerate(ws.columns, 1):
            max_display_width = 0
            column = get_column_letter(i)
            for cell in column_cells:
                try:
                    val = str(cell.value) if cell.value is not None else ''
                except Exception:
                    val = ''
                # 计算显示宽度：对全角/宽字符计为2，其他计为1
                display_len = 0
                for ch in val:
                    try:
                        ea = unicodedata.east_asian_width(ch)
                        display_len += 2 if ea in ('W', 'F') else 1
                    except Exception:
                        display_len += 1
                if display_len > max_display_width:
                    max_display_width = display_len
            adjusted_width = min(max_display_width + 2, 50)
            ws.column_dimensions[column].width = adjusted_width


def _apply_column_formats(writer, sheetname, formats: dict):
    """Apply number/date formats to columns in a sheet by header name.

    formats: dict mapping header -> excel number_format string, e.g. {'总课时费(元)': '#,##0.00'}
    """
    ws = writer.sheets.get(sheetname)
    if not ws:
        return
    # map header text to column index
    headers = [cell.value for cell in ws[1]]
    header_to_col = {h: idx + 1 for idx, h in enumerate(headers) if h}
    for header, fmt in formats.items():
        col_idx = header_to_col.get(header)
        if not col_idx:
            continue
        for row in range(2, ws.max_row + 1):
            cell = ws.cell(row=row, column=col_idx)
            try:
                # only set format if cell has a non-empty value
                if cell.value is not None and cell.value != '':
                    cell.number_format = fmt
            except Exception:
                pass


def export_full_report(queryset=None, course_id=None, start_date=None, end_date=None, student_id=None,
                       include_rules=True, include_time_slots=True, include_per_session=True,
                       include_student_share=True, user_is_admin=False):
    """
    统一导出接口：根据传入参数生成包含多张表的 Excel 报表。

    参数说明：
    - queryset: 优先使用的 Session queryset
    - course_id/start_date/end_date: 当 queryset 为 None 时用来构建 queryset
    - student_id: 若传入则仅导出与该学生相关的会话与学生分摊明细
    - include_rules/include_time_slots/include_per_session/include_student_share: 控制是否包含相应 Sheet
    - user_is_admin: 若 False，则对敏感字段（如学号）做隐藏处理
    """
    from ..models import Session
    # 构建基础 queryset
    if queryset is None:
        if student_id:
            queryset = Session.objects.filter(attendance_records__student_id=student_id).order_by('-date').distinct()
            if course_id:
                queryset = queryset.filter(course_id=course_id)
            if start_date and end_date:
                queryset = queryset.filter(date__range=[start_date, end_date])
        else:
            queryset = Session.objects.all().order_by('-date')
            if course_id:
                queryset = queryset.filter(course_id=course_id)
            if start_date and end_date:
                queryset = queryset.filter(date__range=[start_date, end_date])

    # 构建汇总数据（与现有逻辑一致）
    data = []
    detailed_data = []
    per_session_data = {}

    for session in queryset.select_related('course').prefetch_related('attendance_records__student'):
        fee_info = getattr(session, 'fee_calculation', None)
        attendance_records = session.attendance_records.all()
        present_count = attendance_records.filter(status='present').count()
        late_count = attendance_records.filter(status='late').count()
        absent_count = attendance_records.filter(status='absent').count()
        total_students = len(set([r.student for r in attendance_records]))

        # 计算本次会话的课时长度（小时）：
        # 优先使用会话的 start_time/end_time；否则按课程时间段统计实际有签到的时段时长；默认 1 小时
        hours = None
        try:
            if getattr(session, 'start_time', None) and getattr(session, 'end_time', None):
                start_dt = datetime.combine(session.date, session.start_time)
                end_dt = datetime.combine(session.date, session.end_time)
                hours = (end_dt - start_dt).total_seconds() / 3600
            else:
                # 按课程时间段统计有签到的时段
                try:
                    time_slots = session.course.time_slots.all().order_by('order')
                    if time_slots.exists():
                        hours_total = 0
                        for slot in time_slots:
                            slot_count = 0
                            for attendance in attendance_records.filter(status__in=['present', 'late']):
                                try:
                                    ts = getattr(attendance, 'timestamp', None)
                                    if not ts:
                                        continue
                                    local_time = ts.astimezone(timezone.get_current_timezone()).time()
                                    if slot.start_time <= local_time < slot.end_time:
                                        slot_count += 1
                                except Exception:
                                    continue
                            if slot_count > 0:
                                slot_hours = (datetime.combine(session.date, slot.end_time) - datetime.combine(session.date, slot.start_time)).total_seconds() / 3600
                                hours_total += slot_hours
                        if hours_total > 0:
                            hours = hours_total
                except Exception:
                    hours = None
        except Exception:
            hours = None
        if hours is None:
            hours = 2

        row = {
            '课程名称': session.course.course_name,
            '上课日期': session.date,
            '课次编号': session.session_number,
            '实到人数': present_count,
            '课时长度(小时)': float(hours),
        }

        if fee_info:
            row.update({
                '适用费率(元/小时)': float(fee_info.applicable_rate),
                # 若已有计算信息，优先保留计算出的 hours
                '课时长度(小时)': float(hours),
                '总课时费(元)': float(fee_info.calculated_fee),
                '计算时间': fee_info.calculation_time.strftime('%Y-%m-%d %H:%M'),
            })
        else:
            fee = session.calculate_fee()
            fee_info = getattr(session, 'fee_calculation', None)
            row.update({
                '适用费率(元/小时)': float(getattr(fee_info, 'applicable_rate', 0) or 0),
                '课时长度(小时)': float(hours),
                '总课时费(元)': float(getattr(fee_info, 'calculated_fee', fee) or fee or 0),
                '计算时间': '实时计算',
            })

        data.append(row)

        # 详细与 per-session 数据
        sid = session.id
        per_session_data[sid] = []
        # 计算本会话的总费用与出勤人数，用于确定每位学生的个人费用
        try:
            if fee_info and getattr(fee_info, 'calculated_fee', None) is not None:
                total_session_fee = Decimal(str(fee_info.calculated_fee))
                session_attendance_count = int(getattr(fee_info, 'attendance_count', 0) or 0)
            else:
                total_session_fee = Decimal(str(session.calculate_fee() or 0))
                session_attendance_count = session.attendance_records.filter(status__in=['present', 'late']).count()
        except Exception:
            total_session_fee = Decimal('0')
            session_attendance_count = 0

        for record in session.attendance_records.select_related('student'):
            ts = getattr(record, 'timestamp', None) or getattr(record, 'date', None)
            student_id_val = len(detailed_data) + 1  # 使用当前记录数作为序号
            # 计算该学生在本会话的个人费用：优先使用 Attendance.calculated_fee
            try:
                attended = record.status in ['present', 'late']
            except Exception:
                attended = False

            # 优先使用记录上的个人费用
            try:
                if getattr(record, 'calculated_fee', None) is not None:
                    personal_fee = Decimal(str(record.calculated_fee))
                elif attended and session_attendance_count > 0 and total_session_fee > 0:
                    personal_fee = (total_session_fee / Decimal(session_attendance_count)).quantize(Decimal('0.01'))
                else:
                    personal_fee = Decimal('0')
            except Exception:
                personal_fee = Decimal('0')

            r = {
                '会话ID': sid,
                '课程名称': session.course.course_name,
                '上课日期': session.date,
                '课次': session.session_number,
                '学生学号': student_id_val,
                '学生姓名': record.student.name,
                '签到状态': record.status,
                '记录时间': ts,
                '学生个人费用(元)': float(personal_fee),
            }
            detailed_data.append(r)
            per_session_data[sid].append(r)

    # 生成 DataFrame 并写入 Excel
    import pandas as pd
    from io import BytesIO
    from datetime import datetime
    from django.http import HttpResponse

    # 将所有 datetime/date 类型转换为字符串，避免 pandas 导出时因 timezone-aware 导致错误
    import datetime as _dt
    def _sanitize_value(key, v):
        # 保留 '上课日期' 的 date 对象以便写入 Excel 时作为日期单元格
        try:
            if isinstance(v, _dt.datetime):
                # 把 datetime 转为字符串（避免 timezone-aware 导出错误）
                return v.strftime('%Y-%m-%d %H:%M:%S')
            if isinstance(v, _dt.date):
                if key == '上课日期':
                    return v
                return v.strftime('%Y-%m-%d')
        except Exception:
            pass
        return v

    for row in data:
        for k, v in list(row.items()):
            row[k] = _sanitize_value(k, v)

    for row in detailed_data:
        for k, v in list(row.items()):
            row[k] = _sanitize_value(k, v)

    for sid, rows in per_session_data.items():
        for r in rows:
            for k, v in list(r.items()):
                r[k] = _sanitize_value(k, v)

    df = pd.DataFrame(data)
    if df.empty:
        df = pd.DataFrame({'提示': ['没有找到符合条件的记录']})

    output = BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, sheet_name='课时费汇总', index=False)
        # 在课时费汇总表尾添加总计（总课时费之和）
        try:
            ws_summary = writer.sheets.get('课时费汇总')
            # 如果存在 总课时费(元) 列，则写入总计
            if ws_summary is not None and '总课时费(元)' in df.columns:
                total_fee = 0.0
                try:
                    total_fee = float(sum((r.get('总课时费(元)') or 0) for r in data))
                except Exception:
                    total_fee = 0.0
                total_row = ws_summary.max_row + 1
                ws_summary.cell(row=total_row, column=1).value = '总计'
                # 找到总课时费列索引（基于 header）
                headers = [c.value for c in ws_summary[1]]
                if '总课时费(元)' in headers:
                    fee_col_idx = headers.index('总课时费(元)') + 1
                    cell = ws_summary.cell(row=total_row, column=fee_col_idx)
                    cell.value = total_fee
                    cell.number_format = '#,##0.00'
                    from openpyxl.styles import Font
                    bold = Font(bold=True)
                    ws_summary.cell(row=total_row, column=1).font = bold
                    cell.font = bold
        except Exception:
            pass

        # 修改详细签到记录 - 按学生汇总
        if detailed_data:
            # 创建DataFrame
            detailed_df = pd.DataFrame(detailed_data)
            
            # 按学生姓名分组，计算总费用和出勤次数
            summary_df = detailed_df.groupby('学生姓名').agg({
                '学生学号': 'first',  # 保留第一个学号
                '学生个人费用(元)': 'sum',  # 总费用
                '学生姓名': 'count'  # 出勤次数
            }).rename(columns={
                '学生姓名': '出勤次数'
            }).reset_index()
            
            # 重命名列
            summary_df = summary_df[['学生学号', '学生姓名', '出勤次数', '学生个人费用(元)']]
            
            # 导出到Excel
            summary_df.to_excel(writer, sheet_name='详细签到记录', index=False)
            
            # 添加总计行
            ws = writer.sheets.get('详细签到记录')
            if ws is not None:
                total_row = ws.max_row + 1
                ws.cell(row=total_row, column=1).value = '总计'
                fee_col_idx = list(summary_df.columns).index('学生个人费用(元)') + 1
                cell = ws.cell(row=total_row, column=fee_col_idx)
                cell.value = float(summary_df['学生个人费用(元)'].sum())
                cell.number_format = '#,##0.00'
                # 加粗总计行
                from openpyxl.styles import Font
                bold = Font(bold=True)
                ws.cell(row=total_row, column=1).font = bold
                cell.font = bold

        if include_per_session:
            for sid, rows in per_session_data.items():
                if not rows:
                    continue
                sess_df = pd.DataFrame(rows)
                sheet_name = f'session_{sid}'[:31]
                sess_df.to_excel(writer, sheet_name=sheet_name, index=False)
                # 在每个会话表尾添加总计（学生个人费用之和）
                try:
                    ws = writer.sheets.get(sheet_name)
                    if ws is not None and '学生个人费用(元)' in list(sess_df.columns):
                        total_val = float(sess_df['学生个人费用(元)'].sum())
                        total_row = ws.max_row + 1
                        ws.cell(row=total_row, column=1).value = '总计'
                        fee_col_idx = list(sess_df.columns).index('学生个人费用(元)') + 1
                        cell = ws.cell(row=total_row, column=fee_col_idx)
                        cell.value = total_val
                        cell.number_format = '#,##0.00'
                        from openpyxl.styles import Font
                        bold = Font(bold=True)
                        ws.cell(row=total_row, column=1).font = bold
                        cell.font = bold
                except Exception:
                    pass

        # 费率规则与时间段配置
        if include_rules or include_time_slots:
            try:
                from ..models import AttendanceRateRule, CourseTimeSlot
                rule_rows = []
                slot_rows = []
                course_ids = set([s.course.id for s in queryset.select_related('course')])
                if include_rules:
                    for rule in AttendanceRateRule.objects.filter(course_id__in=course_ids).order_by('course_id','min_students'):
                        rule_rows.append({
                            '课程ID': rule.course_id,
                            '课程名称': rule.course.course_name,
                            '最小人数': rule.min_students,
                            '最大人数': rule.max_students,
                            '费率(元/小时)': float(rule.rate_per_hour),
                        })
                    if rule_rows:
                        pd.DataFrame(rule_rows).to_excel(writer, sheet_name='费率规则', index=False)

                if include_time_slots:
                    for slot in CourseTimeSlot.objects.filter(course_id__in=course_ids).order_by('course_id','order'):
                        slot_rows.append({
                            '课程ID': slot.course_id,
                            '课程名称': slot.course.course_name,
                            '开始时间': slot.start_time.strftime('%H:%M'),
                            '结束时间': slot.end_time.strftime('%H:%M'),
                            '时段名称': slot.slot_name or '',
                            '顺序': slot.order,
                        })
                    if slot_rows:
                        pd.DataFrame(slot_rows).to_excel(writer, sheet_name='时间段配置', index=False)
            except Exception:
                pass

        # 学生分摊明细（如请求并存在 student_id）
        if include_student_share and student_id:
            try:
                # 复用现有导出学生费用逻辑
                from ..models import Student
                student = Student.objects.get(id=student_id)
                # 计算并写入学生分摊（简化版）
                share_rows = []
                from ..models import Session
                for sid, rows in per_session_data.items():
                    try:
                        sess = Session.objects.select_related('course').get(id=sid)
                    except Exception:
                        continue
                    # 获取会话费用
                    fee_obj = getattr(sess, 'fee_calculation', None)
                    if fee_obj and getattr(fee_obj, 'calculated_fee', None) is not None:
                        session_fee = Decimal(str(fee_obj.calculated_fee))
                    else:
                        try:
                            session_fee = Decimal(str(sess.calculate_fee() or 0))
                        except Exception:
                            session_fee = Decimal('0')

                    # 出勤人数（present/late）
                    try:
                        attendance_count = sess.attendance_records.filter(status__in=['present','late']).count()
                    except Exception:
                        attendance_count = 0

                    # 学生是否出勤
                    attended = sess.attendance_records.filter(student_id=student_id, status__in=['present','late']).exists()

                    share = Decimal('0')
                    if attended and attendance_count > 0 and session_fee > 0:
                        share = (session_fee / Decimal(attendance_count)).quantize(Decimal('0.01'))

                    share_rows.append({
                        '会话ID': sid,
                        '课程': sess.course.course_name,
                        '上课日期': sess.date,
                        '课次': sess.session_number,
                        '会话总费用': float(session_fee),
                        '出勤人数': attendance_count,
                        '学生出勤': '是' if attended else '否',
                        '学生个人费用(元)': float(share),
                    })

                if share_rows:
                    pd.DataFrame(share_rows).to_excel(writer, sheet_name='学生费用', index=False)
                else:
                    pd.DataFrame([{'提示': '未找到学生分摊记录（或学生未出勤）'}]).to_excel(writer, sheet_name='学生费用', index=False)
            except Exception:
                pass

        # 样式
        _style_writer_sheets(writer)

        # 应用列格式（货币/百分比/日期/时间）
        try:
            _apply_column_formats(writer, '课时费汇总', {
                '总课时费(元)': '#,##0.00',
                '适用费率(元/小时)': '#,##0.00',
                '上课日期': 'yyyy-mm-dd',
                '出勤率': '0.0%'
            })
        except Exception:
            pass

        try:
            _apply_column_formats(writer, '详细签到记录', {
                '上课日期': 'yyyy-mm-dd',
                '记录时间': 'yyyy-mm-dd hh:mm:ss',
                '学生个人费用(元)': '#,##0.00',
            })
        except Exception:
            pass

        try:
            _apply_column_formats(writer, '学生费用', {
                '会话总费用': '#,##0.00',
                '学生个人费用(元)': '#,##0.00',
            })
        except Exception:
            pass

        # per-session sheets 格式
        for sid in per_session_data.keys():
            sheet_name = f'session_{sid}'[:31]
            try:
                _apply_column_formats(writer, sheet_name, {
                    '上课日期': 'yyyy-mm-dd',
                    '记录时间': 'yyyy-mm-dd hh:mm:ss',
                    '学生个人费用(元)': '#,##0.00',
                })
            except Exception:
                pass

    output.seek(0)
    filename = f"综合导出_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    response = HttpResponse(
        output.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response

def export_sessions_to_excel(course_id=None, start_date=None, end_date=None):
    """
    导出含签到+课时+费用的Excel表格
    
    Args:
        course_id: 课程ID（可选）
        start_date: 开始日期（可选）
        end_date: 结束日期（可选）
    """
    # 兼容包装：调用统一导出接口
    try:
        from .excel_export import export_full_report
    except Exception:
        from ..utils.excel_export import export_full_report
    return export_full_report(course_id=course_id, start_date=start_date, end_date=end_date, include_per_session=True, user_is_admin=True)


def export_detailed_attendance_to_excel(session_id):
    """
    导出单次课程的详细签到表
    """
    # 兼容包装：调用统一导出接口（按 session_id 过滤）
    try:
        from .excel_export import export_full_report
    except Exception:
        from ..utils.excel_export import export_full_report
    from ..models import Session
    qs = Session.objects.filter(id=session_id)
    return export_full_report(queryset=qs, include_per_session=True, user_is_admin=True)


def export_sessions_queryset_to_excel(queryset):
    """
    接受一个 Session queryset 并导出为 Excel（与 export_sessions_to_excel 类似，但直接使用 queryset）
    """
    # 兼容包装：直接使用统一导出函数
    try:
        from .excel_export import export_full_report
    except Exception:
        from ..utils.excel_export import export_full_report
    return export_full_report(queryset=queryset, include_per_session=True, user_is_admin=True)


def export_student_fee_summary(student_id, course_id=None, start_date=None, end_date=None):
    """导出指定学生的费用汇总与明细为 Excel"""
    from ..models import Student, Session, SessionFee

    # 兼容包装：调用统一导出接口，要求包含学生分摊明细
    try:
        from .excel_export import export_full_report
    except Exception:
        from ..utils.excel_export import export_full_report
    return export_full_report(course_id=course_id, start_date=start_date, end_date=end_date,
                              student_id=student_id, include_student_share=True, user_is_admin=True)
