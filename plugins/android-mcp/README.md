# android-mcp

Connects Claude Code to the MCP server of the Android app in [safeuq/android-remote-control-mcp](https://github.com/safeuq/android-remote-control-mcp) (branch `feat/learned-actions`). The app must be installed on the phone, with its accessibility service on and its server started.

```bash
claude plugin marketplace add safeuq/ai-tools
claude plugin install android-mcp@ai-tools
```

Set the phone's address and the token from the app. Reading the token this way keeps it out of the shell history:

```bash
read -rs TOKEN
printf '{"url":"http://<phone-address>:8080/mcp","token":"%s"}' "$TOKEN" | claude plugin configure android-mcp@ai-tools --values-stdin
unset TOKEN
```

You can also set both in Claude Code with `/plugin`. Start a new session afterwards.

The token is kept in Claude Code's credential store. The connection is plain HTTP, so use it only on a network you trust.
