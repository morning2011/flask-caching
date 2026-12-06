# Flask-Caching 条件回调参数分析：`unless` / `forced_update`（兼及 `is_stale`）

> 分析对象：本仓库 `src/flask_caching/__init__.py` 与 `src/flask_caching/utils.py`。
> 主题：缓存绕过（`unless`）与强制刷新（`forced_update`）都依赖条件回调；同一业务视图的不同入口
> （不同路由、不同调用形态）会提供不同的关键字上下文。本文分析**必选参数、可选参数、默认值与入口分派**
> 如何共同决定回调能否作出"同一缓存决策"，以及缺失上下文如何一路传导到最终缓存结果。

## 1. 机制总览：回调在哪里被调用

`cached` 与 `memoize` 两个装饰器都支持三个条件回调，调用点如下：

| 回调 | 调用点（`__init__.py`） | 语义 | 是否在 `try/except Exception` 内 |
|---|---|---|---|
| `unless` | `_bypass_cache()`（L1050），在 `decorated_function` 的 `try` **之前**（L608 / L1231） | 返回 `True` → 完全绕过缓存，直接执行原函数（**不读也不写**） | **否** |
| `forced_update` | `_forced_update()`（L1073），在 `try` 内（L619 / L1235） | 返回 `True` → 跳过读取，强制重算并**覆写**缓存 | 是 |
| `is_stale` | `_is_stale()`（L1088），在 `try` 内、缓存命中时（L641 / L1268） | 返回 `True` → 命中视为过期，重算并覆写 | 是 |

回调是否接收视图参数，**不看调用点实际传了什么，而是对回调签名做静态内省**
（`utils.py` 中的三个判定函数）：

```python
def wants_args(f):          # unless 用：存在任何"非 KEYWORD_ONLY"参数
    return any(p.kind != inspect.Parameter.KEYWORD_ONLY for p in get_function_parameters(f))

def wants_view_args(f):     # forced_update 用：非 KEYWORD_ONLY，或"无默认值的 KEYWORD_ONLY"
    return any(map(_receives_view_args, get_function_parameters(f)))

def _receives_view_args(p):
    return p.kind != p.KEYWORD_ONLY or p.default is p.empty

def wants_extra_args(f):    # is_stale 用：除第一个位置参数外还需要更多参数
    return sum(map(_receives_view_args, get_function_parameters(f))) > 1
```

对应的分派逻辑：

```python
# _bypass_cache：unless 比另外两个回调多收一个 f（被装饰函数本身）
if wants_args(unless):  unless(f, *args, **kwargs)
else:                   unless()

# _forced_update
if wants_view_args(forced_update):  forced_update(*args, **kwargs)
else:                               forced_update()

# _is_stale：第一个参数固定是缓存值 rv
if wants_extra_args(is_stale):  is_stale(rv, *args, **kwargs)
else:                           is_stale(rv)
```

**关键点**：分派是二元的——要么把视图调用的原始 `*args, **kwargs` 全部透传，要么一个都不传。
不存在"按参数名挑选回调需要的上下文"这一中间档。

## 2. 必选参数：签名形状决定能否拿到上下文

### 2.1 必选位置参数 / 位置-关键字参数

`def fu(item_id):` → `wants_view_args` 为真 → 收到视图的全部原始参数。
此时回调参数按 Python 常规绑定规则与**视图实参**对齐，而不是与"回调作者想要的上下文"对齐：

- 视图以位置形式被调用（如内部直接 `view("x")`），`item_id` 按位置绑定，正常；
- 视图以关键字形式被调用且名字不一致（如回调声明 `def fu(enabled)` 而视图参数叫 `item_id`），
  视图的值会**泄漏**进回调的同名位置——`enabled` 拿到的是 `item_id` 的值（见 §6 实证 6）；
- 视图该参数被省略（走视图自身的默认值），回调立即 `TypeError`。

### 2.2 必选 keyword-only 参数（2.5.2 起的行为不对称）

`def fu(*, item_id):`：

- `forced_update` / `is_stale`：`_receives_view_args` 把"无默认值的 KEYWORD_ONLY"也算作需要视图参数
  （CHANGES.rst Unreleased：*"Pass the decorated function's arguments to `forced_update` and `is_stale`
  callbacks that declare required keyword-only parameters."*），因此能收到 `item_id`。
  测试 `tests/test_keyword_callbacks.py::test_required_keyword_only_callbacks_receive_view_args` 覆盖此路径。
