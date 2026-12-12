"""Sandbox correctness, escape attempts, and resource limits."""

import unittest

from teleport.dataset import freeze_rows, generate_rows
from teleport.sandbox import Limits, SandboxError, run_function

ROWS = generate_rows(1000)
FROZEN = freeze_rows(ROWS)


def run(source, args=None, limits=None, rows=None):
    return run_function(source, FROZEN if rows is None else rows, args, limits)


class CorrectnessTests(unittest.TestCase):
    def test_filter_and_count(self):
        result = run(
            "def f(rows, region):\n"
            "    return sum(1 for r in rows if r['region'] == region)",
            {"region": "north"},
        )
        expected = sum(1 for r in ROWS if r["region"] == "north")
        self.assertEqual(result.value, expected)
        self.assertGreater(result.steps, 0)

    def test_group_by_sum(self):
        result = run(
            "def f(rows):\n"
            "    totals = {}\n"
            "    for r in rows:\n"
            "        totals[r['region']] = totals.get(r['region'], 0) "
            "+ r['units'] * r['price_cents']\n"
            "    return totals"
        )
        expected = {}
        for r in ROWS:
            expected[r["region"]] = (
                expected.get(r["region"], 0) + r["units"] * r["price_cents"]
            )
        self.assertEqual(result.value, expected)

    def test_top_k(self):
        result = run(
            "def f(rows, k):\n"
            "    ranked = sorted(rows, key=lambda r: r['units'] * r['price_cents'],"
            " reverse=True)\n"
            "    return [r['id'] for r in ranked[:k]]",
            {"k": 5},
        )
        expected = [
            r["id"]
            for r in sorted(
                ROWS, key=lambda r: r["units"] * r["price_cents"], reverse=True
            )[:5]
        ]
        self.assertEqual(result.value, expected)

    def test_percentile_aggregate(self):
        result = run(
            "def f(rows):\n"
            "    vals = sorted(r['units'] for r in rows)\n"
            "    return vals[int(len(vals) * 0.95)]"
        )
        vals = sorted(r["units"] for r in ROWS)
        self.assertEqual(result.value, vals[int(len(vals) * 0.95)])

    def test_args_defaults_and_keywords(self):
        result = run(
            "def f(rows, region='south', minimum=10):\n"
            "    return sum(1 for r in rows"
            " if r['region'] == region and r['units'] >= minimum)",
            {"minimum": 40},
        )
        expected = sum(
            1 for r in ROWS if r["region"] == "south" and r["units"] >= 40
        )
        self.assertEqual(result.value, expected)

    def test_nested_function_and_recursion(self):
        result = run(
            "def f(rows):\n"
            "    def fib(n):\n"
            "        if n < 2:\n"
            "            return n\n"
            "        return fib(n - 1) + fib(n - 2)\n"
            "    return fib(15)"
        )
        self.assertEqual(result.value, 610)

    def test_top_level_function_can_recurse(self):
        result = run(
            "def f(rows, n=5):\n"
            "    if n == 0:\n"
            "        return 1\n"
            "    return n * f(rows, n - 1)"
        )
        self.assertEqual(result.value, 120)

    def test_closure_reads_outer_scope(self):
        result = run(
            "def f(rows, threshold):\n"
            "    def big(r):\n"
            "        return r['units'] > threshold\n"
            "    return sum(1 for r in rows if big(r))",
            {"threshold": 45},
        )
        self.assertEqual(
            result.value, sum(1 for r in ROWS if r["units"] > 45)
        )

    def test_while_break_continue_for_else(self):
        result = run(
            "def f(rows):\n"
            "    total = 0\n"
            "    i = 0\n"
            "    while i < len(rows):\n"
            "        i += 1\n"
            "        if i % 2 == 0:\n"
            "            continue\n"
            "        total += 1\n"
            "        if total >= 10:\n"
            "            break\n"
            "    else:\n"
            "        total = -1\n"
            "    for r in rows:\n"
            "        if r['units'] > 1000:\n"
            "            break\n"
            "    else:\n"
            "        total += 100\n"
            "    return total"
        )
        self.assertEqual(result.value, 110)

    def test_comprehensions_and_displays(self):
        result = run(
            "def f(rows):\n"
            "    regions = {r['region'] for r in rows}\n"
            "    counts = {region: 0 for region in regions}\n"
            "    pairs = [(i, i * i) for i in range(4)]\n"
            "    return [sorted(regions), sorted(counts.keys()), pairs]"
        )
        self.assertEqual(
            result.value,
            [
                ["central", "east", "north", "south", "west"],
                ["central", "east", "north", "south", "west"],
                [[0, 0], [1, 1], [2, 4], [3, 9]],
            ],
        )

    def test_string_and_dict_methods(self):
        result = run(
            "def f(rows):\n"
            "    r = rows[0]\n"
            "    label = '  ' + r['region'].upper() + ' '\n"
            "    parts = 'a,b,c'.split(',')\n"
            "    return [label.strip(), label.strip().lower(), parts,"
            " r.get('missing', 'none'), sorted(r.keys()),"
            " r['product'].startswith(r['product'][:2])]"
        )
        first = ROWS[0]
        self.assertEqual(
            result.value,
            [
                first["region"].upper(),
                first["region"],
                ["a", "b", "c"],
                "none",
                sorted(first.keys()),
                True,
            ],
        )

    def test_builtins(self):
        result = run(
            "def f(rows):\n"
            "    vals = [3, 1, 2]\n"
            "    return [len(vals), sum(vals, 10), min(vals), max(vals),"
            " sorted(vals, reverse=True), abs(-5), round(2.567, 2),"
            " int('42'), float('1.5'), str(7), bool(0), list('ab'),"
            " dict([('a', 1)]), sorted(set([1, 1, 2])), tuple([1, 2]),"
            " list(range(1, 6, 2)), list(enumerate('xy', 5)),"
            " list(zip([1, 2], 'ab')), min([], default='empty'),"
            " max(rows, key=lambda r: r['units'])['units']]"
        )
        self.assertEqual(
            result.value,
            [
                3, 16, 1, 3, [3, 2, 1], 5, 2.57, 42, 1.5, "7", False,
                ["a", "b"], {"a": 1}, [1, 2], [1, 2], [1, 3, 5],
                [[5, "x"], [6, "y"]], [[1, "a"], [2, "b"]], "empty",
                max(r["units"] for r in ROWS),
            ],
        )

    def test_operators_and_control_flow(self):
        result = run(
            "def f(rows):\n"
            "    x = 17\n"
            "    a, b = x // 5, x % 5\n"
            "    label = 'big' if x > 10 else 'small'\n"
            "    ok = 1 < x < 100 and x not in [1, 2] or False\n"
            "    safe = False and (1 // 0 == 0)\n"
            "    vals = [1, 2, 3, 4]\n"
            "    vals += [5]\n"
            "    vals[0] = 9\n"
            "    return [a, b, label, ok, safe, vals, vals[1:3], vals[-1],"
            " 2 ** 10, ~0, not False, -x, x / 2]"
        )
        self.assertEqual(
            result.value,
            [3, 2, "big", True, False, [9, 2, 3, 4, 5], [2, 3], 5,
             1024, -1, True, -17, 8.5],
        )

    def test_list_append_and_local_mutation(self):
        result = run(
            "def f(rows):\n"
            "    out = []\n"
            "    seen = {}\n"
            "    for r in rows:\n"
            "        if r['region'] not in seen:\n"
            "            seen[r['region']] = True\n"
            "            out.append(r['region'])\n"
            "    return sorted(out)"
        )
        self.assertEqual(
            result.value, ["central", "east", "north", "south", "west"]
        )

    def test_result_conversion(self):
        result = run(
            "def f(rows):\n"
            "    return {'tuple': (1, 2), 'set': {3, 1}, 7: 'int key'}"
        )
        self.assertEqual(
            result.value, {"tuple": [1, 2], "set": [1, 3], "7": "int key"}
        )

    def test_returning_a_row_copies_it(self):
        result = run("def f(rows):\n    return rows[0]")
        self.assertEqual(result.value, ROWS[0])
        result.value["units"] = -1
        self.assertNotEqual(ROWS[0]["units"], -1)

    def test_builtin_as_key_and_value(self):
        result = run(
            "def f(rows):\n"
            "    size = len\n"
            "    return [sorted(['bbb', 'a', 'cc'], key=len), size(rows),"
            " size is len]"
        )
        self.assertEqual(result.value, [["a", "cc", "bbb"], 1000, True])

    def test_args_are_copied(self):
        args = {"vals": [1, 2, 3]}
        result = run(
            "def f(rows, vals):\n    vals.append(99)\n    return vals", args
        )
        self.assertEqual(result.value, [1, 2, 3, 99])
        self.assertEqual(args, {"vals": [1, 2, 3]})

    def test_plain_rows_input(self):
        result = run(
            "def f(rows):\n    return sum(r['units'] for r in rows)",
            rows=[{"units": 2}, {"units": 3}],
        )
        self.assertEqual(result.value, 5)


