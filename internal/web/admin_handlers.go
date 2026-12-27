package web

import (
	"database/sql"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"runtime"
	"strconv"
	"strings"
	"time"

	"snappy-attendance/internal/auth"
	"snappy-attendance/internal/billing"
	"snappy-attendance/internal/db"
	"snappy-attendance/internal/model"
	"snappy-attendance/internal/service"
)

func (s *Server) handleAdminDashboard(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	profIDStr := strings.TrimSpace(r.URL.Query().Get("professor_id"))
	startDate := strings.TrimSpace(r.URL.Query().Get("start_date"))
	endDate := strings.TrimSpace(r.URL.Query().Get("end_date"))
	selectedProfID, _ := strconv.ParseInt(profIDStr, 10, 64)

	type profItem struct {
		ID   int64
		Name string
	}
	var professors []profItem
	pRows, err := s.db.QueryContext(ctx, `SELECT id, name FROM professors ORDER BY id`)
	if err == nil {
		for pRows.Next() {
			var p profItem
			if pRows.Scan(&p.ID, &p.Name) == nil {
				professors = append(professors, p)
			}
		}
		_ = pRows.Close()
	}

	// Load courses (optionally filtered by professor)
	var courses []courseOpt
	var cRows *sql.Rows
	if selectedProfID > 0 {
		cRows, err = s.db.QueryContext(ctx, `
			SELECT c.id, c.course_name, c.description FROM courses c
			JOIN professor_courses pc ON pc.course_id = c.id
			WHERE pc.professor_id = ? ORDER BY c.course_name
		`, selectedProfID)
	} else {
		cRows, err = s.db.QueryContext(ctx, `SELECT id, course_name, description FROM courses ORDER BY course_name`)
	}
	if err == nil {
		for cRows.Next() {
			var c courseOpt
			if cRows.Scan(&c.ID, &c.CourseName, &c.Description) == nil {
				courses = append(courses, c)
			}
		}
		_ = cRows.Close()
	}

	courseIDs := make([]int64, len(courses))
	for i, c := range courses {
		courseIDs[i] = c.ID
	}

	// Professor names map per course
	courseProfNames := make(map[int64][]string)
	cpRows, err := s.db.QueryContext(ctx, `
		SELECT pc.course_id, p.name FROM professor_courses pc
		JOIN professors p ON p.id = pc.professor_id ORDER BY p.id
	`)
	if err == nil {
		for cpRows.Next() {
			var cid int64
			var pname string
			if cpRows.Scan(&cid, &pname) == nil {
				courseProfNames[cid] = append(courseProfNames[cid], pname)
			}
		}
		_ = cpRows.Close()
	}

	type dashSess struct {
		ID           int64
		CourseID     int64
		CourseName   string
		SessionNum   int
		Date         string
		HasFee       bool
		EnrolledCnt  int
		UnitCents    int64
		TotalCents   int64
		ProfDisplay  string
		NonTrialCnt  int
		AttendedCnt  int
	}
	var sessions []dashSess
	totalAttRecords := 0
	if len(courseIDs) > 0 {
		ph, args := sqlPlaceholders(courseIDs)
		where := fmt.Sprintf("s.course_id IN (%s)", ph)
		where, args = appendDateRangeFilter(where, args, "s.date", startDate, endDate)
		rows, err := s.db.QueryContext(ctx, fmt.Sprintf(`
			SELECT s.id, s.course_id, c.course_name, s.session_number, s.date,
			       sf.enrolled_count, sf.applicable_rate_cents, sf.calculated_fee_cents,
			       (SELECT COUNT(*) FROM attendances a WHERE a.session_id = s.id),
			       (SELECT COUNT(*) FROM attendances a WHERE a.session_id = s.id AND a.is_trial = 0),
			       (SELECT COUNT(*) FROM attendances a WHERE a.session_id = s.id AND a.is_trial = 0 AND a.status IN ('present','late'))
			FROM sessions s
			JOIN courses c ON c.id = s.course_id
			LEFT JOIN session_fees sf ON sf.session_id = s.id
			WHERE %s
			ORDER BY s.date DESC, s.session_number DESC
		`, where), args...)
		if err == nil {
			for rows.Next() {
				var ds dashSess
				var enr, rate, fee sql.NullInt64
				var allCnt int
				if rows.Scan(&ds.ID, &ds.CourseID, &ds.CourseName, &ds.SessionNum, &ds.Date, &enr, &rate, &fee, &allCnt, &ds.NonTrialCnt, &ds.AttendedCnt) == nil {
					if enr.Valid {
						ds.HasFee = true
						ds.EnrolledCnt = int(enr.Int64)
						ds.UnitCents = rate.Int64
						ds.TotalCents = fee.Int64
					}
					totalAttRecords += allCnt
					if names := courseProfNames[ds.CourseID]; len(names) > 0 {
						ds.ProfDisplay = strings.Join(names, ", ")
					} else {
						ds.ProfDisplay = "-"
					}
					sessions = append(sessions, ds)
				}
			}
			_ = rows.Close()
		}
	}

	// Build chart data per course
	courseNames := make([]string, 0, len(courses))
	attRates := make([]float64, 0, len(courses))
	feeData := make([]float64, 0, len(courses))
	byCourse := make(map[int64][]dashSess)
	for _, ds := range sessions {
		byCourse[ds.CourseID] = append(byCourse[ds.CourseID], ds)
	}
	for _, c := range courses {
		var attended, denom int
		var feeSum int64
		for _, ds := range byCourse[c.ID] {
			attended += ds.AttendedCnt
			if ds.HasFee {
				denom += ds.EnrolledCnt
				feeSum += ds.TotalCents
			} else {
				denom += ds.NonTrialCnt
			}
		}
		rate := 0.0
		if denom > 0 {
			rate = float64(attended) / float64(denom) * 100.0
			rate = float64(int(rate*100+0.5)) / 100.0
		}
		courseNames = append(courseNames, c.CourseName)
		attRates = append(attRates, rate)
		feeData = append(feeData, model.CentsToFloat(feeSum))
	}

	displaySessions := sessions
	if len(displaySessions) > 200 {
		displaySessions = displaySessions[:200]
	}

	s.render(w, r, "admin_dashboard.html", "admin_dashboard", su, map[string]any{
		"TotalCourses":           len(courses),
		"TotalProfessors":        len(professors),
		"TotalSessions":          len(sessions),
		"TotalAttendanceRecords": totalAttRecords,
		"Professors":             professors,
		"SelectedProfessor":      selectedProfID,
		"StartDate":              startDate,
		"EndDate":                endDate,
		"FilteredSessions":       displaySessions,
		"ChartData": map[string]any{
			"course_names":     courseNames,
			"attendance_rates": attRates,
			"fee_data":         feeData,
		},
	})
}

