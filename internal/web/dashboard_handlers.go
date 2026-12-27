package web

import (
	"context"
	"database/sql"
	"fmt"
	"net/http"
	"strconv"
	"strings"
	"time"

	"snappy-attendance/internal/auth"
	"snappy-attendance/internal/billing"
	"snappy-attendance/internal/db"
	"snappy-attendance/internal/model"
	"snappy-attendance/internal/service"
)

func addTwoHours(hhmm string) string {
	t, err := time.Parse("15:04", hhmm)
	if err != nil {
		return ""
	}
	return t.Add(2 * time.Hour).Format("15:04")
}

func parseDateTimeLocal(raw string) (attDate string, attTS string, hhmm string) {
	now := time.Now()
	raw = strings.TrimSpace(strings.ReplaceAll(raw, "T", " "))
	if raw == "" {
		return now.Format("2006-01-02"), now.Format("2006-01-02 15:04:05"), now.Format("15:04")
	}
	for _, layout := range []string{"2006-01-02 15:04:05", "2006-01-02 15:04", "2006-01-02"} {
		if t, err := time.ParseInLocation(layout, raw, time.Local); err == nil {
			return t.Format("2006-01-02"), t.Format("2006-01-02 15:04:05"), t.Format("15:04")
		}
	}
	return now.Format("2006-01-02"), now.Format("2006-01-02 15:04:05"), now.Format("15:04")
}

type profAttRec struct {
	ID         int64
	StudentNo  string
	StuName    string
	Timestamp  string
	Status     string
	IsTrial    bool
	FeeCents   int64
}

type profSessionView struct {
	ID               int64
	SessionNumber    int
	Date             string
	StartTime        string
	EndTime          string
	TierStudentCount int
	HasFee           bool
	EnrolledCount    int
	AttendanceCount  int
	ApplicableRate   int64
	CalculatedFee    int64
	Records          []profAttRec
}

type profEnrollmentView struct {
	ID             int64
	StudentNo      string
	Name           string
	Phone          string
	EnrollmentType string
	Status         string
}

type profOverviewRow struct {
	CourseID       int64
	CourseName     string
	SessionDate    string
	SessionNumber  int
	TotalStudents  int
	AttendedCount  int
	AbsentCount    int
	AttendanceRate float64
	FeeCents       int64
}

type profStudentDetailRow struct {
	Date            string
	SessionNumber   int
	StatusLabel     string
	IsTrial         bool
	SessionFeeCents int64
	ShareCents      int64
}

