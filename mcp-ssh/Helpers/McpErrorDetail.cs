using ModelContextProtocol.Protocol;
using ModelContextProtocol.Server;

namespace McpSsh.Helpers;

/// <summary>
/// Surfaces the real reason a tool call failed.
///
/// Every tool body catches its own exceptions, but anything that fails *before* the body runs —
/// most commonly argument binding (a misnamed argument such as <c>path</c> instead of
/// <c>remotePath</c>, or a missing required one) — escapes to the SDK, which flattens it into
/// "An error occurred invoking 'X'." with no detail. This filter returns the actual exception
/// message as an <c>isError</c> result so the calling agent can correct itself.
///
/// It also flags the tools' own error strings ("Error ..." / "[error]") as <c>isError</c>.
/// </summary>
public static class McpErrorDetail
{
    public static McpRequestFilter<CallToolRequestParams, CallToolResult> CallToolFilter() =>
        next => async (request, cancellationToken) =>
        {
            CallToolResult result;
            try
            {
                result = await next(request, cancellationToken);
            }
            catch (Exception ex) when (ex is not OperationCanceledException)
            {
                return ErrorResult(request.Params?.Name, ex);
            }

            if (result.IsError != true && LooksLikeToolError(result))
                result.IsError = true;
            return result;
        };

    public static CallToolResult ErrorResult(string? toolName, Exception ex)
    {
        var name = string.IsNullOrEmpty(toolName) ? "tool" : toolName;
        return new CallToolResult
        {
            IsError = true,
            Content = [new TextContentBlock { Text = $"{name} failed: {Describe(ex)}" }]
        };
    }

    /// <summary>Exception message plus inner exception messages (binding errors are often wrapped).</summary>
    public static string Describe(Exception ex)
    {
        var parts = new List<string>();
        for (var e = ex; e != null; e = e.InnerException)
        {
            var msg = $"{e.GetType().Name}: {e.Message}";
            if (!parts.Contains(msg)) parts.Add(msg);
        }
        return string.Join(" -> ", parts);
    }

    public static bool LooksLikeToolError(CallToolResult result)
    {
        if (result.Content is not { Count: 1 } || result.Content[0] is not TextContentBlock text)
            return false;
        var t = text.Text ?? "";
        return t.StartsWith("Error ", StringComparison.Ordinal)
            || t.StartsWith("Error:", StringComparison.Ordinal)
            || t.StartsWith("[error]", StringComparison.Ordinal);
    }
}
