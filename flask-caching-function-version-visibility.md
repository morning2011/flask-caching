# flask-caching 记忆化函数换版后的版本可见性分析

> 分析对象：当前工作区（分支 `task/236`，基线提交 `62a7a04`，`src/flask_caching/` 为 2.5.1 之后的未发布代码）。
> 分析方式：静态走读 `Cache.memoize` 的键构造、版本指针与清除路径，并用项目自带虚拟环境（Python 3.12 + cachelib 0.17.2）运行实证探针复现所有关键结论；最后运行测试套件确认基线（`tests/test_memoize.py` 56 项全部通过；全量 `pytest tests/` 为 **252 passed, 81 skipped**，跳过项为需要 Redis/Memcached 服务或可选依赖的用例）。
>
> 结论一句话：**函数替换本身不产生任何隔离**。只要新旧实现保留相同的 `module.__qualname__` 命名空间、键形状配置（哈希算法 / `source_check` / `make_name` / 参数归一化）不变且版本指针仍存活，新版函数会直接读到旧实现写入的条目；真正的隔离来自"版本代次轮转、键形状变化、后端命名空间切换、清除/过期"这四类显式或隐式边界。

---

## 1. 缓存名称的三层结构

`@cache.memoize` 的一个逻辑缓存名称由三层拼接而成，三层的生命周期互相独立，这是理解"换版后什么还能被读到"的前提。

### 1.1 条目键（entry key）

`Cache._memoize_make_cache_key()` 返回的 `make_cache_key`（`src/flask_caching/__init__.py:926-970`）在每次调用时：

1. 先调用 `_memoize_version()` 取得版本数据 `version_data`（见 1.2）；
2. 计算命名空间 `fname`，并允许 `make_name(fname)` 改写进入哈希的名字（`__init__.py:945`）；
3. 用 `_memoize_kwargs_to_args()` 把实参按函数签名归一化为 `(keyargs, keykwargs)`，`self`/`cls` 位置替换为实例身份（`__init__.py:972-1048`）；
4. 拼接 `updated = f"{altfname}{keyargs}{keykwargs}"`，用配置的哈希构造器摘要（`__init__.py:954-957`）；
5. 若 `source_check` 解析为真，再把 `inspect.getsource(f)` 的源码文本追加进同一个哈希（`__init__.py:961-963`）；
6. 最终键为：

```
cache_key = base64(sha256(updated[ + source]))[:16]  +  version_data
            └──────────── 16 字符"内容前缀" ────────────┘   └── 6/12 字符"版本后缀" ──┘
```

实测样例（探针 A，SimpleCache 后端，sha256，`source_check=False`）：

```
旧实现写入的键 : EyFEhRrij5+CoKUcQJl2/m
                              └─ 内容前缀 ─┘└ 版本后缀 ┘
版本指针值     : 'QJl2/m'                # 6 字符随机 token
```

注意后缀是直接**追加**在摘要之后的随机 token，不参与摘要计算。因此轮换版本只需改写版本指针、不必重新计算参数摘要。键中的 `+`、`/` 来自 base64 字母表，对字典类后端（SimpleCache）无影响；Redis/Memcached 客户端按不透明字符串处理。

### 1.2 版本指针键（version key，`_memver`）

版本状态不放在条目键里，而是一个独立的、**以函数命名空间命名的普通缓存键**：

- 键名：`Cache._memvname(funcname) = funcname + "_memver"`（`__init__.py:862-863`）。
- 取值：`_memoize_make_version_hash()` 用 `uuid4().bytes` 的 base64 前 6 字符生成随机 token（`__init__.py:865-866`）。
- `_memoize_version()`（`__init__.py:868-924`）会维护最多两个指针：
  - **函数级指针**：`<module>.<qualname>_memver`，所有调用共享；
  - **实例级指针**（仅实例方法且能取得 `self` 身份时）：`<module>.<qualname>.<instance_token>_memver`，其中 `instance_token = get_id(self)`，即 `obj.__caching_id__()` 或 `repr(obj)`，并经 `null_control` 把非 `[A-Za-z0-9_.]` 字符删除（`src/flask_caching/utils.py:114-118, 168-176`）。
- 条目键的版本后缀 = `"".join(version_data_list)`：普通函数为 1 个 6 字符 token；实例方法为"函数 token + 实例 token"共 12 字符。实测实例方法：

```
__main__.Adder.add_memver                 -> 函数级指针
__main__.Adder.add.Adder1_memver          -> 实例 a1 的指针（repr "Adder1" 经净化）
__main__.Adder.add.Adder2_memver          -> 实例 a2 的指针
a1 的条目键后缀（末 12 字符）: '8Pd2o79SJsU+'
```

版本指针的读写规则（`__init__.py:900-922`）：

