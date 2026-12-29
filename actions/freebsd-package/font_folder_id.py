"""Usage: font_folder_id.py <app> <program>

Prints the id of the font folder that the program reads: the 16 lowercase hexadecimal digits after
"<app>-font-folder-id:" in it. Prints nothing for a program without a font folder; one with its
fonts compiled in can hold "embedded" in place of the digits."""
import mmap
import re
import sys

app, program = sys.argv[1:]
with open(program, "rb") as file, mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as data:
    for folder in sorted(set(re.findall(re.escape(app).encode() + rb"-font-folder-id:([0-9a-f]{16})", data))):
        print(folder.decode())
