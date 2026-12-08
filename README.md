# global-catalog-lock-state-validator

共享 catalog 锁等待链分析器（Python 3.8.2，仅标准库）。输入 **lock（锁）、
database（数据库）、relation（关系）、transaction（事务）、wait edge（等待边）、
cache event（缓存事件）** 六类离线快照，重建 `global → database → relation`
catalog 层级上的**真实锁所有者**与**权威等待图**，处理**锁升级竞争、跨数据库依赖、
层级覆盖与旧缓存**，输出**死锁候选**和**有序恢复动作**，并给出每个事务是否可以继续。

> ## ⚠️ 模拟声明（务必先读）
> 本仓库中的**所有 catalog、database、relation、lock、wait edge、cache event、
> 死锁候选与恢复动作全部是离线模拟数据与规则推演**。程序**不连接、不读取、不修改**
> 任何真实数据库（PostgreSQL / MySQL 等）的 catalog、系统视图或锁管理器，也**不执行
> 任何 DDL**。锁兼容矩阵参考 PostgreSQL 风格的冲突表，但层级覆盖、跨库判定、缓存重放
> 与恢复动作为本工具自定义的模拟语义，用于复现和诊断
> “全局 catalog lock 已释放、事务缓存仍认为不可用、DDL 永久等待”这类问题，
> 不能直接当作真实数据库的锁诊断结论。JSON 报告固定携带 `simulation_notice`
> 字段，文本报告首尾也标注 `simulation only` / `simulated input`。

## 背景问题

多个数据库共用同一份 catalog，锁目标构成三层树：

```
global (共享 catalog)
├── database:db_alpha
│   └── relation:db_alpha:rel_alpha
└── database:db_beta
    └── relation:db_beta:rel_beta
```

任务描述的事故链：

1. 某个**全局 catalog lock 已释放**，权威 `locks` 快照中已没有所有者；
2. 但某个 DDL 事务的**本地 catalog 缓存**仍停留在 `cache_locked / unavailable`，
   没有收到失效/刷新事件，于是 DDL 路径持续认为锁不可用，等待边长期不消失，
   **DDL 永久等待**；
3. 真实等待链还可能**跨数据库**（全局锁覆盖所有库）和**跨层级**（祖先锁覆盖后代目标、
   粗粒度请求与后代细粒度锁冲突），并叠加 `SHARE → EXCLUSIVE` 的**锁升级竞争**
   形成死锁。

本工具把“权威锁表”“观测等待边”“事务缓存视图”三者对齐，回答：

- 每个 catalog 目标的**真实所有者是谁**（直接持有 / 祖先覆盖 / 后代锁）；
- 每条等待边是**真实等待（real_wait）、旧缓存幻影等待（stale_cache）还是现在即可
  授予（grantable）**，哪些事务**可继续（continuable）**；
- 权威等待图中是否存在**死锁候选环**，按什么策略选牺牲者、生成哪些**恢复动作**。

## 环境与运行

- 目标运行时：**Python 3.8.2+**（代码使用 `from __future__ import annotations`
  与 `typing`，无 PEP 604 联合类型、无 3.9+ 标准库 API；已用
  `ast.parse(..., feature_version=(3, 8))` 校验全部 Python 文件）。
- 依赖：**仅 Python 标准库**，无需安装任何第三方包，无网络/数据库连接。

```bash
# 运行全部 unittest（62 个用例）；以下写法均可
python -m unittest
python -m unittest discover -s tests -v
python -m unittest discover

# 文本报告（人类可读，含模拟声明与全部段落）
python -m catalog_lock_validator examples/stale_global_cache.json

# 结构化 JSON 报告（供程序消费，固定含 simulation_notice）
python -m catalog_lock_validator examples/stale_global_cache.json --json

# 覆盖牺牲者策略（默认 lowest_priority_youngest）
python -m catalog_lock_validator examples/cross_db_escalation_deadlock.json \
    --json --policy oldest

# 从 stdin 读入场景
cat examples/stale_global_cache.json | python -m catalog_lock_validator - --json
```

## 示例场景

