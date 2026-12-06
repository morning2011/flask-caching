# Flask-Caching 多值查询参数下的缓存身份与失效一致性分析

> 分析对象：本仓库 `src/flask_caching`（Flask-Caching 2.5.x，`@cache.cached` 页面缓存）
> 验证方式：源码推导 + 可复现实验脚本（`analysis_scripts/`）+ 仓库自带测试（`tests/test_view.py`、`tests/test_hash_method.py`，44 项全部通过）
> 关注问题：重复查询参数、参数顺序、请求路径如何共同决定**缓存身份（cache identity）**；同一响应在**读取命中、单页清除、整组失效**三类操作之间能否保持一致；身份变化如何传递为失效范围的变化。

---

## 1. 结论摘要

1. **缓存身份 = 路径段（`key_prefix` 内嵌 `request.path`）拼接 查询段（全部 `(key, value)` 对排序后整体哈希的十六进制摘要）**。路径以明文出现在键前缀中，查询参数以定长哈希后缀出现，二者是串联而非嵌套关系（`src/flask_caching/__init__.py:773-780`）。
2. **参数顺序不影响身份**：所有参数对在哈希前按 `(key, value)` 字典序排序，`?a=1&b=2` 与 `?b=2&a=1` 是同一个身份。
3. **重复参数被完整保留，语义是"多重集（multiset）"而非集合或字典**：读取路径用 `request.args.items(multi=True)` 取全部值，`?u=1&u=2` 与 `?u=2&u=1` 同身份，与 `?u=1` 不同身份。但**手工失效时若传入普通 `dict`，重复值会被折叠成一个**，这是读取与清除之间最隐蔽的失配点。
4. **读取与单页清除共享同一个确定性键构造闭包**：只要路径相同、查询参数的规范化结果（排序后的元组）相同，`delete_cached` 重建出的键与命中时写入的键是**逐字节相同的字符串**，单页清除可以精确命中。实测两者完全相等。
5. **`@cached` 不存在"整组失效"原语**。查询段是不可逆的哈希后缀，库中没有任何按视图/路径前缀枚举并删除的 API：想删一组只能自己枚举全部精确键（`delete_many`），或调用后端全局的 `clear()`。`clear()` 的作用域是**整个后端实例**（Redis `flushdb`、memcached `flush_all`、FileSystem 清空缓存目录、SimpleCache 清空字典），会波及无关视图、memoize 键和模板片段；在 memcached 上甚至跨 `key_prefix`。
6. 因此一致性是**条件成立的**：读取与单页清除在"输入可规范化为同一元组"时严格一致；整组失效与单条身份不在一个粒度上——`clear()` 必然覆盖目标但无法限定在目标组内。任何使规范化元组、路径、`hash_method`、`source_check` 发生变化的因素，都会把旧身份变成**不可达的孤儿键**（只能等 TTL 回收），失效范围随之从"精确一条"被动扩大或落空。

---

## 2. 缓存身份是如何计算出来的

### 2.1 两个分支：`query_string=False` 与 `True`

`@cache.cached` 的键构造入口是装饰器闭包内的 `_make_cache_key`（`src/flask_caching/__init__.py:782-819`），它按 `query_string` 开关二选一：

- **`query_string=False`（默认）**：键只由 `key_prefix` 决定，默认 `key_prefix="view/%s"`，`%s` 被替换为 `request.path`。查询串**完全不参与身份**——同一端点上任意查询参数都别名到同一个缓存条目。
- **`query_string=True`**：进入 `_make_cache_key_query_string`（`src/flask_caching/__init__.py:730-780`），键 = 路径段 + 查询哈希。

实测（SimpleCache 后端直接观察存储键）：

```
query_string=False，GET /works?limit=15 与 GET /works?limit=99  →  后端只有 1 个键: view//works
query_string=True , GET /search?limit=15&mock=true             →  view//search9ee2cc3f4d4622525119577cca5bbacfe65c679b55702c595ebd993da764088d
```

注意 `view//works` 中的双斜杠：`"view/%s" % "/works"` 是字面拼接，路径自带前导 `/`。

