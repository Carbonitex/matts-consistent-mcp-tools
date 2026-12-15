using System.Diagnostics;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using McpSsh.Helpers;
using McpSsh.Tools;
using ModelContextProtocol.Protocol;
using Xunit;

namespace McpSsh.Tests;

public class McpErrorDetailTests
{
    [Fact]
    public void DescribeIncludesInnerExceptions()
    {
        var ex = new InvalidOperationException("outer", new ArgumentException("missing 'remotePath'"));
        var text = McpErrorDetail.Describe(ex);
        Assert.Contains("outer", text);
        Assert.Contains("missing 'remotePath'", text);
    }

    [Theory]
    [InlineData("Error writing remote file: denied", true)]
    [InlineData("Error: Local file not found: x", true)]
    [InlineData("[error]\nboom", true)]
    [InlineData("Wrote 10 bytes to /tmp/x", false)]
    [InlineData("[exit code: 1]\nError in output", false)]
    public void FlagsToolErrorStrings(string text, bool expected)
    {
        var result = new CallToolResult { Content = [new TextContentBlock { Text = text }] };
        Assert.Equal(expected, McpErrorDetail.LooksLikeToolError(result));
    }

    [Fact]
    public void WriteContentIsUtf8WithoutBomAndUnmodified()
    {
        var content = "#!/bin/bash\nH=(-H \"a: b\")\necho \"${H[@]}\" '$x' \\n `date` $(id)\ttab\r\nhéllo ✓ 日本";
        var bytes = SshTools.ContentBytes(content);
        Assert.False(bytes.Length >= 3 && bytes[0] == 0xEF && bytes[1] == 0xBB && bytes[2] == 0xBF);
        Assert.Equal(content, Encoding.UTF8.GetString(bytes));
    }

    /// <summary>
    /// End-to-end over stdio: a misnamed argument (path instead of remotePath) used to come back as
    /// the bare "An error occurred invoking 'ssh_write_file'." — it must name the missing parameter.
    /// </summary>
    [Fact]
    public async Task MisnamedArgumentReturnsDetailedError()
    {
        var dll = Path.Combine(AppContext.BaseDirectory, "mcp-ssh.dll");
        var psi = new ProcessStartInfo("dotnet", $"\"{dll}\"")
        {
            RedirectStandardInput = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            UseShellExecute = false,
        };
        using var proc = Process.Start(psi)!;
        _ = proc.StandardError.ReadToEndAsync();
        try
        {
            var id = 0;
            async Task<JsonNode> Rpc(string method, object? prms)
            {
                id++;
                var msg = new JsonObject { ["jsonrpc"] = "2.0", ["id"] = id, ["method"] = method };
                if (prms != null) msg["params"] = JsonSerializer.SerializeToNode(prms);
                await proc.StandardInput.WriteLineAsync(msg.ToJsonString());
                await proc.StandardInput.FlushAsync();
                using var cts = new CancellationTokenSource(TimeSpan.FromSeconds(30));
                while (true)
                {
                    var line = await proc.StandardOutput.ReadLineAsync(cts.Token)
                               ?? throw new Exception("server closed stdout");
                    var node = JsonNode.Parse(line)!;
                    if (node["id"]?.GetValue<int>() == id) return node;
                }
            }

            await Rpc("initialize", new
            {
                protocolVersion = "2024-11-05",
                capabilities = new { },
                clientInfo = new { name = "test", version = "1" }
            });
            await proc.StandardInput.WriteLineAsync("{\"jsonrpc\":\"2.0\",\"method\":\"notifications/initialized\"}");

            var resp = await Rpc("tools/call", new
            {
                name = "ssh_write_file",
                arguments = new { connectionId = "x", path = "/tmp/x.sh", content = "echo \"hi\"" }
            });
            var result = resp["result"]!;
            var text = result["content"]![0]!["text"]!.GetValue<string>();
            Assert.True(result["isError"]?.GetValue<bool>());
            Assert.Contains("remotePath", text);
            Assert.DoesNotContain("An error occurred invoking", text);

            // A tool-level failure (unknown connection) is flagged isError too.
            resp = await Rpc("tools/call", new
            {
                name = "ssh_write_file",
                arguments = new { connectionId = "nope", remotePath = "/tmp/x.sh", content = "x" }
            });
            result = resp["result"]!;
            Assert.True(result["isError"]?.GetValue<bool>());
            Assert.Contains("No connection found", result["content"]![0]!["text"]!.GetValue<string>());
        }
        finally
        {
            try { proc.Kill(true); } catch { }
        }
    }
}