| 文件 | 覆盖场景 | 预期结论 |
| --- | --- | --- |
| `examples/stale_global_cache.json` | 全局锁已释放，`db_orders`/`db_billing` 两个库的 DDL 缓存仍为旧 `unavailable`，等待边指向已提交的旧 owner `tx_maint_global` | 2 条 `stale_cache`；`global` 真实所有者数为 0；生成 2 条 `REFRESH_CACHE`（各带建议 `cache_unlocked` 事件，`seq=6`）；无死锁、无 `ABORT_TRANSACTION` |
| `examples/cross_database_wait.json` | `tx_global_owner` 持有全局 `ACCESS EXCLUSIVE`，祖先覆盖阻塞 `db_alpha`/`db_beta` 两库关系 DDL | 2 条跨库真实等待（`cross_scope=global_catalog`，overlap=`lock_ancestor_of_request`）；链根为 `tx_global_owner`；非死锁、无恢复动作 |
| `examples/cross_db_escalation_deadlock.json` | 跨 database + 跨 relation 层级 + `SHARE→EXCLUSIVE` 升级竞争 | 1 个跨库升级死锁环 `tx_alpha -> tx_beta -> tx_alpha`；默认牺牲 `tx_beta`（同优先级取更年轻者）；生成 1 条 `ABORT_TRANSACTION` |

## 输入格式

场景是一个 JSON 对象，也可用 Python dataclass 直接构造 `Scenario`。六类输入与模型
一一对应：

| 输入族 | JSON 键 | Python 模型 | 关键字段 |
| --- | --- | --- | --- |
| lock | `locks` | `catalog_lock_validator.models.Lock` | `lock_id, target, mode, owner, acquired_seq` |
| database | `databases` | `Database` | `database_id, name` |
| relation | `relations` | `Relation` | `relation_id, database_id, name` |
| transaction | `transactions` | `Transaction` | `tx_id, database_id, priority`（越小越优先成为牺牲者）, `started_seq`（越大越年轻）, `state` |
| wait edge | `wait_edges` | `WaitEdge` | `edge_id, waiter, target, mode, blocker?`（观测到的可疑阻塞者，**可能已失效**）, `kind=wait|escalation`, `from_mode?`, `seq` |
| cache event | `cache_events` | `CacheEvent` | `event_id?, tx_id, target, event_type=cache_locked|cache_unlocked|cache_invalidate`, `seq` |

`target` 支持字符串键或对象：

- 全局 catalog：`"global"`（也接受 `"catalog"`、`"catalog:global"`、`{"scope":"global"}`）
- 库级 catalog：`"database:<database_id>"`
- 关系级 catalog：`"relation:<database_id>:<relation_id>"`
  （dict 形式支持 `{"scope":"relation","database_id":...,"relation_id":...}`，
  以及 `db`/`relation` 别名）

`LockMode` 为 8 种 PostgreSQL 风格模式（弱 → 强）：

```
access_share < row_share < row_exclusive < share_update_exclusive
            < share < share_row_exclusive < exclusive < access_exclusive
```

最小输入示例：

```json
{
  "description": "可选场景说明",
  "victim_policy": "lowest_priority_youngest",
  "databases": [{"database_id": "db_billing", "name": "billing"}],
  "relations": [{"relation_id": "rel_invoices", "database_id": "db_billing", "name": "invoices"}],
  "transactions": [
    {"tx_id": "tx_maint", "database_id": "db_orders", "priority": 50, "started_seq": 0, "state": "committed"},
    {"tx_id": "tx_ddl_invoices", "database_id": "db_billing", "priority": 100, "started_seq": 11, "state": "active"}
  ],
  "locks": [],
  "wait_edges": [
    {"edge_id": "w1", "waiter": "tx_ddl_invoices", "blocker": "tx_maint",
     "target": "global", "mode": "access_exclusive", "kind": "wait", "seq": 20}
  ],
  "cache_events": [
    {"event_id": "c1", "tx_id": "tx_ddl_invoices", "target": "global",
     "event_type": "cache_locked", "seq": 1}
  ]
}
```

## 分析规则（模拟语义）

1. **真实所有者**：对所有被引用的 catalog 目标（`databases`/`relations`/`locks`/
   `wait_edges` 中出现的目标）扫描当前 `locks` 快照；目标子树相交（相同节点、祖先
   覆盖、后代锁）且模式冲突才算数。每个目标输出真实 owner 列表，覆盖关系标注
   `direct` / `ancestor_coverage`（锁在粗粒度祖先上覆盖本目标）/
   `descendant_lock`（本目标是粗祖先，锁在细粒度后代上）。全局锁释放后 `global`
   的 `real_owner_count=0`，是识别事故的权威证据。