- 每次构造条目键都会 `get_many` 这些指针；任一指针缺失就现造随机 token 并 `set_many` 写回，初始 `timeout=VERSION_TIMEOUT = 0`（`__init__.py:65`，对 cachelib 语义即**永不过期**，见 `.venv/.../cachelib/simple.py:71-75`：`timeout=0` 时 `expires=0`，`get` 中 `expires == 0` 视为永活）。
- 一次缓存未命中并成功写入条目后，memoize 包装器会以 `refresh=True` 和**该条目实际使用的 timeout** 再调一次 `_memoize_version()`（`__init__.py:1297-1305`），把同一批指针用新 TTL 重写。这保证版本指针的寿命锚定在最新一次写入上，而不是停留在首次的 `0`。本工作区的测试 `test_memoize_entry_written_late_keeps_its_own_timeout`、`test_memoize_version_key_outlives_newest_entry`、`test_memoize_version_key_expires_once_its_entries_have`（`tests/test_memoize.py:94-149`）锁定了这一行为；探针 F 实测：`timeout=60` 时首次写入后指针绝对过期时间 = now+60；在 t=+50 写入另一个参数后指针刷新到 t=+110；t=109 仍可读，t=111 已过期。

### 1.3 后端前缀与存储层（最外层命名空间）

条目键和版本键最终都交给后端，而后端还可能再套一层前缀/存储隔离：

- `CACHE_KEY_PREFIX`（默认 `"flask_cache_"`，`__init__.py:239`）本身**不参与** flask-caching 的键拼接；它由后端消费：内置 `RedisCache`/`MemcachedCache` 的 factory 把它作为 `key_prefix` 传给 cachelib（`src/flask_caching/backends/rediscache.py:93-95`、`src/flask_caching/backends/memcache.py:108`），cachelib Redis 在 `get/set/delete/clear` 时对每个键加前缀（`.venv/.../cachelib/redis_base.py`）。
- `CACHE_TYPE` 决定存储介质：`SimpleCache` 是进程内字典（换 `Cache`/重新 `init_app` 会得到新字典，旧数据随对象回收）；Redis/Memcached/FileSystem 是共享外部存储，换配置重建后端不会清除旧数据。
- Redis 后端的 `clear()`：配置了 `key_prefix` 时只 `keys(prefix+"*")` 后删除前缀内键；**没有前缀时直接 `flushdb()`**（`cachelib/redis_base.py:167-174`），爆炸半径是整个 Redis DB。

> 三层关系可以概括为：**后端前缀/存储**决定"在哪个世界里找"，**内容前缀（16 字符摘要）**决定"是不是同一函数同一参数同一键形状"，**版本后缀（随机 token）**决定"当前是哪一代"。三者任意一层变化，都会改变当前代码计算出的键，从而改变旧条目的逻辑可达性。

---

## 2. 两条继承链：配置继承与函数身份继承

题目所说的"配置继承与函数替换同时影响缓存名称"，对应两条彼此独立、但在同一次键计算中汇合的继承链。

### 2.1 配置继承：三层合并 + 两个"调用时解析"的选项

`Cache.init_app()` 的配置合并顺序（`__init__.py:229-234`）为：

```
merged = app.config.copy()
merged.update(self.config)        # Cache(app, config=...) 构造时传入的 config
merged.update(config)             # init_app(app, config=...) 传入的 config（优先级最高）
```

随后补齐默认值（`__init__.py:236-250`），并把两个与键名直接相关的全局项固化到 Cache 实例：

- `self.hash_method = config["CACHE_HASH_METHOD"]`（默认 `hashlib.sha256`，且启动时校验必须可调用，`__init__.py:270-275`）；
- `self.source_check = config["CACHE_SOURCE_CHECK"]`（默认 `False`，`__init__.py:266`）。

关键在于：`memoize()` 装饰器的 `hash_method=None`、`source_check=None` 表示"**不覆盖**"，键构造时通过两个解析器回落到 Cache 实例的当前值：

```python
def _get_hash_method(self, hash_method):   # __init__.py:358-364
    if hash_method is not None:
        return hash_method
    return self.hash_method or hashlib.sha256

def _get_source_check(self, source_check):  # __init__.py:366-370
    if source_check is not None:
        return source_check
    return self.source_check
```

这意味着配置对键名的影响不是在装饰（导入）时快照的，而是**每次构造键时读取**。测试 `test_hash_method_resolved_after_decoration` 的注释明确写出了这一设计："Decorators run at import time, before `init_app`. The configured hash method must therefore be picked up when the key is built, not when the decorator is applied."（`tests/test_hash_method.py:94-113`）。`test_configured_hash_method_changes_memoize_key` 更进一步：在同一个已装饰函数上把 `md5_cache.hash_method` 换成 `hashlib.sha512`，键立即变化而版本后缀保持不变（`tests/test_hash_method.py:134-150`）。

各配置项对"缓存名称/可达性"的作用时点：

