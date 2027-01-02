fn main() {
    println!("cargo::rerun-if-changed=src/native.c");
    println!("cargo::rerun-if-changed=src/text.cpp");
    cc::Build::new().file("src/native.c").compile("native");
    cc::Build::new()
        .cpp(true)
        .file("src/text.cpp")
        .compile("text");
    println!("cargo::rustc-link-lib=user32");
}
