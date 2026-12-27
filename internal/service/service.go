package service

import (
	"context"
	"database/sql"
	"fmt"
	"regexp"
	"strconv"
	"strings"
	"time"

	"snappy-attendance/internal/db"
)

var nameSplitRe = regexp.MustCompile(`[，,、;；\s\n\r\t]+`)

// ParseStudentNames splits pasted student names on spaces, newlines, commas,
// Chinese commas/enumeration commas, and semicolons, keeping first-seen order.
func ParseStudentNames(raw string) []string {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return nil
	}
	parts := nameSplitRe.Split(trimmed, -1)
	seen := make(map[string]struct{}, len(parts))
	out := make([]string, 0, len(parts))
	for _, p := range parts {
		n := strings.TrimSpace(p)
		if n == "" {
			continue
		}
		if _, dup := seen[n]; dup {
			continue
		}
		seen[n] = struct{}{}
		out = append(out, n)
	}
	return out
}

// CreateStudent creates a student and assigns auto student_no (S00001 style).
func CreateStudent(ctx context.Context, qe db.QueryExecer, name, phone string) (int64, string, error) {
	res, err := qe.ExecContext(ctx, `
		INSERT INTO students (name, phone, status) VALUES (?, ?, 'active')
	`, strings.TrimSpace(name), strings.TrimSpace(phone))
	if err != nil {
		return 0, "", err
	}
	id, err := res.LastInsertId()
	if err != nil {
		return 0, "", err
	}
	stuNo := fmt.Sprintf("S%05d", id)
	if _, err := qe.ExecContext(ctx, `UPDATE students SET student_no = ? WHERE id = ?`, stuNo, id); err != nil {
		return 0, "", err
	}
	return id, stuNo, nil
}

// CreateSession atomically increments session_number for the given course.
func CreateSession(ctx context.Context, qe db.QueryExecer, courseID int64, sessionDate, startTime, endTime string, tierStudentCount int) (int64, int, error) {
	var maxNum int
	if err := qe.QueryRowContext(ctx, `
		SELECT COALESCE(MAX(session_number), 0) FROM sessions WHERE course_id = ?
	`, courseID).Scan(&maxNum); err != nil {
		return 0, 0, err
	}
	nextNum := maxNum + 1
	var st, et any
	if startTime != "" {
		st = startTime
	}
	if endTime != "" {
		et = endTime
	}
	var tier any
	if tierStudentCount > 0 {
		tier = tierStudentCount
	}
	res, err := qe.ExecContext(ctx, `
		INSERT INTO sessions (course_id, session_number, date, start_time, end_time, tier_student_count, notes)
		VALUES (?, ?, ?, ?, ?, ?, '')
	`, courseID, nextNum, sessionDate, st, et, tier)
	if err != nil {
		return 0, 0, err
	}
	id, err := res.LastInsertId()
	return id, nextNum, err
}

// ResolveOrCreateStudentAndEnroll mirrors Django _resolve_or_create_student_and_enroll.
func ResolveOrCreateStudentAndEnroll(ctx context.Context, qe db.QueryExecer, courseID int64, name, resolvedID string, isTrial bool) (studentID int64, studentNo string, created bool, effectiveTrial bool, err error) {
	if resolvedID == "new" {
		studentID, studentNo, err = CreateStudent(ctx, qe, name, "")
		if err != nil {
			return 0, "", false, false, err
		}
		created = true
	} else if idVal, convErr := strconv.ParseInt(strings.TrimSpace(resolvedID), 10, 64); convErr == nil && idVal > 0 {
		var sNo sql.NullString
		err = qe.QueryRowContext(ctx, `SELECT id, student_no FROM students WHERE id = ?`, idVal).Scan(&studentID, &sNo)
		if err != nil {
			return 0, "", false, false, fmt.Errorf("未找到学生 ID %d", idVal)
		}
		studentNo = sNo.String
	} else {
		rows, qErr := qe.QueryContext(ctx, `SELECT id, COALESCE(student_no, '') FROM students WHERE name = ? ORDER BY id`, name)
		if qErr != nil {
			return 0, "", false, false, qErr
		}
		type match struct {
			id int64
			no string
		}
		var matches []match
		for rows.Next() {
			var m match
			if scanErr := rows.Scan(&m.id, &m.no); scanErr != nil {
				_ = rows.Close()
				return 0, "", false, false, scanErr
			}
			matches = append(matches, m)
		}
		_ = rows.Close()

		if len(matches) == 0 {
			studentID, studentNo, err = CreateStudent(ctx, qe, name, "")
			if err != nil {
				return 0, "", false, false, err
			}
			created = true
		} else if len(matches) == 1 {
			studentID, studentNo = matches[0].id, matches[0].no
		} else {
			var enrolled []match
			for _, m := range matches {
				var dummy int
				if qe.QueryRowContext(ctx, `SELECT 1 FROM course_enrollments WHERE student_id = ? AND course_id = ?`, m.id, courseID).Scan(&dummy) == nil {
					enrolled = append(enrolled, m)
				}
			}
			if len(enrolled) == 1 {
				studentID, studentNo = enrolled[0].id, enrolled[0].no
			} else {
				return 0, "", false, false, fmt.Errorf("存在重名学生「%s」，请先点击「预览名单」确认具体学生", name)
			}
		}
	}

	var enrID int64
	var enrType, enrStatus string
	err = qe.QueryRowContext(ctx, `
		SELECT id, enrollment_type, status FROM course_enrollments WHERE student_id = ? AND course_id = ?
	`, studentID, courseID).Scan(&enrID, &enrType, &enrStatus)
	if err == sql.ErrNoRows {
		enrType = "regular"
		if isTrial {
			enrType = "trial"
		}
		today := time.Now().Format("2006-01-02")
		if _, err = qe.ExecContext(ctx, `
			INSERT INTO course_enrollments (student_id, course_id, enrollment_type, status, joined_date)
			VALUES (?, ?, ?, 'active', ?)
		`, studentID, courseID, enrType, today); err != nil {
			return 0, "", false, false, err
		}
		effectiveTrial = isTrial
		return studentID, studentNo, created, effectiveTrial, nil
	} else if err != nil {
		return 0, "", false, false, err
	}

	if enrStatus != "active" {
		newType := enrType
		if !isTrial && enrType == "trial" {
			newType = "regular"
		}
		if _, err = qe.ExecContext(ctx, `
			UPDATE course_enrollments SET status = 'active', left_date = NULL, enrollment_type = ? WHERE id = ?
		`, newType, enrID); err != nil {
			return 0, "", false, false, err
		}
		enrType = newType
	}

	effectiveTrial = isTrial || (enrType == "trial")
	return studentID, studentNo, created, effectiveTrial, nil
}
