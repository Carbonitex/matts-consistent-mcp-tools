using McpSsh.Services;
using Renci.SshNet;
using Xunit;

namespace McpSsh.Tests;

public class SshSessionSettingsTests
{
    [Fact]
    public void KeepAliveIsEnabled()
    {
        Assert.True(SshSessionSettings.KeepAliveInterval > TimeSpan.Zero);
        Assert.True(SshSessionSettings.KeepAliveInterval < TimeSpan.FromSeconds(30));
    }

    [Fact]
    public void CommandTimeoutStaysInfinite()
    {
        // Finite CommandTimeout is what crashed the MCP process: SSH.NET fires
        // CancelAsync on a timer thread, which can throw unhandled and/or
        // WaitOnHandle-disconnect the whole session.
        Assert.Equal(Timeout.InfiniteTimeSpan, SshSessionSettings.CommandTimeout);
    }

    [Fact]
    public void ChannelCloseTimeoutIsLongerThanSshNetDefault()
    {
        Assert.True(SshSessionSettings.ChannelCloseTimeout > TimeSpan.FromSeconds(1));
    }

    [Fact]
    public void ApplySetsConnectionInfoTimeouts()
    {
        var conn = new ConnectionInfo("127.0.0.1", 22, "user", new PasswordAuthenticationMethod("user", "x"));
        Assert.Equal(TimeSpan.FromSeconds(30), conn.Timeout);
        Assert.Equal(TimeSpan.FromSeconds(1), conn.ChannelCloseTimeout);

        SshSessionSettings.Apply(conn);

        Assert.Equal(SshSessionSettings.ConnectTimeout, conn.Timeout);
        Assert.Equal(SshSessionSettings.ChannelCloseTimeout, conn.ChannelCloseTimeout);
    }

    [Fact]
    public void TruncateOutputLeavesSmallStringsAlone()
    {
        var (output, truncated) = SshSessionSettings.TruncateOutput("hello");
        Assert.False(truncated);
        Assert.Equal("hello", output);
    }

    [Fact]
    public void TruncateOutputKeepsTheTail()
    {
        var huge = new string('a', SshSessionSettings.MaxOutputChars + 500) + "\nTAIL";
        var (output, truncated) = SshSessionSettings.TruncateOutput(huge);
        Assert.True(truncated);
        Assert.StartsWith(SshSessionSettings.TruncationNotice, output);
        Assert.EndsWith("TAIL", output);
        Assert.True(output.Length < huge.Length);
    }
}
