<div align="center">

# Tesla Pulse · 特斯拉私有数据中心

面向个人车主的轻量级、单容器自部署特斯拉车辆数据分析与防唤醒采集平台。  
基于 **FastAPI + SQLite (WAL) + 原生前端 / PWA**，零外部数据库依赖，开箱即可在群晖、飞牛 fnOS、绿联或任意 Linux 主机上稳定运行。

<p>
  <a href="https://github.com/yangou003/tesla-pulse/actions/workflows/docker-publish.yml">
    <img src="https://img.shields.io/github/actions/workflow/status/yangou003/tesla-pulse/docker-publish.yml?branch=main&label=Docker%20Build&logo=githubactions&logoColor=white" alt="Docker Build" />
  </a>
  <img src="https://img.shields.io/badge/Docker-linux%2Famd64%20%7C%20linux%2Farm64-2496ED?logo=docker&logoColor=white" alt="Docker Multi-Arch" />
  <a href="./LICENSE">
    <img src="https://img.shields.io/github/license/yangou003/tesla-pulse?color=10b981" alt="MIT License" />
  </a>
  <a href="https://github.com/yangou003/tesla-pulse/releases">
    <img src="https://img.shields.io/github/v/release/yangou003/tesla-pulse?include_prereleases&label=Release&color=3b82f6" alt="Latest Release" />
  </a>
</p>

</div>

---

## 为什么做这个项目

作为一名普通特斯拉车主和 NAS 玩家，同时也是0编程基础的上班族。我之前也一直用经典的 TeslaMate。但用久了发现几个绕不开的痛点：**容器数量多**（PostgreSQL + Grafana + Mosquitto + 主程序，维护门槛高）、**英文界面与图表臃肿**，很多专业指标看半天也摸不着头脑，手机端查阅体验也一般。

于是我萌生了自己做一个“**单容器、全中文、一眼看懂、小白也能一键部署**”的私有数据中心的想法。借助 **Gemini + Antigravity**，我一个人耗时 **[3 天]** 完成了从零开发、真车实测到开源发布，并支持直接导入旧 TeslaMate 的历史备份，希望能帮到同样在折腾 NAS 的车友们。全程我自己没写一行代码，整个程序，甚至本篇README全文（除了这一段是我自己写的），连Github都是AI帮我完成并上传的。希望大家使用愉快！我也会不断更新功能！


## 为什么选择 Tesla Pulse

对比传统的「PostgreSQL + Grafana + Mosquitto + 采集器」多容器方案，Tesla Pulse 专为**个人车主与家用 NAS** 做了极致精简与本土化体验优化：

| 对比维度 | Tesla Pulse（本项目） | 传统多容器方案（如默认 TeslaMate） |
| :--- | :--- | :--- |
| **容器数量与资源占用** | **单容器**搞定看板、采集、分析与备份，通常只需几百 MB 内存 | 通常需 3～4 个容器协同运行，内存与维护成本较高 |
| **数据库与备份安全** | **免装外部数据库**，数据存在单个 `tesla_pulse.db` 文件中；内置**每日自动安全热备份**（在线快照 + 完整性校验 + 旧快照自动轮换） | 需单独维护 PostgreSQL 容器，定期导出 `.sql` 备份，新手易踩升级或权限坑 |
| **本土化能力** | **原生中文驾驶舱**、高德地图 JS API 2.0 适配、跨午夜分时电价（TOU）、油电花费对比、中国区 API 开箱即用 | 默认偏英文与海外生态（OSM/Nominatim），分时电价与中文地址体验需自行折腾 |
| **休眠与低温洞察** | **默认关闭采集防误触**；休眠健康评分、6 大停放掉电归因、LFP/NMC 低温锁电追踪与全温区能耗对比 | 需自行查阅 Grafana 多张分散仪表盘，无内置中文诊断简报 |
| **手机锁屏推送** | **原生 PWA + 锁屏实时推送**（异常掉电、唤醒、充完电直达手机通知栏，不依赖微信/企业微信中转） | 需额外配置 MQTT + Home Assistant 或第三方消息通道 |
| **部署门槛** | 复制一段 Compose 文本粘贴即用，免建多个配置文件 | 需配置多服务互联、数据库密码与 Grafana 插件/数据源 |

---

## 核心亮点

