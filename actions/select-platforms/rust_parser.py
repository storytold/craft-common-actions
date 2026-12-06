"""Read Rust syntax and resolve paths without expanding user macros."""

import bisect
import functools
import posixpath
import re
from collections import OrderedDict, namedtuple
from dataclasses import dataclass, replace

try:
    from tree_sitter import Language, Parser
    import tree_sitter_rust
    LANGUAGE = Language(tree_sitter_rust.language())
    Parser(LANGUAGE).parse(b'')
    IMPORT_ERROR = None
except Exception as error:
    LANGUAGE = None
    IMPORT_ERROR = str(error)


LITERALS = frozenset(('string_literal', 'raw_string_literal', 'char_literal'))
MAX_STRING_LENGTH = 1024 * 1024
MAX_WORK_STEPS = 200000
MAX_MODULE_PATH_STEPS = 4096
MAX_DOC_READS = 256
MAX_DOC_SCANS = 4096
MAX_DOC_VARIANTS = 32
MAX_DOC_BYTES = 64 * 1024 * 1024
COMMENTS = frozenset(('line_comment', 'block_comment'))
READERS = frozenset(('read', 'read_dir', 'read_to_string', 'open', 'metadata',
                     'symlink_metadata', 'canonicalize', 'read_link'))
PRESERVING = frozenset(('as_os_str', 'as_path', 'to_path_buf', 'as_ref', 'to_owned',
                        'clone', 'into', 'unwrap', 'expect', 'ok', 'as_deref',
                        'unwrap_or_default', 'into_owned', 'into_os_string',
                        'into_string', 'as_str', 'to_str', 'to_string_lossy',
                        'to_string', 'as_bytes', 'as_encoded_bytes', 'into_bytes', 'into_boxed_path'))
TRANSFORMATIONS = frozenset(('strip_prefix', 'strip_suffix', 'trim_start_matches',
                             'trim_end_matches', 'trim_matches', 'trim', 'trim_start', 'trim_end'))
QUERIES = frozenset(('len', 'is_empty', 'starts_with', 'ends_with',
                    'contains', 'contains_key', 'eq', 'ne', 'cmp', 'is_ascii',
                    'eq_ignore_ascii_case', 'is_some', 'is_none', 'is_ok', 'is_err',
                    'is_absolute', 'is_relative', 'has_root', 'capacity', 'count'))
PATH_QUERIES = frozenset(('exists', 'try_exists', 'is_dir', 'is_file', 'is_symlink'))
STANDARD_MACROS = frozenset(('env', 'option_env', 'concat', 'stringify', 'line',
                            'column', 'file', 'module_path', 'cfg', 'include',
                            'include_str', 'include_bytes', 'format', 'format_args',
                            'print', 'println', 'eprint', 'eprintln', 'write',
                            'writeln', 'assert', 'assert_eq', 'assert_ne',
                            'debug_assert', 'debug_assert_eq', 'debug_assert_ne',
                            'panic', 'unreachable', 'todo', 'unimplemented',
                            'vec', 'matches', 'dbg'))
DATA_MACROS = frozenset(('assert_eq', 'assert_ne', 'debug_assert_eq', 'debug_assert_ne',
                        'print', 'println', 'eprint', 'eprintln'))
SCOPES = frozenset(('source_file', 'block', 'declaration_list', 'closure_expression',
                    'function_item', 'impl_item', 'trait_item', 'for_expression',
                    'match_arm', 'if_expression', 'while_expression'))


def ident(text):
    return text[2:] if text.startswith('r#') else text


def starts_inner_attribute(text):
    if not text.startswith('#!'):
        return False
    index = 2
    while index < len(text):
        if text[index].isspace():
            index += 1
        elif text.startswith('//', index):
            newline = text.find('\n', index + 2)
            if newline < 0:
                return False
            index = newline + 1
        elif text.startswith('/*', index):
            depth = 1
            index += 2
            while index < len(text) and depth:
                if text.startswith('/*', index):
                    depth += 1
                    index += 2
                elif text.startswith('*/', index):
                    depth -= 1
                    index += 2
                else:
                    index += 1
            if depth:
                return False
        else:
            return text[index] == '['
    return False


def path_components(text):
    if text is None or '\\' in text or ':' in text:
        return None
    parts = []
    if text.startswith('/'):
        parts.append('/')
    for part in text.split('/'):
        if part and (part != '.' or not parts):
            parts.append(part)
    return parts


def path_parent(text):
    parts = path_components(text)
    if not parts or parts == ['/']:
        return None
    parts.pop()
    return ('/' + '/'.join(parts[1:])) if parts[:1] == ['/'] else '/'.join(parts)


def walk(node):
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.named_children))


def control_flow_node(node):
    if node is not None and node.type == 'call_expression':
        function = field(node, 'function')
        if (function is not None and function.type in ('break_expression', 'return_expression')
                and all(child.type in COMMENTS | {'label'} for child in function.named_children)):
            return function
    return node


def control_flow_values(node):
    control = control_flow_node(node)
    values = field(node, 'arguments') if control != node else node
    return tuple(child for child in values.named_children if child.type not in COMMENTS | {'label'})


def decode_literal(token):
    """Decode one literal token, including raw, byte, and C strings."""
    character_literal = token.startswith(("'", "b'"))
    delimiter = "'" if character_literal else '"'
    quote = token.find(delimiter)
    if quote < 0 or token.rfind(delimiter) == quote:
        return None
    prefix = token[:quote]
    value = token[quote + 1:token.rfind(delimiter)]
    if 'r' in prefix:
        return value
    output, index = [], 0
    simple = {'\\': '\\', '"': '"', "'": "'", 'n': '\n', 'r': '\r', 't': '\t', '0': '\0'}
    try:
        while index < len(value):
            character = value[index]
            index += 1
            if character != '\\':
                output.append(character)
                continue
            escape = value[index]
            index += 1
            if escape in simple:
                output.append(simple[escape])
            elif escape in '\r\n':
                if escape == '\r':
                    if value[index:index + 1] != '\n':
                        return None
                    index += 1
                while index < len(value) and value[index] in ' \t\r\n':
                    index += 1
            elif escape == 'x':
                digits = value[index:index + 2]
                if len(digits) != 2 or any(c not in '0123456789abcdefABCDEF' for c in digits):
                    return None
                number = int(digits, 16)
                if number > 127 and not (character_literal and prefix == 'b'):
                    return None
                output.append(chr(number))
                index += 2
            elif escape == 'u' and value[index:index + 1] == '{':
                end = value.index('}', index)
                raw = value[index + 1:end]
                digits = raw.replace('_', '')
                if (not raw or raw.startswith('_') or not 1 <= len(digits) <= 6
                        or any(c not in '0123456789abcdefABCDEF' for c in digits)):
                    return None
                number = int(digits, 16)
                if number > 0x10ffff or 0xd800 <= number <= 0xdfff:
                    return None
                output.append(chr(number))
                index = end + 1
            else:
                return None
    except (IndexError, ValueError):
        return None
    result = ''.join(output)
    return result if not character_literal or len(result) == 1 else None


@dataclass(frozen=True)
class Token:
    value: str
    start: int
    end: int
    kind: str = ''
    children: tuple = ()


def tokens(node, unit, depth=0):
    """Keep the parser's token-tree groups and literal boundaries."""
    if depth >= 64:
        unit.uncertainties.add('Rust macro tokens exceeded their nesting budget')
        return []
    key = (node.id, depth)
    if key in unit.token_cache:
        return unit.token_cache[key]
    result = []
    for child in node.children:
        if child.type in COMMENTS:
            continue
        if child.type in ('token_tree', 'token_tree_pattern'):
            result.append(Token(unit.text(child)[:1], child.start_byte, child.end_byte,
                                'group', tuple(tokens(child, unit, depth + 1))))
        elif child.type in LITERALS:
            result.append(Token(unit.text(child), child.start_byte, child.end_byte, 'literal'))
        elif child.children:
            result.extend(tokens(child, unit, depth + 1))
        elif child.type not in ('(', ')', '[', ']', '{', '}'):
            result.append(Token(unit.text(child), child.start_byte, child.end_byte, child.type))
    recovered, index = [], 0
    while index < len(result):
        token = result[index]
        if token.value == '"':
            end = next((i for i in range(index + 1, len(result)) if result[i].value == '"'), None)
            if end is not None:
                closing = result[end]
                literal = unit.data[token.start:closing.end].decode('utf-8')
                recovered.append(Token(literal, token.start, closing.end, 'literal'))
                index = end + 1
                continue
        recovered.append(token)
        index += 1
    unit.token_cache[key] = recovered
    return recovered


def split_tokens(items, separator=','):
    result, current, angles = [], [], 0
    for token in items:
        if token.value == '<' and (angles or current and current[-1].value == '::'):
            angles += 1
        elif token.value in ('>', '>>') and angles:
            angles = max(0, angles - len(token.value))
        if token.value == separator and not angles:
            result.append(tuple(current))
            current = []
        else:
            current.append(token)
    if current:
        result.append(tuple(current))
    return result


def token_key(items):
    return ''.join(t.value + token_key(t.children) + {'(': ')', '[': ']', '{': '}'}[t.value]
                   if t.kind == 'group' else t.value for t in items)


@dataclass(frozen=True)
class Expr:
    kind: str
    value: str = ''
    args: tuple = ()
    start: int = 0
    end: int = 0
    node: object = None


class TokenExpressions:
    """Read expressions inside macro token trees from their grouped tokens."""

    def __init__(self, items, mutable_borrows=False):
        self.items = items
        self.index = 0
        self.mutable_borrows = mutable_borrows
        self.certain = True
        self.depth = 0

    def take(self, value=None):
        if self.index < len(self.items) and (value is None or self.items[self.index].value == value):
            result = self.items[self.index]
            self.index += 1
            return result
        return None

    def expression(self, minimum=0):
        if self.depth >= 64:
            self.certain = False
            if self.index == len(self.items):
                return Expr('budget')
            first, last = self.items[self.index], self.items[-1]
            self.index = len(self.items)
            return Expr('budget', start=first.start, end=last.end)
        self.depth += 1
        try:
            return self.operand(minimum)
        finally:
            self.depth -= 1

    def operand(self, minimum=0):
        first = self.take()
        if first is None:
            self.certain = False
            return Expr('unknown')
        if first.value in ('&', '*', '!', '-', 'mut'):
            mutable = first.value == '&' and self.take('mut') is not None
            inner = self.expression(12)
            result = Expr('borrow' if first.value in ('&', '*') else 'unary',
                        '&mut' if mutable and self.mutable_borrows else first.value,
                        (inner,), first.start, inner.end)
        elif first.kind == 'literal':
            result = Expr('literal', first.value, start=first.start, end=first.end)
        elif first.kind in ('integer_literal', 'float_literal', 'boolean_literal') or first.value in ('true', 'false'):
            result = Expr('number', first.value, start=first.start, end=first.end)
        elif first.kind == 'group':
            parts = tuple(parse_tokens(part, self.mutable_borrows) for part in split_tokens(first.children))
            kind = {'(': 'group', '[': 'array', '{': 'token_block'}[first.value]
            if first.value == '(' and (len(parts) != 1 or first.children and first.children[-1].value == ','):
                kind = 'tuple'
            result = Expr(kind, args=parts, start=first.start, end=first.end)
        else:
            if first.value in TOKEN_PRECEDENCE or first.value in ('@', '#', '$', '=>', ':', ';', ','):
                self.certain = False
            result = Expr('name', ident(first.value), start=first.start, end=first.end)
            if first.value == '::':
                following = self.take()
                if following:
                    result = replace(result, value='::' + ident(following.value), end=following.end)
            while self.take('::'):
                following = self.take()
                if following is None:
                    break
                if following.value == '<':
                    depth = 1
                    while self.index < len(self.items) and depth:
                        following = self.take()
                        if following.value == '<':
                            depth += 1
                        elif following.value in ('>', '>>'):
                            depth -= len(following.value)
                    if depth:
                        return Expr('unknown', start=first.start, end=following.end)
                    continue
                result = replace(result, value=result.value + '::' + ident(following.value), end=following.end)
            if self.take('!'):
                group = self.take()
                if group and group.kind == 'group':
                    result = Expr('macro', result.value,
                                  macro_arguments(result.value, group.children),
                                  first.start, group.end)
                else:
                    result = Expr('unknown', start=first.start, end=first.end)
        while self.index < len(self.items):
            following = self.items[self.index]
            if following.kind == 'group' and following.value == '(':
                self.index += 1
                result = Expr('call', result.value,
                              tuple(parse_tokens(part, self.mutable_borrows) for part in split_tokens(following.children)),
                              result.start, following.end)
            elif self.take('.'):
                name = self.take()
                if name is None:
                    return Expr('unknown', args=(result,), start=result.start, end=result.end)
                group = self.take()
                if group and group.kind == 'group' and group.value == '(':
                    result = Expr('method', ident(name.value),
                                  (result,) + tuple(parse_tokens(part, self.mutable_borrows) for part in split_tokens(group.children)),
                                  result.start, group.end)
                else:
                    if group:
                        self.index -= 1
                    result = Expr('field', name.value, (result,), result.start, name.end)
            elif self.take('?'):
                result = Expr('borrow', args=(result,), start=result.start, end=following.end)
            elif following.value in TOKEN_PRECEDENCE:
                precedence = TOKEN_PRECEDENCE[following.value]
                if precedence < minimum:
                    break
                if (following.value in TOKEN_NONASSOCIATIVE and result.kind == 'binary'
                        and TOKEN_PRECEDENCE.get(result.value) == precedence):
                    self.certain = False
                self.index += 1
                right = self.expression(precedence + (following.value != '='))
                result = Expr('binary', following.value, (result, right), result.start, right.end)
            else:
                break
        return result


TOKEN_PRECEDENCE = {
    '=': 0, '..': 1, '..=': 1, '||': 2, '&&': 3,
    '==': 4, '!=': 4, '<': 4, '>': 4, '<=': 4, '>=': 4,
    '|': 5, '^': 6, '&': 7, '<<': 8, '>>': 8,
    '+': 9, '-': 9, '*': 10, '/': 10, '%': 10, 'as': 11,
}
TOKEN_NONASSOCIATIVE = {'..', '..=', '==', '!=', '<', '>', '<=', '>='}


def parse_tokens(items, mutable_borrows=False):
    parser = TokenExpressions(items, mutable_borrows)
    result = parser.expression()
    if items and (parser.index != len(items) or not parser.certain):
        operands = [result]
        while parser.index < len(items):
            operands.append(parser.expression())

        def eager(expression):
            pending = [(expression, False)]
            completed = []
            steps = 0
            while pending:
                current, visited = pending.pop()
                steps += 1
                if steps > MAX_WORK_STEPS:
                    return Expr('budget', start=expression.start, end=expression.end)
                if not visited:
                    if current.kind == 'binary':
                        operands = []
                        binary = [current]
                        while binary:
                            operand = binary.pop()
                            steps += 1
                            if steps > MAX_WORK_STEPS:
                                return Expr('budget', start=expression.start, end=expression.end)
                            if operand.kind == 'binary':
                                binary.extend(reversed(operand.args))
                            else:
                                operands.append(operand)
                        current = replace(current, kind='unknown', args=tuple(operands))
                    pending.append((current, True))
                    pending.extend((arg, False) for arg in reversed(current.args))
                    continue
                count = len(current.args)
                children = tuple(completed[-count:]) if count else ()
                if count:
                    del completed[-count:]
                completed.append(replace(current, args=children))
            return completed[0]

        borrows = []
        pending = [items] if mutable_borrows else []
        while pending:
            group = pending.pop()
            for index, token in enumerate(group):
                if token.kind == 'group':
                    pending.append(token.children)
                if token.value == '&' and index + 1 < len(group) and group[index + 1].value == 'mut':
                    borrows.append(TokenExpressions(group[index:], mutable_borrows=True).expression())
        return Expr('unknown', args=tuple(eager(arg) for arg in (*operands, *borrows)),
                    start=items[0].start, end=items[-1].end)
    return result


def macro_arguments(name, items, uncertainties=None):
    mutable_borrows = name.split('::')[-1] == 'vec'
    arguments = None
    if mutable_borrows:
        parts = split_tokens(items, ';')
        if len(parts) == 2 and all(parts):
            arguments = (Expr('array_repeat', args=tuple(parse_tokens(part, mutable_borrows=True) for part in parts),
                              start=items[0].start, end=items[-1].end),)
    if arguments is None:
        arguments = tuple(parse_tokens(part, mutable_borrows) for part in split_tokens(items))
    pending = list(arguments)
    while pending:
        expression = pending.pop()
        if expression.kind == 'budget' and uncertainties is not None:
            uncertainties.add('Rust macro operands exceeded their nesting budget')
        pending.extend(expression.args)
    return arguments


def field(node, name):
    return node.child_by_field_name(name)


@dataclass
class Binding:
    name: str
    kind: str
    scope: int
    start: int
    end: int
    target: object = None
    node: object = None
    conditional: bool = False


@dataclass
class Scope:
    node: object
    parent: object
    module: object
    bindings: dict
    globs: list


