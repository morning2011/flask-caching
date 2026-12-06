"""Empirical verification of cache-identity rules for the analysis report.

Each section prints the actual cache keys / backend state produced by
flask_caching 2.5.x so the markdown report can cite observed behavior rather
than just code reading.

All apps and routes are constructed before any request is sent: Flask refuses
new route registrations once an app has handled a request.
"""

import hashlib
import itertools
import sys
from pathlib import Path

# Make the in-repo package importable without relying on PYTHONPATH (we run
# with -I, which ignores it).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from flask import Flask
from werkzeug.datastructures import MultiDict

from flask_caching import Cache
from flask_caching.utils import query_args_as_pairs


def build_app():
    app = Flask(__name__)
    app.config["CACHE_TYPE"] = "SimpleCache"
    app.config["CACHE_DEFAULT_TIMEOUT"] = 0  # never expire, easier to inspect
    cache = Cache(app)
    return app, cache


def keys_in_backend(cache):
    return sorted(cache.cache._cache.keys())


counter = itertools.count()


def section(title):
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


# ---------------------------------------------------------------------------
# App 1: key shape, ordering, multi-value, path, empty query
# ---------------------------------------------------------------------------
app, cache = build_app()


@app.route("/works")
@cache.cached(query_string=False)
def works_qs_off():
    return str(next(counter))


@app.route("/search")
@cache.cached(query_string=True)
def search_qs_on():
    return str(next(counter))


@app.route("/a")
@cache.cached(query_string=True)
def view_a():
    return "a"


@app.route("/b")
@cache.cached(query_string=True)
def view_b():
    return "b"


# ---------------------------------------------------------------------------
# App 2: read vs delete identity
# ---------------------------------------------------------------------------
app2, cache2 = build_app()


@app2.route("/works")
@cache2.cached(query_string=True)
def view_works():
    return str(next(counter))


# ---------------------------------------------------------------------------
# App 3: delete scope and clear()
# ---------------------------------------------------------------------------
app3, cache3 = build_app()


@app3.route("/works")
@cache3.cached(query_string=True)
def works3():
    return str(next(counter))


# ---------------------------------------------------------------------------
# App 4: fixed key_prefix without %s -> path removed from identity
# ---------------------------------------------------------------------------
app4, cache4 = build_app()


@app4.route("/one")
@cache4.cached(query_string=True, key_prefix="fixed")
def one():
    return "one"


@app4.route("/two")
@cache4.cached(query_string=True, key_prefix="fixed")
def two():
    return "two"


# ---------------------------------------------------------------------------
# App 5: source_check
# ---------------------------------------------------------------------------
app5, cache5 = build_app()


@app5.route("/works")
@cache5.cached(query_string=True, source_check=False)
def works5():
    return "x"


@app5.route("/works2")
@cache5.cached(query_string=True, source_check=True)
def works5_src():
    return "x"


# ---------------------------------------------------------------------------
# App 6: memoize version swap
# ---------------------------------------------------------------------------
app6, cache6 = build_app()


@cache6.memoize()
def add(a, b):
    return a + b + next(counter)


# ---------------------------------------------------------------------------
# 1. Key shape: query_string=False vs query_string=True
# ---------------------------------------------------------------------------
section("1. Key shape")
tc = app.test_client()
tc.get("/works?limit=15&mock=true")
tc.get("/works?limit=99&mock=false")  # different query, qs off
print("query_string=False, two different query strings -> backend keys:")
for k in keys_in_backend(cache):
    print("   ", k)
assert len(keys_in_backend(cache)) == 1, "query_string=False ignores query args"

tc.get("/search?limit=15&mock=true")
print("\nquery_string=True -> backend keys:")
for k in keys_in_backend(cache):
    print("   ", k)

with app.test_request_context("/search?limit=15&mock=true"):
    print("\nmake_cache_key() in request context      :",
          search_qs_on.make_cache_key(use_request=True))


# ---------------------------------------------------------------------------
# 2. Parameter order is irrelevant (sorted tuples, same hash)
# ---------------------------------------------------------------------------
section("2. Parameter order invariance")
with app.test_request_context("/search?mock=true&offset=20&limit=15"):
    k1 = search_qs_on.make_cache_key(use_request=True)
with app.test_request_context("/search?limit=15&mock=true&offset=20"):
    k2 = search_qs_on.make_cache_key(use_request=True)
