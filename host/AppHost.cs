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
    private sealed record UndoEntry(DraftBridge.Change Change, string SessionId, string OpinionId);

    private sealed record VerifiedReturnLanding(
        string SessionId,
        string ClientReqId,
        string ReceiptId,
        string DraftVersion,
        string AfterDisplayText,
        IntPtr TargetWindow,
        DateTime VerifiedAtUtc);

    private sealed class QuoteMarkEntry
    {
        public required string OpinionId { get; init; }
        public required string SessionId { get; init; }
        public string TurnId { get; init; } = "";
        public string Revision { get; init; } = "";
        public string BindGen { get; init; } = "";
        public required string Quote { get; init; }
        public string Accent { get; init; } = "#7867eb";
        public bool Visible { get; set; }
        public bool Hovered { get; set; }
        public bool Scrolling { get; set; }
        public bool HasShownOnce { get; set; }
        public DateTime? HiddenByDriftAtUtc { get; set; }
        public List<OverlayWindow.NativeRect>? PendingStableRects { get; set; }
        public DateTime? StableSinceUtc { get; set; }
        public List<OverlayWindow.NativeRect> Rects { get; set; } = new();
    }

    private readonly DraftBridge _draftBridge = new();
    private readonly ConcurrentDictionary<string, UndoEntry> _undoMap = new();
    private readonly ConcurrentDictionary<string, QuoteMarkEntry> _quoteMarks = new();
    private readonly ConcurrentQueue<string> _jsErrors = new();
    private readonly object _stderrLock = new();
    private volatile bool _shuttingDown;
    private int _restartAttempts;
    private DateTime _coreStartedUtc;
    private Action<string>? _rawMessageSpy;
    private int _coreStateCount;
    private string _activeSessionId = "";
    private int _adoptSeq;
    private volatile VerifiedReturnLanding? _lastVerifiedReturn;
    private volatile string _playingCrossKind = "";
    private int _quoteVerifyInFlight;
    private DateTime _lastQuoteVerifyUtc = DateTime.MinValue;
    private V2Options _options = new();
    private UiBridgeServer? _ws;
    private OverlayWindow? _overlay;
    private TaskRouteWindow? _taskRouteWin;
    private QuoteHaloWindow? _quoteHalo;
    private QuoteMarkLayerWindow? _quoteMarkLayer;
    private CrossWindowStageWindow? _crossStage;
    private LowLevelInputGuard? _inputGuard;
    private DispatcherTimer? _presenceTimer;
    private DispatcherTimer? _backdropTimer;
    private int _backdropSampling;
    private string? _lastBackdropTheme;
    private IntPtr _activeTargetHwnd = IntPtr.Zero;
    private const double SameTargetEmptyGraceSeconds = 3.0;
    private DateTime? _sameTargetEmptySinceUtc;
    private int _highlightSeq;
    private Process? _coreProc;
    private StreamWriter? _coreIn;
    private readonly object _coreLock = new();
    private NotifyIcon? _tray;
    private DispatcherTimer? _pollTimer;
    private InputWatcher? _inputWatcher;
    private IntPtr _watchedHwnd = IntPtr.Zero;
    private volatile string _latestStateJson = """{"type":"state","session":{"id":"","title":"","platform":"","bound":false},"status":{"paused":false,"quiet":false,"focus_label":"启动中","thinking":false},"opinions":[],"discussions":[]}""";
    private Anchor? _lastAnchor;
    private string _lastSnapSig = "";

    [STAThread]
    public static void Main(string[] args)
    {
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
            var safeMsg = OverlayWindow.SanitizeJsErrorText(detail.Message, 400);
            var safeFile = OverlayWindow.SanitizeJsErrorFilename(detail.Filename);
            var safeStack = OverlayWindow.SanitizeJsErrorText(detail.Stack, 400);
            _jsErrors.Enqueue(safeMsg);
            Trace("lifecycle", "ui_js_error", new
            {
                message = safeMsg,
                filename = safeFile,
                lineno = detail.Lineno,
                colno = detail.Colno,
                stack = safeStack,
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
            InitTransientSurfaces();
            _overlay.QuoteHighlightRequested += HandleQuoteHighlightRequest;
            _overlay.QuoteHighlightCleared += () => ClearQuoteHighlight("ui_clear");
            _overlay.QuoteMarkRegistered += HandleRegisterQuoteMark;
            _overlay.QuoteMarkUnregistered += HandleUnregisterQuoteMark;
            _overlay.CrossThreadRequested += HandlePlayCrossThread;
            _overlay.CrossThreadCancelled += rs => Dispatcher.BeginInvoke(() => _crossStage?.Cancel(string.IsNullOrEmpty(rs) ? "ui_cancel" : rs));
            _overlay.GhostShowRequested += (oid, _, _, rev, seq) => EmitGhostStatus(_activeSessionId, oid, rev, seq, false, "superseded");
            _overlay.GhostHideRequested += () => { };
            _overlay.BackdropRefreshRequested += RequestBackdropSample;
            _overlay.PanelVisibilityChanged += visible =>
            {
                int visState = visible ? 1 : 0;
                if (Interlocked.Exchange(ref _lastOverlayVisibleState, visState) != visState)
                    Trace("binding", "panel_visibility_changed", new { visible });
                if (!visible)
                {
                    InvalidateTransientSurfaces(ghostOnly: false, haloReason: "panel_hidden");
                }
                else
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

    private void InvalidateTransientSurfaces(bool ghostOnly, bool recordGhostDismiss = false, string haloReason = "ui_clear")
    {
        if (ghostOnly) return;
        bool wasHaloShowing = _quoteHalo?.IsShowing == true;
        Interlocked.Increment(ref _highlightSeq);
        Interlocked.Increment(ref _adoptSeq);
        _lastVerifiedReturn = null;
        _playingCrossKind = "";
        if (wasHaloShowing)
            Trace("halo", "halo_cleared", new { reason = haloReason });
        _quoteHalo?.HideImmediately();
        _crossStage?.Cancel(haloReason);
        HideAllQuoteMarks(haloReason, remove: haloReason is "session_switch" or "session_retired");
    }

    private static System.Windows.Media.Color ParseHexAccent(string? hex)
    {
        try
        {
            if (!string.IsNullOrWhiteSpace(hex))
            {
                var obj = System.Windows.Media.ColorConverter.ConvertFromString(hex.Trim());
                if (obj is System.Windows.Media.Color c) return c;
            }
        }
        catch { }
        return System.Windows.Media.Color.FromRgb(0x78, 0x67, 0xeb);
    }

    private void PushQuoteMarkPresence(QuoteMarkEntry entry, bool reverified, string reason)
    {
        if (_overlay == null) return;
        var (sx, _) = _overlay.GetCurrentDpiScale();
        var rects = entry.Visible
            ? entry.Rects.Select(r => new { left = r.Left, top = r.Top, right = r.Right, bottom = r.Bottom }).ToArray()
            : Array.Empty<object>();
        var payload = new
        {
            session_id = entry.SessionId,
            turn_id = entry.TurnId,
            opinion_id = entry.OpinionId,
            revision = entry.Revision,
            bind_gen = entry.BindGen,
            visible = entry.Visible,
            hovered = entry.Visible && entry.Hovered,
            scrolling = entry.Scrolling,
            reverified,
            reason,
            rects,
            dpi_scale = sx,
        };
        if (Dispatcher.CheckAccess())
            _overlay.PushQuotePresence(payload);
        else
            _ = Dispatcher.BeginInvoke(() => _overlay?.PushQuotePresence(payload));
    }

    private void RefreshQuoteMarkLayer()
    {
        if (_quoteMarkLayer == null || _overlay == null) return;
        var merged = new List<OverlayWindow.NativeRect>();
        string? accentHex = null;
        foreach (var entry in _quoteMarks.Values)
        {
            if (!entry.Visible || entry.Rects.Count == 0) continue;
            accentHex ??= entry.Accent;
            merged.AddRange(entry.Rects);
        }
        var (sx, sy) = _overlay.GetCurrentDpiScale();
        if (Dispatcher.CheckAccess())
        {
            if (merged.Count > 0) _quoteMarkLayer.ShowMarks(merged, ParseHexAccent(accentHex), sx, sy);
            else _quoteMarkLayer.HideImmediately();
        }
        else
        {
            _ = Dispatcher.BeginInvoke(() =>
            {
                if (merged.Count > 0) _quoteMarkLayer?.ShowMarks(merged, ParseHexAccent(accentHex), sx, sy);
                else _quoteMarkLayer?.HideImmediately();
            });
        }
    }

    private void HideAllQuoteMarks(string reason, bool remove, string? onlySessionId = null)
    {
        bool changed = false;
        foreach (var kv in _quoteMarks.ToArray())
        {
            var entry = kv.Value;
            if (onlySessionId != null && !string.Equals(entry.SessionId, onlySessionId, StringComparison.Ordinal))
                continue;
            if (remove)
            {
                _quoteMarks.TryRemove(kv.Key, out _);
                changed = true;
            }
            if (entry.Visible || entry.Hovered || remove)
            {
                entry.Visible = false;
                entry.Hovered = false;
                entry.Scrolling = reason is "scroll_or_relayout" or "wheel";
                if (entry.Scrolling) entry.HiddenByDriftAtUtc = DateTime.UtcNow;
                PushQuoteMarkPresence(entry, reverified: false, reason: reason);
                changed = true;
            }
        }
        if (changed)
            RefreshQuoteMarkLayer();
    }

    private void HandleRegisterQuoteMark(JsonElement spec)
    {
        string oid = spec.TryGetProperty("opinion_id", out var op) ? (op.GetString() ?? "") : "";
        string sid = spec.TryGetProperty("session_id", out var sp) ? (sp.GetString() ?? "") : _activeSessionId;
        string tid = spec.TryGetProperty("turn_id", out var tp) ? (tp.GetString() ?? "") : "";
        string rev = spec.TryGetProperty("revision", out var rp) ? (rp.GetString() ?? "") : "";
        string bgen = spec.TryGetProperty("bind_gen", out var bp) ? (bp.ValueKind == JsonValueKind.String ? (bp.GetString() ?? "") : bp.ToString()) : "";
        string accent = spec.TryGetProperty("accent", out var ap) && ap.ValueKind == JsonValueKind.String ? (ap.GetString() ?? "#7867eb") : "#7867eb";
        string quote = spec.TryGetProperty("quote", out var qp) && qp.ValueKind == JsonValueKind.String ? (qp.GetString() ?? "") : "";
        if (string.IsNullOrWhiteSpace(quote) && spec.TryGetProperty("quotes", out var qArr) && qArr.ValueKind == JsonValueKind.Array)
        {
            foreach (var it in qArr.EnumerateArray())
            {
                if (it.ValueKind == JsonValueKind.String && !string.IsNullOrWhiteSpace(it.GetString()))
                {
                    quote = it.GetString()!;
                    break;
                }
            }
        }
        if (string.IsNullOrWhiteSpace(oid) || string.IsNullOrWhiteSpace(quote)) return;
        if (!string.IsNullOrEmpty(sid) && !string.Equals(sid, _activeSessionId, StringComparison.Ordinal)) return;

        bool playOutgoing = spec.TryGetProperty("play_outgoing", out var po) && po.ValueKind == JsonValueKind.True;
        double? panelCx = null, panelCy = null;
        if (playOutgoing && spec.TryGetProperty("panel_contact", out var pc) && pc.ValueKind == JsonValueKind.Object)
        {
            if (pc.TryGetProperty("x", out var px) && px.ValueKind == JsonValueKind.Number) panelCx = px.GetDouble();
            if (pc.TryGetProperty("y", out var py) && py.ValueKind == JsonValueKind.Number) panelCy = py.GetDouble();
        }

        // Preserve HasShownOnce when updating the same opinion_id + revision so UI does not replay flight.
        bool prevShown = _quoteMarks.TryGetValue(oid, out var prev)
            && string.Equals(prev.SessionId, sid, StringComparison.Ordinal)
            && string.Equals(prev.Revision, rev, StringComparison.Ordinal)
            && prev.HasShownOnce;
        var entry = new QuoteMarkEntry
        {
            OpinionId = oid,
            SessionId = sid,
            TurnId = tid,
            Revision = rev,
            BindGen = bgen,
            Quote = quote.Trim(),
            Accent = accent,
            HasShownOnce = prevShown,
        };
        _quoteMarks[oid] = entry;
        VerifySingleQuoteMarkAsync(entry, isReverify: prevShown, playOutgoing: playOutgoing && !prevShown, panelCx: panelCx, panelCy: panelCy);
    }

    private void HandleUnregisterQuoteMark(JsonElement spec)
    {
        string oid = spec.TryGetProperty("opinion_id", out var op) && op.ValueKind == JsonValueKind.String ? (op.GetString() ?? "") : "";
        string sid = spec.TryGetProperty("session_id", out var sp) && sp.ValueKind == JsonValueKind.String ? (sp.GetString() ?? "") : "";
        string reason = spec.TryGetProperty("reason", out var rp) && rp.ValueKind == JsonValueKind.String ? (rp.GetString() ?? "unregistered") : "unregistered";
        if (!string.IsNullOrEmpty(oid))
        {
            if (_quoteMarks.TryRemove(oid, out var removed))
            {
                removed.Visible = false;
                removed.Hovered = false;
                PushQuoteMarkPresence(removed, reverified: false, reason: reason);
                RefreshQuoteMarkLayer();
                _crossStage?.Cancel(reason);
            }
            return;
        }
        HideAllQuoteMarks(reason, remove: true, onlySessionId: string.IsNullOrEmpty(sid) ? null : sid);
        _crossStage?.Cancel(reason);
    }

    private void VerifySingleQuoteMarkAsync(QuoteMarkEntry entry, bool isReverify, bool playOutgoing = false, double? panelCx = null, double? panelCy = null)
    {
        var target = _activeTargetHwnd;
        if (target == IntPtr.Zero || _overlay?.IsPanelVisible != true || _lastImeState)
        {
            entry.PendingStableRects = null;
            entry.StableSinceUtc = null;
            entry.HiddenByDriftAtUtc = DateTime.UtcNow;
            entry.HasShownOnce = true; // Subsequent recovery after initial deferral must report reverified=true.
            if (entry.Visible)
            {
                entry.Visible = false;
                entry.Hovered = false;
                PushQuoteMarkPresence(entry, reverified: false, reason: _lastImeState ? "ime_composing" : "panel_hidden");
                RefreshQuoteMarkLayer();
            }
            return;
        }
        _ = Task.Run(() =>
        {
            bool found = DesktopSense.TryFindQuoteLineRects(target, entry.Quote, out var rects, out _, out var failReason);
            _ = Dispatcher.BeginInvoke(() =>
            {
                if (!_quoteMarks.TryGetValue(entry.OpinionId, out var cur) || !ReferenceEquals(cur, entry)) return;
                if (!string.Equals(entry.SessionId, _activeSessionId, StringComparison.Ordinal) || target != _activeTargetHwnd || _overlay?.IsPanelVisible != true || _lastImeState)
                {
                    entry.PendingStableRects = null;
                    entry.StableSinceUtc = null;
                    entry.HiddenByDriftAtUtc = DateTime.UtcNow;
                    if (entry.Visible)
                    {
                        entry.Visible = false;
                        entry.Hovered = false;
                        PushQuoteMarkPresence(entry, reverified: false, reason: "context_changed");
                        RefreshQuoteMarkLayer();
                        _crossStage?.Cancel("context_changed");
                    }
                    return;
                }
                if (!found)
                {
                    entry.PendingStableRects = null;
                    entry.StableSinceUtc = null;
                    entry.HiddenByDriftAtUtc = DateTime.UtcNow;
                    entry.Scrolling = failReason == "offscreen";
                    if (!isReverify)
                        Trace("halo", "quote_mark_missed", new { opinion_id = entry.OpinionId, quote_len = entry.Quote.Length, reason = failReason }, sessionId: entry.SessionId);
                    if (entry.Visible)
                    {
                        entry.Visible = false;
                        entry.Hovered = false;
                        PushQuoteMarkPresence(entry, reverified: false, reason: failReason);
                        RefreshQuoteMarkLayer();
                        _crossStage?.Cancel(failReason);
                    }
                    return;
                }
                bool drifted = entry.Visible && DesktopSense.HaveLineRectsDrifted(entry.Rects, rects, 4);
                if (drifted)
                {
                    entry.Visible = false;
                    entry.Hovered = false;
                    entry.Scrolling = true;
                    entry.HiddenByDriftAtUtc = DateTime.UtcNow;
                    entry.PendingStableRects = rects;
                    entry.StableSinceUtc = DateTime.UtcNow;
                    entry.Rects = rects;
                    PushQuoteMarkPresence(entry, reverified: false, reason: "scroll_or_relayout");
                    RefreshQuoteMarkLayer();
                    _crossStage?.Cancel("scroll_drift");
                    return;
                }
                bool wasVisible = entry.Visible;
                entry.Rects = rects;
                entry.Visible = true;
                entry.Scrolling = false;
                entry.HiddenByDriftAtUtc = null;
                entry.PendingStableRects = null;
                entry.StableSinceUtc = null;
                bool emitReverified = isReverify || entry.HasShownOnce;
                entry.HasShownOnce = true;
                RefreshQuoteMarkLayer();
                if (!wasVisible)
                {
                    Trace("halo", "quote_mark_shown", new { opinion_id = entry.OpinionId, quote_len = entry.Quote.Length, line_count = rects.Count, reverified = emitReverified }, sessionId: entry.SessionId);
                    PushQuoteMarkPresence(entry, reverified: emitReverified, reason: emitReverified ? "reverified" : "located");
                }
                if (playOutgoing && !emitReverified && panelCx.HasValue && panelCy.HasValue && _overlay.TryGetWindowRect(out var ovRc))
                {
                    var lastLine = rects[^1];
                    var fromPhys = new System.Windows.Point(lastLine.Right - Math.Min(44, (lastLine.Right - lastLine.Left) * 0.5), lastLine.Bottom + 4);
                    var (sx, sy) = _overlay.GetCurrentDpiScale();
                    var toPhys = CrossWindowStageWindow.ConvertPanelCssToScreenPhys(ovRc, sx, sy, panelCx.Value, panelCy.Value);
                    _crossStage?.Play("outgoing", fromPhys, toPhys, sx, sy);
                }
            });
        });
    }

    internal static bool StepHiddenQuoteStability(
        bool found,
        IReadOnlyList<OverlayWindow.NativeRect>? sampledRects,
        ref List<OverlayWindow.NativeRect>? pendingRects,
        ref DateTime? stableSinceUtc,
        DateTime nowUtc,
        double settleMs = 380.0,
        int tolerancePx = 4)
    {
        if (!found || sampledRects == null || sampledRects.Count == 0)
        {
            pendingRects = null;
            stableSinceUtc = null;
            return false;
        }
        if (pendingRects == null || stableSinceUtc == null || DesktopSense.HaveLineRectsDrifted(pendingRects, sampledRects, tolerancePx))
        {
            pendingRects = new List<OverlayWindow.NativeRect>(sampledRects);
            stableSinceUtc = nowUtc;
            return false;
        }
        return (nowUtc - stableSinceUtc.Value).TotalMilliseconds >= settleMs;
    }

    private void PollQuoteMarks()
    {
        if (_quoteMarks.IsEmpty || _overlay == null || !_overlay.IsPanelVisible || _activeTargetHwnd == IntPtr.Zero) return;
        if (_lastImeState)
        {
            HideAllQuoteMarks("ime_composing", remove: false);
            _crossStage?.Cancel("ime_composing");
            return;
        }
        // 1. Cheap cursor hover hit-test against cached physical line rects.
        if (GetCursorPos(out var cursor))
        {
            foreach (var entry in _quoteMarks.Values)
            {
                if (!entry.Visible || entry.Rects.Count == 0) continue;
                bool over = false;
                foreach (var r in entry.Rects)
                {
                    if (cursor.X >= r.Left - 4 && cursor.X <= r.Right + 4 && cursor.Y >= r.Top - 4 && cursor.Y <= r.Bottom + 4)
                    {
                        over = true;
                        break;
                    }
                }
                if (over != entry.Hovered)
                {
                    entry.Hovered = over;
                    PushQuoteMarkPresence(entry, reverified: true, reason: over ? "hover_enter" : "hover_leave");
                }
            }
        }
        // 2. Throttled UIA re-verification (~320ms visible & continuous hidden sampling; restore only after 380ms continuous stability).
        // No permanent low-level hooks.
        var now = DateTime.UtcNow;
        if ((now - _lastQuoteVerifyUtc).TotalMilliseconds < 320) return;
        if (Interlocked.CompareExchange(ref _quoteVerifyInFlight, 1, 0) != 0) return;
        _lastQuoteVerifyUtc = now;
        var snapshot = _quoteMarks.Values.ToArray();
        var target = _activeTargetHwnd;
        _ = Task.Run(() =>
        {
            try
            {
                foreach (var entry in snapshot)
                {
                    if (!_quoteMarks.TryGetValue(entry.OpinionId, out var cur) || !ReferenceEquals(cur, entry)) continue;
                    bool ok = DesktopSense.TryFindQuoteLineRects(target, entry.Quote, out var rects, out _, out var failReason);
                    var sampleUtc = DateTime.UtcNow;
                    _ = Dispatcher.BeginInvoke(() =>
                    {
                        if (!_quoteMarks.TryGetValue(entry.OpinionId, out var live) || !ReferenceEquals(live, entry)) return;
                        if (_lastImeState || target != _activeTargetHwnd || _overlay?.IsPanelVisible != true) return;
                        if (!ok)
                        {
                            live.PendingStableRects = null;
                            live.StableSinceUtc = null;
                            live.HiddenByDriftAtUtc ??= sampleUtc;
                            if (live.Visible)
                            {
                                live.Visible = false;
                                live.Hovered = false;
                                live.Scrolling = true;
                                PushQuoteMarkPresence(live, reverified: false, reason: failReason);
                                RefreshQuoteMarkLayer();
                                _crossStage?.Cancel(failReason);
                            }
                        }
                        else if (live.Visible)
                        {
                            if (DesktopSense.HaveLineRectsDrifted(live.Rects, rects, 4))
                            {
                                live.Visible = false;
                                live.Hovered = false;
                                live.Scrolling = true;
                                live.HiddenByDriftAtUtc = sampleUtc;
                                live.PendingStableRects = new List<OverlayWindow.NativeRect>(rects);
                                live.StableSinceUtc = sampleUtc;
                                live.Rects = rects;
                                PushQuoteMarkPresence(live, reverified: false, reason: "scroll_or_relayout");
                                RefreshQuoteMarkLayer();
                                _crossStage?.Cancel("scroll_drift");
                            }
                        }
                        else
                        {
                            var pending = live.PendingStableRects;
                            var since = live.StableSinceUtc;
                            bool settled = StepHiddenQuoteStability(true, rects, ref pending, ref since, sampleUtc, 380.0, 4);
                            live.PendingStableRects = pending;
                            live.StableSinceUtc = since;
                            if (settled)
                            {
                                live.Rects = rects;
                                live.Visible = true;
                                live.Scrolling = false;
                                live.HiddenByDriftAtUtc = null;
                                live.PendingStableRects = null;
                                live.StableSinceUtc = null;
                                live.HasShownOnce = true;
                                RefreshQuoteMarkLayer();
                                Trace("halo", "quote_mark_reverified", new { opinion_id = live.OpinionId, line_count = live.Rects.Count }, sessionId: live.SessionId);
                                PushQuoteMarkPresence(live, reverified: true, reason: "reverified");
                            }
                        }
                    });
                }
            }
            finally
            {
                Interlocked.Exchange(ref _quoteVerifyInFlight, 0);
            }
        });
    }

    internal static bool ShouldAllowCrossThreadPlay(
        string kind,
        bool shuttingDown,
        bool panelVisible,
        bool hasTargetHwnd,
        bool imeComposing,
        bool foregroundAllowed,
        string activeSessionId,
        string reqSessionId,
        bool markExists = false,
        bool markVisible = false,
        bool markHasRects = false,
        string markSessionId = "",
        string markRevision = "",
        string reqRevision = "",
        string markBindGen = "",
        string reqBindGen = "",
        bool hasVerifiedReturn = false,
        string retSessionId = "",
        string retClientReqId = "",
        string reqClientReqId = "",
        bool retStillUndoable = false,
        double retAgeMs = double.MaxValue)
    {
        if (shuttingDown || !panelVisible || !hasTargetHwnd || imeComposing || !foregroundAllowed)
            return false;
        if (!string.IsNullOrEmpty(reqSessionId) && !string.Equals(reqSessionId, activeSessionId, StringComparison.Ordinal))
            return false;
        if (string.Equals(kind, "outgoing", StringComparison.OrdinalIgnoreCase))
        {
            if (!markExists || !markVisible || !markHasRects) return false;
            if (!string.Equals(markSessionId, activeSessionId, StringComparison.Ordinal)) return false;
            if (!string.IsNullOrEmpty(reqRevision) && !string.Equals(reqRevision, markRevision, StringComparison.Ordinal)) return false;
            if (!string.IsNullOrEmpty(reqBindGen) && !string.Equals(reqBindGen, markBindGen, StringComparison.Ordinal)) return false;
            return true;
        }
        if (string.Equals(kind, "return", StringComparison.OrdinalIgnoreCase))
        {
            if (!hasVerifiedReturn || !retStillUndoable || retAgeMs > 2500.0) return false;
            if (!string.Equals(retSessionId, activeSessionId, StringComparison.Ordinal)) return false;
            if (!string.IsNullOrEmpty(reqClientReqId) && !string.Equals(reqClientReqId, retClientReqId, StringComparison.Ordinal)) return false;
            return true;
        }
        return false;
    }

    private void HandlePlayCrossThread(JsonElement spec)
    {
        if (_crossStage == null || _overlay == null) return;
        string kind = spec.TryGetProperty("kind", out var kp) && kp.ValueKind == JsonValueKind.String ? (kp.GetString() ?? "outgoing") : "outgoing";
        string reqSid = spec.TryGetProperty("session_id", out var sidEl) && sidEl.ValueKind == JsonValueKind.String ? (sidEl.GetString() ?? "") : "";
        string reqOid = spec.TryGetProperty("opinion_id", out var oidEl) && oidEl.ValueKind == JsonValueKind.String ? (oidEl.GetString() ?? "") : "";
        string reqRev = spec.TryGetProperty("revision", out var revEl) && revEl.ValueKind == JsonValueKind.String ? (revEl.GetString() ?? "") : "";
        string reqBgen = spec.TryGetProperty("bind_gen", out var bgEl) ? (bgEl.ValueKind == JsonValueKind.String ? (bgEl.GetString() ?? "") : bgEl.ToString()) : "";
        string reqClientId = spec.TryGetProperty("client_req_id", out var crEl) && crEl.ValueKind == JsonValueKind.String ? (crEl.GetString() ?? "") : "";
        bool reduced = spec.TryGetProperty("reduced_motion", out var rm) && rm.ValueKind == JsonValueKind.True;
        double? dur = spec.TryGetProperty("duration_ms", out var dm) && dm.ValueKind == JsonValueKind.Number ? dm.GetDouble() : null;
        if (!_overlay.TryGetWindowRect(out var ovRc)) return;
        var (sx, sy) = _overlay.GetCurrentDpiScale();

        System.Windows.Point? ParsePoint(string screenKey, string cssKey)
        {
            if (spec.TryGetProperty(screenKey, out var sp) && sp.ValueKind == JsonValueKind.Object
                && sp.TryGetProperty("x", out var sxp) && sp.TryGetProperty("y", out var syp)
                && sxp.ValueKind == JsonValueKind.Number && syp.ValueKind == JsonValueKind.Number)
                return new System.Windows.Point(sxp.GetDouble(), syp.GetDouble());
            if (spec.TryGetProperty(cssKey, out var cp) && cp.ValueKind == JsonValueKind.Object
                && cp.TryGetProperty("x", out var cxp) && cp.TryGetProperty("y", out var cyp)
                && cxp.ValueKind == JsonValueKind.Number && cyp.ValueKind == JsonValueKind.Number)
                return CrossWindowStageWindow.ConvertPanelCssToScreenPhys(ovRc, sx, sy, cxp.GetDouble(), cyp.GetDouble());
            return null;
        }

        var fromPhys = ParsePoint("from_screen", "from_panel_css");
        var toPhys = ParsePoint("to_screen", "to_panel_css");
        if (fromPhys == null || toPhys == null) return;

        System.Windows.Media.Color[]? palette = null;
        if (spec.TryGetProperty("colors", out var cols) && cols.ValueKind == JsonValueKind.Array)
        {
            var list = new List<System.Windows.Media.Color>();
            foreach (var c in cols.EnumerateArray())
            {
                if (c.ValueKind == JsonValueKind.String)
                    list.Add(ParseHexAccent(c.GetString()));
            }
            if (list.Count > 0) palette = list.ToArray();
        }
        Dispatcher.BeginInvoke(() =>
        {
            var target = _activeTargetHwnd;
            var fg = NativeBox.GetForegroundWindow();
            bool imeNow = _lastImeState || (target != IntPtr.Zero && NativeBox.IsImeComposing(target));
            bool fgOk = target != IntPtr.Zero && (fg == target || IsOwnOrOverlayWindow(fg));
            bool markExists = !string.IsNullOrEmpty(reqOid) && _quoteMarks.TryGetValue(reqOid, out _);
            QuoteMarkEntry? mark = null;
            if (markExists) _quoteMarks.TryGetValue(reqOid, out mark);
            var vr = _lastVerifiedReturn;
            bool retUndoOk = vr != null && _undoMap.ContainsKey(vr.ReceiptId);
            double retAgeMs = vr != null ? (DateTime.UtcNow - vr.VerifiedAtUtc).TotalMilliseconds : double.MaxValue;

            bool allowed = ShouldAllowCrossThreadPlay(
                kind,
                _shuttingDown,
                _overlay?.IsPanelVisible == true,
                target != IntPtr.Zero,
                imeNow,
                fgOk,
                _activeSessionId,
                reqSid,
                markExists: mark != null,
                markVisible: mark?.Visible == true,
                markHasRects: mark?.Rects.Count > 0,
                markSessionId: mark?.SessionId ?? "",
                markRevision: mark?.Revision ?? "",
                reqRevision: reqRev,
                markBindGen: mark?.BindGen ?? "",
                reqBindGen: reqBgen,
                hasVerifiedReturn: vr != null,
                retSessionId: vr?.SessionId ?? "",
                retClientReqId: vr?.ClientReqId ?? "",
                reqClientReqId: reqClientId,
                retStillUndoable: retUndoOk,
                retAgeMs: retAgeMs);
            if (!allowed)
            {
                Trace("halo", "cross_thread_rejected", new { kind, session_id = reqSid, opinion_id = reqOid, revision = reqRev, bind_gen = reqBgen, client_req_id = reqClientId, ime = imeNow, fg_ok = fgOk });
                return;
            }
            _playingCrossKind = kind;
            _crossStage?.Play(kind, fromPhys.Value, toPhys.Value, sx, sy, dur, palette, reduced);
        });
    }

    private int ClearQuoteHighlight(string reason = "ui_clear")
    {
        int next = Interlocked.Increment(ref _highlightSeq);
        if (_quoteHalo?.IsShowing == true)
            Trace("halo", "halo_cleared", new { reason });
        if (Dispatcher.CheckAccess())
            _quoteHalo?.HideImmediately();
        else
            _ = Dispatcher.BeginInvoke(() => _quoteHalo?.HideImmediately());
        return next;
    }

    private void EmitGhostStatus(string sessionId, string opinionId, string revision, int seq, bool shown, string reason)
    {
        var obj = new
        {
            type = "ghost_status",
            session_id = sessionId ?? "",
            opinion_id = opinionId ?? "",
            revision = revision ?? "",
            seq,
            shown,
            reason = reason ?? "",
        };
        _ws?.Broadcast(JsonSerializer.Serialize(obj));
    }

    private void InitTransientSurfaces()
    {
        _quoteHalo = new QuoteHaloWindow();
        _quoteMarkLayer = new QuoteMarkLayerWindow();
        _crossStage = new CrossWindowStageWindow();
        _inputGuard = new LowLevelInputGuard(
            shouldConsumeTab: () => false,
            onTabAccepted: () => { },
            onKeyDismiss: () => { },
            onWheelDismiss: () => _ = Dispatcher.BeginInvoke(() => InvalidateTransientSurfaces(ghostOnly: false, haloReason: "wheel")),
            onHaloDismiss: () =>
            {
                Interlocked.Increment(ref _highlightSeq);
                Trace("halo", "halo_cleared", new { reason = "drag_or_click" });
                _ = Dispatcher.BeginInvoke(() => _quoteHalo?.HideImmediately());
            });

        void SyncHooks()
        {
            bool needHalo = _quoteHalo?.IsShowing == true;
            _inputGuard?.SetActive(false, needHalo, needHalo);
        }
        _quoteHalo.VisibilityStateChanged += _ => SyncHooks();
    }

    private void HandleQuoteHighlightRequest(string quote)
    {
        if (string.IsNullOrWhiteSpace(quote) || _activeTargetHwnd == IntPtr.Zero || _overlay?.IsPanelVisible != true) return;
        int seq = Interlocked.Increment(ref _highlightSeq);
        var target = _activeTargetHwnd;
        var sid = _activeSessionId;
        Trace("halo", "halo_request", new { seq, quote_len = quote.Length, text = quote }, sessionId: sid);
        Task.Run(() =>
        {
            if (DesktopSense.TryFindQuoteRect(target, quote, out var rect))
            {
                _ = Dispatcher.BeginInvoke(() =>
                {
                    if (seq != Volatile.Read(ref _highlightSeq)) return;
                    if (sid != _activeSessionId || target != _activeTargetHwnd) return;
                    if (_overlay?.IsPanelVisible != true) return;
                    if (NativeBox.IsImeComposing(target)) return;
                    var fg = NativeBox.GetForegroundWindow();
                    if (fg == target || IsOwnOrOverlayWindow(fg))
                    {
                        _quoteHalo?.FlashAt(rect);
                        Trace("halo", "halo_shown", new { seq, rect = new { left = rect.Left, top = rect.Top, right = rect.Right, bottom = rect.Bottom } }, sessionId: sid);
                    }
                    else
                    {
                        Trace("halo", "halo_missed", new { seq, reason = "foreground_changed" }, sessionId: sid);
                    }
                });
            }
            else
            {
                Trace("halo", "halo_missed", new { seq, reason = "not_found_or_ambiguous" }, sessionId: sid);
            }
        });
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
            EmitReceipt("", "", "review_draft", false, false, "正在输入拼音/选字，请确认上屏后再审阅草稿", _activeSessionId, reason: "ime_composing");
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

    private void SendModelControl()
    {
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
        if (_crossStage?.IsPlaying == true)
        {
            var fgNow = NativeBox.GetForegroundWindow();
            if (ime || (fgNow != _activeTargetHwnd && !IsOwnOrOverlayWindow(fgNow)))
            {
                _playingCrossKind = "";
                _crossStage.Cancel("foreground_or_ime");
            }
        }
        PollQuoteMarks();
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
            if (EnsureTaskRoutesNormalized())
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
                        if (sid != _activeSessionId)
                        {
                            _activeSessionId = sid;
                            _undoMap.Clear();
                            _ = Dispatcher.BeginInvoke(() => InvalidateTransientSurfaces(ghostOnly: false, haloReason: "session_switch"));
                        }
                    }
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
                        {
                            if (_lastVerifiedReturn is { } vr && string.Equals(vr.SessionId, rsid, StringComparison.Ordinal))
                                _lastVerifiedReturn = null;
                            _ = Dispatcher.BeginInvoke(() =>
                            {
                                _playingCrossKind = "";
                                _crossStage?.Cancel("session_retired");
                                HideAllQuoteMarks("session_retired", remove: true, onlySessionId: rsid);
                            });
                        }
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
                    EmitReceipt("", "", "review_draft", false, false, "正在输入拼音/选字，请确认上屏后再审阅草稿", _activeSessionId, reason: "ime_composing");
                    return;
                }
                Trace("ui", "ui_message", new { msg_type = "review_draft", session_id = _activeSessionId });
                SendToCore(new { type = "review_draft", session_id = _activeSessionId });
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
        string adoptSid = _activeSessionId;
        int mySeq = Interlocked.Increment(ref _adoptSeq);
        _lastVerifiedReturn = null;
        Dispatcher.BeginInvoke(() =>
        {
            _playingCrossKind = "";
            _crossStage?.Cancel("new_adopt");
        });

        if (!string.IsNullOrEmpty(expectedSid) && !string.Equals(expectedSid, adoptSid, StringComparison.Ordinal))
        {
            EmitReceipt(rid, oid, "adopt", false, false, "当前已切换会话，保留原稿未写入", expectedSid, source, reason: "session_switched", clientReqId: clientReqId, revision: revision);
            return;
        }

        var swAdopt = Stopwatch.StartNew();
        Trace("adopt", "adopt_start", new { receipt_id = rid, mode, source, text_len = text.Length, text, client_req_id = clientReqId, revision }, sessionId: adoptSid, opinionId: oid);
        Anchor? anchor = _lastAnchor;
        var panel = _overlay?.Handle ?? IntPtr.Zero;
        if (anchor == null)
        {
            Trace("adopt", "adopt_result", new { receipt_id = rid, mode, ok = false, can_undo = false, via_paste = false, rich = false, elapsed_ms = swAdopt.ElapsedMilliseconds, reason = "no_anchor", message = "未定位到目标输入框", text }, sessionId: adoptSid, opinionId: oid);
            EmitReceipt(rid, oid, "adopt", false, false, "未定位到目标输入框", adoptSid, source, reason: "no_anchor", clientReqId: clientReqId, revision: revision);
            return;
        }
        var fg = NativeBox.GetForegroundWindow();
        if (fg != anchor.Window && !IsOwnOrOverlayWindow(fg))
        {
            Trace("adopt", "adopt_result", new { receipt_id = rid, mode, source, ok = false, can_undo = false, via_paste = false, rich = false, elapsed_ms = swAdopt.ElapsedMilliseconds, reason = "left_window", message = "当前已离开原对话窗口，保留原稿未写入", text }, sessionId: adoptSid, opinionId: oid);
            EmitReceipt(rid, oid, "adopt", false, false, "当前已离开原对话窗口，保留原稿未写入", adoptSid, source, reason: "left_window", clientReqId: clientReqId, revision: revision);
            return;
        }
        if (NativeBox.IsImeComposing(anchor.Window))
        {
            const string imeMsg = "正在输入拼音/选字，请确认上屏后再采纳";
            Trace("adopt", "adopt_result", new { receipt_id = rid, mode, source, ok = false, can_undo = false, via_paste = false, rich = false, elapsed_ms = swAdopt.ElapsedMilliseconds, reason = "ime_composing", message = imeMsg, text }, sessionId: adoptSid, opinionId: oid);
            EmitReceipt(rid, oid, "adopt", false, false, imeMsg, adoptSid, source, reason: "ime_composing", clientReqId: clientReqId, revision: revision);
            return;
        }
        Task.Run(() =>
        {
            if (NativeBox.IsImeComposing(anchor.Window))
            {
                const string imeMsg = "正在输入拼音/选字，请确认上屏后再采纳";
                Trace("adopt", "adopt_result", new { receipt_id = rid, mode, source, ok = false, can_undo = false, via_paste = false, rich = false, elapsed_ms = swAdopt.ElapsedMilliseconds, reason = "ime_composing", message = imeMsg, text }, sessionId: adoptSid, opinionId: oid);
                EmitReceipt(rid, oid, "adopt", false, false, imeMsg, adoptSid, source, reason: "ime_composing", clientReqId: clientReqId, revision: revision);
                return;
            }
            string reason = "";
            var change = _draftBridge.Apply(anchor, panel, text, null, CancellationToken.None, mode, onReason: r => reason = r);
            if (change != null)
            {
                _undoMap[rid] = new UndoEntry(change, adoptSid, oid);
                string okMsg = mode == "replace" ? "已改写并可撤回" : (source == "completion" ? "已补写并可撤回" : "已追加并可撤回");
                string draftVer = ComputeShortSha256(change.After);
                int appStart = Math.Min(change.Before.Length, change.After.Length);
                int appLen = Math.Max(0, change.After.Length - appStart);
                Trace("adopt", "adopt_result", new
                {
                    receipt_id = rid, mode, source, ok = true, can_undo = true,
                    via_paste = change.ViaPaste, rich = change.Rich,
                    elapsed_ms = swAdopt.ElapsedMilliseconds, reason = "", message = okMsg,
                    before = change.Before, after = change.After, text,
                    client_req_id = clientReqId, revision, draft_version = draftVer,
                }, sessionId: adoptSid, opinionId: oid);
                // Synchronous immediate receipt — never blocked on landing locator or animations.
                EmitReceipt(rid, oid, "adopt", true, true, okMsg, adoptSid, source,
                    clientReqId: clientReqId, revision: revision, draftVersion: draftVer,
                    appendedStart: appStart, appendedLength: appLen);
                Dispatcher.BeginInvoke(() => _overlay?.SetFocusMode(false));

                // Asynchronous graded landing probe (M2). Frontend triggers playCrossThread itself after receiving both events.
                _ = Task.Run(() =>
                {
                    var composerRect = new OverlayWindow.NativeRect
                    {
                        Left = change.Next.X,
                        Top = change.Next.Y,
                        Right = change.Next.Right,
                        Bottom = change.Next.Bottom,
                    };
                    bool hasComposer = composerRect.Right > composerRect.Left && composerRect.Bottom > composerRect.Top;
                    bool staleOrCancelled = false;
                    string cancelReason = "";
                    if (mySeq != Volatile.Read(ref _adoptSeq) || !string.Equals(adoptSid, _activeSessionId, StringComparison.Ordinal))
                    {
                        staleOrCancelled = true;
                        cancelReason = "superseded";
                    }
                    else if (NativeBox.IsImeComposing(change.Next.Window))
                    {
                        staleOrCancelled = true;
                        cancelReason = "ime_composing";
                    }
                    else
                    {
                        var curFg = NativeBox.GetForegroundWindow();
                        if (curFg != change.Next.Window && !IsOwnOrOverlayWindow(curFg))
                        {
                            staleOrCancelled = true;
                            cancelReason = "foreground_changed";
                        }
                        else
                        {
                            var recheck = NativeBox.Resolve(change.Next.Window, read: true, sidebar: true, focused: false, expected: change.Next, out _);
                            if (recheck == null || !DraftEdit.Same(recheck.Text ?? "", change.Next.Text ?? ""))
                            {
                                staleOrCancelled = true;
                                cancelReason = "draft_edited";
                            }
                        }
                    }

                    List<OverlayWindow.NativeRect> lineRects = new();
                    bool hasLines = false;
                    if (!staleOrCancelled)
                    {
                        hasLines = DesktopSense.TryFindAppendedLineRects(change.Next.Window, composerRect, text, out lineRects, expectedAnchor: change.Next);
                    }
                    var (precision, cancelled, landReason) = CrossWindowStageWindow.ClassifyAdoptLanding(
                        staleOrCancelled, swAdopt.ElapsedMilliseconds, hasLines, hasComposer);
                    if (staleOrCancelled && !string.IsNullOrEmpty(cancelReason))
                        landReason = cancelReason;
                    if (!cancelled && precision != "none" && mySeq == Volatile.Read(ref _adoptSeq))
                    {
                        _lastVerifiedReturn = new VerifiedReturnLanding(
                            adoptSid, clientReqId, rid, draftVer, change.Next.Text ?? "", change.Next.Window, DateTime.UtcNow);
                    }
                    else
                    {
                        if (mySeq == Volatile.Read(ref _adoptSeq))
                            _lastVerifiedReturn = null;
                        Dispatcher.BeginInvoke(() =>
                        {
                            if (string.Equals(_playingCrossKind, "return", StringComparison.OrdinalIgnoreCase))
                            {
                                _playingCrossKind = "";
                                _crossStage?.Cancel(landReason);
                            }
                        });
                    }
                    double dpiSx = 1.0;
                    try { Dispatcher.Invoke(() => { if (_overlay != null) dpiSx = _overlay.GetCurrentDpiScale().ScaleX; }); } catch { }
                    var landingObj = new
                    {
                        type = "adopt_landing",
                        session_id = adoptSid,
                        opinion_id = oid,
                        revision,
                        receipt_id = rid,
                        client_req_id = clientReqId,
                        draft_version = draftVer,
                        precision,
                        cancelled,
                        reason = landReason,
                        composer_rect = hasComposer ? new { left = composerRect.Left, top = composerRect.Top, right = composerRect.Right, bottom = composerRect.Bottom } : null,
                        line_rects = hasLines ? lineRects.Select(r => new { left = r.Left, top = r.Top, right = r.Right, bottom = r.Bottom }).ToArray() : Array.Empty<object>(),
                        dpi_scale = dpiSx,
                    };
                    _ws?.Broadcast(JsonSerializer.Serialize(landingObj));
                });
            }
            else
            {
                string failMsg = string.IsNullOrEmpty(reason) ? "原稿已变化，保留原内容" : reason;
                Trace("adopt", "adopt_result", new
                {
                    receipt_id = rid, mode, source, ok = false, can_undo = false,
                    via_paste = false, rich = false,
                    elapsed_ms = swAdopt.ElapsedMilliseconds, reason, message = failMsg, text,
                    client_req_id = clientReqId, revision,
                }, sessionId: adoptSid, opinionId: oid);
                EmitReceipt(rid, oid, "adopt", false, false, failMsg, adoptSid, source, reason: reason, clientReqId: clientReqId, revision: revision);
            }
        });
    }

    private void ExecuteUndo(JsonElement el)
    {
        string rid = el.GetProperty("receipt_id").GetString() ?? "";
        string oid = el.TryGetProperty("opinion_id", out var o) ? (o.GetString() ?? "") : "";
        _lastVerifiedReturn = null;
        Dispatcher.BeginInvoke(() =>
        {
            if (string.Equals(_playingCrossKind, "return", StringComparison.OrdinalIgnoreCase))
            {
                _playingCrossKind = "";
                _crossStage?.Cancel("undo");
            }
        });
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
            var undone = _draftBridge.Apply(entry.Change.Next, panel, "", entry.Change, CancellationToken.None, "append", onReason: r => reason = r);
            if (undone != null)
            {
                _undoMap.TryRemove(rid, out _);
                Trace("adopt", "undo_result", new
                {
                    receipt_id = rid, ok = true, can_undo = false,
                    via_paste = entry.Change.ViaPaste, rich = entry.Change.Rich,
                    elapsed_ms = swUndo.ElapsedMilliseconds, reason = "", message = "已逐字恢复原稿",
                    before = entry.Change.After, after = entry.Change.Before,
                }, sessionId: entry.SessionId, opinionId: oid);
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
                Trace("adopt", "undo_result", new
                {
                    receipt_id = rid, ok = false, can_undo = retryable,
                    via_paste = entry.Change.ViaPaste, rich = entry.Change.Rich,
                    elapsed_ms = swUndo.ElapsedMilliseconds, reason, message = msg,
                    before = entry.Change.After, after = entry.Change.Before,
                }, sessionId: entry.SessionId, opinionId: oid);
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
                    InvalidateTransientSurfaces(ghostOnly: true);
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
            InvalidateTransientSurfaces(ghostOnly: false, haloReason: "panel_hidden");
            return;
        }
        _sameTargetEmptySinceUtc = null;
        var box = snap.Composer;
        if (_lastVerifiedReturn is { } vr && (snap.Window != vr.TargetWindow || box == null || !DraftEdit.Same(box.Text ?? "", vr.AfterDisplayText)))
        {
            _lastVerifiedReturn = null;
            if (string.Equals(_playingCrossKind, "return", StringComparison.OrdinalIgnoreCase))
            {
                _playingCrossKind = "";
                Dispatcher.BeginInvoke(() => _crossStage?.Cancel("draft_edited"));
            }
        }
        bool targetChanged = snap.Window != _activeTargetHwnd;
        _activeTargetHwnd = snap.Window;
        if (targetChanged)
            InvalidateTransientSurfaces(ghostOnly: false, haloReason: "session_switch");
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

            // Verify JS host bridge exposes all v3 APIs (drag/reset/size/readingHeight + quote halo + M1/M3 quote marks & cross-thread + ghost continuation)
            var apiCheckJs = "Boolean(window.SecondLookHost && ['startDrag','resetPosition','setSize','requestReadingHeight','highlightQuote','clearHighlight','registerQuoteMark','unregisterQuoteMark','playCrossThread','cancelCrossThread','showGhost','hideGhost'].every(k => typeof window.SecondLookHost[k] === 'function'))";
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
                        && trAgy.TryGetProperty("draft", out _) && trAgy.TryGetProperty("consult", out _)
                        && trEl.TryGetProperty("Codex", out var trCdx) && trCdx.ValueKind == JsonValueKind.Object
                        && trCdx.TryGetProperty("realtime", out _) && trCdx.TryGetProperty("handin", out _)
                        && trCdx.TryGetProperty("draft", out _) && trCdx.TryGetProperty("consult", out _)
                        && mcEl.TryGetProperty("effective_routes", out var erEl) && erEl.ValueKind == JsonValueKind.Object
                        && catEl.TryGetProperty("AGY", out var agyCat) && agyCat.ValueKind == JsonValueKind.Array && agyCat.GetArrayLength() > 0
                        && catEl.TryGetProperty("Codex", out var cdxCat) && cdxCat.ValueKind == JsonValueKind.Array && cdxCat.GetArrayLength() > 0)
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
                                && collected.TryGetValue("AGY", out var cAgy) && cAgy.Count == 4
                                && collected.TryGetValue("Codex", out var cCdx) && cCdx.Count == 4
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

            // Verify quote match safety helper & ClearQuoteHighlight sequence invalidation
            var qView = new OverlayWindow.NativeRect { Left = 0, Top = 0, Right = 1000, Bottom = 800 };
            var qComposer = new OverlayWindow.NativeRect { Left = 100, Top = 650, Right = 900, Bottom = 760 };
            const string qFull = "这是完整的一段引用原文，必须逐字精确匹配。";
            string qPrefix = qFull[..12];
            bool qUniqueOk = DesktopSense.EvaluateQuoteMatch(
                qFull, qFull, 1,
                new OverlayWindow.NativeRect { Left = 120, Top = 200, Right = 480, Bottom = 240 },
                qView, qComposer, out var qClipped)
                && qClipped.Right - qClipped.Left == 360 && qClipped.Bottom - qClipped.Top == 40;
            bool qPrefixReject = !DesktopSense.EvaluateQuoteMatch(
                qFull, qPrefix, 1,
                new OverlayWindow.NativeRect { Left = 120, Top = 200, Right = 480, Bottom = 240 },
                qView, qComposer, out _);
            bool qEmptyReject = !DesktopSense.EvaluateQuoteMatch(
                "", "", 1,
                new OverlayWindow.NativeRect { Left = 120, Top = 200, Right = 480, Bottom = 240 },
                qView, qComposer, out _);
            bool qDupReject = !DesktopSense.EvaluateQuoteMatch(
                qFull, qFull, 2,
                new OverlayWindow.NativeRect { Left = 120, Top = 200, Right = 480, Bottom = 240 },
                qView, qComposer, out _);
            bool qComposerReject = !DesktopSense.EvaluateQuoteMatch(
                qFull, qFull, 1,
                new OverlayWindow.NativeRect { Left = 150, Top = 670, Right = 500, Bottom = 710 },
                qView, qComposer, out _);
            bool qOffscreenReject = !DesktopSense.EvaluateQuoteMatch(
                qFull, qFull, 1,
                new OverlayWindow.NativeRect { Left = 120, Top = 900, Right = 480, Bottom = 940 },
                qView, qComposer, out _);
            bool hasNestedCand = false;
            var nestedRect = default(OverlayWindow.NativeRect);
            var physBase = new OverlayWindow.NativeRect { Left = 100, Top = 314, Right = 520, Bottom = 333 };
            var physJitter = new OverlayWindow.NativeRect { Left = 102, Top = 315, Right = 523, Bottom = 335 };
            var physOther = new OverlayWindow.NativeRect { Left = 100, Top = 420, Right = 520, Bottom = 439 };
            bool qNestedDedupOk =
                DesktopSense.TryMergeUniqueQuoteCandidate(ref hasNestedCand, ref nestedRect, physBase)
                && DesktopSense.TryMergeUniqueQuoteCandidate(ref hasNestedCand, ref nestedRect, physBase)
                && DesktopSense.TryMergeUniqueQuoteCandidate(ref hasNestedCand, ref nestedRect, physJitter)
                && hasNestedCand;
            bool qDistinctDupRejectOk = !DesktopSense.TryMergeUniqueQuoteCandidate(ref hasNestedCand, ref nestedRect, physOther);
            int hlSeqBefore = Volatile.Read(ref _highlightSeq);
            int hlSeqAfter = ClearQuoteHighlight();
            bool qClearSeqOk = hlSeqAfter > hlSeqBefore && Volatile.Read(ref _highlightSeq) == hlSeqAfter;
            bool quoteMatchSafetyOk = qUniqueOk && qPrefixReject && qEmptyReject && qDupReject && qComposerReject && qOffscreenReject && qNestedDedupOk && qDistinctDupRejectOk && qClearSeqOk;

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

            // M0/M1/M2/M3 isolated math & contract assertions (zero desktop interference)
            var multiView = new OverlayWindow.NativeRect { Left = 0, Top = 0, Right = 1000, Bottom = 800 };
            var multiComp = new OverlayWindow.NativeRect { Left = 100, Top = 650, Right = 700, Bottom = 780 };
            var lineCandidates = new[]
            {
                new OverlayWindow.NativeRect { Left = 120, Top = 200, Right = 500, Bottom = 224 },
                new OverlayWindow.NativeRect { Left = 120, Top = 228, Right = 340, Bottom = 252 },
                new OverlayWindow.NativeRect { Left = 120, Top = 700, Right = 340, Bottom = 724 }, // inside composer -> filtered
                new OverlayWindow.NativeRect { Left = 120, Top = 900, Right = 340, Bottom = 924 }, // offscreen -> filtered
            };
            bool m1LinesOk = DesktopSense.EvaluateQuoteLineRects("测试跨行引用", "测试跨行引用", 1, lineCandidates, multiView, multiComp, out var clippedLines, out var m1Reason)
                && clippedLines.Count == 2 && m1Reason == ""
                && !DesktopSense.HaveLineRectsDrifted(clippedLines, new[] { lineCandidates[0], new OverlayWindow.NativeRect { Left = 122, Top = 229, Right = 340, Bottom = 253 } }, 4)
                && DesktopSense.HaveLineRectsDrifted(clippedLines, new[] { lineCandidates[0], new OverlayWindow.NativeRect { Left = 120, Top = 240, Right = 340, Bottom = 264 } }, 4)
                && !DesktopSense.EvaluateQuoteLineRects("重复引用", "重复引用", 2, new[] { lineCandidates[0] }, multiView, multiComp, out _, out var ambReason)
                && ambReason == "ambiguous";
            var vDesk = new OverlayWindow.NativeRect { Left = 0, Top = 0, Right = 3840, Bottom = 1080 };
            var stageBox = CrossWindowStageWindow.ComputeMinimalBounds(new System.Windows.Point(200, 300), new System.Windows.Point(900, 420), 56, vDesk);
            var mappedPhys = CrossWindowStageWindow.ConvertPanelCssToScreenPhys(new OverlayWindow.NativeRect { Left = 1000, Top = 100, Right = 1600, Bottom = 900 }, 1.5, 1.5, 80, 40);
            bool m3MathOk =
                stageBox.Left == 144 && stageBox.Top == 244 && stageBox.Right == 956 && stageBox.Bottom == 476
                && Math.Abs(mappedPhys.X - 1120.0) < 0.01 && Math.Abs(mappedPhys.Y - 160.0) < 0.01
                && CrossWindowStageWindow.ClassifyAdoptLanding(false, 200, true, true).Precision == "lines"
                && CrossWindowStageWindow.ClassifyAdoptLanding(false, 200, false, true).Precision == "composer"
                && CrossWindowStageWindow.ClassifyAdoptLanding(false, 200, false, false).Precision == "none"
                && CrossWindowStageWindow.ClassifyAdoptLanding(false, 1300, true, true).Cancelled
                && CrossWindowStageWindow.ClassifyAdoptLanding(true, 100, true, true).Cancelled;
            bool m0ControlNoWriteOk = !ShouldSaveOptionsOnControl(false) && ShouldSaveOptionsOnControl(true);
            bool crossGateOk =
                ShouldAllowCrossThreadPlay("outgoing", false, true, true, false, true, "s1", "s1", markExists: true, markVisible: true, markHasRects: true, markSessionId: "s1", markRevision: "r1", reqRevision: "r1", markBindGen: "bg1", reqBindGen: "bg1")
                && !ShouldAllowCrossThreadPlay("outgoing", false, true, true, false, true, "s1", "s1", markExists: true, markVisible: true, markHasRects: true, markSessionId: "s1", markRevision: "r1", reqRevision: "r2", markBindGen: "bg1", reqBindGen: "bg1")
                && !ShouldAllowCrossThreadPlay("outgoing", false, true, true, false, true, "s1", "s1", markExists: true, markVisible: true, markHasRects: true, markSessionId: "s1", markRevision: "r1", reqRevision: "r1", markBindGen: "bg1", reqBindGen: "bg2")
                && !ShouldAllowCrossThreadPlay("outgoing", false, true, true, true, true, "s1", "s1", markExists: true, markVisible: true, markHasRects: true, markSessionId: "s1", markRevision: "r1", reqRevision: "r1", markBindGen: "bg1", reqBindGen: "bg1")
                && !ShouldAllowCrossThreadPlay("outgoing", false, true, true, false, false, "s1", "s1", markExists: true, markVisible: true, markHasRects: true, markSessionId: "s1", markRevision: "r1", reqRevision: "r1", markBindGen: "bg1", reqBindGen: "bg1")
                && ShouldAllowCrossThreadPlay("return", false, true, true, false, true, "s1", "s1", hasVerifiedReturn: true, retSessionId: "s1", retClientReqId: "cr1", reqClientReqId: "cr1", retStillUndoable: true, retAgeMs: 120)
                && !ShouldAllowCrossThreadPlay("return", false, true, true, false, true, "s1", "s1", hasVerifiedReturn: true, retSessionId: "s1", retClientReqId: "cr1", reqClientReqId: "cr2", retStillUndoable: true, retAgeMs: 120)
                && !ShouldAllowCrossThreadPlay("return", false, true, true, false, true, "s1", "s1", hasVerifiedReturn: true, retSessionId: "s1", retClientReqId: "cr1", reqClientReqId: "cr1", retStillUndoable: false, retAgeMs: 120)
                && !ShouldAllowCrossThreadPlay("return", false, true, true, false, true, "s1", "s1", hasVerifiedReturn: true, retSessionId: "s1", retClientReqId: "cr1", reqClientReqId: "cr1", retStillUndoable: true, retAgeMs: 3000);
            // Continuous hidden scroll stability test: drifting or missing resets timer; only continuous >=380ms settles.
            List<OverlayWindow.NativeRect>? stPending = null;
            DateTime? stSince = null;
            var t0 = new DateTime(2026, 12, 23, 18, 0, 0, DateTimeKind.Utc);
            var rA = new[] { new OverlayWindow.NativeRect { Left = 10, Top = 100, Right = 200, Bottom = 124 } };
            var rB = new[] { new OverlayWindow.NativeRect { Left = 10, Top = 140, Right = 200, Bottom = 164 } };
            bool scrollStableOk =
                !StepHiddenQuoteStability(true, rA, ref stPending, ref stSince, t0)
                && !StepHiddenQuoteStability(true, rB, ref stPending, ref stSince, t0.AddMilliseconds(350)) // drifted -> reset timer!
                && !StepHiddenQuoteStability(true, rB, ref stPending, ref stSince, t0.AddMilliseconds(600)) // only 250ms since rB
                && !StepHiddenQuoteStability(false, null, ref stPending, ref stSince, t0.AddMilliseconds(700)) // missing -> reset
                && !StepHiddenQuoteStability(true, rB, ref stPending, ref stSince, t0.AddMilliseconds(800)) // restart timer
                && StepHiddenQuoteStability(true, rB, ref stPending, ref stSince, t0.AddMilliseconds(1200)); // settled 400ms >= 380ms
            // Zero-offset UIA Text-node fallback tests (defeats Electron/Chromium FindText offset bug safely)
            var tnView = new OverlayWindow.NativeRect { Left = 0, Top = 0, Right = 1920, Bottom = 1032 };
            var tnComp = new OverlayWindow.NativeRect { Left = 200, Top = 860, Right = 1200, Bottom = 1000 };
            var tnNodesOk = new (string Name, OverlayWindow.NativeRect Rect, bool IsOffscreen)[]
            {
                ("随刷新自动执行一次 render 同步台账与上下文索引", new OverlayWindow.NativeRect { Left = 300, Top = 240, Right = 780, Bottom = 262 }, false),
                ("这是输入框里同一句话", new OverlayWindow.NativeRect { Left = 300, Top = 900, Right = 620, Bottom = 922 }, false),
                ("离屏历史段落", new OverlayWindow.NativeRect { Left = 300, Top = 1400, Right = 620, Bottom = 1422 }, false),
                ("重复短句", new OverlayWindow.NativeRect { Left = 300, Top = 300, Right = 420, Bottom = 322 }, false),
                ("重复短句", new OverlayWindow.NativeRect { Left = 300, Top = 420, Right = 420, Bottom = 442 }, false),
                ("同节点出现一次短句，然后又同节点出现一次短句", new OverlayWindow.NativeRect { Left = 300, Top = 500, Right = 760, Bottom = 522 }, false),
            };
            bool tnFallbackOk =
                DesktopSense.EvaluateUniqueTextNodeCandidate("随刷新自动执行一次 `render` 同步台账与上下文索引", tnNodesOk, tnView, tnComp, out var tnRects, out var tnR1)
                && tnRects.Count == 1 && tnRects[0].Top == 240 && tnR1 == ""
                && !DesktopSense.EvaluateUniqueTextNodeCandidate("重复短句", tnNodesOk, tnView, tnComp, out _, out var tnR2) && tnR2 == "ambiguous"
                && !DesktopSense.EvaluateUniqueTextNodeCandidate("同节点出现一次短句", tnNodesOk, tnView, tnComp, out _, out var tnR2b) && tnR2b == "ambiguous"
                && !DesktopSense.EvaluateUniqueTextNodeCandidate("这是输入框里同一句话", tnNodesOk, tnView, tnComp, out _, out var tnR3) && tnR3 == "in_composer"
                && !DesktopSense.EvaluateUniqueTextNodeCandidate("离屏历史段落", tnNodesOk, tnView, tnComp, out _, out var tnR4) && tnR4 == "offscreen";
            bool loftM0ToM3Ok = m1LinesOk && m3MathOk && m0ControlNoWriteOk && crossGateOk && scrollStableOk && tnFallbackOk;
            result["loft_m0_m3_ok"] = loftM0ToM3Ok;

            // Multi-composer binding, AGY Document URL/title fallback, and multi-composer quote exclusion assertions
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
            var splitComps = new[]
            {
                new OverlayWindow.NativeRect { Left = 100, Top = 860, Right = 760, Bottom = 980 },
                new OverlayWindow.NativeRect { Left = 840, Top = 860, Right = 1500, Bottom = 980 },
            };
            var splitNodes = new (string Name, OverlayWindow.NativeRect Rect, bool IsOffscreen)[]
            {
                ("主会话聊天正文句", new OverlayWindow.NativeRect { Left = 140, Top = 220, Right = 480, Bottom = 244 }, false),
                ("主会话输入框草稿", new OverlayWindow.NativeRect { Left = 140, Top = 900, Right = 480, Bottom = 924 }, false),
                ("子Agent输入框草稿", new OverlayWindow.NativeRect { Left = 880, Top = 900, Right = 1220, Bottom = 924 }, false),
            };
            bool multiComposerExcludeOk =
                DesktopSense.EvaluateUniqueTextNodeCandidate("主会话聊天正文句", splitNodes, tnView, splitComps, out var spRects, out var spR1)
                && spRects.Count == 1 && spR1 == ""
                && !DesktopSense.EvaluateUniqueTextNodeCandidate("主会话输入框草稿", splitNodes, tnView, splitComps, out _, out var spR2) && spR2 == "in_composer"
                && !DesktopSense.EvaluateUniqueTextNodeCandidate("子Agent输入框草稿", splitNodes, tnView, splitComps, out _, out var spR3) && spR3 == "in_composer";
            bool multiComposerBindingOk = multiComposerPickOk && agyDocTitleOk && multiComposerExcludeOk;
            result["multi_composer_binding_ok"] = multiComposerBindingOk;

            string dirtyUrl = "https://secondlook.local/index.html?port=51234&token=SECRET_TOK_XYZ";
            string sFile = OverlayWindow.SanitizeJsErrorFilename(dirtyUrl);
            string sStack = OverlayWindow.SanitizeJsErrorText($"TypeError: boom\n    at drawSilk ({dirtyUrl}:4161:11)");
            string sMsg = OverlayWindow.SanitizeJsErrorText($"Failed to load {dirtyUrl} and token=RAW_TOK");
            bool jsErrSanitizeOk =
                sFile == "index.html"
                && !sStack.Contains("SECRET_TOK_XYZ", StringComparison.Ordinal)
                && !sStack.Contains("port=51234", StringComparison.Ordinal)
                && sStack.Contains("index.html:4161:11", StringComparison.Ordinal)
                && !sMsg.Contains("SECRET_TOK_XYZ", StringComparison.Ordinal)
                && !sMsg.Contains("RAW_TOK", StringComparison.Ordinal);
            result["js_error_sanitized_ok"] = jsErrSanitizeOk;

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
            result["quote_match_safety_ok"] = quoteMatchSafetyOk;
            result["quote_match_safety_detail"] = new
            {
                unique_ok = qUniqueOk,
                prefix_reject = qPrefixReject,
                empty_reject = qEmptyReject,
                dup_reject = qDupReject,
                composer_reject = qComposerReject,
                offscreen_reject = qOffscreenReject,
                nested_dedup_ok = qNestedDedupOk,
                distinct_dup_reject_ok = qDistinctDupRejectOk,
                clear_seq_ok = qClearSeqOk,
            };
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
                && statePreservedAfterReload && draftProofOk && placeholderEmptyOk && imeGuardOk && quoteMatchSafetyOk && loftM0ToM3Ok && multiComposerBindingOk && jsErrSanitizeOk && v2ModelConfigOk && taskRouteConfigOk && receiptSessionIdOk && traceLogOk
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
        var win = new TaskRouteWindow(current, currentApis, ReadCombinedModelCatalog(), (savedRoutes, savedApis) =>
        {
            _options.PlatformTaskRoutes = savedRoutes;
            _options.CustomApis = savedApis;
            EnsureTaskRoutesNormalized();
            EnsureCustomApisNormalized();
            SendModelControl();
            Trace("lifecycle", "tray_action", new
            {
                action = "save_task_routes",
                task_routes = BuildTaskRoutesPayload(),
                custom_apis = BuildCustomApisPayload(includeSecret: false),
            });
        });
        win.Closed += (_, _) => { if (ReferenceEquals(_taskRouteWin, win)) _taskRouteWin = null; };
        _taskRouteWin = win;
        win.Show();
        win.Activate();
    }

    private void SetupTray()
    {
        var menu = new ContextMenuStrip();
        menu.Items.Add("打开另想讨论 (Ctrl+Alt+L / J)", null, (_, _) => { Trace("lifecycle", "tray_action", new { action = "open_consult" }); Dispatcher.Invoke(() => _overlay?.OpenConsult()); });
        menu.Items.Add("审阅当前草稿 (Ctrl+Alt+K)", null, (_, _) => { Trace("lifecycle", "tray_action", new { action = "review_draft" }); Dispatcher.Invoke(TriggerReviewDraft); });
        menu.Items.Add("任务路由配置…", null, (_, _) => { Trace("lifecycle", "tray_action", new { action = "open_task_routes" }); Dispatcher.Invoke(OpenTaskRouteWindow); });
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
        _tray = new NotifyIcon { Icon = System.Drawing.SystemIcons.Application, Text = "另想 v3", ContextMenuStrip = menu, Visible = true };
    }

    private void CleanupResources()
    {
        _shuttingDown = true;
        Trace("lifecycle", "host_exit", new { self_test = _selfTest, dropped_logs = _trace?.DroppedCount ?? 0 });
        _pollTimer?.Stop();
        _presenceTimer?.Stop();
        _backdropTimer?.Stop();
        _inputGuard?.Dispose();
        _inputGuard = null;
        try { _quoteHalo?.Close(); } catch { }
        try { _quoteMarkLayer?.Close(); } catch { }
        try { _crossStage?.Close(); } catch { }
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
        try { if (_coreProc is { HasExited: false }) _coreProc.Kill(true); } catch { }
        _trace?.FlushAndDispose(500);
        _trace = null;
    }

    protected override void OnExit(ExitEventArgs e)
    {
        CleanupResources();
        base.OnExit(e);
    }
}
