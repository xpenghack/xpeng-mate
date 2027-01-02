# 远程多站行程导航指南（Gemini / Home Assistant → 车机原厂高德地图）

本指南说明如何通过 `xpengmate serve` 提供的 `/nav` 与 `/api/nav/*` 路由，将手机/网页 Gemini、车机 Gemini App 或 Home Assistant Assist 规划的单点/多途经点行程，在 **4G/5G 外网与家庭 Wi-Fi 全场景**下实时下发到车机原厂高德地图算路或开始导航，同时保持驻车息屏零额外耗电。

---

## 1. 整体架构与双通道收敛

```mermaid
flowchart LR
    P1["手机 / 网页 Gemini<br/>/nav 网页或 iOS 快捷指令"] -->|"POST /api/nav/send<br/>Bearer Token"| SRV
    P2["Home Assistant Assist / 仪表盘<br/>script.g6_send_trip"] -->|"POST http://127.0.0.1:8088/api/nav/send"| SRV
    SRV["xpengmate serve<br/>nav_queue.py (SQLite + Condition)"]
    SRV -->|"4G/5G HTTPS 长轮询<br/>GET /api/nav/pending?wait=25"| CAR["车机伴侣 App (如 g6-hub v2.8+)<br/>息屏/下电即断连"]
    SRV -.->|"可选本地 MQTT 镜像<br/>xpeng/g6/cmd/nav"| MQ["本地 Mosquitto"]
    MQ -.->|"家庭 Wi-Fi 秒达"| CAR
    CAR -->|"POST /api/nav/ack<br/>(并镜像至 xpeng/g6/cmd/nav/ack)"| SRV
    P3["车机内 Gemini App<br/>系统分享 / geo: 链接"] -->|"可选 resolve_only 地理编码"| SRV
    P3 --> CAR
    CAR -->|"xpengmap://map/navi?data=...<br/>dest + via[] (最多 15 途经点)"| MAP["车机原厂高德地图"]
```

核心设计：

- 统一真相源：`nav_commands` SQLite 表 + 进程内 `threading.Condition` 实时唤醒，车机在亮屏/上电期间维持单条 `GET /api/nav/pending?wait=25` 长轮询，手机发完毫秒级送达。
- 双通道去重与回执汇合：若配置了 `XPENG_NAV_MQTT_HOST`，`POST /api/nav/send` 与 `POST /api/nav/ack` 会顺带向本地 MQTT Broker 镜像发布 `xpeng/g6/cmd/nav` 与 `xpeng/g6/cmd/nav/ack`。车端按 `cmd_id` 去重，先到先执行；即使车辆在 4G/5G 外网，HA 的导航回执传感器也能同步刷新。
- 驻车零功耗：车端长轮询严格跟随座舱亮屏/上电状态，息屏或整车下电立即 `disconnect` 停线程，不持 `wake_lock`。

---

## 2. 服务端环境变量与地理编码

`xpengmate serve` 在启用 `--ingest-token <TOKEN>`（或环境变量 `XPENG_INGEST_TOKEN`）后自动开放 `/nav` 与 `/api/nav/*` 接口。

| 环境变量 | 必需 | 说明 |
| --- | :---: | --- |
| `XPENG_INGEST_TOKEN` | 是 | Bearer / `X-Ingest-Token` 鉴权令牌（与 `/api/ingest/local` 复用） |
| `AMAP_WEB_KEY` | 否 | 可选高德 Web 服务 Key（免费个人配额即可）；配置后优先走高德地理编码（直出 GCJ-02，中文小众 POI 精度更高），未配置时自动回退 OpenStreetMap Nominatim + 本地纯标准库 WGS-84 → GCJ-02 转换 |
| `XPENG_NAV_MQTT_HOST` | 否 | 可选本地 MQTT Broker 主机（如 `127.0.0.1`），配置后自动镜像下发与回执到 HA |
| `XPENG_NAV_MQTT_PORT` | 否 | MQTT 端口，默认 `1883` |
| `XPENG_NAV_MQTT_USER` / `XPENG_NAV_MQTT_PASS` | 否 | MQTT 鉴权账号密码（Broker 关闭匿名访问时填写） |

---

## 3. 公网反代最小白名单（Caddy 示例）

不要把 `xpengmate serve` 整站直接暴露到公网；仅放行直推与导航接口，其余路径全部返回 `404`：

```caddyfile
https://your-xpengmate-host:port {
	@nav_post {
		method POST
		path /api/ingest/local /api/nav/send /api/nav/ack
	}
	@nav_get {
		method GET HEAD
		path /nav /nav.html /api/nav/pending /api/nav/latest
	}
	handle @nav_post {
		reverse_proxy http://127.0.0.1:8088
	}
	handle @nav_get {
		reverse_proxy http://127.0.0.1:8088 {
			flush_interval -1
		}
	}
	handle {
		respond 404
	}
}
```

