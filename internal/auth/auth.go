package auth

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"database/sql"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"net/http"
	"strconv"
	"strings"
	"time"

	"golang.org/x/crypto/bcrypt"
	"golang.org/x/crypto/pbkdf2"

	"snappy-attendance/internal/model"
)

const (
	SessionCookieName = "sa_session"
	SessionTTL        = 14 * 24 * time.Hour
)

type SessionUser struct {
	User        model.User
	ProfessorID int64 // 0 if not linked to professor
	ProfName    string
	CSRFToken   string
	SessionTok  string
}

func (su *SessionUser) Role() string {
	if su == nil {
		return "user"
	}
	if su.User.IsSuperuser {
		return "admin"
	}
	if su.ProfessorID > 0 {
		return "professor"
	}
	return "user"
}

func (su *SessionUser) IsAdmin() bool {
	return su != nil && su.User.IsSuperuser
}

func (su *SessionUser) IsStaffOrProf() bool {
	return su != nil && (su.User.IsSuperuser || su.ProfessorID > 0)
}

func HashPassword(plain string) (string, error) {
	b, err := bcrypt.GenerateFromPassword([]byte(plain), bcrypt.DefaultCost)
	return string(b), err
}

// VerifyPassword verifies bcrypt hashes and Django pbkdf2_sha256 hashes.
// needsRehash is true when a legacy Django hash matched so caller can upgrade to bcrypt.
func VerifyPassword(storedHash, plain string) (ok bool, needsRehash bool) {
	if strings.HasPrefix(storedHash, "$2a$") || strings.HasPrefix(storedHash, "$2b$") || strings.HasPrefix(storedHash, "$2y$") {
		return bcrypt.CompareHashAndPassword([]byte(storedHash), []byte(plain)) == nil, false
	}
	if strings.HasPrefix(storedHash, "pbkdf2_sha256$") {
		parts := strings.Split(storedHash, "$")
		if len(parts) != 4 {
			return false, false
		}
		iter, err := strconv.Atoi(parts[1])
		if err != nil || iter <= 0 {
			return false, false
		}
		salt := parts[2]
		wantB64 := parts[3]
		dk := pbkdf2.Key([]byte(plain), []byte(salt), iter, sha256.Size, sha256.New)
		gotB64 := base64.StdEncoding.EncodeToString(dk)
		if subtle.ConstantTimeCompare([]byte(gotB64), []byte(wantB64)) == 1 {
			return true, true
		}
	}
	return false, false
}

func RandomToken(numBytes int) (string, error) {
	b := make([]byte, numBytes)
	if _, err := rand.Read(b); err != nil {
		return "", err
	}
	return hex.EncodeToString(b), nil
}

func CreateSession(ctx context.Context, conn *sql.DB, userID int64) (tok, csrf string, err error) {
	tok, err = RandomToken(32)
	if err != nil {
		return "", "", err
	}
	csrf, err = RandomToken(16)
	if err != nil {
		return "", "", err
	}
	now := time.Now().Unix()
	exp := time.Now().Add(SessionTTL).Unix()
	_, err = conn.ExecContext(ctx, `
		INSERT INTO app_sessions (token, user_id, csrf_token, expires_at, created_at)
		VALUES (?, ?, ?, ?, ?)
	`, tok, userID, csrf, exp, now)
	if err != nil {
		return "", "", err
	}
	// Best-effort cleanup of expired sessions.
	_, _ = conn.ExecContext(ctx, `DELETE FROM app_sessions WHERE expires_at < ?`, now)
	return tok, csrf, nil
}

func DeleteSession(ctx context.Context, conn *sql.DB, tok string) {
	if tok == "" {
		return
	}
	_, _ = conn.ExecContext(ctx, `DELETE FROM app_sessions WHERE token = ?`, tok)
}

func GetSessionUser(ctx context.Context, conn *sql.DB, r *http.Request) *SessionUser {
	c, err := r.Cookie(SessionCookieName)
	if err != nil || c.Value == "" {
		return nil
	}
	now := time.Now().Unix()
	var su SessionUser
	var isActive, isSuper int
	var profID sql.NullInt64
	var profName sql.NullString
	err = conn.QueryRowContext(ctx, `
		SELECT u.id, u.username, u.password, u.email, u.is_active, u.is_superuser,
		       s.csrf_token, s.token, p.id, p.name
		FROM app_sessions s
		JOIN users u ON u.id = s.user_id
		LEFT JOIN professors p ON p.user_id = u.id
		WHERE s.token = ? AND s.expires_at > ?
	`, c.Value, now).Scan(
		&su.User.ID, &su.User.Username, &su.User.Password, &su.User.Email,
		&isActive, &isSuper, &su.CSRFToken, &su.SessionTok, &profID, &profName,
	)
	if err != nil || isActive == 0 {
		return nil
	}
	su.User.IsActive = true
	su.User.IsSuperuser = isSuper != 0
	if profID.Valid {
		su.ProfessorID = profID.Int64
		su.ProfName = profName.String
	}
	return &su
}

func SetSessionCookie(w http.ResponseWriter, token string, secure bool) {
	http.SetCookie(w, &http.Cookie{
		Name:     SessionCookieName,
		Value:    token,
		Path:     "/",
		HttpOnly: true,
		SameSite: http.SameSiteLaxMode,
		Secure:   secure,
		MaxAge:   int(SessionTTL.Seconds()),
	})
}

func ClearSessionCookie(w http.ResponseWriter, secure bool) {
	http.SetCookie(w, &http.Cookie{
		Name:     SessionCookieName,
		Value:    "",
		Path:     "/",
		HttpOnly: true,
		SameSite: http.SameSiteLaxMode,
		Secure:   secure,
		MaxAge:   -1,
	})
}

var ErrDisabledUser = errors.New("disabled")
var ErrInvalidCreds = errors.New("invalid credentials")

func Authenticate(ctx context.Context, conn *sql.DB, username, password string) (*model.User, error) {
	var u model.User
	var isActive, isSuper int
	err := conn.QueryRowContext(ctx, `
		SELECT id, username, password, email, is_active, is_superuser
		FROM users WHERE username = ?
	`, username).Scan(&u.ID, &u.Username, &u.Password, &u.Email, &isActive, &isSuper)
	if err != nil {
		return nil, ErrInvalidCreds
	}
	ok, needsRehash := VerifyPassword(u.Password, password)
	if !ok {
		return nil, ErrInvalidCreds
	}
	if isActive == 0 {
		return nil, ErrDisabledUser
	}
	u.IsActive = true
	u.IsSuperuser = isSuper != 0
	if needsRehash {
		if newHash, err := HashPassword(password); err == nil {
			_, _ = conn.ExecContext(ctx, `UPDATE users SET password = ? WHERE id = ?`, newHash, u.ID)
			u.Password = newHash
		}
	}
	return &u, nil
}
