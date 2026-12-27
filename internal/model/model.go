package model

import (
	"fmt"
	"strconv"
	"strings"
)

type User struct {
	ID          int64
	Username    string
	Password    string
	Email       string
	IsActive    bool
	IsSuperuser bool
	CreatedAt   string
}

type Course struct {
	ID          int64
	CourseName  string
	Description string
}

type CourseTimeSlot struct {
	ID        int64
	CourseID  int64
	StartTime string // HH:MM
	EndTime   string // HH:MM
	SlotName  string
	SortOrder int
}

type Professor struct {
	ID     int64
	UserID int64
	Name   string
}

type Student struct {
	ID        int64
	StudentNo string
	Name      string
	Phone     string
	Status    string // active, paused, quit
}

type CourseEnrollment struct {
	ID             int64
	StudentID      int64
	CourseID       int64
	EnrollmentType string // regular, trial
	Status         string // active, withdrawn
	JoinedDate     string // YYYY-MM-DD
	LeftDate       string // YYYY-MM-DD or ""
}

type Session struct {
	ID               int64
	CourseID         int64
	SessionNumber    int
	Date             string // YYYY-MM-DD
	StartTime        string // HH:MM or ""
	EndTime          string // HH:MM or ""
	TierStudentCount int    // 0 means unset (NULL)
	Notes            string
}

type Attendance struct {
	ID                 int64
	StudentID          int64
	SessionID          int64
	Date               string // YYYY-MM-DD
	Timestamp          string // RFC3339 / local datetime string
	Status             string // present, late, absent, leave
	IsTrial            bool
	Source             string // manual, makeup
	UnitPriceCents     *int64
	CalculatedFeeCents *int64
}

type AttendanceRateRule struct {
	ID             int64
	CourseID       int64
	MinStudents    int
	MaxStudents    int
	PriceCents     int64
	EffectiveFrom  string // YYYY-MM-DD
	EffectiveTo    string // YYYY-MM-DD or ""
	CreatedAt      string
}

type SessionFee struct {
	ID                  int64
	SessionID           int64
	EnrolledCount       int
	AttendanceCount     int
	ApplicableRateCents int64
	CalculatedFeeCents  int64
	CalculationTime     string
	Notes               string
}

func IsBillable(status string) bool {
	return status == "present" || status == "late"
}

func ValidAttendanceStatus(status string) bool {
	switch status {
	case "present", "late", "absent", "leave":
		return true
	default:
		return false
	}
}

func AttendanceStatusLabel(status string) string {
	switch status {
	case "present":
		return "已签到"
	case "late":
		return "迟到"
	case "absent":
		return "缺席"
	case "leave":
		return "请假"
	default:
		return status
	}
}

func SourceLabel(source string) string {
	if source == "makeup" {
		return "补录"
	}
	return "手工录入"
}

func StudentStatusLabel(status string) string {
	switch status {
	case "active":
		return "在读"
	case "paused":
		return "停课"
	case "quit":
		return "退班"
	default:
		return status
	}
}

func EnrollmentTypeLabel(t string) string {
	if t == "trial" {
		return "试听"
	}
	return "正式报名"
}

func FormatYuan(cents int64) string {
	neg := cents < 0
	if neg {
		cents = -cents
	}
	s := fmt.Sprintf("%d.%02d", cents/100, cents%100)
	if neg {
		return "-" + s
	}
	return s
}

func CentsToFloat(cents int64) float64 {
	return float64(cents) / 100.0
}

// ParseYuanToCents parses a decimal yuan string (e.g. "180", "95.5", "12.345")
// into exact integer cents with ROUND_HALF_UP and zero floating-point drift.
func ParseYuanToCents(raw string) (int64, error) {
	s := strings.TrimSpace(raw)
	if s == "" {
		return 0, nil
	}
	neg := false
	if strings.HasPrefix(s, "-") {
		neg = true
		s = s[1:]
	} else if strings.HasPrefix(s, "+") {
		s = s[1:]
	}
	intPart, fracPart, _ := strings.Cut(s, ".")
	if intPart == "" {
		intPart = "0"
	}
	whole, err := strconv.ParseInt(intPart, 10, 64)
	if err != nil {
		return 0, fmt.Errorf("无效金额 %q", raw)
	}
	for _, ch := range fracPart {
		if ch < '0' || ch > '9' {
			return 0, fmt.Errorf("无效金额 %q", raw)
		}
	}
	cents := whole * 100
	if len(fracPart) == 1 {
		cents += int64(fracPart[0]-'0') * 10
	} else if len(fracPart) >= 2 {
		cents += int64(fracPart[0]-'0')*10 + int64(fracPart[1]-'0')
		if len(fracPart) >= 3 && fracPart[2] >= '5' {
			cents++
		}
	}
	if neg {
		cents = -cents
	}
	return cents, nil
}
