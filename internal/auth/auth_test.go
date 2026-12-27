package auth

import (
	"crypto/sha256"
	"encoding/base64"
	"strings"
	"testing"

	"golang.org/x/crypto/pbkdf2"
)

func TestVerifyDjangoPBKDF2AndCaptchaOneTime(t *testing.T) {
	salt := "mysalt123"
	iter := 600000
	dk := pbkdf2.Key([]byte("admin123456"), []byte(salt), iter, sha256.Size, sha256.New)
	djHash := "pbkdf2_sha256$600000$" + salt + "$" + base64.StdEncoding.EncodeToString(dk)

	ok, rehash := VerifyPassword(djHash, "admin123456")
	if !ok || !rehash {
		t.Fatalf("expected django hash match + rehash, got ok=%v rehash=%v", ok, rehash)
	}
	if ok, _ := VerifyPassword(djHash, "wrong"); ok {
		t.Fatal("expected mismatch for wrong password")
	}

	bHash, err := HashPassword("NewPass#2026")
	if err != nil {
		t.Fatal(err)
	}
	if ok, rehash := VerifyPassword(bHash, "NewPass#2026"); !ok || rehash {
		t.Fatalf("expected bcrypt match without rehash, got ok=%v rehash=%v", ok, rehash)
	}

	cs := NewCaptchaStore()
	key, code := cs.Generate()
	svg, exists := cs.RenderSVG(key)
	if !exists || !strings.Contains(string(svg), "<svg") {
		t.Fatal("expected valid svg captcha")
	}
	if !cs.Verify(key, strings.ToLower(code)) {
		t.Fatal("expected captcha first verify to succeed")
	}
	if cs.Verify(key, code) {
		t.Fatal("expected captcha replay to fail")
	}
}
