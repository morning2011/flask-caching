# flask-caching 方法级装饰器的清除边界：实例方法 vs 类方法

- 排查对象：`flask_caching.Cache.memoize` / `Cache.delete_memoized` /
  `Cache.delete_memoized_verhash`（源码快照版本 2.5.1，`src/flask_caching/`）
- 排查方式：源码走读 + 可运行探针实测。探针使用 `cachelib==0.17.2`
  （与 `uv.lock` 锁定版本一致）的 `SimpleCache`，直接枚举后端物理键；
  仓库自带 `tests/test_memoize.py` + `tests/test_hash_method.py` 共 66 项全部通过。
- 最后更新：2026-12-06

## 1. 结论速览

同一份共享装饰器配置（同一个 `Cache` 实例、同一个 `@cache.memoize()` 工厂，
甚至把 `shared = cache.memoize()` 得到的**同一个装饰器对象**分别贴到一个类的
实例方法和 `@classmethod` 上）时：

1. **两套键按函数命名空间隔离，互不清理。** 版本键与数据键的命名空间主干都是
   `f.__module__ + "." + f.__qualname__`（`utils.py:145-168`）。
   `Service.inst` 与 `Service.cm` 的 `__qualname__` 不同，因此各自的
   `*_memver` 版本键、哈希数据键完全独立；清理其中一个方法不会触碰另一个方法的
   任何键（实测见第 4.4 节）。两者唯一共享的是后端存储本身，能同时清掉两边的
   只有 `cache.clear()` / `cache.delete_many(...)` 这类后端级操作。

2. **实例方法有两级版本键**，无参 `delete_memoized` 轮换哪一级，取决于传入的是
   绑定方法还是类上的包装函数：

   | 调用形态 | 轮换的版本键 | 逻辑失效范围 |
   |---|---|---|
   | `cache.delete_memoized(obj.method)`（绑定实例、无参） | 仅 `<ns>.<Method>.<instance-token>_memver` | **仅该实例**的该方法条目 |
   | `cache.delete_memoized(Class.method)`（经类访问，无参） | `<ns>.<Method>_memver`（函数级） | **该方法的所有实例** |
   | `obj.method.delete_memoized()`（装饰器挂的属性，无参） | `<ns>.<Method>_memver`（闭包持有的是未绑定包装） | **该方法的所有实例**——尽管是通过某个实例调用的 |
   | `cache.delete_memoized(obj.method, *args)` | 不轮换版本，物理删除 1 个精确数据键 | 单次调用参数组合 |
   | `cache.delete_memoized(Class.method, obj, *args)` | 同上（需显式传实例） | 单次调用参数组合 |

3. **类方法只有一级函数版本键** `<ns>.<Class>.<cm>_memver`，不存在 per-class /
   per-instance 版本键；`cls` 仅作为普通首参经 `get_id(cls) == repr(cls)`
   进入哈希正文。因此：

   - `cache.delete_memoized(Class.cm)`（无参）轮换这一个版本键，会使该**定义
     命名空间**下所有 `cls` 取值的条目全部逻辑失效——包括 `Sub.cm` 这类经子类
     继承访问的调用（描述符与包装函数是同一个，`__qualname__` 仍是定义处的
     `Class.cm`）。
   - 带参精确删除必须把 `Class` 作为第一个位置参数显式传入：
     `cache.delete_memoized(Class.cm, Class, x, y)`；写成
     `cache.delete_memoized(Class.cm, x, y)` 会抛 `ValueError`，**不删除任何键**。

4. **无参清除是“换版本哈希”，不是物理删键。** `delete_memoized(f)` 无参时走
   `_memoize_version(f, reset=True)`（`__init__.py:1463-1464`），只覆写版本键
   的随机值；旧数据键仍以旧版本后缀留在后端，直到 TTL 到期或被淘汰。实测一次
   实例级 reset 后，旧的 2 个数据键原样保留、同时新增 2 个带新后缀的数据键。
   只有“带参删除”（`cache.delete(key)`，`__init__.py:1467-1468`）和
   `cache.clear()` / `delete_many` 会立即物理移除键。

5. 实测还发现两个与“同类同时装饰两种方法”直接相关的边界陷阱（第 6 节）：
   - `Class.cm.delete_memoized()` 这个装饰器附带属性对 classmethod 会抛
     `ValueError`，清除失败；实例方法的同名属性则正常且等价于“清所有实例”。
   - 若该类把 `__caching_id__` 写成普通实例方法（官方文档推荐的身份钩子），
     classmethod 生成键时 `get_id(cls)` 会取到未绑定函数并抛 `TypeError`；
     `memoize` 包装器吞掉异常后**退化为不缓存直接执行**，classmethod 实际没有
     任何缓存键，也就无从清理。

## 2. 缓存键的生成机制（源码链路）

### 2.1 版本键与数据键的语法

