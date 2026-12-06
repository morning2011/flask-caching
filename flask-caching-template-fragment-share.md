# Flask-Caching 模板片段缓存：HTML 缓存身份与共享/失效边界分析

> **分析对象**：本仓库 Flask-Caching 源码树（`pyproject.toml` 声明版本 2.5.1；`CHANGES.rst` 顶部为 Unreleased，含片段键接受非字符串参数的变更，`utils.py` docstring 标注为 2.5.2，对应 issue #702）。
> **核心代码**：`src/flask_caching/jinja2ext.py`、`src/flask_caching/utils.py`、`src/flask_caching/__init__.py`、`src/flask_caching/backends/`、`tests/test_templates.py`。
> **验证环境**：Python 3.12.3 + Flask 3.1.3 + Jinja2 3.1.6 + cachelib 0.17.2，通过 `uv run --frozen` 以可编辑方式加载 `src/`；`pytest tests/test_templates.py` 2 passed；另运行端到端身份验证脚本（输出摘录见第八节）。
> **日期**：2026-12-06

---

## 一、结论先行

1. **片段的 HTML 缓存身份是一个确定性字符串**，由「片段名称 + 有序变化参数」拼接而成，唯一构造函数是 `flask_caching.utils.make_template_fragment_key`（`src/flask_caching/utils.py:179`）：

   ```
   无变化参数:  _template_fragment_cache_<fragment_name>
   有变化参数:  _template_fragment_cache_<fragment_name>_<str(v0)>_<str(v1)>_…
   ```

2. **删除标志 `timeout == "del"` 不进入缓存身份**，它只是同一个键上的操作选择器（删键 + 现场渲染 + 不回写）。标签正常读写、标签 `del` 分支、应用代码调用 `cache.delete(make_template_fragment_key(...))` 三条路径在操作前调用的是**同一个键函数**。因此对**显式命名、参数求值一致**的片段，页面切换与失效操作落在同一身份边界上：跨页面复用的那条 HTML，与删除时按同一字符串定位的那条，是同一个缓存条目。

3. **共享边界与失效边界在逻辑键层面天然同构、完全重合**。键中刻意不含页面/路由/请求维度，所以一个片段被多少页面复用，一次删除的波及半径就有多大；删除还可以从共享圈之外发起（管理页、CLI、后台任务）。框架没有提供「只失效某页面上的那份片段」的内建作用域——因为页面根本不是身份的一部分。

4. 「同一身份边界」是**字符串约定层面的保证，不是类型或命名空间层面的强制**。以下任一条件被破坏，共享边界与失效边界就会错位：
   - 省略片段名时，身份退化为编译期固化的 `模板文件名 + 标签行号`（`src/flask_caching/jinja2ext.py:75`），跨模板不共享，外部删除必须复现该合成名；
   - 键用 `_` 无转义拼接，不同 `(name, vary)` 元组可能编码成同一键（实测三组碰撞，并端到端复现「B 块渲染出 A 块 HTML」）；
   - `vary_on` 只登记显式表达式，块体实际依赖的用户/语言/租户等维度若未列入，会形成「键相同但内容应不同」的错误共享；
   - 物理外层命名空间（`CACHE_KEY_PREFIX`、Cache 实例归属、`cache.clear()` 范围）决定键落在哪个存储分区；实测 SimpleCache 后端不施加 `CACHE_KEY_PREFIX`，与 Redis/Memcached 行为不同。

---

## 二、HTML 缓存身份的形成机制

### 2.1 标签解析：三个身份输入的来源

模板标签语法（`docs/usage.rst:610`，扩展模块 docstring `src/flask_caching/jinja2ext.py:8-28`）：

```jinja
{% cache timeout [, fragment_name [, vary_on1 [, vary_on2 ...]]] %}
... 片段 HTML 块 ...
{% endcache %}
```

`CacheExtension.parse`（`src/flask_caching/jinja2ext.py:62-90`）在编译期把标签拆成三类输入：

| 身份输入 | 解析方式 | 固化/求值时机 |
|---|---|---|
| `timeout` | 第一个表达式 `parser.parse_expression()`（`jinja2ext.py:66`） | 运行期求值；可为 `60`、`None`、`"del"` 或模板变量 |
| `fragment_name` | 有逗号时取第二个表达式（`jinja2ext.py:72-73`）；**缺省**时合成 `nodes.Const(f"{parser.filename}{lineno}")`（`jinja2ext.py:75`） | 显式名通常是字符串字面量；缺省名在**编译期**固化为「文件名+行号」常量 |
| `vary_on` | 剩余每个逗号表达式收集为 `nodes.List`（`jinja2ext.py:78-85`） | 运行期按当前模板上下文求值的**有序**列表 |

