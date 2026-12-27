package excel

import (
	"context"
	"database/sql"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"sort"
	"strings"
	"time"
	"unicode"

	"github.com/xuri/excelize/v2"

	"snappy-attendance/internal/billing"
	"snappy-attendance/internal/model"
)

// SafeCellValue neutralizes spreadsheet formula injection for strings starting with formula triggers.
func SafeCellValue(val any) any {
	s, ok := val.(string)
	if !ok || s == "" {
		return val
	}
	switch s[0] {
	case '=', '+', '-', '@', '\t', '\r':
		return "'" + s
	}
	return val
}

func displayWidth(val any) int {
	if val == nil {
		return 0
	}
	s := fmt.Sprint(val)
	w := 0
	for _, r := range s {
		if unicode.Is(unicode.Han, r) || unicode.Is(unicode.Hangul, r) || unicode.Is(unicode.Hiragana, r) || unicode.Is(unicode.Katakana, r) || r > 0x2E80 {
			w += 2
		} else {
			w++
		}
	}
	return w
}

func writeTableSheet(f *excelize.File, title string, headers []string, rows []map[string]any, totalRow map[string]any, moneyHeaders map[string]bool, dateHeaders map[string]bool) error {
	runes := []rune(title)
	if len(runes) > 31 {
		title = string(runes[:31])
	}
	if _, err := f.NewSheet(title); err != nil {
		return err
	}

	headerStyle, _ := f.NewStyle(&excelize.Style{
		Font:      &excelize.Font{Bold: true},
		Alignment: &excelize.Alignment{Horizontal: "center"},
	})
	boldStyle, _ := f.NewStyle(&excelize.Style{Font: &excelize.Font{Bold: true}})
	moneyStyle, _ := f.NewStyle(&excelize.Style{NumFmt: 4}) // #,##0.00
	moneyBoldStyle, _ := f.NewStyle(&excelize.Style{Font: &excelize.Font{Bold: true}, NumFmt: 4})
	dateStyle, _ := f.NewStyle(&excelize.Style{CustomNumFmt: ptr("yyyy-mm-dd")})

	widths := make([]int, len(headers))
	for c, h := range headers {
		cell, _ := excelize.CoordinatesToCellName(c+1, 1)
		_ = f.SetCellValue(title, cell, h)
		_ = f.SetCellStyle(title, cell, cell, headerStyle)
		widths[c] = displayWidth(h)
	}

	rowIdx := 2
	if len(rows) == 0 {
		_ = f.SetCellValue(title, "A2", "没有找到符合条件的记录")
		rowIdx = 3
	} else {
		for _, r := range rows {
			for c, h := range headers {
				val := SafeCellValue(r[h])
				if val == nil {
					val = ""
				}
				cell, _ := excelize.CoordinatesToCellName(c+1, rowIdx)
				_ = f.SetCellValue(title, cell, val)
				if val != "" {
					if moneyHeaders[h] {
						_ = f.SetCellStyle(title, cell, cell, moneyStyle)
					} else if dateHeaders[h] {
						_ = f.SetCellStyle(title, cell, cell, dateStyle)
					}
				}
				if w := displayWidth(val); w > widths[c] {
					widths[c] = w
				}
			}
			rowIdx++
		}
		if totalRow != nil {
			for c, h := range headers {
				val := SafeCellValue(totalRow[h])
				if val == nil {
					val = ""
				}
				cell, _ := excelize.CoordinatesToCellName(c+1, rowIdx)
				_ = f.SetCellValue(title, cell, val)
				if moneyHeaders[h] && val != "" {
					_ = f.SetCellStyle(title, cell, cell, moneyBoldStyle)
				} else {
					_ = f.SetCellStyle(title, cell, cell, boldStyle)
				}
				if w := displayWidth(val); w > widths[c] {
					widths[c] = w
				}
			}
		}
	}

	_ = f.SetPanes(title, &excelize.Panes{Freeze: true, YSplit: 1, TopLeftCell: "A2", ActivePane: "bottomLeft"})
	for c, w := range widths {
		col, _ := excelize.ColumnNumberToName(c + 1)
		cw := float64(w + 3)
		if cw < 10 {
			cw = 10
		}
		if cw > 48 {
			cw = 48
		}
		_ = f.SetColWidth(title, col, col, cw)
	}
	return nil
}

func ptr(s string) *string { return &s }

