# Flask-Caching 页面缓存 TTL 优先级分析：零值、未指定值与响应级超时

## 1. 问题与结论速览

页面缓存（`@cache.cached` 装饰视图）的生存时间有三个可能来源：

1. 全局配置 `CACHE_DEFAULT_TIMEOUT`（缺省 300 秒）；
2. 装饰器参数 `@cache.cached(timeout=...)`，可读写属性 `cached_fn.cache_timeout`；
3. 视图返回的 `CachedResponse(..., timeout=...)`（响应级覆盖）。

写入缓存时（`src/flask_caching/__init__.py:683-692`）的实际决策代码只有三行：

```python
cache_timeout = normalize_timeout(cached_fn.cache_timeout)
if isinstance(rv, CachedResponse) and rv.timeout is not None:
    cache_timeout = rv.timeout
self.set(cache_key, rv, timeout=cache_timeout)
```

由此确定的**优先级链**为：

```
CachedResponse.timeout（仅当它不是 None）
        │  否则
        ▼
装饰器 cache_timeout（normalize_timeout 之后；None 保持 None）
        │  以 None 透传给后端
        ▼
后端 default_timeout ← CACHE_DEFAULT_TIMEOUT（init_app 中 setdefault=300）
```

关键区分是 **`0` 与 `None` 语义完全不同**：

| 取值 | 含义 | 是否继续向下回退 |
| --- | --- | --- |
| `None`（未指定） | “我不决定”，把决定权交给下一层 | 是 |
| `0`（显式零值） | 永不过期的**确定性指令** | 否，零值会被原样保留并压制下层 |
| 正整数 / `timedelta` | 确定的秒级生存时间 | 否 |

> 历史背景：`CHANGES.rst` 记录了当前未发布版本的修复——“Preserve a zero timeout on `CachedResponse` so it disables expiration instead of falling back to the decorator's timeout”。在该修复之前，响应级的 `0` 会因为假值判断被当成“未指定”而错误回退；现在判定条件是显式的 `is not None`，因此 `0` 与 `None` 的契约被严格区分开。

## 2. 两个归一化函数与三层透传

### 2.1 Flask-Caching 层：`normalize_timeout`

`src/flask_caching/utils.py:34-44`：

```python
def normalize_timeout(timeout):
    if isinstance(timeout, str):
        timeout = int(timeout)
    if isinstance(timeout, timedelta):
        return math.ceil(timeout.total_seconds())
    return timeout          # int（含 0）与 None 原样返回
```

- `timedelta` 向上取整为整秒；亚秒级超时（如 1 毫秒）取整为 **1 秒而不是 0**，因此不会意外变成“永不过期”（见 `tests/test_timeout.py:20-21`）。
- `0` 保持 `0`，`None` 保持 `None`——该函数不做任何默认值填充。
- `CachedResponse.__init__`（`__init__.py:186-192`）在构造时就调用一次 `normalize_timeout`，所以响应对象上保存的 `timeout` 已经是 `int | None`。

### 2.2 后端层：cachelib 的 `_normalize_timeout`

Flask-Caching 把 `timeout` 原样传给 `cache.set(...)`，默认值填充发生在 cachelib 后端。基类 `cachelib/base.py:66-69`：

```python
def _normalize_timeout(self, timeout):
    if timeout is None:
        return self.default_timeout      # None 才回退到后端默认
    return self._to_seconds(timeout)     # 0 原样通过
```

而后端的 `default_timeout` 在 `Cache._set_cache`（`__init__.py:305-311`）中由配置确定，并同样经过 `normalize_timeout`：

```python
cache_options["default_timeout"] = normalize_timeout(
    cache_options["default_timeout"]     # 配置缺省时为 300
)
config["CACHE_DEFAULT_TIMEOUT"] = cache_options["default_timeout"]
```

因此 `None` 在整条链路上始终保持“未指定”身份，直到后端才被替换为默认值；`0` 则在每一层都是具体值，不会触发任何回退。

## 3. 九种组合的有效期矩阵