func (s *Server) handleUserManagementGet(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	courses, _ := s.allowedCourses(ctx, su)

	type profView struct {
		ID        int64
		Name      string
		Username  string
		CourseIDs []int64
	}
	var profs []profView
	rows, err := s.db.QueryContext(ctx, `
		SELECT p.id, p.name, u.username FROM professors p JOIN users u ON u.id = p.user_id ORDER BY p.id
	`)
	if err == nil {
		for rows.Next() {
			var p profView
			if rows.Scan(&p.ID, &p.Name, &p.Username) == nil {
				profs = append(profs, p)
			}
		}
		_ = rows.Close()
	}
	profCourses := make(map[int64][]int64)
	pcRows, err := s.db.QueryContext(ctx, `SELECT professor_id, course_id FROM professor_courses`)
	if err == nil {
		for pcRows.Next() {
			var pid, cid int64
			if pcRows.Scan(&pid, &cid) == nil {
				profCourses[pid] = append(profCourses[pid], cid)
			}
		}
		_ = pcRows.Close()
	}
	for i := range profs {
		profs[i].CourseIDs = profCourses[profs[i].ID]
	}

	var users []model.User
	uRows, err := s.db.QueryContext(ctx, `SELECT id, username, email, is_active, is_superuser FROM users ORDER BY id`)
	if err == nil {
		for uRows.Next() {
			var u model.User
			var act, sup int
			if uRows.Scan(&u.ID, &u.Username, &u.Email, &act, &sup) == nil {
				u.IsActive = act != 0
				u.IsSuperuser = sup != 0
				users = append(users, u)
			}
		}
		_ = uRows.Close()
	}

	s.render(w, r, "user_management.html", "users", su, map[string]any{
		"Courses":    courses,
		"Professors": profs,
		"Users":      users,
	})
}

