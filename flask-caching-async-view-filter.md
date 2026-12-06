# 异步视图 + `response_filter`：过滤、缓存写入与调用方收到响应的先后关系

分析对象：`src/flask_caching/__init__.py`（Flask-Caching 2.5.1 / 分支 `task/244`），
运行环境 Flask 3.1.3、asgiref 3.13.0、cachelib 0.17.2（线程/时序结论均为在
`/tmp/fc-poll/` 下用 `uv run` 实测得到，测试套件基线 `252 passed, 81 skipped`）。

---

## 0. 结论速览

对同一个未命中请求，三件事的顺序是**确定**的：

```
(get 未命中) → 异步视图协程（另一个线程的 event loop） → response_filter（WSGI 线程）
            → cache.set（WSGI 线程，同步阻塞） → Flask finalize_request/after_request
            → 调用方收到响应
```

要点：

1. **过滤决定在“协程完全结束之后、写缓存之前”作出**，而且和写缓存在同一个线程里顺序执行，
   中间没有让出点。因此不存在“先写缓存、后过滤”的窗口。
2. **缓存写入在调用方收到响应之前完成**（不是推迟到 `after_request`/teardown 的异步任务）。
   `cache.set` 是同步调用，写完后 `decorated_function` 才返回，Flask 之后才做
   `make_response`/`after_request` 并把 WSGI 可迭代对象交给服务器。代价是**发起请求的调用方
   要承担后端写入的延迟**（实测把 `set` 人为放慢 0.4s，客户端响应也晚 0.4s）。
3. **协程 await 期间 key 不存在**，缓存写入只发生在协程返回后。因此并发冷请求会**各自执行视图**
   （无 single-flight），后写覆盖先写；写入对所有线程/进程可见的时间点早于原始客户端拿到 body
   的时间点，但晚于其它并发请求自己的 `get`。
4. 上述顺序只在“正常命中/正常未命中”路径成立；读缓存异常、写缓存异常、流式响应、
   异步的 `response_filter`/`unless` 等路径有**明显不同的顺序或直接跳过过滤**，见 §5。

---

## 1. 为什么 `@cache.cached` 装饰的异步视图会走“同步帧 + 协程跑在别处”

关键前提：`cache.cached` 返回的是 `@functools.wraps(f)` 包装的**普通 `def`**
（`decorated_function`，`__init__.py:606`）。`functools.wraps` 只设置 `__wrapped__`，
不会让 `inspect.iscoroutinefunction(wrapper)` 变成 True：

```
decorated iscoroutinefunction: False
decorated.uncached (原 async 函数) iscoroutinefunction: True
```

所以 Flask 的 `dispatch_request` 调 `self.ensure_sync(view_fn)` 时**拿到的就是原始
`decorated_function`**，不会在外面再包一层 `AsyncToSync`——Flask 认为这是个同步视图，
直接在 WSGI 线程里调用它。

真正的异步转换发生在**装饰器内部**，`Cache._call_fn`（`__init__.py:372-376`）：

```python
ensure_sync = getattr(self.app, "ensure_sync", None)
if ensure_sync is not None:
    return ensure_sync(fn)(*args, **kwargs)   # fn 是原始 async 视图
```

- `self.app.ensure_sync(async_f)` → `app.async_to_sync` → `asgiref.sync.AsyncToSync`；
- `AsyncToSync.__call__` 在当前线程（WSGI 线程）里建立 `CurrentThreadExecutor`；
  由于该线程没有正在运行的 event loop（否则 asgiref 直接报错，见 §4.4），它在
  `ThreadPoolExecutor(max_workers=1)` 提交的**新线程里用 `asyncio.run` 起一个事件循环**来跑协程
  （asgiref 3.13 在该处也会复用 `AsyncToSync.async_single_thread_context` 的单线程执行器）；
- WSGI 线程阻塞在 `current_executor.run_until_future(call_result)`，直到协程完成；
- 结果通过 `call_result.result()` 回到 WSGI 线程的同步帧；asgiref 还会把协程里改过的
  contextvars 上下文拷回（`main_wrap` 末尾 `context[0] = contextvars.copy_context()` +
  `_restore_context`），所以协程里写 `g`/`ContextVar` 在之后的同步代码里可见（实测成立）。

实测线程归属：

```
view.coroutine.start   thread=ThreadPoolExecutor-1_0   # 协程
view.coroutine.end     thread=ThreadPoolExecutor-1_0
response_filter        thread=MainThread               # WSGI 线程（此测试即 MainThread）
backend.set.begin/end  thread=MainThread
client.get.end         thread=MainThread
```

