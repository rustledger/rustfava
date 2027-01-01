# rustfava Desktop App

A native desktop application wrapper for rustfava, built with
[Tauri](https://tauri.app/).

## Features

- Native file picker for .beancount files
- Recent files menu
- Cross-platform: macOS, Windows, Linux
- No Python/Node installation required (self-contained)

## Development

### Prerequisites

Enter the nix development shell (includes Rust, Bun, and Tauri dependencies):

```bash
nix develop
```

### Development Build

```bash
cd desktop
bun install
bun tauri dev
```

### Production Build

1. First, build the PyInstaller sidecar (the bundled rustfava server):

```bash
./desktop/build-sidecar.sh
```

2. Then build the Tauri app:

```bash
cd desktop
bun tauri build
```

Output locations:

- **Linux deb**: `src-tauri/target/release/bundle/deb/rustfava_*.deb`
- **Linux rpm**: `src-tauri/target/release/bundle/rpm/rustfava-*.rpm`
- **Linux AppImage**:
  `src-tauri/target/release/bundle/appimage/rustfava_*.AppImage`
- **macOS**: `src-tauri/target/release/bundle/macos/rustfava.app`
- **Windows**: `src-tauri/target/release/bundle/msi/rustfava_*.msi`

## Architecture

The app uses a "sidecar" pattern:

1. Tauri app launches and shows a file picker
1. When a file is selected, it spawns the bundled `rustfava-server` binary
1. The server runs on a random available port
1. The webview loads the rustfava web UI from localhost
1. On window close, the server process is terminated

## macOS Signing

Tauri signs the app and both sidecars with Hardened Runtime and applies the same
`src-tauri/Entitlements.plist` to all of them; it has no per-binary setting.
`rustfava-server` needs both entitlements:

- `disable-library-validation`: PyInstaller unpacks Python and its extension
  modules to a temporary directory at startup. Ad hoc signatures have no Team
  ID, so library validation would refuse to load them.
- `allow-unsigned-executable-memory`: wasmtime compiles the engine to native
  code in memory not mapped with `MAP_JIT`. Without this macOS kills the server
  on the first engine call; `allow-jit` is not enough.

## Files

- `src/index.html` - Launcher UI with file picker and recent files
- `src-tauri/src/main.rs` - Tauri app logic (spawn/kill sidecar)
- `src-tauri/tauri.conf.json` - Tauri configuration
- `src-tauri/Entitlements.plist` - macOS entitlements (see above)
- `src-tauri/binaries/` - Sidecar binaries (platform-specific)
- `build-sidecar.sh` - Script to build PyInstaller sidecar

## Cross-Platform Releases

Releases are built automatically via GitHub Actions when you push a version tag:

```bash
git tag v0.1.0
git push origin v0.1.0
```

Or trigger manually from the Actions tab → "Desktop Release" → "Run workflow".

The workflow builds for:

- **Linux**: `.deb`, `.rpm`, `.AppImage` (x86_64)
- **macOS**: `.dmg` (x86_64 Intel + ARM64 Apple Silicon)
- **Windows**: `.msi`, `.exe` installer (x86_64)

### How it works

1. **Build sidecars**: PyInstaller creates platform-specific rustfava binaries
1. **Build Tauri**: Each platform builds the Tauri app with its sidecar
1. **Release**: Artifacts are uploaded to a draft GitHub Release

### Local cross-compilation

You cannot easily cross-compile (e.g., build Windows from Linux). Each platform
must be built natively. For local testing:

- **Linux**: `nix develop && cd desktop && bun tauri build`
- **macOS**: Install Xcode, Rust, Bun, then `cd desktop && bun tauri build`
- **Windows**: Install Visual Studio Build Tools, Rust, Bun, then
  `cd desktop && bun tauri build`