func (s *Server) handleUserManagementPost(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	action := r.FormValue("action")

	switch action {
	case "create_course":
		name := strings.TrimSpace(r.FormValue("course_name"))
		desc := strings.TrimSpace(r.FormValue("description"))
		if len([]rune(name)) < 2 {
			s.redirectFlash(w, r, "/users/", "danger", "课程名称至少2个字符")
			return
		}
		var dup int
		if s.db.QueryRowContext(ctx, `SELECT 1 FROM courses WHERE LOWER(course_name) = LOWER(?)`, name).Scan(&dup) == nil {
			s.redirectFlash(w, r, "/users/", "warning", fmt.Sprintf("课程「%s」已存在，请勿重复创建", name))
			return
		}
		_, err := s.db.ExecContext(ctx, `INSERT INTO courses (course_name, description) VALUES (?, ?)`, name, desc)
		if err != nil {
			s.redirectFlash(w, r, "/users/", "danger", "创建课程失败: "+err.Error())
			return
		}
		s.redirectFlash(w, r, "/users/", "success", "已创建课程："+name)

	case "create_account":
		username := strings.TrimSpace(r.FormValue("username"))
		teacherName := strings.TrimSpace(r.FormValue("teacher_name"))
		if teacherName == "" {
			teacherName = username
		}
		password := r.FormValue("password")
		roleType := r.FormValue("role_type")
		if username == "" || password == "" {
			s.redirectFlash(w, r, "/users/", "danger", "用户名和密码不能为空")
			return
		}
		if len([]rune(teacherName)) < 2 {
			s.redirectFlash(w, r, "/users/", "danger", "姓名至少需要2个字符")
			return
		}
		var dup int
		if s.db.QueryRowContext(ctx, `SELECT 1 FROM users WHERE username = ?`, username).Scan(&dup) == nil {
			s.redirectFlash(w, r, "/users/", "danger", "用户名 "+username+" 已存在")
			return
		}
		hashed, err := auth.HashPassword(password)
		if err != nil {
			s.redirectFlash(w, r, "/users/", "danger", "密码加密失败")
			return
		}
		courseIDs := r.Form["course_ids"]
		err = db.InTx(ctx, s.db, func(tx *sql.Tx) error {
			isSup := 0
			if roleType == "admin" {
				isSup = 1
			}
			res, err := tx.ExecContext(ctx, `
				INSERT INTO users (username, password, email, is_active, is_superuser) VALUES (?, ?, '', 1, ?)
			`, username, hashed, isSup)
			if err != nil {
				return err
			}
			uid, _ := res.LastInsertId()
			if roleType != "admin" {
				pRes, err := tx.ExecContext(ctx, `INSERT INTO professors (user_id, name) VALUES (?, ?)`, uid, teacherName)
				if err != nil {
					return err
				}
				pid, _ := pRes.LastInsertId()
				for _, cidStr := range courseIDs {
					if cid, e := strconv.ParseInt(cidStr, 10, 64); e == nil && cid > 0 {
						_, _ = tx.ExecContext(ctx, `INSERT OR IGNORE INTO professor_courses (professor_id, course_id) VALUES (?, ?)`, pid, cid)
					}
				}
			}
			return nil
		})
		if err != nil {
			s.redirectFlash(w, r, "/users/", "danger", "创建账号失败: "+err.Error())
			return
		}
		s.redirectFlash(w, r, "/users/", "success", "已创建账号："+username)

	case "update_professor_courses":
		pid, _ := strconv.ParseInt(r.FormValue("professor_id"), 10, 64)
		var pname string
		if err := s.db.QueryRowContext(ctx, `SELECT name FROM professors WHERE id = ?`, pid).Scan(&pname); err != nil {
			s.redirectFlash(w, r, "/users/", "danger", "未找到该教师")
			return
		}
		courseIDs := r.Form["course_ids"]
		err := db.InTx(ctx, s.db, func(tx *sql.Tx) error {
			if _, err := tx.ExecContext(ctx, `DELETE FROM professor_courses WHERE professor_id = ?`, pid); err != nil {
				return err
			}
			for _, cidStr := range courseIDs {
				if cid, e := strconv.ParseInt(cidStr, 10, 64); e == nil && cid > 0 {
					_, _ = tx.ExecContext(ctx, `INSERT OR IGNORE INTO professor_courses (professor_id, course_id) VALUES (?, ?)`, pid, cid)
				}
			}
			return nil
		})
		if err != nil {
			s.redirectFlash(w, r, "/users/", "danger", "更新权限失败: "+err.Error())
			return
		}
		s.redirectFlash(w, r, "/users/", "success", fmt.Sprintf("已更新教师 %s 的授课权限", pname))

	case "toggle_user_active":
		uid, _ := strconv.ParseInt(r.FormValue("user_id"), 10, 64)
		if uid == su.User.ID {
			s.redirectFlash(w, r, "/users/", "danger", "不能停用当前登录的管理员账号")
			return
		}
		var uname string
		var act int
		if err := s.db.QueryRowContext(ctx, `SELECT username, is_active FROM users WHERE id = ?`, uid).Scan(&uname, &act); err != nil {
			s.redirectFlash(w, r, "/users/", "danger", "未找到账号")
			return
		}
		next := 1
		lbl := "启用"
		if act != 0 {
			next = 0
			lbl = "停用"
		}
		_, _ = s.db.ExecContext(ctx, `UPDATE users SET is_active = ? WHERE id = ?`, next, uid)
		s.redirectFlash(w, r, "/users/", "success", fmt.Sprintf("账号 %s 状态已更新为：%s", uname, lbl))

	case "reset_password":
		uid, _ := strconv.ParseInt(r.FormValue("user_id"), 10, 64)
		newPw := r.FormValue("new_password")
		if len(newPw) < 8 {
			s.redirectFlash(w, r, "/users/", "danger", "重置密码至少需要 8 个字符")
			return
		}
		var uname string
		if err := s.db.QueryRowContext(ctx, `SELECT username FROM users WHERE id = ?`, uid).Scan(&uname); err != nil {
			s.redirectFlash(w, r, "/users/", "danger", "未找到账号")
			return
		}
		hashed, err := auth.HashPassword(newPw)
		if err != nil {
			s.redirectFlash(w, r, "/users/", "danger", "加密失败")
			return
		}
		_, _ = s.db.ExecContext(ctx, `UPDATE users SET password = ? WHERE id = ?`, hashed, uid)
		_, _ = s.db.ExecContext(ctx, `DELETE FROM app_sessions WHERE user_id = ? AND token != ?`, uid, su.SessionTok)
		s.redirectFlash(w, r, "/users/", "success", fmt.Sprintf("已重置账号「%s」的登录密码，其旧登录会话已下线", uname))

	default:
		http.Redirect(w, r, "/users/", http.StatusFound)
	}
}

