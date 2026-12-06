# Flask-Caching `memoize` 调用等价性分析

分析对象：`src/flask_caching/__init__.py` 的 `Cache.memoize`、`Cache._memoize_make_cache_key`、
`Cache._memoize_kwargs_to_args`、`Cache._memoize_version`、`Cache.delete_memoized`，以及
`src/flask_caching/utils.py` 的 `get_arg_names` / `get_arg_default` / `function_namespace` / `get_id`。

结论基于源码阅读 + 在项目自身依赖（flask 3.1.3、cachelib `SimpleCache`）上运行的探针脚本，并与
`tests/test_memoize.py`（56 项）及全量测试（252 passed, 81 skipped）交叉验证。

> 一句话结论：memoize 的"调用等价"不是 Python 的调用等价，而是**归一化后字符串镜像的等价**。
> 归一化只认识 `POSITIONAL_OR_KEYWORD`、`KEYWORD_ONLY`、`**kwargs` 和硬编码的 `self`/`cls`，
> 不认识 `POSITIONAL_ONLY` 与 `*args` 的名字；默认值被"实参化"成 `None` 或活取当前默认值。
> 于是同一逻辑调用可能因语法不同而**不共享**，不同逻辑调用也可能**共享**，
> 而按参数删除只删除"用同一语法重新算出的那一个 key"。

---

## 1. 三阶段管线

一个 memoized 调用的最终缓存键（`__init__.py:926-970`）：

```
cache_key = base64( hash( altfname + repr(keyargs) + repr(keykwargs) [+ source] ) )[:16]
            + "".join(version_data_list)      # 6 或 12 字符，函数版本 [+ 实例版本]
```

- `altfname = make_name(fname)`，若 `make_name` 可调用（`__init__.py:945`）。
- `(keyargs, keykwargs)` 来自 `_memoize_kwargs_to_args`（POK 全部实参化成元组，剩余 `**kwargs` 排序成 `OrderedDict`）。
- 版本来自 `_memoize_version`：`function_namespace(f, args)` 决定 `fname` 与可选 `instance_fname`
  （`utils.py:121-176`），随机 `uuid4` 版本串由缓存后端保存，删除时只更换版本串。
- `cache_none`、`is_stale`、`response_filter` 影响"是否认作命中/是否写入"，但不改变键。

三个阶段各自的职责：

| 阶段 | 入口 | 决定什么 |
|---|---|---|
| 归一化 | `_memoize_kwargs_to_args` + `make_name` + `hash` + `_memoize_version` | 哪些调用折叠为同一个键；键的版本前缀决定旧条目是否还能被找到 |
| 命中 | `decorated_function` 的 `get` / `has` / `is_stale` / `forced_update`（`__init__.py:1234-1281`） | 该键是否命中；命中后是否仍重算 |
| 清除 | `delete_memoized` 定向删除或版本轮换；`delete_memoized_verhash`（`__init__.py:1329-1515`） | 删除"哪一个键"或"整代版本"；旧条目是否变成不可达孤儿 |

---

## 2. 归一化阶段：按参数种类

### 2.1 `POSITIONAL_OR_KEYWORD`（POK）——设计中的主路径

`get_arg_names` 只收集 POK（`utils.py:80-89`）。`_memoize_kwargs_to_args`（`__init__.py:972-1048`）
按签名顺序把每个 POK 还原成一个"位置槽"：

1. 若该名字在 `args_to_ignore` 中 → 槽值固定为 `None`，且仍推进 `arg_num`（`:991-993`）。
2. 若首参名为 `self`/`cls` 且是类实例（非 class）→ 槽值取 `get_id(args[0])`（`repr` 或 `__caching_id__`，`:994-1006`）。
3. 若名字出现在 `kwargs` → 取 kwargs 值，并从剩余 kwargs 中移除（`:1008-1010`）。
4. 否则若还有未消费的位置实参 → 取 `args[arg_num]`（`:1011-1013`）。
5. 否则若有非 `None` 默认值 → 取默认值（`:1014-1016`）。
6. 否则 → `None`（`:1017-1019`）。