扩展在 `Cache.init_app` 中挂载：把 Cache 实例挂到 `app.jinja_env._template_fragment_cache`，并注册 `CacheExtension`（`src/flask_caching/__init__.py:278-283`；属性名常量 `JINJA_CACHE_ATTR_NAME` 见 `jinja2ext.py:56`）。

缺省名使用文件名+行号是有意的稳定性设计：`CHANGES.rst:538-541` 记录 0.12 版「changes jinja2 cache templates to use stable predictable keys」，此前键含行号导致应用外部难以预测键名。

### 2.2 键公式：名称与变化参数如何拼成身份

`src/flask_caching/utils.py:24` 与 `:179-195`：

```python
TEMPLATE_FRAGMENT_KEY_TEMPLATE = "_template_fragment_cache_%s%s"

def make_template_fragment_key(fragment_name: str, vary_on: list[Any] | None = None) -> str:
    if vary_on:
        fragment_name = f"{fragment_name}_"          # 有变化参数时，名字后补分隔下划线
    else:
        vary_on = []
    return TEMPLATE_FRAGMENT_KEY_TEMPLATE % (
        fragment_name,
        "_".join(str(key) for key in vary_on),       # 每个参数 str() 后以下划线连接
    )
```

本仓库测试模板 `tests/test_template.html` 的四个标签与实测逻辑键一一对应：

| 模板标签（`tests/test_template.html:1-4`） | 生成的逻辑键（本文实测） |
|---|---|
| `{% cache 60, "fragment1" %}` | `_template_fragment_cache_fragment1` |
| `{% cache 60, "fragment1", "key1" %}` | `_template_fragment_cache_fragment1_key1` |
| `{% cache 60, "fragment1", "key1", somevar %}` | `_template_fragment_cache_fragment1_key1_<somevar>` |
| `{% cache timeout, "fragment2" %}`（`timeout` 由渲染上下文传入） | `_template_fragment_cache_fragment2` |

`tests/test_templates.py:13-25` 正是用同一个 helper 构造这三个测试键与 `delkey`，再断言 `cache.get(k) == somevar`——这从测试层面证明**模板写入路径与应用/测试读取路径共享同一身份函数**。

编码规则中两个直接影响边界的细节：

1. **非字符串参数统一 `str()` 归一**：`make_template_fragment_key("fragment6", vary_on=[7, None])` 等于 `vary_on=["7", "None"]` 的结果（`utils.py:194`；`CHANGES.rst:17-19` 记录这是 Unreleased/2.5.2 对 issue #702 的修复，此前非字符串会让 `"_".join` 抛 `TypeError`；`tests/test_templates.py:57-69` 锁定该行为）。因此模板中传整数 `user_id` 与外部用整数构造删除键可以对齐。
2. **有序、位置敏感、无转义**：`[a, b]` 与 `[b, a]` 生成不同键；但下划线同时充当「名字↔参数」「参数↔参数」的分隔符，又允许出现在参数值内部，所以该编码**不是无歧义编码**（碰撞分析见 5.3）。此外片段键不经过 `utils.null_control` 控制字符/空白清洗（该清洗仅用于函数命名空间，`utils.py:26-28,168`），也不经过 `CACHE_HASH_METHOD` 哈希——哈希方法只服务于 `@cached`/`@memoize` 的键生成与 FileSystem 后端的文件名映射。

### 2.3 被缓存的内容：整块渲染后的 HTML 字符串

cache miss 时，`_cache` 执行 `caller()`，即 `{% cache %}…{% endcache %}` 之间的整块模板，得到 HTML 字符串后 `cache.set(key, rv, timeout=seconds)`（`jinja2ext.py:113-119`）。因此键身份标识的是「某一块 HTML 的某一份渲染快照」；键本身不含内容哈希，命中即返回上次存储的字符串，与本次请求上下文无关。后端再负责序列化（cachelib 默认序列化器）与物理存储。

---

## 三、三条操作路径共用同一身份边界

`_cache`（`src/flask_caching/jinja2ext.py:92-124`）是模板片段行为的唯一运行时入口，控制流可概括为：