func (s *Server) handleRateRulesGet(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	courses, _ := s.allowedCourses(ctx, su)
	for i := range courses {
		c := &courses[i]
		_ = s.db.QueryRowContext(ctx, `
			SELECT COUNT(*) FROM course_enrollments e
			JOIN students st ON st.id = e.student_id
			WHERE e.course_id = ? AND e.enrollment_type = 'regular' AND e.status = 'active' AND st.status = 'active'
		`, c.ID).Scan(&c.ActiveRegularCount)
		c.Rules, _ = billing.LoadCourseRules(ctx, s.db, c.ID)
		rows, err := s.db.QueryContext(ctx, `
			SELECT id, course_id, start_time, end_time, slot_name, sort_order
			FROM course_time_slots WHERE course_id = ? ORDER BY sort_order, start_time
		`, c.ID)
		if err == nil {
			for rows.Next() {
				var ts model.CourseTimeSlot
				if rows.Scan(&ts.ID, &ts.CourseID, &ts.StartTime, &ts.EndTime, &ts.SlotName, &ts.SortOrder) == nil {
					c.TimeSlots = append(c.TimeSlots, ts)
				}
			}
			_ = rows.Close()
		}
	}
	s.render(w, r, "rate_rules.html", "rate_rules", su, map[string]any{
		"Courses":              courses,
		"DefaultEffectiveFrom": "2000-01-01",
	})
}

