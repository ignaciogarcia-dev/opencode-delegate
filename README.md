# opencode-delegate

Claude plans and reviews; a cheap model running in [OpenCode](https://opencode.ai) writes the code.

An MCP server for Claude Code. Claude sends the task to OpenCode (DeepSeek V4.1 Flash by default), waits,
gets back the changed files, test results and a short diff, and sends fixes to the same worker session.

In my benchmark (Laravel tickets, Opus 5.5 + DeepSeek V4.1 Flash) this cost 42–72% less than Opus alone,
with the same pass rate.

![Total cost per task: Opus alone vs. Opus + Flash](assets/cost-per-task.png)

## Requirements

- Linux, Python 3.10+, git
- [OpenCode](https://opencode.ai), logged in (`opencode auth login`) to a provider that serves the model.
  The default model runs on OpenCode Go.

## Install

Inside Claude Code:

```
/plugin marketplace add ignaciogarcia-dev/opencode-delegate
/plugin install opencode-delegate@opencode-delegate
```

Nothing else to install: it's plain Python, no dependencies.

## Usage

```
/opencode-delegate:delegate TICKET.md
```

or just ask Claude to delegate the work to OpenCode.

The savings come from how Claude orchestrates, not from the tool alone: in the benchmark, delegating
without guidance cost only 6% less than Opus alone. One job for the whole task, short briefs that point
to the spec instead of rewriting it, and tests once at the end brought it to 42–72% less. The server
hands Claude [these rules](ocdelegate/orchestration.md) when it connects, so they apply whether or not
you use the command.

> **Note:** OpenCode runs with `--auto`, so it edits files and runs commands without asking. Commit, push, ssh and sudo are blocked.

## Tools

| Tool | |
|---|---|
| `delegate` | Start a new OpenCode session with a task and an optional `test_command` |
| `await_result` | Wait for a job; returns files, tests, worker summary, diff preview and token usage |
| `follow_up` | Send a fix to the same session |
| `cancel` | Stop a job and everything it started |
| `status` | Active and recent jobs |

## Configuration

Environment variables (or the matching `--flags` on `server.py`):

| Variable | Default |
|---|---|
| `OPENCODE_DELEGATE_MODEL` | `opencode-go/deepseek-v4.1-flash` |
| `OPENCODE_DELEGATE_TEST_COMMAND` | none |
| `OPENCODE_DELEGATE_BIN` | `opencode` |

Job logs (raw OpenCode events, diffs, test output) are kept in `~/.local/state/opencode-delegate/`.
The cost in `usage` is what OpenCode reports; your provider's bill may differ.

## Tests

```sh
python3 -m unittest
```

They use a fake `opencode` and make no model calls.

## License

MIT