func (s *Server) handleProfessorGet(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	classes, _ := s.allowedCourses(ctx, su)
	today := todayStr()

	data := map[string]any{
		"Classes":              classes,
		"TodayStr":             today,
		"DefaultAttendanceStr": today + "T08:30",
	}

	courseIDStr := strings.TrimSpace(r.URL.Query().Get("course_id"))
	if courseIDStr == "" {
		var overview []profOverviewRow
		var totalFee int64
		if len(classes) > 0 {
			ids := make([]int64, len(classes))
			for i, c := range classes {
				ids[i] = c.ID
			}
			ph, args := sqlPlaceholders(ids)
			rows, err := s.db.QueryContext(ctx, fmt.Sprintf(`
				SELECT s.course_id, c.course_name, s.date, s.session_number, COALESCE(s.tier_student_count,0),
				       sf.enrolled_count, sf.calculated_fee_cents,
				       (SELECT COUNT(*) FROM attendances a WHERE a.session_id = s.id AND a.is_trial = 0),
				       (SELECT COUNT(*) FROM attendances a WHERE a.session_id = s.id AND a.is_trial = 0 AND a.status IN ('present','late'))
				FROM sessions s
				JOIN courses c ON c.id = s.course_id
				LEFT JOIN session_fees sf ON sf.session_id = s.id
				WHERE s.course_id IN (%s)
				ORDER BY s.date DESC, s.session_number DESC
			`, ph), args...)
			if err == nil {
				for rows.Next() {
					var row profOverviewRow
					var tierCfg, nonTrial, attended int
					var enrN, feeN sql.NullInt64
					if rows.Scan(&row.CourseID, &row.CourseName, &row.SessionDate, &row.SessionNumber, &tierCfg, &enrN, &feeN, &nonTrial, &attended) == nil {
						totalSt := nonTrial
						if enrN.Valid && enrN.Int64 > 0 {
							totalSt = int(enrN.Int64)
						} else if tierCfg > 0 {
							totalSt = tierCfg
						}
						row.TotalStudents = totalSt
						row.AttendedCount = attended
						if totalSt > attended {
							row.AbsentCount = totalSt - attended
						}
						if totalSt > 0 {
							row.AttendanceRate = float64(attended) / float64(totalSt) * 100.0
						}
						if feeN.Valid {
							row.FeeCents = feeN.Int64
						}
						totalFee += row.FeeCents
						overview = append(overview, row)
					}
				}
				_ = rows.Close()
			}
		}
		if len(overview) > 200 {
			overview = overview[:200]
		}
		data["AllSessions"] = overview
		data["AllSessionsTotalFee"] = totalFee
		s.render(w, r, "professor_dashboard.html", "professor", su, data)
		return
	}

	cid, err := strconv.ParseInt(courseIDStr, 10, 64)
	if err != nil || cid <= 0 {
		http.Error(w, "无效的课程参数", http.StatusForbidden)
		return
	}
	if !s.canAccessCourse(ctx, su, cid) {
		http.Error(w, "无权访问此课程", http.StatusForbidden)
		return
	}

	var selCourse courseOpt
	if err := s.db.QueryRowContext(ctx, `SELECT id, course_name, description FROM courses WHERE id = ?`, cid).Scan(&selCourse.ID, &selCourse.CourseName, &selCourse.Description); err != nil {
		http.NotFound(w, r)
		return
	}
	rules, _ := billing.LoadCourseRules(ctx, s.db, cid)

	// Enrollments
	var enrollments []profEnrollmentView
	eRows, err := s.db.QueryContext(ctx, `
		SELECT e.id, COALESCE(st.student_no,''), st.name, st.phone, e.enrollment_type, e.status
		FROM course_enrollments e JOIN students st ON st.id = e.student_id
		WHERE e.course_id = ?
		ORDER BY e.status, e.enrollment_type, st.name
	`, cid)
	if err == nil {
		for eRows.Next() {
			var ev profEnrollmentView
			if eRows.Scan(&ev.ID, &ev.StudentNo, &ev.Name, &ev.Phone, &ev.EnrollmentType, &ev.Status) == nil {
				enrollments = append(enrollments, ev)
			}
		}
		_ = eRows.Close()
	}

	// Sessions (all for select + paginated 5 per page for cards)
	var allSess []profSessionView
	sRows, err := s.db.QueryContext(ctx, `
		SELECT s.id, s.session_number, s.date, COALESCE(s.start_time,''), COALESCE(s.end_time,''), COALESCE(s.tier_student_count,0),
		       sf.enrolled_count, sf.attendance_count, sf.applicable_rate_cents, sf.calculated_fee_cents
		FROM sessions s
		LEFT JOIN session_fees sf ON sf.session_id = s.id
		WHERE s.course_id = ?
		ORDER BY s.date DESC, s.session_number DESC
	`, cid)
	if err == nil {
		for sRows.Next() {
			var sv profSessionView
			var enr, att, rate, fee sql.NullInt64
			if sRows.Scan(&sv.ID, &sv.SessionNumber, &sv.Date, &sv.StartTime, &sv.EndTime, &sv.TierStudentCount, &enr, &att, &rate, &fee) == nil {
				if enr.Valid {
					sv.HasFee = true
					sv.EnrolledCount = int(enr.Int64)
					sv.AttendanceCount = int(att.Int64)
					sv.ApplicableRate = rate.Int64
					sv.CalculatedFee = fee.Int64
				}
				allSess = append(allSess, sv)
			}
		}
		_ = sRows.Close()
	}

	page, _ := strconv.Atoi(r.URL.Query().Get("page"))
	if page < 1 {
		page = 1
	}
	const pageSize = 5
	totalPages := (len(allSess) + pageSize - 1) / pageSize
	if totalPages == 0 {
		totalPages = 1
	}
	if page > totalPages {
		page = totalPages
	}
	startIdx := (page - 1) * pageSize
	endIdx := startIdx + pageSize
	if startIdx > len(allSess) {
		startIdx = len(allSess)
	}
	if endIdx > len(allSess) {
		endIdx = len(allSess)
	}
	pageSess := append([]profSessionView(nil), allSess[startIdx:endIdx]...)

	// Load attendance records only for the visible page sessions
	if len(pageSess) > 0 {
		sids := make([]int64, len(pageSess))
		idxByID := make(map[int64]int, len(pageSess))
		for i, sv := range pageSess {
			sids[i] = sv.ID
			idxByID[sv.ID] = i
		}
		ph, args := sqlPlaceholders(sids)
		aRows, err := s.db.QueryContext(ctx, fmt.Sprintf(`
			SELECT a.id, a.session_id, COALESCE(st.student_no,''), st.name, a.timestamp, a.status, a.is_trial, COALESCE(a.calculated_fee_cents,0)
			FROM attendances a JOIN students st ON st.id = a.student_id
			WHERE a.session_id IN (%s)
			ORDER BY st.student_no, st.name
		`, ph), args...)
		if err == nil {
			for aRows.Next() {
				var rec profAttRec
				var sid int64
				var isTrial int
				if aRows.Scan(&rec.ID, &sid, &rec.StudentNo, &rec.StuName, &rec.Timestamp, &rec.Status, &isTrial, &rec.FeeCents) == nil {
					rec.IsTrial = isTrial != 0
					if i, ok := idxByID[sid]; ok {
						pageSess[i].Records = append(pageSess[i].Records, rec)
					}
				}
			}
			_ = aRows.Close()
		}
	}

	// Student filter details
	studentIDStr := strings.TrimSpace(r.URL.Query().Get("student_id"))
	studentQuery := strings.TrimSpace(r.URL.Query().Get("student_query"))
	startDate := strings.TrimSpace(r.URL.Query().Get("start_date"))
	endDate := strings.TrimSpace(r.URL.Query().Get("end_date"))
	selStuID, _ := strconv.ParseInt(studentIDStr, 10, 64)
	if selStuID == 0 && studentQuery != "" {
		if idTry, e := strconv.ParseInt(studentQuery, 10, 64); e == nil {
			_ = s.db.QueryRowContext(ctx, `SELECT st.id FROM students st JOIN course_enrollments e ON e.student_id=st.id WHERE e.course_id=? AND st.id=? LIMIT 1`, cid, idTry).Scan(&selStuID)
		}
		if selStuID == 0 {
			_ = s.db.QueryRowContext(ctx, `SELECT st.id FROM students st JOIN course_enrollments e ON e.student_id=st.id WHERE e.course_id=? AND LOWER(st.name)=LOWER(?) LIMIT 1`, cid, studentQuery).Scan(&selStuID)
		}
		if selStuID == 0 {
			_ = s.db.QueryRowContext(ctx, `SELECT st.id FROM students st JOIN course_enrollments e ON e.student_id=st.id WHERE e.course_id=? AND st.name LIKE ? LIMIT 1`, cid, "%"+studentQuery+"%").Scan(&selStuID)
		}
	}
	if selStuID > 0 {
		var stu model.Student
		var no sql.NullString
		if s.db.QueryRowContext(ctx, `SELECT id, student_no, name FROM students WHERE id = ?`, selStuID).Scan(&stu.ID, &no, &stu.Name) == nil {
			stu.StudentNo = no.String
			q := `
				SELECT s.date, s.session_number, COALESCE(sf.calculated_fee_cents,0), COALESCE(sf.applicable_rate_cents,0),
				       a.status, a.is_trial, a.calculated_fee_cents
				FROM sessions s
				LEFT JOIN session_fees sf ON sf.session_id = s.id
				LEFT JOIN attendances a ON a.session_id = s.id AND a.student_id = ?
				WHERE s.course_id = ?
			`
			args := []any{selStuID, cid}
			if startDate != "" && endDate != "" {
				q += " AND s.date >= ? AND s.date <= ?"
				args = append(args, startDate, endDate)
			}
			q += " ORDER BY s.date DESC, s.session_number DESC"
			rows, err := s.db.QueryContext(ctx, q, args...)
			var details []profStudentDetailRow
			var totalShare int64
			if err == nil {
				for rows.Next() {
					var dr profStudentDetailRow
					var sFee, sRate int64
					var statusN sql.NullString
					var trialN, recFeeN sql.NullInt64
					if rows.Scan(&dr.Date, &dr.SessionNumber, &sFee, &sRate, &statusN, &trialN, &recFeeN) == nil {
						dr.SessionFeeCents = sFee
						if !statusN.Valid {
							dr.StatusLabel = "未签到"
						} else {
							dr.StatusLabel = model.AttendanceStatusLabel(statusN.String)
							dr.IsTrial = trialN.Int64 != 0
							if recFeeN.Valid {
								dr.ShareCents = recFeeN.Int64
							} else if model.IsBillable(statusN.String) && !dr.IsTrial {
								dr.ShareCents = sRate
							}
						}
						totalShare += dr.ShareCents
						details = append(details, dr)
					}
				}
				_ = rows.Close()
			}
			data["SelectedStudent"] = stu
			data["SelectedStudentID"] = selStuID
			data["StudentDetails"] = details
			data["StudentTotalShare"] = totalShare
		}
	}

	sessForSelect := allSess
	if len(sessForSelect) > 200 {
		sessForSelect = sessForSelect[:200]
	}

	data["SelectedCourse"] = selCourse
	data["CourseRateRules"] = rules
	data["Enrollments"] = enrollments
	data["SessionsPage"] = pageSess
	data["SessionsForSelect"] = sessForSelect
	data["Page"] = page
	data["TotalPages"] = totalPages
	data["HasPrev"] = page > 1
	data["HasNext"] = page < totalPages
	data["StudentQuery"] = studentQuery
	data["StartDate"] = startDate
	data["EndDate"] = endDate

	s.render(w, r, "professor_dashboard.html", "professor", su, data)
}