- 版本键名：`_memvname(funcname) = funcname + "_memver"`
  （`src/flask_caching/__init__.py:862-863`）。版本哈希是
  `base64.b64encode(uuid.uuid4().bytes)[:6]`，固定 6 个字符
  （`__init__.py:865-866`）。
- 命名空间由 `function_namespace(f, args)` 计算
  （`src/flask_caching/utils.py:121-176`）：
  - 函数级命名空间 `fname = ".".join((f.__module__, f.__qualname__))`，
    再经 `null_control` 翻译，把 `[A-Za-z0-9_.]` 之外的字符全部删除
    （`utils.py:24-28, 145-168`）。
  - 实例令牌 `instance_token` 有两个来源：
    1. 传入的是绑定方法且 `f.__self__` 是实例（非 class）：
       `get_id(f.__self__)`（`utils.py:129-132`）；
    2. 传入的是未绑定函数、形参首位叫 `self` 且给了 `args`：
       `get_id(args[0])`（`utils.py:133-134`）。
  - 实例级命名空间 `instance_fname = ".".join((module, name, instance_token))`
    （`utils.py:170-174`），对应第二个版本键
    `<instance_fname>_memver`。
  - 对首位形参为 `cls` 的函数，若 `args[0]` 不是类则直接抛
    `ValueError("When using `delete_memoized` on a `@classmethod` ...")`
    （`utils.py:138-143`）。注意这个守卫只看 `args` 参数，不看绑定方法的
    `__self__`——这是第 6.1 节陷阱的根源。
- `_memoize_version`（`__init__.py:868-924`）一次取
  `[<fname>_memver, <instance_fname>_memver?]` 两个版本键，缺失则生成随机哈希；
  返回 `(fname, 函数版本哈希 + 实例版本哈希)`（拼接顺序固定为函数在前、实例在后，
  `__init__.py:924`）。
  - `reset=True` 时把 `fetch_keys` 收缩为 `fetch_keys[-1:]` 并把对应哈希换成
    新随机值（`__init__.py:913-916`）——所以**绑定实例无参清除只轮换实例级键，
    类/未绑定形态无参清除只轮换函数级键**。
  - `delete=True` 时 `delete_many(fetch_keys[-1])`（`__init__.py:896-898`）
    ——`delete_memoized_verhash` 删的也是“最窄一级”的那个版本键本身。
- 数据键在 `_memoize_make_cache_key` 返回的 `make_cache_key(f, *args, **kwargs)`
  中生成（`__init__.py:926-970`）：
  - 先算版本串 `version_data`（`__init__.py:936-941`）；
  - 参数经 `_memoize_kwargs_to_args` 归一化（`__init__.py:972-1048`），
    其中首位形参名为 `self` 或 `cls` 时，该位被替换为
    `get_id(args[0])`（`__init__.py:994-1007`）——即实例/类的身份进入哈希正文；
  - `updated = f"{altfname}{keyargs}{keykwargs}"`（`__init__.py:954`）做
    sha256，取 `base64.b64encode(digest())[:16]`，再**拼接版本串**
    （`__init__.py:956-966`）。

因此物理数据键的形态是：

- 普通函数 / classmethod：`16 字符哈希前缀 + 6 字符函数版本` = **22 字符**；
- 实例方法：`16 字符哈希前缀 + 6 字符函数版本 + 6 字符实例版本` = **28 字符**。

`get_id(obj)`（`utils.py:114-118`）优先调用 `obj.__caching_id__()`，否则用
`repr(obj)`——**不是** Python 内置 `id()`。普通实例的默认 `repr` 含
`0x...` 对象地址，所以实例版本键名在单进程内稳定、跨进程会变
（实测见第 6.3 节）。

### 2.2 装饰器顺序与“到达方式”

受支持的 classmethod 写法是 `@classmethod` 在外、`@cache.memoize()` 在内
（与 `tests/test_memoize.py:671-674`、`docs/usage.rst:323-331` 一致）：

```python
class Service:
    @cache.memoize()          # 实例方法：memoized_fn 是带属性的普通函数
    def inst(self, x): ...

    @classmethod              # 外层把 memoized_fn 包成 classmethod 描述符
    @cache.memoize()
    def cm(cls, x): ...
```

- `Service.inst` 经类访问得到包装函数本身；`s.inst` 经实例访问得到绑定方法
  （`__self__ is s`），调用时包装器收到 `(s, x)`。
- `Service.cm` 经 classmethod 描述符得到绑定方法（`__self__ is Service`），
  调用时包装器收到 `(Service, x)`；但闭包捕获的原始 `f` 的形参表仍是
  `(cls, x)`，所以键生成时首位走 `get_id(Service)`。
- 装饰器在包装函数上挂了三个属性：`uncached`（原始函数）、`cache_timeout`、
  `make_cache_key`，以及 `delete_memoized = lambda: self.delete_memoized(memoized_fn)`
  （`__init__.py:1312-1324`）。注意这个 lambda 闭包捕获的是**未绑定的包装函数
  `memoized_fn`**，不是访问属性时的绑定方法——这决定了第 4.1(d) 节的反直觉
  范围与第 6.1 节 classmethod 属性报错。

