package web

import (
	"context"
	"crypto/subtle"
	"database/sql"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"html/template"
	"io/fs"
	"log"
	"net/http"
	"net/url"
	"strings"
	"time"

	"snappy-attendance/internal/auth"
	"snappy-attendance/internal/config"
	"snappy-attendance/internal/model"
	webassets "snappy-attendance/web"
)

type FlashMessage struct {
	Tag  string `json:"t"` // success, danger, warning, info
	Text string `json:"m"`
}

const (
	flashCookieName = "sa_flash"
	anonCSRFCookie  = "sa_csrf"
)

type Server struct {
	cfg       config.Config
	db        *sql.DB
	captcha   *auth.CaptchaStore
	templates map[string]*template.Template
	staticFS  fs.FS
}

func NewServer(cfg config.Config, conn *sql.DB) (*Server, error) {
	staticSub, err := fs.Sub(webassets.FS, "static")
	if err != nil {
		return nil, err
	}
	funcs := template.FuncMap{
		"yuan":      model.FormatYuan,
		"yuan0":     func(cents int64) string { return fmt.Sprintf("%d", cents/100) },
		"pct1":      func(v float64) string { return fmt.Sprintf("%.1f", v) },
		"statusLbl": model.AttendanceStatusLabel,
		"jsonBytes": func(v any) template.JS {
			b, err := json.Marshal(v)
			if err != nil {
				return template.JS("{}")
			}
			// Escape </script> just in case
			return template.JS(strings.ReplaceAll(string(b), "</", "<\\/"))
		},
		"intSliceHas": func(list []int64, id int64) bool {
			for _, x := range list {
				if x == id {
					return true
				}
			}
			return false
		},
		"add": func(a, b int) int { return a + b },
		"sub": func(a, b int) int { return a - b },
		"shortTime": func(ts string) string {
			if len(ts) >= 19 {
				return ts[11:19]
			}
			if len(ts) >= 8 {
				return ts[len(ts)-8:]
			}
			return ts
		},
	}

	pages := []string{
		"main.html",
		"login.html",
		"change_password.html",
		"auth_register.html",
		"admin_dashboard.html",
		"user_management.html",
		"rate_rules.html",
		"students.html",
		"system_status.html",
		"professor_dashboard.html",
		"fee_calculation.html",
		"monthly_bills.html",
		"student_fee_summary.html",
		"export_excel.html",
	}
	tmpls := make(map[string]*template.Template, len(pages))
	for _, p := range pages {
		t, err := template.New("layout.html").Funcs(funcs).ParseFS(webassets.FS, "templates/layout.html", "templates/"+p)
		if err != nil {
			return nil, fmt.Errorf("parse template %s: %w", p, err)
		}
		tmpls[p] = t
	}

	return &Server{
		cfg:       cfg,
		db:        conn,
		captcha:   auth.NewCaptchaStore(),
		templates: tmpls,
		staticFS:  staticSub,
	}, nil
}