即：**异步视图的执行线程 ≠ 过滤/写缓存的线程**，但过滤与写入严格在协程返回之后。

---

## 2. 完整响应链（命中/未命中共用前半段）

`decorated_function`（`__init__.py:606-700`）按代码顺序实际做的事：

| 步 | 位置 | 说明 |
|---|---|---|
| 1 | `__init__.py:608-609` | `_bypass_cache(unless)` 为真 → `return self._call_fn(f, ...)`。**完全绕过缓存**：不建 key、不 get、不 set、不发 signal；异步视图仍由 `ensure_sync` 跑到 loop 线程。 |
| 2 | `:612-617` | 生成 cache key（`make_cache_key` 或 `cached_fn.make_cache_key(*args, use_request=True)`）。key 在视图运行**之前**确定。 |
| 3 | `:619-623` | `forced_update` 为真则跳过读取；否则 `rv = self.get(cache_key)`。 |
| 4 | `:629-643` | `rv is None` 时区分“键不存在”与“真的存了 None”（`cache_none`），再经 `is_stale` 判定。 |
| 5 | `:644-648` | **读缓存异常路径**：`app.debug` 则抛；否则记日志并 `return self._call_fn(f, *args, **kwargs)`——注意这里**直接返回、不经过 §3 的过滤/写入**。 |
| 6 | `:649-664` | debug 日志；`response_hit_indication` 把 `found` 写到 `g.flask_caching_hit_cache`，并把 `apply_caching` 追加到 **`self.app`** 的 `after_request_funcs[None]`。 |
| 7 | `:666-670` | 发 `cache_view_hit/miss` 信号（此时**尚未写缓存**）。 |
| 8 | `:672-673` | 命中且 `rv` 是 `HTTPException` → `raise rv`（之后 Flask 的错误处理链运行）。 |
| 9 | `:675-676` | 未命中 → `_call_fn_or_exception` 调视图；异步视图经 `ensure_sync` 转成 `AsyncToSync`，在 loop 线程执行，WSGI 线程阻塞等待。 |
| 10 | `:677-678` | 只有**同步 generator** 会被 `join_generator`（`utils.py:198`）拼成 str/bytes。 |
| 11 | `:680-682` | `response_filter`：命中路径不会走到这里；未命中时把**视图的原始返回值**（`str`/`tuple`/`Response`/…，`HTTPException` 则传 `rv.get_response()`）交给过滤函数。 |
| 12 | `:683-696` | 过滤通过 → 计算 timeout（`CachedResponse.timeout` 可覆盖装饰器 timeout）→ `self.set(cache_key, rv, timeout=...)` **同步写入**，写完才继续；`set` 异常在 `app.debug` 下抛出，否则吞掉只记日志。 |
| 13 | `:698-699` | `HTTPException` 在**写入之后**再次 `raise`（miss 时异常也会被缓存，除非被 filter 拒绝）。 |
| 14 | `:700` | `return rv`，回到 Flask `dispatch_request`。 |

Flask 侧（3.1.3）：`wsgi_app` → `full_dispatch_request` → `preprocess_request` →
`dispatch_request`（`ensure_sync(view)`）→ `full_dispatch_request` 返回后
`finalize_request`（`make_response` + `process_response` = `after_request` 链）→
`wsgi_app` 把响应可迭代对象**交给 WSGI 服务器**。

---

## 3. 实测时序（正常路径）

### 3.1 协程挂起期间 key 不存在

用一个 gate 协程让视图在 await 处挂起，主线程在挂起期间查缓存：

```
0.008  wsgi-1                 cache.get  found=False            # 请求开始时的未命中
0.010  ThreadPoolExecutor-1_0 view.begin (loop_thread=True)     # 协程开始
0.010  MainThread             cache.get  found=False            # 挂起期间：仍不存在
0.010  ThreadPoolExecutor-1_0 view.after_await                  # 放行，协程结束
0.010  wsgi-1                 response_filter  rv=('payload', 200)
0.010  wsgi-1                 cache.set.begin  value_type=tuple
0.010  wsgi-1                 cache.set.end    ok=True
0.010  wsgi-1                 after_request
0.011  wsgi-1                 client.received  status=200
0.011  MainThread             main.get_after_request  found=True
```

### 3.2 让 `set` 变慢：调用方等待写入

用自定义 backend 让 `set` `sleep(0.4)`：

```
0.020  MainThread  response_filter
0.020  MainThread  backend.set.begin
0.420  MainThread  backend.set.end
0.421  MainThread  client.get.end   status=200
0.429  poller      saw_entry       value='body'   # 另一线程的 get 在 0.421 之后才轮到
```