| 配置/参数 | 绑定时点 | 是否进入键名 | 换版时改变它的后果 |
|---|---|---|---|
| `CACHE_TYPE` / 后端连接 | `init_app` → `_set_cache`（`__init__.py:287-333`） | 决定存储层（1.3） | 切换介质/实例 = 进入另一存储；SimpleCache 重建即清空 |
| `CACHE_KEY_PREFIX` / 后端 `key_prefix` | 后端构造 | 每个物理键的最外层前缀 | 改前缀 = 整个命名空间切换；`clear()` 范围也随之改变 |
| `CACHE_HASH_METHOD` | **调用时**经 `self.hash_method` 解析（装饰器显式传值则固定） | 内容前缀摘要算法 | 所有条目键的 16 字符前缀改变；官方文档："Changing it invalidates all existing cache entries. The stale entries are not deleted; they remain in the backend until they expire."（`docs/usage.rst:547-551`、`docs/configuration.rst:84-86`） |
| `CACHE_SOURCE_CHECK` | **调用时**经 `self.source_check` 解析（装饰器显式传值则固定） | 决定是否把源码文本加入摘要 | 由关→开且源码已变：新旧键分离；由开→关：不再区分源码版本 |
| 装饰器 `hash_method=` / `source_check=` | 装饰时闭包固定 | 同上，优先于全局 | 同一函数的不同装饰变体各自固定键形状，但**共用按原始命名空间存放的版本指针** |
| `make_name=` | 装饰时闭包固定 | 改写进入摘要的 `fname`（`__init__.py:945`） | 键前缀变化；注意它**不改版本键名**，版本轮转仍按原命名空间跨变体生效 |
| `args_to_ignore=` | 装饰时闭包固定 | 改变参数归一化；含 `"self"` 时还会取消实例级指针（`__init__.py:887-888`） | 被忽略参数的变化不再产生不同键；`["self"]` 使所有实例共享（`tests/test_memoize.py:1155-1163`） |
| 装饰器 `timeout=` → `memoized_fn.cache_timeout` | 装饰时赋值、**写入时读取**（属性可写，`__init__.py:1289`） | 不进键名 | 只影响新写入 TTL 与版本指针刷新 TTL，不改变可达性边界 |
| `CACHE_DEFAULT_TIMEOUT` | 后端构造为 `default_timeout` | 不进键名 | 装饰器未给 timeout 时的写入/版本刷新 TTL |

### 2.2 函数身份继承：命名空间由 `module + qualname` 决定，与函数对象无关

版本指针和哈希中的名字都来自 `function_namespace(f, args=...)`（`src/flask_caching/utils.py:121-176`）：

```python
module = f.__module__
name   = f.__qualname__            # 优先；缺失时回退到 __self__/im_class + __name__
ns     = ".".join((module, name)).translate(null_control)
ins    = ".".join((module, name, instance_token)).translate(null_control) if instance_token else None
```

`functools.wraps(f)` 会把 `__module__`、`__qualname__`、`__name__` 等复制到包装器（`__init__.py:1228`），所以无论是调用包装器、`memoized_fn.make_cache_key(f.uncached, ...)` 还是 `delete_memoized`，解析出的命名空间都指向**被装饰的原函数的定义位置**。

由此得到换版场景的关键事实：

- **同模块、同名（同 `__qualname__`）的函数被新实现替换**（重新部署后文件里仍是 `def compute(...)`、热重载、测试中同名重定义、类里同名方法的类重定义）→ `ns` 完全相同 → 新旧实现读写**同一个版本指针键**，且在配置不变时算出**完全相同的条目键**。
- Python 的 `__qualname__` 对顶层函数就是函数名；对嵌套函数是 `外层.<locals>.内层`，**不含行号**。因此同一作用域内先后定义的多个同名嵌套函数（包括 `tests/test_memoize.py:1030-1057` 里连续三次 `def big_foo`）共享同一命名空间。
- 改名、移动模块、类改名、把函数移到不同作用域导致 `__qualname__` 变化 → `ns` 变化 → 版本指针键和哈希输入中的名字同时变化，进入一个全新的键世界；旧命名空间的指针与条目不会被新代码访问到（除非持有旧包装器引用并以相同 Cache/配置调用，或直接按旧键操作）。

---

## 3. 三个阶段的生命周期作用分析

下面按一次 memoize 调用经历的**读取 → 写入**，以及独立的**清除**阶段，分析换版/继承变化的作用点。行号均指 `src/flask_caching/__init__.py`。

### 3.1 读取阶段（`decorated_function`，`__init__.py:1229-1281`）

读取阶段的实际顺序：

1. **`unless` 旁路**（`1231-1232` → `_bypass_cache`，`1050-1071`）：条件为真时直接执行当前 `f`，不做任何键计算与缓存读写。换版后若 `unless` 依赖新函数状态，新旧实现都完全不接触缓存。
2. **计算键**（`1239-1244`）：用当前装饰器闭包参数和**当前 Cache 配置**调用键构造器。内部先 `get_many` 版本指针（`900`）——这是读取阶段的第一次后端访问。换版后这里发生的事情取决于 2.1/2.2：
   - 同命名空间 + 指针存活 → 拿到**旧代随机 token**，拼出与旧实现相同（键形状不变时）或前缀不同（键形状漂移时）的键。
   - 指针缺失/被删/已过期 → 当场铸造新 token 并写回（`903-909, 918-922`），本次调用即进入新代。
3. **值读取**（`1250` `self.get(cache_key)`）：
   - **命中且值非 None**：直接返回缓存值并发送 `cache_memoize_hit` 信号（`1277-1281`），**新函数体不会执行**。这就是"新实现读到旧结果"的发生点。探针 A 中替换后的 `shared_a(1)` 键与旧键逐字符相同，返回 `'IMPL-V1(1)-call1'`，新实现计数器 `v2 == 0`。
   - **`rv is None` 的特殊处理**（`1256-1266`）：默认 `cache_none=False` 时，`get` 返回 `None` 一律按未命中处理（因为无法区分"键不存在"与"缓存了 None"）；`cache_none=True` 时再用 `has()` 判定。因此缓存值本身为 `None` 的条目在换版后不会形成"跨实现共享 None"的稳定命中，而会每次重算。
   - **`is_stale` 判定**（`1268-1270`）：即使命中，回调返回真也会降级为未命中并重算——这是应用层主动宣告"旧值对新逻辑过期"的机制，与键/版本层正交。
