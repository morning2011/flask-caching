"""Empirical lifecycle probe for flask-caching memoize version visibility.

Runs against the editable install in .venv (src/). Prints concrete keys and
backend state so the analysis report can cite observed behavior.
"""
import inspect
import warnings

warnings.filterwarnings("ignore")

import hashlib

import flask
import flask_caching as fc


def new_cache(**app_cfg):
    app = flask.Flask("probe")
    app.config.update(CACHE_TYPE="SimpleCache", CACHE_NO_NULL_WARNING=True)
    app.config.update(app_cfg)
    return app, fc.Cache(app)


def raw_keys(cache):
    return sorted(cache.cache._cache.keys())


def vkey_of(cache, wrapper_or_raw):
    f = getattr(wrapper_or_raw, "uncached", wrapper_or_raw)
    fname, inst = fc.function_namespace(f)
    return cache._memvname(fname), fname, inst


def line(t=""):
    print(t)


line("=" * 78)
line("A. Same qualified-name replacement, DEFAULT config (source_check off)")
line("=" * 78)
appA, cacheA = new_cache()
callsA = {"v1": 0, "v2": 0}

with appA.app_context():

    @cacheA.memoize(timeout=60)
    def shared_a(x):
        callsA["v1"] += 1
        return f"IMPL-V1({x})-call{callsA['v1']}"

    old_a = shared_a
    vkA, nsA, instA = vkey_of(cacheA, old_a)
    key_old = old_a.make_cache_key(old_a.uncached, 1)
    r_old = old_a(1)
    vval_after_write = cacheA.get(vkA)
    line(f"namespace      : {nsA}")
    line(f"version key    : {vkA}  (instance ns: {instA})")
    line(f"version value  : {vval_after_write!r}")
    line(f"old entry key  : {key_old}")
    line(f"old call result: {r_old!r}")
    line(f"backend keys   : {raw_keys(cacheA)}")

    @cacheA.memoize(timeout=60)
    def shared_a(x):  # noqa: F811 - replacement with identical namespace
        callsA["v2"] += 1
        return f"IMPL-V2({x})-call{callsA['v2']}"

    new_a = shared_a
    key_new = new_a.make_cache_key(new_a.uncached, 1)
    r_new = new_a(1)
    line(f"new entry key  : {key_new}")
    line(f"keys identical : {key_old == key_new}")
    line(f"new call result: {r_new!r}  (new impl body executed? {callsA['v2'] > 0})")
    line(f"calls          : {callsA}")
    line(f"direct read old key via cache.get: {cacheA.get(key_old)!r}")

    line("-- rotate version via cache.delete_memoized(new_a) (no args) --")
    cacheA.delete_memoized(new_a)
    vval_rot = cacheA.get(vkA)
    key_rot = new_a.make_cache_key(new_a.uncached, 1)
    r_rot = new_a(1)
    line(f"version value after reset: {vval_rot!r} (changed: {vval_rot != vval_after_write})")
    line(f"rotated entry key        : {key_rot}")
    line(f"key changed by rotation  : {key_rot != key_old}")
    line(f"call after rotation      : {r_rot!r}")
    line(f"calls                    : {callsA}")
    line(f"old generation key still physically in backend: {key_old in raw_keys(cacheA)}")
    line(f"old generation value still readable by exact key: {cacheA.get(key_old)!r}")
    line(f"backend key count        : {len(raw_keys(cacheA))}")

    line("-- targeted delete of current key with args --")
    cacheA.delete_memoized(new_a, 1)
    key_cur = new_a.make_cache_key(new_a.uncached, 1)
    line(f"current key present after delete: {key_cur in raw_keys(cacheA)}")
    r_t = new_a(1)
    line(f"recompute result: {r_t!r}; calls: {callsA}")

    line("-- cache.clear() --")
    cacheA.clear()
    line(f"backend keys after clear: {raw_keys(cacheA)}")
    line(f"version key after clear : {cacheA.get(vkA)!r}")
    r_c = new_a(1)
    vval_new = cacheA.get(vkA)
    line(f"call after clear        : {r_c!r}; new version value: {vval_new!r}")

line()
line("=" * 78)
line("B. Replacement with source_check=True and CHANGED source text")
line("=" * 78)
appB, cacheB = new_cache()
callsB = {"v1": 0, "v2": 0}

