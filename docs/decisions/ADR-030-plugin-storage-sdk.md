# ADR-030：插件统一存储 SDK（v1 精简版）

- 状态：提议（Proposed，未实施）
- 日期：2026-11-25
- 关联：ADR-014、ADR-021、ADR-022、ADR-028
- 定位：SDK 只做三件事——**给连接、跑迁移、做备份**；其余交给业务或现有框架。

## 1. 背景

`private_metadata` 的 `actress-map.json` 约 13 MB / 29,939 条，当前每次修改全量读、全量写、全量备份；`enrich_snapshot` 每条快照 `json.load`（`processors/adult.py:72`）；wikidata 每 5 分钟 backfill 后无条件触发全库 NFO `rglob`（`plugin.py:301-307`、`actress_apply.py:46-51`）；备份由业务随手 `copy2`，历史约 4,748 份 / 60 GB，已批准并清理。

本机 checkout 的数据只有 127 条 / 21 KB，无法复现生产容量；代码路径与调度行为已复核。容量、性能和备份数量必须在生产数据副本上验收。

## 2. 决策

- **每插件一个 SQLite**：`data/plugins_data/<plugin_id>/storage.sqlite3`。
- **实现层用 SQLAlchemy 2.x Core**（项目已有 2.1.9），不引入 ORM，不向插件暴露 Engine/Session。
- **公共 API 只有 `ctx.storage`**，单文件 `src/app/plugin_sdk/storage.py`（目标 250–350 行）。
- **不预建 MySQL/Postgres 脚手架**；SQLAlchemy URL 留替换点，v1 只实现 SQLite。
- **多实例暂不开启**：本期只做 SQLite 单实例；MySQL/Postgres 不在 Phase 1–2 范围。
- **不做跨插件共享**；需要时由 owner 提供只读 API。
- **SDK 不管分布式锁**；跨进程互斥由业务使用现有 `distributed_lock`。
- **v1 只承诺本地盘**：默认显式 WAL；非本地盘显式设 `NEXUS_PLUGIN_STORAGE_JOURNAL=delete`，SDK 不自动探测/切换。

## 3. 最小契约

```python
@dataclass(frozen=True)
class Migration:
    version: int
    sql: str | Sequence[str]   # 每条一个语句；SDK 逐条执行


class PluginStorage:
    @property
    def path(self) -> Path: ...          # 只读

    @contextmanager
    def begin(self) -> Iterator[Connection]:
        """SQLAlchemy Core Connection；退出自动 commit / rollback。读也用它。"""

    def migrate(self, migrations: Sequence[Migration]) -> None:
        """按 version 升序执行；PRAGMA user_version 记录进度；只前向。"""

    def backup(self, keep: int = 3) -> Path | None:
        """SQLite 在线备份到 data/backups/plugins/<id>/；保留最近 keep 份。"""

    def close(self) -> None:
        """engine.dispose()。"""
```

插件用法：

```python
from sqlalchemy import text

with ctx.storage.begin() as conn:
    conn.execute(
        text("INSERT INTO actress(id, name) VALUES (:id, :name)"),
        {"id": actress_id, "name": name},
    )

ctx.storage.migrate([
    Migration(1, "CREATE TABLE actress (...)"),
    Migration(2, "CREATE TABLE work (...)"),
])

ctx.storage.backup(keep=3)
```

- 普通 SQL 一律 `conn.execute(text(...), {...})`，为未来方言留路。
- `exec_driver_sql` 只用于 PRAGMA / 备份 / migration 这类 SQLite 专有语句；migration SQL 本身是方言相关的。
- `begin()` 内部用 AUTOCOMMIT 连接统一发 `BEGIN IMMEDIATE`，读也用它；不新增 API，避免 deferred 升级成 `SQLITE_BUSY_SNAPSHOT`。

约束：

- `begin()` 是唯一的读写入口；不在 SDK 里提供 KV、savepoint、export/import、stats、错误体系、通用 upsert。
- 读也用 `begin()`，避免插件自己管理连接生命周期。
- `migrate()` 在插件启用/加载时调用；`user_version` 高于代码最大版本时直接报错。
- `backup()` 不生成 manifest、不算 sha256、不提供恢复 API。
- `close()` 由新增的 `PluginContext.close()` 调用；卸载默认不删数据。