class EscapeTests(unittest.TestCase):
    def assert_rejected(self, source, code=None):
        with self.assertRaises(SandboxError) as caught:
            run(source)
        if code is not None:
            self.assertEqual(caught.exception.code, code, source)
        return caught.exception

    def test_imports_and_dangerous_builtins(self):
        for source in [
            "def f(rows):\n    import os\n    return 1",
            "def f(rows):\n    from os import path\n    return 1",
            "def f(rows):\n    return __import__('os')",
            "def f(rows):\n    return open('/etc/passwd')",
            "def f(rows):\n    return eval('1 + 1')",
            "def f(rows):\n    return exec('x = 1')",
            "def f(rows):\n    return compile('1', 'x', 'eval')",
            "def f(rows):\n    return print(rows)",
            "def f(rows):\n    return globals()",
            "def f(rows):\n    return locals()",
            "def f(rows):\n    return vars(rows)",
            "def f(rows):\n    return getattr(rows, 'append')",
            "def f(rows):\n    return type(rows)",
            "def f(rows):\n    return isinstance(rows, list)",
            "def f(rows):\n    return id(rows)",
            "def f(rows):\n    return input()",
            "def f(rows):\n    return breakpoint()",
            "def f(rows):\n    return reversed(rows)",
            "def f(rows):\n    return any([True])",
        ]:
            with self.subTest(source=source):
                self.assert_rejected(source)

    def test_attribute_and_dunder_escapes(self):
        for source in [
            "def f(rows):\n    return rows.__class__",
            "def f(rows):\n    return ().__class__.__base__.__subclasses__()",
            "def f(rows):\n    return rows[0].__dict__",
            "def f(rows):\n    x = rows.append\n    return 1",
            "def f(rows):\n    return rows.clear()",
            "def f(rows):\n    return rows[0].pop('region')",
            "def f(rows):\n    return ','.join(['a', 'b'])",
            "def f(rows):\n    return rows.get('region')",
            "def f(rows):\n    d = {}\n    return d.append(1)",
            "def f(rows):\n    __secret__ = 1\n    return __secret__",
            "def __f__(rows):\n    return 1",
        ]:
            with self.subTest(source=source):
                self.assert_rejected(source)

    def test_forbidden_constructs(self):
        for source in [
            "def f(rows):\n    global x\n    return 1",
            "def f(rows):\n    def g():\n        nonlocal x\n    return 1",
            "def f(rows):\n    class C:\n        pass\n    return 1",
            "def f(rows):\n    try:\n        return 1\n    except Exception:\n        return 2",
            "def f(rows):\n    with rows:\n        return 1",
            "def f(rows):\n    yield 1",
            "def f(rows):\n    return f'{rows}'",
            "def f(rows):\n    def g(a):\n        return a\n    return g(*[1])",
            "def f(rows):\n    def g(a=1):\n        return a\n    return g(**{'a': 2})",
            "def f(rows, *args):\n    return 1",
            "def f(rows, **kwargs):\n    return 1",
            "def f(rows):\n    del rows[0]\n    return 1",
            "def f(rows):\n    assert rows\n    return 1",
            "def f(rows):\n    return [x async for x in rows]",
        ]:
            with self.subTest(source=source):
                self.assert_rejected(source)

    def test_dataset_is_read_only(self):
        for source in [
            "def f(rows):\n    rows.append({})\n    return 1",
            "def f(rows):\n    rows[0]['units'] = 0\n    return 1",
            "def f(rows):\n    rows[0] = {}\n    return 1",
            "def f(rows):\n    for r in rows:\n        r['units'] += 1\n    return 1",
            "def f(rows):\n    rows += [{}]\n    return 1",
        ]:
            with self.subTest(source=source):
                self.assert_rejected(source, "forbidden_mutation")
        # Dataset untouched after all attempts.
        self.assertEqual(len(FROZEN), 1000)
        self.assertEqual(FROZEN[0]["units"], ROWS[0]["units"])

    def test_copying_a_row_allows_mutation(self):
        result = run(
            "def f(rows):\n"
            "    r = dict(rows[0])\n"
            "    r['units'] = 999\n"
            "    return r['units']"
        )
        self.assertEqual(result.value, 999)
        self.assertNotEqual(FROZEN[0]["units"], 999)

    def test_undefined_names(self):
        self.assert_rejected(
            "def f(rows):\n    return missing_name", "undefined_name"
        )
        self.assert_rejected(
            "def f(rows):\n    return rows + missing", "undefined_name"
        )


