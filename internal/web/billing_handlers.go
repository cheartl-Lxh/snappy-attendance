package web

import (
	"context"
	"database/sql"
	"fmt"
	"net/http"
	"sort"
	"strconv"
	"strings"
	"time"

	"snappy-attendance/internal/auth"
	"snappy-attendance/internal/billing"
	"snappy-attendance/internal/excel"
	"snappy-attendance/internal/model"
)

func (s *Server) handleFeeCalculationGet(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	courses, _ := s.allowedCourses(ctx, su)
	for i := range courses {
		courses[i].Rules, _ = billing.LoadCourseRules(ctx, s.db, courses[i].ID)
	}

	type feeSess struct {
		ID              int64
		CourseName      string
		SessionNumber   int
		Date            string
		HasFee          bool
		EnrolledCount   int
		ApplicableRate  int64
		AttendanceCount int
		CalculatedFee   int64
	}
	var sessions []feeSess
	if len(courses) > 0 {
		ids := make([]int64, len(courses))
		for i, c := range courses {
			ids[i] = c.ID
		}
		ph, args := sqlPlaceholders(ids)
		rows, err := s.db.QueryContext(ctx, fmt.Sprintf(`
			SELECT s.id, c.course_name, s.session_number, s.date,
			       sf.enrolled_count, sf.applicable_rate_cents, sf.attendance_count, sf.calculated_fee_cents
			FROM sessions s
			JOIN courses c ON c.id = s.course_id
			LEFT JOIN session_fees sf ON sf.session_id = s.id
			WHERE s.course_id IN (%s)
			ORDER BY s.date DESC, s.session_number DESC
		`, ph), args...)
		if err == nil {
			for rows.Next() {
				var fs feeSess
				var enr, rate, att, fee sql.NullInt64
				if rows.Scan(&fs.ID, &fs.CourseName, &fs.SessionNumber, &fs.Date, &enr, &rate, &att, &fee) == nil {
					if enr.Valid {
						fs.HasFee = true
						fs.EnrolledCount = int(enr.Int64)
						fs.ApplicableRate = rate.Int64
						fs.AttendanceCount = int(att.Int64)
						fs.CalculatedFee = fee.Int64
					}
					sessions = append(sessions, fs)
				}
			}
			_ = rows.Close()
		}
	}

	s.render(w, r, "fee_calculation.html", "fee_calculation", su, map[string]any{
		"Courses":  courses,
		"Sessions": sessions,
	})
}

func (s *Server) handleFeeCalculationPost(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	forceTier := r.FormValue("force_recompute_tier") == "1"
	sessIDStr := strings.TrimSpace(r.FormValue("session_id"))
	courseIDStr := strings.TrimSpace(r.FormValue("course_id"))

	if sessIDStr != "" {
		sid, err := strconv.ParseInt(sessIDStr, 10, 64)
		var cid int64
		var num int
		if err != nil || s.db.QueryRowContext(ctx, `SELECT course_id, session_number FROM sessions WHERE id = ?`, sid).Scan(&cid, &num) != nil {
			s.redirectFlash(w, r, "/fee-calculation/", "danger", "未找到课次")
			return
		}
		if !s.canAccessCourse(ctx, su, cid) {
			http.Error(w, "无权限操作该课次", http.StatusForbidden)
			return
		}
		fee, err := billing.CalculateSessionFee(ctx, s.db, sid, forceTier)
		if err != nil {
			s.redirectFlash(w, r, "/fee-calculation/", "danger", "计算失败: "+err.Error())
			return
		}
		s.redirectFlash(w, r, "/fee-calculation/", "success", fmt.Sprintf("第%d次课费用重算完成: ¥%s", num, model.FormatYuan(fee)))
		return
	}

	if courseIDStr != "" {
		cid, err := strconv.ParseInt(courseIDStr, 10, 64)
		if err != nil || !s.canAccessCourse(ctx, su, cid) {
			http.Error(w, "无权限操作该课程", http.StatusForbidden)
			return
		}
		var cname string
		_ = s.db.QueryRowContext(ctx, `SELECT course_name FROM courses WHERE id = ?`, cid).Scan(&cname)
		rows, err := s.db.QueryContext(ctx, `SELECT id FROM sessions WHERE course_id = ?`, cid)
		var sids []int64
		if err == nil {
			for rows.Next() {
				var id int64
				if rows.Scan(&id) == nil {
					sids = append(sids, id)
				}
			}
			_ = rows.Close()
		}
		if len(sids) == 0 {
			s.redirectFlash(w, r, "/fee-calculation/", "warning", fmt.Sprintf("课程 '%s' 没有可计算的课次", cname))
			return
		}
		var total int64
		for _, id := range sids {
			f, err := billing.CalculateSessionFee(ctx, s.db, id, forceTier)
			if err != nil {
				s.redirectFlash(w, r, "/fee-calculation/", "danger", "计算出错: "+err.Error())
				return
			}
			total += f
		}
		s.redirectFlash(w, r, "/fee-calculation/", "success", fmt.Sprintf("课程 '%s' 的 %d 次课总费用: ¥%s", cname, len(sids), model.FormatYuan(total)))
		return
	}

	s.redirectFlash(w, r, "/fee-calculation/", "warning", "请选择课程或课次")
}