## 4. 连接与并发

- 每插件一个 Engine，`NullPool`。**Engine 初始化时设置一次** `journal_mode`（默认 `WAL`；非本地盘显式 `delete`），失败直接报错，不在 connect 时按瞬时锁错误切换。
- connect 事件只设 `foreign_keys=ON`、`busy_timeout=5000`、`synchronous=NORMAL`。
- `unload` 时 `engine.dispose()`；模块级 `os.register_at_fork(after_in_child=...)` 清理子进程继承的 Engine。
- 并发只靠 SQLite 事务 + `busy_timeout`。SDK 不重试、不建锁、不做锁续租。
- 跨进程读改写需要互斥时，插件自己拿 `distributed_lock`；这是业务决定，不是 SDK 功能。
- 多机共享同一个 SQLite 文件不在 v1 支持范围；将来换后端由系统 env 的 SQLAlchemy URL 决定。
- 生命周期目前缺失：需新增 `PluginContext.close()`（`storage.close()`），并在 `sandbox.unload()` 的 `on_disable` 之后、`_cleanup_modules` 之前对 `ctx` 调用（即使 instance 不存在）；`reload()` 走 `unload()` 自然覆盖。

## 5. 迁移与备份

迁移：

- `Migration(version, sql)` 列表，`PRAGMA user_version` 记录已执行版本。
- 只前向；不引入 Alembic-per-plugin，不做 checksum。
- migration 禁止 `VACUUM`、`journal_mode` 或不能在事务内执行的 PRAGMA；命中直接报错。
- 不自动备份；**升级前手动备份**。
- 迁移失败保留当前 `user_version` 和已执行内容，插件加载报错，由人工处理。

备份：

- 框架级定时任务调用 `ctx.storage.backup(keep=3)`，任务走 `start_job`，复用现有 `scheduler:lock`。
- 默认用 `sqlite3.Connection.backup()` 在线备份到 `data/backups/plugins/<plugin_id>/`；`VACUUM INTO` 仅作方言兜底，禁止复制主文件。
- 保留最近 3 份；不写 manifest。备份目标必须不存在；失败清理临时文件。
- 恢复 = 停插件、移除 `-wal`/`-shm`、用备份替换 `storage.sqlite3`、启动。

## 6. `private_metadata` v1

保留五张业务表 `actress`、`actress_alias`、`work`、`work_actor`、`actress_work`，加一张单行 `state` 表；字段见设计文档。

关键约束：

- `actress.id` 不可变；改名只改 `actress.name`，不换主键。`actress.name_norm` 唯一，用于 canonical 查找和跨表冲突检查。
- `work` 存 `root_id + rel_path`，`id = hash(root_id + "\0" + rel_path)`；绝对路径运行时解析，不因挂载点变化失效。
- `actress.revision` 每次资料变更 +1；`actress_work.applied_revision` 记录该关系已应用版本。apply 只处理 `revision > applied_revision` 或 `work_actor.name_norm` 命中的 work，并只重建这些 work 的链接；`(applied_revision)` 建索引。
- `work` 增加 `content_id`（NFO uniqueid/文件名），用于查快照修复 raw_name；解析不到进 unfixed。
- `work_actor.raw_name` 保留 NFO 的原始演员名；apply 时从 raw_name 重新映射，因此删除别名/演员后能回退。重索引遇到已知 canonical 不覆盖已有 raw_name，无原 raw 则标 unfixed。
- 迁移时先用旧 JSON 别名和 `content_id` 对应快照 credits 修复“已被改写成 canonical 的 raw_name”；修不了的列出人工处理，禁止直接冻结 canonical。
- `state` 单行表（`dirty_from`、`dirty_names`）与业务数据同事务写入；`dirty_names` 必须含删除/改名演员的 canonical `name_norm` 和全部 alias `norm`，不能只加别名。apply 读取后比较再清空，变了保留并再跑一轮。
- apply 是独立调度任务，不 spawn 匿名线程；管理写只写 `state`。`_backfill_wikidata_aliases` 仅在 `updated > 0` 时 dedupe/merge 并写 `state`。
- 每日 reconcile 只 `stat(root_id + rel_path)`：mtime/size 变化则重索引并标 dirty，文件不存在则删 work；不读未变化 NFO。
- 管理写操作（save/delete/merge/import）需要业务锁；SDK 不提供。
- 迁移期保留 `actress_storage=json|sqlite` 开关，失败可切回 `json`；该开关属于插件，不属于 SDK。

