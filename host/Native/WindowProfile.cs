#nullable enable

using System;
using System.Collections;
using System.Collections.Generic;
using System.Diagnostics.CodeAnalysis;
using System.Globalization;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Runtime.Versioning;
using System.Text;

namespace SecondLook;

internal static class WindowProfile
{
    private const uint GaRoot = 2;
    private const int WbemFlagReturnImmediately = 0x10;
    private const int ParentQueryBatchSize = 32;

    internal readonly record struct ProcessInfo(
        uint ProcessId,
        uint ParentProcessId,
        string Name,
        string? CommandLine,
        DateTimeOffset? CreatedUtc = null);

    // Cache only the resolved account, never command lines. A replacement app or
    // server invalidates the cache immediately, including Windows PID reuse.
    private sealed record Cache(uint Window, long WindowStart, uint Server, long ServerStart, string Account);
    private static Cache? last;

    private static long Started(uint pid)
    {
        try
        {
            using var proc = System.Diagnostics.Process.GetProcessById((int)pid);
            return proc.StartTime.ToFileTimeUtc();
        }
        catch (Exception ex) when (ex is ArgumentException or InvalidOperationException or System.ComponentModel.Win32Exception)
        {
            return 0;
        }
    }

    internal static string? Resolve(IntPtr hwnd)
    {
        if (hwnd == IntPtr.Zero || !OperatingSystem.IsWindows())
        {
            return null;
        }

        IntPtr rootHwnd = GetAncestor(hwnd, GaRoot);
        IntPtr targetHwnd = rootHwnd != IntPtr.Zero ? rootHwnd : hwnd;
        if (GetWindowThreadProcessId(targetHwnd, out uint windowPid) == 0 || windowPid == 0)
        {
            return null;
        }

        var stamp = Started(windowPid);
        if (stamp == 0) return null;
        var hit = System.Threading.Volatile.Read(ref last);
        if (hit?.Window == windowPid && hit.WindowStart == stamp && Started(hit.Server) == hit.ServerStart)
            return hit.Account;
        string userProfileDir = Environment.GetFolderPath(
            Environment.SpecialFolder.UserProfile,
            Environment.SpecialFolderOption.DoNotVerify);
        if (string.IsNullOrWhiteSpace(userProfileDir))
        {
            return null;
        }

        IReadOnlyList<ProcessInfo>? snapshot = TryQueryProcessTreeFromWmi(windowPid);
        if (snapshot == null) return null;
        string? account = ResolveFromSnapshot(windowPid, snapshot, userProfileDir);
        if (account == null || Started(windowPid) != stamp) return null;
        foreach (var proc in snapshot)
        {
            if (proc.CommandLine == null || !IsGrandchildProcessName(proc.Name)) continue;
            long serverStamp = Started(proc.ProcessId);
            if (serverStamp == 0) return null;
            System.Threading.Volatile.Write(ref last, new Cache(windowPid, stamp, proc.ProcessId, serverStamp, account));
            return account;
        }
        return null;
    }

    internal static string? ResolveFromSnapshot(
        uint windowPid,
        IReadOnlyList<ProcessInfo> processes,
        string userProfileDir)
    {
        if (windowPid == 0 || processes is null || processes.Count == 0 || string.IsNullOrWhiteSpace(userProfileDir))
        {
            return null;
        }

        ProcessInfo? windowProc = null;
        for (int i = 0; i < processes.Count; i++)
        {
            if (processes[i].ProcessId == windowPid)
            {
                if (windowProc is not null)
                {
                    return null;
                }

                windowProc = processes[i];
            }
        }

        if (windowProc is null || !IsAllowedWindowProcessName(windowProc.Value.Name))
        {
            return null;
        }

        Dictionary<uint, ProcessInfo> directParents = new();
        for (int i = 0; i < processes.Count; i++)
        {
            ProcessInfo proc = processes[i];
            if (proc.ParentProcessId != windowPid || proc.ProcessId == windowPid)
            {
                continue;
            }

            if (!IsDirectParentProcessName(proc.Name))
            {
                continue;
            }

            if (!IsChronologicallyValid(windowProc.Value.CreatedUtc, proc.CreatedUtc))
            {
                continue;
            }

            if (!directParents.TryAdd(proc.ProcessId, proc))
            {
                return null;
            }
        }

        if (directParents.Count == 0)
        {
            return null;
        }

        ProcessInfo? uniqueGrandchild = null;
        for (int i = 0; i < processes.Count; i++)
        {
            ProcessInfo proc = processes[i];
            if (!IsGrandchildProcessName(proc.Name))
            {
                continue;
            }

            if (proc.ProcessId == windowPid || proc.ProcessId == proc.ParentProcessId)
            {
                continue;
            }

            if (!directParents.TryGetValue(proc.ParentProcessId, out ProcessInfo parent))
            {
                continue;
            }

            if (!IsChronologicallyValid(parent.CreatedUtc, proc.CreatedUtc))
            {
                continue;
            }

            if (uniqueGrandchild is not null)
            {
                return null;
            }

            uniqueGrandchild = proc;
        }

        if (uniqueGrandchild is null)
        {
            return null;
        }

        return ResolveFromCommandLine(uniqueGrandchild.Value.CommandLine, userProfileDir);
    }

