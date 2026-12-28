# compose-hot-reload-proxy

This repository is also a Claude Code plugin marketplace. Plugins: `compose-hot-reload-proxy` (this page) and [android-mcp](plugins/android-mcp/README.md).

It also has a one-line [Claude Code installer for Termux](install-claude-termux.md).

The [Compose Hot Reload](https://github.com/JetBrains/compose-hot-reload) MCP server (`./gradlew hotMcpServer`) only sees the app started from the folder it runs in, so its documented `.mcp.json` entry works only when the MCP client was started inside that project.

This proxy is registered once and works from any folder. It adds one tool, `use_project`, which starts the documented command in the folder you name. Every other MCP message is passed through unchanged, so you get the plugin's own tools (`status`, `reload`, `take_screenshot`, `get_semantic_tree`, `click`, …).

| | Plugin's `.mcp.json` | This proxy |
|---|---|---|
| Command | `./gradlew --no-daemon --quiet --console=plain hotMcpServer` | `python3 compose_hot_reload_proxy.py` |
| Which project | the folder the MCP client started in | `use_project(path, task)`, any time, as often as needed |
| Several projects or worktrees | one client session per folder | one registration; each session or subagent picks its own folder |

Needs Python 3.9 or newer (standard library only; the macOS built-in `/usr/bin/python3` works) and a project that applies the Compose Hot Reload Gradle plugin.

## Register

Claude Code, as a plugin:

```sh
claude plugin marketplace add safeuq/ai-tools
claude plugin install compose-hot-reload-proxy@ai-tools
```

Or register the script yourself, e.g. to pass `--project` or `--task`:

```sh
claude mcp add --scope user compose-hot-reload -- python3 /path/to/compose_hot_reload_proxy.py
```

Add `-e JAVA_HOME=…` when the project needs a particular JDK for Gradle.

Any other MCP client: a stdio server with that command.

## Use

1. Start your app with hot reload from the project folder, e.g. `./gradlew hotRunAsync` (or `:desktop:hotRunAsync`).
2. Call `use_project` with the project's absolute path. Pass `task` when the plugin is applied in a module: `{"path": "/work/my-app", "task": ":desktop:hotMcpServer"}`. The default is the task the proxy was started with (`--task` / `COMPOSE_HOT_RELOAD_TASK`), else `hotMcpServer`.
3. Use the plugin's tools. `status` answers `{"connected": true, …}` once the app is up.

Call `use_project` again to switch to another folder or worktree; the previous server is stopped.

Which project is used before any `use_project` call:

| Proxy started with | Project used | Task |
|---|---|---|
| `--project /work/my-app` (or `COMPOSE_HOT_RELOAD_PROJECT`) | `/work/my-app` | `--task` / `COMPOSE_HOT_RELOAD_TASK`, default `hotMcpServer` |
| nothing, in a folder with `gradlew` (Claude Code started inside a project) | that folder | same |
| nothing, elsewhere | none until `use_project` | |

Gradle runs a task named without a module path, like `hotMcpServer`, in every module that has it, so the default also works when the plugin is applied in a module.

## How it works

- The tool list is `use_project` plus the plugin's tools remembered from the last run (`~/.cache/compose-hot-reload-proxy/tools.json`; a proxy started with another `--task` keeps its own file, e.g. `tools-desktop-agentWindowMcp.json` for `:desktop:agentWindowMcp`, so two registrations with different tasks don't overwrite each other's list), so they are there before the server has started. A call that arrives while the starting project is still starting waits for it. With no project at all, a plugin tool answers "call use_project".
- `use_project` starts `./gradlew --no-daemon --quiet --console=plain <task>` in the folder, runs the MCP handshake with it, and reads its tools. When they differ from the remembered list, the proxy sends `notifications/tools/list_changed`, and the client fetches the list again.
- The first start in a folder can take minutes (Gradle downloads and compiles); later starts take seconds. The proxy waits up to 10 minutes.
- Gradle's and the server's own output go to the proxy's stderr.

## Claude Code subagents

A subagent definition can give each subagent its own copy, so subagents working in different worktrees don't share one server:

```yaml
---
name: compose-ui
description: Changes Compose UI and checks it in the running app.
mcpServers:
  - compose-hot-reload:
      type: stdio
      command: python3
      args: ["/path/to/compose_hot_reload_proxy.py"]
---

Start the app from your worktree with `./gradlew hotRunAsync`, then call
`use_project` with the worktree's path before using the other tools.
```

## Test

```sh
python3 -m unittest test_compose_hot_reload_proxy.py
```

It runs the proxy against a fake `gradlew` in two folders: switching, passing calls through, the task argument, and the error for a folder without `gradlew`.
