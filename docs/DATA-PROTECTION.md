# 数据保护改进设计（未发布，目标下一版本）

Status: implemented in the working tree; pending review and release. No release is made from this work.
Scope: 四项数据保护改进 + 两个此前已确认的小修复。
Non-goal: 云端备份、密码找回、收藏夹同步 v2（删除传播）、修改历史加密算法。

---

## 0. 本次要解决的问题（按用户原话）

| # | 问题 | 目标 |
|---|------|------|
| 1 | 配置坏了只能把 `config.json` / 历史库改名成 `.corrupt-*`；一旦被清理就永久丢失 | 修复（quarantine）**之前**自动整目录快照，失败也不阻止修复 |
| 2 | 用户不会主动备份，数据坏了才发现没有备份 | 内置**定时自动备份**（默认每天一次、保留 N 份、可关） |
| 3 | 收藏夹 `favorites.db` **明文**存放标题/正文/图片，与历史记录"加密"的能力不一致 | 收藏夹在开启加密时随历史一起加密，随密码/开关切换自动 re-key |
| 4 | 备份 zip 是明文，放网盘/U 盘外传会泄露历史与收藏 | 可选**密码保护备份**（AES-256-GCM + PBKDF2），恢复时输密码 |

两个附带小修复（此前已确认，一并完成）：
- A. LAN 在线/离线通知抖动：`已连接 / 已断开 / 已连接` 频繁弹出（MacBook 睡眠唤醒导致真实抖动），需要抑制通知、尊重 `notify_device_connect`。
- B. 主窗口可以被无限缩小，缩到布局断点以下排版崩坏，需要设置最小尺寸。

---

## 1. 现状与风险（设计依据）

- 数据目录（默认 `%APPDATA%\ClipSync`）：
  - `config.json`：设备身份（私钥/证书）、全部设置。
  - `clipboard_history.db`（+`-wal`/`-shm`）：历史，`encryption_enabled` 时用设备指纹派生的 key 做 AES-GCM（**无密码时只是混淆**）。
  - `favorites.db`：收藏夹 + `favorite_groups` 注册表，**目前完全明文**。
  - `backups/`：手动/自动备份（默认明文 zip 或 `.csbak`，权限 0600；1.4.3 起不含中继/配对密钥）。
- 修复路径 `internal/data/recovery.py::quarantine()`：按 `.corrupt-<stamp>` 改名，不删除；**不碰 `favorites.db`**。
- 备份路径 `internal/data/backup.py`：zip 内含 `config.json`（**不含身份私钥、应用加密密码、Web/远程 token、`relay_password`/`relay_secret`/`peer_relay_secrets`、`netpair_secrets`/`netpair_dh_key`/`netpair_peer_keys`**；恢复时重新生成或需要重新登录/配对）、`history.json`、`favorites.json`（均为明文导出）、`manifest.json`。恢复时 `device_id`/私钥/证书/`encryption_*` 以及以上所有跳过字段不回写；旧备份即使携带这些密钥也不会覆盖本机值。
- `config.save()` 已拒绝"半套身份"覆盖（1.3.8），对端 pin 坏掉不再重置本机身份。
- 关键既有行为：备份里的 `history.json`/`favorites.json` 是**明文导出**，所以即使身份丢失，只要有备份就能导回历史与收藏。这是"身份坏了历史就没了"的例外，也是自动备份要做成默认开启的原因。

### 威胁模型
- 防：本机文件被翻看（收藏夹/备份明文）、误删/误清理 `.corrupt-*`、配置损坏、单机磁盘数据损坏。
- **不防**：已解锁进程中读取内存、拥有管理员权限的本地攻击者、用户忘记备份密码、无密码模式下用公开指纹解密历史（既有已知限制）。旧版本生成、仍留在磁盘上的备份 zip 可能含中继/配对密钥；升级后不会自动删除，建议改用加密备份并清理旧文件。

---

## 2. Feature 1：修复前自动快照（pre-repair snapshot）

### 触发
`internal/data/recovery.py::quarantine(directory=None, *, snapshot=True)`
- 先 `inspect()`；`findings` 为空 → 什么都不做（不产生快照）。
- findings 非空 → 先做快照，再做改名。
- `src/sidecar_main.py --recover` 与 Rust `desktop/src-tauri/src/bridge.rs::recover()` 调用链不变。

