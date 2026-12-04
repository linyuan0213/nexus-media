# ADR-029：季/集统一数字模型

- 状态：已采纳（分阶段落地中）
- 日期：2026-11-21
- 关联：ADR-021（多用户数据归属）、ADR-026（媒体生命周期读模型）

## 1. 背景与问题

历史上季/集在库内、事件、解析器和 API 之间混用字符串，导致同一季出现
`"23"` / `"S23"` / `"Season 23"` 等多种表示。近期真实故障：转移事件携带
`season=23`，订阅表存 `SEASON="S23"`，旧逻辑用 `SEASON == "23"` 比较，
导致转移完成后订阅进度不更新、不 finalize、不删除。

临时方案在各处做“候选值匹配”（`S23` / `23` / `S3`）只能缓解，无法根治。
本 ADR 规定：**季和集在领域、事件、仓储内部一律是整数；字符串只用于显示和
解析入口的一次性转换。**

### 1.1 现状问题矩阵

| 文件/表 | 字段 | 旧表示 | 用途 | 问题 |
| --- | --- | --- | --- | --- |
| `SUBSCRIBE_TVS` | `SEASON` | `"S23"` / `"23"` / `""` | 订阅季号 | 字符串比较、唯一索引依赖 |
| `SUBSCRIBE_HISTORY` | `SEASON` | `"S23"` | 完成历史季号 | 去重/查询不稳定 |
| `SUBSCRIBE_TORRENTS` | `SEASON` / `EPISODE` | `"S23"` / `"E02"` | RSS 种子去重 | 集号不参与数值比较 |
| `SUBSCRIBE_TV_EPISODES` | `EPISODES` | `"22"` / `"1,2,3"` | 缺失集列表 | CSV 字符串，仅在边界转 int |
| `TRANSFER_HISTORY` | `SEASON_EPISODE` | `"S23 E02"` / `"S23 E01-E05"` / `"S23"` | 转移历史 | 业务查询靠 `LIKE`/正则 |
| `DOWNLOAD_HISTORY` | `SE` | `"S23 E02"` | 下载历史 | 去重/连续集计算靠字符串 |
| `SEARCH_RESULT_INFO` | `SEASON` / `EPISODE` / `ES_STRING` | `"S23"` / `"E02"` | 搜索结果 | 分组/过滤靠字符串 |
| `LIBRARY_MEDIA_METADATA` | `SEASON` / `EPISODE` | `"S23"` / `"E02"` | 库内元数据缓存 | 无稳定数值键 |
| `MediaEpisodeTransferredPayload` | `season` | `"23"` | 订阅进度事件 | 事件不是数字，消费方自行解析 |
| 各 service/handler | 局部解析 | `replace("S","")`、`split("E")` | 订阅/转移/下载 | 解析逻辑分散，易漏格式 |

`MEDIA_LIFECYCLE`（`SEASON` / `EPISODE`）与 `MEDIA_SERIES_SEASON`
（`SEASON_NUMBER`）已经是整数，不在本次改造范围内，只作为目标模型参考。

## 2. 目标模型与边界规则

### 2.1 统一入口

所有季/集解析、格式化必须经过 `app/domain/season.py`：

- `season_number(value) -> int | None`
- `season_numbers(value) -> list[int]`（支持 `S01-S03`）
- `season_key(value) -> str`（`S##`，仅显示/兼容）
- `season_label(value) -> str`
- `episode_number(value) -> int | None`
- `episode_range(value) -> (start, end)`
- `episode_label(start, end) -> str`
- `season_episode_label(season, episode, end) -> str`
- `parse_season_episode(value) -> (season, episode_start, episode_end)`
- `parse_episode_numbers(value) -> list[int]`
- `serialize_episode_numbers(values) -> str`（仅存储编码）

禁止在业务层出现 `replace("S", "")`、`lstrip("S")`、`int(str(...))` 形式的
季号解析。

### 2.2 各层规则

| 层 | 规则 |
| --- | --- |
| 解析入口（站点/种子名） | 允许读取显示字符串，但立即转为数字；只转换一次 |
| 领域实体/事件 | 季 `season_number: int`，集 `episode_number: int`，范围 `episode_end: int \| None` |
| 仓储查询 | 一律使用 `*_NUMBER` 数值列；不得用旧字符串列做业务比较 |
| 数据库 | 新增 `SEASON_NUMBER` / `EPISODE_NUMBER` / `EPISODE_END`；旧列保留为显示字段 |
| API/DTO | 可返回 `season` / `season_episode` 显示字符串，同时提供 `season_number` / `episode_number` / `episode_end` |
| 前端 | 提交可用数字或显示字符串；展示优先使用后端返回的 label/显示字段 |

### 2.3 季包、范围、未知

- 季包（`S23`）：`season_number=23`，`episode_number=NULL`，`episode_end=NULL`。
- 单集（`S23 E02`）：`(23, 2, 2)`。
- 范围（`S23 E01-E05`）：`(23, 1, 5)`。
- 纯季号（旧列 `"23"`）：视为季号，不当作集号。
- 无法解析：数值列留空，旧显示字符串原样保留，不静默丢失。
- 电影/无季集：数值列 `NULL`。

