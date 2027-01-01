# ticktick-cli

`ticktick` calls TickTick's tools from the shell. Agents use it in place of the `ticktick-official`
MCP server, whose results T3 Code draws as task cards in the middle of a thread.

```sh
ticktick                                       # the tools and their arguments (? = optional)
ticktick help update_task                      # full documentation of one tool
ticktick search_task '{"query": "the plan"}'
ticktick update_task - <<'JSON'                # - reads the arguments from stdin
{"task_id": "...", "task": {"id": "...", "projectId": "...", "content": "it's done"}}
JSON
```

It prints the tool's answer and exits with 1 on an error.

## How it works

- It sends plain HTTP requests to TickTick's own tool server (`https://mcp.ticktick.com`), so it has
  every tool the MCP server had, including attachments, which the open API behind the
  T3 Code panel (`~/Code/t3code-fork`) lacks. The cards came from the agent's MCP client, not from the data.
- It uses the panel's API token, `~/.config/t3-ticktick/token` (mode 0600). To get one: TickTick's web
  app, Settings → Account → API Token.

## Install

Needs Python 3.8 or newer, nothing else.

```sh
ln -sfn ~/Code/linux-tools/ticktick-cli/ticktick ~/.local/bin/ticktick
claude mcp remove ticktick-official -s user
```

To go back: `claude mcp add -s user -t http ticktick-official https://mcp.ticktick.com`, then log in
with `/mcp`.
