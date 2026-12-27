package billing

import (
	"context"
	"database/sql"
	"fmt"
	"sort"
	"strings"
	"time"

	"snappy-attendance/internal/db"
	"snappy-attendance/internal/model"
)

// SelectPricePerStudent matches the per-student unit price (in cents) for a session's
// tier headcount and session date (YYYY-MM-DD). Mirrors Django select_price_per_student.
func SelectPricePerStudent(rules []model.AttendanceRateRule, tierCount int, sessionDate string) int64 {
	if tierCount <= 0 || len(rules) == 0 {
		return 0
	}

	eligible := make([]model.AttendanceRateRule, 0, len(rules))
	for _, r := range rules {
		if sessionDate != "" {
			if r.EffectiveFrom != "" && r.EffectiveFrom > sessionDate {
				continue
			}
			if r.EffectiveTo != "" && r.EffectiveTo < sessionDate {
				continue
			}
		}
		eligible = append(eligible, r)
	}

	if len(eligible) == 0 {
		// Fallback for historical sessions entered before rate rules were configured.
		var openRules []model.AttendanceRateRule
		for _, r := range rules {
			if sessionDate == "" || r.EffectiveTo == "" || r.EffectiveTo >= sessionDate {
				openRules = append(openRules, r)
			}
		}
		pool := openRules
		if len(pool) == 0 {
			pool = rules
		}
		earliest := ""
		for _, r := range pool {
			if r.EffectiveFrom != "" && (earliest == "" || r.EffectiveFrom < earliest) {
				earliest = r.EffectiveFrom
			}
		}
		for _, r := range pool {
			if earliest == "" || r.EffectiveFrom == earliest {
				eligible = append(eligible, r)
			}
		}
	}

	sort.Slice(eligible, func(i, j int) bool {
		if eligible[i].EffectiveFrom != eligible[j].EffectiveFrom {
			return eligible[i].EffectiveFrom > eligible[j].EffectiveFrom
		}
		return eligible[i].ID > eligible[j].ID
	})

	for _, r := range eligible {
		if r.MinStudents <= tierCount && tierCount <= r.MaxStudents {
			return r.PriceCents
		}
	}

	best := eligible[0]
	for _, r := range eligible[1:] {
		if r.MaxStudents > best.MaxStudents ||
			(r.MaxStudents == best.MaxStudents && r.EffectiveFrom > best.EffectiveFrom) ||
			(r.MaxStudents == best.MaxStudents && r.EffectiveFrom == best.EffectiveFrom && r.ID > best.ID) {
			best = r
		}
	}
	return best.PriceCents
}

// ComputeSessionBilling returns total session fee in cents. Zero billable check-ins yields 0.
func ComputeSessionBilling(tierCount, billableCount int, unitPriceCents int64) int64 {
	if billableCount <= 0 || unitPriceCents <= 0 {
		return 0
	}
	return unitPriceCents * int64(billableCount)
}