4. **后端异常兜底**（`1271-1275`）：键计算或读取抛异常时，`app.debug` 下重抛，否则记录日志并直接执行 `f`（不写缓存）。后端故障不会阻断换版后的函数正确性，但也意味着该次调用不参与缓存可见性。

读取阶段对"旧条目可达性"的判定可以写成：

```
新实现本次计算出的键 == 旧条目写入时的键
  ⇔ 同一后端/前缀
    且 同一 namespace（函数身份继承未变）
    且 同一版本后缀（版本指针未被轮转/删除/过期重建/clear）
    且 同一内容前缀（hash_method、source_check 源码文本、make_name、
                    参数归一化/args_to_ignore、实例身份均一致）
```

四个条件全部成立才会读到旧结果；任一不成立即为未命中。

### 3.2 写入阶段（未命中后的回填，`__init__.py:1283-1310`）

未命中时：

1. 执行**当前替换后的 `f`**（`1284`，经 `_call_fn` 兼容 Flask 的 `ensure_sync`，`372-376`）；生成器会被 `join_generator` 物化（`1285-1286`）。
2. `response_filter(rv)` 为假则不缓存（`1288`）——换版后可用过滤器阻止特定结果进入新代。
3. 解析 TTL：`cache_timeout = normalize_timeout(memoized_fn.cache_timeout)`（`1289`）。这里读的是**当前包装器上的可写属性**；装饰器未给 timeout 时为 `None`，最终由后端 `default_timeout`（来自 `CACHE_DEFAULT_TIMEOUT`）决定。
4. **写入条目**（`1291-1296` `self.set(cache_key, rv, timeout=cache_timeout)`）。写入的键就是读取阶段算出的那个键，因此：
   - 若新旧键相同（共享边界内）：这是对**同一物理键的覆盖写**——旧值被新实现结果替换，序列化内容与过期时间刷新；不存在两代条目共存于同一键。若新调用发生在旧条目 TTL 过期之后，`get` 已 miss，写入同样落到该键。
   - 若新旧键不同（隔离边界内）：新键是一个**新物理键**，旧键原封不动留在后端，形成同命名空间下的两代并存。探针 B/D/H/I 均观察到新旧键同时存在于后端字典。
5. **刷新版本指针 TTL**（`1297-1305`）：紧接成功写入后，以 `refresh=True` 和本次 `cache_timeout` 重写函数级（及实例级）版本指针。注意 `refresh` 时 `dirty` 初值为真（`901`），但版本 token 取自 `get_many` 的现有值（`900`），所以**刷新 TTL 不会换 token**；只有指针缺失或 `reset` 才生成新 token。
6. 写入异常同样被吞掉（debug 下重抛），且此时不会执行版本刷新——可能留下 `timeout=0`（永不过期）的初始版本指针，属于边缘情况。

写入阶段的一个重要推论：**换版后的第一次未命中写入，会同时"建立新内容"并"续期版本指针"**。在共享边界内（键相同），这次写入让新实现结果接管该键；在隔离边界内（键不同），版本指针若仍指向旧 token，则新条目带着旧后缀写入——也就是说"内容层隔离"（如开启 `source_check`）并不切换代次，新旧内容键共用同一个版本后缀（探针 B 中两键后缀同为 `ZRzpdU`，探针 D 中 md5/sha 两键后缀同为 `+z6c2U`）。

### 3.3 清除阶段：四种机制 + TTL 回收，作用范围各不相同

flask-caching 提供了五条让旧条目"不可见/被删除"的路径，必须区分**删除物理字节**与**切换逻辑可达性**。

#### (a) `cache.clear()` —— 全后端清空（`__init__.py:420-422` → 后端 `clear()`）

- 作用对象：后端内**所有键**，包括全部条目键和全部 `_memver` 指针。探针 A 中 `cache.clear()` 后 `raw_keys == []`、版本键 `get is None`；下一次调用铸造全新版本 token（实测 `XvEfLO`）。
- 换版语义：新旧实现的所有代次同时被物理删除，之后无论什么键形状都从空缓存重建——这是最彻底的隔离，但会误伤同一后端/前缀内的其他缓存（Redis 无前缀时是 `flushdb()`，见 1.3）。
- 对共享后端的多进程部署：一个进程 `clear()` 后所有进程的版本指针和条目都消失，影响面是全局的。

#### (b) `cache.delete_memoized(f)`（不带参数）—— 版本代次轮转（`__init__.py:1463-1464` → `_memoize_version(reset=True)`，`913-916`）

这是"按函数换版"最常用、也最容易被误解的操作：

