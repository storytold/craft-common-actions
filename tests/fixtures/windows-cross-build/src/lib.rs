//! Compiled for Windows on Linux and run on Windows by `test-windows-cross-build.yml`.
//! This crate and its C and C++ files were written for that test.

use std::ffi::{c_int, c_ulong};

extern "C" {
    fn native_process_id() -> c_ulong;
    fn native_screen_width() -> c_int;
    fn text_digits(value: c_int) -> c_int;
}

/// The id of this process, read in C.
pub fn process_id() -> u32 {
    // SAFETY: the function takes no arguments and only reads the id.
    unsafe { native_process_id() }
}

/// The width of the primary screen in pixels, read in C.
pub fn screen_width() -> i32 {
    // SAFETY: the function takes no arguments and only reads a system metric.
    unsafe { native_screen_width() }
}

/// The length of `value` in decimal, counted in C++.
pub fn digits(value: i32) -> i32 {
    // SAFETY: the function takes any integer.
    unsafe { text_digits(value) }
}

#[cfg(test)]
mod tests {
    #[test]
    fn c_code_calls_windows() {
        assert_eq!(super::process_id(), std::process::id());
        assert!(super::screen_width() > 0);
    }

    #[test]
    fn cpp_code_uses_its_library() {
        assert_eq!(super::digits(-120), 4);
    }
}