```python
cache = getattr(self.environment, JINJA_CACHE_ATTR_NAME)   # 绑定的 Cache 实例
key = make_template_fragment_key(fragment_name, vary_on=vary_on)  # 唯一身份构造点

if timeout == "del":                  # 删除标志：只切换操作分支，不参与造键
    try:
        cache.delete(key)
        return caller()               # 现场渲染当前块返回给请求，但不回写缓存
    except Exception as e:
        if cache.app.debug: raise e
        return caller()               # 非 debug：删除失败也降级为现场渲染

try:
    rv = cache.get(key)
    if rv is None:                    # miss：渲染整块 → 归一化 timeout → 写入
        rv = caller()
        seconds = normalize_timeout(timeout)
        cache.set(key, rv, timeout=seconds)
    return rv
except Exception as e:
    if cache.app.debug: raise e
    return caller()                   # 后端/渲染异常时降级为不缓存的现场渲染
```

三条访问/失效路径的身份同源关系：

| 路径 | 键的确定方式 | 代码位置 |
|---|---|---|
| 标签正常读写 | 标签解析出的 name/vary → `make_template_fragment_key` | `jinja2ext.py:100,114-118` |
| 标签删除 `{% cache 'del', … %}` | **同一个 helper**、**同一套运行期求值的参数** | `jinja2ext.py:100,103-106` |
| 应用代码/脚本删除 | 文档要求显式调用同一 helper：`key = make_template_fragment_key("key1", vary_on=["key2", "key3"]); cache.delete(key)` | `docs/usage.rst:634-640`；`Cache.delete` 是后端直代 `src/flask_caching/__init__.py:412-414` |

仓库自带测试把这条边界锁成了可执行规格（`tests/test_templates.py:10-54` 配合 `tests/test_template.html`）：

- 第一次以 `timeout=60` 渲染模板：fragment1 的三个变体与 fragment2 共四个键全部写入，测试按 helper 算出的键逐一 `cache.get(k)` 都等于 `somevar`（`test_templates.py:20-25`）；
- 第二次把渲染上下文里的 `timeout` 换成字符串 `"del"` 再渲染：只有第 4 行 `fragment2` 进入删除分支，`delkey = make_template_fragment_key("fragment2")` 变为 `None`；而 fragment1 的三个键**原样保留**（`test_templates.py:28-31`）。

这精确说明：**删除标志是同一身份上的操作选择器，不是另一种键；删除粒度由 `(fragment_name, vary_on)` 决定，不会波及同名下的其它 vary 变体。**

---

## 四、页面切换：共享边界在哪里形成

### 4.1 显式命名：页面切换不改变身份，天然跨页复用

显式给出片段名时，键中没有任何路由、请求路径、模板文件名、查询串、Host 或请求上下文成分。于是：

- 页面 A（路由 `/a/<uid>`，模板内含 `{% cache 60, "shared_sidebar", uid %}`）首次渲染 miss，块体执行并缓存 HTML；
- 页面 B（路由 `/b/<uid>`，不同的页面外壳与模板，嵌入同一个片段标签、同样的 `uid`）渲染时算出**同一个键**，直接拿到 A 存入的 HTML；
- 再次访问 A 同样命中。

第八节的端到端实测在块体内放置自增计数器 `bump()`：`GET /a/1` 输出 `SIDEBAR(uid=1) [body-render#1]`；随后 `GET /b/1` 输出的仍是 `body-render#1`，计数器不增长；重复 `GET /a/1` 依旧命中。这是「页面切换保持同一身份边界」的直接证据——**共享边界按片段身份划分，而非按页面划分**。文档对该设计的表述是：键拼接成单一字符串，「can be used to avoid the same block evaluating in different templates」（`jinja2ext.py:14-16`；`docs/usage.rst:617-618`）。

### 4.2 缺省命名：身份绑定「模板文件 + 行号」，跨页面即不同边界

省略片段名时，编译期生成的名字是 `f"{parser.filename}{lineno}"`（`jinja2ext.py:75`）：

- `parser.filename` 来自 Jinja `Parser`（已安装的 Jinja2 3.1.6 中 `jinja2/parser.py:53-64`，`filename` 默认 `None`），经 `Environment.parse/compile` 透传；对经 Flask 模板加载器渲染的真实模板，它通常是 loader `get_source` 报告的文件路径。本仓库测试夹具 `template_folder=os.path.dirname(__file__)` 是绝对路径（`tests/conftest.py:16-19`），故缺省名会形如 `/srv/.../tests/test_template.html<行号>`；
- `lineno` 是 `{% cache %}` 标签 token 所在行。

因此缺省身份的边界是 **(模板文件, 行号)**：