### 快照内容与格式
- 目标目录：`<data_dir>/backups/pre-repair-<YYYYmmdd_HHMMSS>/`（**不压缩**，直接按字节复制；修复时最看重"快"和"可手工抢救"，压缩大库会拖长修复时间并可能超时）。
- 复制文件（存在才复制，逐个 `shutil.copy2` 保留时间戳）：
  - `config.json`
  - `clipboard_history.db`、`clipboard_history.db-wal`、`clipboard_history.db-shm`
  - `clipboard_history.json`（旧版）
  - `favorites.db`（单独备份，即使修复不移动它；收藏夹是明文，但避免用户在修复后误操作丢失）
  - `favorites.json`
- 生成 `manifest.json`：`{"format":1,"created":ISO,"reason":[...findings...],"files":[{"name","bytes"}],"error":""}`。
- 失败（磁盘满/权限）时：记录日志 + 在返回报告中带 `snapshot_error`，**继续修复**（修复是唯一出路，不能因为快照失败卡死）；UI 明确警告"修复前快照失败"。
- 保留策略：最多保留最近 5 个 `pre-repair-*` 目录（按 mtime），更旧的删除并记日志。手动备份/自动备份不受影响。
- 权限：POSIX 下目录 0700、文件 0600（沿用现有备份习惯）；Windows 没有等价语义，跳过。

### 返回/协议
`quarantine()` 返回结构由 `list[dict]` 扩展为：
```python
{"items": [...原有...], "snapshot": {"path": str|None, "files": int, "error": str|None}}
```
- `src/sidecar_main.py` 的 `recovered` frame 增加 `"snapshot"` 字段。
- Rust：`protocol.rs` 的 `recovered` 校验允许并透传 `snapshot`；`main.rs::recover_data_dir` 返回 `{"items": ..., "snapshot": ...}`。
- `desktop/src/stores/application.ts::recoverData()`：快照成功时 notice 文案追加"修复前的完整数据已自动保存到 backups/pre-repair-…"；失败时改为警告（notice/`state.error` 均可，需在 UI 中可见）。
- 修复确认对话框文案更新：不再要求用户"先自己复制整个目录"（快照失败时才提示手动处理）。

### 边界
- Rust 恢复超时从 30s 放宽到 180s（大库复制可能需要更久；对话框已有 pending 状态）。
- 若数据目录不可写导致快照失败，修复大概率也会失败，但仍按"先报告快照错误、再报告修复错误"的顺序返回。

---

## 3. Feature 2：定时自动备份（scheduled auto backup）

### 配置（新字段，无需 bump config_version，旧文件缺字段取默认）
| 字段 | 类型/范围 | 默认 | 说明 |
|---|---|---|---|
| `auto_backup_enabled` | bool | `true` | 总开关 |
| `auto_backup_interval_hours` | int 1..168 | `24` | 最短间隔 |
| `auto_backup_keep` | int 1..50 | `7` | 只对自动备份的保留份数 |

- 加入 `Config` dataclass、`FIELD_RULES`、`web/api/settings.py::_SAFE_FIELDS`、`backup_config_dict`（`tests/test_backup_contents.py` 会强制要求"要么导出、要么解释"）。
- 不进入 `BACKUP_SKIPPED`：自动备份偏好应当随备份恢复。

### 服务
- 新模块 `internal/data/auto_backup.py`：`AutoBackupService`。
  - 后台 daemon 线程 + `threading.Event`（停止立即返回），模式对齐 `internal/system/update_service.py` 的 tick loop。
  - 启动后首个 tick 延迟 ~60s（避免与启动争抢磁盘；也让测试自然不触发）。之后每 `min(15min, interval)` 检查一次。
  - 到期条件：`backups/` 中最新 `kind=auto` 文件的 mtime 距今 ≥ `interval_hours`（或从未有过 → 立即做，覆盖"老用户升级后首先就有备份"）。
  - 创建：`create_backup(cfg, history, kind="auto", password=<见下>)`；文件名 `clipsync_autobackup_<stamp>.zip|.csbak`。
  - 保留：按 mtime 只清理 `kind=auto` 的文件，保留最新 `auto_backup_keep` 份；手动/pre-repair 永不自动删除。
  - 失败：`logger.warning`；退避（15 分钟后再试），不向 UI 弹通知（避免噪音），最近一次成功时间可从备份列表看到。
  - 线程安全：内部锁保证同一时刻只有一次自动备份；与手动备份并发是安全的（`create_backup` 写临时文件 + `O_EXCL` 命名 + `os.replace`），但共享 `history` 的读操作，沿用现有导出路径。
  - 停止：bootstrap `_close()` 中先 `auto_backups.stop()`（在关闭 `_repository` 之前）。