## 3. 共享装饰器下的实际键清单（实测）

下面的实测用**同一个** `shared_memoize = cache.memoize()` 装饰同一个类里的
实例方法 `inst` 与 classmethod `cm`，并加一个无子类覆写的 `Sub(Service)`；
两个实例用实例属性 `self.__caching_id__ = lambda: tag` 提供稳定身份。首次填充
后枚举 `cachelib.SimpleCache._cache` 的全部物理键（一次真实运行；版本后缀是每次
进程随机的 6 字符，哈希前缀对相同源码/命名/参数确定；下列结构可由第 8 节的最小
脚本复现）：

```text
calls:
  a.inst(1) = inst:alice:1:1
  a.inst(2) = inst:alice:2:2
  b.inst(1) = inst:bob:1:3
  Service.cm(1) = cm:Service:1:4
  Service.cm(2) = cm:Service:2:5
  Sub.cm(1)    = cm:Sub:1:6
  repeats (hits): inst:alice:1:1 inst:bob:1:3 cm:Service:1:4 cm:Sub:1:6
  call log: [('alice', 1), ('alice', 2), ('bob', 1)]
            [('Service', 1), ('Service', 2), ('Sub', 1)]

--- physical backend keys (10) ---
  [DATA] '8B1vLelNmAYMegy7cpjZns'                          # Service.cm(1)
  [DATA] 'ElHwgpIuKyb2zDhZTdO8WMZewEZK'                    # b(bob).inst(1)
  [VER ] '__main__.Service.cm_memver'        = 'cpjZns'
  [VER ] '__main__.Service.inst.alice_memver' = 'Gbd0+L'
  [VER ] '__main__.Service.inst.bob_memver'    = 'ZewEZK'
  [VER ] '__main__.Service.inst_memver'       = 'TdO8WM'
  [DATA] 'eUTR7YpRRulxfGfWcpjZns'                          # Sub.cm(1)
  [DATA] 'qdHy10W76gadvwwwTdO8WMGbd0+L'                    # a(alice).inst(1)
  [DATA] 'v6w7J5j2OTFaqqQiTdO8WMGbd0+L'                    # a(alice).inst(2)
  [DATA] 'xVY2ni340Hml0CMocpjZns'                          # Service.cm(2)

--- logical key mapping (make_cache_key 复算，全部 present=True) ---
  a(alice).inst(1)  'qdHy10W76gadvwwwTdO8WMGbd0+L'  len=28
  a(alice).inst(2)  'v6w7J5j2OTFaqqQiTdO8WMGbd0+L'  len=28
  b(bob).inst(1)    'ElHwgpIuKyb2zDhZTdO8WMZewEZK'  len=28
  Service.cm(1)     '8B1vLelNmAYMegy7cpjZns'         len=22
  Service.cm(2)     'xVY2ni340Hml0CMocpjZns'         len=22
  Sub.cm(1)         'eUTR7YpRRulxfGfWcpjZns'         len=22
```

逐段解码数据键后缀可以直接看到作用域（当次版本值：函数级 inst=`TdO8WM`、
alice=`Gbd0+L`、bob=`ZewEZK`、cm 函数级=`cpjZns`）：

| 物理键（当次） | 长度 | 后缀构成 | 对应调用 |
|---|---|---|---|
| `qdHy10W76gadvwww` + `TdO8WM` + `Gbd0+L` | 28 | 函数版本 `inst_memver` + alice 实例版本 | `a.inst(1)` |
| `v6w7J5j2OTFaqqQi` + `TdO8WM` + `Gbd0+L` | 28 | 同上 | `a.inst(2)` |
| `ElHwgpIuKyb2zDhZ` + `TdO8WM` + `ZewEZK` | 28 | 函数版本 + bob 实例版本 | `b.inst(1)` |
| `8B1vLelNmAYMegy7` + `cpjZns` | 22 | 仅 classmethod 函数版本 | `Service.cm(1)` |
| `xVY2ni340Hml0CMo` + `cpjZns` | 22 | 同上（哈希正文含 `repr(Service)`） | `Service.cm(2)` |
| `eUTR7YpRRulxfGfW` + `cpjZns` | 22 | **同一个** cm 版本后缀（哈希正文含 `repr(Sub)`） | `Sub.cm(1)` |

要点：

- 实例方法的每个数据键都同时携带“函数级版本 + 实例级版本”两段；classmethod 的
  数据键只有一段函数版本。
- `Service.cm` 与 `Sub.cm` 是不同的数据键（首段哈希不同，因为
  `_memoize_kwargs_to_args` 把 `cls` 归一化为 `repr(Service)` / `repr(Sub)`
  参与哈希），但共用 `__main__.Service.cm_memver` 这一个版本键——这正是
  classmethod 无参清除会跨类（含子类）生效的原因。