    internal static string? ResolveFromCommandLine(string? commandLine, string userProfileDir)
    {
        if (string.IsNullOrWhiteSpace(commandLine))
        {
            return null;
        }

        if (!TrySplitWindowsPath(userProfileDir, out string userRoot, out List<string> userSegments))
        {
            return null;
        }

        List<string> args = SplitWindowsCommandLine(commandLine);
        int subcommandIndex = FindAppServerSubcommandIndex(args);
        if (subcommandIndex < 0)
        {
            return null;
        }

        string? resolved = null;
        for (int i = subcommandIndex + 1; i < args.Count; i++)
        {
            string token = args[i];
            if (token == "--")
            {
                break;
            }

            if (TryReadLaunchCwdOption(args, ref i, out string? rawPath))
            {
                if (rawPath is not null &&
                    TryExtractProfileBasename(rawPath, userRoot, userSegments, out string? basename))
                {
                    if (resolved is null)
                    {
                        resolved = basename;
                    }
                    else if (!string.Equals(resolved, basename, StringComparison.OrdinalIgnoreCase))
                    {
                        return null;
                    }
                }

                continue;
            }

            if (IsKnownValueTakingOption(token) && i + 1 < args.Count)
            {
                i++;
            }
        }

        return resolved;
    }

    internal static List<string> SplitWindowsCommandLine(string commandLine)
    {
        List<string> args = new();
        if (string.IsNullOrEmpty(commandLine))
        {
            return args;
        }

        int len = commandLine.Length;
        int i = 0;

        while (i < len && IsWhitespace(commandLine[i]))
        {
            i++;
        }

        if (i >= len)
        {
            return args;
        }

        StringBuilder current = new();
        bool inQuotes = false;

        // argv[0] follows CommandLineToArgvW rules (quotes toggle, backslashes are literal).
        while (i < len)
        {
            char c = commandLine[i];
            if (c == '"')
            {
                inQuotes = !inQuotes;
                i++;
            }
            else if (!inQuotes && IsWhitespace(c))
            {
                break;
            }
            else
            {
                current.Append(c);
                i++;
            }
        }

        args.Add(current.ToString());

        while (i < len)
        {
            while (i < len && IsWhitespace(commandLine[i]))
            {
                i++;
            }

            if (i >= len)
            {
                break;
            }

            current.Clear();
            inQuotes = false;

            while (i < len)
            {
                char c = commandLine[i];
                if (!inQuotes && IsWhitespace(c))
                {
                    break;
                }

                if (c == '\\')
                {
                    int slashStart = i;
                    while (i < len && commandLine[i] == '\\')
                    {
                        i++;
                    }

                    int slashCount = i - slashStart;
                    if (i < len && commandLine[i] == '"')
                    {
                        current.Append('\\', slashCount / 2);
                        if ((slashCount & 1) == 1)
                        {
                            current.Append('"');
                            i++;
                        }
                    }
                    else
                    {
                        current.Append('\\', slashCount);
                    }
                }
                else if (c == '"')
                {
                    if (inQuotes && i + 1 < len && commandLine[i + 1] == '"')
                    {
                        current.Append('"');
                        i += 2;
                    }
                    else
                    {
                        inQuotes = !inQuotes;
                        i++;
                    }
                }
                else
                {
                    current.Append(c);
                    i++;
                }
            }

            args.Add(current.ToString());
        }

        return args;
    }