func (s *Server) handleProfessorPost(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	action := r.FormValue("action")
	switch action {
	case "bulk_record_attendance":
		s.profBulkRecord(w, r, su)
	case "makeup_record_attendance":
		s.profMakeupRecord(w, r, su)
	case "update_attendance_status":
		s.profUpdateAttStatus(w, r, su)
	case "update_session_tier":
		s.profUpdateSessionTier(w, r, su)
	case "update_session_info":
		s.profUpdateSessionInfo(w, r, su)
	case "delete_session":
		s.profDeleteSession(w, r, su)
	case "add_student":
		s.profAddStudent(w, r, su)
	case "toggle_enrollment_status":
		s.profToggleEnrollment(w, r, su)
	case "convert_trial_to_regular":
		s.profConvertTrial(w, r, su)
	case "delete_attendance":
		s.profDeleteAttendance(w, r, su)
	default:
		s.redirectFlash(w, r, "/professor/", "danger", "未知的操作")
	}
}

func (s *Server) recordStudentsToSession(ctx context.Context, tx *sql.Tx, r *http.Request, courseID, sessionID int64, names []string, previewUsed bool, status, attDate, attTS, source string, defaultTrial bool) (int, []string, error) {
	successCnt := 0
	var created []string
	for i, name := range names {
		if previewUsed && r.FormValue(fmt.Sprintf("include_%d", i)) != "1" {
			continue
		}
		resolvedID := ""
		isTrial := defaultTrial
		if previewUsed {
			resolvedID = r.FormValue(fmt.Sprintf("resolved_id_%d", i))
			isTrial = r.FormValue(fmt.Sprintf("is_trial_%d", i)) == "1"
		}
		stuID, stuNo, isNew, effTrial, err := service.ResolveOrCreateStudentAndEnroll(ctx, tx, courseID, name, resolvedID, isTrial)
		if err != nil {
			return 0, nil, err
		}
		if isNew {
			created = append(created, fmt.Sprintf("%s(%s)", name, stuNo))
		}
		trialInt := 0
		if effTrial {
			trialInt = 1
		}
		if _, err := tx.ExecContext(ctx, `
			INSERT INTO attendances (student_id, session_id, date, timestamp, status, is_trial, source)
			VALUES (?, ?, ?, ?, ?, ?, ?)
			ON CONFLICT(student_id, session_id) DO UPDATE SET
				date=excluded.date, timestamp=excluded.timestamp, status=excluded.status,
				is_trial=excluded.is_trial, source=excluded.source
		`, stuID, sessionID, attDate, attTS, status, trialInt, source); err != nil {
			return 0, nil, err
		}
		successCnt++
	}
	return successCnt, created, nil
}