func (s *Server) handleRateRulesPost(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	action := r.FormValue("action")
	if action == "" {
		action = "add_rule"
	}

	switch action {
	case "delete_rule":
		rid, _ := strconv.ParseInt(r.FormValue("rule_id"), 10, 64)
		_, _ = s.db.ExecContext(ctx, `DELETE FROM attendance_rate_rules WHERE id = ?`, rid)
		s.redirectFlash(w, r, "/rate-rules/", "success", "单价规则已删除")

	case "edit_rule":
		rid, _ := strconv.ParseInt(r.FormValue("rule_id"), 10, 64)
		minS, err1 := strconv.Atoi(r.FormValue("min_students"))
		maxS, err2 := strconv.Atoi(r.FormValue("max_students"))
		priceC, err3 := model.ParseYuanToCents(r.FormValue("price_per_student"))
		effFrom := strings.TrimSpace(r.FormValue("effective_from"))
		effTo := strings.TrimSpace(r.FormValue("effective_to"))
		if err1 != nil || err2 != nil || err3 != nil || minS <= 0 || maxS < minS || priceC < 0 {
			s.redirectFlash(w, r, "/rate-rules/", "danger", "编辑规则失败：人数或单价范围无效")
			return
		}
		if effFrom == "" {
			effFrom = "2000-01-01"
		}
		if effTo != "" && effTo < effFrom {
			s.redirectFlash(w, r, "/rate-rules/", "danger", "失效日期不能早于生效日期")
			return
		}
		var effToVal any
		if effTo != "" {
			effToVal = effTo
		}
		_, err := s.db.ExecContext(ctx, `
			UPDATE attendance_rate_rules
			SET min_students = ?, max_students = ?, price_cents = ?, effective_from = ?, effective_to = ?
			WHERE id = ?
		`, minS, maxS, priceC, effFrom, effToVal, rid)
		if err != nil {
			s.redirectFlash(w, r, "/rate-rules/", "danger", "编辑规则失败: "+err.Error())
			return
		}
		s.redirectFlash(w, r, "/rate-rules/", "success", "单价规则已更新（仅对之后新计算或匹配的课次生效）")

	case "delete_time_slot":
		sid, _ := strconv.ParseInt(r.FormValue("slot_id"), 10, 64)
		_, _ = s.db.ExecContext(ctx, `DELETE FROM course_time_slots WHERE id = ?`, sid)
		s.redirectFlash(w, r, "/rate-rules/", "success", "时间段已删除")

	case "add_time_slot":
		cid, _ := strconv.ParseInt(r.FormValue("course_id"), 10, 64)
		st := strings.TrimSpace(r.FormValue("start_time"))
		et := strings.TrimSpace(r.FormValue("end_time"))
		slotName := strings.TrimSpace(r.FormValue("slot_name"))
		if cid <= 0 || st == "" || et == "" || st >= et {
			s.redirectFlash(w, r, "/rate-rules/", "danger", "请填写有效课程及开始/结束时间（开始必须早于结束）")
			return
		}
		rows, err := s.db.QueryContext(ctx, `SELECT start_time, end_time, sort_order FROM course_time_slots WHERE course_id = ?`, cid)
		maxOrd := 0
		if err == nil {
			for rows.Next() {
				var es, ee string
				var ord int
				if rows.Scan(&es, &ee, &ord) == nil {
					if st < ee && et > es {
						_ = rows.Close()
						s.redirectFlash(w, r, "/rate-rules/", "danger", fmt.Sprintf("时间段与现有时间段 %s-%s 重叠", es, ee))
						return
					}
					if ord > maxOrd {
						maxOrd = ord
					}
				}
			}
			_ = rows.Close()
		}
		_, err = s.db.ExecContext(ctx, `
			INSERT INTO course_time_slots (course_id, start_time, end_time, slot_name, sort_order) VALUES (?, ?, ?, ?, ?)
		`, cid, st, et, slotName, maxOrd+1)
		if err != nil {
			s.redirectFlash(w, r, "/rate-rules/", "danger", "添加时间段失败: "+err.Error())
			return
		}
		s.redirectFlash(w, r, "/rate-rules/", "success", fmt.Sprintf("时间段添加成功！%s-%s", st, et))

	default: // add_rule
		cid, _ := strconv.ParseInt(r.FormValue("course_id"), 10, 64)
		minS, err1 := strconv.Atoi(r.FormValue("min_students"))
		maxS, err2 := strconv.Atoi(r.FormValue("max_students"))
		priceC, err3 := model.ParseYuanToCents(r.FormValue("price_per_student"))
		effFrom := strings.TrimSpace(r.FormValue("effective_from"))
		effTo := strings.TrimSpace(r.FormValue("effective_to"))
		if effFrom == "" {
			effFrom = "2000-01-01"
		}
		if cid <= 0 || err1 != nil || err2 != nil || err3 != nil || minS <= 0 || maxS < minS || priceC < 0 {
			s.redirectFlash(w, r, "/rate-rules/", "danger", "请填写正确的人数区间与单价")
			return
		}
		if effTo != "" && effTo < effFrom {
			s.redirectFlash(w, r, "/rate-rules/", "danger", "失效日期不能早于生效日期")
			return
		}
		var effToVal any
		if effTo != "" {
			effToVal = effTo
		}
		if _, err := s.db.ExecContext(ctx, `
			INSERT INTO attendance_rate_rules (course_id, min_students, max_students, price_cents, effective_from, effective_to)
			VALUES (?, ?, ?, ?, ?, ?)
		`, cid, minS, maxS, priceC, effFrom, effToVal); err != nil {
			s.redirectFlash(w, r, "/rate-rules/", "danger", "添加单价规则失败: "+err.Error())
			return
		}
		// Auto-recompute previously unpriced sessions for this course.
		uRows, err := s.db.QueryContext(ctx, `
			SELECT s.id FROM sessions s
			LEFT JOIN session_fees sf ON sf.session_id = s.id
			WHERE s.course_id = ? AND (sf.id IS NULL OR sf.applicable_rate_cents = 0)
		`, cid)
		var unpriced []int64
		if err == nil {
			for uRows.Next() {
				var sid int64
				if uRows.Scan(&sid) == nil {
					unpriced = append(unpriced, sid)
				}
			}
			_ = uRows.Close()
		}
		for _, sid := range unpriced {
			_, _ = billing.CalculateSessionFee(ctx, s.db, sid, true)
		}
		msg := "单价规则添加成功！"
		if len(unpriced) > 0 {
			msg = fmt.Sprintf("单价规则添加成功，并自动补算了 %d 节未计价课次！", len(unpriced))
		}
		s.redirectFlash(w, r, "/rate-rules/", "success", msg)
	}
}