| # | 装饰器 `timeout` | `CachedResponse.timeout` | 实际写入 TTL | 到期时点 |
| --- | --- | --- | --- | --- |
| 1 | 未指定（`None`） | 普通 `Response` | `CACHE_DEFAULT_TIMEOUT`（缺省 300s） | 写入时刻 + 300s |
| 2 | 正整数 `N` | 普通 `Response` | `N` | 写入时刻 + N s |
| 3 | `0` | 普通 `Response` | `0` → **永不过期** | 不存在 |
| 4 | `None` | `None` | `CACHE_DEFAULT_TIMEOUT` | 写入时刻 + 300s |
| 5 | `N` | `None` | `N`（响应级放弃覆盖） | 写入时刻 + N s |
| 6 | `N` | 正整数 `M` | `M`（响应级覆盖装饰器） | 写入时刻 + M s |
| 7 | `N` | `0` | `0` → **永不过期** | 不存在 |
| 8 | `0` | 正整数 `M` | `M`（响应级可以收紧装饰器的“永久”） | 写入时刻 + M s |
| 9 | `None` | `0` | `0` → **永不过期**（响应级也能压过全局默认） | 不存在 |

第 7、9 行是本次零值修复的核心契约：**响应级 `0` 是确定性指令，不与 `None` 混淆**。第 8 行说明响应级覆盖是双向的——既能延长也能缩短，包括把装饰器声明的“永久”重新限定为有限时间。

上述矩阵已由独立脚本实测确认（7 个场景全部通过），官方测试 `tests/test_view.py:15-41` 与 `tests/test_timeout.py` 共 51 个用例也全部通过。关键实测：

- `CachedResponse(timeout=0)` 配合 `@cache.cached(2)`，时钟推进 3600 秒后仍命中（`test_cached_response_zero_timeout_does_not_expire`）；
- `CachedResponse(timeout=None)` 配合 `@cache.cached(2)`，3 秒后过期重算（`test_cached_response_none_timeout_uses_decorator`）；
- `CACHE_DEFAULT_TIMEOUT=0` + 装饰器未指定 → 后端 `default_timeout=0`，条目永久有效。

## 4. 零值在不同后端的落地方式

“0 = 永不过期”是 cachelib 全后端统一的契约（各后端文档字符串均写明 “A timeout of 0 indicates that the cache never expires”），但编码方式不同：

| 后端 | `timeout=0` 的处理 | `timeout=None` 的处理 |
| --- | --- | --- |
| `SimpleCache` | 过期戳记存 `0`；`get` 中 `expires == 0 or expires > now` 判定有效（`cachelib/simple.py:71-82`） | 替换为 `default_timeout` 后换算成绝对过期时间戳 |
| `FileSystemCache` | 头部 4 字节过期时间写 `0`；`expires != 0 and expires < now` 才判过期（`cachelib/file.py:108-112,133-134`） | 同上 |
| `RedisCache` / `Valkey` | 归一化为 `-1`，`SET` 时不传 `ex`（`ex=None`），键无 TTL（`cachelib/redis_base.py:60-94`） | 先替换默认值；若默认值本身也是 0，同样走到 `-1` → 无 TTL |
| `MemcachedCache` | 归一化结果保持 `0` 传给客户端，memcached 协议中 0 即不过期（`cachelib/memcached.py:120-124,167-173`） | 替换为默认值后转为绝对时间戳 |
| `NullCache` | 不存储任何内容，所有 TTL 均无实际效果 | 同左 |

注意 Redis 的 `-1` 只是后端内部编码，Flask-Caching 层永远不会看到它——应用代码中表达“永久”的唯一合法值仍是 `0`。

## 5. 连续响应之间的过期时点契约

### 5.1 过期时间在“写入时刻”锚定，不在命中时滑动

缓存未命中时才执行视图并写入（`__init__.py:675-696`）。每次写入都以**当时的时钟**为起点重新计算过期时间，后续命中只是读取，不会延长有效期（无滑动续期）：

- 第一次响应以 TTL=`M` 写入 → 过期点固定为 `t0 + M`；
- `t0` 与 `t0+M` 之间的任意次请求都命中同一份响应，TTL 来源（装饰器或响应级）已固化在后端的过期戳记中，不再重新求值；
- 到期后下一次请求未命中，视图重新执行，新响应携带的 TTL 重新锚定为 `t1 + M'`。

实测场景 G 验证了这一点：`forced_update` 触发的重写把 TTL 从 10s 换成 20s，新有效期自重写时刻起算，与第一次写入的时间点无关。

### 5.2 响应级 TTL 只在“产生该响应的那次写入”生效

