# Uptime 运维监控系统

[项目地址](https://github.com/jhll1124/Redrock-SRE-2026-Ops-Winter-Assessment) | [代码地址](https://github.com/jhll1124/Redrock-SRE-2026-Ops-Winter-Assessment/tree/main/Dev/2024211724)

轻量级运维监控，支持 HTTP / TCP / Ping / DNS 四种检测，Webhook 告警，内置状态页面。

## 快速启动

**方式一：从 Docker Hub 拉取（推荐）**

```bash
docker run -d -p 8000:8000 -v ./data:/app/data --cap-add NET_RAW jhll1124/uptime
```

**方式二：本地构建 Docker Compose**

```bash
docker compose up -d
```

**方式三：直接运行**

```bash
pip install -r requirements.txt
python main.py
```

访问 `http://localhost:8000` 打开仪表盘，`http://localhost:8000/status` 为公开状态页。

## 监控类型

| 类型 | 目标示例                     |
| ---- | ---------------------------- |
| HTTP | `https://example.com`        |
| TCP  | `db.example.com`（需填端口） |
| Ping | `8.8.8.8`                    |
| DNS  | `example.com`（选记录类型）  |

## Webhook 告警

在添加监控时填写 Webhook URL，状态变化时自动 POST：

```json
{
  "monitor": "My Site",
  "status": "down",
  "message": "连接超时",
  "timestamp": "..."
}
```

## 文件结构

```
uptime/
├── main.py
├── requirements.txt
├── Dockerfile
└── docker-compose.yml
```

## 环境变量

| 变量           | 默认值                                 |
| -------------- | -------------------------------------- |
| `PORT`         | `8000`                                 |
| `DATABASE_URL` | `sqlite+aiosqlite:///./data/uptime.db` |