// handleStudentsGet provides a lightweight SimpleUI replacement for student archive & enrollment CRUD.
func (s *Server) handleStudentsGet(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	q := strings.TrimSpace(r.URL.Query().Get("q"))
	courses, _ := s.allowedCourses(ctx, su)

	type enrollBadge struct {
		ID             int64
		CourseID       int64
		CourseName     string
		EnrollmentType string
		Status         string
	}
	type studentRow struct {
		ID          int64
		StudentNo   string
		Name        string
		Phone       string
		Status      string
		Enrollments []enrollBadge
	}
	var rows *sql.Rows
	var err error
	if q != "" {
		like := "%" + q + "%"
		rows, err = s.db.QueryContext(ctx, `
			SELECT id, COALESCE(student_no,''), name, phone, status FROM students
			WHERE name LIKE ? OR student_no LIKE ? OR phone LIKE ? ORDER BY id DESC LIMIT 200
		`, like, like, like)
	} else {
		rows, err = s.db.QueryContext(ctx, `
			SELECT id, COALESCE(student_no,''), name, phone, status FROM students ORDER BY id DESC LIMIT 200
		`)
	}
	var students []studentRow
	if err == nil {
		for rows.Next() {
			var st studentRow
			if rows.Scan(&st.ID, &st.StudentNo, &st.Name, &st.Phone, &st.Status) == nil {
				students = append(students, st)
			}
		}
		_ = rows.Close()
	}

	enrMap := make(map[int64][]enrollBadge)
	eRows, err := s.db.QueryContext(ctx, `
		SELECT e.id, e.student_id, e.course_id, c.course_name, e.enrollment_type, e.status
		FROM course_enrollments e JOIN courses c ON c.id = e.course_id ORDER BY c.course_name
	`)
	if err == nil {
		for eRows.Next() {
			var eb enrollBadge
			var sid int64
			if eRows.Scan(&eb.ID, &sid, &eb.CourseID, &eb.CourseName, &eb.EnrollmentType, &eb.Status) == nil {
				enrMap[sid] = append(enrMap[sid], eb)
			}
		}
		_ = eRows.Close()
	}
	for i := range students {
		students[i].Enrollments = enrMap[students[i].ID]
	}

	s.render(w, r, "students.html", "students", su, map[string]any{
		"Students": students,
		"Courses":  courses,
		"Query":    q,
	})
}