class RustUnit:
    def source_regions(self, spans):
        if getattr(self, 'region_input_spans', None) is spans:
            return self.regions
        self.region_input_spans = spans
        spans = tuple(tuple(span) for span in spans)
        if getattr(self, 'region_spans', None) == spans:
            return self.regions
        self.region_spans = spans
        if spans in self.region_indexes:
            (self.source_starts, self.source_owners,
             self.regions, self.external_modules) = self.region_indexes[spans]
            return self.regions
        ordered = sorted((low, high, path) for low, high, path in spans if low < high)
        events = sorted([(low, 1, -high, path) for low, high, path in ordered]
                        + [(high, 0, -low, path) for low, high, path in ordered])
        starts, owners, stack = [], [], []
        for position, opening, _, path in events:
            if opening:
                stack.append(path)
            else:
                stack.pop()
            starts.append(position)
            owners.append(stack[-1] if stack else None)
        self.source_starts, self.source_owners = starts, owners
        self.regions = {path: ([], {}, [], None) for _, _, path in spans}
        limits = {path: (low, high) for low, high, path in spans}
        self.external_modules = set()
        for low, high, path in spans:
            container = self.root.descendant_for_byte_range(low, max(low, high - 1)) if self.root else None
            while container is not None and container.type not in ('source_file', 'declaration_list'):
                container = container.parent
            if container is not None and container.type == 'declaration_list':
                self.external_modules.add(container.parent.id)
            nodes, kinds, scopes, _ = self.regions[path]
            self.regions[path] = (nodes, kinds, scopes, container)
        for node in self.nodes:
            path = self.source_owner(node.start_byte)
            if path is None or node.end_byte > limits[path][1]:
                continue
            nodes, kinds, scopes, _ = self.regions[path]
            nodes.append(node)
            kinds.setdefault(node.type, []).append(node)
            if node.id in self.scope_nodes:
                scopes.append(self.scopes[self.scope_nodes[node.id]])
        if len(self.region_indexes) >= 4:
            del self.region_indexes[next(iter(self.region_indexes))]
        self.region_indexes[spans] = (self.source_starts, self.source_owners,
                                      self.regions, self.external_modules)
        return self.regions

    def source_owner(self, position):
        index = bisect.bisect_right(self.source_starts, position) - 1
        return self.source_owners[index] if index >= 0 else None

    def __init__(self, source):
        self.source = source
        self.data = source.encode('utf-8')
        self.offsets = None
        if len(self.data) != len(source):
            self.offsets = [0]
            for character in source:
                self.offsets.append(self.offsets[-1] + len(character.encode('utf-8')))
        self.tree = Parser(LANGUAGE).parse(self.data) if LANGUAGE is not None else None
        self.root = self.tree.root_node if self.tree else None
        self.nodes = list(walk(self.root)) if self.root else []
        self.invalid = self.root is None or self.root.has_error or any(n.is_error or n.is_missing for n in self.nodes)
        self.by_kind = {}
        self.scopes = []
        self.scope_of = {}
        self.scope_nodes = {}
        self.attributes = {}
        self.disabled_nodes = {}
        self.expressions = {}
        self.token_cache = {}
        self.attribute_cache = {}
        self.named_macro_calls = {}
        self.region_indexes = {}
        self.path_cache = {}
        self.glob_cache = {}
        self.resolve_cache = {}
        self.helper_reference_indexes = {}
        self.resolving = set()
        self.resolve_budget_hits = 0
        self.expansion_scopes = None
        self.active_attributes = set()
        self.uncertainties = set()
        if self.invalid:
            self.uncertainties.add('Rust syntax has ERROR or MISSING nodes' if self.root else 'Rust parser is unavailable')
        if ((self.invalid and starts_inner_attribute(source.lstrip('\ufeff')))
                or any(node.type == 'shebang'
                       and starts_inner_attribute(source[self.char(node.start_byte):])
                       for node in self.nodes)):
            self.uncertainties.add('A Rust inner attribute cannot be parsed reliably')
        for node in self.nodes:
            self.by_kind.setdefault(node.type, []).append(node)
        self._path_prefixes = set()
        for kind, name in (('scoped_identifier', 'path'), ('scoped_type_identifier', 'path'),
                           ('generic_function', 'function')):
            for node in self.by_kind.get(kind, ()):
                prefix = field(node, name)
                if prefix is not None:
                    self._path_prefixes.add(prefix.id)
        for node in self.nodes:
            if (node.type in ('generic_type', 'generic_type_with_turbofish')
                    and node.id in self._path_prefixes):
                prefix = field(node, 'type')
                if prefix is not None:
                    self._path_prefixes.add(prefix.id)
        self._expression_prefixes = {
            node.id for node in self.nodes if node.id in self._path_prefixes
            and node.type in ('identifier', 'scoped_identifier', 'scoped_type_identifier',
                              'generic_function', 'generic_type', 'generic_type_with_turbofish')}
        self.use_positions = {n.start_byte for n in self.by_kind.get('use_declaration', ())}
        self._index_attributes()
        self._index_scopes()
        self._index_bindings()

    @functools.cached_property
    def function_nodes(self):
        return {n.id: n for n in self.by_kind.get('function_item', ())}

    @functools.cached_property
    def custom_methods(self):
        imported_traits = {}
        for declaration in self.by_kind.get('use_declaration', ()):
            if self.disabled(declaration):
                continue
            for path, _ in use_bindings(field(declaration, 'argument'), self):
                imported_traits.setdefault(path.split('::')[-1], set()).add(
                    self.scope_of[declaration.id])
        methods = {}
        for definition in self.by_kind.get('trait_item', ()):
            if self.disabled(definition):
                continue
            body = field(definition, 'body')
            declaring_scope = self.outer_scope(definition)
            imported = imported_traits.get(self.text(field(definition, 'name')), ())
            for member in body.named_children if body is not None else ():
                if (member.type in ('function_item', 'function_signature_item')
                        and not self.disabled(member)):
                    parameters = field(member, 'parameters')
                    first = next((parameter for parameter in parameters.named_children
                                  if parameter.type not in COMMENTS
                                  and parameter.type != 'attribute_item'), None) if parameters else None
                    if first is None or not (first.type == 'self_parameter' or (
                            first.type == 'parameter'
                            and self.text(field(first, 'pattern')) == 'self')):
                        continue
                    name = self.text(field(member, 'name'))
                    methods.setdefault(name, []).append((declaring_scope, imported))
        return methods

    def helper_reference_index(self, crate_root):
        if crate_root in self.helper_reference_indexes:
            return self.helper_reference_indexes[crate_root]
        references, calls, owners = {}, {}, {}
        escaped, token_names = set(), set()
        function_names = {self.text(field(node, 'name'))
                          for node in self.by_kind.get('function_item', ())}
        for node in self.nodes:
            if self.disabled(node):
                continue
            if node.type in ('identifier', 'scoped_identifier', 'generic_function'):
                if node.id in self._path_prefixes:
                    continue
                if node.parent is not None and node.parent.type in ('scoped_identifier', 'generic_function'):
                    continue
                if node.parent is not None and field(node.parent, 'name') == node:
                    continue
                path = self.path(node)
                if path.split('::')[-1] not in function_names:
                    continue
                resolved = self.resolve(path, node.start_byte, crate_root)
                function_id = resolved[1] if isinstance(resolved, tuple) and resolved[0] == 'function' else None
                references.setdefault(path.split('::')[-1], set()).add(function_id)
                if function_id is None:
                    continue
                parent = node.parent
                if (parent is not None and parent.type == 'call_expression'
                        and field(parent, 'function') == node):
                    calls.setdefault(function_id, []).append(parent)
                    owner = parent.parent
                    while owner is not None and owner.type != 'function_item':
                        owner = owner.parent
                    owners[parent.id] = owner.id if owner is not None else None
                else:
                    escaped.add(function_id)
            elif node.type == 'token_tree':
                pending = [tokens(node, self)]
                while pending:
                    for token in pending.pop():
                        token_names.add(ident(token.value))
                        if token.kind == 'group':
                            pending.append(token.children)
        result = references, calls, owners, escaped, token_names
        self.helper_reference_indexes[crate_root] = result
        return result

    def text(self, node):
        return self.data[node.start_byte:node.end_byte].decode('utf-8') if node else ''

    def char(self, offset):
        return bisect.bisect_left(self.offsets, offset) if self.offsets is not None else offset

    def byte(self, offset):
        return self.offsets[offset] if self.offsets is not None else offset

    def _index_attributes(self):
        for parent in self.nodes:
            pending = []
            for node in parent.named_children:
                if node.type == 'inner_attribute_item':
                    self.attributes[parent.id] = self.attributes.get(parent.id, ()) + (node,)
                elif node.type == 'attribute_item':
                    pending.append(node)
                elif node.type not in COMMENTS:
                    if pending:
                        self.attributes[node.id] = self.attributes.get(node.id, ()) + tuple(pending)
                    pending = []

    def attrs(self, node):
        result = []
        if node is None:
            return result
        if node.id in self.attribute_cache:
            return self.attribute_cache[node.id]
        for attribute in self.attributes.get(node.id, ()):
            inner = next((n for n in attribute.named_children if n.type == 'attribute'), None)
            if inner:
                content = tokens(attribute, self) if attribute.has_error else tokens(inner, self)
                result.append(tuple(t for t in content if t.value != '#'))
        self.attribute_cache[node.id] = result
        return result

    def macro_calls_named(self, name, by_kind=None):
        kinds = self.by_kind if by_kind is None else by_kind
        if getattr(self, 'named_macro_kinds', None) is kinds:
            return self.last_named_macro_calls.get(name, ())
        key = tuple((kind, tuple(node.id for node in kinds.get(kind, ())))
                    for kind in ('macro_invocation', 'attribute'))
        if key not in self.named_macro_calls:
            calls = {}
            for expression, _ in macro_calls(self, by_kind=kinds):
                calls.setdefault(expression.value, []).append(expression)
            if len(self.named_macro_calls) >= 4:
                del self.named_macro_calls[next(iter(self.named_macro_calls))]
            self.named_macro_calls[key] = calls
        self.named_macro_kinds = kinds
        self.last_named_macro_calls = self.named_macro_calls[key]
        return self.last_named_macro_calls.get(name, ())

    @functools.cached_property
    def scope_macro_invocations(self):
        invocations = {}
        for node in self.by_kind.get('macro_invocation', ()):
            invocations.setdefault(self.scope_of.get(node.id), []).append(node)
        return invocations

    @functools.cached_property
    def has_local_globs(self):
        return any(g.target.startswith(('crate::', 'self::', 'super::'))
                   for scope in self.scopes for g in scope.globs)

    @functools.cached_property
    def scope_binding_effects(self):
        effects = {}
        for index, scope in enumerate(self.scopes):
            attributed = macros = False
            for bindings in scope.bindings.values():
                for binding in bindings:
                    macros |= binding.kind == 'macro'
                    if binding.kind not in ('module', 'function'):
                        attributed |= bool(self.attrs(binding.node))
            effects[index] = attributed, macros
        return effects

    @functools.cached_property
    def macro_invocation_sites(self):
        sites = {}
        for invocation, arguments in macro_calls(self):
            definition = self.macro_definition_at(invocation)
            if definition is None:
                continue
            rules = [child for child in definition.named_children if child.type == 'macro_rule']
            selected = (macro_matching_rule(self, definition, arguments)
                        if len(rules) != 1 else rules[0])
            if selected is not None:
                sites.setdefault(definition.id, {}).setdefault(selected.id, set()).add(invocation.start)
        return sites

    def disabled(self, node):
        pending = []
        result = False
        while node is not None:
            if node.id in self.disabled_nodes:
                result = self.disabled_nodes[node.id]
                break
            pending.append(node.id)
            owner = node
            if (node.type == 'inner_attribute_item'
                    or node.type in COMMENTS and self.text(node).startswith(('//!', '/*!'))):
                owner = node.parent
            elif node.type == 'attribute_item':
                owner = node.next_named_sibling
                while owner is not None and owner.type in COMMENTS | {'attribute_item', 'inner_attribute_item'}:
                    owner = owner.next_named_sibling
            attributes = list(self.attrs(owner))
            while attributes:
                attribute = attributes.pop()
                if len(attribute) != 2 or attribute[1].kind != 'group':
                    continue
                if ident(attribute[0].value) == 'cfg':
                    if cfg_predicate_value(attribute[1].children) is False:
                        result = True
                        break
                elif ident(attribute[0].value) == 'cfg_attr':
                    branches = split_tokens(attribute[1].children)
                    if branches and cfg_predicate_value(branches[0]) is True:
                        attributes.extend(branches[1:])
            if result:
                break
            node = node.parent
        for node_id in pending:
            self.disabled_nodes[node_id] = result
        return result

    def conditional(self, node):
        return any(a and ident(a[0].value) in ('cfg', 'cfg_attr') for a in self.attrs(node))

    def generated(self, node):
        known = {'cfg', 'cfg_attr', 'path', 'doc', 'allow', 'warn', 'deny', 'forbid',
                 'expect', 'test', 'should_panic', 'ignore', 'inline', 'cold', 'must_use',
                 'deprecated', 'track_caller', 'repr', 'non_exhaustive',
                 'no_std', 'no_main', 'crate_type', 'crate_name', 'recursion_limit',
                 'feature', 'windows_subsystem', 'type_length_limit'}
        known.update({'link', 'used', 'no_mangle', 'export_name', 'link_name',
                      'link_section', 'automatically_derived'})
        pending = list(self.attrs(node))
        while pending:
            attribute = pending.pop()
            if not attribute:
                continue
            name = ident(attribute[0].value)
            builtin = self.builtin_attribute(name, node.start_byte)
            if name == 'unsafe' and builtin and len(attribute) == 2 and attribute[1].value == '(':
                pending.extend(split_tokens(attribute[1].children))
                continue
            if name in ('macro_export', 'macro_use') and builtin and (len(attribute) == 1 or (
                    len(attribute) == 2 and attribute[1].kind == 'group'
                    and attribute[1].value == '(')):
                continue
            if name == 'cfg_attr' and builtin:
                if len(attribute) != 2 or attribute[1].value != '(':
                    return True
                branches = split_tokens(attribute[1].children)
                if branches and cfg_predicate_value(branches[0]) is not False:
                    pending.extend(branches[1:])
                continue
            if name == 'default' and builtin and node.type == 'enum_variant' and len(attribute) == 1:
                continue
            if name == 'derive' and builtin and len(attribute) == 2 and attribute[1].value == '(':
                derives = split_tokens(attribute[1].children)
                if derives and all(self.builtin_derive(token_key(derive), node.start_byte)
                                   for derive in derives):
                    continue
            if not (name in known and builtin and (len(attribute) == 1 or attribute[1].value != '::')) and not token_key(attribute).startswith(('rustfmt::', 'clippy::')):
                return True
        return False

    def builtin_attribute(self, name, position):
        if self.visible(name, position, namespace='macro'):
            return False
        key = (name, position)
        if key in self.active_attributes:
            return True
        self.active_attributes.add(key)
        try:
            scope = self.scope_at(position)
            while scope is not None:
                if any(not self.attribute_glob_absent(binding, name, set())
                       for binding in self.scopes[scope].globs):
                    return False
                if any(self.macro_imported_bindings(binding, name)
                       for binding in self.macro_imports.get(scope, ())
                       if binding.node is not None and binding.node.start_byte != position
                       and (binding.kind != 'module' or binding.node.end_byte <= position)):
                    return False
                scope = self.scopes[scope].parent
            return True
        finally:
            self.active_attributes.remove(key)

    def attribute_glob_absent(self, binding, name, active):
        key = (binding.scope, binding.target)
        if key in active or len(active) >= 64:
            return False
        module = self.module_scope(binding.target.removesuffix('::*'), binding.scope, True, set())
        if module is None:
            return self.glob_supplies(binding, name, macro=True) is False
        current = self.scopes[module]
        if self.visible(name, current.node.start_byte + 1, module, 'macro'):
            return False
        owner = current.node.parent
        if self.conditional(owner) or self.generated(owner):
            return False
        if any(self.scope_binding_effects[module]):
            return False
        if any(not self.macro_standard(self.expr(node))
               for node in self.scope_macro_invocations.get(module, ())):
            return False
        active.add(key)
        try:
            return all(self.attribute_glob_absent(glob, name, active) for glob in current.globs)
        finally:
            active.remove(key)

    def builtin_derive(self, path, position):
        modules = {'Clone': 'clone', 'Copy': 'marker', 'Debug': 'fmt', 'Default': 'default',
                   'PartialEq': 'cmp', 'Eq': 'cmp', 'PartialOrd': 'cmp', 'Ord': 'cmp', 'Hash': 'hash'}
        name = path.split('::')[-1]
        if name not in modules:
            return False
        resolved = self.resolve(path, position)
        if resolved in ('::std::' + modules[name] + '::' + name,
                        '::core::' + modules[name] + '::' + name):
            return True
        if path != name or resolved != name or self.visible(name, position):
            return False
        scope = self.scope_at(position)
        while scope is not None:
            if self.scopes[scope].globs:
                return False
            if any(any(a and a[0].value == 'macro_use' for a in self.attrs(b.node))
                   for bindings in self.scopes[scope].bindings.values() for b in bindings):
                return False
            scope = self.scopes[scope].parent
        return not self.enclosing_expansion(position)

    def _index_scopes(self):
        if self.root is None:
            return
        stack = [(self.root, None)]
        while stack:
            node, parent = stack.pop()
            if node.type in SCOPES:
                index = len(self.scopes)
                module = index if node.type == 'source_file' or (
                    node.type == 'declaration_list' and node.parent.type == 'mod_item') else (
                        self.scopes[parent].module if parent is not None else index)
                self.scopes.append(Scope(node, parent, module, {}, []))
                self.scope_nodes[node.id] = index
                parent = index
            self.scope_of[node.id] = parent
            if node.type not in ('macro_definition', 'token_tree'):
                stack.extend((child, parent) for child in reversed(node.named_children))

    def scope_at(self, position):
        if not self.scopes:
            return None
        # The parser finds the smallest named node at the requested byte offset.
        position = min(max(position, 0), len(self.data))
        node = self.root.named_descendant_for_byte_range(position, position)
        while node is not None and node.id not in self.scope_of:
            node = node.parent
        return self.scope_of.get(node.id, 0) if node else 0

    def outer_scope(self, node):
        scope = self.scope_of.get(node.id, 0)
        return self.scopes[scope].parent if node.id in self.scope_nodes else scope

    def add(self, binding):
        if binding.scope is not None:
            self.scopes[binding.scope].bindings.setdefault(binding.name, []).append(binding)

    def pattern_names(self, node):
        result, pending = [], [node] if node is not None else []
        while pending:
            current = pending.pop()
            if current.type in ('identifier', 'shorthand_field_identifier'):
                result.append(ident(self.text(current)))
            elif current.type not in ('scoped_identifier', 'scoped_type_identifier', 'type_identifier',
                                      'generic_type', 'remaining_field_pattern'):
                if current.type == 'field_pattern':
                    children = [field(current, 'pattern') or field(current, 'name')]
                else:
                    excluded = field(current, 'type') if current.type == 'tuple_struct_pattern' else field(current, 'condition') if current.type == 'match_pattern' else None
                    children = [child for child in current.named_children if child != excluded]
                pending.extend(reversed([child for child in children if child is not None]))
        return result

    def _index_bindings(self):
        item_types = {'function_item': 'function', 'mod_item': 'module', 'struct_item': 'type',
                      'enum_item': 'type', 'type_item': 'type', 'trait_item': 'type',
                      'union_item': 'type', 'const_item': 'value', 'static_item': 'value',
                      'macro_definition': 'macro'}
        for node in self.nodes:
            if node.id not in self.scope_of or self.disabled(node):
                continue
            scope = self.scope_of[node.id]
            conditional = self.conditional(node)
            if node.type in item_types:
                name = field(node, 'name')
                if name:
                    target = self.scope_nodes.get(field(node, 'body').id) if (
                        node.type == 'mod_item' and field(node, 'body')) else node
                    self.add(Binding(ident(self.text(name)), item_types[node.type], self.outer_scope(node),
                                     node.start_byte if node.type == 'macro_definition' else 0,
                                     self.scopes[self.outer_scope(node)].node.end_byte,
                                     target, node, conditional))
            elif node.type == 'use_declaration':
                argument = field(node, 'argument')
                for path, name in use_bindings(argument, self):
                    binding = Binding(name, 'use', scope, 0, self.scopes[scope].node.end_byte,
                                      path, node, conditional)
                    if name == '*':
                        self.scopes[scope].globs.append(binding)
                    else:
                        self.add(binding)
            elif node.type == 'extern_crate_declaration':
                name, alias = field(node, 'name'), field(node, 'alias')
                if name:
                    self.add(Binding(ident(self.text(alias or name)), 'extern', scope, 0,
                                     self.scopes[scope].node.end_byte, ident(self.text(name)), node, conditional))
            elif node.type in ('let_declaration', 'let_condition', 'for_expression', 'match_arm'):
                conditional = conditional or bool(self.attrs(node))
                pattern = field(node, 'pattern')
                value = field(node, 'value')
                target_scope = scope
                start = node.end_byte
                binding_end = self.scopes[target_scope].node.end_byte
                if node.type == 'match_arm':
                    start = node.start_byte
                    value = None
                elif node.type == 'for_expression':
                    body = field(node, 'body')
                    start = body.start_byte if body else node.end_byte
                elif node.type == 'let_condition':
                    parent = node.parent
                    while parent and parent.type not in ('if_expression', 'while_expression', 'match_arm'):
                        parent = parent.parent
                    target_scope = self.scope_of.get(parent.id, scope) if parent else scope
                    start = value.end_byte if value else node.end_byte
                    body = (field(parent, 'consequence') or field(parent, 'body')) if parent else None
                    binding_end = body.end_byte if body else self.scopes[target_scope].node.end_byte
                for name in self.pattern_names(pattern):
                    self.add(Binding(name, 'let', target_scope, start,
                                     binding_end, value, node, conditional))
            elif node.type in ('parameter', 'closure_parameters'):
                if node.type == 'closure_parameters':
                    patterns = [n for n in node.named_children if n.type != 'parameter']
                else:
                    patterns = [field(node, 'pattern')]
                for pattern in patterns:
                    for name in self.pattern_names(pattern):
                        self.add(Binding(name, 'parameter', scope, 0,
                                         self.scopes[scope].node.end_byte, None, node))
            elif node.type in ('type_parameter', 'const_parameter'):
                name = field(node, 'name')
                if name:
                    self.add(Binding(ident(self.text(name)), 'type', scope, 0,
                                     self.scopes[scope].node.end_byte, None, node))

    def visible(self, name, position, scope=None, namespace=None, charge_work=None):
        scope = self.scope_at(position) if scope is None else scope
        crossed_function = False
        while scope is not None:
            bindings = self.scopes[scope].bindings.get(name, ())
            if charge_work is not None and not charge_work(1 + len(bindings)):
                return []
            candidates = [b for b in bindings
                          if b.start <= position < b.end]
            if namespace == 'type' or crossed_function:
                candidates = [b for b in candidates if b.kind not in ('let', 'parameter')]
            if crossed_function:
                candidates = [b for b in candidates if b.node is None or b.node.type not in (
                    'type_parameter', 'const_parameter')]
            if namespace == 'value':
                candidates = [b for b in candidates if b.kind != 'module' and (b.kind != 'type' or b.node is not None
                              and b.node.type == 'struct_item' and field(b.node, 'body') is not None
                              and field(b.node, 'body').type == 'ordered_field_declaration_list')]
                if self.scopes[scope].node.type == 'declaration_list' and self.scopes[scope].node.parent.type in ('impl_item', 'trait_item'):
                    candidates = [b for b in candidates if b.kind not in ('value', 'function')]
            if namespace == 'macro':
                candidates = [b for b in candidates if b.kind in ('macro', 'use', 'extern')]
            if candidates:
                lets = [b for b in candidates if b.kind == 'let']
                if lets:
                    latest = max(lets, key=lambda b: b.start)
                    if not latest.conditional:
                        return [latest]
                    if all(b.conditional for b in candidates) and self.scopes[scope].parent is not None:
                        candidates += self.visible(name, position, self.scopes[scope].parent, namespace,
                                                   charge_work=charge_work)
                return candidates
            if self.scopes[scope].node.type == 'declaration_list' and self.scopes[scope].node.parent.type == 'mod_item':
                break
            if self.scopes[scope].node.type == 'function_item':
                parent = self.scopes[scope].parent
                crossed_function = parent is not None and self.scopes[parent].node.type == 'block'
            scope = self.scopes[scope].parent
        return []

    def module_scope(self, path, scope, crate_root, active):
        parts = [ident(p) for p in path.split('::') if p]
        current = self.scopes[scope].module
        if path.startswith('::'):
            return None
        if parts and parts[0] == 'crate':
            if not crate_root:
                return None
            current, parts = 0, parts[1:]
        elif parts and parts[0] == 'self':
            parts = parts[1:]
        elif parts and parts[0] != 'super':
            bindings = self.visible(parts[0], self.scopes[scope].node.start_byte + 1, scope, 'type')
            modules = [b for b in bindings if b.kind == 'module' and isinstance(b.target, int)]
            if bindings:
                if len(bindings) != 1 or len(modules) != 1 or modules[0].conditional:
                    return None
                current, parts = modules[0].target, parts[1:]
        while parts and parts[0] == 'super':
            parent = self.scopes[current].parent
            if parent is None:
                return None
            current = self.scopes[parent].module
            parts = parts[1:]
        for part in parts:
            bindings = self.scopes[current].bindings.get(part, ())
            modules = [b for b in bindings if b.kind == 'module' and isinstance(b.target, int)]
            aliases = [b for b in bindings if b.kind == 'use' and not b.conditional]
            if not modules and len(aliases) == 1:
                alias = aliases[0]
                key = ('module', current, alias.target)
                if key in active or len(active) > 128:
                    return None
                active.add(key)
                target = self.module_scope(alias.target, alias.scope, crate_root, active)
                active.remove(key)
                if target is None:
                    return None
                current = target
                continue
            if len(modules) != 1 or modules[0].conditional:
                return None
            current = modules[0].target
        return current

    def glob_supplies(self, binding, name, crate_root=True, active=None, macro=False):
        key = (binding.scope, binding.target, name, crate_root, macro)
        if key in self.glob_cache:
            return self.glob_cache[key]
        active = set() if active is None else active
        if key in active or len(active) > 128:
            return None
        budget_hits = self.resolve_budget_hits
        active.add(key)
        path = binding.target.removesuffix('::*')
        root = path.lstrip(':').split('::')[0]
        root_bindings = self.visible(root, binding.node.start_byte if binding.node else 0,
                                     0 if path.startswith('::') else binding.scope, 'type')
        if root_bindings and not any(b.kind == 'module' for b in root_bindings):
            canonical = self.resolve(path, binding.node.start_byte if binding.node else 0,
                                     crate_root, binding.scope)
            if isinstance(canonical, str) and (canonical.startswith(('::std::', '::core::', '::alloc::'))
                                               or canonical in ('::std', '::core', '::alloc')):
                path = canonical
            elif root in ('std', 'core', 'alloc') or any(
                    b.kind == 'extern' for b in root_bindings):
                active.remove(key)
                if self.resolve_budget_hits == budget_hits:
                    self.glob_cache[key] = None
                return None
        if path in ('std::fs', '::std::fs') and name in READERS | {'File'}:
            result = '::std::fs::' + name
        elif path in ('std::path', '::std::path') and name in ('Path', 'PathBuf'):
            result = '::std::path::' + name
        elif path in ('std', '::std', 'core', '::core') and name in (
                'fs', 'path', 'io', 'fmt', 'env', 'mem', 'hint'):
            result = '::' + path.lstrip(':') + '::' + name
        elif path.startswith(('::std', '::core', 'std', 'core')):
            root = path.lstrip(':').split('::')[0]
            if path.startswith('::') or not self.visible(root, binding.node.start_byte, binding.scope):
                absent_crate = (path in ('std::fmt', '::std::fmt', 'core::fmt', '::core::fmt')
                                and name in ('std', 'core', 'alloc'))
                result = False if absent_crate or path in ('std', '::std', 'core', '::core',
                                            'core::prelude', '::core::prelude',
                                            'core::convert', '::core::convert',
                                            'std::io::prelude', '::std::io::prelude',
                                            'std::io', '::std::io',
                                            'std::fs', '::std::fs', 'std::path', '::std::path') else None
            else:
                result = None
        elif path.startswith(('alloc::', '::alloc::')) or path in ('alloc', '::alloc'):
            result = False
        else:
            module = self.module_scope(path, binding.scope, crate_root, active)
            if module is None:
                result = None
            elif self.visible(name, self.scopes[module].node.start_byte + 1, module,
                              'macro' if macro else None):
                result = self.resolve(name, self.scopes[module].node.start_byte + 1,
                                      crate_root, module, macro=macro)
            else:
                results = [self.glob_supplies(b, name, crate_root, active, macro=macro)
                           for b in self.scopes[module].globs if (b.scope, b.target) != (binding.scope, binding.target)]
                module_node = self.scopes[module].node.parent
                generated = (self.conditional(module_node) or self.generated(module_node)
                             or any(self.scope_binding_effects[module]))
                generated = generated or any(b.target in ('std::io::*', '::std::io::*')
                                             for b in self.scopes[module].globs)
                generated = generated or any(not self.macro_standard(self.expr(n), crate_root)
                                            for n in self.scope_macro_invocations.get(module, ()))
                result = None if generated or any(v is None for v in results) else next((v for v in results if v),
                                                                                      None if results else False)
        active.remove(key)
        if self.resolve_budget_hits == budget_hits:
            self.glob_cache[key] = result
        return result

    def resolve(self, path, position, crate_root=True, scope=None, active=None, macro=False):
        """Return a canonical item path, or None when bindings are uncertain."""
        scope = self.scope_at(position) if scope is None else scope
        key = (path, scope, position, crate_root, macro)
        if key in self.resolve_cache:
            return self.resolve_cache[key]
        if key in self.resolving:
            return None
        if len(self.resolving) >= 128:
            self.resolve_budget_hits += 1
            self.uncertainties.add('Rust use bindings exceeded their nesting budget')
            return None
        budget_hits = self.resolve_budget_hits
        active = set() if active is None else active
        cycle = (path, scope)
        if cycle in active or scope is None:
            return None
        active.add(cycle)
        absolute = path.startswith('::')
        parts = [ident(p) for p in path.split('::') if p]
        if not parts:
            return None
        self.resolving.add(key)
        name = parts[0]
        rest = '::'.join(parts[1:])
        namespace = 'type' if rest or name in ('std', 'core', 'alloc') else 'macro' if macro else 'value'
        found = self.visible(name, position, 0 if absolute else scope, namespace)
        if absolute:
            found = [b for b in found if b.kind == 'extern']
        elif not found and name in ('std', 'core', 'alloc'):
            found = [b for b in self.scopes[0].bindings.get(name, ()) if b.kind in ('extern', 'module')]
        if found:
            results = []
            for binding in found:
                if binding.conditional and len(found) == 1:
                    results.append(None)
                if binding.kind == 'extern':
                    value = '::' + binding.target
                elif binding.kind == 'use':
                    if binding.target == name and name in ('std', 'core', 'alloc'):
                        value = '::' + name
                    elif rest:
                        value = self.resolve(binding.target + '::' + rest, binding.node.start_byte,
                                             crate_root, binding.scope, active, macro=macro)
                        results.append(value)
                        continue
                    else:
                        value = self.resolve(binding.target, binding.node.start_byte, crate_root, binding.scope, active, macro=macro)
                elif binding.kind == 'module' and rest and isinstance(binding.target, int):
                    module_position = self.scopes[binding.target].node.start_byte + 1
                    if not self.scopes[binding.target].bindings.get(rest.split('::')[0]) and not self.scopes[binding.target].globs:
                        value = None
                    else:
                        value = self.resolve(rest, module_position, crate_root, binding.target, active, macro=macro)
                    results.append(value)
                    continue
                elif binding.kind == 'let' and binding.target and binding.target.type in (
                        'identifier', 'scoped_identifier', 'generic_function'):
                    value = self.resolve(self.path(binding.target), binding.target.start_byte,
                                         crate_root, binding.scope, active)
                elif binding.kind == 'function':
                    value = ('function', binding.node.id)
                else:
                    value = None
                results.append(value + ('::' + rest if rest else '') if isinstance(value, str) else value)
            result = results[0] if results and all(v == results[0] for v in results) else None
            check = scope
            while not absolute and check is not None and check not in {b.scope for b in found}:
                if any(self.glob_supplies(b, name, crate_root, macro=macro and not rest) is None for b in self.scopes[check].globs
                       if b.node is None or b.node.start_byte != position):
                    result = None
                    break
                check = self.scopes[check].parent
        else:
            globs = []
            check = scope
            while check is not None:
                globs.extend(self.scopes[check].globs)
                if check == self.scopes[check].module:
                    break
                check = self.scopes[check].parent
            import_root = name in ('std', 'core', 'alloc') and position in self.use_positions
            supplies = [] if absolute or import_root else [self.glob_supplies(b, name, crate_root, macro=macro and not rest) for b in globs]
            if any(value is None for value in supplies):
                result = None
            elif any(supplies):
                values = {v for v in supplies if v}
                result = next(iter(values)) if len(values) == 1 else None
                if rest:
                    result = result + '::' + rest if isinstance(result, str) else None
            elif name in ('std', 'core', 'alloc'):
                result = '::' + '::'.join(parts)
            elif name in ('String', 'Vec', 'Box', 'Option', 'Result', 'Some', 'None', 'Ok', 'Err'):
                result = '::std::' + {
                    'String': 'string::String', 'Vec': 'vec::Vec', 'Box': 'boxed::Box',
                    'Option': 'option::Option', 'Result': 'result::Result',
                    'Some': 'option::Option::Some', 'None': 'option::Option::None', 'Ok': 'result::Result::Ok',
                    'Err': 'result::Result::Err',
                }[name]
                if rest:
                    result += '::' + rest
            elif name in ('crate', 'self', 'super') and rest:
                parent_path, _, final = path.rpartition('::')
                module = self.module_scope(parent_path, scope, crate_root, active)
                result = self.resolve(final, self.scopes[module].node.start_byte + 1,
                                      crate_root, module, active, macro=macro) if module is not None else None
            else:
                result = path
        active.remove(cycle)
        self.resolving.remove(key)
        if self.resolve_budget_hits == budget_hits:
            self.resolve_cache[key] = result
        return result

    @functools.cached_property
    def macro_imports(self):
        imports = {}
        for index, scope in enumerate(self.scopes):
            for bindings in scope.bindings.values():
                for binding in bindings:
                    if self.has_macro_use(binding):
                        imports.setdefault(index, []).append(binding)
        return imports

    def has_macro_use(self, binding):
        pending = list(self.attrs(binding.node))
        imported = False
        while pending:
            attribute = pending.pop()
            if not attribute:
                continue
            if ident(attribute[0].value) == 'macro_use':
                imported = True
            if (ident(attribute[0].value) == 'cfg_attr' and len(attribute) == 2
                    and attribute[1].kind == 'group'):
                branches = split_tokens(attribute[1].children)
                if branches and cfg_predicate_value(branches[0]) is not False:
                    pending.extend(branches[1:])
        return imported

    def macro_imported_bindings(self, binding, name):
        if binding.kind != 'module' or not isinstance(binding.target, int):
            return [(None, True)]
        candidates = []
        for child in self.scopes[binding.target].bindings.get(name, ()):
            if child.kind == 'macro':
                candidates.append((child.node.end_byte, child.node, child.conditional))
        for child in self.macro_imports.get(binding.target, ()):
            if child.kind == 'macro' and child.name == name:
                continue
            candidates.extend((child.node.end_byte, node, conditional)
                              for node, conditional in self.macro_imported_bindings(child, name))
        if not candidates:
            return []
        latest = max(start for start, _, _ in candidates)
        return [(node, conditional or binding.conditional)
                for start, node, conditional in candidates if start == latest]

    def macro_exported(self, definition):
        return any(attribute and ident(attribute[0].value) == 'macro_export'
                   for attribute in self.attrs(definition))

    @functools.cached_property
    def exported_macro_definitions(self):
        definitions = {}
        for node in self.by_kind.get('macro_definition', ()):
            if self.macro_exported(node) and not self.disabled(node) and not self.conditional(node):
                definitions.setdefault(self.path(field(node, 'name')), []).append(node)
        return definitions

    def macro_definition_at(self, expression):
        name = expression.value
        if '::' in name:
            qualifier, _, final = name.rpartition('::')
            if qualifier in ('crate', '$crate'):
                definitions = self.exported_macro_definitions.get(final, ())
                if len(definitions) == 1:
                    return definitions[0]
            return None

        scope = self.scope_at(expression.start)
        while scope is not None:
            current = self.scopes[scope]
            if current.globs:
                return None
            candidates = [(b.start, b.node, b.conditional or b.kind != 'macro')
                          for b in current.bindings.get(name, ())
                          if b.start <= expression.start < b.end and b.kind in ('macro', 'use', 'extern')]
            for binding in self.macro_imports.get(scope, ()):
                if (binding.node is None
                        or binding.kind == 'module' and binding.node.end_byte > expression.start):
                    continue
                candidates.extend((binding.node.end_byte, node, conditional)
                                  for node, conditional in self.macro_imported_bindings(binding, name))
            if candidates:
                latest = max(start for start, _, _ in candidates)
                bindings = [(node, conditional) for start, node, conditional in candidates if start == latest]
                return bindings[-1][0] if len(bindings) == 1 and not bindings[0][1] else None
            scope = current.parent
        return None

    def macro_standard(self, expression, crate_root=True):
        name = expression.value.split('::')[-1]
        resolved = self.resolve(expression.value, expression.start, crate_root, macro=True)
        if isinstance(resolved, str) and resolved.startswith(('::std::', '::core::')):
            name = resolved.split('::')[-1]
        if name not in STANDARD_MACROS:
            return False
        if resolved in ('::std::fmt::' + name, '::std::io::' + name) and name in ('write', 'writeln'):
            return True
        if expression.value == name:
            scope = self.scope_at(expression.start)
            while scope is not None:
                if any(self.macro_imported_bindings(b, name)
                       for b in self.macro_imports.get(scope, ())
                       if b.node is not None
                       and (b.kind != 'module' or b.node.end_byte <= expression.start)):
                    return False
                bindings = [b for b in self.scopes[scope].bindings.get(name, ())
                            if b.start <= expression.start and b.kind in ('macro', 'use')]
                if bindings:
                    if any(b.kind == 'macro' for b in bindings):
                        return False
                    break
                scope = self.scopes[scope].parent
            if name in ('write', 'writeln') and not crate_root and not self.visible(name, expression.start):
                return False
        if expression.value == name:
            return resolved == name or resolved in ('::std::' + name, '::core::' + name)
        return resolved in ('::std::' + name, '::core::' + name)

    def enclosing_expansion(self, position):
        if self.expansion_scopes is None:
            self.expansion_scopes = {}
            for node in self.by_kind.get('macro_invocation', ()):
                expression = self.expr(node)
                if expression.value == 'env' and not self.visible('env', node.start_byte):
                    continue
                if (expression.value in ('stringify', 'cfg')
                        and not self.visible(expression.value, node.start_byte) and self.has_local_globs):
                    continue
                if expression.value.split('::')[-1] == 'include' or not self.macro_standard(expression):
                    scope = self.scope_of.get(node.id)
                    self.expansion_scopes.setdefault(scope, []).append(node.end_byte)
        scope = self.scope_at(position)
        while scope is not None:
            if any(end <= position for end in self.expansion_scopes.get(scope, ())):
                return True
            if self.scopes[scope].node.type == 'declaration_list' and self.scopes[scope].node.parent.type == 'mod_item':
                break
            scope = self.scopes[scope].parent
        return False

    def foreign_glob(self, position):
        scope = self.scope_at(position)
        while scope is not None:
            for glob in self.scopes[scope].globs:
                root = glob.target.lstrip(':').split('::')[0]
                if root in ('std', 'core', 'alloc') and self.resolve(
                        ('::' if glob.target.startswith('::') else '') + root,
                        glob.node.start_byte, True) != '::' + root:
                    return True
            if scope == self.scopes[scope].module:
                break
            scope = self.scopes[scope].parent
        return False

    def path(self, node):
        if node is None:
            return ''
        if node.id in self.path_cache:
            return self.path_cache[node.id]
        pending, parts = [node], []
        while pending:
            current = pending.pop()
            if current is None:
                continue
            if isinstance(current, str):
                parts.append(current)
                continue
            if current.id in self.path_cache:
                parts.append(self.path_cache[current.id])
                continue
            if current.type == 'generic_function':
                pending.append(field(current, 'function'))
            elif current.type in ('generic_type', 'generic_type_with_turbofish'):
                pending.append(field(current, 'type'))
            elif current.type in ('scoped_identifier', 'scoped_type_identifier'):
                pending.extend((field(current, 'name'), '::', field(current, 'path')))
            else:
                parts.append(ident(self.text(current)))
        result = ''.join(parts)
        if node.id not in self._path_prefixes:
            self.path_cache[node.id] = result
        return result

    def expr(self, node):
        if not getattr(self, '_expressions_built', False):
            self._expressions_built = True
            for child in reversed(self.nodes):
                if child.id not in self._expression_prefixes:
                    self._expr(child)
        return self._expr(node)

    def _expr(self, node):
        if node is None:
            return Expr('unknown')
        if node.id in self.expressions:
            return self.expressions[node.id]
        chain, current = [], node
        while current is not None and current.type == 'call_expression' and current.id not in self.expressions:
            function = field(current, 'function')
            if function is None or function.type != 'field_expression':
                break
            chain.append(current)
            current = field(function, 'value')
        if len(chain) > 1:
            self.expr(current)
            for method in reversed(chain[1:]):
                self.expr(method)
        kind, value, args = node.type, '', ()
        if kind in LITERALS:
            kind, value = 'literal', self.text(node)
        elif kind in ('identifier', 'scoped_identifier', 'generic_function'):
            function = field(node, 'function') if kind == 'generic_function' else None
            if function is not None and function.type == 'field_expression':
                result = replace(self.expr(function), node=node, start=node.start_byte, end=node.end_byte)
                if node.id not in self._expression_prefixes:
                    self.expressions[node.id] = result
                return result
            kind, value = 'name', self.path(node)
        elif kind in ('integer_literal', 'float_literal', 'boolean_literal'):
            kind, value = 'number', self.text(node)
        elif kind == 'macro_invocation':
            value = self.path(field(node, 'macro'))
            body = next((n for n in node.named_children if n.type == 'token_tree'), None)
            args = macro_arguments(value, tokens(body, self), self.uncertainties) if body else ()
            kind = 'macro'
        elif kind == 'call_expression':
            function = field(node, 'function')
            if function and function.type == 'generic_function':
                function = field(function, 'function')
            arguments = field(node, 'arguments')
            args = tuple(self.expr(n) for n in arguments.named_children if n.type not in COMMENTS) if arguments else ()
            if function and function.type == 'field_expression':
                kind, value = 'method', self.text(field(function, 'field'))
                args = (self.expr(field(function, 'value')),) + args
            else:
                kind, value = 'call', self.path(function)
        elif kind in ('reference_expression', 'parenthesized_expression', 'try_expression',
                      'unary_expression', 'type_cast_expression'):
            original_kind = kind
            kind = 'borrow'
            child = field(node, 'value') or field(node, 'argument')
            args = (self.expr(child or (node.named_children[0] if node.named_children else None)),)
            if original_kind == 'type_cast_expression':
                kind = 'cast'
            elif original_kind == 'unary_expression':
                value = next((self.text(n) for n in node.children if not n.is_named), '')
                if value != '*':
                    kind = 'unary'
        elif kind in ('array_expression', 'tuple_expression', 'unit_expression'):
            kind = 'array' if kind == 'array_expression' else 'tuple'
            args = tuple(self.expr(n) for n in node.named_children if n.type not in COMMENTS)
        elif kind in ('binary_expression', 'assignment_expression', 'compound_assignment_expr'):
            value = self.text(field(node, 'operator'))
            if not value:
                value = next((self.text(n) for n in node.children if not n.is_named), '=')
            kind = 'assign' if kind != 'binary_expression' else 'binary'
            args = (self.expr(field(node, 'left')), self.expr(field(node, 'right')))
        elif kind == 'field_expression':
            kind, value = 'field', self.text(field(node, 'field'))
            args = (self.expr(field(node, 'value')),)
        elif kind in ('block', 'closure_expression', 'if_expression', 'match_expression',
                      'for_expression', 'while_expression', 'loop_expression', 'let_declaration',
                      'let_condition', 'function_item', 'const_item', 'static_item', 'mod_item'):
            pass
        elif kind == 'expression_statement':
            kind = 'statement'
            args = tuple(self.expr(n) for n in node.named_children if n.type not in COMMENTS)
        else:
            kind = 'unknown'
            args = tuple(self.expr(n) for n in node.named_children
                         if n.type not in COMMENTS and n.id not in self._expression_prefixes)
        result = Expr(kind, value, args, node.start_byte, node.end_byte, node)
        if node.id not in self._expression_prefixes:
            self.expressions[node.id] = result
        return result