结果：`new_args` 是定长元组（每个 POK 一个槽），再追加 `args[len(arg_names):]`（多余位置实参，`:1042`）；
剩余 kwargs 排序后转为 `OrderedDict`（`:1043-1048`）。

因此对 POK 而言，下列写法**确实合并**（有测试 `tests/test_memoize.py:417`、`:844`）：

```python
f(1, 2)  ==  f(1, 2, c=1)  ==  f(1, 2, 1)  ==  f(a=1, b=2, c=1)
```

也对 POK 默认值成立（`tests/test_memoize.py:35`）：

```python
f(a, b=0):  f(1) == f(1, 0) == f(1, b=0) == f(a=1, b=0)
```

### 2.2 `KEYWORD_ONLY`——不进入 `new_args`，只作为剩余 kwargs

`get_arg_names` 只返回 POK，所以 keyword-only 参数**不在签名槽循环里**；
它们只有在调用方显式传入时才落入 `kwargs`，并在 `kw_keys_remaining` 过滤后进入
`OrderedDict`（`:985`、`:1043-1047`）。

关键后果：**keyword-only 的默认值不会在键里被补出来**。

```python
def g(a, b, *, c=5): ...
g(1, 2)      -> 键 kwargs = OrderedDict()          # 不含 c
g(1, 2, c=5) -> 键 kwargs = OrderedDict([("c", 5)])
```

两者本应等价，但键不同（探针实测：`K(g,1,2) != K(g,1,2,c=5)`，分别多算一次）。
`args_to_ignore` 中的 keyword-only 名字则由于 `kw_keys_remaining` 过滤（`:985`）而不进入键，
显式传任意值都不影响键——这是极少数"默认/显式/任意值"真的能合并的参数类别。

### 2.3 `POSITIONAL_ONLY`（`def f(a, /, b)`）——归一化不认识它

`get_arg_names` 明确排除非 POK（`utils.py:85-89`），所以位置限定参数：

- 不产生名字槽；
- 不能按名字从 `kwargs` 取值（语法上也不允许）；
- 但 `new_args.extend(args[len(arg_names):])`（`:1042`）用的是**POK 名字数量**而非 POK 实参数量，
  导致位置实参与槽位整体错位。

实测（`def pd(a, /, b=0, c=5)`，`arg_names == ["b", "c"]`）：

| 调用 | 实际语义 | 归一化键镜像 |
|---|---|---|
| `pd(1, 5)` | `a=1, b=5, c=5` | `(1, 5)` |
| `pd(1, c=5)` | `a=1, b=0, c=5` | `(1, 5)` |

**两个语义不同的调用产生同一个键**：后一个调用直接返回前一个调用的结果
（实测 `pd(1,5)` 之后 `pd(1,c=5)` 没有再次执行函数体）。这是"结果共享"越过正确性边界的地方。

另外 `get_arg_default(f, i)`（`__init__.py:990`，`utils.py:92-95`）用 `arg_names` 的循环下标
去索引**完整签名**参数，一旦签名中 POK 与位置限定/仅关键字交错，默认值也会错位读取。

### 2.4 `VAR_POSITIONAL`（`*args`）与 `VAR_KEYWORD`（`**kwargs`）

- `*args`：没有名字槽。所有正常位置实参先被 POK 槽消费，剩余部分整体追加（`:1042`），
  因此 `args_to_ignore=["args"]` **无效**（实测 `K(v,1,2) != K(v,1,3)`）。
- `**kwargs`：按 `kw_keys_remaining` 过滤后排序进入 `OrderedDict`（`:985`、`:1043-1048`），
  所以 `f(1, d=5, e=8) == f(1, e=8, d=5)`（`tests/test_memoize.py:433-444`）；
  被 `args_to_ignore` 命名的未知关键字同样从键中剔除（实测 `kri`/`kwx` 场景均合并）。

### 2.5 `self` / `cls` 与实例身份

`function_namespace`（`utils.py:121-176`）确定版本命名空间：

- 绑定方法通过 `f.__self__` 得到实例 token；`args` 中首参为 `self` 且是实例时也得到 token（`:131-134`）。
- token 来自 `get_id` = `repr(obj)`，或对象提供的 `__caching_id__()`（`utils.py:114-118`）。
- `cls` 必须是真正的 class，否则抛 `ValueError`（`utils.py:138-143`）。