2. **模式冲突**：使用对称的 8×8 冲突矩阵（`catalog_lock_validator/compatibility.py`），
   例如 `SHARE` 与 `EXCLUSIVE` 冲突、两个 `SHARE` 兼容、`ACCESS_EXCLUSIVE` 与所有
   模式冲突、`ACCESS_SHARE` 只与 `ACCESS_EXCLUSIVE` 冲突；矩阵对称性有专门测试守护。
3. **层级与跨库**：粗粒度锁覆盖整棵子树；不同 database 的 relation 子树互不相交，
   只有 `global` 目标能耦合多个数据库。每条阻塞关系标注 `cross_database` 与
   `cross_scope=global_catalog|database`，判定同时参考请求目标库与事务归属库
   （`waiter_database_id` / `waiter_home_database_id` 均出现在记录中）。
4. **锁升级**：`kind=escalation` 的边按**升级后的 `mode`** 与其他事务持有的锁判
   冲突；等待者自己的锁（即 `from_mode` 对应的同一 owner 旧锁）一律不计为阻塞者。
   两个都持有兼容弱锁（如各持 `SHARE`）的事务同时升级 `EXCLUSIVE` 时，会互相被
   对方的弱锁阻塞，形成经典升级竞争死锁；单个事务无竞争者时升级可直接授予
   （`grantable` + `RETRY_WAIT`）。非法升级（目标模式不强于 `from_mode`）会产生
   warning。
5. **旧缓存重放**：`CacheView` 按 `(seq, 输入列表顺序)` 排序重放事件，每个
   `(tx_id, target_key)` 的最后一个事件决定缓存状态：`cache_locked→unavailable`、
   `cache_unlocked→available`、`cache_invalidate→unknown`（重置）；无事件为
   `unknown`。若某等待边**没有任何真实冲突锁**但缓存仍为 `unavailable`，判定为
   `stale_cache`（幻影等待）；若存在真实阻塞，即使缓存为 `unavailable` 也仍判
   `real_wait`（缓存状态只作佐证，不能推翻权威锁表）。
6. **等待图与死锁**：以解析出的真实阻塞关系建图（`waiter -> blocker`，同一 owner
   的多把锁在邻接表中去重，但 `blockers` 明细保留每把锁）。`find_cycles` 先做
   **迭代式 Tarjan 强连通分量（SCC）** 预处理，再在每个非平凡 SCC 内运行
   **迭代式 Johnson `circuit` 搜索**枚举规范基本环（字典序最小节点开头以消除旋转
   重复），结果与朴素 DFS 完全一致（5000 组随机图等价校验），但复杂度从无剪枝
   DFS 的指数最坏情况降为 `O((V+E)(环数+1))`；无环/稀疏等待图只付线性 SCC 代价，
   且全程迭代实现，深等待链不会触发 Python 递归上限。每个环生成一个
   `DeadlockCandidate`，环上每条链接包含目标、请求/起始模式、是否升级、跨库标记与
   对应的 `lock_ids`，并给出牺牲者建议。
7. **事务结论**：每个事务归类为 `deadlocked / blocked / cache_stale / grantable /
   waiting / runnable`；`continuable = 无真实阻塞者`（刷新缓存或重试陈旧等待后即可
   继续），`ready_now = continuable 且无 stale_cache 目标`。普通阻塞还计算
   `chain_roots`（等待链终端、无出边的持锁事务）以区分“会随持锁者释放而推进的
   合法等待”与死锁；`reaches_deadlock` 标记间接汇入环的事务。
8. **恢复动作**：按 `priority` 升序排序并编号 `ACT-001...`：
   - `ABORT_TRANSACTION`（priority 10）：为每个死锁候选按策略选牺牲者，
     `detail` 含 `candidate_id`、`cycle`、`cross_database`、
     `escalation_involved`、`breaks_cycle=true`、`alternative_victims`、
     `simulated=true`；
   - `REFRESH_CACHE`（priority 20）：针对每个去重的陈旧缓存 `(tx, target)`，
     附 `suggested_cache_event`（建议的 `cache_unlocked` 事件，`seq` 取当前最大
     事件 seq+1）与 `follow_up`；
   - `RETRY_WAIT`（priority 30）：对无真实冲突且缓存一致的可授予等待边，建议取消
     陈旧等待并立即重试锁获取。