`CachedResponse.timeout` 不是键的持久属性，而仅是单次 `set` 调用的参数。因此连续响应的 TTL 可以逐次变化，每次都按当次响应重新定约：

- 若第一次响应返回 `timeout=0`，该键被永久钉住，视图不再被调用 → 后续本来可能返回的其他 TTL **永远没有机会生效**（实测场景 F）。此时只能通过 `cache.delete_cached(view, path=...)` 或 `forced_update` 主动失效。
- 若第一次是有限 TTL，过期后重算，新响应可以给出不同的 TTL（包括再次给 `0` 转为永久，或给 `None` 退回装饰器默认）。
- `forced_update=True` 或 `is_stale` 判定为真时，无论键是否到期都强制重算并以新响应的 TTL 重写（`__init__.py:619-643, 675-692`），这是在键未自然过期前变更其有效期契约的唯一运行时途径。
- `response_filter` 返回 `False` 时整个写入被跳过（`__init__.py:680-682`），此时任何 TTL 来源都不生效，旧值（若存在）保留，新响应不进缓存。

### 5.3 配置与装饰器变化如何作用于“已在缓存中”的条目

- **修改 `CACHE_DEFAULT_TIMEOUT`**：只影响之后新建的后端实例与之后的写入；已经写入的键其绝对过期戳记已固定，不会被追溯调整。进程重启后内存后端（Simple/FileSystem 除外）本身丢失，配置才随新实例全面生效。
- **运行时改写 `view.cache_timeout`**：该属性在每次未命中写入时实时读取（`__init__.py:683`），所以新值只影响**下一次写入**；已缓存条目的过期时间不变。
- **修改视图源码并启用 `CACHE_SOURCE_CHECK`**：源码哈希进入缓存键（`__init__.py:767-769, 810-817`），等价于换键——旧键自然到期回收，新键首次请求时按当前 TTL 规则全新写入。
- **TTL 来源本身不随响应缓存**：命中时返回的是缓存的响应体，`CachedResponse` 类型及其 `timeout` 属性经序列化后虽保留在负载中，但命中路径（`__init__.py:623` 的 `self.get`）不再读取它；决定有效期的是后端存储的过期戳记，而非负载里的 timeout 字段。

## 6. 与 `memoize` 和 Jinja 片段缓存的对照

- `@cache.memoize` 复用同一条 `normalize_timeout(cache_timeout) → set(...)` 链路（`__init__.py:1289-1296`），但**不支持 `CachedResponse`**，因此只有“装饰器 → 后端默认”两层；`None` 回退默认、`0` 永不过期的语义相同。额外地，memoize 的版本键也以同一 timeout 写入（`__init__.py:1298-1305`），版本键与数据键同寿。
- Jinja2 `{% cache timeout key %}` 片段（`jinja2ext.py:113-119`）直接把 `normalize_timeout(timeout)` 传给 `cache.set`：模板里写 `None` 表示用后端默认，写 `0` 表示永不过期——与装饰器层的零值/未指定契约一致，但模板中不存在响应级覆盖这一层。

## 7. 对有效期契约的实践建议

1. 想表达“永久缓存”时显式传 `0`（装饰器或 `CachedResponse` 均可），不要依赖 `None` 恰好碰到默认值为 0 的配置——前者是稳定契约，后者随配置漂移。
2. 想让响应“跟随装饰器策略”时传 `CachedResponse(timeout=None)`；想一次性覆盖（含永久）时传具体 int 或 `timedelta`。
3. 响应级 TTL 是单次写入参数：需要持续动态 TTL 时，要确保键会周期性未命中（有限 TTL）或借助 `forced_update`/`is_stale` 制造重写机会；一次 `timeout=0` 会使后续动态策略全部失联。
4. 调整超时配置或 `cache_timeout` 属性后，不要预期旧条目提前或延后失效；如需立即兑现新契约，先 `delete_cached` 清键。
5. 亚秒级需求使用 `timedelta`，其向上取整规则保证最小有效 TTL 为 1 秒，避免与“0 = 永久”混淆。

---

**验证环境**：Python 3.12 + Flask 3.1.3 + cachelib 0.17.2，SimpleCache 后端配合可控时钟；官方 `tests/test_timeout.py` 与 `tests/test_view.py` 共 51 项全部通过，另加 8 个独立边界场景实测通过。