说明写缓存在**返回给调用方的路径上**，不是因为 `set` 慢就异步化——它把延迟直接加到本次请求。

### 3.3 写入先于客户端收到 body

在 `after_request` 里阻塞等另一线程检查：

```
after_request.begin
other.thread.get   found=True value='payload'
after_request.end
origin.client.received body='payload'
```

即：共享后端上的**其它线程/进程可以在原始客户端拿到响应之前就读到该条目**；
`after_request`、`make_response` 都发生在写入之后，写缓存**不**晚于响应交付。

### 3.4 命中路径

```
wsgi-2  cache.get found=True value_type=tuple
wsgi-2  after_request
wsgi-2  client.received body='payload'
```

命中时**不调用 response_filter、不调用视图、不 set**；如果存的是 `HTTPException`，hit 分支在
第 8 步就 `raise`，由错误处理器生成最终响应。

---

## 4. 并发可见性与等待时机

### 4.1 无 single-flight：等待窗口内所有并发请求都执行视图

8 个线程同时冷启动同一 key（协程里 `await asyncio.sleep(0.05)`）：

```
view.start ×8（同一时刻）
view.finish count=1..8
distinct bodies: ['n=1' ... 'n=8']
view executions: 8
```

因为①冷请求的 `get` 都在任何 `set` 之前；②`set` 要等协程结束；③装饰器没有锁/占位。
结果：**并发可见性窗口 = 该请求的“get 之后到 set 之前”**，期间后来者全部 miss。
后写覆盖先写（SimpleCache 的 `set` 在 `self._lock` 下整表替换该项），最终只能说“最后完成的那个
协程”的值胜出；先完成的协程的值可能在极短窗口内被其它请求读到后又被覆盖。

### 4.2 过滤与写入不是原子的

`response_filter(rv)`（读/判定）与 `self.set(...)`（写）是两次独立操作，且**判定依据是本次请求
自己的返回值**，不是后端现有值。所以：

- 过滤返回 True 后、`set` 执行前，别的请求可能已经写入新值；
- 本请求随后 `set` 会用**自己的旧值覆盖别人的新值**（last-write-wins，按完成顺序）；
- 过滤返回 False 只阻止本次写入，不会删除已存在的旧条目，也不影响别人写入。

这一点不仅是理论：过滤函数本身耗时（例如它要访问外部服务判断内容是否可缓存）就会放大写入窗口，
于是**后开始、先完成的请求写入的新值，会被先开始、后完成的请求用旧值覆盖**。实测（让首个请求的
过滤 `sleep(1.0)`，第二个请求在其间完成）：

```
A: view.body n=1 → filter 开始（慢）            # A 产出 v1
B: view.body n=2 → filter → set → B.finished       # B 先写入 v2
A: filter 结束 → set → A.finished                 # A 后写入 v1
final stored: 'v1'                                # 旧值胜出
```

这是“过滤在写入前”这一顺序的并发副作用：顺序本身正确，但**判定与写入不是原子段**，后端也不做
CAS/版本比较，因此无法防止陈旧覆盖。

### 4.3 事件循环/线程的开销位置

asgiref 3.13 在“当前线程无 loop”时**每次调用新建 `ThreadPoolExecutor(max_workers=1)` + 新
event loop**（除非处于 `AsyncToSync` 的 `async_single_thread_context`）。这一开销发生在
`_call_fn` 内、也就是在 `get` 之后、`filter`/`set` 之前；它属于被阻塞的 WSGI 线程的等待时间，
不改变“filter→set→响应”的相对顺序。

### 4.4 在异步视图内部 await 另一个 `@cache.cached` 异步函数

被装饰后的函数仍是同步 `def`，其内部用 `AsyncToSync` 在当前线程跑协程；若当前线程已有运行中的
loop（即处于另一个异步视图的协程里），asgiref 直接报错：

```
nested async await of cached fn: 200 RuntimeError:
You cannot use AsyncToSync in the same thread as an async event loop - just await the async function directly.
```

即：**只有从同步帧调用才可用**；异步视图里要复用的函数应通过 `f.uncached` 或自行 await 未被装饰的
协程，而不是 await 装饰后的包装器。

---

## 5. 会改变顺序/跳过过滤的特殊路径

### 5.1 读缓存异常：过滤被**完全跳过**

`__init__.py:644-648` 的 except 分支 `return self._call_fn(...)`，直接返回视图结果。
实测（backend `get` 恒抛）：

```
view.body（直接执行） → 返回 200 'value'
response_filter 未被调用（日志中无 filter.called）
debug=True 时：异常从 decorated_function 抛出 → test_client 直接收到 RuntimeError
```

