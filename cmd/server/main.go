package main

import (
	"context"
	"flag"
	"fmt"
	"log"
	"net/http"
	"os"
	"os/signal"
	"sort"
	"syscall"
	"time"

	"snappy-attendance/internal/auth"
	"snappy-attendance/internal/config"
	"snappy-attendance/internal/db"
	"snappy-attendance/internal/migrate"
	"snappy-attendance/internal/model"
	"snappy-attendance/internal/web"
)

func main() {
	cfg := config.Load()

	dbFlag := flag.String("db", cfg.DBPath, "SQLite database path")
	addrFlag := flag.String("addr", cfg.Addr, "HTTP listen address")
	importDjango := flag.String("import-django", "", "Import data read-only from a Django db.sqlite3 and exit with reconciliation report")
	initAdmin := flag.Bool("ensure-admin", true, "Create default admin/admin123456 only when users table is empty")
	flag.Parse()

	cfg.DBPath = *dbFlag
	cfg.Addr = *addrFlag

	conn, err := db.Open(cfg.DBPath)
	if err != nil {
		log.Fatalf("open db failed: %v", err)
	}
	defer conn.Close()

	ctx := context.Background()
	if *importDjango != "" {
		rep, err := migrate.ImportFromDjango(ctx, *importDjango, conn)
		if err != nil {
			log.Fatalf("import django db failed: %v", err)
		}
		fmt.Println("=== Django -> Go 数据导入对账单 ===")
		keys := make([]string, 0, len(rep.Counts))
		for k := range rep.Counts {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		for _, k := range keys {
			c := rep.Counts[k]
			fmt.Printf("  %-24s Django=%-5d Go=%-5d\n", k, c[0], c[1])
		}
		fmt.Printf("  总费用对账: Django=¥%s  Go=¥%s  差额=¥%s\n",
			model.FormatYuan(rep.DjangoTotalCent),
			model.FormatYuan(rep.GoTotalCent),
			model.FormatYuan(rep.GoTotalCent-rep.DjangoTotalCent))
		if len(rep.SessionDiffs) > 0 {
			for _, d := range rep.SessionDiffs {
				fmt.Println("  DIFF:", d)
			}
			os.Exit(1)
		}
		fmt.Println("对账通过：金额差额 0 分。")
		return
	}

	if *initAdmin {
		var cnt int
		_ = conn.QueryRowContext(ctx, `SELECT COUNT(*) FROM users`).Scan(&cnt)
		if cnt == 0 {
			hashed, err := auth.HashPassword("admin123456")
			if err == nil {
				_, _ = conn.ExecContext(ctx, `
					INSERT INTO users (username, password, email, is_active, is_superuser)
					VALUES ('admin', ?, '', 1, 1)
				`, hashed)
				log.Println("Initialized default account: admin / admin123456 (please change password after login)")
			}
		}
	}

	srv, err := web.NewServer(cfg, conn)
	if err != nil {
		log.Fatalf("init web server failed: %v", err)
	}

	httpSrv := &http.Server{
		Addr:              cfg.Addr,
		Handler:           srv.Handler(),
		ReadHeaderTimeout: 10 * time.Second,
	}

	go func() {
		displayAddr := cfg.Addr
		if displayAddr != "" && displayAddr[0] == ':' {
			displayAddr = "127.0.0.1" + displayAddr
		}
		log.Printf("Snappy Attendance Go v2.0 (%s) listening on http://%s", cfg.AppMode, displayAddr)
		if err := httpSrv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
			log.Fatalf("listen error: %v", err)
		}
	}()

	quit := make(chan os.Signal, 1)
	signal.Notify(quit, syscall.SIGINT, syscall.SIGTERM)
	<-quit

	shutCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	_ = httpSrv.Shutdown(shutCtx)
	log.Println("Server stopped gracefully.")
}
