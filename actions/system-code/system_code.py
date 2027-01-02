#!/usr/bin/env python3
"""Find the crates in which a change touches code that compiles for another system and never for Linux.

Such code is a token under a `cfg` that is false for x86-64 Linux and can be true for the system: in an
item, statement, field or arm with the attribute, in a block or file with the inner attribute, or in a
file that only such a `mod`, `#[path]` or `include!` loads. A condition that depends on a feature or on
`test` can be true everywhere, so `any(windows, test)` is not such code. The dependency tables of a
`[target.'cfg(...)']` with such a condition count too. Lines that the change removes are looked up in the
base commit. A place where only comments or spaces change does not count.

The command enables the features that the conditions of the changed code name, and the
`required-features` of its target.

A build script and a proc macro compile for the runner. When a system is checked on a Linux runner, they
are left out. These changes are not found either: a file in a workspace below the top one, an included file
whose name does not end in `.rs`, and a manifest that names another file as a target or changes only
features. The command is one run with all of the features, so code under a `not(feature = "...")` of one
of them is not compiled. The features that an earlier branch of a `cfg_if!` or `cfg_select!` or a
dependency needs are not enabled.

Writes to $GITHUB_OUTPUT: `matrix`, a JSON array with the `system` and `runner` of each system that has
such a change, and `command`, the cargo command that checks the crates when one system is asked for, or
nothing.

Usage: system_code.py --systems "windows macos" --base REV [--directory DIR]
"""
import argparse
from bisect import bisect_left, bisect_right
from collections import namedtuple
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "unreached-rs"))
import unreached_rs as rust  # noqa: E402


def target(triple, families, **values):
    return {"triple": triple, "flags": families, "values": {f"target_{k}": {v} for k, v in values.items()}
            | {"target_family": families}}


LINUX = target("x86_64-unknown-linux-gnu", {"unix"}, os="linux", env="gnu", arch="x86_64", vendor="unknown",
               pointer_width="64", endian="little")
# `cross`: the runner is another system, so build scripts and proc macros do not compile for the target.
SYSTEMS = {
    "windows": {"runner": "ubuntu-24.04", "cross": True,
                "target": target("x86_64-pc-windows-msvc", {"windows"}, os="windows", env="msvc", arch="x86_64",
                                 vendor="pc", pointer_width="64", endian="little")},
    "macos": {"runner": "macos-15", "cross": False,
              "target": target("aarch64-apple-darwin", {"unix"}, os="macos", env="", arch="aarch64",
                               vendor="apple", pointer_width="64", endian="little")},
}
OPEN, CLOSE = {"(": ")", "[": "]", "{": "}"}, {")", "]", "}"}
PUNCT = frozenset("=<>!~+-*/%^&|@.,;:#$?")
# What can follow a block inside a value, beside `as` and what never starts something else.
OPERATORS = frozenset("+-*/%^&<!([")
# Items that hold commas outside brackets, as in `fn f<A, B>()`.
ITEMS = {"fn", "impl", "struct", "enum", "trait", "mod", "unsafe", "extern", "async", "const", "union"}
# First words of what ends with its block, so that an operator after the block starts something else.
BLOCKS = ITEMS | {"for", "if", "loop", "macro_rules", "match", "while"}
# Words that no value ends with.
NO_VALUE = {"as", "async", "break", "const", "dyn", "else", "for", "if", "impl", "in", "match", "move", "mut", "return",
            "static", "while", "yield"}


def both(values):
    return False if False in values else None if None in values else True


def predicate(toks, i, facts):
    """The value of the condition at token i for a target (None: it depends on something else), and the
    index after it."""
    name = toks[i][1]
    if toks[i + 1:i + 2] == [("p", "(")]:
        values, i = [], i + 2
        while toks[i] != ("p", ")"):
            if toks[i] == ("p", ","):
                i += 1
                continue
            value, i = predicate(toks, i, facts)
            values.append(value)
        inverse = {True: False, False: True, None: None}
        if name == "all":
            return both(values), i + 1
        if name == "any":
            return inverse[both([inverse[v] for v in values])], i + 1
        return inverse[values[0]] if name == "not" and len(values) == 1 else None, i + 1
    if toks[i + 1:i + 2] == [("p", "=")] and toks[i + 2] != ("p", ">"):  # `windows =>` starts an arm of cfg_select!
        known = facts["values"].get(name)
        return None if known is None else toks[i + 2][1] in known, i + 3
    if name in ("true", "false"):
        return name == "true", i + 1
    return name in facts["flags"] if name in ("unix", "windows") else None, i + 1