- **单容器轻量架构**：一个镜像内置 Web 看板、数据分析接口、防唤醒采集器与定时热备，无需额外安装数据库或消息队列。
- **SQLite 本地透明数据中心**：全部历史记录保存在挂载目录的单个 `tesla_pulse.db` 文件中，支持表体积一览、流式导出，以及内置 **在线安全热备份**（使用 SQLite 官方 Online Backup API 生成静态快照并校验完整性，**不会影响采集运行，也不怕直接硬拷文件损坏数据**）。
- **防唤醒低功耗采集引擎**：`offline` / `asleep` 状态下仅调用官方非唤醒轻检接口，怠速静默期自动暂停高频轮询；首次启动默认关闭采集，杜绝误唤醒或平白掉电。
- **中文驾驶舱与深度分析**：
  - **车辆总览**：Apple / Tesla Bento 驾驶舱，实时/最近状态、SOC、续航、车内外温控、四轮胎压、今日/本月里程增量、本箱电实跑与动态驻车/充电/行驶监测。
  - **行程与足迹**：行程筛选与详情轨迹（支持高德 JS API 2.0 / Mapbox / Leaflet）、一箱电实跑周期、统一时间线、全量足迹热力图（**高清屏幕像素级对齐，修复 Windows 125%/150% 系统缩放下热力图漂移问题**）。
  - **充电与账单**：快慢充统计、电量加权充电效率与损耗、地理围栏（固定电价 / 跨午夜分时电价 TOU）、手动改价锁定、油电花费对比。
  - **电池健康与全季能耗**：LFP / NMC 满充表显续航趋势（可切换过滤 `<0°C` 低温样本）、全温区能耗与达成率、速度区间电耗、动能回收节能率与回收时长占比双口径统计。
  - **休眠与掉电审计**：休眠健康评分、状态时间轴、6 大停放掉电归因、前置零掉电静置剥离、低温锁电回温释放闭环追踪、一键生成诊断简报。
  - **用车年报 / 月报与 OTA**：年度/月度总结海报（支持一键导出 PNG）、OTA 更新时间线与发布说明。
- **支持 TeslaMate 历史备份无损导入**：内置流式导入器，可直接读取 TeslaMate 的 `.sql` / `.sql.gz` 备份（自动跳过登录令牌等敏感表，并复用原库已有地址缓存，不刷爆外部地图 API 额度）。
- **多端 PWA 与手机锁屏推送**：适配 PC、iPad 与 iPhone 竖屏；配好 HTTPS 域名后可「添加到主屏幕」获得类似原生 App 的全屏体验，并基于 **浏览器原生加密推送协议（Web Push 标准，无需经过第三方 App 中转）** 直接在手机锁屏接收异常告警、唤醒/休眠及充完电通知。
- **多账号与权限控制**：支持管理员与只读家庭成员（`viewer`）账号分离，避免误触采集器与系统参数。

---

## 界面预览

> 以下界面截图基于 **100% 虚构演示数据** 生成（不含任何个人隐私、真实车辆信息与实际坐标）。

### PC 端驾驶舱主览

<p align="center">
  <img src="assets/screenshots/overview-desktop.png" alt="PC 端车辆总览" width="100%" />
</p>

### 核心分析视图

| 休眠与掉电审计 | 电池健康与全季能耗 |
| :---: | :---: |
| <img src="assets/screenshots/sleep-audit.png" alt="休眠与掉电审计" width="100%" /> | <img src="assets/screenshots/battery-health.png" alt="电池健康与全季能耗" width="100%" /> |

### 年度用车报告海报（支持一键导出 PNG）

<p align="center">
  <img src="assets/screenshots/wrapped-report.png" alt="年度用车报告海报" width="100%" />
</p>

### 手机端 PWA 竖屏总览

<p align="center">
  <img src="assets/screenshots/overview-mobile.png" alt="手机端车辆总览" width="320" />
</p>

---

## NAS 快速部署指南

本项目提供 **`linux/amd64` 与 `linux/arm64` 双架构镜像**：`ghcr.io/yangou003/tesla-pulse:latest`。

### 方式一：群晖 / 飞牛 fnOS / 绿联等可视化部署（推荐，免建 `.env` 文件）

无需在 SSH 或文件管理器里折腾隐藏的 `.env` 文件，也无需担心拉取 GitHub 原始文件超时。  
直接在 NAS 的 **Docker / Container Manager → 项目 → 新增 Compose 项目** 中，新建一个空文件夹（并提前在里面建好 `data` 子文件夹），粘贴以下内容，**改好标有「务必修改」的 2 项即可启动**：

