# systemd 部署模板

本目录提供生产环境 systemd 单元模板（已脱敏，不含密钥与个人路径）：

- `xpengmate-ingest.service.example`：本地车况写入与 Web 仪表盘（支持 T4G 低功耗上报、停放 6h / 活动 5m 顺风车云端同步，以及 `/run/xpeng-want-openvpn` 按需远程唤醒标志）
- `xpengmate-pg-sync.service.example` 与 `xpengmate-pg-sync.timer.example`：每 15 分钟将 SQLite 增量同步至 TimescaleDB / PostgreSQL（含 `gb32960_cell_snapshots` 150 节单体压差表）

## 启用方式

```bash
sudo cp xpengmate-ingest.service.example /etc/systemd/system/xpengmate-ingest.service
sudo cp xpengmate-pg-sync.service.example /etc/systemd/system/xpengmate-pg-sync.service
sudo cp xpengmate-pg-sync.timer.example /etc/systemd/system/xpengmate-pg-sync.timer
# 按实际目录修改 WorkingDirectory / EnvironmentFile / --db 路径后执行：
sudo systemctl daemon-reload
sudo systemctl enable --now xpengmate-ingest.service xpengmate-pg-sync.timer
```