- 它**不删除任何条目键**，只是把版本指针的 token 换成新随机值（`set_many` 到同一个指针键，timeout 取默认 `VERSION_TIMEOUT=0`；随后该函数的下一次未命中写入会用条目 TTL 刷新它）。
- 条目键末尾的版本后缀随之改变 → 该命名空间下**所有参数、所有键形状变体**的旧条目在键计算层面全部不可达；新调用全部 miss 并写入新代键。探针 A：轮转后版本值 `QJl2/m → fhdA89`，键 `...QJl2/m → ...cfhdA89`，新实现体执行（计数器 v2=1，返回 `IMPL-V2(1)-call1`），而旧键 `EyFEhRrij5+CoKUcQJl2/m` 仍在后端且 `cache.get` 精确读取仍得到 `'IMPL-V1(1)-call1'`，后端键数从 2 增至 3（旧条目 + 新条目 + 版本指针）。
- 官方 docstring 明确警告（`__init__.py:1442-1455`）：旧计算结果仍留在后端，建议给 memoize 较高 timeout，让换 token 后的旧条目最终被后端回收。
- **作用组件取决于传入的是哪种引用**（`reset` 只替换 `fetch_keys[-1:]`，即最后一个指针，`913-916`；注释见 `894-895, 911-912`）：
  - 传入普通包装器/类级方法 `cache.delete_memoized(Adder.add)`，或调用包装器上的无参属性 `adder1.add.delete_memoized()`（该 lambda 闭包持有的是**未绑定的原始包装器** `memoized_fn`，`__init__.py:1324`）→ 只轮转**函数级指针** → 所有实例的后缀同时改变，即全实例换代。测试 `test_memoize_classfunc_delete_via_attribute`（`tests/test_memoize.py:249-274`）验证 `adder1.add.delete_memoized()` 后 adder2 的缓存也失效。
  - 传入绑定方法 `cache.delete_memoized(adder1.add)` → `function_namespace` 识别 `__self__`（`utils.py:129-132`）→ 轮转**该实例的指针** → 只隔离这一个实例，其他实例不受影响（探针 E；文档示例 `docs/usage.rst:330-345`）。
- 跨键形状的连带效应：版本指针按**原始 namespace** 存储，与 `make_name`/`hash_method`/`source_check` 无关。因此对同一函数的某个装饰变体执行无参 `delete_memoized`，会改变该 namespace 下所有变体（包括显式固定了不同 hash/source 选项的装饰）的版本后缀。

#### (c) `cache.delete_memoized(f, *args, **kwargs)`（带参数）—— 精确删除单个当前键（`__init__.py:1465-1468`）

- 路径：`_ensure_self_arg()` 为绑定方法补上实例（`1470-1496`，2.5.0 起绑定方法无需显式传 self），然后用 **`f.make_cache_key(f.uncached, *args, **kwargs)`** 现算键并 `self.delete(cache_key)`。
- 它只删一个键，**不动版本指针**，因此同函数其他参数、其他代次不受影响（测试 `test_memoize_no_timeout_delete` 等）。
- 换版/配置漂移下的关键陷阱：删除用的键与写入用的键必须由**同一套键形状规则**算出。`make_cache_key` 虽在装饰时创建，但其全局选项是调用时解析的（2.1）；若写入后 `CACHE_HASH_METHOD`/`CACHE_SOURCE_CHECK` 或 `cache.hash_method`/`cache.source_check` 发生变化，用新包装器/新配置计算出的删除键与旧条目键不一致，删除会落空（`tests/test_hash_method.py:115-132` 与 `tests/test_memoize.py:1103-1124` 专门回归"delete 必须与配置后的键一致"）。探针 H 实证：md5 时代键 `kRrIf8NdszBhZx+DpH2L1X` 与 sha 时代键 `2aYw6w7caWAw0R/WpH2L1X` 并存且共用版本尾 `DpH2L1X`；用新 sha Cache 的包装器执行 `c_sha.delete_memoized(drift, 9)` 后，新键被删（`new present=False`），旧 md5 键仍在且 `c_md5.get(k_old)` 仍返回 `'old-impl-9'`。
- 反过来，在共享边界内（键本就相同），带参删除删的正是新旧实现共用的那个键，之后新旧任一实现调用该参数都会重算。

#### (d) `cache.delete_memoized_verhash(f)` —— 删除版本指针本身（`__init__.py:1498-1515` → `_memoize_version(delete=True)`，`896-898`）

- 与 (b) 的区别：(b) 是"立即写入一个新 token"，(d) 是"删掉指针键"。`delete=True` 时只 `delete_many(fetch_keys[-1])`（同样只删最后一个指针：绑定方法删实例指针，普通函数/类级引用删函数指针），并返回 `(fname, None)`。
- 下一次键计算发现指针缺失，会铸造新 token（`903-909`），效果等同于一次轮转；但在"删除后、首次调用前"存在一个无指针窗口，并发首次调用可能各自铸造 token，`set_many` 最后写入者胜，少数条目可能以将被覆盖的后缀写入而成为孤儿。
- 文档警告（`1500-1508`）：用旧 hash 创建的键会留下，需应用自行保证它们有 TTL 或另行清理。探针 I 实测：删除指针后两个条目键 `7LUqp6ILgXOh1EWE+iGmwa`、`LEOiOAFtydVhLNGv+iGmwa` 全部存活；再次 `orphan(1)` 后出现新后缀键 `7LUqp6ILgXOh1EWEVY/6hU`，而两个旧键仍在后端。

#### (e) TTL 自然回收