- 把 classmethod 命名为 `cls` 之类的其他名字不会改变机制，只会让命名空间主干
  变成 `Service.cls`（哈希前缀随之不同，版本键名也变成 `…Service.cls_memver`；
  第 4 节的探针场景即采用 `big_foo` 等名字）。
- 当前 cachelib 路径下 memoize 键**不带** `CACHE_KEY_PREFIX`
  （默认值 `flask_cache_` 仅在遗留 redis/memcached 后端的工厂里传给后端做
  物理前缀，见 `backends/rediscache.py:93-95`；键的作用域分析不受后端前缀
  影响）。

## 4. 两种调用形态的清除边界（实测矩阵）

下表“物理删键”列指后端 `_cache` 中键是否被立即移除；“版本动作”指版本键值
轮换（reset）或版本键本身被删除（verhash）。探针在每个操作前后做键集合差集
和版本值比对。

### 4.1 实例方法

场景：`Adder(tag)` 两个实例 `a1=Adder("a1")`、`a2=Adder("a2")`，
`a1.add(3)`、`a1.add(4)`、`a2.add(3)` 各算一次。

**(a) `cache.delete_memoized(a1.add)` —— 绑定实例、无参（文档推荐的“只清这个
实例”形态）**

```text
version values before: {…Adder.add.a1_memver: '2Spawu',
                        …Adder.add.a2_memver: 'xUNh9i',
                        …Adder.add_memver: 'xjako+'}
physical keys removed by the call: []          # 没有物理删除任何数据键
version keys whose HASH changed:
  ['…Adder.add.a1_memver']                      # 仅 a1 的实例级版本轮换为 'Gk7b0f'
…Adder.add_memver ('xjako+') 与 …a2_memver ('xUNh9i') 不变
recompute calls after clear: [('a1', 3), ('a1', 4)]   # a1 两个参数都重算
                                                       # a2.add(3) 命中旧缓存
```

reset 后再次调用的键清单直观展示了“旧键孤儿 + 新键”：a1 的两个旧数据键
（后缀 `…xjako+2Spawu`）仍在，同时各多出一个带新实例版本
`…xjako+Gk7b0f` 的新键；a2 的键 `…xjako+xUNh9i` 原样有效。

**(b) `cache.delete_memoized(Adder.add)` —— 经类访问、无参（清所有实例）**

```text
physical keys removed: []
version keys whose HASH changed: ['…Adder.add_memver']   # 只轮换函数级版本
recompute calls: [('a1', 3), ('a2', 3)]                   # 两个实例都重算
```

因为每个实例数据键的后缀都含函数级版本 `xjako+`，它一换，所有实例的旧键都
不再被新键生成逻辑引用；两个 per-instance 版本键的值保持不变。

**(c) `cache.delete_memoized(a2.add, 3)` —— 绑定方法带参（精确删一个调用）**

```text
physical keys removed: ['JrKfoCoGhYIN1Ic6PDL84FzCbbzr']  # 恰好 a2.add(3) 的 28 字符键
version values changed? []
calls after delete+recall: [('a2', 3)]                   # 只重算这一次；a1 不受影响
```

路径：`delete_memoized` 检测到有 args（`__init__.py:1463-1468`）→
`_ensure_self_arg` 发现 `f.__self__ is a2` 且首参名是 `self`，自动把 `a2`
补到 args 前面（`__init__.py:1470-1496`）→
`f.make_cache_key(f.uncached, a2, 3)` 复算同一键 → `cache.delete(key)`。
显式写成 `cache.delete_memoized(a2.add, a2, 3)` 同样有效（重复传入实例会被
`_ensure_self_arg` 识别并跳过，`tests/test_memoize.py:592-620` 覆盖）。

注意：若装饰时用了 `args_to_ignore=["self"]`，`self` 不进键、两个实例共享
条目，此时删 `a1.add, 3` 删掉的是所有实例共用的那个键
（`tests/test_memoize.py:623-643`）。

**(d) `a1.add.delete_memoized()` —— 装饰器附带属性（反直觉范围）**

```text
a1.add.delete_memoized is: <function …<lambda> at 0x…>
physical keys removed: []
version keys whose HASH changed: ['…Adder.add_memver']   # 函数级版本，不是 a1 的实例级
recompute calls: [('a1', 3), ('a2', 3)]                 # 等价于 cache.delete_memoized(Adder.add)
```

原因：该属性是 `__init__.py:1324` 的
`lambda: self.delete_memoized(memoized_fn)`，闭包中的 `memoized_fn` 是类
`__dict__` 里那个**未绑定包装函数**；`a1.add.delete_memoized` 只是经绑定方法
代理取到这个 lambda，调用时并不会把 `a1` 传进去。所以文档
`docs/usage.rst:368-376` 明确警告它“takes no arguments and always clears
every instance, even when it is called through one”。

### 4.2 类方法

场景：