func (s *Server) profBulkRecord(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	cid, _ := strconv.ParseInt(r.FormValue("course_id"), 10, 64)
	if !s.canAccessCourse(ctx, su, cid) {
		http.Error(w, "无权限访问此课程", http.StatusForbidden)
		return
	}
	back := fmt.Sprintf("/professor/?course_id=%d", cid)

	names := service.ParseStudentNames(r.FormValue("student_names"))
	if len(names) == 0 {
		s.redirectFlash(w, r, back, "warning", "请输入至少一个学生姓名")
		return
	}
	status := r.FormValue("status")
	if !model.ValidAttendanceStatus(status) {
		status = "present"
	}
	attDate, attTS, hhmm := parseDateTimeLocal(r.FormValue("attendance_time"))
	startTime := strings.TrimSpace(r.FormValue("session_start_time"))
	if startTime == "" {
		startTime = hhmm
	}
	endTime := strings.TrimSpace(r.FormValue("session_end_time"))
	if endTime == "" {
		endTime = addTwoHours(startTime)
	}
	tierRaw := strings.TrimSpace(r.FormValue("tier_student_count"))
	tierCount := 0
	if tierRaw != "" {
		v, err := strconv.Atoi(tierRaw)
		if err != nil || v <= 0 {
			s.redirectFlash(w, r, back, "danger", "原班定档人数必须大于 0")
			return
		}
		tierCount = v
	}
	previewUsed := r.FormValue("preview_confirmed") == "1"

	var sessNum, successCnt, tierDisp int
	var unitCents, feeTotal int64
	var created []string
	err := db.InTx(ctx, s.db, func(tx *sql.Tx) error {
		sessID, num, err := service.CreateSession(ctx, tx, cid, attDate, startTime, endTime, tierCount)
		if err != nil {
			return err
		}
		sessNum = num
		cnt, newStu, err := s.recordStudentsToSession(ctx, tx, r, cid, sessID, names, previewUsed, status, attDate, attTS, "manual", false)
		if err != nil {
			return err
		}
		if cnt == 0 {
			return fmt.Errorf("未勾选任何有效学生，已取消创建课次")
		}
		successCnt = cnt
		created = newStu
		feeTotal, err = billing.CalculateSessionFee(ctx, tx, sessID, false)
		if err != nil {
			return err
		}
		_ = tx.QueryRowContext(ctx, `SELECT enrolled_count, applicable_rate_cents FROM session_fees WHERE session_id = ?`, sessID).Scan(&tierDisp, &unitCents)
		return nil
	})
	if err != nil {
		s.redirectFlash(w, r, back, "danger", "批量记录签到失败: "+err.Error())
		return
	}
	parts := []string{fmt.Sprintf("成功创建第 %d 次课（定档 %d 人，单价 ¥%s/人，记录 %d 人，本节总费用 ¥%s）", sessNum, tierDisp, model.FormatYuan(unitCents), successCnt, model.FormatYuan(feeTotal))}
	if len(created) > 0 {
		parts = append(parts, "新建学生档案: "+strings.Join(created, ", "))
	}
	s.redirectFlash(w, r, back, "success", strings.Join(parts, "；"))
}

