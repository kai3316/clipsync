# ClipSync 1.4.6 最终版维护说明 / Final maintenance notice

最后更新：2026-12-21（v1.4.6 发布日）
Last updated: 2026-12-21 (the release date of v1.4.6)

本文是 ClipSync 停止维护后的正式说明，中英文内容一致；如有出入以中文为准。
This is the official notice for the end of ClipSync maintenance. The Chinese and English
sections say the same thing; if they ever differ, the Chinese text is authoritative.

---

## 中文

### 1. 状态

- **1.4.6 是 ClipSync 的最后一个版本。** 自 2026-12-21 起项目停止维护：不再提供新功能、兼容性更新或安全更新，也不再有 1.4.7。
- 已安装的 1.4.6 可以继续使用：离线、局域网同步、附近聊天、文件传输、手机浏览器访问等已有功能不会因停更而失效。互联网同步依赖的中继服务、官网与下载镜像属于 best-effort，不承诺长期可用。
- 源码按现状保留。仓库默认**不 Archive**（如日后归档，以 GitHub 页面显示为准）；不再接受功能开发或兼容性适配。

### 2. 更新通道与“下载后由你点击安装”

- 更新检查仍保留在「设置 → 软件更新」中（默认每约 6 小时检查一次，可关闭）；「检查更新」本身查询 GitHub Releases。下载/安装更新时，内置 updater 按以下顺序读取更新清单：
  1. **GitHub Releases**：`https://github.com/kai3316/clipsync/releases/latest/download/latest.json`（权威源，第一优先）；
  2. **Cloudflare R2 镜像**：`https://dl.kai3316.dpdns.org/latest.json`（GitHub 不可达或读不到清单时的回退）。
  updater 遇到第一个能成功读取并解析的清单就会停止，所以把 GitHub 放在第一位，避免旧的 R2 清单挡住新版本。
- **任何来源的更新都不会在后台自动安装；安装只在用户点击后发生。** 用户点「下载并安装」表示同意由这一次点击触发下载、校验并直接安装重启（`update_install`）；如果更新处于“已就绪”状态（下载完成、或来自同一局域网已升级设备），应用只提示「新版本已就绪」，必须在**本机**点击「立即安装」（`update_install_ready`）才会安装并重启。来自对端设备的更新（`source=p2p`）永远不会自动安装：对端设备不能单方面触发本机重启，仍须本机确认。
- 安装前的校验逻辑没有放松：只有满足发布签名/摘要条件、版本更新且包形状正确时才会安装；验证失败的候选会进入 `rejected`，只有用户在明确知情后选择「仍要安装（未验证）」才会运行；macOS / Linux 上若就绪的是 `.dmg`、`.deb` 或 AppImage，应用会打开所在文件夹，由用户手动完成替换。
- 1.4.6 之后不会再有新版本。如果 GitHub 上出现比 1.4.6 更新的更新清单，那不是本项目发布的，请不要安装。

### 3. R2 镜像、域名与下载保留

- **保留安排**：GitHub Releases 上的 1.4.6 安装包、`latest.json` 与源码，以及 Cloudflare R2 上现有的 1.4.6 资产与清单，**计划原样保留**，属于 best-effort；**不承诺长期可用，也不提供 SLA**。若 `kai3316.dpdns.org` / `dl.kai3316.dpdns.org` 域名、Cloudflare 托管或 R2 失效，请以 **GitHub Releases** 为准；已升级的配对设备仍可作为更新来源（受发布签名校验）。
- **镜像流程**（`.github/workflows/mirror-r2.yml`）：
  - 由 `Tauri Desktop` 工作流成功完成、GitHub `release published` 事件或手动 `workflow_dispatch` 触发；手动触发**必须显式填写** `vX.Y.Z` 标签，不再有默认旧标签；
  - 标签通过格式白名单校验，镜像时检出**该标签自己的代码**，用该标签 `tauri.conf.json` 里的公钥校验载荷（避免轮换密钥后旧 tag 被新公钥误拒）；
  - **不得回退**：写入前先读取 R2 当前 `latest.json` 的版本。新版本 **低于** 现有版本一律拒绝，不覆盖 `latest.json` 与 `download/*`；**等于**现有版本视为同一版本的重镜像（1.4.5 重发布先例），允许刷新字节；**高于**现有版本才正常发布；
  - 镜像 run 通过全局 concurrency 串行执行，避免旧 tag 与新 tag 并发时都读到旧值、由旧 tag 最后写入造成降级；
  - 发布顺序为“先上传带版本号的载荷 → 再写 `latest.json` → 再更新 `download/` 固定别名 → 清理旧文件”，清单始终最后生效。
