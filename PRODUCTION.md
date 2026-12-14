# 生产可落地版 · 客服业务分析 Agent Service

原 `README.md` 是面试 Demo 说明（命令行 + Agent 能力展示）；本文描述如何把同一份 Agent 核心部署为可运行服务。全部基于 Python 标准库，零第三方依赖。

---

## 一、从 Demo 到生产：补了什么

| 维度 | Demo 版 | 生产版 |
| --- | --- | --- |
| 运行方式 | 命令行一次性运行 | HTTP 服务 + Web 运营台 + 定时调度 |
| 数据留存 | 输出 JSON 文件 | SQLite 归档报告/事实/风险/待办/反馈 |
| 资料接入 | 手工指定路径 | `data/inbox/` 投放自动分析，文件哈希去重 |
| 告警 | 无 | 企业微信/飞书 Webhook 推送 P0 待办与高危风险 |
| 规则调整 | 改代码 | `production/config.json` 配置阈值，环境变量可覆盖 |
| 人机协同 | 无 | 风险/待办可标记「有效/误报」，生成调参建议并可一键应用 |
| 安全 | 无 | POST 接口 API Key 鉴权、路径越界校验、CORS 受控 |
| 运维 | 无 | 健康检查、运行统计、Docker 部署、调度状态查询 |

Agent 规划循环、4 个 Skill、事实校验器完全复用，生产层只做工程封装。

---

## 二、架构

```
资料投放 → data/inbox/ ──定时扫描(哈希去重)──┐
                                              ├→ Agent 核心(规划/执行/校验) → 告警推送
Web 运营台 / curl → HTTP API(鉴权·路由·托管) ─┤
                                              └→ SQLite(报告/事实/风险/待办/反馈)
```

目录：

```
production/
├── config.json     业务可改的规则阈值与服务参数
├── config.py       配置加载 + 环境变量覆盖 + 原子写入
├── database.py     SQLite 表结构与读写（线程安全）
├── server.py       HTTP API + 静态页面托管
├── scheduler.py    inbox 定时扫描与去重
├── notifier.py     Webhook 推送（失败不阻断）
└── feedback.py     误报统计 → 调参建议 → 人工确认应用
web/index.html      单文件运营台（免构建）
tests/test_agent.py 回归测试
deploy/             Dockerfile + docker-compose
presentation.py     五考察点一键演示脚本
```

---

## 三、启动服务

```bash
cd d:/juyang
python -m production.server
# 浏览器打开 http://127.0.0.1:8765
```

Docker 部署：

```bash
docker compose -f deploy/docker-compose.yml up -d --build
```

接入真实模型（默认 mock 离线）：

```bash
set JUYANG_LLM_MODE=openai
set OPENAI_API_KEY=sk-xxxx
set OPENAI_BASE_URL=https://api.openai.com/v1
set OPENAI_MODEL=gpt-4o-mini
python -m production.server
```

LLM 不可用时规划回退内置计划、风险/报告降级为纯规则，服务不中断；幻觉校验器对真实模型输出同样强制生效。

---

## 四、API 接口

`GET` 只读开放（内网部署），`POST` 需请求头 `X-API-Key: juyang-local-2026`。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | 健康检查、调度器状态 |
| GET | `/api/config` | 非敏感配置 |
| GET | `/api/reports` | 报告列表 |
| GET | `/api/reports/<run_id>` | 报告详情（事实/风险/待办/轨迹/校验记录） |
| GET | `/api/stats` | 运行统计 |
| GET | `/api/feedback` | 反馈流水 |
| GET | `/api/suggestions` | 规则优化建议 |
| GET | `/api/scheduler/last` | 最近一次 inbox 扫描结果 |
| POST | `/api/analyze` | 触发分析 `{"paths":[...]}` 或 `{"use_inbox":true}` |
| POST | `/api/feedback` | 提交反馈 `{"item_id","item_type","verdict","comment"}` |
| POST | `/api/suggestions/apply` | 应用调参建议 |
| POST | `/api/scheduler/scan` | 手动触发 inbox 扫描 |

示例：

```bash
curl -X POST http://127.0.0.1:8765/api/analyze \
  -H "Content-Type: application/json" -H "X-API-Key: juyang-local-2026" \
  -d '{"paths":["data/chat_session.txt","data/tickets.csv","data/refunds.json"]}'
```

安全约束：`paths` 仅允许项目目录内的 `.txt/.md/.csv/.json` 文件，目录穿越会被拒绝。

---

## 五、Web 运营台

打开 `http://127.0.0.1:8765`。界面按五个考察点分区：执行摘要 / 任务规划与工具编排 / 幻觉拦截对照 / 跨来源矛盾 / 风险待办 / 可追溯事实库。点击右上角「▶ 一键演示」自动触发分析并逐区滚动讲解；左侧导览可直接跳转。对风险/待办可点「有效/误报」进入反馈闭环。

命令行投屏演示：`python presentation.py`（带节奏停顿），或 `python presentation.py --fast --no-color`。

---

## 六、配置与环境变量

`production/config.json` 关键项：`service.host/port/api_key`、`storage.db_path/inbox_dir`、`analysis.llm_mode/max_steps`、`risk_rules.*`、`notifier.*`、`scheduler.*`。

环境变量优先于文件：`JUYANG_HOST`、`JUYANG_PORT`、`JUYANG_API_KEY`、`JUYANG_LLM_MODE`、`JUYANG_DB_PATH`、`JUYANG_INBOX_DIR`。

---

## 七、调度、告警与反馈闭环

- **定时分析**：把新资料投放到 `data/inbox/`，设 `"scheduler": {"enabled": true, "interval_seconds": 300}`；用「路径+修改时间+大小」哈希去重，失败不标记、下轮重试。
- **告警**：填 `wecom_webhook` 或 `feishu_webhook` 并设 `enabled: true`，推送高危风险与 P0 待办；网络失败只记录，不影响分析落库。
- **反馈闭环**：误报 ≥2 次且占比 ≥50% 的风险类型生成调参建议；人工确认后 `/api/suggestions/apply` 原子写回配置。关键词类误报不自动删除，需人工编辑，避免规则漂移。

---

## 八、数据表

`runs`（报告/指标/轨迹/校验记录）、`facts`（事实索引）、`risks`、`findings`、`todos`、`feedback`、`processed_files`（去重）。默认库文件 `output/juyang.db`。

---

## 九、安全与验证

上线前：改默认 API Key、密钥走环境变量、仅内网开放、数据卷持久化并定期备份。

```bash
python -m unittest discover -s tests -v
python -m production.server
curl http://127.0.0.1:8765/api/health
```