### 2.2 查询段：从请求到排序元组再到哈希

核心代码（`src/flask_caching/__init__.py:752-771`）：

```python
if query_args is None:
    pairs: Iterable[tuple[str, str]] = request.args.items(multi=True)   # ① 取全部参数对（含重复）
else:
    pairs = query_args_as_pairs(query_args)                             # ① 手工输入走同一规范化

args_as_sorted_tuple = tuple(sorted(pair for pair in pairs))            # ② 按 (key, value) 排序
args_as_bytes = str(args_as_sorted_tuple).encode()                      # ③ 元组 repr 后编码
cache_hash = self._get_hash_method(hash_method)(args_as_bytes)          # ④ 哈希（默认 sha256）

if self._get_source_check(source_check) and callable(f):
    func_source_code = inspect.getsource(f)
    cache_hash.update(func_source_code.encode("utf-8"))                 # ⑤ 可选：源码并入同一哈希

cache_hash = str(cache_hash.hexdigest())                                # ⑥ 定长十六进制摘要
```

随后拼路径段（`src/flask_caching/__init__.py:773-780`）：

```python
if callable(key_prefix):
    cache_key = key_prefix()
elif "%s" in key_prefix:
    cache_key = key_prefix % (request.path if path is None else path)
else:
    cache_key = key_prefix
return cache_key + cache_hash
```

即完整身份公式：

```
cache_key = key_prefix 渲染结果（默认 "view/" + request.path）
          + hexdigest( H( str( sorted(全部 (key, value) 对) ) [ + 视图源码 ] ) )
```

两个设计要点决定了后面的一切行为：

- **排序发生在哈希之前**，所以 URL 上的参数书写顺序被彻底抹掉；
- **哈希的输入是"元组的 `str()` 表示"**，所有参数对（含重复值、空值）整体参与，少一个、改一个、多一个都会改变摘要，且摘要不可逆、不可前缀匹配。

### 2.3 手工输入的规范化：`query_args_as_pairs`

请求外构造键（失效场景）时，`query_args` 接受三种形态，统一由 `query_args_as_pairs` 转成 `(str, str)` 对（`src/flask_caching/utils.py:98-111`）：

| 输入形态 | 处理方式 | 重复参数 |
|---|---|---|
| 查询字符串 `"?a=1&b=2"` | `urllib.parse.parse_qsl(..., keep_blank_values=True)`，自动去掉前导 `?`、保留空值 | **保留** |
| `MultiDict` | `.items(multi=True)` | **保留** |
| 普通 `Mapping`（如 `dict`） | `.items()` | **折叠，只剩最后一个键** |
| `(key, value)` 可迭代对象 | 逐项 `str(value)` | **保留** |

实测：

```
query_args_as_pairs({"user[]": 124})                                       → [('user[]', '124')]
query_args_as_pairs([("user[]","123"), ("user[]","124")])                  → [('user[]', '123'), ('user[]', '124')]
query_args_as_pairs("a=&b=2")                                              → [('a', ''), ('b', '2')]
```

---

## 3. 三因素如何共同决定缓存身份

### 3.1 请求路径：明文段，决定"哪个端点/哪一页"

- 默认 `key_prefix="view/%s"` 把 `request.path` 明文嵌进键。实测同查询、不同路径产生不同键，但**查询哈希后缀相同**：

```
/a?limit=15 → view//aac8f85f88be37ff6493dbc7bc3a1b9503adae3b2687e0f26b3d4dcd118025485
/b?limit=15 → view//bac8f85f88be37ff6493dbc7bc3a1b9503adae3b2687e0f26b3d4dcd118025485
                                                     后缀完全相同 ↑，前缀路径不同
```

- 路径是**逐字符**比较的：`/search` 与 `/search/` 是两个身份（实测不相等）；URL 变量规则（`<name>`、`<path:path>`）展开后的实际路径才进入键。
- 路径只在 `key_prefix` 含 `%s` 时参与。若 `key_prefix` 是不含 `%s` 的固定字符串或可调用对象，**路径从身份中消失**。实测两个不同视图用同一个固定前缀时发生键碰撞：

