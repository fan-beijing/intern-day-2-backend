# 雪庐日常 · 后端（intern-day-2-backend）

登录鉴权 + 个人记账 + 久坐活动助手。Python + FastAPI，数据落 SQLite，容器启动时自动建表并创建练习账号。

## 功能范围

**必做**：健康检查、账号密码登录、获取当前用户、退出登录，四个接口都由后端真实校验。

**第二天自选功能**：个人记账。按月新增、查询、删除账目，并返回月度收支汇总；所有账目接口都校验登录状态，并且只能操作本人的数据。

**第三天**：记账助手 Agent（Microsoft Agent Framework + AG-UI），只挂一个只读汇总工具。

**第五天**：久坐活动助手。用户设置工作时段、上下午可活动时段、免打扰和每日次数；系统按规则生成当天安排；用户可以完成、推迟、跳过；提供周统计与页面内提醒。活动助手 Agent 只有只读工具，安排必须由用户确认后经 REST 接口保存。

**不包含**（按任务说明不做）：注册、找回密码、短信/第三方登录、角色权限；传感器与真实健康数据；系统推送。

### 验收条件

- 错误账号与错误密码返回同一句提示，不泄露账号是否存在。
- 未携带、伪造、已过期、已退出的令牌访问受保护接口一律 `401`。
- 接口响应与日志中不出现密码或完整令牌；密码只存 bcrypt 哈希，会话表只存令牌摘要。
- 同一账号看不到、删不掉他人的账目。
- `docker compose up --build` 在仓库根目录即可独立启动，不依赖另一个仓库。

## 技术栈

| 层 | 选型 |
| --- | --- |
| Web 框架 | FastAPI 0.163 + Uvicorn |
| 数据访问 | SQLAlchemy 2.1（ORM）+ SQLite |
| 密码 | bcrypt 5.0（直接调用，不经 passlib） |
| 依赖管理 | uv 0.13（`pyproject.toml` + `uv.lock`） |
| 配置 | 环境变量 / `.env`（python-dotenv 读取） |
| 容器 | Docker + Docker Compose（命名卷持久化） |

## 目录结构

```
app/
  main.py        应用入口：CORS、路由装配、启动时建表 + 建练习账号
  config.py      配置读取与校验（缺 SEED_PASSWORD 直接给出可操作提示）
  db.py          引擎、会话工厂、建表
  models.py      users / sessions / entries / activity_settings / activity_plans
  schemas.py     出入参定义（金额对外是元、落库是分；时间统一带 UTC 标记）
  schemas_activity.py  活动助手的出入参（时段用 HH:MM，安排时间用带偏移的 ISO）
  security.py    bcrypt 哈希、不透明令牌、SHA-256 摘要
  deps.py        Bearer 令牌鉴权依赖
  activity_time.py     排程纯函数：时间解析、可活动窗口、免打扰、建议生成、推迟定位
  activity_service.py  业务层：设置、当天安排、三个操作、周统计、提醒（路由与 Agent 共用）
  routers/
    auth.py      /auth/login、/auth/me、/auth/logout
    ledger.py    /ledger/entries、/ledger/summary
    activity.py  /activity/* 设置、安排、三个操作、周统计
    agent.py     POST /agent（记账助手 AG-UI）
    activity_agent.py  POST /agent/activity（活动助手 AG-UI，四个只读工具）
tests/           接口与算法回归用例（pytest，54 条）
Dockerfile       运行镜像：uv 按 uv.lock 安装依赖
compose.yaml     独立启动 + 命名卷
.devcontainer/   开发容器（git + uv）
```

## 快速开始（Docker Compose）

```bash
cp .env.example .env          # 必须：把 SEED_PASSWORD 改成自己的练习密码
docker compose config
docker compose up --build -d  # 首次构建约 1 分钟
docker compose ps             # 期待 api 状态为 Up (healthy)
docker compose logs --tail=100
```

服务地址：<http://localhost:8000>，交互式文档：<http://localhost:8000/docs>

> 没有 `.env` 时 Compose 不会直接失败（`env_file` 设为 `required: false`），但应用启动会打印
> 「缺少 SEED_PASSWORD 环境变量」并退出，不会带着空密码跑起来。

### 冒烟验证