func (s *Server) profMakeupRecord(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	sessID, _ := strconv.ParseInt(r.FormValue("session_id"), 10, 64)
	var cid int64
	var sessDate string
	if err := s.db.QueryRowContext(ctx, `SELECT course_id, date FROM sessions WHERE id = ?`, sessID).Scan(&cid, &sessDate); err != nil {
		s.redirectFlash(w, r, "/professor/", "danger", "未找到该课次")
		return
	}
	if !s.canAccessCourse(ctx, su, cid) {
		http.Error(w, "无权限访问此课程", http.StatusForbidden)
		return
	}
	back := fmt.Sprintf("/professor/?course_id=%d", cid)

	names := service.ParseStudentNames(r.FormValue("makeup_student_names"))
	if len(names) == 0 {
		s.redirectFlash(w, r, back, "warning", "请输入至少一个学生姓名")
		return
	}
	status := r.FormValue("makeup_status")
	if !model.ValidAttendanceStatus(status) {
		status = "present"
	}
	_, attTS, _ := parseDateTimeLocal(r.FormValue("makeup_attendance_time"))
	previewUsed := r.FormValue("makeup_preview_confirmed") == "1"
	defaultTrial := r.FormValue("makeup_is_trial") == "1"

	var successCnt int
	var feeTotal int64
	var created []string
	err := db.InTx(ctx, s.db, func(tx *sql.Tx) error {
		cnt, newStu, err := s.recordStudentsToSession(ctx, tx, r, cid, sessID, names, previewUsed, status, sessDate, attTS, "makeup", defaultTrial)
		if err != nil {
			return err
		}
		if cnt == 0 {
			return fmt.Errorf("未勾选任何有效学生，未执行补录")
		}
		successCnt = cnt
		created = newStu
		feeTotal, err = billing.CalculateSessionFee(ctx, tx, sessID, false)
		return err
	})
	if err != nil {
		s.redirectFlash(w, r, back, "danger", "补录签到失败: "+err.Error())
		return
	}
	parts := []string{fmt.Sprintf("成功补录 %d 个学生（本节总费用更新为 ¥%s）", successCnt, model.FormatYuan(feeTotal))}
	if len(created) > 0 {
		parts = append(parts, "新建学生: "+strings.Join(created, ", "))
	}
	s.redirectFlash(w, r, back, "success", strings.Join(parts, "；"))
}

func (s *Server) profAddStudent(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	cid, _ := strconv.ParseInt(r.FormValue("course_id"), 10, 64)
	if !s.canAccessCourse(ctx, su, cid) {
		http.Error(w, "无权限访问此课程", http.StatusForbidden)
		return
	}
	back := fmt.Sprintf("/professor/?course_id=%d", cid)
	name := strings.TrimSpace(r.FormValue("student_name"))
	phone := strings.TrimSpace(r.FormValue("phone"))
	eType := r.FormValue("enrollment_type")
	if eType != "trial" {
		eType = "regular"
	}
	if len([]rune(name)) < 2 {
		s.redirectFlash(w, r, back, "danger", "添加学生失败: 学生姓名至少2个字符")
		return
	}

	var stuID int64
	var stuNo string
	if phone != "" {
		_ = s.db.QueryRowContext(ctx, `SELECT id, COALESCE(student_no,'') FROM students WHERE name = ? AND phone = ? LIMIT 1`, name, phone).Scan(&stuID, &stuNo)
	} else {
		rows, _ := s.db.QueryContext(ctx, `SELECT id, COALESCE(student_no,'') FROM students WHERE name = ? LIMIT 2`, name)
		var matches []struct {
			id int64
			no string
		}
		if rows != nil {
			for rows.Next() {
				var m struct {
					id int64
					no string
				}
				if rows.Scan(&m.id, &m.no) == nil {
					matches = append(matches, m)
				}
			}
			_ = rows.Close()
		}
		if len(matches) == 1 {
			stuID, stuNo = matches[0].id, matches[0].no
		}
	}
	if stuID == 0 {
		var err error
		stuID, stuNo, err = service.CreateStudent(ctx, s.db, name, phone)
		if err != nil {
			s.redirectFlash(w, r, back, "danger", "添加学生失败: "+err.Error())
			return
		}
	}

	var existingID int64
	err := s.db.QueryRowContext(ctx, `SELECT id FROM course_enrollments WHERE student_id = ? AND course_id = ?`, stuID, cid).Scan(&existingID)
	if err == sql.ErrNoRows {
		_, err = s.db.ExecContext(ctx, `
			INSERT INTO course_enrollments (student_id, course_id, enrollment_type, status, joined_date)
			VALUES (?, ?, ?, 'active', ?)
		`, stuID, cid, eType, todayStr())
		if err != nil {
			s.redirectFlash(w, r, back, "danger", "添加学生失败: "+err.Error())
			return
		}
		s.redirectFlash(w, r, back, "success", fmt.Sprintf("已添加学生 %s(%s) 到课程，将从下一节课起生效", name, stuNo))
		return
	}
	_, _ = s.db.ExecContext(ctx, `UPDATE course_enrollments SET status='active', left_date=NULL, enrollment_type=? WHERE id=?`, eType, existingID)
	s.redirectFlash(w, r, back, "info", fmt.Sprintf("已更新学生 %s(%s) 在本课的报名状态，将从下一节课起生效", name, stuNo))
}

func (s *Server) profToggleEnrollment(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	eid, _ := strconv.ParseInt(r.FormValue("enrollment_id"), 10, 64)
	var cid int64
	var status, stuName string
	if err := s.db.QueryRowContext(ctx, `
		SELECT e.course_id, e.status, st.name FROM course_enrollments e JOIN students st ON st.id=e.student_id WHERE e.id = ?
	`, eid).Scan(&cid, &status, &stuName); err != nil {
		s.redirectFlash(w, r, "/professor/", "danger", "未找到报名记录")
		return
	}
	if !s.canAccessCourse(ctx, su, cid) {
		http.Error(w, "无权限操作此课程", http.StatusForbidden)
		return
	}
	back := fmt.Sprintf("/professor/?course_id=%d", cid)
	if status == "active" {
		_, _ = s.db.ExecContext(ctx, `UPDATE course_enrollments SET status='withdrawn', left_date=? WHERE id=?`, todayStr(), eid)
		s.redirectFlash(w, r, back, "success", fmt.Sprintf("学生 %s 已设为退班，将从下一节课起调档", stuName))
	} else {
		_, _ = s.db.ExecContext(ctx, `UPDATE course_enrollments SET status='active', left_date=NULL WHERE id=?`, eid)
		s.redirectFlash(w, r, back, "success", fmt.Sprintf("学生 %s 已恢复在读，将从下一节课起计入报名人数", stuName))
	}
}