def excluded(table, facts):
    """Whether the `cfg(...)` of a dependency table is false for the target."""
    try:
        return predicate(table, 2, facts)[0] is False
    except (IndexError, RecursionError):
        return False  # Cargo rejects it on every system


def conditional(attr, facts):
    """Each `cfg_attr` in an attribute, also one inside another: the index of its first token, the index after its
    last one, the value of its condition for the target, and the features that the condition names."""
    close = closers(attr)
    for i, token in enumerate(attr):
        if token == ("i", "cfg_attr") and attr[i + 1:i + 2] == [("p", "(")]:
            try:
                value, end = predicate(attr, i + 2, facts)
            except (IndexError, RecursionError):
                continue  # rustc rejects it on every system
            yield i, close.get(i + 1, len(attr) - 1) + 1, value, named_features(attr[i + 2:end])


def applied(attr, facts):
    """Each attribute that an attribute can stand for on the target, its own or those in a `cfg_attr` whose
    condition is not false: its index in the tokens, and whether the target always has it."""
    queue = [(0, True)]
    while queue:
        i, always = queue.pop()
        if attr[i:i + 2] != [("i", "cfg_attr"), ("p", "(")]:
            yield i, always
            continue
        value, i = predicate(attr, i + 2, facts)
        always = always and value is not None
        depth = 0
        while value is not False and i < len(attr) and depth >= 0:
            if attr[i] == ("p", ",") and not depth:
                queue.append((i + 1, always))
            elif attr[i][0] == "p":
                depth += (attr[i][1] in OPEN) - (attr[i][1] in CLOSE)
            i += 1


def named_features(condition):
    """The features a condition names outside `not`."""
    found, inverted = set(), []
    for k, tok in enumerate(condition):
        if tok == ("p", "("):
            inverted.append(condition[k - 1:k] == [("i", "not")])
        elif tok == ("p", ")") and inverted:
            inverted.pop()
        elif tok == ("i", "feature") and condition[k + 1:k + 2] == [("p", "=")] and not sum(inverted) % 2:
            found |= {text for kind, text in condition[k + 2:k + 3] if kind == "s"}
    return found


def gate(attr, facts):
    """What an attribute does to its item on the target: the value of its `cfg` conditions, the features
    they name, and whether it always gives the path of a module."""
    values, features, path = [], set(), False
    try:
        for i, always in applied(attr, facts):
            if attr[i:i + 2] == [("i", "cfg"), ("p", "(")]:
                value, end = predicate(attr, i + 2, facts)
                # A `cfg` that the target can be without leaves the item there, also when it is false.
                if always:
                    values.append(value)
                if always or value is not False:
                    features |= named_features(attr[i + 2:end])
            elif attr[i:i + 2] == [("i", "path"), ("p", "=")]:
                path = path or always
    except (IndexError, RecursionError):
        return None, set(), False  # rustc rejects it on every system
    return both(values), features, path


def closers(toks):
    """{index of an opening bracket: index of its closing one}"""
    found, stack = {}, []
    for k, (kind, text) in enumerate(toks):
        if kind == "p" and text in OPEN:
            stack.append(k)
        elif kind == "p" and text in CLOSE and stack and OPEN[toks[stack[-1]][1]] == text:
            found[stack.pop()] = k
    return found


