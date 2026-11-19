# Windows MCP 1.0.1

Adds six native video and visual-analysis tools, increasing the runtime catalog from 70 to 76 tools.

- Inspect video files and extract timestamped or exact-index JPEG frames.
- Record visible desktop, monitor, window or region to MP4 (up to 30 seconds).
- Capture short live frame bursts directly as MCP image content.
- Detect motion and compare frames with pixel-change metrics and bounding boxes.
- Add a Video category to the manager and enforce existing filesystem, screen capture and file-write permissions.
- Bundle PyAV/FFmpeg libraries in the portable runtime, with no separate system FFmpeg installation.

## Windows verification

All four integration test cases passed against both the Python source and the compiled Windows MCP server via MCP stdio. Tests cover all six new tools, metadata and exact-index/timestamp extraction, JPEG image content, motion detection, invalid inputs, filesystem roots, and permission denial.

A real animated test window recorded 60 frames at 30 FPS over two seconds and produced 19 detected motion events. A desktop region recorded 18 frames at 15 FPS and was decoded successfully. The packaged manager reported 76 tools, ten permission controls, all seven pages rendered without overflow, and no JavaScript errors.

Recording is silent; requested FPS is not guaranteed. Live capture returns finite batches rather than a continuous video stream. Window capture uses visible screen pixels. Authenticated tunnel discovery must be refreshed after upgrading; the new server was tested locally over MCP stdio rather than replacing an active tunnel during validation.

Download the Windows x64 ZIP and verify SHA256SUMS.txt. Extract the entire folder and run WindowsMCP.exe.