print("order A:", k1)
print("order B:", k2)
print("equal  :", k1 == k2)
assert k1 == k2


# ---------------------------------------------------------------------------
# 3. Repeated (multi-value) parameters
# ---------------------------------------------------------------------------
section("3. Repeated parameters")
with app.test_request_context("/search?user[]=123&user[]=124"):
    k_multi_a = search_qs_on.make_cache_key(use_request=True)
with app.test_request_context("/search?user[]=124&user[]=123"):
    k_multi_b = search_qs_on.make_cache_key(use_request=True)
with app.test_request_context("/search?user[]=125&user[]=124"):
    k_multi_c = search_qs_on.make_cache_key(use_request=True)
print("user[]=123&user[]=124 :", k_multi_a)
print("user[]=124&user[]=123 :", k_multi_b, "-> equal:", k_multi_a == k_multi_b)
print("user[]=125&user[]=124 :", k_multi_c, "-> equal:", k_multi_a == k_multi_c)
assert k_multi_a == k_multi_b
assert k_multi_a != k_multi_c

md = MultiDict([("user[]", "123"), ("user[]", "124")])
print("\nsorted (key, value) tuple fed to the hash:",
      tuple(sorted(md.items(multi=True))))

print("pairs from dict {'user[]': 124}         :",
      query_args_as_pairs({"user[]": 124}))
print("pairs from pair-list [('user[]','123'),('user[]','124')]:",
      query_args_as_pairs([("user[]", "123"), ("user[]", "124")]))


# ---------------------------------------------------------------------------
# 4. Path contribution to identity
# ---------------------------------------------------------------------------
section("4. Path contribution")
with app.test_request_context("/a?limit=15"):
    ka = view_a.make_cache_key(use_request=True)
with app.test_request_context("/b?limit=15"):
    kb = view_b.make_cache_key(use_request=True)
print("/a?limit=15 :", ka)
print("/b?limit=15 :", kb)
print("equal       :", ka == kb)
assert ka != kb
print("\nNote the shared suffix (query hash) with different 'view/<path>' prefixes.")

with app.test_request_context("/search?limit=15"):
    ks1 = search_qs_on.make_cache_key(use_request=True)
with app.test_request_context("/search/?limit=15"):
    ks2 = search_qs_on.make_cache_key(use_request=True)
print("\n/search  vs /search/  equal:", ks1 == ks2)


# ---------------------------------------------------------------------------
# 5. Manual key reconstruction: read key == delete key
# ---------------------------------------------------------------------------
section("5. Read-path key vs delete_cached key (identity consistency)")
tc2 = app2.test_client()
body1 = tc2.get("/works?mock=true&offset=20&limit=15").get_data(as_text=True)
body2 = tc2.get("/works?limit=15&mock=true&offset=20").get_data(as_text=True)
print("two differently ordered requests return same body:", body1 == body2)
assert body1 == body2
print("backend keys after reads:", keys_in_backend(cache2))

with app2.app_context():
    key_for_delete = view_works.make_cache_key(
        path="/works", query_args="limit=15&mock=true&offset=20"
    )
print("key rebuilt outside request with shuffled query args:", key_for_delete)
stored = keys_in_backend(cache2)[0]
print("stored key                                         :", stored)
print("exact string match                                 :", key_for_delete == stored)
assert key_for_delete == stored

with app2.app_context():
    deleted = cache2.delete_cached(
        view_works, "/works", "limit=15&mock=true&offset=20"
    )
print("delete_cached returned:", deleted)
print("backend keys after delete_cached:", keys_in_backend(cache2))
assert keys_in_backend(cache2) == []

body3 = tc2.get("/works?mock=true&offset=20&limit=15").get_data(as_text=True)
print("re-request after invalidation yields new body:", body3 != body1)
assert body3 != body1


# ---------------------------------------------------------------------------
# 6. Single-page delete only removes the exact identity
# ---------------------------------------------------------------------------
section("6. delete_cached scope is the exact (path, query) identity only")
tc3 = app3.test_client()
kept = tc3.get("/works?limit=15").get_data(as_text=True)
deleted_body = tc3.get("/works?limit=20").get_data(as_text=True)
print("keys before delete:", keys_in_backend(cache3))
with app3.app_context():
    cache3.delete_cached(works3, "/works", "limit=20")
