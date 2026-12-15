# mcp-ssh

A .NET stdio MCP server for working on remote machines over SSH (built on [SSH.NET](https://github.com/sshnet/SSH.NET)). Connections stay open between tool calls. The server keeps sessions alive with SSH keepalives, reconnects dropped sessions automatically, strips ANSI escape codes from output, and sends MCP progress heartbeats during long commands so the client doesn't time out.

Nothing is configured up front. You pass the host, username and either a password or a private key path to `ssh_connect` when you call it. The server stores no credentials or connection profiles on disk.

## Tools

| Tool | What it does |
|---|---|
| `ssh_connect` | Connect with a password or private key (`~` is expanded, optional passphrase). Returns a connection ID. |
| `ssh_disconnect` | Disconnect one connection, or all of them. |
| `ssh_list_connections` | List active connections and their status. |
| `ssh_check_health` | Check that a session still responds. |
| `ssh_execute` | Run a command. By default it runs in a persistent shell, so `cd` and env vars carry over between calls. With `stateless=true` it uses a fresh exec channel instead: no PTY, the command's own exit code, and stderr kept separate. |
| `ssh_execute_async` | Start a long-running command and return a command ID straight away. |
| `ssh_get_result` | Wait for, or check on, the result of an async command. |
| `ssh_read_output` | Read any shell output produced since the last read (doesn't block). |
| `ssh_send_input` | Send raw input to the shell, e.g. answers to prompts or Ctrl+C (`\x03`). |
| `ssh_upload_file` | Upload a local file over SFTP. |
| `ssh_download_file` | Download a remote file over SFTP. |
| `ssh_sync_directory` | Upload a local directory to a remote one, recursively. Only files that are new or newer are sent. |
| `ssh_list_directory` | List a remote directory. |
| `ssh_read_file` | Read a remote text file. |
| `ssh_write_file` | Write text to a remote file. It's written as UTF-8 without a BOM, byte for byte, so nothing needs shell escaping. |
| `ssh_delete` | Delete a remote file or directory (directories can be deleted recursively). |
| `ssh_mkdir` | Create a remote directory (with `parents=true`, missing parent directories are created too). |

## Build and run

You need the .NET 10 SDK.

```sh
cd mcp-ssh
dotnet build
dotnet test McpSsh.Tests/McpSsh.Tests.csproj
```

To get a standalone build:

```sh
dotnet publish -c Release -o ~/.local/share/mcp-ssh
```

## MCP config

```json
{
  "mcpServers": {
    "ssh": {
      "command": "dotnet",
      "args": ["run", "--project", "/path/to/matts-consistent-mcp-tools/mcp-ssh/mcp-ssh.csproj"]
    }
  }
}
```

If you use the published build, register it with Claude Code like this:

```sh
claude mcp add ssh --scope user -- ~/.local/share/mcp-ssh/mcp-ssh
```

## Tips

- For one-off commands such as `curl`, `cat` or `git status`, use `stateless=true`. Some PTY quirks can mangle output in the persistent shell, and stateless mode avoids them.
- Pagers make the persistent shell hang. Use `git --no-pager ...` or set `PAGER=cat`.
- Heredocs don't work well in the persistent shell. For a complex script, write it with `ssh_write_file` and then run `bash /path/to/script.sh`.
- If a command will take more than about 2 minutes, start it with `ssh_execute_async` and poll it with `ssh_get_result`.
