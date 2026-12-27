package auth

import (
	"crypto/rand"
	"fmt"
	"math/big"
	"strings"
	"sync"
	"time"
)

const captchaAlphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
const captchaTTL = 5 * time.Minute

type captchaEntry struct {
	answer    string
	expiresAt time.Time
}

type CaptchaStore struct {
	mu      sync.Mutex
	entries map[string]captchaEntry
}

func NewCaptchaStore() *CaptchaStore {
	return &CaptchaStore{entries: make(map[string]captchaEntry)}
}

func (c *CaptchaStore) Generate() (hashkey, code string) {
	key, _ := RandomToken(12)
	var b strings.Builder
	for i := 0; i < 4; i++ {
		n, _ := rand.Int(rand.Reader, big.NewInt(int64(len(captchaAlphabet))))
		b.WriteByte(captchaAlphabet[n.Int64()])
	}
	code = b.String()

	now := time.Now()
	c.mu.Lock()
	for k, v := range c.entries {
		if now.After(v.expiresAt) {
			delete(c.entries, k)
		}
	}
	c.entries[key] = captchaEntry{
		answer:    strings.ToLower(code),
		expiresAt: now.Add(captchaTTL),
	}
	c.mu.Unlock()
	return key, code
}

// Verify checks and immediately deletes the captcha to guarantee one-time use.
func (c *CaptchaStore) Verify(hashkey, input string) bool {
	if hashkey == "" || strings.TrimSpace(input) == "" {
		return false
	}
	c.mu.Lock()
	entry, ok := c.entries[hashkey]
	if ok {
		delete(c.entries, hashkey)
	}
	c.mu.Unlock()
	if !ok || time.Now().After(entry.expiresAt) {
		return false
	}
	return strings.EqualFold(entry.answer, strings.TrimSpace(input))
}

func (c *CaptchaStore) RenderSVG(hashkey string) ([]byte, bool) {
	c.mu.Lock()
	entry, ok := c.entries[hashkey]
	c.mu.Unlock()
	if !ok || time.Now().After(entry.expiresAt) {
		return nil, false
	}
	code := strings.ToUpper(entry.answer)
	var svg strings.Builder
	svg.WriteString(`<svg xmlns="http://www.w3.org/2000/svg" width="110" height="44" viewBox="0 0 110 44">`)
	svg.WriteString(`<rect width="110" height="44" rx="8" fill="#f3eee6" stroke="#d8cfc2"/>`)
	colors := []string{"#2c4a6b", "#1f6f5b", "#9b4d2b", "#4b3f72"}
	for i := 0; i < 3; i++ {
		x1, _ := rand.Int(rand.Reader, big.NewInt(110))
		y1, _ := rand.Int(rand.Reader, big.NewInt(44))
		x2, _ := rand.Int(rand.Reader, big.NewInt(110))
		y2, _ := rand.Int(rand.Reader, big.NewInt(44))
		fmt.Fprintf(&svg, `<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="#c8beae" stroke-width="1.2"/>`, x1, y1, x2, y2)
	}
	for i := 0; i < len(code); i++ {
		degBig, _ := rand.Int(rand.Reader, big.NewInt(24))
		deg := degBig.Int64() - 12
		x := 16 + i*23
		y := 29 + (i%2)*2 - 1
		fmt.Fprintf(&svg, `<text x="%d" y="%d" font-family="Consolas,monospace" font-size="22" font-weight="700" fill="%s" transform="rotate(%d %d %d)">%c</text>`,
			x, y, colors[i%len(colors)], deg, x+6, y-6, code[i])
	}
	svg.WriteString(`</svg>`)
	return []byte(svg.String()), true
}
