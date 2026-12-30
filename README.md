# MyAgent

这是一个用于学习 Agent 机制的 Python 本地 coding agent。先完成可靠的单 Agent，再逐步实现 Hooks、Todo、Skills、上下文管理、子 Agent、MCP 和任务协作。

构建顺序和每阶段验收见 [Myagent_plan.md](Myagent_plan.md)。原平台方案保存在 [docs/archive/](docs/archive/Myagent_plan_before_learning_mvp.md)。

## 开发环境

项目要求 Python >=3.11；当前开发环境使用 Python 3.15.0。虚拟环境放在项目根目录 `venv`。

```powershell
python -m venv venv
.\venv\Scripts\python.exe -m pip install -e ".[dev]"
.\venv\Scripts\python.exe -m pytest -q
.\venv\Scripts\python.exe main.py --help
```

也可以激活环境后使用 `python` 和 `myagent`：

```powershell
.\venv\Scripts\Activate.ps1
```

如果 PowerShell 限制执行激活脚本，直接使用上面的 `venv\Scripts\python.exe` 即可，不必修改全局执行策略。

## 配置模型

复制 `.env.example` 为 `.env`，配置一个 Provider。不要提交 `.env`。

- MiniMax：`MYAGENT_PROVIDER=minimax`，设置 `MINIMAX_API_KEY`，按所用模型配置 `MINIMAX_MODEL`、`MINIMAX_BASE_URL`。
- Qwen：`MYAGENT_PROVIDER=qwen`，设置 `QWEN_API_KEY`，可设置 `QWEN_MODEL`、`QWEN_BASE_URL`。
- DeepSeek：`MYAGENT_PROVIDER=deepseek`，设置 `DEEPSEEK_API_KEY`。默认模型为 `deepseek-flash`，默认地址为 `https://api.deepseek.com`，可通过 `DEEPSEEK_MODEL` 和 `DEEPSEEK_BASE_URL` 覆盖。工具调用后的请求会保留原始助手消息中的 `reasoning_content`。见 [DeepSeek 官方配置](https://api-docs.deepseek.com/) 和 [思考模式](https://api-docs.deepseek.com/guides/thinking_mode/)。

未指定 `MYAGENT_PROVIDER` 时默认使用 MiniMax，不会根据其他厂商的 Key 自动切换。所选厂商的 Key 未配置或只有空白时，启动会提示 `.env` / 环境变量配置方式并以状态码 2 退出，不发送模型请求。模型名和地址也不能为空。

新增厂商时，实现 `LLMProvider`，在 `myagent/providers/registry.py` 注册 `ProviderSpec`（厂商名、环境变量前缀、默认模型、默认地址和工厂路径）。配置加载和运行时创建共用注册表，无需修改 Core 或增加厂商判断分支。配置的模型必须支持当前适配器使用的原生工具调用协议；程序不会自动检测模型能力。流式和文本工具协议尚未实现。

Qwen Provider 已使用 `deepseek-v4.1-flash-1017` 在临时 Git 仓库通过真实 API 验收。其他模型或端点组合需单独验证。见 [S2 验收记录](Myagent_plan.md#6-s2-交付与验收)。

```powershell
.\venv\Scripts\python.exe main.py --workspace . --mode plan "阅读项目并解释入口"
.\venv\Scripts\python.exe main.py --workspace . --mode build
```

REPL 连续输入沿用当前会话；`:new` 创建新会话，`:help` 显示命令，`:quit` 退出。
当前会话只保存在内存中，退出程序后不能恢复。

## 项目指令与环境提示

默认通过 `build_agent()` 组装时，系统提示词由 `myagent/prompting.py` 生成，包含基础行为要求、实际 OS、绝对工作区路径、运行模式和 Shell 可用性。启用本地 Shell 时明确说明命令语法、逐次审批以及没有 OS/网络/环境变量隔离。

启动时只加载指定工作区根目录的 `AGENTS.md`，不读取父目录或递归扫描子目录；首版暂不支持嵌套指令继承。该文件为 UTF-8 文本（支持 BOM），最多 32 KiB。缺失时可正常启动；超限、编码错误、读取失败或不安全路径会明确报错，不静默截断。加载同时经过 `WorkspaceResolver` 和 `PermissionEngine`；链接不能越出工作区、指向敏感文件或绕过实际目标的读权限。

项目指令不能扩大工具权限，也不能改变实际执行能力；用户明确任务优先于项目约定。提示词在 Agent 创建时生成一次，同一实例的多轮任务和新会话使用同一份快照。修改指令后应重新创建 Agent 或重启 CLI。直接构造 `Agent` 的嵌入调用仍使用基础提示词，可显式传入自行组装的 `system_prompt`。

## 文件与命令权限

`plan` 只暴露读取、搜索和 Git 观察工具；`build` 增加文件编辑，每个目标文件须获得审批。
敏感路径和工作区外路径受到文件工具的应用层检查；这不是 OS 级沙箱。

`glob` 使用 `list` 权限列出文件名，包括 `.env` 和 `.env.*`。显式的 `list DENY` 或 `read DENY` 会隐藏对应路径及其别名。敏感目录中的文件仍会被过滤。

`read_file` 读取敏感文件时逐次请求确认，声明名称和链接目标都参与检查。批准后，内容会进入会话历史并发送给当前模型。JSON 模式下可用 `--approval-mode interactive` 开启终端审批。`grep`、文件修改、项目指令加载和 Git 自动观测继续排除敏感路径。

文件授权统一由 `security/file_access.py` 处理：先规范化声明路径，再与解析后的实际目标分别检查。文件规则也会规范化，按相对或绝对形式匹配；`file.txt`、`./file.txt` 和等价的绝对路径不会因写法不同得到不同结果。对于同一个规范路径，明确拒绝优先，否则采用最后匹配的规则；链接名和目标各自判定，任一拒绝即拒绝。需要询问时，提示会展示规范化的别名及解析后的目标。Shell 和搜索表达式等非文件路径规则保持原有匹配方式。

读取、编辑、写入和补丁通过 `FileTool.file_resources()` 声明文件目标，由执行器在执行前统一授权；补丁会先检查整批目标的明确拒绝，再询问审批。普通工具继续使用 `resources()`。搜索表达式保留独立授权，每个匹配文件再做声明路径和实际目标授权；被拒绝文件及其别名不会返回或读取。项目指令加载复用同一授权入口。

一次工具调用内，同一解析后规范路径的同类操作只询问一次，批准和拒绝结果都会保留至该调用结束；拒绝后改用允许的别名也不会撤销本次拒绝。新别名仍要检查明确拒绝，读取决策不能当作编辑决策。决策不会跨调用或会话复用。执行前复核路径，在复核时发现目标变化则失败，不自动批准新目标。直接调用内置文件工具也会检查文件权限。

上述授权绑定的是规范路径，不是操作系统文件句柄；不同硬链接路径不会按同一个文件对象去重。复核仍是应用层检查，不能消除检查与文件操作之间的全部竞争窗口，也不限制 Shell 内部的文件访问。

Shell 默认关闭。需要运行命令时，请在练习工作区显式启用：

```powershell
.\venv\Scripts\python.exe main.py --workspace . --mode build --allow-unsandboxed-shell
```

本地后端使用 `subprocess`，不隔离文件系统、网络或继承的环境变量。Windows 使用 cmd.exe 语法。
每个命令都需本次审批。
JSON 事件模式只接受一次性任务，默认不进行交互审批，需审批的操作默认拒绝：

```powershell
.\venv\Scripts\python.exe main.py --json-events --mode plan "解释项目结构"
```

输出格式和审批方式可以独立选择。`--approval-mode` 支持：

- `auto`（默认）：普通文本模式询问审批；JSON 模式拒绝需要询问的操作。
- `interactive`：包括 JSON 模式在内，均可通过终端逐次审批。
- `deny`：不询问，拒绝所有需要询问的操作；规则明确允许的读取等操作仍可执行。

交互审批要求 stdin 和 stderr 都连接终端；否则不读取输入，需要询问的操作直接拒绝。审批提示写入 stderr，JSON 事件继续写入 stdout。输入 `y` 或 `yes` 仅批准本次操作，其他回答或输入结束（EOF）均拒绝。

```powershell
.\venv\Scripts\python.exe main.py --json-events --approval-mode interactive "创建一个示例文件" > events.jsonl
```

该命令将 JSON 事件保存到文件，审批仍在终端进行。不要合并 stderr 到 stdout，否则审批提示会混入 JSON 输出。这是终端审批，尚不提供程序间的 JSON 审批请求/响应协议。

## 工具结果展示

普通终端默认每次工具调用显示一行摘要。读取文件时显示路径和行范围，搜索时显示已收集的匹配数或文件数，修改时显示变更数量。失败时显示错误原因，长错误会缩短为一行。

```text
[read_file] 成功  myagent/core.py  第 80–100 行  正文已省略
[grep] 成功  2 条匹配  正文已省略
```

启动时加上 `--verbose-tools` 可在摘要后展开工具返回的正文。交互模式和一次性任务都支持。

```powershell
myagent --mode plan --verbose-tools
myagent --mode plan --verbose-tools "读取 myagent/core.py 的第 80 到 100 行，解释工具调用流程"
```

「正文已省略」表示终端收起了正文。「工具结果已截断」表示工具触及输出或搜索上限，模型收到的结果可能不完整。展示选项只影响普通终端。JSON 模式的 `tool_completed.data` 保留 `call_id`、`is_error` 和 `content`，新增 `name` 和 `metadata`。会话和模型继续使用工具实际返回的内容。

## 工具执行日志

启用 `--log-tools` 后，每次工具通过参数校验和执行前授权时，会向 stderr 写入 `before_tool` 和 `after_tool`。日志记录工具名和调用 ID，结束记录还包含耗时和状态（`success`、`error` 或 `cancelled`）。JSON 事件仍写入 stdout。

```powershell
.\venv\Scripts\python.exe main.py --json-events --log-tools --mode plan "读取 README.md 并概括项目目标"
```

执行前被拒绝的请求仍有原来的工具请求和结果事件，只有进入工具执行的调用才有 Hook 日志。耗时从前置 Hook 执行结束后开始计量。嵌入项目时，可以通过 `build_agent(..., tool_hooks=(callback,))` 注册受信任的 Python 回调。回调只接收执行元数据，返回值会被忽略，普通回调异常会记录警告并继续处理工具结果。

## 文件修改与冲突检查

`read_file` 在正文和元数据中返回完整文件原始字节的 SHA-256（`sha256`），即使只请求部分行也一样。`edit_file` 和 `write_file` 可以传入 `expected_hash`：

- 64 位 SHA-256：要求当前内容与上次读取一致，否则返回 `conflict`，提示重新读取。
- `"missing"`：要求目标不存在，适合 `write_file` 创建新文件；已有空文件也不会被当作不存在。
- 省略：兼容原有调用，不检查更早的读取版本；仍检查本次准备和提交之间的内容变化。需要保护读取后的用户改动时，应使用 `expected_hash`。

哈希按原始字节计算，换行符和 BOM 均参与。编辑按 UTF-8 文本精确匹配，未修改部分的换行保持原样。每次提交使用目标目录内的唯一临时文件，关闭后替换，正常失败或中断时尝试清理；不会复用或覆盖旧的固定临时文件。

`apply_patch` 的每项操作必须明确提供 `kind`（`edit` / `write`）、`path` 及对应参数。预检会在内存中按顺序模拟，同一文件上的后续操作使用前一步的结果。每项 `expected_hash`（如果提供）都与该文件在本批补丁中的初始磁盘快照比较，因此同一文件可重复传入 `read_file` 给出的初始哈希。若文件起初不存在，对它的多项操作也可都传 `"missing"`；后续 `edit` 仍要求前序操作已在内存中创建文件。提交前仍检查磁盘内容是否偏离初始快照。

例如先创建再编辑同一文件，只会提交最终的 `hello agent` 内容一次：

```json
{"operations": [
  {"kind": "write", "path": "example.txt", "content": "hello\n", "expected_hash": "missing"},
  {"kind": "edit", "path": "example.txt", "old_string": "hello", "new_string": "hello agent"}
]}
```

预检失败不会修改文件、创建目录或临时文件。预检成功后按文件逐个提交；发生 I/O 错误或冲突时，正文和 `modified_files` 元数据报告已提交的文件，不自动回滚。无内容变化的文件不替换、不计入已修改文件。

这是乐观并发检查，不是文件锁或操作系统级 compare-and-swap；最后一次检查与替换之间仍有外部写入竞争窗口。多文件提交不具备事务原子性，提交阶段失败可能留下已提交文件或已创建目录。

## 每次任务的 Git 变更摘要

每次 `Agent.run()` 都单独记录工作区的 Git 基线，包括 REPL 中的每次追问。成功、失败或取消时，终端会显示任务前已有的改动、运行期间观察到的变化，以及文件工具确认写入的路径。JSON 模式在对应的 `task_completed`、`error` 或 `task_cancelled` 事件中提供 `data.git_changes`；Python 调用可读取 `AgentResponse.git_changes`。

- `preexisting`：任务前已有的已暂存、未暂存或未跟踪文件。
- `changed_during_run`：前后快照存在差异的文件。除了状态码，还比较暂存条目与工作树内容指纹，因此 `M → M` 也能识别。同一文件可能同时出现在这两组。
- `agent_written`：当前任务的文件工具确认写入的路径，包括部分成功的补丁。该组独立于净变化；运行期间观察到的其他变更也可能来自外部编辑器或命令。

观察只读，不改变暂存区或用户文件，不会弹出文件审批。摘要只发布已允许读取的工作区路径，不附正文，也不会加入模型消息历史。`status` 为 `available`、`partial` 或 `unavailable`，后两者附原因；无法获取 Git 快照不会让任务失败。范围以 Git 报告的变更为准，不递归观察子模块，不跟随符号链接读取内容；权限、文件类型及扫描上限可能使结果不完整。前后快照也不能捕获过程中已恢复的变化。

## 从哪里阅读代码

1. `protocol.py`：规范化消息、工具调用、结果和事件。
2. `session.py`：内存历史与会话 ID。
3. `core.py`：追加消息、请求模型、执行工具、继续或停止。
4. `tools/executor.py`：校验参数、逐资源授权、执行与错误返回。
5. `providers/`：MiniMax 使用 Messages API，Qwen 和 DeepSeek 共用 Chat Completions 适配器。
6. `cli/repl.py`：会话切换、审批入口和事件展示。

不需要 API Key 的完整练习：

```powershell
.\venv\Scripts\python.exe -m pytest tests/test_workflow.py -q
```

该练习使用脚本代替模型决策，实际读取文件、运行本地 Python 检查，经历检查失败、编辑失败、修正和检查通过，再进行追问。它验证执行机制，不证明真实模型的任务完成能力。

空回复、截断和不完整的工具批次会使任务返回未完成，并保留 Git 摘要。单次 CLI 调用遇到这些情况时返回退出码 `1`。任务正常结束后，仍需结合测试或其他验收结果判断用户目标是否达成。

已知后续工作包括嵌套项目指令和持久会话。当前进度与下一项工作见 [项目计划](Myagent_plan.md#当前进度)。文件修改仍有上述并发竞争窗口及多文件部分提交限制。