- 入口：`src/sidecar_main.py` 构造 `SidecarApplication(auto_backups=not args.history_only)`；`SidecarApplication.__init__` 增加 `auto_backups=False` 参数（默认关闭，避免测试/隔离模式产生文件；桌面正式入口显式开启）。
- `_load()` 在历史/收藏夹打开成功后启动服务；`_on_settings_change` 中若改动 `auto_backup_*` 则 `wake()`（读取实时 config，无需重建）。
- 锁定状态（等待密码）不启动：没有可以备份的历史明文导出能力，也不应在解锁前写文件。

### 自动备份的加密
- 若 `cfg.encryption_enabled` 且运行时有 `cfg.encryption_password`（用户设置了应用加密密码）：自动备份**用该密码加密**（同 Feature 4 容器格式），文件名 `.csbak`。理由：否则开启强加密的历史会在自动备份里变成明文，等于绕过加密。
- 否则（无密码/未启用加密）：普通明文 zip，0600。这与"无密码时历史本身只是混淆"的风险等级一致；1.4.3 起明文备份也不再包含中继/配对密钥，但历史与收藏内容仍是明文，建议设置应用加密密码。恢复加密备份时，恢复前的安全快照会用同一个密码加密，避免以明文留在备份目录；无密码恢复的快照仍为明文 zip（不含密钥）。
- UI 列表里显示 `已加密` 标记；恢复时需要应用密码（或当初的密码）。
- 已知限制写进文档：修改应用密码后，旧的自动备份仍使用旧密码；忘记应用密码 = 这些备份不可恢复。

### 列表接口
`list_backups()` 每项增加：
```json
{"path","filename","size","date","kind":"manual|auto|pre-repair","encrypted":bool}
```
- `kind` 由文件名前缀判定（`clipsync_autobackup_`→auto；`pre-repair-*` 目录不进列表或标 pre-repair，二选一，实现取"目录不进 zip 列表，另有只读统计"）。
- UI "可用备份"列表显示 自动/手动 + 加密标记；备份卡片显示"最近自动备份：时间 / 未开启"。

### 设置 UI
Settings → 数据备份 卡片新增"自动备份"分组：
- 开关（`auto_backup_enabled`）
- 间隔（小时，数字输入，1–168）
- 保留份数（1–50）
- 只读状态："最近一次自动备份：…" / "自动备份已关闭"
- 全部走现有 `settings.update` / `settings` 快照，不新增 RPC。

---

## 4. Feature 3：收藏夹加密（favorites at rest）

### 目标与不变式
- 仅当 `encryption_enabled`（`identity.encryption` 存在）时加密；关闭时保持明文（与历史一致）。
- **透明读写**：旧明文行照常读，新写入为密文；开启加密后第一次打开自动把明文行迁移为密文（幂等）。
- 兼容：老版本打开 `user_version=2` 的收藏夹库会报 "Unsupported favorites database version"，而不是把 base64 密文当成正文显示。
- 备份/导出/同步/Web 面板拿到的始终是**明文**；只有磁盘上的列是密文。

### 加密字段与格式
- 字段：`title`、`content`、`image`（`EncryptionManager.encrypt_storage`，AES-GCM，带版本前缀，base64）。
- 不加密：`id`、`group`（分组名需要等式查询/排序；分组名会以明文落盘——写入隐私说明）、`position`、`created`、`updated`。
- `favorite_groups.name` 同样保持明文（理由同上）。

