package migrate

import (
	"context"
	"database/sql"
	"fmt"
	"strings"

	_ "modernc.org/sqlite"

	"snappy-attendance/internal/db"
	"snappy-attendance/internal/model"
)

type Report struct {
	Counts          map[string][2]int // table -> [django, go]
	DjangoTotalCent int64
	GoTotalCent     int64
	SessionDiffs    []string
}

// ImportFromDjango opens the Django SQLite DB strictly read-only, copies domain
// tables into dstDB idempotently inside a single transaction, and returns a
// reconciliation report comparing row counts and per-session fee totals.
func ImportFromDjango(ctx context.Context, djangoDBPath string, dstDB *sql.DB) (*Report, error) {
	dsn := "file:" + strings.ReplaceAll(djangoDBPath, `\`, `/`) + "?mode=ro&_pragma=busy_timeout(5000)"
	src, err := sql.Open("sqlite", dsn)
	if err != nil {
		return nil, fmt.Errorf("open django db read-only: %w", err)
	}
	defer src.Close()
	src.SetMaxOpenConns(1)

	rep := &Report{Counts: make(map[string][2]int)}
	srcFees := make(map[int64]int64)

	err = db.InTx(ctx, dstDB, func(tx *sql.Tx) error {
		// 1. users (auth_user)
		if n, err := copyUsers(ctx, src, tx); err != nil {
			return fmt.Errorf("users: %w", err)
		} else {
			rep.Counts["users"] = n
		}
		// 2. courses
		if n, err := copyCourses(ctx, src, tx); err != nil {
			return fmt.Errorf("courses: %w", err)
		} else {
			rep.Counts["courses"] = n
		}
		// 3. course_time_slots
		if n, err := copyTimeSlots(ctx, src, tx); err != nil {
			return fmt.Errorf("course_time_slots: %w", err)
		} else {
			rep.Counts["course_time_slots"] = n
		}
		// 4. professors
		if n, err := copyProfessors(ctx, src, tx); err != nil {
			return fmt.Errorf("professors: %w", err)
		} else {
			rep.Counts["professors"] = n
		}
		// 5. professor_courses
		if n, err := copyProfCourses(ctx, src, tx); err != nil {
			return fmt.Errorf("professor_courses: %w", err)
		} else {
			rep.Counts["professor_courses"] = n
		}
		// 6. students
		if n, err := copyStudents(ctx, src, tx); err != nil {
			return fmt.Errorf("students: %w", err)
		} else {
			rep.Counts["students"] = n
		}
		// 7. course_enrollments
		if n, err := copyEnrollments(ctx, src, tx); err != nil {
			return fmt.Errorf("course_enrollments: %w", err)
		} else {
			rep.Counts["course_enrollments"] = n
		}
		// 8. sessions
		if n, err := copySessions(ctx, src, tx); err != nil {
			return fmt.Errorf("sessions: %w", err)
		} else {
			rep.Counts["sessions"] = n
		}
		// 9. attendances
		if n, err := copyAttendances(ctx, src, tx); err != nil {
			return fmt.Errorf("attendances: %w", err)
		} else {
			rep.Counts["attendances"] = n
		}
		// 10. attendance_rate_rules
		if n, err := copyRateRules(ctx, src, tx); err != nil {
			return fmt.Errorf("attendance_rate_rules: %w", err)
		} else {
			rep.Counts["attendance_rate_rules"] = n
		}
		// 11. session_fees
		n, sumCent, err := copySessionFees(ctx, src, tx, srcFees)
		if err != nil {
			return fmt.Errorf("session_fees: %w", err)
		}
		rep.Counts["session_fees"] = n
		rep.DjangoTotalCent = sumCent
		return nil
	})
	if err != nil {
		return nil, err
	}

	// Reconcile Go session_fees against Django snapshot.
	rows, err := dstDB.QueryContext(ctx, `SELECT session_id, calculated_fee_cents FROM session_fees`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	for rows.Next() {
		var sid, fee int64
		if err := rows.Scan(&sid, &fee); err != nil {
			return nil, err
		}
		rep.GoTotalCent += fee
		if want, ok := srcFees[sid]; ok && want != fee {
			rep.SessionDiffs = append(rep.SessionDiffs, fmt.Sprintf("session %d: django=%d go=%d", sid, want, fee))
		}
	}
	return rep, rows.Err()
}

func normTime(s sql.NullString) any {
	if !s.Valid || strings.TrimSpace(s.String) == "" {
		return nil
	}
	v := strings.TrimSpace(s.String)
	if len(v) >= 5 {
		return v[:5]
	}
	return v
}

func normDate(s sql.NullString) string {
	if !s.Valid {
		return ""
	}
	v := strings.TrimSpace(s.String)
	if len(v) >= 10 {
		return v[:10]
	}
	return v
}

func normDateTime(s sql.NullString) string {
	if !s.Valid {
		return ""
	}
	v := strings.TrimSpace(strings.ReplaceAll(s.String, "T", " "))
	if dot := strings.IndexByte(v, '.'); dot >= 0 {
		v = v[:dot]
	}
	if len(v) >= 19 {
		return v[:19]
	}
	return v
}

func parseNullMoney(v any) (*int64, error) {
	if v == nil {
		return nil, nil
	}
	c, err := model.ParseYuanToCents(fmt.Sprint(v))
	if err != nil {
		return nil, err
	}
	return &c, nil
}

func copyUsers(ctx context.Context, src *sql.DB, tx *sql.Tx) ([2]int, error) {
	rows, err := src.QueryContext(ctx, `
		SELECT id, username, password, COALESCE(email, ''), is_active, is_superuser, COALESCE(date_joined, '')
		FROM auth_user ORDER BY id
	`)
	if err != nil {
		return [2]int{}, err
	}
	defer rows.Close()
	srcCnt, dstCnt := 0, 0
	for rows.Next() {
		var id int64
		var username, pw, email, joined string
		var active, super int
		if err := rows.Scan(&id, &username, &pw, &email, &active, &super, &joined); err != nil {
			return [2]int{}, err
		}
		srcCnt++
		if joined == "" {
			joined = "2026-01-01 00:00:00"
		} else {
			joined = normDateTime(sql.NullString{String: joined, Valid: true})
		}
		_, err = tx.ExecContext(ctx, `
			INSERT INTO users (id, username, password, email, is_active, is_superuser, created_at)
			VALUES (?, ?, ?, ?, ?, ?, ?)
			ON CONFLICT(id) DO UPDATE SET
				username=excluded.username, email=excluded.email,
				is_active=excluded.is_active, is_superuser=excluded.is_superuser
		`, id, username, pw, email, active, super, joined)
		if err != nil {
			return [2]int{}, err
		}
	}
	_ = tx.QueryRowContext(ctx, `SELECT COUNT(*) FROM users`).Scan(&dstCnt)
	return [2]int{srcCnt, dstCnt}, rows.Err()
}

func copyCourses(ctx context.Context, src *sql.DB, tx *sql.Tx) ([2]int, error) {
	rows, err := src.QueryContext(ctx, `SELECT id, course_name, COALESCE(description, '') FROM home_course ORDER BY id`)
	if err != nil {
		return [2]int{}, err
	}
	defer rows.Close()
	srcCnt, dstCnt := 0, 0
	for rows.Next() {
		var id int64
		var name, desc string
		if err := rows.Scan(&id, &name, &desc); err != nil {
			return [2]int{}, err
		}
		srcCnt++
		if _, err := tx.ExecContext(ctx, `
			INSERT INTO courses (id, course_name, description) VALUES (?, ?, ?)
			ON CONFLICT(id) DO UPDATE SET course_name=excluded.course_name, description=excluded.description
		`, id, name, desc); err != nil {
			return [2]int{}, err
		}
	}
	_ = tx.QueryRowContext(ctx, `SELECT COUNT(*) FROM courses`).Scan(&dstCnt)
	return [2]int{srcCnt, dstCnt}, rows.Err()
}

func copyTimeSlots(ctx context.Context, src *sql.DB, tx *sql.Tx) ([2]int, error) {
	rows, err := src.QueryContext(ctx, `SELECT id, course_id, start_time, end_time, COALESCE(slot_name, ''), "order" FROM home_coursetimeslot ORDER BY id`)
	if err != nil {
		return [2]int{}, err
	}
	defer rows.Close()
	srcCnt, dstCnt := 0, 0
	for rows.Next() {
		var id, courseID int64
		var st, et sql.NullString
		var name string
		var ord int
		if err := rows.Scan(&id, &courseID, &st, &et, &name, &ord); err != nil {
			return [2]int{}, err
		}
		srcCnt++
		if _, err := tx.ExecContext(ctx, `
			INSERT INTO course_time_slots (id, course_id, start_time, end_time, slot_name, sort_order)
			VALUES (?, ?, ?, ?, ?, ?)
			ON CONFLICT(id) DO UPDATE SET start_time=excluded.start_time, end_time=excluded.end_time, slot_name=excluded.slot_name, sort_order=excluded.sort_order
		`, id, courseID, normTime(st), normTime(et), name, ord); err != nil {
			return [2]int{}, err
		}
	}
	_ = tx.QueryRowContext(ctx, `SELECT COUNT(*) FROM course_time_slots`).Scan(&dstCnt)
	return [2]int{srcCnt, dstCnt}, rows.Err()
}

func copyProfessors(ctx context.Context, src *sql.DB, tx *sql.Tx) ([2]int, error) {
	rows, err := src.QueryContext(ctx, `SELECT id, user_id, name FROM home_professor ORDER BY id`)
	if err != nil {
		return [2]int{}, err
	}
	defer rows.Close()
	srcCnt, dstCnt := 0, 0
	for rows.Next() {
		var id, uid int64
		var name string
		if err := rows.Scan(&id, &uid, &name); err != nil {
			return [2]int{}, err
		}
		srcCnt++
		if _, err := tx.ExecContext(ctx, `
			INSERT INTO professors (id, user_id, name) VALUES (?, ?, ?)
			ON CONFLICT(id) DO UPDATE SET user_id=excluded.user_id, name=excluded.name
		`, id, uid, name); err != nil {
			return [2]int{}, err
		}
	}
	_ = tx.QueryRowContext(ctx, `SELECT COUNT(*) FROM professors`).Scan(&dstCnt)
	return [2]int{srcCnt, dstCnt}, rows.Err()
}

func copyProfCourses(ctx context.Context, src *sql.DB, tx *sql.Tx) ([2]int, error) {
	rows, err := src.QueryContext(ctx, `SELECT professor_id, course_id FROM home_professor_courses`)
	if err != nil {
		return [2]int{}, err
	}
	defer rows.Close()
	srcCnt, dstCnt := 0, 0
	for rows.Next() {
		var pid, cid int64
		if err := rows.Scan(&pid, &cid); err != nil {
			return [2]int{}, err
		}
		srcCnt++
		if _, err := tx.ExecContext(ctx, `
			INSERT OR IGNORE INTO professor_courses (professor_id, course_id) VALUES (?, ?)
		`, pid, cid); err != nil {
			return [2]int{}, err
		}
	}
	_ = tx.QueryRowContext(ctx, `SELECT COUNT(*) FROM professor_courses`).Scan(&dstCnt)
	return [2]int{srcCnt, dstCnt}, rows.Err()
}

func copyStudents(ctx context.Context, src *sql.DB, tx *sql.Tx) ([2]int, error) {
	rows, err := src.QueryContext(ctx, `SELECT id, student_no, name, COALESCE(phone, ''), COALESCE(status, 'active') FROM home_student ORDER BY id`)
	if err != nil {
		return [2]int{}, err
	}
	defer rows.Close()
	srcCnt, dstCnt := 0, 0
	for rows.Next() {
		var id int64
		var stuNo sql.NullString
		var name, phone, status string
		if err := rows.Scan(&id, &stuNo, &name, &phone, &status); err != nil {
			return [2]int{}, err
		}
		srcCnt++
		var noVal any
		if stuNo.Valid && strings.TrimSpace(stuNo.String) != "" {
			noVal = strings.TrimSpace(stuNo.String)
		}
		if _, err := tx.ExecContext(ctx, `
			INSERT INTO students (id, student_no, name, phone, status) VALUES (?, ?, ?, ?, ?)
			ON CONFLICT(id) DO UPDATE SET student_no=excluded.student_no, name=excluded.name, phone=excluded.phone, status=excluded.status
		`, id, noVal, name, phone, status); err != nil {
			return [2]int{}, err
		}
	}
	_ = tx.QueryRowContext(ctx, `SELECT COUNT(*) FROM students`).Scan(&dstCnt)
	return [2]int{srcCnt, dstCnt}, rows.Err()
}

func copyEnrollments(ctx context.Context, src *sql.DB, tx *sql.Tx) ([2]int, error) {
	rows, err := src.QueryContext(ctx, `
		SELECT id, student_id, course_id, enrollment_type, status, joined_date, left_date
		FROM home_courseenrollment ORDER BY id
	`)
	if err != nil {
		return [2]int{}, err
	}
	defer rows.Close()
	srcCnt, dstCnt := 0, 0
	for rows.Next() {
		var id, sid, cid int64
		var eType, status string
		var joined, left sql.NullString
		if err := rows.Scan(&id, &sid, &cid, &eType, &status, &joined, &left); err != nil {
			return [2]int{}, err
		}
		srcCnt++
		var leftVal any
		if left.Valid && strings.TrimSpace(left.String) != "" {
			leftVal = normDate(left)
		}
		if _, err := tx.ExecContext(ctx, `
			INSERT INTO course_enrollments (id, student_id, course_id, enrollment_type, status, joined_date, left_date)
			VALUES (?, ?, ?, ?, ?, ?, ?)
			ON CONFLICT(id) DO UPDATE SET enrollment_type=excluded.enrollment_type, status=excluded.status, joined_date=excluded.joined_date, left_date=excluded.left_date
		`, id, sid, cid, eType, status, normDate(joined), leftVal); err != nil {
			return [2]int{}, err
		}
	}
	_ = tx.QueryRowContext(ctx, `SELECT COUNT(*) FROM course_enrollments`).Scan(&dstCnt)
	return [2]int{srcCnt, dstCnt}, rows.Err()
}

func copySessions(ctx context.Context, src *sql.DB, tx *sql.Tx) ([2]int, error) {
	rows, err := src.QueryContext(ctx, `
		SELECT id, course_id, session_number, date, start_time, end_time, tier_student_count, COALESCE(notes, '')
		FROM home_session ORDER BY id
	`)
	if err != nil {
		return [2]int{}, err
	}
	defer rows.Close()
	srcCnt, dstCnt := 0, 0
	for rows.Next() {
		var id, cid int64
		var num int
		var d, st, et sql.NullString
		var tier sql.NullInt64
		var notes string
		if err := rows.Scan(&id, &cid, &num, &d, &st, &et, &tier, &notes); err != nil {
			return [2]int{}, err
		}
		srcCnt++
		var tierVal any
		if tier.Valid && tier.Int64 > 0 {
			tierVal = tier.Int64
		}
		if _, err := tx.ExecContext(ctx, `
			INSERT INTO sessions (id, course_id, session_number, date, start_time, end_time, tier_student_count, notes)
			VALUES (?, ?, ?, ?, ?, ?, ?, ?)
			ON CONFLICT(id) DO UPDATE SET session_number=excluded.session_number, date=excluded.date,
				start_time=excluded.start_time, end_time=excluded.end_time, tier_student_count=excluded.tier_student_count, notes=excluded.notes
		`, id, cid, num, normDate(d), normTime(st), normTime(et), tierVal, notes); err != nil {
			return [2]int{}, err
		}
	}
	_ = tx.QueryRowContext(ctx, `SELECT COUNT(*) FROM sessions`).Scan(&dstCnt)
	return [2]int{srcCnt, dstCnt}, rows.Err()
}

func copyAttendances(ctx context.Context, src *sql.DB, tx *sql.Tx) ([2]int, error) {
	rows, err := src.QueryContext(ctx, `
		SELECT id, student_id, session_id, date, timestamp, status, is_trial, COALESCE(source, 'manual'), unit_price, calculated_fee
		FROM home_attendance WHERE session_id IS NOT NULL ORDER BY id
	`)
	if err != nil {
		return [2]int{}, err
	}
	defer rows.Close()
	srcCnt, dstCnt := 0, 0
	for rows.Next() {
		var id, stID, sessID int64
		var d, ts sql.NullString
		var status, source string
		var isTrial int
		var unitRaw, feeRaw any
		if err := rows.Scan(&id, &stID, &sessID, &d, &ts, &status, &isTrial, &source, &unitRaw, &feeRaw); err != nil {
			return [2]int{}, err
		}
		unitC, err := parseNullMoney(unitRaw)
		if err != nil {
			return [2]int{}, err
		}
		feeC, err := parseNullMoney(feeRaw)
		if err != nil {
			return [2]int{}, err
		}
		srcCnt++
		if _, err := tx.ExecContext(ctx, `
			INSERT INTO attendances (id, student_id, session_id, date, timestamp, status, is_trial, source, unit_price_cents, calculated_fee_cents)
			VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
			ON CONFLICT(id) DO UPDATE SET status=excluded.status, is_trial=excluded.is_trial, source=excluded.source,
				unit_price_cents=excluded.unit_price_cents, calculated_fee_cents=excluded.calculated_fee_cents, date=excluded.date
		`, id, stID, sessID, normDate(d), normDateTime(ts), status, isTrial, source, unitC, feeC); err != nil {
			return [2]int{}, err
		}
	}
	_ = tx.QueryRowContext(ctx, `SELECT COUNT(*) FROM attendances`).Scan(&dstCnt)
	return [2]int{srcCnt, dstCnt}, rows.Err()
}

func copyRateRules(ctx context.Context, src *sql.DB, tx *sql.Tx) ([2]int, error) {
	rows, err := src.QueryContext(ctx, `
		SELECT id, course_id, min_students, max_students, price_per_student, rate_per_hour, effective_from, effective_to, created_at
		FROM home_attendanceraterule ORDER BY id
	`)
	if err != nil {
		return [2]int{}, err
	}
	defer rows.Close()
	srcCnt, dstCnt := 0, 0
	for rows.Next() {
		var id, cid int64
		var minS, maxS int
		var priceRaw, legacyRaw any
		var effFrom, effTo, created sql.NullString
		if err := rows.Scan(&id, &cid, &minS, &maxS, &priceRaw, &legacyRaw, &effFrom, &effTo, &created); err != nil {
			return [2]int{}, err
		}
		p, err := parseNullMoney(priceRaw)
		if err != nil {
			return [2]int{}, err
		}
		var priceCents int64
		if p != nil && *p > 0 {
			priceCents = *p
		} else if l, lErr := parseNullMoney(legacyRaw); lErr == nil && l != nil {
			priceCents = *l
		}
		srcCnt++
		var toVal any
		if effTo.Valid && strings.TrimSpace(effTo.String) != "" {
			toVal = normDate(effTo)
		}
		ef := normDate(effFrom)
		if ef == "" {
			ef = "2000-01-01"
		}
		if _, err := tx.ExecContext(ctx, `
			INSERT INTO attendance_rate_rules (id, course_id, min_students, max_students, price_cents, effective_from, effective_to, created_at)
			VALUES (?, ?, ?, ?, ?, ?, ?, ?)
			ON CONFLICT(id) DO UPDATE SET min_students=excluded.min_students, max_students=excluded.max_students,
				price_cents=excluded.price_cents, effective_from=excluded.effective_from, effective_to=excluded.effective_to
		`, id, cid, minS, maxS, priceCents, ef, toVal, normDateTime(created)); err != nil {
			return [2]int{}, err
		}
	}
	_ = tx.QueryRowContext(ctx, `SELECT COUNT(*) FROM attendance_rate_rules`).Scan(&dstCnt)
	return [2]int{srcCnt, dstCnt}, rows.Err()
}

func copySessionFees(ctx context.Context, src *sql.DB, tx *sql.Tx, srcFees map[int64]int64) ([2]int, int64, error) {
	rows, err := src.QueryContext(ctx, `
		SELECT id, session_id, enrolled_count, attendance_count, applicable_rate, calculated_fee, calculation_time, COALESCE(notes, '')
		FROM home_sessionfee ORDER BY id
	`)
	if err != nil {
		return [2]int{}, 0, err
	}
	defer rows.Close()
	srcCnt, dstCnt := 0, 0
	var totalCents int64
	for rows.Next() {
		var id, sessID int64
		var enrolled, attended int
		var rateRaw, feeRaw any
		var calcTime sql.NullString
		var notes string
		if err := rows.Scan(&id, &sessID, &enrolled, &attended, &rateRaw, &feeRaw, &calcTime, &notes); err != nil {
			return [2]int{}, 0, err
		}
		rateP, err := parseNullMoney(rateRaw)
		if err != nil {
			return [2]int{}, 0, err
		}
		feeP, err := parseNullMoney(feeRaw)
		if err != nil {
			return [2]int{}, 0, err
		}
		var rateC, feeC int64
		if rateP != nil {
			rateC = *rateP
		}
		if feeP != nil {
			feeC = *feeP
		}
		srcCnt++
		totalCents += feeC
		srcFees[sessID] = feeC
		if _, err := tx.ExecContext(ctx, `
			INSERT INTO session_fees (id, session_id, enrolled_count, attendance_count, applicable_rate_cents, calculated_fee_cents, calculation_time, notes)
			VALUES (?, ?, ?, ?, ?, ?, ?, ?)
			ON CONFLICT(session_id) DO UPDATE SET enrolled_count=excluded.enrolled_count, attendance_count=excluded.attendance_count,
				applicable_rate_cents=excluded.applicable_rate_cents, calculated_fee_cents=excluded.calculated_fee_cents,
				calculation_time=excluded.calculation_time, notes=excluded.notes
		`, id, sessID, enrolled, attended, rateC, feeC, normDateTime(calcTime), notes); err != nil {
			return [2]int{}, 0, err
		}
	}
	_ = tx.QueryRowContext(ctx, `SELECT COUNT(*) FROM session_fees`).Scan(&dstCnt)
	return [2]int{srcCnt, dstCnt}, totalCents, rows.Err()
}
