# Third-party notices

The dashboard styling in `assets/dashboard.css` is reused from the user's Roblox MCP Bridge manager and its upstream dashboard design. This is a fresh project with its own Git history. The following upstream license applies to that styling.

+Copyright 2026 upio

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated documentation files (the “Software”), to deal in the Software without restriction, including without limitation the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit persons to whom the Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED “AS IS”, WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

Python runtime dependencies retain their own licenses. The portable package includes dependency license information produced by the build tools. Geist and Geist Mono font license text is included alongside the bundled fonts. OpenAI tunnel-client is a separate official download and retains its upstream license.

Video support bundles PyAV 16.1.0 and its wheel's FFmpeg libraries. PyAV source is BSD-3-Clause; its bundled FFmpeg 8.0.1 and third-party codecs retain their own licenses. The wheel license files are included in the packaged server. Corresponding upstream source and build recipes: https://github.com/PyAV-Org/PyAV/tree/v16.1.0 ; https://github.com/PyAV-Org/pyav-ffmpeg/tree/8.0.1-3 ; https://ffmpeg.org/releases/ffmpeg-8.0.1.tar.xz . Bundled FFmpeg is dynamically linked; its libraries may be replaced by compatible builds. See the bundled FFmpeg license notices.
