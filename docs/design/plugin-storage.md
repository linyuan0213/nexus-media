# 插件存储设计（v1）

- 关联：ADR-030（v1 精简版）
- 范围：`src/app/plugin_sdk/storage.py`、`private_metadata` 插件迁移
- 原则：SDK 只给连接、跑迁移、做备份；不做 KV、导入导出、共享、恢复 API、错误分类。

## 1. `storage.py`

### 1.1 构造与 URL

每个插件一个 `PluginStorage`，由 `PluginContext` 懒创建：

```python
_ENGINES: weakref.WeakSet[Engine] = weakref.WeakSet()

class PluginStorage:
    def __init__(self, plugin_id: str, data_dir: Path):
        self.plugin_id, self._data_dir = plugin_id, data_dir
        self._engine, self._path = None, data_dir / "storage.sqlite3"

    def _ensure_engine(self):
        if self._engine is None:
            self._init_engine()
```

URL 留替换点，但 v1 只实现 SQLite：

```python
def _url(self) -> str:
    template = os.getenv("NEXUS_PLUGIN_STORAGE_URL")
    if template:
        return template.format(plugin_id=self.plugin_id, data_dir=self._data_dir)
    return f"sqlite:///{self._path}"
```

- 环境变量模板未设置时固定 `sqlite:///.../storage.sqlite3`。
- 非 SQLite URL 在 v1 直接 `NotImplementedError`；不预建 MySQL/Postgres 后端。
- 不新增 manifest 配置；路径不可由插件自定义。
- `path` 只读返回 `self._path`。

### 1.2 Engine 与 PRAGMA

```python
def _init_engine(self):
    engine = create_engine(self._url(), poolclass=NullPool, connect_args={"timeout": 5})
    _ENGINES.add(engine)
    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.close()
    mode = os.getenv("NEXUS_PLUGIN_STORAGE_JOURNAL", "wal").lower()
    mode = mode if mode in {"wal", "delete"} else "wal"
    with engine.connect() as conn:
        got = conn.exec_driver_sql(f"PRAGMA journal_mode={mode}").scalar_one()
    if str(got).lower() != mode:
        raise RuntimeError("journal_mode mismatch; set NEXUS_PLUGIN_STORAGE_JOURNAL=delete on non-local disk")
    self._engine = engine
```

- `journal_mode` 只在 Engine 初始化时设置一次；connect 事件只设 `foreign_keys`、`busy_timeout`、`synchronous`。
- v1 默认 `WAL`，不自动探测/切换。非本地盘显式 `NEXUS_PLUGIN_STORAGE_JOURNAL=delete`；设置失败直接报错，避免并发写时因瞬时 `database is locked` 误切模式。
- v1 只承诺本地盘；网络盘/多机共享不在支持范围。
- 不设置 `cache_size`、`mmap_size`、`wal_autocheckpoint`、慢查询日志；先保持最小配置。

### 1.3 `begin()`

```python
@contextmanager
def begin(self):
    self._ensure_engine()
    with self._engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        try:
            yield conn
        except Exception:
            conn.exec_driver_sql("ROLLBACK")
            raise
        else:
            conn.exec_driver_sql("COMMIT")
```

- 统一发 `BEGIN IMMEDIATE`，不新增 API；读也用它，避免 deferred 读事务升级写事务时出现 `SQLITE_BUSY_SNAPSHOT`。
- 代价是读事务也会短暂持有写锁；v1 接受，读多写多时由业务缩短事务。
- 退出自动 commit；异常自动 rollback。
- 不提供 `transaction(mode=...)`、savepoint、重试层。

### 1.4 `migrate()`

```python
@dataclass(frozen=True)
class Migration:
    version: int
    sql: str | Sequence[str]
```

```python
def migrate(self, migrations):
    items = sorted(migrations, key=lambda m: m.version)
    with self.begin() as conn:
        current = conn.exec_driver_sql("PRAGMA user_version").scalar_one()
        if items and current > items[-1].version:
            raise RuntimeError(f"schema {current} > code {items[-1].version}")
        for m in items:
            if m.version <= current:
                continue
            for stmt in ([m.sql] if isinstance(m.sql, str) else m.sql):
                conn.exec_driver_sql(stmt)
            conn.exec_driver_sql(f"PRAGMA user_version={int(m.version)}")
```