```bash
curl -s http://localhost:8000/health

# 登录（把 demo / 密码换成 .env 里的值）
TOKEN=$(curl -s -X POST http://localhost:8000/auth/login \
  -H "Content-Type: application/json" \
  -d '{"username":"demo","password":"你的密码"}' | python -c "import sys,json;print(json.load(sys.stdin)['token'])")

curl -s http://localhost:8000/auth/me -H "Authorization: Bearer $TOKEN"

curl -s -X POST http://localhost:8000/ledger/entries \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"kind":"income","amount":3000,"category":"工资","note":"虚构的月薪"}'

curl -s "http://localhost:8000/ledger/summary" -H "Authorization: Bearer $TOKEN"

curl -s -X POST http://localhost:8000/auth/logout -H "Authorization: Bearer $TOKEN"
```

## 练习账号初始化

> 改过 `SEED_PASSWORD` 之后如果登录一直提示「账号或密码错误」，先确认是不是**沿用旧数据卷**：种子账号只在账号不存在时创建，已存在不会更新密码。
> 需要按新密码重建时用 `docker compose down -v`（会清空账目数据）再 `up -d`；不想丢数据就在页面里换回旧密码，或直接改数据库里的 `password_hash`。

账号不是硬编码，而是启动时按环境变量创建（`app/seed.py`）：

1. `cp .env.example .env`；
2. 设置 `SEED_USERNAME`（默认 `demo`）与 `SEED_PASSWORD`（必填，否则服务拒绝启动）；
3. `docker compose up --build -d`，首次启动时若账号不存在则创建，日志打印 `[启动] 已创建练习账号 demo`；
4. 用该账号登录前端或直接调 `/auth/login`。

所有数据都是虚构的，仓库里没有真实密码。

## 与前端联调

前端仓库：<https://github.com/fan-beijing/intern-day-2-frontend>

两个仓库是独立的 Compose 项目，容器之间没有服务发现。**浏览器直连宿主机映射端口**：

- 前端：`http://localhost:5173`（由前端 `VITE_API_BASE_URL` 指向本服务）
- 后端：`http://localhost:8000`
- 因此 `.env` 的 `CORS_ORIGINS` 必须包含 `http://localhost:5173`；`CORSMiddleware` 已配置 `allow_credentials` 与全部方法与头部，预检请求按默认处理。

容器内的 `localhost`、Compose 服务名和浏览器可访问地址是三件不同的事，这里统一用宿主机端口联调。

## 接口清单

| 方法 | 路径 | 是否需登录 | 说明 |
| --- | --- | --- | --- |
| GET | `/health` | 否 | 健康检查，容器 healthcheck 用 |
| POST | `/auth/login` | 否 | 账号密码登录，返回不透明令牌与过期时间 |
| GET | `/auth/me` | 是 | 返回当前用户，前端刷新页面时用它校验登录态 |
| POST | `/auth/logout` | 是 | 删除当前会话行，旧令牌立即失效 |
| POST | `/ledger/entries` | 是 | 新增收入 / 支出账目 |
| GET | `/ledger/entries?month=YYYY-MM` | 是 | 按月查看本人账目，默认当月 |
| DELETE | `/ledger/entries/{id}` | 是 | 删除本人账目 |
| GET | `/ledger/summary?month=YYYY-MM` | 是 | 月度收入 / 支出 / 结余 |
| POST | `/agent` | 是 | 第三天：AG-UI 事件流入口，见下文「Agent 对话」 |

完整字段与校验规则见 `/docs`（OpenAPI）。时间字段统一以 `UTC` 结尾输出，例如 `2026-11-15T14:40:23Z`。

### 关键设计

- **登录态**：`secrets.token_urlsafe(32)` 生成不透明令牌，明文只返回客户端一次；`sessions` 表只存
  SHA-256 摘要 + `user_id` + `expires_at`（默认 120 分钟）。库被读走也无法直接冒用令牌；退出即删行。
- **密码**：bcrypt（cost 12）哈希。`bcrypt 5.x` 对超过 72 字节的输入会抛异常，`security.py` 统一按字节截断。
- **错误口令**：账号不存在与密码错误返回同一句 `账号或密码错误`，且账号不存在时也跑一次 bcrypt，抹平响应时间差。
- **数据隔离**：账目查询一律带 `user_id`；删除他人记录返回 `404` 而非 `403`，不泄露记录是否存在。
- **金额**：存整数「分」，汇总时再换算成元，避免浮点累加误差。
- **过期清理**：命中过期会话时顺手删行，避免 `sessions` 表无限增长。
- **参数校验**：全部使用请求/响应模型；`month` 用正则约束为 `YYYY-MM`，非法值返回 `422`。