因此"业务身份"实际由 `repr`/`__caching_id__` 承担：两个 ORM 对象若 `repr` 相同（例如同一行 id），
会共享条目**并共享实例版本键**——删除一个等于删除整代（`docs/usage.rst:239-245`、`:355-356`）。
默认 `repr` 含内存地址，所以跨进程/重启后同一实例的键与版本都不同。

---

## 3. 默认值语义

### 3.1 默认值被"活取"而非固化

`get_arg_default`（`utils.py:92-95`）在**每次计算键时**读取 `inspect.signature(f).parameters[i].default`。
所以函数默认值变化（代码重新部署、猴子补丁、`__defaults__` 改动）会**静默切换键**：

```python
f(a, b=0); f(1) -> key_0
f.uncached.__defaults__ = (9,)      # 等价于发布新默认
f(1) -> key_9                        # 与 key_0 不同
```

旧条目仍在后端，但新键不再指向它；恢复旧默认后又"复活"旧条目（实测：`dv(1)` 恢复后命中旧值且不重算）。
这是"调用语法没变、代码/配置变了"时旧条目可达性变化的主要来源。

### 3.2 `None` 的双重含义：缺省与显式 `None` 同键

`get_arg_default` 把 `inspect.Parameter.empty` 映射成 `None`（`utils.py:95`），
`_memoize_kwargs_to_args` 的兜底分支也写 `None`（`:1017-1019`），且"默认值是 None"走同一分支。
因此：

| 签名/调用 | 键槽值 |
|---|---|
| `def f(a, b)` + `f(1, None)` | `None` |
| `def f(a, b)` + `f(1)`（**非法调用**） | `None` |
| `def f(a, b=None)` + `f(1)` | `None` |
| `def f(a, b=None)` + `f(1, None)` | `None` |

实测：先 `f(1, None)` 写入后，`f(1)` 这种本应 `TypeError` 的调用**直接从缓存返回**，
不触发函数体。默认值 `0`（或其他非 `None` 假值）则不会与 `None` 混同——这正是
`tests/test_memoize.py:35` 守护的行为。换言之：显式 `None` 是"归一化中的通配值"，
它同时吃掉"缺省参数"这一格。

### 3.3 POK 默认值的三种写法合并

对 POK 默认值，6 个槽分支保证"省略 / 位置显式 / 关键字显式 / 全关键字"都落到同一槽值，
所以 `f(1, 2, c=1)` 与 `f(1, 2)` 合并；但 keyword-only 和位置限定参数没有这条保证（见 2.2/2.3）。

---

## 4. `args_to_ignore` 在三阶段的联合作用

`args_to_ignore` 是装饰器参数（`__init__.py:1115`、文档 `:1209-1213`），被传入**两处**：

1. `_memoize_version(..., args_to_ignore=...)`（`:936-941` 调用，`:886-888` 消费）：
   - 若含 `"self"` → `instance_fname = None`，版本键从"每实例"退化为"每函数"，
     所有实例共享条目，任何实例级删除都退化为整代删除（`tests/test_memoize.py:623`）。
2. `_memoize_kwargs_to_args(..., args_to_ignore=...)`（`:948-950` 调用，`:981` 消费）：
   - 被命名的 POK 槽固定为 `None`，但仍推进 `arg_num`（`:991-993`）；
   - 被命名的 kwargs（含 keyword-only、`**kwargs` 成员）从剩余集合剔除（`:985`）；
   - 未被 POK 命名的 `*args` 不受影响。

效果矩阵（实测）：

| 参数种类 | `args_to_ignore` 是否生效 | 跨语法合并 | 定向删除现状 |
|---|---|---|---|
| POK | 是（按名字，任意值/省略都同键） | 是 | 宽容：用不同值删除也能命中 |
| keyword-only | 是（按名字，任意值/省略都同键） | 是 | 宽容 |
| `**kwargs` 成员 | 是 | 是 | 宽容 |
| `*args` | 否（名字不在槽里） | 否 | 正常（需同参数） |
| `self` | 是，且同时改版本命名空间 | 所有实例合并 | 删除波及所有实例 |

