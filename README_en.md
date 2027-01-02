<p align="center">
  <a href="README_en.md">English</a> &nbsp;|&nbsp;
  <a href="README.md">中文</a>
</p>

<p align="center">
  <img src="assets/icon.svg" alt="ClipSync" width="96" height="96">
</p>

<h1 align="center">ClipSync</h1>

<p align="center">
  Copy on this computer. Paste on the other one.<br>
  Text, pictures and files, with a phone that only needs a browser.
</p>

<p align="center">
  <a href="https://github.com/kai3316/clipsync/releases"><img src="https://img.shields.io/github/v/release/kai3316/clipsync?color=087c6b" alt="Release"></a>
  <a href="https://kai3316.dpdns.org/"><img src="https://img.shields.io/badge/website-kai3316.dpdns.org-087c6b" alt="Website"></a>
  <img src="https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey" alt="Platforms">
</p>

<p align="center">
  <img src="docs/assets/en-overview.png" alt="The ClipSync overview" width="820">
</p>

---

## What it is

ClipSync lets you copy and paste naturally between computers: copy on one, paste on another. Text, pictures, links and files all work.

Once installed, computers on the same Wi-Fi find each other automatically. When they are on different networks, turn on internet sync and keep going. Your phone does not need an app: open the QR code in a browser and use the same clipboard.

There is no account to create. It fits when you want to:

- move content between a desktop and a laptop;
- continue the same clipboard at home and at the office;
- send a file to another computer without a cloud-drive detour;
- grab something from your computer on your phone, or send a file back;
- keep replies, addresses and code snippets handy.

The first time two devices connect, both show the same 8-digit number. Check that they match and confirm; after that ClipSync reconnects on its own.

## What makes it different

- **Cross-network sync**: works beyond one Wi-Fi. Devices connect directly on the LAN, and across networks content is end-to-end encrypted and relayed; office, home and a phone hotspot all stay on the same clipboard.
- **Multi-platform**: Windows, macOS and Linux desktop apps sync with each other. A phone needs no app: scan a QR code and use it from the browser.
- **AI config sync**: built-in profiles for Claude Code, Codex, Cursor, Gemini CLI, Windsurf and Continue. Compare configuration across devices, then overwrite, keep a copy or merge.
- **File and folder transfer**: drop files or folders on the window to send them. Folders are packed automatically and unpacked on paste at the receiver. When both computers are paired and directly connected on the same LAN, the **latest batch** of files you copy is fetched automatically onto the other computer and placed on its clipboard, ready for `Ctrl+V` / `Cmd+V`; across networks files are still fetched on demand. The limit is 15 GiB per file and per batch.
- **Paste panel**: press `Ctrl+Shift+V`, type to search, pick with the arrow keys and press Enter to paste into the active app. Plain text, images, files and favorites are all supported.
- **One clipboard**: text, pictures, links, HTML and files all sync; history is searchable, filterable and pinnable, and copying back and forth between two machines does not duplicate entries.

<p align="center">
  <img src="docs/assets/en-devices.png" alt="Devices: LAN devices, pairing state, manual connection and per-direction switches" width="49%">
  <img src="docs/assets/en-transfers.png" alt="File transfer: progress, history and target devices" width="49%">
</p>
<p align="center">
  <img src="docs/assets/en-chat.png" alt="Nearby chat: session list and messages" width="49%">
  <img src="docs/assets/en-settings.png" alt="Settings: section rail and keyboard shortcuts" width="49%">
</p>

## Download

