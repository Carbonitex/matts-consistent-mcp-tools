using System.ComponentModel;
using System.Text;
using System.Text.Json;
using McpSsh.Services;
using ModelContextProtocol;
using ModelContextProtocol.Protocol;
using ModelContextProtocol.Server;

namespace McpSsh.Tools;

[McpServerToolType]
public static class SshTools
{
    [McpServerTool(Name = "ssh_connect")]
    [Description("Connect to an SSH server. Returns a connection ID to use with all other SSH tools. The connection stays alive until explicitly disconnected.")]
    public static async Task<string> SshConnect(
        SshConnectionManager manager,
        [Description("Hostname or IP address")] string host,
        [Description("SSH username")] string username,
        [Description("SSH port")] int port = 22,
        [Description("Password for authentication (use this OR privateKeyPath)")] string? password = null,
        [Description("Path to private key file (use this OR password). Supports ~ for home directory.")] string? privateKeyPath = null,
        [Description("Passphrase for the private key if it is encrypted")] string? passphrase = null,
        [Description("Optional friendly name for this connection (defaults to user@host:port)")] string? connectionId = null)
    {
        try
        {
            if (string.IsNullOrEmpty(password) && string.IsNullOrEmpty(privateKeyPath))
                return "Error: Must provide either 'password' or 'privateKeyPath' for authentication.";

            string id;
            if (!string.IsNullOrEmpty(privateKeyPath))
                id = await manager.ConnectWithKeyAsync(host, port, username, privateKeyPath, passphrase, connectionId);
            else
                id = await manager.ConnectAsync(host, port, username, password!, connectionId);

            return $"Connected: {id}";
        }
        catch (Exception ex)
        {
            return $"Error connecting to {host}:{port}: {ex.Message}";
        }
    }

    [McpServerTool(Name = "ssh_disconnect")]
    [Description("Disconnect one or all SSH connections.")]
    public static string SshDisconnect(
        SshConnectionManager manager,
        [Description("Connection ID to disconnect. Leave empty to disconnect all connections.")] string? connectionId = null)
    {
        try
        {
            if (string.IsNullOrEmpty(connectionId))
            {
                var connections = manager.ListConnections();
                manager.DisconnectAll();
                return $"Disconnected all {connections.Count} connection(s).";
            }

            if (manager.Disconnect(connectionId))
                return $"Disconnected '{connectionId}'.";
            else
                return $"No connection found with ID '{connectionId}'.";
        }
        catch (Exception ex)
        {
            return $"Error disconnecting: {ex.Message}";
        }
    }

    [McpServerTool(Name = "ssh_execute")]
    [Description("Execute a command on a connected SSH server. By default uses a persistent shell session: working directory, environment variables, and shell state persist between calls. Set stateless=true to run via a fresh exec channel (no PTY, native exit code, separate stderr) — recommended for one-shot commands like curl, cat, git status, since it avoids known PTY-related output mangling. For interactive commands (vim, less), use ssh_send_input/ssh_read_output instead. Long commands (sleep, docker build, docker logs) keep the MCP transport alive with heartbeats; prefer ssh_execute_async if you expect more than ~2 minutes.")]
    public static async Task<string> SshExecute(
        SshConnectionManager manager,
        McpServer server,
        IProgress<ProgressNotificationValue>? progress,
        CancellationToken cancellationToken,
        [Description("Connection ID to use")] string connectionId,
        [Description("Remote command as a single JSON string. Do not include raw tab characters or unescaped control chars — they make some MCP clients fail to parse the tool arguments. Escape inner double quotes. For complex scripts, ssh_write_file then run bash /path.")] string command,
        [Description("Maximum seconds to wait for command to complete (default 120). The command keeps running on timeout; for shell mode, use ssh_read_output to get remaining output.")] int timeoutSeconds = 120,
        [Description("If true, run via a fresh exec channel — no PTY, no shell state preserved between calls (cd/env do NOT persist). Stderr is included in the output prefixed with [stderr]. Recommended for stateless commands.")] bool stateless = false)
    {
        try
        {
            var heartbeat = CreateHeartbeat(server, progress);
            var result = stateless
                ? await manager.ExecuteViaExecAsync(connectionId, command, timeoutSeconds, cancellationToken, heartbeat)
                : await manager.ExecuteCommandAsync(connectionId, command, timeoutSeconds, cancellationToken, heartbeat);
            return FormatCommandResult(result);
        }
        catch (Exception ex)
        {
            return $"[error]\n{ex.Message}";
        }
    }