    internal static bool TryExtractProfileBasename(
        string rawPath,
        string userProfileDir,
        [NotNullWhen(true)] out string? basename)
    {
        if (!TrySplitWindowsPath(userProfileDir, out string userRoot, out List<string> userSegments))
        {
            basename = null;
            return false;
        }

        return TryExtractProfileBasename(rawPath, userRoot, userSegments, out basename);
    }

    internal static DateTimeOffset? TryParseWmiDateTime(string? dmtf)
    {
        if (string.IsNullOrEmpty(dmtf) || dmtf.Length != 25 || dmtf[14] != '.')
        {
            return null;
        }

        char sign = dmtf[21];
        if (sign != '+' && sign != '-')
        {
            return null;
        }

        ReadOnlySpan<char> span = dmtf.AsSpan();
        if (!TryParseFixedInt(span.Slice(0, 4), out int year) ||
            !TryParseFixedInt(span.Slice(4, 2), out int month) ||
            !TryParseFixedInt(span.Slice(6, 2), out int day) ||
            !TryParseFixedInt(span.Slice(8, 2), out int hour) ||
            !TryParseFixedInt(span.Slice(10, 2), out int minute) ||
            !TryParseFixedInt(span.Slice(12, 2), out int second) ||
            !TryParseFixedInt(span.Slice(15, 6), out int microseconds) ||
            !TryParseFixedInt(span.Slice(22, 3), out int offsetMinutes))
        {
            return null;
        }

        if (year < 1 || year > 9999 ||
            month < 1 || month > 12 ||
            day < 1 || day > DateTime.DaysInMonth(year, month) ||
            hour > 23 || minute > 59 || second > 59 ||
            offsetMinutes > 840)
        {
            return null;
        }

        try
        {
            DateTime local = new DateTime(year, month, day, hour, minute, second, DateTimeKind.Unspecified)
                .AddTicks(microseconds * 10L);
            TimeSpan offset = TimeSpan.FromMinutes(sign == '-' ? -offsetMinutes : offsetMinutes);
            return new DateTimeOffset(local, offset).ToUniversalTime();
        }
        catch (ArgumentOutOfRangeException)
        {
            return null;
        }
    }

    private static bool TryExtractProfileBasename(
        string rawPath,
        string userRoot,
        List<string> userSegments,
        [NotNullWhen(true)] out string? basename)
    {
        basename = null;
        if (!TrySplitWindowsPath(rawPath, out string pathRoot, out List<string> pathSegments))
        {
            return false;
        }

        if (!string.Equals(pathRoot, userRoot, StringComparison.OrdinalIgnoreCase))
        {
            return false;
        }

        if (pathSegments.Count <= userSegments.Count)
        {
            return false;
        }

        for (int i = 0; i < userSegments.Count; i++)
        {
            if (!string.Equals(pathSegments[i], userSegments[i], StringComparison.OrdinalIgnoreCase))
            {
                return false;
            }
        }

        string candidate = pathSegments[userSegments.Count];
        if (!IsValidCodexProfileBasename(candidate))
        {
            return false;
        }

        basename = candidate;
        return true;
    }