### 存储层 `internal/infrastructure/persistence/favorites.py`
- `FavoritesRepository(db_path, json_path=None, enc_mgr=None)`；`enc_mgr=None` 时回落到模块级"当前加密管理器"（`set_encryption_manager(mgr)`），这样 bootstrap/Web API/LAN 懒加载三个入口共享同一把钥匙，不需要层层传参。
- 读：`entry()`/`get_all()`/`get()` 解密三个字段；若字段是密文但**没有**管理器 → 抛 `FavoritesEncryptedError`（上层映射为 `DATA_INVALID`，提示"需要解锁/身份"），绝不把 base64 当正文返回。GCM 认证失败（钥匙不对）同样处理。
- 写：`add`/`add_many`/`update`/`batch` 在写事务内加密。
- `find_by_content`：有管理器时改为"取全部 + 解密后精确比较"（收藏夹规模安全；不能用 SQL 等值查询，因为 nonce 随机）。
- 迁移/re-key：`rekey(new_mgr)` 单事务遍历，旧钥匙解密（旧为空则视为明文）→ 新钥匙加密；旧钥匙解不开的行保留原字节并 warning；写完设置 `PRAGMA user_version = 2`（无 manager → 回 1）。`initialize()`：`maybe_migrate()` 后若 manager 存在且 `user_version < 2`，执行一次 `rekey(manager)`。
- `_check_version` 接受 0/1/2；`maybe_migrate` 只在 0 时置 1，避免把 2 降级。

### 生命周期
- `bootstrap._open_history()` 成功取得 `identity.encryption` 后：`set_encryption_manager(identity.encryption)`。
- `_rewire_encryption()`：现有顺序是 history.rekey → 替换 identity.encryption → save。收藏夹在 `save` 前 re-key：
  - `favorites.repository.rekey(new_mgr)`；随后 `set_encryption_manager(new_mgr)`；
  - `save` 失败 → 回滚 favorites rekey（旧 manager）、恢复全局 manager、history 回滚（既有逻辑）。
  - 注意 Web/LAN 入口按调用时读取模块级 manager，所以 rekey 后不会拿到旧钥匙。
- `_close()`：`set_encryption_manager(None)`。
- `backup.py` 的收藏夹导出/恢复：改用 repository 语义（激活 manager）：
  - 导出：`FavoritesRepository(...).get_all()` → 解密后写 `favorites.json`。
  - 恢复：在既有 SQLite 事务里逐行加密后写入（`_write_favorites_data(conn, rows, enc_mgr)`）。
- 同步 `internal/sync/favorites_sync.py` 与 Web API 无需改逻辑（都经 repository，自动透明解密/加密）。

### 错误与恢复
- 身份丢失 + 加密开启：收藏夹库仍在、文件未损坏，但打不开 → 抛 `FavoritesEncryptedError`，UI 显示"收藏夹需要原设备身份/密码"，不静默清空。修复流程仍**不移动** `favorites.db`（快照里会有原始字节）。
- 提供测试覆盖：明文→密文迁移、密文读写、无 manager 时报错、rekey 双向、备份往返、Web API 路径。

---

## 5. Feature 4：密码保护备份（encrypted backup archive）

### 容器格式（自定义，向后兼容普通 zip）
- 明文备份：仍是标准 zip（与 1.4.0 完全兼容），扩展名 `.zip`。
- 加密备份：扩展名 `.csbak`，二进制容器：
```
"CSBK1" (5 bytes magic)
version        u8   = 1
kdf            u8   = 1 (PBKDF2-HMAC-SHA256)
iterations     u32 BE (600000)
salt_len       u8   (16) + salt
nonce          12 bytes
ciphertext     AES-256-GCM(inner_zip_bytes), AAD = 上述所有 header 字节
```
  - `key = PBKDF2-HMAC-SHA256(password_utf8, salt, 600000, 32)`（复用 `internal.security.encryption.derive_key` 的迭代数/算法；`derive_key` 可直接用）。
  - 内层仍是原来的 zip（`config.json`/`history.json`/`favorites.json`/`manifest.json`），只在内存/临时文件中存在，不落明文。
  - 恢复：先读 magic 判定；加密文件缺密码 → `BackupPasswordRequired`；密码错（GCM InvalidTag）→ `BackupPasswordWrong`；随后解到临时 zip 走既有全部校验（成员名、大小、压缩比、manifest、事务回滚）。
