# FAQ

## 组织方式

每个问题占一个「## 问题 N：…」；该问题的成因、处理、延伸细节放它下面的「### N.x」小节。共用机制只在第一次出现的问题里写清，别处引用编号。以后遇到新问题，另起一个「## 问题 N+1：…」，不要塞进现有条目。

---

## 问题 1：`$HOME/.codebuddy/bin/buddycn` 导致远程独立命令行下 `edit` heuristic 猜测失效

**归属**：CodeBuddy 的 Shell Command 安装行为，不是 `edit.py` 的 bug。

**现象**：在远程独立命令行（非 IDE 集成终端、没有 `VSCODE_IPC_HOOK_CLI`）里跑 `edit`，回退 CLI 猜中了 `~/.codebuddy/bin/buddycn`。它是 server 端代理，不是桌面 GUI CLI；缺 hook 时它直接拒绝：

```text
Command is only available in WSL or inside a Visual Studio Code terminal.
```

于是文件打不开，`edit` 的 heuristic 白猜一次。

**链路**（`edit.py`，行号以当前版本为准）：

1. `find_cli()` 依次试 `find_user_cli` → `find_remote_cli` → `find_terminal_cli` → `find_path_cli` → `$VISUAL` / `$EDITOR` → vim 兜底（`edit.py:701-709`）。
2. 独立命令行没有 hook，`find_remote_cli()` 在 `current_socket()` 门控处直接返回 `None`（`edit.py:534-535`）。这个门控本来就是防止在缺 hook 时撞上 remote-cli（见 `NOTES.md:302-304`），但它只认 `have_remote_cli()` 那种 `<安装目录>/bin/remote-cli/<产品>` 结构。
3. `~/.codebuddy/bin/buddycn` **不是**那个结构（见 1.2），门控管不到；`find_path_cli()` 按 `CODE_LIKE` 里的产品名用 `shutil.which('buddycn')` 找，正好命中它（`edit.py:377, 705`）。
4. `cli_kind()` 只看 basename，`buddycn` 判成 `code` 系（`edit.py:785-787`），于是 `file:行` 翻成 `--goto`；但被 exec 的是 `server-cli.js`，它要 hook，没有就拒。

**修复**：按 1.6 用官方 Uninstall 去掉 wrapper + 删掉 profile 里那两行。验证：独立命令行里 `command -v buddycn` 不应再是 `~/.codebuddy/bin/buddycn`；临时绕过可用 `EDIT_CLI` 显式指定真 CLI（`edit.py:656-664`）。

**当前状态**：那两行 PATH export 在 `~/.profile:33-34` / `~/.bashrc:133-134` 已是注释状态，所以触发条件暂时不成立；wrapper 仍在，状态文件仍是 `done`，下次装回来会复发。

### 1.1 `~/.profile` / `~/.bashrc` 为什么会多出 CodeBuddy 的 PATH 行？

CodeBuddy 服务端内置的 **Shell Command** 功能写的，不是 AI 助手改的。服务端 `out/server-main.js`（模块 `out-build/vs/server/node/codebuddyShellCommandChannel.js`）里：

- `WW()` 追加：
  ```sh
  # Added by CodeBuddy - shell command
  export PATH="$HOME/.codebuddy/bin:$PATH"
  ```
- `k0e()` 决定写哪些文件：检测到 bash 或 `~/.bashrc` 存在 → 写 `~/.bashrc`，再写 `~/.bash_profile` / `~/.bash_login` / `~/.profile` 中第一个存在的。本机是 `~/.bashrc` + `~/.profile`，所以一次改两个。

判重看的是文件里是否含 `.codebuddy/bin` 子串，不看那行是否被注释。

### 1.2 `~/.codebuddy/bin/buddycn` 是什么？和 `bin/remote-cli/buddycn` 什么关系？

一个 sh 包装脚本：

```sh
#!/usr/bin/env sh
# codebuddy-remote-shell-command: installed by "Shell Command: Install 'buddycn' command in PATH" from a Remote-SSH window; a newer server rewrites it when it starts.
exec "<server>/node" "<server>/out/server-cli.js" buddycn 5.0.0 <commit> buddycn "$@"
```

它 exec 的是 `server-cli.js`，和 server 自带 `bin/remote-cli/buddycn` 指向同一份 CLI，但**路径结构不同**：`have_remote_cli()` 要求目录名是 `remote-cli` 且上两级有可执行 `node`（`edit.py:481-492`），`~/.codebuddy/bin` 不满足，所以 `find_remote_cli()` 和 `cli_kind()` 的结构判据都认不出它——只剩 basename `buddycn` 会命中产品名扫描。

### 1.3 什么时候会写配置 / 装 wrapper？

服务端日志 `~/.codebuddy-server-cn/.5.0.0-*.log*` 里的 `[ShellCommand]` 记录：

- 每次客户端连上都会调 `ensure`，通常是 `ensure ...: upToDate`，不写文件。
- 只有 wrapper 不存在或内容不指向当前 server（升级 / 被删 / 状态丢失）时才变 `installed` / `refreshed`：写 wrapper、追加 PATH 行，并把 `~/.codebuddy/remote-shell-command.json` 写成 `{"autoInstall":"done"}`。
- 本机 2026-12-11 14:58:39 出现过一次 `installed`：

```text
[14:54:05] [ShellCommand] ensure /home/dongjq/.codebuddy/bin/buddycn: upToDate
[14:58:39] [ShellCommand] ensure /home/dongjq/.codebuddy/bin/buddycn: installed
```