后果：后端读故障时，`response_filter` 对 5xx 的“不缓存”策略**不会生效**；同时也不会写缓存
（因为没有到写分支）。这与“正常未命中”路径的语义不同，值得文档化。
`app.debug=True` 时这个异常会从 `decorated_function` 向上抛出：Flask 依据
`PROPAGATE_EXCEPTIONS`（默认为 debug/testing 时 True）决定是直接传播（实测 `test_client`
把 `RuntimeError` 抛给调用方），还是交给错误处理生成 500。

### 5.2 写缓存异常：响应已生成，但写出失败

- `app.debug=False`（默认）：吞掉异常只记日志，调用方仍收到视图生成的 200；条目缺失，
  下次请求继续未命中（**静默缓存失效**）。
- `app.debug=True`：`raise` 会穿透 `decorated_function`，交给 Flask 的异常处理；由于
  `PROPAGATE_EXCEPTIONS` 在 debug 下默认为 True，异常会被直接传播给调用方（实测 `test_client`
  抛出 `RuntimeError`），生产环境则表现为 500。也就是说视图本身成功，却因缓存写入失败而让请求失败。
  实测：`debug=False → 200 'served'`，`debug=True → raised RuntimeError`。

### 5.3 过滤函数自身抛异常

`response_filter(rv)` 未被 try 包裹（`:680`），异常直接穿过 dispatch：

```
filter raise → status 500，cached after filter raise: None，视图只执行一次
```

即：过滤抛错时，本次响应 500、不写缓存。这也是一个“先过滤、后写入”的体现——过滤失败就没有写。

### 5.4 异步的 `response_filter` / `unless` / `forced_update` / `is_stale`：**不会被 await，钩子静默失效**

四个钩子都当作同步 callable 调用（`_bypass_cache`/`_forced_update`/`_is_stale` 在
`__init__.py:1050-1102`，`response_filter` 在 `:680`）。传入 `async def` 时返回的是**未运行的协程对象**，
并抛出 `RuntimeWarning: coroutine ... was never awaited`；钩子函数体内的逻辑**一行都不会执行**。
判定结果由比较运算决定：

- `unless` / `forced_update` / `is_stale` 用 `... is True` 比较，协程对象 `is True` 为 False →
  **永不触发**（不绕过、不强制刷新、不判陈旧）；
- `response_filter` 直接 `if response_filter(...)` 取真值，协程对象为 truthy →
  **永远“通过”**。

逐钩子实测（每个用例独立 app，`x3` 次请求）：

```
unless=async->True             bodies=['run1','run1','run1'] runs=1 stored='run1'
response_filter=async->False   bodies=['run1','run1','run1'] runs=1 stored='run1'
forced_update=async->True      bodies=['run1','run1','run1'] runs=1 stored='run1'
is_stale=async->True           bodies=['run1','run1','run1'] runs=1 stored='run1'
```

即：**把 async 函数传给这些钩子，等于传了一个恒真但从不执行的占位符**——`response_filter` 像返回 `True`
一样放行，其余三个像返回 `False` 一样不动作。异步视图场景下很容易误以为“async 过滤器写 `return False`
就能排除缓存”，实际会全部缓存。需要注意 `AsyncToSync` 只在 `_call_fn`（视图本体）里使用，
`ensure_sync` 不会作用于这些钩子。

### 5.5 流式/generator 响应

- 同步 generator 返回值：`join_generator` 先拼成 `str`/`bytes`，再去过滤、再写入——此时过滤看到的是
  拼好的内容（实测 `rv_type=str, rv="'ab'"`，第二次请求命中返回 `ab`）。
- 异步视图返回 `Response` 且 body 是 generator（`stream_with_context`）：过滤能看到 `Response`，
  但 `set` 在序列化阶段抛 `TypeError: cannot pickle 'generator' object` → 默认吞掉 →
  **客户端正常流式收到 body，但缓存永远未命中**（实测第二次请求仍重新执行 generator）。
- 异步视图直接返回 **async generator**：`ensure_sync` 正常 await 视图，返回值是
  `async_generator` 对象；过滤按 truthy 通过 → `set` 在 pickle 阶段 `TypeError` 被吞掉 →
  `return rv` 后 Flask `make_response` 拒绝该类型抛
  `TypeError: ... it was a async_generator` → 500，`stored: None`。
  顺序仍是**先过滤、再尝试写入、最后失败于响应转换**。

### 5.6 `HTTPException`（`abort(503)` 等）

- 未命中：视图抛异常 → `_call_fn_or_exception` 捕获为异常对象 → `response_filter` 收到
  `rv.get_response()`（`Response`，`status_code=503`），**判定通过后缓存里存的是异常对象本身**，
  然后 `raise rv` 交给 Flask 错误处理（`errorhandler` 实测返回 `503 handler`）。
