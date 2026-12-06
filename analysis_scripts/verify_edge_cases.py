"""Additional edge cases: percent-encoding, value typing, subset mismatch."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from flask import Flask
from flask_caching import Cache
from flask_caching.utils import query_args_as_pairs

app = Flask(__name__)
app.config["CACHE_TYPE"] = "SimpleCache"
app.config["CACHE_DEFAULT_TIMEOUT"] = 0
cache = Cache(app)


@app.route("/works")
@cache.cached(query_string=True)
def works():
    return "ok"


print("=" * 78)
print("A. Percent-encoding: parsed before hashing, so encoding is normalized")
print("=" * 78)
with app.test_request_context("/works?q=a%20b"):
    k_encoded = works.make_cache_key(use_request=True)
with app.test_request_context("/works?q=a+b"):
    k_plus = works.make_cache_key(use_request=True)
print("?q=a%20b ->", k_encoded)
print("?q=a+b   ->", k_plus)
print("equal    :", k_encoded == k_plus)
with app.app_context():
    k_manual = works.make_cache_key(path="/works", query_args="q=a b")
print("manual 'q=a b' (raw space, value str()-ed) ->", k_manual)
print("matches request key:", k_manual == k_encoded)

print()
print("=" * 78)
print("B. Values are stringified; 15 and '15' collide")
print("=" * 78)
with app.app_context():
    k_int = works.make_cache_key(path="/works", query_args={"limit": 15})
    k_str = works.make_cache_key(path="/works", query_args={"limit": "15"})
print("dict {'limit': 15}  ->", k_int)
print("dict {'limit':'15'} ->", k_str)
print("equal              :", k_int == k_str)

print()
print("=" * 78)
print("C. Subset/superset mismatch: every pair participates in the hash")
print("=" * 78)
with app.app_context():
    k_two = works.make_cache_key(
        path="/works", query_args="limit=15&mock=true"
    )
    k_one = works.make_cache_key(path="/works", query_args="limit=15")
print("limit=15&mock=true ->", k_two)
print("limit=15           ->", k_one)
print("equal             :", k_two == k_one)
assert k_two != k_one

print()
print("=" * 78)
print("D. delete_cached with a wrong subset cannot hit the stored key")
print("=" * 78)
tc = app.test_client()
tc.get("/works?limit=15&mock=true")
stored = sorted(cache.cache._cache.keys())
print("stored keys:", stored)
with app.app_context():
    ok = cache.delete_cached(works, "/works", "limit=15")  # missing mock=true
print("delete_cached with incomplete query_args returned:", ok)
remaining = sorted(cache.cache._cache.keys())
print("remaining keys:", remaining)
print("stored entry survived the mismatched invalidation:", remaining == stored)
assert remaining == stored

print()
print("=" * 78)
print("E. query_args_as_pairs normalization details")
print("=" * 78)
print("string '?a=1&b=2' :", query_args_as_pairs("?a=1&b=2"))
print("string 'a=&b=2' (blank value kept):", query_args_as_pairs("a=&b=2"))
print("MultiDict repeated:",
      query_args_as_pairs(
          __import__("werkzeug.datastructures", fromlist=["MultiDict"]).MultiDict(
              [("u", "1"), ("u", "2")]
          )
      ))

print("\nALL EDGE-CASE CHECKS PASSED")
