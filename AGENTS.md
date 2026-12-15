## 本机生产 Worker

- 本机生产运行在独立 Windows 服务 `Mar2GameWorker`（13372），仓库开发用 13371。详见 [Windows 生产部署与更新](docs/Windows生产Worker.md)。
- 按用户要求，开发、测试和 Git 提交均不授权上线。Worker 运行代码或依赖开发完成并测试通过后，先执行 `scripts/deploy_windows.py` 只读预检，列出当前生产版本、候选提交、全部待发改动、测试结果及重启影响，主动在对话中询问“是否将此版本发布到本机生产 Worker？”。提供“暂不发布”和“确认发布”选项。仅分析、尚在开发、用户已要求暂缓或无运行差异时不发起发布。
- 必须等用户明确确认本次候选版本后，才能更改生产依赖、配置、代码或为发布重启服务。未回复、仅要求提交或之前版本的确认都不算授权。用预检记录的完整提交号执行 `scripts/deploy_windows.py --apply <已确认的完整提交号>`，不要在执行时动态取 HEAD 或自行代替用户确认。若候选版本发生变化，重新测试并询问。队列忙时不强制重启。完成后核对版本、服务、隧道和队列。
- 保留生产配置、凭据、SQLite 和日志。无需同步纯文档改动。交付时明确区分代码提交、本机部署和远程 Java 发布状态。

<!-- gitnexus:start -->
# GitNexus — Code Intelligence

This project is indexed by GitNexus as **id-game-distribution-python-workers** (378 symbols, 692 relationships, 12 execution flows).

> Index stale? Run `node .gitnexus/run.cjs analyze --index-only` from the project root — it auto-selects an available runner. No `.gitnexus/run.cjs` yet? Bootstrap with `npx`, `bunx`, or `pnpm dlx` — e.g. `bunx gitnexus@latest analyze` (npm 11 npx crash; #1939).

## Always Do

- **MUST run impact before editing.** Use `impact({target: "symbolName", direction: "upstream"})` or `node .gitnexus/run.cjs impact "symbolName" --direction upstream --repo .`; report callers, processes, and risk. Never substitute grep for graph analysis.
- **MUST analyze graph changes before committing.** Use `detect_changes({scope: "all"})` (MCP) or `node .gitnexus/run.cjs detect-changes --scope all --repo .` (CLI fallback). `partial: true` or `truncated: true` is not a clean check — a zero means unseen, not unaffected; re-run it. For regression review: `detect_changes({scope: "compare", base_ref: "main"})` or `node .gitnexus/run.cjs detect-changes --scope compare --base-ref "main" --repo .`.
- MUST warn on HIGH/CRITICAL `risk` pre-edit; never use `riskSharedAxes` to waive a HIGH/CRITICAL `risk` warning. Compare File/symbol: MCP File omits axes; Graph-RAG expands File.
- **MUST treat `risk: UNKNOWN` as unresolved, not as low.** An empty caller set is not evidence the symbol is unused — it can also mean the callers are not resolvable by the index (plain-object property access, dynamic dispatch, cross-language calls). `impact` pairs `UNKNOWN` with a `riskNote` saying so. Confirm with a text search before treating the symbol as safe to change or delete; do not proceed on the strength of a zero.
- **MUST use `query({search_query: "concept"})` for concepts/flows, `context({name: "symbolName"})` for a named symbol, or `impact` for blast radius, on read-only callers, dependencies, imports, or execution flow.** Graph first; text search only for empty/`UNKNOWN`/literals.
- For security review, `explain({target: "fileOrSymbol"})` lists taint findings (source→sink flows; needs `analyze --pdg`).

## Never Do

- NEVER edit a function, class, or method before MCP/CLI impact analysis.
- NEVER ignore HIGH or CRITICAL risk warnings from impact analysis, and never read `UNKNOWN` as an all-clear — it means the walk could not answer, which is the one verdict that requires confirming by other means.
- NEVER rename symbols with find-and-replace — use `rename` which understands the call graph.
- NEVER commit before MCP/CLI graph change analysis.

## Resources

| Resource | Use for |
| --- | --- |
| `gitnexus://repo/id-game-distribution-python-workers/context` | Codebase overview, check index freshness |
| `gitnexus://repo/id-game-distribution-python-workers/clusters` | All functional areas |
| `gitnexus://repo/id-game-distribution-python-workers/processes` | All execution flows |
| `gitnexus://repo/id-game-distribution-python-workers/process/{name}` | Step-by-step execution trace |

## CLI

| Task | Read this skill file |
| --- | --- |
| Understand architecture / "How does X work?" | `.claude/skills/gitnexus-exploring/SKILL.md` |
| Blast radius / "What breaks if I change X?" | `.claude/skills/gitnexus-impact-analysis/SKILL.md` |
| Trace bugs / "Why is X failing?" | `.claude/skills/gitnexus-debugging/SKILL.md` |
| Rename / extract / split / refactor | `.claude/skills/gitnexus-refactoring/SKILL.md` |
| Tools, resources, schema reference | `.claude/skills/gitnexus-guide/SKILL.md` |
| Index, status, clean, wiki CLI commands | `.claude/skills/gitnexus-cli/SKILL.md` |

<!-- gitnexus:end -->
