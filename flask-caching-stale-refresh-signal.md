# 陈旧缓存触发刷新时的两条状态链：旧响应服务与否、刷新失败如何通知

分析对象：Flask-Caching 2.5.1（当前分支 `task/220`，源码 `src/flask_caching/__init__.py`）。
结论均以源码路径为据，并用 `cachelib.SimpleCache` 上的探针脚本实测确认（见文末“验证方式”）。

---

## 0. 先纠正一个前提：这里没有“边服务旧值边后台刷新”

Flask-Caching 的 `is_stale` / `forced_update` 只负责**判定这次访问算 miss 还是 hit**，触发后的重算发生在**当前调用线程内、同步执行**：

- 没有后台线程、`Future`、`asyncio` 任务，也没有“先把旧值返回、稍后覆盖”的第三条路径。
- `is_stale(value) is True` 的唯一效果，是把查询阶段已经读到的 `rv` 置空、把 `found` 改成 `False`（`src/flask_caching/__init__.py:641-643`）；后续流程与普通 miss 完全相同。
- 旧条目在被覆盖前一直留在后端里，但**触发刷新的那次调用不会返回它**。

所以“旧响应是否继续服务”这个问题，在当前实现里答案是：**不继续服务。陈旧触发刷新 = 同步 miss**。因此代码里真正存在的是两条相互独立、只在 `found` 处短暂交汇的状态链：

| 链 | 回答的问题 | 载体 |
| --- | --- | --- |
| A. 服务链 | 调用方这次拿到什么（返回值/异常） | 局部变量 `rv`、`found`，以及 `_call_fn` / `set` 的成败 |
| B. 通知链 | 外部如何得知这次是命中/计算/刷新失败 | 四个 blinker 信号、`hit_cache` 头、`logger.exception`、向上抛出的异常 |

B 链并不是 A 链结果的“回显”：它的大部分判定发生在刷新真正执行**之前**，且没有任何“刷新失败”信号。下面分别拆开。

---

## 1. 服务链：只有两种稳定状态，没有“陈旧但仍服务”

`@cached`（`src/flask_caching/__init__.py:606-700`）与 `@memoize`（`:1228-1310`）的查询块结构相同：

1. `unless` 为真 → 直接调用函数并返回，不读缓存、不写缓存、不发信号（`:608-609`, `:1231-1232`）。
2. `forced_update` 为真 → 直接按 miss 处理，**跳过缓存读取**（`:619-621`, `:1246-1248`）；此时 `is_stale` 不会被调用（`tests/test_cache.py:374` 覆盖）。
3. 否则 `rv = self.get(cache_key)`；`rv is None` 时再视 `cache_none` 决定 `found`（`:623-639`, `:1250-1266`）。
4. 仅当 `found` 为真才调用 `is_stale`；为真则 `rv = None; found = False`（`:641-643`, `:1268-1270`）。

关键语义：

- `is_stale` 回调必须**恰好返回 `True`** 才触发刷新；`1` 或任意真值对象都不算（`_is_stale` 用 `... is True`，`:1088-1102`；`forced_update` 同理，`:1073-1086`）。
- `is_stale` 只在 hit 上访问，miss 和 forced_update 短路时都不会调用（对应测试 `tests/test_cache.py:320-352`、`tests/test_memoize.py:792-820`）。
- 刷新判定之后，服务链只剩 `found=False` 一个分支：调用函数 →（可选 `response_filter`）→ 写回。没有“返回旧值 + 继续刷新”的状态位。

**因此“旧响应是否继续服务”的答案在两条装饰器上都一样：不服务。** 旧值只有在这次刷新**失败**时才继续留在后端，供后续请求使用（后述）。

---

## 2. 通知链：判定发生在刷新之前，失败没有专用信号

### 2.1 信号只编码“将要计算”，不编码“计算成功”

`@cached` / `@memoize` 在调用被装饰函数**之前**发信号：

- `@cached`: `src/flask_caching/__init__.py:666-670`，`signal = cache_view_hit if found else cache_view_miss`。
- `@memoize`: `:1277-1281`，同构，多传一个 `f`。
- 信号定义与载荷见 `src/flask_caching/signals.py`。

