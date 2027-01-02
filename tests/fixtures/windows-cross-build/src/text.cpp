#include <string>

/* The number of characters in `value` written in decimal, through the C++ library. */
extern "C" int text_digits(int value) { return static_cast<int>(std::to_string(value).size()); }