注意到 `_memoize_kwargs_to_args` 用 `kwargs.pop("args_to_ignore", None)`（`:981`）
从**调用实参**里取控制参数：如果被装饰函数恰好有一个真实参数叫 `args_to_ignore`，
调用时会与内部关键字冲突，抛
`TypeError: _memoize_kwargs_to_args() got multiple values for keyword argument 'args_to_ignore'`。
该异常在 `decorated_function` 的 `except Exception` 中（`__init__.py:1271-1275`）被吞掉并
**直接走未缓存调用**（`app.debug=True` 时重新抛出）。即保留名会让该函数的 memoize 静默失效。

---

## 5. 命中阶段

`decorated_function`（`__init__.py:1229-1310`）在键算好之后：

1. `forced_update` 为真 → 跳过 `get`，强制重算但仍写回同键。
2. `rv = self.get(cache_key)`（`:1250`）。
3. 若 `rv is None`：`cache_none=False` 当作未命中；`cache_none=True` 用 `self.has(cache_key)` 区分
   "键不存在"与"值就是 None"（`:1256-1266`）。`has()` 不是所有后端都高效实现，
   取决于后端能力。`None` 结果在默认配置下**每次都会重算**（实测）。
4. `is_stale(rv, ...)` 为真 → 视为未命中并重算（`:1268-1270`）。
5. 命中/未命中信号发送**原始** `args/kwargs`，而非归一化后的镜像（`:1277-1281`）。

版本部分有两个容易忽略的语义：

- **`make_cache_key` 有副作用**。`_memoize_version` 在版本键缺失时会生成并 `set_many` 写入
  （`__init__.py:903-922`）。因此"只算键不调用"也会创建/刷新版本键；`delete_memoized`
  的定向分支也走这条路径，于是删除动作本身可能重建版本。
- **版本键寿命与条目耦合**。初次版本写入用 `VERSION_TIMEOUT = 0`（`:62-64`，即不设过期），
  首次成功写入后 `decorated_function` 以 `refresh=True, timeout=cache_timeout` 重写版本
  （`:1291-1305`），使版本键寿命跟上条目寿命（`tests/test_memoize.py:94-149` 覆盖）。

所以"命中"实际由两段共同决定：`hash(归一化镜像)` 决定键的第一段，
`版本串` 决定这一代是否还挂着；任一变化都表现为静默未命中（不会报错）。

---

## 6. 清除阶段

### 6.1 定向删除：重算键必须与写入时"同镜像、同版本"

`delete_memoized(f, *args, **kwargs)`（`__init__.py:1457-1468`）：

```python
cache_key = f.make_cache_key(f.uncached, *args, **kwargs)
self.delete(cache_key)
```

注意它用**未装饰函数** + 调用方给的参数重算键，因此：

- 参数语法必须和缓存时归一化到**同一镜像**，否则删的是另一个键；
- 版本必须仍是写入时那一代（版本键丢失/轮换后，重算得到的是新版本，定向删除落空）；
- `source_check`/`hash_method` 必须与写入时一致（键的摘要段才相同）。

`_ensure_self_arg`（`__init__.py:1470-1496`）只在 `arg_names[0] == "self"`（即 POK `self`）时
把绑定实例补进 `args`。这解释了测试中的两组边界：

- `delete_memoized(adder1.add, 3)` 可行；`delete_memoized(Adder.add, adder1, 3)` 也可行
  （`tests/test_memoize.py:567-621`）。
- `delete_memoized(adder1.add, b=3)` 可行，但 `delete_memoized(Adder.add, b=3)` 抛
  `ValueError`（`tests/test_memoize.py:646-664`）：版本命名只认 `__self__` 或**位置** `args[0]`，
  关键字语法无法提供实例身份。

### 6.2 整体清除：只轮换版本，不删物理条目

`delete_memoized(f)`（无参数）→ `_memoize_version(reset=True)`（`__init__.py:1463-1464`）：