- **发布前核对**：1.4.6 发布时已核对 GitHub 与 R2 的 `latest.json` 版本/签名/指向，以及关键资产 SHA-256 一致，之后才宣布完成。
- **固定下载别名**：R2 上 `download/` 下的无版本别名（如 `windows-x64.exe`、`macos-arm64.dmg`）仍指向当前镜像的版本。Linux ARM64 属于尽力构建（`continue-on-error`）；若某个版本未产出 ARM64 资产，清单会省略 ARM64 键，`download/linux-arm64.*` 也可能仍是上一个版本的旧文件——请以 Releases 中带版本号的文件为准。
- 官网（`kai3316.dpdns.org` / `docs/`）是静态页面；官网若不可用，README、Releases 与本文件（GitHub 上）仍是完整信息来源。

### 4. 安全漏洞报告截止

- **2026-12-21（1.4.6 发布日）之后，不再承诺响应或修复任何漏洞报告。**
- 欢迎在 GitHub Issues 留下复现步骤与影响说明，供其他使用者参考；请勿在公开 issue 中附带真实凭据或他人隐私数据。本项目不再提供安全公告或 CVE 流程。

### 5. 安装与平台说明

#### macOS

- **最低系统版本：macOS 12（Monterey）**，Apple 芯片与 Intel 均可；该下限写在应用包的 `LSMinimumSystemVersion`（`tauri.conf.json` 的 `bundle.macOS.minimumSystemVersion = 12.0`）中。
- 仅 **ad-hoc 签名**（`bundle.macOS.signingIdentity = "-"`），**没有 Developer ID，也未经 Apple 公证（notarization）**；`codesign --verify` 能通过，但 Gatekeeper 首次启动仍会拦截。这是有意为之、未购买证书的最终状态。
- 首次启动的实际操作：
  - **macOS 15（Sequoia）及更新**：双击 ClipSync 后若被阻止，打开「系统设置 → 隐私与安全性 → 安全性」，在「已阻止使用 ClipSync」旁点「仍要打开」，输入密码确认，再点一次「仍要打开」。macOS 15 已移除 Finder 右键「打开」的绕过方式。
  - **macOS 12–14**：在 Finder 里右键点击 ClipSync，选择「打开」，再确认一次；或到「系统设置 → 隐私与安全性」点「仍要打开」。
  - 若仍提示「已损坏」或无法打开，在终端执行：`xattr -dr com.apple.quarantine /Applications/ClipSync.app`，然后重新打开。
- 首次启动会请求「本地网络」权限，用于 mDNS/Bonjour 发现（`_clipsync._tcp`）和局域网连接；必须允许，否则无法发现或连接附近设备。应用包内的本地网络用途说明为中文 + 英文双语。

#### Windows

- 安装包**没有 Authenticode 代码签名**，SmartScreen 可能显示「Windows 已保护你的电脑」：点「更多信息」→「仍要运行」。
- 下载后建议核对 SHA-256，与 Release 说明中公布的 1.4.6 安装包 SHA-256 比对（不一致就不要运行）：

  ```powershell
  Get-FileHash .\ClipSync_1.4.6_x64-setup.exe -Algorithm SHA256
  # 或
  certutil -hashfile ClipSync_1.4.6_x64-setup.exe SHA256
  ```

- 安装包通过内置 updater 的签名校验安装；未验证候选只有用户明确知情后选择「仍要安装（未验证）」才会运行。
- Windows 的 ARM64 设备没有原生包，请使用 x64 安装包（Windows 11 ARM 可运行 x64 仿真）。

#### Linux

- `.deb` 的 `Depends`：`libayatana-appindicator3-1`、`libwebkit2gtk-4.1-0`、`libgtk-3-0`、`xclip`；`Recommends`：`wl-clipboard`。
  - 旧版曾依赖 `libappindicator3-1`；该包在 Debian 13 等新发行版已移除，现改为维护中的 `libayatana-appindicator3-1`。
- **Wayland 需要 `wl-clipboard`，X11 需要 `xclip`。** 用 `apt install ./ClipSync_1.4.6_amd64.deb` 安装时，Recommends 默认会装上 `wl-clipboard`；若系统禁用了 Recommends，请执行 `sudo apt install wl-clipboard`。AppImage 不会自动安装二者，请按会话类型自行安装。
- x86_64 为正式构建；**Linux ARM64 为尽力构建（`continue-on-error`）**：若某个版本 ARM64 构建失败，安装包与更新清单中会缺少 ARM64 项，但不影响 Windows、macOS、Linux x64。下载页的 `linux-arm64.*` 固定别名只在本次构建产出 ARM64 资产时更新。
- 官网/文档里的 Linux 下载固定别名由 R2 镜像发布；GitHub Releases 里是带版本号的原始文件。

### 6. 赞助