type monthlySummaryView struct {
	StudentID        int64
	StudentNo        string
	StudentName      string
	Phone            string
	CoursesDisplay   string
	BillableCount    int
	TrialCount       int
	NonBillableCount int
	TotalCents       int64
	Items            []excel.MonthlyBillItem
}

func (s *Server) buildMonthlyData(ctx context.Context, su *auth.SessionUser, monthStr, courseIDStr, studentQuery string) (courses []courseOpt, summaries []monthlySummaryView, grandTotal int64, totalBillable int, err error, forbidden bool) {
	courses, err = s.allowedCourses(ctx, su)
	if err != nil {
		return
	}
	targetIDs := make([]int64, len(courses))
	for i, c := range courses {
		targetIDs[i] = c.ID
	}
	if courseIDStr != "" {
		cid, parseErr := strconv.ParseInt(courseIDStr, 10, 64)
		if parseErr != nil || !s.canAccessCourse(ctx, su, cid) {
			return courses, nil, 0, 0, fmt.Errorf("无权限访问该课程"), true
		}
		targetIDs = []int64{cid}
	}
	if len(targetIDs) == 0 || len(monthStr) != 7 {
		return
	}

	ph, args := sqlPlaceholders(targetIDs)
	q := fmt.Sprintf(`
		SELECT st.id, COALESCE(st.student_no,''), st.name, st.phone,
		       c.course_name, s.date, s.session_number,
		       COALESCE(sf.enrolled_count,0), COALESCE(sf.applicable_rate_cents,0),
		       a.status, a.is_trial, a.unit_price_cents, a.calculated_fee_cents
		FROM attendances a
		JOIN students st ON st.id = a.student_id
		JOIN sessions s ON s.id = a.session_id
		JOIN courses c ON c.id = s.course_id
		LEFT JOIN session_fees sf ON sf.session_id = s.id
		WHERE s.course_id IN (%s) AND substr(s.date, 1, 7) = ?
	`, ph)
	args = append(args, monthStr)
	if studentQuery != "" {
		q += " AND (st.name LIKE ? OR st.student_no LIKE ?)"
		like := "%" + studentQuery + "%"
		args = append(args, like, like)
	}
	q += " ORDER BY st.name, s.date, s.session_number"

	rows, err := s.db.QueryContext(ctx, q, args...)
	if err != nil {
		return
	}
	defer rows.Close()

	type acc struct {
		view    monthlySummaryView
		courses map[string]struct{}
	}
	byStu := make(map[int64]*acc)
	for rows.Next() {
		var stuID int64
		var stuNo, stuName, phone, cname, sdate, status string
		var sessNum, enrolledCnt, isTrialInt int
		var sessRate int64
		var unitN, feeN sql.NullInt64
		if err = rows.Scan(&stuID, &stuNo, &stuName, &phone, &cname, &sdate, &sessNum, &enrolledCnt, &sessRate, &status, &isTrialInt, &unitN, &feeN); err != nil {
			return
		}
		a, ok := byStu[stuID]
		if !ok {
			a = &acc{
				view:    monthlySummaryView{StudentID: stuID, StudentNo: stuNo, StudentName: stuName, Phone: phone},
				courses: make(map[string]struct{}),
			}
			byStu[stuID] = a
		}
		a.courses[cname] = struct{}{}
		isTrial := isTrialInt != 0
		unitC := sessRate
		if unitN.Valid {
			unitC = unitN.Int64
		}
		var amt int64
		if model.IsBillable(status) {
			if isTrial {
				a.view.TrialCount++
			} else {
				a.view.BillableCount++
				totalBillable++
				if feeN.Valid {
					amt = feeN.Int64
				} else {
					amt = unitC
				}
			}
		} else {
			a.view.NonBillableCount++
		}
		a.view.TotalCents += amt
		grandTotal += amt
		a.view.Items = append(a.view.Items, excel.MonthlyBillItem{
			Date: sdate, CourseName: cname, SessionNumber: sessNum,
			EnrolledCount: enrolledCnt, UnitCents: unitC,
			StatusLabel: model.AttendanceStatusLabel(status), IsTrial: isTrial, AmountCents: amt,
		})
	}

	summaries = make([]monthlySummaryView, 0, len(byStu))
	for _, a := range byStu {
		cList := make([]string, 0, len(a.courses))
		for c := range a.courses {
			cList = append(cList, c)
		}
		sort.Strings(cList)
		a.view.CoursesDisplay = strings.Join(cList, "、")
		summaries = append(summaries, a.view)
	}
	sort.Slice(summaries, func(i, j int) bool {
		if summaries[i].TotalCents != summaries[j].TotalCents {
			return summaries[i].TotalCents > summaries[j].TotalCents
		}
		return summaries[i].StudentName < summaries[j].StudentName
	})
	return
}

