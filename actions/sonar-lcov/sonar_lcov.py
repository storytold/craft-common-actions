"""Rewrite an llvm-cov LCOV report into a form SonarCloud's Rust sensor reads in full.

Two kinds of record are changed; every other record is written back unchanged:

* Records whose SF paths name the same file once `..` and `.` are resolved (a source compiled
  into two crates through `#[path]`) are merged into one record at the first one's position.
  The sensor keeps only one record per file, so the other crate's hits would be lost. Line,
  function and branch counts are summed, and LF/LH, FNF/FNH and BRF/BRH are recounted. A record
  that lists one line, function or branch twice is merged with itself the same way.
* Counts above 2147483647 are clamped to it. The sensor reads counts as 32-bit signed
  integers and drops a line whose count does not fit. A clamped count stays above zero, so a
  covered line stays covered.

Usage: sonar_lcov.py <lcov file>. The file is replaced in place; on an error it is left as it was.
"""

import os
import posixpath
import sys
import tempfile

MAX_COUNT = 2**31 - 1
SUMMARIES = ('FNF:', 'FNH:', 'BRF:', 'BRH:', 'LF:', 'LH:')


class LcovError(Exception):
    pass


def count(text, where):
    """Parse an LCOV count. '-' (a branch that was never reached) is returned as None."""
    if text == '-':
        return None
    if not text.isascii() or not text.isdigit():
        raise LcovError(f'{where}: count {text!r} is not a whole number')
    return int(text)


def clamp(value):
    return None if value is None else min(value, MAX_COUNT)


def show(value):
    return '-' if value is None else str(value)


def add(a, b):
    if a is None:
        return b
    if b is None:
        return a
    return a + b


def split(line, prefix, number, where):
    """Split a record line into `number` fields; the last field keeps any further commas."""
    parts = line[len(prefix):].split(',', number - 1)
    if len(parts) < number:
        raise LcovError(f'{where}: expected {number} fields in {line!r}')
    return parts


class Entry:
    """One counted line of a record: its kind, identity and count."""

    def __init__(self, number, line):
        where = f'line {number}'
        self.kind = None
        if line.startswith('DA:'):
            # DA:<line>,<count>[,<checksum>]
            parts = line[len('DA:'):].split(',')
            if len(parts) < 2:
                raise LcovError(f'{where}: expected 2 fields in {line!r}')
            self.kind, self.key, self.value = 'DA', parts[0], count(parts[1], where)
            if self.value is None:
                raise LcovError(f'{where}: a line count cannot be -')
            self.rest = parts[2:]
        elif line.startswith('FNDA:'):
            # FNDA:<count>,<name>
            hits, name = split(line, 'FNDA:', 2, where)
            self.kind, self.key, self.value = 'FNDA', name, count(hits, where)
        elif line.startswith('BRDA:'):
            # BRDA:<line>,<block>,<branch>,<taken>
            parts = line[len('BRDA:'):].split(',')
            if len(parts) != 4:
                raise LcovError(f'{where}: expected 4 fields in {line!r}')
            self.kind, self.key, self.value = 'BRDA', tuple(parts[:3]), count(parts[3], where)

    def text(self, value):
        if self.kind == 'DA':
            return 'DA:' + ','.join([self.key, show(value), *self.rest])
        if self.kind == 'FNDA':
            return f'FNDA:{show(value)},{self.key}'
        return 'BRDA:' + ','.join([*self.key, show(value)])


def parse(lines):
    """Return the report as a list of plain lines (str) and records (lists of (number, line))."""
    items, current = [], None
    for number, line in enumerate(lines, 1):
        if line.startswith('SF:'):
            if current is not None:
                raise LcovError(f'line {number}: SF before the previous record ended')
            current = [(number, line)]
        elif current is None:
            items.append(line)
        else:
            current.append((number, line))
            if line == 'end_of_record':
                items.append(current)
                current = None
    if current is not None:
        raise LcovError(f'line {current[0][0]}: record has no end_of_record')
    return items


def entries(record):
    return [(line, Entry(number, line)) for number, line in record]


def needs_clamp(parsed):
    return any(entry.kind and entry.value is not None and entry.value > MAX_COUNT for _, entry in parsed)


def has_repeats(parsed):
    seen = set()
    for _, entry in parsed:
        if entry.kind:
            if (entry.kind, entry.key) in seen:
                return True
            seen.add((entry.kind, entry.key))
    return False


