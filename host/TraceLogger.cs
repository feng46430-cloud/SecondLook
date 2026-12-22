using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;

namespace SecondLook;

internal sealed class TraceLogger : IDisposable
{
    private const long MaxFileBytes = 50L * 1024 * 1024;
    private const int MaxRotations = 3;
    private const int RetainDays = 14;
    private const int QueueCapacity = 4096;

    private static readonly Regex LogFileRegex = new(
        @"^\d{8}-host(?:\.\d+)?\.jsonl(?:\.\d+)?$",
        RegexOptions.Compiled | RegexOptions.IgnoreCase);

    private static readonly HashSet<string> CompactRedactKeys = new(StringComparer.OrdinalIgnoreCase)
    {
        "packet", "raw_output", "body", "injected_text", "draft_text",
        "prompt", "reply", "before", "after", "text",
    };

    private static readonly JsonSerializerOptions JsonOpts = new()
    {
        Encoder = JavaScriptEncoder.UnsafeRelaxedJsonEscaping,
    };

    private readonly string _logDir;
    private readonly string _level;
    private readonly int _pid;
    private readonly BlockingCollection<string>? _queue;
    private readonly Task? _writerTask;
    private readonly object _flushLock = new();
    private readonly ManualResetEventSlim _idleSignal = new(true);
    private int _pending;
    private int _dropped;
    private int _disposed;

    internal string LogDirectory => _logDir;
    internal string Level => _level;
    internal int DroppedCount => Volatile.Read(ref _dropped);
    internal string CurrentFilePath => GetTodayPath(DateTimeOffset.Now);

    internal TraceLogger(string? overrideDir = null, string? optionsLogLevel = null, string? forceLevel = null)
    {
        _pid = Environment.ProcessId;
        _level = ResolveLevel(forceLevel, optionsLogLevel);
        _logDir = ResolveLogDir(overrideDir);

        if (_level == "off")
            return;

        try
        {
            Directory.CreateDirectory(_logDir);
            _queue = new BlockingCollection<string>(new ConcurrentQueue<string>(), QueueCapacity);
            _writerTask = Task.Factory.StartNew(
                WriterLoop,
                CancellationToken.None,
                TaskCreationOptions.LongRunning,
                TaskScheduler.Default);
            _ = Task.Run(CleanupOldLogs);
        }
        catch
        {
            // Fail-open: logging errors must never disrupt the host app.
        }
    }

    private static string ResolveLevel(string? forceLevel, string? optionsLogLevel)
    {
        static string? Normalize(string? raw)
        {
            if (string.IsNullOrWhiteSpace(raw)) return null;
            return raw.Trim().ToLowerInvariant() switch
            {
                "full" => "full",
                "compact" => "compact",
                "off" => "off",
                _ => null,
            };
        }

        return Normalize(forceLevel)
            ?? Normalize(Environment.GetEnvironmentVariable("SECONDLOOK_LOG_LEVEL"))
            ?? Normalize(optionsLogLevel)
            ?? "full";
    }

