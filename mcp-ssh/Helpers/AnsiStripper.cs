using System.Text.RegularExpressions;

namespace McpSsh.Helpers;

public static partial class AnsiStripper
{
    // Matches ANSI/VT100 escape sequences:
    // - CSI sequences: ESC [ (params) final_byte  (e.g. [?2004l, [01;31m, [K)
    // - OSC sequences: ESC ] ... BEL/ST           (e.g. ]0;user@host:~)
    // - Two-char escape sequences: ESC (char)     (e.g. ESC(B, ESC[?...)
    [GeneratedRegex(@"\x1B\[[0-9;?]*[A-Za-z]|\x1B\][^\x07]*(?:\x07|\x1B\\)|\x1B[()][0-9A-Za-z]|\x1B[A-Za-z]")]
    private static partial Regex AnsiEscapeRegex();

    public static string Strip(string input)
    {
        if (string.IsNullOrEmpty(input))
            return input;
        return AnsiEscapeRegex().Replace(input, string.Empty);
    }
}
