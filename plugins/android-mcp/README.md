# android-mcp

Connects Claude Code to Android devices that run the MCP server of [safeuq/android-remote-control-mcp](https://github.com/safeuq/android-remote-control-mcp). It finds them on the local network, so there is no address or token to enter.

```sh
claude plugin marketplace add safeuq/ai-tools
claude plugin install android-mcp@ai-tools
```

## Connect a device

1. In the app on the device, set Settings, General, Binding Address to **Auto-discovery** and start the server. The computer must be on the same network.
2. Ask Claude to connect to your phone. It calls `pair_device`, which answers with a 6-digit code.
3. The device shows the same code in a notification. Compare the two and tap **Approve**.
4. Tell Claude that the codes matched. It calls `pair_device` again, and the device's tools appear in the open session.

If your device shows no request, or another code, another device on the network is pretending to be it: don't confirm. Later sessions connect without asking. When the device's address changes, the plugin finds it again. To end the access, remove the computer in the app under Settings, Access, Approved devices.

| Tool | What it does |
|---|---|
| `list_devices` | Lists the devices on the network and the approved ones |
| `pair_device` | Asks a device for approval, or switches to one already approved. `device` is needed only with several devices |
| everything else | The tools of the device in use |

## Good to know

- Needs Python 3.9 or newer on macOS or Linux, standard library only.
- It asks the whole network at once and then each of the 254 addresses next to the computer's own, because a phone with its screen off often misses the first question. Devices further away than that are not found.
- The connection is HTTPS. The plugin remembers the device's certificate at approval and refuses any other.
- Links the device's tools return, such as those to a shared file, use the device's own certificate too: a browser warns about it, and `curl` needs `-k`.
- Tokens are kept in the plugin's data folder in a file only you can read.
- Upgrading from 1.x: the address and token settings are gone. Approve the computer once instead.

## Test

```sh
python3 -m unittest test_android_mcp.py
```
