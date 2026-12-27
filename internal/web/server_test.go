package web

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"path/filepath"
	"strings"
	"testing"

	"github.com/xuri/excelize/v2"

	"snappy-attendance/internal/auth"
	"snappy-attendance/internal/billing"
	"snappy-attendance/internal/config"
	"snappy-attendance/internal/db"
	"snappy-attendance/internal/service"
)

func newTestEnv(t *testing.T) (*Server, *sql.DB, *httptest.Server) {
	t.Helper()
	tmpDir := t.TempDir()
	dbPath := filepath.Join(tmpDir, "test.db")
	conn, err := db.Open(dbPath)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = conn.Close() })

	cfg := config.Config{AppMode: "local", AppName: "学生签到计费管理系统", DataDir: tmpDir, DBPath: dbPath}
	srv, err := NewServer(cfg, conn)
	if err != nil {
		t.Fatal(err)
	}
	ts := httptest.NewServer(srv.Handler())
	t.Cleanup(ts.Close)
	return srv, conn, ts
}

func loginCookie(t *testing.T, conn *sql.DB, userID int64) (*http.Cookie, string) {
	t.Helper()
	tok, csrf, err := auth.CreateSession(context.Background(), conn, userID)
	if err != nil {
		t.Fatal(err)
	}
	return &http.Cookie{Name: auth.SessionCookieName, Value: tok}, csrf
}

func doFormPost(t *testing.T, client *http.Client, targetURL string, cookie *http.Cookie, form url.Values) *http.Response {
	t.Helper()
	req, _ := http.NewRequest(http.MethodPost, targetURL, strings.NewReader(form.Encode()))
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	if cookie != nil {
		req.AddCookie(cookie)
	}
	resp, err := client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	return resp
}

func doGet(t *testing.T, client *http.Client, targetURL string, cookie *http.Cookie) (*http.Response, string) {
	t.Helper()
	req, _ := http.NewRequest(http.MethodGet, targetURL, nil)
	if cookie != nil {
		req.AddCookie(cookie)
	}
	resp, err := client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	b, _ := io.ReadAll(resp.Body)
	_ = resp.Body.Close()
	return resp, string(b)
}

