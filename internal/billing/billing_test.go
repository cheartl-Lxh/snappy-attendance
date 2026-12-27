package billing

import (
	"context"
	"testing"

	"snappy-attendance/internal/db"
	"snappy-attendance/internal/model"
)

func TestSelectPriceAndZeroCases(t *testing.T) {
	rules := []model.AttendanceRateRule{
		{ID: 1, MinStudents: 1, MaxStudents: 1, PriceCents: 20000, EffectiveFrom: "2026-01-01"},
		{ID: 2, MinStudents: 2, MaxStudents: 4, PriceCents: 12000, EffectiveFrom: "2026-01-01"},
		{ID: 3, MinStudents: 5, MaxStudents: 50, PriceCents: 8000, EffectiveFrom: "2026-01-01"},
	}

	if got := SelectPricePerStudent(rules, 0, "2026-09-01"); got != 0 {
		t.Fatalf("tier 0 = %d, want 0", got)
	}
	if got := SelectPricePerStudent(rules, 1, "2026-09-01"); got != 20000 {
		t.Fatalf("tier 1 = %d, want 20000", got)
	}
	if got := SelectPricePerStudent(rules, 3, "2026-09-01"); got != 12000 {
		t.Fatalf("tier 3 = %d, want 12000", got)
	}
	if got := SelectPricePerStudent(rules, 5, "2026-09-01"); got != 8000 {
		t.Fatalf("tier 5 = %d, want 8000", got)
	}
	if got := SelectPricePerStudent(rules, 80, "2026-09-01"); got != 8000 {
		t.Fatalf("tier 80 = %d, want 8000", got)
	}
	if got := ComputeSessionBilling(5, 0, 8000); got != 0 {
		t.Fatalf("billing 0 = %d, want 0", got)
	}
	if got := ComputeSessionBilling(5, 4, 8000); got != 32000 {
		t.Fatalf("billing 4 = %d, want 32000", got)
	}

	// Effective date price change
	rules = append(rules, model.AttendanceRateRule{
		ID: 4, MinStudents: 5, MaxStudents: 50, PriceCents: 9000, EffectiveFrom: "2026-10-01",
	})
	if got := SelectPricePerStudent(rules, 5, "2026-09-15"); got != 8000 {
		t.Fatalf("2026-09-15 = %d, want 8000", got)
	}
	if got := SelectPricePerStudent(rules, 5, "2026-10-01"); got != 9000 {
		t.Fatalf("2026-10-01 = %d, want 9000", got)
	}

	// Historical session before rule effective_from falls back
	hist := []model.AttendanceRateRule{
		{ID: 10, MinStudents: 2, MaxStudents: 4, PriceCents: 18000, EffectiveFrom: "2026-12-15"},
		{ID: 11, MinStudents: 13, MaxStudents: 30, PriceCents: 12000, EffectiveFrom: "2026-12-15"},
	}
	if got := SelectPricePerStudent(hist, 4, "2026-09-05"); got != 18000 {
		t.Fatalf("hist 4 = %d, want 18000", got)
	}
	if got := SelectPricePerStudent(hist, 18, "2026-09-05"); got != 12000 {
		t.Fatalf("hist 18 = %d, want 12000", got)
	}
}