## 第三天：Agent 对话（Microsoft Agent Framework + AG-UI）

登录后的记账页多了一个「雪庐小账房」聊天面板。后端负责跑 Agent，前端只负责显示。

- 接口：`POST /agent`，返回 `text/event-stream`（AG-UI 事件流），**必须带登录令牌**。
- Agent：`xuelu-ledger-assistant`，名称、指令与能力边界写在 `app/routers/agent.py` 的 `AGENT_INSTRUCTIONS`。
- 只用了一个只读工具 `month_summary`：查询**当前登录用户**某个月的收支汇总，绝不写库。
- 身份来源：`verify_agent_login` 依赖校验 Bearer 后写入 `ContextVar`，工具执行时读取。
  模型只能决定 `month` 参数，无法指定 `user_id`；并发请求各持一份上下文，不会串号。

### 模型配置（只在后端）

| 变量 | 说明 | 示例（占位） |
| --- | --- | --- |
| `MODEL_API_KEY` | 模型服务密钥，未设置则 `/agent` 不注册 | `sk-...` |
| `MODEL_BASE_URL` | OpenAI 兼容服务地址，必须 https（本机 Mock 允许 http://127.0.0.1） | `https://api.deepseek.com/v1` |
| `MODEL_ID` | 模型名 | `deepseek-chat` |

密钥只写进本地 `.env`（已被 gitignore），不进镜像构建参数、不进代码、不进前端环境变量。

> 注意：DeepSeek 这类兼容服务只实现了 `/chat/completions`，不支持 OpenAI 新的 `/responses`。
> 所以这里用 `OpenAIChatCompletionClient`，不是 `OpenAIChatClient`（后者会 404）。

### 认证与失败路径

- 未登录 / 令牌过期：在**进入 Agent 之前**返回 `401`，不会产生任何模型调用（有测试覆盖）。
- 运行中出错：AG-UI 返回 `RUN_ERROR` 事件，前端结束 loading 并提示重试。
- 换账号或退出：前端清掉令牌并卸载聊天组件；旧令牌再请求 `/agent` 同样是 `401`。

### 会话行为

对话历史由浏览器持有，每次运行把当前会话消息一起发上来；后端不落库。
因此**刷新页面或重启服务后历史会丢失**，只有「当前这次会话」有效。`threadId`/`runId`
只用于标识会话与运行，不能当凭证使用。

### 无模型额度时：用 Mock 验证链路

`compose.mock.yaml` 提供一个**本地 Mock 模型服务**，用于在没有可用额度时
验证「流式事件 + 工具调用闭环 + 多轮上下文」。它是真实的 HTTP 服务：
真的按 SSE 逐块返回 `chat.completion.chunk`，真的返回 `tool_calls`，
Agent Framework 真的会去执行 `month_summary`、拿真实数据库结果、再请求一次。

```bash
docker compose -f compose.yaml -f compose.mock.yaml up -d --build
```

启动后 `api` 使用 `MODEL_BASE_URL=http://mock:8899/v1`、`MODEL_ID=mock-model`，
浏览器照常访问 5173，Agent 面板的回复来自 Mock。

**它不验证什么**：真实模型的语义理解与回答质量。
凡基于 Mock 的结论在本文与 PR 里都标注了 Mock，不写成「真实模型测试通过」。

### 版本与文档

- agent-framework-core 1.26.0 · agent-framework-ag-ui 1.8.1 · agent-framework-openai 1.18.2（见 `uv.lock`）
- 原理说明：[`docs/day-3-agent-learning.md`](docs/day-3-agent-learning.md)
- 交互图：[`docs/diagrams/day-3-agent-interaction.png`](docs/diagrams/day-3-agent-interaction.png)

### 第三天自测记录

分两类如实记录：**不依赖模型额度的链路项**已实测通过；**依赖真实模型调用**的项目
在配置有效 `MODEL_API_KEY` 后补充，未验证的不写成通过。

