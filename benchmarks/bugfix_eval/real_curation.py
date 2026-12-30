"""真实仓库题的人工校对（参照 SWE-bench Verified）。

自动挑题拿到的问题描述有三类毛病，在这里修正，原文仍保留在 real_tasks.json 的 issue 字段：
- 用的是 PR 描述，直接写了怎么改 → 改写成只讲现象和期望；
- 引用的编号与这次提交修的不是同一个问题 → 按隐藏测试实际检查的行为重写；
- 隐藏测试检查的是实现细节（某个正则的原文），描述里无法合理推出 → 剔除。
改写只描述用户能观察到的现象、复现方法和期望结果，不提示改哪个文件、哪一行。
"""

from __future__ import annotations

DROP = {
    # tests/test_pattern.py 断言生成的正则原文，问题描述推不出来
    "real-parse-bcbb869",
    # 隐藏测试还检查了与 issue 无关的 simple 格式输出，问题描述推不出来（第一轮评测后发现）
    "real-tabulate-8014ec6",
}

# 第一轮评测后发现：以下题的隐藏测试要求了 issue 原文没说的具体行为，在原文后补上期望（参照 SWE-bench Verified）
APPEND = {
    "real-toolz-5a7e078": "\n\nExpected: when the sequence's `__len__` does not match the number of items it actually yields "
    "(too long or too short), `partition_all` should raise `LookupError` instead of yielding padding values.",
    "real-parse-ffad578": "\n\nExpected: the uppercase format types `X`, `E` and `G` are accepted and behave like `x`, `e` and `g`, "
    "so that the output of `str.format()` with them round-trips back through `parse`.",
    "real-tabulate-e6a24aa": "\n\nExpected: in the `pipe` and `github` formats a `|` inside a cell is escaped as `\\|`.",
}

ISSUES = {
    "real-sqlparse-da67ac1": """Grouping limits fail silently instead of raising an error

sqlparse has DoS protection limits for grouping (`MAX_GROUPING_DEPTH` and `MAX_GROUPING_TOKENS`). When a statement exceeds them, parsing just stops grouping and returns partially grouped output, so callers have no way to know the result is incomplete.

Repro:
```python
import sqlparse
sql = "SELECT * FROM t WHERE (a, b) IN (" + ", ".join(f"({i}, {i})" for i in range(5000)) + ")"
sqlparse.format(sql, reindent=True, keyword_case="upper")   # returns quietly
```

Expected: exceeding a limit raises `sqlparse.exceptions.SQLParseError`. The message should start with `Maximum grouping depth exceeded` for the depth limit and with `Maximum number of tokens exceeded` for the token limit.""",
    "real-boltons-73838fc": """SpooledStringIO.readline(0) returns the whole line

`io.StringIO().readline(0)` returns `''`, but `boltons.ioutils.SpooledStringIO.readline(0)` returns the entire next line and moves the position.

```python
from boltons import ioutils
f = ioutils.SpooledStringIO()
f.write("a\\nb")
f.seek(0)
f.readline(0)   # 'a\\n', expected ''
f.tell()        # expected 0
```
Same after `f.rollover()`. A following `readline()` should still return `'a\\n'`.""",
    "real-boltons-8a49b74": """OrderedMultiDict.update_extend() loses values when extending with itself

Extending an OMD with another multidict appends every value, but extending it with itself only appends the latest value of each key. `QueryParamDict` has the same problem.

```python
from boltons.dictutils import OMD
omd = OMD([('a', 1), ('b', 2), ('a', 3)])
items = omd.items(multi=True)
omd.update_extend(omd)
omd.items(multi=True)   # expected items + items, in the same order
```""",
    "real-toolz-d2eba03": """interpose() fails on an empty sequence

```python
from toolz import interpose
list(interpose('a', []))   # raises instead of returning []
```
Expected `[]`. Non-empty input should behave as before, e.g. `list(interpose('a', [1, 2, 3])) == [1, 'a', 2, 'a', 3]`.""",
    "real-more-itertools-1f0053e": """running_mean(maxlen=1) loses values through cancellation and overflow

```python
from more_itertools import running_mean
print(list(running_mean([1e16, 1.0, 2.0], maxlen=1)))
```
Actual: `[1e16, 0.0, 1.0]`
Expected: `[1e16, 1.0, 2.0]` — with a window of one value, each mean is just that value.""",
    "real-more-itertools-71e070b": """all_unique ignores a key function that is falsey

If the `key` callable passed to `all_unique` happens to be falsey (for example an object that defines `__bool__` returning False and `__call__`), it is silently ignored and items are compared without the key.

```python
import more_itertools as mi
class CaseFold:
    def __bool__(self): return False
    def __call__(self, x): return x.lower()
mi.all_unique(['A', 'B', 'C', 'b'], CaseFold())   # True, expected False ('B' and 'b' collide)
```""",
    "real-tomli-e1fdb94": """Parsing slows down quadratically with the number of dotted key parts

A document whose key has a huge number of dotted parts (`a.a.a. ... .a = 1`, ~10 000 parts) takes a very long time to parse, so untrusted input can tie up the parser.

Expected: the number of parts in a key is limited the same way inline nesting already is. Keys with up to `sys.getrecursionlimit() - 2` parts must still parse. A key with more parts than allowed (e.g. `sys.getrecursionlimit() + 2`) should raise `RecursionError` with a message like `TOML key has more than the allowed 1000 parts`.""",
    "real-tomli-9eb2125": """Support TOML 1.1: seconds are optional in Date-Time and Time values

TOML 1.1 makes the seconds part optional. tomli currently rejects these documents:
```python
import tomli
tomli.loads("dt = 2025-04-18T20:05")   # should be datetime(2025, 4, 18, 20, 5)
tomli.loads("t = 00:00")               # should be time(0, 0)
```
Values with seconds (and fractional seconds) must keep working.""",
    "real-tomli-12314bd": """Support TOML 1.1: \\xHH escape in basic strings

TOML 1.1 adds the `\\xHH` escape (two hex digits, either case) to basic strings. tomli rejects it:
```python
import tomli
tomli.loads('a = "\\\\x4a"')   # should give {'a': 'J'}
tomli.loads('b = "\\\\x09"')   # should give {'b': '\\t'}
```
It should work in single-line and multi-line basic strings, but not in literal strings.""",
    "real-parse-4f76a3e":"""Fields after a datetime format containing %z are shifted

With a strftime-style field that contains `%z`, every positional field after it returns the wrong value:
```python
>>> from parse import parse
>>> r = parse("{:%Y-%m-%d %H:%M:%S%z}|{}", "2020-03-04 05:06:07+0200|abc")
>>> r[1]
'00'          # expected 'abc'
```""",
}


def apply(tasks: list[dict]) -> list[dict]:
    out = []
    for d in tasks:
        if d["id"] in DROP:
            continue
        if d["id"] in ISSUES:
            d = {**d, "issue": ISSUES[d["id"]], "issue_curated": True}
        if d["id"] in APPEND:
            d = {**d, "issue": d["issue"] + APPEND[d["id"]], "issue_curated": True}
        out.append(d)
    return out