def item_end(toks, k, close):
    """The index after the item, statement, expression, field or arm that starts at token k."""
    n = len(toks)

    def punct(i):
        return toks[i][1] if 0 <= i < n and toks[i][0] == "p" else ""

    def guard_end(i):
        """The index of the `=>` after the guard of a match arm whose `if` is at i, or 0 when that `if` is
        an expression."""
        while i < n and punct(i) != ";" and punct(i) not in CLOSE:
            if punct(i) == "=" and punct(i + 1) == ">":
                return i
            i = close.get(i, i) + 1
        return 0

    def after_value(i):
        """Whether a value can end in front of the operator at i."""
        kind, text = toks[i - 1]
        if kind == "p":
            return text in CLOSE or text in (".", "?", toks[i][1]) or i - 1 == type_end
        return kind != "l" and not (kind == "i" and text in NO_VALUE)

    def opens_type(i):
        """Whether the `<` at i belongs to a path or a type, as in `<S as Trait<u8, u16>>::get()` and
        `x as *const Pair<u8, u16>`. Any other one compares or shifts the value in front of it."""
        if i == k or not after_value(i):
            return True
        i -= 1
        while i > k and toks[i][0] == "i" and toks[i][1] not in NO_VALUE:
            i -= 1
            if punct(i) != ":" or punct(i - 1) != ":":
                break
            i -= 2
        while i > k and (toks[i][0] == "l" or toks[i][1] in ("&", "*", "const", "dyn", "impl", "mut")):
            i -= 1
        return i > k and (toks[i] == ("i", "as") or punct(i) == ":" or punct(i - 1) + punct(i) == "->")

    def parameters_end(i):
        """The index of the `|` that ends the parameters of the closure whose `|` is at i, or i without one."""
        end = i + 1
        while end < n and punct(end) != "|" and punct(end) not in CLOSE:
            end = close.get(end, end) + 1
        return end if punct(end) == "|" else i

    def in_value(i):
        """Whether the block whose `{` is at i is a part of a value, as in `a: { 1 } + 2,` and `x = m! { } as u8;`,
        so that an operator after the block belongs to the value too. An item ends with its block, and so does a
        statement or the value of an arm that starts with a block or a loop, and a statement that calls a macro."""
        begin = body or first
        kind, text = toks[begin]
        call = i - 1 > begin == first and punct(i - 1) == "!" and not typed and all(
            kind == "i" or text == ":" for kind, text in toks[first:i - 1])
        return not (call or i == begin or kind == "l" or kind == "i" and text in BLOCKS)

    first = k
    if toks[k:k + 1] == [("i", "pub")]:
        first += 1
        if punct(first) == "(":
            first = close.get(first, n) + 1
    words = [text if kind == "i" else "" for kind, text in toks[first:first + 2]] + ["", ""]
    to_semicolon = words[0] in ("use", "static", "type", "let") or (
        words[0] == "const" and words[1] not in ("", "fn", "unsafe", "extern", "async"))
    typed = punct(first + 1) == ":" and punct(first + 2) != ":"  # `name: Type<A, B>,`
    angles = 0
    type_end = -1  # the last `>` that ends the arguments of a type, as in `x as Id<u8> | 2`
    body = 0  # where the value of a match arm starts, after its `=>`
    i = k
    while i < n:
        if toks[i] == ("i", "if") and i > first and not body:
            i = guard_end(i) or i
        text = punct(i)
        if text == "=" and punct(i + 1) == ">":
            body = body or i + 2
        if text in CLOSE:
            return i
        if text == ";":
            return i + 1
        if text == "," and not to_semicolon and words[0] not in ITEMS and not angles:
            return i + 1
        if text == "|" and i > k and not angles and not after_value(i):
            i = parameters_end(i)
        elif text == "<" and (typed or angles or opens_type(i)):
            angles += 1
        elif text == ">" and angles and punct(i - 1) not in ("-", "="):
            angles, type_end = angles - 1, i
        elif text in OPEN:
            before, start = punct(i - 1), i
            i = close.get(i, n)
            after = toks[i + 1:i + 2]
            # A block can be an argument of a type, as in `Array<u8, { N }>`.
            goes_on = (punct(i + 1) in (".", "?", "=", "|", ">") or after == [("i", "else")]
                       or before == "<" or before == punct(i + 1) == ","
                       or after == [("i", "if")] and not body and guard_end(i + 1)
                       or (after == [("i", "as")] or punct(i + 1) in OPERATORS) and in_value(start))
            if text == "{" and not to_semicolon and not goes_on:
                return min(i + 1 + (punct(i + 1) in (",", ";")), n)
        i += 1
    return n


# on: for each token, whether the target can compile it. kept: the same, but the tokens of an attribute have
# the value of its item, also in a `cfg_attr` that the target does not apply. gates: (first token, token after
# the last one, features named) of the code under each condition with features. moved: the `mod` tokens whose
# file a `cfg_attr` names on the target.
Compiled = namedtuple("Compiled", "on kept gates moved")


