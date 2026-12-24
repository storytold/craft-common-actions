"""Write a wasm module with many instructions, or compare two modules apart from `producers`.

  wasm_bindgen_module.py write OUT
  wasm_bindgen_module.py compare A B"""
import sys


def leb(n):
    out = bytearray()
    while True:
        n, low = n >> 7, n & 127
        out.append(low | (128 if n else 0))
        if not n:
            return bytes(out)


def vec(items):
    return leb(len(items)) + b''.join(items)


def section(kind, body):
    return bytes([kind]) + leb(len(body)) + body


def module(functions=200, repeats=10_000):
    """Exported functions of constants of every kind: 10 instructions, 41 bytes, for each repeat."""
    drop = b'\x1a'
    constants = b''.join(op + drop for op in (
        b'\x41\x07', b'\x42\x09', b'\x43' + bytes(range(4)), b'\x44' + bytes(range(8)),
        b'\xfd\x0c' + bytes(range(1, 17))))
    code = b'\x00' + constants * repeats + b'\x0b'
    names = [f'f{i}'.encode() for i in range(functions)]
    exports = [leb(len(n)) + n + b'\x00' + leb(i) for i, n in enumerate(names)]
    exports.append(b'\x06memory\x02\x00')
    v128_global = b'\x7b\x00\xfd\x0c' + bytes(range(16, 32)) + b'\x0b'
    exports.append(b'\x04wide\x03\x00')
    return (b'\0asm\1\0\0\0' + section(1, vec([b'\x60\x00\x00'])) + section(3, vec([b'\x00'] * functions))
            + section(5, vec([b'\x00\x01'])) + section(6, vec([v128_global])) + section(7, vec(exports))
            + section(10, vec([leb(len(code)) + code] * functions)))


def read_leb(data, at):
    value = shift = 0
    while True:
        byte = data[at]
        at += 1
        value |= (byte & 127) << shift
        shift += 7
        if byte < 128:
            return value, at


def sections(path):
    with open(path, 'rb') as file:
        data = file.read()
    at, out = 8, []
    while at < len(data):
        kind = data[at]
        size, start = read_leb(data, at + 1)
        body = data[start:start + size]
        at = start + size
        if kind == 0:
            length, name = read_leb(body, 0)
            if body[name:name + length] == b'producers':
                continue
        out.append((kind, body))
    return out


if __name__ == '__main__':
    if sys.argv[1] == 'write':
        with open(sys.argv[2], 'wb') as output:
            output.write(module())
    else:
        a, b = (sections(path) for path in sys.argv[2:4])
        if not a or a != b:
            sys.exit('the modules differ')
        print(f'{len(a)} sections are the same')