由于 `is_stale` 为真时 `found` 已被改成 `False`，**陈旧命中触发刷新会发出 `miss` 信号，而不是 `hit`**。实测事件序列为 `miss → hit → miss`（第三次是 stale 刷新）。测试 `tests/test_signals.py:167`（`test_memoize_is_stale_sends_miss`）正是锁定这一点。

后果：订阅者从 `cache_miss` 得不到“刷新是否成功”的信息——它只说明“这次没有直接返回缓存值”。函数随后抛异常、`abort()`、写缓存失败，都不会再发第二个信号；仓库里也没有 refresh/failure 类信号。

### 2.2 `hit_cache` 头与信号读的是同一个 `found`

`response_hit_indication=True` 时（仅 `@cached`），`:651-664` 把 `found` 写入 `g`，`after_request` 钩子据此设置 `hit_cache` 头。由于 stale 刷新把 `found` 翻成 `False`：

- 普通 hit → `hit_cache: True`；`@cached` 独有，`@memoize` 无此机制。
- stale 刷新 / forced_update / 真正 miss → **无 `hit_cache` 头**（不是 `False`）。
- 测试 `tests/test_view.py:634`（`test_hit_cache`）。

这意味着“旧值曾经存在”不会通过该头暴露出来；对客户端而言，stale 刷新与首次 miss 的表现一致。

### 2.3 三类失败走三条完全不同的通道

**(a) 缓存后端故障（读、建 key、版本键、回调求值之外的一切）**

查询块整体包在 `try/except Exception`（cached `:611-648`，memoize `:1234-1275`）：

- `app.debug` 为真 → 原样抛出。
- 否则 → `logger.exception("Exception possibly due to cache backend.")`，然后**直接调用被装饰函数并返回**（`:648`, `:1275`）。
- 注意这个 `except` 里的 `return` 发生在信号发送之前，因此**后端读故障不会发出任何 hit/miss 信号**，也不会设置 `hit_cache`（实测事件为空）。
- 被装饰函数本身的异常不在此 `try` 内，会照常向上抛。

**(b) 缓存后端写入故障**

写回各自包在独立 `try`（cached `:687-696`，memoize `:1291-1309`，含 `_memoize_version(..., refresh=True)` 的版本键计时刷新）：

- 非 debug 下记录日志后吞掉，**调用方仍拿到本次重算的新值**。
- debug 下抛出。
- 后端最终状态取决于失败发生在哪一步：`self.set` 本身失败 → 旧条目保留；`set` 已成功、仅随后的 `_memoize_version(refresh=True)` 版本键写入失败 → 新值已覆盖旧值，只是版本键 TTL 没按新 timeout 刷新（仅 `@memoize` 有这第二写）。
- 由于异常被吞，调用方无法从返回值判断写回是否成功，B 链只留下一条 `logger.exception`。

**(c) 被刷新函数自身失败（真正的“刷新失败”）**

这里 `@cached` 与 `@memoize` 有实质差异：

- `@cached` 用 `_call_fn_or_exception`（`:378-385`）把 `HTTPException` 变成返回值，然后：
  - 默认 `response_filter=None` → **把该异常对象写入缓存**（`:687-692`），再 `raise rv`（`:698-699`）。
  - 于是旧的好值被**异常覆盖**；后续请求命中这个“异常条目”，经 `:672-673` 直接 re-raise，直到 TTL 到期。实测：刷新 `abort(503)` 后，下一次请求发 `view-hit` 却仍拿 503。
  - 若 `response_filter` 拒绝非 2xx，异常不入缓存，旧好值保留（实测下一次为 `view-hit` + 旧内容 200）。
- `@memoize` 在 `:1284` 直接调用 `_call_fn`，**不捕获 `HTTPException`**；`abort()` 或普通异常一律向上抛出，旧条目原样保留（实测：刷新 `abort` 后再调用返回旧值并发出 `memo-hit`）。
- 普通（非 HTTP）异常在两者中都直接传播给调用方；旧条目保留，刷新未发生。

**(d) 观察者自身故障会反向打断服务链**

blinker 的 `send` 在接收者抛异常时会把异常传回调用点（blinker 1.9.0 文档明确如此）。信号是在函数调用之前同步发出的，因此：