func (s *Server) profConvertTrial(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	eid, _ := strconv.ParseInt(r.FormValue("enrollment_id"), 10, 64)
	var cid int64
	var stuName string
	if err := s.db.QueryRowContext(ctx, `
		SELECT e.course_id, st.name FROM course_enrollments e JOIN students st ON st.id=e.student_id WHERE e.id = ?
	`, eid).Scan(&cid, &stuName); err != nil {
		s.redirectFlash(w, r, "/professor/", "danger", "未找到报名记录")
		return
	}
	if !s.canAccessCourse(ctx, su, cid) {
		http.Error(w, "无权限操作此课程", http.StatusForbidden)
		return
	}
	_, _ = s.db.ExecContext(ctx, `UPDATE course_enrollments SET enrollment_type='regular', status='active' WHERE id=?`, eid)
	s.redirectFlash(w, r, fmt.Sprintf("/professor/?course_id=%d", cid), "success", fmt.Sprintf("已将 %s 转为正式报名，从下一节课起按正式生计费", stuName))
}

func (s *Server) profUpdateAttStatus(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	recID, _ := strconv.ParseInt(r.FormValue("record_id"), 10, 64)
	newStatus := r.FormValue("status")
	if !model.ValidAttendanceStatus(newStatus) {
		s.redirectFlash(w, r, "/professor/", "danger", "无效的考勤状态")
		return
	}
	var sessID, cid int64
	var stuName string
	if err := s.db.QueryRowContext(ctx, `
		SELECT a.session_id, s.course_id, st.name
		FROM attendances a JOIN sessions s ON s.id=a.session_id JOIN students st ON st.id=a.student_id
		WHERE a.id = ?
	`, recID).Scan(&sessID, &cid, &stuName); err != nil {
		s.redirectFlash(w, r, "/professor/", "danger", "未找到考勤记录")
		return
	}
	if !s.canAccessCourse(ctx, su, cid) {
		http.Error(w, "无权限修改此记录", http.StatusForbidden)
		return
	}
	_, _ = s.db.ExecContext(ctx, `UPDATE attendances SET status = ? WHERE id = ?`, newStatus, recID)
	_, _ = billing.CalculateSessionFee(ctx, s.db, sessID, false)
	s.redirectFlash(w, r, fmt.Sprintf("/professor/?course_id=%d", cid), "success", fmt.Sprintf("已将 %s 状态更新为「%s」并重算本节费用", stuName, model.AttendanceStatusLabel(newStatus)))
}

func (s *Server) profUpdateSessionTier(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	sessID, _ := strconv.ParseInt(r.FormValue("session_id"), 10, 64)
	var cid int64
	var num int
	if err := s.db.QueryRowContext(ctx, `SELECT course_id, session_number FROM sessions WHERE id = ?`, sessID).Scan(&cid, &num); err != nil {
		s.redirectFlash(w, r, "/professor/", "danger", "未找到该课次")
		return
	}
	if !s.canAccessCourse(ctx, su, cid) {
		http.Error(w, "无权限操作此课次", http.StatusForbidden)
		return
	}
	back := fmt.Sprintf("/professor/?course_id=%d", cid)
	tierRaw := strings.TrimSpace(r.FormValue("tier_student_count"))
	var tierVal any
	if tierRaw != "" {
		v, err := strconv.Atoi(tierRaw)
		if err != nil || v <= 0 {
			s.redirectFlash(w, r, back, "danger", "定档人数必须大于 0")
			return
		}
		tierVal = v
	}
	_, _ = s.db.ExecContext(ctx, `UPDATE sessions SET tier_student_count = ? WHERE id = ?`, tierVal, sessID)
	fee, err := billing.CalculateSessionFee(ctx, s.db, sessID, true)
	if err != nil {
		s.redirectFlash(w, r, back, "danger", "重算失败: "+err.Error())
		return
	}
	s.redirectFlash(w, r, back, "success", fmt.Sprintf("第 %d 次课已重算（总额 ¥%s）", num, model.FormatYuan(fee)))
}