- 文件权限：0600；写入仍用 `.part` + `os.replace`，失败清理。

### API / 协议
- `create_backup(cfg, history, backup_dir=None, *, kind="manual", password="")` → 返回路径（扩展名按是否加密选择）。
- `restore_backup(path, cfg, history, *, persist_config=None, password="")`。
- 自定义异常（`internal/data/backup.py`）：`BackupPasswordRequired`、`BackupPasswordWrong`（均 `ValueError` 子类，带稳定 code 属性）。
- `bootstrap.create_backup(password="")`/`restore_backup(path, password="")` 映射为 `ApplicationError("BACKUP_PASSWORD_REQUIRED"/"BACKUP_PASSWORD_WRONG")`；`BACKUP_INCOMPLETE` 逻辑保留。
- Sidecar RPC：
  - `backups.create` 参数 `{"password": str (可选, ≤1024)}`
  - `backups.restore` 参数 `{"path": str, "password": str (可选, ≤1024)}`
  - `backups.list` 输出新字段。
- HTTP（`internal/web/api/settings.py` + `routes.py`）同样接受可选 `password`；错误字符串沿用现有 `{"ok":false,"error":...}`。
- Tauri host：`create_backup`/`restore_backup` 增加可选 `password` 参数；`desktop/src/api/bridge.ts` 同步；`desktop/src-tauri/src/i18n.rs` 备份文件选择器增加 `csbak` 过滤。
- 恢复前安全网 `pre_restore_backup`：仍生成**明文**本地备份（0600），它只在本机、用于撤销误恢复；文档说明该行为。若未来要更严格，可单独加密。

### 密码策略与提示
- 非空任意字符串，最长 1024；不强制复杂度、不静默 trim、不存储密码、不写入 manifest。
- UI 文案必须写明："忘记密码将无法恢复这个备份。"

### UI（Settings → 数据备份）
- "创建备份"改为弹出对话框：
  - 可选勾选"设置备份密码"→ 密码 + 确认密码（两次一致才可提交；强度弱时提示但不阻止）。
  - "不使用密码"→ 普通 `.zip`；已开启应用加密且不设密码时显示警告（明文备份会绕过加密）。
- 恢复确认对话框：
  - 若所选备份 `encrypted=true` 或文件为 `.csbak`：显示密码输入（必填）。
  - 若未知（用户手选文件）：允许多一次重试——后端返回 `BACKUP_PASSWORD_REQUIRED` 时展开密码输入，`BACKUP_PASSWORD_WRONG` 时提示"密码错误"。
- 备份列表每行显示：自动/手动、是否加密、大小、日期；自动备份行不提供"恢复"以外的额外操作。
- 新增 i18n 键（en / zh-TW 两套 i18n 文件；中文为 key 的模式见现有实现）。

---

## 6. 兼容性 / 迁移 / 回滚

- 配置：新增 3 个字段，无 `config_version` bump；旧版本读到未知字段会忽略（`config.load` 按 FIELD_RULES 处理）。建议发布时仍 bump 到 1.4.1 并在 release notes 说明。
- 备份：新版本可以恢复旧 zip；旧版本不能恢复 `.csbak`（选择器也不显示），但普通 zip 双向兼容。
- 收藏夹：未开加密的用户完全无感；开加密用户升级后第一次打开自动迁移为密文。旧版本无法读 `user_version=2`（明确报错，不静默读错）。
- 自动备份/pre-repair 快照都存在 `backups/`，卸载/重置前请自行复制（factory reset 会清 data 目录，含 backups——这是既有行为，保持；reset 对话框已提示"先创建备份"，本次把"自动备份"作为默认保障）。
- 回滚：删除新代码后，已加密的收藏夹库会因版本 2 报错；因此发布说明需写明"加密后的收藏夹不能用旧版本打开"。如需保守，可在设置中先关闭加密再降级。

---

## 7. 代码改动清单