func writeHTTPExcel(w http.ResponseWriter, f *excelize.File, utf8Name, asciiFallback string) error {
	w.Header().Set("Content-Type", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
	encoded := url.PathEscape(utf8Name)
	w.Header().Set("Content-Disposition", fmt.Sprintf(`attachment; filename="%s"; filename*=UTF-8''%s`, asciiFallback, encoded))
	return f.Write(w)
}

type FullReportOptions struct {
	SessionIDs        []int64
	StudentID         int64
	IncludePerSession bool
	IncludeRules      bool
	IncludeTimeSlots  bool
}

func WriteFullReportHTTP(ctx context.Context, conn *sql.DB, w http.ResponseWriter, opts FullReportOptions) error {
	f, name, fallback, err := BuildFullReport(ctx, conn, opts)
	if err != nil {
		return err
	}
	defer func() { _ = f.Close() }()
	return writeHTTPExcel(w, f, name, fallback)
}

func BuildFullReport(ctx context.Context, conn *sql.DB, opts FullReportOptions) (*excelize.File, string, string, error) {
	f := excelize.NewFile()
	defer func() { _ = f.DeleteSheet("Sheet1") }()

	type sessInfo struct {
		id, courseID               int64
		courseName, date, calcTime string
		sessionNum                 int
		enrolledCnt, billableCnt   int
		unitCents, totalCents      int64
		hasFee                     bool
	}
	var sessions []sessInfo
	if len(opts.SessionIDs) > 0 {
		placeholders := strings.TrimRight(strings.Repeat("?,", len(opts.SessionIDs)), ",")
		args := make([]any, len(opts.SessionIDs))
		for i, id := range opts.SessionIDs {
			args[i] = id
		}
		rows, err := conn.QueryContext(ctx, fmt.Sprintf(`
			SELECT s.id, s.course_id, c.course_name, s.date, s.session_number,
			       sf.enrolled_count, sf.attendance_count, sf.applicable_rate_cents, sf.calculated_fee_cents, COALESCE(sf.calculation_time, '')
			FROM sessions s
			JOIN courses c ON c.id = s.course_id
			LEFT JOIN session_fees sf ON sf.session_id = s.id
			WHERE s.id IN (%s)
			ORDER BY s.date DESC, s.session_number DESC
		`, placeholders), args...)
		if err != nil {
			return nil, "", "", err
		}
		for rows.Next() {
			var si sessInfo
			var enr, att, rate, fee sql.NullInt64
			if err := rows.Scan(&si.id, &si.courseID, &si.courseName, &si.date, &si.sessionNum, &enr, &att, &rate, &fee, &si.calcTime); err != nil {
				_ = rows.Close()
				return nil, "", "", err
			}
			if enr.Valid {
				si.hasFee = true
				si.enrolledCnt = int(enr.Int64)
				si.billableCnt = int(att.Int64)
				si.unitCents = rate.Int64
				si.totalCents = fee.Int64
			}
			sessions = append(sessions, si)
		}
		_ = rows.Close()
	}

	var summaryRows []map[string]any
	var detailedRows []map[string]any
	perSession := make(map[int64][]map[string]any)
	courseIDSet := make(map[int64]bool)
	var totalFeeSum int64

	for i := range sessions {
		s := &sessions[i]
		courseIDSet[s.courseID] = true
		if !s.hasFee {
			_, _ = billing.CalculateSessionFee(ctx, conn, s.id, false)
			_ = conn.QueryRowContext(ctx, `
				SELECT enrolled_count, attendance_count, applicable_rate_cents, calculated_fee_cents, COALESCE(calculation_time, '')
				FROM session_fees WHERE session_id = ?
			`, s.id).Scan(&s.enrolledCnt, &s.billableCnt, &s.unitCents, &s.totalCents, &s.calcTime)
		}

		rows, err := conn.QueryContext(ctx, `
			SELECT st.student_no, st.name, a.is_trial, a.status, a.timestamp, a.date, a.unit_price_cents, a.calculated_fee_cents
			FROM attendances a
			JOIN students st ON st.id = a.student_id
			WHERE a.session_id = ?
			ORDER BY st.student_no, st.name
		`, s.id)
		if err != nil {
			return nil, "", "", err
		}
		billableCnt, trialCnt := 0, 0
		for rows.Next() {
			var stuNo sql.NullString
			var stuName, status, ts, recDate string
			var isTrialInt int
			var unitN, feeN sql.NullInt64
			if err := rows.Scan(&stuNo, &stuName, &isTrialInt, &status, &ts, &recDate, &unitN, &feeN); err != nil {
				_ = rows.Close()
				return nil, "", "", err
			}
			isTrial := isTrialInt != 0
			if model.IsBillable(status) {
				if isTrial {
					trialCnt++
				} else {
					billableCnt++
				}
			}
			var personalCents int64
			if model.IsBillable(status) && !isTrial {
				if feeN.Valid {
					personalCents = feeN.Int64
				} else {
					personalCents = s.unitCents
				}
			}
			var unitCents int64
			if unitN.Valid {
				unitCents = unitN.Int64
			} else if !isTrial {
				unitCents = s.unitCents
			}
			trialLabel := "否"
			if isTrial {
				trialLabel = "是"
			}
			recTime := ts
			if recTime == "" {
				recTime = recDate
			}
			row := map[string]any{
				"会话ID":      s.id,
				"课程名称":      s.courseName,
				"上课日期":      s.date,
				"课次":        s.sessionNum,
				"学号":        stuNo.String,
				"学生姓名":      stuName,
				"试听":        trialLabel,
				"签到状态":      model.AttendanceStatusLabel(status),
				"记录时间":      recTime,
				"适用单价(元)":   model.CentsToFloat(unitCents),
				"学生应交费用(元)": model.CentsToFloat(personalCents),
				"_cents":    personalCents,
			}
			detailedRows = append(detailedRows, row)
			perSession[s.id] = append(perSession[s.id], row)
		}
		_ = rows.Close()

		totalFeeSum += s.totalCents
		summaryRows = append(summaryRows, map[string]any{
			"课程名称":      s.courseName,
			"上课日期":      s.date,
			"课次编号":      s.sessionNum,
			"定档报名人数":    s.enrolledCnt,
			"计费签到人数":    billableCnt,
			"试听人数":      trialCnt,
			"每人单价(元/节)": model.CentsToFloat(s.unitCents),
			"本节总费用(元)":  model.CentsToFloat(s.totalCents),
			"计算时间":      s.calcTime,
		})
	}

	summaryHeaders := []string{"课程名称", "上课日期", "课次编号", "定档报名人数", "计费签到人数", "试听人数", "每人单价(元/节)", "本节总费用(元)", "计算时间"}
	var summaryTotal map[string]any
	if len(summaryRows) > 0 {
		summaryTotal = map[string]any{"课程名称": "总计", "本节总费用(元)": model.CentsToFloat(totalFeeSum)}
	}
	if err := writeTableSheet(f, "课时费汇总", summaryHeaders, summaryRows, summaryTotal,
		map[string]bool{"每人单价(元/节)": true, "本节总费用(元)": true}, map[string]bool{"上课日期": true}); err != nil {
		return nil, "", "", err
	}

	if len(detailedRows) > 0 {
		type aggKey struct{ no, name string }
		type aggVal struct {
			no, name string
			cnt      int
			cents    int64
		}
		agg := make(map[aggKey]*aggVal)
		for _, r := range detailedRows {
			k := aggKey{r["学号"].(string), r["学生姓名"].(string)}
			v, ok := agg[k]
			if !ok {
				v = &aggVal{no: k.no, name: k.name}
				agg[k] = v
			}
			c := r["_cents"].(int64)
			if c > 0 {
				v.cnt++
			}
			v.cents += c
		}
		list := make([]*aggVal, 0, len(agg))
		var studentTotalCents int64
		for _, v := range agg {
			list = append(list, v)
			studentTotalCents += v.cents
		}
		sort.Slice(list, func(i, j int) bool {
			if list[i].cents != list[j].cents {
				return list[i].cents > list[j].cents
			}
			return list[i].name < list[j].name
		})
		aggRows := make([]map[string]any, 0, len(list))
		for _, v := range list {
			aggRows = append(aggRows, map[string]any{
				"学号":        v.no,
				"学生姓名":      v.name,
				"计费次数":      v.cnt,
				"学生应交费用(元)": model.CentsToFloat(v.cents),
			})
		}
		_ = writeTableSheet(f, "学生费用汇总", []string{"学号", "学生姓名", "计费次数", "学生应交费用(元)"}, aggRows,
			map[string]any{"学号": "总计", "学生应交费用(元)": model.CentsToFloat(studentTotalCents)},
			map[string]bool{"学生应交费用(元)": true}, nil)
	}

	if opts.IncludePerSession {
		sessHeaders := []string{"会话ID", "课程名称", "上课日期", "课次", "学号", "学生姓名", "试听", "签到状态", "记录时间", "适用单价(元)", "学生应交费用(元)"}
		for _, s := range sessions {
			rows := perSession[s.id]
			if len(rows) == 0 {
				continue
			}
			var sumC int64
			for _, r := range rows {
				sumC += r["_cents"].(int64)
			}
			_ = writeTableSheet(f, fmt.Sprintf("session_%d", s.id), sessHeaders, rows,
				map[string]any{"会话ID": "总计", "学生应交费用(元)": model.CentsToFloat(sumC)},
				map[string]bool{"适用单价(元)": true, "学生应交费用(元)": true}, map[string]bool{"上课日期": true})
		}
	}

	if opts.IncludeRules && len(courseIDSet) > 0 {
		cids := make([]any, 0, len(courseIDSet))
		for cid := range courseIDSet {
			cids = append(cids, cid)
		}
		ph := strings.TrimRight(strings.Repeat("?,", len(cids)), ",")
		rows, err := conn.QueryContext(ctx, fmt.Sprintf(`
			SELECT r.course_id, c.course_name, r.min_students, r.max_students, r.price_cents, r.effective_from, COALESCE(r.effective_to, '')
			FROM attendance_rate_rules r JOIN courses c ON c.id = r.course_id
			WHERE r.course_id IN (%s) ORDER BY r.course_id, r.min_students, r.effective_from DESC
		`, ph), cids...)
		if err == nil {
			var ruleRows []map[string]any
			for rows.Next() {
				var cid int64
				var cname, ef, et string
				var minS, maxS int
				var pc int64
				if rows.Scan(&cid, &cname, &minS, &maxS, &pc, &ef, &et) == nil {
					ruleRows = append(ruleRows, map[string]any{
						"课程ID": cid, "课程名称": cname, "最小人数": minS, "最大人数": maxS,
						"单人单价(元/人/节)": model.CentsToFloat(pc), "生效日期": ef, "失效日期": et,
					})
				}
			}
			_ = rows.Close()
			if len(ruleRows) > 0 {
				_ = writeTableSheet(f, "单价规则", []string{"课程ID", "课程名称", "最小人数", "最大人数", "单人单价(元/人/节)", "生效日期", "失效日期"},
					ruleRows, nil, map[string]bool{"单人单价(元/人/节)": true}, map[string]bool{"生效日期": true, "失效日期": true})
			}
		}
	}

	if opts.IncludeTimeSlots && len(courseIDSet) > 0 {
		cids := make([]any, 0, len(courseIDSet))
		for cid := range courseIDSet {
			cids = append(cids, cid)
		}
		ph := strings.TrimRight(strings.Repeat("?,", len(cids)), ",")
		rows, err := conn.QueryContext(ctx, fmt.Sprintf(`
			SELECT t.course_id, c.course_name, t.start_time, t.end_time, t.slot_name, t.sort_order
			FROM course_time_slots t JOIN courses c ON c.id = t.course_id
			WHERE t.course_id IN (%s) ORDER BY t.course_id, t.sort_order
		`, ph), cids...)
		if err == nil {
			var slotRows []map[string]any
			for rows.Next() {
				var cid int64
				var cname, st, et, sname string
				var ord int
				if rows.Scan(&cid, &cname, &st, &et, &sname, &ord) == nil {
					slotRows = append(slotRows, map[string]any{
						"课程ID": cid, "课程名称": cname, "开始时间": st, "结束时间": et, "时段名称": sname, "顺序": ord,
					})
				}
			}
			_ = rows.Close()
			if len(slotRows) > 0 {
				_ = writeTableSheet(f, "时间段配置", []string{"课程ID", "课程名称", "开始时间", "结束时间", "时段名称", "顺序"},
					slotRows, nil, nil, nil)
			}
		}
	}

	ts := time.Now().Format("20060102_150405")
	if opts.StudentID > 0 {
		var stuName string
		var stuNo sql.NullString
		if conn.QueryRowContext(ctx, `SELECT name, student_no FROM students WHERE id = ?`, opts.StudentID).Scan(&stuName, &stuNo) == nil {
			var shareRows []map[string]any
			var totalShare int64
			for _, r := range detailedRows {
				if r["学生姓名"].(string) == stuName && (r["学号"].(string) == "" || r["学号"].(string) == stuNo.String) {
					shareRows = append(shareRows, r)
					totalShare += r["_cents"].(int64)
				}
			}
			var tot map[string]any
			if len(shareRows) > 0 {
				tot = map[string]any{"课程名称": fmt.Sprintf("总计 (%s)", stuName), "学生应交费用(元)": model.CentsToFloat(totalShare)}
			}
			_ = writeTableSheet(f, "学生个人明细", []string{"课程名称", "上课日期", "课次", "试听", "签到状态", "适用单价(元)", "学生应交费用(元)"},
				shareRows, tot, map[string]bool{"适用单价(元)": true, "学生应交费用(元)": true}, map[string]bool{"上课日期": true})
			return f, fmt.Sprintf("学生费用_%s_%s.xlsx", stuName, ts), "student_fee_report.xlsx", nil
		}
	}

	return f, fmt.Sprintf("考勤计费报表_%s.xlsx", ts), "attendance_billing_report.xlsx", nil
}

type MonthlyBillItem struct {
	Date          string
	CourseName    string
	SessionNumber int
	EnrolledCount int
	UnitCents     int64
	StatusLabel   string
	IsTrial       bool
	AmountCents   int64
}

type MonthlyBillSummary struct {
	StudentNo        string
	StudentName      string
	Phone            string
	CoursesDisplay   string
	BillableCount    int
	TrialCount       int
	NonBillableCount int
	TotalCents       int64
	Items            []MonthlyBillItem
}

func WriteMonthlyBillsHTTP(w http.ResponseWriter, monthStr string, summaries []MonthlyBillSummary, grandTotalCents int64) error {
	f, err := BuildMonthlyBills(monthStr, summaries, grandTotalCents)
	if err != nil {
		return err
	}
	defer func() { _ = f.Close() }()
	ts := time.Now().Format("20060102_150405")
	return writeHTTPExcel(w, f, fmt.Sprintf("月度账单_%s_%s.xlsx", monthStr, ts), fmt.Sprintf("monthly_bills_%s.xlsx", monthStr))
}

func BuildMonthlyBills(monthStr string, summaries []MonthlyBillSummary, grandTotalCents int64) (*excelize.File, error) {
	f := excelize.NewFile()
	defer func() { _ = f.DeleteSheet("Sheet1") }()

	var sRows, dRows []map[string]any
	for _, entry := range summaries {
		sRows = append(sRows, map[string]any{
			"月份":        monthStr,
			"学号":        entry.StudentNo,
			"学生姓名":      entry.StudentName,
			"联系电话":      entry.Phone,
			"涉及课程":      entry.CoursesDisplay,
			"计费次数":      entry.BillableCount,
			"试听次数":      entry.TrialCount,
			"缺席/请假次数":   entry.NonBillableCount,
			"本月应交总额(元)": model.CentsToFloat(entry.TotalCents),
		})
		for _, it := range entry.Items {
			trial := "否"
			if it.IsTrial {
				trial = "是"
			}
			dRows = append(dRows, map[string]any{
				"月份":        monthStr,
				"学号":        entry.StudentNo,
				"学生姓名":      entry.StudentName,
				"课程名称":      it.CourseName,
				"上课日期":      it.Date,
				"课次":        it.SessionNumber,
				"定档人数":      it.EnrolledCount,
				"单价(元/人/节)": model.CentsToFloat(it.UnitCents),
				"状态":        it.StatusLabel,
				"试听":        trial,
				"应交金额(元)":   model.CentsToFloat(it.AmountCents),
			})
		}
	}

	var sTot, dTot map[string]any
	if len(sRows) > 0 {
		sTot = map[string]any{"月份": "合计", "本月应交总额(元)": model.CentsToFloat(grandTotalCents)}
		dTot = map[string]any{"月份": "合计", "应交金额(元)": model.CentsToFloat(grandTotalCents)}
	}
	if err := writeTableSheet(f, "月度学生账单汇总", []string{"月份", "学号", "学生姓名", "联系电话", "涉及课程", "计费次数", "试听次数", "缺席/请假次数", "本月应交总额(元)"},
		sRows, sTot, map[string]bool{"本月应交总额(元)": true}, nil); err != nil {
		return nil, err
	}
	if err := writeTableSheet(f, "月度上课计费明细", []string{"月份", "学号", "学生姓名", "课程名称", "上课日期", "课次", "定档人数", "单价(元/人/节)", "状态", "试听", "应交金额(元)"},
		dRows, dTot, map[string]bool{"单价(元/人/节)": true, "应交金额(元)": true}, map[string]bool{"上课日期": true}); err != nil {
		return nil, err
	}
	return f, nil
}

// Unused import safeguard if needed by tests.
var _ = io.Discard