    [McpServerTool(Name = "ssh_execute_async")]
    [Description("Start a command on a connected SSH server without waiting for it to complete. Returns a command_id to use with ssh_get_result to check on the command later. Useful for long-running commands like builds or deployments. By default runs in the persistent shell (state persists). Set stateless=true to run on a dedicated exec channel.")]
    public static async Task<string> SshExecuteAsync(
        SshConnectionManager manager,
        [Description("Connection ID to use")] string connectionId,
        [Description("Remote command as a single JSON string. Do not include raw tab characters or unescaped control chars — they make some MCP clients fail to parse the tool arguments. Escape inner double quotes. For complex scripts, ssh_write_file then run bash /path.")] string command,
        [Description("If true, run via a fresh exec channel — no PTY, no shell state, separate stderr. Recommended for stateless commands. The returned command_id is prefixed with 'e_' so ssh_get_result can route correctly.")] bool stateless = false)
    {
        try
        {
            if (stateless)
            {
                var execId = await manager.ExecuteViaExecAsyncStart(connectionId, command);
                return $"command_id: {execId}";
            }

            var (commandId, _) = await manager.ExecuteAsyncCommand(connectionId, command);
            return $"command_id: {commandId}";
        }
        catch (Exception ex)
        {
            return $"[error]\n{ex.Message}";
        }
    }

    [McpServerTool(Name = "ssh_get_result")]
    [Description("Check on or wait for the result of an async command started with ssh_execute_async. Returns the command output with a status line showing exit code, or indicates if the command is still running. Routes automatically to the shell or exec path based on the command_id prefix.")]
    public static async Task<string> SshGetResult(
        SshConnectionManager manager,
        McpServer server,
        IProgress<ProgressNotificationValue>? progress,
        CancellationToken cancellationToken,
        [Description("Connection ID to use")] string connectionId,
        [Description("Command ID returned by ssh_execute_async")] string commandId,
        [Description("Maximum seconds to wait for the command to complete (default 30). If the command hasn't finished, returns a timed out status.")] int timeoutSeconds = 30)
    {
        try
        {
            var heartbeat = CreateHeartbeat(server, progress);
            var result = commandId.StartsWith("e_")
                ? await manager.GetExecAsyncResultAsync(connectionId, commandId, timeoutSeconds, cancellationToken, heartbeat)
                : await manager.GetAsyncResultAsync(connectionId, commandId, timeoutSeconds);
            return FormatCommandResult(result);
        }
        catch (Exception ex)
        {
            return $"[error]\n{ex.Message}";
        }
    }

    [McpServerTool(Name = "ssh_read_output")]
    [Description("Read any new output that has accumulated since the last read. Non-blocking. Use this to check on interactive commands or output from background processes.")]
    public static string SshReadOutput(
        SshConnectionManager manager,
        [Description("Connection ID to read output from")] string connectionId)
    {
        try
        {
            var output = manager.ReadOutput(connectionId);
            if (string.IsNullOrEmpty(output))
                return "(no new output)";
            return output;
        }
        catch (Exception ex)
        {
            return $"Error reading output: {ex.Message}";
        }
    }

