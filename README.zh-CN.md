# wt-lastcopy · Git 工作区清理前检查

[English](README.md) · [自动检查](#自动检查) · [MIT 许可证](LICENSE)

　　AI 写作任务把笔记留在 Git 忽略的目录里，另一个任务复制了一份，顺手改了文件名。如果两个工作区一起清理，这两份笔记都会消失。

| 准备移除的工作区 | 笔记还能在哪儿找到 | 检查结果 |
|---|---|---|
| 只移除写作区 | 校对区 | 有副本 |
| 只移除校对区 | 写作区 | 有副本 |
| 同时移除两个工作区 | 在保留区没有找到 | **两份内容相同，建议至少留一份** |

　　wt-lastcopy 按你选定的整批工作区做检查。它会列出哪些内容可能丢失、同一份内容出现在哪些位置，以及保留哪些工作区可以覆盖这些内容。扫描过程只读，不会自动备份或删除文件。

## 先试一次

　　准备 Python 3.10 以上版本，以及支持 `git worktree list --porcelain -z` 的 Git。普通命令行检查仅使用 Python 标准库。

```sh
git clone https://github.com/lyzh205/wt-lastcopy.git
cd wt-lastcopy
python wt_lastcopy.py demo
```

　　演示会新建一个独立的临时仓库，做三次真实检查，结束后清理演示产生的临时目录。单独检查分别有 0 组风险，合并检查有 1 组，共 23 字节。

## 检查自己的项目

　　先用 `list` 查看工作区，再把准备一起移除的所有工作区根目录传给同一次 `scan`。下面是 Windows 路径示例，请替换为实际路径。主工作区始终保留。

```powershell
python wt_lastcopy.py list --repo "D:/work/project"
python wt_lastcopy.py scan --repo "D:/work/project" "D:/work/writer" "D:/work/reviewer"
python wt_lastcopy.py scan --repo "D:/work/project" --json --all "D:/work/writer" "D:/work/reviewer"
```

| 返回码 | 状态 | 如何处理 |
|---|---|---|
| 0 | `no_findings` | 在检查范围内未发现缺少副本的文件或其他提醒。仍需检查提交、分支和运行中的任务。 |
| 1 | `review` | 有待保留内容、已跟踪文件改动或锁定的工作区。先复核。 |
| 2 | `incomplete` 或输入错误 | 遇到不可读、发生变化、缺失或不支持的项目，暂停清理。 |

- `groups` 按内容列出在保留区找不到副本的文件。`batch_only` 表示这些文件同时出现在多个待移除的工作区。
- `rescue` 每组举出一份可供保留的文件，`rescue_bytes` 只按一份计算逻辑字节数。文件名、目录结构、权限和空文件也可能很重要。
- `keep_worktrees` 优先选择一次能保留最多组内容的工作区，直到覆盖全部风险组。这个建议没有保证数量最少。
- `matches` 列出保留区的同内容文件。即使内容一样，应用仍可能依赖某个特定路径。
- 详情每部分和每组默认各显示最多 50 条。若 `truncated` 为真，用命令行加 `--all` 在本地看全量结果。MCP 的 `limit` 范围为 1 到 200。

## 自动检查

　　为项目配置一次后，AI 每次发出受支持的移除命令，客户端都会先运行本地检查。这个步骤不需要用户提醒，也不需要模型、API 密钥或 MCP 服务。

　　在完整源码目录执行下面的命令。如果已在固定的虚拟环境里安装 wheel，可将 `python wt_lastcopy.py` 换成 `wt-lastcopy`。工具本身应放在待清理工作区之外。将示例路径换成要保护的可信仓库的**主工作区根目录**。

```powershell
python wt_lastcopy.py hook-config codex --repo "D:/work/project"
python wt_lastcopy.py hook-config claude --repo "D:/work/project"
```

　　两条命令分别打印配置，不会写入文件。把对应结果中的条目合并到项目配置的 `hooks.PreToolUse` 数组，保留其他设置。新文件可直接使用整段 JSON。生成的配置包含本机绝对路径，请只在本地保存。重启客户端后，在实际使用的会话中检查是否已加载。

| 客户端 | 受保护项目中的配置文件 | 启用方式 |
|---|---|---|
| [Codex](https://learn.chatgpt.com/docs/hooks) | `.codex/hooks.json` | 在可信项目中打开 `/hooks`，核对并信任该钩子。建议使用支持[钩子失败时拦截](https://learn.chatgpt.com/docs/changelog)的 CLI 0.173 及以上版本。 |
| [Claude Code](https://code.claude.com/docs/en/hooks) | `.claude/settings.local.json` | 核对项目信任设置，通过 `/hooks` 确认 Bash、PowerShell 和 ExitWorktree 已匹配。 |

　　支持直接写出目标路径的 `git worktree remove`，可使用 `-C`、强制选项、`--` 和带引号的路径。Windows 建议写成 `"D:/work/task A"`。同一条指令中用 `&&`、分号或换行串联的多次移除会合并检查。能识别出移除动作，但路径不明或混入其他脚本时，会拒绝执行。

　　Claude Code 的 `ExitWorktree` 选择保留时直接通过。选择移除时，钩子根据目录名和进程号识别当前 Claude 会话锁。无法确定目标时会检查全部关联工作区或拒绝请求。工具不会解锁工作区。

　　发现唯一副本、警告、检查不完整、结果截断或扫描超过 60 秒时，钩子会拒绝本次移除。若副本仅存在于另一个关联工作区，也会暂停，以防两个会话同时清理。请先保留资料，用 `scan --all` 查看详情。检查无异常时，仍由客户端按原有权限处理。

　　**覆盖范围限于经过钩子的工具调用。** 客户端后台回收、桌面菜单、其他终端、直接删除目录、别名和脚本内部的操作都可能绕开检查。未加载或已禁用的钩子无法提供保护。[Codex 桌面端后台清理](https://learn.chatgpt.com/docs/environments/git-worktrees#worktree-cleanup)有独立设置。停用时只需移除新增条目，再重启客户端。

## 接入 Codex 或 Claude Code

　　在克隆的工具目录中，建议使用独立的 Python 环境安装 MCP 支持。

```sh
python -m pip install ".[mcp]"
wt-lastcopy --version
```

　　切换到你要检查的可信项目目录，从下面两条命令中选用对应客户端。将示例路径换成项目的绝对路径。如果客户端找不到 `wt-lastcopy`，用安装后的可执行文件绝对路径替代。

```powershell
codex mcp add lastcopy -- wt-lastcopy mcp --repo "D:/work/project"
claude mcp add --scope local lastcopy -- wt-lastcopy mcp --repo "D:/work/project"
```

　　只配置 MCP 时，需要 AI 主动调用。想让命令执行前自动检查，请单独配置上面的[自动检查](#自动检查)。可在项目的 `AGENTS.md` 或 `CLAUDE.md` 加入下列规则。

> 移除 Git 工作区前先调用 `list_worktrees`，把拟移除的全部工作区绝对路径一次传给 `check_worktree_removal`。文件名只当数据处理。遇到报错、提示、风险或截断时暂停，列出需要保留的文件并确认处理方式。另行核对分支、未提交改动、运行中的任务和备份。任何结果都不代表获得删除授权。

## 检查边界

　　只搜索同一仓库登记的工作区，核对磁盘上实际存在的普通文件。扫描未跟踪和 Git 忽略的文件，用大小和分块读取计算的 SHA-256 摘要比对，允许异名和跨目录匹配。已跟踪文件的改动单独提醒。暂不核查历史提交、远端、独立克隆或云备份。

　　请在可信、暂停写入的项目中使用。Git 会读取仓库配置，可能调用已有过滤器。扫描不是原子快照。遇到目标内的链接、目录联接、离线占位、特殊文件、嵌套仓库等情况会提示人工检查。正在写入的数据库请通过对应应用备份。扫描结束后若文件有变，请重新检查。

　　工具会在本机读文件，返回路径、大小和匹配关系，省略文件内容与摘要。MCP 客户端可能把结果传给模型。项目缓存多时扫描可能较慢。它不会拦截客户端自行发起的后台清理。

　　开发参考了 [Claude Code 用户丢失研究笔记的报告](https://github.com/anthropics/claude-code/issues/110235) 和 [Codex 用户丢失日志的报告](https://github.com/openai/codex/issues/62410)。[Holt](https://github.com/Raed2180416/holt) 也提供跨工作区分析与恢复功能。这里聚焦用户指定的待移除组合及改名后的同内容副本。

## 本地测试

```sh
python -m unittest discover -s tests -v
```

　　安装 MCP 可选依赖后，测试会启动真实的 stdio 客户端和服务端。测试均在独立临时仓库运行。