## 3. 迁移映射

Alembic revision：`a7d1434b2c63`（`season episode numeric model`）。

新增列：

| 表 | 新增列 |
| --- | --- |
| `SUBSCRIBE_TVS` | `SEASON_NUMBER` |
| `SUBSCRIBE_HISTORY` | `SEASON_NUMBER` |
| `SUBSCRIBE_TORRENTS` | `SEASON_NUMBER`、`EPISODE_NUMBER`、`EPISODE_END` |
| `TRANSFER_HISTORY` | `SEASON_NUMBER`、`EPISODE_NUMBER`、`EPISODE_END` |
| `DOWNLOAD_HISTORY` | `SEASON_NUMBER`、`EPISODE_NUMBER`、`EPISODE_END` |
| `SEARCH_RESULT_INFO` | `SEASON_NUMBER`、`EPISODE_NUMBER`、`EPISODE_END` |
| `LIBRARY_MEDIA_METADATA` | `SEASON_NUMBER`、`EPISODE_NUMBER`、`EPISODE_END` |

回填规则：

| 旧值示例 | 新值 |
| --- | --- |
| `"S23"` / `"23"` / `"Season 23"` / `"第23季"` | `SEASON_NUMBER=23`，显示列规范化为 `"S23"` |
| `"S23 E02"` / `"S23E02"` | `(23, 2, 2)`，显示 `"S23 E02"` |
| `"S23 E01-E05"` / `"S23E01-E05"` | `(23, 1, 5)`，显示 `"S23 E01-E05"` |
| `"S23"`（季包） | `(23, NULL, NULL)` |
| `"22,23"`（缺失集 CSV） | 保持 `EPISODES="22,23"`，读取时用 `parse_episode_numbers` 转 int |
| `""` / `NULL` / 无法解析 | 数值列 `NULL`，显示列原样保留 |

其他约束：

- SQLite 与 MySQL 均支持新增 nullable int 列；`downgrade` 使用
  `batch_alter_table` 删除列，兼容不支持直接 `DROP COLUMN` 的 SQLite 版本。
- 迁移不做删除，旧显示列可随时回滚读取。
- 迁移前不重写业务数据，只回填数值列并规范化可解析的显示值。

## 4. API / 前端兼容策略

- 新增数值字段命名：`season_number`、`episode_number`、`episode_end`。
- 保留显示字段：`season` / `season_episode` / `se` / `es_string`。
- 前端请求 `season` 可传 `int` 或 `"S23"`，后端在 API 边界统一转数字。
- 订阅列表/转移历史/下载历史同时返回显示字符串与数值字段；前端不需要解析字符串。
- 旧客户端继续读取显示字段不受影响。

## 5. 分阶段实施

1. **领域层**：新增 `app/domain/season.py` 数字模型；`episode_utils` 委托解析。
2. **数据库**：新增数值列 + 回填迁移（本 ADR revision）。
3. **订阅链路**：订阅查询/进度/缺失集/完成定稿全部使用 `SEASON_NUMBER`；
   转移完成事件改为携带 `season_number`。
4. **转移/下载链路**：转移历史、下载历史写入数量列；连续集计算优先读数值列。
5. **搜索/媒体库**：搜索结果、库内元数据写入数量列。
6. **API/DTO**：补充数值字段，保留显示字段。
7. **清理**：移除业务层字符串比较与手写解析。

当前已完成第 1–5 的核心链路与第 6 的部分字段；`SUBSCRIBE_TV_EPISODES`
仍以 CSV 作为集合编码（非业务比较字符串），后续可评估独立子表。

## 6. 回滚策略

- 迁移 `downgrade` 删除新增数值列，旧显示列保留，应用可回退到旧版本读取。
- 新旧代码可共存：旧代码只读显示列；新代码在数值列为空时对旧数据做一次性
  解析兜底（仅迁移过渡期，后续可移除）。
- 不在迁移中删除/重写历史记录，避免不可逆数据丢失。

## 7. 验证

- `uv run ruff check src tests`
- `uv run pyright src/ tests/`
- `uv run pytest tests/ -q`
- 临时库 `uv run alembic upgrade head`、`uv run alembic check`
- 前端如有字段改动：`pnpm --dir apps/nexus-media exec vue-tsc --noEmit --skipLibCheck`

## 8. 风险与未覆盖项

- `SUBSCRIBE_TV_EPISODES.EPISODES` 仍为 CSV 编码，但所有读写已通过
  `parse_episode_numbers` / `serialize_episode_numbers`，不参与字符串比较。
- 订阅表唯一索引仍建立在显示列 `SEASON` 上；新写入始终使用规范 `S##`，
  数值列另建普通索引。后续可评估迁移为 `SEASON_NUMBER` 唯一索引。
- 部分第三方站点解析器内部仍保留字符号格式化逻辑，属于解析入口，不进入业务比较。
- 旧数据在迁移失败/无法解析时数值列为空，业务层保留显示列兜底；应在后续版本
  观察 `SEASON_NUMBER IS NULL` 的残留量并清理。