    [McpServerTool(Name = "ssh_check_health")]
    [Description("Check if an SSH session is responsive. Sends a small test command and waits for a response.")]
    public static async Task<string> SshCheckHealth(
        SshConnectionManager manager,
        [Description("Connection ID to check")] string connectionId)
    {
        try
        {
            var healthy = await manager.CheckHealthAsync(connectionId);
            return healthy ? $"{connectionId}: healthy" : $"{connectionId}: unhealthy";
        }
        catch (Exception ex)
        {
            return $"{connectionId}: unhealthy ({ex.Message})";
        }
    }

    [McpServerTool(Name = "ssh_send_input")]
    [Description("Send raw input to the shell. Use for interactive prompts, sending Ctrl+C (\\x03), or piping input. No newline is appended — include \\n if needed.")]
    public static string SshSendInput(
        SshConnectionManager manager,
        [Description("Connection ID to send input to")] string connectionId,
        [Description("Raw text to send to the shell")] string input)
    {
        try
        {
            // Unescape common control sequences
            var processed = input
                .Replace("\\n", "\n")
                .Replace("\\r", "\r")
                .Replace("\\t", "\t")
                .Replace("\\x03", "\x03");

            manager.SendInput(connectionId, processed);
            return "Input sent.";
        }
        catch (Exception ex)
        {
            return $"Error sending input: {ex.Message}";
        }
    }

    [McpServerTool(Name = "ssh_list_connections")]
    [Description("List all active SSH connections and their status.")]
    public static string SshListConnections(SshConnectionManager manager)
    {
        try
        {
            var connections = manager.ListConnections();
            if (connections.Count == 0)
                return "No active connections.";

            var sb = new StringBuilder();
            foreach (var c in connections)
            {
                sb.Append(c.ConnectionId);
                sb.Append(c.IsConnected ? " (connected" : " (disconnected");
                if (c.HasSftpSession) sb.Append(", sftp");
                sb.Append($", since {c.ConnectedAt:u})");
                sb.AppendLine();
            }
            return sb.ToString().TrimEnd();
        }
        catch (Exception ex)
        {
            return $"Error listing connections: {ex.Message}";
        }
    }

    [McpServerTool(Name = "ssh_upload_file")]
    [Description("Upload a local file to a remote server via SFTP using an existing SSH connection.")]
    public static string SshUploadFile(
        SshConnectionManager manager,
        [Description("Connection ID to use")] string connectionId,
        [Description("Local file path to upload (supports ~)")] string localPath,
        [Description("Remote destination path")] string remotePath)
    {
        try
        {
            localPath = ExpandLocalPath(localPath);
            if (!File.Exists(localPath))
                return $"Error: Local file not found: {localPath}";

            var sftp = manager.GetSftpClient(connectionId);
            using var fileStream = File.OpenRead(localPath);
            sftp.UploadFile(fileStream, remotePath);

            var fileInfo = new FileInfo(localPath);
            return $"Uploaded {fileInfo.Length} bytes to {remotePath}";
        }
        catch (Exception ex)
        {
            return $"Error uploading file: {ex.Message}";
        }
    }

    [McpServerTool(Name = "ssh_download_file")]
    [Description("Download a file from a remote server via SFTP using an existing SSH connection.")]
    public static string SshDownloadFile(
        SshConnectionManager manager,
        [Description("Connection ID to use")] string connectionId,
        [Description("Remote file path to download")] string remotePath,
        [Description("Local destination path (supports ~)")] string localPath)
    {
        try
        {
            localPath = ExpandLocalPath(localPath);
            var sftp = manager.GetSftpClient(connectionId);
            using var fileStream = File.Create(localPath);
            sftp.DownloadFile(remotePath, fileStream);

            var fileInfo = new FileInfo(localPath);
            return $"Downloaded {fileInfo.Length} bytes to {localPath}";
        }
        catch (Exception ex)
        {
            return $"Error downloading file: {ex.Message}";
        }
    }