func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()

	mux.Handle("GET /static/", http.StripPrefix("/static/", http.FileServer(http.FS(s.staticFS))))

	// Public & Health
	mux.HandleFunc("GET /{$}", s.handleHome)
	mux.HandleFunc("GET /api/health/", s.handleHealthCheck)
	mux.HandleFunc("GET /api/health", s.handleHealthCheck)

	// Auth
	mux.HandleFunc("GET /login/", s.handleLoginPage)
	mux.HandleFunc("GET /login", s.handleLoginPage)
	mux.HandleFunc("POST /userauth/", s.handleUserAuth)
	mux.HandleFunc("POST /userauth", s.handleUserAuth)
	mux.HandleFunc("GET /logout/", s.handleLogout)
	mux.HandleFunc("POST /logout/", s.handleLogout)
	mux.HandleFunc("GET /logout", s.handleLogout)
	mux.HandleFunc("GET /refresh_captcha/", s.handleRefreshCaptcha)
	mux.HandleFunc("GET /captcha/image/{key}", s.handleCaptchaImage)
	mux.HandleFunc("GET /change-password/", s.requireAuth(s.handleChangePasswordGet))
	mux.HandleFunc("POST /change-password/", s.requireAuth(s.handleChangePasswordPost))
	mux.HandleFunc("GET /register/", s.requireAdmin(s.handleRegisterGet))
	mux.HandleFunc("POST /register/", s.requireAdmin(s.handleRegisterPost))

	// Admin
	mux.HandleFunc("GET /admin-dashboard/", s.requireAdmin(s.handleAdminDashboard))
	mux.HandleFunc("GET /users/", s.requireAdmin(s.handleUserManagementGet))
	mux.HandleFunc("POST /users/", s.requireAdmin(s.handleUserManagementPost))
	mux.HandleFunc("GET /rate-rules/", s.requireAdmin(s.handleRateRulesGet))
	mux.HandleFunc("POST /rate-rules/", s.requireAdmin(s.handleRateRulesPost))
	mux.HandleFunc("GET /students/", s.requireAdmin(s.handleStudentsGet))
	mux.HandleFunc("POST /students/", s.requireAdmin(s.handleStudentsPost))
	mux.HandleFunc("GET /system-status/", s.requireAdmin(s.handleSystemStatus))
	mux.HandleFunc("GET /system-status/backup-db/", s.requireAdmin(s.handleDatabaseBackup))

	// Professor / Dashboard
	mux.HandleFunc("GET /professor/", s.requireStaff(s.handleProfessorGet))
	mux.HandleFunc("POST /professor/", s.requireStaff(s.handleProfessorPost))
	mux.HandleFunc("POST /professor/attendance-preview/", s.requireStaff(s.handleAttendancePreview))
	mux.HandleFunc("GET /professor/student-search/", s.requireStaff(s.handleStudentSearch))

	// Billing & Exports
	mux.HandleFunc("GET /fee-calculation/", s.requireStaff(s.handleFeeCalculationGet))
	mux.HandleFunc("POST /fee-calculation/", s.requireStaff(s.handleFeeCalculationPost))
	mux.HandleFunc("GET /monthly-bills/", s.requireStaff(s.handleMonthlyBillsGet))
	mux.HandleFunc("POST /monthly-bills/", s.requireStaff(s.handleMonthlyBillsPost))
	mux.HandleFunc("GET /export-excel/", s.requireStaff(s.handleExportExcelGet))
	mux.HandleFunc("POST /export-excel/", s.requireStaff(s.handleExportExcelPost))
	mux.HandleFunc("POST /export-selected-sessions/", s.requireAdmin(s.handleExportSelectedSessions))
	mux.HandleFunc("POST /professor/export-selected-sessions/", s.requireStaff(s.handleProfessorExportSelectedSessions))
	mux.HandleFunc("GET /export-attendance/{id}/", s.requireStaff(s.handleExportAttendanceDetail))
	mux.HandleFunc("GET /student-fee-summary/", s.requireStaff(s.handleStudentFeeSummaryGet))
	mux.HandleFunc("POST /student-fee-summary/", s.requireStaff(s.handleStudentFeeSummaryPost))
	mux.HandleFunc("POST /export-student-fees/", s.requireStaff(s.handleExportStudentFees))

	return s.securityHeaders(mux)
}

func (s *Server) securityHeaders(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("X-Content-Type-Options", "nosniff")
		w.Header().Set("X-Frame-Options", "SAMEORIGIN")
		w.Header().Set("Referrer-Policy", "same-origin")
		next.ServeHTTP(w, r)
	})
}

func (s *Server) currentUser(r *http.Request) *auth.SessionUser {
	return auth.GetSessionUser(r.Context(), s.db, r)
}