func (s *Server) handleStudentsPost(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	ctx := r.Context()
	action := r.FormValue("action")
	backURL := "/students/"
	if q := strings.TrimSpace(r.FormValue("return_q")); q != "" {
		backURL = "/students/?q=" + url.QueryEscape(q)
	}

	switch action {
	case "create_student":
		name := strings.TrimSpace(r.FormValue("name"))
		phone := strings.TrimSpace(r.FormValue("phone"))
		if len([]rune(name)) < 2 {
			s.redirectFlash(w, r, backURL, "danger", "学生姓名至少2个字符")
			return
		}
		_, no, err := service.CreateStudent(ctx, s.db, name, phone)
		if err != nil {
			s.redirectFlash(w, r, backURL, "danger", "新增学生失败: "+err.Error())
			return
		}
		s.redirectFlash(w, r, backURL, "success", fmt.Sprintf("已新增学生 %s (%s)", name, no))

	case "update_student":
		sid, _ := strconv.ParseInt(r.FormValue("student_id"), 10, 64)
		name := strings.TrimSpace(r.FormValue("name"))
		phone := strings.TrimSpace(r.FormValue("phone"))
		status := r.FormValue("status")
		if len([]rune(name)) < 2 {
			s.redirectFlash(w, r, backURL, "danger", "学生姓名至少2个字符")
			return
		}
		if status != "active" && status != "paused" && status != "quit" {
			status = "active"
		}
		if _, err := s.db.ExecContext(ctx, `UPDATE students SET name = ?, phone = ?, status = ? WHERE id = ?`, name, phone, status, sid); err != nil {
			s.redirectFlash(w, r, backURL, "danger", "保存失败: "+err.Error())
			return
		}
		s.redirectFlash(w, r, backURL, "success", "已更新学生档案："+name)

	case "upsert_enrollment":
		sid, _ := strconv.ParseInt(r.FormValue("student_id"), 10, 64)
		cid, _ := strconv.ParseInt(r.FormValue("course_id"), 10, 64)
		eType := r.FormValue("enrollment_type")
		if eType != "trial" {
			eType = "regular"
		}
		if sid <= 0 || cid <= 0 {
			s.redirectFlash(w, r, backURL, "danger", "请选择课程")
			return
		}
		_, err := s.db.ExecContext(ctx, `
			INSERT INTO course_enrollments (student_id, course_id, enrollment_type, status, joined_date)
			VALUES (?, ?, ?, 'active', ?)
			ON CONFLICT(student_id, course_id) DO UPDATE SET enrollment_type=excluded.enrollment_type, status='active', left_date=NULL
		`, sid, cid, eType, todayStr())
		if err != nil {
			s.redirectFlash(w, r, backURL, "danger", "报名失败: "+err.Error())
			return
		}
		s.redirectFlash(w, r, backURL, "success", "已更新课程报名状态")

	case "toggle_enrollment":
		eid, _ := strconv.ParseInt(r.FormValue("enrollment_id"), 10, 64)
		var status string
		if err := s.db.QueryRowContext(ctx, `SELECT status FROM course_enrollments WHERE id = ?`, eid).Scan(&status); err != nil {
			s.redirectFlash(w, r, backURL, "danger", "未找到报名记录")
			return
		}
		if status == "active" {
			_, _ = s.db.ExecContext(ctx, `UPDATE course_enrollments SET status = 'withdrawn', left_date = ? WHERE id = ?`, todayStr(), eid)
			s.redirectFlash(w, r, backURL, "success", "已将该生设为退班")
		} else {
			_, _ = s.db.ExecContext(ctx, `UPDATE course_enrollments SET status = 'active', left_date = NULL WHERE id = ?`, eid)
			s.redirectFlash(w, r, backURL, "success", "已恢复该生在读状态")
		}

	default:
		http.Redirect(w, r, backURL, http.StatusFound)
	}
}