    [McpServerTool(Name = "ssh_sync_directory")]
    [Description("Recursively synchronize a local directory to a remote directory via SFTP. Uploads files that are newer or don't exist on the remote, and creates remote subdirectories as needed.")]
    public static string SshSyncDirectory(
        SshConnectionManager manager,
        [Description("Connection ID to use")] string connectionId,
        [Description("Local source directory path (supports ~)")] string localPath,
        [Description("Remote destination directory path")] string remotePath,
        [Description("File search pattern (e.g. \"*\" for all files, \"*.txt\" for text files). Default is \"*\".")] string searchPattern = "*")
    {
        try
        {
            localPath = ExpandLocalPath(localPath);
            if (!Directory.Exists(localPath))
                return $"Error: Local directory not found: {localPath}";

            var sftp = manager.GetSftpClient(connectionId);
            var uploadedFiles = new List<string>();
            SyncDirectoryRecursive(sftp, localPath, remotePath, searchPattern, uploadedFiles);

            if (uploadedFiles.Count == 0)
                return $"Synced {localPath} -> {remotePath}: everything up to date.";

            var sb = new StringBuilder();
            sb.AppendLine($"Synced {uploadedFiles.Count} file(s) from {localPath} -> {remotePath}:");
            foreach (var f in uploadedFiles)
                sb.AppendLine(f);
            return sb.ToString().TrimEnd();
        }
        catch (Exception ex)
        {
            return $"Error synchronizing directories: {ex.Message}";
        }
    }

    private static void SyncDirectoryRecursive(Renci.SshNet.SftpClient sftp, string localDir, string remoteDir, string searchPattern, List<string> uploadedFiles)
    {
        // Ensure remote directory exists
        try { sftp.GetAttributes(remoteDir); }
        catch { sftp.CreateDirectory(remoteDir); }

        // Build a lookup of remote files for comparison
        var remoteEntries = sftp.ListDirectory(remoteDir)
            .Where(e => e.Name != "." && e.Name != "..")
            .ToDictionary(e => e.Name);

        // Sync files matching the pattern
        foreach (var localFile in Directory.EnumerateFiles(localDir, searchPattern))
        {
            var fileName = Path.GetFileName(localFile);
            var remoteFilePath = remoteDir.TrimEnd('/') + "/" + fileName;
            var localInfo = new FileInfo(localFile);

            var needsUpload = true;
            if (remoteEntries.TryGetValue(fileName, out var remoteFile) && !remoteFile.IsDirectory)
            {
                if (remoteFile.LastWriteTimeUtc >= localInfo.LastWriteTimeUtc)
                    needsUpload = false;
            }

            if (needsUpload)
            {
                using var fileStream = File.OpenRead(localFile);
                sftp.UploadFile(fileStream, remoteFilePath, true);
                uploadedFiles.Add(remoteFilePath);
            }
        }

        // Recurse into subdirectories
        foreach (var subDir in Directory.EnumerateDirectories(localDir))
        {
            var dirName = Path.GetFileName(subDir);
            var remoteSubDir = remoteDir.TrimEnd('/') + "/" + dirName;
            SyncDirectoryRecursive(sftp, subDir, remoteSubDir, searchPattern, uploadedFiles);
        }
    }

    [McpServerTool(Name = "ssh_list_directory")]
    [Description("List files and directories in a remote path via SFTP using an existing SSH connection.")]
    public static string SshListDirectory(
        SshConnectionManager manager,
        [Description("Connection ID to use")] string connectionId,
        [Description("Remote directory path to list")] string remotePath)
    {
        try
        {
            var sftp = manager.GetSftpClient(connectionId);
            var entries = sftp.ListDirectory(remotePath)
                .Where(f => f.Name != "." && f.Name != "..")
                .OrderBy(f => !f.IsDirectory)
                .ThenBy(f => f.Name)
                .ToList();

            var sb = new StringBuilder();
            foreach (var f in entries)
            {
                if (f.IsDirectory)
                    sb.AppendLine($"d  {f.Name}/");
                else
                    sb.AppendLine($"f  {f.Length,10}  {f.LastWriteTimeUtc:u}  {f.Name}");
            }
            return sb.ToString().TrimEnd();
        }
        catch (Exception ex)
        {
            return $"Error listing directory: {ex.Message}";
        }
    }

