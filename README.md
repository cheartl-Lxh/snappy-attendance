# Snappy Attendance（学生签到自动计费系统）

面向教培/辅导机构的**学生签到与按班定档自动计费系统**，基于 Django 4.2.7 构建，支持**本地免配置安装使用**（教师可双击脚本或打包成 `.exe` 离线运行）与**云端 Docker 一键部署**（单机构内部使用，管理员统一开通教师账号与分配课程权限）。

## 核心功能

### 1. 计费口径（一节课独立按定档人数计价）
- **一节课一个单价**：每节课按本节实际人数（或请假较多时手动指定的「原班定档人数」）独立匹配单价档位（`元/人/节`），不因个别学生请假/缺席而提高他人单价。
- **仅签到计费**：`已签到 / 迟到` 按本节单价计费；`缺席 / 请假` 记 0 元；无人签到则本节总费用为 0 元。
- **试听免费**：试听学生保留签到记录，不计入正式定档人数、不影响档位，费用为 0 元。
- **插班 / 退班不追溯**：调整学生报名状态从**下一节课**起生效，已上过课次的快照单价保持不变。
- **补录重算**：向已有课次补录遗漏学生时，沿用该节课已定单价重算总费用。
- **价格调整带生效日期**：支持新增、编辑、删除人数档位单价及生效时间段，调价不影响历史课次。

### 2. 粘贴名单录入与预览确认
- 粘贴一节课学生名单，自动识别**换行、空格、英文逗号 `,`、中文逗号 `，`、顿号 `、`** 等分隔符。
- 支持**预览确认**：高亮提示重名学生（可下拉选择具体学生或新建同名档案）、自动列出新学生与试听勾选。

### 3. 月度账单与 Excel 导出
- **月度学生账单汇总**（`/monthly-bills/`）：按月份、课程、学生查询应收总额与逐次明细。
- **纯 `openpyxl` 导出**（无需 `pandas`/`numpy`）：支持导出综合报表、单节签到表、个人明细与月度账单。

### 4. 权限隔离（单机构内部模式）
- 关闭公开自助注册，仅**超级管理员**可在「账号与课程管理」开通教师账号与分配授课课程。
- 教师仅可操作和导出自己名下的课程数据，越权访问返回 `403`。

---

## 快速使用

### 方式 A：本地运行（Windows 教师 / 开发者）
1. 直接双击根目录的 **`启动本地服务.bat`**（会自动检测/创建 `venv`、安装依赖、执行数据库迁移、首次空库初始化管理员 `admin` / `admin123456`，并自动打开浏览器访问 `http://127.0.0.1:8000`）。
2. 开发者命令行启动：
   ```bash
   venv\Scripts\python.exe mysite\run_app.py
   ```
   或使用 Django 开发服务器：
   ```bash
   venv\Scripts\python.exe mysite\manage.py runserver
   ```

### 方式 B：打包为 Windows 独立可执行文件（给普通老师双击即用）
直接双击根目录的 **`打包桌面版.bat`**，或在命令行运行：
```bash
venv\Scripts\python.exe build_windows_exe.py
```
打包完成后，将 `dist\SnappyAttendance\` 目录发给老师，双击 `SnappyAttendance.exe` 即可离线使用，数据库自动保存在同级 `data\db.sqlite3`。

### 方式 C：云端 Docker 部署
1. 复制环境变量模板并修改密钥与域名：
   ```bash
   cp .env.example .env
   ```
2. 启动容器：
   ```bash
   docker compose up -d --build
   ```
3. 创建管理员（若未通过环境变量自动初始化）：
   ```bash
   docker compose exec web python manage.py createsuperuser
   ```
4. 健康检查接口：`GET /api/health/`

---

## 运行测试

```bash
venv\Scripts\python.exe mysite\manage.py test home
```

## 项目结构

```text
snappy-attendance/
├── mysite/
│   ├── home/                  # 核心业务应用（模型、视图、纯函数计费引擎、纯 openpyxl 导出、模板与本地静态资源）
│   ├── mysite/                # Django 配置（支持 local SQLite 与 cloud MySQL/PostgreSQL/SQLite 双模式）
│   ├── manage.py
│   ├── run_app.py             # 本地/桌面统一启动入口（Waitress + 自动迁移 + 自动开浏览器）
│   └── requirements.txt
├── 启动本地服务.bat            # Windows 相对路径一键启动脚本
├── build_windows_exe.py       # PyInstaller 桌面版打包脚本
├── Dockerfile                 # 云端容器镜像构建
├── docker-compose.yml         # 云端一键编排
└── .env.example               # 环境变量模板
```
