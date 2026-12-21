<p align="center">
  <a href="README_en.md">English</a> &nbsp;|&nbsp;
  <a href="README.md">中文</a>
</p>

<p align="center">
  <img src="assets/icon.svg" alt="ClipSync" width="96" height="96">
</p>

<h1 align="center">ClipSync</h1>

<p align="center">
  在这台电脑复制，到那台电脑粘贴。<br>
  文字、图片、文件都能传，手机扫码就能接着用。
</p>

<p align="center">
  <a href="https://github.com/kai3316/clipsync/releases"><img src="https://img.shields.io/github/v/release/kai3316/clipsync?color=087c6b" alt="Release"></a>
  <a href="https://kai3316.dpdns.org/"><img src="https://img.shields.io/badge/website-kai3316.dpdns.org-087c6b" alt="Website"></a>
  <img src="https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey" alt="Platforms">
</p>

<p align="center">
  <img src="docs/assets/zh-overview.png" alt="ClipSync 概览页" width="820">
</p>

---

> **最终版 1.4.6 · 已停止维护（2026-12-21）**
>
> 1.4.6 是 ClipSync 的最后一个版本，2026-12-21 起项目停止维护：**不再提供新功能、兼容性更新或安全更新**。漏洞报告在 2026-12-21 之后不再承诺响应或修复；欢迎在 [Issues](https://github.com/kai3316/clipsync/issues) 留下复现步骤供其他使用者参考。现有 1.4.6 安装包、更新清单与源码按现状保留，GitHub Releases 与 Cloudflare R2 镜像均为 best-effort、不承诺长期可用或 SLA；若 `kai3316.dpdns.org` / `dl.kai3316.dpdns.org` 域名或 R2 失效，请以 [GitHub Releases](https://github.com/kai3316/clipsync/releases) 为准。已安装的版本可继续离线、局域网和互联网同步使用。赞助入口仅保留为感谢与历史支持，不再对应持续维护或后续更新。详见[最终维护说明](docs/FINAL-MAINTENANCE.md)。

## 这是什么

ClipSync 让你在几台电脑之间自然地复制粘贴：一边复制，另一边直接粘贴。文字、图片、链接和文件都可以。

装好之后，同一个 Wi-Fi 下的电脑会自动找到对方。两台电脑不在同一个网络时，打开「互联网同步」也能继续用。手机不用装 App，用浏览器扫一下二维码就能查看和取用电脑上的内容。

不用注册账号。适合这些场景：

- 台式机和笔记本之间搬内容；
- 在公司和家里继续同一份剪贴板；
- 临时把文件从一台电脑送到另一台；
- 在手机上取电脑里的内容，或者把手机文件传回电脑；
- 保存常用回复、地址、代码片段，随时再复制出来。

第一次连接时，两台设备会显示同一个 8 位数字；确认一致后就能开始同步。以后打开 ClipSync 会自动连上。

## 核心能力

- **跨网同步**：不在同一网络也能用。局域网内直接连接，跨网络时内容端到端加密后经中继转发；公司、家里、手机热点都能接上。
- **多平台**：Windows、macOS、Linux 桌面端互相同步；手机不用装 App，浏览器扫码就能用。
- **AI 配置同步**：内置 Claude Code、Codex、Cursor、Gemini CLI、Windsurf、Continue 等工具的配置管理，可跨设备对比，选择覆盖、另存或合并。
- **文件与文件夹传输**：文件、文件夹拖进窗口就能发送；发送端自动打包，接收端粘贴时解压成文件夹。大文件按需取回，不提前占磁盘。
- **粘贴面板**：`Ctrl+Shift+V` 呼出，输入即搜索，方向键选择，回车直接粘到当前应用；支持纯文本、图片、文件和收藏。
- **一块剪贴板**：文字、图片、链接、HTML、文件都能同步；历史可搜索、筛选、收藏，来回复制不会重复。

<p align="center">
  <img src="docs/assets/zh-devices.png" alt="设备页：局域网设备、配对状态、手动连接和发送/接收开关" width="49%">
  <img src="docs/assets/zh-transfers.png" alt="文件传输：进度、历史和目标设备" width="49%">
</p>
<p align="center">
  <img src="docs/assets/zh-chat.png" alt="附近聊天：会话列表与消息" width="49%">
  <img src="docs/assets/zh-settings.png" alt="设置页：分组导航和快捷键" width="49%">
</p>

## 下载

到 [Releases](https://github.com/kai3316/clipsync/releases/latest) 下载 1.4.6（最终版）对应系统的安装包：

| 系统 | 安装包 |
|---|---|
| Windows 10 / 11（64 位） | `ClipSync_1.4.6_x64-setup.exe` |
| macOS 12+（Apple 芯片） | `ClipSync_1.4.6_aarch64.dmg` |
| macOS 12+（Intel 芯片） | `ClipSync_1.4.6_x64.dmg` |
| Linux（x86_64） | `ClipSync_1.4.6_amd64.deb` 或 `.AppImage` |
| Linux（ARM64，尽力构建） | `ClipSync_1.4.6_arm64.deb` 或 `ClipSync_1.4.6_aarch64.AppImage` |

下载安装后打开就能用。**macOS 最低支持 macOS 12（Monterey）**，Apple 芯片与 Intel 对应上表两个安装包。应用只做了 ad-hoc 签名、未使用 Developer ID，也未经 Apple 公证，所以首次启动会被 Gatekeeper 拦下：

- **macOS 15（Sequoia）及更新**：双击后若提示无法验证，打开「系统设置 → 隐私与安全性 → 安全性」，点「仍要打开」并输入密码确认；macOS 15 已移除 Finder 右键「打开」的绕过方式。
- **macOS 12–14**：在 Finder 里右键点击 ClipSync，选择「打开」，再确认一次。
- 如果仍提示「已损坏」或无法打开，在终端执行 `xattr -dr com.apple.quarantine /Applications/ClipSync.app`，然后重新打开。
- 首次启动会请求「本地网络」权限（用于发现并连接附近设备），请选择允许。

**Windows** 安装包没有 Authenticode 代码签名，SmartScreen 可能提示「Windows 已保护你的电脑」：点「更多信息」→「仍要运行」。下载后建议核对 SHA-256，与 Release 说明中公布的值比对（不一致就不要运行）：

```powershell
Get-FileHash .\ClipSync_1.4.6_x64-setup.exe -Algorithm SHA256
# 或
certutil -hashfile ClipSync_1.4.6_x64-setup.exe SHA256
```

**Linux**：`.deb` 依赖 `libayatana-appindicator3-1`、`libwebkit2gtk-4.1-0`、`libgtk-3-0`、`xclip`，并推荐（Recommends）安装 `wl-clipboard`（apt 默认会安装）；使用 AppImage 时请自行确保已安装 `xclip`（X11）或 `wl-clipboard`（Wayland）。

也可以从 Cloudflare R2 镜像下载（与 GitHub Releases 是同一份 1.4.6 字节，发布前已核对；镜像不可用时请用 Releases）：[Windows](https://dl.kai3316.dpdns.org/download/windows-x64.exe) · [macOS Apple 芯片](https://dl.kai3316.dpdns.org/download/macos-arm64.dmg) · [macOS Intel](https://dl.kai3316.dpdns.org/download/macos-x64.dmg) · [Linux x86_64](https://dl.kai3316.dpdns.org/download/linux-x64.AppImage) · [Linux ARM64](https://dl.kai3316.dpdns.org/download/linux-arm64.AppImage)

## 第一次使用

1. 在两台设备上装好 ClipSync。
2. 连到同一个 Wi-Fi，打开 ClipSync，按屏幕提示连接；两边会显示同一个 8 位数字。
3. 在一台电脑上复制，另一台直接粘贴。

如果两台电脑不在同一个网络，在两台设备上都打开「互联网同步」，然后按提示连接即可。

## 主要功能

### 剪贴板

复制文字、图片、链接或文件，另一台电脑可以直接粘贴。剪贴板历史可以搜索、按类型筛选，也可以固定、收藏或删除。两台电脑来回复制不会重复同步。

按 `Ctrl+Shift+V` 打开**粘贴面板**：输入即搜，↑↓ 选择，回车直接粘到当前应用，`Shift+Enter` 只粘纯文本，`Esc` 关闭。全局快捷键默认开启；如果还想「按一个键直接粘贴最近第 N 条」，在 设置 → 全局快捷键 里给 `paste_1…9` 绑定按键即可（默认不占用 Ctrl+数字，避免和浏览器、编辑器的标签切换冲突）。只想复制不想粘贴，可以在 设置 → 粘贴与录制 里关掉「自动粘贴」。

设置 → 粘贴与录制 还可以：密码管理器（1Password、Bitwarden 等）标记为「不记录」的内容不采集、不同步；按来源应用排除（支持包含匹配）；跳过启动前已存在的内容；限制单条非文件内容大小（默认 8 MB）。历史支持导入、导出 JSON/CSV/Markdown。

设置 → 同步 → 同步内容类型 可以分别关闭「文本 / 链接 / HTML / 富文本 / 图片 / 文件」的发送：关闭的类型仍完整保留在本机历史，只是不再发给其他设备；接收对方内容不受影响。

### 快捷键

默认：`Ctrl+Shift+V` 粘贴面板、`Ctrl+Alt+V` 复制最近一条纯文本、`Ctrl+Shift+Space` 显示主窗口、`Ctrl+Shift+M` 暂停/恢复同步；`Ctrl+1`…`Ctrl+9` 默认不绑定，需要的话在 设置 → 全局快捷键 里自行绑定。macOS 上默认修饰键是 `Cmd`，Windows/Linux 是 `Ctrl`；所有键都可以改。

### 收藏库

把常用的内容单独存起来，可以分组、编辑、排序，也可以导出成 Markdown。图片收藏会显示缩略图，右键可以编辑、复制或删除。

### 文件传输

把文件或文件夹拖进窗口，选一台设备就能发送。大文件不用先传网盘，同一局域网里的电脑也不用提前连接。

局域网内复制文件后，另一台电脑不用先点下载：在粘贴面板或历史记录里执行「粘贴」时才会按需取回该文件，并显示传输进度，可随时取消。单文件大小上限在 设置 → 文件 里调整（默认 2 GB，协议上限约 5.4 GB），超过确认阈值（默认 512 MB）会先询问；跨网络中继取回默认上限 50 MB。取回完成后文件落到接收目录并自动写入剪贴板。

### 附近聊天

同一个局域网里的电脑可以直接聊天、发文件，不用先加好友。可以在设置里改成每条消息都需要手动确认。

### 手机

电脑上显示二维码，手机浏览器扫一下就能打开。可以查看历史、取内容、上传下载文件，也可以「添加到主屏幕」，以后像小应用一样使用。

### 不在同一个网络

打开「互联网同步」后，公司和家里的电脑也能继续同步；内容在设备之间加密传输。

### AI 配置

内置 Claude Code、Codex、Cursor、Gemini CLI、Windsurf、Continue 的配置管理。可以比对本机与另一台电脑的配置，再选择覆盖、另存副本或合并。

### 界面

设置里可以切换简体中文、繁體中文和 English，也可以选择跟随系统、浅色、深色、暖色、午夜或高对比主题。

## 隐私

- 同一个 Wi-Fi 下，内容在你的设备之间直接传输；
- 不在同一个网络时，内容先加密再经由中转服务转发；
- 第一次连接时核对 8 位数字；如果之后对方设备有变化，会提醒你确认；
- 可以在设置里为本地数据设置密码；
- 密码管理器标记为「不记录」的内容不会被 ClipSync 采集或同步；
- 信用卡号、身份证号、手机号、密码等敏感内容可以选择在发送前替换为 `[FILTERED]`。

## 更新

桌面版会在「设置 → 软件更新」里检查更新（查询 GitHub Releases）。下载/安装更新时，内置 updater 先读取 GitHub Releases 的 `latest.json`，读不到时再回退到 Cloudflare R2 镜像（`dl.kai3316.dpdns.org`）；同一局域网里另一台电脑已经升级时，也可以从它那里取更新（对端来源同样要经过发布签名校验）。

**任何来源的更新都不会在后台自动安装，安装只会在你点击之后发生**：点「下载并安装」表示你同意由这次点击触发下载、校验并直接安装重启；如果更新已经进入「已就绪」状态（例如来自同一局域网对端设备的更新，或先点「下载更新」完成下载），应用只会提示「新版本已就绪」，必须由你在本机再点「立即安装」才会安装并重启——来自对端的更新永远不会自动安装。在 macOS / Linux 上，如果就绪的是 `.dmg`、`.deb` 或 AppImage，应用会打开所在文件夹，由你手动完成替换。

1.4.6 是最后一个版本，之后不会再有新版本，更新检查不会找到更新。更新清单与 R2 镜像的保留安排见[最终维护说明](docs/FINAL-MAINTENANCE.md)。

## 常见问题

<details>
<summary>两台电脑必须连同一个 Wi-Fi 吗？</summary>
<p>不一定。同一个 Wi-Fi 下最省事；不在同一个网络时，打开「互联网同步」也能继续用。</p>
</details>

<details>
<summary>为什么按 Ctrl+1 没有反应？</summary>
<p>1.3 起粘贴面板默认用 Ctrl+Shift+V（macOS 为 Cmd+Shift+V），但 `Ctrl+1`…`Ctrl+9` 默认不占用——这些组合是浏览器、编辑器和终端切换标签的常用键。想要「按一个键粘贴最近第 N 条」，去 设置 → 全局快捷键 给对应行绑定按键即可；取回后是否直接粘贴由 设置 → 粘贴与录制 的「自动粘贴」决定。</p>
</details>

<details>
<summary>粘贴面板怎么用？</summary>
<p>按 Ctrl+Shift+V（可在 设置 → 全局快捷键 改），输入关键词，↑↓ 选择，回车粘贴到当前应用；Shift+Enter 只粘纯文本，Esc 或点击别处关闭。</p>
</details>

<details>
<summary>另一台电脑复制的文件，为什么我这边要等一下才粘出来？</summary>
<p>为了不占你的磁盘和带宽，文件默认不会在复制时自动下载。等你在这台电脑上执行「粘贴」时才按需取回，会显示进度并可取消；超过设置里的确认阈值（默认 512 MB）会先问一句，单文件上限（默认 2 GB）可在 设置 → 文件 里调整。取回完成后文件保存在接收目录，同时写入剪贴板，之后再次粘贴就是本机文件、立即完成。</p>
</details>

<details>
<summary>需要注册账号吗？</summary>
<p>不用。安装后按屏幕提示连接设备即可。</p>
</details>

<details>
<summary>手机需要安装 App 吗？</summary>
<p>不用。电脑上显示二维码，手机浏览器扫一下就能打开；也可以「添加到主屏幕」。</p>
</details>

<details>
<summary>Windows 和 Mac 能互传吗？</summary>
<p>可以。Windows、macOS、Linux 之间都能互相连接、同步剪贴板和发送文件。</p>
</details>

<details>
<summary>关闭窗口后还会同步吗？</summary>
<p>会。关闭窗口只是收进托盘，剪贴板同步继续运行。要真正退出，请用托盘菜单里的「退出」。</p>
</details>

<details>
<summary>需要另外安装别的东西吗？</summary>
<p>不需要。下载对应系统的安装包，安装后打开就能用。</p>
</details>

<details>
<summary>历史记录怎么清理？</summary>
<p>在设置的「安全」区域可以清空全部历史，也可以限制保留数量。收藏的内容不会被清空。</p>
</details>

<details>
<summary>macOS 提示应用无法验证，怎么办？</summary>
<p>ClipSync 只做了 ad-hoc 签名、未经 Apple 公证，首次启动会被 Gatekeeper 拦下。<b>macOS 15（Sequoia）及更新</b>：打开「系统设置 → 隐私与安全性 → 安全性」，在「已阻止使用 ClipSync」旁点「仍要打开」，输入密码后再点「仍要打开」；macOS 15 已移除 Finder 右键「打开」的绕过方式。<b>macOS 12–14</b>：在 Finder 里右键点击 ClipSync，选择「打开」，再确认一次。如果仍提示已损坏，可在终端执行：<code>xattr -dr com.apple.quarantine /Applications/ClipSync.app</code>，然后重新打开。系统要求 macOS 12（Monterey）及以上。</p>
</details>

<details>
<summary>Linux 上剪贴板不工作？</summary>
<p>X11 会话需要 <code>xclip</code>，Wayland 会话需要 <code>wl-clipboard</code>。使用 <code>.deb</code> 安装时：Depends 会自动装好 <code>xclip</code>，Recommends 会装 <code>wl-clipboard</code>；如果 apt 被配置为不安装 Recommends，或在 Wayland 下仍无法读写剪贴板，请执行 <code>sudo apt install wl-clipboard</code>。使用 <code>.AppImage</code> 时两者都不会自动安装，请按会话类型自行安装。</p>
</details>

<details>
<summary>Windows 提示「已保护你的电脑」，或者怎么核对安装包？</summary>
<p>Windows 安装包没有 Authenticode 代码签名，所以 SmartScreen 会提示「Windows 已保护你的电脑」：点「更多信息」→「仍要运行」即可。安装前可在 PowerShell 里执行 <code>Get-FileHash .\ClipSync_1.4.6_x64-setup.exe -Algorithm SHA256</code>（或 <code>certutil -hashfile ClipSync_1.4.6_x64-setup.exe SHA256</code>），把结果与 Release 说明里公布的 SHA-256 比对；不一致就不要运行。</p>
</details>

<details>
<summary>ClipSync 免费吗？</summary>
<p>个人和非商业用途免费。如果用于公司业务、收费产品或对外服务，需要先获得商业授权。</p>
</details>

## 反馈与支持

- [Releases](https://github.com/kai3316/clipsync/releases)：1.4.6 最终版安装包和更新清单（权威下载源）
- [Issues](https://github.com/kai3316/clipsync/issues)：问题反馈；安全漏洞报告截止 2026-12-21，此后不再承诺响应或修复，欢迎留下复现步骤供其他使用者参考
- [最终维护说明](docs/FINAL-MAINTENANCE.md)：停止维护状态、更新通道、R2/域名与下载保留安排、漏洞报告截止
- [官网](https://kai3316.dpdns.org/)：功能介绍和界面截图（域名若失效请以 GitHub 为准）
- [下载](https://kai3316.dpdns.org/#download)：Windows / macOS / Linux 安装包（Cloudflare R2 镜像）
- [赞助](https://kai3316.dpdns.org/sponsor/)：项目已停止维护；赞助入口仅保留为感谢与历史支持，不再对应持续维护承诺

## 开发者

想从源码运行，可以查看仓库里的 `scripts/build-tauri.ps1`、`Start-ClipSync.bat`、`scripts/tauri.mjs` 和 `.github/workflows/`（跨平台发布步骤以 `.github/workflows/desktop.yml` 为准）。普通使用不需要这些。项目已停止维护，源码按现状保留，不再接受功能更新或兼容性适配。

## 许可

[PolyForm Noncommercial License 1.0.0](LICENSE)。个人和非商业使用免费；公司业务、收费产品、客户交付或托管服务等商业使用，需要先获得[商业授权](COMMERCIAL-LICENSE.md)。