func TestEndToEndWorkflowPermissionsBillingAndExport(t *testing.T) {
	srv, conn, ts := newTestEnv(t)
	ctx := context.Background()
	client := &http.Client{CheckRedirect: func(req *http.Request, via []*http.Request) error { return http.ErrUseLastResponse }}

	pwHash, _ := auth.HashPassword("pw")
	adminRes, _ := conn.Exec(`INSERT INTO users (username, password, is_active, is_superuser) VALUES ('admin', ?, 1, 1)`, pwHash)
	adminID, _ := adminRes.LastInsertId()
	profARes, _ := conn.Exec(`INSERT INTO users (username, password, is_active, is_superuser) VALUES ('prof_a', ?, 1, 0)`, pwHash)
	profAUserID, _ := profARes.LastInsertId()
	profBRes, _ := conn.Exec(`INSERT INTO users (username, password, is_active, is_superuser) VALUES ('prof_b', ?, 1, 0)`, pwHash)
	profBUserID, _ := profBRes.LastInsertId()
	plainRes, _ := conn.Exec(`INSERT INTO users (username, password, is_active, is_superuser) VALUES ('plain', ?, 1, 0)`, pwHash)
	plainID, _ := plainRes.LastInsertId()
	_, _ = conn.Exec(`INSERT INTO users (username, password, is_active, is_superuser) VALUES ('disabled', ?, 0, 0)`, pwHash)

	pARes, _ := conn.Exec(`INSERT INTO professors (user_id, name) VALUES (?, 'A老师')`, profAUserID)
	pAID, _ := pARes.LastInsertId()
	pBRes, _ := conn.Exec(`INSERT INTO professors (user_id, name) VALUES (?, 'B老师')`, profBUserID)
	pBID, _ := pBRes.LastInsertId()
	cARes, _ := conn.Exec(`INSERT INTO courses (course_name) VALUES ('A课程')`)
	cAID, _ := cARes.LastInsertId()
	cBRes, _ := conn.Exec(`INSERT INTO courses (course_name) VALUES ('B课程')`)
	cBID, _ := cBRes.LastInsertId()
	_, _ = conn.Exec(`INSERT INTO professor_courses (professor_id, course_id) VALUES (?, ?), (?, ?)`, pAID, cAID, pBID, cBID)
	_, _ = conn.Exec(`INSERT INTO attendance_rate_rules (course_id, min_students, max_students, price_cents, effective_from) VALUES (?, 1, 20, 9500, '2000-01-01')`, cBID)

	stuB, _, _ := service.CreateStudent(ctx, conn, "乙班学生", "")
	_, _ = conn.Exec(`INSERT INTO course_enrollments (student_id, course_id, enrollment_type, status, joined_date) VALUES (?, ?, 'regular', 'active', '2026-09-01')`, stuB, cBID)
	sessB, _, _ := service.CreateSession(ctx, conn, cBID, "2026-09-10", "08:30", "10:30", 0)
	_, _ = conn.Exec(`INSERT INTO attendances (student_id, session_id, date, timestamp, status, is_trial, source) VALUES (?, ?, '2026-09-10', '2026-09-10 08:30:00', 'present', 0, 'manual')`, stuB, sessB)
	if _, err := billing.CalculateSessionFee(ctx, conn, sessB, false); err != nil {
		t.Fatal(err)
	}

	// 1. Public pages + security headers
	resp, _ := doGet(t, client, ts.URL+"/", nil)
	if resp.StatusCode != 200 || resp.Header.Get("X-Content-Type-Options") != "nosniff" {
		t.Fatalf("home status=%d nosniff=%q", resp.StatusCode, resp.Header.Get("X-Content-Type-Options"))
	}
	resp, _ = doGet(t, client, ts.URL+"/api/health/", nil)
	if resp.StatusCode != 200 {
		t.Fatalf("health status=%d", resp.StatusCode)
	}

	// 2. Disabled user login message + captcha replay rejected
	key, code := srv.captcha.Generate()
	anonCSRF := &http.Cookie{Name: anonCSRFCookie, Value: "testcsrf"}
	loginResp := doFormPost(t, client, ts.URL+"/userauth/", anonCSRF, url.Values{
		"csrfmiddlewaretoken": {"testcsrf"},
		"username":            {"disabled"},
		"password":            {"pw"},
		"captcha":             {code},
		"hashkey":             {key},
	})
	lb, _ := io.ReadAll(loginResp.Body)
	_ = loginResp.Body.Close()
	if !strings.Contains(string(lb), "已被管理员停用") {
		t.Fatalf("expected disabled user error, got: %s", string(lb)[:min(200, len(lb))])
	}
	if srv.captcha.Verify(key, code) {
		t.Fatal("captcha replay succeeded")
	}

	// 3. RBAC isolation & 403
	resp, _ = doGet(t, client, ts.URL+"/admin-dashboard/", nil)
	if resp.StatusCode != 302 {
		t.Fatalf("anon admin-dashboard=%d, want 302", resp.StatusCode)
	}
	plainCookie, _ := loginCookie(t, conn, plainID)
	for _, p := range []string{"/professor/", "/monthly-bills/", "/register/"} {
		resp, _ = doGet(t, client, ts.URL+p, plainCookie)
		if resp.StatusCode != 403 {
			t.Fatalf("plain %s = %d, want 403", p, resp.StatusCode)
		}
	}

	profACookie, profACSRF := loginCookie(t, conn, profAUserID)
	profBCookie, profBCSRF := loginCookie(t, conn, profBUserID)
	adminCookie, adminCSRF := loginCookie(t, conn, adminID)

	for _, p := range []string{"/admin-dashboard/", "/rate-rules/", "/students/", fmt.Sprintf("/professor/?course_id=%d", cBID), fmt.Sprintf("/export-attendance/%d/", sessB)} {
		resp, _ = doGet(t, client, ts.URL+p, profACookie)
		if resp.StatusCode != 403 {
			t.Fatalf("profA %s = %d, want 403", p, resp.StatusCode)
		}
	}

	// 4. Teacher overview scoping (no B课程 / no 全部课程总览 / no 选择教师)
	_, body := doGet(t, client, ts.URL+"/professor/", profACookie)
	if !strings.Contains(body, "我的课程总览") || strings.Contains(body, "全部课程总览") || strings.Contains(body, "B课程") {
		t.Fatal("teacher overview leaked unauthorized data")
	}
	_, body = doGet(t, client, ts.URL+"/export-excel/", profACookie)
	if strings.Contains(body, "选择教师") || strings.Contains(body, "B课程") {
		t.Fatal("teacher export leaked admin filter or course")
	}

	// 5. Admin pages render + DB online backup works
	for _, p := range []string{"/admin-dashboard/", "/users/", "/rate-rules/", "/students/", "/system-status/", "/professor/"} {
		resp, _ = doGet(t, client, ts.URL+p, adminCookie)
		if resp.StatusCode != 200 {
			t.Fatalf("admin %s = %d, want 200", p, resp.StatusCode)
		}
	}
	resp, bStr := doGet(t, client, ts.URL+"/system-status/backup-db/", adminCookie)
	if resp.StatusCode != 200 || !strings.HasPrefix(bStr, "SQLite format 3\x00") {
		t.Fatalf("backup failed: status=%d len=%d", resp.StatusCode, len(bStr))
	}

	// 6. Monthly bills + Excel export verification
	resp, body = doGet(t, client, ts.URL+"/monthly-bills/?month=2026-09", profBCookie)
	if resp.StatusCode != 200 || !strings.Contains(body, "乙班学生") || !strings.Contains(body, "95.00") {
		t.Fatalf("monthly bills missing expected data: status=%d", resp.StatusCode)
	}
	exResp := doFormPost(t, client, ts.URL+"/monthly-bills/", profBCookie, url.Values{
		"csrfmiddlewaretoken": {profBCSRF},
		"month":               {"2026-09"},
	})
	exBytes, _ := io.ReadAll(exResp.Body)
	_ = exResp.Body.Close()
	xf, err := excelize.OpenReader(bytes.NewReader(exBytes))
	if err != nil {
		t.Fatalf("invalid monthly xlsx: %v", err)
	}
	defer xf.Close()
	stuCell, _ := xf.GetCellValue("月度学生账单汇总", "C2")
	if stuCell != "乙班学生" {
		t.Fatalf("monthly xlsx C2=%q, want 乙班学生", stuCell)
	}

	// 7. Duplicate disambiguation preview + bulk record + makeup + reschedule
	_, _, _ = service.CreateStudent(ctx, conn, "张伟", "13800001111")
	s2, _, _ := service.CreateStudent(ctx, conn, "张伟", "13900002222")
	prevResp := doFormPost(t, client, ts.URL+"/professor/attendance-preview/", profBCookie, url.Values{
		"csrfmiddlewaretoken": {profBCSRF},
		"course_id":           {fmt.Sprint(cBID)},
		"student_names":       {"张伟、黎想"},
	})
	var prevPayload struct {
		Count int `json:"count"`
		Items []struct {
			MatchState string `json:"match_state"`
		} `json:"items"`
	}
	_ = json.NewDecoder(prevResp.Body).Decode(&prevPayload)
	_ = prevResp.Body.Close()
	if prevPayload.Count != 2 || prevPayload.Items[0].MatchState != "ambiguous" || prevPayload.Items[1].MatchState != "new" {
		t.Fatalf("unexpected preview payload: %+v", prevPayload)
	}

	// Unconfirmed ambiguous bulk record should create 0 sessions
	var beforeCnt int
	_ = conn.QueryRow(`SELECT COUNT(*) FROM sessions WHERE course_id = ?`, cBID).Scan(&beforeCnt)
	_ = doFormPost(t, client, ts.URL+"/professor/", profBCookie, url.Values{
		"csrfmiddlewaretoken": {profBCSRF},
		"action":              {"bulk_record_attendance"},
		"course_id":           {fmt.Sprint(cBID)},
		"student_names":       {"张伟"},
		"attendance_time":     {"2026-09-12T08:30"},
		"status":              {"present"},
	})
	var afterFailCnt int
	_ = conn.QueryRow(`SELECT COUNT(*) FROM sessions WHERE course_id = ?`, cBID).Scan(&afterFailCnt)
	if afterFailCnt != beforeCnt {
		t.Fatal("ambiguous unconfirmed bulk record should not create session")
	}

	// Confirmed disambiguated bulk record (s2 regular + 黎想 trial -> ¥95.00)
	_ = doFormPost(t, client, ts.URL+"/professor/", profBCookie, url.Values{
		"csrfmiddlewaretoken": {profBCSRF},
		"action":              {"bulk_record_attendance"},
		"course_id":           {fmt.Sprint(cBID)},
		"student_names":       {"张伟、黎想"},
		"attendance_time":     {"2026-09-12T08:30"},
		"status":              {"present"},
		"preview_confirmed":   {"1"},
		"include_0":           {"1"},
		"resolved_id_0":       {fmt.Sprint(s2)},
		"include_1":           {"1"},
		"resolved_id_1":       {"new"},
		"is_trial_1":          {"1"},
	})
	var latestFee int64
	if err := conn.QueryRow(`SELECT sf.calculated_fee_cents FROM session_fees sf JOIN sessions s ON s.id=sf.session_id WHERE s.course_id=? ORDER BY s.session_number DESC LIMIT 1`, cBID).Scan(&latestFee); err != nil || latestFee != 9500 {
		t.Fatalf("expected latest session fee 9500, got %d err=%v", latestFee, err)
	}

	// 8. Admin password reset & self-service change password (policy >=8 + revoke other sessions)
	otherProfACookie, _ := loginCookie(t, conn, profAUserID)
	_ = doFormPost(t, client, ts.URL+"/users/", adminCookie, url.Values{
		"csrfmiddlewaretoken": {adminCSRF},
		"action":              {"reset_password"},
		"user_id":             {fmt.Sprint(profBUserID)},
		"new_password":        {"short7"},
	})
	if _, err := auth.Authenticate(ctx, conn, "prof_b", "short7"); err == nil {
		t.Fatal("admin reset password should reject <8 chars")
	}
	_ = doFormPost(t, client, ts.URL+"/users/", adminCookie, url.Values{
		"csrfmiddlewaretoken": {adminCSRF},
		"action":              {"reset_password"},
		"user_id":             {fmt.Sprint(profBUserID)},
		"new_password":        {"ResetPass#99"},
	})
	if _, err := auth.Authenticate(ctx, conn, "prof_b", "ResetPass#99"); err != nil {
		t.Fatalf("admin reset password failed: %v", err)
	}
	resp, _ = doGet(t, client, ts.URL+"/professor/", profBCookie)
	if resp.StatusCode != 302 {
		t.Fatalf("reset target old session should be invalidated, got %d", resp.StatusCode)
	}
	_ = doFormPost(t, client, ts.URL+"/change-password/", profACookie, url.Values{
		"csrfmiddlewaretoken": {profACSRF},
		"old_password":        {"pw"},
		"new_password1":       {"NewStrong#2026"},
		"new_password2":       {"NewStrong#2026"},
	})
	if _, err := auth.Authenticate(ctx, conn, "prof_a", "NewStrong#2026"); err != nil {
		t.Fatalf("self-service password change failed: %v", err)
	}
	if resp, _ = doGet(t, client, ts.URL+"/professor/", profACookie); resp.StatusCode != 200 {
		t.Fatalf("current session should stay alive after change-password, got %d", resp.StatusCode)
	}
	if resp, _ = doGet(t, client, ts.URL+"/professor/", otherProfACookie); resp.StatusCode != 302 {
		t.Fatalf("other device session should be revoked after change-password, got %d", resp.StatusCode)
	}

	// 9. Single-sided date filtering on /admin-dashboard/
	_, dBody := doGet(t, client, ts.URL+"/admin-dashboard/?start_date=2099-01-01", adminCookie)
	if !strings.Contains(dBody, "暂无匹配的课次记录") {
		t.Fatal("single-sided start_date filter did not take effect")
	}
	_, dBody2 := doGet(t, client, ts.URL+"/admin-dashboard/?end_date=2026-09-11", adminCookie)
	if !strings.Contains(dBody2, "2026-09-10") || strings.Contains(dBody2, "2026-09-12") {
		t.Fatal("single-sided end_date filter did not take effect")
	}
}
