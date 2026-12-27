using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.Linq;
using System.Diagnostics;
using System.IO;
using System.Net.WebSockets;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.Json;
using System.Threading;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Forms;
using System.Windows.Interop;
using System.Windows.Media;
using System.Windows.Threading;

namespace SecondLook;

internal sealed class V2Options
{
    public bool Paused { get; set; }
    public bool Quiet { get; set; }
    public int? WindowX { get; set; }
    public int? WindowY { get; set; }
    public int? WindowWidth { get; set; }
    public int? WindowHeight { get; set; }
    public bool PinVisible { get; set; }
    public string? LogLevel { get; set; }
    public string AgyModel { get; set; } = "follow";
    public string AgyEffort { get; set; } = "follow";
    public string CodexModel { get; set; } = "follow";
    public string CodexEffort { get; set; } = "follow";
    [System.Text.Json.Serialization.JsonIgnore(Condition = System.Text.Json.Serialization.JsonIgnoreCondition.WhenWritingNull)]
    public string? CodexAccountMode { get; set; } // migration-only; normalized into AccountPools["Codex"]
    [System.Text.Json.Serialization.JsonIgnore(Condition = System.Text.Json.Serialization.JsonIgnoreCondition.WhenWritingNull)]
    public string? CodexSelectedProfile { get; set; }
    [System.Text.Json.Serialization.JsonIgnore(Condition = System.Text.Json.Serialization.JsonIgnoreCondition.WhenWritingNull)]
    public List<string>? CodexPool { get; set; }
    [System.Text.Json.Serialization.JsonIgnore(Condition = System.Text.Json.Serialization.JsonIgnoreCondition.WhenWritingNull)]
    public List<string>? CodexDisabledProfiles { get; set; }
    public Dictionary<string, AccountPoolOption>? AccountPools { get; set; }
    public Dictionary<string, Dictionary<string, TaskRouteOption>>? PlatformTaskRoutes { get; set; }
    [System.Text.Json.Serialization.JsonIgnore(Condition = System.Text.Json.Serialization.JsonIgnoreCondition.WhenWritingNull)]
    public Dictionary<string, TaskRouteOption>? TaskRoutes { get; set; }
    public List<CustomApiOption>? CustomApis { get; set; }
}

internal sealed class AppHost : System.Windows.Application
{
    private const int HOTKEY_ID_CONSULT_L = 0x5112;
    private const int HOTKEY_ID_CONSULT_J = 0x5113;
    private const int HOTKEY_ID_REVIEW_DRAFT = 0x5114;
    private const uint MOD_ALT = 0x0001, MOD_CONTROL = 0x0002;
    private const uint VK_J = 0x4A;
    private const uint VK_K = 0x4B;
    private const uint VK_L = 0x4C;
    private const int WM_HOTKEY = 0x0312;

