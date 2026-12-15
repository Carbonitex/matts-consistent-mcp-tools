using System.Collections.Concurrent;
using System.Text;
using McpSsh.Helpers;
using Microsoft.Extensions.Logging;
using Renci.SshNet;

namespace McpSsh.Services;

public record CommandResult(string Output, int? ExitCode, bool Completed, bool TimedOut, bool OutputTruncated);

public sealed class SshConnectionManager : IDisposable
{
    private readonly ILogger<SshConnectionManager> _logger;
    private readonly ConcurrentDictionary<string, ConnectionEntry> _connections = new();

    public SshConnectionManager(ILogger<SshConnectionManager> logger)
    {
        _logger = logger;
    }

    public sealed class ConnectionEntry : IDisposable
    {
        public string ConnectionId { get; }
        public ConnectionInfo ConnectionInfo { get; }
        public SshClient SshClient { get; private set; }
        public ShellStream? ShellStream { get; private set; }
        public SftpClient? SftpClient { get; private set; }
        public string Host { get; }
        public int Port { get; }
        public string Username { get; }
        public DateTime ConnectedAt { get; }

        private readonly StringBuilder _outputBuffer = new();
        private readonly object _bufferLock = new();
        private readonly object _reconnectLock = new();
        private readonly ILogger _logger;
        private readonly EventHandler<Renci.SshNet.Common.ExceptionEventArgs> _onSshError;
        private bool _initialized;

        // In-flight async exec-channel commands keyed by client-facing command id.
        public ConcurrentDictionary<string, (SshCommand Cmd, Task ExecTask)> ExecAsync { get; } = new();

        public ConnectionEntry(string connectionId, ConnectionInfo connInfo, string host, int port, string username, ILogger logger)
        {
            ConnectionId = connectionId;
            ConnectionInfo = connInfo;
            Host = host;
            Port = port;
            Username = username;
            ConnectedAt = DateTime.UtcNow;
            _logger = logger;
            _onSshError = (_, e) =>
            {
                // Must never throw: SSH.NET raises this on the receive thread.
                try { _logger.LogWarning(e.Exception, "[{Id}] SSH session error", ConnectionId); }
                catch { /* swallow */ }
            };
            SshClient = CreateConfiguredClient(ConnectionInfo);
        }

        private SshClient CreateConfiguredClient(ConnectionInfo connInfo)
        {
            SshSessionSettings.Apply(connInfo);
            var client = new SshClient(connInfo);
            client.KeepAliveInterval = SshSessionSettings.KeepAliveInterval;
            client.ErrorOccurred += _onSshError;
            return client;
        }

        public static bool IsClientConnected(SshClient client)
        {
            try { return client.IsConnected; }
            catch { return false; }
        }

        public bool TryReconnect()
        {
            lock (_reconnectLock)
            {
                if (IsClientConnected(SshClient))
                    return true;

                _logger.LogWarning("[{Id}] SSH session dropped; reconnecting to {User}@{Host}:{Port}",
                    ConnectionId, Username, Host, Port);

                DisposeChannelsUnlocked();
                try
                {
                    try { SshClient.Disconnect(); } catch { /* already down */ }
                    SshClient.KeepAliveInterval = SshSessionSettings.KeepAliveInterval;
                    SshClient.Connect();
                    CreateShellStream();
                    _logger.LogInformation("[{Id}] Reconnected", ConnectionId);
                    return true;
                }
                catch (Exception ex)
                {
                    _logger.LogError(ex, "[{Id}] Reconnect failed", ConnectionId);
                    return false;
                }
            }
        }

        public void CreateShellStream()
        {
            ShellStream = SshClient.CreateShellStream("dumb", 200, 50, 800, 600, 4096);
            ShellStream.ErrorOccurred += (_, e) =>
            {
                try { _logger.LogWarning(e.Exception, "[{Id}] ShellStream error", ConnectionId); }
                catch { /* swallow */ }
            };
            ShellStream.DataReceived += (_, e) =>
            {
                try
                {
                    var text = Encoding.UTF8.GetString(e.Data);
                    lock (_bufferLock)
                    {
                        _outputBuffer.Append(text);
                        var max = SshSessionSettings.MaxOutputChars * 4;
                        if (_outputBuffer.Length > max)
                            _outputBuffer.Remove(0, _outputBuffer.Length - SshSessionSettings.MaxOutputChars);
                    }
                }
                catch
                {
                    // Never throw from the SSH receive thread.
                }
            };
            _initialized = false;
        }