def unit(source):
    return _unit(str(getattr(source, 'original', source)))


class ParseCache:
    def __init__(self, maxsize=1024, maxbytes=16 * 1024 * 1024):
        self.maxsize = maxsize
        self.maxbytes = maxbytes
        self.cache_clear()

    def cache_clear(self):
        self.entries = OrderedDict()
        self.source_bytes = 0
        self.hits = 0
        self.misses = 0

    def cache_info(self):
        return ParseCacheInfo(self.hits, self.misses, self.maxsize, len(self.entries))

    def __call__(self, source):
        if source in self.entries:
            self.hits += 1
            self.entries.move_to_end(source)
            return self.entries[source]
        self.misses += 1
        parsed = RustUnit(source)
        size = len(parsed.data)
        if size <= self.maxbytes:
            while self.entries and (len(self.entries) >= self.maxsize
                                    or self.source_bytes + size > self.maxbytes):
                _, previous = self.entries.popitem(last=False)
                self.source_bytes -= len(previous.data)
            self.entries[source] = parsed
            self.source_bytes += size
        return parsed


ParseCacheInfo = namedtuple('ParseCacheInfo', 'hits misses maxsize currsize')
_unit = ParseCache()


def cfg_predicate_value(items):
    if len(items) != 2 or items[1].kind != 'group':
        return None
    name = ident(items[0].value)
    values = [cfg_predicate_value(part) for part in split_tokens(items[1].children)]
    if name == 'not' and len(values) == 1:
        return None if values[0] is None else not values[0]
    if name == 'all':
        return False if False in values else None if None in values else True
    if name == 'any':
        return True if True in values else None if None in values else False
    return None


def macro_discards_arguments(parsed, expression, arguments):
    definition = parsed.macro_definition_at(expression)
    if definition is not None:
        rules = [rule for rule in definition.named_children if rule.type == 'macro_rule']
        selected = macro_matching_rule(parsed, definition, arguments)
        if selected is not None:
            rules = [selected]
        if rules:
            for rule in rules:
                transcriber = field(rule, 'right')
                if transcriber is None or transcriber.has_error:
                    return False
                pending = list(tokens(transcriber, parsed))
                while pending:
                    token = pending.pop()
                    if token.value.startswith('$'):
                        return False
                    pending.extend(token.children)
            return True
    return False


def macro_tokens_opaque(parsed, expression, arguments):
    if macro_discards_arguments(parsed, expression, arguments):
        return True
    resolved = parsed.resolve(expression.value, expression.start, True, macro=True)
    name = resolved.split('::')[-1] if isinstance(resolved, str) else None
    if not parsed.macro_standard(expression):
        return False
    return (name in ('stringify', 'line', 'column', 'file', 'module_path')
            or name == 'concat' and all(arg.kind in ('literal', 'number') for arg in expression.args))


def macro_argument_tokens(parsed, expression, arguments):
    definition = parsed.macro_definition_at(expression)
    if definition is None:
        return None
    if macro_discards_arguments(parsed, expression, arguments):
        return ()

    def match(pattern, actual, depth=0):
        if depth >= 64:
            return None
        captures = {}
        index = cursor = 0
        while index < len(pattern):
            expected = pattern[index]
            if expected.value.startswith('$'):
                if (expected.value == '$' or index + 2 >= len(pattern)
                        or pattern[index + 1].value != ':'):
                    return None
                fragment = pattern[index + 2].value
                if fragment in ('tt', 'ident', 'literal'):
                    end = cursor + 1
                    if cursor >= len(actual):
                        return False
                    if fragment == 'ident' and actual[cursor].kind != 'identifier':
                        return False
                    if fragment == 'literal' and actual[cursor].kind != 'literal':
                        return None
                elif fragment in ('expr', 'expr_2021'):
                    if index + 3 == len(pattern):
                        end = len(actual)
                    elif pattern[index + 3].value in (',', ';', '=>'):
                        separator = pattern[index + 3].value
                        parts = split_tokens(actual[cursor:], separator)
                        end = cursor + len(parts[0]) if parts else cursor
                    else:
                        return None
                    if end == cursor or parse_tokens(actual[cursor:end]).kind in ('unknown', 'budget'):
                        return None
                else:
                    return None
                if expected.value in captures:
                    return None
                captures[expected.value] = tuple(actual[cursor:end])
                index += 3
                cursor = end
                continue
            if cursor >= len(actual):
                return False
            received = actual[cursor]
            if expected.value != received.value or (expected.kind == 'group') != (received.kind == 'group'):
                return False
            if expected.kind == 'group':
                nested = match(expected.children, received.children, depth + 1)
                if nested is None or nested is False:
                    return nested
                if captures.keys() & nested.keys():
                    return None
                captures.update(nested)
            index += 1
            cursor += 1
        return captures if cursor == len(actual) else False

    for rule in definition.named_children:
        if rule.type != 'macro_rule':
            continue
        matcher, transcriber = field(rule, 'left'), field(rule, 'right')
        if matcher is None or transcriber is None or matcher.has_error or transcriber.has_error:
            return None
        captures = match(tokens(matcher, parsed), arguments)
        if captures is None:
            return None
        if captures is False:
            continue
        used = set()
        pending = [tokens(transcriber, parsed)]
        while pending:
            group = pending.pop()
            for index, token in enumerate(group):
                if token.value.startswith('$'):
                    used.add(token.value)
                if not token.children:
                    continue
                if index >= 2 and group[index - 1].value == '!':
                    start = index - 2
                    while start >= 2 and group[start - 1].value == '::':
                        start -= 2
                    if start and group[start - 1].value == '::':
                        start -= 1
                    name = token_key(group[start:index - 1])
                    nested = Expr('macro', name, macro_arguments(name, token.children),
                                  group[start].start, token.end)
                    invocation = Expr('macro', name, nested.args, expression.start, expression.end)
                    if macro_tokens_opaque(parsed, nested, token.children):
                        nested_definition = parsed.macro_definition_at(nested)
                        if nested_definition is not None:
                            if nested_definition == parsed.macro_definition_at(invocation):
                                continue
                        elif parsed.macro_standard(nested) and parsed.macro_standard(invocation):
                            source_name = parsed.resolve(name, nested.start, True, macro=True)
                            invocation_name = parsed.resolve(name, invocation.start, True, macro=True)
                            if (isinstance(source_name, str) and isinstance(invocation_name, str)
                                    and source_name.split('::')[-1] == invocation_name.split('::')[-1]):
                                continue
                pending.append(token.children)
        return tuple(capture for name, capture in captures.items() if name in used)
    return None


def inactive_cfg_attr_index(parsed):
    cached = getattr(parsed, '_inactive_cfg_attr_index', None)
    if cached is not None:
        return cached
    inactive = []
    for attribute in parsed.by_kind.get('attribute', ()):
        pending = [tokens(attribute, parsed)]
        while pending:
            parts = pending.pop()
            if (len(parts) == 2 and ident(parts[0].value) == 'cfg_attr'
                    and parts[1].kind == 'group'):
                branches = split_tokens(parts[1].children)
                if branches and cfg_predicate_value(branches[0]) is False:
                    inactive.append((parts[1].start, parts[1].end))
                else:
                    pending.extend(branches[1:])

    merged = []
    for low, high in sorted(inactive):
        if merged and low <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(high, merged[-1][1]))
        else:
            merged.append((low, high))
    starts = [low for low, _ in merged]
    parsed._inactive_cfg_attr_index = starts, merged
    return starts, merged


def macro_calls(parsed, definitions=False, attributes=False, by_kind=None):
    by_kind = parsed.by_kind if by_kind is None else by_kind
    starts, merged = inactive_cfg_attr_index(parsed)

    def disabled(node):
        index = bisect.bisect_right(starts, node.start_byte) - 1
        return index >= 0 and node.start_byte < merged[index][1]

    roots = [(node, False) for node in by_kind.get('macro_invocation', ())]
    roots.extend((node, True) for node in by_kind.get('attribute', ()))
    if definitions:
        roots.extend((field(rule, 'right'), True)
                     for definition in by_kind.get('macro_definition', ())
                     if not parsed.disabled(definition)
                     for rule in definition.named_children if rule.type == 'macro_rule')
    for node, attribute in roots:
        if node is None:
            continue
        if parsed.disabled(node) or disabled(node):
            continue
        body = node if attribute else next((n for n in node.named_children if n.type == 'token_tree'), None)
        if body is None:
            continue
        restrictions = {}

        def restrict(expression, arguments, group):
            if parsed.macro_definition_at(expression) is None:
                return
            captures = macro_argument_tokens(parsed, expression, arguments)
            if captures is None:
                parsed.uncertainties.add('An unknown macro may read paths or generate bindings')
                captures = ()
            restrictions[group.id] = tuple((part[0].start, part[-1].end)
                                           for part in captures if part)

        if not attribute:
            invocation = parsed.expr(node)
            arguments = tokens(body, parsed)
            yield invocation, arguments
            if macro_tokens_opaque(parsed, invocation, arguments):
                continue
            restrict(invocation, arguments, body)
        pending = [(body, None)]
        while pending:
            group, inherited = pending.pop()
            ranges = restrictions.get(group.id, inherited)
            children = [n for n in group.children if n.type not in COMMENTS and not disabled(n)]
            if ranges is not None:
                children = [n for n in children if any(
                    low <= n.start_byte and n.end_byte <= high
                    or n.type == 'token_tree' and n.start_byte <= low and high <= n.end_byte
                    for low, high in ranges)]
            opaque = set()
            for index in range(len(children) - 2):
                name, bang, arguments = children[index:index + 3]
                if (name.type != 'identifier' or parsed.text(bang) != '!'
                        or arguments.type != 'token_tree'):
                    continue
                start = index
                while start >= 2 and parsed.text(children[start - 1]) == '::' and children[start - 2].type == 'identifier':
                    start -= 2
                if start and parsed.text(children[start - 1]) == '::':
                    start -= 1
                parts = tokens(arguments, parsed)
                value = ''.join(parsed.text(n) for n in children[start:index + 1])
                expression = Expr('macro', value, macro_arguments(value, parts, parsed.uncertainties),
                                  children[start].start_byte, arguments.end_byte, arguments)
                yield expression, parts
                if macro_tokens_opaque(parsed, expression, parts):
                    opaque.add(arguments.id)
                else:
                    restrict(expression, parts, arguments)
            if attributes:
                for index, child in enumerate(children[:-1]):
                    if parsed.text(child) != '#':
                        continue
                    offset = index + 1
                    if parsed.text(children[offset]) == '!':
                        offset += 1
                    if offset >= len(children):
                        continue
                    attribute = children[offset]
                    if (attribute.type == 'token_tree' and attribute.id not in opaque
                            and parsed.text(attribute).startswith('[')):
                        yield (Expr('attribute', start=child.start_byte, end=attribute.end_byte),
                               tokens(attribute, parsed))
            pending.extend((n, ranges) for n in children
                           if n.type == 'token_tree' and n.id not in opaque)


def use_bindings(node, parsed, prefix=''):
    pending = [(node, prefix, 0)] if node is not None else []
    while pending:
        node, prefix, depth = pending.pop()
        if node is None:
            continue
        if depth > 256:
            parsed.uncertainties.add('Rust use bindings exceeded their nesting budget')
            return
        kind = node.type
        if kind == 'scoped_use_list':
            path = parsed.path(field(node, 'path'))
            pending.append((field(node, 'list'), prefix + path + '::', depth + 1))
        elif kind == 'use_list':
            pending.extend((child, prefix, depth + 1) for child in reversed(node.named_children)
                           if child.type not in COMMENTS)
        elif kind == 'use_as_clause':
            path, alias = field(node, 'path'), field(node, 'alias')
            value = parsed.path(path)
            value = prefix.rstrip(':') if value == 'self' else prefix + value
            yield value, ident(parsed.text(alias))
        elif kind == 'use_wildcard':
            child = next(iter(node.named_children), None)
            yield prefix + (parsed.path(child) + '::' if child else '') + '*', '*'
        else:
            value = parsed.path(node)
            if value == 'self':
                value = prefix.rstrip(':')
            else:
                value = prefix + value
            yield value, value.split('::')[-1]


class Blanked(str):
    def __new__(cls, value, original):
        result = super().__new__(cls, value)
        result.original = original
        return result


def is_doc_comment(token):
    if token.startswith('//'):
        return token.startswith(('///', '//!')) and not token.startswith('////')
    return token.startswith(('/**', '/*!')) and not token.startswith('/***') and token != '/**/'


def blank_literals(text, comments_only=False):
    parsed = unit(text)
    spans = []
    for node in parsed.nodes:
        if node.type in COMMENTS:
            if not comments_only or not is_doc_comment(parsed.text(node)):
                spans.append((node.start_byte, node.end_byte))
        elif not comments_only and node.type in LITERALS:
            token = parsed.text(node)
            opening = token.find('"')
            closing = token.rfind('"')
            if opening >= 0 and closing > opening:
                spans.append((node.start_byte + opening + 1, node.start_byte + closing))
            elif node.type == 'char_literal':
                spans.append((node.start_byte + token.find("'") + 1, node.end_byte - 1))
    result = list(parsed.source)
    for start, end in spans:
        low, high = parsed.char(start), parsed.char(end)
        result[low:high] = ['\n' if c == '\n' else ' ' for c in parsed.source[low:high]]
    return Blanked(''.join(result), parsed.source)


def predicate_platform(items):
    for index, token in enumerate(items):
        name = ident(token.value)
        if name in ('windows', 'unix', 'target_os', 'target_vendor'):
            return True
        if name == 'target_family' and index + 2 < len(items) and items[index + 1].value == '=':
            if decode_literal(items[index + 2].value) in ('windows', 'unix'):
                return True
        if token.kind == 'group' and predicate_platform(token.children):
            return True
    return False


DOC_BUDGET_EXCEEDED = object()
DOC_FENCE_AMBIGUOUS = object()


def rust_doc_blocks(documentation, budget=None):
    """The Rust code blocks of `documentation`. Yields DOC_BUDGET_EXCEEDED when the scan
    exceeds the byte budget in `budget`, and DOC_FENCE_AMBIGUOUS for a fence-shaped line
    indented too deeply to close its block."""
    def opening(line):
        start = 0
        while start < len(line) and line[start] in ' \t':
            start += 1
        if start == len(line) or line[start] not in ('`', '~'):
            return None
        end = start + 1
        while end < len(line) and line[end] == line[start]:
            end += 1
        if end - start < 3:
            return None
        return line[start:end], line[end:], start

    def list_content_column(line, start):
        end = start
        if line[start:start + 1] in ('-', '+', '*'):
            end += 1
        else:
            while end < len(line) and '0' <= line[end] <= '9' and end - start < 9:
                end += 1
            if end == start or line[end:end + 1] not in ('.', ')'):
                return None
            end += 1
        if line[end:end + 1] != ' ':
            return None
        while end < len(line) and line[end] == ' ':
            end += 1
        return end

    def indented_code(lines):
        nonempty = [line for line in lines if line.strip()]
        margin = min((len(line) - len(line.lstrip(' ')) for line in nonempty), default=0)
        code = [line[margin:] for line in lines]
        first = opening(code[0]) if code else None
        last = opening(code[-1]) if code else None
        if (first and last and len(code) > 1 and first[2] == last[2] == 0
                and first[0][0] == last[0][0] and len(last[0]) >= len(first[0])
                and not last[1].strip() and first[1].strip() == 'rust'):
            return '\n'.join(code[1:-1])
        return '\n'.join(lines)

    if budget is not None:
        budget['scanned'] += len(documentation.encode('utf-8'))
        if budget['scanned'] > MAX_DOC_BYTES:
            budget['exceeded'] = True
            yield DOC_BUDGET_EXCEEDED
            return
    lines = []
    for source in documentation.splitlines():
        # Each block quote level is kept as an offset into the source line, so a line with
        # many '>' markers costs memory linear in its length.
        offsets = [0]
        start = 0
        while True:
            marker = start
            while marker < len(source) and source[marker] == ' ':
                marker += 1
            if marker - start > 3 or source[marker:marker + 1] != '>':
                break
            start = marker + 1
            if source[start:start + 1] == ' ':
                start += 1
            offsets.append(start)
        lines.append((source[start:], len(offsets) - 1, (source, offsets)))
    if not any('```' in line or '~~~' in line for line, _, _ in lines):
        yield documentation
        return
    block = None
    rust = False
    fallback = False
    unfenced = []
    indented = []
    list_indents = []
    previous_quote_depth = 0
    html_comment = False
    for line, quote_depth, (source, offsets) in lines:
        if block is not None and quote_depth > block_quote_depth:
            line = source[offsets[block_quote_depth]:]
            quote_depth = block_quote_depth
        if quote_depth != previous_quote_depth:
            list_indents = []
        previous_quote_depth = quote_depth
        expanded = line.expandtabs(4)
        columns = len(expanded) - len(expanded.lstrip(' '))
        if (block is not None and block_list_indent is not None
                and line.strip() and columns < block_list_indent):
            if rust:
                yield '\n'.join(block)
            block = None
        if block is not None and quote_depth < block_quote_depth:
            if rust:
                yield '\n'.join(block)
                fallback = True
            block = None
        if block is None and line.strip():
            while list_indents and columns < list_indents[-1]:
                list_indents.pop()
            content_column = list_content_column(expanded, columns)
            if content_column is not None:
                list_indents.append(content_column)
                line = ' ' * content_column + expanded[content_column:]
        if block is None:
            for marker in re.finditer(r'<!--|-->|`{3,}|~{3,}', line):
                if marker[0] == '<!--':
                    html_comment = True
                elif marker[0] == '-->':
                    html_comment = False
                elif html_comment:
                    yield DOC_FENCE_AMBIGUOUS
        match = opening(line)
        container_indent = list_indents[-1] if list_indents else 0
        indented_literal = (block is None and match is not None
                            and len(line[:match[2]].expandtabs(4)) > container_indent + 3)
        if indented_literal:
            match = None
        looks_like_fence = '```' in line or '~~~' in line
        if looks_like_fence and not indented_literal and (match is None or
                                 block is None and match[0][0] == '`' and '`' in match[1]):
            fallback = True
        if not looks_like_fence:
            unfenced.append(line)
        if block is None and match is None:
            expanded = line.expandtabs(4)
            if expanded.startswith('    '):
                indented.append(expanded[4:])
            elif not line.strip() and indented:
                indented.append('')
            elif indented:
                yield indented_code(indented)
                indented = []
        elif indented:
            yield indented_code(indented)
            indented = []
        if block is not None:
            closer = (match and match[0][0] == fence[0] and len(match[0]) >= len(fence)
                      and not match[1].strip())
            if closer and len(line[:match[2]].expandtabs(4)) > opener_columns + 3:
                # A closing fence is indented at most three columns past its opening fence, so
                # a deeper fence stays in the block. Container indentation can change that
                # reading, so the scan reports the fence as ambiguous.
                closer = False
                yield DOC_FENCE_AMBIGUOUS
            if closer:
                if rust:
                    yield '\n'.join(block)
                block = None
            else:
                block.append(line[indent:] if line[:indent].isspace() else line)
        elif match and (match[0][0] != '`' or '`' not in match[1]):
            fence, info = match[0], match[1].strip()
            indent = match[2]
            opener_columns = len(line[:indent].expandtabs(4))
            tags = [tag.strip() for tag in info.split(',')]
            rust = 'rust' in tags or not info or not any(tag in (
                'text', 'sh', 'bash', 'toml', 'json', 'yaml', 'console', 'markdown',
                'md', 'python', 'c', 'cpp', 'html', 'xml') for tag in tags)
            block = []
            block_quote_depth = quote_depth
            block_list_indent = list_indents[-1] if list_indents else None
    if block is not None and rust:
        yield '\n'.join(block)
    if indented:
        yield indented_code(indented)
    if fallback:
        yield '\n'.join(unfenced)


def doc_expression_text(items, parsed, path=None, read=None, depth=0, budget=None, directory=None):
    value = doc_expression_value(items, parsed, path, read, depth, budget, directory)
    return value.text if value is not None else None


def doc_expression_value(items, parsed, path, read, depth, budget, directory):
    if budget is None:
        budget = doc_budget()
    if budget['exceeded']:
        return None
    if depth >= 64 or not items:
        return None
    if len(items) == 1 and items[0].kind == 'literal':
        text = decode_literal(items[0].value)
        return Value(text) if text is not None else None
    expression = parse_tokens(items)
    if expression.kind != 'macro' or not parsed.macro_standard(expression):
        return None
    resolved = parsed.resolve(expression.value, expression.start, True, macro=True)
    name = resolved.split('::')[-1] if isinstance(resolved, str) else None
    group = items[-1]
    if group.kind != 'group':
        return None
    if name == 'stringify':
        return Value(parsed.data[group.start + 1:group.end - 1].decode('utf-8'))
    if name == 'env':
        parts = split_tokens(group.children)
        if (directory is not None and len(parts) in (1, 2) and len(parts[0]) == 1
                and decode_literal(parts[0][0].value) == 'CARGO_MANIFEST_DIR'):
            return Value(directory or '.', rooted=True)
        return None
    if name not in ('concat', 'include_str'):
        return None
    pieces = []
    length = 0
    for part in split_tokens(group.children):
        piece = doc_expression_value(part, parsed, path, read, depth + 1, budget, directory)
        if budget['exceeded']:
            return None
        if name == 'concat' and piece is not None:
            length += len(piece.text)
            budget['bytes'] += len(piece.text.encode('utf-8'))
            if length > MAX_STRING_LENGTH or budget['bytes'] > MAX_DOC_BYTES:
                budget['exceeded'] = True
                return None
        pieces.append(piece)
    if any(piece is None for piece in pieces):
        return None
    if name == 'concat':
        if not pieces:
            return Value('')
        suffix = ''.join(piece.text for piece in pieces[1:])
        if (any(piece.rooted for piece in pieces[1:])
                or pieces[0].rooted and suffix and not suffix.startswith('/')):
            return None
        return Value(pieces[0].text + suffix, rooted=pieces[0].rooted)
    if len(pieces) != 1 or path is None or read is None:
        return None
    literal = pieces[0].text
    if '\\' in literal or ':' in literal or literal.startswith('/'):
        return None
    target = posixpath.normpath(literal if pieces[0].rooted else
                               posixpath.join(posixpath.dirname(path), literal))
    if target == '..' or target.startswith('../'):
        return None
    if target in budget['texts']:
        text = budget['texts'][target]
        return Value(text) if text is not None else None
    budget['reads'] += 1
    if budget['reads'] > MAX_DOC_READS:
        budget['exceeded'] = True
        return None
    try:
        text = read(target)
    except (OSError, UnicodeError):
        text = None
    if text is not None:
        budget['bytes'] += len(text.encode('utf-8'))
        if budget['bytes'] > MAX_DOC_BYTES:
            budget['exceeded'] = True
            return None
    budget['texts'][target] = text
    return Value(text) if text is not None else None


def doc_budget():
    return {'reads': 0, 'scans': 0, 'bytes': 0, 'scanned': 0, 'exceeded': False, 'texts': {}, 'active': set(),
            'results': {}}


def rust_platform_cfg(text, path=None, read=None, uncertainties=None, depth=0, budget=None,
                      directory=None):
    if budget is None:
        budget = doc_budget()
    if budget['exceeded']:
        if uncertainties is not None:
            uncertainties.add('Rust documentation exceeded its analysis budget')
        return True
    if text in budget['results']:
        return budget['results'][text]
    if text in budget['active']:
        # An enclosing scan already reads this text.
        return False
    budget['scans'] += 1
    budget['scanned'] += len(text.encode('utf-8'))
    if depth >= 64:
        if uncertainties is not None:
            uncertainties.add('A Rust expression cannot be resolved')
        return True
    if budget['scans'] > MAX_DOC_SCANS or budget['scanned'] > MAX_DOC_BYTES:
        budget['exceeded'] = True
        if uncertainties is not None:
            uncertainties.add('Rust documentation exceeded its analysis budget')
        return True
    budget['active'].add(text)
    try:
        result = platform_cfg_text(text, path, read, uncertainties, depth, budget, directory)
    finally:
        budget['active'].discard(text)
    budget['results'][text] = result
    return result


def platform_cfg_text(text, path, read, uncertainties, depth, budget, directory):
    parsed = unit(text)
    if 'A Rust inner attribute cannot be parsed reliably' in parsed.uncertainties:
        if uncertainties is not None:
            uncertainties.add('A Rust inner attribute cannot be parsed reliably')
        return True
    if 'Rust use bindings exceeded their nesting budget' in parsed.uncertainties:
        if uncertainties is not None:
            uncertainties.add('Rust use bindings exceeded their nesting budget')
        return True
    documentation_groups = {}

    def add_documentation(node, content, conditions=()):
        inner = (node.type == 'inner_attribute_item'
                 or node.type in COMMENTS and parsed.text(node).startswith(('//!', '/*!')))
        owner = node.parent if inner else node.next_named_sibling
        if inner and owner is not None and owner.type in ('declaration_list', 'block'):
            owner = owner.parent
        while owner is not None and owner.type in COMMENTS | {'attribute_item', 'inner_attribute_item'}:
            owner = owner.next_named_sibling
        key = owner.id if owner is not None else (node.parent.id, 'trailing')
        documentation_groups.setdefault(key, []).append((node.start_byte, content, conditions))

    for definition in parsed.by_kind.get('macro_definition', ()):
        if parsed.disabled(definition):
            continue
        pending = [tokens(definition, parsed)]
        while pending:
            parts = pending.pop()
            for index, token in enumerate(parts):
                if ident(token.value) in ('cfg', 'cfg_attr') or token.kind == 'metavariable':
                    following = parts[index + 1:]
                    if following and following[0].value == '!':
                        if token.kind == 'metavariable':
                            return True
                        following = following[1:]
                    if following and following[0].kind == 'group':
                        group = following[0].children
                        unresolved = [following[0]]
                        while unresolved:
                            current = unresolved.pop()
                            if current.kind == 'metavariable':
                                return True
                            unresolved.extend(current.children)
                        if predicate_platform(group):
                            return True
                if token.kind == 'group':
                    pending.append(token.children)
    for node in parsed.by_kind.get('attribute', ()):
        if parsed.disabled(node):
            continue
        parts = tokens(node, parsed)
        pending = [(parts, ())]
        while pending:
            attribute, conditions = pending.pop()
            if attribute and ident(attribute[0].value) == 'cfg' and predicate_platform(attribute[1:]):
                return True
            if attribute and ident(attribute[0].value) == 'cfg_attr' and len(attribute) == 2 and attribute[1].kind == 'group':
                branches = split_tokens(attribute[1].children)
                if branches and cfg_predicate_value(branches[0]) is not False:
                    if predicate_platform(branches[0]):
                        return True
                    nested_conditions = conditions
                    if cfg_predicate_value(branches[0]) is None:
                        predicate, positive = branches[0], True
                        while (len(predicate) == 2 and ident(predicate[0].value) == 'not'
                               and predicate[1].kind == 'group'):
                            arguments = split_tokens(predicate[1].children)
                            if len(arguments) != 1:
                                break
                            predicate, positive = arguments[0], not positive
                        nested_conditions += ((token_key(predicate), positive),)
                    pending.extend((branch, nested_conditions) for branch in reversed(branches[1:]))
            if (len(attribute) >= 3 and ident(attribute[0].value) == 'doc'
                    and attribute[1].value == '='):
                documentation = doc_expression_text(attribute[2:], parsed, path, read, budget=budget,
                                                    directory=directory)
                if documentation is None:
                    if uncertainties is not None:
                        uncertainties.add('Rust documentation exceeded its analysis budget'
                                          if budget['exceeded'] else
                                          'A Rust expression cannot be resolved')
                    return True
                add_documentation(node.parent, documentation, conditions)
    for expression, parts in macro_calls(parsed, attributes=True):
        if expression.kind == 'attribute':
            pending = [parts]
            while pending:
                attribute = pending.pop()
                if len(attribute) != 2 or attribute[1].kind != 'group':
                    continue
                name = ident(attribute[0].value)
                if name == 'cfg' and predicate_platform(attribute[1].children):
                    return True
                if name == 'cfg_attr':
                    branches = split_tokens(attribute[1].children)
                    if branches and cfg_predicate_value(branches[0]) is not False:
                        if predicate_platform(branches[0]):
                            return True
                        pending.extend(branches[1:])
        if expression.value.split('::')[-1] == 'cfg':
            if predicate_platform(parts):
                return True
    if 'Rust macro tokens exceeded their nesting budget' in parsed.uncertainties:
        if uncertainties is not None:
            uncertainties.add('Rust macro tokens exceeded their nesting budget')
        return True
    for node in parsed.nodes:
        if parsed.disabled(node):
            continue
        if node.type in COMMENTS and is_doc_comment(parsed.text(node)):
            comment = parsed.text(node)
            if comment.startswith('//'):
                content = comment[3:]
            else:
                content = comment[3:-2]
            lines = []
            for line in content.splitlines():
                if line.lstrip().startswith('*'):
                    line = line.lstrip(' \t')[1:].removeprefix(' ')
                else:
                    line = line.removeprefix(' ')
                lines.append(line)
            add_documentation(node, '\n'.join(lines))
    for group in documentation_groups.values():
        predicates = list(dict.fromkeys(predicate for _, _, conditions in group
                                        for predicate, _ in conditions))
        if len(predicates) >= MAX_DOC_VARIANTS.bit_length():
            if uncertainties is not None:
                uncertainties.add('Rust documentation exceeded its analysis budget')
            return True
        ordered = sorted(group, key=lambda entry: entry[0])
        for variant in range(1 << len(predicates)):
            enabled = {predicate: bool(variant & (1 << index))
                       for index, predicate in enumerate(predicates)}
            documentation = '\n'.join(content for _, content, conditions in ordered
                                      if all(enabled[predicate] == positive
                                             for predicate, positive in conditions))
            if doc_blocks_platform(documentation, parsed, path, read, uncertainties, depth, budget,
                                   directory):
                return True
    return False


def doc_blocks_platform(documentation, parsed, path, read, uncertainties, depth, budget, directory):
    for code in rust_doc_blocks(documentation, budget=budget):
        if code is DOC_BUDGET_EXCEEDED:
            if uncertainties is not None:
                uncertainties.add('Rust documentation exceeded its analysis budget')
            return True
        if code is DOC_FENCE_AMBIGUOUS:
            if uncertainties is not None:
                uncertainties.add('A documentation code fence has an ambiguous closing fence')
            return True
        if code and code != parsed.source and rust_platform_cfg(
                code, path, read, uncertainties, depth + 1, budget, directory):
            return True
    return False


def attribute_paths(items, predicates=()):
    if not items:
        return
    name = ident(items[0].value)
    if name == 'path':
        yield predicates, decode_literal(items[2].value) if len(items) == 3 and items[1].value == '=' else None
    elif name == 'cfg_attr' and len(items) == 2 and items[1].kind == 'group':
        parts = split_tokens(items[1].children)
        if not parts:
            return
        predicate, positive = parts[0], True
        while (len(predicate) == 2 and ident(predicate[0].value) == 'not'
               and predicate[1].kind == 'group'
               and len(split_tokens(predicate[1].children)) == 1):
            predicate = split_tokens(predicate[1].children)[0]
            positive = not positive
        key = token_key(predicate)
        if key == ('any()' if positive else 'all()'):
            return
        predicates += (() if key == ('all()' if positive else 'any()') else ((key, positive),))
        for part in parts[1:]:
            yield from attribute_paths(part, predicates)


