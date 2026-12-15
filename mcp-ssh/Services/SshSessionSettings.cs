using Renci.SshNet;

namespace McpSsh.Services;

/// <summary>
/// SSH.NET defaults that will drop a quiet session (and can take the MCP stdio
/// process with them if an exception escapes a timer thread):
/// <list type="bullet">
/// <item><see cref="ConnectionInfo.Timeout"/> defaults to 30s and is used by
/// WaitOnHandle for channel open/close. A timeout throws and may disconnect
/// the whole session — not just the command.</item>
/// <item><see cref="SshClient.KeepAliveInterval"/> defaults to disabled, so a
/// <c>sleep 25</c> / docker build with no stdout looks idle to NAT and sshd.</item>
/// <item><see cref="SshCommand.CommandTimeout"/> registers a timer that calls
/// CancelAsync. That path has historically thrown unhandled on a thread-pool
/// thread (process crash → Cursor reports MCP -32000 Connection closed and
/// respawns the server with an empty connection table).</item>
/// </list>
/// Command duration is enforced by our own CancellationToken / WaitAsync, never
/// by <see cref="SshCommand.CommandTimeout"/>.
/// </summary>
public static class SshSessionSettings
{
    public const int MaxOutputChars = 20000;
    public const string TruncationNotice = "[... earlier output truncated ...]\n";

    public static readonly TimeSpan KeepAliveInterval = TimeSpan.FromSeconds(10);
    public static readonly TimeSpan ConnectTimeout = TimeSpan.FromSeconds(30);
    public static readonly TimeSpan ChannelCloseTimeout = TimeSpan.FromSeconds(15);
    public static readonly TimeSpan CommandTimeout = Timeout.InfiniteTimeSpan;
    public static readonly TimeSpan McpHeartbeatInterval = TimeSpan.FromSeconds(8);

    public static void Apply(ConnectionInfo connectionInfo)
    {
        ArgumentNullException.ThrowIfNull(connectionInfo);
        connectionInfo.Timeout = ConnectTimeout;
        connectionInfo.ChannelCloseTimeout = ChannelCloseTimeout;
    }

    public static void Apply(SshClient client)
    {
        ArgumentNullException.ThrowIfNull(client);
        Apply(client.ConnectionInfo);
        client.KeepAliveInterval = KeepAliveInterval;
    }

    public static (string Output, bool Truncated) TruncateOutput(string output)
    {
        if (output.Length <= MaxOutputChars)
            return (output, false);

        var kept = output[^MaxOutputChars..];
        var firstNewline = kept.IndexOf('\n');
        if (firstNewline >= 0 && firstNewline < 200)
            kept = kept[(firstNewline + 1)..];

        return (TruncationNotice + kept, true);
    }
}