    private static bool TrySplitWindowsPath(
        string rawPath,
        out string root,
        out List<string> segments)
    {
        root = string.Empty;
        segments = new List<string>();

        if (string.IsNullOrEmpty(rawPath))
        {
            return false;
        }

        string normalized = rawPath.Replace('/', '\\');
        if (normalized.StartsWith(@"\\?\UNC\", StringComparison.OrdinalIgnoreCase))
        {
            normalized = @"\\" + normalized.Substring(8);
        }
        else if (normalized.StartsWith(@"\\?\", StringComparison.Ordinal))
        {
            normalized = normalized.Substring(4);
        }

        for (int i = 0; i < normalized.Length; i++)
        {
            char ch = normalized[i];
            if (ch < 0x20 || ch is '<' or '>' or '"' or '|' or '?' or '*')
            {
                return false;
            }
        }

        string rest;
        if (normalized.Length >= 3 &&
            IsAsciiLetter(normalized[0]) &&
            normalized[1] == ':' &&
            normalized[2] == '\\')
        {
            root = $"{char.ToUpperInvariant(normalized[0])}:\\";
            rest = normalized.Substring(3);
        }
        else if (normalized.StartsWith(@"\\", StringComparison.Ordinal))
        {
            string afterPrefix = normalized.Substring(2);
            int firstSlash = afterPrefix.IndexOf('\\');
            if (firstSlash <= 0)
            {
                return false;
            }

            string server = afterPrefix.Substring(0, firstSlash);
            string afterServer = afterPrefix.Substring(firstSlash + 1);
            int secondSlash = afterServer.IndexOf('\\');
            string share = secondSlash >= 0 ? afterServer.Substring(0, secondSlash) : afterServer;

            if (string.IsNullOrEmpty(share) ||
                server is "." or ".." ||
                share is "." or ".." ||
                server.Contains(':') ||
                share.Contains(':'))
            {
                return false;
            }

            root = $@"\\{server}\{share}";
            rest = secondSlash >= 0 ? afterServer.Substring(secondSlash + 1) : string.Empty;
        }
        else
        {
            return false;
        }

        if (rest.Contains(':'))
        {
            return false;
        }

        string[] parts = rest.Split('\\');
        for (int i = 0; i < parts.Length; i++)
        {
            string part = parts[i];
            if (part.Length == 0 || part == ".")
            {
                continue;
            }

            if (part == "..")
            {
                if (segments.Count == 0)
                {
                    return false;
                }

                segments.RemoveAt(segments.Count - 1);
                continue;
            }

            segments.Add(part);
        }

        return true;
    }

    private static bool IsValidCodexProfileBasename(string candidate)
    {
        if (string.IsNullOrEmpty(candidate))
        {
            return false;
        }

        char last = candidate[^1];
        if (last == '.' || char.IsWhiteSpace(last))
        {
            return false;
        }

        if (string.Equals(candidate, ".codex", StringComparison.OrdinalIgnoreCase))
        {
            return true;
        }

        const string prefix = ".codex-";
        if (!candidate.StartsWith(prefix, StringComparison.OrdinalIgnoreCase) ||
            candidate.Length <= prefix.Length)
        {
            return false;
        }

        ReadOnlySpan<char> alias = candidate.AsSpan(prefix.Length);
        if (char.IsWhiteSpace(alias[0]))
        {
            return false;
        }

        for (int i = 0; i < alias.Length; i++)
        {
            char ch = alias[i];
            if (ch < 0x20 || ch is '<' or '>' or ':' or '"' or '/' or '\\' or '|' or '?' or '*')
            {
                return false;
            }
        }

        return true;
    }

    private static int FindAppServerSubcommandIndex(IReadOnlyList<string> args)
    {
        for (int i = 1; i < args.Count; i++)
        {
            string token = args[i];
            if (token == "--")
            {
                return -1;
            }

            if (token == "app-server")
            {
                return i;
            }

            if (!token.StartsWith("-", StringComparison.Ordinal))
            {
                return -1;
            }

            if (token.Contains('='))
            {
                continue;
            }

            if (IsKnownValueTakingOption(token))
            {
                i++;
                continue;
            }

            if (IsKnownBooleanGlobalOption(token))
            {
                continue;
            }

            return -1;
        }

        return -1;
    }

    private static bool TryReadLaunchCwdOption(
        IReadOnlyList<string> args,
        ref int index,
        out string? value)
    {
        string token = args[index];
        if (token == "--mcp-launch-cwd" || token == "--plugin-mcp-launch-cwd")
        {
            if (index + 1 < args.Count)
            {
                // Desktop app-server supplies <tool> <executable or alias> <cwd>.
                if (index + 3 < args.Count && !args[index+1].Contains('\\')
                    && !args[index+1].StartsWith('-') && !args[index+2].StartsWith('-')
                    && !args[index+3].StartsWith('-'))
                    index += 2;
                value = args[++index];
                return true;
            }

            value = null;
            return true;
        }

        const string mcpPrefix = "--mcp-launch-cwd=";
        if (token.StartsWith(mcpPrefix, StringComparison.Ordinal))
        {
            value = token.Substring(mcpPrefix.Length);
            return true;
        }

        const string pluginPrefix = "--plugin-mcp-launch-cwd=";
        if (token.StartsWith(pluginPrefix, StringComparison.Ordinal))
        {
            value = token.Substring(pluginPrefix.Length);
            return true;
        }

        value = null;
        return false;
    }

    private static bool IsKnownValueTakingOption(string token) => token is
        "-c" or "--config" or
        "-p" or "--profile" or
        "-m" or "--model" or
        "-C" or "--cd" or
        "-s" or "--sandbox" or
        "-a" or "--ask-for-approval" or
        "-i" or "--image" or
        "--add-dir" or
        "--enable" or
        "--disable" or
        "--color" or
        "--local-provider" or
        "--listen";

    private static bool IsKnownBooleanGlobalOption(string token) => token is
        "--oss" or
        "--search" or
        "--full-auto" or
        "--dangerously-bypass-approvals-and-sandbox" or
        "--no-alt-screen";

    private static bool IsAllowedWindowProcessName(string? name) =>
        string.Equals(name, "ChatGPT.exe", StringComparison.OrdinalIgnoreCase) ||
        string.Equals(name, "Codex.exe", StringComparison.OrdinalIgnoreCase);

    private static bool IsDirectParentProcessName(string? name) =>
        string.Equals(name, "ChatGPT.exe", StringComparison.OrdinalIgnoreCase);

    private static bool IsGrandchildProcessName(string? name) =>
        string.Equals(name, "codex.exe", StringComparison.OrdinalIgnoreCase);

    private static bool IsChronologicallyValid(DateTimeOffset? parentCreatedUtc, DateTimeOffset? childCreatedUtc) =>
        parentCreatedUtc is null || childCreatedUtc is null || childCreatedUtc.Value >= parentCreatedUtc.Value;

    private static bool IsWhitespace(char c) => c == ' ' || c == '\t';

    private static bool IsAsciiLetter(char c) => (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z');

    private static bool TryParseFixedInt(ReadOnlySpan<char> span, out int value) =>
        int.TryParse(span, NumberStyles.None, CultureInfo.InvariantCulture, out value);

    [SupportedOSPlatform("windows")]
    private static IReadOnlyList<ProcessInfo>? TryQueryProcessTreeFromWmi(uint windowPid)
    {
        object? locator = null;
        object? services = null;

        try
        {
            Type? locatorType = Type.GetTypeFromProgID("WbemScripting.SWbemLocator", throwOnError: false);
            if (locatorType is null)
            {
                return null;
            }

            locator = Activator.CreateInstance(locatorType);
            if (locator is null)
            {
                return null;
            }

            services = locatorType.InvokeMember(
                "ConnectServer",
                BindingFlags.InvokeMethod,
                binder: null,
                target: locator,
                args: [".", @"root\cimv2"]);
            if (services is null)
            {
                return null;
            }

            string rootQuery = FormattableString.Invariant(
                $"SELECT ProcessId, ParentProcessId, Name, CreationDate FROM Win32_Process WHERE ProcessId = {windowPid}");
            List<ProcessInfo> rootProcs = QueryProcesses(services, rootQuery, includeCommandLine: false);
            if (rootProcs.Count != 1 || !IsAllowedWindowProcessName(rootProcs[0].Name))
            {
                return null;
            }

            ProcessInfo windowProc = rootProcs[0];
            string parentQuery = FormattableString.Invariant(
                $"SELECT ProcessId, ParentProcessId, Name, CreationDate FROM Win32_Process WHERE ParentProcessId = {windowPid} AND Name = 'ChatGPT.exe'");
            List<ProcessInfo> rawParents = QueryProcesses(services, parentQuery, includeCommandLine: false);

            List<ProcessInfo> snapshot = new(1 + rawParents.Count + 2) { windowProc };
            List<uint> parentPids = new(rawParents.Count);
            HashSet<uint> seenParentPids = new();

            for (int i = 0; i < rawParents.Count; i++)
            {
                ProcessInfo parent = rawParents[i];
                if (parent.ProcessId == windowPid ||
                    !IsDirectParentProcessName(parent.Name) ||
                    !IsChronologicallyValid(windowProc.CreatedUtc, parent.CreatedUtc))
                {
                    continue;
                }

                if (seenParentPids.Add(parent.ProcessId))
                {
                    parentPids.Add(parent.ProcessId);
                    snapshot.Add(parent);
                }
            }

            if (parentPids.Count == 0)
            {
                return null;
            }

            for (int start = 0; start < parentPids.Count; start += ParentQueryBatchSize)
            {
                int end = Math.Min(start + ParentQueryBatchSize, parentPids.Count);
                StringBuilder whereClause = new();
                for (int j = start; j < end; j++)
                {
                    if (j > start)
                    {
                        whereClause.Append(" OR ");
                    }

                    whereClause.Append("ParentProcessId = ");
                    whereClause.Append(parentPids[j].ToString(CultureInfo.InvariantCulture));
                }

                string grandchildQuery =
                    $"SELECT ProcessId, ParentProcessId, Name, CommandLine, CreationDate FROM Win32_Process WHERE Name = 'codex.exe' AND ({whereClause})";
                List<ProcessInfo> grandchildren = QueryProcesses(services, grandchildQuery, includeCommandLine: true);
                for (int k = 0; k < grandchildren.Count; k++)
                {
                    snapshot.Add(grandchildren[k]);
                }
            }

            return snapshot;
        }
        catch (Exception ex) when (ex is COMException or InvalidCastException or TargetInvocationException or UnauthorizedAccessException or PlatformNotSupportedException)
        {
            return null;
        }
        finally
        {
            ReleaseComObject(services);
            ReleaseComObject(locator);
        }
    }

    [SupportedOSPlatform("windows")]
    private static List<ProcessInfo> QueryProcesses(object services, string wql, bool includeCommandLine)
    {
        List<ProcessInfo> results = new();
        object? resultSet = null;
        IEnumerator? enumerator = null;

        try
        {
            // .NET requests a fresh COM enumerator; a forward-only cursor fails here.
            resultSet = services.GetType().InvokeMember(
                "ExecQuery",
                BindingFlags.InvokeMethod,
                binder: null,
                target: services,
                args: [wql, "WQL", WbemFlagReturnImmediately]);

            if (resultSet is not IEnumerable enumerable)
            {
                return results;
            }

            enumerator = enumerable.GetEnumerator();
            while (enumerator.MoveNext())
            {
                object? item = enumerator.Current;
                if (item is null)
                {
                    continue;
                }

                try
                {
                    if (TryReadProcessInfo(item, includeCommandLine, out ProcessInfo info))
                    {
                        results.Add(info);
                    }
                }
                finally
                {
                    ReleaseComObject(item);
                }
            }
        }
        finally
        {
            if (enumerator is IDisposable disposable)
            {
                disposable.Dispose();
            }

            ReleaseComObject(enumerator);
            ReleaseComObject(resultSet);
        }

        return results;
    }

    [SupportedOSPlatform("windows")]
    private static bool TryReadProcessInfo(object comProcess, bool includeCommandLine, out ProcessInfo info)
    {
        info = default;

        try
        {
            object? rawPid = GetComProperty(comProcess, "ProcessId");
            object? rawParentPid = GetComProperty(comProcess, "ParentProcessId");
            object? rawName = GetComProperty(comProcess, "Name");
            if (rawPid is null or DBNull || rawParentPid is null or DBNull || rawName is not string name || string.IsNullOrWhiteSpace(name))
            {
                return false;
            }

            uint pid = Convert.ToUInt32(rawPid, CultureInfo.InvariantCulture);
            uint parentPid = Convert.ToUInt32(rawParentPid, CultureInfo.InvariantCulture);

            string? commandLine = null;
            if (includeCommandLine)
            {
                object? rawCmd = GetComProperty(comProcess, "CommandLine");
                if (rawCmd is string cmd)
                {
                    commandLine = cmd;
                }
            }

            object? rawCreated = GetComProperty(comProcess, "CreationDate");
            DateTimeOffset? createdUtc = rawCreated is string createdStr
                ? TryParseWmiDateTime(createdStr)
                : null;

            info = new ProcessInfo(pid, parentPid, name, commandLine, createdUtc);
            return true;
        }
        catch (Exception ex) when (ex is COMException or InvalidCastException or OverflowException or FormatException or TargetInvocationException)
        {
            return false;
        }
    }

    [SupportedOSPlatform("windows")]
    private static object? GetComProperty(object comObject, string propertyName) =>
        comObject.GetType().InvokeMember(
            propertyName,
            BindingFlags.GetProperty,
            binder: null,
            target: comObject,
            args: null);

    [SupportedOSPlatform("windows")]
    private static void ReleaseComObject(object? comObject)
    {
        if (comObject is not null && Marshal.IsComObject(comObject))
        {
            Marshal.FinalReleaseComObject(comObject);
        }
    }

    [DllImport("user32.dll")]
    private static extern IntPtr GetAncestor(IntPtr hwnd, uint gaFlags);

    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);
}