- `GET /nav` 仅返回零密钥静态 HTML（Token 存在手机浏览器本地 `localStorage`），所有读写 API 均强制校验 `Authorization: Bearer <TOKEN>` 或 `X-Ingest-Token`。
- `flush_interval -1` 确保 25 秒长轮询不被反代缓冲截断。

---

## 4. API 契约速查

| 路由 | 鉴权 | 用途 |
| --- | :---: | --- |
| `GET /nav` | 否 | 移动端多站行程发送网页（内置一键复制 Gemini Gem 提示词与最近下发回执列表） |
| `POST /api/nav/send` | 是 | 解析行程并入队；传 `"resolve_only": true` 时仅返回解析+地理编码结果而不入队（供车端分享页调用） |
| `GET /api/nav/pending?wait=25&since_id=<id>` | 是 | 车端长轮询拉取最新未过期指令（`wait` 上限 25 秒） |
| `GET /api/nav/latest?limit=10` | 是 | 查询最近指令与车端回执状态（`pending` / `acked` / `failed`） |
| `POST /api/nav/ack` | 是 | 车端回传 `{"cmd_id":"...","ok":true,"detail":"..."}` |

`POST /api/nav/send` 支持的输入形态：

- 结构化站点数组：`{"title":"半日游","city":"上海","start_immediately":false,"stops":[{"name":"静安寺"},{"name":"人民广场"},{"name":"东方明珠"}]}`（最多 16 站：前 15 站自动转为 `via[]` 途经点，最后 1 站为 `dest` 终点；每站可选带 `lat`/`lon` 与 `coord_system`）。
- 自由文本 / Gemini 回复：`{"text":"静安寺 -> 人民广场 -> 东方明珠","city":"上海"}`，同样兼容带 ` ```json ` 代码块的 Gemini 回复、编号多行列表以及高德/谷歌/苹果/`geo:` 地图链接。
- 预设快捷指令：`{"mode":"home"}`、`{"mode":"company"}`、`{"mode":"search","keyword":"超充站"}`。

---

## 5. 三种 Gemini 使用方式

### 方式一：手机 / 网页 Google Gemini

1. 手机浏览器打开 `https://your-xpengmate-host:port/nav`（可添加到主屏幕），首次填入 `XPENG_INGEST_TOKEN` 存在本地 `localStorage`。
2. 直接把 Gemini 规划的路线粘贴进输入框发送即可。
3. 如希望 Gemini 每次回复都稳定给出标准结构，可创建一个专属 Gem，系统指令填入：

```text
你是我的自驾行程规划助手。规划好路线后，在回复末尾附带一个 JSON 代码块，方便一键发送到车机原厂高德地图：
```json
{"title":"行程标题","city":"所在城市","start_immediately":false,"stops":[{"name":"途经点1"},{"name":"途经点2"},{"name":"终点"}]}
```
要求：stops 按实际驾车顺序列出（最多 16 站，最后一站为终点，其余自动作为途经点）；名称尽量写规范官方 POI 名称；如能提供高德 GCJ-02 坐标可附带 lat/lon，否则省略由后端自动地理编码。
```

4. 如需 iOS 快捷指令一键分享发送：新建快捷指令，勾选「在共享表单中显示（接收文本）」，添加「获取 URL 内容」动作，URL 填 `https://your-xpengmate-host:port/api/nav/send`，方法 `POST`，Header 填 `Authorization: Bearer <TOKEN>`，请求体 JSON 传 `text = 快捷指令输入`。

### 方式二：车机内 Google Gemini App

车机安装配套伴侣 App（如 `g6-hub` v2.8.0+）并配置 XPengMate 地址与 Token 后：

- 在车机 Gemini 生成行程后，点系统分享选择「发送到小鹏地图」，或直接点击地图链接（`geo:` / 高德 / 谷歌 / 苹果地图）。
- 若文本含坐标或地图链接直接本地解析转 GCJ-02；若为纯中文地名行程则自动调用 `POST /api/nav/send`（`resolve_only: true`）完成地理编码并拉起原厂高德算路。

### 方式三：Home Assistant Assist（Gemini 对话代理）

1. 在 Home Assistant `secrets.yaml` 添加 `xpeng_ingest_token: "<TOKEN>"`。
2. 在 HA packages 中接入 `rest_command` 指向 `http://127.0.0.1:8088/api/nav/send`（请求头 `X-Ingest-Token: !secret xpeng_ingest_token`），并暴露行程脚本 `script.g6_send_trip` 给 Assist。
3. 在 HA「设置 → 语音助手 → 暴露」勾选 `script.g6_send_trip`，之后即可直接对 Gemini Assist 说“帮我规划上海半日游并发送到车机导航”。