- 条目按写入时的 timeout 过期（SimpleCache 惰性清理：`get/has/_prune` 时按 `expires < now` 移除，`cachelib/simple.py:55-65`；Redis/FileSystem 由各自 TTL/清理机制回收）。
- 版本指针 TTL 锚定最新写入（见 1.2）。这带来一个对换版重要的时序性质：**版本指针通常比最早的旧条目活得更久**（它在每次新写入时续期），所以单纯等待旧条目过期并不会让版本代次自动切换；只要还有新写入在续期，旧后缀的可达性完全由"是否已轮转/键形状是否变化"决定，而不是由版本指针过期决定。反过来，若函数长期无写入，版本指针最终过期，下次调用会隐式铸造新代——此时旧条目即使尚未过期（理论上版本 TTL ≥ 最近条目 TTL 的设计使这种窗口很小，见三个版本 TTL 测试），也会因后缀变化而不可达。

---

## 4. 新旧实现之间的共享边界与隔离边界

把上述机制收敛为一张边界表。"旧实现"指换版前仍在后端留有条目的实现；"新实现"指换版后接管同一命名空间的函数。

### 4.1 结果共享边界（新实现可以读到旧实现结果的全部条件）

以下条件**同时成立**时，新旧实现对同一组参数共享同一条缓存结果（探针 A/G 实证）：

| 维度 | 共享要求 | 不满足时的效果 |
|---|---|---|
| 后端世界 | 同一后端实例/连接、同一 DB/目录、同一 `CACHE_KEY_PREFIX` | 进入不同存储或不同前缀，互不可见 |
| 函数命名空间 | `__module__` 与 `__qualname__` 相同（同文件同名顶层函数、同类同名方法、同作用域同名嵌套重定义） | 新命名空间拥有独立版本指针与哈希名字 |
| 版本代次 | 版本指针仍是旧 token：未执行无参 `delete_memoized`/`delete_memoized_verhash`，指针未过期后被重建，未 `clear()` | 条目键后缀变化，整代旧条目不可达 |
| 哈希算法 | `hash_method` 解析结果相同（装饰器均未固定且 Cache 级 `CACHE_HASH_METHOD`/`cache.hash_method` 未变；或两者固定同一算法） | 16 字符内容前缀不同（探针 D/H） |
| 源码检查 | 双方 `source_check` 解析结果均为假；或均为真且 `inspect.getsource` 提取的**源码文本逐字节相同**（含装饰器、注释、缩进） | 源码文本差异进入摘要，键分离（探针 B）；注意只改注释/装饰器参数也会分离，而语义等价的同文本换版**不会**分离（探针 G + `tests/test_memoize.py:1043-1057`） |
| 名称改写 | `make_name` 相同（或都为 None） | 哈希输入中的名字不同 |
| 参数归一化 | 函数签名/参数顺序/默认值/`args_to_ignore` 相同，实参经归一化后相等 | 同一逻辑调用可能算出不同 key；被忽略参数反而扩大共享 |
| 实例身份 | 实例方法的 `repr`/`__caching_id__` token 相同（或 `args_to_ignore=["self"]`） | 不同实例各有独立实例指针与 self 摘要 |
| 值语义 | 旧条目仍在 TTL 内且可反序列化；缓存值不是被按 None 处理的 `None` | 过期/None 语义导致重算而非共享 |

**最关键的实践结论**：默认配置（`source_check=False`、sha256、无 `make_name`）下，**"替换函数实现"这一动作本身不构成任何缓存边界**。灰度发布、热重载、同名函数重定义后，新代码会在旧条目 TTL 窗口内持续返回旧实现的结果，且不执行新函数体（探针 A 中新实现调用计数为 0）。这正是题目所指"函数替换会同时影响缓存名称和旧条目的可达性"中最隐蔽的一半：名称恰好不变，于是旧条目保持可达。

共享也有正向价值：若新旧实现对相同输入应产生相同输出（纯重构、性能优化、等价改写），共享可以避免换版后缓存击穿；但对"修了 bug / 改了业务规则"的换版，这会造成陈旧结果持续生效。

### 4.2 隔离边界（任一条件成立，新旧结果即分离）

1. **代次隔离（版本后缀层，粗粒度、跨全部参数）**：无参 `delete_memoized` 轮转（函数级影响所有实例；绑定方法只影响单实例）、`delete_memoized_verhash` 删指针、版本指针过期后重建、`cache.clear()`。隔离的是"后缀"，旧字节仍在后端（除 clear 外）。
2. **内容隔离（16 字符摘要层，细粒度、按参数）**：`source_check=True` 且源码文本变化；切换 `CACHE_HASH_METHOD`/`hash_method`；更换 `make_name`；改变签名或 `args_to_ignore`；参数归一化结果变化。这些只改键前缀、**不动版本后缀**，所以新旧键同代并存。
3. **身份隔离**：函数改名/换模块/换 `__qualname__`；实例 `repr`/`__caching_id__` 不同；方法是否经实例访问决定实例指针是否参与。
4. **存储隔离**：切换 `CACHE_TYPE`/后端连接/DB/`CACHE_DIR`/`CACHE_KEY_PREFIX`；`clear()`（按前缀或 flushdb）。
5. **时间隔离**：条目 TTL 到期；版本指针长期无写入而过期后隐式换代。
6. **应用层强制重算**：`forced_update` 为真、`is_stale` 判定为真、`unless` 旁路（旁路不写缓存，严格说不产生键边界但跳过读写）。

### 4.3 两层隔离的正交性与"边界矩阵"

版本后缀与内容前缀是**正交的两个维度**，探针与测试共同证明：