- 不同页面使用不同模板文件、或同文件中不同行的块 → 不同键 → **不跨页共享**；
- 模板目录迁移、部署绝对路径变化、标签上方增删行导致行号漂移 → 身份改变，旧条目成为孤儿，只能等待 TTL 或 `cache.clear()`；
- 想从外部删除缺省片段，必须把 `"<filename><lineno>"` 整体当作 `fragment_name` 传给 helper，而文件名依赖加载器与部署路径，脆弱且难以维护。

更极端的实测情形是 `render_template_string`：内联字符串编译时 `filename=None`，第 1 行的无名标签合成名就是字符串 `"None1"`（现有测试 `tests/test_templates.py:42-46` 已断言 `make_template_fragment_key("None1")`）。本文在同一 Cache 上先后渲染两个内容完全不同的内联模板，二者第 1 行都含无名 `{% cache 60 %}`：第二个模板直接命中第一个的缓存，输出 `TEMPLATE-ONE marker1` 而非自己的 `TEMPLATE-TWO`，块体只执行一次，物理键仅有 `_template_fragment_cache_None1`。即缺省身份在字符串模板场景下会把不同片段压到同一身份上——与 5.3 的编码碰撞同源。

### 4.3 页面维度要进入身份，必须显式声明

页面切换中真正应当区分片段的维度（语言、租户、用户角色、站点、实验桶等）不会自动进入键；开发者必须把它们按固定顺序放入 `vary_on`，或编码进片段名。否则键相同而 HTML 应不同，构成跨页面/跨受众的错误共享（见 5.4）。

---

## 五、共享边界与失效边界如何相互影响（核心分析）

### 5.1 形式化：共享集合与失效集合是同一个键

记逻辑身份函数为 `K(name, vary) = make_template_fragment_key(name, vary)`。对任一身份 `id`：

- **共享集合** `Share(id)`：所有渲染时把标签参数求值为 `K(...) == id` 的标签位置与页面请求；
- **失效集合** `Inv(id)`：所有以 `K(...) == id` 调用 `cache.delete` 的操作（标签 `del` 分支或外部代码）。

由于标签读、标签删、外部删三者调用同一个纯函数，且 `Cache.delete` 只是后端直代（`__init__.py:412-414`），在参数求值一致时有：

```
Share(id) 与 Inv(id) 定位存储层的同一个键  ⇒  共享边界 == 失效边界
```

第八节的端到端实测完整走通了这个闭合回路：

1. `/a/1` 与 `/b/1` 共享 `id = _template_fragment_cache_shared_sidebar_1`，块体只渲染一次（`body-render#1`）；
2. 从独立路由 `/del-ext/1` 执行 `cache.delete(K("shared_sidebar", vary_on=[1]))` 后再访问 `/a/1`，块体重算为 `body-render#2`；
3. 重新填充 uid=1、uid=2 两个变体后，从独立的 `/del-tag/1` 页面用 `{% cache 'del', "shared_sidebar", uid %}` 删除：键 uid=1 消失、**uid=2 仍命中**（输出保留 `body-render#3`）；随后 `/b/1` 因共享键被删而重建为 `body-render#5`，`/b/2` 不受影响。

这组结果同时证明：失效操作可以发生在共享圈中的任意页面，也可以来自共享圈之外；删除的作用域严格等于身份键（精确到 vary 变体），而不是「发起删除的那个页面」。

### 5.2 影响一：共享越广，失效爆炸半径越大

显式命名把一个 HTML 快照变成全局可复用资源。`Share(id)` 可能横跨多个路由、多个模板、多个蓝图，甚至多个应用（只要共用同一 Cache 后端与命名空间）。于是：

- 任意一个页面上的 `{% cache 'del', "nav", uid %}` 被渲染一次，所有复用该 `(nav, uid)` 的页面下一次访问都会 miss 并重新执行整块（包括其中的查询与宏）；
- 外部一次 `cache.delete(K(...))` 同样击穿全部复用方。

框架没有页面级失效作用域，因为页面不是身份维度。这是跨页面复用的固有代价：**复用边界的大小就是失效边界的大小**。若要缩小爆炸半径，只能把页面/业务维度加入 name 或 vary 使身份更细，代价是命中率下降。

### 5.3 影响二：身份编码歧义使两条边界同时错位

键是无分隔帧、无转义的字符串拼接。实测以下三组不同的逻辑输入产出**同一个键** `_template_fragment_cache_f_a_b`：