- 有 `instance_fname` 时只重置**实例**版本（`fetch_keys[-1:]`，`:913-916`），函数版本不动；
- 否则只重置**函数**版本；
- 新版本 = 新 `uuid4`，与旧版本无关联。

物理条目（以旧版本串结尾的键）**仍然留在后端**，只能通过 `cache.get(old_key)` 直接读取，
业务 API 再也算不出它。它们靠超时/淘汰回收——这正是 `delete_memoized` docstring
"leaves computed caches … in the backend" 的含义（`:1429-1455`）与文档警告。
`delete_memoized_verhash` 走 `delete=True` 分支，删除版本键本身（`:1498-1515`），
下次计算键时重新生成新版本，效果与轮换相同。

### 6.3 清除阶段的可达性公式

设写入时镜像 `M_w`、版本 `V_w`，删除时镜像 `M_d`、版本 `V_d`：

```
定向删除命中  ⇔  M_w == M_d 且 V_w == V_d 且 摘要参数(source/hash)一致
整体清除生效  ⇔  新版本 V_new 不等于 V_w（旧键从此不可达，但物理存在）
```

版本 `V_d` 在删除时若已丢失，`make_cache_key` 会**新建**一个 `V_new`（副作用），
此时"删除一个不存在的键"成功返回但旧条目毫发无损（实测：手工 `cache.delete(ver_key)` 后
`delete_memoized(g, 5)` 返回成功，旧条目仍在、下次调用仍重算）。

---

## 7. 调用语法改变时的边界矩阵

下表中"共享"指第二次调用直接返回第一次结果（探测以"函数体执行计数"判定）；
"定向删除可达"指用该语法 `delete_memoized` 能真正删掉写入时条目。

### 7.1 同一逻辑调用、不同语法

| 签名 | 变体 | 是否共享 | 依据/测试 |
|---|---|---|---|
| `f(a, b=0)` | `f(1)` / `f(1,0)` / `f(1,b=0)` / `f(a=1,b=0)` | **是**（4 合 1） | `tests:35`、`tests:417` |
| `f(a, b=0)` | `f(1,None)` vs `f(1)` | 否（`None` 不是 `0`） | `tests:35` |
| `f(a,b,c=1)` | 全位置 / 混用 / 全关键字 | 是 | `tests:417`、`:844` |
| `f(a,b,*,c=5)` | `f(1,2)` vs `f(1,2,c=5)` | **否**（keyword-only 默认不补槽） | 实测 |
| `f(a,b,*,c=5)` | `f(1,2,c=5)` 重复 | 是 | 实测 |
| `f(a,/,b=0,c=5)` | `f(1,5)` vs `f(1,c=5)` | **是**（错误共享，语义不同） | 实测 |
| `f(a,/,b)` | `f(1,b=2)` vs `f(2,b=2)` | **是**（`a` 被丢弃/错位） | 实测 |
| `f(a,/,b)` | `f(a=1,b=2)` vs `f(2,b=2)` | 否（关键字形式走 `**kwargs` 残留） | 实测 |
| `f(a,b)` | `f(1,a=2)` vs `f(2,1)` | **是**（非法重复绑定与合法调用同镜像） | 实测 |
| `f(a,b)` | `f(1)`（非法） vs `f(1,None)` | **是**（未命中时也直接返回缓存） | 实测 |
| `f(a,**kw)` | 关键字顺序不同 | 是（排序后 `OrderedDict`） | `tests:433` |
| `f(*args)` | `args_to_ignore=["args"]` | 否（名字无效） | 实测 |
| `f(a,b)` + `args_to_ignore=["b"]` | 任意 `b` 值/省略 | 是 | `tests:1144`、`:1166` |

### 7.2 定向删除 `delete_memoized(f, …)`