with appB.app_context():

    @cacheB.memoize(timeout=60, source_check=True)
    def src_b(x):
        callsB["v1"] += 1
        return f"B-V1({x})"

    old_b = src_b
    k_b1 = old_b.make_cache_key(old_b.uncached, 7)
    r_b1 = old_b(7)
    s_b1 = inspect.getsource(old_b.uncached)
    line(f"source v1 block:\n{s_b1}")
    line(f"key v1: {k_b1}")
    line(f"result v1: {r_b1!r}")

    @cacheB.memoize(timeout=60, source_check=True)
    def src_b(x):  # noqa: F811
        callsB["v2"] += 1
        return f"B-V2({x})-different-body-text"

    new_b = src_b
    k_b2 = new_b.make_cache_key(new_b.uncached, 7)
    r_b2 = new_b(7)
    s_b2 = inspect.getsource(new_b.uncached)
    line(f"source v2 block:\n{s_b2}")
    line(f"source text identical: {s_b1 == s_b2}")
    line(f"key v2: {k_b2}")
    line(f"keys differ: {k_b1 != k_b2}")
    line(f"result v2: {r_b2!r}; calls: {callsB}")
    line(f"old key still present: {k_b1 in raw_keys(cacheB)}")

line()
line("=" * 78)
line("C. Repeated redefinition with IDENTICAL source text + source_check=True")
line("    (mirrors tests/test_memoize.py::test_memoize_with_source_check_enabled)")
line("=" * 78)
appC, cacheC = new_cache()


def scenario_c():
    state = {"n": 0}
    with appC.app_context():

        @cacheC.memoize(source_check=True)
        def dup(x):
            state["n"] += 1
            return f"value-{state['n']}"

        w1 = dup
        r1 = w1(1)
        k1 = w1.make_cache_key(w1.uncached, 1)
        s1 = inspect.getsource(w1.uncached)

        @cacheC.memoize(source_check=True)
        def dup(x):  # noqa: F811
            state["n"] += 1
            return f"value-{state['n']}"

        w2 = dup
        r2 = w2(1)
        k2 = w2.make_cache_key(w2.uncached, 1)
        s2 = inspect.getsource(w2.uncached)

        @cacheC.memoize(source_check=True)
        def dup(x):  # noqa: F811
            state["n"] += 1
            return f"value-{state['n']}"

        w3 = dup
        r3 = w3(1)
        k3 = w3.make_cache_key(w3.uncached, 1)
        s3 = inspect.getsource(w3.uncached)

        vk, ns, _ = vkey_of(cacheC, w1)
        line(f"namespace: {ns}")
        line(f"sources identical s1==s2: {s1 == s2}; s2==s3: {s2 == s3}")
        line(f"keys k1==k2: {k1 == k2}; k2==k3: {k2 == k3}")
        line(f"results: r1={r1!r} r2={r2!r} r3={r3!r}")
        line(f"body executions (state.n): {state['n']}  -> identical-text replacements SHARE")
        line(f"version key value: {cacheC.get(vk)!r}")


scenario_c()

line()
line("=" * 78)
line("D. Config inheritance: CACHE_HASH_METHOD change across releases, shared backend")
line("=" * 78)
appD = flask.Flask("probeD")
appD.config.update(CACHE_TYPE="SimpleCache", CACHE_NO_NULL_WARNING=True)
cache_md5 = fc.Cache(appD, config={"CACHE_HASH_METHOD": hashlib.md5})
cache_sha = fc.Cache(appD, config={"CACHE_HASH_METHOD": hashlib.sha256})
# Force both Cache objects onto ONE physical backend to model a shared Redis/FS
# across two deployments whose config changed.
shared_backend = appD.extensions["cache"][cache_md5]
appD.extensions["cache"][cache_sha] = shared_backend
line(f"cache_md5.hash_method = {cache_md5.hash_method.__name__}")
line(f"cache_sha.hash_method = {cache_sha.hash_method.__name__}")

