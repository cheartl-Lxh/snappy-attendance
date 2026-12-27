package web

import (
	"errors"
	"net/http"
	"strings"
	"time"

	"snappy-attendance/internal/auth"
)

func (s *Server) handleHome(w http.ResponseWriter, r *http.Request) {
	su := s.currentUser(r)
	s.render(w, r, "main.html", "home", su, nil)
}

func (s *Server) handleHealthCheck(w http.ResponseWriter, r *http.Request) {
	s.writeJSON(w, http.StatusOK, map[string]any{
		"status":    "healthy",
		"timestamp": time.Now().Unix(),
		"message":   "服务器运行正常",
	})
}

func (s *Server) handleLoginPage(w http.ResponseWriter, r *http.Request) {
	su := s.currentUser(r)
	key, _ := s.captcha.Generate()
	s.render(w, r, "login.html", "", su, map[string]any{
		"CaptchaKey": key,
		"CaptchaURL": "/captcha/image/" + key,
		"Next":       r.URL.Query().Get("next"),
	})
}

func (s *Server) handleRefreshCaptcha(w http.ResponseWriter, r *http.Request) {
	key, _ := s.captcha.Generate()
	s.writeJSON(w, http.StatusOK, map[string]string{
		"hashkey":   key,
		"image_url": "/captcha/image/" + key,
	})
}