### 1.4 把那两行注释掉就够了吗？

对「不再重复追加」够用：`WW()` 判重看 `.codebuddy/bin` 子串，注释行里仍有这个子串。但 wrapper 和注释行都还在，不算清干净；要彻底不再生成走 1.6。

注意：这条只适用于远端服务端的 `WW()` 子串判重。本机桌面端还有另一套 `xd()` 整块判重，单纯注释会失效，见问题 2.3。

### 1.5 `command -v buddycn` 指向 stable 的 `bin/remote-cli/buddycn`，这个 PATH 哪来的？

与 1.1 是两套机制：

- 服务端 `server-main.js` 的 `JI()` 构建 extension host 环境时把 `<appRoot>/bin/remote-cli` 前置到 `PATH`。
- 集成终端由 shell integration 注入，`~/.codebuddy/shell-snapshots/session-*.sh` 里也有 `export PATH="<stable>/bin/remote-cli:..."`。
- 与用户自己的 fish / bash 配置无关：干净环境下起 fish 登录 shell，`command -v buddycn` 找不到。

### 1.6 怎么清掉 `~/.codebuddy/bin/buddycn`？

命令面板执行官方 Uninstall：

```text
Shell Command: Uninstall 'buddycn' command from PATH
```

对应服务端 `T0e()`：把 `~/.codebuddy/remote-shell-command.json` 写成 `{"autoInstall":"declined"}` 并删除 wrapper。之后 `ensure` 返回 `declined`，不再安装、不再改配置。

Uninstall **不会**删 1.1 已追加的两行，需手动清理（当前为注释状态，直接删掉）：

- `~/.profile:33-34`
- `~/.bashrc:133-134`

手动替代（推断，未实测）：把状态文件写成 `{"autoInstall":"declined"}` 并删除 wrapper，等价于 `T0e()`。注意 `R0e()` 只认 `"done"` / `"declined"`，JSON 写错会被 catch 吞掉；只删 wrapper 不改状态，下次 `ensure` 会再装回来。

### 1.7 Uninstall 后 IDE 终端里 `buddycn` 还能用吗？

按代码推断是能（未实测卸载后的实际表现）。1.5 的 `remote-cli` PATH 来自 server 的 extension host 环境 + shell integration，不受 Shell Command 安装控制；`T0e()` 只删 wrapper、写 declined 状态。所以：

- CodeBuddy 终端里 `command -v buddycn` 仍指向 stable 的 `bin/remote-cli/buddycn`（**有 hook**，是 `find_remote_cli()` 能正确认出的结构）；
- 普通 ssh / 干净登录 shell 里没有 `buddycn`——正是 1.5 与 1.2 的差别，也正是这个问题消失的条件。

---

## 问题 2：本机 macOS 也有 `~/.codebuddy/bin/buddycn`，但和问题 1 不是一回事

**归属**：CodeBuddy 桌面端 Shell Command 静默安装，不是远程 server wrapper。

**现象**：本机 `~/.codebuddy/bin/buddycn` 是指向 `<appRoot>/bin/code` 的 symlink（普通用户属主），不是 1.2 的 sh wrapper；`command -v buddycn` 实际命中用户手动建的 `/usr/local/bin/buddycn`。所以 `edit` 的 heuristic 不会撞到缺 hook 的 `server-cli.js`。

### 2.1 什么时候装的

- 2026-09-16 15:34:54（birth = mtime = ctime）：首次启动 App 约 4 分钟后、手工建 `/usr/local/bin/buddycn` 后约 2 分钟，由 `installShellCommandSilently()` 以普通用户身份 `symlink()` 创建。
- symlink 属主是普通用户，排除了命令面板的提权安装（那条走 osascript，会是 root 属主）。
- 当天日志未留存（App 日志最早 2026-12-09），具体 UI 触发推断为首次打开 IDE 终端 / shell integration。

### 2.2 为什么 `~/.profile` / `~/.bashrc` 没动

- 桌面端 `ensurePathInShellConfig()` 按 `$SHELL` 选文件：本机 `UserShell=/bin/zsh`，只写 `~/.zshrc`；只有 bash 才选 `~/.bash_profile` / `~/.bashrc`。
- 配置和 symlink 是一次性静默安装做的，后续 `xd()` 有模块级缓存 `_t` / `Je`，同一 pty host 进程不再重试；不会周期性同步到用户配置。

### 2.3 注释掉为什么还会再写，怎么挡住两套判重

- `ensurePathInShellConfig()`（`main.js`）：只要文件含 `/Users/Jacques/.codebuddy/bin` 子串就跳过，注释行能挡住它。
- `xd()`（`ptyHostMain.js`）：要求整块原文存在才算已配置：
  ```sh
  # Added by CodeBuddy CN
  export PATH="/Users/Jacques/.codebuddy/bin:$PATH"
  ```
  单纯给 export 行加 `#` 会失去匹配，下次新 pty host 进程会再追加未注释版本。
- 当前做法：用不执行分支保留整块原文，让两套判重都命中：
  ```sh
  if false; then
  # Added by CodeBuddy CN
  export PATH="/Users/Jacques/.codebuddy/bin:$PATH"
  fi
  ```
  实测 `source ~/.zshrc` 后 `PATH` 不含 `~/.codebuddy/bin`，`command -v buddycn` 仍是 `/usr/local/bin/buddycn`。注意这套依赖 App 当前文案；文案变了需按新块再包一层。