func (s *Server) handleSystemStatus(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	statusInfo := []struct{ K, V string }{
		{"系统版本", "Snappy Attendance v2.0 (Go)"},
		{"运行模式", s.cfg.AppMode},
		{"Go 版本", runtime.Version()},
		{"操作系统/架构", runtime.GOOS + "/" + runtime.GOARCH},
		{"数据库引擎", "SQLite (modernc.org/sqlite, 零 CGO)"},
		{"数据库路径", s.cfg.DBPath},
	}
	modelStatus := []struct{ K, V string }{
		{"独立单价计费引擎", "✓ 已启用 (int64 分精度)"},
		{"Excel 多表导出", "✓ 已启用 (excelize/v2)"},
		{"SVG 一次性验证码", "✓ 已启用"},
		{"Django pbkdf2 兼容登录", "✓ 已启用 (登录自动升级 bcrypt)"},
		{"SQLite 在线快照备份", "✓ 已启用 (VACUUM INTO)"},
	}
	s.render(w, r, "system_status.html", "system_status", su, map[string]any{
		"StatusInfo":  statusInfo,
		"ModelStatus": modelStatus,
		"IsSQLite":    s.cfg.DBPath != ":memory:",
	})
}

func (s *Server) handleDatabaseBackup(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	if s.cfg.DBPath == ":memory:" {
		s.redirectFlash(w, r, "/system-status/", "warning", "内存数据库不支持导出备份")
		return
	}
	f, err := os.CreateTemp("", "snappy-backup-*.sqlite3")
	if err != nil {
		s.redirectFlash(w, r, "/system-status/", "danger", "创建临时备份文件失败")
		return
	}
	tmpPath := f.Name()
	_ = f.Close()
	defer func() { _ = os.Remove(tmpPath) }()

	if err := db.Backup(r.Context(), s.db, tmpPath); err != nil {
		s.redirectFlash(w, r, "/system-status/", "danger", "备份失败: "+err.Error())
		return
	}
	data, err := os.ReadFile(tmpPath)
	if err != nil {
		s.redirectFlash(w, r, "/system-status/", "danger", "读取备份失败")
		return
	}
	filename := fmt.Sprintf("snappy_backup_%s.sqlite3", time.Now().Format("20060102_150405"))
	w.Header().Set("Content-Type", "application/octet-stream")
	w.Header().Set("Content-Disposition", fmt.Sprintf(`attachment; filename="%s"`, filename))
	_, _ = w.Write(data)
}