func TestPerSessionIndependentTiersAndLeaveProtection(t *testing.T) {
	conn, err := db.Open(":memory:")
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	ctx := context.Background()

	res, err := conn.Exec(`INSERT INTO courses (course_name) VALUES ('化学')`)
	if err != nil {
		t.Fatal(err)
	}
	courseID, _ := res.LastInsertId()
	if _, err := conn.Exec(`INSERT INTO attendance_rate_rules (course_id, min_students, max_students, price_cents, effective_from) VALUES (?, 2, 4, 18000, '2000-01-01'), (?, 5, 12, 14000, '2000-01-01')`, courseID, courseID); err != nil {
		t.Fatal(err)
	}

	studentIDs := make([]int64, 13)
	for i := 0; i < 13; i++ {
		r, err := conn.Exec(`INSERT INTO students (name, student_no) VALUES (?, ?)`, "学生", "S00"+string(rune('A'+i)))
		if err != nil {
			t.Fatal(err)
		}
		studentIDs[i], _ = r.LastInsertId()
	}

	// Session 1: 3 regular -> 18000 each -> 54000
	s1Res, _ := conn.Exec(`INSERT INTO sessions (course_id, session_number, date) VALUES (?, 1, '2026-09-05')`, courseID)
	s1, _ := s1Res.LastInsertId()
	for i := 0; i < 3; i++ {
		_, _ = conn.Exec(`INSERT INTO attendances (student_id, session_id, date, timestamp, status, is_trial, source) VALUES (?, ?, '2026-09-05', '2026-09-05 08:30:00', 'present', 0, 'manual')`, studentIDs[i], s1)
	}
	fee1, err := CalculateSessionFee(ctx, conn, s1, false)
	if err != nil || fee1 != 54000 {
		t.Fatalf("session1 fee = %d, err=%v; want 54000", fee1, err)
	}

	// Session 2: 7 present + 2 leave + 1 absent + 1 trial -> tier 10 -> 14000 each -> 7*14000=98000
	s2Res, _ := conn.Exec(`INSERT INTO sessions (course_id, session_number, date) VALUES (?, 2, '2026-09-05')`, courseID)
	s2, _ := s2Res.LastInsertId()
	for i := 3; i < 10; i++ {
		_, _ = conn.Exec(`INSERT INTO attendances (student_id, session_id, date, timestamp, status, is_trial, source) VALUES (?, ?, '2026-09-05', '2026-09-05 10:30:00', 'present', 0, 'manual')`, studentIDs[i], s2)
	}
	for i := 10; i < 12; i++ {
		_, _ = conn.Exec(`INSERT INTO attendances (student_id, session_id, date, timestamp, status, is_trial, source) VALUES (?, ?, '2026-09-05', '2026-09-05 10:30:00', 'leave', 0, 'manual')`, studentIDs[i], s2)
	}
	_, _ = conn.Exec(`INSERT INTO attendances (student_id, session_id, date, timestamp, status, is_trial, source) VALUES (?, ?, '2026-09-05', '2026-09-05 10:30:00', 'absent', 0, 'manual')`, studentIDs[0], s2)
	_, _ = conn.Exec(`INSERT INTO attendances (student_id, session_id, date, timestamp, status, is_trial, source) VALUES (?, ?, '2026-09-05', '2026-09-05 10:30:00', 'present', 1, 'manual')`, studentIDs[12], s2)

	fee2, err := CalculateSessionFee(ctx, conn, s2, false)
	if err != nil || fee2 != 98000 {
		t.Fatalf("session2 fee = %d, err=%v; want 98000", fee2, err)
	}
	var trialFee int64
	_ = conn.QueryRow(`SELECT calculated_fee_cents FROM attendances WHERE student_id = ? AND session_id = ?`, studentIDs[12], s2).Scan(&trialFee)
	if trialFee != 0 {
		t.Fatalf("trial fee = %d, want 0", trialFee)
	}

	// Makeup keeps 14000 unit price -> 8 * 14000 = 112000
	_, _ = conn.Exec(`UPDATE attendances SET status = 'present', source = 'makeup' WHERE student_id = ? AND session_id = ?`, studentIDs[10], s2)
	fee2Makeup, err := CalculateSessionFee(ctx, conn, s2, false)
	if err != nil || fee2Makeup != 112000 {
		t.Fatalf("session2 makeup fee = %d, err=%v; want 112000", fee2Makeup, err)
	}

	// Session 3: explicit tier_student_count=10, 3 present -> 3 * 14000 = 42000
	s3Res, _ := conn.Exec(`INSERT INTO sessions (course_id, session_number, date, tier_student_count) VALUES (?, 3, '2026-09-12', 10)`, courseID)
	s3, _ := s3Res.LastInsertId()
	for i := 0; i < 3; i++ {
		_, _ = conn.Exec(`INSERT INTO attendances (student_id, session_id, date, timestamp, status, is_trial, source) VALUES (?, ?, '2026-09-12', '2026-09-12 08:30:00', 'present', 0, 'manual')`, studentIDs[i], s3)
	}
	fee3, err := CalculateSessionFee(ctx, conn, s3, false)
	if err != nil || fee3 != 42000 {
		t.Fatalf("session3 fee = %d, err=%v; want 42000", fee3, err)
	}

	// Session 4: no attendance -> 0
	s4Res, _ := conn.Exec(`INSERT INTO sessions (course_id, session_number, date) VALUES (?, 4, '2026-09-12')`, courseID)
	s4, _ := s4Res.LastInsertId()
	fee4, err := CalculateSessionFee(ctx, conn, s4, false)
	if err != nil || fee4 != 0 {
		t.Fatalf("session4 fee = %d, err=%v; want 0", fee4, err)
	}
}