func (s *Server) handleMonthlyBillsGet(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	monthStr := strings.TrimSpace(r.URL.Query().Get("month"))
	if len(monthStr) != 7 {
		monthStr = time.Now().Format("2006-01")
	}
	courseIDStr := strings.TrimSpace(r.URL.Query().Get("course_id"))
	studentQuery := strings.TrimSpace(r.URL.Query().Get("student_query"))

	courses, summaries, grandTotal, totalBillable, err, forbidden := s.buildMonthlyData(ctx, su, monthStr, courseIDStr, studentQuery)
	if forbidden {
		http.Error(w, err.Error(), http.StatusForbidden)
		return
	}

	var availMonths []string
	if len(courses) > 0 {
		ids := make([]int64, len(courses))
		for i, c := range courses {
			ids[i] = c.ID
		}
		ph, args := sqlPlaceholders(ids)
		rows, mErr := s.db.QueryContext(ctx, fmt.Sprintf(`
			SELECT DISTINCT substr(date, 1, 7) AS ym FROM sessions WHERE course_id IN (%s) ORDER BY ym DESC
		`, ph), args...)
		if mErr == nil {
			for rows.Next() {
				var ym string
				if rows.Scan(&ym) == nil && ym != "" {
					availMonths = append(availMonths, ym)
				}
			}
			_ = rows.Close()
		}
	}

	s.render(w, r, "monthly_bills.html", "monthly_bills", su, map[string]any{
		"Courses":          courses,
		"Month":            monthStr,
		"AvailableMonths":  availMonths,
		"SelectedCourseID": courseIDStr,
		"StudentQuery":     studentQuery,
		"Summaries":        summaries,
		"GrandTotal":       grandTotal,
		"TotalBillable":    totalBillable,
	})
}