- 改哈希算法（内容层）时版本后缀不变：`test_configured_hash_method_changes_memoize_key` 注释"the version hash stays identical and only the digest can differ"（`tests/test_hash_method.py:143-149`），探针 D/H 实测两键尾段相同。
- 轮转版本（代次层）时内容前缀不变：探针 A 中 `EyFEhRrij5+CoKUcQ` 前缀在轮转前后完全一致，仅尾段 `QJl2/m → fhdA89`。
- `source_check` 变化同时改变内容前缀，但不改变版本指针键名与后缀（探针 B 两键同后缀）。

典型换版操作的行为矩阵：

| 换版/运维动作 | 内容前缀 | 版本后缀 | 新实现读到旧条目？ | 旧条目物理去向 |
|---|---|---|---|---|
| 同名同配置替换函数体（默认） | 不变 | 不变 | **是（静默共享）** | 同键被新写覆盖，或等 TTL |
| 同名替换 + `source_check=True`，源码文本改变 | 变 | 不变 | 否 | 留存至 TTL / 手工删 / clear |
| 同名替换 + `source_check=True`，提取文本相同 | 不变 | 不变 | 是 | 共享（source_check 不识别替换事件） |
| 升级改 `CACHE_HASH_METHOD` | 变 | 不变 | 否 | 文档明确：不可达但留存至过期 |
| 装饰器加/改 `make_name` | 变 | 不变（版本键名不变） | 否 | 留存；无参 delete 仍会跨变体轮转 |
| 函数改名/移动/类改名 | 变（名字入摘要） | 独立新指针 | 否 | 旧命名空间整套留存 |
| 部署后 `cache.delete_memoized(fn)` | 不变 | 轮转 | 否（全部参数） | 全部旧代键孤儿，靠 TTL 回收 |
| `cache.delete_memoized(adder1.add)` | 不变 | 仅该实例 token 轮转 | 仅该实例否 | 该实例旧代键孤儿；其他实例共享不受影响 |
| `cache.delete_memoized(fn, *args)` | 不变（按当前配置算键） | 不变 | 仅目标参数的当前键被删 | 删一个键；配置漂移时可能删不到旧键 |
| `cache.delete_memoized_verhash(fn)` | 不变 | 指针被删，下次重建 | 否 | 旧代键全部孤儿（官方警告） |
| `cache.clear()` | — | 指针一并删除 | 否 | 物理删除（带前缀按前缀，否则 Redis flushdb） |
| 仅等待 TTL | 不变 | 近期有写入则持续续期 | 旧条目过期后 miss | 后端回收 |

---

## 5. 实证记录（本工作区复现）

探针脚本在项目内临时目录 `analysis_scratch/` 编写、用 `.venv/bin/python` 直接运行（针对 `src/` 的可编辑安装），关键输出已嵌入上文。汇总：

1. **同命名空间替换 + 默认配置 → 完全共享**：新旧键均为 `EyFEhRrij5+CoKUcQJl2/m`；新包装器调用返回旧实现结果，新体执行 0 次（探针 A）。
2. **版本轮转 → 切换后缀且旧字节保留**：reset 后版本 `QJl2/m → fhdA89`，新键 `EyFEhRrij5+CoKUcfhdA89`；旧键仍在后端且可按精确键读出旧值；随后带参删除精确生效、`clear()` 清空全部（探针 A）。
3. **`source_check=True` + 源码文本变化 → 内容隔离、版本后缀共享**：键 `U3Hg33rWdMQ95DpPZRzpdU` vs `Hs9fnPCMm9uf0SunZRzpdU`；`inspect.getsource` 实测包含装饰器行、`def` 行与函数体（探针 B）。
4. **三份逐字节相同的重定义 + `source_check=True` → 三键相同、结果均为 `'v1'`、函数体仅执行 1 次**；轮转后才出现新后缀并执行新体（探针 G）。这解释了 `tests/test_memoize.py:1030-1057` 中 `test_memoize_with_source_check_enabled` 的实际行为：第三次重定义的源码文本与第一次相同，`forth_try == first_try` 正是共享同一键的结果；而 `assert third_try[0] != first_try` 比较的是时间戳字符串的首字符与整个字符串，恒为真，并不构成对第二代隔离的强断言。
5. **哈希配置漂移 → 前缀分离、后缀共享；带参删除只命中新形状键**（探针 D/H）。
6. **`delete_memoized_verhash` → 仅删指针，条目孤儿留存，下次调用 mint 新后缀**（探针 I）。
7. **实例方法双指针与按实例轮转**（探针 E）；**版本指针 TTL 锚定最新写入**（探针 F，与 `tests/test_memoize.py:94-149` 一致）。
8. 测试基线：`.venv/bin/pytest tests/test_memoize.py -q` → `56 passed`；`.venv/bin/pytest tests/ -q` → `252 passed, 81 skipped`（跳过项为无 redis-server/memcached 或可选依赖的后端用例）。

---

## 6. 换版时控制可见性的操作建议

按"想要的隔离强度"选择手段，并注意每种手段的边界与代价：

1. **业务语义变了、要求所有参数立即不再使用旧结果**：部署新代码后对该函数执行一次无参 `cache.delete_memoized(fn)`（或 `fn.delete_memoized()`）。它立即切换版本代次，多进程共享同一后端时所有进程的新调用都会通过同一个 `_memver` 指针看到新代；旧条目依赖 TTL 回收，因此应让 memoize timeout 与可接受的陈旧窗口/回收周期匹配。
   - 实例方法要全实例换代：用类级引用 `cache.delete_memoized(Adder.add)` 或 `adder.add.delete_memoized()`；只换一个实例：`cache.delete_memoized(adder.add)`。