```python
class Mock:
    @classmethod
    @cache.memoize(5)
    def big_foo(cls, a, b): ...

class Child(Mock): ...
Mock.big_foo(5, 2); Mock.big_foo(5, 3); Child.big_foo(5, 2)
```

**(a) `cache.delete_memoized(Mock.big_foo)` —— 绑定 classmethod、无参**

```text
version keys/values before: {'…Mock.big_foo_memver': 'N/L/kx'}   # 只有一级版本键
physical keys removed: []
version keys whose HASH changed: ['…Mock.big_foo_memver'] -> 'IlAf1w'
recompute calls: [('Mock', 5, 2), ('Mock', 5, 3), ('Child', 5, 2)]
```

reset 后后端出现 6 个数据键：3 个旧后缀 `…N/L/kx`（孤儿）+ 3 个新后缀
`…IlAf1w`；`Mock` 与 `Child` 全部重算。

**(b) `cache.delete_memoized(Mock.big_foo, 5, 2)` —— 漏传 `cls`**

```text
ValueError: When using `delete_memoized` on a `@classmethod`
you must provide the class as the first argument
keys changed at all? False | removed: []
cached value still served: cm:Mock:5:2:32     # 旧缓存原样命中
```

`_ensure_self_arg` 对 classmethod 绑定方法**不**自动补类
（`__init__.py:1486-1489`：`f.__self__` 是 class 时直接返回原 args），
于是 `make_cache_key(uncached, 5, 2)` 进入 `function_namespace`，首位形参
`cls` 对应的 `args[0]=5` 不是类，守卫抛错。异常发生在删除之前，所以什么都
没清（`tests/test_memoize.py:707-711` 同样断言该行为）。

**(c) `cache.delete_memoized(Mock.big_foo, Mock, 5, 2)` —— 显式传类，精确删**

```text
physical keys removed: ['684celQAv1IToECYoaM0/C']   # 恰好 Mock.big_foo(5,2) 的 22 字符键
recompute calls: [('Mock', 5, 2)]
```

`Mock.big_foo(5,3)` 与 `Child.big_foo(5,2)` 的键保持不变
（`tests/test_memoize.py:690-716`）。

**(d) `Mock.big_foo.delete_memoized()` —— 附带属性形态（会失败，见 6.1）**

```text
ValueError: When using `delete_memoized` on a `@classmethod`
you must provide the class as the first argument
calls (no recompute happened): [('Mock', 5, 2), ('Mock', 5, 3), ('Child', 5, 2)]
```

**(e) `cache.delete_memoized(Child.big_foo)` —— 经子类访问、无参**

```text
version keys before: ['…locals.Mock.big_foo_memver']     # 没有 Child 专属版本键
version keys whose HASH changed: ['…Mock.big_foo_memver']
recompute calls: [('Mock', 5, 2), ('Child', 5, 2)]       # 父类与子类调用都失效
```

`Child.big_foo` 拿到的是同一个 classmethod 描述符绑定到 `Child`，但包装函数的
`__qualname__` 在定义时固定为 `Mock.big_foo`，命名空间不随访问类改变。

### 4.3 `delete_memoized_verhash` 的作用范围

该 API 物理删除版本键本身（而非轮换值），范围选择规则与无参
`delete_memoized` 一致，实测：

```text
before:  ['__main__.A.cm_memver',
          '__main__.A.m.a1_memver', '__main__.A.m.a2_memver',
          '__main__.A.m_memver']
delete_memoized_verhash(a1.m)
after:   ['__main__.A.cm_memver', '__main__.A.m.a2_memver', '__main__.A.m_memver']
                                         # 只删掉 a1 的实例级版本键
delete_memoized_verhash(A.cm)
after:   ['__main__.A.m.a2_memver', '__main__.A.m_memver']
                                         # 只删掉 classmethod 的函数级版本键
cache.clear() -> []
```

被删版本键对应的旧数据键同样成为孤儿（新版本键会在下次调用时以新随机哈希
重建）；文档警告需自行保证旧键有 TTL（`__init__.py:1498-1515`）。

### 4.4 共享装饰器下的跨方法隔离实测

在同一个 `Cache`/后端里同时有 `Box.m(self, x)`（实例方法，默认 repr 身份）与
`Box.cm(cls, x)`（classmethod），各填充 2 个参数组合后：

```text
after cache.delete_memoized(b.m):
  removed keys: []
  changed versions: ['__main__.Box.m.__main__.Boxobjectat0x7d58bd989160_memver']
  Box.cm version keys untouched? True {'__main__.Box.cm_memver': 'qDBm7n'}

after cache.delete_memoized(Box.cm):
  removed keys: []
  changed versions: ['__main__.Box.cm_memver']
  Box.m version keys unchanged by the cm clear? True

after cache.clear() -> backend keys: []
```

即：清实例方法的实例级范围时，classmethod 的版本键与数据键原封不动；清
classmethod 的函数版本时，实例方法的两级版本键也原封不动。`cache.clear()`
是唯一同时清空两者（以及同一后端内所有其他缓存键）的操作。

