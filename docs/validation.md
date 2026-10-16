# Windows validation

Validated on Windows 11 x64 with Python 3.12.10.

- 38 integration tests passed, including real MCP calls, filesystem operations, permission denial, background jobs, DPAPI key storage, and official tunnel profile generation.
- The packaged server exposes exactly 70 tools and reports version 1.0.0.
- The packaged server completed a Unicode background command through MCP and cleaned up the managed job.
- The packaged desktop app connected to its bridge; all seven pages rendered without horizontal overflow or JavaScript errors.
- Ten permission controls were present; administrator mode was OFF.
- The executable manifest requests asInvoker; the test process was not elevated.
- The portable archive contains no saved API keys, encrypted credential blobs, user profiles, or manager settings.
- JavaScript and PowerShell build scripts passed syntax checks.
- A live authenticated tunnel was not started during release verification.

## Bundled runtime checks

- mcp: 2.3.0
- psutil: 7.2.2
- Pillow: 12.3.0
- pywinauto: 0.6.9
- pywin32: 312

Portable archive SHA-256: 74a46c2ae7e3c3c0c6894141eee67a7e53ad31d87a748999e99ec304b5529c58