        public async Task InitializeShellAsync()
        {
            if (_initialized) return;

            // Disable PTY echo and prompts so only command output appears in the buffer.
            // This prevents echoed commands from polluting output and simplifies parsing.
            ShellStream!.WriteLine("stty -echo");
            ShellStream!.WriteLine("export PS1='' PS2=''");
            // Set TERM=dumb to prevent pagers and escape sequences
            ShellStream!.WriteLine("export TERM=dumb");
            // Disable git's pager (less) which blocks waiting for interactive input
            ShellStream!.WriteLine("export GIT_PAGER=cat");
            // Prevent git from prompting for credentials or other interactive input
            ShellStream!.WriteLine("export GIT_TERMINAL_PROMPT=0");
            // Disable pager for other common tools
            ShellStream!.WriteLine("export PAGER=cat");
            ShellStream!.WriteLine("unset PROMPT_COMMAND");

            // Wait for commands to execute, then drain
            await Task.Delay(300);
            ReadAndClearBuffer();
            _initialized = true;
        }

        public void EnsureShellStream()
        {
            if (ShellStream == null || !IsClientConnected(SshClient))
            {
                if (!IsClientConnected(SshClient))
                {
                    if (!TryReconnect())
                        throw new InvalidOperationException($"SSH connection '{ConnectionId}' is down and reconnect failed.");
                    return; // TryReconnect already created a new shell stream
                }
                CreateShellStream();
            }
        }

        public SftpClient GetOrCreateSftpClient()
        {
            if (SftpClient == null)
            {
                // Separate ConnectionInfo so disposing SFTP cannot dispose the SSH client's info.
                var sftpInfo = new ConnectionInfo(
                    Host,
                    Port,
                    Username,
                    ConnectionInfo.AuthenticationMethods.ToArray());
                SshSessionSettings.Apply(sftpInfo);
                SftpClient = new SftpClient(sftpInfo);
                SftpClient.KeepAliveInterval = SshSessionSettings.KeepAliveInterval;
            }
            if (!SftpClient.IsConnected)
            {
                SftpClient.Connect();
            }
            return SftpClient;
        }

        public string PeekBuffer()
        {
            lock (_bufferLock)
            {
                return _outputBuffer.ToString();
            }
        }

        public string ReadAndClearBuffer()
        {
            lock (_bufferLock)
            {
                var output = _outputBuffer.ToString();
                _outputBuffer.Clear();
                return output;
            }
        }

        public void ClearBuffer()
        {
            lock (_bufferLock)
            {
                _outputBuffer.Clear();
            }
        }

        public void Dispose()
        {
            lock (_reconnectLock)
            {
                DisposeClientsUnlocked();
            }
        }

        private void DisposeClientsUnlocked()
        {
            DisposeChannelsUnlocked();
            try { SshClient.ErrorOccurred -= _onSshError; } catch { /* swallow */ }
            try { SshClient.Dispose(); } catch { /* swallow */ }
        }

        private void DisposeChannelsUnlocked()
        {
            foreach (var pair in ExecAsync.Values)
            {
                try { pair.Cmd.Dispose(); } catch { /* swallow */ }
            }
            ExecAsync.Clear();
            try { ShellStream?.Dispose(); } catch { /* swallow */ }
            ShellStream = null;
            try { SftpClient?.Dispose(); } catch { /* swallow */ }
            SftpClient = null;
            _initialized = false;
        }
    }

    public Task<string> ConnectAsync(string host, int port, string username, string password, string? connectionId = null)
    {
        var authMethod = new PasswordAuthenticationMethod(username, password);
        var connInfo = new ConnectionInfo(host, port, username, authMethod);
        return ConnectInternalAsync(connInfo, host, port, username, connectionId);
    }

    public Task<string> ConnectWithKeyAsync(string host, int port, string username, string privateKeyPath, string? passphrase = null, string? connectionId = null)
    {
        var expandedPath = privateKeyPath.Replace("~", Environment.GetFolderPath(Environment.SpecialFolder.UserProfile));
        var keyFile = string.IsNullOrEmpty(passphrase)
            ? new PrivateKeyFile(expandedPath)
            : new PrivateKeyFile(expandedPath, passphrase);
        var authMethod = new PrivateKeyAuthenticationMethod(username, keyFile);
        var connInfo = new ConnectionInfo(host, port, username, authMethod);
        return ConnectInternalAsync(connInfo, host, port, username, connectionId);
    }