func (s *Server) verifyCSRF(r *http.Request, su *auth.SessionUser) bool {
	if r.Method == http.MethodGet || r.Method == http.MethodHead || r.Method == http.MethodOptions {
		return true
	}
	_ = r.ParseForm()
	got := r.FormValue("csrfmiddlewaretoken")
	if got == "" {
		got = r.Header.Get("X-CSRFToken")
	}
	if got == "" {
		return false
	}
	if su != nil {
		return subtle.ConstantTimeCompare([]byte(got), []byte(su.CSRFToken)) == 1
	}
	c, err := r.Cookie(anonCSRFCookie)
	if err != nil || c.Value == "" {
		return false
	}
	return subtle.ConstantTimeCompare([]byte(got), []byte(c.Value)) == 1
}

func (s *Server) ensureAnonCSRF(w http.ResponseWriter, r *http.Request) string {
	if c, err := r.Cookie(anonCSRFCookie); err == nil && c.Value != "" {
		return c.Value
	}
	tok, _ := auth.RandomToken(16)
	http.SetCookie(w, &http.Cookie{
		Name:     anonCSRFCookie,
		Value:    tok,
		Path:     "/",
		HttpOnly: true,
		SameSite: http.SameSiteLaxMode,
		Secure:   s.cfg.SecureCookies,
	})
	return tok
}

func (s *Server) requireAuth(next func(http.ResponseWriter, *http.Request, *auth.SessionUser)) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		su := s.currentUser(r)
		if su == nil {
			http.Redirect(w, r, "/login/?next="+url.QueryEscape(r.URL.RequestURI()), http.StatusFound)
			return
		}
		if !s.verifyCSRF(r, su) {
			http.Error(w, "CSRF 校验失败，请刷新页面重试", http.StatusForbidden)
			return
		}
		next(w, r, su)
	}
}

func (s *Server) requireAdmin(next func(http.ResponseWriter, *http.Request, *auth.SessionUser)) http.HandlerFunc {
	return s.requireAuth(func(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
		if !su.IsAdmin() {
			http.Error(w, "仅管理员可访问此页面", http.StatusForbidden)
			return
		}
		next(w, r, su)
	})
}

func (s *Server) requireStaff(next func(http.ResponseWriter, *http.Request, *auth.SessionUser)) http.HandlerFunc {
	return s.requireAuth(func(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
		if !su.IsStaffOrProf() {
			http.Error(w, "当前账号未绑定教师或管理员权限，请联系管理员分配。", http.StatusForbidden)
			return
		}
		next(w, r, su)
	})
}

func (s *Server) addFlash(w http.ResponseWriter, r *http.Request, tag, text string) {
	msgs := s.peekFlashes(r)
	msgs = append(msgs, FlashMessage{Tag: tag, Text: text})
	b, _ := json.Marshal(msgs)
	val := base64.RawURLEncoding.EncodeToString(b)
	if len(val) > 3500 {
		val = base64.RawURLEncoding.EncodeToString(func() []byte {
			x, _ := json.Marshal([]FlashMessage{{Tag: tag, Text: text}})
			return x
		}())
	}
	http.SetCookie(w, &http.Cookie{
		Name:     flashCookieName,
		Value:    val,
		Path:     "/",
		HttpOnly: true,
		SameSite: http.SameSiteLaxMode,
		Secure:   s.cfg.SecureCookies,
		MaxAge:   60,
	})
}

func (s *Server) peekFlashes(r *http.Request) []FlashMessage {
	c, err := r.Cookie(flashCookieName)
	if err != nil || c.Value == "" {
		return nil
	}
	b, err := base64.RawURLEncoding.DecodeString(c.Value)
	if err != nil {
		return nil
	}
	var msgs []FlashMessage
	_ = json.Unmarshal(b, &msgs)
	return msgs
}

func (s *Server) popFlashes(w http.ResponseWriter, r *http.Request) []FlashMessage {
	msgs := s.peekFlashes(r)
	if len(msgs) > 0 {
		http.SetCookie(w, &http.Cookie{
			Name:     flashCookieName,
			Value:    "",
			Path:     "/",
			HttpOnly: true,
			MaxAge:   -1,
		})
	}
	return msgs
}

func (s *Server) redirectFlash(w http.ResponseWriter, r *http.Request, target, tag, text string) {
	s.addFlash(w, r, tag, text)
	http.Redirect(w, r, target, http.StatusFound)
}