def compiled(toks, facts):
    n, close = len(toks), closers(toks)
    on, kept, gates, moved = [True] * n, [True] * n, [], set()
    opened, k = [], 0
    settled = set()  # where the branches of a `cfg_if!` start that follow a branch the target takes

    def leave_out(start, end, *of):
        for each in of or (on, kept):
            each[start:end] = [False] * (min(end, n) - start)

    def attribute(i):
        """The index of the `[` of an attribute at i, or 0."""
        b = i + 1 + (toks[i + 1:i + 2] == [("p", "!")])
        return b if toks[i:i + 1] == [("p", "#")] and toks[b:b + 1] == [("p", "[")] else 0

    def read(i, b):
        """What the attribute at i does to its item, whose `[` is at b, and the index after it. Each `cfg_attr`
        in it has its own condition and features, which the ones beside it do not have."""
        end = close.get(b, n)
        for at, after, value, names in conditional(toks[b + 1:end], facts):
            # The attribute's own condition takes the brackets with it.
            place = (b + 1 + at, b + 1 + after) if at else (i, end + 1)
            if value is False:
                leave_out(*place, on)
            elif value is None and names:
                gates.append((*place, names))
        return gate(toks[b + 1:end], facts), end + 1

    def arm(at):
        """The value of the condition of the `cfg_select!` arm that starts at token `at`, and the index of its
        `=>`. None when no arm starts there."""
        if toks[at][0] != "i":
            return None
        try:
            value, arrow = (True, at + 1) if toks[at][1] == "_" else predicate(toks, at, facts)
        except (IndexError, RecursionError):
            return None  # rustc rejects it on every system
        return (value, arrow) if toks[arrow:arrow + 2] == [("p", "="), ("p", ">")] else None

    def select(at, stop):
        """The arms of a `cfg_select!` between two tokens: the target compiles the first one that is true. An
        arm ends where the next one starts. A value has no `=>` outside brackets, so its tokens are not read."""
        taken = False
        while at < stop and (found := arm(at)):
            value, arrow = found
            end = arrow + 2
            while end < stop and not (toks[end - 1] in (("p", ","), ("p", "}")) and arm(end)):
                end = close.get(end, end) + 1
            if taken or value is False:
                leave_out(at, end)
            elif names := named_features(toks[at:arrow]):
                gates.append((at, end, names))
            taken = taken or value is True
            at = end

    while k < n:
        b = attribute(k)
        if b == k + 2:
            (value, features, _), k = read(k, b)
            start, stop = (opened[-1], close.get(opened[-1], n) + 1) if opened else (0, n)
            if value is False:
                leave_out(start, stop)
            if features:
                gates.append((start, stop, features))
        elif b:
            start, values, features, path = k, [], set(), False
            while b == k + 1:
                (value, names, its_path), k = read(k, b)
                values.append(value)
                features |= names
                path = path or its_path
                b = attribute(k)
            value, stop = both(values), n
            if toks[max(start - 1, 0):start] == [("i", "if")]:  # `if #[cfg(...)] { }` of cfg_if!
                stop = close.get(k, n) + 1
                if start in settled:
                    value = False
                if (value or start in settled) and toks[stop:stop + 1] == [("i", "else")]:
                    settled.add(stop + 1 + (toks[stop + 1:stop + 2] == [("i", "if")]))
            elif value is False or features:
                stop = item_end(toks, k, close)
            if value is False:
                leave_out(start, stop)
            if features:
                gates.append((start, stop, features))
            if path:
                at = k + (toks[k:k + 1] == [("i", "pub")])
                if at > k and toks[at:at + 1] == [("p", "(")]:
                    at = close.get(at, n) + 1
                moved.add(at)
        else:
            if k in settled:
                leave_out(k, close.get(k, n) + 1)
            if toks[k][0] == "p" and toks[k][1] in OPEN and k in close:
                opened.append(k)
                if toks[max(k - 2, 0):k] == [("i", "cfg_select"), ("p", "!")]:
                    select(k + 1, close[k])
            elif opened and close[opened[-1]] == k:
                opened.pop()
            k += 1
    return Compiled(on, kept, gates, moved)


def features_at(gates, tokens):
    """The features that the conditions around any of these tokens name."""
    return frozenset(name for start, stop, names in gates if any(start <= k < stop for k in tokens) for name in names)


def source(data):
    return data.decode("utf-8", "replace")


