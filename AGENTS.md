# AGENTS.md

## 项目约定
- 单文件 Python CLI（`edit.py`）：运行期零第三方依赖，用系统 `python3` 跑；dev 依赖（ruff / mypy）由 uv 管理、版本钉在 `uv.lock`，命令一律 `uv run`。
- 需要 Python 3.10+（token 分派用 `match`，PEP 634），不要为兼容更低版本改回 if/elif。
- 开发入口是 `Justfile`：`just check`（= `lint` + `test`）为提交前门禁；测试有两摊，都要跑 —— `uv run python edit.py --self-test`（docstring 里的 doctest）与 `uv run python test_edit.py`（unittest，假窗口 / 假 CLI，不碰真实 IDE）。
- `tools/capture_cli.py` 的 doctest 不在 `just test` 里，改动它时手动跑 `uv run python3 -m doctest tools/capture_cli.py`。
- 只用 `ruff check`，**不跑 `ruff format`**：仓库故意保留魔尾逗号与等号对齐，全量重排会打散它们（理由见 README「开发」）。
- 改 CLI 选项/行为时同步：`edit.py` 头部 docstring（即 `edit --usage` 的输出）、`README.md`；涉及协议、取舍或实测结论时补 `NOTES.md`；触及报文时对照 `fixtures/protocol.json` 与 `ProtocolFixtureTest`。
- UTF-8 / LF。

## 改动与提交节奏
- 改完先解释：改了哪些文件哪些位置、为什么、影响范围（直连 socket / 退回 CLI / `--init` / `--wait` 等哪条路径）、验证情况（ruff / mypy / `--self-test` / `test_edit.py` / 未验证项）。
- 未经用户明确说「请提交」，不执行 `git add` / `git commit` / `git commit --amend`，不自行拆分提交。
- 实现一次只做一小步，便于回滚和定位；修复类改动走最小 diff。

## 代码审查流程
用户说「请审查」时，全程只读：不 `git add` / commit / 改文件 / `git restore` / 跑格式化。
1. 先看 `git --no-pager diff --cached`（`git show :edit.py` 看完整暂存版本），用 `git status --short` 确认未跟踪文件；index 为空则先问用户审哪部分，或只读查看 `git diff`。
2. 核对实现：读 `edit.py` 与 `test_edit.py`，跑 `just check`（或按需拆成 ruff / mypy / `--self-test` / `test_edit.py`），说明未跑项及原因。
3. 结论：有「必须改」→ 需修改后再提交；否则 → 可以提交，并说明依据。
4. 问题分级：必须改（阻塞）/ 建议改 / 可后续，写清文件行号、问题、影响面。
5. 不阻塞的问题单独给后续提交日志；用户没让提交就不执行。

## 提交日志规范
- 中文（字段名、类名、代码标识保留原文）。
- 标题 `类型(范围): 简述`，不超过 50 字；类型限 `feat / fix / docs / refactor / test / chore / perf`；范围一般用 `edit`，涉及抓包/快照用 `fixtures`。
- 空行后 1~2 行总结：为什么改、影响哪些环节，不能只留标题。