## 5. 直接回答：共享装饰器下“实际会清理哪些键”

以第 3 节的 `Service`（`a=alice`、`b=bob`，含 `Service.inst` 与
`Service.cm`、子类 `Sub`；当次版本后缀 inst 函数级 `TdO8WM`、alice
`Gbd0+L`、bob `ZewEZK`、cm 函数级 `cpjZns`）初始键清单为准，逐个清除操作的
实际效果（版本后缀每次运行随机，键名与前缀结构不变）：

| 操作 | 立即物理删除的键 | 被轮换/删除的版本键（逻辑失效的条目） | 不受影响的键 |
|---|---|---|---|
| `cache.delete_memoized(a.inst)` | 无 | 轮换 `…Service.inst.alice_memver`（值改变，键名不变）→ `a.inst(1)`（`qdHy…Gbd0+L`）、`a.inst(2)`（`v6w7…Gbd0+L`）两个数据键逻辑失效 | `…inst_memver`、`…inst.bob_memver`；bob 的 `ElHw…ZewEZK`；`…cm_memver` 与 3 个 cm 数据键（含 Sub） |
| `cache.delete_memoized(Service.inst)` | 无 | 轮换 `…Service.inst_memver`（`TdO8WM`）→ alice+bob 的全部 3 个 inst 数据键逻辑失效（两个实例版本键值不变） | 全部 cm 键（1 版本 + 3 数据） |
| `a.inst.delete_memoized()` | 无 | 同上行：轮换 `…Service.inst_memver`，**尽管经 `a` 调用** | 同上行 |
| `cache.delete_memoized(a.inst, 1)` | 恰好 `qdHy10W76gadvwwwTdO8WMGbd0+L`（alice 的 inst(1)） | 无 | alice inst(2)、bob、全部 cm |
| `cache.delete_memoized(Service.inst, a, 1)` | 同一个键 `qdHy…Gbd0+L` | 无 | 同上 |
| `cache.delete_memoized(Service.cm)` | 无 | 轮换 `…Service.cm_memver`（`cpjZns`）→ `8B1v…cpjZns`(Service,1)、`xVY2…cpjZns`(Service,2)、`eUTR…cpjZns`(Sub,1) 全部逻辑失效 | 全部 inst 键（3 版本 + 3 数据） |
| `Service.cm.delete_memoized()` | — | **抛 ValueError，无任何动作**（第 6.1 节） | 全部键 |
| `cache.delete_memoized(Service.cm, 1)` | — | **抛 ValueError，无任何动作**（缺 cls） | 全部键 |
| `cache.delete_memoized(Service.cm, Service, 1)` | 恰好 `8B1vLelNmAYMegy7cpjZns` | 无 | Service.cm(2)（`xVY2…`）、Sub.cm(1)（`eUTR…`）、全部 inst 键 |
| `cache.delete_memoized(Sub.cm)` | 无 | 轮换的仍是 `…Service.cm_memver`（定义处命名空间）→ Service 与 Sub 的 cm 条目全部失效 | 全部 inst 键 |
| `cache.delete_memoized_verhash(a.inst)` | 删除版本键 `…inst.alice_memver` 本身 | 该版本键消失（下次调用重建）→ alice 条目失效 | 函数级/bob 版本键与全部 cm 键 |
| `cache.delete_memoized_verhash(Service.cm)` | 删除版本键 `…Service.cm_memver` 本身 | → 全部 cm 条目失效 | 全部 inst 键 |
| `cache.clear()` | **后端内全部键**（实测 `_cache` 归零） | 全部版本键 | 无——同一 Cache 后端里的 `@cached` 视图、模板片段等也一并清空 |

“逻辑失效”的含义：旧数据键不会被主动删除，只是其尾部版本串与当前版本键
不一致，新调用会用新版本生成新键；旧键在后端 TTL/淘汰之前仍占用空间
（`delete_memoized` 文档 note，`__init__.py:1442-1455`）。若需要立即回收，
应使用带参删除精确删键、`delete_many` 批量删键，或为 memoize 设置足够短的
超时让旧键自然过期。

## 6. 实测发现的边界陷阱

### 6.1 `Class.cm.delete_memoized()` 属性对 classmethod 必然 ValueError

装饰器给包装函数挂的 `delete_memoized` 属性是
`lambda: self.delete_memoized(memoized_fn)`（`__init__.py:1324`），传入的是
**未绑定包装函数**。实例方法场景下，`function_namespace` 看到首位形参 `self`
但 `args=None`，不会触发任何守卫，reset 落到函数级版本键——行为与
`cache.delete_memoized(Class.method)` 相同（官方测试
`test_memoize_classfunc_delete_via_attribute` 与文档 `usage.rst:368-376`
固化了这一语义）。