- hit 路径上接收者抛异常 → 请求直接 500，命中值也不再返回；
- stale 刷新路径上接收者抛异常 → `is_stale` 已判定、`miss` 信号发出途中失败，**被装饰函数根本不会执行**，旧条目保留，调用方拿到错误。

也就是说 B 链并不是旁路观测：它嵌在 A 链的控制流里，**故障的通知者可以改变响应**。测试没有覆盖接收者抛异常的情况，但实测确认了这一点。

### 2.4 回调本身抛异常，也算“后端故障”

`is_stale` 与 `forced_update` 的求值在查询 `try` 内，回调抛异常会落入 (a)：非 debug 时记录日志并走“直接调用函数”分支，不读也不写缓存、不发信号；debug 时抛出。实测：`is_stale` 抛 `ZeroDivisionError` 时调用方拿到函数的最新结果。

---

## 3. 两条链的分离方式（唯一共享量是 `found`）

```
              ┌─────────────── 服务链 A ───────────────┐
请求 ── unless ─┤ get / forced_update / is_stale → found │
              │ found? ─ yes → 返回 rv（可能 re-raise） │
              │          └─ HTTPException → raise      │
              │        no → call fn → filter → set     │
              │             └─ fn 异常 → 向上抛         │
              └────────────────────────────────────────┘
                        │ found（只读快照）
                        ▼
              ┌─────────────── 通知链 B ───────────────┐
              │ 发 hit/miss 信号（调用前）              │
              │ 设 hit_cache 头（调用前，@cached）      │
              │ 后端异常 → logger.exception（吞掉）     │
              │ 刷新函数异常 → 交给 A 链/A 的异常处理   │
              │ 无“刷新失败”信号                         │
              └────────────────────────────────────────┘
```

可归纳为四条分离规则：

1. **判定与执行分离**：`is_stale` 只改写 `found`，不产生任何通知；通知在函数执行前按 `found` 一次性发出。
2. **成功通知与失败通知分离**：成功只靠 `hit/miss`；失败只靠“异常返回给调用方”或“后端日志”，没有信号能表达“这次 miss 的计算失败了”。
3. **两类失败的责任分离**：后端读故障 → 降级为直调（吞掉、可无信号）；刷新函数故障 → 交给调用方（`@cached` 还可能把异常写入缓存，`@memoize` 不会）。
4. **服务值与可观测字段分离**：`hit_cache`/信号是 `found` 的只读快照，不会因刷新成功或失败而更新；调用方看到的状态可能因此是“miss + 异常”，而缓存里其实还躺着旧值。

交汇点只有一个：`found`。`rv` 只属于 A 链；信号载荷（`cache`、`cache_key`、`args`、`kwargs`、`f`）不包含触发原因（stale/forced/expired）也不包含结果。

---

## 4. 调用方可见结果矩阵

`@cached` 指视图/函数，`@memoize` 指函数；均设 `CACHE_ENABLE_SIGNALS=True`。

| 场景 | 调用方拿到 | 后端最终状态 | 信号 | `hit_cache` | 日志/异常 |
| --- | --- | --- | --- | --- | --- |
| 普通命中 | 缓存值（`HTTPException` 则重抛） | 不变 | `hit` | `True`（仅 `@cached`） | debug 下 `info` |
| stale 判定为假（命中但不过期） | 缓存值 | 不变 | `hit` | `True` | — |
| **stale 触发刷新，成功** | **新计算值** | **旧值被覆盖** | **`miss`**（不是 `hit`） | **无头** | — |
| `forced_update` 触发 | 新计算值 | 覆盖 | `miss` | 无头 | — |
| `unless` 绕过 | 直算值 | 不变 | **无** | 无头 | — |
| stale 刷新 + 后端读失败（非 debug） | 直算值 | 不变 | **无** | 无头 | `logger.exception`；debug 则抛出 |
| stale 刷新 + 函数抛普通异常 | **异常上抛** | 旧值保留 | `miss`（已发） | 无头 | 异常原样 |
| stale 刷新 + `abort()`，`@cached`，默认 filter | **异常上抛**；后续命中该异常 | **旧值被异常覆盖（毒化）** | `miss`；后续为 `hit` | 无头 | 错误处理器照常运行 |
| 同上 + `response_filter` 拒绝 | 异常上抛 | **旧值保留**，下次仍是旧值 hit | `miss`；后续 `hit` | 无头 | — |
| stale 刷新 + `abort()`，`@memoize` | 异常上抛 | 旧值保留 | `memo-miss`；后续 `memo-hit` | 不适用 | — |
| stale 刷新 + 写缓存失败 | 新计算值 | `set` 失败则旧值保留；仅版本键写失败则新值已覆盖 | `miss` | 无头 | `logger.exception`；debug 则抛出 |
| `is_stale`/`forced_update` 回调自身抛异常 | 直算值 | 不变 | **无** | 无头 | `logger.exception`；debug 则抛出 |
| 信号接收者抛异常 | **500/异常** | 视时点：hit 不变；刷新路径函数未执行，旧值保留 | 正在发的那个信号失败 | 无头 | 异常穿透 |
| 值本身为 `None` 且 `cache_none=False` | 按 miss 处理 | 见写入规则 | `miss` | 无头 | `is_stale` 不会被调用 |

