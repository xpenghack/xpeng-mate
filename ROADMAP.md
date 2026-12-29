# 路线图

短版状态账：只记有证据出处的已完成与待办，不设时间表、不编造排期。能力边界以 [README 能力矩阵](README.md#能力矩阵) 为准。

## 当前态

- **v0.7.0 已就绪**（已迁至 `xpenghack/xpeng-mate`，新增零外链 `/live` 交互驾驶舱、`/bms/diff` 双快照电芯去偏对比、`demo-db` 零凭据演示引擎、`bms-report` CLI、温度续航矩阵与 10%→80% 快充曲线分析、HA 官方 `diagnostics.py` 与 `--with-bms-tab` 专属视图），详见 [CHANGELOG.md](CHANGELOG.md)。

## 已完成线

| 线 | 状态 | 证据出处 |
| --- | --- | --- |
| 核心采集 / SQLite `raw_json` / 统计报表 / iOS 备份导入 / Vault | 已落地 | [docs/core.md](docs/core.md)、[docs/architecture.md](docs/architecture.md) |
| 实车实时遥测（`cloud_live.py` + `live-poll` 自适应调度 + 自动刷新 `.env`） | 已落地 | `src/xpengmate/cloud_live.py`、`src/xpengmate/live_sessions.py` |
| 车端局域网直推与 T4G 融合（`POST /api/ingest/local` + `local_bms_samples`） | 已落地 | `src/xpengmate/local_ingest.py`、`tests/test_local_ingest.py` |
| GB/T 32960 150 节电芯深度诊断（Z-score 漂移 / 等效内阻 / 36 探头热场 / `/bms` & `/api/bms`） | 已落地 | `src/xpengmate/gb32960.py`、`tests/test_bms_deep_and_fuzz.py` |
| 内置轻量 Web 看板（`xpengmate serve` + `/` 真实 BMS 融合卡 + `/bms` + `/api/bms`） | 已落地 | `src/xpengmate/server.py`、`src/xpengmate/webreport.py` |
| 12V 驻车压降与 DC-DC 补电统计 / 驻车掉电 / 月度里程 / 充电成本分析 | 已落地 | `src/xpengmate/analytics_ext.py` |
| Grafana 8 盘（含电池健康与 T4G 150 电芯专属盘）+ `xpengmate sync-pg` + Docker Compose 栈 | 已落地 | `src/xpengmate/pg_sync.py`、`grafana/dashboards/t4g-bms-cells.json` |
| Home Assistant `sqlite` 只读桥接（36 实体 + 8 服务 + 双主题 + BMS 告警包 + HACS 2.x） | 已落地 | `custom_components/xpeng_mate/`、`homeassistant/packages/xpeng_mate_bms_alerts.yaml` |
| 移动端协议研究文档、APK/IPA 自提取脚本与双端零明文提取提示词 | 已落地 | [docs/research/README.md](docs/research/README.md)、[docs/AGENT-SETUP-PROMPT.md](docs/AGENT-SETUP-PROMPT.md) |

## 待办（真机窗口与协议闭合项）

- **车端 MQTT 订阅取证**：使用 `python3 scripts/device_window_prep.py init --out <0700-dir>` 建暂存目录后，按 [docs/DEVICE-WINDOW-RUNBOOK.md](docs/DEVICE-WINDOW-RUNBOOK.md) 第 2 节确认车厂 broker / topic / 鉴权形状与胎压真实单位。
- **控车路由真机核定与实发传输**：按 [docs/DEVICE-WINDOW-RUNBOOK.md](docs/DEVICE-WINDOW-RUNBOOK.md) 第 3 节核定路由请求形状与响应 `code` 语义，确认后再评估实发 HTTP 传输实现。
- **真机标定 `unconfirmed` 量程与单位**：确认 `battery_soc`（0–100 或 0–1）、里程、能耗与胎压单位，并将结果同步至 `stats`、`webreport` 与 HA 实体。
- **实网刷新/登录传输对接与 Android 自动加载器**：在本人设备窗口验证实网刷新与登录响应封装，并按需补齐 `auth/android.py` 自动加载器。