classmethod 场景下，未绑定包装函数的签名经 `functools.wraps` 跟随
`__wrapped__` 仍显示首位参数 `cls`；`_memoize_version(f, reset=True)` 以
`args=None` 调用 `function_namespace`，命中
`utils.py:138-143` 的 cls 守卫并抛错。该异常发生在 `delete_memoized` 的
无参分支里、没有 try/except，直接冒泡给调用方，且在此之前没有任何删键动作。
现有测试只覆盖了实例方法的 `.delete_memoized()` 属性
（`tests/test_memoize.py:249-274`），未覆盖 classmethod 的同名属性。

规避方式：classmethod 的全量清除用
`cache.delete_memoized(Class.cm)`（绑定方法形态，实测正常）；精确清除用
`cache.delete_memoized(Class.cm, Class, *args)`。

### 6.2 同类同时有实例方法与 classmethod 时，类级 `__caching_id__` 会让 cm 静默不缓存

文档建议用 `__caching_id__` 或 `__repr__` 稳定实例身份
（`docs/usage.rst:239-245, 355-356`；测试 `test_memoize_classfunc_repr`
`tests/test_memoize.py:496-517` 把 `__caching_id__` 定义为普通实例方法，
但该类只有实例方法）。若同一个类还承载被 memoize 的 classmethod，则键生成
时 `_memoize_kwargs_to_args` 对首位 `cls` 同样执行
`get_id(args[0])`（`__init__.py:994-1006`），而 `args[0]` 是**类对象**：

```python
class Mixed:
    def __caching_id__(self): return "fixed-id"   # 普通实例方法

    @cache.memoize()
    def inst(self, x): ...

    @classmethod
    @cache.memoize()
    def cm(cls, x): ...
```

实测两次 `Mixed.cm(1)` 各触发一次：

```text
TypeError: Mixed.__caching_id__() missing 1 required positional argument: 'self'
Exception possibly due to cache backend.   # 包装器 except 分支记录后直接执行原函数
```

后端只有实例方法的数据键与三个版本键，**没有 classmethod 的 22 字符数据键**；
重复调用也没有命中缓存。原因是键构建在 `decorated_function` 的
`try/except Exception` 内（`__init__.py:1234-1275`），非 debug 模式下异常被
记录并退化为 `self._call_fn(f, *args, **kwargs)`（不读不写缓存）；
`app.debug=True` 时则会直接抛出。此时 `cache.delete_memoized(Mixed.cm)`
无参仍能轮换 `Mixed.cm_memver`（版本键在报错前已由 `_memoize_version` 创建），
但带参删除会在同一 `get_id(cls)` 路径上抛出 `TypeError`。

规避方式（任选）：

- 只用自定义 `__repr__` 表达身份（类的 `repr` 走元类，不受实例 `__repr__`
  影响）；
- 把身份钩子写成实例属性：`self.__caching_id__ = lambda: self.id`；
- 或把 `__caching_id__` 写成 `@staticmethod` 且无参返回稳定标识（注意这会让
  所有实例共用同一身份作用域）。

### 6.3 默认 repr 身份包含对象地址，清除边界与进程生命周期绑定

未定义 `__caching_id__`/自定义 `__repr__` 时，实例版本键名形如
`__main__.Box.m.__main__.Boxobjectat0x7d58bd989160_memver`
（探针 Scene 4 实测）。`repr` 中的 `0x...` 来自 `id()`，同一进程内对同一对象
稳定，重启后变化；因此跨进程后旧实例版本键与旧数据键不会再被任何新调用引用，
只能等 TTL。需要按业务身份（如 ORM 主键）划定清除范围时，应提供
`__caching_id__`（文档明确说明这不是内置 `id`）。

### 6.4 子类继承时的命名空间共享

若 `class Sub(Service)` 不覆写被装饰方法，`Sub().inst` / `Sub.cm` 访问到的
都是在 `Service` 中定义的同一个包装/描述符，`__qualname__` 保持
`Service.inst` / `Service.cm`：

- `cache.delete_memoized(Sub().inst)` 只轮换该 Sub 实例的实例级版本键；
- `cache.delete_memoized(Sub.inst)` 轮换 `Service.inst_memver`，
  Service 与 Sub 的所有实例一起失效；
- `cache.delete_memoized(Sub.cm)` 轮换 `Service.cm_memver`，
  Service 与 Sub 的 classmethod 条目一起失效（第 4.2(e) 节实测）。

## 7. 实践建议

1. **按范围选入口**：清单个实例 → `cache.delete_memoized(obj.method)`；
   清整个方法的所有实例/类 → `cache.delete_memoized(Class.method)`；
   清单次调用 → 带完整参数（经类访问时实例方法显式传 `obj`，classmethod
   显式传 `Class`）。
2. **不要依赖 `obj.method.delete_memoized()` 做“单实例清理”**：实例方法上它
   实际清函数级全量；classmethod 上它直接报错。需要可挂在业务对象上的安全
   清除入口时，可自行封装“传绑定方法”的调用。