| 缓存时语法 | 删除时语法 | 是否删到 | 说明 |
|---|---|---|---|
| POK 默认省略/显式 | 任一默认形式 | 是 | 归一化同镜像 |
| keyword-only 省略 | 显式 `c=5` | **否** | 镜像不同；反之亦然 |
| 被 ignore 的 POK/kwonly | 任意值/省略 | 是 | 槽固定 `None` / 被剔除 |
| 位置限定参数 | "自然"写法 | 可能删错/删不到 | 镜像错位；甚至与别的调用同键 |
| `self`（POK，绑定方法） | `delete_memoized(adder1.add, 3)` | 是 | `_ensure_self_arg` 补实例 |
| `self`（POK，类访问） | `delete_memoized(Adder.add, adder1, 3)` | 是 | 需显式实例 |
| `self`（POK） | `delete_memoized(Adder.add, b=3)` | 抛 `ValueError` | 关键字无法给实例 |
| `self`（位置限定 `def m(self, /, b)`） | `delete_memoized(c1.m, 7)` | **否** | `_ensure_self_arg` 不识别 `/`；命中键含实例、删除键不含 |
| `self`（位置限定） | `delete_memoized(c1.m)` 整体清除 | **否** | 删除侧 `function_namespace(bound)` 得到实例版本键，命中侧位置限定 self 得不到实例版本 → 重置空键 |
| `self` + `args_to_ignore=["self"]` | `delete_memoized(adder1.add, 3)` | 删到，但波及所有实例 | 版本退化为函数级 |
| `classmethod` | `delete_memoized(cls.big_foo, cls, …)` | 是 | 类必须显式传入（`tests:690`） |
| 任意 | `delete_memoized(f)` | 整代不可达 | 版本轮换，物理条目保留 |

### 7.3 旧条目的可达性边界

设旧条目键 `K_old = hash(M_old) + V_old`。可达性取决于"当前配置能否重新算出 `K_old`"：

| 触发变化 | 旧条目是否会被再次命中 | 能否被定向删除找到 | 物理是否消失 |
|---|---|---|---|
| 同签名、默认值不变、语法等价 | 是 | 是 | 否（覆盖写同键） |
| 仅 keyword-only 写成显式默认（或反之） | 否（并行命名空间） | 否（除非换成旧语法删除） | 否 |
| POK 默认值被代码/配置改动 | 否；改回旧默认则**重新可达** | 改回后才能删到 | 否 |
| `source_check` 打开/源码变化 | 否；恢复源码后**重新可达** | 当前源码下删不到旧键 | 否 |
| `hash_method` 变化 | 否（摘要段不同） | 否 | 否 |
| `args_to_ignore` 列表变化 | 否（镜像不同） | 否（除非按旧配置重算） | 否 |
| `make_name` 变化 | 否（`altfname` 段不同，版本不变） | 否（需旧 `make_name`） | 否 |
| `delete_memoized(f)` / `verhash` | 否（新随机版本，旧版本永不复原） | 定向删除也落空 | 否（永久孤儿，直到超时/淘汰） |
| 版本键被外部删除/过期 | 否（下次算键生成新版本） | 落空 | 否 |
| 进程重启（默认 `repr` 含地址的实例） | 否（新实例 token） | 否 | 取决于后端持久性 |

补充：`make_name` **不能**把两个不同函数合并成同一业务身份——版本串由
`function_namespace(f)` 决定，与 `make_name` 无关。实测把两个函数都 `make_name` 成 `"same"`，
摘要前缀相同但版本后缀不同，键仍不同；仅 `make_name` 改名的同一函数，其定向删除仍可重算一致。

### 7.4 值的镜像与跨进程稳定性

键里参数值不是值语义，而是 `str/repr` 文本（`__init__.py:954`）：

| 值 | 行为 |
|---|---|
| `1` vs `1.0` vs `"1"` | 键不同（`repr` 不同） |
| 两个内容相同的 `dict`，插入顺序不同 | 键不同（`repr` 保序）→ 逻辑相同却分裂 |
| 内容相同的 `set[str]`，不同 `PYTHONHASHSEED` | `repr` 顺序变 → **跨进程键不同** |
| `[1]` vs `(1,)` | 键不同 |
| 两个实例 `__repr__` 相同（跨类型） | 键相同 → **错误共享** |

所以共享型后端（Redis/Memcached/文件）上，`set`/含无序容器的参数会导致"同一调用在另一 worker 里算不出同一键"。

---

## 8. 风险清单（按影响排序）