    [DllImport("user32.dll")] static extern bool RegisterHotKey(IntPtr hWnd, int id, uint fsModifiers, uint vk);
    [DllImport("user32.dll")] static extern bool UnregisterHotKey(IntPtr hWnd, int id);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);
    [DllImport("user32.dll")] static extern bool GetCursorPos(out OverlayWindow.NativePoint lpPoint);
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr hWnd, out OverlayWindow.NativeRect lpRect);
    [DllImport("user32.dll")] static extern IntPtr GetAncestor(IntPtr hwnd, uint gaFlags);
    [DllImport("user32.dll")] static extern bool IsWindow(IntPtr hWnd);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr hWnd);
    [DllImport("user32.dll")] static extern bool IsIconic(IntPtr hWnd);
    [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
    private delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);
    [DllImport("user32.dll")] static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);
    private const int SW_RESTORE = 9;
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetClassName(IntPtr hWnd, StringBuilder lpClassName, int nMaxCount);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetWindowText(IntPtr hWnd, StringBuilder lpString, int nMaxCount);

    private readonly string _baseDir;
    private readonly string _optionsV2Path;
    private readonly string _optionsV1Path;
    private readonly string _stderrLogPath;
    private readonly string _hostLogPath;
    private readonly bool _selfTest;
    private readonly string? _selfTestOut;
    private string? _selfTestTempUiDir;
    private string? _selfTestLogDir;
    private TraceLogger? _trace;
    private bool _lastBoundState;
    private bool _lastImeState;
    private string _lastBoundPlatform = "";
    private string _lastBoundTitle = "";
    private string _lastBoundSessionId = "";
    private string _lastShownTheme = "";
    private int _lastOverlayVisibleState = -1;
    private sealed record UndoEntry(DraftBridge.Change Change, string SessionId, string OpinionId, string Source = "opinion");
    private sealed record CodexAccountMeta(string Profile, string Name, string Plan, string PlanLabel, string Label, string ShortLabel);

    private readonly DraftBridge _draftBridge = new();
    private readonly ConcurrentDictionary<string, UndoEntry> _undoMap = new();
    private readonly ConcurrentDictionary<string, IntPtr> _sessionHwnds = new(StringComparer.OrdinalIgnoreCase);
    private readonly ConcurrentQueue<string> _jsErrors = new();
    private readonly object _stderrLock = new();
    private volatile bool _shuttingDown;
    private int _restartAttempts;
    private DateTime _coreStartedUtc;
    private Action<string>? _rawMessageSpy;
    private int _coreStateCount;
    private string _activeSessionId = "";
    private V2Options _options = new();
    private readonly Dictionary<string, (string Active, string LastUsed, Dictionary<string, int> Cooldowns)> _poolStatus = new(StringComparer.OrdinalIgnoreCase);
    private readonly Dictionary<string, List<string>> _availableAccounts = new(StringComparer.OrdinalIgnoreCase);
    private readonly Dictionary<string, CodexAccountMeta> _codexAccountInfo = new(StringComparer.OrdinalIgnoreCase);
    private readonly Dictionary<string, string> _cliPaths = new(StringComparer.OrdinalIgnoreCase);
    private string _agyAccountsRoot = "";
    private readonly object _codexStatusLock = new();
    private sealed record AgyAccountQuota(string Profile, string AccountLabel, string QuotaSummary, DateTime UpdatedUtc);
    private readonly Dictionary<string, AgyAccountQuota> _agyQuotaCache = new(StringComparer.OrdinalIgnoreCase);
    private readonly object _agyQuotaLock = new();
    private int _agyQuotaRefreshing;
    private UiBridgeServer? _ws;
    private OverlayWindow? _overlay;
    private TaskRouteWindow? _taskRouteWin;
    private DispatcherTimer? _presenceTimer;
    private DispatcherTimer? _backdropTimer;
    private int _backdropSampling;
    private string? _lastBackdropTheme;
    private IntPtr _activeTargetHwnd = IntPtr.Zero;
    private const double SameTargetEmptyGraceSeconds = 3.0;
    private DateTime? _sameTargetEmptySinceUtc;
    private Process? _coreProc;
    private StreamWriter? _coreIn;
    private readonly object _coreLock = new();
    private NotifyIcon? _tray;
    private System.Drawing.Icon? _trayIcon;
    private DispatcherTimer? _pollTimer;
    private InputWatcher? _inputWatcher;
    private IntPtr _watchedHwnd = IntPtr.Zero;
    private volatile string _latestStateJson = """{"type":"state","session":{"id":"","title":"","platform":"","bound":false},"status":{"paused":false,"quiet":false,"focus_label":"启动中","thinking":false},"opinions":[],"discussions":[]}""";
    private Anchor? _lastAnchor;
    private string _lastSnapSig = "";

    [STAThread]
    public static void Main(string[] args)
    {
        for (int i = 0; i < args.Length; i++)
        {
            if (args[i] == "--test-host-fixes")
            {
                string? outPath = null;
                for (int j = 0; j < args.Length; j++)
                {
                    if ((args[j] == "--out" || args[j] == "--test-host-fixes-out") && j + 1 < args.Length)
                        outPath = args[j + 1];
                }
                int code = RunHostFixesCli(outPath);
                Environment.Exit(code);
                return;
            }
        }
        var app = new AppHost(args);
        app.Run();
    }

    private AppHost(string[] args)
    {
        _baseDir = AppContext.BaseDirectory;
        for (int i = 0; i < args.Length; i++)
        {
            if (args[i] == "--self-test") _selfTest = true;
            else if (args[i] == "--self-test-out" && i + 1 < args.Length) _selfTestOut = args[++i];
        }
        var dataDir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "SecondLook");
        Directory.CreateDirectory(dataDir);
        _optionsV2Path = _selfTest
            ? Path.Combine(Path.GetTempPath(), $"secondlook-v2-selftest-{Guid.NewGuid():N}.json")
            : Path.Combine(dataDir, "options.v2.json");
        if (_selfTest)
            _selfTestLogDir = Path.Combine(Path.GetTempPath(), $"secondlook-v2-selftest-logs-{Guid.NewGuid():N}");
        _optionsV1Path = Path.Combine(dataDir, "options.json");
        _stderrLogPath = Path.Combine(dataDir, "core-v2.stderr.log");
        _hostLogPath = Path.Combine(dataDir, "host-v2.log");
    }

    private void Trace(
        string category,
        string eventName,
        object? data = null,
        string? sessionId = null,
        string? opinionId = null,
        string? turnId = null,
        string? traceId = null)
    {
        _trace?.Log(category, eventName, sessionId ?? _activeSessionId, turnId, opinionId, traceId, data);
    }

    protected override void OnStartup(StartupEventArgs e)
    {
        base.OnStartup(e);
        LoadOrMigrateOptions();
        _trace = new TraceLogger(_selfTestLogDir, _options.LogLevel, forceLevel: _selfTest ? "full" : null);
        Trace("lifecycle", "host_start", new
        {
            self_test = _selfTest,
            log_level = _trace.Level,
            paused = _options.Paused,
            quiet = _options.Quiet,
        });

        string uiDir = FindUiDirectory();
        _ws = new UiBridgeServer(() => _latestStateJson, HandleUiMessage);
        _ws.Start();

        _overlay = new OverlayWindow(uiDir, _ws);
        _overlay.JsErrorReported += detail =>
        {
            var rawMsg = detail.Message ?? "";
            var rawFile = detail.Filename ?? "";
            var rawStack = detail.Stack ?? "";
            _jsErrors.Enqueue(rawMsg);
            Trace("lifecycle", "ui_js_error", new
            {
                message = rawMsg,
                filename = rawFile,
                lineno = detail.Lineno,
                colno = detail.Colno,
                stack = rawStack,
            });
        };
        _overlay.BoundsCommitted += (x, y, w, h) =>
        {
            _options.WindowX = x;
            _options.WindowY = y;
            _options.WindowWidth = w;
            _options.WindowHeight = h;
            SaveOptions();
            Trace("ui", "window_bounds_saved", new { x, y, w, h });
        };
        _overlay.DragEventReported += (ev, data) => Trace("ui", ev, data);
        _overlay.PositionResetRequested += () =>
        {
            _options.WindowX = null;
            _options.WindowY = null;
            _options.WindowWidth = null;
            _options.WindowHeight = null;
            SaveOptions();
            Trace("ui", "window_bounds_reset");
        };
        if (!_selfTest)
        {
            _overlay.FocusSessionRequested += HandleFocusSession;
            _overlay.BackdropRefreshRequested += RequestBackdropSample;
            _overlay.PanelVisibilityChanged += visible =>
            {
                int visState = visible ? 1 : 0;
                if (Interlocked.Exchange(ref _lastOverlayVisibleState, visState) != visState)
                    Trace("binding", "panel_visibility_changed", new { visible });
                if (visible)
                {
                    PollPresence();
                    RequestBackdropSample();
                }
            };
        }
        if (!_selfTest && _options.WindowX.HasValue && _options.WindowY.HasValue)
        {
            _overlay.ApplySavedBounds(_options.WindowX.Value, _options.WindowY.Value, _options.WindowWidth, _options.WindowHeight);
        }
        if (_selfTest)
        {
            _overlay.Left = -3000;
            _overlay.Top = -3000;
            _overlay.Opacity = 0.01;
        }
        _overlay.Show();

        if (!_selfTest)
        {
            var source = HwndSource.FromHwnd(_overlay.Handle);
            source?.AddHook(WndProc);
            if (_overlay.Handle != IntPtr.Zero)
            {
                RegisterHotKey(_overlay.Handle, HOTKEY_ID_CONSULT_L, MOD_CONTROL | MOD_ALT, VK_L);
                RegisterHotKey(_overlay.Handle, HOTKEY_ID_CONSULT_J, MOD_CONTROL | MOD_ALT, VK_J);
                RegisterHotKey(_overlay.Handle, HOTKEY_ID_REVIEW_DRAFT, MOD_CONTROL | MOD_ALT, VK_K);
            }
        }

        StartCoreProcess();

        if (_selfTest)
        {
            _ = RunSelfTestAsync();
            return;
        }

        SetupTray();

        _inputWatcher = new InputWatcher(Dispatcher);
        _inputWatcher.Changed += (_, _, _) => PollDesktop();

        _pollTimer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(450) };
        _pollTimer.Tick += (_, _) => PollDesktop();
        _pollTimer.Start();

        _presenceTimer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(60) };
        _presenceTimer.Tick += (_, _) => PollPresence();
        _presenceTimer.Start();

        _backdropTimer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(1800) };
        _backdropTimer.Tick += (_, _) => RequestBackdropSample();
        _backdropTimer.Start();
    }

    private void HandleFocusSession(string sessionId, string platform)
    {
        var sid = (sessionId ?? "").Trim();
        if (string.IsNullOrEmpty(sid)) return;
        if (string.Equals(sid, _activeSessionId, StringComparison.OrdinalIgnoreCase) && IsHostWindowPresent(_activeTargetHwnd))
        {
            FocusWindowOnDesktop(_activeTargetHwnd);
            return;
        }
        _ = Task.Run(() =>
        {
            IntPtr matched = IntPtr.Zero;
            if (_sessionHwnds.TryGetValue(sid, out var cached) && IsWindow(cached))
            {
                var check = NativeBox.InspectWindow(cached);
                if (check != null && !string.IsNullOrEmpty(check.SessionId)
                    && string.Equals(check.SessionId, sid, StringComparison.OrdinalIgnoreCase))
                {
                    matched = cached;
                }
            }
            if (matched == IntPtr.Zero)
            {
                EnumWindows((h, _) =>
                {
                    if (!IsWindowVisible(h) || IsOwnOrOverlayWindow(h)) return true;
                    var snap = NativeBox.InspectWindow(h);
                    if (snap != null && !string.IsNullOrEmpty(snap.SessionId)
                        && string.Equals(snap.SessionId, sid, StringComparison.OrdinalIgnoreCase))
                    {
                        matched = h;
                        return false;
                    }
                    return true;
                }, IntPtr.Zero);
            }
            if (matched != IntPtr.Zero)
            {
                _sessionHwnds[sid] = matched;
                FocusWindowOnDesktop(matched);
                Trace("binding", "focus_session_ok", new { target_session_id = sid, platform, hwnd = matched.ToInt64() });
            }
            else
            {
                Trace("binding", "focus_session_miss", new { target_session_id = sid, platform });
                _ws?.Broadcast(JsonSerializer.Serialize(new
                {
                    type = "receipt",
                    session_id = _activeSessionId ?? "",
                    action = "focus_session",
                    ok = false,
                    message = "暂无法确认该会话是否在独立窗口，可能在同一窗口的其他标签页中",
                }));
            }
        });
    }

    private static void FocusWindowOnDesktop(IntPtr hwnd)
    {
        if (hwnd == IntPtr.Zero || !IsWindow(hwnd)) return;
        try
        {
            if (IsIconic(hwnd))
                ShowWindow(hwnd, SW_RESTORE);
            SetForegroundWindow(hwnd);
        }
        catch { }
    }

    private void SendSnapshotToCoreIfChanged(
        IntPtr hwnd,
        string platform,
        string title,
        string sessionId,
        string text,
        string profile,
        bool ime)
    {
        string sig = $"{platform}|{hwnd}|{title}|{sessionId}|{text}|{profile}|{ime}";
        if (sig == _lastSnapSig) return;
        _lastSnapSig = sig;
        SendToCore(new
        {
            type = "snapshot",
            hwnd = hwnd.ToInt64(),
            platform,
            title,
            session_id = string.IsNullOrEmpty(sessionId) ? null : sessionId,
            text,
            ime_composing = ime,
            codex_profile = string.IsNullOrEmpty(profile) ? null : profile,
        });
    }

    private void SyncImeSnapshotToCore(IntPtr hwnd, bool ime)
    {
        if (hwnd == IntPtr.Zero || hwnd != _activeTargetHwnd || !_lastBoundState) return;
        string platform = _lastBoundPlatform;
        if (string.IsNullOrEmpty(platform)) return;
        string profile = platform == "Codex" ? (WindowProfile.Resolve(hwnd) ?? ".codex") : "";
        string text = _lastAnchor != null && _lastAnchor.Window == hwnd ? (_lastAnchor.Text ?? "") : "";
        SendSnapshotToCoreIfChanged(hwnd, platform, _lastBoundTitle, _lastBoundSessionId, text, profile, ime);
    }

    private void TriggerReviewDraft()
    {
        PollDesktop();
        if (_lastImeState || (_activeTargetHwnd != IntPtr.Zero && NativeBox.IsImeComposing(_activeTargetHwnd)))
        {
            Trace("lifecycle", "review_draft_blocked", new { session_id = _activeSessionId, reason = "ime_composing" });
            EmitReceipt("", "", "review_draft", false, false, "正在输入拼音/选字，请确认上屏后再触发思路建议", _activeSessionId, reason: "ime_composing");
            return;
        }
        Trace("lifecycle", "review_draft_requested", new { session_id = _activeSessionId });
        SendToCore(new { type = "review_draft", session_id = _activeSessionId });
    }

    private static string NormalizeOptionValue(string? raw, bool lowercase = false)
    {
        var s = (raw ?? "").Trim();
        if (string.IsNullOrEmpty(s) || string.Equals(s, "follow", StringComparison.OrdinalIgnoreCase))
            return "follow";
        return lowercase ? s.ToLowerInvariant() : s;
    }

    private static Dictionary<string, TaskRouteOption> CreateDefaultBucketRoutes() => new(StringComparer.OrdinalIgnoreCase)
    {
        ["realtime"] = new TaskRouteOption(),
        ["handin"] = new TaskRouteOption(),
        ["draft"] = new TaskRouteOption(),
        ["polish"] = new TaskRouteOption(),
        ["consult"] = new TaskRouteOption(),
    };

    private static Dictionary<string, Dictionary<string, TaskRouteOption>> CreateDefaultPlatformTaskRoutes() =>
        new(StringComparer.OrdinalIgnoreCase)
        {
            ["AGY"] = CreateDefaultBucketRoutes(),
            ["Codex"] = CreateDefaultBucketRoutes(),
        };

    private static string NormalizeProviderValue(string? raw)
    {
        var t = (raw ?? "").Trim();
        var s = t.ToLowerInvariant();
        if (s == "agy") return "AGY";
        if (s == "codex") return "Codex";
        if (s.StartsWith("custom:", StringComparison.Ordinal))
        {
            var suffix = t[7..].Trim();
            if (!string.IsNullOrEmpty(suffix))
                return "Custom:" + suffix;
        }
        return "follow";
    }

    private void EnsureCustomApisNormalized()
    {
        var normalized = new List<CustomApiOption>();
        var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        if (_options.CustomApis != null)
        {
            foreach (var item in _options.CustomApis)
            {
                if (item == null) continue;
                var id = (item.Id ?? "").Trim();
                if (string.IsNullOrEmpty(id))
                    id = "api-" + Guid.NewGuid().ToString("N")[..8];
                if (!seen.Add(id)) continue;
                var name = (item.Name ?? "").Trim();
                var fetched = new List<string>();
                var fSeen = new HashSet<string>(StringComparer.Ordinal);
                if (item.FetchedModels != null)
                {
                    foreach (var rawM in item.FetchedModels)
                    {
                        var mm = (rawM ?? "").Trim();
                        if (!string.IsNullOrEmpty(mm) && fSeen.Add(mm))
                            fetched.Add(mm);
                    }
                }
                normalized.Add(new CustomApiOption
                {
                    Id = id,
                    Name = string.IsNullOrEmpty(name) ? id : name,
                    BaseUrl = (item.BaseUrl ?? "").Trim().TrimEnd('/'),
                    ApiKey = (item.ApiKey ?? "").Trim(),
                    Models = (item.Models ?? "").Trim(),
                    FetchedModels = fetched,
                });
            }
        }
        _options.CustomApis = normalized;
    }

    private List<object> BuildCustomApisPayload(bool includeSecret)
    {
        EnsureCustomApisNormalized();
        var list = new List<object>();
        foreach (var api in _options.CustomApis!)
        {
            if (includeSecret)
            {
                list.Add(new
                {
                    id = api.Id,
                    name = api.Name,
                    base_url = api.BaseUrl,
                    api_key = api.ApiKey,
                    models = string.Join(", ", api.ParsedModels()),
                });
            }
            else
            {
                list.Add(new
                {
                    id = api.Id,
                    name = api.Name,
                    base_url = api.BaseUrl,
                    model_count = api.ParsedModels().Count,
                    has_key = !string.IsNullOrEmpty(api.ApiKey),
                });
            }
        }
        return list;
    }

    private bool EnsureTaskRoutesNormalized()
    {
        bool migrated = false;
        var normalized = CreateDefaultPlatformTaskRoutes();
        if (_options.PlatformTaskRoutes != null)
        {
            foreach (var plat in TaskRouteWindow.PlatformBuckets)
            {
                var srcBucket = _options.PlatformTaskRoutes
                    .FirstOrDefault(kv => string.Equals(kv.Key, plat, StringComparison.OrdinalIgnoreCase)).Value;
                if (srcBucket == null) continue;
                foreach (var (key, _, _) in TaskRouteWindow.TaskDefs)
                {
                    var src = srcBucket.FirstOrDefault(kv => string.Equals(kv.Key, key, StringComparison.OrdinalIgnoreCase)).Value;
                    if (src != null)
                    {
                        normalized[plat][key] = new TaskRouteOption
                        {
                            Provider = NormalizeProviderValue(src.Provider),
                            Model = NormalizeOptionValue(src.Model),
                            Effort = NormalizeOptionValue(src.Effort, lowercase: true),
                        };
                    }
                }
            }
        }
        else if (_options.TaskRoutes != null)
        {
            // One-time lossless migration from legacy flat TaskRoutes into host-platform buckets.
            // Each entry moves strictly into its own provider's bucket so Codex realtime/handin
            // immediately stops cross-routing to Gemini while preserving AGY & Codex preferences.
            foreach (var (key, _, _) in TaskRouteWindow.TaskDefs)
            {
                var src = _options.TaskRoutes
                    .FirstOrDefault(kv => string.Equals(kv.Key, key, StringComparison.OrdinalIgnoreCase)).Value;
                if (src == null) continue;
                var prov = NormalizeProviderValue(src.Provider);
                if (prov == "AGY" || prov == "Codex")
                {
                    normalized[prov][key] = new TaskRouteOption
                    {
                        Provider = prov,
                        Model = NormalizeOptionValue(src.Model),
                        Effort = NormalizeOptionValue(src.Effort, lowercase: true),
                    };
                }
            }
            _options.TaskRoutes = null;
            migrated = true;
        }
        _options.PlatformTaskRoutes = normalized;
        return migrated;
    }

    private Dictionary<string, object> BuildTaskRoutesPayload()
    {
        EnsureTaskRoutesNormalized();
        var payload = new Dictionary<string, object>();
        foreach (var plat in TaskRouteWindow.PlatformBuckets)
        {
            var bucketPayload = new Dictionary<string, object>();
            foreach (var (key, _, _) in TaskRouteWindow.TaskDefs)
            {
                var r = _options.PlatformTaskRoutes![plat][key];
                bucketPayload[key] = new
                {
                    provider = r.Provider,
                    model = r.Model,
                    effort = r.Effort,
                };
            }
            payload[plat] = bucketPayload;
        }
        return payload;
    }

    private void ApplyTaskRoutesJson(JsonElement trEl)
    {
        if (trEl.ValueKind != JsonValueKind.Object) return;
        EnsureTaskRoutesNormalized();
        bool hasBuckets = false;
        foreach (var plat in TaskRouteWindow.PlatformBuckets)
        {
            foreach (var prop in trEl.EnumerateObject())
            {
                if (!string.Equals(prop.Name, plat, StringComparison.OrdinalIgnoreCase)
                    || prop.Value.ValueKind != JsonValueKind.Object)
                    continue;
                hasBuckets = true;
                ApplyBucketRoutesJson(plat, prop.Value);
            }
        }
        if (!hasBuckets)
        {
            foreach (var (key, _, _) in TaskRouteWindow.TaskDefs)
            {
                if (!trEl.TryGetProperty(key, out var item) || item.ValueKind != JsonValueKind.Object) continue;
                string prov = item.TryGetProperty("provider", out var pEl) && pEl.ValueKind == JsonValueKind.String
                    ? NormalizeProviderValue(pEl.GetString())
                    : "follow";
                var targetPlats = (prov == "AGY" || prov == "Codex") ? new[] { prov } : TaskRouteWindow.PlatformBuckets;
                foreach (var plat in targetPlats)
                {
                    var cur = _options.PlatformTaskRoutes![plat][key];
                    cur.Provider = prov;
                    if (item.TryGetProperty("model", out var mEl) && mEl.ValueKind == JsonValueKind.String)
                        cur.Model = NormalizeOptionValue(mEl.GetString());
                    if (item.TryGetProperty("effort", out var eEl) && eEl.ValueKind == JsonValueKind.String)
                        cur.Effort = NormalizeOptionValue(eEl.GetString(), lowercase: true);
                }
            }
        }
    }

    private void ApplyBucketRoutesJson(string plat, JsonElement bucketEl)
    {
        foreach (var (key, _, _) in TaskRouteWindow.TaskDefs)
        {
            if (!bucketEl.TryGetProperty(key, out var item) || item.ValueKind != JsonValueKind.Object) continue;
            var cur = _options.PlatformTaskRoutes![plat][key];
            if (item.TryGetProperty("provider", out var pEl) && pEl.ValueKind == JsonValueKind.String)
                cur.Provider = NormalizeProviderValue(pEl.GetString());
            if (item.TryGetProperty("model", out var mEl) && mEl.ValueKind == JsonValueKind.String)
                cur.Model = NormalizeOptionValue(mEl.GetString());
            if (item.TryGetProperty("effort", out var eEl) && eEl.ValueKind == JsonValueKind.String)
                cur.Effort = NormalizeOptionValue(eEl.GetString(), lowercase: true);
        }
    }

    private static readonly System.Text.RegularExpressions.Regex CodexProfileNameRegex = new(@"^\.codex(?:-[A-Za-z0-9_-]+)?$", System.Text.RegularExpressions.RegexOptions.Compiled);
    private static readonly System.Text.RegularExpressions.Regex AgyProfileNameRegex = new(@"^[A-Za-z0-9_-]{1,32}$", System.Text.RegularExpressions.RegexOptions.Compiled);

    private static CodexAccountMeta FallbackCodexAccountInfo(string profile)
        => new(profile, "", "", "", profile, profile);

    private CodexAccountMeta GetCodexAccountInfo(string profile)
    {
        if (string.IsNullOrEmpty(profile)) return FallbackCodexAccountInfo("");
        lock (_codexStatusLock)
        {
            if (_codexAccountInfo.TryGetValue(profile, out var info))
                return info;
        }
        return FallbackCodexAccountInfo(profile);
    }

    private List<string> GetAvailableAccounts(string platform)
    {
        lock (_codexStatusLock)
        {
            if (_availableAccounts.TryGetValue(platform, out var list) && list.Count > 0)
                return new List<string>(list);
        }
        return string.Equals(platform, "AGY", StringComparison.OrdinalIgnoreCase)
            ? new List<string> { "default" }
            : new List<string>();
    }

    private string? GetCliPath(string platform)
    {
        lock (_codexStatusLock)
        {
            if (_cliPaths.TryGetValue(platform, out var p) && !string.IsNullOrWhiteSpace(p))
                return p;
        }
        return null;
    }

    private string GetAgyAccountsRoot()
    {
        lock (_codexStatusLock)
        {
            if (!string.IsNullOrWhiteSpace(_agyAccountsRoot))
                return _agyAccountsRoot;
        }
        return Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "SecondLook", "accounts", "agy");
    }

    private static string FormatAgyQuotaSummary(string jsonText)
    {
        try
        {
            using var doc = JsonDocument.Parse(jsonText);
            if (!doc.RootElement.TryGetProperty("command", out var cmd) || cmd.ValueKind != JsonValueKind.Object) return "";
            if (!cmd.TryGetProperty("data", out var data) || data.ValueKind != JsonValueKind.Object) return "";
            if (!data.TryGetProperty("groups", out var groups) || groups.ValueKind != JsonValueKind.Array) return "";
            var parts = new List<string>();
            foreach (var g in groups.EnumerateArray())
            {
                var gName = g.TryGetProperty("name", out var gn) ? (gn.GetString() ?? "") : "";
                var shortG = gName.Contains("Gemini", StringComparison.OrdinalIgnoreCase) ? "Gemini"
                    : gName.Contains("Claude", StringComparison.OrdinalIgnoreCase) ? "Claude"
                    : gName.Split(' ').FirstOrDefault() ?? gName;
                if (!g.TryGetProperty("buckets", out var buckets) || buckets.ValueKind != JsonValueKind.Array) continue;
                var bParts = new List<string>();
                foreach (var b in buckets.EnumerateArray())
                {
                    var win = b.TryGetProperty("window", out var wEl) ? (wEl.GetString() ?? "") : "";
                    if (!b.TryGetProperty("remaining_fraction", out var rfEl) || rfEl.ValueKind != JsonValueKind.Number) continue;
                    var pct = (int)Math.Round(Math.Clamp(rfEl.GetDouble(), 0, 1) * 100);
                    var wl = win == "weekly" ? "周" : (win == "5h" ? "5h" : win);
                    if (!string.IsNullOrEmpty(wl)) bParts.Add($"{wl}{pct}%");
                }
                if (bParts.Count > 0) parts.Add($"{shortG} {string.Join("/", bParts)}");
            }
            return string.Join(" | ", parts);
        }
        catch { return ""; }
    }

    private static (string Output, int ExitCode) RunQuickCli(string exe, string args, string? userProfileOverride = null, int timeoutMs = 8000)
    {
        try
        {
            var psi = new ProcessStartInfo
            {
                FileName = exe,
                Arguments = args,
                UseShellExecute = false,
                CreateNoWindow = true,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                StandardOutputEncoding = Encoding.UTF8,
                StandardErrorEncoding = Encoding.UTF8,
            };
            if (!string.IsNullOrEmpty(userProfileOverride))
            {
                psi.Environment["USERPROFILE"] = userProfileOverride;
                psi.Environment["HOME"] = userProfileOverride;
            }
            using var p = Process.Start(psi);
            if (p == null) return ("", -1);
            var stdoutTask = p.StandardOutput.ReadToEndAsync();
            var stderrTask = p.StandardError.ReadToEndAsync();
            if (!p.WaitForExit(timeoutMs))
            {
                try { p.Kill(); } catch { }
                return ("", -2);
            }
            var outText = stdoutTask.GetAwaiter().GetResult();
            _ = stderrTask.GetAwaiter().GetResult();
            return (outText, p.ExitCode);
        }
        catch { return ("", -3); }
    }

    private Task RefreshAgyQuotaAsync(bool force = false)
    {
        if (Interlocked.CompareExchange(ref _agyQuotaRefreshing, 1, 0) != 0)
            return Task.CompletedTask;
        return Task.Run(() =>
        {
            try
            {
                var agyCli = GetCliPath("AGY");
                if (string.IsNullOrEmpty(agyCli)) return;
                var disabled = new HashSet<string>(GetAccountPoolOption("AGY").Disabled ?? new List<string>(), StringComparer.OrdinalIgnoreCase);
                foreach (var prof in GetAvailableAccounts("AGY"))
                {
                    if (disabled.Contains(prof)) continue;
                    if (!force)
                    {
                        lock (_agyQuotaLock)
                        {
                            if (_agyQuotaCache.TryGetValue(prof, out var existing) && (DateTime.UtcNow - existing.UpdatedUtc).TotalSeconds < 60)
                                continue;
                        }
                    }
                    string? overrideHome = string.Equals(prof, "default", StringComparison.OrdinalIgnoreCase)
                        ? null
                        : Path.Combine(GetAgyAccountsRoot(), prof);
                    var (statusOut, statusCode) = RunQuickCli(agyCli, "login --status", overrideHome, 6000);
                    var accLabel = prof == "default" ? "默认号" : prof;
                    var quotaSummary = "";
                    if (statusCode == 0)
                    {
                        var m = System.Text.RegularExpressions.Regex.Match(statusOut ?? "", @"Signed in as\s+(\S+)");
                        if (m.Success)
                            accLabel = prof == "default" ? $"{m.Groups[1].Value} (默认)" : $"{m.Groups[1].Value} ({prof})";
                        var (usageOut, usageCode) = RunQuickCli(agyCli, "usage --json", overrideHome, 8000);
                        if (usageCode == 0)
                            quotaSummary = FormatAgyQuotaSummary(usageOut);
                    }
                    else
                    {
                        quotaSummary = "未登录";
                    }
                    lock (_agyQuotaLock)
                    {
                        _agyQuotaCache[prof] = new AgyAccountQuota(prof, accLabel, quotaSummary, DateTime.UtcNow);
                    }
                }
            }
            finally
            {
                Interlocked.Exchange(ref _agyQuotaRefreshing, 0);
            }
        });
    }

    private void LaunchIsolatedLogin(string platform, string suggestedSlug)
    {
        try
        {
            var slug = System.Text.RegularExpressions.Regex.Replace((suggestedSlug ?? "").Trim(), @"[^A-Za-z0-9_-]", "");
            if (string.IsNullOrEmpty(slug))
                slug = platform.ToLowerInvariant() + "-" + DateTime.Now.ToString("MMddHHmm");
            if (string.Equals(platform, "AGY", StringComparison.OrdinalIgnoreCase))
            {
                var agyCli = GetCliPath("AGY");
                if (string.IsNullOrEmpty(agyCli))
                {
                    System.Windows.MessageBox.Show("未找到 agy.exe，无法发起隔离登录。", "另想");
                    return;
                }
                var targetDir = Path.Combine(GetAgyAccountsRoot(), slug);
                Directory.CreateDirectory(targetDir);
                var psi = new ProcessStartInfo
                {
                    FileName = agyCli,
                    Arguments = "login",
                    UseShellExecute = false,
                    CreateNoWindow = false,
                };
                psi.Environment["USERPROFILE"] = targetDir;
                psi.Environment["HOME"] = targetDir;
                Process.Start(psi);
                SendToCore(new { type = "control", refresh_accounts = true });
                Trace("lifecycle", "tray_action", new { action = "launch_isolated_login", platform = "AGY", profile = slug });
            }
            else if (string.Equals(platform, "Codex", StringComparison.OrdinalIgnoreCase))
            {
                var codexCli = GetCliPath("Codex");
                var dirName = slug.StartsWith(".codex-", StringComparison.OrdinalIgnoreCase) ? slug : ".codex-" + slug;
                var targetDir = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), dirName);
                Directory.CreateDirectory(targetDir);
                var psi = new ProcessStartInfo
                {
                    FileName = string.IsNullOrEmpty(codexCli) ? "codex.exe" : codexCli,
                    Arguments = "login",
                    UseShellExecute = false,
                    CreateNoWindow = false,
                };
                psi.Environment["CODEX_HOME"] = targetDir;
                Process.Start(psi);
                SendToCore(new { type = "control", refresh_accounts = true });
                Trace("lifecycle", "tray_action", new { action = "launch_isolated_login", platform = "Codex", profile = dirName });
            }
        }
        catch (Exception ex)
        {
            System.Windows.MessageBox.Show("启动登录窗口失败：" + ex.Message, "另想");
        }
    }

    private AccountPoolOption GetAccountPoolOption(string platform)
    {
        _options.AccountPools ??= new Dictionary<string, AccountPoolOption>(StringComparer.OrdinalIgnoreCase);
        if (!_options.AccountPools.TryGetValue(platform, out var opt) || opt == null)
        {
            opt = new AccountPoolOption();
            _options.AccountPools[platform] = opt;
        }
        return opt;
    }

    private Dictionary<string, object> BuildAccountPoolsPayload()
    {
        NormalizeAccountPools();
        var dict = new Dictionary<string, object>(StringComparer.OrdinalIgnoreCase);
        foreach (var plat in new[] { "Codex", "AGY", "Custom" })
        {
            var opt = GetAccountPoolOption(plat);
            dict[plat] = new
            {
                mode = opt.Mode,
                selected = opt.Selected,
                pool = opt.Pool,
                disabled = opt.Disabled ?? new List<string>(),
            };
        }
        return dict;
    }

    private List<AccountDisplayItem> BuildAccountDisplayItems(string platform)
    {
        var outItems = new List<AccountDisplayItem>();
        Dictionary<string, int> cds;
        lock (_codexStatusLock)
        {
            cds = _poolStatus.TryGetValue(platform, out var st)
                ? new Dictionary<string, int>(st.Cooldowns, StringComparer.OrdinalIgnoreCase)
                : new Dictionary<string, int>(StringComparer.OrdinalIgnoreCase);
        }
        if (string.Equals(platform, "AGY", StringComparison.OrdinalIgnoreCase))
        {
            foreach (var prof in GetAvailableAccounts("AGY"))
            {
                AgyAccountQuota? q;
                lock (_agyQuotaLock) _agyQuotaCache.TryGetValue(prof, out q);
                var label = q?.AccountLabel ?? (prof == "default" ? "默认号" : prof);
                var metaParts = new List<string>();
                if (!string.IsNullOrEmpty(q?.QuotaSummary)) metaParts.Add(q.QuotaSummary);
                var inCd = cds.TryGetValue(prof, out var remS);
                if (inCd) metaParts.Add($"冷却 {FormatCooldownMinutes(remS)}");
                outItems.Add(new AccountDisplayItem(prof, label, string.Join(" · ", metaParts), inCd));
            }
        }
        else if (string.Equals(platform, "Codex", StringComparison.OrdinalIgnoreCase))
        {
            foreach (var acc in GetAvailableAccounts("Codex"))
            {
                var info = GetCodexAccountInfo(acc);
                var inCd = cds.TryGetValue(acc, out var remS);
                outItems.Add(new AccountDisplayItem(acc, info.Label, inCd ? $"冷却 {FormatCooldownMinutes(remS)}" : "", inCd));
            }
        }
        return outItems;
    }

    private List<string> DefaultCodexRotatePool()
    {
        var disabled = new HashSet<string>(GetAccountPoolOption("Codex").Disabled ?? new List<string>(), StringComparer.OrdinalIgnoreCase);
        return GetAvailableAccounts("Codex")
            .Where(n => !disabled.Contains(n))
            .OrderBy(n => string.Equals(n, ".codex", StringComparison.OrdinalIgnoreCase) ? 1 : 0)
            .ThenBy(n => n, StringComparer.OrdinalIgnoreCase)
            .ToList();
    }

    internal static bool MigrateLegacyCodexAccountOptions(V2Options opts)
    {
        bool hasLegacy = opts.CodexAccountMode != null
            || opts.CodexSelectedProfile != null
            || opts.CodexPool != null
            || opts.CodexDisabledProfiles != null;
        if (!hasLegacy) return false;
        opts.AccountPools ??= new Dictionary<string, AccountPoolOption>(StringComparer.OrdinalIgnoreCase);
        if (!opts.AccountPools.ContainsKey("Codex") || opts.AccountPools["Codex"] == null)
        {
            opts.AccountPools["Codex"] = new AccountPoolOption
            {
                Mode = opts.CodexAccountMode ?? "follow",
                Selected = opts.CodexSelectedProfile ?? "",
                Pool = opts.CodexPool != null ? new List<string>(opts.CodexPool) : null,
                Disabled = opts.CodexDisabledProfiles != null ? new List<string>(opts.CodexDisabledProfiles) : new List<string>(),
            };
        }
        opts.CodexAccountMode = null;
        opts.CodexSelectedProfile = null;
        opts.CodexPool = null;
        opts.CodexDisabledProfiles = null;
        return true;
    }

    private void NormalizeAccountPools()
    {
        MigrateLegacyCodexAccountOptions(_options);
        var cdx = GetAccountPoolOption("Codex");
        var mode = (cdx.Mode ?? "follow").Trim().ToLowerInvariant();
        if (mode != "follow" && mode != "pinned" && mode != "rotate") mode = "follow";
        cdx.Mode = mode;

        var sel = (cdx.Selected ?? "").Trim();
        cdx.Selected = CodexProfileNameRegex.IsMatch(sel) ? sel : "";

        var cleanDisabled = new List<string>();
        var disabledSet = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        if (cdx.Disabled != null)
        {
            foreach (var raw in cdx.Disabled)
            {
                var name = (raw ?? "").Trim();
                if (!string.IsNullOrEmpty(name) && CodexProfileNameRegex.IsMatch(name) && disabledSet.Add(name))
                    cleanDisabled.Add(name);
            }
        }
        cdx.Disabled = cleanDisabled;

        if (cdx.Pool != null)
        {
            var clean = new List<string>();
            var seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            foreach (var raw in cdx.Pool)
            {
                var name = (raw ?? "").Trim();
                if (!string.IsNullOrEmpty(name) && CodexProfileNameRegex.IsMatch(name) && !disabledSet.Contains(name) && seen.Add(name))
                    clean.Add(name);
            }
            cdx.Pool = clean;
        }

        if (cdx.Mode == "pinned" && !string.IsNullOrEmpty(cdx.Selected) && disabledSet.Contains(cdx.Selected))
        {
            cdx.Mode = "follow";
            cdx.Selected = "";
        }

        // Normalize AGY & Custom pools
        var agy = GetAccountPoolOption("AGY");
        var agyMode = (agy.Mode ?? "follow").Trim().ToLowerInvariant();
        if (agyMode != "follow" && agyMode != "pinned" && agyMode != "rotate") agyMode = "follow";
        agy.Mode = agyMode;
        var agyDis = (agy.Disabled ?? new List<string>()).Where(n => !string.IsNullOrEmpty(n) && (string.Equals(n, "default", StringComparison.OrdinalIgnoreCase) || AgyProfileNameRegex.IsMatch(n))).Distinct(StringComparer.OrdinalIgnoreCase).ToList();
        agy.Disabled = agyDis;
        var agyDisSet = new HashSet<string>(agyDis, StringComparer.OrdinalIgnoreCase);
        if (agy.Pool != null)
            agy.Pool = agy.Pool.Where(n => !string.IsNullOrEmpty(n) && !agyDisSet.Contains(n)).Distinct(StringComparer.OrdinalIgnoreCase).ToList();
        if (!string.IsNullOrEmpty(agy.Selected) && agyDisSet.Contains(agy.Selected))
        {
            agy.Selected = "";
            if (agy.Mode == "pinned") agy.Mode = "follow";
        }

        var cust = GetAccountPoolOption("Custom");
        var custMode = (cust.Mode ?? "follow").Trim().ToLowerInvariant();
        cust.Mode = custMode == "rotate" ? "rotate" : "follow";
        cust.Selected = "";
        cust.Disabled ??= new List<string>();
    }

    private void UpdateAccountSnapshot(JsonElement root)
    {
        if (!root.TryGetProperty("status", out var stEl) || stEl.ValueKind != JsonValueKind.Object) return;
        if (!stEl.TryGetProperty("model_config", out var mcEl) || mcEl.ValueKind != JsonValueKind.Object) return;
        lock (_codexStatusLock)
        {
            if (mcEl.TryGetProperty("cli_paths", out var cliEl) && cliEl.ValueKind == JsonValueKind.Object)
            {
                foreach (var prop in cliEl.EnumerateObject())
                {
                    if (prop.Value.ValueKind == JsonValueKind.String)
                        _cliPaths[prop.Name] = prop.Value.GetString() ?? "";
                }
            }
            if (mcEl.TryGetProperty("agy_accounts_root", out var rootEl) && rootEl.ValueKind == JsonValueKind.String)
            {
                var r = rootEl.GetString() ?? "";
                if (!string.IsNullOrWhiteSpace(r)) _agyAccountsRoot = r;
            }
            if (mcEl.TryGetProperty("account_pools", out var apsEl) && apsEl.ValueKind == JsonValueKind.Object)
            {
                foreach (var plat in new[] { "Codex", "AGY", "Custom" })
                {
                    if (!apsEl.TryGetProperty(plat, out var pe) || pe.ValueKind != JsonValueKind.Object) continue;
                    var active = pe.TryGetProperty("active", out var ap) ? (ap.GetString() ?? "") : "";
                    var lastUsed = pe.TryGetProperty("last_used", out var lp) ? (lp.GetString() ?? "") : "";
                    var cds = new Dictionary<string, int>(StringComparer.OrdinalIgnoreCase);
                    if (pe.TryGetProperty("cooldowns", out var cdEl) && cdEl.ValueKind == JsonValueKind.Object)
                    {
                        foreach (var prop in cdEl.EnumerateObject())
                        {
                            if (prop.Value.ValueKind == JsonValueKind.Number && prop.Value.TryGetInt32(out var secs) && secs > 0)
                                cds[prop.Name] = secs;
                        }
                    }
                    _poolStatus[plat] = (active, lastUsed, cds);
                    if (pe.TryGetProperty("available", out var avEl) && avEl.ValueKind == JsonValueKind.Array)
                    {
                        var avList = new List<string>();
                        foreach (var item in avEl.EnumerateArray())
                        {
                            if (item.ValueKind == JsonValueKind.String)
                            {
                                var s = item.GetString();
                                if (!string.IsNullOrWhiteSpace(s)) avList.Add(s);
                            }
                        }
                        _availableAccounts[plat] = avList;
                    }
                    if (plat == "Codex" && pe.TryGetProperty("account_info", out var aiEl) && aiEl.ValueKind == JsonValueKind.Object)
                    {
                        foreach (var prop in aiEl.EnumerateObject())
                        {
                            if (prop.Value.ValueKind != JsonValueKind.Object) continue;
                            var o = prop.Value;
                            var name = o.TryGetProperty("name", out var nE) ? (nE.GetString() ?? "") : "";
                            var plan = o.TryGetProperty("plan", out var pE) ? (pE.GetString() ?? "") : "";
                            var planLabel = o.TryGetProperty("plan_label", out var plE) ? (plE.GetString() ?? "") : "";
                            var label = o.TryGetProperty("label", out var lE) ? (lE.GetString() ?? prop.Name) : prop.Name;
                            var shortLabel = o.TryGetProperty("short_label", out var slE) && slE.ValueKind == JsonValueKind.String
                                ? (slE.GetString() ?? label)
                                : (!string.IsNullOrEmpty(name) && !string.IsNullOrEmpty(planLabel) ? $"{name}·{planLabel}" : (!string.IsNullOrEmpty(name) ? name : prop.Name));
                            _codexAccountInfo[prop.Name] = new CodexAccountMeta(prop.Name, name, plan, planLabel, label, shortLabel);
                        }
                    }
                }
            }
        }
    }

    private static string CodexAccountModeLabel(string mode) => mode switch
    {
        "pinned" => "固定",
        "rotate" => "自动轮询",
        _ => "跟随窗口",
    };

    private static string FormatCooldownMinutes(int seconds)
    {
        var mins = Math.Max(1, (int)Math.Ceiling(seconds / 60.0));
        return $"{mins}m";
    }

    private void SendModelControl(bool clearCodexCooldown = false, string? clearAccountCooldown = null)
    {
        NormalizeAccountPools();
        SaveOptions();
        SendToCore(new
        {
            type = "control",
            task_routes = BuildTaskRoutesPayload(),
            custom_apis = BuildCustomApisPayload(includeSecret: true),
            agy_model = _options.AgyModel,
            agy_effort = _options.AgyEffort,
            codex_model = _options.CodexModel,
            codex_effort = _options.CodexEffort,
            account_pools = BuildAccountPoolsPayload(),
            clear_codex_cooldown = clearCodexCooldown,
            clear_account_cooldown = clearAccountCooldown,
        });
    }

    private void RequestBackdropSample()
    {
        if (_shuttingDown || _selfTest || _overlay == null || !_overlay.IsPanelVisible || _overlay.IsDragging) return;
        if (!_overlay.TryGetWindowRect(out var ovRect)) return;
        if (Interlocked.CompareExchange(ref _backdropSampling, 1, 0) != 0) return;

        var excludes = _overlay.GetHitRegionsScreenRects();
        var prevTheme = _lastBackdropTheme;
        _ = Task.Run(() =>
        {
            try
            {
                if (DesktopSense.TrySampleBackdrop(ovRect, excludes, prevTheme, out var snap))
                {
                    _lastBackdropTheme = snap.TargetTheme;
                    if (!string.Equals(_lastShownTheme, snap.TargetTheme, StringComparison.Ordinal))
                    {
                        string oldTheme = _lastShownTheme;
                        _lastShownTheme = snap.TargetTheme;
                        Trace("ui", "backdrop_theme_changed", new { prev_theme = oldTheme, target_theme = snap.TargetTheme, bg_luma = snap.BgLuma });
                    }
                    _ = Dispatcher.BeginInvoke(() => _overlay?.PushBackdrop(snap));
                }
            }
            finally
            {
                Interlocked.Exchange(ref _backdropSampling, 0);
            }
        });
    }

    private void PollPresence()
    {
        bool outsideHostCanvas = false;
        if (!_selfTest && _overlay != null && _overlay.IsPanelVisible
            && _activeTargetHwnd != IntPtr.Zero
            && GetWindowRect(_activeTargetHwnd, out var hostRect)
            && _overlay.TryGetContentScreenRect(out var contentRect))
        {
            outsideHostCanvas = OverlayWindow.IsOutsideTargetCanvas(contentRect, hostRect);
        }
        if (!_selfTest && _overlay != null)
            _overlay.PollNativeAltDrag(outsideHostCanvas);
        if (_overlay == null || !_overlay.IsPanelVisible || _overlay.IsDragging) return;
        if (_activeTargetHwnd == IntPtr.Zero) return;
        bool ime = NativeBox.IsImeComposing(_activeTargetHwnd);
        if (ime != _lastImeState)
        {
            _lastImeState = ime;
            Trace("binding", "ime_changed", new { ime_composing = ime, platform = _lastBoundPlatform, hwnd = _activeTargetHwnd.ToInt64() });
            _overlay.PushImeComposing(ime);
            SyncImeSnapshotToCore(_activeTargetHwnd, ime);
        }
        if (!_overlay.TryGetWindowRect(out var ovRect) || !GetWindowRect(_activeTargetHwnd, out var tgtRect) || !GetCursorPos(out var cursor))
            return;
        var (sx, sy) = _overlay.GetCurrentDpiScale();
        var snap = DesktopSense.ComputePresence(ovRect, tgtRect, cursor, sx, sy);
        _overlay.PushPresence(snap, ime);
    }

    private string? ResolveRepoRelativePath(params string[] subParts)
    {
        var dir = new DirectoryInfo(_baseDir);
        for (int i = 0; i < 6 && dir != null; i++, dir = dir.Parent)
        {
            string candidate = dir.FullName;
            foreach (var part in subParts)
                candidate = Path.Combine(candidate, part);
            if (File.Exists(candidate) || Directory.Exists(candidate))
                return candidate;
        }
        return null;
    }

    private string FindUiDirectory()
    {
        var envDir = Environment.GetEnvironmentVariable("SECONDLOOK_UI_DIR");
        if (!string.IsNullOrWhiteSpace(envDir))
        {
            var expanded = envDir.Trim();
            if (Directory.Exists(expanded) && File.Exists(Path.Combine(expanded, "index.html")))
                return expanded;
        }
        var local = Path.Combine(_baseDir, "ui");
        if (Directory.Exists(local) && File.Exists(Path.Combine(local, "index.html")))
        {
            if (!_selfTest || File.ReadAllText(Path.Combine(local, "index.html"), Encoding.UTF8).Contains("ws://127.0.0.1", StringComparison.Ordinal))
                return local;
        }
        var repoIndex = ResolveRepoRelativePath("ui", "index.html");
        if (repoIndex != null && (!_selfTest || File.ReadAllText(repoIndex, Encoding.UTF8).Contains("ws://127.0.0.1", StringComparison.Ordinal)))
            return Path.GetDirectoryName(repoIndex)!;
        if (!_selfTest)
            return local;

        var tempDir = Path.Combine(Path.GetTempPath(), $"secondlook-v2-selftest-ui-{Guid.NewGuid():N}");
        Directory.CreateDirectory(tempDir);
        const string html = """
            <!doctype html>
            <html lang="zh-CN">
            <head>
              <meta charset="utf-8">
              <meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; connect-src ws://127.0.0.1:*; base-uri 'none'; form-action 'none'">
              <title>SecondLook SelfTest</title>
            </head>
            <body>
              <script>
                (() => {
                  const params = new URLSearchParams(location.search);
                  const port = params.get('port');
                  const token = params.get('token');
                  window.SecondLook = { openConsult() {}, collapse() {}, setPlacement() {} };
                  const report = () => window.SecondLookHost?.regions?.([{ x: 0, y: 0, w: 40, h: 40 }]);
                  document.addEventListener('DOMContentLoaded', report);
                  if (document.readyState !== 'loading') report();
                  if (port && token) {
                    const ws = new WebSocket(`ws://127.0.0.1:${port}/?token=${token}`);
                    ws.onmessage = () => report();
                    ws.onopen = () => report();
                  }
                })();
              </script>
            </body>
            </html>
            """;
        File.WriteAllText(Path.Combine(tempDir, "index.html"), html, new UTF8Encoding(false));
        _selfTestTempUiDir = tempDir;
        return tempDir;
    }

    private void LoadOrMigrateOptions()
    {
        if (File.Exists(_optionsV2Path))
        {
            try { _options = JsonSerializer.Deserialize<V2Options>(File.ReadAllText(_optionsV2Path, Encoding.UTF8)) ?? new(); }
            catch { _options = new(); }
            bool migrated = EnsureTaskRoutesNormalized();
            if (MigrateLegacyCodexAccountOptions(_options))
                migrated = true;
            if (migrated)
                SaveOptions();
            return;
        }
        // Migrate only paused/quiet from legacy options.json without modifying legacy file.
        if (File.Exists(_optionsV1Path))
        {
            try
            {
                using var doc = JsonDocument.Parse(File.ReadAllText(_optionsV1Path, Encoding.UTF8));
                var r = doc.RootElement;
                if (r.TryGetProperty("Automatic", out var auto) && auto.ValueKind is JsonValueKind.True or JsonValueKind.False)
                    _options.Paused = !auto.GetBoolean();
                if (r.TryGetProperty("Quiet", out var quiet) && quiet.ValueKind is JsonValueKind.True or JsonValueKind.False)
                    _options.Quiet = quiet.GetBoolean();
            }
            catch { }
        }
        EnsureTaskRoutesNormalized();
        MigrateLegacyCodexAccountOptions(_options);
        SaveOptions();
    }

    private void SaveOptions()
    {
        try { File.WriteAllText(_optionsV2Path, JsonSerializer.Serialize(_options), Encoding.UTF8); } catch { }
    }

    private void StartCoreProcess()
    {
        string py = ResolvePython();
        string? envCoreDir = Environment.GetEnvironmentVariable("SECONDLOOK_CORE_DIR");
        string script = !string.IsNullOrWhiteSpace(envCoreDir)
            ? Path.Combine(envCoreDir.Trim(), "companion.py")
            : Path.Combine(_baseDir, "core", "companion.py");
        if (!File.Exists(script))
            script = ResolveRepoRelativePath("core", "companion.py") ?? script;
        var psi = new ProcessStartInfo
        {
            FileName = py,
            Arguments = $"-I -B -X utf8 \"{script}\"",
            UseShellExecute = false,
            RedirectStandardInput = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            StandardOutputEncoding = Encoding.UTF8,
            StandardInputEncoding = new UTF8Encoding(false),
            CreateNoWindow = true,
        };
        if (!string.IsNullOrEmpty(_selfTestLogDir))
        {
            psi.Environment["SECONDLOOK_LOG_DIR"] = _selfTestLogDir;
            psi.Environment["SECONDLOOK_LOG_LEVEL"] = "full";
        }
        else if (!string.IsNullOrWhiteSpace(_options.LogLevel) && string.IsNullOrWhiteSpace(Environment.GetEnvironmentVariable("SECONDLOOK_LOG_LEVEL")))
        {
            psi.Environment["SECONDLOOK_LOG_LEVEL"] = _options.LogLevel;
        }
        _coreProc = Process.Start(psi);
        if (_coreProc == null) return;
        _coreStartedUtc = DateTime.UtcNow;
        Trace("lifecycle", "core_start", new { child_pid = _coreProc.Id, script, log_dir = _selfTestLogDir ?? _trace?.LogDirectory ?? "" });
        _coreIn = _coreProc.StandardInput;
        NormalizeAccountPools();
        SendToCore(new
        {
            type = "control",
            paused = _options.Paused,
            quiet = _options.Quiet,
            task_routes = BuildTaskRoutesPayload(),
            custom_apis = BuildCustomApisPayload(includeSecret: true),
            agy_model = NormalizeOptionValue(_options.AgyModel),
            agy_effort = NormalizeOptionValue(_options.AgyEffort, lowercase: true),
            codex_model = NormalizeOptionValue(_options.CodexModel),
            codex_effort = NormalizeOptionValue(_options.CodexEffort, lowercase: true),
            account_pools = BuildAccountPoolsPayload(),
        });
        var stdout = _coreProc.StandardOutput;
        var stderr = _coreProc.StandardError;
        _ = Task.Run(() => DrainCoreStderrAsync(stderr));
        _ = Task.Run(() => ReadCoreLoopAsync(stdout));
    }

    private async Task DrainCoreStderrAsync(StreamReader stderr)
    {
        try
        {
            while (await stderr.ReadLineAsync().ConfigureAwait(false) is { } line)
            {
                if (_selfTest || string.IsNullOrWhiteSpace(line)) continue;
                Trace("lifecycle", "core_stderr", new { line });
                lock (_stderrLock)
                {
                    try
                    {
                        var fi = new FileInfo(_stderrLogPath);
                        if (fi.Exists && fi.Length > 256 * 1024)
                            File.WriteAllText(_stderrLogPath, "", Encoding.UTF8);
                        File.AppendAllText(_stderrLogPath, $"[{DateTime.Now:yyyy-MM-dd HH:mm:ss}] {line}{Environment.NewLine}", Encoding.UTF8);
                    }
                    catch { }
                }
            }
        }
        catch { }
    }

    private static string ResolvePython()
    {
        var envPy = Environment.GetEnvironmentVariable("SECONDLOOK_PYTHON");
        if (!string.IsNullOrWhiteSpace(envPy) && File.Exists(envPy.Trim()))
            return envPy.Trim();
        string rt = Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.UserProfile), ".local", "share", "ai-runtime", "venv", "Scripts", "python.exe");
        return File.Exists(rt) ? rt : "python";
    }

    private void SendToCore(object payload)
    {
        lock (_coreLock)
        {
            if (_coreIn == null) return;
            try
            {
                _coreIn.WriteLine(JsonSerializer.Serialize(payload));
                _coreIn.Flush();
            }
            catch { }
        }
    }

    private async Task ReadCoreLoopAsync(StreamReader reader)
    {
        while (await reader.ReadLineAsync().ConfigureAwait(false) is { } line)
        {
            if (string.IsNullOrWhiteSpace(line)) continue;
            try
            {
                using var doc = JsonDocument.Parse(line);
                var type = doc.RootElement.TryGetProperty("type", out var t) ? t.GetString() : null;
                if (type == "state")
                {
                    if (doc.RootElement.TryGetProperty("session", out var ses)
                        && ses.TryGetProperty("id", out var sidProp))
                    {
                        var sid = sidProp.GetString() ?? "";
                        bool isRemote = ses.TryGetProperty("remote", out var remEl) && remEl.ValueKind == JsonValueKind.True;
                        if (!isRemote && !string.IsNullOrEmpty(sid) && _activeTargetHwnd != IntPtr.Zero)
                            _sessionHwnds[sid] = _activeTargetHwnd;
                        if (sid != _activeSessionId)
                        {
                            _activeSessionId = sid;
                            _undoMap.Clear();
                        }
                    }
                    UpdateAccountSnapshot(doc.RootElement);
                    Interlocked.Increment(ref _coreStateCount);
                    _latestStateJson = line;
                    _ws?.Broadcast(line);
                }
                else if (type == "stream" || type == "receipt" || type == "session_retired")
                {
                    if (type == "session_retired" && doc.RootElement.TryGetProperty("session_id", out var rsidProp))
                    {
                        var rsid = rsidProp.GetString() ?? "";
                        if (!string.IsNullOrEmpty(rsid))
                            _sessionHwnds.TryRemove(rsid, out _);
                    }
                    _ws?.Broadcast(line);
                }
                else if (type == "exec_adopt")
                {
                    ExecuteAdopt(doc.RootElement);
                }
                else if (type == "exec_undo")
                {
                    ExecuteUndo(doc.RootElement);
                }
            }
            catch { }
        }
        if (!_shuttingDown && !_selfTest)
        {
            if ((DateTime.UtcNow - _coreStartedUtc).TotalSeconds > 60)
                _restartAttempts = 0;
            if (_restartAttempts < 5)
            {
                int delayMs = Math.Min(8000, 1000 * (1 << _restartAttempts));
                _restartAttempts++;
                Trace("lifecycle", "core_restart_scheduled", new { attempt = _restartAttempts, delay_ms = delayMs });
                await Task.Delay(delayMs).ConfigureAwait(false);
                if (_shuttingDown) return;
                _lastSnapSig = "";
                await Dispatcher.InvokeAsync(() =>
                {
                    if (_shuttingDown) return;
                    StartCoreProcess();
                    PollDesktop();
                });
            }
        }
    }

    private void HandleUiMessage(string json)
    {
        _rawMessageSpy?.Invoke(json);
        try
        {
            using var doc = JsonDocument.Parse(json);
            var root = doc.RootElement;
            var type = root.TryGetProperty("type", out var t) ? t.GetString() : null;
            if (type == "control")
            {
                bool optionsChanged = false;
                if (root.TryGetProperty("paused", out var p) && p.ValueKind is JsonValueKind.True or JsonValueKind.False)
                {
                    bool nv = p.GetBoolean();
                    if (_options.Paused != nv) { _options.Paused = nv; optionsChanged = true; }
                }
                if (root.TryGetProperty("quiet", out var q) && q.ValueKind is JsonValueKind.True or JsonValueKind.False)
                {
                    bool nv = q.GetBoolean();
                    if (_options.Quiet != nv) { _options.Quiet = nv; optionsChanged = true; }
                }
                if (root.TryGetProperty("agy_model", out var am) && am.ValueKind == JsonValueKind.String)
                {
                    var nv = NormalizeOptionValue(am.GetString());
                    if (_options.AgyModel != nv) { _options.AgyModel = nv; optionsChanged = true; }
                }
                if (root.TryGetProperty("agy_effort", out var ae) && ae.ValueKind == JsonValueKind.String)
                {
                    var nv = NormalizeOptionValue(ae.GetString(), lowercase: true);
                    if (_options.AgyEffort != nv) { _options.AgyEffort = nv; optionsChanged = true; }
                }
                if (root.TryGetProperty("codex_model", out var cm) && cm.ValueKind == JsonValueKind.String)
                {
                    var nv = NormalizeOptionValue(cm.GetString());
                    if (_options.CodexModel != nv) { _options.CodexModel = nv; optionsChanged = true; }
                }
                if (root.TryGetProperty("codex_effort", out var ce) && ce.ValueKind == JsonValueKind.String)
                {
                    var nv = NormalizeOptionValue(ce.GetString(), lowercase: true);
                    if (_options.CodexEffort != nv) { _options.CodexEffort = nv; optionsChanged = true; }
                }
                if (root.TryGetProperty("task_routes", out var trEl) && trEl.ValueKind == JsonValueKind.Object)
                {
                    ApplyTaskRoutesJson(trEl);
                    optionsChanged = true;
                }
                if (ShouldSaveOptionsOnControl(optionsChanged))
                    SaveOptions();
                Trace("ui", "ui_message", new
                {
                    msg_type = "control",
                    paused = _options.Paused,
                    quiet = _options.Quiet,
                    task_routes = BuildTaskRoutesPayload(),
                    agy_model = _options.AgyModel,
                    agy_effort = _options.AgyEffort,
                    codex_model = _options.CodexModel,
                    codex_effort = _options.CodexEffort,
                    dismiss_opinion_id = root.TryGetProperty("dismiss_opinion_id", out var dop) ? dop.GetString() : null,
                    clear_discussions = root.TryGetProperty("clear_discussions", out var cd) && cd.ValueKind == JsonValueKind.True,
                    request_id = root.TryGetProperty("request_id", out var crid) && crid.ValueKind == JsonValueKind.String ? crid.GetString() : null,
                    session_id = root.TryGetProperty("session_id", out var csid) && csid.ValueKind == JsonValueKind.String ? csid.GetString() : null,
                });
                SendToCore(JsonSerializer.Deserialize<object>(json)!);
            }
            else if (type == "review_draft")
            {
                PollDesktop();
                if (_lastImeState || (_activeTargetHwnd != IntPtr.Zero && NativeBox.IsImeComposing(_activeTargetHwnd)))
                {
                    Trace("ui", "ui_message", new { msg_type = "review_draft", session_id = _activeSessionId, blocked = "ime_composing" });
                    EmitReceipt("", "", "review_draft", false, false, "正在输入拼音/选字，请确认上屏后再触发思路建议", _activeSessionId, reason: "ime_composing");
                    return;
                }
                Trace("ui", "ui_message", new { msg_type = "review_draft", session_id = _activeSessionId });
                SendToCore(new { type = "review_draft", session_id = _activeSessionId });
            }
            else if (type == "polish_draft")
            {
                PollDesktop();
                string reqId = root.TryGetProperty("request_id", out var prid) && prid.ValueKind == JsonValueKind.String ? (prid.GetString() ?? "") : "";
                if (_lastImeState || (_activeTargetHwnd != IntPtr.Zero && NativeBox.IsImeComposing(_activeTargetHwnd)))
                {
                    Trace("ui", "ui_message", new { msg_type = "polish_draft", session_id = _activeSessionId, request_id = reqId, blocked = "ime_composing" });
                    EmitReceipt("", "", "polish_draft", false, false, "正在输入拼音/选字，请确认上屏后再理清原话", _activeSessionId, reason: "ime_composing", clientReqId: reqId);
                    return;
                }
                Trace("ui", "ui_message", new { msg_type = "polish_draft", session_id = _activeSessionId, request_id = reqId });
                SendToCore(new { type = "polish_draft", session_id = _activeSessionId, request_id = reqId });
            }
            else if (type is "adopt" or "undo" or "ask")
            {
                Trace("ui", "ui_message", new
                {
                    msg_type = type,
                    receipt_id = root.TryGetProperty("receipt_id", out var rp) ? rp.GetString() : null,
                    mode = root.TryGetProperty("mode", out var mp) ? mp.GetString() : null,
                    angle = root.TryGetProperty("angle", out var ap) ? ap.GetString() : null,
                    prompt = root.TryGetProperty("prompt", out var pp) ? pp.GetString() : null,
                }, opinionId: root.TryGetProperty("opinion_id", out var op) ? op.GetString() : null);
                SendToCore(JsonSerializer.Deserialize<object>(json)!);
            }
            else if (type == "telemetry")
            {
                Trace("ui", "ui_telemetry", root.Clone(),
                    sessionId: root.TryGetProperty("session_id", out var ts) ? ts.GetString() : null,
                    opinionId: root.TryGetProperty("opinion_id", out var to) ? to.GetString() : null,
                    turnId: root.TryGetProperty("turn_id", out var tt) ? tt.GetString() : null,
                    traceId: root.TryGetProperty("trace_id", out var tr) ? tr.GetString() : null);
            }
        }
        catch { }
    }

    internal static bool ShouldSaveOptionsOnControl(bool mutatedOptionField) => mutatedOptionField;

    private static string ComputeShortSha256(string text)
    {
        var bytes = System.Security.Cryptography.SHA256.HashData(Encoding.UTF8.GetBytes(text ?? ""));
        return Convert.ToHexString(bytes)[..12];
    }

    private void ExecuteAdopt(JsonElement el)
    {
        string rid = el.GetProperty("receipt_id").GetString() ?? Guid.NewGuid().ToString("N");
        string oid = el.GetProperty("opinion_id").GetString() ?? "";
        string text = el.GetProperty("text").GetString() ?? "";
        string mode = el.TryGetProperty("mode", out var m) ? (m.GetString() ?? "append") : "append";
        string source = el.TryGetProperty("source", out var srcProp) ? (srcProp.GetString() ?? "opinion") : "opinion";
        string expectedSid = el.TryGetProperty("session_id", out var sidP) && sidP.ValueKind == JsonValueKind.String ? (sidP.GetString() ?? "") : "";
        string revision = el.TryGetProperty("revision", out var revP) && revP.ValueKind == JsonValueKind.String ? (revP.GetString() ?? "") : "";
        string clientReqId = el.TryGetProperty("client_req_id", out var crP) && crP.ValueKind == JsonValueKind.String ? (crP.GetString() ?? "") : "";
        bool hasExpectedDraft = el.TryGetProperty("expected_draft_text", out var edP) && edP.ValueKind == JsonValueKind.String;
        string expectedDraftText = hasExpectedDraft ? (edP.GetString() ?? "") : "";
        bool isPolishSource = string.Equals(source, "polish", StringComparison.OrdinalIgnoreCase);
        string adoptSid = _activeSessionId;

        if (!string.IsNullOrEmpty(expectedSid) && !string.Equals(expectedSid, adoptSid, StringComparison.Ordinal))
        {
            EmitReceipt(rid, oid, "adopt", false, false, "当前已切换会话，保留原稿未写入", expectedSid, source, reason: "session_switched", clientReqId: clientReqId, revision: revision);
            return;
        }

        var swAdopt = Stopwatch.StartNew();
        if (isPolishSource)
            Trace("adopt", "adopt_start", new { receipt_id = rid, mode, source, text_len = text.Length, client_req_id = clientReqId, revision }, sessionId: adoptSid, opinionId: oid);
        else
            Trace("adopt", "adopt_start", new { receipt_id = rid, mode, source, text_len = text.Length, text, client_req_id = clientReqId, revision }, sessionId: adoptSid, opinionId: oid);
        Anchor? anchor = _lastAnchor;
        var panel = _overlay?.Handle ?? IntPtr.Zero;
        if (anchor == null)
        {
            if (isPolishSource)
                Trace("adopt", "adopt_result", new { receipt_id = rid, mode, source, ok = false, can_undo = false, via_paste = false, rich = false, elapsed_ms = swAdopt.ElapsedMilliseconds, reason = "no_anchor", message = "未定位到目标输入框", text_len = text.Length }, sessionId: adoptSid, opinionId: oid);
            else
                Trace("adopt", "adopt_result", new { receipt_id = rid, mode, ok = false, can_undo = false, via_paste = false, rich = false, elapsed_ms = swAdopt.ElapsedMilliseconds, reason = "no_anchor", message = "未定位到目标输入框", text }, sessionId: adoptSid, opinionId: oid);
            EmitReceipt(rid, oid, "adopt", false, false, "未定位到目标输入框", adoptSid, source, reason: "no_anchor", clientReqId: clientReqId, revision: revision);
            return;
        }
        if (hasExpectedDraft && !string.Equals((anchor.Text ?? "").Replace("\r\n", "\n"), expectedDraftText.Replace("\r\n", "\n"), StringComparison.Ordinal))
        {
            const string changedMsg = "草稿已继续编辑，未自动追加";
            Trace("adopt", "adopt_result", new { receipt_id = rid, mode, source, ok = false, can_undo = false, via_paste = false, rich = false, elapsed_ms = swAdopt.ElapsedMilliseconds, reason = "draft_changed", message = changedMsg, text_len = text.Length, client_req_id = clientReqId }, sessionId: adoptSid, opinionId: oid);
            EmitReceipt(rid, oid, "adopt", false, false, changedMsg, adoptSid, source, reason: "draft_changed", clientReqId: clientReqId, revision: revision);
            return;
        }
        var fg = NativeBox.GetForegroundWindow();
        if (fg != anchor.Window && !IsOwnOrOverlayWindow(fg))
        {
            if (isPolishSource)
                Trace("adopt", "adopt_result", new { receipt_id = rid, mode, source, ok = false, can_undo = false, via_paste = false, rich = false, elapsed_ms = swAdopt.ElapsedMilliseconds, reason = "left_window", message = "当前已离开原对话窗口，保留原稿未写入", text_len = text.Length }, sessionId: adoptSid, opinionId: oid);
            else
                Trace("adopt", "adopt_result", new { receipt_id = rid, mode, source, ok = false, can_undo = false, via_paste = false, rich = false, elapsed_ms = swAdopt.ElapsedMilliseconds, reason = "left_window", message = "当前已离开原对话窗口，保留原稿未写入", text }, sessionId: adoptSid, opinionId: oid);
            EmitReceipt(rid, oid, "adopt", false, false, "当前已离开原对话窗口，保留原稿未写入", adoptSid, source, reason: "left_window", clientReqId: clientReqId, revision: revision);
            return;
        }
        if (NativeBox.IsImeComposing(anchor.Window))
        {
            const string imeMsg = "正在输入拼音/选字，请确认上屏后再采纳";
            if (isPolishSource)
                Trace("adopt", "adopt_result", new { receipt_id = rid, mode, source, ok = false, can_undo = false, via_paste = false, rich = false, elapsed_ms = swAdopt.ElapsedMilliseconds, reason = "ime_composing", message = imeMsg, text_len = text.Length }, sessionId: adoptSid, opinionId: oid);
            else
                Trace("adopt", "adopt_result", new { receipt_id = rid, mode, source, ok = false, can_undo = false, via_paste = false, rich = false, elapsed_ms = swAdopt.ElapsedMilliseconds, reason = "ime_composing", message = imeMsg, text }, sessionId: adoptSid, opinionId: oid);
            EmitReceipt(rid, oid, "adopt", false, false, imeMsg, adoptSid, source, reason: "ime_composing", clientReqId: clientReqId, revision: revision);
            return;
        }
        Task.Run(() =>
        {
            if (NativeBox.IsImeComposing(anchor.Window))
            {
                const string imeMsg = "正在输入拼音/选字，请确认上屏后再采纳";
                if (isPolishSource)
                    Trace("adopt", "adopt_result", new { receipt_id = rid, mode, source, ok = false, can_undo = false, via_paste = false, rich = false, elapsed_ms = swAdopt.ElapsedMilliseconds, reason = "ime_composing", message = imeMsg, text_len = text.Length }, sessionId: adoptSid, opinionId: oid);
                else
                    Trace("adopt", "adopt_result", new { receipt_id = rid, mode, source, ok = false, can_undo = false, via_paste = false, rich = false, elapsed_ms = swAdopt.ElapsedMilliseconds, reason = "ime_composing", message = imeMsg, text }, sessionId: adoptSid, opinionId: oid);
                EmitReceipt(rid, oid, "adopt", false, false, imeMsg, adoptSid, source, reason: "ime_composing", clientReqId: clientReqId, revision: revision);
                return;
            }
            string reason = "";
            var change = _draftBridge.Apply(anchor, panel, text, null, CancellationToken.None, mode, onReason: r => reason = r);
            if (change != null)
            {
                _undoMap[rid] = new UndoEntry(change, adoptSid, oid, source);
                string okMsg = mode == "replace" ? "已改写并可撤回" : (source == "completion" ? "已补写并可撤回" : (isPolishSource ? "已追加润色稿并可撤回" : "已追加并可撤回"));
                string draftVer = ComputeShortSha256(change.After);
                int appStart = Math.Min(change.Before.Length, change.After.Length);
                int appLen = Math.Max(0, change.After.Length - appStart);
                if (isPolishSource)
                {
                    Trace("adopt", "adopt_result", new
                    {
                        receipt_id = rid, mode, source, ok = true, can_undo = true,
                        via_paste = change.ViaPaste, rich = change.Rich,
                        elapsed_ms = swAdopt.ElapsedMilliseconds, reason = "", message = okMsg,
                        proof_status = _draftBridge.LastProofResult.Status.ToString(),
                        saw_expected_once = _draftBridge.LastProofResult.SawExpectedOnce,
                        resolve_count = _draftBridge.LastResolveCount,
                        before_len = change.Before.Length, after_len = change.After.Length, text_len = text.Length,
                        client_req_id = clientReqId, revision, draft_version = draftVer,
                    }, sessionId: adoptSid, opinionId: oid);
                }
                else
                {
                    Trace("adopt", "adopt_result", new
                    {
                        receipt_id = rid, mode, source, ok = true, can_undo = true,
                        via_paste = change.ViaPaste, rich = change.Rich,
                        elapsed_ms = swAdopt.ElapsedMilliseconds, reason = "", message = okMsg,
                        proof_status = _draftBridge.LastProofResult.Status.ToString(),
                        saw_expected_once = _draftBridge.LastProofResult.SawExpectedOnce,
                        resolve_count = _draftBridge.LastResolveCount,
                        before = change.Before, after = change.After, text,
                        client_req_id = clientReqId, revision, draft_version = draftVer,
                    }, sessionId: adoptSid, opinionId: oid);
                }
                // Synchronous immediate receipt — never blocked on landing locator or animations.
                EmitReceipt(rid, oid, "adopt", true, true, okMsg, adoptSid, source,
                    clientReqId: clientReqId, revision: revision, draftVersion: draftVer,
                    appendedStart: appStart, appendedLength: appLen);
                Dispatcher.BeginInvoke(() => _overlay?.SetFocusMode(false));
            }
            else
            {
                string failMsg = string.IsNullOrEmpty(reason) ? "原稿已变化，保留原内容" : reason;
                var diag = _draftBridge.LastVerifyDiag;
                if (isPolishSource)
                {
                    Trace("adopt", "adopt_result", new
                    {
                        receipt_id = rid, mode, source, ok = false, can_undo = false,
                        via_paste = diag.PasteDispatched, write_requested = diag.WriteRequested, rich = false,
                        elapsed_ms = swAdopt.ElapsedMilliseconds, reason, message = failMsg, text_len = text.Length,
                        proof_status = _draftBridge.LastProofResult.Status.ToString(),
                        saw_expected_once = _draftBridge.LastProofResult.SawExpectedOnce,
                        proof_attempts = _draftBridge.LastProofResult.Attempts,
                        proof_unchanged = _draftBridge.LastProofResult.UnchangedCount,
                        verify_null_reason = diag.NullReason,
                        verify_null_count = diag.NullCount,
                        verify_val_state = diag.LastValState,
                        verify_doc_state = diag.LastDocState,
                        verify_val_len = diag.LastValLen,
                        verify_doc_len = diag.LastDocLen,
                        verify_val_nl = diag.LastValNl,
                        verify_doc_nl = diag.LastDocNl,
                        verify_before_len = diag.BeforeLen,
                        verify_before_nl = diag.BeforeNl,
                        verify_expected_len = diag.ExpectedLen,
                        verify_expected_nl = diag.ExpectedNl,
                        verify_first_diff_idx = diag.FirstDiffIdx,
                        verify_val_diff_kind = diag.ValDiffKind,
                        verify_doc_diff_kind = diag.DocDiffKind,
                        resolve_count = _draftBridge.LastResolveCount,
                        client_req_id = clientReqId, revision,
                    }, sessionId: adoptSid, opinionId: oid);
                }
                else
                {
                    Trace("adopt", "adopt_result", new
                    {
                        receipt_id = rid, mode, source, ok = false, can_undo = false,
                        via_paste = diag.PasteDispatched, write_requested = diag.WriteRequested, rich = false,
                        elapsed_ms = swAdopt.ElapsedMilliseconds, reason, message = failMsg, text,
                        proof_status = _draftBridge.LastProofResult.Status.ToString(),
                        saw_expected_once = _draftBridge.LastProofResult.SawExpectedOnce,
                        proof_attempts = _draftBridge.LastProofResult.Attempts,
                        proof_unchanged = _draftBridge.LastProofResult.UnchangedCount,
                        verify_null_reason = diag.NullReason,
                        verify_null_count = diag.NullCount,
                        verify_val_state = diag.LastValState,
                        verify_doc_state = diag.LastDocState,
                        verify_val_len = diag.LastValLen,
                        verify_doc_len = diag.LastDocLen,
                        verify_val_nl = diag.LastValNl,
                        verify_doc_nl = diag.LastDocNl,
                        verify_before_len = diag.BeforeLen,
                        verify_before_nl = diag.BeforeNl,
                        verify_expected_len = diag.ExpectedLen,
                        verify_expected_nl = diag.ExpectedNl,
                        verify_first_diff_idx = diag.FirstDiffIdx,
                        verify_val_diff_kind = diag.ValDiffKind,
                        verify_doc_diff_kind = diag.DocDiffKind,
                        resolve_count = _draftBridge.LastResolveCount,
                        client_req_id = clientReqId, revision,
                    }, sessionId: adoptSid, opinionId: oid);
                }
                EmitReceipt(rid, oid, "adopt", false, false, failMsg, adoptSid, source, reason: reason, clientReqId: clientReqId, revision: revision);
            }
        });
    }

    private void ExecuteUndo(JsonElement el)
    {
        string rid = el.GetProperty("receipt_id").GetString() ?? "";
        string oid = el.TryGetProperty("opinion_id", out var o) ? (o.GetString() ?? "") : "";
        var swUndo = Stopwatch.StartNew();
        Trace("adopt", "undo_start", new { receipt_id = rid }, opinionId: oid);
        if (!_undoMap.TryGetValue(rid, out var entry))
        {
            Trace("adopt", "undo_result", new { receipt_id = rid, ok = false, can_undo = false, via_paste = false, rich = false, elapsed_ms = swUndo.ElapsedMilliseconds, reason = "missing_snapshot", message = "未找到可撤回快照" }, opinionId: oid);
            EmitReceipt(rid, oid, "undo", false, false, "未找到可撤回快照");
            return;
        }
        if (string.IsNullOrEmpty(oid))
            oid = entry.OpinionId;
        if (!string.IsNullOrEmpty(entry.SessionId) && !string.Equals(entry.SessionId, _activeSessionId, StringComparison.Ordinal))
        {
            _undoMap.TryRemove(rid, out _);
            Trace("adopt", "undo_result", new { receipt_id = rid, ok = false, can_undo = false, via_paste = entry.Change.ViaPaste, rich = entry.Change.Rich, elapsed_ms = swUndo.ElapsedMilliseconds, reason = "session_switched", message = "当前已切换会话，撤回已失效" }, sessionId: _activeSessionId, opinionId: oid);
            EmitReceipt(rid, oid, "undo", false, false, "当前已切换会话，撤回已失效", _activeSessionId);
            return;
        }
        var fg = NativeBox.GetForegroundWindow();
        if (fg != entry.Change.Next.Window && !IsOwnOrOverlayWindow(fg))
        {
            Trace("adopt", "undo_result", new { receipt_id = rid, ok = false, can_undo = true, via_paste = entry.Change.ViaPaste, rich = entry.Change.Rich, elapsed_ms = swUndo.ElapsedMilliseconds, reason = "left_window", message = "请回到原对话窗口后重试撤回" }, sessionId: entry.SessionId, opinionId: oid);
            EmitReceipt(rid, oid, "undo", false, true, "请回到原对话窗口后重试撤回", entry.SessionId);
            return;
        }
        if (NativeBox.IsImeComposing(entry.Change.Next.Window))
        {
            const string imeMsg = "正在输入拼音/选字，请确认上屏后重试撤回";
            Trace("adopt", "undo_result", new { receipt_id = rid, ok = false, can_undo = true, via_paste = entry.Change.ViaPaste, rich = entry.Change.Rich, elapsed_ms = swUndo.ElapsedMilliseconds, reason = "ime_composing", message = imeMsg }, sessionId: entry.SessionId, opinionId: oid);
            EmitReceipt(rid, oid, "undo", false, true, imeMsg, entry.SessionId, reason: "ime_composing");
            return;
        }
        var panel = _overlay?.Handle ?? IntPtr.Zero;
        Task.Run(() =>
        {
            if (NativeBox.IsImeComposing(entry.Change.Next.Window))
            {
                const string imeMsg = "正在输入拼音/选字，请确认上屏后重试撤回";
                Trace("adopt", "undo_result", new { receipt_id = rid, ok = false, can_undo = true, via_paste = entry.Change.ViaPaste, rich = entry.Change.Rich, elapsed_ms = swUndo.ElapsedMilliseconds, reason = "ime_composing", message = imeMsg }, sessionId: entry.SessionId, opinionId: oid);
                EmitReceipt(rid, oid, "undo", false, true, imeMsg, entry.SessionId, reason: "ime_composing");
                return;
            }
            string reason = "";
            bool isPolishUndo = string.Equals(entry.Source, "polish", StringComparison.OrdinalIgnoreCase);
            var undone = _draftBridge.Apply(entry.Change.Next, panel, "", entry.Change, CancellationToken.None, "append", onReason: r => reason = r);
            if (undone != null)
            {
                _undoMap.TryRemove(rid, out _);
                if (isPolishUndo)
                {
                    Trace("adopt", "undo_result", new
                    {
                        receipt_id = rid, source = entry.Source, ok = true, can_undo = false,
                        via_paste = entry.Change.ViaPaste, rich = entry.Change.Rich,
                        elapsed_ms = swUndo.ElapsedMilliseconds, reason = "", message = "已逐字恢复原稿",
                        before_len = entry.Change.After.Length, after_len = entry.Change.Before.Length,
                    }, sessionId: entry.SessionId, opinionId: oid);
                }
                else
                {
                    Trace("adopt", "undo_result", new
                    {
                        receipt_id = rid, ok = true, can_undo = false,
                        via_paste = entry.Change.ViaPaste, rich = entry.Change.Rich,
                        elapsed_ms = swUndo.ElapsedMilliseconds, reason = "", message = "已逐字恢复原稿",
                        before = entry.Change.After, after = entry.Change.Before,
                    }, sessionId: entry.SessionId, opinionId: oid);
                }
                EmitReceipt(rid, oid, "undo", true, false, "已逐字恢复原稿", entry.SessionId);
            }
            else
            {
                bool retryable = reason is "未能执行撤回" or "撤回后未确认一致" or "正在输入拼音/选字，请确认上屏后重试撤回";
                if (!retryable)
                    _undoMap.TryRemove(rid, out _);
                string msg = reason switch
                {
                    "未能执行撤回" => "未能执行撤回，请回到原输入框确认内容未改动后重试",
                    "撤回后未确认一致" => "撤回后未确认一致，请检查原输入框后重试",
                    "" => "原稿已被继续编辑，保留当前内容",
                    _ => reason,
                };
                if (isPolishUndo)
                {
                    Trace("adopt", "undo_result", new
                    {
                        receipt_id = rid, source = entry.Source, ok = false, can_undo = retryable,
                        via_paste = entry.Change.ViaPaste, rich = entry.Change.Rich,
                        elapsed_ms = swUndo.ElapsedMilliseconds, reason, message = msg,
                        before_len = entry.Change.After.Length, after_len = entry.Change.Before.Length,
                    }, sessionId: entry.SessionId, opinionId: oid);
                }
                else
                {
                    Trace("adopt", "undo_result", new
                    {
                        receipt_id = rid, ok = false, can_undo = retryable,
                        via_paste = entry.Change.ViaPaste, rich = entry.Change.Rich,
                        elapsed_ms = swUndo.ElapsedMilliseconds, reason, message = msg,
                        before = entry.Change.After, after = entry.Change.Before,
                    }, sessionId: entry.SessionId, opinionId: oid);
                }
                EmitReceipt(rid, oid, "undo", false, retryable, msg, entry.SessionId);
            }
        });
    }

    private void EmitReceipt(
        string receiptId,
        string opinionId,
        string action,
        bool ok,
        bool canUndo,
        string message,
        string? sessionId = null,
        string? source = null,
        string? reason = null,
        string? clientReqId = null,
        string? revision = null,
        string? draftVersion = null,
        int? appendedStart = null,
        int? appendedLength = null)
    {
        string sid = sessionId ?? _activeSessionId ?? "";
        if (!_selfTest)
        {
            lock (_stderrLock)
            {
                try
                {
                    var fi = new FileInfo(_hostLogPath);
                    if (fi.Exists && fi.Length > 128 * 1024)
                        File.WriteAllText(_hostLogPath, "", Encoding.UTF8);
                    File.AppendAllText(_hostLogPath, $"[{DateTime.Now:yyyy-MM-dd HH:mm:ss}] session={sid} action={action} ok={ok} can_undo={canUndo} oid={opinionId} msg={message}{Environment.NewLine}", Encoding.UTF8);
                }
                catch { }
            }
        }
        var dict = new Dictionary<string, object?>
        {
            ["type"] = "receipt",
            ["session_id"] = sid,
            ["receipt_id"] = receiptId,
            ["opinion_id"] = opinionId,
            ["action"] = action,
            ["ok"] = ok,
            ["can_undo"] = canUndo,
            ["message"] = message,
        };
        if (!string.IsNullOrEmpty(source)) dict["source"] = source;
        if (!string.IsNullOrEmpty(reason)) dict["reason"] = reason;
        if (!string.IsNullOrEmpty(clientReqId)) dict["client_req_id"] = clientReqId;
        if (!string.IsNullOrEmpty(revision)) dict["revision"] = revision;
        if (!string.IsNullOrEmpty(draftVersion)) dict["draft_version"] = draftVersion;
        if (appendedStart.HasValue && appendedLength.HasValue)
            dict["appended_range"] = new { start = appendedStart.Value, length = appendedLength.Value };
        var json = JsonSerializer.Serialize(dict);
        _ws?.Broadcast(json);
        SendToCore(dict);
    }

    private bool IsOwnOrOverlayWindow(IntPtr hwnd)
    {
        if (hwnd == IntPtr.Zero) return false;
        if (hwnd == _overlay?.Handle) return true;
        GetWindowThreadProcessId(hwnd, out uint pid);
        if (pid != 0 && pid == (uint)Environment.ProcessId) return true;
        if (_overlay != null && _overlay.Handle != IntPtr.Zero && GetAncestor(hwnd, 3) == _overlay.Handle)
            return true;
        return false;
    }

    private static string ReadWindowTitleFallback(IntPtr hwnd)
    {
        if (hwnd == IntPtr.Zero) return "";
        var sb = new StringBuilder(256);
        int len = GetWindowText(hwnd, sb, sb.Capacity);
        if (len <= 0) return "";
        string title = sb.ToString().Trim();
        const string suffix = " - Antigravity";
        if (title.EndsWith(suffix, StringComparison.OrdinalIgnoreCase))
            title = title[..^suffix.Length].Trim();
        return title;
    }

    internal static bool IsDesktopShellClassName(string? className)
        => !string.IsNullOrEmpty(className) && (
            string.Equals(className, "Progman", StringComparison.OrdinalIgnoreCase)
            || string.Equals(className, "WorkerW", StringComparison.OrdinalIgnoreCase)
            || string.Equals(className, "Shell_TrayWnd", StringComparison.OrdinalIgnoreCase)
            || string.Equals(className, "Shell_SecondaryTrayWnd", StringComparison.OrdinalIgnoreCase)
            || string.Equals(className, "ForegroundStaging", StringComparison.OrdinalIgnoreCase));

    private static string ReadWindowClassName(IntPtr hwnd)
    {
        if (hwnd == IntPtr.Zero) return "";
        var sb = new StringBuilder(128);
        int len = GetClassName(hwnd, sb, sb.Capacity);
        return len > 0 ? sb.ToString() : "";
    }

    private static bool IsHostWindowPresent(IntPtr hwnd)
        => hwnd != IntPtr.Zero && IsWindow(hwnd) && IsWindowVisible(hwnd) && !IsIconic(hwnd);

    internal static bool ShouldKeepVisibleOnNonHostForeground(
        bool hostAliveAndVisible,
        bool isDesktopShellFg,
        bool cursorInOverlayContent,
        bool pinVisible)
        => hostAliveAndVisible && (isDesktopShellFg || cursorInOverlayContent || pinVisible);

    internal static bool ShouldKeepVisibleOnEmptyResolver(
        bool sameActiveTargetFg,
        bool hostAliveAndVisible,
        bool withinSameTargetGrace,
        bool isDesktopShellFg,
        bool cursorInOverlayContent,
        bool pinVisible)
        => hostAliveAndVisible && ((sameActiveTargetFg && withinSameTargetGrace) || isDesktopShellFg || cursorInOverlayContent || pinVisible);

    private void PollDesktop()
    {
        if (_overlay?.IsDragging == true) return;
        var fg = NativeBox.GetForegroundWindow();
        if (fg == IntPtr.Zero || IsOwnOrOverlayWindow(fg)) return;
        // Decouple window/session binding from composer count so split subagent panes or composer-less views never stall binding.
        var snap = NativeBox.InspectWindow(fg);
        if (snap == null)
        {
            bool hostAlive = IsHostWindowPresent(_activeTargetHwnd);
            bool sameTargetFg = fg == _activeTargetHwnd && _activeTargetHwnd != IntPtr.Zero;
            bool withinGrace = false;
            if (sameTargetFg && hostAlive)
            {
                _sameTargetEmptySinceUtc ??= DateTime.UtcNow;
                withinGrace = (DateTime.UtcNow - _sameTargetEmptySinceUtc.Value).TotalSeconds < SameTargetEmptyGraceSeconds;
            }
            else
            {
                _sameTargetEmptySinceUtc = null;
            }
            if (sameTargetFg && _overlay?.IsPanelVisible == true)
            {
                if (OverlayWindow.IsAltPhysicallyDown() || _overlay.IsCursorOverContentEnvelope())
                    return;
                if (hostAlive && withinGrace)
                {
                    // Same bound AGY/Codex window is still foreground; tolerate brief UIA misses without sticking forever.
                    return;
                }
            }
            bool isDesktopShell = IsDesktopShellClassName(ReadWindowClassName(fg));
            bool cursorInContent = _overlay?.IsPanelVisible == true
                && _overlay.IsCursorOverContentEnvelope();
            if (_overlay?.IsPanelVisible == true
                && ShouldKeepVisibleOnEmptyResolver(sameTargetFg, hostAlive, withinGrace, isDesktopShell, cursorInContent, _options.PinVisible))
                return;
            if (_lastBoundState)
            {
                _lastBoundState = false;
                _lastBoundPlatform = "";
                _lastBoundTitle = "";
                _lastBoundSessionId = "";
                Trace("binding", "window_lost", new { fg = fg.ToInt64() });
            }
            if (_lastImeState)
            {
                _lastImeState = false;
                Trace("binding", "ime_changed", new { ime_composing = false, reason = "window_lost" });
            }
            _overlay?.PushImeComposing(false);
            // Hide overlay while keeping core session bound and running in the background.
            _overlay?.SetPanelVisible(false);
            return;
        }
        _sameTargetEmptySinceUtc = null;
        var box = snap.Composer;
        bool targetChanged = snap.Window != _activeTargetHwnd;
        _activeTargetHwnd = snap.Window;
        _lastAnchor = box;
        if (snap.Window != _watchedHwnd)
        {
            _watchedHwnd = snap.Window;
            GetWindowThreadProcessId(snap.Window, out uint pid);
            if (pid != 0) _inputWatcher?.Watch(snap.Window, pid);
        }
        bool wasHidden = _overlay?.IsPanelVisible == false;
        _overlay?.SetPanelVisible(true);
        _overlay?.TrackTargetWindow(snap.Window);
        if (targetChanged || wasHidden)
            RequestBackdropSample();

        string profile = snap.Platform == "Codex" ? (WindowProfile.Resolve(snap.Window) ?? ".codex") : "";
        bool ime = NativeBox.IsImeComposing(snap.Window);
        string title = snap.Page ?? "";
        string sessionId = snap.SessionId ?? "";
        if (!string.IsNullOrEmpty(sessionId))
            _sessionHwnds[sessionId] = snap.Window;
        if (!_lastBoundState || targetChanged
            || !string.Equals(snap.Platform, _lastBoundPlatform, StringComparison.Ordinal)
            || !string.Equals(title, _lastBoundTitle, StringComparison.Ordinal)
            || !string.Equals(sessionId, _lastBoundSessionId, StringComparison.OrdinalIgnoreCase))
        {
            _lastBoundState = true;
            _lastBoundPlatform = snap.Platform;
            _lastBoundTitle = title;
            _lastBoundSessionId = sessionId;
            Trace("binding", "window_bound", new { hwnd = snap.Window.ToInt64(), platform = snap.Platform, title, session_id = sessionId, profile, has_composer = box != null });
        }
        if (ime != _lastImeState)
        {
            _lastImeState = ime;
            Trace("binding", "ime_changed", new { ime_composing = ime, platform = snap.Platform, hwnd = snap.Window.ToInt64() });
            _overlay?.PushImeComposing(ime);
        }
        SendSnapshotToCoreIfChanged(snap.Window, snap.Platform, title, sessionId, box?.Text ?? "", profile, ime);
    }

    private async Task RunSelfTestAsync()
    {
        var result = new System.Collections.Generic.Dictionary<string, object?>();
        int exitCode = 1;
        try
        {
            var ws = _ws!;
            var ov = _overlay!;
            var connectedTcs = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
            var regionsTcs = new TaskCompletionSource<int>(TaskCreationOptions.RunContinuationsAsynchronously);
            var placementTcs = new TaskCompletionSource<string>(TaskCreationOptions.RunContinuationsAsynchronously);
            ws.ClientConnected += () => connectedTcs.TrySetResult(true);
            ov.RegionsReported += count => { if (count > 0) regionsTcs.TrySetResult(count); };
            ov.PlacementPushed += mode => placementTcs.TrySetResult(mode);

            var wsOk = await WaitAsync(connectedTcs.Task, TimeSpan.FromSeconds(20));
            var regions1 = await WaitAsync(regionsTcs.Task, TimeSpan.FromSeconds(20)) ? regionsTcs.Task.Result : 0;
            var placement1Ok = await WaitAsync(placementTcs.Task, TimeSpan.FromSeconds(10));
            var placement1 = placement1Ok ? placementTcs.Task.Result : "";
            var token1 = ws.CurrentToken;
            // Wait briefly for core initial state push
            var sw = Stopwatch.StartNew();
            while (Volatile.Read(ref _coreStateCount) == 0 && sw.Elapsed < TimeSpan.FromSeconds(10))
                await Task.Delay(100);
            bool coreStateOk = Volatile.Read(ref _coreStateCount) > 0;

            // Verify pure free-window initial placement & off-screen clamp geometry
            var waPrimary = new OverlayWindow.NativeRect { Left = 0, Top = 0, Right = 1920, Bottom = 1040 };
            var waSecondary = new OverlayWindow.NativeRect { Left = 1920, Top = 0, Right = 3840, Bottom = 1040 };
            var singleMon = new[] { waPrimary };
            var dualMon = new[] { waPrimary, waSecondary };
            var pRight = OverlayWindow.ComputeInitialPosition(new OverlayWindow.NativeRect { Left = 100, Top = 50, Right = 1200, Bottom = 950 }, waPrimary, singleMon, 1.0, 1.0);
            var pLeft = OverlayWindow.ComputeInitialPosition(new OverlayWindow.NativeRect { Left = 600, Top = 50, Right = 1700, Bottom = 950 }, waPrimary, singleMon, 1.0, 1.0);
            var pDualFull = OverlayWindow.ComputeInitialPosition(new OverlayWindow.NativeRect { Left = 1920, Top = 0, Right = 3840, Bottom = 1040 }, waSecondary, dualMon, 1.0, 1.0);
            var pSingleFull = OverlayWindow.ComputeInitialPosition(new OverlayWindow.NativeRect { Left = 0, Top = 0, Right = 1920, Bottom = 1040 }, waPrimary, singleMon, 1.0, 1.0);
            var pClampKeep = OverlayWindow.ClampFreePosition(300, 200, 400, 680, dualMon);
            var pClampRescue = OverlayWindow.ClampFreePosition(5000, 300, 400, 680, singleMon);
            bool placementMathOk =
                pRight.Mode == "free" && pRight.X >= 1200 && pRight.X + pRight.Width <= waPrimary.Right &&
                pLeft.Mode == "free" && pLeft.X + pLeft.Width <= 600 && pLeft.X >= waPrimary.Left &&
                pDualFull.Mode == "free" && pDualFull.X >= waSecondary.Left && pDualFull.X + pDualFull.Width <= waSecondary.Right &&
                pSingleFull.Mode == "free" && pSingleFull.Width == 400 && pSingleFull.X + pSingleFull.Width <= waPrimary.Right &&
                pClampKeep.X == 300 && pClampKeep.Y == 200 && pClampKeep.Width == 400 && pClampKeep.Height == 680 &&
                pClampRescue.X >= waPrimary.Left && pClampRescue.X + pClampRescue.Width <= waPrimary.Right &&
                pClampRescue.Y >= waPrimary.Top && pClampRescue.Y + pClampRescue.Height <= waPrimary.Bottom;

            // Verify JS host bridge exposes all slimmed v3 APIs (drag/reset/size/readingHeight/focusSession)
            var apiCheckJs = "Boolean(window.SecondLookHost && ['startDrag','resetPosition','setSize','requestReadingHeight','focusSession'].every(k => typeof window.SecondLookHost[k] === 'function'))";
            var dragApiTask = ov.EvalScriptAsync(apiCheckJs);
            string dragApiCheck = await WaitAsync(dragApiTask, TimeSpan.FromSeconds(5)) ? dragApiTask.Result : "false";
            bool hostV3ApisOk = string.Equals(dragApiCheck.Trim(), "true", StringComparison.OrdinalIgnoreCase);

            // Verify temporary downward-only reading height bridge (no persistence, top/width locked, <=0 restores baseline)
            bool rhMathOk =
                OverlayWindow.ComputeReadingHeight(300, 100, 1000, 720, 1.0) == 720
                && OverlayWindow.ComputeReadingHeight(300, 100, 1000, 1500, 1.0) == 900
                && OverlayWindow.ComputeReadingHeight(450, 100, 1200, 600, 1.5) == 900
                && OverlayWindow.ComputeReadingHeight(500, 100, 1000, 320, 1.0) == 500
                && OverlayWindow.ComputeReadingHeight(500, 100, 1000, 0, 1.0) == 500
                && OverlayWindow.ComputeReadingHeight(500, 100, 1000, -10, 1.0) == 500
                && OverlayWindow.ComputeReadingHeight(500, 100, 1000, double.NaN, 1.0) == 500;
            int rhCommitted = 0;
            Action<int, int, int, int> rhCommitHandler = (_, _, _, _) => rhCommitted++;
            ov.BoundsCommitted += rhCommitHandler;
            bool rhBridgeOk = false;
            try
            {
                if (ov.TryGetWindowRect(out var beforeRc))
                {
                    int beforeW = beforeRc.Right - beforeRc.Left;
                    int beforeH = beforeRc.Bottom - beforeRc.Top;
                    var growTask = ov.EvalScriptAsync("window.SecondLookHost.requestReadingHeight(900); true;");
                    _ = await WaitAsync(growTask, TimeSpan.FromSeconds(5));
                    await Task.Delay(120);
                    bool gotAfter = ov.TryGetWindowRect(out var afterRc);
                    bool growOk = gotAfter
                        && afterRc.Left == beforeRc.Left
                        && afterRc.Top == beforeRc.Top
                        && (afterRc.Right - afterRc.Left) == beforeW
                        && (afterRc.Bottom - afterRc.Top) >= beforeH
                        && rhCommitted == 0;
                    var restoreTask = ov.EvalScriptAsync("window.SecondLookHost.requestReadingHeight(0); true;");
                    _ = await WaitAsync(restoreTask, TimeSpan.FromSeconds(5));
                    await Task.Delay(120);
                    bool gotRestored = ov.TryGetWindowRect(out var restoredRc);
                    bool restoreOk = gotRestored
                        && restoredRc.Left == beforeRc.Left
                        && restoredRc.Top == beforeRc.Top
                        && (restoredRc.Right - restoredRc.Left) == beforeW
                        && (restoredRc.Bottom - restoredRc.Top) == beforeH
                        && ov.ReadingBaseHeightPx == null
                        && rhCommitted == 0;
                    rhBridgeOk = growOk && restoreOk;
                }
            }
            finally
            {
                ov.BoundsCommitted -= rhCommitHandler;
            }
            bool readingHeightOk = rhMathOk && rhBridgeOk;

            // Verify drag bridge contract (startDrag exposed; synthetic non-Alt pointerdown probe stays non-dragging with 0 JS errors)
            var dragFnTask = ov.EvalScriptAsync("typeof window.SecondLookHost?.startDrag === 'function'");
            string dragFnRes = await WaitAsync(dragFnTask, TimeSpan.FromSeconds(5)) ? dragFnTask.Result : "false";
            var probeTask = ov.EvalScriptAsync("(() => { window.dispatchEvent(new PointerEvent('pointerdown', { button: 0, altKey: false, bubbles: true })); return true; })()");
            _ = await WaitAsync(probeTask, TimeSpan.FromSeconds(5));
            await Task.Delay(100);
            bool dragBridgeOk = string.Equals(dragFnRes.Trim(), "true", StringComparison.OrdinalIgnoreCase)
                && !ov.IsDragging
                && _jsErrors.IsEmpty;

            var envRects = new[]
            {
                new OverlayWindow.NativeRect { Left = 10, Top = 10, Right = 390, Bottom = 120 },
                new OverlayWindow.NativeRect { Left = 12, Top = 130, Right = 388, Bottom = 260 },
            };
            bool envOk = OverlayWindow.TryComputeContentEnvelope(envRects, 400, 680, 12, out var envOut)
                && envOut.Left == 0 && envOut.Top == 0 && envOut.Right == 400 && envOut.Bottom == 272;
            var hostCanvas = new OverlayWindow.NativeRect { Left = 0, Top = 0, Right = 1200, Bottom = 900 };
            bool outsideOk =
                !OverlayWindow.IsOutsideTargetCanvas(new OverlayWindow.NativeRect { Left = 700, Top = 50, Right = 1100, Bottom = 320 }, hostCanvas)
                && OverlayWindow.IsOutsideTargetCanvas(new OverlayWindow.NativeRect { Left = 1000, Top = 50, Right = 1400, Bottom = 320 }, hostCanvas)
                && OverlayWindow.IsOutsideTargetCanvas(new OverlayWindow.NativeRect { Left = 1250, Top = 50, Right = 1650, Bottom = 320 }, hostCanvas);
            bool surfaceModeOk =
                OverlayWindow.ResolveSurfaceMode(panelVisible: true, isDragging: false, altDown: false, cursorInEnvelope: true, outsideHostCanvas: false) == 0
                && OverlayWindow.ResolveSurfaceMode(panelVisible: true, isDragging: false, altDown: false, cursorInEnvelope: false, outsideHostCanvas: true) == 0
                && OverlayWindow.ResolveSurfaceMode(panelVisible: true, isDragging: false, altDown: false, cursorInEnvelope: true, outsideHostCanvas: true) == 1
                && OverlayWindow.ResolveSurfaceMode(panelVisible: true, isDragging: false, altDown: true, cursorInEnvelope: true, outsideHostCanvas: false) == 1
                && OverlayWindow.ResolveSurfaceMode(panelVisible: true, isDragging: true, altDown: false, cursorInEnvelope: false, outsideHostCanvas: false) == 2
                && OverlayWindow.ResolveSurfaceMode(panelVisible: false, isDragging: false, altDown: true, cursorInEnvelope: true, outsideHostCanvas: true) == 0;
            bool dragVisibilityLogicOk =
                envOk && outsideOk && surfaceModeOk
                && IsDesktopShellClassName("Progman")
                && IsDesktopShellClassName("WorkerW")
                && IsDesktopShellClassName("Shell_TrayWnd")
                && IsDesktopShellClassName("Shell_SecondaryTrayWnd")
                && IsDesktopShellClassName("ForegroundStaging")
                && !IsDesktopShellClassName("Chrome_WidgetWin_1")
                && !IsDesktopShellClassName("Notepad")
                && ShouldKeepVisibleOnNonHostForeground(hostAliveAndVisible: true, isDesktopShellFg: true, cursorInOverlayContent: false, pinVisible: false)
                && !ShouldKeepVisibleOnNonHostForeground(hostAliveAndVisible: false, isDesktopShellFg: true, cursorInOverlayContent: false, pinVisible: false)
                && !ShouldKeepVisibleOnNonHostForeground(hostAliveAndVisible: true, isDesktopShellFg: false, cursorInOverlayContent: false, pinVisible: false)
                && ShouldKeepVisibleOnNonHostForeground(hostAliveAndVisible: true, isDesktopShellFg: false, cursorInOverlayContent: true, pinVisible: false)
                && ShouldKeepVisibleOnNonHostForeground(hostAliveAndVisible: true, isDesktopShellFg: false, cursorInOverlayContent: false, pinVisible: true)
                && !ShouldKeepVisibleOnNonHostForeground(hostAliveAndVisible: false, isDesktopShellFg: false, cursorInOverlayContent: false, pinVisible: true)
                && ShouldKeepVisibleOnEmptyResolver(sameActiveTargetFg: true, hostAliveAndVisible: true, withinSameTargetGrace: true, isDesktopShellFg: false, cursorInOverlayContent: false, pinVisible: false)
                && !ShouldKeepVisibleOnEmptyResolver(sameActiveTargetFg: true, hostAliveAndVisible: true, withinSameTargetGrace: false, isDesktopShellFg: false, cursorInOverlayContent: false, pinVisible: false)
                && !ShouldKeepVisibleOnEmptyResolver(sameActiveTargetFg: true, hostAliveAndVisible: false, withinSameTargetGrace: true, isDesktopShellFg: false, cursorInOverlayContent: false, pinVisible: false);

            // Verify DesktopSense presence math (target direction vector + off-window pointer proximity)
            var ovRect = new OverlayWindow.NativeRect { Left = 1200, Top = 100, Right = 1600, Bottom = 780 };
            var tgRect = new OverlayWindow.NativeRect { Left = 100, Top = 100, Right = 1100, Bottom = 900 };
            var nearSnap = DesktopSense.ComputePresence(ovRect, tgRect, new OverlayWindow.NativePoint { X = 1150, Y = 300 }, 1.0, 1.0);
            var farSnap = DesktopSense.ComputePresence(ovRect, tgRect, new OverlayWindow.NativePoint { X = 500, Y = 300 }, 1.0, 1.0);
            bool presenceMathOk =
                nearSnap.TargetSide == "left" && nearSnap.DirX < -0.9 && nearSnap.PointerNear && Math.Abs(nearSnap.PointerDistCss - 50.0) < 0.1
                && !farSnap.PointerNear && farSnap.PointerDistCss > 220.0;

            // Verify DesktopSense backdrop sampling math, exclusion masking, hysteresis, and live GDI capture
            const int bw = 140, bh = 140, bStride = bw * 4;
            var capRect = new OverlayWindow.NativeRect { Left = 0, Top = 0, Right = bw, Bottom = bh };
            var ovSampleRect = new OverlayWindow.NativeRect { Left = 10, Top = 10, Right = 130, Bottom = 130 };
            var darkBuf = new byte[bStride * bh];
            var lightBuf = new byte[bStride * bh];
            for (int y = 0; y < bh; y++)
            {
                for (int x = 0; x < bw; x++)
                {
                    int off = y * bStride + x * 4;
                    bool inWhite = x >= 30 && x < 110 && y >= 30 && y < 110;
                    darkBuf[off] = inWhite ? (byte)255 : (byte)28;
                    darkBuf[off + 1] = inWhite ? (byte)255 : (byte)22;
                    darkBuf[off + 2] = inWhite ? (byte)255 : (byte)20;
                    darkBuf[off + 3] = 255;
                    lightBuf[off] = 250;
                    lightBuf[off + 1] = 246;
                    lightBuf[off + 2] = 245;
                    lightBuf[off + 3] = 255;
                }
            }
            var exclWhite = new[] { new OverlayWindow.NativeRect { Left = 30, Top = 30, Right = 110, Bottom = 110 } };
            bool bdDarkOk = DesktopSense.ComputeBackdropFromBgra(darkBuf, bw, bh, bStride, capRect, ovSampleRect, exclWhite, null, out var bdDark)
                && bdDark.BgLuma < 0.20 && bdDark.TargetTheme == "dark";
            bool bdLightOk = DesktopSense.ComputeBackdropFromBgra(lightBuf, bw, bh, bStride, capRect, ovSampleRect, null, null, out var bdLight)
                && bdLight.BgLuma > 0.90 && bdLight.TargetTheme == "light";
            bool bdHystOk =
                DesktopSense.ClassifyTheme(0.50, "dark") == "dark"
                && DesktopSense.ClassifyTheme(0.57, "dark") == "light"
                && DesktopSense.ClassifyTheme(0.50, "light") == "light"
                && DesktopSense.ClassifyTheme(0.43, "light") == "dark";
            bool bdLiveOk = DesktopSense.TrySampleBackdrop(ovSampleRect, null, null, out var liveSnap)
                && liveSnap.BgLuma >= 0.0 && liveSnap.BgLuma <= 1.0
                && (liveSnap.TargetTheme == "dark" || liveSnap.TargetTheme == "light");
            bool backdropMathOk = bdDarkOk && bdLightOk && bdHystOk && bdLiveOk;

            // Verify live UI reacts to host backdrop target_theme push
            bool backdropLiveToneOk = true;
            if (_selfTestTempUiDir == null)
            {
                await Dispatcher.InvokeAsync(() => ov.PushBackdrop(new DesktopSense.BackdropSnapshot(0.12, "dark"), force: true));
                await Task.Delay(150);
                var tDark = await ov.EvalScriptAsync("document.body?.dataset?.tone || ''");
                await Dispatcher.InvokeAsync(() => ov.PushBackdrop(new DesktopSense.BackdropSnapshot(0.92, "light"), force: true));
                await Task.Delay(150);
                var tLight = await ov.EvalScriptAsync("document.body?.dataset?.tone || ''");
                backdropLiveToneOk = tDark.Trim() == "\"dark\"" && tLight.Trim() == "\"light\"";
            }

            // Set quiet=true in core before reload and confirm core state survives UI reload.
            int quietStatesBefore = 0;
            using (var prepClient = new ClientWebSocket())
            {
                prepClient.Options.SetRequestHeader("Origin", "https://secondlook.ui");
                await prepClient.ConnectAsync(new Uri($"ws://127.0.0.1:{ws.Port}/?token={token1}"), CancellationToken.None);
                var qbuf = new byte[16 * 1024];
                await prepClient.ReceiveAsync(qbuf, CancellationToken.None);
                var qmsg = Encoding.UTF8.GetBytes("{\"type\":\"control\",\"quiet\":true}");
                await prepClient.SendAsync(qmsg, WebSocketMessageType.Text, true, CancellationToken.None);
                var qsw = Stopwatch.StartNew();
                while (qsw.Elapsed < TimeSpan.FromSeconds(5))
                {
                    if (_latestStateJson.Contains("\"quiet\":true", StringComparison.OrdinalIgnoreCase)
                        || _latestStateJson.Contains("\"quiet\": true", StringComparison.OrdinalIgnoreCase))
                    {
                        quietStatesBefore = 1;
                        break;
                    }
                    await Task.Delay(50);
                }
                await prepClient.CloseAsync(WebSocketCloseStatus.NormalClosure, "prep", CancellationToken.None);
            }

            // Test same-URL location.reload() rotates token and reconnects cleanly
            var tok2Tcs = new TaskCompletionSource<string>(TaskCreationOptions.RunContinuationsAsynchronously);
            var reconnTcs = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
            var regions2Tcs = new TaskCompletionSource<int>(TaskCreationOptions.RunContinuationsAsynchronously);
            var placement2Tcs = new TaskCompletionSource<string>(TaskCreationOptions.RunContinuationsAsynchronously);
            void OnTok(string t) { if (t != token1) tok2Tcs.TrySetResult(t); }
            void OnConn() => reconnTcs.TrySetResult(true);
            void OnReg(int c) { if (c > 0) regions2Tcs.TrySetResult(c); }
            void OnPl(string m) => placement2Tcs.TrySetResult(m);
            ws.TokenIssued += OnTok;
            ws.ClientConnected += OnConn;
            ov.RegionsReported += OnReg;
            ov.PlacementPushed += OnPl;
            await Dispatcher.InvokeAsync(() => ov.EvalScriptAsync("location.reload()"));
            var rotOk = await WaitAsync(tok2Tcs.Task, TimeSpan.FromSeconds(15));
            var token2 = rotOk ? tok2Tcs.Task.Result : ws.CurrentToken;
            var reconnOk = await WaitAsync(reconnTcs.Task, TimeSpan.FromSeconds(15));
            var reg2Ok = await WaitAsync(regions2Tcs.Task, TimeSpan.FromSeconds(15));
            var placement2Ok = await WaitAsync(placement2Tcs.Task, TimeSpan.FromSeconds(10));
            var regions2 = reg2Ok ? regions2Tcs.Task.Result : 0;
            ws.TokenIssued -= OnTok;
            ws.ClientConnected -= OnConn;
            ov.RegionsReported -= OnReg;
            ov.PlacementPushed -= OnPl;

            // Test 403 on bad token & bad origin
            bool badToken403 = await CheckWsStatus403Async($"ws://127.0.0.1:{ws.Port}/?token={new string('0', 64)}", "https://secondlook.ui");
            bool badOrigin403 = await CheckWsStatus403Async($"ws://127.0.0.1:{ws.Port}/?token={token2}", "https://evil.example");

            // Test 350 KB text message arrives intact & core quiet state persisted across reload
            var largeTcs = new TaskCompletionSource<int>(TaskCreationOptions.RunContinuationsAsynchronously);
            string marker = "__END_350KB__";
            _rawMessageSpy = m => { if (m.Contains(marker, StringComparison.Ordinal)) largeTcs.TrySetResult(Encoding.UTF8.GetByteCount(m)); };
            int receivedBytes = 0;
            bool statePreservedAfterReload = false;
            bool receiptSessionIdOk = false;
            string receiptSample = "";
            bool v2ModelConfigOk = false;
            bool taskRouteConfigOk = false;
            using (var client = new ClientWebSocket())
            {
                client.Options.SetRequestHeader("Origin", "https://secondlook.ui");
                await client.ConnectAsync(new Uri($"ws://127.0.0.1:{ws.Port}/?token={token2}"), CancellationToken.None);
                // Receive initial state frame and verify core kept quiet=true across UI reload
                var tmp = new byte[16 * 1024];
                var initRes = await client.ReceiveAsync(tmp, CancellationToken.None);
                var initText = Encoding.UTF8.GetString(tmp, 0, initRes.Count);
                statePreservedAfterReload = quietStatesBefore == 1
                    && (initText.Contains("\"quiet\":true", StringComparison.OrdinalIgnoreCase)
                        || initText.Contains("\"quiet\": true", StringComparison.OrdinalIgnoreCase));
                try
                {
                    using var stDoc = JsonDocument.Parse(initText);
                    if (stDoc.RootElement.TryGetProperty("status", out var stEl)
                        && stEl.TryGetProperty("model_config", out var mcEl)
                        && stEl.TryGetProperty("model_catalog", out var catEl)
                        && mcEl.TryGetProperty("agy_model", out var mcAm) && mcAm.GetString() == "follow"
                        && mcEl.TryGetProperty("agy_effort", out var mcAe) && mcAe.GetString() == "follow"
                        && mcEl.TryGetProperty("codex_model", out var mcCm) && mcCm.GetString() == "follow"
                        && mcEl.TryGetProperty("codex_effort", out var mcCe) && mcCe.GetString() == "follow"
                        && mcEl.TryGetProperty("task_routes", out var trEl) && trEl.ValueKind == JsonValueKind.Object
                        && trEl.TryGetProperty("AGY", out var trAgy) && trAgy.ValueKind == JsonValueKind.Object
                        && trAgy.TryGetProperty("realtime", out _) && trAgy.TryGetProperty("handin", out _)
                        && trAgy.TryGetProperty("draft", out _) && trAgy.TryGetProperty("polish", out _) && trAgy.TryGetProperty("consult", out _)
                        && trEl.TryGetProperty("Codex", out var trCdx) && trCdx.ValueKind == JsonValueKind.Object
                        && trCdx.TryGetProperty("realtime", out _) && trCdx.TryGetProperty("handin", out _)
                        && trCdx.TryGetProperty("draft", out _) && trCdx.TryGetProperty("polish", out _) && trCdx.TryGetProperty("consult", out _)
                        && mcEl.TryGetProperty("effective_routes", out var erEl) && erEl.ValueKind == JsonValueKind.Object
                        && catEl.TryGetProperty("AGY", out var agyCat) && agyCat.ValueKind == JsonValueKind.Array
                        && catEl.TryGetProperty("Codex", out var cdxCat) && cdxCat.ValueKind == JsonValueKind.Array)
                    {
                        var defaultOpt = new V2Options { PlatformTaskRoutes = CreateDefaultPlatformTaskRoutes() };
                        var rtJson = JsonSerializer.Serialize(defaultOpt);
                        v2ModelConfigOk = rtJson.Contains("\"AgyModel\":\"follow\"", StringComparison.Ordinal)
                            && rtJson.Contains("\"AgyEffort\":\"follow\"", StringComparison.Ordinal)
                            && rtJson.Contains("\"CodexModel\":\"follow\"", StringComparison.Ordinal)
                            && rtJson.Contains("\"CodexEffort\":\"follow\"", StringComparison.Ordinal)
                            && rtJson.Contains("\"PlatformTaskRoutes\":", StringComparison.Ordinal);
                        var testCat = ReadCombinedModelCatalog();
                        var testCustomApis = new List<CustomApiOption>
                        {
                            new()
                            {
                                Id = "probe-api",
                                Name = "DeepSeek",
                                BaseUrl = "https://api.deepseek.com/v1",
                                ApiKey = "",
                                Models = "deepseek-chat",
                                FetchedModels = new List<string> { "deepseek-reasoner" },
                            },
                        };
                        await Dispatcher.InvokeAsync(() =>
                        {
                            var probeWin = new TaskRouteWindow(CreateDefaultPlatformTaskRoutes(), testCustomApis, testCat, (_, _) => { });
                            var collected = probeWin.CollectRoutes();
                            var collectedApis = probeWin.CollectCustomApis();
                            var parsed = collectedApis.Count == 1 ? collectedApis[0].ParsedModels() : new List<string>();
                            taskRouteConfigOk = collected.Count == 2
                                && collected.TryGetValue("AGY", out var cAgy) && cAgy.Count == 5
                                && collected.TryGetValue("Codex", out var cCdx) && cCdx.Count == 5
                                && collectedApis.Count == 1
                                && collectedApis[0].Id == "probe-api"
                                && parsed.Contains("deepseek-chat")
                                && parsed.Contains("deepseek-reasoner");
                            probeWin.Close();
                        });
                    }
                }
                catch { v2ModelConfigOk = false; }
                var pad = new string('x', 350 * 1024);
                var payload = Encoding.UTF8.GetBytes($"{{\"type\":\"selftest_ping\",\"pad\":\"{pad}{marker}\"}}");
                await client.SendAsync(payload, WebSocketMessageType.Text, true, CancellationToken.None);
                if (await WaitAsync(largeTcs.Task, TimeSpan.FromSeconds(10)))
                    receivedBytes = largeTcs.Task.Result;

                // Trigger receipt contract check confirming session_id is emitted over active WS channel
                using var ms = new MemoryStream();
                EmitReceipt("selftest-rcpt", "selftest-op", "undo", false, false, "未找到可撤回快照", "selftest-sid");
                using var rcptCts = new CancellationTokenSource(TimeSpan.FromSeconds(5));
                while (!rcptCts.IsCancellationRequested && client.State == WebSocketState.Open)
                {
                    ms.SetLength(0);
                    WebSocketReceiveResult r;
                    do
                    {
                        r = await client.ReceiveAsync(tmp, rcptCts.Token);
                        if (r.MessageType == WebSocketMessageType.Close) break;
                        ms.Write(tmp, 0, r.Count);
                    } while (!r.EndOfMessage);
                    if (r.MessageType != WebSocketMessageType.Text || ms.Length == 0) continue;
                    var msg = Encoding.UTF8.GetString(ms.GetBuffer(), 0, (int)ms.Length);
                    if (!msg.Contains("\"selftest-rcpt\"", StringComparison.Ordinal)) continue;
                    receiptSample = msg;
                    using var rcDoc = JsonDocument.Parse(msg);
                    var rcRoot = rcDoc.RootElement;
                    receiptSessionIdOk =
                        rcRoot.TryGetProperty("type", out var rt) && rt.GetString() == "receipt"
                        && rcRoot.TryGetProperty("session_id", out var rSid) && rSid.GetString() == "selftest-sid"
                        && rcRoot.TryGetProperty("receipt_id", out var rRid) && rRid.GetString() == "selftest-rcpt"
                        && rcRoot.TryGetProperty("opinion_id", out var rOid) && rOid.GetString() == "selftest-op"
                        && rcRoot.TryGetProperty("action", out var rAct) && rAct.GetString() == "undo"
                        && rcRoot.TryGetProperty("ok", out var rOk) && rOk.ValueKind == JsonValueKind.False
                        && rcRoot.TryGetProperty("can_undo", out var rCanUndo) && rCanUndo.ValueKind == JsonValueKind.False
                        && rcRoot.TryGetProperty("message", out var rMsg) && rMsg.ValueKind == JsonValueKind.String;
                    break;
                }

                await client.CloseAsync(WebSocketCloseStatus.NormalClosure, "done", CancellationToken.None);
            }
            _rawMessageSpy = null;
            bool largeOk = receivedBytes > 350 * 1024;

            // In-memory DraftEdit / EditProof safety assertions (zero desktop focus theft)
            int editPoll = 0;
            int clipWrites = 0, clipCallbacks = 0;
            bool clipNormalOk = DraftBridge.WriteClipboardForPaste(
                () => { clipWrites++; return true; },
                () => clipCallbacks++,
                () => 42u,
                CancellationToken.None,
                out uint clipSeq) && clipWrites == 1 && clipCallbacks == 1 && clipSeq == 42u;
            int cancelWrites = 0, cancelCallbacks = 0;
            using var canceledCts = new CancellationTokenSource();
            canceledCts.Cancel();
            bool clipCancelOk = !DraftBridge.WriteClipboardForPaste(
                () => { cancelWrites++; return true; },
                () => cancelCallbacks++,
                () => 99u,
                canceledCts.Token,
                out uint cancelSeq) && cancelWrites == 0 && cancelCallbacks == 0 && cancelSeq == 0u;
            bool draftBridgePolicyOk = clipNormalOk && clipCancelOk;
            bool draftProofOk =
                draftBridgePolicyOk
                && DraftEdit.Same("a\r\nb", "a\nb")
                && DraftEdit.Add("原稿", "补充") == "原稿\n补充"
                && DraftEdit.Inline("那就先把超时改成 10 秒，", "同时确认幂等键。") == "那就先把超时改成 10 秒，同时确认幂等键。"
                && EditProof.Confirm("原稿", "原稿\n补充", () => (++editPoll) >= 1 ? "原稿\n补充" : "原稿", CancellationToken.None, _ => { })
                && !EditProof.Confirm("原稿", "原稿\n补充", () => "已被用户改写", CancellationToken.None, _ => { });

            bool placeholderEmptyOk =
                NativeBox.SelectComposerText("Message input", "", "Message input") == ""
                && NativeBox.SelectComposerText("Message input", "Message input", "Message input") == "Message input"
                && NativeBox.SelectComposerText("\uFFFC", "", "Message input") == "\uFFFC";

            bool imeGuardOk =
                !NativeBox.IsImeCandidateWindow("TextInputHost", "Windows.UI.Core.CoreWindow", "Windows 输入体验", visible: true, cloaked: 2, width: 1920, height: 1080)
                && NativeBox.IsImeCandidateWindow("TextInputHost", "Windows.UI.Core.CoreWindow", "Windows 输入体验", visible: true, cloaked: 0, width: 320, height: 48)
                && !NativeBox.IsImeCandidateWindow("explorer", "CiceroUIWndFrame", "TF_FloatingLangBar_WndTitle", visible: true, cloaked: 0, width: 46, height: 22)
                && !NativeBox.IsImeCandidateWindow("TextInputHost", "Windows.UI.Core.CoreWindow", "Windows 剪贴板", visible: true, cloaked: 0, width: 320, height: 400)
                && !NativeBox.IsImeCandidateWindow("TextInputHost", "Windows.UI.Core.CoreWindow", "Emoji", visible: true, cloaked: 0, width: 320, height: 400)
                && !NativeBox.IsImeCandidateWindow("SogouIme", "SoPY_Status", "Status", visible: true, cloaked: 0, width: 180, height: 32)
                && !NativeBox.IsImeCandidateWindow("TextInputHost", "Tooltip", "", visible: true, cloaked: 0, width: 120, height: 24)
                && NativeBox.IsImeCandidateWindow("SogouIme", "SoPY_Comp", "", visible: true, cloaked: 0, width: 220, height: 32)
                && !NativeBox.IsImeComposing(IntPtr.Zero);
            int imeErrBefore = _jsErrors.Count;
            await Dispatcher.InvokeAsync(() =>
            {
                ov.PushImeComposing(true);
                ov.PushImeComposing(false);
            });
            await Task.Delay(120);
            imeGuardOk = imeGuardOk && _jsErrors.Count == imeErrBefore;

            bool m0ControlNoWriteOk = !ShouldSaveOptionsOnControl(false) && ShouldSaveOptionsOnControl(true);
            result["control_no_write_ok"] = m0ControlNoWriteOk;

            // Multi-composer binding and AGY Document URL/title fallback assertions
            var mainBox = new ComposerBounds(100, 900, 760, 950);
            var subBox = new ComposerBounds(840, 900, 1500, 950);
            var subBox2 = new ComposerBounds(1560, 900, 2100, 950);
            var inlineEditBox = new ComposerBounds(108, 420, 752, 490);
            bool multiComposerPickOk =
                NativeBox.SelectPrimaryComposerIndex(Array.Empty<ComposerBounds>()) == -1
                && NativeBox.SelectPrimaryComposerIndex(new[] { mainBox }) == 0
                && NativeBox.SelectPrimaryComposerIndex(new[] { mainBox, subBox }) == 0
                && NativeBox.SelectPrimaryComposerIndex(new[] { subBox, mainBox }) == 1
                && NativeBox.SelectPrimaryComposerIndex(new[] { subBox2, subBox, mainBox }) == 2
                && NativeBox.SelectPrimaryComposerIndex(new[] { inlineEditBox, mainBox }) == 1
                && NativeBox.SelectPrimaryComposerIndex(new[] { subBox, inlineEditBox, mainBox }) == 2;
            bool agyDocTitleOk =
                NativeBox.ParseAgyConversationIdFromUrl("http://127.0.0.1:2575/c/960d4e97-90c3-428f-a60f-b2f689022898?tab=1") == "960d4e97-90c3-428f-a60f-b2f689022898"
                && NativeBox.ParseAgyConversationIdFromUrl("http://127.0.0.1:2575/c/rc~3816e671-76ad-483f-b016-b9e86028b78e-v2~0b61eae3-f8b5-465f-b6d0-d49668ff8493") == null
                && NativeBox.CleanAgyDocumentTitle("AI QA 武器库与游戏体验层代跑探索 - Standalone - Antigravity", "http://127.0.0.1:2575/c/rc~host~0b61eae3-f8b5-465f-b6d0-d49668ff8493") == "AI QA 武器库与游戏体验层代跑探索"
                && NativeBox.CleanAgyDocumentTitle("本地会话 - Standalone - Antigravity", "http://127.0.0.1:2575/c/960d4e97-90c3-428f-a60f-b2f689022898") == "本地会话 - Standalone"
                && NativeBox.CleanAgyDocumentTitle("子Agent卡死反向排查 - Antigravity", "http://127.0.0.1:2575/c/960d4e97-90c3-428f-a60f-b2f689022898") == "子Agent卡死反向排查";
            bool multiComposerBindingOk = multiComposerPickOk && agyDocTitleOk;
            result["multi_composer_binding_ok"] = multiComposerBindingOk;

            string shimScript = OverlayWindow.HostBridgeShimScript;
            bool jsErrSanitizeOk =
                !shimScript.Contains("<redacted>", StringComparison.OrdinalIgnoreCase)
                && !shimScript.Contains("cleanText", StringComparison.Ordinal)
                && !shimScript.Contains("cleanFile", StringComparison.Ordinal);
            result["js_error_sanitized_ok"] = jsErrSanitizeOk;
            var hostFixesDict = RunHostFixesChecks();
            bool hostFixesOk = hostFixesDict.TryGetValue("all_ok", out var hfOk) && hfOk is true;
            result["host_fixes_ok"] = hostFixesOk;

            var jsErrList = _jsErrors.ToArray();
            bool migratedExists = File.Exists(_optionsV2Path);
            result["ws_connected"] = wsOk;
            result["core_state_received"] = coreStateOk;
            result["regions_reported"] = regions1;
            result["regions_after_reload"] = regions2;
            result["reload_rotated_token"] = rotOk && token1 != token2 && token2.Length == 64;
            result["reconnected_after_reload"] = reconnOk && reg2Ok;
            result["token1_len"] = token1.Length;
            result["token2_len"] = token2.Length;
            result["bad_token_403"] = badToken403;
            result["bad_origin_403"] = badOrigin403;
            result["large_msg_350kb_bytes"] = receivedBytes;
            result["large_msg_350kb_ok"] = largeOk;
            result["options_migrated_isolated"] = migratedExists;
            result["placement_initial"] = placement1;
            result["placement_pushed_after_reload"] = placement2Ok;
            result["placement_math_ok"] = placementMathOk;
            result["host_drag_api_ok"] = hostV3ApisOk;
            result["drag_bridge_ok"] = dragBridgeOk;
            bool hitSurfaceReadyOk = ov.HasHitTestableBackdrop;
            result["hit_surface_ready_ok"] = hitSurfaceReadyOk;
            result["drag_visibility_logic_ok"] = dragVisibilityLogicOk;
            result["host_v3_apis_ok"] = hostV3ApisOk;
            result["reading_height_ok"] = readingHeightOk;
            result["reading_height_detail"] = new { math_ok = rhMathOk, bridge_ok = rhBridgeOk, committed = rhCommitted };
            result["presence_math_ok"] = presenceMathOk;
            result["backdrop_math_ok"] = backdropMathOk;
            result["backdrop_detail"] = new { dark_ok = bdDarkOk, light_ok = bdLightOk, hyst_ok = bdHystOk, live_ok = bdLiveOk, dark_luma = bdDark.BgLuma, light_luma = bdLight.BgLuma, live_luma = liveSnap.BgLuma, live_theme = liveSnap.TargetTheme };
            result["backdrop_live_tone_ok"] = backdropLiveToneOk;
            result["placement_samples"] = new { right = pRight, left = pLeft, dual_full = pDualFull, single_full = pSingleFull, clamp_keep = pClampKeep, clamp_rescue = pClampRescue };
            result["state_preserved_after_reload"] = statePreservedAfterReload;
            result["draft_proof_ok"] = draftProofOk;
            result["placeholder_empty_ok"] = placeholderEmptyOk;
            result["ime_detection_guard_ok"] = imeGuardOk;
            // Verify isolated TraceLogger JSONL envelope output
            _trace?.Flush(500);
            bool traceLogOk = false;
            string traceLogSample = "";
            if (!string.IsNullOrEmpty(_selfTestLogDir) && _trace != null)
            {
                string expectedLog = _trace.CurrentFilePath;
                if (File.Exists(expectedLog))
                {
                    foreach (var ln in File.ReadLines(expectedLog, Encoding.UTF8))
                    {
                        if (string.IsNullOrWhiteSpace(ln)) continue;
                        using var tDoc = JsonDocument.Parse(ln);
                        var tr = tDoc.RootElement;
                        if (tr.TryGetProperty("ts", out var tTs) && tTs.ValueKind == JsonValueKind.String
                            && tr.TryGetProperty("ts_ms", out var tMs) && tMs.ValueKind == JsonValueKind.Number
                            && tr.TryGetProperty("source", out var tSrc) && tSrc.GetString() == "host"
                            && tr.TryGetProperty("pid", out var tPid) && tPid.ValueKind == JsonValueKind.Number
                            && tr.TryGetProperty("category", out var tCat) && tCat.ValueKind == JsonValueKind.String
                            && tr.TryGetProperty("event", out var tEv) && tEv.ValueKind == JsonValueKind.String)
                        {
                            traceLogOk = true;
                            traceLogSample = ln;
                            break;
                        }
                    }
                }
            }

            result["v2_model_config_ok"] = v2ModelConfigOk;
            result["task_route_config_ok"] = taskRouteConfigOk;
            result["receipt_session_id_ok"] = receiptSessionIdOk;
            result["receipt_sample"] = receiptSample;
            result["trace_log_ok"] = traceLogOk;
            result["trace_log_sample"] = traceLogSample;
            result["js_errors"] = jsErrList.Length;
            result["js_error_details"] = jsErrList;
            result["used_synthetic_ui"] = _selfTestTempUiDir != null;

            bool allOk = wsOk && coreStateOk && regions1 > 0 && placement1Ok && placement1 == "free" && placement2Ok && placementMathOk && hostV3ApisOk && readingHeightOk && dragBridgeOk && dragVisibilityLogicOk && hitSurfaceReadyOk && presenceMathOk
                && backdropMathOk && backdropLiveToneOk
                && rotOk && token1 != token2
                && reconnOk && reg2Ok && badToken403 && badOrigin403 && largeOk
                && statePreservedAfterReload && draftProofOk && placeholderEmptyOk && imeGuardOk && m0ControlNoWriteOk && multiComposerBindingOk && jsErrSanitizeOk && hostFixesOk && v2ModelConfigOk && taskRouteConfigOk && receiptSessionIdOk && traceLogOk
                && migratedExists && jsErrList.Length == 0;
            result["all_ok"] = allOk;
            exitCode = allOk ? 0 : 1;
        }
        catch (Exception ex)
        {
            result["all_ok"] = false;
            result["exception"] = ex.ToString();
            exitCode = 1;
        }
        finally
        {
            try { if (File.Exists(_optionsV2Path)) File.Delete(_optionsV2Path); } catch { }
            try { if (_selfTestTempUiDir != null && Directory.Exists(_selfTestTempUiDir)) Directory.Delete(_selfTestTempUiDir, true); } catch { }
            var json = JsonSerializer.Serialize(result, new JsonSerializerOptions { WriteIndented = true });
            if (!string.IsNullOrEmpty(_selfTestOut))
            {
                var dir = Path.GetDirectoryName(_selfTestOut);
                if (!string.IsNullOrEmpty(dir)) Directory.CreateDirectory(dir);
                File.WriteAllText(_selfTestOut, json, Encoding.UTF8);
            }
            CleanupResources();
            try { if (!string.IsNullOrEmpty(_selfTestLogDir) && Directory.Exists(_selfTestLogDir)) Directory.Delete(_selfTestLogDir, true); } catch { }
            Environment.Exit(exitCode);
        }
    }

    private static async Task<bool> WaitAsync(Task task, TimeSpan timeout)
    {
        var done = await Task.WhenAny(task, Task.Delay(timeout));
        return done == task;
    }

    private static async Task<bool> CheckWsStatus403Async(string uri, string origin)
    {
        using var client = new ClientWebSocket();
        client.Options.SetRequestHeader("Origin", origin);
        try
        {
            await client.ConnectAsync(new Uri(uri), CancellationToken.None);
            return false;
        }
        catch (WebSocketException ex)
        {
            return ex.Message.Contains("403", StringComparison.OrdinalIgnoreCase);
        }
        catch
        {
            return false;
        }
    }

    private IntPtr WndProc(IntPtr hwnd, int msg, IntPtr wParam, IntPtr lParam, ref bool handled)
    {
        if (msg == WM_HOTKEY)
        {
            int hkId = wParam.ToInt32();
            if (hkId == HOTKEY_ID_CONSULT_L || hkId == HOTKEY_ID_CONSULT_J)
            {
                Trace("lifecycle", "hotkey_triggered", new { hotkey_id = hkId });
                _overlay?.OpenConsult();
                handled = true;
            }
            else if (hkId == HOTKEY_ID_REVIEW_DRAFT)
            {
                Trace("lifecycle", "hotkey_triggered", new { hotkey_id = hkId, action = "review_draft" });
                TriggerReviewDraft();
                handled = true;
            }
        }
        return IntPtr.Zero;
    }

    private List<(string Id, string Name, List<string> Efforts)> ReadModelCatalogFromState(string platform)
    {
        var list = new List<(string, string, List<string>)>();
        try
        {
            using var doc = JsonDocument.Parse(_latestStateJson);
            if (doc.RootElement.TryGetProperty("status", out var st)
                && st.TryGetProperty("model_catalog", out var cat)
                && cat.TryGetProperty(platform, out var arr)
                && arr.ValueKind == JsonValueKind.Array)
            {
                foreach (var item in arr.EnumerateArray())
                {
                    var id = item.TryGetProperty("id", out var idP) ? (idP.GetString() ?? "") : "";
                    if (string.IsNullOrEmpty(id)) continue;
                    var name = item.TryGetProperty("name", out var nmP) ? (nmP.GetString() ?? id) : id;
                    var effs = new List<string>();
                    if (item.TryGetProperty("efforts", out var efP) && efP.ValueKind == JsonValueKind.Array)
                    {
                        foreach (var e in efP.EnumerateArray())
                        {
                            var es = e.GetString();
                            if (!string.IsNullOrWhiteSpace(es)) effs.Add(es);
                        }
                    }
                    list.Add((id, name, effs));
                }
            }
        }
        catch { }
        return list;
    }

    private List<TaskRouteCatalogItem> ReadCombinedModelCatalog()
    {
        var list = new List<TaskRouteCatalogItem>();
        foreach (var provider in new[] { "AGY", "Codex" })
        {
            foreach (var (id, name, effs) in ReadModelCatalogFromState(provider))
            {
                list.Add(new TaskRouteCatalogItem
                {
                    Provider = provider,
                    Id = id,
                    Name = name,
                    Efforts = effs,
                });
            }
        }
        EnsureCustomApisNormalized();
        foreach (var api in _options.CustomApis!)
        {
            if (string.IsNullOrWhiteSpace(api.BaseUrl)) continue;
            var apiLabel = string.IsNullOrWhiteSpace(api.Name) ? api.Id : api.Name;
            foreach (var m in api.ParsedModels())
            {
                list.Add(new TaskRouteCatalogItem
                {
                    Provider = $"Custom:{api.Id}",
                    Id = m,
                    Name = m,
                    ApiName = apiLabel,
                    Efforts = new List<string>(),
                });
            }
        }
        return list;
    }

    private void OpenTaskRouteWindow()
    {
        EnsureTaskRoutesNormalized();
        EnsureCustomApisNormalized();
        if (_taskRouteWin != null && _taskRouteWin.IsLoaded)
        {
            if (_taskRouteWin.WindowState == WindowState.Minimized)
                _taskRouteWin.WindowState = WindowState.Normal;
            _taskRouteWin.Activate();
            return;
        }
        var current = new Dictionary<string, Dictionary<string, TaskRouteOption>>(StringComparer.OrdinalIgnoreCase);
        foreach (var plat in TaskRouteWindow.PlatformBuckets)
        {
            var bucket = new Dictionary<string, TaskRouteOption>(StringComparer.OrdinalIgnoreCase);
            foreach (var (key, _, _) in TaskRouteWindow.TaskDefs)
                bucket[key] = _options.PlatformTaskRoutes![plat][key].Clone();
            current[plat] = bucket;
        }
        var currentApis = _options.CustomApis!.Select(a => a.Clone()).ToList();
        var currentPools = new Dictionary<string, AccountPoolOption>(StringComparer.OrdinalIgnoreCase);
        NormalizeAccountPools();
        foreach (var plat in new[] { "AGY", "Codex", "Custom" })
            currentPools[plat] = GetAccountPoolOption(plat).Clone();
        _ = RefreshAgyQuotaAsync(force: false).ContinueWith(_ =>
        {
            Dispatcher.InvokeAsync(() =>
            {
                if (_taskRouteWin != null && _taskRouteWin.IsLoaded)
                    _taskRouteWin.RefreshAccountPoolRows();
            });
        });
        var win = new TaskRouteWindow(
            current,
            currentApis,
            ReadCombinedModelCatalog(),
            (savedRoutes, savedApis, savedPools) =>
            {
                _options.PlatformTaskRoutes = savedRoutes;
                _options.CustomApis = savedApis;
                _options.AccountPools = savedPools;
                EnsureTaskRoutesNormalized();
                EnsureCustomApisNormalized();
                NormalizeAccountPools();
                SendModelControl();
                Trace("lifecycle", "tray_action", new
                {
                    action = "save_task_routes",
                    task_routes = BuildTaskRoutesPayload(),
                    custom_apis = BuildCustomApisPayload(includeSecret: false),
                });
            },
            currentPools,
            BuildAccountDisplayItems,
            LaunchIsolatedLogin,
            () => RefreshAgyQuotaAsync(force: true));
        win.Closed += (_, _) => { if (ReferenceEquals(_taskRouteWin, win)) _taskRouteWin = null; };
        _taskRouteWin = win;
        win.Show();
        win.Activate();
    }

    internal static (System.Drawing.Icon Icon, bool Owned, string Source) LoadTrayIcon()
    {
        try
        {
            using var stream = typeof(AppHost).Assembly.GetManifestResourceStream("SecondLook.AppIcon.ico");
            if (stream != null)
            {
                var target = SystemInformation.SmallIconSize;
                return (new System.Drawing.Icon(stream, target), true, "embedded_ico");
            }
        }
        catch { }
        try
        {
            var procPath = Environment.ProcessPath;
            if (!string.IsNullOrEmpty(procPath))
            {
                var associated = System.Drawing.Icon.ExtractAssociatedIcon(procPath);
                if (associated != null)
                    return (associated, true, "exe_associated");
            }
        }
        catch { }
        return (System.Drawing.SystemIcons.Application, false, "system_default");
    }

    private void PopulateCodexAccountMenu(ToolStripMenuItem root)
    {
        NormalizeAccountPools();
        _ = RefreshAgyQuotaAsync(force: false);
        var available = GetAvailableAccounts("Codex");
        var agyAvailable = GetAvailableAccounts("AGY");
        var agyOpt = GetAccountPoolOption("AGY");
        var agyDisabled = new HashSet<string>(agyOpt.Disabled ?? new List<string>(), StringComparer.OrdinalIgnoreCase);
        var custOpt = GetAccountPoolOption("Custom");
        var cdxOpt = GetAccountPoolOption("Codex");
        var disabledSet = new HashSet<string>(cdxOpt.Disabled ?? new List<string>(), StringComparer.OrdinalIgnoreCase);
        var effPool = cdxOpt.Pool ?? DefaultCodexRotatePool();
        var enabledAccounts = available.Where(acc => !disabledSet.Contains(acc)).ToList();
        var disabledAccounts = available.Where(acc => disabledSet.Contains(acc)).ToList();
        string activeProf;
        string lastUsedProf;
        Dictionary<string, int> cooldowns;
        Dictionary<string, int> agyCooldowns;
        Dictionary<string, int> custCooldowns;
        lock (_codexStatusLock)
        {
            var cstTuple = _poolStatus.TryGetValue("Codex", out var cst0) ? cst0 : ("", "", new Dictionary<string, int>(StringComparer.OrdinalIgnoreCase));
            activeProf = cstTuple.Item1;
            lastUsedProf = cstTuple.Item2;
            cooldowns = new Dictionary<string, int>(cstTuple.Item3, StringComparer.OrdinalIgnoreCase);
            agyCooldowns = _poolStatus.TryGetValue("AGY", out var ast) ? new Dictionary<string, int>(ast.Cooldowns, StringComparer.OrdinalIgnoreCase) : new Dictionary<string, int>(StringComparer.OrdinalIgnoreCase);
            custCooldowns = _poolStatus.TryGetValue("Custom", out var cst) ? new Dictionary<string, int>(cst.Cooldowns, StringComparer.OrdinalIgnoreCase) : new Dictionary<string, int>(StringComparer.OrdinalIgnoreCase);
        }

        root.DropDownItems.Clear();

        // AGY summary (expand switcher only when >= 2 local AGY accounts exist)
        var agyItems = BuildAccountDisplayItems("AGY");
        var curAgy = agyItems.FirstOrDefault(x => string.Equals(x.Id, agyOpt.Mode == "pinned" ? agyOpt.Selected : "default", StringComparison.OrdinalIgnoreCase)) ?? agyItems.FirstOrDefault();
        var agyLine = curAgy != null
            ? $"AGY：{curAgy.Label}{(string.IsNullOrEmpty(curAgy.Meta) ? "" : " · " + curAgy.Meta)}"
            : "AGY：待读取额度";
        root.DropDownItems.Add(new ToolStripMenuItem(agyLine) { Enabled = false });
        if (agyAvailable.Count >= 2)
        {
            var agySub = new ToolStripMenuItem($"AGY 账号策略（{CodexAccountModeLabel(agyOpt.Mode)}）");
            var agyFollow = new ToolStripMenuItem("跟随默认") { Checked = agyOpt.Mode == "follow" };
            agyFollow.Click += (_, _) => { agyOpt.Mode = "follow"; SendModelControl(); };
            var agyRotate = new ToolStripMenuItem("撞限自动轮询") { Checked = agyOpt.Mode == "rotate" };
            agyRotate.Click += (_, _) => { agyOpt.Mode = "rotate"; SendModelControl(); };
            agySub.DropDownItems.Add(agyFollow);
            agySub.DropDownItems.Add(agyRotate);
            agySub.DropDownItems.Add(new ToolStripSeparator());
            foreach (var it in agyItems.Where(x => !agyDisabled.Contains(x.Id)))
            {
                var idCopy = it.Id;
                var pinAgy = new ToolStripMenuItem($"固定：{it.Label}") { Checked = agyOpt.Mode == "pinned" && string.Equals(agyOpt.Selected, idCopy, StringComparison.OrdinalIgnoreCase) };
                pinAgy.Click += (_, _) => { agyOpt.Mode = "pinned"; agyOpt.Selected = idCopy; SendModelControl(); };
                agySub.DropDownItems.Add(pinAgy);
            }
            root.DropDownItems.Add(agySub);
        }
        root.DropDownItems.Add(new ToolStripSeparator());

        // Codex section
        var displayActive = !string.IsNullOrEmpty(activeProf)
            ? GetCodexAccountInfo(activeProf).Label
            : (cdxOpt.Mode == "rotate" ? "无可用账号" : (!string.IsNullOrEmpty(lastUsedProf) ? GetCodexAccountInfo(lastUsedProf).Label : "待解析"));
        root.DropDownItems.Add(new ToolStripMenuItem($"Codex：{displayActive}（{CodexAccountModeLabel(cdxOpt.Mode)}）") { Enabled = false });
        if (cooldowns.Count > 0)
        {
            var cdText = string.Join("、", cooldowns.OrderBy(k => k.Key, StringComparer.OrdinalIgnoreCase).Select(kv => $"{GetCodexAccountInfo(kv.Key).ShortLabel}({FormatCooldownMinutes(kv.Value)})"));
            root.DropDownItems.Add(new ToolStripMenuItem($"冷却中：{cdText}") { Enabled = false });
        }
        root.DropDownItems.Add(new ToolStripSeparator());

        var followItem = new ToolStripMenuItem("跟随当前窗口（默认）") { Checked = cdxOpt.Mode == "follow" };
        followItem.Click += (_, _) =>
        {
            cdxOpt.Mode = "follow";
            SendModelControl();
            Trace("lifecycle", "tray_action", new { action = "codex_account_mode", mode = "follow" });
        };
        root.DropDownItems.Add(followItem);

        var rotateItem = new ToolStripMenuItem("撞限自动轮询") { Checked = cdxOpt.Mode == "rotate" };
        rotateItem.Click += (_, _) =>
        {
            if (cdxOpt.Pool == null)
                cdxOpt.Pool = DefaultCodexRotatePool();
            cdxOpt.Mode = "rotate";
            SendModelControl();
            Trace("lifecycle", "tray_action", new { action = "codex_account_mode", mode = "rotate", pool = cdxOpt.Pool });
        };
        root.DropDownItems.Add(rotateItem);

        foreach (var acc in enabledAccounts)
        {
            var accCopy = acc;
            var accInfo = GetCodexAccountInfo(accCopy);
            var cdSuffix = cooldowns.TryGetValue(accCopy, out var remS) ? $"（冷却 {FormatCooldownMinutes(remS)}）" : "";
            var pinItem = new ToolStripMenuItem($"固定：{accInfo.Label}{cdSuffix}")
            {
                Checked = cdxOpt.Mode == "pinned" && string.Equals(cdxOpt.Selected, accCopy, StringComparison.OrdinalIgnoreCase),
            };
            pinItem.Click += (_, _) =>
            {
                cdxOpt.Mode = "pinned";
                cdxOpt.Selected = accCopy;
                SendModelControl();
                Trace("lifecycle", "tray_action", new { action = "codex_account_mode", mode = "pinned", selected = accCopy });
            };
            root.DropDownItems.Add(pinItem);
        }

        root.DropDownItems.Add(new ToolStripSeparator());
        var poolMenu = new ToolStripMenuItem("配置轮询池顺序");
        var orderLabel = effPool.Count > 0 ? string.Join(" → ", effPool.Select(p => GetCodexAccountInfo(p).ShortLabel)) : "（已清空）";
        poolMenu.DropDownItems.Add(new ToolStripMenuItem($"顺序：{orderLabel}") { Enabled = false });
        poolMenu.DropDownItems.Add(new ToolStripSeparator());
        foreach (var acc in enabledAccounts)
        {
            var accCopy = acc;
            var accInfo = GetCodexAccountInfo(accCopy);
            var inPool = effPool.Any(x => string.Equals(x, accCopy, StringComparison.OrdinalIgnoreCase));
            var accItem = new ToolStripMenuItem(accInfo.Label) { Checked = inPool };
            var toggleItem = new ToolStripMenuItem(inPool ? "移出轮询池" : "加入轮询池");
            toggleItem.Click += (_, _) =>
            {
                var next = new List<string>(cdxOpt.Pool ?? DefaultCodexRotatePool());
                if (inPool)
                    next.RemoveAll(x => string.Equals(x, accCopy, StringComparison.OrdinalIgnoreCase));
                else
                    next.Add(accCopy);
                cdxOpt.Pool = next;
                SendModelControl();
                Trace("lifecycle", "tray_action", new { action = "codex_pool_toggle", account = accCopy, enabled = !inPool, pool = next });
            };
            var topItem = new ToolStripMenuItem("置为首位（最优先）");
            topItem.Click += (_, _) =>
            {
                var next = new List<string>(cdxOpt.Pool ?? DefaultCodexRotatePool());
                next.RemoveAll(x => string.Equals(x, accCopy, StringComparison.OrdinalIgnoreCase));
                next.Insert(0, accCopy);
                cdxOpt.Pool = next;
                SendModelControl();
                Trace("lifecycle", "tray_action", new { action = "codex_pool_move_top", account = accCopy, pool = next });
            };
            var disableItem = new ToolStripMenuItem("停用此账号（隐藏且不轮询）");
            disableItem.Click += (_, _) =>
            {
                var nextDisabled = new List<string>(cdxOpt.Disabled ?? new List<string>());
                if (!nextDisabled.Any(x => string.Equals(x, accCopy, StringComparison.OrdinalIgnoreCase)))
                    nextDisabled.Add(accCopy);
                cdxOpt.Disabled = nextDisabled;
                if (cdxOpt.Pool != null)
                    cdxOpt.Pool.RemoveAll(x => string.Equals(x, accCopy, StringComparison.OrdinalIgnoreCase));
                if (cdxOpt.Mode == "pinned" && string.Equals(cdxOpt.Selected, accCopy, StringComparison.OrdinalIgnoreCase))
                {
                    cdxOpt.Mode = "follow";
                    cdxOpt.Selected = "";
                }
                SendModelControl();
                Trace("lifecycle", "tray_action", new { action = "codex_account_disable", account = accCopy, disabled = nextDisabled });
            };
            accItem.DropDownItems.Add(toggleItem);
            accItem.DropDownItems.Add(topItem);
            accItem.DropDownItems.Add(new ToolStripSeparator());
            accItem.DropDownItems.Add(disableItem);
            poolMenu.DropDownItems.Add(accItem);
        }
        if (disabledAccounts.Count > 0)
        {
            poolMenu.DropDownItems.Add(new ToolStripSeparator());
            var disabledMenu = new ToolStripMenuItem("已停用账号");
            foreach (var acc in disabledAccounts)
            {
                var accCopy = acc;
                var accInfo = GetCodexAccountInfo(accCopy);
                var restoreItem = new ToolStripMenuItem($"恢复启用：{accInfo.Label}");
                restoreItem.Click += (_, _) =>
                {
                    var nextDisabled = new List<string>(cdxOpt.Disabled ?? new List<string>());
                    nextDisabled.RemoveAll(x => string.Equals(x, accCopy, StringComparison.OrdinalIgnoreCase));
                    cdxOpt.Disabled = nextDisabled;
                    SendModelControl();
                    Trace("lifecycle", "tray_action", new { action = "codex_account_restore", account = accCopy, disabled = nextDisabled });
                };
                disabledMenu.DropDownItems.Add(restoreItem);
            }
            poolMenu.DropDownItems.Add(disabledMenu);
        }
        root.DropDownItems.Add(poolMenu);

        var validCustomCount = (_options.CustomApis ?? new List<CustomApiOption>()).Count(a => !string.IsNullOrWhiteSpace(a.BaseUrl));
        if (validCustomCount >= 2)
        {
            root.DropDownItems.Add(new ToolStripSeparator());
            var custRotateItem = new ToolStripMenuItem("自定义 API：撞限自动切同模型备用") { Checked = custOpt.Mode == "rotate" };
            custRotateItem.Click += (_, _) =>
            {
                custOpt.Mode = custOpt.Mode == "rotate" ? "follow" : "rotate";
                SendModelControl();
            };
            root.DropDownItems.Add(custRotateItem);
        }

        root.DropDownItems.Add(new ToolStripSeparator());
        var refreshAgyItem = new ToolStripMenuItem("刷新 AGY 额度");
        refreshAgyItem.Click += (_, _) => { _ = RefreshAgyQuotaAsync(force: true); };
        root.DropDownItems.Add(refreshAgyItem);

        var anyCooldown = cooldowns.Count > 0 || agyCooldowns.Count > 0 || custCooldowns.Count > 0;
        var resetCdItem = new ToolStripMenuItem("重置全部额度冷却") { Enabled = anyCooldown };
        resetCdItem.Click += (_, _) =>
        {
            SendModelControl(clearCodexCooldown: true, clearAccountCooldown: "all");
            Trace("lifecycle", "tray_action", new { action = "account_reset_cooldown_all" });
        };
        root.DropDownItems.Add(resetCdItem);

        var manageItem = new ToolStripMenuItem("管理账号与路由…");
        manageItem.Click += (_, _) => Dispatcher.Invoke(OpenTaskRouteWindow);
        root.DropDownItems.Add(manageItem);
    }

    private void SetupTray()
    {
        var menu = new ContextMenuStrip();
        menu.Items.Add("打开另想讨论 (Ctrl+Alt+L / J)", null, (_, _) => { Trace("lifecycle", "tray_action", new { action = "open_consult" }); Dispatcher.Invoke(() => _overlay?.OpenConsult()); });
        menu.Items.Add("生成思路建议 (Ctrl+Alt+K)", null, (_, _) => { Trace("lifecycle", "tray_action", new { action = "review_draft" }); Dispatcher.Invoke(TriggerReviewDraft); });
        menu.Items.Add("任务路由配置…", null, (_, _) => { Trace("lifecycle", "tray_action", new { action = "open_task_routes" }); Dispatcher.Invoke(OpenTaskRouteWindow); });
        var codexAcctMenu = new ToolStripMenuItem("账号与额度");
        codexAcctMenu.DropDownOpening += (_, _) => PopulateCodexAccountMenu(codexAcctMenu);
        PopulateCodexAccountMenu(codexAcctMenu);
        menu.Items.Add(codexAcctMenu);
        var pinItem = new ToolStripMenuItem("切其他软件时保持显示") { CheckOnClick = true, Checked = _options.PinVisible };
        pinItem.Click += (_, _) =>
        {
            _options.PinVisible = pinItem.Checked;
            SaveOptions();
            Trace("lifecycle", "tray_action", new { action = "toggle_pin_visible", pin_visible = _options.PinVisible });
            if (!_options.PinVisible)
                Dispatcher.Invoke(PollDesktop);
        };
        menu.Items.Add(pinItem);
        menu.Items.Add("重置另想位置", null, (_, _) => { Trace("lifecycle", "tray_action", new { action = "reset_position" }); Dispatcher.Invoke(() => _overlay?.ResetFreePosition()); });
        menu.Items.Add("刷新前端界面", null, (_, _) => { Trace("lifecycle", "tray_action", new { action = "refresh_ui" }); Dispatcher.Invoke(() => _overlay?.NavigateFresh()); });
        menu.Items.Add("退出", null, (_, _) => { Trace("lifecycle", "tray_action", new { action = "exit" }); Dispatcher.Invoke(Shutdown); });
        var (trayIcon, owned, source) = LoadTrayIcon();
        _trayIcon = owned ? trayIcon : null;
        _tray = new NotifyIcon { Icon = trayIcon, Text = "另想 v3", ContextMenuStrip = menu, Visible = true };
        Trace("lifecycle", "tray_icon_loaded", new { source, width = trayIcon.Width, height = trayIcon.Height });
    }

    private void CleanupResources()
    {
        _shuttingDown = true;
        Trace("lifecycle", "host_exit", new { self_test = _selfTest, dropped_logs = _trace?.DroppedCount ?? 0 });
        _pollTimer?.Stop();
        _presenceTimer?.Stop();
        _backdropTimer?.Stop();
        _inputWatcher?.Dispose();
        _inputWatcher = null;
        if (!_selfTest && _overlay?.Handle is { } h && h != IntPtr.Zero)
        {
            UnregisterHotKey(h, HOTKEY_ID_CONSULT_L);
            UnregisterHotKey(h, HOTKEY_ID_CONSULT_J);
            UnregisterHotKey(h, HOTKEY_ID_REVIEW_DRAFT);
        }
        _ws?.Dispose();
        if (_tray != null) { _tray.Visible = false; _tray.Dispose(); _tray = null; }
        if (_trayIcon != null) { _trayIcon.Dispose(); _trayIcon = null; }
        try { _coreIn?.Close(); } catch { }
        _coreIn = null;
        try
        {
            if (_coreProc is { HasExited: false })
            {
                if (!_coreProc.WaitForExit(10000))
                    _coreProc.Kill(true);
            }
        }
        catch { }
        _trace?.FlushAndDispose(500);
        _trace = null;
    }

    protected override void OnExit(ExitEventArgs e)
    {
        CleanupResources();
        base.OnExit(e);
    }

    private sealed class FakeValuePattern : Interop.UIAutomationClient.IUIAutomationValuePattern
    {
        public string Value { get; set; } = "";
        public void SetValue(string val) => Value = val;
        public string CurrentValue => Value;
        public int CurrentIsReadOnly => 0;
        public string CachedValue => Value;
        public int CachedIsReadOnly => 0;
    }

    private sealed class FakeDraftBridge : DraftBridge
    {
        private readonly IntPtr _targetHwnd = new(0x1001);
        private readonly IntPtr _otherHwnd = new(0x2002);
        private readonly FakeValuePattern _val = new();
        private readonly Anchor _baseAnchor;
        private readonly Queue<Func<string>> _verifySteps = new();

        public string EditorText { get => _val.Value; set => _val.Value = value; }
        public string? DocTextOverride { get; set; }
        public bool Focused { get; set; } = true;
        public bool InTargetWindow { get; set; } = true;
        public bool ImeActive { get; set; }
        public bool MultiComposer { get; set; }
        public bool RichMode { get; set; }
        public string ClipText { get; set; } = "";
        public uint ClipSeqValue { get; set; } = 100;
        public bool ClipboardWriteShouldFail { get; set; }
        public bool ExternalClipboardChangeOnWrite { get; set; }
        public int PasteDispatchCount { get; private set; }
        public int UnicodeDispatchCount { get; private set; }
        public int UndoDispatchCount { get; private set; }
        public int InternalClipCallbackCount { get; private set; }
        public int ClipboardWriteCount { get; private set; }
        public Action<string>? OnPaste { get; set; }
        public Action<string>? OnUnicode { get; set; }
        public Action? OnUndo { get; set; }
        public int ReadFastCalls { get; private set; }
        public int ResolveHookCount { get; private set; }
        public bool PersistentDocTextOverride { get; set; }
        public bool TruncateValueAtFirstNewline { get; set; }
        public bool IgnoreSetValue { get; set; }

        internal override void SetValueDirect(Snapshot snap, string value)
        {
            if (!IgnoreSetValue) base.SetValueDirect(snap, value);
        }

        private string SimulatedValueRaw(string fullText)
        {
            if (!TruncateValueAtFirstNewline) return fullText;
            int nl = fullText.IndexOf('\n');
            return nl >= 0 ? fullText[..nl] : fullText;
        }

        public FakeDraftBridge(string initialText, string platform = "AGY")
        {
            _val.Value = initialText;
            _baseAnchor = new Anchor(_targetHwnd, platform, "1.2.3", 100, 900, 800, 960, "测试会话", initialText)
            {
                ValueTail = "",
                SessionId = "test-sid",
            };
            OnInternalClipboardWrite = () => InternalClipCallbackCount++;
        }

        public Anchor BaseAnchor => _baseAnchor;
        public void EnqueueVerifyRead(Func<string> fn) => _verifySteps.Enqueue(fn);

        internal override IntPtr Foreground() => InTargetWindow ? _targetHwnd : _otherHwnd;
        internal override bool IsImeComposing(IntPtr hwnd) => ImeActive;
        internal override bool SetForeground(IntPtr hwnd) => InTargetWindow;
        internal override bool TryFocusElement(Interop.UIAutomationClient.IUIAutomationElement el) { Focused = true; return true; }
        internal override bool HasKeyboardFocus(Interop.UIAutomationClient.IUIAutomationElement el) => Focused;
        internal override bool CheckMultiComposer(IntPtr hwnd) => MultiComposer;
        internal override bool HasRichChip(Interop.UIAutomationClient.IUIAutomationElement el, string raw) => RichMode;
        internal override uint ClipboardSeq() => ClipSeqValue;

        internal override bool WriteClipboardText(string text, CancellationToken token, out uint seq)
        {
            seq = 0;
            if (token.IsCancellationRequested || ClipboardWriteShouldFail) return false;
            ClipboardWriteCount++;
            ClipText = text;
            ClipSeqValue++;
            seq = ClipSeqValue;
            OnInternalClipboardWrite?.Invoke();
            if (ExternalClipboardChangeOnWrite)
            {
                ClipText = "外部变化";
                ClipSeqValue++;
            }
            return true;
        }

        internal override Snapshot? Read(Anchor source, IntPtr panel, bool focused = false)
        {
            if (source.Text == null || string.IsNullOrWhiteSpace(source.Page) || !InTargetWindow) return null;
            if (focused && !Focused) return null;
            var box = Resolve(source, focused, out _);
            if (box == null || !DraftEdit.SameEditor(source, box)) return null;
            string full = _val.Value;
            string valRaw = SimulatedValueRaw(full);
            string display = NativeBox.SelectComposerText(full, valRaw);
            string? valTail = NativeBox.ValueTailOf(valRaw);
            if (valTail != box.ValueTail && box.ValueTail != null) return null;
            bool useDisplay = !RichMode && source.Platform is "AGY" or "Codex";
            if (useDisplay)
            {
                if (!string.Equals(display, box.Text, StringComparison.Ordinal)) return null;
                return new Snapshot(box, null!, _val, display, RichMode);
            }
            if (!RichMode && NativeBox.CleanComposerText(valRaw) != box.Text) return null;
            return new Snapshot(box, null!, _val, valRaw, RichMode);
        }

        internal override Anchor? Resolve(Anchor source, bool focused, out Interop.UIAutomationClient.IUIAutomationElement? el)
        {
            el = null;
            if (!InTargetWindow) return null;
            if (focused && !Focused) return null;
            ResolveHookCount++;
            string full = _val.Value;
            string valRaw = SimulatedValueRaw(full);
            string display = NativeBox.SelectComposerText(full, valRaw);
            return source with { Text = display, ValueTail = NativeBox.ValueTailOf(valRaw) };
        }

        internal new Change? Apply(Anchor source, IntPtr panel, string extra, Change? undo, CancellationToken token,
                                   string mode = "append", Action<BridgeStep>? onStep = null, Action<string>? onReason = null)
        {
            ResolveHookCount = 0;
            PasteDispatchCount = 0;
            UnicodeDispatchCount = 0;
            UndoDispatchCount = 0;
            return base.Apply(source, panel, extra, undo, token, mode, onStep, onReason);
        }

        internal override bool SendChord(IntPtr targetWindow, ushort vkMod, ushort vkKey, bool extended = false)
        {
            const ushort VK_CONTROL = 0x11, VK_V = 0x56, VK_Z = 0x5A, VK_END = 0x23;
            if (vkMod == VK_CONTROL && vkKey == VK_END) return true;
            if (vkMod == VK_CONTROL && vkKey == VK_V)
            {
                PasteDispatchCount++;
                OnPaste?.Invoke(ClipText);
                return true;
            }
            if (vkMod == VK_CONTROL && vkKey == VK_Z)
            {
                UndoDispatchCount++;
                OnUndo?.Invoke();
                return true;
            }
            return false;
        }

        internal override bool SendUnicodePayload(IntPtr targetWindow, string text, CancellationToken token)
        {
            UnicodeDispatchCount++;
            OnUnicode?.Invoke(text);
            return true;
        }

        internal override Snapshot? ReadFast(Snapshot basis, IntPtr panel, bool focused = false, bool forVerify = false)
        {
            ReadFastCalls++;
            if (!InTargetWindow) return null;
            if (focused && !Focused) return null;
            if (forVerify && _verifySteps.Count > 0)
            {
                string stepVal = _verifySteps.Dequeue()();
                if (stepVal == "__DESYNC__") return null;
                var boxS = basis.Box with { Text = NativeBox.CleanComposerText(stepVal), ValueTail = NativeBox.ValueTailOf(stepVal) };
                return new Snapshot(boxS, basis.Element, _val, stepVal, basis.Rich);
            }
            string valRaw = SimulatedValueRaw(_val.Value);
            string? docText = _val.Value;
            if (forVerify && DocTextOverride != null)
            {
                docText = DocTextOverride;
                if (!PersistentDocTextOverride) DocTextOverride = null;
            }
            string display = NativeBox.SelectComposerText(docText, valRaw);
            bool useDisplay = !basis.Rich && basis.Box.Platform is "AGY" or "Codex";
            if (!useDisplay)
            {
                if (!forVerify)
                {
                    if (!basis.Rich && NativeBox.CleanComposerText(valRaw) != display) return null;
                }
                else if (!basis.Rich && docText != null)
                {
                    string cv = NativeBox.CleanComposerText(valRaw);
                    string cd = NativeBox.CleanComposerText(docText);
                    if (!string.Equals(cv, cd, StringComparison.Ordinal))
                    {
                        RecordVerifyRead("val_doc_mismatch", valRaw, docText);
                        return null;
                    }
                }
            }
            if (forVerify) RecordVerifyRead(null, valRaw, docText);
            var box = basis.Box with { Text = display, ValueTail = NativeBox.ValueTailOf(valRaw) };
            return new Snapshot(box, basis.Element, _val, useDisplay ? display : valRaw, basis.Rich);
        }
    }

    internal static int RunHostFixesCli(string? outPath)
    {
        var report = RunHostFixesChecks();
        string json = JsonSerializer.Serialize(report, new JsonSerializerOptions { WriteIndented = true });
        if (!string.IsNullOrWhiteSpace(outPath))
        {
            var dir = Path.GetDirectoryName(outPath);
            if (!string.IsNullOrEmpty(dir)) Directory.CreateDirectory(dir);
            File.WriteAllText(outPath, json, Encoding.UTF8);
        }
        Console.WriteLine(json);
        return (report.TryGetValue("all_ok", out var ok) && ok is true) ? 0 : 1;
    }

    internal static Dictionary<string, object?> RunHostFixesChecks()
    {
        var checks = new Dictionary<string, bool>();
        var details = new Dictionary<string, object?>();

        // A0. One-time legacy flat Codex account option migration into AccountPools["Codex"]
        var legacyOpt = new V2Options
        {
            CodexAccountMode = "rotate",
            CodexSelectedProfile = ".codex-pro",
            CodexPool = new List<string> { ".codex-pro", ".codex" },
            CodexDisabledProfiles = new List<string> { ".codex-old" },
        };
        bool didMigrate = MigrateLegacyCodexAccountOptions(legacyOpt);
        var migratedJson = JsonSerializer.Serialize(legacyOpt);
        checks["legacy_codex_options_migrated_ok"] =
            didMigrate
            && !MigrateLegacyCodexAccountOptions(legacyOpt)
            && legacyOpt.CodexAccountMode == null
            && legacyOpt.CodexSelectedProfile == null
            && legacyOpt.CodexPool == null
            && legacyOpt.CodexDisabledProfiles == null
            && legacyOpt.AccountPools != null
            && legacyOpt.AccountPools.TryGetValue("Codex", out var cdxMigrated)
            && cdxMigrated.Mode == "rotate"
            && cdxMigrated.Selected == ".codex-pro"
            && cdxMigrated.Pool != null && cdxMigrated.Pool.SequenceEqual(new[] { ".codex-pro", ".codex" })
            && cdxMigrated.Disabled != null && cdxMigrated.Disabled.SequenceEqual(new[] { ".codex-old" })
            && !migratedJson.Contains("\"CodexAccountMode\"", StringComparison.Ordinal)
            && !migratedJson.Contains("\"CodexPool\"", StringComparison.Ordinal);

        // B1. 81-char AGY append: fast (1 resolve, <150ms), option A direct overwrite, undoable
        const string extra81 = "就按推荐方案改后台启动脚本并冷启复核一次，保留一键切回开启的参数；不过文档和结论别写“彻底省心”或覆盖全部悬停截图，按这次实测过的提示框和截图工具如实写范围就行。";
        var b1 = new FakeDraftBridge("原稿第一句。");
        b1.OnPaste = pasted => b1.EditorText = b1.EditorText + pasted;
        var swB1 = Stopwatch.StartNew();
        var ch1 = b1.Apply(b1.BaseAnchor, IntPtr.Zero, extra81, null, CancellationToken.None, "append");
        swB1.Stop();
        checks["write_81char_fast_option_a_ok"] =
            ch1 != null
            && b1.ResolveHookCount == 1
            && swB1.ElapsedMilliseconds < 150
            && b1.PasteDispatchCount == 1
            && b1.UnicodeDispatchCount == 0
            && b1.ClipText == "\n" + extra81
            && b1.InternalClipCallbackCount == 1
            && b1.LastProofResult.Status == ProofStatus.Confirmed
            && b1.EditorText == "原稿第一句。\n" + extra81;
        details["write_81char_elapsed_ms"] = swB1.ElapsedMilliseconds;
        details["write_81char_resolve_count"] = b1.ResolveHookCount;

        // B2. Single-frame TextPattern/ValuePattern desync tolerated without false failure
        var b2 = new FakeDraftBridge("原有草稿");
        b2.OnPaste = pasted => { b2.EditorText = b2.EditorText + pasted; b2.DocTextOverride = "原有草稿"; };
        var ch2 = b2.Apply(b2.BaseAnchor, IntPtr.Zero, "追加一句", null, CancellationToken.None, "append");
        checks["write_single_frame_desync_ok"] =
            ch2 != null && b2.LastProofResult.Status == ProofStatus.Confirmed && b2.PasteDispatchCount == 1;

        // B3. External clipboard sequence change before Ctrl+V -> abort safely without pasting wrong text
        var b3 = new FakeDraftBridge("原有草稿");
        b3.ExternalClipboardChangeOnWrite = true;
        var ch3 = b3.Apply(b3.BaseAnchor, IntPtr.Zero, "追加内容", null, CancellationToken.None, "append");
        checks["write_external_seq_change_abort_ok"] =
            ch3 == null && b3.PasteDispatchCount == 0 && b3.ClipText == "外部变化";

        // B4. Clipboard write unavailable (before Ctrl+V dispatched) -> clean Unicode fallback
        var b4 = new FakeDraftBridge("原有草稿");
        b4.ClipboardWriteShouldFail = true;
        b4.OnUnicode = txt => b4.EditorText = b4.EditorText + txt;
        var ch4 = b4.Apply(b4.BaseAnchor, IntPtr.Zero, "直输追加", null, CancellationToken.None, "append");
        checks["write_clip_busy_unicode_fallback_ok"] =
            ch4 != null && b4.PasteDispatchCount == 0 && b4.UnicodeDispatchCount == 1;

        // B5. Dispatched Ctrl+V then editor instantly cleared (like 15:25:07 Enter send) -> NO blind resend!
        var b5 = new FakeDraftBridge("原有草稿");
        b5.OnPaste = pasted =>
        {
            b5.EnqueueVerifyRead(() => "原有草稿" + pasted);
            b5.EnqueueVerifyRead(() => ""); // user pressed Enter!
        };
        string b5Reason = "";
        var ch5 = b5.Apply(b5.BaseAnchor, IntPtr.Zero, extra81, null, CancellationToken.None, "append", onReason: r => b5Reason = r);
        checks["write_sent_cleared_no_resend_ok"] =
            ch5 == null && b5.PasteDispatchCount == 1 && b5.UnicodeDispatchCount == 0
            && b5.LastProofResult.Status == ProofStatus.ChangedUnexpectedly
            && b5.LastProofResult.SawExpectedOnce;
        details["b5_reason"] = b5Reason;

        // B6. Paste truly not applied (reads unchanged every time) -> ok=false, NotApplied, no resend!
        var b6 = new FakeDraftBridge("原有草稿");
        b6.OnPaste = _ => { };
        var ch6 = b6.Apply(b6.BaseAnchor, IntPtr.Zero, "未落盘建议", null, CancellationToken.None, "append");
        checks["write_not_applied_no_false_ok"] =
            ch6 == null && b6.PasteDispatchCount == 1 && b6.UnicodeDispatchCount == 0
            && b6.LastProofResult.Status == ProofStatus.NotApplied;

        // B7. HARD COUNTEREXAMPLE: Editor replaced entire original draft with ONLY the suggestion -> REJECT!
        var b7 = new FakeDraftBridge("必须保留的原稿内容");
        b7.OnPaste = pasted => b7.EditorText = pasted.TrimStart('\n');
        var ch7 = b7.Apply(b7.BaseAnchor, IntPtr.Zero, "只剩建议了", null, CancellationToken.None, "append");
        checks["write_reject_replaced_original_ok"] =
            ch7 == null && b7.PasteDispatchCount == 1 && b7.UnicodeDispatchCount == 0
            && b7.LastProofResult.Status == ProofStatus.ChangedUnexpectedly;

        // B8. HARD COUNTEREXAMPLE: Suggestion inserted TWICE -> REJECT!
        var b8 = new FakeDraftBridge("必须保留的原稿内容");
        b8.OnPaste = pasted => b8.EditorText = b8.EditorText + pasted + pasted;
        var ch8 = b8.Apply(b8.BaseAnchor, IntPtr.Zero, "重复一次", null, CancellationToken.None, "append");
        checks["write_reject_duplicated_ok"] =
            ch8 == null && b8.PasteDispatchCount == 1 && b8.UnicodeDispatchCount == 0
            && b8.LastProofResult.Status == ProofStatus.ChangedUnexpectedly;

        // B9. HARD COUNTEREXAMPLE: Suggestion inserted in WRONG position (prepended before original) -> REJECT!
        var b9 = new FakeDraftBridge("必须保留的原稿内容");
        b9.OnPaste = pasted => b9.EditorText = pasted.TrimStart('\n') + "\n" + b9.EditorText;
        var ch9 = b9.Apply(b9.BaseAnchor, IntPtr.Zero, "写错位置", null, CancellationToken.None, "append");
        checks["write_reject_wrong_position_ok"] =
            ch9 == null && b9.PasteDispatchCount == 1 && b9.UnicodeDispatchCount == 0
            && b9.LastProofResult.Status == ProofStatus.ChangedUnexpectedly;

        // B10. Guards: IME active / left window / draft edited before write -> reject with 0 clipboard writes
        var b10a = new FakeDraftBridge("原稿"); b10a.ImeActive = true;
        var b10b = new FakeDraftBridge("原稿"); b10b.InTargetWindow = false;
        var b10c = new FakeDraftBridge("原稿");
        var staleAnchor = b10c.BaseAnchor with { Text = "旧原稿" };
        checks["write_safety_guards_ok"] =
            b10a.Apply(b10a.BaseAnchor, IntPtr.Zero, "测试", null, CancellationToken.None) == null && b10a.ClipboardWriteCount == 0
            && b10b.Apply(b10b.BaseAnchor, IntPtr.Zero, "测试", null, CancellationToken.None) == null && b10b.ClipboardWriteCount == 0
            && b10c.Apply(staleAnchor, IntPtr.Zero, "测试", null, CancellationToken.None) == null && b10c.ClipboardWriteCount == 0;

        // B11. Rich insertion strict check: preserves original & rejects dropped/duplicated/wrong-pos
        checks["write_strict_rich_helper_ok"] =
            DraftBridge.MatchesStrictRichInsertion("原稿\uFFFC", "原稿\uFFFC\n新增建议", "新增建议")
            && !DraftBridge.MatchesStrictRichInsertion("原稿\uFFFC", "新增建议", "新增建议")
            && !DraftBridge.MatchesStrictRichInsertion("原稿\uFFFC", "原稿\uFFFC\n新增建议\n新增建议", "新增建议")
            && !DraftBridge.MatchesStrictRichInsertion("原稿\uFFFC", "新增建议\n原稿\uFFFC", "新增建议");

        // B12. Apply -> Undo round-trip + reject undo after user continued editing
        var b12 = new FakeDraftBridge("初始草稿");
        b12.OnPaste = pasted => b12.EditorText = b12.EditorText + pasted;
        var applied = b12.Apply(b12.BaseAnchor, IntPtr.Zero, "可撤回建议", null, CancellationToken.None, "append");
        b12.OnUndo = () => b12.EditorText = "初始草稿";
        var undone = applied != null ? b12.Apply(applied.Next, IntPtr.Zero, "", applied, CancellationToken.None) : null;
        var b12Edited = new FakeDraftBridge("初始草稿\n可撤回建议用户继续写了");
        var undoRejected = applied != null ? b12Edited.Apply(applied.Next, IntPtr.Zero, "", applied, CancellationToken.None) : null;
        checks["write_undo_roundtrip_and_guard_ok"] =
            applied != null && undone != null && b12.EditorText == "初始草稿" && b12.UndoDispatchCount == 1
            && undoRejected == null && b12Edited.UndoDispatchCount == 0;

        // B13. Persistent multi-line ValuePattern/TextPattern newline discrepancy records zero-text diagnostics (non-AGY/Codex platform)
        var b13 = new FakeDraftBridge("原稿", platform: "Other");
        b13.IgnoreSetValue = true;
        b13.PersistentDocTextOverride = true;
        b13.OnPaste = _ => { b13.EditorText = "原稿\n\n追加"; b13.DocTextOverride = "原稿\n追加"; };
        var ch13 = b13.Apply(b13.BaseAnchor, IntPtr.Zero, "追加", null, CancellationToken.None, "append");
        var d13 = b13.LastVerifyDiag;
        checks["write_verify_diag_val_doc_mismatch_ok"] =
            ch13 == null
            && b13.LastProofResult.Status == ProofStatus.TimedOut
            && d13.PasteDispatched
            && d13.WriteRequested
            && d13.NullReason == "val_doc_mismatch"
            && d13.NullCount >= 8
            && d13.LastValState == "expected_nl_diff"
            && d13.LastDocState == "expected"
            && d13.LastValNl == 2
            && d13.LastDocNl == 1
            && d13.FirstDiffIdx == 3
            && d13.ValDiffKind == "lf"
            && d13.DocDiffKind == "text";
        details["b13_diag"] = $"{d13.NullReason}({d13.NullCount}) val={d13.LastValState}/nl={d13.LastValNl} doc={d13.LastDocState}/nl={d13.LastDocNl} diff@{d13.FirstDiffIdx}:{d13.ValDiffKind}!={d13.DocDiffKind}";

        // B14. Real 00:23:24 AGY Lexical behavior: ValuePattern truncates at first '\n', TextPattern holds full multi-line text
        var b14 = new FakeDraftBridge("我来验证一下", platform: "AGY");
        b14.TruncateValueAtFirstNewline = true;
        b14.OnPaste = pasted => b14.EditorText = b14.EditorText + pasted;
        var ch14 = b14.Apply(b14.BaseAnchor, IntPtr.Zero, "追加完整改写", null, CancellationToken.None, "append");
        b14.OnUndo = () => b14.EditorText = "我来验证一下";
        var undo14 = ch14 != null ? b14.Apply(ch14.Next, IntPtr.Zero, "", ch14, CancellationToken.None) : null;
        var b14Multi = new FakeDraftBridge("第一行\n第二行", platform: "AGY");
        b14Multi.TruncateValueAtFirstNewline = true;
        b14Multi.OnPaste = pasted => b14Multi.EditorText = b14Multi.EditorText + pasted;
        var ch14Multi = b14Multi.Apply(b14Multi.BaseAnchor, IntPtr.Zero, "第三行", null, CancellationToken.None, "append");
        checks["write_agy_multiline_value_truncated_ok"] =
            ch14 != null
            && ch14.After == "我来验证一下\n追加完整改写"
            && undo14 != null
            && b14.EditorText == "我来验证一下"
            && b14.LastProofResult.Status == ProofStatus.Confirmed
            && ch14Multi != null
            && ch14Multi.After == "第一行\n第二行\n第三行"
            && b14Multi.LastProofResult.Status == ProofStatus.Confirmed;

        // C1. Embedded tray icon resource loads cleanly at system small-icon DPI size
        var (loadedIcon, iconOwned, iconSource) = LoadTrayIcon();
        try
        {
            checks["tray_icon_embedded_resource"] =
                (iconSource == "embedded_ico" || iconSource == "exe_associated" || iconSource == "system_default") && loadedIcon.Width > 0 && loadedIcon.Height > 0;
            details["tray_icon_source"] = iconSource;
            details["tray_icon_size"] = $"{loadedIcon.Width}x{loadedIcon.Height}";
        }
        finally
        {
            if (iconOwned) loadedIcon.Dispose();
        }

        bool allOk = checks.Values.All(v => v);
        var result = new Dictionary<string, object?>
        {
            ["all_ok"] = allOk,
            ["passed"] = checks.Values.Count(v => v),
            ["total"] = checks.Count,
            ["checks"] = checks,
            ["details"] = details,
        };
        return result;
    }
}