func (s *Server) handleMonthlyBillsPost(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	monthStr := strings.TrimSpace(r.FormValue("month"))
	if len(monthStr) != 7 {
		monthStr = time.Now().Format("2006-01")
	}
	courseIDStr := strings.TrimSpace(r.FormValue("course_id"))
	studentQuery := strings.TrimSpace(r.FormValue("student_query"))
	_, summaries, grandTotal, _, err, forbidden := s.buildMonthlyData(r.Context(), su, monthStr, courseIDStr, studentQuery)
	if forbidden {
		http.Error(w, err.Error(), http.StatusForbidden)
		return
	}
	exSummaries := make([]excel.MonthlyBillSummary, len(summaries))
	for i, m := range summaries {
		exSummaries[i] = excel.MonthlyBillSummary{
			StudentNo: m.StudentNo, StudentName: m.StudentName, Phone: m.Phone,
			CoursesDisplay: m.CoursesDisplay, BillableCount: m.BillableCount,
			TrialCount: m.TrialCount, NonBillableCount: m.NonBillableCount,
			TotalCents: m.TotalCents, Items: m.Items,
		}
	}
	if err := excel.WriteMonthlyBillsHTTP(w, monthStr, exSummaries, grandTotal); err != nil {
		s.redirectFlash(w, r, "/monthly-bills/", "danger", "导出月度账单失败: "+err.Error())
	}
}

func (s *Server) handleExportExcelGet(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	courses, _ := s.allowedCourses(ctx, su)
	type profOpt struct {
		ID   int64
		Name string
	}
	var professors []profOpt
	if su.IsAdmin() {
		rows, err := s.db.QueryContext(ctx, `SELECT id, name FROM professors ORDER BY id`)
		if err == nil {
			for rows.Next() {
				var p profOpt
				if rows.Scan(&p.ID, &p.Name) == nil {
					professors = append(professors, p)
				}
			}
			_ = rows.Close()
		}
	}
	s.render(w, r, "export_excel.html", "export_excel", su, map[string]any{
		"Courses":          courses,
		"Professors":       professors,
		"SelectedCourseID": r.URL.Query().Get("course_id"),
	})
}

func (s *Server) handleExportExcelPost(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	allowedIDs, _ := s.allowedCourseIDs(ctx, su)
	if len(allowedIDs) == 0 {
		s.redirectFlash(w, r, "/export-excel/", "warning", "暂无可导出的课程")
		return
	}

	courseIDStr := strings.TrimSpace(r.FormValue("course_id"))
	profIDStr := strings.TrimSpace(r.FormValue("professor_id"))
	startDate := strings.TrimSpace(r.FormValue("start_date"))
	endDate := strings.TrimSpace(r.FormValue("end_date"))
	includePerSess := r.FormValue("include_per_session") == "on"

	if courseIDStr != "" {
		cid, err := strconv.ParseInt(courseIDStr, 10, 64)
		if err != nil || !s.canAccessCourse(ctx, su, cid) {
			http.Error(w, "无权限导出该课程", http.StatusForbidden)
			return
		}
		allowedIDs = []int64{cid}
	}
	if profIDStr != "" {
		pid, err := strconv.ParseInt(profIDStr, 10, 64)
		if err != nil {
			http.Error(w, "无效教师参数", http.StatusForbidden)
			return
		}
		if !su.IsAdmin() && pid != su.ProfessorID {
			http.Error(w, "无权限导出其他教师的课程", http.StatusForbidden)
			return
		}
		pRows, err := s.db.QueryContext(ctx, `SELECT course_id FROM professor_courses WHERE professor_id = ?`, pid)
		var pCourses []int64
		if err == nil {
			for pRows.Next() {
				var id int64
				if pRows.Scan(&id) == nil {
					pCourses = append(pCourses, id)
				}
			}
			_ = pRows.Close()
		}
		allowSet := make(map[int64]bool)
		for _, id := range allowedIDs {
			allowSet[id] = true
		}
		var inter []int64
		for _, id := range pCourses {
			if allowSet[id] {
				inter = append(inter, id)
			}
		}
		allowedIDs = inter
	}

	var sids []int64
	if len(allowedIDs) > 0 {
		ph, args := sqlPlaceholders(allowedIDs)
		q := fmt.Sprintf(`SELECT id FROM sessions WHERE course_id IN (%s)`, ph)
		if startDate != "" && endDate != "" {
			q += " AND date >= ? AND date <= ?"
			args = append(args, startDate, endDate)
		}
		q += " ORDER BY date DESC, session_number DESC"
		rows, err := s.db.QueryContext(ctx, q, args...)
		if err == nil {
			for rows.Next() {
				var id int64
				if rows.Scan(&id) == nil {
					sids = append(sids, id)
				}
			}
			_ = rows.Close()
		}
	}

	if err := excel.WriteFullReportHTTP(ctx, s.db, w, excel.FullReportOptions{
		SessionIDs: sids, IncludePerSession: includePerSess, IncludeRules: true, IncludeTimeSlots: true,
	}); err != nil {
		s.redirectFlash(w, r, "/export-excel/", "danger", "导出 Excel 失败: "+err.Error())
	}
}