class LimitTests(unittest.TestCase):
    def assert_code(self, source, code, args=None, limits=None):
        with self.assertRaises(SandboxError) as caught:
            run(source, args, limits)
        self.assertEqual(caught.exception.code, code)

    def test_step_limit(self):
        self.assert_code(
            "def f(rows):\n    while True:\n        pass",
            "step_limit_exceeded",
            limits=Limits(step_budget=10_000, deadline_seconds=30),
        )

    def test_deadline(self):
        self.assert_code(
            "def f(rows):\n    x = 0\n    while True:\n        x += 1",
            "deadline_exceeded",
            limits=Limits(step_budget=10**9, deadline_seconds=0.05),
        )

    def test_result_too_large(self):
        self.assert_code(
            "def f(rows):\n    return list(range(100000))",
            "result_too_large",
            limits=Limits(result_bytes=1024),
        )

    def test_source_too_large(self):
        source = "def f(rows):\n    return 1\n# " + "x" * 70_000
        self.assert_code(source, "source_too_large")
        self.assert_code(
            "def f(rows):\n    return 1",
            "source_too_large",
            limits=Limits(source_bytes=10),
        )

    def test_recursion_depth(self):
        self.assert_code(
            "def f(rows):\n    return f(rows)",
            "recursion_depth_exceeded",
            limits=Limits(max_depth=10, deadline_seconds=30),
        )
        self.assert_code(
            "def f(rows):\n"
            "    def g(n):\n"
            "        return g(n + 1)\n"
            "    return g(0)",
            "recursion_depth_exceeded",
            limits=Limits(max_depth=10, deadline_seconds=30),
        )

    def test_huge_allocations_rejected(self):
        for source in [
            "def f(rows):\n    return [0] * 1000000000",
            "def f(rows):\n    return 'a' * 1000000000",
            "def f(rows):\n    return 2 ** 100000",
            "def f(rows):\n    return list(range(1000000000))",
            "def f(rows):\n    return 1 << 100000",
        ]:
            with self.subTest(source=source):
                with self.assertRaises(SandboxError) as caught:
                    run(source)
                self.assertEqual(caught.exception.code, "value_too_large")

    def test_integer_growth_capped(self):
        self.assert_code(
            "def f(rows):\n"
            "    x = 2\n"
            "    while True:\n"
            "        x = x * x",
            "value_too_large",
            limits=Limits(deadline_seconds=30),
        )

    def test_invalid_source_shapes(self):
        self.assert_code("x = 1", "invalid_function")
        self.assert_code(
            "def f(rows):\n    return 1\ndef g(rows):\n    return 2",
            "invalid_function",
        )
        self.assert_code("def f():\n    return 1", "invalid_function")
        self.assert_code("def f(rows)\n    return 1", "syntax_error")
        self.assert_code("", "invalid_function")

    def test_argument_errors(self):
        self.assert_code(
            "def f(rows, region):\n    return region",
            "runtime_error",
        )
        self.assert_code(
            "def f(rows):\n    return 1",
            "unknown_arg",
            args={"region": "north"},
        )

    def test_runtime_errors(self):
        self.assert_code("def f(rows):\n    return 1 // 0", "runtime_error")
        self.assert_code(
            "def f(rows):\n    return rows[0]['nope']", "runtime_error"
        )
        self.assert_code(
            "def f(rows):\n    return rows[100000]", "runtime_error"
        )
        self.assert_code(
            "def f(rows):\n    return 'a' + 1", "runtime_error"
        )

    def test_non_json_results_rejected(self):
        self.assert_code(
            "def f(rows):\n    return len", "invalid_result"
        )
        self.assert_code(
            "def f(rows):\n    return lambda x: x", "invalid_result"
        )
        self.assert_code(
            "def f(rows):\n    return range(3)", "invalid_result"
        )
        self.assert_code(
            "def f(rows):\n    x = []\n    x.append(x)\n    return x",
            "invalid_result",
        )
        self.assert_code(
            "def f(rows):\n    return float('inf')", "invalid_result"
        )

    def test_limits_from_dict_clamps(self):
        limits = Limits.from_dict(
            {"step_budget": 10**12, "deadline_seconds": 999, "max_depth": 5}
        )
        self.assertEqual(limits.step_budget, Limits().step_budget)
        self.assertEqual(limits.deadline_seconds, Limits().deadline_seconds)
        self.assertEqual(limits.max_depth, 5)
        self.assertEqual(Limits.from_dict(None), Limits())
        with self.assertRaises(SandboxError):
            Limits.from_dict({"bogus": 1})
        with self.assertRaises(SandboxError):
            Limits.from_dict({"step_budget": "many"})
        with self.assertRaises(SandboxError):
            Limits.from_dict({"step_budget": -1})


if __name__ == "__main__":
    unittest.main()