2. **希望"源码变了自动隔离"且换版频繁（开发/预发）**：对易变函数开启 `source_check=True`。代价是每次调用 `inspect.getsource`（官方文档建议生产关闭，`docs/usage.rst:524-527`），且它只认提取出的源码文本——注释/装饰器变化也会换键，而同文本的等价替换不会隔离。
3. **需要显式、可靠的版本号**：用 `make_name=lambda n: f"{n}:v2"`（或把版本号纳入 `args_to_ignore` 之外的显式参数）做内容级隔离；若希望连版本轮转都按变体独立，可配合不同 Cache 实例/前缀或在键中加入发布版本。注意 `make_name` 不改变 `_memver` 命名空间，无参 `delete_memoized` 仍会跨该函数的所有装饰变体轮转。
4. **升级涉及 `CACHE_HASH_METHOD`/序列化器/后端**：把它视为一次全量键形状迁移——旧键逻辑不可达且不会被自动删除；若后端是共享 Redis，建议同时切换 `CACHE_KEY_PREFIX`（如 `flask_cache_v2_`）形成干净命名空间，或在确认爆炸半径后用 `cache.clear()`（有前缀时仅清前缀，无前缀时 Redis `flushdb`）。
5. **精确失效单个参数**：始终用与写入时一致的装饰器选项和 Cache 配置调用 `cache.delete_memoized(fn, *相同顺序参数)`；配置热变更后先确认 `fn.make_cache_key(...)` 能算出目标键（仓库已有多个回归测试守护这一点）。
6. **不要依赖"重新定义函数"来让缓存失效**：默认配置下同 `__qualname__` 替换会静默命中旧结果（第 4.1 节）。为换版流程补一条回归测试：同名重定义后用可计数的实现断言新体被执行（当前套件覆盖了 `source_check` 与版本轮转，但没有直接断言"默认配置同名替换不共享"的用例——探针 A 所验证的行为目前仅由本分析的临时脚本复现）。
7. **清理孤儿数据**：版本轮转、verhash 删除、键形状漂移都会留下不可达旧键；除 TTL 外，可用后端的前缀扫描/删除或运维任务按命名空间清理；`delete_memoized_verhash` 后尤其要确保旧键有 TTL。

---

## 7. 代码位置索引

| 主题 | 位置 |
|---|---|
| 配置三层合并与默认值 | `src/flask_caching/__init__.py:218-250` |
| `hash_method`/`source_check` 固化与校验 | `src/flask_caching/__init__.py:266-275` |
| 后端选择与 `CACHE_KEY_PREFIX` 消费 | `src/flask_caching/__init__.py:287-333`；`src/flask_caching/backends/rediscache.py:93-95,167-174`（cachelib） |
| 哈希/源码检查的调用时解析 | `src/flask_caching/__init__.py:358-370` |
| `memoize` 装饰器与读写主流程 | `src/flask_caching/__init__.py:1104-1327`（读 `1229-1281`，写与版本续期 `1283-1310`，属性挂载 `1312-1324`） |
| 条目键构造（三层拼接） | `src/flask_caching/__init__.py:926-970` |
| 参数归一化与 self/cls 身份 | `src/flask_caching/__init__.py:972-1048` |
| 版本指针键名/随机 token | `src/flask_caching/__init__.py:63-65, 862-866` |
| 版本指针读写/reset/delete/refresh | `src/flask_caching/__init__.py:868-924` |
| `delete_memoized`（无参轮转 / 带参精确删） | `src/flask_caching/__init__.py:1329-1468` |
| 绑定方法 self 补全 | `src/flask_caching/__init__.py:1470-1496` |
| `delete_memoized_verhash` | `src/flask_caching/__init__.py:1498-1515` |
| `function_namespace` 与实例 token/字符净化 | `src/flask_caching/utils.py:24-28, 114-176` |
| cachelib `timeout=0` 永不过期与 SimpleCache 清理 | `.venv/lib/python3.12/site-packages/cachelib/simple.py:55-124`；`cachelib/base.py:66-69,147-163,199-205` |
| 版本生命周期测试 | `tests/test_memoize.py:94-172, 249-324` |
| 换版/源码检查测试 | `tests/test_memoize.py:1030-1124` |
| 哈希配置继承与删除一致性测试 | `tests/test_hash_method.py:94-150` |
| 官方文档语义 | `docs/usage.rst:296-345`（删除 Memoize）、`docs/usage.rst:511-554`（source_check / hash_method）、`docs/configuration.rst:70-86` |

---

### 附：分析边界说明

本报告的运行实证基于 `SimpleCache`（进程内后端）与对共享后端键空间的等价模拟（探针 D/H 将两个 Cache 对象指向同一物理后端，以对应多进程部署中共享 Redis 的情形）；Redis/Memcached/FileSystem 上的键拼接、版本指针逻辑与 SimpleCache 完全共用 `Cache` 层代码，差异仅在后端 TTL、前缀与 `clear` 实现，相关差异已在 1.3 与 3.3 中标注。未对真实 Redis/Memcached 服务做运行验证（本机测试套件中相关用例按环境跳过）。