“调用方可见”的两层含义要分开：**HTTP 响应/返回值** 属于 A 链；**信号、响应头、日志** 属于 B 链。上表中 stale 刷新失败时，A 链表现为“异常”，B 链表现为“一条无法区分成败的 `miss`”，二者没有联动。

---

## 5. 对“真正 stale-while-revalidate”的含义

若目标语义是“旧响应继续服务 + 后台刷新 + 失败可通知”，当前实现不提供，需要在上层自行拼装，且必须补上现实现缺失的三件事：

1. **服务旧值**：现有代码在 `found=False` 后没有保留旧值的出口；需要像 `response_filter` 的入参那样，先把旧 `rv` 捕获出来再触发重算。当前的 `is_stale` 回调只能决定“是否重算”，不能“重算期间返回什么”。
2. **后台化**：刷新是同步的；请求线程会承担重算延迟与失败。
3. **失败信号**：现有 4 个信号都是“调用前”发送，天然无法报告刷新结果；要通知失败，必须新增“调用后”信号（携带成功/异常/是否写回），否则订阅者只能把 `miss` 当成“将会重算”，而无法区分“重算成功”“重算失败”“旧值仍在”。

同时注意两个现有实现带来的实际风险，若做 SWR 封装需要规避：

- 在 `@cached` 上，stale 刷新的 `HTTPException` 默认会覆盖旧值（`src/flask_caching/__init__.py:687-699`），即一次失败刷新会“毒化”缓存；`@memoize` 无此行为。需要 `response_filter` 或自定义异常路径才能与 `@memoize` 对齐。
- 信号接收者异常会穿透到请求（blinker 直接 `send`，`src/flask_caching/__init__.py:666-670`, `:1277-1281`），观测逻辑必须自行容错。

---

## 6. 源码与测试索引

- 查询/刷新判定：`src/flask_caching/__init__.py:606-700`（`@cached`）、`:1228-1310`（`@memoize`）、`:1088-1102`（`_is_stale`）、`:1073-1086`（`_forced_update`）。
- 通知：`:666-670`、`:1277-1281`（信号）；`:651-664`（`hit_cache`）；`:644-648`、`:1271-1275`、`:693-696`、`:1306-1309`（后端异常日志/吞掉）。
- 信号定义：`src/flask_caching/signals.py`；文档：`docs/usage.rst:404-448`、`docs/api.rst:29-59`。
- 锁定行为的测试：`tests/test_signals.py:167`（stale 发 miss）、`tests/test_cache.py:320,374`、`tests/test_memoize.py:792`、`tests/test_view.py:634`（hit_cache）、`tests/test_view.py:804/822/866`（HTTPException 缓存/re-raise/filter）。

## 7. 验证方式

用项目虚拟环境对 `cachelib.SimpleCache` 运行探针脚本，覆盖：命中→stale→刷新的事件序列与 `hit_cache` 头；刷新时 `abort()` 对 `@cached`/`@memoize` 的不同后果；`response_filter` 拒绝后的旧值保留；后端读/写故障下的降级与无信号；`is_stale`/`forced_update` 回调异常；信号接收者异常导致 500。相关测试模块 `tests/test_signals.py`、`tests/test_cache.py`、`tests/test_memoize.py`、`tests/test_view.py` 全部通过（127 passed, 1 skipped）。