- 只用 `PRAGMA user_version`；不建 `_nm_schema`，不做 checksum。
- migration SQL 是方言相关的，按 SQLite 写；普通业务 SQL 用 `text()`，不要用 `exec_driver_sql`。
- migration 禁止包含 `VACUUM`、`journal_mode` 或不能在事务内执行的 PRAGMA；命中直接报错。
- 只前向；不自动备份；升级前手动备份。
- `version` 必须是正整数且严格递增；重复调用幂等。
- SQLite DDL 在事务内；任一语句失败整个 `migrate()` 回滚，`user_version` 保持旧值。
- 修改已发布的 migration 视为事故；评审拦截，手动备份兜底。

### 1.5 `backup()`

```python
def backup(self, keep: int = 3) -> Path | None:
    self._ensure_engine()
    out_dir = settings.data_path / "backups" / "plugins" / self.plugin_id
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = out_dir / f"storage-{stamp}-{uuid4().hex[:6]}.sqlite3"
    tmp = out_dir / f".{target.name}.tmp"
    tmp.unlink(missing_ok=True)
    raw = self._engine.raw_connection()
    try:
        src = raw.driver_connection
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
        finally:
            dst.close()
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    finally:
        raw.close()
    tmp.replace(target)
    _prune(out_dir, keep)
    return target
```

- 默认 `sqlite3.Connection.backup()`；它不开启 SQL 事务。若退化为 `VACUUM INTO`，必须 AUTOCOMMIT、目标不存在、失败清理临时文件；`?` 绑定必须由测试覆盖（本地 SQLite 3.45 已验证，但不依赖未测版本）。
- 禁止 `copy2(storage.sqlite3)`，禁止只复制主文件。
- 不生成 manifest、不算 sha256、不做恢复 API。
- `keep<=0` 视为不清理；默认 3。清理按 mtime 从旧到新。
- 恢复：停插件 → 删除 `storage.sqlite3-wal` / `-shm` → 用备份覆盖 `storage.sqlite3` → 启动。人工确认备份版本。

### 1.6 `close()` 与 fork

```python
def close(self):
    if self._engine is not None:
        self._engine.dispose()
        self._engine = None

def _after_fork():
    for engine in list(_ENGINES):
        engine.dispose(close=False)
    _ENGINES.clear()

os.register_at_fork(after_in_child=_after_fork)
```

- 目前 `PluginContext` 没有 `close()`，`sandbox.unload()` 也没调用；实现时必须新增 `PluginContext.close()`（内部 `storage.close()`），并在 `unload()` 的 `on_disable` 之后、`_cleanup_modules()` 之前对 `ctx` 调用（即使 instance 不存在）。`reload()` 走 `unload()`，自然覆盖。
- `on_disable` 抛异常也要在 `finally` 中 close，避免 Engine 泄漏。
- 模块级 `WeakSet` 记录 Engine；fork 后子进程 `dispose(close=False)`，避免复用父进程连接。
- 不做跨线程连接管理；SQLAlchemy `NullPool` 每次借出/归还连接，线程安全由 Engine 负责。

## 2. `private_metadata` 表结构

五张业务表 + 单行 `state` 表，字段保持最小：

```sql
CREATE TABLE actress (
    id           TEXT PRIMARY KEY,          -- 不可变；旧 JSON key 或稳定生成
    name         TEXT NOT NULL,
    name_norm    TEXT NOT NULL UNIQUE,      -- canonical 查找/跨表冲突检查
    image_url    TEXT,
    locked       INTEGER NOT NULL DEFAULT 0,
    sources_json TEXT NOT NULL DEFAULT '{}',
    revision     INTEGER NOT NULL DEFAULT 1,
    updated_at   TEXT NOT NULL
);

CREATE TABLE actress_alias (
    actress_id TEXT NOT NULL REFERENCES actress(id) ON DELETE CASCADE,
    alias      TEXT NOT NULL,
    alias_norm TEXT NOT NULL UNIQUE,
    PRIMARY KEY (actress_id, alias)
);

CREATE TABLE work (
    id           TEXT PRIMARY KEY,          -- hash(root_id + "\0" + rel_path)
    root_id      TEXT NOT NULL,             -- 媒体库根标识
    rel_path     TEXT NOT NULL,             -- 相对库根的 NFO 路径
    content_id   TEXT,                      -- 快照 uniqueid 或文件名解析
    mtime_ns     INTEGER NOT NULL,
    size         INTEGER NOT NULL,
    applied_hash TEXT,                      -- 上次写出的 canonical 结果哈希
    UNIQUE (root_id, rel_path)
);

CREATE TABLE work_actor (
    work_id   TEXT NOT NULL REFERENCES work(id) ON DELETE CASCADE,
    position  INTEGER NOT NULL,             -- actor 在 NFO 中的顺序
    raw_name  TEXT NOT NULL,                -- 原始 actor 名，永不写 canonical
    name_norm TEXT NOT NULL,
    PRIMARY KEY (work_id, position)
);

CREATE TABLE actress_work (
    actress_id        TEXT NOT NULL REFERENCES actress(id) ON DELETE CASCADE,
    work_id           TEXT NOT NULL REFERENCES work(id) ON DELETE CASCADE,
    applied_revision  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (actress_id, work_id)
);

CREATE TABLE state (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    dirty_from  INTEGER,
    dirty_names TEXT NOT NULL DEFAULT '[]'
);
```