    [McpServerTool(Name = "ssh_read_file")]
    [Description("Read the contents of a remote file via SFTP. Returns the file content as text.")]
    public static string SshReadFile(
        SshConnectionManager manager,
        [Description("Connection ID to use")] string connectionId,
        [Description("Remote file path to read")] string remotePath)
    {
        try
        {
            var sftp = manager.GetSftpClient(connectionId);
            using var stream = sftp.OpenRead(remotePath);
            using var reader = new StreamReader(stream);
            return reader.ReadToEnd();
        }
        catch (Exception ex)
        {
            return $"Error reading remote file: {ex.Message}";
        }
    }

    [McpServerTool(Name = "ssh_write_file")]
    [Description("Write text content to a remote file via SFTP (UTF-8, byte-for-byte; no shell escaping needed). Creates the file if it doesn't exist, overwrites if it does. The parent directory must exist (see ssh_mkdir). Arguments: connectionId, remotePath, content.")]
    public static string SshWriteFile(
        SshConnectionManager manager,
        [Description("Connection ID to use")] string connectionId,
        [Description("Remote file path to write")] string remotePath,
        [Description("Text content to write to the file")] string content)
    {
        try
        {
            // SFTP write of the raw UTF-8 bytes (no BOM, no shell) — content is stored byte-for-byte;
            // quotes, $, backslashes, tabs and CRLF need no escaping. Existing files are truncated.
            var sftp = manager.GetSftpClient(connectionId);
            var bytes = ContentBytes(content);
            using var stream = new MemoryStream(bytes);
            sftp.UploadFile(stream, remotePath, canOverride: true);
            return $"Wrote {bytes.Length} bytes to {remotePath}";
        }
        catch (Exception ex)
        {
            return $"Error writing remote file: {ex.Message}";
        }
    }

    /// <summary>Bytes written by ssh_write_file: UTF-8 without a BOM.</summary>
    public static byte[] ContentBytes(string content) => new UTF8Encoding(false).GetBytes(content);