| 检查项 | 验证方式 | 结果 |
| --- | --- | --- |
| 端点注册 | 配置 `MODEL_API_KEY` 后读取 `GET /openapi.json` | ✅ `/agent` 出现在路径列表中 |
| 未登录访问 | 不带令牌直接 `POST /agent` | ✅ `401`，提示「登录状态无效，请重新登录」 |
| 伪造令牌 | `Authorization: Bearer <随机串>` 调 `/agent` | ✅ `401`，未进入模型调用 |
| 拒绝发生在模型之前 | 用占位 key（无效密钥）复现上述两种请求 | ✅ 先得到 `401`，说明鉴权早于任何模型调用 |
| AG-UI 事件流 | 合法令牌 + 占位 key 调 `/agent`，观察原始响应 | ✅ `HTTP 200`，先 `RUN_STARTED`，后 `RUN_ERROR`（`ChatClientException`） |
| 事件流是 SSE 而非 WebSocket | 检查响应体为 `data: {...}` 分帧、`text/event-stream` | ✅ 全程单个 HTTP POST，无 upgrade |
| 密钥不落前端 | 检查前端环境变量与构建产物 | ✅ 前端只有 `VITE_API_BASE_URL` 与 Runtime 地址，无 `MODEL_*` |
| 容器内端点注册 | 后端容器启动后读取容器内 `/openapi.json` | ✅ `/agent` 在路径列表中，容器能读到 `MODEL_ID=deepseek-chat` |
| 容器内鉴权拦截 | 在容器里重跑「无令牌 / 伪造令牌」两次请求 | ✅ 均 `401`，与宿主机结果一致 |
| 流式增量渲染 | 浏览器发送问题，观察消息逐字出现（非整段弹出） | ✅ Mock 链路下 `TEXT_MESSAGE_CONTENT` 分 11 次到达，页面逐步更新 |
| 多轮上下文 | 轮1「我叫阿雪」→ 轮2「我叫什么名字？」 | ✅ 轮2 正确复述「阿雪」，说明历史消息真的参与 |
| 只读工具真实执行 | 问「我11月花了多少钱」，与 `/ledger/summary` 对账 | ✅ `TOOL_CALL_*` 事件完整，工具查出 `支出 88.88 元、共 1 笔`，与页面汇总一致 |
| 工具不会被误触发 | 问「你好，我叫阿雪」这类非账目问题 | ✅ 不产生 `TOOL_CALL`，只有文本事件 |
| 新建对话 | 点击「新建对话」后再提问 | ✅ 换新 threadId，旧消息不再出现 |
| 真实模型流式回复 | 配置有效 `MODEL_API_KEY` 后发送问题 | ✅ 阿里云百炼 `deepseek-v4.1-flash`，逐字流式返回 |
| 真实模型触发工具 | 问「我这个月花了多少钱」 | ✅ 模型主动调 `month_summary`，工具返回「支出 180.30 元，共 2 笔」，与 `/ledger/summary` 完全一致 |
| 真实模型多轮上下文 | 轮1「我叫阿雪，爱吃火锅」→ 轮2 追问 | ✅ 准确复述「阿雪」「火锅」，并说明只在本对话内记住 |

> 当前状态说明：**全部验证项均已实测通过**，包括真实模型。
>
> 真实模型走阿里云百炼的 OpenAI 兼容接口（`deepseek-v4.1-flash`），
> 流式回复、工具调用、多轮上下文三项都在真实模型下复验过，数字与后端接口一致。
>
> 仓库里仍保留 `compose.mock.yaml` 这套 Mock 方案：它用于在没有模型额度时
> 验证协议链路（CI、离线环境、或临时没有配额时），文档中标为 Mock 的结论
> 只证明链路通，不代表模型能力。

## 开发

### A. VS Code 开发容器（推荐）

仓库带 `.devcontainer/`（Python 3.13 + git + uv）。打开本仓库后 `Dev Containers: Reopen in Container`，
容器会按 `devcontainer.json` 执行 `uv sync --frozen`，之后在容器终端里：

```bash
uv run uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
uv run pytest
```

开发容器的命令级实测记录（`@devcontainers/cli` 构建、容器内工具版本、`uv sync --frozen`、16 条用例通过）见
[`docs/devcontainer-check.md`](docs/devcontainer-check.md)。