```
K("f",   ["a", "b"])  ==  K("f",   ["a_b"])     # 参数间下划线与值内下划线不可区分
K("f",   ["a_b"])     ==  K("f_a",  ["b"])      # 名字尾部下划线与参数分隔下划线不可区分
K("f",   [7, None])   ==  K("f",   ["7", "None"])  # str() 强转抹平类型
```

端到端后果（第八节第 5 组）：先渲染块 A `{% cache 60, "f", "a_b" %}REAL-BODY-A{% endcache %}`，再渲染块 B `{% cache 60, "f_a", "b" %}REAL-BODY-B{% endcache %}`，B 的标签命中 A 的键，返回 `REAL-BODY-A`，存储中只有一个键。

在这种情况下两条边界一起失真：

- **共享边界失真**：两个本应独立的片段被合并为一条 HTML，后渲染者拿到前者的内容（缓存串味）；
- **失效边界连带失真**：对该键的任何删除（无论来自 A 还是 B 的 `del` 标签或外部 `delete`）都会清掉这个被别名合并的条目，双方下次渲染各自重建——删除意图与实际波及面不一致。

其他脆弱输入包括：`vary_on=[""]` 产生尾部下划线键 `_template_fragment_cache_f_`（与无 vary 的 `_template_fragment_cache_f` 不同，但与「名字以 `_` 结尾且带参数」的形态接近）；dict/list 等参数经 `str()` 变成带引号、空格的 `repr`（如 `"{'a': 1}"`），其稳定性依赖 Python repr，且可能触及部分后端（如 memcached）对键字符的限制。实践中名字通常是稳定字面量、vary 多为整数 ID，碰撞概率低；但编码不具备形式化唯一性，边界保证依赖调用纪律。

### 5.4 影响三：声明身份与真实渲染依赖脱节时，共享先错、删除也治不好

缓存键只覆盖显式登记的 name/vary；`caller()` 渲染块体时实际读取的上下文（`current_user`、`g`、请求语言、租户、A/B 实验、CSRF 状态等）不参与造键。若块体依赖 `user.role`，标签却只写 `{% cache 60, "sidebar", product_id %}`：

- 不同角色/用户在同一 `product_id` 下共享同一份 HTML → 越权或个性化内容串用；
- 此时按 `K("sidebar", [product_id])` 删除只能让该变体整体重建，而重建后第一个访问者的上下文又决定缓存内容，问题依旧；
- 正确做法是把所有影响输出的维度按固定顺序加入 `vary_on`（或引入带版本/作用域的名字），使 `Share(id)` 与「应当共享的内容集合」对齐。

### 5.5 影响四：`del` 标志的语义特性改变失效时序与可观测性

`timeout == "del"` 分支（`jinja2ext.py:103-111`）有三点边界语义需要明确：

1. **删除与渲染在同一次请求完成，但不回写**：`cache.delete(key)` 后直接 `return caller()`，当前响应拿到的是新鲜渲染的 HTML，而缓存中该键已不存在；下一个请求才会 miss 重建。因此「删除页自己看到新内容」不等于「缓存已被新内容填充」。实测 del 标签页自身块体执行计数为 #4（输出 `DEL-BODY ... [body-render#4]`），但该次渲染不写入。
2. **删除标志是精确字符串比较**：只有求值结果恰为 `"del"` 才走删除；`"DEL"`、`"delete"` 或拼写错误会进入普通超时路径，`normalize_timeout` 对非数字字符串执行 `int()` 失败（`utils.py:34-44`），异常被 `_cache` 的宽 `except` 捕获——非 debug 下静默降级为 `return caller()` 的不缓存渲染（`jinja2ext.py:120-124`）。表现为页面正常但缓存未按预期工作，且无错误上抛。
3. **后端异常被吞**：删除时后端报错，debug 模式重新抛出，生产模式仅降级现场渲染（`jinja2ext.py:107-111`）；调用方无法从渲染结果判断删除是否真正生效。官方测试正是利用 `timeout` 变量在 `60`/`"del"` 间切换来验证该机制（`tests/test_templates.py:20-31`），表明 `del` 标签更接近内建测试/运维钩子，而非推荐的日常业务失效 API。

### 5.6 影响五：物理命名空间与全清操作划定更外层的边界

逻辑键还要经过后端层的命名空间映射。各后端对 get/set/delete 使用对称映射，通常不破坏身份对齐，但决定边界的实际范围：