索引：

```sql
CREATE INDEX ix_actress_revision ON actress(revision);
CREATE INDEX ix_work_content ON work(content_id);
CREATE INDEX ix_work_actor_norm ON work_actor(name_norm);
CREATE INDEX ix_actress_work_work ON actress_work(work_id);
CREATE INDEX ix_actress_work_applied ON actress_work(applied_revision);
```

说明：

- `actress.id` 不可变；改名只改 `name`。旧 JSON 的 key 作为 id，避免迁移后主键漂移。
- `actress.name_norm` 唯一；`actress_alias.alias_norm` 唯一；canonical 与 alias 的跨表冲突在同一事务内检查。
- `actress.revision` 每次资料变更 +1；`actress_work.applied_revision` 记录该关系已应用版本。apply 只处理 `actress.revision > applied_revision` 或 `work_actor.name_norm` 命中的 work，并只重建这些 work 的链接。
- `work` 只存 `root_id + rel_path`，不存绝对路径；`root_id` 由插件配置/媒体库路由提供，运行时解析根路径再拼 `rel_path`，挂载点变化不影响 `id`。
- `work.content_id` 从 NFO `<uniqueid>` 或文件名解析，用于 §3.5 查元数据快照；解析不到留空并进 unfixed。
- `work.applied_hash` 是稳定 canonical 序列化（actor 排序、canonical 名、alias tags，不含路径）的哈希；不是全局 revision。
- `state` 只有一行（初始化插入 id=1）；`dirty_from`/`dirty_names` 与业务数据在**同一事务**写入，apply 读取后比较再清空，避免崩溃丢 dirty 或覆盖并发写。
- `work_actor.raw_name` 是重算依据；apply 只读它，不覆盖它。
- 不保留 `locked_reason/at`、`last_seen_at`、`deleted_at`、`role`。
- `actress_work` 是派生关系；`(applied_revision)` 建索引，30k 量级下避免过期关系扫描退化为全表。

## 3. 读写路径

### 3.1 快照 enrich

- 启动/首次读时构建内存索引：`name_norm/alias_norm -> (canonical_name, image_url, aliases)`。
- 索引缓存由业务自己维护；SQLite 数据变化后由插件在写操作后重建（v1 不提供 `data_version`/token API）。
- `enrich_snapshot()` 只做字典查找，不再 `json.load`。
- 30k 条索引约 10–30 MB；多 worker 各一份。内存敏感时只缓存 `name/alias -> canonical/image/aliases`。

### 3.2 管理写操作

- `save/delete/merge/import` 先拿 `distributed_lock` 的 `plugin:private_metadata:actress:write`，再 `with storage.begin()` 做短事务。
- 写事务内同时更新 `state(id=1)`：`dirty_from=min(当前值, 变更演员 revision)`，`dirty_names` 并入**旧 canonical `name_norm` + 全部旧 alias `norm`**；与业务数据同 commit，崩溃不丢。
- 删除/改名/删别名时不能只加别名；否则旧 canonical 命中的 work 会漏。
- apply 由定时任务消费 `state`；结束时比较 dirty 值未变才清空，变了保留并再跑一轮。管理 API 不 spawn 线程。
- `_backfill_wikidata_aliases` 仅在 `updated > 0` 时 dedupe/auto_merge 并写 `state`；无变化不调用 apply。
- 进程内 `threading.RLock` 只做快速互斥，不能替代跨进程锁。

