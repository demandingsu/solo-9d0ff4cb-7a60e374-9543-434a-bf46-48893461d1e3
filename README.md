# 食双星守候计划 API (Eclipsing Binary Watch Planner)

天文社守候食双星的登记与排程服务：登记一次已观测到的变暗时刻和最多 16 个
整数分钟候选周期；随后按观察单逐张筛选周期，并基于最多 20 段互不重叠的可用
时段，给出总守候分钟数最少、能命中所有剩余周期的组合。

技术栈：FastAPI + SQLite（标准库 `sqlite3`，无 ORM），Docker Compose 启动，
交互式文档在 `/docs`。

## 领域约定

- 登记时固定**首次已见变暗**的分钟编号 `seen_minute`。对候选周期 `p`，之后
  每隔一个周期预测一次变暗，时刻为 `seen_minute + k*p`（`k = 0,1,2,...`）。
- 观察单与可用时段均采用**半开区间 `[start, end)`**：含起始分钟，不含结束分钟。
- 一张观察单与周期 `p` 吻合，当且仅当该区间内 `p` 的全部预测变暗时刻，
  与单上记录的变暗时刻集合**完全一致**。空列表表示"守候了但没看到"，同样
  参与筛选（预测了却没记录 => 该周期被排除）。
- 只保留与**每张**观察单都吻合的周期。
- 补录若会排除所有剩余周期，则整单拒收（HTTP 409），事务回滚，原记录不变；
  并发补录由进程内写锁 + `BEGIN IMMEDIATE` 事务串行化，同样遵守此规则。
- 排程是一个加权集合覆盖问题（权重 = 时段长度）。因周期最多 16 个、时段
  最多 20 段，使用位掩码动态规划求全局最优的最短总守候分钟数；平局时按
  时段数更少、再按索引字典序更小来确定性打破。
- 排不出时，返回没有任何时段能命中的周期清单（`unhittable_periods`）。

## 快速开始（Docker Compose）

```bash
docker compose up --build
# 打开交互式文档
open http://localhost:8000/docs      # Linux 可用 xdg-open
```

SQLite 数据文件持久化在命名卷 `eclipse-data`（容器内 `/data/observatory.db`）。
停止并清空数据：

```bash
docker compose down            # 保留数据卷
docker compose down -v         # 连同数据卷一起删除
```

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/register` | 登记已见变暗分钟与 1..16 个互异正整数候选周期（仅可登记一次） |
| POST | `/api/sheets` | 补录一张观察单（半开区间 + 全部变暗时刻，空列表表示没看到）；会清空周期集则 409 拒收 |
| GET  | `/api/status` | 当前登记、候选/幸存周期与全部观察单 |
| POST | `/api/plan` | 传入最多 20 段互不重叠时段，返回最短守候组合或不可命中周期 |
| GET  | `/docs` | Swagger UI 演示页（`/` 会重定向到这里） |

### 请求示例

```bash
# 1. 登记：第 100 分钟见过变暗，候选周期 3/4/5/6 分钟
curl -X POST localhost:8000/api/register -H 'Content-Type: application/json' \
  -d '{"seen_minute":100,"candidate_periods":[3,4,5,6]}'

# 2. 补录空场观察单：[101,106) 内没看到变暗（只有周期 6 能吻合）
curl -X POST localhost:8000/api/sheets -H 'Content-Type: application/json' \
  -d '{"start_minute":101,"end_minute":106,"seen_dimmings":[]}'

# 3. 排守候计划
curl -X POST localhost:8000/api/plan -H 'Content-Type: application/json' \
  -d '{"windows":[{"start_minute":112,"end_minute":114},{"start_minute":200,"end_minute":202}]}'
```

### 校验规则（返回 422）

- 候选周期：1..16 个、正整数、互不相同。
- 观察单：`end > start`；变暗时刻必须落在 `[start, end)` 内且不重复。
- 排程时段：最多 20 段、两两不重叠（半开区间，端点相接允许）。

## 本地开发与自测

```bash
pip install -r requirements.txt
pip install pytest httpx

# 测试使用独立临时数据库，不影响真实数据
DB_PATH=/tmp/local.db uvicorn app.main:app --reload
python -m pytest tests/ -v
```

## 项目结构

```
app/
  main.py       FastAPI 路由与事务边界
  services.py   纯领域逻辑：预测、周期筛选、位掩码 DP 排程
  database.py   SQLite 连接、建表、写锁与即时事务
  models.py     Pydantic 请求/响应模型与入参校验
tests/
  test_app.py   19 个端到端自测（含空场补录、拒收、并发、排程）
Dockerfile, docker-compose.yml, requirements.txt
```