3. **把无参清除当作版本失效、不是物理删除**：为 memoize 配置合理 timeout，
   或在需要立即回收时用带参删除/`delete_many`；不要假设 `delete_memoized(f)`
   后后端里相关键立刻消失。
4. **同一类混合实例方法与 classmethod 时，避免在类上定义会被
   `get_id(cls)` 误调用的 `__caching_id__` 实例方法**；优先 `__repr__` 或
   实例级钩子。
5. **多方法/多装饰器共享一个 `Cache` 是安全的**：命名空间按
   `module.qualname` 隔离，清除不会串方法；但 `cache.clear()` 是整个后端级
   操作，会波及同一 Cache 上的 `@cached` 视图与模板缓存，按业务域拆分
   `Cache` 实例或后端前缀可缩小爆炸半径。

## 8. 复现与验证

最小复现脚本（保存为 `/tmp/repro_scope.py`，`pip install flask-caching`
或在仓库内用 `PYTHONPATH=src` 并提供 `cachelib` 即可运行）：

```python
import itertools
from flask import Flask
from flask_caching import Cache

n = itertools.count(1)
app = Flask("scope")
app.config["CACHE_TYPE"] = "cachelib.SimpleCache"
cache = Cache(app)

with app.app_context():
    shared = cache.memoize()  # 同一个装饰器对象，同时装饰两种方法

    class Service:
        def __init__(self, tag):
            self.tag = tag
            self.__caching_id__ = lambda: tag

        @shared
        def inst(self, x):
            return f"inst:{self.tag}:{x}:{next(n)}"

        @classmethod
        @shared
        def cm(cls, x):
            return f"cm:{cls.__name__}:{x}:{next(n)}"

    class Sub(Service):
        pass

    a, b = Service("alice"), Service("bob")
    a.inst(1); a.inst(2); b.inst(1)
    Service.cm(1); Service.cm(2); Sub.cm(1)

    def keys():
        return sorted(cache.cache._cache)

    print("== initial keys ==")
    for k in keys():
        print(("VER " if k.endswith("_memver") else "DATA"), k)

    before = set(keys())
    cache.delete_memoized(a.inst)
    print("a.inst clear physically removed:",
          sorted(before - set(keys())) or "none (instance version rotated)")

    target = Service.cm.make_cache_key(Service.cm.uncached, Service, 1)
    print("cm(Service,1) key exists before arg-delete:", cache.has(target))
    cache.delete_memoized(Service.cm, Service, 1)
    print("cm(Service,1) key exists after arg-delete:", cache.has(target))

    cache.delete_memoized(Service.cm)
    print("cm version after no-arg clear:",
          cache.get("__main__.Service.cm_memver"))

    try:
        Service.cm.delete_memoized()
    except ValueError as exc:
        print("Service.cm.delete_memoized -> ValueError:", exc)

    cache.clear()
    print("after cache.clear():", keys())
```

本次排查的验证命令与结果：

```bash
# 探针（枚举物理键 + 每个清除操作前后的键集合/版本值差集）
PYTHONPATH=/tmp/fc-scope/deps:<repo>/src python3 /tmp/fc-scope/probe.py
# 退出码 0，全部场景输出与本文引用一致；预期的 ValueError 均被脚本捕获

# 仓库官方测试（系统 pytest 7.4.4 + 最小 pytest.ini 绕过 pyproject 中
# pytest-asyncio 专属选项；cachelib 0.17.2 与 uv.lock 一致）
PYTHONPATH=/tmp/fc-scope/deps:src python3 -m pytest \
    -c /tmp/fc-scope/pytest.ini \
    tests/test_memoize.py tests/test_hash_method.py -q
# 66 passed
```

重点对照的官方测试：`test_memoize_classfunc_delete`、
`test_memoize_classfunc_delete_with_args`、
`test_memoize_classfunc_delete_with_explicit_instance`、
`test_memoize_classfunc_delete_with_args_to_ignore_self`、
`test_memoize_classfunc_delete_with_kwargs_only`、
`test_memoize_classmethod_delete`、
`test_memoize_classmethod_delete_with_args`、
`test_memoize_classfunc_delete_via_attribute`、
`test_memoize_delete_via_attribute`、`test_memoize_classfunc_repr`
（上述 `-k` 子集 11 项全部通过）。

## 9. 一句话总结

共享的只是 `Cache` 后端；键空间按 `module.qualname` 把实例方法（函数级 +
实例级双版本）和类方法（仅函数级单版本、`cls` 进哈希正文）严格分开。
无参 `delete_memoized` 按“传入对象的最窄命名空间”轮换版本哈希——绑定实例
只清该实例、类访问或 `.delete_memoized()` 属性清整个方法的所有实例/类取值；
带参删除只物理删一个精确键；`cache.clear()` 才清空共享后端里的全部键。
classmethod 的 `.delete_memoized()` 属性与“类上定义实例式 `__caching_id__`”
是当前实现下两个会导致清除失败或缓存静默失效的边界。