### 3.3 NFO 索引

首次迁移做一次全库扫描：

- 遍历库根 `*.nfo`，记录 `work.id/root_id/rel_path/content_id/mtime_ns/size`；
- 解析 `<actor><name>` 写入 `work_actor.raw_name` 和 `name_norm`；
- 按当前映射写 `actress_work`（`applied_revision=0`），`applied_hash` 置空。

之后：

- 新刮削/入库：在 NFO 被 canonical 化之前，由后处理器把原始 actor 名写入 `work_actor`；随后 apply 再改写 NFO。
- 重索引时若当前 actor 名是已知 canonical，不覆盖已有 `raw_name`；没有原 raw 则标记 unfixed，交人工/快照修复，禁止把 canonical 再冻结一次。
- 外部改动由 §3.6 每日 reconcile 发现；apply 只查候选行，不做 5 分钟全库 `rglob`。

### 3.4 NFO apply

独立调度任务 `plugin_private_metadata_actress_apply`，走 `start_job` / `schedule_interval`，不 spawn 匿名线程。

触发：定时任务读取 `state` 表。管理写与数据变更同事务更新；apply 成功后比较值未变才清空，变了保留并再跑一轮。

算法：

1. 读取 `state`（`dirty_from` + `dirty_names`）；无 dirty 时直接退出。
2. 建立 `name_norm/alias_norm -> canonical` 映射。
3. 只取候选 work：
   - 关系过期：`actress_work.applied_revision < actress.revision`；
   - 名字命中：`work_actor.name_norm IN (dirty_names ∪ revision >= dirty_from 的演员 name/alias norms)`。
4. 对候选 work 从 `work_actor.raw_name` 重新计算 expected actor 列表：能映射则 canonical + alias tags，不能映射则保留 raw；去重、排序。
5. 计算 `expected_hash`（稳定 canonical 序列化，见下）；若与 `work.applied_hash` 相同且文件 `mtime_ns/size` 未变，跳过。
6. 否则用 `root_id` 解析绝对路径，读 NFO、替换 actor 块、原子写；更新 `work.mtime_ns/size/applied_hash`。
7. 只删除并重建这些 work 的 `actress_work` 链接；每条链接写 `applied_revision=actress.revision`。
8. 文件不存在：删除 `work` 行（`work_actor`/`actress_work` 级联）。
9. 全部成功后比较并清空 `state`；若期间 dirty 又变，保留并再跑一轮。有变更时刷新一次媒体服务器/标签。

`applied_hash` 稳定序列化（不含路径）：

```python
payload = [
    {"name": canonical_name, "aliases": sorted(alias_tags)}
    for canonical_name, alias_tags in sorted(expected, key=lambda x: normalize_name(x[0]))
]
hashlib.sha1(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
```

要点：

- 删除别名或演员后，`work_actor.raw_name` 仍在；重新映射会回到 raw_name，因此可回退。
- apply 不修改 `work_actor.raw_name`；只改 NFO 的 actor 输出。
- 只重建候选 work 的链接，不重建全表。
- NFO 运行级备份保留最近 3 次；不再保留单文件 `.bak-actor-auto` 作为常规路径。

### 3.5 一次性修复 canonical raw_name

旧逻辑会把 NFO actor 名改写成 canonical；首次索引不能直接把它冻结成 raw_name。迁移时执行一次修复：

1. 从旧 JSON 建立 `canonical_norm -> aliases`。
2. 对 `work_actor.name_norm` 等于某个 canonical name_norm 的行：
   - 用 `work.content_id` 查元数据快照 credits，找出能映射到同一 canonical 的非 canonical 原始名；
   - 没有 `content_id`/快照时查旧 `.bak-actor-auto`；仍无候选则跳过。
3. 只有唯一候选时才回填 `raw_name`/`name_norm`；无候选、多候选或 content_id 解析失败统一写入 `unfixed` 报告，人工处理。
4. 报告 `repaired` / `unfixed` 数量和路径；未修复项不得静默标记为已应用。

### 3.6 每日 reconcile

独立 `start_job`，只对 `work` 表逐行 `stat(resolve(root_id) / rel_path)`，不读内容：

- `mtime_ns/size` 变化：重索引 `work_actor`（遵循 §3.3 的 raw_name 规则），把该 work 的 `name_norm` 并入 `state.dirty_names`；
- 文件不存在：删除 `work` 行（级联 links）；
- 未变化不读 NFO；不执行全库 `rglob`；reconcile 不生成 NFO 备份，运行级备份保留 3 次（§3.4）。

