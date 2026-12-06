"""Focused probe 2: identical-text redefinition under source_check, and
targeted-delete behavior across config/key-shape drift."""
import warnings

warnings.filterwarnings("ignore")

import hashlib

import flask
import flask_caching as fc


def make_cache():
    app = flask.Flask("p2")
    app.config.update(CACHE_TYPE="SimpleCache", CACHE_NO_NULL_WARNING=True)
    return app, fc.Cache(app)


print("== G. Three byte-identical redefinitions, source_check=True ==")
app, cache = make_cache()
state = {"n": 0}
with app.app_context():

    @cache.memoize(source_check=True)
    def dup(x):
        state["n"] += 1
        return f"v{state['n']}"

    w1 = dup
    r1 = w1(1)
    k1 = w1.make_cache_key(w1.uncached, 1)

    @cache.memoize(source_check=True)
    def dup(x):
        state["n"] += 1
        return f"v{state['n']}"

    w2 = dup
    r2 = w2(1)
    k2 = w2.make_cache_key(w2.uncached, 1)

    @cache.memoize(source_check=True)
    def dup(x):
        state["n"] += 1
        return f"v{state['n']}"

    w3 = dup
    r3 = w3(1)
    k3 = w3.make_cache_key(w3.uncached, 1)

    print(f"keys equal across all three: {k1 == k2 == k3}")
    print(f"results: {r1!r}, {r2!r}, {r3!r}")
    print(f"bodies executed: {state['n']} (expect 1 => all replacements share entry)")
    print(f"key sample: {k1}")

    # Rotate version from the latest wrapper; all three generations' suffix moves.
    cache.delete_memoized(w3)
    k4 = w3.make_cache_key(w3.uncached, 1)
    r4 = w3(1)
    print(f"after version rotation key changed: {k4 != k1}; result {r4!r}; bodies={state['n']}")
    print(f"old key {k1} still in backend: {k1 in cache.cache._cache}")
    print(f"new key {k4} in backend: {k4 in cache.cache._cache}")

print()
print("== H. Targeted delete with drifted key shape (md5 era vs sha era) ==")
appH = flask.Flask("pH")
appH.config.update(CACHE_TYPE="SimpleCache", CACHE_NO_NULL_WARNING=True)
c_md5 = fc.Cache(appH, config={"CACHE_HASH_METHOD": hashlib.md5})
c_sha = fc.Cache(appH, config={"CACHE_HASH_METHOD": hashlib.sha256})
shared = appH.extensions["cache"][c_md5]
appH.extensions["cache"][c_sha] = shared
with appH.app_context():

    @c_md5.memoize()
    def drift(x):
        return f"old-impl-{x}"

    drift(9)
    k_old = drift.make_cache_key(drift.uncached, 9)

    @c_sha.memoize()
    def drift(x):  # noqa: F811
        return f"new-impl-{x}"

    drift(9)
    k_new = drift.make_cache_key(drift.uncached, 9)
    print(f"old key: {k_old}")
    print(f"new key: {k_new}")
    print(f"both present before delete: {k_old in shared._cache}, {k_new in shared._cache}")

    # Operator deletes "the memoized function's" arg entry using the NEW wrapper.
    c_sha.delete_memoized(drift, 9)
    print(f"after c_sha.delete_memoized(drift, 9): old present={k_old in shared._cache}, "
          f"new present={k_new in shared._cache}")
    # The old-generation entry is untouched by a delete computed under the new shape.
    print(f"exact old value still retrievable: {c_md5.get(k_old)!r}")

print()
print("== I. delete_memoized_verhash then call: new version minted, orphans remain ==")
appI, cI = make_cache()
with appI.app_context():
    @cI.memoize(timeout=60)
    def orphan(x):
        return f"r-{x}"

    orphan(1)
    orphan(2)
    ns = fc.function_namespace(orphan.uncached)[0]
    vk = cI._memvname(ns)
    before = set(cI.cache._cache.keys())
    cI.delete_memoized_verhash(orphan)
    print(f"version key deleted: {cI.get(vk) is None}")
    print(f"entry keys survive verhash delete: {sorted(before - {vk})}")
    orphan(1)
    after = set(cI.cache._cache.keys())
    print(f"keys after next call: {sorted(after)}")
    print(f"old entry keys still orphaned in backend: {sorted((before - {vk}) & after) == sorted(before - {vk})}")

print()
print("PROBE2 DONE")
