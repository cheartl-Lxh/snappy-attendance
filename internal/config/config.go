package config

import (
	"bufio"
	"os"
	"path/filepath"
	"strings"
)

type Config struct {
	AppMode       string
	AppName       string
	DataDir       string
	DBPath        string
	Addr          string
	SecureCookies bool
	TrustProxy    bool
}

func Load() Config {
	loadDotEnv(".env")
	appMode := strings.ToLower(strings.TrimSpace(getenv("APP_MODE", "local")))
	dataDir := getenv("SNAPPY_DATA_DIR", "data")
	_ = os.MkdirAll(dataDir, 0o755)

	dbPath := getenv("DB_PATH", filepath.Join(dataDir, "snappy.db"))
	port := getenv("PORT", "8080")
	addr := getenv("ADDR", ":"+port)

	return Config{
		AppMode:       appMode,
		AppName:       getenv("APP_NAME", "学生签到计费管理系统"),
		DataDir:       dataDir,
		DBPath:        dbPath,
		Addr:          addr,
		SecureCookies: strings.EqualFold(os.Getenv("SESSION_COOKIE_SECURE"), "true"),
		TrustProxy:    strings.EqualFold(os.Getenv("USE_X_FORWARDED_PROTO"), "true"),
	}
}

func getenv(key, fallback string) string {
	if v := strings.TrimSpace(os.Getenv(key)); v != "" {
		return v
	}
	return fallback
}

func loadDotEnv(path string) {
	f, err := os.Open(path)
	if err != nil {
		return
	}
	defer f.Close()

	scanner := bufio.NewScanner(f)
	for scanner.Scan() {
		line := strings.TrimSpace(scanner.Text())
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		k, v, ok := strings.Cut(line, "=")
		if !ok {
			continue
		}
		k = strings.TrimSpace(k)
		v = strings.Trim(strings.TrimSpace(v), `"'`)
		if k != "" && os.Getenv(k) == "" {
			_ = os.Setenv(k, v)
		}
	}
}