class Walk:
    """The files that the targets of a crate reach, which systems can compile them, and the features that the
    conditions on the way name."""

    def __init__(self, targets):
        self.targets = targets
        self.loads = {}

    def children(self, file, mod_dir):
        key = (file, mod_dir)
        if key not in self.loads:
            text = source(file.read_bytes()) if file.is_file() else ""
            found = []
            # Most files load no other one, and the text shows it without reading the tokens.
            if re.search(r"\bmod\s*(?:/[/*]|[\w#]+\s*(?:;|/[/*]))|\binclude\b", text):
                toks = rust.tokens(text)
                found = list(rust.declared(toks, file, mod_dir))
                if found:
                    each = [compiled(toks, t) for t in self.targets]
                    found = [(f.resolve(), d, tuple(all(c.on[k] and k not in c.moved for k in by) for c in each),
                              frozenset().union(*(features_at(c.gates, by) for c in each))) for by, f, d in found]
            self.loads[key] = found
        return self.loads[key]

    def reach(self, roots):
        """{file: (for each target, whether it can compile the file; features)}, from [(root file, the same two)]."""
        found, seen = {}, set()
        queue = [(f.resolve(), f.resolve().parent, on, features) for f, on, features in roots]
        while queue:
            state = file, mod_dir, on, features = queue.pop()
            if state in seen:
                continue
            seen.add(state)
            was, named = found.get(file, (on, features))
            found[file] = tuple(a or b for a, b in zip(on, was)), features | named
            queue += [(f, d, tuple(a and b for a, b in zip(on, more)), features | names)
                      for f, d, more, names in self.children(file, mod_dir)]
        return found


def git(root, *args):
    done = rust.git(root, *args)
    if done.returncode:
        raise SystemExit(f"::error::git {args[0]} failed: {done.stderr.decode(errors='replace').strip()}")
    return done.stdout


def changed_lines(root, base, path):
    """For each place the change touches: the line numbers it removes from the base's file, and those it adds
    to the new one."""
    diff = git(root, "--literal-pathspecs", "diff", "-U0", "--text", "--no-color", "--no-ext-diff", "--no-textconv",
               "--no-renames", base, "HEAD", "--", path)
    return [[range(int(first), int(first) + int(count or 1)) for first, count in (hunk.group(1, 2), hunk.group(3, 4))]
            for hunk in re.finditer(rb"(?m)^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", diff)]


class Source:
    """One side of a changed file."""

    def __init__(self, text):
        self.toks, spans = rust.lex(text)
        # Rust macros can observe joint punctuation such as `=>`. Delimiters form groups.
        # Rust 2024 also reserves `#"`, and this comparison is edition-independent.
        punct = [kind == "p" and symbol in PUNCT for kind, symbol in self.toks]
        self.words = [
            (text[start:end], punct[k] and k + 1 < len(spans) and spans[k + 1][0] == end
             and (punct[k + 1] or text[start:end + 1] == '#"'))
            for k, (start, end) in enumerate(spans)
        ]
        ends = [m.start() for m in re.finditer("\n", text)]
        self.first = [bisect_right(ends, start) + 1 for start, _ in spans]
        self.last = [bisect_right(ends, max(start, end - 1)) + 1 for start, end in spans]

    def on_lines(self, lines):
        """The tokens that have a part on these lines."""
        return range(bisect_left(self.last, lines.start), bisect_left(self.first, lines.stop)) if lines else range(0)


def touched(sources, places, reached, targets):
    """For each system after Linux in `targets`: the features that the conditions of the changed code name
    when a changed line holds code only that system compiles, else None. `reached` says which of the targets
    can compile the file."""
    changed = [], []
    for lines in places:
        pair = [side.on_lines(its) for side, its in zip(sources, lines)]
        before, after = ([side.words[k] for k in at] for side, at in zip(sources, pair))
        # A line can have code that stays beside a comment that changes.
        most = min(len(before), len(after))
        first = next((k for k in range(most) if before[k] != after[k]), most)
        last = next((k for k in range(most - first) if before[-1 - k] != after[-1 - k]), most - first)
        for all_of_side, at in zip(changed, pair):
            all_of_side.extend(at[first:len(at) - last])
    found = [None] * (len(targets) - 1)
    for side, at in zip(sources, changed):
        if not at:
            continue
        linux, *others = [compiled(side.toks, t) for t in targets]
        for n, other in enumerate(others):
            # The condition of an attribute decides on its item, also where the attribute does not apply.
            hits = [k for k in at if reached[n + 1] and (other.on[k] and not (reached[0] and linux.on[k])
                                                         or other.kept[k] and not (reached[0] and linux.kept[k]))]
            if hits:
                found[n] = (found[n] or frozenset()) | features_at(other.gates, hits)
    return found