    private static string ResolveLogDir(string? overrideDir)
    {
        if (!string.IsNullOrWhiteSpace(overrideDir))
            return overrideDir;
        var envDir = Environment.GetEnvironmentVariable("SECONDLOOK_LOG_DIR");
        if (!string.IsNullOrWhiteSpace(envDir))
            return envDir;
        return Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
            "SecondLook", "logs");
    }

    private string GetTodayPath(DateTimeOffset now)
        => Path.Combine(_logDir, $"{now:yyyyMMdd}-host.jsonl");

    internal void Log(
        string category,
        string eventName,
        string? sessionId = null,
        string? turnId = null,
        string? opinionId = null,
        string? traceId = null,
        object? data = null)
    {
        if (_level == "off" || _queue == null || Volatile.Read(ref _disposed) != 0)
            return;

        try
        {
            var now = DateTimeOffset.Now;
            var dataNode = BuildDataNode(data);
            var envelope = new JsonObject
            {
                ["ts"] = now.ToString("yyyy-MM-ddTHH:mm:ss.fffzzz", CultureInfo.InvariantCulture),
                ["ts_ms"] = now.ToUnixTimeMilliseconds(),
                ["source"] = "host",
                ["pid"] = _pid,
                ["category"] = category ?? "",
                ["event"] = eventName ?? "",
                ["session_id"] = sessionId ?? "",
                ["turn_id"] = turnId ?? "",
                ["opinion_id"] = opinionId ?? "",
                ["trace_id"] = traceId ?? "",
                ["data"] = dataNode,
            };
            string line = envelope.ToJsonString(JsonOpts);
            Interlocked.Increment(ref _pending);
            _idleSignal.Reset();
            if (!_queue.TryAdd(line))
            {
                Interlocked.Increment(ref _dropped);
                if (Interlocked.Decrement(ref _pending) == 0)
                    _idleSignal.Set();
            }
        }
        catch
        {
            // Fail-open
        }
    }

    private JsonObject BuildDataNode(object? data)
    {
        if (data == null)
            return new JsonObject();

        JsonNode? node;
        if (data is JsonElement je)
            node = JsonNode.Parse(je.GetRawText());
        else if (data is JsonNode jn)
            node = jn.DeepClone();
        else
            node = JsonSerializer.SerializeToNode(data, JsonOpts);

        if (node is not JsonObject obj)
            return new JsonObject { ["value"] = node };

        if (_level == "compact")
            RedactCompact(obj);
        return obj;
    }

    private static void RedactCompact(JsonObject obj)
    {
        var keys = new List<string>(obj.Count);
        foreach (var kv in obj)
            keys.Add(kv.Key);

        foreach (var key in keys)
        {
            var val = obj[key];
            if (CompactRedactKeys.Contains(key))
            {
                int len = val switch
                {
                    null => 0,
                    JsonValue jv when jv.TryGetValue<string>(out var s) => s.Length,
                    _ => val.ToJsonString(JsonOpts).Length,
                };
                obj.Remove(key);
                obj[$"{key}_len"] = len;
            }
            else if (val is JsonObject childObj)
            {
                RedactCompact(childObj);
            }
            else if (val is JsonArray arr)
            {
                foreach (var item in arr)
                {
                    if (item is JsonObject itemObj)
                        RedactCompact(itemObj);
                }
            }
        }
    }

    private void WriterLoop()
    {
        if (_queue == null) return;
        try
        {
            foreach (var line in _queue.GetConsumingEnumerable())
            {
                try
                {
                    WriteLineWithRotation(line);
                }
                catch
                {
                    // Fail-open per line
                }
                finally
                {
                    if (Interlocked.Decrement(ref _pending) == 0)
                        _idleSignal.Set();
                }
            }
        }
        catch
        {
            // Fail-open on shutdown
        }
    }

    private void WriteLineWithRotation(string line)
    {
        lock (_flushLock)
        {
            Directory.CreateDirectory(_logDir);
            string path = GetTodayPath(DateTimeOffset.Now);
            byte[] bytes = Encoding.UTF8.GetBytes(line + Environment.NewLine);
            if (File.Exists(path))
            {
                var fi = new FileInfo(path);
                if (fi.Length + bytes.Length > MaxFileBytes)
                    RotateFile(path);
            }
            using var fs = new FileStream(path, FileMode.Append, FileAccess.Write, FileShare.ReadWrite);
            fs.Write(bytes, 0, bytes.Length);
        }
    }

    private static void RotateFile(string path)
    {
        try
        {
            string oldest = $"{path}.{MaxRotations}";
            if (File.Exists(oldest))
                File.Delete(oldest);
            for (int i = MaxRotations - 1; i >= 1; i--)
            {
                string src = $"{path}.{i}";
                string dst = $"{path}.{i + 1}";
                if (File.Exists(src))
                    File.Move(src, dst, overwrite: true);
            }
            if (File.Exists(path))
                File.Move(path, $"{path}.1", overwrite: true);
        }
        catch
        {
            // Fail-open
        }
    }

    private void CleanupOldLogs()
    {
        try
        {
            if (!Directory.Exists(_logDir)) return;
            var cutoff = DateTime.UtcNow.AddDays(-RetainDays);
            foreach (var file in Directory.EnumerateFiles(_logDir))
            {
                try
                {
                    string name = Path.GetFileName(file);
                    if (!LogFileRegex.IsMatch(name)) continue;
                    if (File.GetLastWriteTimeUtc(file) < cutoff)
                        File.Delete(file);
                }
                catch { }
            }
        }
        catch { }
    }

    internal bool Flush(int timeoutMs = 500)
    {
        if (_level == "off" || _queue == null) return true;
        try
        {
            return _idleSignal.Wait(Math.Max(0, timeoutMs));
        }
        catch
        {
            return false;
        }
    }

    internal void FlushAndDispose(int timeoutMs = 500)
    {
        if (Interlocked.Exchange(ref _disposed, 1) != 0) return;
        if (_queue != null)
        {
            try { _queue.CompleteAdding(); } catch { }
        }
        if (_writerTask != null)
        {
            try { _writerTask.Wait(Math.Max(0, timeoutMs)); } catch { }
        }
        try { _queue?.Dispose(); } catch { }
        try { _idleSignal.Dispose(); } catch { }
    }

    public void Dispose() => FlushAndDispose(500);
}