```
/one?limit=15 (key_prefix="fixed") → fixedac8f85f...
/two?limit=15 (key_prefix="fixed") → fixedac8f85f...   # 完全相同，两个视图共享一条缓存
```

### 3.2 参数顺序：被排序消除，不影响身份

`tuple(sorted(pairs))` 对 `(key, value)` 做字典序排序，参数在 URL 中的先后顺序不进入哈希。实测：

```
?mock=true&offset=20&limit=15  → view//searchc0088a69f42cdb281e81cb823159251693b5afccff7e539107c3c05d1c269c78
?limit=15&mock=true&offset=20  → view//searchc0088a69f42cdb281e81cb823159251693b5afccff7e539107c3c05d1c269c78
```

这同时保证了**失效方可以用任意顺序重述参数**：`delete_cached(view, "/works", "limit=15&mock=true&offset=20")` 能删掉以 `?mock=true&offset=20&limit=15` 写入的条目（仓库测试 `test_delete_cached_query_string` 覆盖了字符串、dict、pair-list 三种重述方式）。

### 3.3 重复查询参数（多值）：整体保留，按多重集规范化

这是本分析的核心。`request.args` 是 Werkzeug `MultiDict`，键构造用 `items(multi=True)` 拿到每一次出现，因此：

```
?user[]=123&user[]=124  → 排序元组 (('user[]','123'), ('user[]','124'))
?user[]=124&user[]=123  → 排序后同一个元组 → 同一个键（实测相等）
?user[]=125&user[]=124  → 元组不同           → 不同键（实测不等）
```

含义有三层：

1. **重复值的"个数"是身份的一部分**。`?u=1` 与 `?u=1&u=1` 是两个身份（后者元组里有两个 `('u','1')`）。
2. 同一键的多个值之间也会被排序，所以重复值的书写顺序同样无关——身份依据的是 `(key, value)` 对的**多重集**，不是原始查询串。
3. **失效必须重述完整多重集**。用普通 `dict` 传参只会留下一个值，规范化元组变短，哈希必然不同，删除会落空。要安全失效多值参数，应传查询字符串、`MultiDict` 或 `(key, value)` 对列表（仓库测试 `test_delete_cached_query_string_repeated_parameters` 即用字符串形式验证）。

### 3.4 其他归一化规则（实测）

| 规则 | 实测表现 | 对失效的影响 |
|---|---|---|
| 百分号编码 | `?q=a%20b` 与 `?q=a+b` 同键；Werkzeug 先解码再入 `MultiDict` | 失效方传解码后的原值即可对齐 |
| 值类型 | 手工传 `{"limit": 15}` 与 `{"limit": "15"}` 同键，`query_args_as_pairs` 统一 `str()` | 数字以字符串身份参与，注意 `1` 与 `"1"` 无区别 |
| 空值 | `parse_qsl(keep_blank_values=True)` 保留 `a=` 为 `('a','')` | 空值参数也是身份的一部分，不能省略 |
| 无查询串 | 元组为 `()`，哈希 `sha256("()") = 2e38e77b22c314a449e91fafed92a43826ac6aa403ae6a8acb6cf58239fbaf5d`，请求内与手工 `query_args=""`/`[]` 完全同键 | 无参页面本身也是一个确定身份 |
| 子集/超集 | `?limit=15&mock=true` 与 `?limit=15` 不同键 | 少传任何一对都会导致删除落空（实测 `delete_cached` 返回 `False` 且原键留存） |
| `query_args=None` 在请求上下文外 | 代码回退到 `request.args`，抛 `RuntimeError: Working outside of request context` | 请求外失效必须显式给出 `query_args`（哪怕空串） |

### 3.5 身份判定速查表

