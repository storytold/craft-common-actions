"""The search for changed code that never compiles for Linux, on small Cargo workspaces, and the jobs of
pr-lint.yml that use it."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "actions/system-code/system_code.py"
SPEC = importlib.util.spec_from_file_location("system_code", SCRIPT)
system_code = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(system_code)
WINDOWS, MACOS = (system_code.SYSTEMS[name]["target"] for name in ("windows", "macos"))


def only(text, system=WINDOWS):
    """The names starting with `hit` or `miss` that the system compiles and Linux does not, and the others."""
    toks = system_code.rust.tokens(text)
    here, there = (system_code.compiled(toks, t).on for t in (system_code.LINUX, system))
    found = {True: [], False: []}
    for (kind, name), linux, other in zip(toks, here, there):
        if kind == "i" and name.startswith(("hit", "miss")):
            found[other and not linux].append(name)
    return found[True], found[False]


class ConditionTests(unittest.TestCase):
    def check(self, condition, expected, system=WINDOWS):
        with self.subTest(condition=condition):
            self.assertEqual(bool(only(f"#[cfg({condition})] fn hit() {{}}", system)[0]), expected)

    def test_a_condition_is_for_windows_only_when_linux_cannot_meet_it(self):
        for condition in ("windows", 'target_os = "windows"', 'target_family = "windows"', "not(unix)",
                          'not(target_os = "linux")', 'any(windows, target_os = "macos")', 'all(windows, feature = "x")',
                          "all(test, windows)", 'all(windows, not(target_vendor = "win7"))', 'target_env = "msvc"',
                          "not(any(unix, test))", "all(windows, not(debug_assertions),)"):
            self.check(condition, True)
        for condition in ("unix", "not(windows)", "any(windows, test)", "any(unix, windows)", "test", 'feature = "x"',
                          'not(feature = "x")', 'not(target_arch = "wasm32")', 'target_os = "macos"', "all()",
                          'all(windows, target_arch = "aarch64")', "all(windows, unix)", "false", "not(", "windows ="):
            self.check(condition, False)

    def test_macos_has_conditions_of_its_own(self):
        self.check('target_os = "macos"', True, MACOS)
        self.check('all(unix, not(target_os = "linux"))', True, MACOS)
        self.check("windows", False, MACOS)
        self.check("unix", False, MACOS)


class ExtentTests(unittest.TestCase):
    def test_the_attribute_covers_its_item_and_nothing_after_it(self):
        for text in (
            "#[cfg(windows)] fn hit<A, B>(hit2: A) -> [u8; 4] { if hit3 {} hit4() } fn miss() {}",
            "#[cfg(windows)] #[inline] pub(crate) const fn hit() {} const MISS: u8 = 0; fn miss() {}",
            "#[inline] #[cfg(windows)] fn hit() {} fn miss() {}",
            "#[cfg(windows)] use hit::{hit2, hit3}; use miss;",
            "#[cfg(windows)] const A: [u8; 2] = { hit() }; fn miss() {}",
            "#[cfg(windows)] struct S(hit); struct T(miss);",
            "#[cfg(windows)] impl<A, B> hit for hit2 { fn hit3() {} } fn miss() {}",
            "fn f() { #[cfg(windows)] let a = if hit { 1 } else { hit2 }; miss() }",
            "fn f() { #[cfg(windows)] { hit(); } if miss {} }",
            "fn f() { #[cfg(windows)] if hit {} else if hit2 {} else { hit3 } miss() }",
            "fn f() { #[cfg(windows)] hit(|| { 1 }).hit2(); miss() }",
            "fn f() { #[cfg(windows)] hit! { } miss() }",
            "fn f() { miss(); #[cfg(windows)] hit() } fn miss2() {}",
            "fn f() { match x { #[cfg(windows)] A { b } | hit => hit2, miss => 1 } }",
            "fn f() { match x { #[cfg(windows)] A => { hit }, miss => 1 } }",
            "fn f() { match x { #[cfg(windows)] A => unsafe { hit }, miss => 1 } }",
            "struct S { #[cfg(windows)] pub a: Map<u8, hit>, miss: u8 }",
            "fn f() { S { #[cfg(windows)] a: hit::<u8, hit2>(1), miss: 1 } }",
            "fn f(#[cfg(windows)] a: hit, miss: u8) {}",
            "enum E { #[cfg(windows)] A(u8, hit), B(miss) }",
            "mod miss { #![cfg(windows)] fn hit() {} } fn miss2() {}",
            "#![cfg(windows)] fn hit() {}",
            "#[cfg(windows)] mod a { #[cfg(test)] fn hit() {} #[cfg(unix)] fn miss() {} }",
            "#[cfg(not(windows))] mod a { #[cfg(windows)] fn miss() {} }",
            "#[cfg_attr(windows, hit)] fn miss() {}",
            "#[cfg_attr(test, cfg_attr(windows, hit), miss)] fn miss2() {}",
            "#[r#cfg(r#windows)] fn hit() {} fn miss() {}",
            "#[cfg_attr(not(windows), inline, cfg(any()))] fn hit() {} fn miss() {}",
            '#[cfg_attr(feature = "x", cfg(windows))] fn miss() {}',
            "#[cfg_attr(unix, cfg(windows))] #[cfg(unix)] fn miss() {}",
            "#[cfg(windows)] fn f() -> A<{ N }> { hit() } fn miss() {}",
            "#[cfg(windows)] fn f() -> A<u8, { N }, 3> { hit() } fn miss() {}",
            "cfg_if! { if #[cfg(windows)] { hit } else { miss } } fn miss2() {}",
            "cfg_if! { if #[cfg(unix)] { miss } else { hit } } fn miss2() {}",
            "cfg_if! { if #[cfg(unix)] { miss } else if #[cfg(windows)] { hit } else { miss2 } } fn miss3() {}",
            'cfg_if! { if #[cfg(feature = "x")] { miss } else { miss2 } }',
            'fn f() { if cfg!(windows) { miss } let s = "#[cfg(windows)] { ";  miss2() } // #[cfg(windows)]\nfn miss3() {}',
            "fn f() { #[cfg(windows)] let c = '}'; miss() }",
            "fn f() { match x { #[cfg(windows)] E::A { b } if b > 0 => hit(), miss => 1 } }",
            "fn f() { match x { #[cfg(windows)] E::A { b } if b == (S { c: 1 }) => { hit() } miss => 1 } }",
            "fn f() { match x { #[cfg(windows)] A(b) if unsafe { g(b) } && hit => hit2, miss => 1 } }",
            "fn f() { match x { #[cfg(windows)] A => if hit { 1 } else { hit2 } miss => 1 } }",
            "fn f() { match x { #[cfg(windows)] A { b } => if hit { 1 } else { hit2 }, miss if miss2 => 1 } }",
            "fn f() { #[cfg(windows)] { hit(); } if miss { miss2(); } match y { A => miss3() } }",
            "cfg_select! { windows => { fn f() { hit(); } } _ => { fn miss() {} } } fn miss2() {}",
            "cfg_select! { unix => { miss } _ => { hit } } fn miss2() {}",
            'cfg_select! { target_os = "windows" => { hit }, unix => { miss }, _ => { miss2 } }',
            "fn f() { let a = cfg_select! { unix => miss::<u8, miss2>(), windows => hit::<u8, hit2>(1), _ => miss3, }; miss4() }",
            'cfg_select! { feature = "x" => { miss } windows => { hit } _ => { miss2 } }',
            "cfg_select! { not(any(unix, test)) => { hit } true => { miss } windows => { miss2 } }",
            "std::cfg_select!(windows => hit, _ => cfg_select! { unix => miss, _ => miss2 })",
            "#[cfg(windows)] cfg_select! { unix => { miss } _ => { hit } }",
            "cfg_select! { miss } cfg_select! { windows, miss2 }",
            "cfg_select! { unix => <S as T<u8, miss>>::get(), windows => hit(), _ => miss2 }",
            "cfg_select! { unix => 1 + <S as T<u8, miss>>::N, windows => &mut <S as T<u8, hit>>::get(), _ => miss2 }",
            "cfg_select! { unix => miss as *const m::Pair<u8, miss2>, windows => hit as ::m::Pair<u8, hit2>, _ => miss3 }",
            "cfg_select! { unix => miss < 2, windows => hit::N < <S as T<u8, hit2>>::N, _ => miss2() << 1, true => miss3 }",
            "cfg_select! { unix => |a, b: Pair<u8, miss>| miss2(a, b), windows => || hit(), _ => miss3 || miss4 }",
            "cfg_select! { unix => for<'a, 'b> |a: &'a u8, b| -> Pair<u8, miss> { miss2 }, windows => hit, _ => miss3 }",
            "cfg_select! { unix => r#async < 2, windows => hit(), _ => miss }",
            "cfg_select! { unix => 1 as Id<u8> | 2, windows => || hit(), _ => miss }",
            "cfg_select! { unix => match miss { A => 1, B => 2 } windows => unsafe { hit } _ => miss2 }",
            'cfg_select! { unix => f(miss, a) + m!(b => miss2), target_os = "windows" => hit, all(unix, test) => 0, _ => miss3 }',
            "fn f() { match x { #[cfg(windows)] A => r#async < hit, miss => 1 } }",
            "const R: Rule = Rule { #[cfg(windows)] a: hit as Id<Id<u8>> | 2, b: || miss, c: 0 };",
            "fn f() { match x { #[cfg(windows)] A | B => move |a, (b, c)| hit(a, b), 0.. | C => miss, D | E => miss2 } }",
            "const R: Rule = Rule { #[cfg(windows)] check: |a, b| hit(a, b), other: miss || miss2 };",
            # A block inside a value: the operator after it goes on with the value.
            "fn f() { S { #[cfg(windows)] a: { 1 } + hit(), miss: 0 } }",
            "fn f() { S { #[cfg(windows)] a: m! { } - hit, miss: 0 } }",
            "fn f() { S { #[cfg(windows)] a: { b } (hit), miss: 0 } }",
            "enum E { #[cfg(windows)] A = { 1 } << hit, B = miss }",
            "fn f() { #[cfg(windows)] x = { 1 } as hit; miss() }",
            "fn f() { match x { #[cfg(windows)] A => m! { } [hit], miss => 1 } }",
            # What ends with its block: the operator after it starts something else.
            "fn f() { #[cfg(windows)] if hit { } *miss = 1; }",
            "fn f() { #[cfg(windows)] { hit } (miss)(); }",
            "fn f() { #[cfg(windows)] 'a: loop { hit } &miss; }",
            "fn f() { #[cfg(windows)] fn hit() { } <miss>::g() }",
            "fn f() { #[cfg(windows)] m::hit! { } [miss]; }",
            "fn f() { match x { #[cfg(windows)] A => { hit } (miss, 1) => 2 } }",
            "fn f() { match x { #[cfg(windows)] A => match hit { } &miss => 2 } }",
        ):
            with self.subTest(text=text):
                hits, misses = only(text)
                self.assertEqual([n for n in hits if n.startswith("miss")], [])
                self.assertEqual([n for n in misses if n.startswith("hit")], [])
                self.assertIn("hit" if "hit" in text else "miss", " ".join(hits or misses))

    def test_unfinished_text_is_read_to_its_end(self):
        for text in ("#[cfg(windows)]", "#[cfg(windows", "#[", "#", "#[cfg(windows)] fn hit() { (", "} ) #[cfg(windows)] hit",
                     '#[cfg(windows)] fn hit() { "', "cfg_select! {", "cfg_select! { windows", "cfg_select! { windows =",
                     "cfg_select! { all(", "cfg_select! { }", "cfg_select! { windows => }", "#[cfg(windows)] A { } if"):
            with self.subTest(text=text):
                self.assertEqual(only(text)[1], [])


class TokenChangeTests(unittest.TestCase):
    def touched(self, before, after):
        sources = [system_code.Source(f"#[cfg(windows)]\nfn f() {{ {body}; }}\n") for body in (before, after)]
        return system_code.touched(sources, [(range(2, 3), range(2, 3))], (True, True), (system_code.LINUX, WINDOWS))

    def test_a_lifetime_in_macro_input_differs_from_an_identifier(self):
        for name in ("a", "_", "static", "r#gen"):
            with self.subTest(name=name):
                self.assertEqual(self.touched(f"m!(&'{name})", f"m!(&{name})"), [frozenset()])
        self.assertEqual(self.touched("m!(&' a)", "m!(&a)"), [frozenset()])

    def test_a_hash_touching_a_string_is_reserved_in_rust_2024(self):
        self.assertEqual(self.touched('m!(# "x")', 'm!(#"x")'), [frozenset()])
        self.assertEqual(self.touched('m!(## "x")', 'm!(##"x")'), [frozenset()])
        self.assertEqual(self.touched('m!(# "x")', 'm!(#/* gap */"x")'), [None])
        self.assertEqual(self.touched('m!(# r"x")', 'm!(#r"x")'), [None])

    def test_a_macro_range_keeps_its_punctuation_separate_from_the_number(self):
        for number in ("0", "0xff", "0b11", "0o7", "1u8", "1.25", "1e-2", "1.25E+2f64"):
            with self.subTest(number=number):
                self.assertEqual(self.touched(f"m!({number}..=1)", f"m!({number}.. =1)"), [frozenset()])
                self.assertEqual(self.touched(f"m!({number}..=1)", f"m!({number} ..= 1)"), [None])

        self.assertEqual(self.touched("m!(1.field)", "m!(1 .field)"), [None])
        self.assertEqual(self.touched("m!(1.)", "m!(1 .)"), [frozenset()])

    def test_comments_only_change_macro_spacing_between_joint_punctuation(self):
        for before, after in (
            ("two()", "two(/* no arguments */)"),
            ("m!([x])", "m!(/* group */[x]/* end */)"),
            ("m!(x,y)", "m!(x,/* next */y)"),
            ("m!{x;}", "m!{x;/* end */}"),
        ):
            with self.subTest(before=before, after=after):
                self.assertEqual(self.touched(before, after), [None])
        self.assertEqual(self.touched("m!(+-)", "m!(+/* split */-)"), [frozenset()])

    def test_the_condition_of_an_attribute_that_changes_decides_on_its_item(self):
        def change(before, after):
            sources = [system_code.Source(f"{attribute}\nfn f() {{}}\n") for attribute in (before, after)]
            return system_code.touched(sources, [(range(1, 2), range(1, 2))], (True, True), (system_code.LINUX, WINDOWS))

        # The item is for Windows only with `unix`, and for Linux only with `windows`.
        for attribute in ("#[cfg_attr({}, cfg(any()))]", "#[cfg_attr(all(), cfg_attr({}, cfg(any())))]",
                          "#![cfg_attr({}, cfg(any()))]", "#![cfg_attr(all(), cfg_attr({}, cfg(any())))]"):
            for before, after in (("windows", "unix"), ("unix", "windows")):
                with self.subTest(attribute=attribute, before=before):
                    self.assertEqual(change(attribute.format(before), attribute.format(after)), [frozenset()])
        for before, after in (("inline", "cold"), ("cfg_attr(all(), inline)", "cfg_attr(all(), cold)")):
            with self.subTest(before=before):
                self.assertEqual(change(f"#[cfg_attr(unix, {before})]", f"#[cfg_attr(unix, {after})]"), [None])


WORKSPACE = {
    "Cargo.toml": '[workspace]\nmembers = ["crates/*"]\n[workspace.package]\nversion = "1.2.0"\n',
    "crates/a/Cargo.toml": '[package]\nname = "a"\nversion.workspace = true\nedition = "2021"\n'
                           "[dependencies]\nb = { path = \"../b\" }\n[target.'cfg(windows)'.dependencies]\nw = \"1\"\n",
    "crates/a/build.rs": "fn main() {\n    #[cfg(windows)]\n    one();\n}\n",
    "crates/a/src/lib.rs": """\
        #[cfg(windows)]
        mod win;
        #[cfg(not(unix))]
        #[path = "other.rs"]
        mod elsewhere;
        #[cfg_attr(windows, path = "sys_windows.rs")]
        mod sys;
        mod both;
        pub fn plain() {
            one();
        }
        #[cfg(windows)]
        pub fn only_windows() {
            one();
            // A comment.
            two();
        }
        #[cfg(target_os = "macos")]
        pub fn only_mac() {}
        """,
    "crates/a/src/win.rs": "mod deep;\npub fn one() {}\n",
    "crates/a/src/win/deep.rs": "pub fn one() {}\n",
    "crates/a/src/other.rs": "pub fn one() {}\n",
    "crates/a/src/sys.rs": "pub fn one() {}\n",
    "crates/a/src/sys_windows.rs": "pub fn one() {}\n",
    "crates/a/src/both.rs": "pub fn one() {}\n",
    "crates/b/Cargo.toml": '[package]\nname = "b"\nversion = "0.3.0"\nedition = "2021"\n',
    "crates/b/src/lib.rs": "#[cfg(windows)]\n#[path = \"../../a/src/both.rs\"]\nmod shared;\n",
}
A, B = "a@1.2.0", "b@0.3.0"


class ChangeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name, "checkout")
        self.output = Path(folder.name, "output")
        self.root.mkdir()
        self.git("init", "-q", "-b", "main")
        self.base = self.commit(WORKSPACE)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                               "-c", "commit.gpgsign=false", *args], check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, files):
        for name, text in files.items():
            path = self.root / name
            if text is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(textwrap.dedent(text), encoding="utf-8", newline="")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "change")
        return self.git("rev-parse", "HEAD")

    def replace(self, name, old, new):
        """The file as in the base commit, with one text in it replaced."""
        self.git("reset", "-q", "--hard", self.base)
        text = (self.root / name).read_bytes().decode("utf-8")
        self.assertEqual(text.count(old), 1, old)
        return {name: text.replace(old, new)}

    def run_script(self, systems, base=None):
        self.output.write_text("")
        done = subprocess.run([sys.executable, str(SCRIPT), "--directory", str(self.root), "--systems", systems,
                               "--base", base or self.base], capture_output=True, text=True,
                              env={**os.environ, "GITHUB_OUTPUT": str(self.output)})
        outputs = dict(line.split("=", 1) for line in self.output.read_text().splitlines())
        return done, outputs

    def crates(self, files, system="windows"):
        """The crates to check after a change of these files."""
        self.git("reset", "-q", "--hard", self.base)
        self.commit(files)
        done, outputs = self.run_script(system)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        matrix = json.loads(outputs["matrix"])
        self.assertIn([each["system"] for each in matrix], ([], [system]))
        words = matrix[0]["command"].split() if matrix else []
        crates = [words[i + 1] for i, word in enumerate(words) if word == "-p"]
        self.assertEqual(bool(crates), bool(matrix))
        return crates

    def check_command(self, system):
        """The command that checks the only system with a change."""
        (entry,) = json.loads(self.run_script(system)[1]["matrix"])
        return entry["command"]

    def test_a_change_in_an_item(self):
        lib = "crates/a/src/lib.rs"
        for old, new, crates in (
            ("    two();", "    three();", [A]),
            ("    two();\n", "", [A]),  # a removed line
            ("    two();", "    two();\n    three();", [A]),
            ("// A comment.", "// Another one.", []),
            ("two();", "two(); // A comment.", []),
            ("two();\n}\n#[cfg(target_os", "two(); // A comment.\n}\nfn three() {}\n#[cfg(target_os", []),
            ("fn plain() {\n    one();\n}\n#[cfg(windows)]\n", "fn plain() {\n    two();\n}\n#[cfg(windows)] // A comment.\n", []),
            ("two();", "two( );", []),
            ("pub fn plain() {\n", "pub fn plain() {\n    three();\n", []),
            ("#[cfg(windows)]\nmod win;\n", "", [A]),
            ("pub fn only_mac() {}", "pub fn only_mac() { one() }", []),
            ("mod both;", "mod both;\n#[cfg(windows)]\nmod missing;", [A]),
        ):
            with self.subTest(old=old, new=new):
                self.assertEqual(self.crates(self.replace(lib, old, new)), crates)
        self.assertEqual(self.crates(self.replace(lib, "only_mac() {}", "only_mac() { one() }"), "macos"), [A])

    def test_a_change_in_a_file_that_only_windows_loads(self):
        more = "pub fn one() {}\npub fn two() {}\n"
        for name, crates in (("win.rs", [A]), ("win/deep.rs", [A]), ("other.rs", [A]), ("sys_windows.rs", [A]),
                             ("sys.rs", []), ("both.rs", [B]), ("unreached.rs", [])):
            with self.subTest(name=name):
                self.assertEqual(self.crates({f"crates/a/src/{name}": more}), crates)

    def test_a_removed_file_whose_module_stays(self):
        self.assertEqual(self.crates({"crates/a/src/win/deep.rs": None}), [A])
        self.assertEqual(self.crates({"crates/a/src/sys.rs": None}), [])
        self.assertEqual(self.crates({"crates/a/src/win/deep.rs": None, "crates/a/src/win/deep/mod.rs": ""}), [A])

    def test_the_default_file_of_a_module_that_has_another_path_on_linux(self):
        self.base = self.commit({"crates/b/src/lib.rs": '#[cfg_attr(unix, path = "unix.rs")]\npub(crate) mod sys;\n',
                                 "crates/b/src/sys.rs": "pub fn one() {}\n", "crates/b/src/unix.rs": "pub fn one() {}\n"})
        for name, crates in (("sys.rs", [B]), ("unix.rs", [])):
            with self.subTest(name=name):
                self.assertEqual(self.crates({f"crates/b/src/{name}": "pub fn two() {}\n"}), crates)

    def test_a_path_whose_condition_is_inside_another_one(self):
        lib = ('#[cfg_attr(debug_assertions, cfg_attr(windows, path = "win.rs"))]\nmod sys;\n'
               '#[cfg_attr(debug_assertions, cfg_attr(unix, path = "unix.rs"), cfg_attr(windows, path = "nt.rs"))]\nmod os;\n')
        names = {"win.rs": [B], "sys.rs": [], "unix.rs": [], "nt.rs": [B], "os.rs": []}
        self.base = self.commit({"crates/b/src/lib.rs": lib, **{f"crates/b/src/{name}": "pub fn one() {}\n" for name in names}})
        for name, crates in names.items():
            with self.subTest(name=name):
                self.assertEqual(self.crates({f"crates/b/src/{name}": "pub fn two() {}\n"}), crates)

    def test_the_directory_of_an_inline_module_that_has_another_path_on_one_system(self):
        code = "pub fn one() {}\n"
        lib = ('#[cfg_attr(windows, path = "win")]\nmod sys { mod imp; }\n#[cfg_attr(unix, path = "unix")]\nmod os { mod imp; }\n'
               '#[cfg_attr(windows, path = "deep")]\nmod a { mod b { #[path = "file.rs"] mod c; } }\n')
        names = {"win/imp.rs": [B], "sys/imp.rs": [], "os/imp.rs": [B], "unix/imp.rs": [], "deep/b/file.rs": [B], "a/b/file.rs": []}
        self.base = self.commit({"crates/b/src/lib.rs": lib, **{f"crates/b/src/{name}": code for name in names}})
        for name, crates in names.items():
            with self.subTest(name=name):
                self.assertEqual(self.crates({f"crates/b/src/{name}": "pub fn two() {}\n"}), crates)

    def test_a_file_that_a_branch_of_cfg_select_loads(self):
        lib = "cfg_select! {\n    windows => { mod win; }\n    _ => { mod other; }\n}\n"
        self.base = self.commit({"crates/b/src/lib.rs": lib, "crates/b/src/win.rs": "", "crates/b/src/other.rs": ""})
        for name, crates in (("win.rs", [B]), ("other.rs", [])):
            with self.subTest(name=name):
                self.assertEqual(self.crates({f"crates/b/src/{name}": "pub fn two() {}\n"}), crates)

    def test_the_command_enables_the_features_of_the_changed_code(self):
        manifest = ('[package]\nname = "c"\nversion = "1.0.0"\nedition = "2021"\n[features]\nx = ["dep:hidden"]\ny = []\nz = []\n'
                    '[dependencies]\nhidden = { version = "1", optional = true }\nshown = { version = "1", optional = true }\n'
                    '[[example]]\nname = "e"\nrequired-features = ["z"]\n')
        lib = ('#[cfg(feature = "x")]\nmod inner;\n#[cfg(all(windows, feature = "y", not(feature = "z")))]\nfn f() { one() }\n'
               '#[cfg(all(windows, any(feature = "shown", feature = "hidden", feature = "gone")))]\nfn g() { two() }\n'
               '#[cfg(windows)]\nfn h() { three() }\n'
               '#[cfg_attr(all(windows, feature = "y"), path = "win.rs")]\nmod sys;\n'
               '#[cfg(windows)]\n#[cfg_attr(feature = "y", path = "with_y.rs")]\nmod without_y;\n'
               '#[cfg(windows)]\n#[cfg_attr(feature = "x", cfg(feature = "y"))]\nfn i() { four() }\n'
               '#[cfg(windows)]\n#[cfg_attr(feature = "x", cfg(all(unix, feature = "y")))]\nfn j() { five() }\n'
               'cfg_select! {\n    all(windows, feature = "y") => { fn k() { six() } }\n    _ => {}\n}\n'
               '#[cfg_attr(windows, cfg_attr(feature = "x", path = "with_x.rs"), cfg_attr(not(feature = "x"), path = "no_x.rs"))]\n'
               'mod two_paths;\n')
        code = "#[cfg(windows)]\nfn f() { one() }\n"
        self.base = self.commit({"crates/c/Cargo.toml": manifest, "crates/c/src/lib.rs": lib, "crates/c/examples/e.rs": code,
                                 **{f"crates/c/src/{name}.rs": code for name in ("inner", "sys", "win", "with_y", "without_y",
                                                                                 "with_x", "no_x")}})
        for name, old, features in (("src/lib.rs", "one()", " --features c/y"), ("src/lib.rs", "two()", " --features c/shown"),
                                    ("src/lib.rs", "three()", ""), ("src/inner.rs", "one()", " --features c/x"),
                                    ("examples/e.rs", "one()", " --features c/z"), ("src/win.rs", "one()", " --features c/y"),
                                    ("src/sys.rs", "one()", ""), ("src/with_y.rs", "one()", " --features c/y"),
                                    ("src/with_x.rs", "one()", " --features c/x"), ("src/no_x.rs", "one()", ""),
                                    ("src/without_y.rs", "one()", ""), ("src/lib.rs", "four()", " --features c/y"),
                                    ("src/lib.rs", "five()", ""), ("src/lib.rs", "six()", " --features c/y")):
            with self.subTest(name=name, old=old):
                self.commit(self.replace(f"crates/c/{name}", old, "other()"))
                self.assertTrue(self.check_command("windows").endswith("-p c@1.0.0" + features))

    def test_a_change_of_a_dependency_that_the_workspace_shares(self):
        top = WORKSPACE["Cargo.toml"] + '[workspace.dependencies]\nw = "1"\nv = "1"\n'
        self.base = self.commit({"Cargo.toml": top, "crates/b/Cargo.toml": WORKSPACE["crates/b/Cargo.toml"]
                                 + "[dependencies]\nv.workspace = true\n[target.'cfg(windows)'.dependencies]\nw.workspace = true\n"})
        self.assertEqual(self.crates(self.replace("Cargo.toml", 'w = "1"', 'w = "2"')), [B])
        self.assertEqual(self.crates(self.replace("Cargo.toml", 'v = "1"', 'v = "2"')), [])

    def test_a_change_of_the_dependencies(self):
        manifest = "crates/a/Cargo.toml"
        self.assertEqual(self.crates(self.replace(manifest, 'w = "1"', 'w = "2"')), [A])
        self.assertEqual(self.crates(self.replace(manifest, "[dependencies]\n", '[dependencies]\nc = "1"\n')), [])
        self.assertEqual(self.crates(self.replace(manifest, 'w = "1"', 'w = "1"\n[target.\'cfg(unix)\'.dependencies]\nu = "1"')), [])
        self.assertEqual(self.crates(self.replace(
            "crates/b/Cargo.toml", 'edition = "2021"\n',
            'edition = "2021"\n[target.x86_64-pc-windows-msvc.dependencies]\nw = "1"\n')), [B])

    def test_a_build_script_counts_where_the_runner_is_the_system(self):
        script = "crates/a/build.rs"
        self.assertEqual(self.crates(self.replace(script, "one();", "two();")), [])
        text = self.replace(script, "#[cfg(windows)]\n    one();", '#[cfg(target_os = "macos")]\n    one();')
        self.assertEqual(self.crates(text, "macos"), [A])

    def test_a_library_named_build_rs_compiles_for_the_system(self):
        manifest, code = WORKSPACE["crates/b/Cargo.toml"], "#[cfg(windows)]\nfn f() { one() }\n"
        for build in ("build = false\n", ""):  # without the line, the file is the build script too
            with self.subTest(build=build):
                self.base = self.commit({"crates/b/Cargo.toml": f'{manifest}{build}[lib]\npath = "build.rs"\n',
                                         "crates/b/build.rs": code})
                self.assertEqual(self.crates(self.replace("crates/b/build.rs", "one()", "two()")), [B])

    def test_a_proc_macro_counts_where_the_runner_is_the_system(self):
        code = '#[cfg(any(windows, target_os = "macos"))]\nfn f() { one() }\n'
        for key in ("proc-macro", "proc_macro"):
            self.base = self.commit({"crates/b/Cargo.toml": f'{WORKSPACE["crates/b/Cargo.toml"]}[lib]\n{key} = true\n',
                                     "crates/b/src/lib.rs": code, "crates/b/tests/it.rs": code})
            for name, system, crates in (("src/lib.rs", "windows", []), ("src/lib.rs", "macos", [B]), ("tests/it.rs", "windows", [B])):
                with self.subTest(key=key, name=name, system=system):
                    self.assertEqual(self.crates(self.replace(f"crates/b/{name}", "one()", "two()"), system), crates)

    def test_a_crate_that_the_change_adds_or_removes(self):
        self.assertEqual(self.crates({"crates/c/Cargo.toml": '[package]\nname = "c"\nversion = "2.0.0"\n',
                                      "crates/c/src/lib.rs": "#![cfg(windows)]\n"}), ["c@2.0.0"])
        self.assertEqual(self.crates({"crates/b/Cargo.toml": None, "crates/b/src/lib.rs": None}), [])

    def test_line_endings_and_names_outside_ascii(self):
        name = "crates/a/src/win/gr\u00f6\u00dfe [1].rs"
        self.base = self.commit({name: "pub fn one() {}\r\n#[cfg(unix)]\r\nfn u() {}\r\n",
                                 "crates/a/src/win.rs": f'#[path = "win/{Path(name).name}"]\nmod size;\n'})
        self.assertEqual(self.crates(self.replace(name, "one() {}", "two() {}")), [A])
        self.assertEqual(self.crates(self.replace(name, "fn u() {}", "fn v() {}")), [])

    def test_the_matrix_has_each_changed_system_with_its_command(self):
        mac = self.replace("crates/a/src/lib.rs", "only_mac() {}", "only_mac() { one() }")
        both = {**mac, "crates/b/src/lib.rs": "#[cfg(windows)]\nfn f() {}\n"}
        for files, systems in ((mac, [("macos", "macos-15", "aarch64-apple-darwin", A)]),
                               (both, [("windows", "ubuntu-24.04", "x86_64-pc-windows-msvc", B),
                                       ("macos", "macos-15", "aarch64-apple-darwin", A)])):
            with self.subTest(systems=systems):
                self.git("reset", "-q", "--hard", self.base)
                self.commit(files)
                done, outputs = self.run_script("windows, macos windows")
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(list(outputs), ["matrix"])
                self.assertEqual(json.loads(outputs["matrix"]), [
                    {"system": system, "runner": runner,
                     "command": f"cargo check --locked --keep-going --all-targets --target {triple} -p {crate}"}
                    for system, runner, triple, crate in systems])

    def test_a_feature_name_with_other_characters_never_reaches_the_command(self):
        with self.assertRaises(SystemExit):
            system_code.command("windows", {A: {"x; echo y"}})

    def test_a_wrong_system_or_base_is_an_error(self):
        for systems, base in (("windows beos", None), ("windows", "--output=x"), ("windows", "1" * 40)):
            with self.subTest(systems=systems, base=base):
                done, outputs = self.run_script(systems, base)
                self.assertNotEqual(done.returncode, 0)
                self.assertEqual(outputs, {})

    def test_a_package_name_with_other_characters_never_reaches_the_command(self):
        self.commit({"crates/b/Cargo.toml": '[package]\nname = "b; echo x"\nversion = "1.0.0"\n'})
        done, outputs = self.run_script("windows")
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual(outputs, {})

    def test_a_repository_without_a_manifest_has_nothing_to_check(self):
        self.commit({"Cargo.toml": None})
        done, outputs = self.run_script("windows")
        self.assertEqual((done.returncode, outputs), (0, {"matrix": "[]"}), done.stderr)


class PullRequestLintTests(unittest.TestCase):
    JOBS = yaml.load((ROOT / ".github/workflows/pr-lint.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"]

    def step(self, job, name):
        return next(s["run"] for s in self.JOBS[job]["steps"] if s.get("name") == name)

    def bash(self, script, folder, **env):
        """Runs a step as the runner does. Programs in `folder` come before the others."""
        return subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script], cwd=folder,
                              capture_output=True, text=True,
                              env={**os.environ, "PATH": f"{folder}{os.pathsep}{os.environ['PATH']}", **env})

    def program(self, folder, name, text):
        Path(folder, name).write_text(text, encoding="utf-8")
        Path(folder, name).chmod(0o755)

    def test_the_status_covers_the_lint_and_the_system_checks(self):
        run = self.step("report", "Set the status to the result")
        some, one, two = '[{"system": "windows"}]', "1" * 40, "2" * 40
        for lint, systems, check, wanted, matrix, searched, state, text in (
            ("success", "success", "success", "windows", some, one, "success", "Passed"),
            ("success", "success", "skipped", "windows", "[]", one, "success", "Passed"),
            ("success", "skipped", "skipped", "", "", "", "success", "Passed"),
            # A system that was selected, or a list that is missing, needs a check that ran.
            ("success", "success", "skipped", "windows", some, one, "failure", "Lint passed; the check for other systems did not run"),
            ("success", "success", "skipped", "windows", "", one, "failure", "Lint passed; the check for other systems did not run"),
            ("success", "skipped", "skipped", "windows", "", "", "failure", "Canceled"),
            # The jobs had different commits, or one did not name its commit.
            ("success", "success", "success", "windows", some, two, "failure", "The lint and the search"),
            ("success", "success", "skipped", "windows", "[]", "", "failure", "The lint and the search"),
            ("success", "success", "failure", "windows", some, one, "failure", "Lint passed; the check for other systems failed"),
            ("success", "failure", "skipped", "windows", "", "", "failure", "Lint passed; the check for other systems failed"),
            ("success", "success", "cancelled", "windows", some, one, "failure", "Canceled"),
            ("success", "cancelled", "skipped", "windows", "", "", "failure", "Canceled"),
            ("failure", "success", "success", "windows", some, one, "failure", "Failed"),
            ("failure", "success", "cancelled", "windows", some, one, "failure", "Failed"),
            ("cancelled", "success", "success", "windows", some, one, "failure", "Canceled"),
            ("skipped", "skipped", "skipped", "windows", "", "", "failure", "Canceled"),
        ):
            with self.subTest(lint=lint, systems=systems, check=check, matrix=matrix, searched=searched), \
                    tempfile.TemporaryDirectory() as folder:
                self.program(folder, "gh", '#!/bin/sh\nprintf "%s\\n" "$@" > "$CALLS"\n')
                calls = Path(folder, "calls")
                done = self.bash(
                    run, folder, CALLS=str(calls), GITHUB_REPOSITORY="o/r", GITHUB_SERVER_URL="https://example.invalid",
                    GITHUB_RUN_ID="1", HEAD_SHA=one, CONTEXT="lint", RESULT=lint, SYSTEMS=systems, SYSTEM_CHECK=check,
                    SYSTEM_CHECKS=wanted, MATRIX=matrix, LINTED=one, SEARCHED=searched,
                    WHAT="head alone: it conflicts with the base branch")
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                sent = dict(line.split("=", 1) for line in calls.read_text(encoding="utf-8").splitlines() if "=" in line)
                self.assertEqual(sent["state"], state)
                self.assertTrue(sent["description"].startswith(text), sent["description"])
                # GitHub refuses a longer description.
                self.assertLessEqual(len(sent["description"]), 140)

    def test_the_head_and_the_base_are_picked_together(self):
        run = self.step("resolve", "Pick the head and the base")
        head, base = "1" * 40, "2" * 40
        for answer, status in ((f"OPEN {head} {base} release/1.x", 0), (f"MERGED {head} {base} main", 1),
                               (f"OPEN {head} none main", 1), (f"OPEN {head[1:]} {base} main", 1)):
            with self.subTest(answer=answer), tempfile.TemporaryDirectory() as folder:
                self.program(folder, "gh", '#!/bin/sh\necho "$ANSWER"\n')
                output = Path(folder, "output")
                output.touch()
                done = self.bash(run, folder, ANSWER=answer, PR="7", GITHUB_REPOSITORY="o/r", GITHUB_OUTPUT=str(output))
                self.assertEqual(done.returncode, status, done.stdout + done.stderr)
                self.assertEqual(output.read_text(encoding="utf-8"),
                                 "" if status else f"head={head}\nbase={base}\nbranch=release/1.x\n")

    def test_each_job_makes_the_same_commit_when_the_base_branch_moves(self):
        merges = [next(s for s in self.JOBS[job]["steps"] if s.get("id") == "merge") for job in ("lint", "systems", "system-check")]
        self.assertEqual(merges, [merges[0]] * 3)
        with tempfile.TemporaryDirectory() as folder:
            env = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")}, "GIT_CONFIG_GLOBAL": os.devnull,
                   "GIT_CONFIG_NOSYSTEM": "1", **{k: v for k, v in merges[0]["env"].items() if k.startswith("GIT_")}}
            source = Path(folder, "source")

            def git(*args, **more):
                return subprocess.run(["git", "-C", str(source), *args], check=True, env={**env, **more},
                                      capture_output=True, text=True).stdout.strip()

            def commit(name, text, **more):
                Path(source, name).write_text(text, encoding="utf-8")
                git("add", "-A")
                git("commit", "-q", "-m", name, **more)
                return git("rev-parse", "HEAD")

            source.mkdir()
            git("init", "-q", "-b", "main")
            git("config", "uploadpack.allowFilter", "true")
            git("config", "uploadpack.allowAnySHA1InWant", "true")
            first = commit("a", "one\n")
            git("switch", "-q", "-c", "change")
            early = {"GIT_AUTHOR_DATE": "2001-02-03T04:05:06+0100", "GIT_COMMITTER_DATE": "2001-02-03T04:05:06+0100"}
            clean = commit("b", "one\n", **early)
            conflicting = commit("a", "two\n")
            git("switch", "-q", "main")
            base = commit("a", "three\n")

            def merge(head):
                with tempfile.TemporaryDirectory(dir=folder) as work:
                    clone, output = Path(work, "clone"), Path(work, "output")
                    # As actions/checkout leaves it: the head alone, without its history.
                    for args in (["init", "-q", str(clone)], ["-C", str(clone), "remote", "add", "origin", source.as_uri()],
                                 ["-C", str(clone), "fetch", "-q", "--depth=1", "origin", head],
                                 ["-C", str(clone), "checkout", "-q", "--detach", head]):
                        subprocess.run(["git", *args], check=True, env=env, capture_output=True)
                    done = subprocess.run(
                        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", merges[0]["run"]], cwd=clone,
                        capture_output=True, text=True,
                        env={**env, "HEAD_SHA": head, "BASE_SHA": base, "BRANCH": "main", "GITHUB_OUTPUT": str(output),
                             "GITHUB_ENV": str(Path(work, "env"))})
                    self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                    checked_out = subprocess.run(["git", "-C", str(clone), "show", "-s", "--format=%H %P %ct"], check=True,
                                                 env=env, capture_output=True, text=True).stdout.split()
                    return dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines()), checked_out

            before = merge(clean), merge(conflicting)
            commit("c", "one\n")
            self.assertEqual((merge(clean), merge(conflicting)), before)
            (outputs, (ref, *parents, time)), (alone, _) = before
            # The time of the head commit, 2001-02-03T03:05:06Z.
            self.assertEqual((outputs["commit"], outputs["base"], parents, time), (ref, base, [base, clean], "981169506"))
            self.assertEqual((alone["commit"], alone["base"]), (conflicting, first))

    def test_a_system_check_needs_the_searched_commit_and_a_command(self):
        steps = self.JOBS["system-check"]["steps"]
        names = [s.get("name") for s in steps]
        run = self.step("system-check", "Compare with the searched commit")
        self.assertLess(names.index("Compare with the searched commit"), names.index("Setup"))
        self.assertNotIn("if", next(s for s in steps if s.get("name") == "Check"))
        one, two = "1" * 40, "2" * 40
        for commit, searched, command, status in ((one, one, "cargo check", 0), (one, two, "cargo check", 1),
                                                  ("", "", "cargo check", 1), (one, one, "", 1), (one, one, " \n", 1)):
            with self.subTest(commit=commit, searched=searched, command=command), tempfile.TemporaryDirectory() as folder:
                done = self.bash(run, folder, COMMIT=commit, SEARCHED=searched, COMMAND=command)
                self.assertEqual(done.returncode, status, done.stdout + done.stderr)

    def test_the_check_has_the_variables_of_the_lint_job(self):
        # They are part of the key of the cache entry that both jobs restore.
        self.assertEqual(self.JOBS["system-check"]["env"], self.JOBS["lint"]["env"])

    def test_a_job_with_the_pull_requests_code_only_reads(self):
        for job in ("lint", "systems", "system-check"):
            with self.subTest(job=job):
                self.assertEqual(self.JOBS[job]["permissions"], {"contents": "read"})


if __name__ == "__main__":
    unittest.main()