## 7. 运行边界（不是 SDK 功能）

这些问题保留但不在 SDK 里解决：

- `register_smart_cron` 直接 `add_job`，绕过 `scheduler:lock`；需要互斥的插件用 `distributed_lock` 或改走 `start_job`。
- 插件手动 `run()` 的 `plugin:run:<id>` 锁不覆盖实际执行；需单独修复。
- 任务内 spawn 线程会在函数返回后逃逸调度锁；apply 改为独立任务。
- `backup_v2` 直接复制 `plugins_data`，会拿到活动 SQLite + WAL 的不一致文件；系统备份需排除活动库或先调用插件备份。
- `actress.id` 一旦发布不能改；旧 JSON key 作为 id 迁移。
- NFO 应用从 `work_actor.raw_name` 重算，不能把 canonical 名写回 raw_name。
- 管理 API 写操作没有分布式锁；多 worker 下需业务锁 + DB 事务。

## 8. 非目标

不做：KV、savepoint、iter_query、changed_since、export/import、purge、stats、epoch/token、CAS、错误分类、慢查询日志、通用 upsert、manifest/sha256、跨插件共享、Redis 方案、MySQL/Postgres 脚手架、Alembic-per-plugin、自动迁移备份、恢复 API。

## 9. 验收

- `storage.py` 250–350 行；公共 API 仅上述 5 项。
- 迁移：空库建表、逐版本升级、重复 migrate 幂等、`user_version` 超前报错。
- 备份：`Connection.backup()` 在 WAL 下成功、目标存在/失败清理临时文件、保留 3 份。
- 卸载：`PluginContext.close()` 在 `on_disable` 后调用，`engine.dispose()`；数据默认保留。
- `private_metadata`：30k JSON 导入 parity；canonical raw_name 修复报告已输出；`enrich_snapshot` 不再读 JSON；apply 只处理 revision/name 命中的 work；删除别名/演员后 NFO 可回退。
- 多进程：4 进程并发写不出现未处理 `database is locked`；`integrity_check=ok`。
- 性能建议：30k 导入 < 15 s；冷启动索引 < 300 ms；单条查询 < 1 ms；`enrich_snapshot` 额外 p95 < 2 ms；备份 < 2 s。

## 10. 风险与已决议

风险：

- WAL 在非本地盘失效；v1 只保证本地盘和单机多进程。
- v1 已知限制：`begin()` 读也发 `BEGIN IMMEDIATE`，读事务会短暂阻塞写；接受此代价以换取不升级成 `SQLITE_BUSY_SNAPSHOT`。
- 迁移无 checksum；修改已发布 migration 视为事故，靠评审和手动备份兜底。
- 备份无 manifest；恢复靠人工确认文件版本。
- 无跨插件共享；确有需求时再加 owner API。

已决议：

1. **多实例暂不开启**：本期只做 SQLite 单实例；MySQL/Postgres 不在 Phase 1–2 范围，仅保留 SQLAlchemy URL 替换点。
2. **旧 `.bak-*` 已清理**：生产已删除 163 个最近文件（约 2.2 GB），加上此前清理的 4,585 个，累计约 60 GB；迁移前确认不再产生新的 `.bak-*`。
3. **NFO 运行级备份保留 3 次**：不再使用单文件 `.bak-actor-auto` 作为常规路径。
4. **每插件存储备份默认 3 份**：`backup(keep=3)`，框架任务和验收统一按 3 份。