| 两组请求/失效输入 | 是否同一身份 | 原因 |
|---|---|---|
| 同路径，参数顺序不同 | 是 | 排序后元组相同 |
| 同路径，重复值顺序不同（`u=1&u=2` vs `u=2&u=1`） | 是 | 多重集相同 |
| 同路径，重复值个数不同 | 否 | 元组长度/内容不同 |
| 同路径，任一键或值不同、缺一对、多一对 | 否 | 整体哈希，雪崩式差异 |
| 同参数，路径不同（默认 `view/%s`） | 否 | 明文段路径不同 |
| 同参数，路径不同但 `key_prefix` 为无 `%s` 常量 | **是（碰撞）** | 路径不参与身份 |
| 同输入，仅百分号编码不同 | 是 | 解码后规范化相同 |
| 同输入，`hash_method` 或 `source_check` 设置不同 | 否 | 摘要算法/输入变了 |

---

## 4. 同一响应在三类操作下的一致性

### 4.1 读取（命中）路径

请求进入装饰函数 `decorated_function`（`src/flask_caching/__init__.py:604-700`）：

1. 调 `cached_fn.make_cache_key(*args, use_request=True, **kwargs)`（`:615-617`）；
2. `default_make_cache_key` 把 `use_request=True` 翻译成 `path=None, query_args=None`（`:711-728`），最终在 `_make_cache_key_query_string` 内回退到 `request.path` 与 `request.args.items(multi=True)`；
3. 用该键 `self.get(cache_key)`，命中即返回缓存响应，未命中则执行视图并 `self.set(cache_key, rv, ...)`（`:623, :688-692`）。

也就是说，**写入与后续命中使用的是同一个函数、同一份当前请求数据，不存在两套键规则**。

### 4.2 单页清除：`delete_cached` 与读取共用同一闭包

`delete_cached` 的全部实现只有一行实质逻辑（`src/flask_caching/__init__.py:860`）：

```python
return self.delete(f.make_cache_key(path=path, query_args=query_args, **kwargs))
```

`f.make_cache_key` 就是装饰时挂上去的 `default_make_cache_key`，它与读取路径进入的是**同一个 `_make_cache_key_query_string` 闭包**，捕获同样的 `key_prefix`、`query_string`、`hash_method`、`source_check`。因此键差异只可能来自输入数据，而不可能来自"读和写用了不同算法"。

端到端实测（`analysis_scripts/verify_cache_identity.py` 第 5 节）：

```
写入请求 : GET /works?mock=true&offset=20&limit=15
后端实键 : view//worksc0088a69f42cdb281e81cb823159251693b5afccff7e539107c3c05d1c269c78
手工重建 : view_works.make_cache_key(path="/works",
                                     query_args="limit=15&mock=true&offset=20")
         = view//worksc0088a69f42cdb281e81cb823159251693b5afccff7e539107c3c05d1c269c78
逐字节相等: True
delete_cached 返回 True，后端键变为 []，再次请求得到新响应体
```

**单页清除的作用域被键本身精确限定为一个身份**。实测同路径两个查询变体并存时，删除 `limit=20` 不会触动 `limit=15` 的条目（对应仓库测试 `test_delete_cached_query_string_only_deletes_matching_arguments`）：

```
删除前: [view//worksac8f...(limit=15), view//worksc212...(limit=20)]
删除 limit=20 后: [view//worksac8f...(limit=15)]   # 另一条原样存活
```

结论：**读取 ↔ 单页清除的一致性是确定性的，充要条件是失效方重建出的 `(path, 排序参数元组)` 与写入时相同。** 顺序任意、编码形式任意；但多值参数的个数与每个值、路径的每个字符都必须一致。

### 4.3 整组失效：`@cached` 没有"组"这一层

页面缓存的键空间里没有任何组标识。一个视图在不同路径、不同查询下产生的键彼此独立，且查询段是哈希摘要——**无法从 `view//works` 前缀反推出哪些后缀属于该视图**。库面对"删一组"只提供两种手段：

1. **`cache.delete_many(k1, k2, ...)` / 逐个 `delete_cached`**：调用方必须自己知道组内每一个身份的完整 `(path, query_args)` 并枚举出精确键。库不维护成员清单，漏枚举即漏删。
2. **`cache.clear()`**：代理到后端的 `clear()`，与身份完全无关，作用域是整个后端实例。