func LoadCourseRules(ctx context.Context, qe db.QueryExecer, courseID int64) ([]model.AttendanceRateRule, error) {
	rows, err := qe.QueryContext(ctx, `
		SELECT id, course_id, min_students, max_students, price_cents, effective_from, COALESCE(effective_to, '')
		FROM attendance_rate_rules
		WHERE course_id = ?
		ORDER BY min_students ASC, effective_from DESC, id DESC
	`, courseID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	var rules []model.AttendanceRateRule
	for rows.Next() {
		var r model.AttendanceRateRule
		if err := rows.Scan(&r.ID, &r.CourseID, &r.MinStudents, &r.MaxStudents, &r.PriceCents, &r.EffectiveFrom, &r.EffectiveTo); err != nil {
			return nil, err
		}
		rules = append(rules, r)
	}
	return rules, rows.Err()
}

// CalculateSessionFee recomputes and persists a session's fee snapshot and per-record fees.
// Preserves an existing valid tier price unless forceRecomputeTier is true or explicit tier_student_count is set.
func CalculateSessionFee(ctx context.Context, qe db.QueryExecer, sessionID int64, forceRecomputeTier bool) (int64, error) {
	var courseID int64
	var sessionDate string
	var explicitTier sql.NullInt64
	if err := qe.QueryRowContext(ctx, `
		SELECT course_id, date, tier_student_count FROM sessions WHERE id = ?
	`, sessionID).Scan(&courseID, &sessionDate, &explicitTier); err != nil {
		return 0, err
	}

	var existingEnrolled int
	var existingRate int64
	hasExisting := qe.QueryRowContext(ctx, `
		SELECT enrolled_count, applicable_rate_cents FROM session_fees WHERE session_id = ?
	`, sessionID).Scan(&existingEnrolled, &existingRate) == nil

	rows, err := qe.QueryContext(ctx, `
		SELECT id, status, is_trial, unit_price_cents, calculated_fee_cents
		FROM attendances WHERE session_id = ?
	`, sessionID)
	if err != nil {
		return 0, err
	}
	type recRow struct {
		id      int64
		status  string
		isTrial bool
		unit    sql.NullInt64
		fee     sql.NullInt64
	}
	var records []recRow
	for rows.Next() {
		var r recRow
		var isTrial int
		if err := rows.Scan(&r.id, &r.status, &isTrial, &r.unit, &r.fee); err != nil {
			_ = rows.Close()
			return 0, err
		}
		r.isTrial = isTrial != 0
		records = append(records, r)
	}
	if err := rows.Close(); err != nil {
		return 0, err
	}
	if err := rows.Err(); err != nil {
		return 0, err
	}

	nonTrialCount := 0
	billableCount := 0
	trialCheckins := 0
	leaveCount := 0
	for _, r := range records {
		if r.isTrial {
			if model.IsBillable(r.status) {
				trialCheckins++
			}
			continue
		}
		nonTrialCount++
		if model.IsBillable(r.status) {
			billableCount++
		} else {
			leaveCount++
		}
	}

	var tierCount int
	var unitPrice int64
	if explicitTier.Valid && explicitTier.Int64 > 0 {
		tierCount = int(explicitTier.Int64)
		if nonTrialCount > tierCount {
			tierCount = nonTrialCount
		}
		rules, err := LoadCourseRules(ctx, qe, courseID)
		if err != nil {
			return 0, err
		}
		unitPrice = SelectPricePerStudent(rules, tierCount, sessionDate)
	} else if hasExisting && !forceRecomputeTier && existingEnrolled > 0 && existingRate > 0 {
		tierCount = existingEnrolled
		unitPrice = existingRate
	} else {
		tierCount = nonTrialCount
		rules, err := LoadCourseRules(ctx, qe, courseID)
		if err != nil {
			return 0, err
		}
		unitPrice = SelectPricePerStudent(rules, tierCount, sessionDate)
	}

	totalFee := ComputeSessionBilling(tierCount, billableCount, unitPrice)

	for _, r := range records {
		var target int64
		if !r.isTrial && model.IsBillable(r.status) {
			target = unitPrice
		}
		if !r.unit.Valid || r.unit.Int64 != target || !r.fee.Valid || r.fee.Int64 != target {
			if _, err := qe.ExecContext(ctx, `
				UPDATE attendances SET unit_price_cents = ?, calculated_fee_cents = ? WHERE id = ?
			`, target, target, r.id); err != nil {
				return 0, err
			}
		}
	}

	var notes string
	if billableCount == 0 {
		notes = fmt.Sprintf("定档人数: %d人, 无计费签到记录, 总费用: ¥0.00", tierCount)
	} else {
		var extras []string
		if leaveCount > 0 {
			extras = append(extras, fmt.Sprintf("请假/缺席: %d人", leaveCount))
		}
		if trialCheckins > 0 {
			extras = append(extras, fmt.Sprintf("试听免费: %d人", trialCheckins))
		}
		extraStr := ""
		if len(extras) > 0 {
			extraStr = ", " + strings.Join(extras, ", ")
		}
		notes = fmt.Sprintf("定档人数: %d人, 单价: ¥%s/人/节, 计费签到: %d人%s, 总费用: ¥%s",
			tierCount, model.FormatYuan(unitPrice), billableCount, extraStr, model.FormatYuan(totalFee))
	}

	nowStr := time.Now().Format("2006-01-02 15:04:05")
	if _, err := qe.ExecContext(ctx, `
		INSERT INTO session_fees (session_id, enrolled_count, attendance_count, applicable_rate_cents, calculated_fee_cents, calculation_time, notes)
		VALUES (?, ?, ?, ?, ?, ?, ?)
		ON CONFLICT(session_id) DO UPDATE SET
			enrolled_count = excluded.enrolled_count,
			attendance_count = excluded.attendance_count,
			applicable_rate_cents = excluded.applicable_rate_cents,
			calculated_fee_cents = excluded.calculated_fee_cents,
			calculation_time = excluded.calculation_time,
			notes = excluded.notes
	`, sessionID, tierCount, billableCount, unitPrice, totalFee, nowStr, notes); err != nil {
		return 0, err
	}
	return totalFee, nil
}