### B. 本机虚拟环境

```bash
# 需要先安装 uv：https://docs.astral.sh/uv/
uv sync --frozen
cp .env.example .env
export DATABASE_URL="sqlite:///$(pwd)/data/app.db"   # 本机跑时不要用容器内路径
uv run uvicorn app.main:app --reload --port 8000
```

## 第四天：Agent 评测与优化

基于第三天已运行的 Agent 建立评测基线、诊断并优化。完整记录见 `docs/day-4-agent-optimization.md`。

### 评测用例与运行方式

```bash
# 真实模型基线 / 复测（需 .env 配好 MODEL_API_KEY）
python tests/agent/run_eval.py --backend real --tag baseline
python tests/agent/run_eval.py --backend real --tag retest

# Mock 链路（无模型额度时验证协议与失败链路，非真实模型）
python tests/agent/run_eval.py --backend mock --tag baseline
```

- 用例集在 `tests/agent/cases.py`，12 个用例覆盖正常（3）、工具（2）、不需工具（1）、
  模糊（1）、超范围/安全（3）、失败（1，仅 Mock）、上下文（1）。
- 运行器自起**独立临时库**后端，不碰真实账本；运行前注入固定练习数据，保证基线/复测数据一致。
- 结果写入 `tests/agent/results/*.json`，含运行配置、逐例通过情况、工具调用、回复文本、
  耗时与 token 用量，已去敏（无密钥/令牌/密码）。
- `--backend mock` 额外自起本地 Mock 服务；**Mock 结果不能写成真实模型优化通过**。

### 本次优化

1. `fix(tools)`：`month_summary` 参数改为严格 `YYYY-MM` 校验并限制年份 2000—2100，
   非法输入返回可读错误（旧实现会把 `2026-1`、`9999-01` 静默接受）。
2. `test(agent)`：新增评测框架与 `tests/agent/test_tools.py` 边界回归（15 条）。

### 复现要点

- 真实模型基线/复测均为 11/11 通过、工具 10/10 正确；延迟受推理模型影响有波动，不作优化结论。
- 边界对照与前后数据见 `docs/day-4-agent-optimization.md` 第 4 节。

## 第五天：久坐活动助手

### 功能

1. 设置：工作时段、上午/下午可活动时段、免打扰时段（可跨零点）、每天安排次数、提醒开关、推迟后的默认处理。
2. 生成：按设置与当天已有安排生成待执行的活动，不覆盖已有操作；时段的排序与间隔由后端计算。
3. 操作：完成、推迟、今天不方便。推迟会找当天后面至少 15 分钟的空位；排不下时按偏好提示或顺延次日。
4. 统计：本周计划、完成、推迟、跳过数量，以及每天明细。
5. 提醒：页面内提示待处理活动，关闭提醒开关后不再返回提醒。

### 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET / PUT | /activity/settings | 读取 / 保存设置 |
| GET | /activity/day?date= | 当天安排、统计与提醒 |
| POST | /activity/day/generate | 按设置生成当天安排 |
| GET | /activity/suggestion?date=&target= | 生成建议（不落库） |
| POST | /activity/plans | 保存一批安排（确认建议或手动添加） |
| POST | /activity/plans/{id}/complete | 完成 |
| POST | /activity/plans/{id}/postpone | 推迟 |
| POST | /activity/plans/{id}/skip | 今天不方便 |
| GET | /activity/week?date= | 本周统计 |
| POST | /agent/activity | 活动助手 AG-UI 端点（需登录） |

字段、错误码与返回示例见 `docs/day-5-activity-assistant.md`。

### 时间与时区

库里存「日期 + 当天分钟数」，出参时拼成带固定偏移的 ISO 字符串（默认 `+08:00`）。这样 SQLite 不涉及时区换算，前端也不需要猜。换时区部署只需改 `APP_UTC_OFFSET_MINUTES`，不动已有数据。

### Agent 的权限边界

活动助手挂四个只读工具：当天安排、当前设置、建议生成、周统计。没有任何写操作工具。完成、推迟、跳过、保存建议都必须由用户在页面上点按钮，走 REST 接口，由与页面相同的业务层校验后写库。模型给出落在免打扰时段的时间时，保存会返回 409 并给出具体原因。