- 项目已停止维护，**赞助不再对应持续维护、功能开发或后续更新承诺**。赞助页与入口仅保留为对作者过往工作的感谢与历史支持；原有“自愿、不构成购买软件/服务或公益捐赠、不提供退款与捐赠票据”等说明继续适用。

### 7. 支持与反馈

- Releases：<https://github.com/kai3316/clipsync/releases>
- Issues：<https://github.com/kai3316/clipsync/issues>（漏洞报告截止 2026-12-21）
- 官网：<https://kai3316.dpdns.org/>（无法访问时以 GitHub 为准）
- 安装包校验值：见 `v1.4.6` 的 Release 说明。

---

## English

### 1. Status

- **1.4.6 is the last version of ClipSync.** The project is no longer maintained as of
  2026-12-21: there will be no new features, compatibility updates or security updates,
  and there will be no 1.4.7.
- Installed copies of 1.4.6 keep working: offline use, LAN sync, nearby chat, file
  transfer and phone-browser access do not stop working because maintenance ended.
  Internet sync depends on a relay, and the website and download mirrors are best-effort
  with no long-term availability promise.
- The source stays as-is. The repository is **not archived** by default (if it is ever
  archived, the GitHub page will say so); no further feature or compatibility work is
  planned.

### 2. Update channel and "you click to install after the download"

- The update check remains in Settings → Software update (about every 6 hours by
  default; it can be turned off); the check itself queries GitHub Releases. To
  download and install an update, the built-in updater reads update manifests in
  this order:
  1. **GitHub Releases**: `https://github.com/kai3316/clipsync/releases/latest/download/latest.json`
     (the authoritative source, tried first);
  2. **Cloudflare R2 mirror**: `https://dl.kai3316.dpdns.org/latest.json` (fallback when
     GitHub is unreachable or returns no readable manifest).
  The updater stops at the first manifest it can read and parse, which is why GitHub is
  first: an older manifest on R2 can no longer hide a newer release.
- **No update is installed in the background, whatever its source; an install only
  happens after the user clicks.** Clicking "Download and install" consents to that
  click downloading, verifying and installing in one go (`update_install`). When an
  update is in the ready state (a finished download, or one sent by an already-updated
  device on the LAN), the app only says the new version is ready and it is installed and
  restarted only when you click "Install now" (`update_install_ready`) on **this**
  machine. An update from a peer (`source=p2p`) is never installed on its own: a peer
  cannot restart this machine; local confirmation is required.
- Verification is unchanged: an archive is installed only when it meets the release
  signature/digest requirements, is newer, and has the right shape. A candidate that
  fails verification becomes `rejected`; only an explicit "Install anyway (unverified)"
  after the warning runs it. On macOS / Linux, when the ready file is a `.dmg`, `.deb` or
  AppImage, the app opens its folder and you finish the replacement by hand.
- There will be no release after 1.4.6. If a manifest newer than 1.4.6 ever appears on
  GitHub, it was not published by this project; do not install it.

### 3. R2 mirror, domains and download retention

- **Retention**: the 1.4.6 installers, `latest.json` and source on GitHub Releases, and
  the existing 1.4.6 assets and manifest on Cloudflare R2, are planned to stay as they
  are — best-effort, with **no long-term availability guarantee and no SLA**. If the
  `kai3316.dpdns.org` / `dl.kai3316.dpdns.org` domains, Cloudflare hosting or R2 stop
  working, **GitHub Releases is authoritative**; an already-updated paired device remains
  a valid update source (subject to release signature verification).
- **Mirror workflow** (`.github/workflows/mirror-r2.yml`):
  - runs after a successful `Tauri Desktop` workflow, on GitHub `release published`, or
    by manual `workflow_dispatch`; a manual run **must name** the `vX.Y.Z` tag (there is
    no default old tag any more);
  - the tag is format-checked, the job checks out **the tag being mirrored**, and
    verifies payloads with the updater pubkey in that tag's `tauri.conf.json` (so a key
    rotation cannot make an old tag fail verification);
  - **no downgrade**: before writing, the job reads the version of the manifest R2
    currently serves. A version **lower** than the current one is refused and never
    overwrites `latest.json` or `download/*`; an **equal** version is a re-mirror of the
    same release (the 1.4.5 re-publish needed one) and may refresh its bytes; a **higher**
    version is published normally;
  - mirror runs are serialised by one global concurrency group, so an old tag and a new
    tag cannot both read the old value and let the old tag finish last;
  - order: upload the versioned payloads first, write `latest.json` last, then refresh
    the stable `download/` aliases and prune files from the previous release.
- **Checked before release**: when 1.4.6 was published, the GitHub and R2 `latest.json`
  version/signatures/targets and the key asset SHA-256 digests were confirmed to match
  before the release was announced.