func (s *Server) profUpdateSessionInfo(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	sessID, _ := strconv.ParseInt(r.FormValue("session_id"), 10, 64)
	var cid int64
	var num int
	var oldDate string
	if err := s.db.QueryRowContext(ctx, `SELECT course_id, session_number, date FROM sessions WHERE id = ?`, sessID).Scan(&cid, &num, &oldDate); err != nil {
		s.redirectFlash(w, r, "/professor/", "danger", "未找到该课次")
		return
	}
	if !s.canAccessCourse(ctx, su, cid) {
		http.Error(w, "无权限修改此课次", http.StatusForbidden)
		return
	}
	back := fmt.Sprintf("/professor/?course_id=%d", cid)
	newDate := strings.TrimSpace(r.FormValue("session_date"))
	newStart := strings.TrimSpace(r.FormValue("start_time"))
	newEnd := strings.TrimSpace(r.FormValue("end_time"))
	if newDate == "" {
		s.redirectFlash(w, r, back, "danger", "请选择上课日期")
		return
	}
	if _, err := time.Parse("2006-01-02", newDate); err != nil {
		s.redirectFlash(w, r, back, "danger", "日期格式无效")
		return
	}
	if newStart != "" && newEnd != "" && newEnd <= newStart {
		s.redirectFlash(w, r, back, "danger", "结束时间必须晚于开始时间")
		return
	}
	var stVal, etVal any
	if newStart != "" {
		stVal = newStart
	}
	if newEnd != "" {
		etVal = newEnd
	}
	dateChanged := oldDate != newDate
	err := db.InTx(ctx, s.db, func(tx *sql.Tx) error {
		if _, err := tx.ExecContext(ctx, `UPDATE sessions SET date=?, start_time=?, end_time=? WHERE id=?`, newDate, stVal, etVal, sessID); err != nil {
			return err
		}
		if dateChanged {
			if _, err := tx.ExecContext(ctx, `UPDATE attendances SET date=? WHERE session_id=?`, newDate, sessID); err != nil {
				return err
			}
		}
		_, err := billing.CalculateSessionFee(ctx, tx, sessID, dateChanged)
		return err
	})
	if err != nil {
		s.redirectFlash(w, r, back, "danger", "修改课次日期/时间失败: "+err.Error())
		return
	}
	s.redirectFlash(w, r, back, "success", fmt.Sprintf("已更新第 %d 次课的日期与时段", num))
}

func (s *Server) profDeleteSession(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	sessID, _ := strconv.ParseInt(r.FormValue("session_id"), 10, 64)
	var cid int64
	var num int
	if err := s.db.QueryRowContext(ctx, `SELECT course_id, session_number FROM sessions WHERE id = ?`, sessID).Scan(&cid, &num); err != nil {
		s.redirectFlash(w, r, "/professor/", "danger", "未找到该课次")
		return
	}
	if !s.canAccessCourse(ctx, su, cid) {
		http.Error(w, "无权限删除此课次", http.StatusForbidden)
		return
	}
	_, _ = s.db.ExecContext(ctx, `DELETE FROM sessions WHERE id = ?`, sessID)
	s.redirectFlash(w, r, fmt.Sprintf("/professor/?course_id=%d", cid), "success", fmt.Sprintf("已删除第 %d 次课及其签到记录", num))
}

func (s *Server) profDeleteAttendance(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	recID, _ := strconv.ParseInt(r.FormValue("record_id"), 10, 64)
	var sessID, cid int64
	var stuName string
	if err := s.db.QueryRowContext(ctx, `
		SELECT a.session_id, s.course_id, st.name
		FROM attendances a JOIN sessions s ON s.id=a.session_id JOIN students st ON st.id=a.student_id
		WHERE a.id = ?
	`, recID).Scan(&sessID, &cid, &stuName); err != nil {
		s.redirectFlash(w, r, "/professor/", "danger", "未找到记录")
		return
	}
	if !s.canAccessCourse(ctx, su, cid) {
		http.Error(w, "无权限删除此记录", http.StatusForbidden)
		return
	}
	_, _ = s.db.ExecContext(ctx, `DELETE FROM attendances WHERE id = ?`, recID)
	_, _ = billing.CalculateSessionFee(ctx, s.db, sessID, false)
	s.redirectFlash(w, r, fmt.Sprintf("/professor/?course_id=%d", cid), "success", fmt.Sprintf("已删除 %s 的签到记录并重算本节费用", stuName))
}