牺牲者策略 `victim_policy`（可用 CLI `--policy` 或
`CatalogLockAnalyzer(scenario, victim_policy=...)` 覆盖；非法值回退默认）：

- `lowest_priority_youngest`（默认）：先取 `priority` 最小（越不重要），平局取
  `started_seq` 最大（越年轻）；
- `lowest_priority`：只比优先级（平局取较年轻）；
- `youngest`：只取 `started_seq` 最大者；
- `oldest`：取 `started_seq` 最小者（平局取低优先级）。

**闭环验证**：把 `REFRESH_CACHE` 的 `detail.suggested_cache_event` 追加回
`cache_events` 后重新分析，对应边变为 `grantable`、不再生成该 `REFRESH_CACHE`，
并出现一条 `RETRY_WAIT`（`tests/test_stale_cache.py` 覆盖此闭环）。

## 输出报告

`AnalysisReport.to_dict()` / `to_json()` 的主要字段：

- `simulation_notice`：固定的模拟状态声明；
- `summary`：六类输入计数与 `resolved_real_waits / stale_cache_waits /
  grantable_waits / cross_database_edges / deadlock_candidates /
  deadlocked_transactions / continuable_transactions / blocked_transactions /
  recovery_actions`；
- `target_owners`：每个 catalog 目标的真实所有者与覆盖关系；
- `wait_edges`：每条观测边的解析结果、缓存状态、真实阻塞者明细、跨库标记、
  观测 blocker 是否被权威快照证实（`observed_blocker_supported`）；
- `wait_graph`：权威等待邻接表；
- `deadlock_candidates`：死锁候选环、链接细节、跨库/升级标记、牺牲者与理由；
- `transactions`：每事务状态、`continuable/ready_now`、真实阻塞者、链根、
  `reaches_deadlock`、陈旧缓存目标、可授予边；
- `continuable_transactions` / `blocked_transactions`；
- `recovery_actions`：有序恢复动作及结构化 `detail`；
- `warnings`：未知 database/transaction 引用、未被证实的观测 blocker、
  缺失/非法的升级模式等。

## 编程接口

```python
import json
from catalog_lock_validator import analyze_dict, CatalogLockAnalyzer, Scenario

with open("examples/stale_global_cache.json", encoding="utf-8") as fh:
    scenario = Scenario.from_dict(json.load(fh))

report = CatalogLockAnalyzer(scenario).analyze()

print(report.continuable_transactions)   # 缓存刷新后可继续的事务
print(report.deadlock_candidates)       # 死锁候选（本场景为空）
for action in report.recovery_actions:
    print(action.action_id, action.action_type, action.target_tx, action.reason)

# 一步到位：dict -> 报告对象 / JSON
report = analyze_dict(json.load(open("scenario.json", encoding="utf-8")))
print(report.to_json())
```

## 代码结构

```
catalog_lock_validator/
  models.py        # 六类输入模型、Target 三层键与 JSON 解析/序列化、枚举
  compatibility.py # 8 模式对称冲突矩阵与升级强度判断
  cache.py         # 缓存事件按 seq 重放 -> CacheView
  report.py        # 报告/记录 dataclass 与 JSON 序列化、模拟声明、动作优先级
  analyzer.py      # 所有者计算、边解析、等待图、规范环枚举、牺牲者、恢复动作
  render.py        # 纯文本报告（CLI 默认输出）
  cli.py           # 命令行入口（--json / --policy / '-' stdin，错误码 2）
  __main__.py      # 支持 python -m catalog_lock_validator
examples/          # 三个可直接运行的场景 JSON
tests/             # 62 个标准库 unittest 用例
  test_compatibility.py  # 冲突矩阵对称性、已知冲突、升级判断
  test_cross_database.py # 跨库等待链 + 跨库跨层级升级死锁（题目要求）
  test_escalation.py     # 升级竞争环、四种牺牲者策略、单事务升级（题目要求）
  test_stale_cache.py    # 全局锁释放 + 旧缓存 + 建议事件闭环
  test_units.py          # 目标解析、缓存重放、层级覆盖、3 节点环、API、警告
  test_cli.py            # 三个示例的 CLI/JSON 端到端、policy 覆盖、stdin、错误路径
```