```yaml
services:
  tesla-pulse:
    image: ghcr.io/yangou003/tesla-pulse:latest
    container_name: tesla-pulse
    restart: unless-stopped
    mem_limit: 1g
    security_opt:
      - no-new-privileges:true
    environment:
      # 服务端口（宿主机与容器默认均为 8090）
      - APP_PORT=8090
      # 数据库文件路径（一般保持默认）
      - DB_PATH=/data/tesla_pulse.db
      # 默认时区
      - TIMEZONE=Asia/Shanghai
      # 宿主机文件权限映射 UID:GID：
      # 飞牛 fnOS / 绿联 / 通用 Linux 常见为 1000:1000；群晖 DSM 管理员常见为 1026:100
      - PUID=1000
      - PGID=1000
      # [务必修改] 首次登录管理员账号与强密码
      - AUTH_USERNAME=admin
      - AUTH_PASSWORD=请改为你的强密码
      # [务必修改] 登录签名密钥（请随便输入一串 32 位以上的随机字母数字）
      - JWT_SECRET=请改为32位以上的随机字符串_例如openssl_rand_hex_32
      # [可选] 默认关闭实时采集，避免刚装好就误唤醒车辆或与旧 TeslaMate 冲突
      - COLLECTOR_DEFAULT_ENABLED=false
      # [可选] 敏感密钥加密主密钥（留空即可，程序会自动在 ./data/.secret_key 生成并妥善保护）
      - ENCRYPTION_KEY=
      # [可选] 手机锁屏推送联系邮箱或 HTTPS 域名（留空默认 mailto:admin@example.com）
      - VAPID_SUBJECT=
    ports:
      - "8090:8090"
    volumes:
      - ./data:/data:rw
      # [可选] 如需导入旧 TeslaMate 的 SQL 备份，取消下面注释并替换为你的备份目录（只读挂载）
      # - /你的/teslamate/备份目录:/import:ro
```

- **群晖 Synology（Container Manager）**：将上方 `PUID` / `PGID` 改为 `1026` / `100`（如不确定可 SSH 运行 `id` 查看），打开 **Container Manager → 项目 → 新增**，路径选建好的目录（如 `/volume1/docker/tesla-pulse`），来源选「创建 docker-compose.yml」，粘贴启动即可。
- **飞牛 fnOS / 绿联 UGREEN**：打开 **Docker → Compose → 新增项目**，直接粘贴上述配置（`PUID`/`PGID` 默认 `1000`/`1000`），确认目录存在后启动即可。
- 启动后在浏览器打开 `http://<你的NAS-IP>:8090`，使用你填写的 `AUTH_USERNAME` / `AUTH_PASSWORD` 登录。

### 方式二：命令行 CLI 部署（进阶，使用独立 `.env` 文件）

```bash
mkdir -p tesla-pulse/data && cd tesla-pulse
curl -fsSL https://raw.githubusercontent.com/yangou003/tesla-pulse/main/docker-compose.yml -o docker-compose.yml
curl -fsSL https://raw.githubusercontent.com/yangou003/tesla-pulse/main/.env.example -o .env
chmod 600 .env
# 编辑 .env，务必修改 AUTH_PASSWORD 与 JWT_SECRET（可用 openssl rand -hex 32 生成），按需调整 PUID/PGID
docker compose up -d
```

---

## 首次使用与安全建议

1. **配置地图（可选）**：进入「采集与设置 → 凭证、密钥与账号安全」，可填入高德地图 JS API Key + 安全密钥（国内推荐）、Web 服务逆地理 Key，或 Mapbox Token；不配置时也会自动降级到 Leaflet 底图。
2. **导入 TeslaMate 历史数据（可选）**：进入「采集与设置 → SQLite 数据中心」，上传或填入挂载目录内的 `.sql.gz` 备份路径即可流式导入（不会修改原 TeslaMate 数据）。
3. **开启实时采集**：首次启动默认关闭采集。确认一切就绪（且旧 TeslaMate 已停用）后，在「采集与设置」中填入 Tesla `Refresh Token`（会使用行业标准 **对称加密算法** 加密后保存在本地 SQLite 中）并手动打开采集开关。
4. **外网访问与手机锁屏推送**：若需在手机上使用主屏幕全屏（PWA）与锁屏推送通知，请通过反向代理（如 Lucky、Nginx Proxy Manager、Caddy）为站点配置 **HTTPS 域名证书**。
5. **自动安全热备份**：系统默认每天 `01:30`（北京时间）自动执行一次在线热备份并校验文件完整性，仅自动轮换清理旧的 `auto_tesla_pulse_*.db` 自动快照（默认保留 2 份），手动快照永久保留。建议配合 NAS 在 `02:00` 之后同步 `data/backups/` 目录实现多份容灾。