    private async Task<string> ConnectInternalAsync(ConnectionInfo connInfo, string host, int port, string username, string? connectionId)
    {
        var id = connectionId ?? $"{username}@{host}:{port}";

        // If already connected with this ID, return it
        if (_connections.TryGetValue(id, out var existing) && ConnectionEntry.IsClientConnected(existing.SshClient))
        {
            return id;
        }

        // Clean up old entry if it exists but is disconnected
        if (existing != null)
        {
            _connections.TryRemove(id, out _);
            existing.Dispose();
        }

        SshSessionSettings.Apply(connInfo);
        var entry = new ConnectionEntry(id, connInfo, host, port, username, _logger);
        entry.SshClient.Connect();
        entry.CreateShellStream();

        // Drain initial shell banner/prompt
        await Task.Delay(500);
        entry.ReadAndClearBuffer();

        // Initialize shell environment (TERM=dumb, etc.)
        await entry.InitializeShellAsync();

        _connections[id] = entry;
        return id;
    }

    public async Task<CommandResult> ExecuteCommandAsync(string connectionId, string command, int timeoutSeconds = 120, CancellationToken cancellationToken = default, Func<string, Task>? heartbeat = null)
    {
        var entry = await GetConnectedEntryAsync(connectionId);
        _logger.LogDebug("[{Id}] EnsureShellStream", connectionId);
        entry.EnsureShellStream();
        await entry.InitializeShellAsync();

        var markerId = Guid.NewGuid().ToString("N")[..8];
        var startMarker = $"__MCP_CMD_{markerId}_START__";
        var endMarkerPrefix = $"__MCP_CMD_{markerId}_END_";
        const string endMarkerSuffix = "__";

        // Send start marker, command, and exit code capture on separate lines.
        // The command is wrapped in { ...; } < /dev/null to prevent subprocesses
        // (docker exec, psql, sudo bash, curl, etc.) from reading stdin and
        // consuming the exit-code/end-marker line that follows.
        entry.ClearBuffer();
        _logger.LogDebug("[{Id}] Writing markers + command (marker={Marker})", connectionId, markerId);
        entry.ShellStream!.WriteLine($"echo '{startMarker}'");
        entry.ShellStream!.WriteLine($"{{ {command} ; }} < /dev/null");
        entry.ShellStream!.WriteLine($"__mcp_ec=$?; echo '{endMarkerPrefix}'$__mcp_ec'{endMarkerSuffix}'; unset __mcp_ec");
        _logger.LogDebug("[{Id}] Writes complete, entering poll loop", connectionId);

        var deadline = DateTime.UtcNow.AddSeconds(timeoutSeconds);
        var pollCount = 0;
        var lastHeartbeat = DateTime.UtcNow;

        while (DateTime.UtcNow < deadline)
        {
            cancellationToken.ThrowIfCancellationRequested();
            // Poll quickly at first for fast commands, then back off
            await Task.Delay(pollCount < 3 ? 15 : 100, cancellationToken);
            pollCount++;

            if (heartbeat != null && DateTime.UtcNow - lastHeartbeat >= SshSessionSettings.McpHeartbeatInterval)
            {
                lastHeartbeat = DateTime.UtcNow;
                try { await heartbeat($"shell command still running ({pollCount} polls)"); } catch { /* never fail the command */ }
            }

            var buffer = entry.PeekBuffer();
            if (pollCount == 1 || pollCount % 50 == 0)
                _logger.LogDebug("[{Id}] Poll #{Poll}, buffer length={Len}, snippet={Snippet}",
                    connectionId, pollCount, buffer.Length,
                    buffer.Length > 200 ? buffer[..100] + "..." + buffer[^100..] : buffer);

            var endIdx = FindEndMarker(buffer, endMarkerPrefix, endMarkerSuffix, out var exitCode);
            if (endIdx >= 0)
            {
                _logger.LogDebug("[{Id}] End marker found at {Idx}, exitCode={Ec}", connectionId, endIdx, exitCode);
                var rawOutput = ExtractOutput(buffer, startMarker, endIdx);
                entry.ReadAndClearBuffer();
                var (output, truncated) = CleanOutput(rawOutput, command);
                _logger.LogDebug("[{Id}] Returning result, output length={Len}", connectionId, output.Length);
                return new CommandResult(output, exitCode, Completed: true, TimedOut: false, OutputTruncated: truncated);
            }
        }

        // Timed out — send Ctrl+C to interrupt the hung command so the shell
        // can recover for subsequent commands (otherwise it stays blocked).
        entry.ShellStream!.Write("\x03");
        await Task.Delay(200);
        var finalBuffer = entry.ReadAndClearBuffer();
        _logger.LogWarning("[{Id}] Timed out after {Polls} polls, final buffer length={Len}, snippet={Snippet}",
            connectionId, pollCount, finalBuffer.Length,
            finalBuffer.Length > 200 ? finalBuffer[..100] + "..." + finalBuffer[^100..] : finalBuffer);
        var rawPartial = ExtractPartialOutput(finalBuffer, startMarker);
        var (partialOutput, partialTruncated) = CleanOutput(rawPartial, command);
        return new CommandResult(partialOutput, ExitCode: null, Completed: false, TimedOut: true, OutputTruncated: partialTruncated);
    }