with appD.app_context():

    @cache_md5.memoize(timeout=60)
    def cfg_fn(x):
        return f"md5-era-result({x})"

    r_md5 = cfg_fn(1)
    k_md5 = cfg_fn.make_cache_key(cfg_fn.uncached, 1)
    vkD, nsD, _ = vkey_of(cache_md5, cfg_fn)
    vD = cache_md5.get(vkD)
    line(f"md5-era key : {k_md5}")
    line(f"md5 result  : {r_md5!r}")

    @cache_sha.memoize(timeout=60)
    def cfg_fn(x):  # noqa: F811 - same namespace, new release, new hash config
        return f"sha-era-result({x})"

    k_sha = cfg_fn.make_cache_key(cfg_fn.uncached, 1)
    r_sha = cfg_fn(1)
    line(f"sha-era key : {k_sha}")
    line(f"keys differ due to hash method: {k_md5 != k_sha}")
    line(f"version suffix shared: md5_tail={k_md5[-6:]!r} sha_tail={k_sha[-6:]!r} version={vD!r}")
    line(f"sha call recomputed (got new impl result): {r_sha!r}")
    line(f"both entry keys physically present: {k_md5 in raw_keys(cache_md5)} / {k_sha in raw_keys(cache_sha)}")

    # Precedence layering check
    appD2 = flask.Flask("probeD2")
    appD2.config["CACHE_SOURCE_CHECK"] = True
    c_ctor = fc.Cache(appD2, config={"CACHE_SOURCE_CHECK": False})
    line(f"precedence app.config=True < ctor config=False -> cache.source_check={c_ctor.source_check}")
    c_init = fc.Cache()
    c_init.init_app(appD2, config={"CACHE_SOURCE_CHECK": True})
    line(f"init_app(config=...) overrides app.config -> cache.source_check={c_init.source_check}")

line()
line("=" * 78)
line("E. Instance-method version components and scoped reset")
line("=" * 78)
appE, cacheE = new_cache()
with appE.app_context():

    class Adder:
        def __init__(self, v):
            self.v = v

        def __repr__(self):
            return f"Adder{self.v}"

        @cacheE.memoize(timeout=60)
        def add(self, b):
            return self.v + b

    a1, a2 = Adder(1), Adder(2)
    line(f"a1.add(3) = {a1.add(3)}; a2.add(3) = {a2.add(3)}")
    vk_func = cacheE._memvname("__main__.Adder.add")
    vk_i1 = cacheE._memvname("__main__.Adder.add.Adder1")
    vk_i2 = cacheE._memvname("__main__.Adder.add.Adder2")
    line(f"function version key exists: {cacheE.get(vk_func) is not None}")
    line(f"instance a1 version key    : {vk_i1} exists={cacheE.get(vk_i1) is not None}")
    line(f"instance a2 version key    : {vk_i2} exists={cacheE.get(vk_i2) is not None}")
    k_a1 = a1.add.make_cache_key(a1.add.uncached, a1, 3)
    line(f"a1 key suffix (func+inst version, 12 chars): {k_a1[-12:]!r}")

    cacheE.delete_memoized(a1.add)  # bound method -> rotate a1 instance component only
    line("-- after cache.delete_memoized(a1.add) --")
    line(f"a1 instance version changed: {cacheE.get(vk_i1) is not None}")
    r_a1 = a1.add(3)
    r_a2 = a2.add(3)
    line(f"a1.add(3) recomputed (result still {r_a1}); a2.add(3) cached result {r_a2}")

    line("-- delete_memoized_verhash on class-level wrapper deletes only last key --")
    cacheE.delete_memoized_verhash(Adder.add)
    line(f"function version key after verhash delete: {cacheE.get(vk_func)!r}")

line()
line("=" * 78)
line("F. Version-key TTL writing: timeout=0 initial vs refresh with entry timeout")
line("=" * 78)
import cachelib.simple

clock_now = [1_700_000_000.0]


def fake_time():
    return clock_now[0]


cachelib.simple.time = fake_time
appF, cacheF = new_cache()
with appF.app_context():

    @cacheF.memoize(timeout=60)
    def timed_f(p):
        return p.upper()

    vkF = cacheF._memvname(fc.function_namespace(timed_f.uncached)[0])
    timed_f("a")
    expires_v = cacheF.cache._cache[vkF][0]
    line(f"after first write, version key absolute expiry: {expires_v} (now={clock_now[0]}, ttl={expires_v - clock_now[0]})")
    clock_now[0] += 50
    timed_f("b")
    expires_v2 = cacheF.cache._cache[vkF][0]
    line(f"after late write at t=+50, version expiry refreshed to: {expires_v2} (ttl from now={expires_v2 - clock_now[0]})")
    clock_now[0] += 59  # t=109
    line(f"at t=109 version still present: {cacheF.get(vkF) is not None}")
    clock_now[0] += 2  # t=111
    line(f"at t=111 version present (expired at ~110): {cacheF.get(vkF) is not None}")

line()
line("PROBE DONE")
