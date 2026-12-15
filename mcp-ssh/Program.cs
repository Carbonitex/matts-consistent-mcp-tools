using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Hosting;
using Microsoft.Extensions.Logging;
using McpSsh.Helpers;
using McpSsh.Services;

AppDomain.CurrentDomain.UnhandledException += (_, e) =>
{
    try { Console.Error.WriteLine($"[mcp-ssh] Unhandled: {e.ExceptionObject}"); } catch { /* ignore */ }
};

TaskScheduler.UnobservedTaskException += (_, e) =>
{
    try { Console.Error.WriteLine($"[mcp-ssh] Unobserved task: {e.Exception}"); } catch { /* ignore */ }
    e.SetObserved();
};

var builder = Host.CreateApplicationBuilder(args);

builder.Logging.AddConsole(options =>
{
    options.LogToStandardErrorThreshold = LogLevel.Trace;
});

builder.Services.AddSingleton<SshConnectionManager>();

builder.Services
    .AddMcpServer()
    .WithStdioServerTransport()
    .WithToolsFromAssembly()
    // Without this, exceptions outside a tool body (e.g. a misnamed/missing argument) reach the
    // client only as "An error occurred invoking 'X'." with no detail.
    .AddCallToolFilter(McpErrorDetail.CallToolFilter());

var app = builder.Build();

var lifetime = app.Services.GetRequiredService<IHostApplicationLifetime>();
var manager = app.Services.GetRequiredService<SshConnectionManager>();
lifetime.ApplicationStopping.Register(() => manager.DisconnectAll());

await app.RunAsync();