    private static string ExpandLocalPath(string path) =>
        path == "~" || path.StartsWith("~/")
            ? Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), path.Length > 2 ? path[2..] : "")
            : path;

    [McpServerTool(Name = "ssh_delete")]
    [Description("Delete a remote file or directory via SFTP.")]
    public static string SshDelete(
        SshConnectionManager manager,
        [Description("Connection ID to use")] string connectionId,
        [Description("Remote path to delete")] string remotePath,
        [Description("If true and path is a directory, delete it recursively. Default false.")] bool recursive = false)
    {
        try
        {
            var sftp = manager.GetSftpClient(connectionId);
            var attrs = sftp.GetAttributes(remotePath);

            if (attrs.IsDirectory)
            {
                if (recursive)
                {
                    DeleteDirectoryRecursive(sftp, remotePath);
                    return $"Deleted directory recursively: {remotePath}";
                }
                else
                {
                    sftp.DeleteDirectory(remotePath);
                    return $"Deleted directory: {remotePath}";
                }
            }
            else
            {
                sftp.DeleteFile(remotePath);
                return $"Deleted file: {remotePath}";
            }
        }
        catch (Exception ex)
        {
            return $"Error deleting: {ex.Message}";
        }
    }

    private static void DeleteDirectoryRecursive(Renci.SshNet.SftpClient sftp, string path)
    {
        foreach (var entry in sftp.ListDirectory(path))
        {
            if (entry.Name == "." || entry.Name == "..")
                continue;

            if (entry.IsDirectory)
                DeleteDirectoryRecursive(sftp, entry.FullName);
            else
                sftp.DeleteFile(entry.FullName);
        }
        sftp.DeleteDirectory(path);
    }

    [McpServerTool(Name = "ssh_mkdir")]
    [Description("Create a directory on the remote server via SFTP.")]
    public static string SshMkdir(
        SshConnectionManager manager,
        [Description("Connection ID to use")] string connectionId,
        [Description("Remote directory path to create")] string remotePath,
        [Description("If true, create parent directories as needed. Default false.")] bool parents = false)
    {
        try
        {
            var sftp = manager.GetSftpClient(connectionId);

            if (parents)
            {
                var parts = remotePath.Split('/', StringSplitOptions.RemoveEmptyEntries);
                var current = remotePath.StartsWith('/') ? "/" : "";
                foreach (var part in parts)
                {
                    current = current == "/" ? "/" + part : current + "/" + part;
                    try { sftp.GetAttributes(current); }
                    catch { sftp.CreateDirectory(current); }
                }
            }
            else
            {
                sftp.CreateDirectory(remotePath);
            }

            return $"Created directory: {remotePath}";
        }
        catch (Exception ex)
        {
            return $"Error creating directory: {ex.Message}";
        }
    }

    [McpServerTool(Name = "ssh_file_info")]
    [Description("Get metadata about a remote file or directory via SFTP.")]
    public static string SshFileInfo(
        SshConnectionManager manager,
        [Description("Connection ID to use")] string connectionId,
        [Description("Remote path to inspect")] string remotePath)
    {
        try
        {
            var sftp = manager.GetSftpClient(connectionId);
            var attrs = sftp.GetAttributes(remotePath);

            var type = attrs.IsDirectory ? "directory" : "file";
            var perms = $"{(attrs.OwnerCanRead ? "r" : "-")}{(attrs.OwnerCanWrite ? "w" : "-")}{(attrs.OwnerCanExecute ? "x" : "-")}"
                      + $"{(attrs.GroupCanRead ? "r" : "-")}{(attrs.GroupCanWrite ? "w" : "-")}{(attrs.GroupCanExecute ? "x" : "-")}"
                      + $"{(attrs.OthersCanRead ? "r" : "-")}{(attrs.OthersCanWrite ? "w" : "-")}{(attrs.OthersCanExecute ? "x" : "-")}";

            var sb = new StringBuilder();
            sb.AppendLine($"path: {remotePath}");
            sb.AppendLine($"type: {type}");
            sb.AppendLine($"size: {attrs.Size}");
            sb.AppendLine($"permissions: {perms}");
            sb.AppendLine($"owner/group: {attrs.UserId}/{attrs.GroupId}");
            sb.AppendLine($"modified: {attrs.LastWriteTimeUtc:u}");
            sb.Append($"accessed: {attrs.LastAccessTimeUtc:u}");
            return sb.ToString();
        }
        catch (Exception ex) when (ex is Renci.SshNet.Common.SftpPathNotFoundException)
        {
            return $"path: {remotePath}\nexists: false";
        }
        catch (Exception ex)
        {
            return $"Error getting file info: {ex.Message}";
        }
    }

    private static Func<string, Task> CreateHeartbeat(McpServer server, IProgress<ProgressNotificationValue>? progress)
    {
        return async message =>
        {
            progress?.Report(new ProgressNotificationValue { Progress = 1, Message = message });
            try
            {
                await server.SendNotificationAsync(
                    NotificationMethods.LoggingMessageNotification,
                    new LoggingMessageNotificationParams
                    {
                        Level = LoggingLevel.Debug,
                        Logger = "mcp-ssh",
                        Data = JsonSerializer.SerializeToElement(message)
                    }).ConfigureAwait(false);
            }
            catch
            {
                // Heartbeat must never fail the SSH command. Some clients ignore logging notifications.
            }
        };
    }

    private static string FormatCommandResult(CommandResult result)
    {
        var sb = new StringBuilder();

        if (result.TimedOut)
            sb.AppendLine("[timed out]");
        else
            sb.AppendLine($"[exit code: {result.ExitCode}]");

        if (!string.IsNullOrEmpty(result.Output))
            sb.Append(result.Output);

        return sb.ToString().TrimEnd();
    }
}