def module_levels(parsed, node, outline=False):
    name = ident(parsed.text(field(node, 'name')))
    default = ('module', name) if outline else name
    options = []
    for attribute in parsed.attrs(node):
        for keys, literal in attribute_paths(attribute):
            if literal is not None and ('\\' in literal or len(literal) > 1 and literal[1] == ':'):
                parsed.uncertainties.add('A path has platform-dependent separators or a drive prefix')
            if literal is None:
                parsed.uncertainties.add('A module path attribute cannot be evaluated')
            value = False if literal is None else (('file', literal) if outline else ('path', literal))
            options.append((keys, value))
            if not keys:
                return False, options
    return default, options


def is_crate_root(path):
    parts = path.split('/')
    return (parts[-1] in ('lib.rs', 'main.rs', 'mod.rs', 'build.rs')
            or len(parts) >= 2 and parts[-2] in ('tests', 'benches', 'examples', 'bin') and path.endswith('.rs'))


def module_paths(path, text, crate_roots=None, sources=None, path_module=False, code=None,
                 ordinary_modules=None, edges=None, uncertainties=None, declarations=None):
    steps = 0

    def charge_work():
        nonlocal steps
        if steps >= MAX_MODULE_PATH_STEPS:
            if uncertainties is not None:
                uncertainties.add('Rust path analysis exceeded its work budget')
            return False
        steps += 1
        return True

    parsed = unit(text)
    own = path_module or (is_crate_root(path) if crate_roots is None else
                          path in crate_roots or posixpath.basename(path) == 'mod.rs')
    for node in parsed.by_kind.get('mod_item', ()):
        if parsed.disabled(node):
            continue
        if field(node, 'body') is not None:
            continue
        parents, parent = [], node.parent
        while parent is not None:
            if parent.type == 'mod_item':
                parents.append(parent)
            parent = parent.parent
        parents.reverse()
        levels = [module_levels(parsed, parent) for parent in parents]
        levels.append(module_levels(parsed, node, True))
        fixed, choices = [], []
        for index, (default, options) in enumerate(levels):
            if options and not options[-1][0]:
                default = options[-1][1]
                options = options[:-1]
            tagged = index == 0 and parents and not own
            values = {choice_key(default, tagged)} | {choice_key(v, tagged) for _, v in options}
            if len(values) == 1:
                fixed.append((index, default))
            else:
                choices.append((default, options))
        if any(value is False for _, value in fixed):
            continue
        active, guards = {}, set()
        if choices:
            owner = node
            while owner is not None:
                for attribute in parsed.attrs(owner):
                    for _, options in module_cfg_guards(attribute):
                        guards.update(keys for keys, _ in options)
                owner = owner.parent
            contradictory = False
            for keys in guards:
                if len(keys) == 1:
                    key, positive = keys[0]
                    if key in active and active[key] == positive:
                        contradictory = True
                        break
                    active[key] = not positive
            guards = tuple(keys for keys in guards if len(keys) != 1)
            if contradictory or any(all(active.get(key) == positive for key, positive in keys)
                                    for keys in guards):
                continue
        seen = set()
        alternatives = module_choices(choices, active=active, inactive=guards,
                                      charge_work=charge_work if choices else None)
        for choice in alternatives:
            choice = list(choice)
            for index, value in fixed:
                choice.insert(index, value)
            if tuple(choice) in seen:
                continue
            seen.add(tuple(choice))
            kind, value = choice[-1]
            if kind == 'module' and sources is None:
                continue
            directory = posixpath.dirname(path)
            modules = choice[:-1]
            named = isinstance(modules[0], str) if modules else kind == 'module'
            if named and not own:
                directory = posixpath.join(directory, posixpath.splitext(posixpath.basename(path))[0])
            parts = [part[1] if isinstance(part, tuple) else part for part in modules]
            resolved = posixpath.normpath(posixpath.join(directory, *parts, value))
            if resolved == '..' or resolved.startswith('../') or resolved.startswith('/'):
                continue
            targets = (resolved + '.rs', posixpath.join(resolved, 'mod.rs')) if kind == 'module' else (resolved,)
            if kind == 'module' and not any(target in sources for target in targets) and uncertainties is not None:
                uncertainties.add('A module file is unavailable for analysis')
            for target in targets:
                if kind == 'module' and target not in sources:
                    continue
                if kind == 'module' and ordinary_modules is not None:
                    ordinary_modules.add(target)
                if edges is not None:
                    edges.append((target, kind == 'module'))
                if declarations is not None:
                    declarations.append((target, node))
                yield target


def module_cfg_guards(attribute, conditions=()):
    if len(attribute) != 2 or attribute[1].kind != 'group':
        return
    name = ident(attribute[0].value)
    if name not in ('cfg', 'cfg_attr'):
        return
    parts = split_tokens(attribute[1].children)
    predicate = attribute[1].children if name == 'cfg' else parts[0] if parts else ()
    positive = name == 'cfg_attr'
    while (len(predicate) == 2 and ident(predicate[0].value) == 'not'
           and predicate[1].kind == 'group'
           and len(split_tokens(predicate[1].children)) == 1):
        predicate = split_tokens(predicate[1].children)[0]
        positive = not positive
    key = token_key(predicate)
    if key == ('any()' if positive else 'all()'):
        return
    conditions += (() if key == ('all()' if positive else 'any()') else ((key, positive),))
    if name == 'cfg':
        yield True, [(conditions, False)]
    else:
        for part in parts[1:]:
            yield from module_cfg_guards(part, conditions)


def choice_key(value, tagged=False):
    if isinstance(value, str):
        return posixpath.normpath(value)
    if isinstance(value, tuple):
        if value[0] == 'path' and not tagged:
            return posixpath.normpath(value[1])
        return value[0], posixpath.normpath(value[1])
    return value


def module_choices(levels, index=0, active=None, inactive=(), choice=(), charge_work=None):
    pending = [(index, {} if active is None else active, inactive, choice, 0)]
    while pending:
        if charge_work is not None and not charge_work():
            return
        index, active, inactive, choice, offset = pending[-1]
        if index == len(levels):
            pending.pop()
            yield choice
            continue
        default, options = levels[index]
        if offset > len(options):
            pending.pop()
            continue
        pending[-1] = (index, active, inactive, choice, offset + 1)
        keys, value = options[offset] if offset < len(options) else ((), default)
        if value is False or any(key in active and active[key] != positive for key, positive in keys):
            continue
        assigned = dict(active)
        assigned.update(keys)
        excluded = inactive + tuple(earlier for earlier, _ in options[:offset])
        if any(all(assigned.get(key) == positive for key, positive in earlier) for earlier in excluded):
            continue
        for earlier in excluded:
            if len(earlier) == 1:
                key, positive = earlier[0]
                if assigned.get(key) == positive:
                    break
                assigned[key] = not positive
        else:
            pending.append((index + 1, assigned, excluded, choice + (value,), 0))


@dataclass(frozen=True)
class Value:
    text: str = None
    origins: frozenset = frozenset()
    rooted: bool = False
    verified: bool = False
    changed: bool = False
    items: tuple = ()
    function: object = None
    directory: bool = False
    bound: str = None
    trusted: bool = True
    pathish: bool = False
    assumed: bool = False
    result_from: int = None
    owned: bool = True
    parent_steps: int = 0
    fields: tuple = ()
    binding: int = None
    query: bool = False
    text_kind: str = None
    narrowable: bool = True
    payload: object = None
    exact_items: bool = False
    exact_index_prefix: int = None
    normalized: bool = False
    alternatives: tuple = ()
    lexical_parent: bool = False

    def path_alternatives(self):
        if self.alternatives:
            baseline, choices = self.alternatives
            if replace(self, alternatives=(), binding=baseline.binding) == baseline:
                return choices
        return ()

    def convert_path(self, **changes):
        choices = self.path_alternatives()
        converted = replace(self, alternatives=(), **changes)
        if choices:
            return replace(converted, alternatives=(converted, tuple(
                choice.convert_path(**changes) for choice in choices)))
        return converted


UNKNOWN = Value()


def merge_values(values, *, merge_items=True, charge_work=None):
    values = tuple(values)
    if not values:
        return UNKNOWN
    if charge_work is None:
        steps = 0

        def charge_work(count):
            nonlocal steps
            steps += count
            return steps <= MAX_WORK_STEPS

    if not charge_work(1):
        return Value(origins=frozenset().union(*(v.origins for v in values)),
                     changed=True, trusted=False, narrowable=False,
                     normalized=any(v.normalized for v in values))
    first = values[0]
    items = first.items if len(values) == 1 else ()
    if merge_items and len(values) > 1 and first.items and all(len(v.items) == len(first.items) for v in values):
        merged = []
        for i in range(len(first.items)):
            item = merge_values((v.items[i] for v in values), charge_work=charge_work)
            if not charge_work(0):
                return Value(origins=frozenset().union(*(v.origins for v in values)),
                             changed=True, trusted=False, narrowable=False,
                             normalized=any(v.normalized for v in values))
            merged.append(item)
        items = tuple(merged)
    payload = first.payload
    if not all(v.payload is payload for v in values):
        attributes = ('text', 'text_kind', 'origins', 'rooted', 'assumed',
                      'parent_steps', 'pathish', 'verified', 'function', 'normalized', 'lexical_parent')

        def equal_payload(left, right, depth=0):
            if left is None or right is None:
                return left is right
            if depth >= 8:
                return False
            return (not left.items and not right.items
                    and all(getattr(left, key) == getattr(right, key) for key in attributes)
                    and equal_payload(left.payload, right.payload, depth + 1))

        if not (first.function in ('Some', 'Ok', 'Err') and payload is not None
                and all(
                    v.function == first.function and v.payload is not None
                    and equal_payload(payload, v.payload)
                    for v in values)):
            payload = None
    return Value(first.text if all(v.text == first.text for v in values) else None,
                 frozenset().union(*(v.origins for v in values)),
                 all(v.rooted for v in values), all(v.verified for v in values),
                 any(v.changed for v in values), items,
                 first.function if all(v.function == first.function for v in values) else None,
                 any(v.directory for v in values),
                 first.bound if all(v.bound == first.bound for v in values) else None,
                 all(v.trusted for v in values), any(v.pathish for v in values),
                 any(v.assumed for v in values),
                 first.result_from if all(v.result_from == first.result_from for v in values) else None,
                 all(v.owned for v in values), max(v.parent_steps for v in values),
                 first.fields if all(v.fields == first.fields for v in values) else (),
                 next(iter({v.binding for v in values if v.origins}), None)
                 if len({v.binding for v in values if v.origins}) <= 1 else None,
                 bool(any(v.origins for v in values)) and all(v.query for v in values if v.origins),
                 first.text_kind if all(v.text_kind == first.text_kind for v in values) else None,
                 all(v.narrowable for v in values),
                 payload,
                 all(v.exact_items and len(v.items) == len(first.items) for v in values)
                 and len(items) == len(first.items),
                 min((v.exact_index_prefix for v in values if v.exact_index_prefix is not None),
                     default=None), any(v.normalized for v in values),
                 first.alternatives if len(values) == 1 else (),
                 any(v.lexical_parent for v in values))


def format_fields(template):
    """Yield format placeholders without interpreting escaped braces."""
    index = 0
    while index < len(template):
        if template.startswith('{{', index) or template.startswith('}}', index):
            index += 2
        elif template[index] == '{':
            end = template.find('}', index + 1)
            if end < 0:
                return
            body = template[index + 1:end]
            yield body.split(':', 1)[0].split('!', 1)[0], index, end + 1
            index = end + 1
        else:
            index += 1


def integer(text):
    text = text.replace('_', '')
    for suffix in ('usize', 'isize', 'u128', 'i128', 'u64', 'i64', 'u32', 'i32', 'u16', 'i16', 'u8', 'i8'):
        if text.endswith(suffix):
            text = text[:-len(suffix)]
            break
    try:
        return int(text, 0 if text.startswith(('0x', '0o', '0b')) else 10) if text.isascii() else None
    except ValueError:
        return None


def format_literal(text):
    output, index = [], 0
    while index < len(text):
        character = text[index]
        if character in '{}':
            if text[index:index + 2] != character * 2:
                return None
            index += 1
        output.append(character)
        index += 1
    return ''.join(output)


def traverses_named_parent(text):
    named = False
    for component in text.split('/'):
        if component == '..' and named:
            return True
        if component not in ('', '.', '..'):
            named = True
    return False