各后端 `clear()` 的真实爆炸半径（已核对 cachelib 源码）：

| 后端 | `clear()` 实现 | 作用域 |
|---|---|---|
| SimpleCache | `self._cache.clear()`（cachelib `simple.py:121`） | 进程内整个字典，所有视图/功能 |
| FileSystemCache | 删除 `cache_dir` 下全部文件（cachelib `file.py:189`） | 整个缓存目录 |
| RedisCache | `flushdb()`（cachelib `redis_base.py:174`） | 整个 Redis 逻辑库，无视 `key_prefix` |
| MemcachedCache | `flush_all()`（cachelib `memcached.py:240`） | 整个 memcached 实例，**连其他前缀/应用的键一起清**（`backends/memcache.py:57-61` 文档明示） |

实测 SimpleCache 下 `clear()` 一次性清空全部键（第 7 节），其中还混有 memoize 版本键等非页面缓存数据。

### 4.4 三类操作一致性总表

| 维度 | 读取命中 | `delete_cached` 单页清除 | `clear()` 整组失效 |
|---|---|---|---|
| 键规则来源 | 装饰器闭包，当前请求 | **同一闭包**，手工 `path`/`query_args` | 不按键，后端全局 |
| 作用域 | 单个身份 | 单个身份（精确） | 后端实例内全部身份 |
| 命中/删除判定 | 键存在且未过期 | 重建键与存储键逐字节相等 | 无条件全删 |
| 与目标响应的一致性 | — | 输入规范化一致时**严格一致**；多值折叠/子集缺失时**静默落空** | **必然覆盖目标**，但同时误删无关条目 |
| 对多值参数 | 天然完整（`multi=True`） | 需用字符串/MultiDict/pair-list 重述全部值；dict 会折叠 | 无关，全部清空 |
| 孤儿键风险 | — | 身份漂移后旧键不可达，只能等 TTL | 无残留，但粒度不可控 |
| 可用性前提 | 请求上下文 | 请求外必须显式传 `path`（及 `query_args`） | 仅需 app 上下文 |

---

## 5. 缓存身份变化如何传递到失效范围

这是问题的核心机制：**在 flask-caching 的页面缓存里，缓存键是唯一的失效坐标，失效操作没有第二条寻址通道。** 身份的任何变化都沿同一条路径传导——改变键字符串，进而改变 `delete*` 能命中的集合。

### 5.1 传导链：输入差异 → 规范化元组差异 → 哈希差异 → 失效范围差异

```
请求/失效输入
   │  (request.args.items(multi=True) 或 query_args_as_pairs)
   ▼
(key, value) 对序列
   │  tuple(sorted(...))        ← 顺序差异在此被吸收
   ▼
规范化元组（多重集）             ← 个数/值/空值/子集差异在此显形
   │  str() → H() → hexdigest
   ▼
查询哈希后缀 + 路径段 = 缓存身份（后端中唯一的键字符串）
   │
   ├─ get/set：按身份读写
   ├─ delete_cached：只能删除恰好相等的一个身份
   └─ clear：绕过身份，删除整个后端实例
```

由此得到三条传导规律：

1. **被排序吸收的差异（参数顺序、重复值顺序）不改变身份，因此不改变失效范围**——失效方换序重述依然精确命中。
2. **改变规范化元组的差异（值变化、缺漏参数、重复值个数变化、dict 折叠多值）使哈希雪崩式改变，失效范围从"命中一条"变成"落空"**，旧身份继续被读取命中，形成"删了但没生效"的假象；实测子集失配时 `delete_cached` 直接返回 `False`，原键完好。
3. **路径段差异是明文前缀差异，同样改变身份**；而当 `key_prefix` 不含 `%s` 时路径被移出身份，失效范围反而被意外合并——两个视图的条目可以互相顶替、一次删除同时影响两个视图。

### 5.2 无索引的身份空间：前缀式组失效在结构上不可行

`view//works` + 64 位十六进制摘要的键形态意味着：知道端点和"业务上的一组条件"并不足以列出组内键——后缀是单向哈希，库也不保存 `{视图: [键]}` 索引。因此：