- **`unless` 不在此次修复范围内**：`wants_args` 只认非 KEYWORD_ONLY 参数，所以
  `def u(*, item_id):` 被判定为"不需要参数"，实际以 `unless()` 无参调用 → **必然 `TypeError`**。
  且 `_bypass_cache` 位于 `try` 之外（见 §1 表格），异常直接上抛 → Flask 返回 500。
  三个回调的签名支持度因此并不对称。

## 3. 可选参数与默认值：两种截然不同的"上下文盲区"

### 3.1 keyword-only 带默认值 → 永远收不到视图上下文

`def fu(*, enabled=False):`：默认值使 `_receives_view_args` 为假 → `wants_view_args` 为假 →
回调以 `fu()` 无参调用。**视图传了什么它都看不到**，决策只能依赖默认值或全局状态。
好处是所有入口决策一致；坏处是决策与本次请求无关——`enabled` 永远是 `False`。
（`tests/test_keyword_callbacks.py` 中 `OPTIONAL_KWARG_CALLBACKS` 固定的正是这一行为。）

### 3.2 位置参数带默认值 → 能收到参数，但默认值成为"缺失上下文的回退决策"

`def fu(enabled=False):` → `wants_view_args` 为真 → 收到视图全部实参。
此时默认值只在**视图本身没传对应位置的参数**时生效。于是：

- 入口 A（URL 含该变量 / 调用方显式传参）→ 回调看到真实值；
- 入口 B（URL 不含该变量 / 调用方省略）→ 回调落到默认值。

**默认值实质上成了入口 B 的缓存策略**。例如 `forced_update` 默认 `False`：入口 B 正常读缓存，
入口 A 可能强制刷新——同一缓存键、同一时刻，两个入口对"是否刷新"作出相反决策。

## 4. 入口分派：同一业务视图，不同关键字上下文

"同一业务视图的不同入口"在本框架中具体表现为：

1. **多路由挂同一视图**：`@app.route("/")` + `@app.route("/<item_id>")`，
   Flask 以关键字实参注入 URL 变量；无变量的路由使 `item_id` 缺省。
2. **视图间直接调用**：Python 侧 `view("x")`（位置）、`view(item_id="x")`（关键字）、`view()`（省略）。
3. **memoize 函数的多种调用形态**：`f(1, 2)`、`f(1, b=2)`、`f(a=1, b=2)`。

这些入口造成的分歧被两层机制放大：

- **缓存键是规范化的，回调上下文不是**。`memoize` 的 `_memoize_kwargs_to_args()`（L972）
  会把位置/关键字混用归一、并为缺省参数补默认值——`f(1, 2)` 与 `f(a=1, b=2)` 得到**同一个键**。
  但回调收到的是**原始** `*args, **kwargs`：`f(a=1, b=2)` 对 `def fu(b):` 会抛出
  `TypeError: unexpected keyword argument 'a'`。于是出现"同一缓存键、不同回调结局"。
- **`cached` 的键基于 `request.path`**（或 `query_string=True` 时的查询串哈希），
  与视图参数无关，多入口天然共享键；回调分歧直接转化为对同一键的不同处置。

## 5. 缺失上下文到最终缓存结果的传导链

回调拿到不完整上下文后，有三条传导路径，结局各不相同：

### 路径一：`unless` 抛异常 → 请求直接失败

`_bypass_cache` 在 `try` 之外执行（`cached` L608、`memoize` L1231）。
回调因缺参抛 `TypeError` → 异常穿透到 Flask → **500**，本次请求没有任何缓存结果可言。
这是唯一"响亮失败"的路径。

### 路径二：`forced_update` / `is_stale` 抛异常 → 静默退化为"完全不缓存"

两者在 `try/except Exception` 内。非 debug 模式下异常被吞：

```python
except Exception:
    if self.app.debug:
        raise
    logger.exception("Exception possibly due to cache backend.")
    return self._call_fn(f, *args, **kwargs)
```