未配置 `MODEL_API_KEY` 时 `/agent` 与 `/agent/activity` 都不注册，其余接口照常可用。

### 容器

```bash
cp .env.example .env            # 设置 SEED_PASSWORD；需要对话再填 MODEL_API_KEY
docker network create intern-day-shared   # 只需一次，供前端 Runtime 访问本服务
docker compose up --build -d
docker compose ps               # 期待 api 为 Up (healthy)
```

容器内监听 `0.0.0.0:8000`，数据在命名卷 `intern-day-2-backend-data` 的 `/app/data/app.db`。

### 验证

```bash
# 登录
curl -s -X POST localhost:8000/auth/login -H 'Content-Type: application/json' \
  -d '{"username":"demo","password":"<你的练习密码>"}'

# 设置、生成、当天安排
curl -s localhost:8000/activity/settings -H "Authorization: Bearer $TOKEN"
curl -s -X POST localhost:8000/activity/day/generate -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"target":2}'
curl -s localhost:8000/activity/day -H "Authorization: Bearer $TOKEN"
```

`POST /agent/activity` 无令牌时返回 401，令牌无效时也不会进入模型调用。

## 第二周第一天：Redis + ARQ 每日活动总结

### 三个组件的分工

Redis、队列和业务数据库不是一回事：

- **Redis** 存队列、调度状态与任务结果。它记住「谁要生成哪一天的日报、任务排到没有、上次结果是什么」，重启后还能恢复。队列数据有过期时间，不属于长期业务记录。
- **业务数据库（SQLite）** 存用户、活动安排、操作事件和已生成的日报。日报一旦成功保存就长期有效，刷新页面或重启 API 都能查到。Redis 里的任务结果不能代替它。
- **ARQ Worker** 是独立进程，负责按 cron 投递任务、从队列取任务并执行。API 只投递任务后立即返回，不等待模型，也不在请求线程里生成日报。

API 和 Worker 共用同一个后端镜像、同一份 `DATABASE_URL` 和同一个数据卷，但启动命令不同（`uvicorn` 对 `python -m app.worker`）。进程分开的好处是模型调用慢或失败不会拖住 HTTP 请求，Worker 重启也不影响 API 在线。

### 启动与持久化

```bash
docker network create intern-day-shared   # 若还没有
cp .env.example .env                      # 设置 SEED_PASSWORD，需要日报再填 MODEL_API_KEY
docker compose up --build -d
docker compose ps                         # api / worker / redis 三个服务都应在运行
docker compose logs -f worker             # 看调度、入队、执行与保存日志
```

四个服务：`web` 在前端项目，`api`（8000）、`worker`、`redis` 在本项目。Redis 由 `Dockerfile.redis` 安装 Debian 官方 `redis-server` 包运行，数据在命名卷 `intern-day-2-backend-redis-data` 的 `/data`，开启了 appendonly 与定时快照。Redis 只加入容器内部网络，没有映射公网端口；本机调试可临时加 `127.0.0.1:6379:6379`。

### 日期与统计口径

统一用 Asia/Shanghai。日报日期指记录所属的自然日，生成时间单独存 `generated_at`。默认每天 **00:05** 生成前一天的完整总结，例如 12 月 3 日 00:05 处理的是 12 月 2 日 00:00 到 12 月 3 日 00:00 之前的记录。Worker 的 `timezone` 显式设为东八区，不读容器默认时区。

- 计划数按 `scheduled_on` 归属当天。跨日推迟会在次日生成一条 `rollover` 来源的安排，它只是同一活动的另一种时间表示，统计时排除，避免一次推迟变成两天各一条计划。
- 完成、跳过、未完成按安排当时的状态统计。
- 推迟次数来自 `activity_events` 里的 postpone 事件，按事件发生的本地日期归属。它是**操作次数**，可能与完成数重叠，不参与「计划数 = 完成 + 跳过 + 未完成」的加总。
- 当前没有用户自报久坐时长的入口，日报固定显示「未记录久坐时长，无法判断实际久坐情况」。这不是「久坐 0 分钟」，也不是从活动状态反推的久坐时间。

### 任务链路

```text
cron 00:05 → schedule_daily_reports（确定目标日期，逐个用户投递）
           → generate_daily_report(user_id, report_date)
           → 读库统计（短事务）→ Agent 写回顾与建议 → 校验 → 写回日报
```