class Analysis:
    """Evaluate finite paths and retain ancestor reads for unresolved uses."""

    def __init__(self, path, source, directory, cwd_relative=False, crate_root=None, context=None,
                 binding_context=None):
        self.path, self.directory = path, directory
        self.unit = context[0] if context else unit(source)
        self.span = context[1:3] if context else (0, len(self.unit.data))
        self.source_spans = context[3] if context else ((*self.span, path),)
        if context:
            self.nodes, self.by_kind, scopes, self.container = self.unit.source_regions(self.source_spans)[path]
            scope = self.unit.scope_at(self.span[0])
            ancestor_scopes = []
            while scope is not None:
                ancestor_scopes.append(self.unit.scopes[scope])
                scope = self.unit.scopes[scope].parent
            self.scopes = list({s.node.id: s for s in (*scopes, *ancestor_scopes)}.values())
            self.external_modules = self.unit.external_modules
        else:
            self.nodes, self.by_kind, self.scopes = self.unit.nodes, self.unit.by_kind, self.unit.scopes
            self.container = self.unit.root
            self.external_modules = set()
        self.context = context
        self.binding_context = binding_context
        self.rejected_bindings = {}
        self.crate_root = is_crate_root(path) if crate_root is None else crate_root
        self.cwd_relative = cwd_relative
        self.manifest_relative = any(self.in_file(n) and self._manifest_macro(n)
                                     for n in self.by_kind.get('macro_invocation', ()))
        self.reads = set()
        self.events = []
        self.resolved_reads = set()
        self.unverified_reads = set()
        self.discarded_macro_arguments = False
        self.read_origins = {}
        self.candidates = set()
        self.used = set()
        self.wide = set()
        self.uncertainties = set(self.unit.uncertainties)
        self.env = {}
        self.exit_states = []
        self.block_exit_values = {}
        self.loop_exit_values = {}
        self.block_frames = []
        self.active_functions = set()
        self.active_bindings = set()
        self.function_nodes = self.unit.function_nodes
        self.zero_argument_functions = None
        self.custom_methods = self.unit.custom_methods
        self.steps = 0
        self.method_receivers = {}
        self.result_events = set()
        self.origin_bindings = set()
        self.visited_calls = set()

    def std_method(self, name, position=None, receiver=None):
        if receiver is not None:
            if (receiver.function in ('Some', 'Ok', 'Err', 'None')
                    or receiver.payload is not None) and name in (
                    'unwrap', 'expect', 'unwrap_or', 'unwrap_or_default', 'unwrap_or_else',
                    'map', 'map_or', 'and_then', 'ok', 'err', 'as_ref', 'as_deref',
                    'is_some', 'is_none', 'is_ok', 'is_err', 'take', 'replace',
                    'iter', 'into_iter'):
                return True
            if (receiver.pathish or receiver.text_kind in ('path', 'pathbuf')) and name in (
                    'join', 'parent', 'file_name', 'extension', 'with_extension', 'with_file_name',
                    'ancestors', 'components', 'display', 'to_path_buf', 'to_str', 'to_string_lossy',
                    'exists', 'is_dir', 'is_file', 'read_dir', 'metadata', 'canonicalize',
                    'strip_prefix', 'starts_with', 'ends_with', 'file_stem', 'as_os_str',
                    'push', 'pop', 'set_file_name', 'set_extension', 'into_os_string',
                    'as_path', 'as_mut_os_str', 'into_boxed_path'):
                return True
            if receiver.text_kind == 'string' and name in (
                    'push', 'push_str', 'insert', 'insert_str', 'clear', 'truncate', 'as_str',
                    'len', 'is_empty', 'capacity', 'reserve', 'reserve_exact', 'try_reserve',
                    'try_reserve_exact', 'shrink_to_fit', 'shrink_to', 'as_bytes', 'into_bytes',
                    'as_mut_str', 'as_mut_vec', 'pop', 'remove', 'retain', 'split_off',
                    'drain', 'replace_range', 'into_boxed_str', 'leak'):
                return True
            if receiver.text_kind == 'collection:Vec' and name in (
                    'push', 'insert', 'clear', 'truncate', 'pop', 'remove', 'swap_remove',
                    'retain', 'retain_mut', 'dedup', 'dedup_by', 'dedup_by_key', 'drain',
                    'append', 'split_off', 'as_slice', 'as_mut_slice', 'len', 'is_empty',
                    'capacity', 'reserve', 'reserve_exact', 'try_reserve', 'try_reserve_exact',
                    'shrink_to_fit', 'shrink_to', 'resize', 'resize_with', 'extend_from_slice',
                    'extend_from_within', 'into_boxed_slice', 'as_ptr', 'as_mut_ptr',
                    'set_len', 'leak', 'spare_capacity_mut'):
                return True
        traits = self.custom_methods.get(name, ())
        if not traits:
            return True
        if position is None:
            return False
        scope = self.unit.scope_at(position)
        while scope is not None:
            current = self.unit.scopes[scope]
            if any(scope == declaring_scope or scope in imported
                   for declaring_scope, imported in traits):
                return False
            if any(glob.target.lstrip(':').split('::')[0] not in ('std', 'core', 'alloc')
                   for glob in current.globs):
                return False
            if scope == current.module:
                break
            scope = current.parent
        return True

    def unknown_call(self, values, data, name='', standard=False):
        value = self.merge_values(values)
        if value.origins and (not data or '::' in name and not standard):
            self.record(value)
        self.uncertain('An unknown function may read a path')
        return replace(value, text=None, changed=True, text_kind=None)

    def unknown_method(self, expression, receiver, values, env, data):
        merged = self.merge_values((receiver, *values))
        value = merged
        if receiver.rooted and receiver.text_kind in ('str', 'string') and not receiver.pathish:
            value = replace(receiver, origins=merged.origins, trusted=merged.trusted,
                            text=None, changed=True)
        elif value.origins and not data:
            if receiver.origins:
                value = self.arbitrary(receiver)
            elif any(v.pathish and v.origins for v in values):
                self.record(value)
            else:
                value = replace(receiver, text=None, changed=True)
        self.uncertain('An unknown method may read or change a path')
        payload = receiver
        while payload is not None:
            if (payload.text_kind in ('array', 'slice')
                    or (payload.text_kind or '').startswith('collection:')):
                self.invalidate_collection(expression.args[0], replace(receiver, origins=merged.origins), env)
                value = replace(value, origins=merged.origins, items=(), fields=(), payload=None,
                                exact_items=False)
                break
            payload = payload.payload
        for argument in expression.args[1:]:
            base = argument
            mutable = False
            while base.kind in ('borrow', 'group') and base.args:
                mutable = mutable or (base.node is not None
                                      and base.node.type == 'reference_expression'
                                      and any(child.type == 'mutable_specifier'
                                              for child in base.node.named_children))
                base = base.args[0]
            if (mutable and base.kind == 'name' and base.value in env
                    and env[base.value].text_kind in ('array', 'slice', 'collection:Vec')):
                env[base.value] = replace(env[base.value], text=None, items=(), exact_items=False, changed=True)
        return replace(value, text=None, changed=True, text_kind=None)

    def in_file(self, node):
        return self.span[0] <= node.start_byte and node.end_byte <= self.span[1]

    def source_path(self, position):
        if self.context:
            return self.unit.source_owner(position) or self.path
        return next((path for start, end, path in self.source_spans if start <= position < end), self.path)

    def _manifest_macro(self, node):
        expression = self.unit.expr(node)
        return (expression.value.split('::')[-1] == 'env' and expression.args
                and decode_literal(expression.args[0].value) == 'CARGO_MANIFEST_DIR')

    def uncertain(self, reason):
        self.uncertainties.add(reason)

    def charge_work(self, count):
        if count > MAX_WORK_STEPS - self.steps:
            self.steps = MAX_WORK_STEPS + 1
            self.uncertain('Rust path analysis exceeded its work budget')
            return False
        self.steps += count
        return True

    def merge_values(self, values, *, merge_items=True):
        return merge_values(values, merge_items=merge_items, charge_work=self.charge_work)

    def merge_alternatives(self, values):
        values = tuple(values)
        merged = self.merge_values(values)
        choices = []
        for value in values:
            if value.path_alternatives():
                choices.extend(value.path_alternatives())
            else:
                choices.append(value)
        if merged.text is None and self.charge_work(len(choices)):
            return replace(merged, alternatives=(merged, tuple(choices)))
        return merged

    def appended_text(self, receiver, suffix):
        if (receiver.rooted and (receiver.normalized or receiver.text == '') and suffix != ''
                and (suffix is None or not suffix.startswith('/'))):
            self.uncertain('A string transformation may change its rooted prefix')
            return None, receiver.normalized
        text = self.bounded_text((receiver.text, suffix))
        normalized = receiver.normalized
        if (text is not None and receiver.rooted and receiver.text == self.directory
                and suffix.startswith('/')):
            components, base, offset = suffix[1:].split('/'), self.directory, 0
            while offset < len(components) and components[offset] in ('.', '..'):
                base = posixpath.normpath(posixpath.join(base, components[offset]))
                offset += 1
            text = posixpath.join(base, *components[offset:])
            normalized = normalized or bool(offset)
        return text, normalized

    def append_string(self, receiver, suffix):
        merged = self.merge_values((receiver, suffix))
        text, normalized = self.appended_text(receiver, suffix.text)
        if suffix.rooted:
            self.uncertain('A string append has a rooted suffix')
            return replace(merged, text=None, text_kind='string', changed=True)
        value = replace(merged, text=text, text_kind='string', rooted=receiver.rooted,
                        normalized=normalized or suffix.normalized,
                        changed=merged.changed or text is None)
        if receiver.rooted:
            value = replace(value, assumed=receiver.assumed, parent_steps=receiver.parent_steps)
        return value

    def merge_binding(self, original, alternatives):
        alternatives = tuple(alternatives)
        if all(value is original for value in alternatives):
            return original
        return self.merge_values(alternatives)

    def evaluate_loop_body(self, node, env, data, stop=None):
        label = next((self.unit.text(child).rstrip(':') for child in node.named_children
                      if child.type == 'label'), None)
        states, values = [], []
        self.exit_states.append((node.type, label, states, env))
        self.loop_exit_values[id(states)] = values
        try:
            body = field(node, 'body')
            result = (self.evaluate_block(body, env, data, stop) if stop is not None else
                      self.evaluate(self.unit.expr(body), env, data))
        finally:
            self.exit_states.pop()
            del self.loop_exit_values[id(states)]
        for key, original in tuple(env.items()):
            env[key] = self.merge_binding(original, (original, *(state.get(key, original)
                                                               for state in states)))
        return self.merge_values(values) if node.type == 'loop_expression' and values else result

    def invalidate_callback_bindings(self, before, env):
        for name, previous in before.items():
            current = env.get(name, UNKNOWN)
            if current is not previous:
                merged = self.merge_values((previous, current), merge_items=False)
                env[name] = Value(origins=merged.origins, changed=True)
                self.uncertain('A callback may update captured state repeatedly')

    def consume_iterator(self, expression, receiver, env):
        if receiver.directory:
            return
        while expression.args:
            if expression.kind in ('borrow', 'group'):
                expression = expression.args[0]
            elif (expression.kind == 'method' and expression.value == 'by_ref'
                  and len(expression.args) == 1
                  and self.std_method('by_ref', expression.start)):
                expression = expression.args[0]
            else:
                break
        if (expression.kind == 'name' and expression.value in env
                and (receiver.text_kind == 'iterator' or receiver.function == 'ancestors')):
            value = env[expression.value]
            origins = self.merge_values((value, *value.items), merge_items=False).origins
            env[expression.value] = replace(value, origins=origins, text=None, items=(),
                                            exact_items=False, exact_index_prefix=None)

    def borrow_is_stored(self, node, include_arguments=False):
        current = node
        while current.parent is not None and current != getattr(self, 'evaluation_root', None):
            parent = current.parent
            if parent.type == 'parenthesized_expression':
                current = parent
                continue
            if parent.type == 'expression_statement':
                if parent.children[-1].type == ';':
                    return False
                current = parent
                continue
            if parent.type == 'block':
                children = [child for child in parent.named_children if child.type not in COMMENTS]
                if not children or children[-1] != current:
                    return False
                current = parent
                continue
            if parent.type == 'if_expression':
                if current not in (field(parent, 'consequence'), field(parent, 'alternative')):
                    return False
                current = parent
                continue
            if parent.type == 'else_clause':
                children = [child for child in parent.named_children if child.type not in COMMENTS]
                if not children or current != children[-1]:
                    return False
                current = parent
                continue
            if parent.type == 'match_arm':
                if field(parent, 'value') != current:
                    return False
                current = parent
                continue
            if parent.type == 'match_block' and current.type == 'match_arm':
                current = parent
                continue
            if parent.type == 'match_expression' and field(parent, 'body') == current:
                current = parent
                continue
            if parent.type == 'closure_expression':
                if field(parent, 'body') != current:
                    return False
                current = parent
                continue
            if parent.type == 'call_expression' and field(parent, 'function') == current:
                function = current
                while function.type == 'parenthesized_expression':
                    function = function.named_children[0]
                if function.type != 'closure_expression':
                    return False
                current = parent
                continue
            if parent.type == 'arguments' and control_flow_node(parent.parent).type == 'break_expression':
                parent = control_flow_node(parent.parent)
            if parent.type == 'break_expression':
                label = next((self.unit.text(child).rstrip(':') for child in parent.named_children
                              if child.type == 'label'), None)
                target = parent.parent
                while target is not None:
                    target_label = next((self.unit.text(child).rstrip(':')
                                         for child in target.named_children if child.type == 'label'), None)
                    if (label is not None and target_label == label
                            and target.type in ('block', 'loop_expression', 'for_expression', 'while_expression')
                            or label is None and target.type in (
                                'loop_expression', 'for_expression', 'while_expression')):
                        break
                    if (target == getattr(self, 'evaluation_root', None)
                            or target.type in ('closure_expression', 'function_item')):
                        return False
                    target = target.parent
                if target is None or target.type not in ('block', 'loop_expression'):
                    return False
                current = target
                continue
            if parent.type in ('let_declaration', 'field_initializer'):
                return field(parent, 'value') == current
            if parent.type == 'assignment_expression':
                return field(parent, 'right') == current
            if parent.type in ('tuple_expression', 'array_expression'):
                return field(parent, 'length') != current
            if parent.type == 'arguments':
                call = parent.parent
                function = field(call, 'function') if call.type == 'call_expression' else None
                callee = (self.unit.path(function) if function is not None and function.type in (
                    'identifier', 'scoped_identifier', 'generic_function') else '')
                segments = callee.lstrip(':').split('::')
                return (include_arguments or bool(segments[-1][:1].isupper())
                        or len(segments) >= 2 and segments[-2] in (
                            'Box', 'Rc', 'Arc', 'RefCell', 'Cell', 'Mutex') and segments[-1] == 'new')
            return False
        return False

    def mutable_elements(self, expression, receiver, env):
        payload = receiver
        while payload is not None:
            if (payload.payload is not None or payload.pathish or payload.text_kind in (
                    'array', 'slice', 'string', 'pathbuf', 'osstring')
                    or (payload.text_kind or '').startswith('collection:')):
                origins = self.invalidate_collection(expression, receiver, env)
                break
            payload = payload.payload
        else:
            origins = self.merge_values((receiver, *receiver.items), merge_items=False).origins
            base = expression
            while base.args and (base.kind in ('borrow', 'group', 'field', 'method') or (
                    base.node is not None and base.node.type == 'index_expression')):
                base = base.args[0]
            if base.kind == 'name' and base.value in env:
                previous = env[base.value]
                origins |= self.merge_values((previous, *previous.items), merge_items=False).origins
                env[base.value] = replace(previous, origins=origins, text=None, items=(), fields=(),
                                          payload=None, exact_items=False, changed=True)
            self.candidates.update(origins)
        self.uncertain('An assignment destination cannot be updated')
        return Value(origins=origins, changed=True)

    def invalidate_collection(self, expression, receiver, env):
        origins = set()
        exhausted = False

        def collect(value):
            nonlocal exhausted
            origins.update(value.origins)
            if exhausted:
                return
            pending = [value]
            seen = set()
            while pending:
                current = pending.pop()
                if id(current) in seen:
                    continue
                seen.add(id(current))
                origins.update(current.origins)
                for item in current.items:
                    if not self.charge_work(1):
                        exhausted = True
                        return
                    pending.append(item)
                if current.payload is not None:
                    if not self.charge_work(1):
                        exhausted = True
                        return
                    pending.append(current.payload)

        collect(receiver)
        base = expression
        fields = []
        exact = True
        while base.args and (base.kind in ('borrow', 'group', 'field', 'method', 'call') or (
                base.node is not None and base.node.type == 'index_expression')):
            if base.kind == 'field':
                fields.append(ident(base.value))
            elif base.kind not in ('borrow', 'group'):
                exact = False
            base = base.args[0]
        if base.kind == 'name' and base.value in env:
            previous = env[base.value]
            aggregate = previous
            parents = []
            if exhausted:
                exact = False
            for field_name in (reversed(fields) if exact else ()):
                index = aggregate.fields.index(field_name) if field_name in aggregate.fields else integer(field_name)
                if index is None or not 0 <= index < len(aggregate.items):
                    exact = False
                    break
                parents.append((aggregate, index))
                aggregate = aggregate.items[index]
            if not exact:
                aggregate, parents = previous, []
            collect(aggregate)
            if exhausted:
                aggregate, parents = previous, []
                origins.update(previous.origins)
            if (aggregate.items or aggregate.fields or aggregate.payload is not None
                    or aggregate.text is not None or aggregate.pathish
                    or aggregate.text_kind in ('array', 'slice', 'string', 'pathbuf', 'osstring')
                    or (aggregate.text_kind or '').startswith('collection:')):
                updated = replace(aggregate, origins=frozenset(origins), text=None, items=(),
                                  fields=(), payload=None, exact_items=False, changed=True)
                for parent, index in reversed(parents):
                    items = list(parent.items)
                    items[index] = updated
                    updated = replace(parent, items=tuple(items), origins=parent.origins | updated.origins)
                env[base.value] = updated
        self.candidates.update(origins)
        return frozenset(origins)

    def loop_exit_nodes(self, body):
        pending = [(node, False, frozenset()) for node in body.named_children] if body is not None else []
        while pending:
            node, nested, labels = pending.pop()
            control = control_flow_node(node)
            children = control_flow_values(node) if control != node else node.named_children
            node = control
            if node.type in ('closure_expression', 'function_item'):
                continue
            if node.type in ('for_expression', 'while_expression', 'loop_expression'):
                if node.type == 'for_expression':
                    iterable = field(node, 'value')
                    if iterable is not None:
                        pending.append((iterable, nested, labels))
                label = next((self.unit.text(child) for child in node.named_children
                              if child.type == 'label'), None)
                labels = labels | {label} if label is not None else labels
                loop_body = field(node, 'body')
                if loop_body is not None:
                    pending.append((loop_body, True, labels))
                if node.type == 'while_expression':
                    condition = field(node, 'condition')
                    if condition is not None:
                        pending.append((condition, True, labels))
                continue
            elif node.type == 'block':
                label = next((self.unit.text(child) for child in node.named_children
                              if child.type == 'label'), None)
                labels = labels | {label} if label is not None else labels
            elif not nested:
                if node.type in ('break_expression', 'continue_expression', 'return_expression',
                                 'try_expression', 'macro_invocation', 'call_expression'):
                    label = next((self.unit.text(child) for child in node.named_children
                                  if child.type == 'label'), None)
                    if node.type not in ('break_expression', 'continue_expression') or label not in labels:
                        yield node, False
            elif node.type in ('break_expression', 'continue_expression'):
                label = next((self.unit.text(child) for child in node.named_children
                              if child.type == 'label'), None)
                if label is not None and label not in labels:
                    yield node, True
            pending.extend((child, nested, labels) for child in children)

    def loop_exit_statement(self, body):
        for node, nested in self.loop_exit_nodes(body):
            if node.type == 'continue_expression' or nested:
                return None
            if node.type == 'break_expression':
                expression = (node.parent if node.parent.type == 'call_expression'
                              and control_flow_node(node.parent) == node else node)
                statement = expression.parent if expression.parent.type == 'expression_statement' else expression
                if statement.parent != body:
                    return None
        for statement in body.named_children if body is not None else ():
            node = statement
            if self.unit.conditional(node):
                continue
            if node.type == 'expression_statement' and node.named_children:
                node = node.named_children[0]
            if self.unit.conditional(node):
                continue
            if control_flow_node(node).type in ('break_expression', 'return_expression'):
                return statement
            if self.diverging_expression(node):
                return statement
        return None

    def evaluate_block(self, node, env, data, stop=None):
        local = dict(env)
        result = UNKNOWN
        local_names = set()
        local_lets = set()
        label = next((self.unit.text(child).rstrip(':') for child in node.named_children
                      if child.type == 'label'), None)
        states, values = [], []
        if label is not None:
            self.exit_states.append(('block', label, states, env))
            self.block_exit_values[id(states)] = values
        self.block_frames.append((local, env, local_names))
        try:
            for child in node.named_children:
                if (child.type not in COMMENTS | {'attribute_item', 'inner_attribute_item'}
                        and not self.unit.disabled(child)):
                    result = self.evaluate(self.unit.expr(child), local, data)
                    if child.type == 'let_declaration':
                        names = self.unit.pattern_names(field(child, 'pattern'))
                        local_names.update(names)
                        local_lets.update(names)
                        result = UNKNOWN
                    elif child.type in ('const_item', 'static_item', 'function_item'):
                        name = ident(self.unit.text(field(child, 'name')))
                        if name in env and self.unit.conditional(child):
                            self.uncertain('A conditional block item may shadow an outer binding')
                        local_names.add(name)
                if child == stop:
                    break
        finally:
            self.block_frames.pop()
            if label is not None:
                self.exit_states.pop()
                del self.block_exit_values[id(states)]
        # Mutable output arguments propagate back to their callers.
        for key in env.keys() & local.keys():
            if key not in local_names and local[key] is not env[key]:
                env[key] = local[key]
        if label is not None:
            for key, original in tuple(env.items()):
                env[key] = self.merge_binding(original, (original, *(state.get(key, original)
                                                                   for state in states)))
            if values:
                result = self.merge_values((result, *values))
        if local_lets and result.rooted and result.text is not None and posixpath.normpath(result.text) in result.origins:
            result = replace(result, changed=True)
        return result

    def diverging_expression(self, node, *, include_unimplemented=False):
        if node.type == 'macro_invocation':
            expression = self.unit.expr(node)
            names = ('panic', 'unreachable', 'todo')
            if include_unimplemented:
                names += ('unimplemented',)
            return (expression.value.split('::')[-1] in names
                    and self.unit.macro_standard(expression, self.crate_root))
        return (node.type == 'call_expression'
                and self.unit.resolve(self.unit.path(field(node, 'function')),
                                      node.start_byte, self.crate_root) == '::std::process::exit')

    def loop_has_possible_exit(self, body):
        for node, _ in self.loop_exit_nodes(body):
            if node.type in ('break_expression', 'return_expression', 'try_expression',
                             'continue_expression') or self.diverging_expression(
                                 node, include_unimplemented=True):
                return True
        return False

    def predicate_always_returns(self, function, result, returns, expected):
        if function.type != 'closure_expression':
            return False
        if result.text_kind != 'display' or result.text != expected:
            return False
        pending = [field(function, 'body')]
        while pending:
            if not self.charge_work(1):
                return False
            node = pending.pop()
            if node.type in ('closure_expression', 'function_item') or self.unit.disabled(node):
                continue
            control = control_flow_node(node)
            if (control.type == 'break_expression' and control_flow_values(node)
                    or node.type == 'block' and any(
                        child.type == 'label' for child in node.named_children)):
                return False
            if control.type == 'return_expression':
                value = returns.get(control.id, UNKNOWN)
                if value.text_kind != 'display' or value.text != expected:
                    return False
            pending.extend(control_flow_values(node) if control != node else node.named_children)
        return True

    def bounded_text(self, chunks):
        chunks = tuple(chunks)
        length = 0
        for chunk in chunks:
            if chunk is None:
                return None
            length += len(chunk.encode('utf-8'))
            if length > MAX_STRING_LENGTH:
                self.uncertain('Rust path analysis exceeded its work budget')
                return None
        return ''.join(chunks)

    def relative(self, text):
        if text is None:
            return None
        if any(c in text for c in ('\n', '\r', '\0')):
            return None
        relative = text[1:] if text.startswith('/../') else text
        while relative.startswith('./'):
            relative = relative[2:]
        if '\\' in relative:
            return None
        if not relative.startswith('../') and relative != '..':
            return None
        return posixpath.normpath(posixpath.join(self.directory, relative))

    def literal(self, expression):
        text = decode_literal(expression.value)
        if text is None:
            self.uncertain('Unsupported Rust literal')
            return UNKNOWN
        resolved = self.relative(text)
        if resolved is not None and traverses_named_parent(text):
            steps = []
            for part in text.lstrip('/').split('/'):
                if part != '..':
                    break
                steps.append(part)
            resolved = self.relative('/'.join(steps))
        origins = frozenset((resolved,)) if resolved is not None and (
            self.cwd_relative or self.manifest_relative or text.startswith('/../')) else frozenset()
        text_kind = ('char' if expression.value.startswith("'") else 'str'
                     if expression.value.startswith(('"', 'r')) else None)
        return Value(text, origins, text_kind=text_kind)

    def destination(self, value):
        if value.text is None:
            return None
        text = value.text
        if '\\' in text or len(text) > 1 and text[1] == ':':
            self.uncertain('A path has platform-dependent separators or a drive prefix')
            return None
        if value.rooted:
            return posixpath.normpath(text)
        if text.startswith('/'):
            return None
        return posixpath.normpath(posixpath.join(self.directory, text))

    def record(self, value, exact=False):
        if exact and value.path_alternatives():
            for alternative in value.path_alternatives():
                self.record(alternative, exact=True)
            return
        requested_exact = exact
        if exact and value.text is not None and any(c in value.text for c in ('\n', '\r', '\0')):
            self.uncertain('A filesystem path contains unsupported control characters')
        if exact and value.text is not None and ('\\' in value.text or len(value.text) > 1 and value.text[1] == ':'):
            self.destination(value)
        if exact and not value.origins and value.text is not None and not value.rooted:
            origin = self.relative(value.text)
            if origin is not None and (self.cwd_relative or self.manifest_relative
                                       or value.text.startswith('/../')):
                value = replace(value, origins=frozenset((origin,)))
        self.used.update(value.origins)
        if exact and value.text is None and not (value.bound is not None and value.directory and not value.changed):
            self.uncertain('A filesystem path argument cannot be evaluated')
            exact = False
            if value.origins and all(p == '..' or p.startswith('../') for p in value.origins):
                value = replace(value, origins=frozenset(('.',)))
        if value.origins & self.wide:
            exact = False
        if exact and value.text is not None and traverses_named_parent(value.text):
            self.uncertain('A parent component may traverse a symbolic link')
            exact = False
        if exact and value.bound is not None and not value.changed:
            destination = self.destination(value) if value.text is not None else value.bound
            if destination == value.bound or destination is not None and destination.startswith(value.bound + '/'):
                self.reads.add(value.bound)
                self.event(value, value.bound)
                if value.trusted:
                    self.resolved_reads.add(value.bound)
                self.read_origins[value.bound] = value.origins
                return
            exact = False
        if exact and value.text is not None and not value.changed and (
                value.origins or value.rooted):
            destination = self.destination(value)
            if destination is not None:
                self.reads.add(destination)
                self.event(value, destination)
                if value.trusted:
                    self.resolved_reads.add(destination)
                self.read_origins[destination] = value.origins
        elif exact and value.text is None:
            self.uncertain('A filesystem path argument cannot be evaluated')
            self.reads.update(value.origins)
        else:
            self.wide.update(value.origins)
            for path, origins in tuple(self.read_origins.items()):
                if value.origins & origins:
                    self.reads.discard(path)
            self.reads.update(value.origins)
            if requested_exact:
                for path in sorted(value.origins):
                    self.event(value, path)
            if value.origins:
                self.uncertain('A path use may change its destination')

    def event(self, value, destination):
        identity = value.result_from if value.result_from is not None else value.bound if value.bound is not None else value.binding if destination in self.wide else None
        if identity is None and destination in self.wide and value.origins & self.origin_bindings:
            identity = 'binding'
        key = ('wide' if destination in self.wide and identity is not None else identity, destination)
        if key[0] is None or key not in self.result_events:
            self.events.append(destination)
        self.result_events.add(key)

    def arbitrary(self, value):
        self.record(value)
        destination = self.destination(value)
        outside = destination is not None and (destination == '..' or destination.startswith('../'))
        if value.origins and value.bound is None and not outside:
            self.reads.difference_update(value.origins)
            self.reads.add('.')
            self.read_origins['.'] = value.origins
            return replace(value, text=None, origins=frozenset(('.',)), changed=True,
                           text_kind=None)
        return replace(value, text=None, changed=True, text_kind=None)

    def paths(self):
        if '.' in self.reads:
            origins = self.read_origins.get('.', frozenset(('.',)))
            self.reads.difference_update(path for path in tuple(self.reads) if path != '.' and
                                        self.read_origins.get(path, frozenset((path,))) & origins)
        events = [path for path in self.events if path in self.reads]
        return events + sorted(self.reads - set(events))

    def lookup(self, name, position, env):
        if name in env:
            closure = getattr(self, 'invoking_closure', None)
            if closure is not None:
                self.check_closure_capture(name, position, closure,
                                           getattr(self, 'closure_call_position', None), env)
            return env[name]
        resolved = self.unit.resolve(name, position, self.crate_root)
        if isinstance(resolved, tuple) and resolved[0] == 'function':
            return Value(function=self.function_nodes.get(resolved[1]))
        if resolved in ('::std::option::Option::None', '::core::option::Option::None'):
            return Value(function='None')
        if isinstance(resolved, str) and resolved.startswith('::std::fs::'):
            return Value(function=resolved)
        if isinstance(resolved, str) and resolved.startswith(('::std::', '::core::', '::alloc::')):
            return UNKNOWN
        if '::' in name:
            terminal = name.split('::')[-1]
            candidates = [n for n in self.function_nodes.values()
                          if self.unit.text(field(n, 'name')) == terminal and
                          not field(n, 'parameters').named_children]
            if len(candidates) == 1:
                self.uncertain('A qualified function reference has no verified binding')
                return Value(function=candidates[0], trusted=False)
        visible = self.unit.visible(name, position)
        values = []
        for binding in visible:
            closure = getattr(self, 'invoking_closure', None)
            if (binding.kind in ('let', 'parameter') and binding.node is not None
                    and closure is not None
                    and not (closure.start_byte <= binding.node.start_byte < closure.end_byte)):
                self.uncertain('A closure capture is unavailable in the calling environment')
            if binding.node is None or binding.kind not in ('value', 'let'):
                values.append(UNKNOWN)
                continue
            target = field(binding.node, 'value') if binding.kind == 'value' else binding.target
            if target is None or binding.kind == 'let' and target.start_byte >= position:
                values.append(UNKNOWN)
                continue
            if binding.node.id in self.active_bindings:
                self.uncertain('A binding cannot be resolved')
                values.append(UNKNOWN)
                continue
            self.active_bindings.add(binding.node.id)
            values.append(self.evaluate(self.unit.expr(target), env))
            self.active_bindings.remove(binding.node.id)
        return self.merge_values(values)

    def bind(self, pattern, value, env):
        if pattern is not None and sum(1 for _ in walk(pattern)) > 512:
            self.uncertain('A destructuring pattern exceeds the analysis budget')
            for name in self.unit.pattern_names(pattern):
                env[name] = replace(value, text=None, items=(), changed=True,
                                    text_kind=None, exact_items=False)
            return
        pending = [(pattern, value)]
        while pending:
            current, bound = pending.pop()
            if current is not None and current.type in ('tuple_pattern', 'slice_pattern', 'tuple_struct_pattern'):
                children = [n for n in current.children if (n.is_named or n.type == '_')
                            and n.type not in COMMENTS and n != field(current, 'type')]
                if current.type == 'tuple_struct_pattern' and len(children) == 1:
                    constructor = self.unit.resolve(self.unit.path(field(current, 'type')),
                                                    current.start_byte, self.crate_root)
                    if constructor in {'::' + crate + '::' + variant
                                       for crate in ('std', 'core', 'alloc')
                                       for variant in ('option::Option::Some', 'result::Result::Ok',
                                                       'result::Result::Err')}:
                        if bound.payload is not None:
                            variant = constructor.rsplit('::', 1)[-1]
                            pending.append((children[0], bound.payload if bound.function == variant else UNKNOWN))
                            continue
                        if bound.items:
                            pending.append((children[0], bound))
                            continue
                if not bound.items and bound.text_kind not in ('array', 'slice'):
                    self.bind_leaf(current, bound, env)
                    continue
                rests = [i for i, child in enumerate(children)
                         if child.type == 'remaining_field_pattern' or child.type == 'captured_pattern'
                         and any(n.type == 'remaining_field_pattern' for n in child.named_children)]
                minimum = len(children) - len(rests)
                valid = len(rests) <= 1 and (len(bound.items) >= minimum if rests
                                             else len(bound.items) == minimum)
                if not valid:
                    self.uncertain('A destructuring pattern cannot be matched to its value')
                bindings = []
                for i, child in enumerate(children):
                    if i in rests:
                        if child.type == 'captured_pattern':
                            items = bound.items[i:len(bound.items) - (len(children) - i - 1)]
                            rest = replace(self.merge_values(items, merge_items=False), text=None, items=items,
                                           fields=(), text_kind='slice', exact_items=False) if valid else UNKNOWN
                            bindings.append((child, rest))
                        continue
                    index = len(bound.items) - (len(children) - i) if rests and i > rests[0] else i
                    bindings.append((child, bound.items[index] if valid else UNKNOWN))
                pending.extend(reversed(bindings))
            else:
                self.bind_leaf(current, bound, env)

    def bind_leaf(self, pattern, value, env):
        if pattern is None:
            return
        names = self.unit.pattern_names(pattern)
        if pattern.type == 'struct_pattern':
            for child in pattern.named_children:
                if child.type == 'field_pattern':
                    name = ident(self.unit.text(field(child, 'name')))
                    bound = UNKNOWN
                    if name in value.fields and value.fields.index(name) < len(value.items):
                        bound = value.items[value.fields.index(name)]
                    else:
                        self.uncertain('A destructured struct field cannot be evaluated')
                    self.bind(field(child, 'pattern') or field(child, 'name'), bound, env)
        else:
            for name in names:
                env[name] = value

    def possible_functions(self, name, position, seen=None):
        seen = set() if seen is None else seen
        key = (name, position)
        if key in seen:
            return []
        seen.add(key)
        resolved = self.unit.resolve(name, position, self.crate_root)
        if isinstance(resolved, tuple) and resolved[0] == 'function':
            return [self.function_nodes[resolved[1]]]
        if '::' in name:
            parent, _, final = name.rpartition('::')
            module = self.unit.module_scope(parent, self.unit.scope_at(position), self.crate_root, set())
            if module is not None:
                return self.possible_functions(final, self.unit.scopes[module].node.start_byte + 1, seen)
        functions = []
        for binding in self.unit.visible(name, position):
            if binding.kind == 'function':
                functions.append(binding.node)
            elif binding.kind == 'use':
                functions.extend(self.possible_functions(binding.target, binding.node.start_byte, seen))
                if not functions:
                    terminal = binding.target.split('::')[-1]
                    prefix = binding.target.split('::')[-2] if '::' in binding.target else binding.target
                    modules = self.unit.visible(prefix, binding.node.start_byte)
                    if any(b.kind == 'module' and field(b.node, 'body') is None for b in modules):
                        functions.extend(n for n in self.function_nodes.values() if
                                         self.unit.text(field(n, 'name')) == terminal)
        return functions

    def check_closure_capture(self, name, position, closure, call_position, env):
        captured = [binding for binding in self.unit.visible(name, position, charge_work=self.charge_work)
                    if binding.kind in ('let', 'parameter') and binding.node is not None
                    and not (closure.start_byte <= binding.node.start_byte < closure.end_byte)]
        if not captured:
            return
        current = (self.unit.visible(name, call_position, charge_work=self.charge_work)
                   if call_position is not None else ())
        if (name not in env or len(captured) != 1 or len(current) != 1
                or current[0].node != captured[0].node):
            self.uncertain('A closure capture is unavailable in the calling environment')

    def invoke(self, node, arguments, env, argument_expressions=(), data=False):
        if node is None or node.id in self.active_functions:
            for value in arguments:
                if value.origins:
                    self.record(value, exact=True)
            return UNKNOWN
        self.active_functions.add(node.id)
        local = dict(env) if node.type == 'closure_expression' else {}
        body = field(node, 'body')
        call_position = getattr(self, 'evaluation_position', None)
        if node.type == 'closure_expression':
            pending = [] if body is None else [(body, False)]
            while pending:
                child, declaration = pending.pop()
                if not self.charge_work(1):
                    break
                pattern = field(child, 'pattern')
                name_node = field(child, 'name')
                condition = field(child, 'condition') if child.type == 'match_pattern' else None
                pending.extend((nested, False if nested == condition else
                                declaration or nested == pattern or nested == name_node
                                or child.type == 'closure_parameters')
                               for nested in reversed(child.named_children))
                if child.type != 'identifier' or declaration or self.unit.disabled(child):
                    continue
                name = ident(self.unit.text(child))
                self.check_closure_capture(name, child.start_byte, node, call_position, env)
        parameters = field(node, 'parameters')
        parameter_nodes = ([n for n in parameters.children if (n.is_named or n.type == '_')
                            and n.type not in COMMENTS] if parameters else [])
        patterns = []
        if parameters:
            patterns = [field(n, 'pattern') if n.type == 'parameter' else n
                        for n in parameter_nodes]
        for index, pattern in enumerate(patterns):
            value = arguments[index] if index < len(arguments) else UNKNOWN
            if value.origins and value.text is not None and value.pathish:
                value = replace(value, bound=self.destination(value))
            parameter = parameter_nodes[index]
            parameter_type = field(parameter, 'type') if parameter is not None and parameter.type == 'parameter' else None
            if parameter_type is not None:
                type_paths = [self.unit.path(n) for n in walk(parameter_type)
                              if n.type in ('type_identifier', 'scoped_type_identifier') and
                              n.parent.type != 'scoped_type_identifier'
                              and n.id not in self.unit._path_prefixes]
                resolved_types = [self.unit.resolve(p + '::__type', parameter_type.start_byte,
                                                   self.crate_root) for p in type_paths]
                resolved_types = [p.removesuffix('::__type') if isinstance(p, str) else p for p in resolved_types]
                standard_path = any(p in ('::std::path::Path', '::std::path::PathBuf', 'Path', 'PathBuf')
                                    for p in resolved_types)
                container_type = parameter_type
                while container_type.type == 'reference_type':
                    container_type = field(container_type, 'type')
                if container_type.type == 'generic_type':
                    container_type = field(container_type, 'type')
                vector = self.unit.resolve(self.unit.path(container_type), parameter_type.start_byte,
                                           self.crate_root) in ('Vec', '::std::vec::Vec', '::alloc::vec::Vec')
                if vector:
                    standard_path = False
                    value = Value(items=value.items or ((value,) if value.origins else ()),
                                  text_kind='collection:Vec')
                elif container_type.type == 'array_type':
                    value = replace(value, text_kind='array' if field(container_type, 'length') else 'slice')
                if parameter_type.type == 'abstract_type':
                    standard_path = standard_path and any(p in ('AsRef', '::std::convert::AsRef')
                                                         for p in resolved_types)
                owned = parameter_type.type not in ('reference_type', 'abstract_type') and any(
                    p in ('::std::path::PathBuf', 'PathBuf') for p in resolved_types)
                value = replace(value, verified=standard_path, pathish=standard_path, owned=owned)
                if container_type.type == 'primitive_type' and self.unit.text(container_type) != 'str':
                    value = replace(value, text_kind='display')
                elif value.text_kind == 'display':
                    value = replace(value, text_kind=None)
                if value.directory and value.origins and not standard_path:
                    self.record(value)
                if parameter_type.type == 'reference_type' and any(
                        c.type == 'mutable_specifier' for c in parameter_type.named_children):
                    names = set(self.unit.pattern_names(pattern))
                    body_nodes = walk(field(node, 'body'))
                    for child in body_nodes:
                        if child.type not in ('call_expression', 'assignment_expression', 'compound_assignment_expr'):
                            continue
                        expression = self.unit.expr(child)
                        if ((expression.kind == 'method' and expression.value in (
                                'push', 'pop', 'set_file_name', 'set_extension', 'clear'))
                                or expression.kind == 'assign') and any(
                                    n.type == 'identifier' and self.unit.text(n) in names for n in walk(child)):
                            self.record(value)
                            value = replace(value, changed=True)
                            break
            self.bind(pattern, value, local)
        before_reads = set(self.reads)
        previous_returns = getattr(self, 'invocation_returns', None)
        returns = {}
        self.invocation_returns = returns
        previous_exits = self.exit_states
        states = []
        capture_exits = (node.type == 'closure_expression'
                         and getattr(self, 'capture_closure_exits', False))
        self.exit_states = [('closure_expression', None, states, local)] if capture_exits else []
        previous_closure = getattr(self, 'invoking_closure', None)
        previous_call_position = getattr(self, 'closure_call_position', None)
        self.invoking_closure = node if node.type == 'closure_expression' else None
        self.closure_call_position = call_position
        try:
            result = self.evaluate(self.unit.expr(body), local, data)
        finally:
            self.invocation_returns = previous_returns
            self.exit_states = previous_exits
            self.invoking_closure = previous_closure
            self.closure_call_position = previous_call_position
        for name, original in tuple(local.items()):
            local[name] = self.merge_binding(original, (original, *(state.get(name, original)
                                                                   for state in states)))
        self.last_invocation_returns = returns
        if returns:
            result = self.merge_binding(result, (result, *returns.values()))
        if node.type == 'closure_expression':
            parameter_names = {name for pattern in patterns for name in self.unit.pattern_names(pattern)}
            for name in env.keys() & local.keys():
                if name not in parameter_names:
                    env[name] = local[name]
        if self.reads == before_reads:
            for value in arguments:
                if value.origins and value.pathish and not value.origins & self.wide and not any(
                        value.origins & origins for path, origins in self.read_origins.items() if path in self.reads):
                    self.record(value, exact=True)
        for index, parameter in enumerate(parameter_nodes):
            if index >= len(argument_expressions) or parameter.type != 'parameter':
                continue
            parameter_type = field(parameter, 'type')
            if parameter_type is None or parameter_type.type != 'reference_type' or not any(
                    child.type == 'mutable_specifier' for child in parameter_type.named_children):
                continue
            names = self.unit.pattern_names(field(parameter, 'pattern'))
            argument = argument_expressions[index]
            while argument.kind == 'borrow' and argument.args:
                argument = argument.args[0]
            if names and argument.kind == 'name':
                env[argument.value] = local.get(names[0], UNKNOWN)
        self.active_functions.remove(node.id)
        if result.pathish and any(v.origins and not v.pathish for v in arguments):
            for value in arguments:
                if value.origins and not value.pathish:
                    self.record(value)
            result = replace(result, changed=True)
        return replace(result, result_from=node.id) if result.text is not None and result.origins and not result.directory else result

    def filesystem_call(self, resolved, argument_values, argument_exprs, env, data):
        if not argument_values and resolved in (
                '::std::fs::OpenOptions::new', '::std::fs::OpenOptions::default',
                '::std::fs::File::options'):
            return Value(text_kind='open_options')
        terminal = resolved.split('::')[-1]
        if resolved in ({'::std::fs::' + reader for reader in READERS}
                        | {'::std::fs::File::open', '::std::fs::copy'}):
            if resolved == '::std::fs::copy' and len(argument_values) > 1:
                self.used.update(argument_values[1].origins)
            value = argument_values[0] if argument_values else UNKNOWN
            if value.query and value.bound is None:
                if resolved == '::std::fs::copy':
                    self.uncertain('A filesystem copy source cannot be evaluated')
                elif value.text_kind != 'display':
                    self.uncertain('A filesystem path argument cannot be evaluated')
                return UNKNOWN
            if value.text is None:
                self.uncertain('A filesystem path argument cannot be evaluated')
            self.record(value, exact=True)
            if terminal == 'read_dir':
                return replace(value, directory=True, bound=self.destination(value),
                               text_kind=None)
            if terminal in ('canonicalize', 'read_link'):
                self.uncertain('A filesystem result may redirect a path')
                self.record(value)
                return replace(value, text=None, changed=True)
            return UNKNOWN
        value = self.merge_values(argument_values)
        if value.origins and not data:
            self.record(value)
        self.uncertain('An unknown function may read a path')
        return replace(value, text=None, changed=True, text_kind=None)

    def evaluate(self, expression, env=None, data=False):
        env = self.env if env is None else env
        conditional = expression.node is not None and self.unit.conditional(expression.node)
        previous = dict(env) if conditional else None
        result = self._evaluate(expression, env, data)
        control = control_flow_node(expression.node)
        if expression.node is not None and not self.unit.disabled(expression.node):
            exit_kind = control.type
            if exit_kind in ('break_expression', 'continue_expression', 'return_expression'):
                label = next((self.unit.text(child).rstrip(':')
                              for child in control.named_children if child.type == 'label'), None)
                for construct, target, states, enclosing in reversed(self.exit_states):
                    if construct == 'block' and not (
                            exit_kind == 'break_expression' and label is not None and label == target):
                        continue
                    if (exit_kind == 'return_expression' and construct == 'closure_expression'
                            or exit_kind != 'return_expression' and construct != 'closure_expression'
                            and (label is None or label == target)):
                        if not self.charge_work(len(enclosing)):
                            break
                        snapshot = {}
                        for key in enclosing:
                            value = env.get(key, enclosing[key])
                            for local, outer, shadows in reversed(self.block_frames):
                                if local is enclosing:
                                    break
                                if key in shadows:
                                    value = outer.get(key, enclosing[key])
                                if outer is enclosing:
                                    break
                            snapshot[key] = value
                        states.append(snapshot)
                        if construct == 'block':
                            self.block_exit_values[id(states)].append(result)
                        elif (construct == 'loop_expression' and exit_kind == 'break_expression'
                              and id(states) in self.loop_exit_values):
                            self.loop_exit_values[id(states)].append(result)
                        break
        if self.steps > MAX_WORK_STEPS:
            self.used.update(result.origins)
            result = Value(origins=result.origins, changed=True, trusted=False, narrowable=False)
        if conditional:
            for key, value in previous.items():
                if env.get(key, UNKNOWN) is not value:
                    env[key] = self.merge_binding(value, (value, env.get(key, UNKNOWN)))
        if (control is not None and control.type == 'return_expression'
                and getattr(self, 'invocation_returns', None) is not None):
            previous_return = self.invocation_returns.get(control.id)
            self.invocation_returns[control.id] = (
                self.merge_binding(previous_return, (previous_return, result))
                if previous_return is not None else result)
        return result

    def _evaluate(self, expression, env=None, data=False):
        env = self.env if env is None else env
        consumed_iterators = []
        previous_root = getattr(self, 'evaluation_root', None)
        previous_position = getattr(self, 'evaluation_position', None)
        self.evaluation_position = expression.start if expression.node is not None else None
        if previous_root is None:
            self.evaluation_root = expression.node
        try:
            result = self._evaluate_result(expression, env, data, consumed_iterators)
            for receiver_expression, receiver in consumed_iterators:
                self.consume_iterator(receiver_expression, receiver, env)
            return result
        finally:
            self.evaluation_root = previous_root
            self.evaluation_position = previous_position

    def binding_rejected(self, expression):
        if self.binding_context is None or expression.kind not in ('macro', 'call', 'name'):
            return False
        key = (expression.kind, expression.value, expression.start)
        if key in self.rejected_bindings:
            return self.rejected_bindings[key]
        parent, offset = self.binding_context[:2]
        starts, offsets = (self.binding_context[4] if len(self.binding_context) > 4
                           else ((0,), (offset,)))
        macro = expression.kind == 'macro'
        resolved = self.unit.resolve(expression.value, expression.start, self.crate_root, macro=macro)
        rejected = False
        if (macro and self.unit.macro_standard(expression, self.crate_root)
                or isinstance(resolved, str) and resolved.startswith(('::std::', '::core::', '::alloc::'))
                or not macro and resolved == expression.value and resolved in (
                    READERS | {'fs::' + name for name in READERS} | {'File::open'})):
            budget_hits = parent.resolve_budget_hits
            contextual = replace(
                expression,
                start=expression.start + offsets[bisect.bisect_right(starts, expression.start) - 1],
                end=expression.end + offsets[bisect.bisect_right(starts, expression.end) - 1])
            target = parent.resolve(expression.value, contextual.start, self.crate_root, macro=macro)
            rejected = (not parent.macro_standard(contextual, self.crate_root) if macro
                        else target is not None and target != resolved)
            rejected = rejected and parent.resolve_budget_hits == budget_hits
        self.rejected_bindings[key] = rejected
        return rejected

    def _evaluate_result(self, expression, env, data, consumed_iterators):
        if not self.charge_work(1):
            return UNKNOWN
        kind, name, args = expression.kind, expression.value, expression.args
        node = expression.node
        if node is not None and self.unit.disabled(node):
            return UNKNOWN
        if self.binding_rejected(expression):
            if kind == 'call':
                for argument in args:
                    self.used.update(self.evaluate(argument, env, data).origins)
            return UNKNOWN
        if node is not None and node.type in ('macro_definition', 'use_declaration', 'extern_crate_declaration'):
            return UNKNOWN
        control = control_flow_node(node)
        if control is not None and control.type in ('break_expression', 'return_expression'):
            values = [self.evaluate(self.unit.expr(child), env, data)
                      for child in control_flow_values(node)]
            if control != node and len(values) > 1:
                return replace(self.merge_values(values), text=None, items=tuple(values), text_kind=None)
            return values[-1] if values else UNKNOWN
        if kind == 'literal':
            value = self.literal(expression)
            if value.text and any(p not in ('', '.', '..') for p in value.text.split('/')):
                self.candidates.update(value.origins)
            if data:
                self.used.update(value.origins)
            return value
        if kind == 'number':
            number = integer(name)
            if number is None and name not in ('true', 'false'):
                return Value(text_kind='display')
            return Value(str(number) if number is not None else name,
                         text_kind='display' if number is not None or name in ('true', 'false') else None)
        if kind == 'unary' and args:
            value = self.evaluate(args[0], env, data)
            number = integer(value.text or '') if value.text_kind == 'display' else None
            if name == '-' and number is not None:
                return replace(value, text=str(-number))
            if name == '!' and value.text_kind == 'display' and value.text in ('true', 'false'):
                return replace(value, text='false' if value.text == 'true' else 'true')
            if value.text_kind == 'display' and not value.origins and not value.pathish:
                return replace(value, text=None)
            self.uncertain('A unary expression cannot be evaluated')
            return replace(value, text=None, text_kind=None)
        if kind == 'cast':
            value = self.evaluate(args[0], env, data)
            target = field(node, 'type')
            primitive = target is not None and target.type == 'primitive_type' and self.unit.text(target) != 'str'
            return replace(value, text=None, text_kind='display' if primitive else None)
        if kind == 'name':
            return self.lookup(name, expression.start, env)
        if kind in ('borrow', 'group', 'statement'):
            if (args and (kind == 'borrow' and name == '&mut'
                    or node is not None and node.type == 'reference_expression'
                    and any(child.type == 'mutable_specifier' for child in node.named_children))):
                target = args[0]
                while target.args and (target.kind == 'group' or (
                        target.node is not None and target.node.type == 'parenthesized_expression')):
                    target = target.args[0]
                if target.node is not None and target.node.type == 'index_expression' and target.args:
                    receiver = self.evaluate(target.args[0], env, data)
                    for index in target.args[1:]:
                        self.evaluate(index, env, data)
                    return self.mutable_elements(target.args[0], receiver, env)
                receiver = self.evaluate(target, env, data)
                if (receiver.text_kind in ('array', 'slice')
                        or (receiver.text_kind or '').startswith('collection:')
                        or node is None or self.borrow_is_stored(node)):
                    result = self.mutable_elements(target, receiver, env)
                    return replace(result, text_kind=receiver.text_kind)
                return receiver
            values = [self.evaluate(arg, env, data) for arg in args]
            discarded = (kind == 'statement' and node is not None and node.children[-1].type == ';'
                         and not (args and args[-1].node is not None
                                  and control_flow_node(args[-1].node).type in (
                                      'break_expression', 'return_expression')))
            if discarded and values and values[-1].origins and values[-1].result_from is not None and not values[-1].directory:
                self.record(values[-1])
            elif discarded and values and values[-1].pathish and not values[-1].directory and not (
                    args and args[-1].kind == 'method' and args[-1].value in ('canonicalize', 'read_link')):
                value = values[-1]
                if value.function == 'ancestors':
                    if value.lexical_parent:
                        self.uncertain('A parent component requires lexical path analysis')
                    self.record(replace(value, origins=frozenset(('.',))) if value.rooted else value)
                elif value.bound is not None and value.changed:
                    self.used.update(value.origins)
                else:
                    self.record(value, exact=True)
            if discarded:
                return UNKNOWN
            result = values[-1] if values else UNKNOWN
            if node is not None and node.type == 'try_expression' and result.payload is not None:
                return result.payload
            if node is not None and node.type == 'try_expression' and result.directory:
                return replace(result, text_kind='iterator')
            return result
        if kind in ('array', 'tuple', 'array_repeat'):
            pending = [(expression, [])]
            while pending:
                current, values = pending[-1]
                if len(values) == len(current.args):
                    exact_items = current.kind in ('array', 'array_repeat') and all(
                        argument.kind != 'unknown' and (argument.node is None
                            or not self.unit.conditional(argument.node))
                        for argument in current.args)
                    if self.steps > MAX_WORK_STEPS:
                        for _, partial in pending:
                            self.used.update(self.merge_values(partial, merge_items=False).origins)
                        return UNKNOWN
                    if current.kind == 'array_repeat' or current.node is not None and field(current.node, 'length') is not None:
                        length = integer(values[-1].text or '') if values else None
                        if length is None or not 0 <= length <= 512:
                            exact_items = False
                            self.uncertain('An array repeat length cannot be evaluated within the analysis budget')
                            values = [replace(self.merge_values(values, merge_items=False), text=None,
                                              items=(), exact_items=False, changed=True)]
                        else:
                            if length == 0:
                                self.used.update(self.merge_values(values[:1], merge_items=False).origins)
                            if not self.charge_work(length):
                                for _, partial in pending:
                                    self.used.update(self.merge_values(partial, merge_items=False).origins)
                                return UNKNOWN
                            values = values[:1] * length
                    result = replace(self.merge_values(values, merge_items=False), items=tuple(values),
                                     function=None, payload=None, exact_items=exact_items,
                                     exact_index_prefix=None,
                                     text_kind='array' if current.kind in ('array', 'array_repeat') else None)
                    pending.pop()
                    if not pending:
                        return result
                    pending[-1][1].append(result)
                else:
                    argument = current.args[len(values)]
                    if argument.kind in ('array', 'tuple', 'array_repeat'):
                        pending.append((argument, []))
                    else:
                        values.append(self.evaluate(argument, env, data))
        if kind == 'closure_expression':
            concrete_callback = getattr(self, 'concrete_callback_argument', False)
            before_callback = dict(env) if getattr(self, 'callback_argument', False) else None
            local = dict(env)
            self.concrete_callback_argument = False
            try:
                result = self.invoke(node, (), local, data=data)
            finally:
                self.concrete_callback_argument = concrete_callback
            if not concrete_callback:
                for key, previous in tuple(env.items()):
                    if local.get(key, UNKNOWN) is not previous:
                        env[key] = self.merge_binding(previous, (previous, local.get(key, UNKNOWN)))
            if before_callback is not None and not concrete_callback:
                self.invalidate_callback_bindings(before_callback, env)
            return Value(origins=result.origins, function=node)
        if kind == 'block':
            return self.evaluate_block(node, env, data)
        if kind == 'token_block':
            self.uncertain('A macro contains statements that require expansion')
            for value in env.values():
                if value.origins:
                    self.record(value)
            return replace(self.merge_values(self.evaluate(arg, env, data) for arg in args),
                           text_kind=None)
        if kind == 'let_declaration':
            value = self.evaluate(self.unit.expr(field(node, 'value')), env, data)
            annotation = field(node, 'type')
            if (annotation is not None and annotation.type == 'primitive_type'
                    and self.unit.text(annotation) != 'str' and not value.origins and not value.pathish):
                value = replace(value, text_kind='display')
            if self.unit.conditional(node) and (value.origins or value.pathish or self.relative(value.text) is not None
                                                or field(node, 'pattern').type == 'struct_pattern'):
                self.uncertain('A conditional path binding cannot be selected statically')
            if value.origins and value.binding is None:
                value = replace(value, binding=node.id)
            self.origin_bindings.update(value.origins)
            if value.function is not None and not isinstance(value.function, str) and value.function.type == 'function_item' and not field(value.function, 'parameters').named_children:
                result = self.invoke(value.function, (), env)
                if result.origins:
                    self.record(result)
            if value.origins and not data and (value.changed and value.query and value.bound is not None
                                              or value.pathish and value.text is None and not value.items and
                                              (not value.directory or value.changed)):
                self.record(value)
            previous = dict(env)
            alternative = field(node, 'alternative')
            if alternative:
                self.evaluate(self.unit.expr(alternative), dict(previous), data)
            self.bind(field(node, 'pattern'), value, env)
            if self.unit.conditional(node):
                for bound_name in self.unit.pattern_names(field(node, 'pattern')):
                    bound = env.get(bound_name, UNKNOWN)
                    original = previous.get(bound_name, bound)
                    env[bound_name] = self.merge_binding(original, (original, bound))
            return value
        if kind == 'let_condition':
            value = self.evaluate(self.unit.expr(field(node, 'value')), env, data)
            self.bind(field(node, 'pattern'), value, env)
            return value
        if node is not None and node.type == 'struct_expression':
            body = field(node, 'body')
            entries = [n for n in body.named_children if n.type in (
                'field_initializer', 'shorthand_field_initializer')] if body else []
            names = tuple(ident(self.unit.text(field(n, 'field') or n.named_children[0])) for n in entries)
            values = tuple(self.lookup(key, n.start_byte, env) if n.type == 'shorthand_field_initializer'
                           else self.evaluate(self.unit.expr(field(n, 'value')), env, data)
                           for key, n in zip(names, entries))
            if any(n.type == 'shorthand_field_initializer' and (
                    value is UNKNOWN or any(binding.conditional for binding in self.unit.visible(key, n.start_byte)))
                   for key, n, value in zip(names, entries, values)):
                self.uncertain('A shorthand struct field binding cannot be selected statically')
            return replace(self.merge_values(values, merge_items=False), items=values,
                           text_kind=None, exact_items=False,
                           fields=names)
        if kind in ('const_item', 'static_item'):
            value = self.evaluate(self.unit.expr(field(node, 'value')), env, data)
            if self.unit.conditional(node) and (value.origins or value.pathish or self.relative(value.text) is not None):
                self.uncertain('A conditional path binding cannot be selected statically')
            bound_name = ident(self.unit.text(field(node, 'name')))
            original = env.get(bound_name, value)
            env[bound_name] = self.merge_binding(original, (original, value)) if self.unit.conditional(node) else value
            return value
        if kind == 'function_item':
            env[ident(self.unit.text(field(node, 'name')))] = Value(function=node)
            return UNKNOWN
        if kind == 'mod_item':
            if node.id in self.external_modules:
                return UNKNOWN
            body = field(node, 'body')
            if body:
                for child in body.named_children:
                    if child.type not in COMMENTS | {'attribute_item', 'inner_attribute_item'}:
                        self.evaluate(self.unit.expr(child), {}, data)
            return UNKNOWN
        if kind == 'for_expression':
            value = self.evaluate(self.unit.expr(field(node, 'value')), env, data)
            self.consume_iterator(self.unit.expr(field(node, 'value')), value, env)
            if value.function == 'ancestors':
                if value.lexical_parent:
                    self.uncertain('A parent component requires lexical path analysis')
                self.record(value)
                value = replace(value, text=None, changed=True)
            if value.function in ('Some', 'Ok'):
                values = (value.payload if value.payload is not None else UNKNOWN,)
            elif value.function in ('Err', 'None'):
                values = (UNKNOWN,)
            else:
                values = value.items or (value,)
            if not value.items and not value.directory and value.function not in ('Some', 'Ok', 'Err', 'None'):
                value = Value(origins=value.origins, changed=True, trusted=value.trusted)
                values = (value,)
            pattern_names = set(self.unit.pattern_names(field(node, 'pattern')))
            outcomes = (dict(env) if value.items
                        and (not value.exact_items
                             or self.loop_has_possible_exit(field(node, 'body'))) else {})
            stop = self.loop_exit_statement(field(node, 'body')) if value.exact_items else None
            may_continue = any(child.type == 'continue_expression'
                               for child, _ in self.loop_exit_nodes(field(node, 'body')))
            if len(values) > 1 and stop is not None:
                for item in values[1:]:
                    self.candidates.update(item.origins)
                    self.used.update(item.origins)
                self.uncertain('A loop may exit before later items')
                values = values[:1]
            for item in values:
                if not self.charge_work(1):
                    break
                local = dict(env)
                self.bind(field(node, 'pattern'), item, local)
                self.evaluate_loop_body(node, local, data, stop)
                for key in env:
                    if key not in pattern_names and local.get(key) is not env[key]:
                        if not value.items and any(v.origins or self.relative(v.text) is not None
                                                   for v in (env[key], local.get(key, UNKNOWN))):
                            self.uncertain('A loop may change an outer path binding across iterations')
                        env[key] = (local.get(key, UNKNOWN) if not may_continue and (value.items or (
                                    local.get(key, UNKNOWN).items and not env[key].origins)) else
                                    self.merge_binding(env[key], (env[key], local.get(key, UNKNOWN))))
                        if key in outcomes:
                            outcomes[key] = self.merge_binding(outcomes[key], (outcomes[key], env[key]))
            env.update(outcomes)
            return UNKNOWN
        if kind in ('if_expression', 'while_expression'):
            local = dict(env)
            condition = field(node, 'condition')
            self.evaluate(self.unit.expr(condition), local, data)
            condition_lets = [child for child in walk(condition) if child.type == 'let_condition'] if condition else []
            condition_names = {name for child in condition_lets
                               for name in self.unit.pattern_names(field(child, 'pattern'))}
            condition_writes = condition is not None and any(
                child.type in ('assignment_expression', 'compound_assignment_expr')
                for child in walk(condition))
            if condition_names.intersection(env) and condition_writes:
                self.uncertain('A condition may write an outer binding hidden by a let pattern')
            other = dict(local)
            if condition_lets and condition_writes:
                for key in env:
                    if other.get(key, UNKNOWN) is not env[key]:
                        other[key] = self.merge_alternatives((env[key], other.get(key, UNKNOWN)))
            for key in condition_names:
                if key in env:
                    other[key] = env[key]
                else:
                    other.pop(key, None)
            yes = (self.evaluate_loop_body(node, local, data) if kind == 'while_expression' else
                   self.evaluate(self.unit.expr(field(node, 'consequence')), local, data))
            alternative = field(node, 'alternative')
            no = self.evaluate(self.unit.expr(alternative), other, data) if alternative is not None else UNKNOWN
            for key in env:
                if key not in condition_names and (local.get(key) is not env[key] or other.get(key) is not env[key]):
                    alternatives = (env[key], local.get(key, UNKNOWN), other.get(key, UNKNOWN))
                    env[key] = self.merge_binding(env[key], alternatives[1:])
                    if kind == 'while_expression' and any(
                            v.origins or self.relative(v.text) is not None for v in alternatives):
                        self.uncertain('A loop may change an outer path binding across iterations')
            return self.merge_alternatives((yes, no)) if kind == 'if_expression' else self.merge_values((yes, no))
        if kind == 'match_expression':
            value = self.evaluate(self.unit.expr(field(node, 'value')), env, data)
            body = field(node, 'body')
            results = []
            branches = []
            for arm in body.named_children if body else ():
                if arm.type != 'match_arm':
                    continue
                local = dict(env)
                pattern = field(arm, 'pattern')
                self.bind(pattern, value, local)
                condition = field(pattern, 'condition') if pattern else None
                if condition:
                    before_guard = dict(local)
                    self.evaluate(self.unit.expr(condition), local, data)
                    if any(local.get(key, UNKNOWN) is not previous
                           for key, previous in before_guard.items()):
                        self.uncertain('A match guard may change bindings visible to later arms')
                results.append(self.evaluate(self.unit.expr(field(arm, 'value')), local, data))
                pattern_names = set(self.unit.pattern_names(pattern))
                branches.append({key: local.get(key, UNKNOWN) for key in env if key not in pattern_names})
            for key in env:
                env[key] = self.merge_binding(env[key], (branch.get(key, env[key]) for branch in branches))
            return self.merge_alternatives(results)
        if kind == 'loop_expression':
            values = []
            local = dict(env)
            for _ in range(2):
                values.append(self.evaluate_loop_body(node, local, data))
                for key in env:
                    if local.get(key) is not env[key]:
                        alternatives = (env[key], local.get(key, UNKNOWN))
                        env[key] = self.merge_binding(env[key], alternatives)
                        if any(v.origins or self.relative(v.text) is not None for v in alternatives):
                            self.uncertain('A loop may change an outer path binding across iterations')
                local = dict(env)
            return self.merge_values(values)
        if kind == 'assign':
            value = self.evaluate(args[1], env, data)
            target = args[0]
            while target.kind == 'borrow' and target.args:
                target = target.args[0]
            base = target
            element_write = False
            mutable_access = False
            while base.args and (base.kind in ('borrow', 'group', 'field', 'method') or (
                    base.node is not None and base.node.type == 'index_expression')):
                element_write = element_write or (base.node is not None and base.node.type == 'index_expression')
                mutable_access = mutable_access or (base.kind == 'method' and base.value in (
                    'get_mut', 'first_mut', 'last_mut', 'iter_mut', 'split_at_mut',
                    'chunks_mut', 'as_mut_slice', 'values_mut'))
                base = base.args[0]
            if element_write:
                self.mutable_elements(target, self.evaluate(base, env, data), env)
            elif mutable_access:
                self.evaluate(target, env, data)
            elif target.kind == 'name':
                if name != '=':
                    receiver = env.get(target.value, UNKNOWN)
                    if (name == '+=' and receiver.text_kind == 'string'
                            and (value.rooted or value.text_kind in ('str', 'string'))):
                        value = self.append_string(receiver, value)
                    else:
                        value = replace(self.merge_values((receiver, value)), text=None, text_kind=None)
                        if value.origins or self.relative(receiver.text) is not None:
                            self.uncertain('A compound assignment may change a path')
                env[target.value] = value
                if args[0].kind == 'borrow' and value.origins and not data:
                    self.record(value)
            elif target.kind in ('tuple', 'array'):
                for index, element in enumerate(target.args):
                    if element.kind == 'name':
                        env[element.value] = value.items[index] if index < len(value.items) else value
            elif target.kind == 'field' and name == '=':
                fields = []
                base = target
                while base.kind in ('field', 'borrow') and base.args:
                    if base.kind == 'field':
                        fields.append(ident(base.value))
                    base = base.args[0]
                aggregate = env.get(base.value, UNKNOWN) if base.kind == 'name' else UNKNOWN
                parents = []
                for field_name in reversed(fields):
                    index = aggregate.fields.index(field_name) if field_name in aggregate.fields else integer(field_name)
                    if index is None or index >= len(aggregate.items):
                        self.uncertain('An assignment destination cannot be updated')
                        break
                    parents.append((aggregate, index))
                    aggregate = aggregate.items[index]
                else:
                    updated = value
                    for aggregate, index in reversed(parents):
                        items = list(aggregate.items)
                        items[index] = updated
                        updated = replace(self.merge_values(items, merge_items=False), items=tuple(items),
                                          fields=aggregate.fields, text_kind=aggregate.text_kind,
                                          exact_items=aggregate.exact_items)
                    if base.kind == 'name':
                        env[base.value] = updated
                    else:
                        self.uncertain('An assignment destination cannot be updated')
            else:
                self.uncertain('An assignment destination cannot be updated')
            return value
        if kind == 'binary':
            left = self.evaluate(args[0], env, data)
            if name in ('&&', '||'):
                truth = left.text if left.text_kind == 'display' else None
                if truth == ('false' if name == '&&' else 'true'):
                    return left
                if truth not in ('true', 'false'):
                    local = dict(env)
                    right = self.evaluate(args[1], local, data)
                    for key in env:
                        env[key] = self.merge_binding(env[key], (env[key], local.get(key, UNKNOWN)))
                else:
                    right = self.evaluate(args[1], env, data)
                if truth in ('true', 'false'):
                    return right
                values = [left, right]
            else:
                values = [left, self.evaluate(args[1], env, data)]
            value = self.merge_values(values)
            if (name == '+' and left.text_kind == 'string'
                    and (values[1].rooted or values[1].text_kind in ('str', 'string'))
                    and (left.rooted or values[1].rooted or not value.origins)):
                return self.append_string(left, values[1])
            if name in ('==', '!=', '<', '>', '<=', '>=', '&&', '||'):
                for operand in values:
                    if operand.pathish and operand.origins and operand.text is not None:
                        self.record(operand, exact=True)
                self.used.update(value.origins)
                return Value(origins=value.origins, query=True, binding=value.binding,
                             text_kind='display' if all(v.text_kind == 'display' for v in values) else None)
            if value.query:
                return value
            if value.origins and not data:
                return self.arbitrary(value)
            return replace(value, text=None, changed=True,
                           text_kind='display' if all(v.text_kind == 'display' for v in values) else None)
        if kind == 'field':
            value = self.evaluate(args[0], env, data)
            name = ident(name)
            index = value.fields.index(name) if name in value.fields else integer(name)
            if index is None:
                target = self.lookup('self::' + name, expression.start, env)
                if target.function is not None:
                    return target
            if index is not None and 0 <= index < len(value.items):
                return value.items[index]
            return replace(value, text=None, items=(), fields=(), function=None, text_kind=None,
                           directory=False, bound=None, exact_items=False, changed=True)
        if kind == 'macro':
            return self.macro(expression, env, data)
        if kind == 'method':
            if not args[1:]:
                if self.zero_argument_functions is None:
                    self.zero_argument_functions = {}
                    for function in self.function_nodes.values():
                        if (not field(function, 'parameters').named_children
                                and not (function.parent.type == 'declaration_list'
                                         and function.parent.parent.type in ('trait_item', 'impl_item'))):
                            function_name = self.unit.text(field(function, 'name'))
                            self.zero_argument_functions.setdefault(function_name, []).append(function)
                candidates = self.zero_argument_functions.get(name, ())
                if len(candidates) == 1:
                    self.uncertain('A method reference has no verified function binding')
                    return self.invoke(candidates[0], (), env)
            if id(expression) not in self.method_receivers and args[0].kind == 'method':
                chain, current = [], expression
                while current.kind == 'method':
                    chain.append(current)
                    current = current.args[0]
                receiver = self.evaluate(current, env, data)
                for method in reversed(chain):
                    self.method_receivers[id(method)] = receiver
                    receiver = self.evaluate(method, env, data)
                return receiver
            receiver = self.method_receivers.pop(id(expression)) if id(expression) in self.method_receivers else self.evaluate(args[0], env, data)
            lazy_callback = (receiver.text_kind == 'iterator' and self.std_method(name, expression.start)
                             and name in ('map', 'filter_map', 'flat_map', 'filter', 'inspect',
                                          'map_while', 'take_while', 'skip_while', 'scan',
                                          'intersperse_with', 'map_windows'))
            eager_callback = (receiver.text_kind == 'iterator' and self.std_method(name, expression.start)
                              and name in ('for_each', 'try_for_each', 'any', 'all', 'find',
                                           'find_map', 'position', 'rposition', 'fold'))
            standard_iterator = receiver.text_kind == 'iterator'
            if (standard_iterator or receiver.function == 'ancestors') and self.std_method(
                    name, expression.start) and name not in (
                    'clone', 'size_hint', 'len', 'is_empty', 'by_ref'):
                consumed_iterators.append((args[0], receiver))
            if (standard_iterator and name == 'by_ref' and not args[1:]
                    and self.std_method(name, expression.start)):
                if node is not None and self.borrow_is_stored(node, include_arguments=True):
                    self.consume_iterator(args[0], receiver, env)
                return receiver
            walkdir_callback = receiver.text_kind == 'walkdir_builder' and name in (
                'sort_by', 'sort_by_key', 'filter_entry')
            vec_callback = receiver.text_kind == 'collection:Vec' and name in (
                'retain', 'retain_mut', 'dedup_by', 'dedup_by_key')
            callback_method = (vec_callback or walkdir_callback or standard_iterator and name in (
                'map', 'filter_map', 'flat_map', 'for_each', 'try_for_each',
                'filter', 'any', 'all', 'find', 'find_map', 'position', 'rposition',
                'inspect', 'map_while', 'take_while', 'skip_while', 'scan',
                'fold', 'rfold', 'try_fold', 'try_rfold', 'reduce', 'try_reduce',
                'partition', 'partition_in_place', 'is_partitioned', 'try_find',
                'intersperse_with', 'map_windows', 'eq_by', 'ne_by', 'cmp_by',
                'partial_cmp_by', 'is_sorted_by', 'is_sorted_by_key',
                'min_by', 'max_by', 'min_by_key', 'max_by_key'))
            previous_callback_argument = getattr(self, 'callback_argument', False)
            previous_concrete_callback = getattr(self, 'concrete_callback_argument', False)
            self.callback_argument = (previous_callback_argument or callback_method
                                      and self.std_method(name, expression.start, receiver))
            self.concrete_callback_argument = (eager_callback and name in ('any', 'all')
                                               and bool(receiver.items))
            try:
                values = [self.evaluate(arg, env, data) for arg in args[1:]]
            finally:
                self.callback_argument = previous_callback_argument
                self.concrete_callback_argument = previous_concrete_callback
            if not self.std_method(name, expression.start, receiver):
                return self.unknown_method(expression, receiver, values, env, data)
            if (receiver.function == 'ancestors' and receiver.lexical_parent
                    and name not in ('next', 'nth', 'clone', 'by_ref')):
                self.uncertain('A parent component requires lexical path analysis')
                receiver = replace(receiver, text=None, changed=True)
            rooted_mutation = receiver.rooted and name in (
                'replace_range', 'insert', 'insert_str', 'truncate', 'clear', 'retain',
                'drain', 'remove', 'pop', 'split_off', 'make_ascii_lowercase', 'make_ascii_uppercase')
            if (receiver.rooted
                    and (rooted_mutation
                         or name in TRANSFORMATIONS | {'repeat', 'len', 'get', 'get_unchecked',
                                                   'chars', 'bytes', 'as_bytes', 'into_bytes',
                                                   'as_encoded_bytes', 'to_lowercase', 'to_uppercase',
                                                   'to_ascii_lowercase', 'to_ascii_uppercase'}
                         or name.startswith(('replace', 'split', 'rsplit')))):
                self.uncertain('A string transformation may change its rooted prefix')
                merged = self.merge_values((receiver, *values))
                if rooted_mutation:
                    self.invalidate_collection(args[0], merged, env)
                return replace(receiver, text=None, origins=merged.origins,
                               trusted=merged.trusted, normalized=merged.normalized,
                               changed=True, text_kind=None)
            if (args[0].kind != 'name'
                    and receiver.text_kind not in ('array', 'slice')
                    and not (receiver.text_kind or '').startswith('collection:')
                    and (receiver.pathish or receiver.origins
                         or receiver.text_kind in ('string', 'pathbuf', 'osstring'))
                    and name in ('push_str', 'push', 'insert', 'insert_str', 'clear', 'truncate',
                                 'set_file_name', 'set_extension', 'add_extension', 'pop', 'extend',
                                 'remove', 'retain', 'replace_range', 'drain', 'split_off',
                                 'as_mut_str', 'as_mut_os_str', 'as_mut_vec', 'as_encoded_bytes_mut')):
                origins = self.invalidate_collection(
                    args[0], self.merge_values((receiver, *values), merge_items=False), env)
                self.uncertain('An assignment destination cannot be updated')
                return Value(origins=origins, changed=True)
            mutable_receiver = receiver
            while mutable_receiver.payload is not None:
                mutable_receiver = mutable_receiver.payload
            if (name in ('get_mut', 'first_mut', 'last_mut', 'iter_mut', 'split_at_mut',
                         'chunks_mut', 'as_mut_slice', 'values_mut', 'as_mut')
                    and (receiver.text_kind in ('array', 'slice')
                         or (receiver.text_kind or '').startswith('collection:')
                         or mutable_receiver.text_kind in ('array', 'slice')
                         or (mutable_receiver.text_kind or '').startswith('collection:')
                         or receiver.function in ('Some', 'Ok') and receiver.payload is not None
                         and name in ('iter_mut', 'as_mut', 'get_mut'))):
                result = self.mutable_elements(args[0], receiver, env)
                if name == 'iter_mut' and receiver.function in ('Some', 'Ok'):
                    return replace(result, items=(UNKNOWN,), text_kind='iterator', exact_items=False)
                return replace(result, text_kind='iterator') if name in (
                    'iter_mut', 'chunks_mut', 'values_mut') else result
            if name in ('unwrap_or_default', 'unwrap', 'expect'):
                if receiver.function in ('Err', 'None'):
                    return UNKNOWN
                if receiver.payload is not None:
                    return receiver.payload
            if (receiver.directory and receiver.text_kind != 'walkdir_builder'
                    and name in ('unwrap_or_default', 'unwrap', 'expect', 'flatten')):
                return replace(receiver, text_kind='iterator')
            if callback_method and values:
                callback = values[-1].function
                if callback is None or isinstance(callback, str) or callback.type not in ('closure_expression', 'function_item'):
                    resolved = callback
                    if (values[-1].trusted and isinstance(resolved, str) and resolved.startswith('::std::fs::')
                            and not self.unit.foreign_glob(expression.start)
                            and not self.unit.enclosing_expansion(expression.start)):
                        self.uncertain('An iterator callback may read a path lazily')
                        value = self.merge_values((receiver, *receiver.items, *values), merge_items=False)
                        self.used.update(value.origins)
                        return Value(origins=value.origins, changed=True, trusted=False,
                                     text_kind='iterator' if lazy_callback else None)
                    else:
                        self.uncertain('An iterator callback has no verified filesystem binding')
                elif lazy_callback:
                    output = (self.invoke(callback, (), env, data=data)
                              if callback.type == 'function_item' else values[-1])
                    self.uncertain('An iterator callback may read a path lazily')
                    value = self.merge_values((receiver, *receiver.items, *values, output), merge_items=False)
                    self.used.update(value.origins)
                    return Value(origins=value.origins, changed=True, trusted=False, text_kind='iterator')
                elif (vec_callback or walkdir_callback) and callback.type == 'function_item':
                    self.uncertain('An iterator callback has no verified filesystem binding')
                elif eager_callback and not (name in ('any', 'all') and callback.type == 'closure_expression'):
                    if callback.type == 'function_item':
                        self.invoke(callback, (), env, data=data)
                    return UNKNOWN
            if receiver.text_kind == 'walkdir_builder':
                if name == 'into_iter' and not values:
                    return replace(receiver, text_kind='iterator')
                if name in ('follow_links', 'follow_root_links') and not (
                        len(args) == 2 and args[1].kind == 'number' and args[1].value == 'false'):
                    return self.unknown_method(expression, receiver, values, env, data)
                if name in ('min_depth', 'max_depth', 'follow_links', 'sort_by',
                            'sort_by_key', 'filter_entry', 'sort_by_file_name', 'contents_first',
                            'same_file_system', 'max_open', 'follow_root_links'):
                    return receiver
                return self.unknown_method(expression, receiver, values, env, data)
            if receiver.text_kind == 'collection:Vec' and name == 'append':
                return self.unknown_method(expression, receiver, values, env, data)
            bindings = (self.unit.visible(args[0].value, expression.start)
                        if args[0].kind == 'name' else ())
            local_collection = bool(bindings and bindings[0].kind == 'let')
            if (receiver.text_kind == 'collection:Vec'
                    and (local_collection or args[0].kind != 'name' or name != 'push')
                    and name in (
                    'push', 'insert', 'clear', 'truncate', 'pop', 'remove', 'swap_remove',
                    'retain', 'retain_mut', 'dedup_by', 'dedup_by_key', 'drain')):
                items = None
                if name == 'clear' and not values:
                    items = ()
                elif local_collection and receiver.exact_items and name == 'push' and len(values) == 1:
                    items = receiver.items + (values[0],)
                exact_push = items is not None and name == 'push'
                aggregate = self.merge_values(
                    (receiver, *values) if exact_push else (receiver, *receiver.items, *values),
                    merge_items=False)
                origins = aggregate.origins
                self.candidates.update(origins)
                if name in ('clear', 'truncate', 'drain', 'pop', 'remove', 'swap_remove'):
                    self.used.update(self.merge_values((receiver, *receiver.items), merge_items=False).origins)
                if items is not None and self.charge_work(1 if exact_push else len(items)):
                    result = replace(aggregate if exact_push else self.merge_values(items, merge_items=False),
                                     text=None, items=items,
                                     origins=origins, exact_items=receiver.exact_items,
                                     function=None, payload=None, text_kind='collection:Vec')
                else:
                    result = replace(receiver, origins=origins,
                                     text=None, items=(), exact_items=False, changed=True)
                if args[0].kind == 'name':
                    env[args[0].value] = result
                else:
                    base = args[0]
                    while base.kind in ('field', 'borrow', 'group') and base.args:
                        base = base.args[0]
                    if base.kind == 'name' and base.value in env:
                        env[base.value] = replace(env[base.value], origins=env[base.value].origins | result.origins,
                                                  text=None, items=(), exact_items=False, changed=True)
                    self.uncertain('An assignment destination cannot be updated')
                if local_collection or name != 'push':
                    return UNKNOWN
            if receiver.text_kind == 'open_options':
                if name in ('read', 'write', 'append', 'truncate', 'create', 'create_new') and len(values) == 1:
                    if values[0].text_kind == 'display' and values[0].text in ('true', 'false'):
                        return receiver
                if name == 'open' and len(values) == 1:
                    self.record(values[0], exact=True)
                    return UNKNOWN
            if (name in ('clone', 'to_vec', 'to_owned') and not values
                    and (receiver.text_kind in ('array', 'slice')
                         or (receiver.text_kind or '').startswith('collection:'))):
                return replace(receiver, text_kind='collection:Vec' if name == 'to_vec' else receiver.text_kind)
            if name in PRESERVING:
                if receiver.origins and receiver.bound is not None and (
                        not receiver.verified or name in ('into_os_string', 'into_boxed_path') and not receiver.owned):
                    self.record(receiver)
                    return replace(receiver, text=None, changed=True)
                if receiver.bound is not None and name in ('to_str', 'to_string_lossy'):
                    return replace(receiver, changed=True)
                if name == 'to_path_buf' and receiver.verified and receiver.pathish:
                    return receiver.convert_path(text_kind='pathbuf')
                if name in ('into', 'as_ref', 'into_bytes', 'as_bytes', 'as_encoded_bytes',
                            'into_os_string', 'into_string', 'into_boxed_path'):
                    return receiver.convert_path(text_kind=None)
                if name == 'as_str' and receiver.text_kind == 'string':
                    return receiver.convert_path(text_kind='str')
                if (name == 'to_owned' and receiver.text_kind == 'str') or (
                        name == 'to_string' and receiver.text_kind in ('str', 'string', 'char', 'display')):
                    return receiver.convert_path(text_kind='string')
                return receiver
            if name == 'display':
                self.uncertain('A display adapter is not an unchanged path conversion')
                return replace(receiver, changed=receiver.bound is not None, trusted=False)
            if name in ('file_name', 'file_stem', 'extension'):
                self.used.update(receiver.origins)
                if receiver.directory:
                    return UNKNOWN
                if (receiver.verified and receiver.pathish and receiver.bound is None and receiver.text is not None
                        and '\\' not in receiver.text and not values):
                    parts = path_components(receiver.text)
                    if parts and parts[-1] not in ('/', '.', '..'):
                        filename = parts[-1]
                        stem, dot, extension = filename.rpartition('.')
                        if name == 'file_name':
                            return Value(filename, trusted=receiver.trusted)
                        if name == 'file_stem':
                            return Value(stem if dot and stem else filename, trusted=receiver.trusted)
                        if dot and stem:
                            return Value(extension, trusted=receiver.trusted)
                return replace(receiver, text=None, pathish=False, query=receiver.bound is not None,
                               changed=receiver.bound is not None, text_kind=None)
            if name in TRANSFORMATIONS:
                text = None
                if (receiver.text is not None and receiver.text_kind in ('str', 'string')
                        and not receiver.pathish):
                    if name in ('trim', 'trim_start', 'trim_end') and not values:
                        whitespace = ''.join(chr(c) for c in (*range(9, 14), 32, 133, 160, 5760,
                                                             *range(8192, 8203), 8232, 8233, 8239, 8287, 12288))
                        operation = {'trim': str.strip, 'trim_start': str.lstrip, 'trim_end': str.rstrip}[name]
                        text = operation(receiver.text, whitespace)
                    elif (len(values) == 1 and values[0].text is not None
                          and values[0].text_kind in ('str', 'string', 'char')):
                        pattern = values[0].text
                        if name == 'strip_prefix' and receiver.text.startswith(pattern):
                            text = receiver.text[len(pattern):]
                        elif name == 'strip_suffix' and receiver.text.endswith(pattern):
                            text = receiver.text[:-len(pattern)] if pattern else receiver.text
                        elif name in ('trim_start_matches', 'trim_end_matches', 'trim_matches'):
                            start, end = 0, len(receiver.text)
                            if pattern and name in ('trim_start_matches', 'trim_matches'):
                                while receiver.text.startswith(pattern, start, end):
                                    start += len(pattern)
                            if pattern and name in ('trim_end_matches', 'trim_matches'):
                                while receiver.text.endswith(pattern, start, end):
                                    end -= len(pattern)
                            text = receiver.text[start:end]
                value = self.merge_values((receiver, *values))
                if receiver.rooted:
                    self.used.update(value.origins)
                    self.uncertain('A string transformation may change its rooted prefix')
                    return replace(receiver, text=None, origins=value.origins, changed=True,
                                   trusted=value.trusted, pathish=False, text_kind=None)
                if text is not None:
                    self.used.update(value.origins)
                    origin = self.relative(text)
                    origins = frozenset((origin,)) if origin is not None and (
                        self.cwd_relative or self.manifest_relative or text.startswith('/../')) else frozenset()
                    return Value(text, origins, trusted=value.trusted, text_kind='str')
                self.used.update(value.origins)
                return replace(receiver, text=None, changed=receiver.bound is not None,
                               pathish=False, query=False, text_kind=None)
            if name in QUERIES:
                self.used.update(self.merge_values((receiver, *values), merge_items=False).origins)
                if receiver.pathish and receiver.text is not None and receiver.origins:
                    self.record(receiver, exact=True)
                receiver_kind = receiver.text_kind
                standard_query = (
                    receiver_kind in ('str', 'string', 'array', 'slice') and name in (
                        'len', 'is_empty', 'starts_with', 'ends_with', 'contains',
                        'eq', 'ne', 'cmp', 'is_ascii', 'eq_ignore_ascii_case')
                    or receiver_kind == 'string' and name == 'capacity'
                    or receiver_kind == 'display' and name in ('eq', 'ne', 'cmp')
                    or receiver_kind == 'char' and name in (
                        'eq', 'ne', 'cmp', 'is_ascii', 'eq_ignore_ascii_case')
                    or (receiver.pathish or receiver_kind in ('path', 'pathbuf')) and name in (
                        'starts_with', 'ends_with', 'is_absolute', 'is_relative', 'has_root',
                        'eq', 'ne', 'cmp')
                    or receiver_kind == 'pathbuf' and name == 'capacity'
                    or receiver_kind == 'osstring' and name in (
                        'len', 'is_empty', 'capacity', 'eq', 'ne', 'cmp')
                    or (receiver_kind or '').startswith('collection:') and name in (
                        'len', 'is_empty', 'capacity', 'contains', 'contains_key', 'eq', 'ne', 'cmp')
                    or receiver_kind == 'iterator' and name in (
                        'count', 'len', 'is_empty', 'eq', 'ne', 'cmp')
                    or receiver.function in ('Some', 'None') and name in ('is_some', 'is_none')
                    or receiver.function in ('Ok', 'Err') and name in ('is_ok', 'is_err'))
                return replace(receiver, text=None, changed=receiver.bound is not None,
                               pathish=False, query=True,
                               text_kind='display' if standard_query else None)
            if name in READERS | PATH_QUERIES:
                if not receiver.pathish and any(v.origins and v.pathish for v in values):
                    self.uncertain('A method may read a path argument')
                    for value in values:
                        self.record(value)
                    return UNKNOWN
                if name in PATH_QUERIES and not receiver.pathish:
                    self.uncertain('A path query has no verified path receiver')
                    self.used.update(receiver.origins)
                    return UNKNOWN
                path_method = name in PATH_QUERIES | {'read_dir', 'metadata', 'symlink_metadata', 'canonicalize', 'read_link'}
                if not receiver.verified or not receiver.pathish or not path_method:
                    self.uncertain('A method reader has no verified path receiver')
                    receiver = replace(receiver, trusted=False)
                self.record(receiver, exact=receiver.verified and receiver.pathish and path_method)
                if name == 'read_dir':
                    if not receiver.verified or not receiver.pathish:
                        return replace(receiver, directory=True, bound=self.destination(receiver),
                                       text_kind=None)
                    return replace(receiver, directory=True, bound=self.destination(receiver),
                                   text_kind=None)
                if name in ('canonicalize', 'read_link'):
                    self.uncertain('A filesystem result may redirect a path')
                    self.record(receiver)
                    return replace(receiver, text=None, changed=True)
                return replace(receiver, text=None, changed=True, pathish=False, query=True)
            if name == 'join':
                argument = values[0] if values else UNKNOWN
                if argument.rooted:
                    if argument.text is None:
                        self.uncertain('A join argument or receiver cannot be resolved')
                        return replace(argument, pathish=True, text_kind='pathbuf', changed=True)
                    return replace(argument, pathish=True, text_kind='pathbuf')
                if receiver.bound is not None and argument.text and argument.text.startswith('../') and any(
                        p not in ('', '.', '..') for p in argument.text.split('/')):
                    self.record(argument, exact=True)
                if receiver.origins and argument.text is not None and all(p in ('', '.', '..') for p in argument.text.split('/')):
                    argument = replace(argument, origins=frozenset())
                if receiver.text is None and not receiver.origins and argument.origins:
                    self.uncertain('A join call has an unverified path receiver')
                    if receiver.directory or args[0].kind == 'name' and args[0].value in env:
                        self.used.update(argument.origins)
                        return UNKNOWN
                    self.candidates.update(argument.origins)
                    return replace(argument, verified=True, pathish=True, trusted=False)
                if not receiver.verified or not receiver.pathish:
                    self.uncertain('A join call has an unverified path receiver')
                    receiver = replace(receiver, trusted=False)
                if path_components(receiver.text) is not None and path_components(argument.text) is not None:
                    text = self.bounded_text((receiver.text, '' if not receiver.text or receiver.text.endswith('/')
                                             or argument.text.startswith('/') else '/', argument.text))
                    if text is None:
                        return replace(receiver, text=None, changed=True)
                    if argument.text.startswith('/'):
                        text = argument.text
                    if argument.origins and receiver.origins and traverses_named_parent(text) and argument.text.startswith('../') and not traverses_named_parent(argument.text):
                        self.reads.update(argument.origins)
                        for origin in argument.origins:
                            self.read_origins[origin] = argument.origins
                    offset = 0
                    if receiver.rooted and receiver.text == self.directory and not receiver.origins:
                        components = path_components(argument.text)
                        base = receiver.text
                        offset = 0
                        while offset < len(components) and components[offset] in ('.', '..'):
                            base = posixpath.normpath(posixpath.join(base, components[offset]))
                            offset += 1
                        if offset:
                            text = posixpath.join(base, *components[offset:])
                    argument_origins = argument.origins if any(
                        p not in ('', '.', '..') for p in argument.text.split('/')) else frozenset()
                    origins = receiver.origins or argument_origins
                    if not receiver.rooted and argument.text.startswith('../') and all(
                            p in ('', '.', '..') for p in receiver.text.split('/')):
                        parents = []
                        for part in text.split('/'):
                            if part != '..':
                                break
                            parents.append(part)
                        origin = self.relative('/'.join(parents))
                        if origin is not None and origin != '..' and not origin.startswith('../'):
                            origins = frozenset((origin,))
                    if not origins and argument.origins and not receiver.rooted:
                        origins = argument.origins
                    if not receiver.rooted and text and all(p in ('', '.', '..') for p in text.split('/')):
                        origin = self.relative(text)
                        origins = frozenset((origin,)) if origin is not None else origins
                    if origins and all(p == '..' or p.startswith('../') for p in origins) and argument_origins:
                        origins = argument_origins
                    if receiver.rooted and receiver.text == self.directory and offset:
                        origins |= frozenset((base or '.',))
                    elif receiver.rooted and not origins and argument.text.startswith('../'):
                        origins = frozenset(('.',))
                    if not origins:
                        relative = self.relative(text)
                        origins = frozenset((relative,)) if relative is not None and (
                            self.cwd_relative or self.manifest_relative) else frozenset()
                    self.used.update(argument.origins)
                    if any(p not in ('', '.', '..') for p in argument.text.split('/')):
                        self.candidates.update(origins)
                    return replace(receiver, text=text, origins=origins, text_kind='pathbuf',
                                   lexical_parent=receiver.rooted and not argument.text.startswith('/') and (
                                       (path_components(argument.text) or [])[-1:] == ['..']
                                       or receiver.lexical_parent and all(
                                           part in ('', '.') for part in argument.text.split('/'))),
                                   normalized=receiver.normalized or argument.normalized or bool(offset),
                                   rooted=receiver.rooted and not argument.text.startswith('/'),
                                   changed=receiver.changed or receiver.assumed and not receiver.rooted and argument.text.startswith('../') and any(p not in ('', '.', '..') for p in argument.text.split('/')),
                                   verified=receiver.verified and not (argument.text.startswith('../') and
                                       (receiver.text == '' or not receiver.rooted and not receiver.origins)))
                value = self.merge_values((receiver, argument))
                self.uncertain('A join argument or receiver cannot be resolved')
                return replace(value, text=None, changed=True)
            if name == 'parent' and receiver.lexical_parent:
                self.uncertain('A parent component requires lexical path analysis')
                return replace(receiver, text=None, changed=True, function=None)
            if name == 'parent':
                if receiver.bound is not None:
                    self.record(receiver)
                    return replace(receiver, text=None, changed=True)
                if receiver.rooted and receiver.assumed:
                    steps = receiver.parent_steps + 1
                    origins = frozenset(('.',)) if steps >= len(self.directory.split('/')) + 2 else receiver.origins
                    return replace(receiver, text=posixpath.normpath(posixpath.join(receiver.text, '..'))
                                   if receiver.text is not None else None,
                                   origins=origins, changed=True, parent_steps=steps)
                if receiver.assumed and receiver.text is not None and not any(
                        part not in ('', '.', '..') for part in receiver.text.split('/')):
                    return replace(receiver, text=None, changed=True)
                if receiver.text is not None and receiver.verified and receiver.pathish and receiver.narrowable:
                    text = (posixpath.normpath(posixpath.join(receiver.text, '..'))
                            if receiver.rooted else path_parent(receiver.text))
                    return replace(receiver, text=text)
                self.uncertain('A parent call has an unverified path receiver')
                return replace(receiver, text=None, changed=True)
            if name == 'ancestors':
                if receiver.origins and (receiver.text is not None and receiver.text.startswith('/') or (
                        not receiver.trusted and not receiver.assumed and receiver.bound is None)):
                    self.used.update(receiver.origins)
                    return replace(receiver, origins=frozenset(('.',)), function='ancestors')
                return replace(receiver, function='ancestors')
            if name in ('nth', 'next') and receiver.function == 'ancestors':
                count = integer(values[0].text or '') if values and name == 'nth' else 0
                if receiver.lexical_parent and count != 0:
                    self.uncertain('A parent component requires lexical path analysis')
                    return replace(receiver, text=None, changed=True, function=None)
                if (count is not None and 0 <= count <= 1024 and receiver.text is not None
                        and receiver.verified and receiver.pathish):
                    work = count * (1 + len(receiver.text) // 1024) if receiver.rooted else count
                    if not self.charge_work(work):
                        return UNKNOWN
                    text = receiver.text
                    if receiver.rooted:
                        for _ in range(count):
                            parent = posixpath.normpath(posixpath.join(text, '..'))
                            if parent == text:
                                break
                            text = parent
                    elif count:
                        parts = path_components(text)
                        if parts is None or count > len(parts) or (
                                parts[:1] == ['/'] and count >= len(parts)):
                            text = None
                        else:
                            parts = parts[:-count]
                            text = ('/' + '/'.join(parts[1:])) if parts[:1] == ['/'] else '/'.join(parts)
                    if receiver.assumed and receiver.rooted:
                        origins = frozenset(('.',)) if count >= len(self.directory.split('/')) + 2 else receiver.origins
                        return replace(receiver, text=text, function=None, origins=origins,
                                       changed=True)
                    return replace(receiver, text=text, function=None)
                self.uncertain('An ancestor lookup cannot be resolved')
                return replace(receiver, text=None, changed=True,
                               origins=frozenset(('.',)) if receiver.rooted else receiver.origins)
            if name == 'repeat':
                count = integer(values[0].text or '') if values else None
                if receiver.text_kind in ('array', 'slice', 'collection:Vec'):
                    return self.unknown_method(expression, receiver, values, env, data)
                if receiver.rooted:
                    if count == 1:
                        return receiver
                    if count == 0:
                        return Value('', text_kind='string')
                    self.uncertain('A string transformation may change its rooted prefix')
                    return replace(receiver, text=None, changed=True,
                                   origins=self.merge_values((receiver, *values), merge_items=False).origins)
                if (receiver.text_kind in ('str', 'string') and receiver.text is not None
                        and count is not None and 0 <= count <= 10000):
                    if len(receiver.text.encode('utf-8')) * count > MAX_STRING_LENGTH:
                        self.uncertain('Rust path analysis exceeded its work budget')
                        return replace(receiver, text=None, changed=True)
                    return replace(receiver, text=receiver.text * count, text_kind='string')
                return replace(receiver, text=None, changed=True)
            if name in ('any', 'all'):
                before = dict(env)
                outcomes = dict(before)
                for function in values:
                    if function.function is not None and not isinstance(function.function, str):
                        terminating = 'true' if name == 'any' else 'false'
                        items = receiver.items or (receiver,)
                        for item in items:
                            if not self.charge_work(1):
                                break
                            local = dict(env)
                            self.last_invocation_returns = {}
                            previous_capture = getattr(self, 'capture_closure_exits', False)
                            self.capture_closure_exits = True
                            try:
                                result = self.invoke(function.function, (item,), local, data=True)
                            finally:
                                self.capture_closure_exits = previous_capture
                            returns = self.last_invocation_returns
                            for key, original in before.items():
                                current = local.get(key, UNKNOWN)
                                outcomes[key] = self.merge_binding(original, (outcomes[key], current))
                                env[key] = current
                            if receiver.exact_items and self.predicate_always_returns(
                                    function.function, result, returns, terminating):
                                break
                env.update(outcomes)
                if not receiver.items:
                    self.invalidate_callback_bindings(before, env)
                self.used.update(receiver.origins)
                return UNKNOWN
            collection_methods = {
                'HashMap': {'insert'}, 'BTreeMap': {'insert'},
                'HashSet': {'insert'}, 'BTreeSet': {'insert'},
                'Vec': {'insert', 'push'}, 'BinaryHeap': {'push'},
                'VecDeque': {'insert', 'push_front', 'push_back'},
                'LinkedList': {'push_front', 'push_back'},
            }
            if (receiver.text_kind is not None and receiver.text_kind.startswith('collection:')
                    and name in collection_methods.get(receiver.text_kind.split(':')[1], ()) and all(
                        v.text is not None and not v.origins and not v.pathish and not v.directory
                        for v in (receiver, *values))):
                return UNKNOWN
            if name == 'insert':
                self.uncertain('A collection method has no verified binding')
                self.used.update(self.merge_values(values, merge_items=False).origins)
                value = self.merge_values((receiver, *values))
                if args[0].kind == 'name':
                    binding = self.unit.visible(args[0].value, expression.start)
                    if binding and binding[0].kind == 'parameter' and value.origins:
                        self.record(value)
                    env[args[0].value] = value
                return UNKNOWN
            if name in ('push', 'push_str') and values:
                value = values[0]
                if receiver.text_kind == 'string' and (value.rooted or value.text_kind in (
                        ('char',) if name == 'push' else ('str', 'string'))):
                    result = self.append_string(receiver, value)
                    if args[0].kind == 'name':
                        env[args[0].value] = result
                    return result
                if name == 'push' and receiver.text_kind == 'pathbuf' and value.rooted:
                    result = replace(value, pathish=True, text_kind='pathbuf')
                    if value.text is None:
                        self.uncertain('A path push cannot be resolved for every platform')
                        result = replace(result, changed=True)
                    if args[0].kind == 'name':
                        env[args[0].value] = result
                    return result
                if (receiver.text_kind not in ('array', 'slice', 'collection:Vec')
                        and not receiver.origins and not receiver.directory and not value.directory
                        and not value.pathish and args[1].kind == 'literal'
                        and args[0].kind == 'name' and args[0].value in env and receiver.text is None):
                    self.uncertain('A path mutation has an unverified receiver')
                    self.used.update(value.origins)
                    return UNKNOWN
                if not receiver.origins and value.origins and value.directory:
                    self.used.update(value.origins)
                    if args[0].kind == 'name':
                        env[args[0].value] = replace(value, items=receiver.items + (value,), exact_items=False)
                    return UNKNOWN
                if (name == 'push' and receiver.verified and receiver.text_kind == 'pathbuf'
                        and receiver.text is not None and value.text is not None):
                    text = None
                    if path_components(receiver.text) is not None and path_components(value.text) is not None:
                        text = value.text if value.text.startswith('/') else self.bounded_text((
                            receiver.text, '' if not receiver.text or receiver.text.endswith('/') else '/', value.text))
                    else:
                        self.uncertain('A path push cannot be resolved for every platform')
                    result = replace(receiver, text=text,
                                     normalized=receiver.normalized or value.normalized)
                    if args[0].kind == 'name':
                        env[args[0].value] = result
                    return result
                if receiver.origins:
                    self.record(receiver)
            if name in ('iter', 'into_iter', 'iter_mut') and not values and (
                    receiver.function in ('Some', 'Ok', 'Err', 'None')
                    or receiver.payload is not None):
                item = (receiver.payload if receiver.function in ('Some', 'Ok')
                        and receiver.payload is not None else UNKNOWN)
                return Value(origins=receiver.origins, items=(item,), text_kind='iterator',
                             exact_items=receiver.function in ('Some', 'Ok')
                             and receiver.payload is not None)
            if (name in ('iter', 'into_iter', 'iter_mut') and not values
                    and receiver.text_kind is None and not receiver.directory):
                result = self.unknown_method(expression, receiver, values, env, data)
                return replace(result, items=(UNKNOWN,), function=None, payload=None,
                               text_kind='iterator', exact_items=False)
            if (name in ('iter', 'into_iter')
                    and (receiver.text_kind in ('array', 'slice', 'collection:Vec', 'iterator')
                         or receiver.directory and receiver.trusted)):
                return replace(receiver, text_kind='iterator')
            if standard_iterator and name in ('map', 'flat_map', 'filter_map', 'flatten', 'enumerate', 'filter'):
                if not receiver.items and receiver.directory and name in ('flatten', 'enumerate', 'filter'):
                    return receiver
                if (name == 'flatten' and not values and receiver.items
                        and self.charge_work(len(receiver.items))):
                    items = []
                    exact_index_prefix = None
                    for index, item in enumerate(receiver.items):
                        if (not receiver.exact_items and exact_index_prefix is None
                                and (receiver.exact_index_prefix is None
                                     or index >= receiver.exact_index_prefix)):
                            exact_index_prefix = len(items)
                        if item.text_kind in ('array', 'slice', 'collection:Vec'):
                            children = item.items or (() if item.exact_items else (UNKNOWN,))
                            exact = item.exact_items
                        elif item.function in ('Some', 'Ok') and item.payload is not None:
                            children, exact = (item.payload,), True
                        elif item.function in ('None', 'Err'):
                            children, exact = (), True
                        else:
                            children, exact = (UNKNOWN,), False
                        if not self.charge_work(len(children)):
                            break
                        if not exact and exact_index_prefix is None:
                            exact_index_prefix = len(items)
                        items.extend(children)
                    else:
                        return replace(receiver, items=tuple(items), function=None, payload=None,
                                       exact_items=exact_index_prefix is None,
                                       exact_index_prefix=exact_index_prefix)
                if (name == 'enumerate' and not values and receiver.items
                        and self.charge_work(len(receiver.items))):
                    items = tuple(Value(items=(Value(str(i), text_kind='display')
                                               if receiver.exact_items
                                               or (receiver.exact_index_prefix is not None
                                                   and i < receiver.exact_index_prefix)
                                               else UNKNOWN, item))
                                  for i, item in enumerate(receiver.items))
                    return replace(receiver, items=items, function=None, payload=None)
                value = self.merge_values((receiver, *values), merge_items=False)
                return Value(origins=value.origins, changed=True, trusted=False,
                             text_kind='iterator')
            if name == 'path' and receiver.directory:
                return replace(receiver, text=None, pathish=True)
            return self.unknown_method(expression, receiver, values, env, data)
        if kind == 'call':
            function = field(node, 'function') if node is not None else None
            while function is not None and function.type == 'parenthesized_expression':
                function = next((child for child in function.named_children
                                 if child.type not in COMMENTS), None)
            computed_callee = function is not None and function.type in (
                    'call_expression', 'block', 'unsafe_block', 'if_expression', 'match_expression',
                    'macro_invocation', 'try_expression', 'await_expression')
            if computed_callee:
                self.evaluate(self.unit.expr(function), env, data)
            resolved_call = self.unit.resolve(name, expression.start, self.crate_root)
            call_type, _, call_method = (resolved_call.rpartition('::')
                                         if isinstance(resolved_call, str) else ('', '', ''))
            if (not computed_callee and args
                    and name not in env
                    and not any(binding.kind in ('let', 'parameter', 'value')
                                for binding in self.unit.visible(name, expression.start))
                    and (name.startswith('::') or not self.unit.enclosing_expansion(expression.start))
                    and call_type in (
                        '::std::string::String', '::alloc::string::String',
                        '::std::path::PathBuf', '::std::vec::Vec', '::alloc::vec::Vec')
                    and call_method in {
                        'reserve', 'reserve_exact', 'try_reserve', 'try_reserve_exact',
                        'shrink_to_fit', 'shrink_to', 'capacity', 'as_str', 'as_path', 'as_slice'}):
                receiver = args[0]
                while receiver.args and (receiver.kind == 'group'
                        or receiver.kind == 'borrow' and (receiver.value in ('&', '&mut')
                            or receiver.node is not None
                            and receiver.node.type == 'reference_expression')):
                    receiver = receiver.args[0]
                values = [self.evaluate(arg, env, data) for arg in (receiver, *args[1:])]
                self.used.update(self.merge_values(values, merge_items=False).origins)
                if call_method in ('as_str', 'as_path', 'as_slice'):
                    current = node
                    while (current is not None and current.parent is not None
                           and current.parent.type == 'parenthesized_expression'):
                        current = current.parent
                    if (current is not None and current.parent is not None
                            and current.parent.type == 'expression_statement'
                            and current.parent.children[-1].type == ';'):
                        return UNKNOWN
                    return values[0]
                return UNKNOWN
            values = [self.evaluate(arg, env, data) for arg in args]
            if function is not None and function.type == 'closure_expression':
                return self.invoke(function, values, env, args, data)
            if computed_callee:
                self.uncertain('A computed callee cannot be resolved')
                for argument, argument_value in zip(args, values):
                    base = argument
                    mutable = False
                    while (base.kind in ('borrow', 'group') and base.args
                           and (base.node is None or base.node.type in (
                               'reference_expression', 'parenthesized_expression')
                               or base.value == '*')):
                        mutable = mutable or base.value == '&mut' or (
                            base.node is not None and base.node.type == 'reference_expression'
                            and any(child.type == 'mutable_specifier'
                                    for child in base.node.named_children))
                        base = base.args[0]
                        if mutable:
                            break
                    place = base
                    while place.args and (place.kind in ('field', 'group')
                            or place.kind == 'borrow' and (
                                place.value == '*' or place.node is not None
                                and place.node.type == 'parenthesized_expression')
                            or place.node is not None and place.node.type == 'index_expression'):
                        if place.kind == 'borrow' and place.value == '*':
                            referent = place.args[0]
                            while referent.args and (referent.kind == 'group' or (
                                    referent.node is not None
                                    and referent.node.type == 'parenthesized_expression')):
                                referent = referent.args[0]
                            if referent.args and referent.kind == 'borrow' and (
                                    referent.value == '&mut' or referent.node is not None
                                    and referent.node.type == 'reference_expression'
                                    and any(child.type == 'mutable_specifier'
                                            for child in referent.node.named_children)):
                                place = referent.args[0]
                                continue
                        place = place.args[0]
                    if mutable and place.kind == 'name':
                        self.invalidate_collection(base, argument_value, env)
                value = self.merge_values(values)
                self.used.update(value.origins)
                return replace(value, text=None, changed=True, text_kind=None, function=None, items=(),
                               fields=(), payload=None, alternatives=(), exact_items=False,
                               exact_index_prefix=None)
            resolved = self.unit.resolve(name, expression.start, self.crate_root)
            if node is not None and isinstance(resolved, tuple) and resolved[0] == 'function':
                self.visited_calls.add(node.id)
            target = self.lookup(name, expression.start, env)
            if target.function is not None and not isinstance(target.function, str):
                return self.invoke(target.function, values, env, args, data)
            if isinstance(resolved, tuple) and resolved[0] == 'function':
                return self.invoke(self.function_nodes.get(resolved[1]), values, env, args, data)
            alternatives = self.possible_functions(name, expression.start)
            if alternatives:
                self.uncertain('A callable binding has multiple possible targets')
                return self.merge_values(self.invoke(function, values, env, args, data) for function in alternatives)
            terminal = name.split('::')[-1]
            standard = isinstance(resolved, str) and resolved.startswith('::std::')
            if standard:
                terminal = resolved.split('::')[-1]
            constructor = isinstance(resolved, str) and resolved in (
                '::std::path::Path::new', '::std::path::PathBuf::from', '::std::path::PathBuf::new')
            expansion = not name.startswith('::') and self.unit.enclosing_expansion(expression.start)
            if not expansion and not values and resolved in (
                    '::std::fs::OpenOptions::new', '::std::fs::OpenOptions::default',
                    '::std::fs::File::options'):
                return self.filesystem_call(resolved, values, args, env, data)
            string_type, _, string_method = (resolved.rpartition('::') if isinstance(resolved, str)
                                             else ('', '', ''))
            if not expansion and string_type in ('::std::string::String', '::alloc::string::String'):
                if (string_method == 'new' and not values) or string_method == 'with_capacity':
                    return Value('', text_kind='string')
                if (string_method == 'from' and len(values) == 1
                        and values[0].text_kind in ('str', 'string')):
                    return replace(values[0], text_kind='string')
                if string_method in ('from_utf8', 'from_utf8_lossy', 'from_utf16', 'from_utf16_lossy'):
                    return replace(self.merge_values(values), text=None)
            if not expansion and resolved in ('::std::fmt::format', '::alloc::fmt::format'):
                return replace(self.merge_values(values), text=None, text_kind='string')
            if constructor or name in ('Path::new', 'PathBuf::from', 'PathBuf::new'):
                value = values[0] if values else Value('')
                if expansion:
                    self.uncertain('A macro may replace a path constructor')
                if not constructor:
                    self.uncertain('A path constructor has no verified standard binding')
                custom = not constructor and bool(self.unit.visible(name.split('::')[0], expression.start, namespace='type'))
                standard_root = name.startswith('::') or self.unit.resolve('std', expression.start, self.crate_root) == '::std'
                return value.convert_path(verified=not expansion and not custom and resolved is not None and (constructor or self.crate_root),
                               narrowable=self.crate_root and (not constructor or standard_root),
                               pathish=True,
                               text_kind='pathbuf' if constructor and '::PathBuf::' in resolved else None,
                               assumed=not constructor, changed=value.changed or custom)
            standard_reader = isinstance(resolved, str) and resolved in (
                {'::std::fs::' + reader for reader in READERS} | {'::std::fs::File::open'})
            if terminal in READERS and (standard_reader or resolved == name and name in READERS | {
                    'fs::' + n for n in READERS} | {'File::open'}):
                value = values[0] if values else UNKNOWN
                for binding in self.unit.visible(name, expression.start):
                    if binding.kind == 'use' and '::' not in binding.target and any(
                            self.unit.glob_supplies(g, binding.target, self.crate_root) is None
                            for g in self.unit.scopes[binding.scope].globs):
                        self.uncertain('A reader alias has an unresolved glob in its declaring scope')
                        self.record(value)
                        return UNKNOWN
                if value.query and value.bound is None:
                    if value.text_kind != 'display':
                        self.uncertain('A filesystem path argument cannot be evaluated')
                    return UNKNOWN
                if self.unit.foreign_glob(expression.start):
                    self.uncertain('A glob may replace a standard crate binding')
                    self.record(value)
                    return UNKNOWN
                if expansion:
                    self.uncertain('A macro may replace a filesystem reader')
                    self.record(value)
                    return UNKNOWN
                if standard_reader:
                    return self.filesystem_call(resolved, values, args, env, data)
                if not standard_reader:
                    self.uncertain('A filesystem reader has no verified standard binding')
                    value = replace(value, trusted=False)
                    if name == 'File::open' and value.result_from is not None:
                        self.record(value)
                        return UNKNOWN
                if value.text is None:
                    self.uncertain('A filesystem path argument cannot be evaluated')
                self.record(value, exact=True)
                if terminal == 'read_dir':
                    return replace(value, directory=True, bound=self.destination(value),
                                   text_kind=None)
                if terminal in ('canonicalize', 'read_link'):
                    self.uncertain('A filesystem result may redirect a path')
                    self.record(value)
                    return replace(value, text=None, changed=True)
                return UNKNOWN
            if terminal == 'new' and name.endswith('WalkDir::new'):
                value = values[0] if values else UNKNOWN
                if resolved != 'walkdir::WalkDir::new':
                    self.uncertain('A directory walker has no verified binding')
                    value = replace(value, trusted=False)
                self.record(value, exact=True)
                return replace(value, directory=True,
                               text_kind='walkdir_builder' if resolved == 'walkdir::WalkDir::new' else None)
            if not expansion and resolved in {
                    '::' + crate + '::boxed::Box::new' for crate in ('std', 'core', 'alloc')}:
                return values[0] if values else UNKNOWN
            if not expansion and resolved in {
                    '::' + crate + '::' + constructor
                    for crate in ('std', 'core', 'alloc')
                    for constructor in ('option::Option::Some', 'result::Result::Ok',
                                        'result::Result::Err')}:
                return replace(values[0], items=(), text_kind=None, function=resolved.rsplit('::', 1)[-1],
                               payload=values[0], exact_items=False) if values else UNKNOWN
            if name and name[0].isupper() and '::' not in name:
                self.uncertain('A constructor has no verified binding')
                return replace(self.merge_values(values, merge_items=False), items=tuple(values),
                               text_kind=None, exact_items=False)
            if resolved in ('::std::hint::black_box', '::core::hint::black_box'):
                return values[0] if values else UNKNOWN
            if not expansion and resolved == '::std::process::id' and not values:
                return Value(text_kind='display')
            if resolved in {'::' + crate + '::mem::' + operation
                            for crate in ('std', 'core')
                            for operation in ('replace', 'swap', 'take')}:
                self.uncertain('A memory operation may write through a mutable reference')
                value = self.merge_values(values)
                self.used.update(value.origins)
                return replace(value, text=None, changed=True)
            if resolved in ('::std::mem::drop', '::core::mem::drop', 'str::is_empty', 'drop'):
                self.used.update(self.merge_values(values, merge_items=False).origins)
                return UNKNOWN
            path_free_constructors = {
                '::std::vec::Vec::new', '::alloc::vec::Vec::new',
                '::std::string::String::new', '::alloc::string::String::new',
                '::std::collections::HashMap::new', '::std::collections::HashSet::new',
                '::std::collections::BTreeMap::new', '::std::collections::BTreeSet::new',
                '::std::collections::VecDeque::new', '::std::collections::BinaryHeap::new',
                '::std::collections::LinkedList::new',
            }
            path_free_calls = {
                '::' + crate + '::' + function
                for crate in ('std', 'core')
                for function in ('mem::size_of', 'mem::align_of', 'mem::size_of_val',
                                 'mem::align_of_val', 'mem::needs_drop', 'cmp::min', 'cmp::max',
                                 'any::type_name', 'any::type_name_of_val')
            }
            path_free_calls.update(constructor.removesuffix('new') + 'with_capacity'
                                   for constructor in path_free_constructors
                                   if not any(name in constructor for name in ('BTree', 'LinkedList')))
            if not expansion and (resolved in path_free_constructors and not values
                                  or resolved in path_free_calls and not any(v.origins for v in values)):
                collection = resolved.rsplit('::', 2)[-2]
                if collection in ('HashMap', 'HashSet', 'BTreeMap', 'BTreeSet', 'Vec',
                                  'VecDeque', 'BinaryHeap', 'LinkedList'):
                    return Value('', text_kind='collection:' + collection, exact_items=collection == 'Vec')
                if collection == 'mem':
                    return Value(text_kind='display')
                if collection == 'cmp' and all(v.text_kind == 'display' for v in values):
                    return replace(self.merge_values(values), text=None)
                return UNKNOWN
            if resolved in ('::std::path::Path::parent', '::std::path::Path::join') and values:
                self.uncertain('An associated path method requires receiver analysis')
            if standard and resolved.startswith('::std::fs::'):
                if resolved == '::std::fs::copy' and (
                        expansion or self.unit.foreign_glob(expression.start)
                        or target.function != resolved or not target.trusted):
                    return self.unknown_call(values, data, name, standard)
                return self.filesystem_call(resolved, values, args, env, data)
            if not expansion and resolved in {
                    '::' + crate + '::' + operation
                    for crate in ('std', 'core')
                    for operation in ('mem::size_of_val', 'mem::align_of_val',
                                      'mem::discriminant', 'ptr::eq', 'hint::black_box')}:
                value = self.merge_values(values)
                self.used.update(value.origins)
                return replace(value, text=None, changed=True, text_kind=None)
            if (not expansion and isinstance(resolved, str)
                    and resolved.startswith(('::std::', '::core::', '::alloc::'))):
                for argument, argument_value in zip(args, values):
                    base = argument
                    mutable = False
                    while base.kind in ('borrow', 'group') and base.args:
                        mutable = mutable or base.value == '&mut' or (
                            base.node is not None and base.node.type == 'reference_expression'
                            and any(child.type == 'mutable_specifier'
                                    for child in base.node.named_children))
                        base = base.args[0]
                    if mutable and (argument_value.pathish or argument_value.origins
                                    or argument_value.rooted or argument_value.text_kind in (
                                        'str', 'string', 'pathbuf', 'osstring')):
                        self.invalidate_collection(base, argument_value, env)
                        self.uncertain('A standard function may change a borrowed path')
            path_free_modules = {
                'thread', 'time', 'sync', 'mem', 'cmp', 'hash', 'iter', 'fmt',
                'collections', 'string', 'vec', 'option', 'result', 'char', 'num',
                'ops', 'convert', 'borrow', 'boxed', 'rc', 'cell', 'marker', 'any',
                'hint', 'array', 'slice', 'str', 'primitive', 'bool', 'f32', 'f64',
                'i8', 'i16', 'i32', 'i64', 'i128', 'isize',
                'u8', 'u16', 'u32', 'u64', 'u128', 'usize',
            }
            if (not expansion and isinstance(resolved, str)
                    and resolved.startswith(('::std::', '::core::', '::alloc::'))
                    and len(resolved.split('::')) >= 4
                    and resolved.split('::')[2] in path_free_modules):
                value = self.merge_values(values)
                self.used.update(value.origins)
                return replace(value, text=None, changed=True, text_kind=None)
            return self.unknown_call(values, data, name, standard)
        values = [self.evaluate(arg, env, data) for arg in args]
        value = self.merge_values(values)
        if kind == 'unknown' and (node is None or node.type.endswith('_expression')):
            if (node is not None and node.type == 'range_expression' and not value.origins
                    and all(integer(v.text or '') is not None for v in values)):
                return replace(value, text=None)
            if (node is not None and node.type in ('return_expression', 'break_expression', 'continue_expression')
                    and not value.origins):
                return value
            self.uncertain('A Rust expression cannot be resolved')
            if value.origins:
                if node is not None and node.type == 'index_expression':
                    return self.arbitrary(value)
                self.record(value)
            return replace(value, text=None, changed=True, text_kind=None)
        return value

    def macro(self, expression, env, data):
        name = expression.value.split('::')[-1]
        resolved = self.unit.resolve(expression.value, expression.start, self.crate_root, macro=True)
        if isinstance(resolved, str) and resolved.startswith(('::std::', '::core::')):
            name = resolved.split('::')[-1]
        standard = self.unit.macro_standard(expression, self.crate_root)
        if name == 'env' and expression.args and decode_literal(expression.args[0].value) == 'CARGO_MANIFEST_DIR' and not standard:
            self.uncertain('A manifest macro has no verified standard binding')
            scoped_globs = [g for s in self.unit.scopes for g in s.globs if
                            g.target.startswith(('crate::', 'self::', 'super::'))]
            assumed = bool(scoped_globs) and not self.unit.visible('env', expression.start)
            return Value(self.directory, rooted=True, changed=not assumed, trusted=False)
        if name in ('stringify', 'cfg') and standard:
            return UNKNOWN
        if name in ('include', 'include_str', 'include_bytes') and standard:
            if self.discarded_macro_arguments:
                return UNKNOWN
            candidates = self.candidates.copy()
            try:
                values = [self.evaluate(arg, env) for arg in expression.args]
            finally:
                self.candidates = candidates
            value = values[0] if values else UNKNOWN
            if value.text is None or not value.trusted:
                self.uncertain('An include path cannot be evaluated')
                return UNKNOWN
            if any(c in value.text for c in ('\n', '\r', '\0')):
                self.uncertain('A filesystem path contains unsupported control characters')
            if '\\' in value.text or len(value.text) > 1 and value.text[1] == ':':
                self.destination(value)
                return UNKNOWN
            if traverses_named_parent(value.text):
                self.uncertain('A parent component may traverse a symbolic link')
                self.record(value, exact=False)
                return UNKNOWN
            self.used.update(value.origins)
            if not value.text.startswith('/'):
                resolved_path = value.text if value.rooted else posixpath.join(
                    posixpath.dirname(self.source_path(expression.start)), value.text)
                if name != 'include':
                    self.reads.add(posixpath.normpath(resolved_path))
                    self.events.append(posixpath.normpath(resolved_path))
                    self.resolved_reads.add(posixpath.normpath(resolved_path))
            return UNKNOWN
        if name == 'env' and standard and expression.args:
            variable = decode_literal(expression.args[0].value)
            if variable == 'CARGO_MANIFEST_DIR':
                return Value(self.directory, rooted=True, verified=True, text_kind='str')
            return UNKNOWN
        if name == 'concat' and standard:
            values = [self.evaluate(arg, env) for arg in expression.args]
            if values and all(v.text is not None for v in values):
                suffix = self.bounded_text(v.text for v in values[1:])
                text, normalized = self.appended_text(values[0], suffix)
                if text is None:
                    return replace(self.merge_values(values), text=None, changed=True)
                normalized = normalized or any(v.normalized for v in values)
                origin = self.relative(text)
                if values[0].rooted:
                    origin = posixpath.normpath(text)
                if (origin is not None and all(v.trusted for v in values)
                        and (not values[0].rooted or suffix.startswith('/'))):
                    for value in values:
                        intermediate = posixpath.normpath(value.text) if value.rooted else self.relative(value.text)
                        if intermediate is not None:
                            self.candidates.discard(intermediate)
                    if not traverses_named_parent(text):
                        self.candidates.add(origin)
                return Value(text,
                             frozenset().union(*(v.origins for v in values)),
                             values[0].rooted, all(v.verified for v in values),
                             any(v.changed for v in values), trusted=all(v.trusted for v in values),
                             text_kind='str', normalized=normalized)
            self.uncertain('A concat argument cannot be evaluated')
            return replace(self.merge_values(values), text=None, changed=True)
        if name in ('format', 'format_args', 'write', 'writeln') and standard:
            arguments = list(expression.args)
            writer = arguments.pop(0) if name in ('write', 'writeln') and arguments else None
            if arguments and arguments[0].kind == 'literal':
                template = decode_literal(arguments.pop(0).value)
                positional, named = [], {}
                for argument in arguments:
                    if argument.kind == 'binary' and argument.value == '=' and argument.args[0].kind == 'name':
                        named[argument.args[0].value] = self.evaluate(argument.args[1], env)
                    else:
                        positional.append(self.evaluate(argument, env))
                fields, offset, chunks, values, next_position = list(format_fields(template or '')), 0, [], [], 0
                for capture, low, high in fields:
                    chunks.append(format_literal(template[offset:low]))
                    if not capture:
                        value = positional[next_position] if next_position < len(positional) else UNKNOWN
                        next_position += 1
                    elif capture.isdecimal():
                        capture = capture.lstrip('0') or '0'
                        index = int(capture) if len(capture) <= 6 else len(positional)
                        value = positional[index] if index < len(positional) else UNKNOWN
                    else:
                        value = named[capture] if capture in named else self.lookup(capture, expression.start, env)
                    values.append(value)
                    chunks.append(value.text or '')
                    offset = high
                chunks.append(format_literal((template or '')[offset:]))
                result = self.merge_values(values)
                self.used.update(result.origins)
                evaluable = template is not None and all(chunk is not None for chunk in chunks) and all(
                    v.text is not None and not v.items and not v.fields
                    and v.text_kind in ('str', 'string', 'char', 'display')
                    for v in values) and all(
                    ':' not in template[low:high] and '!' not in template[low:high]
                    for _, low, high in fields)
                result = replace(result, text=self.bounded_text(chunks) if evaluable else None,
                                 changed=result.changed or bool(result.origins),
                                 pathish=False, verified=False,
                                 text_kind='string' if name == 'format' else None)
                if evaluable and fields and fields[0][1] == 0:
                    result = replace(result, rooted=values[0].rooted, assumed=values[0].assumed,
                                     parent_steps=values[0].parent_steps)
                    text, normalized = self.appended_text(values[0], self.bounded_text(chunks[2:]))
                    result = replace(result, text=text, normalized=result.normalized or normalized,
                                     changed=result.changed or text is None)
                next_chunks = [''] * len(chunks)
                following = ''
                for index in range(len(chunks) - 1, -1, -1):
                    if chunks[index]:
                        following = chunks[index]
                    next_chunks[index] = following
                if any(value.rooted and value.normalized
                       and (suffix := next_chunks[2 * index + 2])
                       and not suffix.startswith('/')
                       for index, value in enumerate(values)):
                    self.uncertain('A string transformation may change its rooted prefix')
                    result = replace(result, text=None, changed=True)
                if any(value.rooted and (index > 0 or fields[0][1] != 0)
                       for index, value in enumerate(values)):
                    self.uncertain('A string append has a rooted suffix')
                    result = replace(result, text=None, changed=True)
                if writer:
                    receiver = self.evaluate(writer, env)
                    while writer.args and (writer.kind == 'borrow' or writer.kind == 'method' and writer.value == 'by_ref'):
                        writer = writer.args[0]
                    if name == 'writeln':
                        result = self.append_string(result, Value('\n', text_kind='str'))
                    if receiver.text_kind != 'string':
                        self.uncertain('A format writer has unresolved behavior or contents')
                        receiver = replace(receiver, text=None)
                    result = replace(self.append_string(receiver, result),
                                     text_kind=receiver.text_kind)
                    if writer.kind == 'name':
                        env[writer.value] = result
                    else:
                        self.uncertain('A format writer destination cannot be updated')
                return result
        previous_reads = set(self.reads)
        node = expression.node
        if not standard and node is None and expression.end > expression.start:
            node = self.unit.root.descendant_for_byte_range(expression.start, expression.end - 1)
        body = None
        if not standard and node is not None:
            body = (node if expression.node is not None and node.type == 'token_tree' else
                    next((child for child in node.named_children if child.type == 'token_tree'
                          and child.end_byte == expression.end), None))
        discarded = (not standard and body is not None
                     and macro_discards_arguments(self.unit, expression, tokens(body, self.unit)))
        arguments = expression.args
        if not standard and body is not None and self.unit.macro_definition_at(expression) is not None:
            captures = macro_argument_tokens(self.unit, expression, tokens(body, self.unit))
            if captures is None:
                discarded = True
            elif not discarded:
                arguments = tuple(parse_tokens(part) for part in captures)
        previous_discarded = self.discarded_macro_arguments
        self.discarded_macro_arguments |= discarded
        try:
            values = [self.evaluate(arg, env, data or name in DATA_MACROS and standard)
                      for arg in arguments]
        finally:
            self.discarded_macro_arguments = previous_discarded
        if standard and name in DATA_MACROS:
            self.used.update(self.merge_values(values, merge_items=False).origins)
            for argument in expression.args:
                if argument.kind == 'literal':
                    for capture, _, _ in format_fields(decode_literal(argument.value) or ''):
                        if capture and capture.isidentifier():
                            self.used.update(self.lookup(capture, expression.start, env).origins)
        if not standard:
            self.uncertain('An unknown macro may read paths or generate bindings')
            for path in tuple(self.reads - previous_reads):
                self.record(Value(origins=self.read_origins.get(path, frozenset((path,)))))
            for argument in arguments:
                if argument.kind == 'literal':
                    for capture, _, _ in format_fields(decode_literal(argument.value) or ''):
                        if capture and capture.isidentifier():
                            self.record(self.lookup(capture, expression.start, env))
            for value in env.values():
                if value.origins and value.bound is not None:
                    self.record(value)
            for value in values:
                self.record(value)
        if name == 'vec' and standard:
            if len(expression.args) == 1 and expression.args[0].kind == 'array_repeat':
                return replace(values[0], text_kind='collection:Vec')
            return replace(self.merge_values(values, merge_items=False), items=tuple(values),
                           function=None, payload=None, text_kind='collection:Vec',
                           exact_items=all(argument.kind != 'unknown' and (argument.node is None
                               or not self.unit.conditional(argument.node))
                               for argument in expression.args), exact_index_prefix=None)
        return self.merge_values(values) if name == 'dbg' else UNKNOWN

    def private_helper_calls(self):
        candidates = {}
        for function in self.by_kind.get('function_item', ()):
            if not self.in_file(function) or self.unit.disabled(function):
                continue
            if any(child.type == 'visibility_modifier' for child in function.named_children):
                continue
            parent = function.parent
            if parent is None or parent.type not in ('source_file', 'declaration_list', 'block'):
                continue
            if parent.type == 'declaration_list' and parent.parent.type != 'mod_item':
                continue
            pending = list(self.unit.attrs(function))
            exported = False
            while pending:
                for token in pending.pop():
                    exported |= ident(token.value) in ('no_mangle', 'export_name')
                    if token.kind == 'group':
                        pending.append(token.children)
            if exported or self.unit.generated(function):
                continue
            candidates[function.id] = set()
        names = {}
        for function_id in candidates:
            name = self.unit.text(field(self.function_nodes[function_id], 'name'))
            names.setdefault(name, set()).add(function_id)
        if not candidates:
            return {}
        references, calls, call_owners, escaped, token_names = self.unit.helper_reference_index(self.crate_root)
        rejected = set()
        for name, possible in names.items():
            if name in token_names or references.get(name, set()) - possible:
                rejected.update(possible)
        for function_id, sites in candidates.items():
            if function_id in escaped:
                rejected.add(function_id)
            for call in calls.get(function_id, ()):
                if self.in_file(call):
                    sites.add(call.id)
                else:
                    rejected.add(function_id)
        callers = {function_id: set() for function_id in candidates}
        callees = {function_id: set() for function_id in candidates}
        for function_id, sites in candidates.items():
            if not self.charge_work(1 + len(sites)):
                return {}
            for site in sites:
                caller = call_owners[site]
                if caller in candidates:
                    callers[function_id].add(caller)
                    callees[caller].add(function_id)
        seen = set()
        finished = []
        for function_id in candidates:
            if function_id in seen:
                continue
            seen.add(function_id)
            pending = [(function_id, iter(callers[function_id]))]
            while pending:
                if not self.charge_work(1):
                    return {}
                current, remaining = pending[-1]
                caller = next(remaining, None)
                if caller is None:
                    finished.append(current)
                    pending.pop()
                elif caller not in seen:
                    seen.add(caller)
                    pending.append((caller, iter(callers[caller])))
        seen = set()
        for function_id in reversed(finished):
            if function_id in seen:
                continue
            seen.add(function_id)
            component = []
            pending = [function_id]
            while pending:
                current = pending.pop()
                component.append(current)
                if not self.charge_work(1 + len(callees[current])):
                    return {}
                for callee in callees[current]:
                    if callee not in seen:
                        seen.add(callee)
                        pending.append(callee)
            if len(component) > 1 or function_id in callers[function_id]:
                rejected.update(component)
        return {function_id: sites for function_id, sites in candidates.items()
                if sites and function_id not in rejected}

    def run(self):
        if self.unit.root is None:
            return self
        if any(self.unit.generated(node) for node in self.nodes
               if self.in_file(node) and not self.unit.disabled(node)):
            self.uncertain('An attribute may generate items or read paths')
        known_globs = {'std::fs', '::std::fs', 'std::path', '::std::path',
                       'std::io::prelude', '::std::io::prelude'}
        for scope in self.scopes:
            if not (self.in_file(scope.node) or scope.node.start_byte <= self.span[0] < scope.node.end_byte):
                continue
            for glob in scope.globs:
                glob_path = glob.target.removesuffix('::*')
                if self.unit.module_scope(glob_path, glob.scope, self.crate_root, set()) is None:
                    if glob_path not in known_globs:
                        self.uncertain('A glob import cannot be resolved')
        referenced = set()
        for call in self.by_kind.get('call_expression', ()):
            if not self.in_file(call):
                continue
            expression = self.unit.expr(call)
            if expression.kind == 'call':
                resolved = self.unit.resolve(expression.value, expression.start, self.crate_root)
                if isinstance(resolved, tuple) and resolved[0] == 'function':
                    referenced.add(resolved[1])
        # Analyze callable bodies with symbolic parameters, then their concrete call sites.
        deferred = self.private_helper_calls()
        for function in self.by_kind.get('function_item', ()):
            if self.in_file(function) and not self.unit.disabled(function):
                if function.id in deferred:
                    continue
                result = self.invoke(function, (), {})
                if function.id not in referenced and result.origins and result.text is not None:
                    self.record(result, exact=True)
        container = self.container or self.unit.root
        for node in container.named_children:
            if not self.in_file(node):
                continue
            if node.type not in COMMENTS | {'attribute_item', 'inner_attribute_item', 'function_item'}:
                self.evaluate(self.unit.expr(node))
        for function_id, sites in deferred.items():
            if not sites <= self.visited_calls:
                self.invoke(self.function_nodes[function_id], (), {})
        self.uncertainties.update(self.unit.uncertainties)
        self.reads.update(self.candidates - self.used)
        self.resolved_reads.update(self.candidates - self.used)
        self.reads = {p for p in self.reads
                      if p != '..' and not p.startswith(('../', '/'))}
        return self


def analyze(path, text, directory, cwd_relative=False, crate_root=None, context=None,
            binding_context=None):
    analysis = Analysis(path, text, directory, cwd_relative, crate_root, context, binding_context)
    try:
        return analysis.run()
    except RecursionError:
        analysis.uncertain('Rust path analysis exceeded its nesting budget')
        return analysis
    except Exception as error:  # noqa: BLE001
        analysis.uncertain(f'Rust path analysis failed: {type(error).__name__}')
        warn_analysis_failure(path, error)
        return analysis


def warn_analysis_failure(path, error):
    escaped = (str(path).replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')
               .replace(':', '%3A').replace(',', '%2C').encode('ascii', 'backslashreplace').decode('ascii'))
    print(f'::warning file={escaped}::Rust path analysis failed with {type(error).__name__}; '
          'the paths this file reads in this crate context could not be resolved')


def macro_matching_rule(parsed, definition, arguments):
    def matches(pattern, actual, depth=0):
        if depth >= 64:
            return None
        if any(token.value.startswith('$') for token in pattern):
            return None
        if len(pattern) != len(actual):
            return False
        uncertain = False
        for expected, received in zip(pattern, actual):
            if expected.value != received.value or (expected.kind == 'group') != (received.kind == 'group'):
                return False
            if expected.kind == 'group':
                result = matches(expected.children, received.children, depth + 1)
                if result is False:
                    return False
                uncertain |= result is None
        return None if uncertain else True

    for rule in definition.named_children:
        if rule.type != 'macro_rule':
            continue
        matcher = field(rule, 'left')
        if matcher is None or matcher.has_error:
            return None
        result = matches(tokens(matcher, parsed), arguments)
        if result is None:
            return None
        if result:
            return rule
    return None


def include_paths(path, text, code=None, sources=False, directory=None, uncertainties=None,
                  context=None, invocation_paths=None, exported_definition=None,
                  exported_arguments=None):
    analysis = Analysis(path, text, directory or '', True, True, context=context)
    parsed = analysis.unit
    problems = set(parsed.uncertainties)
    for expression, _ in macro_calls(parsed, definitions=True, by_kind=analysis.by_kind):
        if not analysis.span[0] <= expression.start < analysis.span[1]:
            continue
        if context is not None and analysis.source_path(expression.start) != path:
            continue
        resolved = parsed.resolve(expression.value, expression.start, True, macro=True)
        name = resolved.split('::')[-1] if isinstance(resolved, str) else None
        if name not in (('include',) if sources else ('include_str', 'include_bytes')):
            continue
        if not parsed.macro_standard(expression):
            continue
        ancestor = expression.node
        while ancestor is not None and ancestor.type != 'macro_definition':
            ancestor = ancestor.parent
        if exported_definition is not None and (
                ancestor is None or not parsed.macro_exported(ancestor)
                or parsed.path(field(ancestor, 'name')) != exported_definition):
            continue
        if ancestor is not None:
            problems.add('An include in a macro definition has an unresolved expansion context')
            rules = [child for child in ancestor.named_children if child.type == 'macro_rule']
            macro_name = ident(parsed.text(field(ancestor, 'name')))
            external_sites = set((invocation_paths or {}).get(macro_name, ()))
            if parsed.macro_exported(ancestor):
                external_sites.update((invocation_paths or {}).get(('export', macro_name), ()))
                external_sites.update((invocation_paths or {}).get(('uncertain', macro_name), ()))
            selected = (macro_matching_rule(parsed, ancestor, exported_arguments)
                        if exported_arguments is not None else None)
            sites = ({site for site in external_sites if site != path}
                     if len(rules) == 1 or (selected is not None
                         and selected.start_byte <= expression.start < selected.end_byte) else set())
            if exported_definition is None:
                for rule in rules:
                    if rule.start_byte <= expression.start < rule.end_byte:
                        sites.update(analysis.source_path(position) for position in
                                     parsed.macro_invocation_sites.get(ancestor.id, {}).get(rule.id, ()))
        else:
            sites = {analysis.source_path(expression.start)}
        if not expression.args:
            problems.add('An include path has no argument')
            continue
        try:
            value = analysis.evaluate(expression.args[0])
        except Exception as error:  # noqa: BLE001
            problems.add('An include path cannot be evaluated')
            warn_analysis_failure(path, error)
            continue
        if value.text is None or not value.trusted:
            problems.add('An include path cannot be evaluated')
            continue
        if any(c in value.text for c in ('\n', '\r', '\0')):
            problems.add('A filesystem path contains unsupported control characters')
        if '\\' in value.text or len(value.text) > 1 and value.text[1] == ':':
            problems.add('A path has platform-dependent separators or a drive prefix')
        if value.rooted and directory is None:
            if uncertainties is not None:
                uncertainties.add('An include path depends on an unknown compilation member')
            continue
        if value.text.startswith('/'):
            problems.add('An include path is outside the source graph')
            continue
        if traverses_named_parent(value.text):
            problems.add('A parent component may traverse a symbolic link')
            continue
        for site in sites:
            resolved = posixpath.normpath(value.text if value.rooted else
                                         posixpath.join(posixpath.dirname(site), value.text))
            if resolved != '..' and not resolved.startswith('../'):
                yield resolved
            else:
                problems.add('An include path is outside the source graph')
    if uncertainties is not None:
        uncertainties.update(problems)
        uncertainties.update(parsed.uncertainties)


def test_module_targets(code, targets):
    parsed = unit(code)
    names = set()
    for node in parsed.by_kind.get('mod_item', ()):
        if field(node, 'body') is None and any(token_key(a) == 'cfg(test)' for a in parsed.attrs(node)):
            names.add(ident(parsed.text(field(node, 'name'))))
    return {target for target in targets if posixpath.splitext(posixpath.basename(target))[0] in names
            or posixpath.basename(target) == 'mod.rs' and posixpath.basename(posixpath.dirname(target)) in names}


def has_test_attribute(text):
    parsed = unit(text)
    for node in parsed.nodes:
        for attribute in parsed.attrs(node):
            path = tuple(token for token in attribute if token.kind != 'group')
            if attribute and (token_key(path).split('::')[-1] == 'test'
                              or token_key(attribute) == 'cfg(test)'):
                return True
    return False