- **键前缀 `CACHE_KEY_PREFIX`（默认 `flask_cache_`，`__init__.py:239`）**：Redis/Memcached 等后端在所有操作上统一拼接前缀——Flask-Caching 的 Redis 工厂读取并注入 `key_prefix`（`src/flask_caching/backends/rediscache.py:93-96`），Memcached 工厂始终注入 `key_prefix=config["CACHE_KEY_PREFIX"]`（`backends/memcache.py:107-108`）；cachelib Redis 基类在 get/set/delete 等操作中经 `_get_prefix()` 加前缀（环境内 cachelib 0.17.2 `redis_base.py:52-57,74,132`）。前缀对读写删一视同仁，逻辑边界在物理层保持；但它是应用/环境/租户级的外层命名空间：多应用共用同一 Redis 且前缀相同会跨应用共享片段身份；前缀不同则同一逻辑键落在不同物理键，外部删除若前缀配置不一致就会删空。
- **SimpleCache 不施加前缀**：flask-caching 的 `SimpleCache.factory` 只转发 `threshold`、`default_timeout` 等参数（`backends/simplecache.py:67-76`），cachelib `SimpleCache` 直接以裸键存取字典（`cachelib/simple.py:42,77-111`）。本文在配置 `CACHE_KEY_PREFIX="tenantA_"` 后实测：物理键仍是 `_template_fragment_cache_shared_sidebar_1`，后端实例无 `key_prefix` 属性（输出 `backend has key_prefix attr: <none>`）。因此进程内 SimpleCache 上不能依赖 `CACHE_KEY_PREFIX` 做租户/环境隔离。
- **FileSystemCache 把逻辑键哈希成文件名**：完整键经配置的哈希方法（默认 sha256）映射为 `CACHE_DIR/<hexdigest>`（cachelib 0.17.2 `file.py:206-209`；Flask-Caching 侧使用 `CACHE_FILE_HASH_METHOD`，`backends/filesystemcache.py:88-99`）。同一逻辑键的读写删走同一哈希，边界保持；但无法按可读前缀列举片段。
- **`Cache.clear()` 的边界是整个后端实例**：代理到 `cache.clear()`（`__init__.py:420-422`），SimpleCache 清空整个字典，Redis 清除前缀下全部键。它同时清掉模板片段、`@cached` 视图与 `@memoize` 函数缓存——**失效边界远大于任何单个片段的共享边界**，属于全量失效。
- **多个 Cache 实例的绑定问题**：模板标签渲染时从 `app.jinja_env._template_fragment_cache` 取 Cache 实例（`jinja2ext.py:99`），而每次 `init_app` 都会 `setattr(app.jinja_env, JINJA_CACHE_ATTR_NAME, self)`（`__init__.py:282`）。同一 app 初始化多个 Cache 时，标签实际使用最后注册的实例；若各实例后端不共享（例如各自的 SimpleCache 字典），用另一个 `cache.delete(...)` 会指向不同存储，造成「删除边界与标签身份边界不在同一后端」；若共用同一 Redis 且前缀一致则仍对齐。

### 5.7 影响六：TTL 是与身份正交的时间边界

`timeout` 只在 miss 回写时成为条目的过期时间（`jinja2ext.py:117-118`；`normalize_timeout` 把字符串整数与 `timedelta` 归一为整秒，`utils.py:34-44`）。过期不改变键身份，只让下次访问 miss 重建。片段因此有三条互不相同的失效路径：TTL 自然过期、精确键删除（`del` 标签或外部 `delete`）、`clear()` 全清；它们与共享身份边界正交，但都触发同一套 miss→重渲染→回写逻辑。

---

## 六、判定：页面切换与失效操作能否保持同一身份边界

**判定方法**：比较「产生共享的渲染」与「执行失效的操作」所用的身份三元组 `(fragment_name 求值结果, vary_on 求值结果的有序 `str()` 序列, 后端命名空间)` 是否逐分量相等，且键编码不存在别名碰撞。