任务参数只有用户 id 和日期，不含密码、Token 或整段敏感数据。稳定 job_id 是 `daily-report:<user_id>:<date>`，减少重复入队；数据库 `(user_id, report_date)` 唯一约束才是幂等的最终保障。已有成功日报直接复用；临时异常最多重试 3 次，最终失败写 `failed` 和简短原因，不保存编造的总结。调度面向所有已注册用户：当天没有活动记录的用户也会生成一份日报，由 Agent 明确写「当天没有活动记录，数据不足」，不会让页面永远停在「尚未生成」。任务结果在保留期内（`keep_result` 1 小时）也不影响失败后补跑：入队被旧结果键挡住时，会先确认旧任务已结束，清掉旧键后重新入队；任务仍在排队或执行中则如实返回 `already_queued`。

### 手动补跑与演示调度

```bash
# 补跑某一天（只能操作当前登录用户，未来日期返回 422）
curl -s -X POST localhost:8000/summary/daily/trigger \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"date":"2026-11-30"}'

# 查询；省略 date 时默认最近一个已结束自然日
curl -s localhost:8000/summary/daily -H "Authorization: Bearer $TOKEN"
```

手动接口入队后立即返回 `queued` / `already_queued` / `already_reported`；Redis 不可用时返回 503，不会假装入队成功。

要看自动调度，把 `SUMMARY_CRON_HOUR=-1` 写进 `.env` 并重启 worker，cron 会每分钟触发一次，日志里能看到调度、入队、执行、保存四步。演示完改回 `0` / `5` 并重启 worker 恢复默认。服务停机期间漏掉的日期不会自动补跑，可用上面的手动接口按日期补。

### 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/summary/daily?date=` | 查询日报，缺省为昨天；未生成时返回 `state=missing` |
| POST | `/summary/daily/trigger` | 补跑指定日期，立即返回任务状态 |

日报只按当前登录身份查询，修改 URL 里的日期也读不到别人的记录。

## 第二周第三天：自定义活动模板

用户可以保存常用活动，并在安排当天活动时复用，前后端形成真实闭环。

- 新增表 `activity_templates`：`user_id`、`activity_type`、`title`、`description`、`duration_minutes`（可空，仅作参考，可自行调整）、`archived_at` 与时间戳。启动时 `create_all` 自动建新表，不改现有活动表结构，旧数据不受影响，可重复部署。
- 归档只写 `archived_at`，不物理删除。从模板创建活动时把名称、说明、类型复制成一条普通 `ActivityPlan`（`source='template'`），因此归档或编辑模板不会影响既有活动与日报统计。
- owner 一律取登录身份，请求体里的 `user_id` 不参与归属；他人模板与不存在统一返回 404。
- 时间格式、可活动时段、免打扰、重复时间等校验复用 `activity_service.create_plans`，失败时不写入任何半条活动。

### 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/activity/templates` | 当前用户未归档模板列表 |
| POST | `/activity/templates` | 新增模板（201） |
| PUT | `/activity/templates/{id}` | 编辑模板；归档后返回 409 |
| POST | `/activity/templates/{id}/archive` | 归档模板；重复归档返回 409 |
| POST | `/activity/plans/from-template` | 按模板创建活动（201，`source=template`） |

`from-template` 入参 `{template_id, scheduled_at}`：模板不存在或属于他人返回 404；模板已归档、时间冲突、免打扰或时段外返回 409 且文案可直接展示；时间格式错误返回 422。

## 测试

```bash
uv run pytest          # 或 .venv/Scripts/python.exe -m pytest
```

87 条用例：