## 4. JSON → SQLite 迁移

一次性导入：

1. 读取 `actress-map.json`，校验 `schema_version`、非空 name、alias 冲突、`image_url` 为 http/https；迁移前确认不再产生新的 `.bak-*`，旧文件已清理。
2. 计算源 JSON 的 canonical 语义哈希；导入后重新导出/计算，必须一致。
3. `actress.id` 用旧 JSON key；缺省时 `normalize_name(name)`；写 `name_norm=normalize_name(name)`、`revision=1`。
4. 每 500–1000 条一个 `storage.begin()`；重复导入按主键 upsert，幂等。
5. alias 全量替换；`locked` 采用粘性规则：库中已 `locked=1` 时，源 `locked=false` 不清除。
6. 首次索引后执行第 3.5 节 canonical raw_name 修复；报告未修复项。
7. 导入完成后核对条目数、别名数、locked 数；失败保留 JSON 并切回 `json` 模式。

回滚：

- 插件配置 `actress_storage=json|sqlite`；迁移期默认 `json`，验证后切 `sqlite`。
- 切回 `json` 前，由插件业务提供 `export_legacy_json()`（不是 SDK API），从 SQLite 生成最新 JSON。
- SQLite 打开/迁移失败：`fallback_to_json=true` 时只读 JSON、禁止写，等待人工处理；否则插件加载失败。
- 不自动双写；需要灰度时由插件临时实现，SDK 不提供。

## 5. 备份与系统备份

- 框架任务遍历已加载插件，调用 `ctx.storage.backup(keep=3)`；任务本身走 `start_job`，已有调度锁。
- 备份目录：`data/backups/plugins/<plugin_id>/`；不放进 `plugins_data`，避免卸载时误删。
- `backup_v2` 目前直接复制 `plugins_data`；接入 SQLite 后必须：
  - 备份时排除活动 `storage.sqlite3`、`-wal`、`-shm`，改为包含 `data/backups/plugins`；或
  - 系统备份前先调用每个插件的 `storage.backup()`。
- 恢复只做人工流程：停插件、删除 `-wal`/`-shm`、替换文件、启动；不实现恢复 API。

## 6. 测试

单元：

- `migrate`/`begin`：空库、逐版本、重复调用、`user_version` 超前、`BEGIN IMMEDIATE`、异常 rollback。
- `backup`/`close`/PRAGMA：`Connection.backup()`、目标存在、失败清理、保留 3 份；`on_disable` 后 close；WAL 只设一次。
- `state`：同事务写入；apply 比较后清空；并发写期间不覆盖新 dirty。

集成：

- 30k JSON 导入 parity；重复导入幂等；locked 粘性；content_id/raw_name 修复报告。
- 1k NFO 临时树：候选 apply、只重建命中链接、canonical 不覆盖 raw、每日 reconcile、删除别名/演员后回退。
- 4 进程并发写；`integrity_check=ok`；无未处理 `database is locked`。
- `enrich_snapshot` 不再读 JSON；编辑后不出现全库 `rglob`。

性能建议：30k 导入 < 15 s；冷启动索引 < 300 ms；单条查询 < 1 ms；`enrich_snapshot` 额外 p95 < 2 ms；30k 备份 < 2 s。

## 7. 非目标

不做：KV、savepoint、`iter_query`、`changed_since`、export/import、purge、stats、epoch/token、CAS、错误分类、慢查询日志、通用 upsert、manifest/sha256、恢复 API、跨插件共享、Redis 方案、Alembic-per-plugin、自动迁移备份。多实例已决定暂不开启：本期只做 SQLite 单实例，MySQL/Postgres 不在 Phase 1–2 范围，仅保留 SQLAlchemy URL 替换点。

## 8. 已知框架边界

- `register_smart_cron` 绕过 `scheduler:lock`；需要互斥的插件用 `distributed_lock` 或改走 `start_job`。
- 插件手动 `run()` 的锁不覆盖实际执行；需单独修复。
- 任务内 spawn 线程会逃逸调度锁；apply 已改为独立任务。
- `backup_v2` 复制活动 SQLite 会得到不一致文件；按第 5 节处理。
- 管理 API 写操作需要业务锁；SDK 不提供。