### Python
- `internal/data/backup.py`：容器格式、password/kind 参数、list 元数据、favorites 加密读写、`is_encrypted_backup()` helper、prune helper。
- `internal/data/recovery.py`：`snapshot_before_quarantine()`、`quarantine()` 返回结构、保留策略。
- `src/sidecar_main.py`：`--recover` frame 增加 snapshot；构造 `auto_backups=`。
- `internal/application/bootstrap.py`：`auto_backups` 参数、启动/停止、settings 变更唤醒、加密 manager 注册、加密切换 re-key favorites、backup API password。
- `internal/data/auto_backup.py`（新）：服务 + 保留/到期判断（纯函数便于测试）。
- `internal/infrastructure/persistence/favorites.py`：加密、迁移、re-key、模块级 manager。
- `internal/config/config.py`：3 个字段 + FIELD_RULES。
- `internal/web/api/settings.py`：`_SAFE_FIELDS` 新字段、备份 API password、favorites 路径透明（已有 repository）。
- `internal/web/routes.py`：backup create/restore 传递请求体。
- `internal/adapters/sidecar/rpc.py`：backup 参数校验。
- `internal/security/encryption.py`：如需公开 `derive_key` 之外的 helper（已有）。

### Rust / Tauri
- `desktop/src-tauri/src/protocol.rs`：`recovered` 允许 `snapshot`；测试。
- `desktop/src-tauri/src/bridge.rs`：recover 超时 180s，透传 snapshot。
- `desktop/src-tauri/src/main.rs`：`create_backup(password)`、`restore_backup(path, password)`、`recover_data_dir` 透传 snapshot；i18n 选择器允许 `csbak`。
- `desktop/src-tauri/src/i18n.rs`：备份过滤器扩展名。
- `desktop/src-tauri/capabilities/` 与 `build.rs`：命令名不变则无需改；参数变化不影响 manifest。

### 前端
- `desktop/src/App.vue`：备份卡片（自动备份分组、创建密码对话框、恢复密码、列表标记）、修复 notice 快照文案、确认对话框文案。
- `desktop/src/stores/application.ts`：`recoverData` 结果类型/文案。
- `desktop/src/api/types.ts`、`desktop/src/api/bridge.ts`：参数与返回类型。
- `desktop/src/i18n/en.ts`、`desktop/src/i18n/zh-TW.ts`：新键。
- `desktop/styles`：如需要，仅少量（沿用现有 `.setting-block` 排版）。

### 测试
- `tests/test_recovery.py`：快照内容/保留/失败继续修复。
- `tests/test_backup_integrity.py` / `test_backup_contents.py`：password 格式、错误密码、旧 zip 兼容、list 字段、auto 保留、收藏夹密文往返、config 字段覆盖。
- 新 `tests/test_auto_backup.py`：到期判断、创建、保留、禁用、锁定跳过、停止。
- `tests/sidecar/test_favorites.py` 等：加密迁移/re-key/无 manager 报错。
- `tests/sidecar/test_entrypoint.py`：`recovered` frame 新字段、`auto_backups` 参数。
- Rust：`cargo test --offline`。
- 前端：typecheck + vitest（备份/修复相关）+ Playwright preview 渲染检查（含新对话框截图核对排版）。

---

## 8. 验收清单

- [ ] 损坏 config 后执行修复：`backups/pre-repair-*` 存在且含修复前原始文件；修复照常完成；UI 能看到快照位置。
- [ ] 快照创建失败（模拟不可写）时修复仍继续，UI 有明确警告。
- [ ] 首次启动 60s 后生成一份自动备份；次日到期再生成；超过保留份数的最旧自动备份被删除；手动备份不被删。
- [ ] 关闭自动备份后不再生成；间隔/保留份数修改即时生效。
- [ ] 开启应用加密后收藏夹库字段为 base64 密文、内容和 UI 正常；关闭加密后恢复明文；改密码后旧收藏仍可读。
- [ ] 备份密码：创建 `.csbak`、恢复需密码；错误密码不修改任何数据；旧 `.zip` 无密码照常恢复。
- [ ] 全部既有测试通过：Python 全量、ruff、前端 typecheck/vitest、Rust tests、Playwright preview。
- [ ] 不提交、不发布（按用户要求）。

---

## 9. 开放问题（实现中决定）