func (s *Server) handleCaptchaImage(w http.ResponseWriter, r *http.Request) {
	key := r.PathValue("key")
	svg, ok := s.captcha.RenderSVG(key)
	if !ok {
		http.NotFound(w, r)
		return
	}
	w.Header().Set("Content-Type", "image/svg+xml; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	_, _ = w.Write(svg)
}

func (s *Server) handleUserAuth(w http.ResponseWriter, r *http.Request) {
	if !s.verifyCSRF(r, nil) {
		key, _ := s.captcha.Generate()
		s.render(w, r, "login.html", "", nil, map[string]any{
			"ErrorMsg":   "页面已过期，请重新登录",
			"CaptchaKey": key,
			"CaptchaURL": "/captcha/image/" + key,
		})
		return
	}

	username := strings.TrimSpace(r.FormValue("username"))
	password := r.FormValue("password")
	captchaStr := r.FormValue("captcha")
	hashkey := r.FormValue("hashkey")
	nextURL := strings.TrimSpace(r.FormValue("next"))

	if !s.captcha.Verify(hashkey, captchaStr) {
		key, _ := s.captcha.Generate()
		s.render(w, r, "login.html", "", nil, map[string]any{
			"ErrorMsg":   "验证码错误或已过期，请重新输入",
			"Username":   username,
			"Next":       nextURL,
			"CaptchaKey": key,
			"CaptchaURL": "/captcha/image/" + key,
		})
		return
	}

	user, err := auth.Authenticate(r.Context(), s.db, username, password)
	if err != nil {
		msg := "用户名或密码错误"
		if errors.Is(err, auth.ErrDisabledUser) {
			msg = "该账号已被管理员停用，请联系管理员重新启用"
		}
		key, _ := s.captcha.Generate()
		s.render(w, r, "login.html", "", nil, map[string]any{
			"ErrorMsg":   msg,
			"Username":   username,
			"Next":       nextURL,
			"CaptchaKey": key,
			"CaptchaURL": "/captcha/image/" + key,
		})
		return
	}

	tok, _, err := auth.CreateSession(r.Context(), s.db, user.ID)
	if err != nil {
		http.Error(w, "创建会话失败", http.StatusInternalServerError)
		return
	}
	auth.SetSessionCookie(w, tok, s.cfg.SecureCookies)
	if nextURL != "" && strings.HasPrefix(nextURL, "/") && !strings.HasPrefix(nextURL, "//") {
		http.Redirect(w, r, nextURL, http.StatusFound)
		return
	}
	http.Redirect(w, r, "/", http.StatusFound)
}

func (s *Server) handleLogout(w http.ResponseWriter, r *http.Request) {
	if c, err := r.Cookie(auth.SessionCookieName); err == nil {
		auth.DeleteSession(r.Context(), s.db, c.Value)
	}
	auth.ClearSessionCookie(w, s.cfg.SecureCookies)
	http.Redirect(w, r, "/login/", http.StatusFound)
}

func (s *Server) handleChangePasswordGet(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	s.render(w, r, "change_password.html", "", su, nil)
}

func (s *Server) handleChangePasswordPost(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	oldPw := r.FormValue("old_password")
	new1 := r.FormValue("new_password1")
	new2 := r.FormValue("new_password2")

	var errMsg string
	if ok, _ := auth.VerifyPassword(su.User.Password, oldPw); !ok {
		errMsg = "当前密码不正确"
	} else if len(new1) < 8 {
		errMsg = "新密码长度至少需要 8 个字符"
	} else if new1 != new2 {
		errMsg = "两次输入的新密码不一致"
	} else if strings.EqualFold(new1, su.User.Username) {
		errMsg = "新密码不能与用户名相同"
	}

	if errMsg != "" {
		s.render(w, r, "change_password.html", "", su, map[string]any{"ErrorMsg": errMsg})
		return
	}

	hashed, err := auth.HashPassword(new1)
	if err != nil {
		http.Error(w, "密码加密失败", http.StatusInternalServerError)
		return
	}
	if _, err := s.db.ExecContext(r.Context(), `UPDATE users SET password = ? WHERE id = ?`, hashed, su.User.ID); err != nil {
		http.Error(w, "更新密码失败", http.StatusInternalServerError)
		return
	}
	_, _ = s.db.ExecContext(r.Context(), `DELETE FROM app_sessions WHERE user_id = ? AND token != ?`, su.User.ID, su.SessionTok)
	s.redirectFlash(w, r, "/", "success", "密码已更新！其他设备会话已下线，请使用新密码登录。")
}

func (s *Server) handleRegisterGet(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	s.render(w, r, "auth_register.html", "users", su, nil)
}

func (s *Server) handleRegisterPost(w http.ResponseWriter, r *http.Request, su *auth.SessionUser) {
	username := strings.TrimSpace(r.FormValue("username"))
	displayName := strings.TrimSpace(r.FormValue("display_name"))
	email := strings.TrimSpace(r.FormValue("email"))
	roleType := r.FormValue("role_type")
	pw1 := r.FormValue("password")
	pw2 := r.FormValue("password2")
	if displayName == "" {
		displayName = username
	}
	if username == "" || pw1 == "" {
		s.render(w, r, "auth_register.html", "users", su, map[string]any{"ErrorMsg": "用户名和密码不能为空！", "Username": username, "Email": email})
		return
	}
	if pw1 != pw2 {
		s.render(w, r, "auth_register.html", "users", su, map[string]any{"ErrorMsg": "两次密码不一致，请重新输入！", "Username": username, "Email": email})
		return
	}
	hashed, err := auth.HashPassword(pw1)
	if err != nil {
		http.Error(w, "加密失败", http.StatusInternalServerError)
		return
	}
	isSuper := 0
	if roleType == "admin" {
		isSuper = 1
	}
	res, err := s.db.ExecContext(r.Context(), `
		INSERT INTO users (username, password, email, is_active, is_superuser) VALUES (?, ?, ?, 1, ?)
	`, username, hashed, email, isSuper)
	if err != nil {
		s.render(w, r, "auth_register.html", "users", su, map[string]any{"ErrorMsg": "用户名已经存在，请重新输入！", "Username": username, "Email": email})
		return
	}
	uid, _ := res.LastInsertId()
	if roleType != "admin" && len([]rune(displayName)) >= 2 {
		_, _ = s.db.ExecContext(r.Context(), `INSERT OR IGNORE INTO professors (user_id, name) VALUES (?, ?)`, uid, displayName)
	}
	s.redirectFlash(w, r, "/users/", "success", "已创建账号 "+username)
}