func parseIDList(vals []string) []int64 {
	out := make([]int64, 0, len(vals))
	for _, v := range vals {
		if id, err := strconv.ParseInt(strings.TrimSpace(v), 10, 64); err == nil && id > 0 {
			out = append(out, id)
		}
	}
	return out
}

func (s *Server) handleExportSelectedSessions(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ids := parseIDList(r.Form["session_ids"])
	if len(ids) == 0 {
		s.redirectFlash(w, r, "/admin-dashboard/", "danger", "请选择要导出的课次")
		return
	}
	if err := excel.WriteFullReportHTTP(r.Context(), s.db, w, excel.FullReportOptions{
		SessionIDs: ids, IncludePerSession: true, IncludeRules: true, IncludeTimeSlots: true,
	}); err != nil {
		s.redirectFlash(w, r, "/admin-dashboard/", "danger", "导出失败: "+err.Error())
	}
}

func (s *Server) handleProfessorExportSelectedSessions(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	ids := parseIDList(r.Form["session_ids"])
	if len(ids) == 0 {
		s.redirectFlash(w, r, "/professor/", "danger", "请选择要导出的课次")
		return
	}
	for _, sid := range ids {
		var cid int64
		if s.db.QueryRowContext(ctx, `SELECT course_id FROM sessions WHERE id = ?`, sid).Scan(&cid) != nil || !s.canAccessCourse(ctx, su, cid) {
			http.Error(w, "包含无权访问的课次", http.StatusForbidden)
			return
		}
	}
	if err := excel.WriteFullReportHTTP(ctx, s.db, w, excel.FullReportOptions{
		SessionIDs: ids, IncludePerSession: true, IncludeRules: true, IncludeTimeSlots: true,
	}); err != nil {
		s.redirectFlash(w, r, "/professor/", "danger", "导出失败: "+err.Error())
	}
}

func (s *Server) handleExportAttendanceDetail(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	sid, err := strconv.ParseInt(r.PathValue("id"), 10, 64)
	var cid int64
	if err != nil || s.db.QueryRowContext(ctx, `SELECT course_id FROM sessions WHERE id = ?`, sid).Scan(&cid) != nil {
		http.NotFound(w, r)
		return
	}
	if !s.canAccessCourse(ctx, su, cid) {
		http.Error(w, "无权限导出该课次", http.StatusForbidden)
		return
	}
	if err := excel.WriteFullReportHTTP(ctx, s.db, w, excel.FullReportOptions{
		SessionIDs: []int64{sid}, IncludePerSession: true, IncludeRules: true, IncludeTimeSlots: true,
	}); err != nil {
		s.redirectFlash(w, r, "/fee-calculation/", "danger", "导出失败: "+err.Error())
	}
}

func (s *Server) loadStudentsForCourses(ctx context.Context, courseIDs []int64) []model.Student {
	if len(courseIDs) == 0 {
		return nil
	}
	ph, args := sqlPlaceholders(courseIDs)
	rows, err := s.db.QueryContext(ctx, fmt.Sprintf(`
		SELECT DISTINCT st.id, COALESCE(st.student_no,''), st.name
		FROM students st JOIN course_enrollments e ON e.student_id = st.id
		WHERE e.course_id IN (%s) ORDER BY st.name
	`, ph), args...)
	var out []model.Student
	if err == nil {
		for rows.Next() {
			var st model.Student
			if rows.Scan(&st.ID, &st.StudentNo, &st.Name) == nil {
				out = append(out, st)
			}
		}
		_ = rows.Close()
	}
	return out
}

func (s *Server) handleStudentFeeSummaryGet(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	courses, _ := s.allowedCourses(ctx, su)
	ids := make([]int64, len(courses))
	for i, c := range courses {
		ids[i] = c.ID
	}
	s.render(w, r, "student_fee_summary.html", "student_fee_summary", su, map[string]any{
		"Courses":  courses,
		"Students": s.loadStudentsForCourses(ctx, ids),
		"CourseID": r.URL.Query().Get("course_id"),
	})
}