func (s *Server) render(w http.ResponseWriter, r *http.Request, page, activeNav string, su *auth.SessionUser, data map[string]any) {
	t, ok := s.templates[page]
	if !ok {
		http.Error(w, "template not found: "+page, http.StatusInternalServerError)
		return
	}
	if data == nil {
		data = make(map[string]any)
	}
	data["AppName"] = s.cfg.AppName
	data["ActiveNav"] = activeNav
	data["Messages"] = s.popFlashes(w, r)
	data["IsAuthenticated"] = su != nil
	data["Role"] = "user"
	data["IsAdmin"] = false
	if su != nil {
		data["User"] = su.User
		data["Role"] = su.Role()
		data["IsAdmin"] = su.IsAdmin()
		data["ProfName"] = su.ProfName
		data["CSRFToken"] = su.CSRFToken
	} else {
		data["CSRFToken"] = s.ensureAnonCSRF(w, r)
	}
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	if err := t.ExecuteTemplate(w, "layout.html", data); err != nil {
		log.Printf("render %s error: %v", page, err)
	}
}

func (s *Server) writeJSON(w http.ResponseWriter, status int, payload any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(payload)
}

// --- Shared RBAC DB helpers ---

type courseOpt struct {
	ID                   int64
	CourseName           string
	Description          string
	ActiveRegularCount   int
	Rules                []model.AttendanceRateRule
	TimeSlots            []model.CourseTimeSlot
}

func (s *Server) allowedCourses(ctx context.Context, su *auth.SessionUser) ([]courseOpt, error) {
	var rows *sql.Rows
	var err error
	if su.IsAdmin() {
		rows, err = s.db.QueryContext(ctx, `SELECT id, course_name, description FROM courses ORDER BY course_name`)
	} else if su.ProfessorID > 0 {
		rows, err = s.db.QueryContext(ctx, `
			SELECT c.id, c.course_name, c.description
			FROM courses c
			JOIN professor_courses pc ON pc.course_id = c.id
			WHERE pc.professor_id = ?
			ORDER BY c.course_name
		`, su.ProfessorID)
	} else {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var list []courseOpt
	for rows.Next() {
		var c courseOpt
		if err := rows.Scan(&c.ID, &c.CourseName, &c.Description); err != nil {
			return nil, err
		}
		list = append(list, c)
	}
	return list, rows.Err()
}

func (s *Server) canAccessCourse(ctx context.Context, su *auth.SessionUser, courseID int64) bool {
	if su.IsAdmin() {
		var exists int
		return s.db.QueryRowContext(ctx, `SELECT 1 FROM courses WHERE id = ?`, courseID).Scan(&exists) == nil
	}
	if su.ProfessorID == 0 {
		return false
	}
	var exists int
	return s.db.QueryRowContext(ctx, `
		SELECT 1 FROM professor_courses WHERE professor_id = ? AND course_id = ?
	`, su.ProfessorID, courseID).Scan(&exists) == nil
}

func (s *Server) allowedCourseIDs(ctx context.Context, su *auth.SessionUser) ([]int64, error) {
	cs, err := s.allowedCourses(ctx, su)
	if err != nil {
		return nil, err
	}
	ids := make([]int64, len(cs))
	for i, c := range cs {
		ids[i] = c.ID
	}
	return ids, nil
}

func todayStr() string {
	return time.Now().Format("2006-01-02")
}

func appendDateRangeFilter(q string, args []any, col, startDate, endDate string) (string, []any) {
	if startDate != "" {
		q += " AND " + col + " >= ?"
		args = append(args, startDate)
	}
	if endDate != "" {
		q += " AND " + col + " <= ?"
		args = append(args, endDate)
	}
	return q, args
}

func sqlPlaceholders(ids []int64) (string, []any) {
	ph := strings.TrimRight(strings.Repeat("?,", len(ids)), ",")
	args := make([]any, len(ids))
	for i, id := range ids {
		args[i] = id
	}
	return ph, args
}