1. **位置限定参数导致错误共享 / 静默失效的删除**（高）：`pd(1,5)` 与 `pd(1,c=5)` 同键、
   位置限定 `self` 的定向与整体删除都无效（实测函数体再次执行）。
2. **必需参数省略 ≡ 显式 `None`，非法调用被缓存服务**（高）：本应 `TypeError` 的调用返回缓存值。
3. **keyword-only 默认不补槽**（中）：同一逻辑调用分裂为两个条目，定向删除按另一语法落空。
4. **默认值/`source_check`/`args_to_ignore`/`make_name` 漂移形成并行命名空间**（中）：
   旧条目不可达但物理保留；回滚代码会"复活"旧条目（可能返回陈旧结果）。
5. **整体清除只轮换版本**（中）：`delete_memoized(f)` 后条目数不减，版本键丢失时定向删除也会空转。
6. **`args_to_ignore` 作为真实参数名**（中）：内部 `pop` 冲突抛 `TypeError`，非 debug 下静默绕过缓存。
7. **无序容器/`repr` 身份**（中-高，分布式场景）：`dict` 顺序、`set` 跨进程哈希、默认 `repr` 的地址带来分裂或碰撞。
8. **非法重复绑定 `f(1,a=2)`**（中）：与 `f(2,1)` 同键，归一化不做绑定校验。
9. **`None` 返回值反复重算**（低）：`cache_none=False` 下每次未命中；`cache_none=True` 依赖后端 `has()`。
10. **`make_name` 不是业务身份合并手段**（提示）：版本命名空间始终按函数/实例划分。

---

## 9. 实践建议

- 被 memoize 的函数**不要使用位置限定参数**（`/`）和"仅关键字 + 默认值"混用；
  需要稳定等价时，统一用 POK 并把业务参数显式化。
- 依赖默认值等价时，注意 keyword-only 不参与；若确需"省略即默认"，改为 POK 或显式传值。
- 业务身份用 `__caching_id__` 固定，避免依赖默认 `repr`（尤其是跨进程/重启）。
- 参数值尽量用标量；避免 `dict`/`set` 等无序容器，若必须使用，先转成规范化（如 `frozenset`/排序后的 tuple/JSON 字符串）。
- 不要用 `args_to_ignore` 命名真实参数；它同时作用于版本命名空间（`"self"`）与键镜像。
- 需要"与语法无关"的失效，用 `delete_memoized(f)` 整体轮换版本，并接受旧条目为孤儿；
  需要精确删除时，用**与写入完全相同的语法**（或对 `args_to_ignore` 参数使用任意值）。
- 部署时若改了默认值、源码（`source_check`）、`args_to_ignore`、`make_name`，
  建议显式调用 `delete_memoized_verhash` 或整体清除，避免新旧命名空间并存与回滚复活。
- `delete_memoized` 前确保版本键仍在；若曾手工删除/清理过 `*_memver` 键，定向删除会静默空转。

---

## 10. 验证方法与证据

- 源码：`src/flask_caching/__init__.py:926-970`（键生成）、`:868-924`（版本）、`:972-1048`（归一化）、
  `:1229-1310`（命中）、`:1329-1515`（清除）；`src/flask_caching/utils.py:80-118`、`:121-176`。
- 测试：`tests/test_memoize.py`（56 项）覆盖 POK/关键字混用（`:417`、`:844`）、假默认值（`:35`）、
  `args_to_ignore`（`:1144`、`:1155`、`:1166`）、方法删除（`:567`、`:592`、`:623`、`:646`）、
  类方法（`:690`）、`source_check` 与删除（`:1103`）。
- 实机探针（`SimpleCache`，函数体执行计数 + `make_cache_key` 逐项对比）复核了：
  POK 四形式合并、keyword-only 分裂、位置限定同键碰撞、位置限定 `self` 两种删除均失效、
  必需参数省略≡`None`、非法调用被缓存、`args_to_ignore` 保留名 `TypeError`、
  默认值/source/版本键漂移与恢复、`dict`/`set` 镜像不稳定、整体清除的孤儿保留。
- 环境：`uv run --no-sync pytest` → **252 passed, 81 skipped**（本次分析未修改源码）。
