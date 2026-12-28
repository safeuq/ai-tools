# Claude Code installer for Termux

Installs, refreshes or repairs [Claude Code](https://claude.com/claude-code) on an Android phone:

```sh
curl -fsSL https://raw.githubusercontent.com/safeuq/ai-tools/main/install-claude-termux.sh | bash
```

Needs Termux from F-Droid or GitHub (not Google Play) on 64-bit ARM, and about 1.5 GB free. Close Claude Code first. A new install asks two questions about optional packages and **upgrades all installed Termux packages**.

To see what it would do without changing anything:

```sh
curl -fsSL https://raw.githubusercontent.com/safeuq/ai-tools/main/install-claude-termux.sh | bash -s -- --check
```

## What it does

The installing itself is done by [ferrumclaudepilgrim/claude-code-android](https://github.com/ferrumclaudepilgrim/claude-code-android), an unofficial community project that patches Anthropic's Linux build to run on Android. This script picks what to run and adds:

- **Pinned installer:** it runs one fixed upstream commit and checks its SHA-256. `--latest` uses the newest instead, and asks first if it differs.
- **Repair:** when no saved Claude version starts, it does a full reinstall, and puts the old files back if that installs nothing.
- **npm installs:** it runs upstream's migration script, which backs up `~/.claude` first.
- **Checks:** free space, a running Claude Code, and a second copy of this script.
- **zsh:** it adds `~/.local/bin` to `PATH` in an existing `~/.zshrc`.

Chats, login and settings are kept. Running it again is safe. `MIN_FREE_MB=n` changes the free space it requires.

Not affiliated with Anthropic.