| 场景 | 页面切换是否保持共享边界 | 失效是否落在同一边界 | 总体判定 |
|---|---|---|---|
| 显式固定名字 + 稳定顺序的标量 vary；删除用同一 helper、同一 Cache/后端 | 是（键不含页面维度） | 是（实测跨页命中、外部删与 del 标签均精确命中） | **同一身份边界成立** |
| vary 跨类型等价（模板传 `7`、外部传 `"7"`） | 是（Unreleased 起 `str()` 归一） | 是 | 边界成立，依赖 str 归一规则 |
| 名字/vary 含下划线或复合值，存在编码别名 | 可能错误合并（实测串内容） | 删除可能误删别名条目 | 字符串同键但语义边界已错位 |
| 省略名字的文件内标签 | 否：按 `文件名+行号` 划分 | 外部删除须复现合成名，易失配 | 跨页不共享；失效边界脆弱 |
| `render_template_string` 无名标签（第 1 行） | 不同内联模板可能都映射 `None1`（实测） | 删 `None1` 波及所有此类块 | 身份碰撞，边界不可靠 |
| 删除页/任务中 vary 取值与填充页不同（不同 id、语言或顺序） | — | 删到兄弟变体或空键 | 失效边界错位 |
| 块体依赖未声明的上下文维度 | 跨受众错误共享 | 按声明键删除无法消除串内容 | 身份粒度不足 |
| 多应用/多环境共用后端，前缀或 Cache 实例不一致 | 可能跨界共享或无法隔离 | 删除可能打不到同一物理键 | 物理边界不一致 |
| 调用 `cache.clear()` | 身份定义不变 | 清空整个后端命名空间 | 失效边界远超共享边界 |

**总判断**：在当前实现下，「页面切换」与「按片段删除」在**显式命名 + 参数一致 + 同源 helper + 同后端命名空间**的正常用法中确实共享同一个 HTML 缓存身份边界——这是该机制的核心不变量，并有仓库测试与本文端到端实测支撑。但该不变量由字符串拼接约定维持，而非由类型系统或独立命名空间强制；缺省名、下划线拼接歧义、隐式渲染依赖、前缀/实例差异、`clear()` 范围都会使两个边界偏离。换言之：**机制上保证「同键」，工程上需要约束才能保证「同义」。**

---

## 七、实践建议：让共享边界与失效边界始终对齐

1. **跨页面复用一律显式命名**，名字带业务域与版本，如 `"nav:main:v2"`；不要依赖缺省的 `文件名+行号` 做跨页共享，也不要在 `render_template_string` 中使用无名 `{% cache %}`。
2. **把所有影响 HTML 的维度按固定顺序列入 `vary_on`**（`uid`、`lang`、`tenant`、角色等），填充侧与失效侧使用同类型、同顺序的标量值；避免直接传 dict/list 依赖 `repr`。
3. **失效统一走应用代码中的单一封装**，例如：

   ```python
   from flask_caching import make_template_fragment_key

   def invalidate_fragment(cache, name: str, *vary: object) -> None:
       cache.delete(make_template_fragment_key(name, list(vary)))
   ```

   模板内 `{% cache 'del', … %}` 保留给调试/一次性运维，不作为业务失效主路径（原因见 5.5：当次不回写、异常被吞、标志为精确字符串）。
4. **按组失效优先用版本号而非前缀扫描**：把 `version` 放入 vary 或片段名（如 `f"sidebar:v{VERSION}"`），内容变更时递增版本，旧键靠 TTL 回收；若必须按名批量删除，使用后端 scan + `delete_many`，并先验证前缀匹配不会因下划线拼接而误伤。
5. **隔离边界显式化**：多租户/多环境为 Redis/Memcached 配置不同的 `CACHE_KEY_PREFIX`；使用 SimpleCache 时不要指望前缀隔离（实测不生效），需要隔离应使用独立 Cache 实例/进程或改用支持前缀的 cachelib/Flask-Caching 后端；同一 app 避免多个 `Cache` 实例争抢 Jinja 扩展绑定。
6. **关键失效可观测**：开启 `CACHE_ENABLE_SIGNALS`，或检查 `cache.delete` 返回值与后端异常，避免生产环境 `_cache` 的宽 `except` 把删除失败伪装成正常渲染。
7. **保持片段块「纯粹」**：块内不要依赖未进入 vary 的请求/用户状态；个性化部分应拆到片段之外，或作为显式 vary 维度。

---

## 八、实证核对记录

以下命令与脚本均在项目工作区内执行；验证脚本通过 `uv run --frozen python -` 从 stdin 运行，未在仓库中留下额外文件。

**1. 官方片段测试（基线）**

```text
$ uv run --frozen pytest tests/test_templates.py -q
..                                                                       [100%]
2 passed in 0.03s
```

覆盖：显式名/vary 键与 helper 一致；`timeout="del"` 只删 `fragment2` 而 fragment1 三键保留；`render_template_string` 与旧语法兼容（无名 → `None1`；`"fragment4", "fragment5"` 拼接）；非字符串 vary 的 `str()` 等价与按 id 分变体。

**2. 身份构造与边界端到端验证（关键输出摘录）**