func (s *Server) handleAttendancePreview(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	cid, err := strconv.ParseInt(r.FormValue("course_id"), 10, 64)
	if err != nil || cid <= 0 {
		s.writeJSON(w, http.StatusBadRequest, map[string]any{"error": "请先选择课程"})
		return
	}
	if !s.canAccessCourse(ctx, su, cid) {
		s.writeJSON(w, http.StatusForbidden, map[string]any{"error": "无权限访问此课程"})
		return
	}
	sessDate, _, _ := parseDateTimeLocal(r.FormValue("attendance_time"))
	names := service.ParseStudentNames(r.FormValue("student_names"))

	type stuMatch struct {
		id    int64
		no    string
		phone string
		name  string
	}
	byName := make(map[string][]stuMatch)
	var allIDs []int64
	if len(names) > 0 {
		ph := strings.TrimRight(strings.Repeat("?,", len(names)), ",")
		args := make([]any, len(names))
		for i, n := range names {
			args[i] = n
		}
		rows, err := s.db.QueryContext(ctx, fmt.Sprintf(`
			SELECT id, COALESCE(student_no,''), phone, name FROM students WHERE name IN (%s) ORDER BY id
		`, ph), args...)
		if err == nil {
			for rows.Next() {
				var m stuMatch
				if rows.Scan(&m.id, &m.no, &m.phone, &m.name) == nil {
					byName[m.name] = append(byName[m.name], m)
					allIDs = append(allIDs, m.id)
				}
			}
			_ = rows.Close()
		}
	}

	type enrInfo struct {
		courseID   int64
		courseName string
		eType      string
	}
	enrsByStu := make(map[int64][]enrInfo)
	if len(allIDs) > 0 {
		ph, args := sqlPlaceholders(allIDs)
		rows, err := s.db.QueryContext(ctx, fmt.Sprintf(`
			SELECT e.student_id, e.course_id, c.course_name, e.enrollment_type
			FROM course_enrollments e JOIN courses c ON c.id = e.course_id
			WHERE e.student_id IN (%s)
		`, ph), args...)
		if err == nil {
			for rows.Next() {
				var sid int64
				var ei enrInfo
				if rows.Scan(&sid, &ei.courseID, &ei.courseName, &ei.eType) == nil {
					enrsByStu[sid] = append(enrsByStu[sid], ei)
				}
			}
			_ = rows.Close()
		}
	}

	type candJSON struct {
		ID             int64    `json:"id"`
		StudentNo      string   `json:"student_no"`
		Phone          string   `json:"phone"`
		InCourse       bool     `json:"in_course"`
		EnrollmentType string   `json:"enrollment_type"`
		Courses        []string `json:"courses"`
	}
	type itemJSON struct {
		Index           int        `json:"index"`
		Name            string     `json:"name"`
		MatchState      string     `json:"match_state"`
		Candidates      []candJSON `json:"candidates"`
		DefaultResolved string     `json:"default_resolved"`
		DefaultTrial    bool       `json:"default_trial"`
	}

	items := make([]itemJSON, 0, len(names))
	nonTrialCnt := 0
	for i, name := range names {
		matches := byName[name]
		cands := make([]candJSON, 0, len(matches))
		var enrolledMatch *candJSON
		for _, m := range matches {
			enrs := enrsByStu[m.id]
			var inCourse bool
			eType := "regular"
			var cNames []string
			for j, e := range enrs {
				if j < 5 {
					cNames = append(cNames, e.courseName)
				}
				if e.courseID == cid {
					inCourse = true
					eType = e.eType
				}
			}
			c := candJSON{
				ID: m.id, StudentNo: m.no, Phone: m.phone,
				InCourse: inCourse, EnrollmentType: eType, Courses: cNames,
			}
			cands = append(cands, c)
			if inCourse && enrolledMatch == nil {
				cp := c
				enrolledMatch = &cp
			}
		}

		it := itemJSON{Index: i, Name: name, Candidates: cands}
		switch len(matches) {
		case 0:
			it.MatchState = "new"
			it.DefaultResolved = "new"
		case 1:
			if enrolledMatch != nil {
				it.MatchState = "in_course"
				it.DefaultTrial = enrolledMatch.EnrollmentType == "trial"
			} else {
				it.MatchState = "other_course"
			}
			it.DefaultResolved = strconv.FormatInt(matches[0].id, 10)
		default:
			it.MatchState = "ambiguous"
			if enrolledMatch != nil {
				it.DefaultResolved = strconv.FormatInt(enrolledMatch.ID, 10)
				it.DefaultTrial = enrolledMatch.EnrollmentType == "trial"
			} else {
				it.DefaultResolved = strconv.FormatInt(matches[0].id, 10)
			}
		}
		if !it.DefaultTrial {
			nonTrialCnt++
		}
		items = append(items, it)
	}

	manualTier, _ := strconv.Atoi(strings.TrimSpace(r.FormValue("tier_student_count")))
	projTier := nonTrialCnt
	if manualTier > projTier {
		projTier = manualTier
	}
	rules, _ := billing.LoadCourseRules(ctx, s.db, cid)
	unitCents := billing.SelectPricePerStudent(rules, projTier, sessDate)

	s.writeJSON(w, http.StatusOK, map[string]any{
		"items":              items,
		"count":              len(items),
		"enrolled_count":     projTier,
		"current_unit_price": model.CentsToFloat(unitCents),
	})
}

func (s *Server) handleStudentSearch(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	q := strings.TrimSpace(r.URL.Query().Get("q"))
	if q == "" {
		s.writeJSON(w, http.StatusOK, map[string]any{"results": []any{}})
		return
	}
	allowedIDs, err := s.allowedCourseIDs(ctx, su)
	if err != nil || len(allowedIDs) == 0 {
		s.writeJSON(w, http.StatusOK, map[string]any{"results": []any{}})
		return
	}
	if cidStr := strings.TrimSpace(r.URL.Query().Get("course_id")); cidStr != "" {
		cid, err := strconv.ParseInt(cidStr, 10, 64)
		if err != nil || !s.canAccessCourse(ctx, su, cid) {
			s.writeJSON(w, http.StatusForbidden, map[string]any{"error": "无权访问该课程"})
			return
		}
		allowedIDs = []int64{cid}
	}

	ph, args := sqlPlaceholders(allowedIDs)
	like := "%" + q + "%"
	args = append(args, like, like)
	rows, err := s.db.QueryContext(ctx, fmt.Sprintf(`
		SELECT DISTINCT st.id, st.name, COALESCE(st.student_no,'')
		FROM students st JOIN course_enrollments e ON e.student_id = st.id
		WHERE e.course_id IN (%s) AND (st.name LIKE ? OR st.student_no LIKE ?)
		ORDER BY st.name LIMIT 15
	`, ph), args...)
	type resItem struct {
		ID        int64  `json:"id"`
		Name      string `json:"name"`
		StudentNo string `json:"student_no"`
	}
	results := make([]resItem, 0)
	if err == nil {
		for rows.Next() {
			var it resItem
			if rows.Scan(&it.ID, &it.Name, &it.StudentNo) == nil {
				results = append(results, it)
			}
		}
		_ = rows.Close()
	}
	s.writeJSON(w, http.StatusOK, map[string]any{"results": results})
}