- **Stable download aliases**: the versionless names under R2 `download/` (for example
  `windows-x64.exe`, `macos-arm64.dmg`) follow the mirrored release. The Linux ARM64 leg
  is best-effort (`continue-on-error`); if a release has no ARM64 artifacts, the manifest
  omits the ARM64 keys and `download/linux-arm64.*` may still hold the previous release's
  files — prefer the versioned files on Releases.
- The website (`kai3316.dpdns.org` / `docs/`) is static; if it is unavailable, the
  README, Releases and this notice on GitHub remain the full record.

### 4. Security report cutoff

- **After 2026-12-21 (the release date of 1.4.6), no response or fix is promised for any
  security report.**
- You are welcome to leave reproduction steps and impact details in GitHub Issues for
  other users; do not include real credentials or other people's private data. There is
  no security advisory or CVE process any more.

### 5. Installation and platforms

#### macOS

- **Minimum: macOS 12 (Monterey)**, both Apple silicon and Intel; this is declared as the
  bundle's `LSMinimumSystemVersion` (`bundle.macOS.minimumSystemVersion = 12.0` in
  `tauri.conf.json`).
- **Ad-hoc signature only** (`bundle.macOS.signingIdentity = "-"`), **no Developer ID and
  no Apple notarization**. `codesign --verify` passes, but Gatekeeper still blocks the
  first launch. This is the intended final state; no certificate was purchased.
- First launch:
  - **macOS 15 (Sequoia) and later**: if double-clicking ClipSync is blocked, open System
    Settings → Privacy & Security → Security, click "Open Anyway" next to the blocked
    ClipSync, enter your password and click "Open Anyway" again. macOS 15 removed the
    Finder right-click → Open bypass.
  - **macOS 12–14**: right-click ClipSync in Finder, choose Open and confirm; or use
    System Settings → Privacy & Security → "Open Anyway".
  - If it still says the app is damaged or will not open, run
    `xattr -dr com.apple.quarantine /Applications/ClipSync.app` in Terminal and reopen it.
- On first launch macOS asks for Local Network access for mDNS/Bonjour discovery
  (`_clipsync._tcp`) and LAN connections; it must be allowed or nearby devices cannot be
  found or reached. The bundle's local-network usage description is bilingual
  (Chinese + English).

#### Windows

- The installer has **no Authenticode signature**, so SmartScreen may say "Windows
  protected your PC": click More info → Run anyway.
- After downloading, check the SHA-256 against the 1.4.6 installer digest published in
  the release notes (do not run it if they differ):

  ```powershell
  Get-FileHash .\ClipSync_1.4.6_x64-setup.exe -Algorithm SHA256
  # or
  certutil -hashfile ClipSync_1.4.6_x64-setup.exe SHA256
  ```

- Updates are installed through the built-in updater's signature check; an unverified
  candidate runs only after the user explicitly chooses "Install anyway (unverified)".
- There is no native Windows ARM64 package; use the x64 installer (Windows 11 on ARM runs
  x64 through emulation).

#### Linux

- `.deb` `Depends`: `libayatana-appindicator3-1`, `libwebkit2gtk-4.1-0`,
  `libgtk-3-0`, `xclip`; `Recommends`: `wl-clipboard`.
  - Older releases depended on `libappindicator3-1`, which Debian 13 and similar removed;
    the maintained `libayatana-appindicator3-1` is used now.
- **Wayland needs `wl-clipboard`; X11 needs `xclip`.** Installing with
  `apt install ./ClipSync_1.4.6_amd64.deb` pulls `wl-clipboard` in through Recommends by
  default; if Recommends are disabled, run `sudo apt install wl-clipboard`. The AppImage
  installs neither, so install the one your session needs.
- x86_64 is a full release build; **Linux ARM64 is best-effort (`continue-on-error`)**:
  if ARM64 fails for a release, its installers and manifest keys are absent without
  affecting Windows, macOS or Linux x64. The `linux-arm64.*` stable aliases on the
  download page only update when ARM64 assets were produced for that release.
- Linux stable download aliases are published by the R2 mirror; GitHub Releases carries
  the original versioned files.

### 6. Sponsorship

- The project is no longer maintained, and **sponsorship no longer stands for continued
  maintenance, feature work or updates**. The sponsor page remains only as a thank-you
  for the author's past work. The original terms still apply: sponsorship is voluntary,
  is not a purchase of software or a service and not a charitable donation, and no
  refunds or receipts are provided.

### 7. Support and feedback

- Releases: <https://github.com/kai3316/clipsync/releases>
- Issues: <https://github.com/kai3316/clipsync/issues> (security reports close on
  2026-12-21)
- Website: <https://kai3316.dpdns.org/> (use GitHub if it is unavailable)
- Installer checksums: see the `v1.4.6` release notes.