print("keys after deleting only limit=20:", keys_in_backend(cache3))
assert tc3.get("/works?limit=15").get_data(as_text=True) == kept
assert tc3.get("/works?limit=20").get_data(as_text=True) != deleted_body
print("limit=15 entry survived, limit=20 entry was recomputed: OK")


# ---------------------------------------------------------------------------
# 7. No wildcard / group delete for one view; clear() wipes the whole backend
# ---------------------------------------------------------------------------
section("7. Whole-group invalidation via clear()")
with app3.app_context():
    n_before = len(keys_in_backend(cache3))
    cache3.clear()
    n_after = len(keys_in_backend(cache3))
print(f"keys before clear(): {n_before}, after clear(): {n_after}")
assert n_after == 0
print("clear() is backend-global: every view, every path, every query variant,")
print("and every non-view entry (memoize keys, template fragments) is removed.")


# ---------------------------------------------------------------------------
# 8. Empty query string identity
# ---------------------------------------------------------------------------
section("8. Empty / absent query string")
with app3.test_request_context("/works"):
    empty_in_request = works3.make_cache_key(use_request=True)
with app3.app_context():
    # Outside a request context query_args MUST be supplied (even "" works);
    # query_args=None falls through to request.args and raises RuntimeError.
    empty_str = works3.make_cache_key(path="/works", query_args="")
    empty_list = works3.make_cache_key(path="/works", query_args=[])
print("in-request, no query string :", empty_in_request)
print("manual, query_args=''       :", empty_str)
print("manual, query_args=[]       :", empty_list)
print("all equal                   :",
      empty_in_request == empty_str == empty_list)
assert empty_in_request == empty_str == empty_list

empty_tuple_hash = hashlib.sha256(str(()).encode()).hexdigest()
print("sha256('()') =", empty_tuple_hash)
print("key suffix matches empty-tuple hash:",
      empty_in_request.endswith(empty_tuple_hash))

try:
    with app3.app_context():
        works3.make_cache_key(path="/works", query_args=None)
except RuntimeError as exc:
    print("\nquery_args=None outside request context raises:",
          type(exc).__name__)


# ---------------------------------------------------------------------------
# 9. key_prefix without %s: path disappears from identity
# ---------------------------------------------------------------------------
section("9. key_prefix without %s removes the path from identity")
with app4.test_request_context("/one?limit=15"):
    k_one = one.make_cache_key(use_request=True)
with app4.test_request_context("/two?limit=15"):
    k_two = two.make_cache_key(use_request=True)
print("/one key:", k_one)
print("/two key:", k_two)
print("equal despite different paths:", k_one == k_two)
assert k_one == k_two
print("=> two distinct views collide on one cache entry when key_prefix has no %s")


# ---------------------------------------------------------------------------
# 10. source_check changes the suffix
# ---------------------------------------------------------------------------
section("10. source_check participation")
with app5.test_request_context("/works?limit=15"):
    k_no_src = works5.make_cache_key(use_request=True)
with app5.test_request_context("/works2?limit=15"):
    k_src = works5_src.make_cache_key(use_request=True)
print("source_check=False:", k_no_src)
print("source_check=True :", k_src)
print("equal             :", k_no_src == k_src)
assert k_no_src != k_src
print("=> source hash is folded into the same hexdigest; read and delete_cached")
print("   share the closure setting, so they stay consistent with each other,")
print("   but toggling source_check (or editing source with it enabled)")
print("   orphans previously stored entries.")


# ---------------------------------------------------------------------------
# 11. memoize group invalidation: version swap, old keys orphaned
# ---------------------------------------------------------------------------
section("11. memoize delete_memoized leaves orphaned keys (contrast)")
with app6.app_context():
    add(1, 2)
    add(3, 4)
    keys_before = keys_in_backend(cache6)
    print("keys after two memoize calls:", keys_before)
    cache6.delete_memoized(add)  # no args -> reset version hash
    keys_after = keys_in_backend(cache6)
    print("keys after delete_memoized(add) (no args):", keys_after)
    value_keys = [k for k in keys_before if not k.endswith("_memver")]
    print("old value keys still in backend:",
          all(k in keys_after for k in value_keys))
    add(1, 2)
    keys_final = keys_in_backend(cache6)
    print("keys after one new memoize call:", keys_final)
    print("=> old entries are unreachable but NOT deleted; only TTL reclaims them.")

print("\nALL CHECKS PASSED")