func (s *Server) handleStudentFeeSummaryPost(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	courses, _ := s.allowedCourses(ctx, su)
	allowedIDs := make([]int64, len(courses))
	for i, c := range courses {
		allowedIDs[i] = c.ID
	}

	courseIDStr := strings.TrimSpace(r.FormValue("course_id"))
	stuIDStr := strings.TrimSpace(r.FormValue("student_id"))
	stuQuery := strings.TrimSpace(r.FormValue("student_query"))
	startDate := strings.TrimSpace(r.FormValue("start_date"))
	endDate := strings.TrimSpace(r.FormValue("end_date"))

	stuID, _ := strconv.ParseInt(stuIDStr, 10, 64)
	if stuID == 0 && stuQuery != "" && len(allowedIDs) > 0 {
		ph, args := sqlPlaceholders(allowedIDs)
		args = append(args, stuQuery, stuQuery, "%"+stuQuery+"%")
		_ = s.db.QueryRowContext(ctx, fmt.Sprintf(`
			SELECT DISTINCT st.id FROM students st JOIN course_enrollments e ON e.student_id = st.id
			WHERE e.course_id IN (%s) AND (LOWER(st.name)=LOWER(?) OR LOWER(st.student_no)=LOWER(?) OR st.name LIKE ?)
			LIMIT 1
		`, ph), args...).Scan(&stuID)
	}
	if stuID == 0 {
		s.redirectFlash(w, r, "/student-fee-summary/", "danger", "请选择学生或输入学生姓名搜索")
		return
	}

	var stu model.Student
	var stuNo sql.NullString
	if err := s.db.QueryRowContext(ctx, `SELECT id, student_no, name FROM students WHERE id = ?`, stuID).Scan(&stu.ID, &stuNo, &stu.Name); err != nil {
		s.redirectFlash(w, r, "/student-fee-summary/", "danger", "未找到该学生")
		return
	}
	stu.StudentNo = stuNo.String

	if !su.IsAdmin() {
		if len(allowedIDs) == 0 {
			http.Error(w, "无权查看该学生费用", http.StatusForbidden)
			return
		}
		ph, args := sqlPlaceholders(allowedIDs)
		args = append([]any{stuID}, args...)
		var ok int
		if s.db.QueryRowContext(ctx, fmt.Sprintf(`SELECT 1 FROM course_enrollments WHERE student_id = ? AND course_id IN (%s) LIMIT 1`, ph), args...).Scan(&ok) != nil {
			http.Error(w, "无权查看非所授课程的学生费用", http.StatusForbidden)
			return
		}
	}

	targetCourseIDs := allowedIDs
	if courseIDStr != "" {
		cid, err := strconv.ParseInt(courseIDStr, 10, 64)
		if err != nil || !s.canAccessCourse(ctx, su, cid) {
			http.Error(w, "无权访问该课程", http.StatusForbidden)
			return
		}
		targetCourseIDs = []int64{cid}
	}

	type detailRow struct {
		CourseName      string
		Date            string
		SessionNumber   int
		SessionFeeCents int64
		AttendanceCount int
		ShareCents      int64
	}
	var detailed []detailRow
	var totalShare int64
	if len(targetCourseIDs) > 0 {
		ph, args := sqlPlaceholders(targetCourseIDs)
		q := fmt.Sprintf(`
			SELECT c.course_name, s.date, s.session_number,
			       COALESCE(sf.calculated_fee_cents,0), COALESCE(sf.attendance_count,0), COALESCE(sf.applicable_rate_cents,0),
			       a.status, a.is_trial, a.calculated_fee_cents
			FROM attendances a
			JOIN sessions s ON s.id = a.session_id
			JOIN courses c ON c.id = s.course_id
			LEFT JOIN session_fees sf ON sf.session_id = s.id
			WHERE a.student_id = ? AND s.course_id IN (%s)
		`, ph)
		qArgs := append([]any{stuID}, args...)
		if startDate != "" && endDate != "" {
			q += " AND s.date >= ? AND s.date <= ?"
			qArgs = append(qArgs, startDate, endDate)
		}
		q += " ORDER BY s.date DESC, s.session_number DESC"
		rows, err := s.db.QueryContext(ctx, q, qArgs...)
		if err == nil {
			for rows.Next() {
				var dr detailRow
				var rateC int64
				var status string
				var isTrial int
				var recFeeN sql.NullInt64
				if rows.Scan(&dr.CourseName, &dr.Date, &dr.SessionNumber, &dr.SessionFeeCents, &dr.AttendanceCount, &rateC, &status, &isTrial, &recFeeN) == nil {
					if recFeeN.Valid {
						dr.ShareCents = recFeeN.Int64
					} else if model.IsBillable(status) && isTrial == 0 {
						dr.ShareCents = rateC
					}
					totalShare += dr.ShareCents
					detailed = append(detailed, dr)
				}
			}
			_ = rows.Close()
		}
	}

	s.render(w, r, "student_fee_summary.html", "student_fee_summary", su, map[string]any{
		"Courses":    courses,
		"Students":   s.loadStudentsForCourses(ctx, allowedIDs),
		"Student":    stu,
		"CourseID":   courseIDStr,
		"StartDate":  startDate,
		"EndDate":    endDate,
		"Detailed":   detailed,
		"Searched":   true,
		"TotalShare": totalShare,
	})
}

