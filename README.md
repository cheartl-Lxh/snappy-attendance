# Snappy Attendance（Go v2.0）

学生签到计费管理系统 Go 语言重构版，纯 Go 零 CGO 单文件部署（SQLite + Excel 导出 + 静态资源 `//go:embed` 内嵌）。

> **双版本说明**：旧版 Django 4.2.7 完整冻结在 Git Tag `v1.0.0-django`、维护分支 `legacy/django` 与原 `main` 分支（待 v2.0 验收通过后再合并）。

## 快速启动

```powershell
# 编译单文件可执行程序
go build -trimpath -ldflags="-s -w" -o snappy-attendance.exe ./cmd/server

# 直接运行（默认端口 8080，数据保存在 data/snappy.db）
.\snappy-attendance.exe
```

也可直接双击 `启动本地服务.bat`。首次启动且用户表为空时自动初始化 `admin / admin123456`（登录后请立即通过右上角「改密」修改密码）。

## 从 Django 旧库迁移数据（只读安全导入）

```powershell
.\snappy-attendance.exe --import-django "E:\github_xiangmu\snappy-attendance\mysite\db.sqlite3" --db "data\snappy.db"
```

- 源 Django 数据库以 **SQLite 只读模式（`mode=ro`）** 打开，绝不会改动旧库。
- 保留 `auth_user` 的 `pbkdf2_sha256` 密码哈希，**原有账号免重置直接登录**（首次登录成功后自动升级为 `bcrypt`）。
- 自动跳过历史废弃表（`social_auth_*`、`taggit_*`），并打印**行数 + 逐课次金额对账单**（差额必须为 `¥0.00`）。

## 运行测试

```powershell
go test -v ./...
```

## Docker 部署

```bash
docker compose up -d --build
```

默认监听 `8080` 端口，数据持久化在 Docker Volume `snappy_go_data`（`/app/data`）。

## 常用环境变量

| 变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `APP_MODE` | `local` | 运行模式（`local` / `cloud`） |
| `PORT` | `8080` | HTTP 监听端口 |
| `SNAPPY_DATA_DIR` | `data` | SQLite 数据目录 |
| `DB_PATH` | `data/snappy.db` | 指定 SQLite 文件路径 |
| `SESSION_COOKIE_SECURE` | `false` | HTTPS 部署时设为 `true` |
| `APP_NAME` | `学生签到计费管理系统` | 站点显示名称 |
