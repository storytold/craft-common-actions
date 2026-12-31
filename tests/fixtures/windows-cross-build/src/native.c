#include <windows.h>

/* The process that runs the program, from kernel32. */
unsigned long native_process_id(void) { return GetCurrentProcessId(); }

/* The width of the primary screen in pixels, from user32. */
int native_screen_width(void) { return GetSystemMetrics(SM_CXSCREEN); }