- 想做"失效 `/works` 的所有查询变体"，应用层必须**在写入时自行登记身份**（例如维护一个 `view//works` → 成员键集合的索引，再 `delete_many`）；
- 不登记就只剩 `clear()`，而它的粒度是后端实例，不是视图。这正是"页面缓存同时承担命中与按参数失效两种职责"的结构性张力：**命中需要的是规范化（把多个 URL 收敛成一个身份），组失效需要的却是可枚举性（把一组身份重新展开），哈希规范化在成全前者的同时切断了后者。**

### 5.3 会使身份漂移、进而改变失效范围的具体情形

| 情形 | 身份变化 | 失效后果 |
|---|---|---|
| 失效时用 `dict` 传重复参数 | 多重集被折叠，元组变短 | 删除落空，旧条目继续命中 |
| 失效时遗漏任一参数对（子集） | 元组不同，哈希不同 | 删除落空（实测返回 `False`） |
| 路径差一个尾斜杠/大小写/变量展开值 | 明文前缀不同 | 删除落空 |
| 请求外调用且 `query_args=None` | 无法构造键 | 直接 `RuntimeError`，不是静默错误 |
| 切换 `CACHE_HASH_METHOD`/装饰器 `hash_method` | 全部旧摘要不可复现 | 所有旧身份成为孤儿，文档警告旧条目不删除、等 TTL（`docs/usage.rst:547-551`） |
| `source_check=True` 下修改视图源码 | 源码并入同一哈希，身份变化 | 新旧响应各自独立；旧键不可达，读取与删除仍彼此一致但都指不到旧条目 |
| 切换 `source_check` 开关 | 摘要输入变化 | 同上，产生一批孤儿键 |
| 2.5.0 之前的旧键（查询键不含 `key_prefix`） | 升级后键规则变化 | 旧键不可达，只能等过期 |

### 5.4 `clear()` 把身份差异完全旁路：失效范围最大化

当单条身份无法重建（多值细节丢失、调用方只有端点信息）时，工程上常见退路是 `clear()`。此时身份机制被整体旁路：**不再有"命中与否"的问题，作用域直接跳到后端实例边界**。其连带后果是：

- 同后端的其他页面缓存、`@memoize` 数据、Jinja 片段缓存同时被清空，引发一轮缓存击穿；
- Redis/memcached 部署中若多个应用共享实例，`flushdb`/`flush_all` 会跨逻辑库前缀误伤（memcached 文档明确不保证前缀隔离）；
- 它与单页清除不共享粒度，不存在"清空某视图全部参数变体但保留其他视图"的中间档，除非应用自建身份索引。

### 5.5 对照：`memoize` 的版本号才是库内唯一的"组失效"机制

`@memoize` 走另一套键体系（`_memoize_make_cache_key`，`src/flask_caching/__init__.py:926-970`），每个函数有一个版本键 `<fname>_memver`，版本摘要拼在每个缓存键后面。无参调用 `delete_memoized(f)` 会重置版本哈希（`:1463-1464` → `_memoize_version(reset=True)`）：

- 该函数**所有参数身份一次性整体失效**——这正是页面缓存缺失的组级能力；
- 但实测（第 11 节）旧值键**并不会被物理删除**，只是新版本号让它们不可达，只能靠 TTL 回收；文档也建议配合超长超时让后端自行回收（`:1442-1455`）。

这套机制反衬出 `@cached` 的现状：页面缓存没有版本层，身份即最终键，组失效要么靠应用枚举，要么靠全局 `clear()`。

---

## 6. 经验验证记录

所有结论均由脚本实测，而非仅靠阅读代码：

| 脚本 | 验证内容 | 结果 |
|---|---|---|
| `analysis_scripts/verify_cache_identity.py` | 11 节：键形态、顺序不变性、重复参数多重集、路径贡献、读键==删键逐字节相等、单删作用域、`clear()` 全局、空查询串、固定前缀碰撞、`source_check`、memoize 孤儿键 | `ALL CHECKS PASSED` |
| `analysis_scripts/verify_edge_cases.py` | 百分号编码归一、值字符串化、子集失配、错误子集删除返回 `False` 且原键留存、空值保留 | `ALL EDGE-CASE CHECKS PASSED` |
| `pytest tests/test_view.py tests/test_hash_method.py` | 仓库官方行为契约（含重复参数、三种 `query_args` 形态的删除、请求外构造键等） | **44 passed** |