后果是**既不读也不写**：该入口永远穿透到原函数，且算出的新结果不会回填缓存——
其他入口写入的缓存值也得不到刷新。日志信息 "Exception possibly due to cache backend"
还会把签名不匹配误导为后端故障。debug 模式下则直接抛异常。

### 路径三：回调靠默认值"正常"返回 → 决策随入口分裂

不抛异常时，缺失的上下文被默认值顶替，回调对同一逻辑请求在不同入口给出不同布尔值：

| 回调 | 入口 A（上下文齐全） | 入口 B（缺省，落默认值） | 最终缓存结果的分歧 |
|---|---|---|---|
| `unless` | `True` → 绕过 | `False` → 正常缓存 | A 不读不写；B 读写。A 永远看不到 B 缓存的值，也不贡献新值 |
| `forced_update` | `True` → 强制刷新 | `False` → 命中即返回 | A 每次覆写；B 读到的是 A 刚写的值或更旧的值，命中率与"新鲜度"由入口比例决定 |
| `is_stale` | `True` → 命中视为过期 | `False` → 命中即返回 | 同一键同一值，A 判过期重算、B 直接返回，两个入口的响应可能不一致 |

由于 `cached` 的键与参数无关、`memoize` 的键做了规范化，**这些分歧都落在同一个缓存键上**：
缺失的上下文没有让键分开，而是让"对同一键的处置"分开。这就是"缺失上下文传导到最终缓存结果"
的完整链条：

```
入口分派（路由/调用形态）
  → 视图实参 *args/**kwargs 形状不同
    → 签名内省决定"全透传 or 不透传"
      → 必选参数缺失：TypeError → unless 500 / forced_update·is_stale 静默不缓存
      → 可选参数缺失：默认值顶替 → 同一缓存键上绕过/刷新/判过期决策分裂
        → 最终缓存结果：命中率、新鲜度、响应一致性均随入口比例漂移
```

## 6. 实证验证

验证脚本（临时文件，针对本仓库源码运行）覆盖六个场景，输出如下：

```
（待填入实测输出）
```

场景对应关系：

1. `unless` 声明必选 keyword-only 参数 → 无参调用 → `TypeError` 穿透 → 500。
2. `forced_update` 声明必选 keyword-only 参数 → 正常收到视图参数（2.5.2 修复路径）。
3. `forced_update` 声明可选 keyword-only 参数（有默认值）→ 无参调用，永远用默认值。
4. 多路由视图 + `forced_update` 必选位置参数：无参入口异常被吞 → 该入口永不缓存；
   有参入口正常缓存。
5. `memoize` 同一函数三种调用形态：键相同，但 `f(a=1, b=2)` 形态使 `def fu(b)` 抛
   `TypeError` 被吞 → 该形态不读不写。
6. 回调位置参数名与视图参数名不匹配 → 视图值按位置泄漏进回调参数。

## 7. 结论与建议

1. **回调能否作出同一缓存决策，取决于"签名内省结果 × 入口实参形状"的乘积**，而非业务语义。
   签名内省是装饰时确定的，实参形状是调用时确定的——两者任何一个随入口变化，决策就分裂。
2. **必选参数**把"上下文缺失"变成异常：`unless` 路径是 500，`forced_update`/`is_stale`
   路径是静默退化为不缓存（且日志误导为后端故障）。
3. **可选参数的默认值**不是中性的：keyword-only 带默认值会让回调彻底失明（永远无参调用）；
   位置参数带默认值会让默认值成为缺失入口的实际缓存策略，并伴随参数错绑（值按位置泄漏）的风险。
4. 实践建议：
   - 让回调签名与视图签名严格对齐（同名、同必选性），或干脆用 `**kwargs` 收伞形参数再自行 `.get()`；
   - 需要请求级上下文时，优先在回调内读 `flask.request` 等代理，而不是依赖参数透传；
   - 避免用回调参数的默认值表达业务决策——它会在某些入口静默生效；
   - 注意 `unless` 不支持必选 keyword-only 参数（与 `forced_update`/`is_stale` 不对称），
     需要该形态时应改用位置参数或在回调内部自行取上下文；
   - 非 debug 环境下条件回调的异常会被吞掉，上线前应开启 debug 或用信号
     （`cache_memoize_hit/miss`）核对各入口的命中行为是否符合预期。