```text
### 1. logical key strings
  name='fragment1'    vary=None                    -> _template_fragment_cache_fragment1
  name='fragment1'    vary=['key1']                -> _template_fragment_cache_fragment1_key1
  name='fragment1'    vary=['key1', 'abc123']      -> _template_fragment_cache_fragment1_key1_abc123
  name='None1'        vary=None                    -> _template_fragment_cache_None1
  name='fragment4'    vary=['fragment5']           -> _template_fragment_cache_fragment4_fragment5

### 2. serialization collisions
  COLLIDE '_template_fragment_cache_f_a_b' == '_template_fragment_cache_f_a_b'
  COLLIDE '_template_fragment_cache_f_a_b' == '_template_fragment_cache_f_a_b'
  COLLIDE '_template_fragment_cache_f_7_None' == '_template_fragment_cache_f_7_None'
  no-arg == vary=[] : True  '_template_fragment_cache_f'
  vary=['']         : '_template_fragment_cache_f_'
  order sensitive   : True

### 3. cross-page share + invalidation (SimpleCache, CACHE_KEY_PREFIX='tenantA_')
  GET /a/1            -> pageA | SIDEBAR(uid=1) [body-render#1]
  physical keys after /a/1: ['_template_fragment_cache_shared_sidebar_1']
  backend has key_prefix attr: <none>
  GET /b/1            -> pageB | SIDEBAR(uid=1) [body-render#1] | body executions: 1
  GET /a/1 again      -> ... [body-render#1]        | body executions: 1  (cache hit)
  external delete key: _template_fragment_cache_shared_sidebar_1
  GET /del-ext/1      -> external-deleted
  GET /a/1 after del  -> ... [body-render#2]        | body executions: 2
  keys after populate uid=1,2: ['..._shared_sidebar_1', '..._shared_sidebar_2']
  GET /del-tag/1      -> del-page | DEL-BODY(uid=1) [body-render#4]
  key uid=1 present? False | key uid=2 present? True
  GET /b/1 after del  -> ... [body-render#5]
  GET /b/2 untouched  -> ... [body-render#3]        | body executions: 5

### 4. unnamed tag in render_template_string
  out1: TEMPLATE-ONE marker1 | out2: TEMPLATE-ONE marker1 | body execs: 1
  keys: ['_template_fragment_cache_None1']

### 5. collision end-to-end
  render A -> REAL-BODY-A | render B -> REAL-BODY-A
  keys: ['_template_fragment_cache_f_a_b']
```

计数器编号说明：`#1` 为 `/a/1` 首次渲染；外部删除后 `/a/1` 重建为 `#2`；uid=2 首次渲染为 `#3`；del 标签页自身块体执行 `#4` 但不回写；`/b/1` 的共享键被删后重建为 `#5`；`/b/2` 始终命中 `#3`。

---

## 九、关键代码与文档索引

- `src/flask_caching/jinja2ext.py:62-90` — `{% cache %}` 标签解析：timeout、显式片段名、缺省 `filename+lineno`、vary 列表。
- `src/flask_caching/jinja2ext.py:92-124` — `_cache` 运行时：唯一键构造点、`"del"` 删除分支、get-miss-set、异常降级。
- `src/flask_caching/utils.py:24` — `TEMPLATE_FRAGMENT_KEY_TEMPLATE`。
- `src/flask_caching/utils.py:179-195` — `make_template_fragment_key`：名称与 vary 的确定性拼接及 `str()` 归一。
- `src/flask_caching/__init__.py:239` — 默认 `CACHE_KEY_PREFIX = "flask_cache_"`；`:278-283` — Jinja 扩展注册与 Cache 实例绑定；`:396-422` — `get/set/delete/delete_many/clear` 后端代理。
- `src/flask_caching/backends/simplecache.py:67-76` — SimpleCache 工厂不转发 `CACHE_KEY_PREFIX`。
- `src/flask_caching/backends/rediscache.py:93-96`、`src/flask_caching/backends/memcache.py:107-108`、`src/flask_caching/backends/filesystemcache.py:88-99` — 各后端前缀/哈希配置。
- `tests/test_templates.py:10-69`、`tests/test_template.html:1-4`、`tests/conftest.py:15-27` — 片段身份与 `del` 语义的官方测试与夹具。
- `docs/usage.rst:608-641` — 模板片段缓存用法与「从模板外部生成键并删除」示例。
- `CHANGES.rst:17-19`（非字符串键支持，issue #702）、`CHANGES.rst:538-541`（0.12 起稳定可预测键）。
