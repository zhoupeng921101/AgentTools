# ccaudit — Claude Code 上下文审计工具

一个零依赖的本地网页工具,审计 Claude Code 会话的上下文:每段内容**从哪来、何时进来、为何进来、是否可信、占多少 token**。选会话后**实时读取解析**(不预生成网页)。只需 **Python 3**(纯标准库,无 pip/npm),离线可用。

## 三种数据源,各补一块盲区

| 源 | 看到什么 | 看不到什么 |
|---|---|---|
| **transcript**(默认) | 对话侧:prompt、assistant、工具 I/O、压缩摘要 | system prompt、工具 schema、注入的触发时机 |
| **proxy**(全量负载) | 上面 + **system prompt + 每个工具 schema**(发给模型的真实负载) | 「何时/为何」注入 |
| **hooks**(溯源) | **何时/为何**:CLAUDE.md 加载、斜杠命令展开、压缩触发(手动/自动)、工具时序 | 段的完整内容(只记触发) |

三者互补:proxy 给「结果」(上下文里有什么),hooks 给「触发」(为什么会有)。

## 快速开始 / 重要

**不要直接双击 `index.html`**——它需要本地服务才能读会话、才能发请求(`file://` 下浏览器会拦截)。请运行服务,再打开它打印的 `http://...` 地址。

- **Windows**:双击 `run-demo.bat`(样例)或 `run.bat`(真实数据),会自动开浏览器。
  或命令行:进入 `ccaudit` 文件夹 → 地址栏输入 `cmd` 回车 → `python server.py --demo`(命令也可能是 `py`)。
- **macOS / Linux**:`./run.sh --demo`(样例)或 `./run.sh`(真实数据)。
  或:`python3 server.py --demo`。

服务启动后访问 `http://127.0.0.1:7842/`。

## 1. 审计已有会话(transcript)

```bash
python3 server.py --demo     # 自带样例(含 proxy + hooks 演示)
python3 server.py            # 真实 ~/.claude/projects(或 $CLAUDE_CONFIG_DIR)
```

打开终端打印的地址(默认 http://127.0.0.1:7842/)。

## 2. 抓全量上下文(proxy)

```bash
python3 proxy.py                                   # 1) 捕获代理(默认落盘 ./captures)
ANTHROPIC_BASE_URL=http://127.0.0.1:7843 claude    # 2) 让 Claude Code 走代理
python3 server.py --captures-dir captures          # 3) 审计界面多出 proxy 会话
```

代理对每次 `/v1/messages` 落盘完整快照,响应**原样流式透传**(不缓冲、不改写),解析真实 token 用量。同对话多次调用按「首条用户消息」归为一个会话。proxy 会话顶部横幅变绿(Full payload),多出 system prompt / tool schemas 指标。

## 3. 记录何时 / 为何注入(hooks)

```bash
python3 hooks/install_hooks.py            # 只打印要加进 settings.json 的片段(不改动)
python3 hooks/install_hooks.py --write    # 自动并入 ~/.claude/settings.json(幂等、非破坏)
#   --project DIR 写到 DIR/.claude/settings.json;--uninstall 移除
```

之后照常用 Claude Code,钩子会把每个生命周期事件(SessionStart、UserPromptSubmit、**UserPromptExpansion**、**InstructionsLoaded**、PreToolUse/PostToolUse、**PreCompact/PostCompact** 等)记到 `hooks-log/<session_id>.jsonl`。再:

```bash
python3 server.py --hooks-dir hooks-log
```

有钩子日志的 transcript 会话会带 `hooks` 标记,多出「**溯源 hooks**」标签页,按时间显示每次上下文变化的触发——其中 **CLAUDE.md 加载** 和 **斜杠命令展开** 只有这里看得到(transcript 和负载里都没有独立痕迹)。

钩子脚本是**纯观察者**:只写日志,stdout 永远为空(否则会被当成上下文注入),任何错误都 exit 0,绝不阻塞或改变你的会话。

## 五个视图

时序 timeline(真实上下文占用曲线 + 事件流)· 结果 composition(来源占比/信任画像/缓存)· 关系 graph(prompt→工具定义→调用→结果→外部目标的溯源 DAG)· 表格 table(可排序/筛选)· 溯源 hooks(何时/为何)。颜色统一编码来源,红色=不可信(web/MCP 结果,注入面)。

## 安全与隐私

- proxy 与 hooks 都只在本机处理**你自己的**流量。
- **API key 等鉴权头不写入任何快照**(代理已断言);但快照/日志含 prompt、代码、命令输出等敏感内容。
- `captures/` 和 `hooks-log/` 应加进 `.gitignore`,用完可删。

## token 精度

每轮/每次调用的「上下文总量」是**精确值**(`usage.input_tokens` 等);每段 token 是**估算值**(≈ 字符数/4),用于看占比,非计费数。

## 文件

- `server.py` — 合并 transcript/proxy/hooks 三源;`/api/session?id=&source=` 按需解析。
- `parser.py` / `proxy_parser.py` / `hooks_parser.py` — 三种源各自的审计模型解析。
- `proxy.py` — 透传捕获代理(流式、不存密钥)。
- `hooks/cc_hook.py` — 观察者钩子;`hooks/install_hooks.py` — 打印/并入 settings 的安装器。
- `static/index.html` — 单文件仪表盘(原生 JS + SVG,离线)。
- `make_sample.py` — 生成样例(transcript + proxy + hooks,均含注入式 untrusted 内容)。