- 命中：第 8 步 `raise rv`，过滤器不参与；因此“缓存里已有的坏状态”不会被 filter 二次否决。
- 写入发生在 `raise` 之前，所以错误处理器的执行顺序是：异步视图 → filter → set → 错误处理器。

### 5.7 信号与 `response_hit_indication`

- `cache_view_miss` 在**视图启动前**发送，`cache_view_hit` 在命中判定后、finalize/raise 前发送；
  **写缓存时没有任何信号**。因此观察者看到的 miss 信号不代表“已成功写入”。
- `response_hit_indication` 把 `apply_caching` 挂到 **`self.app`**（`:659`）的
  `after_request_funcs`，而 `self.app` 是最后一次 `init_app` 的 app（`:333`）。实测共享 Cache
  挂到 app_b 后：`app_a` 的两次请求都没有 `hit_cache` 头，`app_b` 第二次才有。头在
  `after_request` 阶段添加，即写入之后。

### 5.8 共享 `Cache` 的 `ensure_sync` 选择

`_call_fn` 用 `self.app.ensure_sync`，不是 `current_app.ensure_sync`。共享 Cache 时
（最后一个 init 的 app 覆盖 `self.app`），**实际生效的是最后绑定 app 的 `ensure_sync`**，
即便请求由另一个 app 处理。实测：先 `init_app(app_a)`、再 `init_app(app_b)`，请求由 app_a 处理，
其响应体却是 `a|ran-through-app-b-ensure_sync`——用的正是 app_b 的 `ensure_sync`。
单 app 场景下自定义 `ensure_sync` 正常生效（实测计数为 1）。
`init_app` 里“不要为共享 Cache 设置 self.app”的注释（`:223-227`）与 `_set_cache` 末尾
无条件 `self.app = app`（`:333`）并不一致，共享 Cache 的异步视图因此可能跑在“最后绑定”的
app 的同步策略下。

---

## 6. 对实现的判断（是否合理）

- **“先过滤、后写入、再交付响应”的顺序是合理且不变量化的**：过滤不在协程里执行，因此
  它可以使用同步的 `request`/`g`，且不必担心与视图协程并发；写入在 dispatch 内同步完成，
  使缓存与响应保持因果一致（客户端拿到 200 时条目已在后端）。
- 代价是：**缓存写入延迟进入请求延迟**；缓存后端抖动或慢写会直接拖慢调用方，
  并在 `app.debug=True` 时把“缓存失败”升级为“请求失败”。
- 主要风险不在顺序本身，而在于**并发语义**：
  1. 无 single-flight，协程越慢，冷启动 stampede 越严重；
  2. 过滤/写入非原子，last-write-wins；
  3. 读路径异常**绕过过滤**；写路径异常默认**静默**；
  4. 异步 callable 传给 `unless`/`response_filter`/`forced_update`/`is_stale` 时永远不会执行
     （filter 恒放行、其余恒不触发），只有一条被忽略的 `RuntimeWarning`；
  5. 流式 `Response` 会被 pickle 失败吞掉，异步 generator 直接 500。
- 若需要“写入成功才交付”的强一致，可以在 `Cache.get/set` 子类里加锁或做 single-flight
  （例如用 `add()` 占位）；若需要“交付优先、写入后台化”，则需显式改成后台任务，但这会破坏
  “调用方收到响应时条目已可见”的现有顺序，并引入 §4.2 的覆盖窗口变大。

---

## 7. 复现脚本（临时目录，未纳入仓库）

`/tmp/fc-poll/` 下按用途拆分：`trace_async.py`（线程/loop/顺序）、`concurrency.py`（8 并发
stampede、HTTPException、`CachedResponse`）、`slow_set.py`（慢后端与可见性）、`finalize.py`
（`after_request` 期间可见性、debug 对写失败的影响）、`read_failure.py`（读失败绕过过滤）、
`hooks_polarity.py`（四个钩子传 async callable）、`streaming.py` / `stored_types.py`（流式与存储类型）、
`context.py` / `nested.py`（contextvars 与嵌套 await）、`edge_cases.py` / `shared_*.py`（共享
`Cache`、`ensure_sync`、hit 指示）。

统一运行方式（不改变仓库状态）：

```bash
cd /tmp/fc-poll
uv run --project /srv/fb2/morning2011/0244-flask-caching-10-1c97602d python <script>.py
```

所有脚本只读取 `src/flask_caching`、不修改仓库；仓库测试基线保持 `252 passed, 81 skipped`。
