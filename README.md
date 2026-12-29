# Tesla Pulse · 特斯拉私有数据中心

面向个人车主的轻量级、单容器自部署特斯拉车辆数据分析与防唤醒采集平台。  
基于 **FastAPI + SQLite (WAL) + 原生前端 / PWA**，零外部数据库依赖，开箱即可在群晖 NAS、飞牛 fnOS 或任意 Linux 主机上稳定运行。

---

## 核心亮点

- **单容器轻量替代多容器方案**：一个容器内置 Web 看板、数据分析 API、防唤醒采集器与定时安全热备，无需部署 PostgreSQL、Grafana 与 Mosquitto。
- **SQLite 本地透明数据中心**：数据保存在挂载目录的单个 `tesla_pulse.db` 文件中，支持预聚合热力图索引、表结构体积一览、流式导出，以及内置 **SQLite Online Backup API 每日自动安全热备份 + 旧快照自动轮换**（避免直接硬拷贝 WAL 库造成损坏）。
- **防唤醒低功耗采集引擎**：严格遵守防唤醒状态机（`offline`/`asleep` 仅走非唤醒轻检接口，怠速静默期暂停 `vehicle_data`），默认关闭采集，确保不会误唤醒爱车或消耗停放续航。
- **中文驾驶舱与深度分析**：
  - **车辆总览**：Apple / Tesla Bento 驾驶舱，实时/最近状态、SOC、续航、车内外温控、四轮胎压、今日/本月里程增量、本箱电实跑与动态驻车/充电/行驶监测。
  - **行程与足迹**：行程筛选与详情轨迹（支持高德 JS API 2.0 / Mapbox / Leaflet）、一箱电实跑周期、统一时间线、全量足迹热力图（DPR 像素级对齐，兼容 Windows 非整数缩放）。
  - **充电与账单**：快慢充统计、电量加权充电效率与损耗、地理围栏（支持固定电价与跨午夜分时电价 TOU）、手动改价锁定、油电花费对比。
  - **电池健康与全季能耗**：LFP / NMC 满充表显续航趋势（可切换过滤 `<0°C` 低温样本）、全温区能耗与达成率、速度区间电耗、动能回收节能率与回收时长占比双口径统计。
  - **休眠与掉电审计**：休眠健康评分、状态时间轴、6 大停放掉电归因、前置零掉电静置剥离、低温锁电回温释放闭环追踪、一键生成诊断简报。
  - **用车年报 / 月报与 OTA**：年度/月度总结海报（支持一键导出 PNG）、OTA 更新时间线与发布说明。
- **支持 TeslaMate 历史备份无损导入**：内置流式导入器，可直接读取 TeslaMate PostgreSQL `.sql` / `.sql.gz` 备份（跳过 `tokens` 等敏感表，复用原库 `addresses` 不刷外部逆地理 API），零门槛无缝迁移。
- **多端 PWA 与 Web Push 实时通知**：适配 PC、iPad 与 iPhone 竖屏；配置 HTTPS 后支持安装到手机主屏幕，并基于标准 RFC 8291 + VAPID 实现原生锁屏推送通知（异常告警、唤醒/休眠、充完电等）。
- **多账号与权限控制**：支持管理员与只读家庭成员（`viewer`）账号分离，保护采集器与系统配置安全。

---

## 界面预览

> 🚧 截图占位区：作者后续将补充打码脱敏后的多端界面预览图。

| 车辆总览（PC / 手机） | 休眠与掉电审计 | 电池健康与全季能耗 | 年度用车报告海报 |
| :---: | :---: | :---: | :---: |
| _待补充截图_ | _待补充截图_ | _待补充截图_ | _待补充截图_ |

---

## NAS 快速部署指南

本项目提供 **`linux/amd64` 与 `linux/arm64` 双架构镜像**：`ghcr.io/yangou003/tesla-pulse:latest`。

### 方式一：通用 Docker Compose（推荐）

1. 创建项目目录并下载配置模板：
   ```bash
   mkdir -p tesla-pulse/data && cd tesla-pulse
   curl -fsSL https://raw.githubusercontent.com/yangou003/tesla-pulse/main/docker-compose.yml -o docker-compose.yml
   curl -fsSL https://raw.githubusercontent.com/yangou003/tesla-pulse/main/.env.example -o .env
   chmod 600 .env
   ```
2. 编辑 `.env`，至少修改以下必填项：
   - `AUTH_USERNAME`：管理员登录用户名
   - `AUTH_PASSWORD`：管理员强密码
   - `JWT_SECRET`：随机签名密钥（可用 `openssl rand -hex 32` 生成）
   - `PUID` / `PGID`：宿主机用户/组 ID（Linux / 飞牛常见 `1000:1000`，群晖管理员常见 `1026:100`）