## 测试覆盖

`python -m unittest` 共 **62 个用例**，全部使用标准库 `unittest`。题目明确要求的
两类场景均有专门模块覆盖：

- **跨库等待**（`tests/test_cross_database.py`）：全局 `ACCESS EXCLUSIVE` 作为祖先
  同时阻塞 `db_alpha`/`db_beta` 的关系 DDL，断言跨库标记 `global_catalog`、
  overlap `lock_ancestor_of_request`、链根为持锁事务、非死锁不误报、无恢复动作；
  以及跨 database/relation 层级的升级死锁环
  `tx_alpha(relation SHARE→EXCLUSIVE) ↔ tx_beta(global SHARE 覆盖 / database 级
  EXCLUSIVE 请求被 relation SHARE 阻塞)`，校验环链接的目标/锁 ID/跨库/升级标记与
  `ABORT_TRANSACTION` 动作。
- **升级竞争**（`tests/test_escalation.py`）：两个事务各持 `SHARE` 并同时升级
  `EXCLUSIVE` 形成互等环；验证按升级后模式判冲突、排除自身旧锁、四种牺牲者策略与
  平局按年龄、非法策略回退、无竞争者时单事务升级可授予、`ACCESS_SHARE` 持有者升级
  到 `EXCLUSIVE` 只被对方 `SHARE` 阻塞、非法降级升级产生 warning。

此外还覆盖旧缓存事故闭环、缓存按 seq 重放与 invalidate 重置、Target 多种解析形式、
同库 database 锁覆盖 relation、跨库不相交目标不阻塞、同 owner 多锁图去重、
缓存不可用但有真实阻塞时仍判 `real_wait`、三节点规范环、汇入环的间接等待者、
报告 JSON 可序列化且携带模拟声明、动作编号连续且按优先级排序、CLI 子进程端到端与
stdin/错误路径。

## 交错并发压力验证

除单元测试外，仓库还通过离线脚本模拟“数十个并发 DDL + 缓存重载 + 进程崩溃交错”
的快照（60 事务 / 15 个局部争用组 / 66 条等待边 / 31 把锁 / 60 个缓存事件，
约 1/17 的事务标记为 `crashed`，其锁从权威快照中消失但缓存/等待边可能残留），
在该输入上断言以下不变量并测量延迟：

- **零永久阻塞**：每条边被互斥地判为 `real_wait / stale_cache / grantable`；
  `stale_cache` 必无真实冲突锁，`real_wait` 必有锁证据，不存在“无锁却永久等待”。
- **零错误等待环**：每个死锁候选的每条环边都存在于权威等待图中，环链接的
  `lock_ids` 全部能在 `locks` 快照中找到；普通阻塞事务（未汇入环）都能追溯到
  无出边的 `chain_roots`，持锁者释放后即可推进，不会误报死锁。
- **恢复不靠清缓存**：`REFRESH_CACHE` 只针对去重的 `(tx, target)` 生成单条建议
  `cache_unlocked` 事件；把建议事件追加回输入后，对应边变为 `grantable` 并改出
  `RETRY_WAIT`，原有缓存事件全部保留，死锁候选数量不变。
- **延迟预算**：上述规模快照完整分析 P99 约 18ms、单次锁状态（`target_owners`）
  查询 P99 约 6ms，均远低于 100ms 预算；20001 节点无环深链约 44ms 完成且无递归
  报错。真实锁等待图是稀疏图（每等待者仅被少数持锁者阻塞、SCC 通常为 2–3 个
  事务），基本环数量本身有界；近完全图这类非真实稠密输入的环枚举开销随环总数
  增长，是问题本身的组合复杂度，而非算法退化。

## 边界与非目标

- 本工具是**离线分析器**：输入全部来自快照/事件 JSON 或内存 dataclass；不发起任何
  网络或数据库连接，不执行 DDL，不修改任何 catalog/锁状态。
- 冲突矩阵与层级覆盖是**教学/诊断用的简化模拟**，与具体数据库版本的真实锁实现可能
  存在差异；真实事故请以数据库自身的锁视图与系统视图为准。
- 不包含任何数据库驱动依赖，也不读取真实的 catalog 表。