    public async Task<(string CommandId, string MarkerId)> ExecuteAsyncCommand(string connectionId, string command)
    {
        var entry = await GetConnectedEntryAsync(connectionId);
        entry.EnsureShellStream();
        await entry.InitializeShellAsync();

        var markerId = Guid.NewGuid().ToString("N")[..8];
        var startMarker = $"__MCP_CMD_{markerId}_START__";
        var endMarkerPrefix = $"__MCP_CMD_{markerId}_END_";
        const string endMarkerSuffix = "__";

        // Don't clear the buffer — there may be previous async results pending.
        // Wrap command in { ...; } < /dev/null to prevent stdin consumption.
        entry.ShellStream!.WriteLine($"echo '{startMarker}'");
        entry.ShellStream!.WriteLine($"{{ {command} ; }} < /dev/null");
        entry.ShellStream!.WriteLine($"__mcp_ec=$?; echo '{endMarkerPrefix}'$__mcp_ec'{endMarkerSuffix}'; unset __mcp_ec");

        return (markerId, markerId);
    }

    public async Task<CommandResult> GetAsyncResultAsync(string connectionId, string commandId, int timeoutSeconds = 30)
    {
        var entry = GetEntry(connectionId);
        var startMarker = $"__MCP_CMD_{commandId}_START__";
        var endMarkerPrefix = $"__MCP_CMD_{commandId}_END_";
        const string endMarkerSuffix = "__";

        var deadline = DateTime.UtcNow.AddSeconds(timeoutSeconds);

        while (DateTime.UtcNow < deadline)
        {
            var buffer = entry.PeekBuffer();
            var endIdx = FindEndMarker(buffer, endMarkerPrefix, endMarkerSuffix, out var exitCode);
            if (endIdx >= 0)
            {
                var rawOutput = ExtractOutput(buffer, startMarker, endIdx);
                // Only clear the portion we consumed — for now, clear all
                // since concurrent async commands on the same session aren't typical
                entry.ReadAndClearBuffer();
                var (output, truncated) = CleanOutput(rawOutput, "");
                return new CommandResult(output, exitCode, Completed: true, TimedOut: false, OutputTruncated: truncated);
            }
            await Task.Delay(100);
        }

        // Timed out — peek at what we have but don't clear (command still running)
        var finalBuffer = entry.PeekBuffer();
        var rawPartial = ExtractPartialOutput(finalBuffer, startMarker);
        var (partialOutput, partialTruncated) = CleanOutput(rawPartial, "");
        return new CommandResult(partialOutput, ExitCode: null, Completed: false, TimedOut: true, OutputTruncated: partialTruncated);
    }