3. 启动容器：
   ```bash
   docker compose up -d
   ```
4. 浏览器访问 `http://<你的NAS-IP>:8090`，使用你在 `.env` 中设置的账号密码登录。

### 方式二：群晖 Synology（Container Manager）

1. 在 File Station 中创建目录，例如 `/volume1/docker/tesla-pulse`，并在其下建一个 `data` 子文件夹。
2. 将本仓库的 `docker-compose.yml` 与 `.env.example`（重命名为 `.env`）放入该目录，修改 `.env` 中的密码、`JWT_SECRET` 以及 `PUID=1026`、`PGID=100`（可通过 SSH 执行 `id` 确认）。
3. 打开 **Container Manager → 项目 → 新增**，路径选择刚创建的目录，系统会自动识别 `docker-compose.yml`，点击构建并启动即可。

### 方式三：飞牛 fnOS

1. 在文件管理中新建 `/docker/tesla-pulse/data` 目录。
2. 打开 **Docker → Compose → 新增项目**，粘贴 `docker-compose.yml` 内容，并提前在同一目录上传已修改好的 `.env` 文件（`PUID`/`PGID` 一般保持 `1000:1000`）。
3. 启动项目后访问 `http://<fnOS-IP>:8090`。

---

## 首次使用与安全建议

1. **配置地图（可选）**：进入「采集与设置 → 凭证、密钥与账号安全」，可填入高德地图 JS API Key + 安全密钥（国内推荐）、Web 服务逆地理 Key，或 Mapbox Token；不配置时也会自动降级到 Leaflet 底图。
2. **导入 TeslaMate 历史数据（可选）**：进入「采集与设置 → SQLite 数据中心」，上传或填入挂载目录内的 `.sql.gz` 备份路径即可流式导入（不会修改你的原 TeslaMate 数据）。
3. **开启实时采集**：`COLLECTOR_DEFAULT_ENABLED` 默认设为 `false`。确认一切就绪后，使用开源工具获取 Tesla `Refresh Token`，在「采集与设置」中填入（加密存储于本地 SQLite）并手动开启采集开关。
4. **外网访问与手机推送**：若需在手机上使用 PWA 主屏幕全屏与 Web Push 锁屏推送，请通过反向代理（如 Lucky、Nginx Proxy Manager、Caddy）为其配置 **HTTPS 域名证书**。
5. **自动安全热备份**：系统默认每天 `01:30`（北京时间）执行一次 SQLite Online Backup API 热备并经 `PRAGMA quick_check` 校验，仅自动清理旧的 `auto_tesla_pulse_*.db` 快照（默认保留 2 份），手动快照永久保留。你可以配合 NAS 在 `02:00` 之后同步 `data/backups/` 目录实现多份容灾。

---

## 环境变量说明

| 变量名 | 必填 | 默认值 | 说明 |
| :--- | :---: | :--- | :--- |
| `APP_PORT` | 否 | `8090` | Web 服务监听端口 |
| `DB_PATH` | 否 | `/data/tesla_pulse.db` | 容器内 SQLite 数据库路径 |
| `TIMEZONE` | 否 | `Asia/Shanghai` | 默认时区 |
| `PUID` / `PGID` | 否 | `1000` / `1000` | 宿主机文件权限映射 UID/GID |
| `AUTH_USERNAME` | **是** | `admin` | 初始管理员用户名 |
| `AUTH_PASSWORD` | **是** | 空 | 初始管理员密码（务必改为强密码） |
| `JWT_SECRET` | **是** | 空 | JWT 签名密钥（建议 32 位以上随机字符串） |
| `ENCRYPTION_KEY` | 否 | 空 | Fernet 加密密钥（留空自动生成 `/data/.secret_key`） |
| `COLLECTOR_DEFAULT_ENABLED` | 否 | `false` | 首次启动是否默认开启采集 |
| `VAPID_SUBJECT` | 否 | 空 | Web Push 联系邮箱或 HTTPS 域名 |

---

## 本地开发与测试

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python3 -m unittest discover -s tests -p "test_*.py"
```

---

## 隐私与免责声明

- **100% 本地自部署与隐私承诺**：本项目不包含任何遥测上报、分析统计或中转服务器。你的 Tesla Token、地图 API Key、VAPID 推送密钥及全部车辆历史轨迹与账单数据，**仅保存在你自己 NAS 的本地目录（`./data`）中**，绝不经过本项目作者或任何第三方服务器。
- **非官方开源声明**：Tesla Pulse 为独立开源爱好者项目，**与 Tesla, Inc. 及其关联公司无任何隶属、授权或背书关系**。使用 Tesla API 存在接口变更或频率限制风险，请合理控制配置并自行评估使用风险。

---

## 开源协议

本项目基于 [MIT License](./LICENSE) 开源。
