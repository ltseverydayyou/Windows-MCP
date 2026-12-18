# Windows MCP

A Windows desktop manager and MCP server with **85 tools**, a secure OpenAI tunnel connection, encrypted credential storage, and configurable permissions.

The manager uses the same dark sidebar, cards, typography, and accent styling as the Roblox MCP Bridge manager. This is a fresh GitLab project with its own history.

![Windows MCP Manager](docs/manager.png)

## Download and run

1. Download `Windows-MCP-1.1.1-win-x64.zip` from [Releases](https://gitlab.com/ltseverydayyou/Windows-MCP/-/releases).
2. Extract the complete `Windows-MCP` folder.
3. Open `WindowsMCP.exe`.
4. In **Setup**, click **Install all required** to check the bundled server and prepare the tunnel client.
5. Open **ChatGPT Tunnel**, save your tunnel ID.
6. Enter a runtime API key or import a credential if none is available, then configure the profile, run diagnostics, and start the tunnel.

The Windows package includes Python, all MCP dependencies, the desktop UI, the official checksum-verified OpenAI tunnel client, and a Microsoft-signed WebView2 bootstrapper. You do not need a separate Python installation. Internet access is needed for the tunnel and, if missing, the WebView2 runtime installation.

Requires **Windows 10 or 11, x64**. Keep the executable, `_internal`, and `server` folders together.

## What the app manages

| Tab | Controls |
| --- | --- |
| Server | Connection readiness, runtime controls, access scope, recent activity |
| Setup | Runtime preflight, tunnel installation/update, executable picker, import of an existing PC MCP setup |
| ChatGPT Tunnel | Tunnel ID, separate local profile, diagnostics, connection, local stdio config |
| Claude | One-click Claude Desktop and Claude Code setup, Ask Claude prompt box with presets and saved prompts |
| Permissions | Allowed folders, all-files option, individual capability switches, optional administrator mode |
| Tools | Searchable catalog of all 85 tools and their argument schemas |
| Logs | Bounded live output, credential redaction, diagnostic export |
| Settings | Accent color, dark/light theme, density, animations, reconnection, optional startup |

Accent changes apply throughout the UI and persist across launches. Closing the manager stops the tunnel and child processes it owns.

## Same-version updates

Exit Windows MCP and extract the complete ZIP together, including the server and both runtime folders. The manager carries its own HTML, CSS, JavaScript, icons and fonts. A SHA-256 path changes when their contents change. Settings / Clear interface cache reloads that interface without clearing the WebView2 profile, saved permissions or tunnel credentials. No WebView2 process is killed.

The local server and diagnostics can run without a hosted credential. UI Automation tools additionally require Windows UI Automation and the [Microsoft Visual C++ x64 runtime](https://aka.ms/vs/17/release/vc_redist.x64.exe). The manager can write an offline check report with `WindowsMCP.exe --check-install report.json`.

## OpenAI tunnel setup

Create a tunnel in [OpenAI Platform tunnel settings](https://platform.openai.com/settings/organization/tunnels), associated with the ChatGPT workspace where you will use it. The tunnel client authenticates with a restricted runtime credential with **Tunnels Read + Use**.

When the tunnel is ready, add a custom MCP server in ChatGPT, choose **Tunnel**, and select the same tunnel ID. Refresh the tool catalog after changes.

The app uses the official `tunnel-client init`, `doctor`, and `run` commands. Its health listener binds to a random loopback port, avoiding the common port-8080 collision. The local tunnel status UI is available from the app.

See the [official Secure MCP Tunnel documentation](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels) for workspace association, permissions, and current connection steps.

## Tunnel credentials

Existing Windows MCP credentials encrypted with Windows DPAPI are reused. In **ChatGPT Tunnel**, paste your restricted runtime key into **Runtime API key**. Choose **Save API key** or uncheck **Remember securely** and choose **Use for session**. Diagnostics and Start also apply the entered key. Leave it blank to reuse the current key. **Import tunnel credential** still accepts a UTF-8 text file. The manager can remember it encrypted with Windows DPAPI, or keep it only for the current session. You can also import the encrypted credential from an existing PC MCP setup in **Setup**. The official tunnel requires runtime authentication, but no environment variable needs to be configured manually. The source credential file is left unchanged.

The manager supplies the [official runtime credential](https://github.com/openai/tunnel-client/blob/v0.0.23/docs/configuration.md#control-plane) only to the client for hosted diagnostics and connection. The bundled client is v0.0.23. Connection status checks readiness and successful control-plane polling. Status responses, logs, stdio configuration, and diagnostic exports exclude the value.

## Windows permissions

**Administrator mode defaults to OFF.** The executable uses an `asInvoker` manifest. Administrator relaunch uses the normal Windows UAC prompt; the manager does not bypass elevation.

Filesystem access initially covers your user folder. You can add allowed folders or enable all-files access. Windows account permissions continue to apply.

Separate switches control filesystem tools, file changes, shell/program execution, desktop input, UI Automation, screenshots, clipboard, network diagnostics, Git inspection, and service control. Disabled tools reject MCP calls with a permission error. Restart the manager's tunnel to apply a changed runtime policy.

Turning off an administrator-launch preference takes effect on the next normal launch. A manager started from the desktop uses its saved credential, if available. Starting the manager at Windows sign-in and automatically starting its tunnel also default to OFF.

## Existing PC MCP setup

**Import existing setup** can copy compatible allowed folders and tunnel settings from `%LOCALAPPDATA%\OpenAI\pc-mcp`. A separate checkbox can migrate an existing encrypted credential into Windows account storage when no credential is already present. The manager uses its own profile folder and does not take ownership of another running tunnel. Stop an older connection yourself before reusing its tunnel ID here.

## Claude

Open the **Claude** tab.

- **Claude Desktop.** **Add to Claude Desktop** merges a `windows-mcp` stdio entry into `%APPDATA%\Claude\claude_desktop_config.json`, and into the Microsoft Store package's config when one is present. Other servers and settings are kept, and the previous file is saved as `claude_desktop_config.json.bak`. Invalid JSON is reported and never overwritten. Quit Claude from the tray and reopen it to load the server. **Remove** takes the entry out again.
- **Claude Code.** **Add to Claude Code** runs `claude mcp add-json --scope user windows-mcp …`. **Copy command** gives a PowerShell-ready line instead.
- **Ask Claude.** Write a prompt, or pick a preset or saved prompt, and choose a model. The app opens Claude Code in a new console window with that prompt. Arguments are passed directly to Claude Code, never through cmd.exe or PowerShell. An npm `claude.cmd` shim is resolved to `node cli.js`. Saved prompts are stored in the manager profile folder.

- **Chats.** The Claude tab lists your Claude Code sessions from `%USERPROFILE%\.claude`, including ones started in a terminal. You can open, continue, stop, rename (stored separately in the manager profile) and delete them, or reopen a session in a console with `claude --resume`. Replies stream from `claude -p --output-format stream-json`, with a model, a permission mode and an option to allow `mcp__windows-mcp` tools for each message.
- **Models.** **Check available models** sends one tiny test prompt per model and shows which ones your plan can use, along with the version each alias resolves to. The chat model picker greys out unavailable ones.

No OpenAI tunnel or credential is needed for Claude.

## Local stdio clients

Use **Other MCP clients → Copy config** in the Tunnel tab. The copied JSON contains the bundled `WindowsMcpServer.exe` command and `WINDOWS_MCP_HOME`, without the OpenAI runtime key. Local stdio operation does not need an OpenAI tunnel.

## Tool capabilities

- Files: listings, metadata, name/content search, atomic writes and patches, copying/moving, binary chunks, hashes, ZIPs, log tails, and Recycle Bin operations.
- Commands: PowerShell, direct executables, managed background jobs, incremental output, stdin, cancellation, and process inspection/control.
- Desktop: windows, monitors, coordinate-aware screenshots, mouse/keyboard, clipboard, and default file/folder opening.
- UI Automation: bounded inspection, selectors, waits, text reading, clicking, value editing, expanding/collapsing, and scrolling into view.
- Diagnostics: CPU/memory/disks, applications, services, event logs, adapters, connections, and TCP checks.
- Development and crash diagnostics: application crash and hang events, minidump metadata, loaded modules, process trees, installed toolchains, PE inspection, Authenticode verification, ZIP-compatible archive listings, and DNS lookup.
- Git: local branch/status, staged/unstaged diffs, and commit history.

Background job output uses byte offsets and bounded retained buffers. Cancelling or timing out a managed job terminates its process tree. Use `start_process` for independent GUI applications.

File edits can validate the original SHA-256 and exact replacement counts before atomic publication. Directory moves reject self/overlapping destinations. ZIP extraction validates entries before publishing a new directory. Recycle operations refuse a permanent-delete fallback when recycling is disabled.

Some OS operations require administrator rights. UI Automation depends on what the target application exposes. Screenshot window captures use the visible screen rectangle. Exact hash checks reduce conflicting edits but are not an exclusive filesystem lock.

## Build on Windows

Install Python 3.12 for development, then run:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\build-windows.ps1
```

The build installs dependencies, runs the Windows integration tests, prepares official dependency assets, builds the GUI and server executables with PyInstaller, verifies the frozen server, and creates a portable ZIP plus `SHA256SUMS.txt` in `dist`.

To work from source:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-build.txt
.\.venv\Scripts\python.exe scripts\prepare-assets.py
.\.venv\Scripts\python.exe manager_entry.py
```

Run tests:

```powershell
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -v
```

The tests exercise the MCP protocol, permission denial, process-tree cleanup, Unicode, file transfers, edits, ZIP handling, configuration validation, credential encryption/redaction, and default privilege settings. Temporary files and a temporary Git repository are used.

The GitLab build job is manual and requires a Windows runner tagged `windows`; release binaries can also be built on a local Windows PC.

## Project files

`runtime/` contains the MCP server and tool permissions. `manager/` implements the desktop backend. `assets/` contains the UI. `scripts/` builds the Windows package. `tests/` contains the Windows integration suite.

User configuration, credentials, local profiles, logs, build outputs, and dependency executables are excluded from Git. See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for UI and dependency attribution.

## Video and live visual analysis

The portable server bundles PyAV (FFmpeg). No system FFmpeg or OpenCV installation is required. The new **Video** catalog category contains:

| Tool | Example arguments |
|---|---|
| inspect_video | `{"path":"C:/Videos/demo.mp4"}` |
| get_video_frames | `{"path":"C:/Videos/demo.mp4","frame_index":0,"count":8,"frame_step":1}` |
| capture_screen_video | `{"save_path":"C:/Videos/demo.mp4","target":"foreground","duration_seconds":5,"fps":30}` |
| get_live_frames | `{"target":"foreground","count":6,"fps":10}` |
| detect_motion | `{"path":"C:/Videos/demo.mp4","sample_fps":10,"duration_seconds":5}` |
| compare_frames | `{"path_a":"C:/Videos/demo.mp4","timestamp_a":0,"timestamp_b":1}` |

Video reads respect allowed filesystem roots. Recording requires filesystem, file-write and screen-capture permissions; live bursts require screen-capture permission. Recording is explicit, bounded to 30 seconds, and silent (no audio); its destination directory must already exist. Captures use visible screen pixels: occluded, off-screen, minimized, protected or locked-desktop content is not independently captured. Requested FPS is a target, not guaranteed; recordings report observed FPS and live bursts report measured timestamps. Up to eight JPEG frames per response (3 MB combined); exact frame indices are supported for the first 3,600 frames, with timestamp seeking for longer recordings. Motion is pixel-change detection, not semantic object tracking. No continuous streaming or persistent capture session is started.