---

## 常见问题（FAQ）与无损升级

### 1. 从 TeslaMate 迁移时，可以两个同时开着采集吗？
**绝对不建议双开采集。** 两个程序同时轮询同一辆车，不仅会导致双倍请求触发特斯拉接口限流或争抢 Token，还可能让车辆反复无法进入深度休眠、造成额外停放掉电。  
正确步骤：**① 先在 Tesla Pulse 中关闭采集并完成历史 `.sql.gz` 导入与核对 → ② 停止旧 TeslaMate 容器 → ③ 再在 Tesla Pulse 中填入 Token 并开启采集。**

### 2. 如何安全获取 Tesla `Refresh Token`？
请务必使用**开源、可信、纯本地运行**的工具获取（例如 **Auth App for Tesla** 或命令行工具 **tesla_auth**），获取后直接粘贴到你本地 NAS 的「采集与设置」页面。  
> ⚠️ **安全警示**：切勿在任何不明来源的第三方网站输入你的特斯拉账号密码或手机验证码。

### 3. 以后发布新版本，如何无损升级？
所有业务数据、设置与加密密钥都保存在 `./data` 挂载目录中，升级容器镜像不会丢失任何数据：
- **命令行方式**：
  ```bash
  cd tesla-pulse
  docker compose pull && docker compose up -d
  ```
- **群晖 / 飞牛等可视化方式**：在项目的 Compose 管理界面先点击「**更新镜像 / 清理并重建**」（或停止项目 → 在镜像列表更新 `tesla-pulse:latest` → 重新启动项目）。
- 建议在大版本升级前，先在「采集与设置 → SQLite 数据中心」点一次手动安全热备份。

### 4. 备份数据库有什么防坑提示？
**切勿直接去 NAS 文件管理器里裸拷贝正在运行的 `data/tesla_pulse.db`！** 运行中的数据库启用了高速写入模式（WAL），直接复制主文件很可能漏掉尚未合入的日志，导致恢复时数据库损坏。  
正确做法：只备份 **`data/backups/`** 目录下由程序自动生成（或你手动点击生成）的静态快照文件（如 `auto_tesla_pulse_*.db`），它们均已通过完整性校验，随时可直接恢复。

---

## 环境变量说明

| 变量名 | 必填 | 默认值 | 说明 |
| :--- | :---: | :--- | :--- |
| `APP_PORT` | 否 | `8090` | Web 服务监听端口 |
| `DB_PATH` | 否 | `/data/tesla_pulse.db` | 容器内 SQLite 数据库路径 |
| `TIMEZONE` | 否 | `Asia/Shanghai` | 默认时区 |
| `PUID` / `PGID` | 否 | `1000` / `1000` | 宿主机文件权限映射 UID/GID（群晖常见 `1026:100`） |
| `AUTH_USERNAME` | **是** | `admin` | 初始管理员用户名 |
| `AUTH_PASSWORD` | **是** | 空 | 初始管理员密码（务必改为强密码） |
| `JWT_SECRET` | **是** | 空 | JWT 登录签名密钥（建议 32 位以上随机字符串） |
| `ENCRYPTION_KEY` | 否 | 空 | 本地凭证加密主密钥（留空自动生成 `/data/.secret_key`） |
| `COLLECTOR_DEFAULT_ENABLED` | 否 | `false` | 首次启动是否默认开启采集 |
| `VAPID_SUBJECT` | 否 | 空 | 手机推送通知所需的联系邮箱或 HTTPS 域名 |

---

## 本地开发与测试

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python3 -m unittest discover -s tests -p "test_*.py"
```

---

「遇到部署问题或 Bug，欢迎在 Issues 提交并附上 docker logs tesla-pulse 日志」


---

## 隐私与免责声明

- **100% 本地自部署与隐私承诺**：本项目不包含任何遥测上报、分析统计或中转服务器。你的 Tesla Token、地图 API Key、推送密钥及全部车辆历史轨迹与账单数据，**仅保存在你自己 NAS 的本地目录（`./data`）中**，绝不经过本项目作者或任何第三方服务器。
- **非官方开源声明**：Tesla Pulse 为独立开源爱好者项目，**与 Tesla, Inc. 及其关联公司无任何隶属、授权或背书关系**。使用 Tesla API 存在接口变更或频率限制风险，请合理控制配置并自行评估使用风险。

---

## 开源协议

本项目基于 [MIT License](./LICENSE) 开源。