def system_tables(manifest, facts, shared):
    """The dependency tables that the system has and Linux has not. An entry with `workspace = true` has the
    values it takes from `shared`, the workspace's dependencies."""
    def applies(key, to):
        if key.startswith("cfg("):
            return not excluded(rust.tokens(key), to)
        return key == to["triple"]

    def whole(name, entry):
        return [entry, shared.get(name)] if isinstance(entry, dict) and entry.get("workspace") is True else entry
    return {key: {k: {name: whole(name, entry) for name, entry in v.items()}
                  for k, v in table.items() if k.endswith("dependencies")}
            for key, table in manifest.get("target", {}).items() if applies(key, facts) and not applies(key, LINUX)}


def required_features(manifest, crate):
    """{root file of a target: its `required-features`}"""
    found = {}
    for kind, folder in (("bin", "src/bin"), ("test", "tests"), ("bench", "benches"), ("example", "examples")):
        for its in manifest.get(kind, []):
            name = its.get("name", "")
            places = [its["path"]] if "path" in its else [f"{folder}/{name}.rs", f"{folder}/{name}/main.rs"]
            if "path" not in its and kind == "bin" and name == manifest["package"]["name"]:
                places.append("src/main.rs")
            for place in places:
                found[(crate / place).resolve()] = frozenset(its.get("required-features", []))
    return found


def host_roots(manifest, crate):
    """The roots that Cargo compiles for the runner, as `crate_roots` names them: the build script, and the library
    of a proc macro."""
    script, lib = rust.build_script(crate, manifest["package"]), manifest.get("lib", {})
    macro = lib.get("proc-macro", lib.get("proc_macro")) is True
    return [script] * (script is not None) + [crate / lib.get("path", "src/lib.rs")] * macro


def own_features(manifest):
    """The features a crate has: those it lists, and its optional dependencies that no `dep:` names."""
    listed = manifest.get("features", {})
    hidden = {value[4:] for values in listed.values() for value in values if value.startswith("dep:")}
    tables = [table for part in (manifest, *manifest.get("target", {}).values())
              for key, table in part.items() if key in ("dependencies", "build-dependencies")]
    return set(listed) | {name for table in tables for name, entry in table.items()
                          if isinstance(entry, dict) and entry.get("optional") is True and name not in hidden}


def package_spec(manifest, ws_package):
    package = manifest["package"]
    version = package.get("version", "0.0.0")
    if isinstance(version, dict):
        version = ws_package.get("version", "0.0.0")
    spec = f"{package['name']}@{version}"
    if not re.fullmatch(r"[\w-]+@[\w.+-]+", spec, re.ASCII):
        raise SystemExit(f"::error::{spec!r} is not a package name and version")
    return spec