func (s *Server) handleExportStudentFees(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	stuID, err := strconv.ParseInt(strings.TrimSpace(r.FormValue("student_id")), 10, 64)
	if err != nil || stuID <= 0 {
		s.redirectFlash(w, r, "/student-fee-summary/", "danger", "请选择学生")
		return
	}
	allowedIDs, _ := s.allowedCourseIDs(ctx, su)
	if !su.IsAdmin() {
		if len(allowedIDs) == 0 {
			http.Error(w, "无权导出该学生费用", http.StatusForbidden)
			return
		}
		ph, args := sqlPlaceholders(allowedIDs)
		args = append([]any{stuID}, args...)
		var ok int
		if s.db.QueryRowContext(ctx, fmt.Sprintf(`SELECT 1 FROM course_enrollments WHERE student_id = ? AND course_id IN (%s) LIMIT 1`, ph), args...).Scan(&ok) != nil {
			http.Error(w, "无权导出该学生费用", http.StatusForbidden)
			return
		}
	}
	courseIDStr := strings.TrimSpace(r.FormValue("course_id"))
	startDate := strings.TrimSpace(r.FormValue("start_date"))
	endDate := strings.TrimSpace(r.FormValue("end_date"))
	if courseIDStr != "" {
		cid, e := strconv.ParseInt(courseIDStr, 10, 64)
		if e != nil || !s.canAccessCourse(ctx, su, cid) {
			http.Error(w, "无权访问该课程", http.StatusForbidden)
			return
		}
		allowedIDs = []int64{cid}
	}

	var sids []int64
	if len(allowedIDs) > 0 {
		ph, args := sqlPlaceholders(allowedIDs)
		q := fmt.Sprintf(`
			SELECT DISTINCT s.id FROM sessions s
			JOIN attendances a ON a.session_id = s.id
			WHERE a.student_id = ? AND s.course_id IN (%s)
		`, ph)
		qArgs := append([]any{stuID}, args...)
		if startDate != "" && endDate != "" {
			q += " AND s.date >= ? AND s.date <= ?"
			qArgs = append(qArgs, startDate, endDate)
		}
		q += " ORDER BY s.date DESC"
		rows, err := s.db.QueryContext(ctx, q, qArgs...)
		if err == nil {
			for rows.Next() {
				var id int64
				if rows.Scan(&id) == nil {
					sids = append(sids, id)
				}
			}
			_ = rows.Close()
		}
	}

	if err := excel.WriteFullReportHTTP(ctx, s.db, w, excel.FullReportOptions{
		SessionIDs: sids, StudentID: stuID, IncludePerSession: true, IncludeRules: true, IncludeTimeSlots: true,
	}); err != nil {
		s.redirectFlash(w, r, "/student-fee-summary/", "danger", "导出学生费用失败: "+err.Error())
	}
}