1. 自动备份在开启应用密码时用应用密码加密 —— 已采纳（见 §3）；若用户希望自动备份永远明文以便"身份丢失后恢复"，可在设置里关掉自动备份并手动创建无密码备份。发布说明需写清。
2. `pre-repair-*` 目录是否显示在"可用备份"列表：本设计选择**不显示**（它不是可一键恢复的 zip；只是原始文件快照），仅在修复结果和"打开备份文件夹"中可见。
3. 备份密码最短长度：不强制（避免把用户锁在门外），UI 在少于 8 位时给出弱密码提示。

---

## 10. 实现记录（与上文设计的差异 / 决定）

- **修复前快照**：`quarantine()` 的对外返回值保持原来的 `list[dict]`（既有测试和其他调用不受影响），快照由 `src/sidecar_main.py --recover` 在 `inspect()` 之后、`quarantine()` 之前调用 `recovery.snapshot_before_repair()` 完成，并作为 `recovered` frame 的 `snapshot` 字段返回；`quarantine` 的语义仍是"只改名、不删除"。
- **快照目录**：`<data>/backups/pre-repair-<YYYYmmdd_HHMMSS>[_n]/`，内容是原始文件副本 + `manifest.json`；不是 zip，也不出现在"可用备份"列表里（它不能一键恢复，只能手工抢救）。保留最近 5 份。
- **恢复超时**：Rust `bridge::recover` 从 30s 放宽到 180s，覆盖大库复制。
- **自动备份**：`SidecarApplication(auto_backups=...)` 默认 `False`，由 `src/sidecar_main.py` 在桌面模式显式开启、`--history-only` 关闭；首个 tick 延迟 60s，之后每 15 分钟检查一次。比较"最新自动备份 mtime"时，轻微的未来时间戳（≤1h，时钟粒度）视为未到期，明显倒退（>1h）视为到期。
- **自动备份加密**：`encryption_enabled` 且运行时有 `encryption_password` 时，自动备份用**应用密码**加密（`.csbak`）；没有密码时是明文 zip（与历史在无密码模式下的保护等级一致）。忘记应用密码 = 这些自动备份不可恢复。
- **异常命名**：`BackupPasswordRequiredError` / `BackupPasswordWrongError`（ruff N818）。
- **收藏夹加密**：密文字段为 `title` / `content` / `image`；`group` 与 `favorite_groups.name` 保持明文（索引与等式查询需要，已在模块 docstring 说明）。`PRAGMA user_version` 1 = 明文、2 = 含密文；旧版本读到 2 会明确拒绝而不是显示 base64。
- **备份恢复收藏夹**：恢复时按当前活动加密管理器逐行加密写入，并在同一事务里把 `user_version` 置为 2；导出时解密为明文 `favorites.json`。同时补上了旧实现漏掉的 `image` 字段（图片收藏此前会丢图）。
- **HTTP/phone 面板**：`POST /api/backup`、`POST /api/restore` 接受可选 `password`，并把 `BACKUP_PASSWORD_REQUIRED` / `BACKUP_PASSWORD_WRONG` 作为 `code` 返回；手机网页若未更新，仍可创建/恢复明文备份，但无法恢复加密备份（桌面端可以）。
- **既有测试触点**：`contracts/rpc-v1.md` 增加 `quick_paste_set_pinned` / `quick_paste_resize` 两行（此前未同步的契约），`contracts/http-v1.json` 更新 backup/restore 的 body/response；`tests/sidecar/test_favorites.py` 的"未知版本"参数从 2 改为 3。
- **未做（明确出界）**：云备份、密码找回、收藏夹同步删除传播、手机网页的加密备份恢复 UI。

## 11. 验证结果（本地，未发布）

- Python：2784 passed / 3 skipped（含新增 `tests/test_backup_encryption.py`、`tests/test_auto_backup.py`、`tests/test_favorites_encryption.py` 与快照/契约用例）；ruff clean。
- 前端：typecheck clean；vitest 29 files / 586 tests 全过（新增备份密码对话框、加密恢复、列表标记、修复快照通知用例）。
- Rust：`cargo test --offline` 89 passed（`recovered` frame 现在要求 `snapshot` 并校验其形状）。
- Playwright：preview + layout 29 passed（新增备份卡片 1280/1024 布局与两个密码对话框截图：`test-results/zh-CN/backup-card-*.png`、`backup-create-*.png`、`backup-restore-*.png`）。
- 未提交、未打 tag、未发布。