def crates_with_changes(root, base, names):
    """{system: {package spec: features to enable}}"""
    changed = {os.fsdecode(p) for p in git(root, "diff", "-z", "--name-only", "--no-renames", base, "HEAD", "--",
                                           "*.rs", "Cargo.toml", "**/Cargo.toml").split(b"\0") if p}
    found = {name: {} for name in names}
    if not changed:
        return found
    targets = [LINUX] + [SYSTEMS[name]["target"] for name in names]
    in_base = {os.fsdecode(p) for p in git(root, "ls-tree", "-r", "-z", "--name-only", base).split(b"\0") if p}

    def before(path):
        return source(git(root, "show", f"{base}:{path}")) if path in in_base else ""

    workspace = rust.load(root / "Cargo.toml").get("workspace", {})
    ws_package, shared = workspace.get("package", {}), workspace.get("dependencies", {})
    old_shared = shared
    if "Cargo.toml" in changed:
        old_shared = rust.tomllib.loads(before("Cargo.toml")).get("workspace", {}).get("dependencies", {})
    walk, specs, reached, features_of = Walk(targets), {}, {}, {}
    for crate in rust.workspace_crates(root):
        manifest = rust.load(crate / "Cargo.toml")
        if "package" not in manifest:
            continue
        specs[crate.resolve()] = spec = package_spec(manifest, ws_package)
        features_of[spec] = own_features(manifest)
        path = (crate / "Cargo.toml").resolve().relative_to(root).as_posix()
        if path in changed or shared != old_shared:
            old = rust.tomllib.loads(before(path)) if path in changed else manifest
            for name in names:
                facts = SYSTEMS[name]["target"]
                if system_tables(manifest, facts, shared) != system_tables(old, facts, old_shared):
                    found[name].setdefault(spec, set())
                    print(f"{path}: dependencies for {name} only, in {spec}")
        everywhere = (True,) * len(targets)
        by_host = (True, *(not SYSTEMS[name]["cross"] for name in names))
        required = required_features(manifest, crate)
        places, for_host = rust.crate_roots(crate, ws_package), host_roots(manifest, crate)
        for root_file in for_host:
            places.remove(root_file)  # one entry: another target can have the same file
        roots = [(r, everywhere, required.get(r.resolve(), frozenset())) for r in places]
        roots += [(r, by_host, frozenset()) for r in for_host]
        for file, (on, features) in walk.reach(roots).items():
            reached.setdefault(file, []).append((spec, on, features))

    for path in sorted(p for p in changed if p.endswith(".rs")):
        file = (root / path).resolve()
        users = reached.get(file, [])
        if not users and not file.exists():
            # The module of a removed file can have its file in the other place now, `x.rs` or `x/mod.rs`.
            # Else the file belonged to the crate of the nearest manifest above it.
            users = reached.get(file.parent.with_suffix(".rs") if file.name == "mod.rs" else file.with_suffix("") / "mod.rs", [])
            owner = next((specs[d] for d in file.parents if d in specs), None)
            users = users or ([(owner, (True,) * len(targets), frozenset())] if owner else [])
        if not users:
            continue
        places = changed_lines(root, base, path)
        sources = Source(before(path)), Source(source(file.read_bytes()) if file.is_file() else "")
        for on in {on for _, on, _ in users}:
            for name, features in zip(names, touched(sources, places, on, targets)):
                if features is None:
                    continue
                for spec, its, on_the_way in sorted((u for u in users if u[1] == on), key=lambda u: u[0]):
                    found[name].setdefault(spec, set()).update((features | on_the_way) & features_of[spec])
                    print(f"{path}: code for {name} only, in {spec}")
    return found


def command(system, packages):
    features = sorted(f"{spec.split('@')[0]}/{feature}" for spec, its in packages.items() for feature in its)
    for feature in features:
        if not re.fullmatch(r"[\w-]+/\w[\w+.-]*", feature, re.ASCII):
            raise SystemExit(f"::error::{feature!r} is not the name of a feature")
    return " ".join(["cargo check --locked --keep-going --all-targets", f"--target {SYSTEMS[system]['target']['triple']}",
                     *(f"-p {spec}" for spec in sorted(packages)), *(["--features " + ",".join(features)] if features else [])])


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--directory", default=".")
    ap.add_argument("--systems", required=True)
    ap.add_argument("--base", required=True)
    args = ap.parse_args(argv)
    names = list(dict.fromkeys(args.systems.replace(",", " ").split()))
    unknown = [name for name in names if name not in SYSTEMS]
    if unknown:
        print(f"::error::unknown system {' '.join(unknown)}; choose from {' '.join(SYSTEMS)}")
        return 1
    # The base goes to git as a revision, never as an option.
    if not args.base or args.base.startswith("-"):
        ap.error(f"--base {args.base!r} is not a revision")
    root = Path(os.path.realpath(args.directory))
    if (root / "Cargo.toml").is_file():
        found = crates_with_changes(root, args.base, names)
    else:
        print("::notice::no Cargo.toml at the top of the repository, so no system-only code is looked for")
        found = {name: {} for name in names}
    hits = [name for name in names if found[name]]
    matrix = json.dumps([{"system": name, "runner": SYSTEMS[name]["runner"]} for name in hits])
    check = command(hits[0], found[hits[0]]) if len(names) == 1 and hits else ""
    print(f"Systems to check: {' '.join(hits) or 'none'}")
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            out.write(f"matrix={matrix}\ncommand={check}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