Get the 1.4.10 installer for your system from [Releases](https://github.com/kai3316/clipsync/releases/latest):

| System | Installer |
|---|---|
| Windows 10 / 11 (64-bit) | `ClipSync_1.4.10_x64-setup.exe` |
| macOS 12+ (Apple silicon) | `ClipSync_1.4.10_aarch64.dmg` |
| macOS 12+ (Intel) | `ClipSync_1.4.10_x64.dmg` |
| Linux (x86_64) | `ClipSync_1.4.10_amd64.deb` or `.AppImage` |
| Linux (ARM64, best-effort build) | `ClipSync_1.4.10_arm64.deb` or `ClipSync_1.4.10_aarch64.AppImage` |

Download, install and open. **macOS 12 (Monterey) or later is required**; use the Apple silicon or Intel DMG above for your Mac. The app is only ad-hoc signed, uses no Developer ID and is not notarized by Apple, so Gatekeeper blocks the first launch:

- **macOS 15 (Sequoia) and later**: if double-clicking is blocked, open System Settings → Privacy & Security → Security, click "Open Anyway", enter your password and confirm. macOS 15 removed the Finder right-click → Open bypass.
- **macOS 12–14**: right-click ClipSync in Finder, choose Open and confirm.
- If it still says the app is damaged or will not open, run `xattr -dr com.apple.quarantine /Applications/ClipSync.app` in Terminal and open it again.
- On first launch macOS asks for Local Network access (used to find nearby devices); allow it.

**Windows**: the installer has no Authenticode signature, so SmartScreen may say "Windows protected your PC": click More info → Run anyway. After downloading, check the SHA-256 against the value published in the release notes (do not run it if they differ):

```powershell
Get-FileHash .\ClipSync_1.4.10_x64-setup.exe -Algorithm SHA256
# or
certutil -hashfile ClipSync_1.4.10_x64-setup.exe SHA256
```

**Linux**: the `.deb` depends on `libayatana-appindicator3-1`, `libwebkit2gtk-4.1-0`, `libgtk-3-0` and `xclip`, and recommends `wl-clipboard` (apt installs Recommends by default). With the AppImage, make sure `xclip` (X11) or `wl-clipboard` (Wayland) is installed yourself.

A Cloudflare R2 mirror is also available (the same 1.4.10 bytes as GitHub Releases, checked before publication; use Releases if the mirror is unavailable): [Windows](https://dl.kai3316.dpdns.org/download/windows-x64.exe) · [macOS Apple silicon](https://dl.kai3316.dpdns.org/download/macos-arm64.dmg) · [macOS Intel](https://dl.kai3316.dpdns.org/download/macos-x64.dmg) · [Linux x86_64](https://dl.kai3316.dpdns.org/download/linux-x64.AppImage) · [Linux ARM64](https://dl.kai3316.dpdns.org/download/linux-arm64.AppImage)

## First time

1. Install ClipSync on both devices.
2. Join the same Wi-Fi, open ClipSync and follow the on-screen prompt; both devices show the same 8-digit number.
3. Copy on one computer and paste on the other.

If the computers are on different networks, turn on internet sync on both and follow the prompt to connect.

## What it does

### Clipboard

Copy text, pictures, links or files and paste them on another computer. Search and filter the history, pin it, save it as a favourite or delete it. Copying back and forth between two machines does not create duplicates.

Press `Ctrl+Shift+V` for the **paste panel**: type to search, pick with ↑/↓, press Enter to paste straight into the current app, `Shift+Enter` pastes plain text, `Esc` closes. Global hotkeys are on by default; to paste the Nth recent clip with one key, bind `paste_1…9` in Settings → Global hotkeys (they are unbound by default so Ctrl+1…9 keep switching tabs in your browser and editor). Turn off auto-paste in Settings → Paste & Recording if you only want the clipboard filled.

A clipped long text in the history page shows a short summary on hover; double-click the row or press "Read in full" to open a roomy reader dialog with its own scrollbar, selectable text and one-click full copy, closed with `Esc`. Single-click copy and image/file previews are unchanged.

Settings → Paste & Recording also lets you: skip clips marked "do not record" by password managers (1Password, Bitwarden, …); exclude source applications by substring; skip whatever was already on the clipboard at launch; and cap a single non-file clip (8 MB by default). History can be imported and exported as JSON/CSV/Markdown.

Settings → Sync → Content types turns the sending of Text / Links / HTML / Rich text / Images / Files on or off individually: a disabled type stays in the local history untouched, it is just not sent to other devices, and receiving is unaffected.

### Keyboard shortcuts

Defaults: `Ctrl+Shift+V` paste panel, `Ctrl+Alt+V` copy the latest clip as plain text, `Ctrl+Shift+Space` show the main window, `Ctrl+Shift+M` pause/resume sync; `Ctrl+1`…`Ctrl+9` are unbound by default and can be bound in Settings → Global hotkeys. macOS uses `Cmd` where Windows/Linux use `Ctrl`, and every chord is rebindable.

### Library

Keep the things you reuse in one place: groups, editing, ordering and Markdown export. Picture favourites show a thumbnail, and right-click gives edit, copy and delete.

### File transfer

Drop files or folders on the window, choose a computer and send. No cloud drive, and computers on the same network do not need to be connected first.

**Natural copy and paste (direct LAN only)**: copy files or folders on one paired computer and the other paired computer on the same LAN fetches the **latest batch** automatically and puts it on its system clipboard. Progress appears in a small always-on-top panel in the top-right corner, which disappears when the transfer finishes; then just press `Ctrl+V` / `Cmd+V`. A newer copy or a local copy replaces the old automatic fetch; a failure or size refusal shows no prompt and the original file row can still be fetched manually. Sync over the internet/relay stays on demand and never auto-downloads. You can turn automatic fetching off in Settings → Files → “Retention and automatic fetch”.

Manual paste/download is still on demand from the paste panel or history and can be cancelled. The limit is 15 GiB per file and per batch by default, adjustable in Settings → Files (protocol ceiling about 21.9 GiB); manual fetches above the confirmation threshold (512 MB by default) ask first, and relay fetches over the internet are capped at 50 MB by default. When a fetch completes the file lands in the receive folder and is copied to the clipboard.

Files ClipSync downloaded into its own receive folder are kept for 7 days by default, with a 40 GB cache cap — both adjustable in Settings → Files → “Retention and automatic fetch” (0 means never auto-clean / no cap). Auto-fetched files that are replaced by a newer copy are cleaned 24 hours after being replaced (only the cached copy in the receive folder; whether you already pasted it is not detectable, and files you pasted or saved elsewhere are unaffected). Cleanup only removes files ClipSync itself downloaded and recorded; your own files are never touched, and temporary files left by failed or cancelled transfers are cleaned up too. To keep a downloaded file long-term, move it out of ClipSync's receive folder (or set the retention days to 0 to turn automatic cleanup off).

### Nearby chat

Computers on the same Wi-Fi can chat and send files without adding each other first. You can make every message require confirmation in Settings.

### Phone

Show the QR code on the computer and open it in the phone's browser. Read history, grab a clip, upload or download files, and add it to the home screen for one-tap access.

### Different networks

Turn on internet sync to keep the same clipboard at home and at the office. Content travels encrypted between the devices.

### AI configuration

Built-in profiles for Claude Code, Codex, Cursor, Gemini CLI, Windsurf and Continue. Compare the local and remote configuration, then overwrite, copy alongside or merge.

### Look and language

Choose Simplified Chinese, Traditional Chinese or English, and a theme that follows the system or picks light, dark, sepia, midnight or high contrast.

## Privacy

- On the same Wi-Fi, content moves directly between your devices;
- on different networks it is encrypted before a relay forwards it;
- the first time you connect, check the 8-digit number; if the other device changes later, you are asked to confirm;
- you can set a password for local data in Settings;
- content a password manager marks as "do not record" is never captured or synced;
- card numbers, ID numbers, phone numbers and passwords can be replaced with `[FILTERED]` before sending.

## Updates

ClipSync checks for updates in Settings → Software update (it queries GitHub Releases). To download and install an update, the built-in updater reads the GitHub Releases `latest.json` first and falls back to the Cloudflare R2 mirror (`dl.kai3316.dpdns.org`) when GitHub cannot be read. If another computer on the same network has already updated, it can fetch the update from that device too (a peer's copy is still checked against the release signature).

**No update is ever installed in the background, whatever its source; an install only happens after you click.** Clicking "Download and install" is your consent for that one click to download, verify and install right away. When an update is already in the ready state — for example one sent by a device on the same LAN, or one fetched with "Download update" — the app only says the new version is ready, and nothing is installed or restarted until you click "Install now" on this machine; a peer-sent update is never installed on its own. On macOS / Linux, when the ready file is a `.dmg`, `.deb` or AppImage, the app opens its folder and you finish the replacement by hand.

## FAQ

<details>
<summary>Do both computers need to be on the same Wi-Fi?</summary>
<p>No. It is easiest on the same Wi-Fi; on different networks, turn on internet sync and keep going.</p>
</details>

<details>
<summary>Why does Ctrl+1 do nothing?</summary>
<p>Since 1.3 the paste panel is on Ctrl+Shift+V (Cmd+Shift+V on macOS), but `Ctrl+1`…`Ctrl+9` are deliberately unbound: those chords switch tabs in browsers, editors and terminals. To paste the Nth recent clip with one key, bind it in Settings → Global hotkeys; whether it also pastes into the focused app is decided by "Paste into the current app" in Settings → Paste & Recording.</p>
</details>

<details>
<summary>How do I use the paste panel?</summary>
<p>Press Ctrl+Shift+V (rebindable in Settings → Global hotkeys), type to search, pick with ↑/↓ and press Enter to paste; Shift+Enter pastes plain text, Esc or a click elsewhere closes it.</p>
</details>

<details>
<summary>Why does a file copied on the other computer take a moment to paste here?</summary>
<p>When both computers are paired and directly connected on the same LAN, the latest batch is fetched automatically after the copy and is ready to paste; sync over the internet/relay still fetches on demand. Manual fetches above the threshold (512 MB by default) ask first, and the limit of 15 GiB per file and per batch is adjustable in Settings → Files. Once fetched, the file is saved in the receive folder and copied to the clipboard, so the next paste is instant. Downloaded files are kept for 7 days by default with a 40 GB cache cap, adjustable in Settings → Files → “Retention and automatic fetch”; you can also turn automatic fetching off there. Only files ClipSync itself downloaded are cleaned.</p>
</details>

<details>
<summary>Do I need an account?</summary>
<p>No. Install ClipSync and follow the on-screen prompt to connect the devices.</p>
</details>

<details>
<summary>Do I need an app on my phone?</summary>
<p>No. Show the QR code on the computer and open it in the phone's browser. You can add it to the home screen.</p>
</details>

<details>
<summary>Can Windows and Mac sync with each other?</summary>
<p>Yes. Windows, macOS and Linux computers can connect to one another, sync the clipboard and send files.</p>
</details>

<details>
<summary>Does it keep running when I close the window?</summary>
<p>Yes. Closing the window puts ClipSync in the tray and sync continues. Use Quit in the tray menu to exit for real.</p>
</details>

<details>
<summary>Do I need to install anything else first?</summary>
<p>No. Download the installer for your system, install it and open the app.</p>
</details>

<details>
<summary>How do I clear the history?</summary>
<p>The Security section in Settings can clear all history and limit how much is kept. Saved favourites are not cleared.</p>
</details>

<details>
<summary>macOS says the app cannot be verified. What should I do?</summary>
<p>ClipSync is only ad-hoc signed and is not notarized by Apple, so Gatekeeper blocks the first launch. <b>macOS 15 (Sequoia) and later</b>: open System Settings → Privacy &amp; Security → Security, click "Open Anyway" next to the blocked ClipSync, enter your password and click "Open Anyway" again; macOS 15 removed the Finder right-click → Open bypass. <b>macOS 12–14</b>: right-click ClipSync in Finder, choose Open and confirm. If it still says the app is damaged, run <code>xattr -dr com.apple.quarantine /Applications/ClipSync.app</code> in Terminal and open it again. macOS 12 (Monterey) or later is required.</p>
</details>

<details>
<summary>Clipboard does not work on Linux?</summary>
<p>X11 sessions need <code>xclip</code>; Wayland sessions need <code>wl-clipboard</code>. With the <code>.deb</code>, Depends installs <code>xclip</code> and Recommends installs <code>wl-clipboard</code>; if apt is configured without Recommends, or clipboard access still fails on Wayland, run <code>sudo apt install wl-clipboard</code>. The <code>.AppImage</code> installs neither, so install the one your session needs.</p>
</details>

<details>
<summary>Windows says "Windows protected your PC" — or how do I check the installer?</summary>
<p>The Windows installer has no Authenticode signature, which is why SmartScreen shows "Windows protected your PC": click More info → Run anyway. Before running it, check the SHA-256 in PowerShell with <code>Get-FileHash .\ClipSync_1.4.10_x64-setup.exe -Algorithm SHA256</code> (or <code>certutil -hashfile ClipSync_1.4.10_x64-setup.exe SHA256</code>) and compare it with the value in the release notes; do not run the file if they differ.</p>
</details>

<details>
<summary>Is ClipSync free?</summary>
<p>It is free for personal and other noncommercial use. Commercial use in a company, paid product or hosted service needs a commercial license first.</p>
</details>

## Links

- [Releases](https://github.com/kai3316/clipsync/releases): the 1.4.10 installers and update manifest (authoritative download source)
- [Issues](https://github.com/kai3316/clipsync/issues): bug reports and security reports
- [Website](https://kai3316.dpdns.org/index_en.html): screenshots and a fuller introduction (fall back to GitHub if the domain stops working)
- [Downloads](https://kai3316.dpdns.org/index_en.html#download): Windows / macOS / Linux installers (Cloudflare R2 mirror)
- [Support](https://kai3316.dpdns.org/sponsor/?lang=en): voluntary sponsorship that supports continued development and maintenance

## Development

For running from source, see `scripts/build-tauri.ps1`, `Start-ClipSync.bat`, `scripts/tauri.mjs` and `.github/workflows/` (the cross-platform release steps in `.github/workflows/desktop.yml` are authoritative). You do not need any of that to use ClipSync.

## License

[PolyForm Noncommercial License 1.0.0](LICENSE). Personal and other noncommercial use is free. Commercial use — including internal business use, paid products, client projects or hosting — requires a [commercial license](COMMERCIAL-LICENSE.md).
