using System;
using System.Diagnostics;
using System.IO;
using System.Text;

internal static class Launcher
{
    // Escape a Windows argument, including runs of backslashes preceding quotes.
    private static string Quote(string value)
    {
        var text = new StringBuilder("\"");
        int slashes = 0;
        foreach (char c in value)
        {
            if (c == '\\')
            {
                slashes++;
                continue;
            }
            text.Append('\\', c == '"' ? 2 * slashes + 1 : slashes);
            text.Append(c);
            slashes = 0;
        }
        return text.Append('\\', 2 * slashes).Append('"').ToString();
    }

    [STAThread]
    private static int Main(string[] args)
    {
        string root = AppDomain.CurrentDomain.BaseDirectory;
        try
        {
            var command = new ProcessStartInfo
            {
                FileName = Path.Combine(root, "runtime", "pythonw.exe"),
                WorkingDirectory = root,
                UseShellExecute = false,
                Arguments = "-B -X utf8 -m tiara " + String.Join(" ", Array.ConvertAll(args, Quote))
            };
            using (var child = Process.Start(command))
            {
                child.WaitForExit();
                return child.ExitCode;
            }
        }
        catch (Exception error)
        {
            try
            {
                string logs = Path.Combine(root, "logs");
                Directory.CreateDirectory(logs);
                File.AppendAllText(Path.Combine(logs, "error.log"), error + Environment.NewLine);
            }
            catch (Exception) { }
            return 1;
        }
    }
}