实测得到的代表性键（默认 sha256、`key_prefix="view/%s"`）：

```
无查询串        : view//works2e38e77b22c314a449e91fafed92a43826ac6aa403ae6a8acb6cf58239fbaf5d  (= sha256("()"))
?limit=15       : view//worksac8f85f88be37ff6493dbc7bc3a1b9503adae3b2687e0f26b3d4dcd118025485
?limit=15&mock=true (两种顺序同键):
                  view//works9ee2cc3f4d4622525119577cca5bbacfe65c679b55702c595ebd993da764088d
?user[]=123&user[]=124 (两种顺序同键):
                  view//search555b985e360d9bbe79a379cf7091ca3a2a17afcd2fcf11ff6ccc0e9e417e3b80
```

复现方式：

```bash
PYTHONPATH=src <venv>/bin/python -I analysis_scripts/verify_cache_identity.py
PYTHONPATH=src <venv>/bin/python -I analysis_scripts/verify_edge_cases.py
PYTHONPATH=src <venv>/bin/python -m pytest tests/test_view.py tests/test_hash_method.py -q
```

---

## 7. 实践建议

1. **失效多值参数时，禁止用普通 `dict` 重述**。统一用原始查询字符串、`MultiDict` 或 `(key, value)` 对列表，确保重复值的个数与每个值完整进入规范化元组；并在失效后用 `cache.has(key)` 或返回值校验删除确实命中。
2. **把"失效坐标"当作数据保管**：对需要组失效的视图，在写入缓存的同时登记 `(path, query_args)` 或最终键到一个独立索引集合，组失效时枚举后 `delete_many`；不要依赖从键前缀反查成员。
3. **保留 `key_prefix` 中的 `%s`**（即保留路径段），避免不同视图在相同查询下碰撞；需要跨视图共享缓存时才显式使用固定前缀，并知晓失效会互相影响。
4. **不要在请求上下文外用 `query_args=None` 投机**；请求外失效始终显式传 `path` 与 `query_args`（无参页面传 `""` 或 `[]`）。
5. **把 `clear()` 当作部署/应急手段而非业务失效手段**，并在 Redis/memcached 共享实例上评估跨应用误伤；优先 TTL + 精确删除。
6. **固定 `hash_method` 与 `source_check` 策略**，任何变更都要预期全量旧键孤儿化，并安排 TTL 回收或一次性 `clear()` 窗口。
7. 若业务强依赖"按函数/资源成组失效"，评估改用 `@memoize` 的版本号机制（接受孤儿键靠 TTL 回收的代价），或在应用层为 `@cached` 自建身份索引。

---

## 附录：关键代码位置索引

| 职责 | 位置 |
|---|---|
| 查询串键构造（排序、哈希、拼接） | `src/flask_caching/__init__.py:730-780` |
| 读取时键构造与 get/set 主流程 | `src/flask_caching/__init__.py:604-700` |
| `query_string` 开关分流 | `src/flask_caching/__init__.py:782-819` |
| `delete_cached` 单页清除 | `src/flask_caching/__init__.py:829-860` |
| 手工 `query_args` 规范化（dict 折叠多值之处） | `src/flask_caching/utils.py:98-111` |
| memoize 版本键与组失效 | `src/flask_caching/__init__.py:862-924, 1329-1468` |
| `Cache.clear()` 代理 | `src/flask_caching/__init__.py:420-422` |
| 后端 clear：Simple / Redis / memcached / File | cachelib `simple.py:121`、`redis_base.py:174`、`memcached.py:240`、`file.py:189` |
| 行为契约测试 | `tests/test_view.py:386-474, 664-737, 777-801, 913-928`；`tests/test_hash_method.py` |