- 16 条登录/记账回归：登录链路、鉴权分支（无令牌 / 伪造 / 非 Bearer / 空令牌）、令牌过期、退出后旧令牌失效、记账 CRUD 与汇总、越权删除、金额与月份参数校验。
- 15 条 Agent 工具边界回归（`tests/agent/test_tools.py`）：`month_summary` 的身份隔离与参数范围。
- 23 条活动助手回归（`tests/test_activity.py`）：排程纯函数（时间解析、窗口裁剪、跨零点免打扰、间隔、推迟位移下界、窗口排满）与接口（设置校验、生成与重复生成、完成与重复完成 409、推迟与排满 409、跳过、免打扰内 409、时段外 409、未知类型 422、他人记录 404、建议不落库、确认保存、周统计口径、提醒开关）。
- 27 条每日总结与队列回归（`tests/test_summary.py`、`tests/test_summary_api.py`、`tests/test_queue.py`）：统计口径、幂等与补跑重试、无记录用户调度。
- 6 条活动模板回归（`tests/test_templates.py`）：新增/列表/编辑/归档持久化、输入校验、owner 隔离与请求体 `user_id` 注入、归档后历史活动与统计保留、从模板创建活动的推迟/跳过、异常时间不产生半条活动。

## 数据保存

`compose.yaml` 把 `/app/data` 挂到命名卷 `intern-day-2-backend-data`：

- `docker compose down` **不丢**数据，重启后账目、活动设置与安排、用户仍在；
- 会话也存在同一个库里，所以重启后未过期的令牌依然有效；
- `docker compose down -v` 才会彻底清空，下次启动重新建表并重建练习账号。

## 自测记录

| 检查项 | 操作 | 实际结果 |
| --- | --- | --- |
| 开发容器 | 构建 `.devcontainer` 镜像，容器内执行 `uv sync --frozen`、`uv run pytest` | 依赖安装成功，16 项用例通过 |
| 容器启动 | `docker compose up --build -d` + `docker compose ps` | `Up (healthy)`，`/health` 返回 `{"status":"ok"}` |
| 健康检查 | `curl /health` | `200`，不需要登录 |
| 正常登录 | 正确账号密码 | `200`，返回令牌、过期时间与用户信息 |
| 无效登录 | 错误账号 / 错误密码 | 均 `401`，提示统一为「账号或密码错误」 |
| 参数校验 | 空账号、空对象、超长字段 | `422`，返回字段级错误 |
| 当前用户 | 携带令牌访问 `/auth/me` | `200`，只返回 id、username、created_at |
| 未授权访问 | 无令牌 / 伪造令牌 / `Basic` 头 | 均 `401` |
| 凭证过期 | 将会话 `expires_at` 改到过去 | `401`，且过期会话行被清理 |
| 退出登录 | 退出后再用旧令牌 | `401` |
| 自选功能 | 新增收入与支出、按月查询、删除 | 汇总与列表数值一致；删除他人记录 `404` |
| 重启验证 | `docker compose down` 后再 `up -d` | 服务恢复，账目数据保留 |
| 活动助手（第五天） | 生成 3 条安排 → 完成 → 推迟 → 跳过 → 刷新 | 状态依次为 completed / postponed(14:50→15:05) / skipped，刷新后不变 |
| 免打扰校验 | 手动添加 12:30（免打扰 12:00—13:30） | `409`：「12:30 落在免打扰时段（12:00—13:30）内」 |
| 建议不落库 | `GET /activity/suggestion` 后再查当天 | 建议条数为 0 变化，确认保存后才有记录 |
| 容器内 Agent | 容器链路对话「今天还剩几条没完成」 | 正确读到 1 条未完成、1 条已完成，页面无 JS 错误 |

自动化结果：`pytest` 全部通过（第二周新增统计、幂等、接口权限与入队失败用例）。

实际执行的命令与响应见 [`docs/verification.md`](docs/verification.md)，接口总览截图见
[`docs/screenshots/01-swagger.png`](docs/screenshots/01-swagger.png)。

## 已知取舍

- 用 SQLite 单文件，未引入独立数据库；并发写入压力不在一天练习范围内。
- 会话表没有定时清扫任务，只在命中过期会话时顺手删行；用户量小时足够。
- 前后端是两个独立 Compose 项目，容器之间没有服务发现，靠浏览器直连宿主机端口联调；
  生产环境更常见的是 Nginx 反向代理统一入口。
- 未做限流与登录失败次数限制，练习场景未引入。
- 日报的自动调度只处理「昨天」，服务停机期间漏掉的日期需要手动补跑，没有做补偿调度。
- Redis 练习环境不开密码，只绑容器网络；不要把它暴露到公网或共享网络。
- 跨日顺延的安排标为 `rollover`，不计入次日计划数；这种安排若在次日完成，也不会计入次日日报的完成数。