    public async Task<CommandResult> ExecuteViaExecAsync(string connectionId, string command, int timeoutSeconds = 120, CancellationToken cancellationToken = default, Func<string, Task>? heartbeat = null)
    {
        var entry = await GetConnectedEntryAsync(connectionId);

        SshCommand? cmd = null;
        using var timeoutCts = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        timeoutCts.CancelAfter(TimeSpan.FromSeconds(Math.Max(1, timeoutSeconds)));
        using var heartbeatCts = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        var heartbeatTask = RunHeartbeatAsync(heartbeat, heartbeatCts.Token);

        try
        {
            cmd = entry.SshClient.CreateCommand(command);
            // Never set CommandTimeout: SSH.NET's timer callback can throw unhandled
            // and WaitOnHandle on cancel/dispose can disconnect the whole session.
            cmd.CommandTimeout = SshSessionSettings.CommandTimeout;

            try
            {
                await cmd.ExecuteAsync(timeoutCts.Token).ConfigureAwait(false);
            }
            catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested)
            {
                TryCancelCommand(cmd);
                return BuildExecResult(cmd, ExitCode: null, Completed: false, TimedOut: true);
            }
            catch (Renci.SshNet.Common.SshOperationTimeoutException)
            {
                TryCancelCommand(cmd);
                return BuildExecResult(cmd, ExitCode: null, Completed: false, TimedOut: true);
            }
            catch (Renci.SshNet.Common.SshConnectionException ex)
            {
                _logger.LogWarning(ex, "[{Id}] SSH connection lost during exec", connectionId);
                entry.TryReconnect();
                return new CommandResult($"SSH connection lost: {ex.Message}", ExitCode: null, Completed: false, TimedOut: false, OutputTruncated: false);
            }

            return BuildExecResult(cmd, cmd.ExitStatus, Completed: true, TimedOut: false);
        }
        finally
        {
            heartbeatCts.Cancel();
            try { await heartbeatTask.ConfigureAwait(false); } catch { /* swallow */ }
            TryDisposeCommand(cmd);
        }
    }

    public async Task<string> ExecuteViaExecAsyncStart(string connectionId, string command)
    {
        var entry = await GetConnectedEntryAsync(connectionId);

        var cmd = entry.SshClient.CreateCommand(command);
        cmd.CommandTimeout = SshSessionSettings.CommandTimeout;
        var execTask = cmd.ExecuteAsync();
        var id = "e_" + Guid.NewGuid().ToString("N")[..8];
        entry.ExecAsync[id] = (cmd, execTask);
        return id;
    }

    public async Task<CommandResult> GetExecAsyncResultAsync(string connectionId, string commandId, int timeoutSeconds = 30, CancellationToken cancellationToken = default, Func<string, Task>? heartbeat = null)
    {
        var entry = GetEntry(connectionId);
        if (!entry.ExecAsync.TryGetValue(commandId, out var pair))
            throw new KeyNotFoundException($"No async exec command '{commandId}' on connection '{connectionId}'.");

        using var heartbeatCts = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        var heartbeatTask = RunHeartbeatAsync(heartbeat, heartbeatCts.Token);
        try
        {
            try
            {
                await pair.ExecTask.WaitAsync(TimeSpan.FromSeconds(Math.Max(1, timeoutSeconds)), cancellationToken)
                    .ConfigureAwait(false);
            }
            catch (TimeoutException)
            {
                return BuildExecResult(pair.Cmd, ExitCode: null, Completed: false, TimedOut: true);
            }
            catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested)
            {
                return BuildExecResult(pair.Cmd, ExitCode: null, Completed: false, TimedOut: true);
            }
            catch (Renci.SshNet.Common.SshConnectionException ex)
            {
                _logger.LogWarning(ex, "[{Id}] SSH connection lost during async exec {CmdId}", connectionId, commandId);
                entry.ExecAsync.TryRemove(commandId, out _);
                TryDisposeCommand(pair.Cmd);
                entry.TryReconnect();
                return new CommandResult($"SSH connection lost: {ex.Message}", ExitCode: null, Completed: false, TimedOut: false, OutputTruncated: false);
            }

            var exitCode = pair.Cmd.ExitStatus;
            var result = BuildExecResult(pair.Cmd, exitCode, Completed: true, TimedOut: false);

            entry.ExecAsync.TryRemove(commandId, out _);
            TryDisposeCommand(pair.Cmd);
            return result;
        }
        finally
        {
            heartbeatCts.Cancel();
            try { await heartbeatTask.ConfigureAwait(false); } catch { /* swallow */ }
        }
    }

    private static CommandResult BuildExecResult(SshCommand cmd, int? ExitCode, bool Completed, bool TimedOut)
    {
        var merged = MergeStdErr(cmd.Result, cmd.Error);
        var stripped = AnsiStripper.Strip(merged).TrimEnd();
        var (output, truncated) = SshSessionSettings.TruncateOutput(stripped);
        return new CommandResult(output, ExitCode, Completed, TimedOut, truncated);
    }

    private static string MergeStdErr(string? stdout, string? stderr)
    {
        if (string.IsNullOrEmpty(stderr)) return stdout ?? "";
        if (string.IsNullOrEmpty(stdout)) return "[stderr]\n" + stderr;
        return stdout + "\n[stderr]\n" + stderr;
    }

    public async Task<bool> CheckHealthAsync(string connectionId, int timeoutMs = 3000)
    {
        try
        {
            var entry = await GetConnectedEntryAsync(connectionId);
            if (!ConnectionEntry.IsClientConnected(entry.SshClient)) return false;

            var marker = $"__MCP_HEALTH_{Guid.NewGuid().ToString("N")[..6]}__";
            entry.ShellStream!.WriteLine($"echo '{marker}'");

            var deadline = DateTime.UtcNow.AddMilliseconds(timeoutMs);
            while (DateTime.UtcNow < deadline)
            {
                await Task.Delay(100);
                var buffer = entry.PeekBuffer();
                if (buffer.Contains(marker))
                {
                    entry.ReadAndClearBuffer();
                    return true;
                }
            }
            return false;
        }
        catch
        {
            return false;
        }
    }

    public string ReadOutput(string connectionId)
    {
        var entry = GetEntry(connectionId);
        var raw = entry.ReadAndClearBuffer();
        var stripped = AnsiStripper.Strip(raw);
        var (output, _) = SshSessionSettings.TruncateOutput(stripped);
        return output;
    }

    public void SendInput(string connectionId, string input)
    {
        var entry = GetEntry(connectionId);
        entry.EnsureShellStream();
        entry.ShellStream!.Write(input);
    }

    public SftpClient GetSftpClient(string connectionId)
    {
        var entry = GetEntry(connectionId);
        if (!ConnectionEntry.IsClientConnected(entry.SshClient))
        {
            if (!entry.TryReconnect())
                throw new InvalidOperationException($"SSH connection '{connectionId}' dropped and reconnect failed. Use ssh_connect again.");
        }
        return entry.GetOrCreateSftpClient();
    }

    public bool Disconnect(string connectionId)
    {
        if (_connections.TryRemove(connectionId, out var entry))
        {
            entry.Dispose();
            return true;
        }
        return false;
    }

    public void DisconnectAll()
    {
        foreach (var kvp in _connections)
        {
            if (_connections.TryRemove(kvp.Key, out var entry))
            {
                entry.Dispose();
            }
        }
    }

    public IReadOnlyList<ConnectionStatus> ListConnections()
    {
        return _connections.Values.Select(e => new ConnectionStatus(
            e.ConnectionId,
            e.Host,
            e.Port,
            e.Username,
            ConnectionEntry.IsClientConnected(e.SshClient),
            IsSftpConnected(e.SftpClient),
            e.ConnectedAt
        )).ToList();
    }

    private static bool IsSftpConnected(SftpClient? sftp)
    {
        if (sftp is null) return false;
        try { return sftp.IsConnected; }
        catch { return false; }
    }

    private ConnectionEntry GetEntry(string connectionId)
    {
        if (!_connections.TryGetValue(connectionId, out var entry))
            throw new KeyNotFoundException($"No connection found with ID '{connectionId}'. Use ssh_connect first.");
        return entry;
    }

    private static int FindEndMarker(string buffer, string prefix, string suffix, out int? exitCode)
    {
        exitCode = null;
        var searchFrom = 0;

        // Loop because the echoed command line also contains the prefix —
        // we need to skip past matches that don't have a valid integer exit code.
        while (searchFrom < buffer.Length)
        {
            var idx = buffer.IndexOf(prefix, searchFrom);
            if (idx < 0) return -1;

            var afterPrefix = idx + prefix.Length;
            var suffixIdx = buffer.IndexOf(suffix, afterPrefix);
            if (suffixIdx < 0) return -1;

            var exitCodeStr = buffer[afterPrefix..suffixIdx];
            if (int.TryParse(exitCodeStr, out var ec))
            {
                exitCode = ec;
                return idx;
            }

            // Not a valid marker (probably the echoed command), keep searching
            searchFrom = afterPrefix;
        }

        return -1;
    }

    private static string ExtractOutput(string buffer, string startMarker, int endMarkerIdx)
    {
        // Use LastIndexOf to find the actual echo output, not the echoed command line
        var startIdx = buffer.LastIndexOf(startMarker, endMarkerIdx);
        if (startIdx < 0) startIdx = buffer.IndexOf(startMarker);
        if (startIdx < 0) return buffer[..endMarkerIdx];

        var contentStart = startIdx + startMarker.Length;
        // PTYs translate \n to \r\n on the wire, so accept CR, LF, or CRLF here.
        if (contentStart < buffer.Length && buffer[contentStart] == '\r') contentStart++;
        if (contentStart < buffer.Length && buffer[contentStart] == '\n') contentStart++;

        // Find the line break before the end marker line, accepting CRLF
        var endLineStart = buffer.LastIndexOf('\n', endMarkerIdx);
        if (endLineStart > contentStart && buffer[endLineStart - 1] == '\r')
            endLineStart--;

        if (endLineStart > contentStart)
            return buffer[contentStart..endLineStart];

        // Payload is glued to the END marker with no separator newline (e.g.
        // `printf hello` or `curl -s` returning a body with no trailing \n).
        return buffer[contentStart..endMarkerIdx];
    }

    private static string ExtractPartialOutput(string buffer, string startMarker)
    {
        // Use LastIndexOf to find the actual echo output, not the echoed command line
        var startIdx = buffer.LastIndexOf(startMarker);
        if (startIdx < 0) return buffer;

        var contentStart = startIdx + startMarker.Length;
        if (contentStart < buffer.Length && buffer[contentStart] == '\r') contentStart++;
        if (contentStart < buffer.Length && buffer[contentStart] == '\n') contentStart++;

        return buffer[contentStart..];
    }

    private static (string Output, bool Truncated) CleanOutput(string output, string command)
    {
        // Strip ANSI escape codes
        output = AnsiStripper.Strip(output);

        if (string.IsNullOrEmpty(output))
            return ("", false);

        // Strip leading/trailing lines that contain internal markers or exit-code capture.
        // With stty -echo and PS1='', these should rarely appear, but this handles
        // edge cases where echo is still active or markers leak into output.
        var lines = output.Split('\n');
        var start = 0;
        var end = lines.Length - 1;

        while (start <= end)
        {
            var trimmed = lines[start].Trim();
            if (trimmed.Contains("__MCP_CMD_") || trimmed.Contains("__mcp_ec"))
                start++;
            else
                break;
        }

        while (end >= start)
        {
            var trimmed = lines[end].Trim();
            if (string.IsNullOrEmpty(trimmed) || trimmed.Contains("__MCP_CMD_") || trimmed.Contains("__mcp_ec"))
                end--;
            else
                break;
        }

        if (start > end)
            return ("", false);

        output = string.Join('\n', lines[start..(end + 1)]).Trim();
        return SshSessionSettings.TruncateOutput(output);
    }

    private async Task<ConnectionEntry> GetConnectedEntryAsync(string connectionId)
    {
        var entry = GetEntry(connectionId);
        if (!ConnectionEntry.IsClientConnected(entry.SshClient))
        {
            if (!entry.TryReconnect())
                throw new InvalidOperationException($"SSH connection '{connectionId}' dropped and reconnect failed. Use ssh_connect again.");
            await entry.InitializeShellAsync().ConfigureAwait(false);
        }
        return entry;
    }

    private static async Task RunHeartbeatAsync(Func<string, Task>? heartbeat, CancellationToken cancellationToken)
    {
        if (heartbeat is null)
            return;

        try
        {
            using var timer = new PeriodicTimer(SshSessionSettings.McpHeartbeatInterval);
            var n = 0;
            while (await timer.WaitForNextTickAsync(cancellationToken).ConfigureAwait(false))
            {
                n++;
                try { await heartbeat($"still running ({n * (int)SshSessionSettings.McpHeartbeatInterval.TotalSeconds}s)").ConfigureAwait(false); }
                catch { /* never fail the command because a heartbeat failed */ }
            }
        }
        catch (OperationCanceledException)
        {
            // expected when the command finishes
        }
    }

    private static void TryCancelCommand(SshCommand? cmd)
    {
        if (cmd is null) return;
        try { cmd.CancelAsync(); } catch { /* swallow */ }
    }

    private static void TryDisposeCommand(SshCommand? cmd)
    {
        if (cmd is null) return;
        try { cmd.Dispose(); } catch { /* Channel.Close WaitOnHandle can throw; never let it kill MCP */ }
    }

    public void Dispose()
    {
        DisconnectAll();
    }
}

public record ConnectionStatus(
    string ConnectionId,
    string Host,
    int Port,
    string Username,
    bool IsConnected,
    bool HasSftpSession,
    DateTime ConnectedAt
);