def merge(path, group):
    """Merge parsed records for one file into one record with summed, clamped counts."""
    functions, counted, other = {}, {}, []
    for parsed in group:
        for line, entry in parsed[1:-1]:
            if entry.kind:
                key = (entry.kind, entry.key)
                if key in counted:
                    first, total = counted[key]
                    counted[key] = (first, add(total, entry.value))
                else:
                    counted[key] = (entry, entry.value)
            elif line.startswith('FN:'):
                # FN:<line>,<name>
                start, name = split(line, 'FN:', 2, 'FN')
                functions.setdefault(name, start)
            elif not line.startswith(SUMMARIES) and line not in other:
                other.append(line)

    def kind(name):
        return [(entry, total) for (k, _), (entry, total) in counted.items() if k == name]

    lines, hits, branches = kind('DA'), kind('FNDA'), kind('BRDA')
    out = [f'SF:{path}']
    out += [f'FN:{start},{name}' for name, start in functions.items()]
    out += [entry.text(clamp(total)) for entry, total in hits]
    out.append(f'FNF:{len(functions)}')
    out.append(f'FNH:{sum(1 for _, total in hits if total)}')
    if branches:
        out += [entry.text(clamp(total)) for entry, total in branches]
        out.append(f'BRF:{len(branches)}')
        out.append(f'BRH:{sum(1 for _, total in branches if total)}')
    out += [entry.text(clamp(total)) for entry, total in lines]
    out.append(f'LF:{len(lines)}')
    out.append(f'LH:{sum(1 for _, total in lines if total)}')
    out += other
    out.append('end_of_record')
    return out


def clamp_in_place(parsed):
    """Clamp the counts of a record that needs no merge; every other line is kept as it was."""
    out = []
    for line, entry in parsed:
        if entry.kind and entry.value is not None and entry.value > MAX_COUNT:
            line = entry.text(MAX_COUNT)
        out.append(line)
    return out


def rewrite(text):
    """Return the rewritten report, the number of records merged away and the records clamped."""
    lines = text.split('\n')
    trailing_newline = lines[-1] == ''
    if trailing_newline:
        lines.pop()
    items = parse(lines)
    groups = {}
    for item in items:
        if not isinstance(item, str):
            groups.setdefault(posixpath.normpath(item[0][1][len('SF:'):]), []).append(entries(item))
    out, merged, clamped, written = [], 0, 0, set()
    for item in items:
        if isinstance(item, str):
            out.append(item)
            continue
        path = posixpath.normpath(item[0][1][len('SF:'):])
        if path in written:
            continue
        written.add(path)
        group = groups[path]
        if len(group) > 1 or has_repeats(group[0]):
            merged += len(group) - 1
            clamped += any(needs_clamp(parsed) for parsed in group)
            out += merge(path, group)
        elif needs_clamp(group[0]):
            clamped += 1
            out += clamp_in_place(group[0])
        else:
            out += [line for _, line in item]
    result = '\n'.join(out)
    if trailing_newline:
        result += '\n'
    return result, merged, clamped


def main(argv):
    if len(argv) != 2:
        print('usage: sonar_lcov.py <lcov file>', file=sys.stderr)
        return 2
    path = argv[1]
    # The report is the workspace's own: a path that leads out of the working directory is refused.
    base = os.path.realpath(os.getcwd())
    real = os.path.realpath(path)
    if not real.startswith(os.path.join(base, '')):
        print(f'::error::{path}: not in the working directory {base}', file=sys.stderr)
        return 1
    try:
        with open(real, encoding='utf-8', newline='') as source:
            text = source.read()
        result, merged, clamped = rewrite(text)
    except (OSError, UnicodeDecodeError, LcovError) as error:
        print(f'::error::{path}: {error}', file=sys.stderr)
        return 1
    if result != text:
        fd, temporary = tempfile.mkstemp(dir=os.path.dirname(real), prefix='.lcov-', suffix='.tmp')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8', newline='') as target:
                target.write(result)
            os.replace(temporary, real)
        except OSError as error:
            os.unlink(temporary)
            print(f'::error::{path}: {error}', file=sys.stderr)
            return 1
    print(f'{path}: merged {merged} duplicate record(s) into others; clamped counts in {clamped} record(s)')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
