using System;
using System.Collections.Generic;
using System.Drawing;
using System.IO;
using System.Runtime.InteropServices;
using System.Text.Json;
using System.Text.RegularExpressions;
using System.Threading.Tasks;
using System.Windows;
using System.Windows.Interop;
using System.Windows.Media;
using System.Windows.Threading;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.Wpf;

namespace SecondLook;

internal sealed class OverlayWindow : Window
{
    private const int GWL_EXSTYLE = -20;
    private const int WS_EX_NOACTIVATE = 0x08000000;
    private const int WS_EX_TOOLWINDOW = 0x00000080;
    private const int SW_HIDE = 0;
    private const int SW_SHOWNOACTIVATE = 4;
    private const int DefaultWidthCss = 400;
    private const int DefaultHeightCss = 680;
    private const int GapCss = 8;
    private const int TightTopOffsetCss = 48;
    private const int VK_LBUTTON = 0x01;
    private const int VK_MENU = 0x12;
    private const uint MONITOR_DEFAULTTONEAREST = 2;
    private const uint SWP_NOSIZE = 0x0001;
    private const uint SWP_NOZORDER = 0x0004;
    private const uint SWP_NOACTIVATE = 0x0010;
    private const int MDT_EFFECTIVE_DPI = 0;
    private const string VirtualHost = "secondlook.ui";

    private delegate bool MonitorEnumProc(IntPtr hMonitor, IntPtr hdcMonitor, ref NativeRect lprcMonitor, IntPtr dwData);

    [DllImport("user32.dll")] static extern int GetWindowLong(IntPtr hWnd, int nIndex);
    [DllImport("user32.dll")] static extern int SetWindowLong(IntPtr hWnd, int nIndex, int dwNewLong);
    [DllImport("user32.dll")] static extern int SetWindowRgn(IntPtr hWnd, IntPtr hRgn, bool bRedraw);
    [DllImport("gdi32.dll")] static extern IntPtr CreateRectRgn(int x1, int y1, int x2, int y2);
    [DllImport("gdi32.dll")] static extern int CombineRgn(IntPtr dest, IntPtr src1, IntPtr src2, int mode);
    [DllImport("gdi32.dll")] static extern bool DeleteObject(IntPtr hObject);
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr hWnd, out NativeRect lpRect);
    [DllImport("user32.dll")] static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
    [DllImport("user32.dll")] static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter, int X, int Y, int cx, int cy, uint uFlags);
    [DllImport("user32.dll")] static extern bool GetCursorPos(out NativePoint lpPoint);
    [DllImport("user32.dll")] static extern short GetAsyncKeyState(int vKey);
    [DllImport("user32.dll")] static extern bool ReleaseCapture();
    [DllImport("user32.dll")] static extern IntPtr MonitorFromWindow(IntPtr hwnd, uint dwFlags);
    [DllImport("user32.dll")] static extern IntPtr MonitorFromPoint(NativePoint pt, uint dwFlags);
    [DllImport("user32.dll")] static extern bool EnumDisplayMonitors(IntPtr hdc, IntPtr lprcClip, MonitorEnumProc lpfnEnum, IntPtr dwData);
    [DllImport("user32.dll", CharSet = CharSet.Auto)] static extern bool GetMonitorInfo(IntPtr hMonitor, ref MONITORINFO lpmi);
    [DllImport("shcore.dll")] static extern int GetDpiForMonitor(IntPtr hmonitor, int dpiType, out uint dpiX, out uint dpiY);

    [StructLayout(LayoutKind.Sequential)] internal struct NativePoint { public int X, Y; }
    [StructLayout(LayoutKind.Sequential)] internal struct NativeRect { public int Left, Top, Right, Bottom; }
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Auto)]
    struct MONITORINFO
    {
        public int cbSize;
        public NativeRect rcMonitor;
        public NativeRect rcWork;
        public uint dwFlags;
    }

    internal sealed record PlacementResult(string Mode, int X, int Y, int Width, int Height);

    private const int RGN_OR = 2;

    private readonly WebView2 _webView = new();
    private readonly string _uiDir;
    private readonly UiBridgeServer _bridge;
    private IntPtr _hwnd = IntPtr.Zero;
    private IntPtr _lastTargetHwnd = IntPtr.Zero;
    private IntPtr _lastPositionedTargetHwnd = IntPtr.Zero;
    private bool _noActivate = true;
    private bool _webReady;
    private bool _navCompleted;
    private bool _panelVisible = true;
    private string? _approvedNavToken;
    private string _currentPlacement = "free";
    private string? _lastSentPlacement;
    private string _lastSentPresenceKey = "";
    private bool? _lastSentImeComposing;
    private List<NativeRect> _lastHitLocalRects = new();
    private DesktopSense.BackdropSnapshot? _lastBackdrop;
    private double _lastSentBgLuma = -1;
    private string? _lastSentTargetTheme;
    private int _lastPosX = int.MinValue, _lastPosY = int.MinValue, _lastPosW = -1, _lastPosH = -1;
    private bool _hasPositioned;
    private bool _hasCustomPosition;
    private bool _isDragging;
    private int _surfaceMode;
    private NativeRect _appliedEnvelope;
    private bool _hasAppliedEnvelope;
    private bool _outsideHostCanvas;
    private bool _prevPollLButtonDown;
    private string _dragTrigger = "";
    private DispatcherTimer? _dragTimer;
    private NativePoint _dragStartMouse;
    private NativeRect _dragStartWin;
    private (int X, int Y, int? Width, int? Height)? _pendingSavedBounds;
    private int? _readingBaseHeightPx;

    internal IntPtr Handle => _hwnd;
    internal int? ReadingBaseHeightPx => _readingBaseHeightPx;
    internal string CurrentPlacement => _currentPlacement;
    internal string? LastSentPlacement => _lastSentPlacement;
    internal bool HasPositioned => _hasPositioned;
    internal bool HasCustomPosition => _hasCustomPosition;
    internal bool IsDragging => _isDragging;
    internal bool IsPanelVisible => _panelVisible;
    internal bool HasHitTestableBackdrop => Background is SolidColorBrush b && b.Color.A > 0;
    internal event Action<int>? RegionsReported;
    private static readonly Regex UrlQueryFragmentRx = new(@"(https?://[^/\s:'"")]+/[^\s:?#'"")]+)[?#][^\s:'"")]+", RegexOptions.Compiled | RegexOptions.IgnoreCase);
    private static readonly Regex TokenParamRx = new(@"([?&]|\b)(token)=[^\s&'"")]+", RegexOptions.Compiled | RegexOptions.IgnoreCase);
    private static readonly Regex PortParamRx = new(@"([?&]|\b)(port)=\d+", RegexOptions.Compiled | RegexOptions.IgnoreCase);

    internal static string SanitizeJsErrorFilename(string? raw)
    {
        if (string.IsNullOrWhiteSpace(raw)) return "";
        string s = raw.Trim();
        int q = s.IndexOfAny(new[] { '?', '#' });
        if (q >= 0) s = s[..q];
        s = s.Replace('\\', '/');
        int slash = s.LastIndexOf('/');
        if (slash >= 0 && slash + 1 < s.Length) s = s[(slash + 1)..];
        return s.Length > 120 ? s[..120] : s;
    }

    internal static string SanitizeJsErrorText(string? raw, int maxLen = 400)
    {
        if (string.IsNullOrEmpty(raw)) return "";
        string s = UrlQueryFragmentRx.Replace(raw, "$1");
        s = TokenParamRx.Replace(s, "$1$2=<redacted>");
        s = PortParamRx.Replace(s, "$1$2=<redacted>");
        if (s.Length > maxLen) s = s[..maxLen];
        return s;
    }

    internal readonly record struct JsErrorDetail(string Message, string Filename, int Lineno, int Colno, string Stack);
    internal event Action<JsErrorDetail>? JsErrorReported;
    internal event Action<string>? PlacementPushed;
    internal event Action<int, int, int, int>? BoundsCommitted;
    internal event Action<string, object?>? DragEventReported;
    internal event Action? PositionResetRequested;
    internal event Action<string>? QuoteHighlightRequested;
    internal event Action? QuoteHighlightCleared;
    internal event Action<JsonElement>? QuoteMarkRegistered;
    internal event Action<JsonElement>? QuoteMarkUnregistered;
    internal event Action<JsonElement>? CrossThreadRequested;
    internal event Action<string>? CrossThreadCancelled;
    internal event Action<string, string, string, string, int>? GhostShowRequested;
    internal event Action? GhostHideRequested;
    internal event Action? BackdropRefreshRequested;
    internal event Action<bool>? PanelVisibilityChanged;

    internal OverlayWindow(string uiDir, UiBridgeServer bridge)
    {
        _uiDir = uiDir;
        _bridge = bridge;
        Title = "另想";
        WindowStyle = WindowStyle.None;
        AllowsTransparency = true;
        // Non-zero layered alpha (1/255) is required so Windows hit-testing enters the WebView2 child HWND;
        // SetWindowRgn physically clips outside active UI regions so empty space stays 100% click-through.
        Background = new SolidColorBrush(System.Windows.Media.Color.FromArgb(1, 0, 0, 0));
        Topmost = true;
        ShowInTaskbar = false;
        ShowActivated = false;
        ResizeMode = ResizeMode.NoResize;
        Width = DefaultWidthCss;
        Height = DefaultHeightCss;
        Content = _webView;

        _webView.DefaultBackgroundColor = System.Drawing.Color.Transparent;
        SourceInitialized += (_, _) =>
        {
            _hwnd = new WindowInteropHelper(this).Handle;
            int ex = GetWindowLong(_hwnd, GWL_EXSTYLE);
            SetWindowLong(_hwnd, GWL_EXSTYLE, ex | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW);
            RestoreHitRegion();
            if (_pendingSavedBounds is { } saved)
            {
                _pendingSavedBounds = null;
                ApplySavedBounds(saved.X, saved.Y, saved.Width, saved.Height);
            }
            else
            {
                DockToWorkArea();
            }
        };
        Closed += (_, _) => StopNativeDrag(emitCancelled: true);
        Loaded += async (_, _) => await InitWebViewAsync();
    }

    private async Task InitWebViewAsync()
    {
        if (!Directory.Exists(_uiDir))
            Directory.CreateDirectory(_uiDir);
        var userData = Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
            "SecondLook", "webview2-v2");
        var env = await CoreWebView2Environment.CreateAsync(null, userData);
        await _webView.EnsureCoreWebView2Async(env);
        var core = _webView.CoreWebView2;
        core.SetVirtualHostNameToFolderMapping(VirtualHost, _uiDir, CoreWebView2HostResourceAccessKind.Allow);

        // Inject window.SecondLookHost before page scripts run (bypasses strict page CSP safely).
        const string shim = """
            (() => {
              const send = (type, payload) => {
                try { window.chrome.webview.postMessage(JSON.stringify({ type, ...payload })); } catch {}
              };
              const cleanFile = (u) => {
                const s = String(u || '').split(/[?#]/, 1)[0].replace(/\\/g, '/');
                const idx = s.lastIndexOf('/');
                return (idx >= 0 ? s.slice(idx + 1) : s).slice(0, 120);
              };
              const cleanText = (v, lim) => String(v || '')
                .replace(/(https?:\/\/[^/\s:'")]+(?:\/[^\s:?#'")]+))[?#][^\s:'")]+/gi, '$1')
                .replace(/([?&]|\b)(token)=[^\s&'")]+/gi, '$1$2=<redacted>')
                .replace(/([?&]|\b)(port)=\d+/gi, '$1$2=<redacted>')
                .slice(0, lim);
              window.addEventListener('error', (e) => {
                send('js_error', {
                  message: cleanText(e?.message || e?.error || 'unknown error', 400),
                  filename: cleanFile(e?.filename || ''),
                  lineno: Number(e?.lineno || 0),
                  colno: Number(e?.colno || 0),
                  stack: cleanText(e?.error?.stack || '', 400),
                });
              });
              window.addEventListener('unhandledrejection', (e) => {
                send('js_error', {
                  message: cleanText(e?.reason || 'unhandledrejection', 400),
                  filename: '',
                  lineno: 0,
                  colno: 0,
                  stack: cleanText(e?.reason?.stack || '', 400),
                });
              });
              window.SecondLookHost = {
                focus: (active) => send('focus', { active: !!active }),
                regions: (rects) => send('regions', { rects: Array.isArray(rects) ? rects : [] }),
                startDrag: () => send('start_drag', { trigger: 'host_api' }),
                resetPosition: () => send('reset_position', {}),
                setSize: (width, height) => send('set_size', { width: Number(width), height: Number(height) }),
                requestReadingHeight: (heightCss) => send('request_reading_height', { height: heightCss == null ? 0 : Number(heightCss) }),
                highlightQuote: (text) => send('highlight_quote', { text: String(text || '') }),
                clearHighlight: () => send('clear_highlight', {}),
                registerQuoteMark: (spec) => send('register_quote_mark', { spec: spec && typeof spec === 'object' ? spec : {} }),
                unregisterQuoteMark: (spec) => send('unregister_quote_mark', { spec: spec && typeof spec === 'object' ? spec : {} }),
                playCrossThread: (spec) => send('play_cross_thread', { spec: spec && typeof spec === 'object' ? spec : {} }),
                cancelCrossThread: (reason) => send('cancel_cross_thread', { reason: String(reason || '') }),
                showGhost: (opinionId, text, expectedText, expectedRevision, reqSeq) => send('show_ghost', {
                  opinion_id: String(opinionId || ''),
                  text: String(text || ''),
                  expected_text: String(expectedText || ''),
                  expected_revision: expectedRevision == null ? '' : String(expectedRevision),
                  seq: Number.isFinite(Number(reqSeq)) ? Math.trunc(Number(reqSeq)) : 0,
                }),
                hideGhost: () => send('hide_ghost', {}),
              };
              window.addEventListener('pointerdown', (e) => {
                if (e.button !== 0) return;
                if (e.altKey) {
                  e.preventDefault();
                  e.stopImmediatePropagation();
                  window.__slSuppressClickUntil = Date.now() + 600;
                  send('start_drag', { trigger: 'alt_js' });
                } else {
                  send('alt_drag_probe', {});
                }
              }, true);
              window.addEventListener('click', (e) => {
                if (e.altKey || Date.now() < (window.__slSuppressClickUntil || 0)) {
                  e.preventDefault();
                  e.stopImmediatePropagation();
                }
              }, true);
            })();
            """;
        await core.AddScriptToExecuteOnDocumentCreatedAsync(shim);

        core.WebMessageReceived += (_, e) =>
        {
            try
            {
                using var doc = JsonDocument.Parse(e.TryGetWebMessageAsString());
                var root = doc.RootElement;
                var type = root.TryGetProperty("type", out var t) ? t.GetString() : null;
                if (type == "focus")
                {
                    bool active = root.TryGetProperty("active", out var a) && a.GetBoolean();
                    Dispatcher.Invoke(() => SetFocusMode(active));
                }
                else if (type == "js_error")
                {
                    var msg = SanitizeJsErrorText(root.TryGetProperty("message", out var m) ? (m.GetString() ?? "error") : "error", 400);
                    var fname = SanitizeJsErrorFilename(root.TryGetProperty("filename", out var fn) && fn.ValueKind == JsonValueKind.String ? (fn.GetString() ?? "") : "");
                    int lineno = root.TryGetProperty("lineno", out var ln) && ln.ValueKind == JsonValueKind.Number ? (int)ln.GetDouble() : 0;
                    int colno = root.TryGetProperty("colno", out var cn) && cn.ValueKind == JsonValueKind.Number ? (int)cn.GetDouble() : 0;
                    var stack = SanitizeJsErrorText(root.TryGetProperty("stack", out var sk) && sk.ValueKind == JsonValueKind.String ? (sk.GetString() ?? "") : "", 400);
                    JsErrorReported?.Invoke(new JsErrorDetail(msg, fname, lineno, colno, stack));
                }
                else if (type == "start_drag")
                {
                    var trigger = root.TryGetProperty("trigger", out var trProp) && trProp.ValueKind == JsonValueKind.String
                        ? trProp.GetString()
                        : null;
                    if (string.IsNullOrWhiteSpace(trigger)) trigger = "host_api";
                    Dispatcher.Invoke(() => StartNativeDrag(trigger));
                }
                else if (type == "alt_drag_probe")
                {
                    if (!IsAltPhysicallyDown() || !IsLeftButtonPhysicallyDown()) return;
                    Dispatcher.Invoke(() => StartNativeDrag("alt_probe"));
                }
                else if (type == "reset_position")
                {
                    Dispatcher.Invoke(ResetFreePosition);
                }
                else if (type == "set_size")
                {
                    double? reqW = root.TryGetProperty("width", out var wProp) && wProp.ValueKind == JsonValueKind.Number ? wProp.GetDouble() : null;
                    double? reqH = root.TryGetProperty("height", out var hProp) && hProp.ValueKind == JsonValueKind.Number ? hProp.GetDouble() : null;
                    Dispatcher.Invoke(() => ApplyRequestedSize(reqW, reqH));
                }
                else if (type == "request_reading_height")
                {
                    double? reqH = root.TryGetProperty("height", out var hProp) && hProp.ValueKind == JsonValueKind.Number ? hProp.GetDouble() : 0;
                    Dispatcher.Invoke(() => ApplyReadingHeight(reqH));
                }
                else if (type == "highlight_quote")
                {
                    var qt = root.TryGetProperty("text", out var qp) ? (qp.GetString() ?? "") : "";
                    QuoteHighlightRequested?.Invoke(qt);
                }
                else if (type == "clear_highlight")
                {
                    QuoteHighlightCleared?.Invoke();
                }
                else if (type == "register_quote_mark")
                {
                    var spec = root.TryGetProperty("spec", out var sp) && sp.ValueKind == JsonValueKind.Object ? sp.Clone() : root.Clone();
                    QuoteMarkRegistered?.Invoke(spec);
                }
                else if (type == "unregister_quote_mark")
                {
                    var spec = root.TryGetProperty("spec", out var sp) && sp.ValueKind == JsonValueKind.Object ? sp.Clone() : root.Clone();
                    QuoteMarkUnregistered?.Invoke(spec);
                }
                else if (type == "play_cross_thread")
                {
                    var spec = root.TryGetProperty("spec", out var sp) && sp.ValueKind == JsonValueKind.Object ? sp.Clone() : root.Clone();
                    CrossThreadRequested?.Invoke(spec);
                }
                else if (type == "cancel_cross_thread")
                {
                    var rs = root.TryGetProperty("reason", out var rProp) && rProp.ValueKind == JsonValueKind.String ? (rProp.GetString() ?? "") : "";
                    CrossThreadCancelled?.Invoke(rs);
                }
                else if (type == "show_ghost")
                {
                    var gOid = root.TryGetProperty("opinion_id", out var go) ? (go.GetString() ?? "") : "";
                    var gTxt = root.TryGetProperty("text", out var gt) ? (gt.GetString() ?? "") : "";
                    var gExp = root.TryGetProperty("expected_text", out var ge) ? (ge.GetString() ?? "") : "";
                    var gRev = root.TryGetProperty("expected_revision", out var gr) && gr.ValueKind == JsonValueKind.String ? (gr.GetString() ?? "") : "";
                    int gSeq = 0;
                    if (root.TryGetProperty("seq", out var gs) && gs.ValueKind == JsonValueKind.Number && gs.TryGetInt32(out var parsedSeq))
                        gSeq = parsedSeq;
                    GhostShowRequested?.Invoke(gOid, gTxt, gExp, gRev, gSeq);
                }
                else if (type == "hide_ghost")
                {
                    GhostHideRequested?.Invoke();
                }
                else if (type == "regions" && root.TryGetProperty("rects", out var rects) && rects.ValueKind == JsonValueKind.Array)
                {
                    var list = new List<Rect>();
                    foreach (var item in rects.EnumerateArray())
                    {
                        if (item.TryGetProperty("x", out var x) && item.TryGetProperty("y", out var y)
                            && item.TryGetProperty("w", out var w) && item.TryGetProperty("h", out var h))
                        {
                            double dw = w.GetDouble(), dh = h.GetDouble();
                            if (dw > 0 && dh > 0) list.Add(new Rect(x.GetDouble(), y.GetDouble(), dw, dh));
                        }
                    }
                    RegionsReported?.Invoke(list.Count);
                    Dispatcher.Invoke(() => ApplyHitRegions(list));
                }
            }
            catch { }
        };

        // Re-issue a fresh 64-hex token on every navigation/reload (including same-URL F5 / location.reload).
        core.NavigationStarting += (_, e) =>
        {
            if (e.Uri.StartsWith($"https://{VirtualHost}/index.html", StringComparison.OrdinalIgnoreCase))
            {
                if (_approvedNavToken != null
                    && e.Uri.Contains($"token={_approvedNavToken}", StringComparison.OrdinalIgnoreCase))
                {
                    _approvedNavToken = null;
                    return;
                }
                e.Cancel = true;
                Dispatcher.BeginInvoke(NavigateFresh);
            }
        };

        core.NavigationCompleted += (_, e) =>
        {
            if (!e.IsSuccess) return;
            _navCompleted = true;
            _lastSentPlacement = null;
            _lastSentTargetTheme = null;
            _lastSentBgLuma = -1;
            _lastSentImeComposing = null;
            _lastSentPresenceKey = "";
            PushPlacement(force: true);
            _ = _webView.CoreWebView2.ExecuteScriptAsync($"window.SecondLook?.setVisible?.({(_panelVisible ? "true" : "false")})");
            if (_lastBackdrop is { } cached)
                PushBackdrop(cached, force: true);
            BackdropRefreshRequested?.Invoke();
        };

        _webReady = true;
        NavigateFresh();
    }

    internal static PlacementResult ComputeInitialPosition(
        NativeRect targetRect,
        NativeRect currentWorkArea,
        IReadOnlyList<NativeRect> allWorkAreas,
        double dpiScaleX,
        double dpiScaleY)
    {
        int gapX = Math.Max(4, (int)Math.Round(GapCss * dpiScaleX));
        int gapY = Math.Max(4, (int)Math.Round(GapCss * dpiScaleY));
        int workW = Math.Max(1, currentWorkArea.Right - currentWorkArea.Left);
        int workH = Math.Max(1, currentWorkArea.Bottom - currentWorkArea.Top);
        int panelW = Math.Min(Math.Max(160, (int)Math.Round(DefaultWidthCss * dpiScaleX)), workW);
        int desiredH = Math.Max(320, (int)Math.Round(DefaultHeightCss * dpiScaleY));
        int minH = Math.Min((int)Math.Round(320 * dpiScaleY), Math.Max(160, workH - 2 * gapY));
        int panelH = Math.Min(desiredH, Math.Max(minH, workH - 2 * gapY));

        int rightCandidate = targetRect.Right + gapX;
        int leftCandidate = targetRect.Left - gapX - panelW;

        if (rightCandidate + panelW <= currentWorkArea.Right)
        {
            int maxTop = Math.Max(currentWorkArea.Top + gapY, currentWorkArea.Bottom - panelH - gapY);
            int y = Math.Clamp(targetRect.Top, currentWorkArea.Top + gapY, maxTop);
            return new PlacementResult("free", rightCandidate, y, panelW, panelH);
        }

        if (leftCandidate >= currentWorkArea.Left)
        {
            int maxTop = Math.Max(currentWorkArea.Top + gapY, currentWorkArea.Bottom - panelH - gapY);
            int y = Math.Clamp(targetRect.Top, currentWorkArea.Top + gapY, maxTop);
            return new PlacementResult("free", leftCandidate, y, panelW, panelH);
        }

        // Stay on the active target window's own monitor instead of throwing the companion to another screen.
        int fallbackX = Math.Max(currentWorkArea.Left, currentWorkArea.Right - panelW - gapX);
        int fallbackMaxTop = Math.Max(currentWorkArea.Top + gapY, currentWorkArea.Bottom - panelH - gapY);
        int fallbackY = Math.Clamp(currentWorkArea.Top + (int)Math.Round(TightTopOffsetCss * dpiScaleY), currentWorkArea.Top + gapY, fallbackMaxTop);
        return new PlacementResult("free", fallbackX, fallbackY, panelW, panelH);
    }

    internal static PlacementResult ClampFreePosition(
        int x,
        int y,
        int width,
        int height,
        IReadOnlyList<NativeRect> allWorkAreas)
    {
        int w = Math.Max(160, width);
        int h = Math.Max(160, height);
        if (allWorkAreas.Count == 0)
            return new PlacementResult("free", x, y, w, h);

        foreach (var wa in allWorkAreas)
        {
            int interW = Math.Min(x + w, wa.Right) - Math.Max(x, wa.Left);
            int interH = Math.Min(y + h, wa.Bottom) - Math.Max(y, wa.Top);
            if (interW >= 80 && interH >= 60)
                return new PlacementResult("free", x, y, w, h);
        }

        int cx = x + w / 2;
        int cy = y + h / 2;
        NativeRect best = allWorkAreas[0];
        long bestDist = long.MaxValue;
        foreach (var wa in allWorkAreas)
        {
            long dx = cx - ((wa.Left + wa.Right) / 2L);
            long dy = cy - ((wa.Top + wa.Bottom) / 2L);
            long dist = dx * dx + dy * dy;
            if (dist < bestDist)
            {
                bestDist = dist;
                best = wa;
            }
        }

        int bw = Math.Max(160, best.Right - best.Left - 16);
        int bh = Math.Max(160, best.Bottom - best.Top - 16);
        int clampedW = Math.Min(w, bw);
        int clampedH = Math.Min(h, bh);
        int maxLeft = Math.Max(best.Left + 8, best.Right - clampedW - 8);
        int maxTop = Math.Max(best.Top + 8, best.Bottom - clampedH - 8);
        int clampedX = Math.Clamp(x, best.Left + 8, maxLeft);
        int clampedY = Math.Clamp(y, best.Top + 8, maxTop);
        return new PlacementResult("free", clampedX, clampedY, clampedW, clampedH);
    }

    private static List<NativeRect> GetAllWorkAreas()
    {
        var list = new List<NativeRect>();
        try
        {
            EnumDisplayMonitors(IntPtr.Zero, IntPtr.Zero, (IntPtr hMon, IntPtr _, ref NativeRect _, IntPtr _) =>
            {
                var mi = new MONITORINFO { cbSize = Marshal.SizeOf<MONITORINFO>() };
                if (GetMonitorInfo(hMon, ref mi))
                    list.Add(mi.rcWork);
                return true;
            }, IntPtr.Zero);
        }
        catch { }
        if (list.Count == 0)
        {
            var wa = SystemParameters.WorkArea;
            list.Add(new NativeRect { Left = (int)wa.Left, Top = (int)wa.Top, Right = (int)wa.Right, Bottom = (int)wa.Bottom });
        }
        return list;
    }

    private static (NativeRect WorkArea, double ScaleX, double ScaleY) GetMonitorMetrics(IntPtr referenceHwnd)
    {
        IntPtr mon = MonitorFromWindow(referenceHwnd, MONITOR_DEFAULTTONEAREST);
        var mi = new MONITORINFO { cbSize = Marshal.SizeOf<MONITORINFO>() };
        NativeRect work;
        if (mon != IntPtr.Zero && GetMonitorInfo(mon, ref mi))
        {
            work = mi.rcWork;
        }
        else
        {
            var wa = SystemParameters.WorkArea;
            work = new NativeRect { Left = (int)wa.Left, Top = (int)wa.Top, Right = (int)wa.Right, Bottom = (int)wa.Bottom };
        }
        double sx = 1.0, sy = 1.0;
        try
        {
            if (mon != IntPtr.Zero && GetDpiForMonitor(mon, MDT_EFFECTIVE_DPI, out uint dx, out uint dy) == 0 && dx > 0 && dy > 0)
            {
                sx = dx / 96.0;
                sy = dy / 96.0;
            }
        }
        catch { }
        return (work, sx, sy);
    }

    private void ApplyPlacement(PlacementResult p)
    {
        _currentPlacement = p.Mode;
        bool moved = false;
        if (_hwnd != IntPtr.Zero && (p.X != _lastPosX || p.Y != _lastPosY || p.Width != _lastPosW || p.Height != _lastPosH))
        {
            _lastPosX = p.X; _lastPosY = p.Y; _lastPosW = p.Width; _lastPosH = p.Height;
            SetWindowPos(_hwnd, IntPtr.Zero, p.X, p.Y, p.Width, p.Height, SWP_NOZORDER | SWP_NOACTIVATE);
            moved = true;
        }
        PushPlacement(force: false);
        if (moved) BackdropRefreshRequested?.Invoke();
    }

    private void PushPlacement(bool force)
    {
        if (!_navCompleted || !_webReady || _webView.CoreWebView2 == null) return;
        if (!force && string.Equals(_lastSentPlacement, _currentPlacement, StringComparison.Ordinal)) return;
        var mode = _currentPlacement;
        _lastSentPlacement = mode;
        PlacementPushed?.Invoke(mode);
        _ = _webView.CoreWebView2.ExecuteScriptAsync($"window.SecondLook?.setPlacement?.(\"{mode}\")");
    }

    internal bool TryGetWindowRect(out NativeRect rect)
    {
        rect = default;
        return _hwnd != IntPtr.Zero && GetWindowRect(_hwnd, out rect);
    }

    internal (double ScaleX, double ScaleY) GetCurrentDpiScale()
    {
        if (_hwnd == IntPtr.Zero) return (1.0, 1.0);
        var (_, sx, sy) = GetMonitorMetrics(_hwnd);
        return (sx, sy);
    }

    internal List<NativeRect> GetHitRegionsScreenRects()
    {
        var list = new List<NativeRect>();
        if (_hwnd == IntPtr.Zero || !GetWindowRect(_hwnd, out var rc)) return list;
        var local = _lastHitLocalRects;
        for (int i = 0; i < local.Count; i++)
        {
            var r = local[i];
            list.Add(new NativeRect
            {
                Left = rc.Left + r.Left,
                Top = rc.Top + r.Top,
                Right = rc.Left + r.Right,
                Bottom = rc.Top + r.Bottom,
            });
        }
        return list;
    }

    internal void PushBackdrop(DesktopSense.BackdropSnapshot snap, bool force = false)
    {
        _lastBackdrop = snap;
        if (!_navCompleted || !_webReady || _webView.CoreWebView2 == null) return;
        if (!force
            && string.Equals(_lastSentTargetTheme, snap.TargetTheme, StringComparison.Ordinal)
            && Math.Abs(_lastSentBgLuma - snap.BgLuma) < 0.03)
            return;
        _lastSentBgLuma = snap.BgLuma;
        _lastSentTargetTheme = snap.TargetTheme;
        var json = JsonSerializer.Serialize(new
        {
            bg_luma = snap.BgLuma,
            target_theme = snap.TargetTheme,
        });
        _ = _webView.CoreWebView2.ExecuteScriptAsync($"window.SecondLook?.setPresence?.({json});window.SecondLook?.setBackdrop?.({json});");
    }

    internal void PushImeComposing(bool composing)
    {
        if (!_navCompleted || !_webReady || _webView.CoreWebView2 == null)
        {
            _lastSentImeComposing = null;
            return;
        }
        if (_lastSentImeComposing == composing) return;
        _lastSentImeComposing = composing;
        var json = JsonSerializer.Serialize(new { ime_composing = composing });
        _ = _webView.CoreWebView2.ExecuteScriptAsync($"window.SecondLook?.setPresence?.({json})");
    }

    internal void PushQuotePresence(object info)
    {
        if (!_navCompleted || !_webReady || _webView.CoreWebView2 == null) return;
        var json = JsonSerializer.Serialize(info);
        _ = _webView.CoreWebView2.ExecuteScriptAsync($"window.SecondLook?.setQuotePresence?.({json})");
    }

    internal void PushPresence(DesktopSense.PresenceSnapshot p, bool? imeComposing = null)
    {
        if (!_navCompleted || !_webReady || _webView.CoreWebView2 == null) return;
        string imeKey = imeComposing.HasValue ? (imeComposing.Value ? "1" : "0") : "";
        string key = $"{p.DirX:F2}|{p.DirY:F2}|{p.TargetSide}|{p.PointerNear}|{(p.PointerNear ? Math.Round(p.PointerXCss / 4) : 0)}|{(p.PointerNear ? Math.Round(p.PointerYCss / 4) : 0)}|{imeKey}";
        if (key == _lastSentPresenceKey) return;
        _lastSentPresenceKey = key;
        if (imeComposing.HasValue)
            _lastSentImeComposing = imeComposing.Value;
        string json;
        if (_lastBackdrop is { } bd && imeComposing.HasValue)
        {
            json = JsonSerializer.Serialize(new
            {
                dir_x = p.DirX,
                dir_y = p.DirY,
                target_side = p.TargetSide,
                pointer_x = p.PointerXCss,
                pointer_y = p.PointerYCss,
                pointer_dist = p.PointerDistCss,
                pointer_near = p.PointerNear,
                bg_luma = bd.BgLuma,
                target_theme = bd.TargetTheme,
                ime_composing = imeComposing.Value,
            });
        }
        else if (_lastBackdrop is { } bd2)
        {
            json = JsonSerializer.Serialize(new
            {
                dir_x = p.DirX,
                dir_y = p.DirY,
                target_side = p.TargetSide,
                pointer_x = p.PointerXCss,
                pointer_y = p.PointerYCss,
                pointer_dist = p.PointerDistCss,
                pointer_near = p.PointerNear,
                bg_luma = bd2.BgLuma,
                target_theme = bd2.TargetTheme,
            });
        }
        else if (imeComposing.HasValue)
        {
            json = JsonSerializer.Serialize(new
            {
                dir_x = p.DirX,
                dir_y = p.DirY,
                target_side = p.TargetSide,
                pointer_x = p.PointerXCss,
                pointer_y = p.PointerYCss,
                pointer_dist = p.PointerDistCss,
                pointer_near = p.PointerNear,
                ime_composing = imeComposing.Value,
            });
        }
        else
        {
            json = JsonSerializer.Serialize(new
            {
                dir_x = p.DirX,
                dir_y = p.DirY,
                target_side = p.TargetSide,
                pointer_x = p.PointerXCss,
                pointer_y = p.PointerYCss,
                pointer_dist = p.PointerDistCss,
                pointer_near = p.PointerNear,
            });
        }
        _ = _webView.CoreWebView2.ExecuteScriptAsync($"window.SecondLook?.setPresence?.({json})");
    }

    internal void NavigateFresh()
    {
        if (!_webReady || _webView.CoreWebView2 == null) return;
        if (_readingBaseHeightPx is { } baseH)
        {
            _readingBaseHeightPx = null;
            if (_hwnd != IntPtr.Zero && GetWindowRect(_hwnd, out var rc))
            {
                int curW = rc.Right - rc.Left;
                int curH = rc.Bottom - rc.Top;
                if (curH != baseH)
                    ApplyPlacement(new PlacementResult(_currentPlacement, rc.Left, rc.Top, curW, baseH));
            }
        }
        _navCompleted = false;
        _lastSentImeComposing = null;
        _lastSentPresenceKey = "";
        var tok = _bridge.IssueNewToken();
        _approvedNavToken = tok;
        _webView.CoreWebView2.Navigate($"https://{VirtualHost}/index.html?port={_bridge.Port}&token={tok}");
    }

    internal async Task<string> EvalScriptAsync(string js)
    {
        if (!_webReady || _webView.CoreWebView2 == null) return "";
        return await _webView.CoreWebView2.ExecuteScriptAsync(js);
    }

    internal void ApplySavedBounds(int x, int y, int? width, int? height)
    {
        _readingBaseHeightPx = null;
        if (_hwnd == IntPtr.Zero)
        {
            _pendingSavedBounds = (x, y, width, height);
            _hasCustomPosition = true;
            _hasPositioned = true;
            return;
        }
        var (_, sx, sy) = GetMonitorMetrics(_hwnd);
        int w = width is > 0 ? width.Value : Math.Max(160, (int)Math.Round(DefaultWidthCss * sx));
        int h = height is > 0 ? height.Value : Math.Max(200, (int)Math.Round(DefaultHeightCss * sy));
        var clamped = ClampFreePosition(x, y, w, h, GetAllWorkAreas());
        _hasCustomPosition = true;
        _hasPositioned = true;
        ApplyPlacement(clamped);
    }

    internal void ResetFreePosition()
    {
        StopNativeDrag(emitCancelled: true);
        _readingBaseHeightPx = null;
        _pendingSavedBounds = null;
        _hasCustomPosition = false;
        _hasPositioned = false;
        _lastPositionedTargetHwnd = IntPtr.Zero;
        PositionResetRequested?.Invoke();
        if (_lastTargetHwnd != IntPtr.Zero && _lastTargetHwnd != _hwnd)
            TrackTargetWindow(_lastTargetHwnd);
        else
            DockToWorkArea();
    }

    internal static int ComputeReadingHeight(
        int baseHeightPx,
        int currentTopPx,
        int workBottomPx,
        double requestedHeightCss,
        double dpiScaleY)
    {
        int safeBase = Math.Max(160, baseHeightPx);
        if (!double.IsFinite(requestedHeightCss) || requestedHeightCss <= 0)
            return safeBase;
        double scale = dpiScaleY > 0 && double.IsFinite(dpiScaleY) ? dpiScaleY : 1.0;
        int desiredPx = (int)Math.Round(requestedHeightCss * scale);
        int maxBottomPx = Math.Max(safeBase, workBottomPx - currentTopPx);
        return Math.Clamp(desiredPx, safeBase, maxBottomPx);
    }

    private void ApplyReadingHeight(double? reqHeightCss)
    {
        if (_hwnd == IntPtr.Zero || _isDragging) return;
        if (!GetWindowRect(_hwnd, out var rc)) return;
        int curW = rc.Right - rc.Left;
        int curH = rc.Bottom - rc.Top;
        if (!reqHeightCss.HasValue || !double.IsFinite(reqHeightCss.Value) || reqHeightCss.Value <= 0)
        {
            if (_readingBaseHeightPx is not { } restoreH) return;
            _readingBaseHeightPx = null;
            if (restoreH != curH)
                ApplyPlacement(new PlacementResult(_currentPlacement, rc.Left, rc.Top, curW, restoreH));
            return;
        }
        int baseH = _readingBaseHeightPx ?? curH;
        var (work, _, sy) = GetMonitorMetrics(_hwnd);
        int targetH = ComputeReadingHeight(baseH, rc.Top, work.Bottom, reqHeightCss.Value, sy);
        if (targetH <= baseH)
        {
            _readingBaseHeightPx = null;
            if (curH != baseH)
                ApplyPlacement(new PlacementResult(_currentPlacement, rc.Left, rc.Top, curW, baseH));
            return;
        }
        _readingBaseHeightPx = baseH;
        if (targetH != curH)
            ApplyPlacement(new PlacementResult(_currentPlacement, rc.Left, rc.Top, curW, targetH));
    }

    private void ApplyRequestedSize(double? reqWidthCss, double? reqHeightCss)
    {
        _readingBaseHeightPx = null;
        if (_hwnd == IntPtr.Zero) return;
        if (!GetWindowRect(_hwnd, out var rc)) return;
        var (_, sx, sy) = GetMonitorMetrics(_hwnd);
        int curW = rc.Right - rc.Left;
        int curH = rc.Bottom - rc.Top;
        int w = reqWidthCss.HasValue && double.IsFinite(reqWidthCss.Value)
            ? (int)Math.Round(Math.Clamp(reqWidthCss.Value, 280, 760) * sx)
            : curW;
        int h = reqHeightCss.HasValue && double.IsFinite(reqHeightCss.Value)
            ? (int)Math.Round(Math.Clamp(reqHeightCss.Value, 200, 960) * sy)
            : curH;
        var clamped = ClampFreePosition(rc.Left, rc.Top, w, h, GetAllWorkAreas());
        ApplyPlacement(clamped);
        _hasPositioned = true;
        _hasCustomPosition = true;
        BoundsCommitted?.Invoke(clamped.X, clamped.Y, clamped.Width, clamped.Height);
    }

    internal static bool IsAltPhysicallyDown() => (GetAsyncKeyState(VK_MENU) & 0x8000) != 0;
    private static bool IsLeftButtonPhysicallyDown() => (GetAsyncKeyState(VK_LBUTTON) & 0x8000) != 0;

    internal static bool TryComputeContentEnvelope(
        IReadOnlyList<NativeRect> localHitRects,
        int winWidth,
        int winHeight,
        int padPx,
        out NativeRect envelope)
    {
        envelope = default;
        if (localHitRects == null || localHitRects.Count == 0 || winWidth <= 0 || winHeight <= 0)
            return false;
        int minL = int.MaxValue, minT = int.MaxValue, maxR = int.MinValue, maxB = int.MinValue;
        bool any = false;
        for (int i = 0; i < localHitRects.Count; i++)
        {
            var r = localHitRects[i];
            if (r.Right <= r.Left || r.Bottom <= r.Top) continue;
            if (r.Left < minL) minL = r.Left;
            if (r.Top < minT) minT = r.Top;
            if (r.Right > maxR) maxR = r.Right;
            if (r.Bottom > maxB) maxB = r.Bottom;
            any = true;
        }
        if (!any) return false;
        int pad = Math.Max(0, padPx);
        int l = Math.Clamp(minL - pad, 0, winWidth);
        int t = Math.Clamp(minT - pad, 0, winHeight);
        int ri = Math.Clamp(maxR + pad, 0, winWidth);
        int b = Math.Clamp(maxB + pad, 0, winHeight);
        if (ri <= l || b <= t) return false;
        envelope = new NativeRect { Left = l, Top = t, Right = ri, Bottom = b };
        return true;
    }

    internal static bool IsOutsideTargetCanvas(NativeRect contentScreenRect, NativeRect targetRect)
        => contentScreenRect.Left < targetRect.Left
        || contentScreenRect.Top < targetRect.Top
        || contentScreenRect.Right > targetRect.Right
        || contentScreenRect.Bottom > targetRect.Bottom;

    internal static int ResolveSurfaceMode(
        bool panelVisible,
        bool isDragging,
        bool altDown,
        bool cursorInEnvelope,
        bool outsideHostCanvas)
    {
        if (!panelVisible) return 0;
        if (isDragging) return 2;
        if ((altDown || outsideHostCanvas) && cursorInEnvelope) return 1;
        return 0;
    }

    private static bool RectEquals(NativeRect a, NativeRect b)
        => a.Left == b.Left && a.Top == b.Top && a.Right == b.Right && a.Bottom == b.Bottom;

    private bool TryGetContentEnvelopeLocal(out NativeRect env, out NativeRect winRect)
    {
        env = default;
        winRect = default;
        if (_hwnd == IntPtr.Zero || !GetWindowRect(_hwnd, out winRect))
            return false;
        var (_, sx, sy) = GetMonitorMetrics(_hwnd);
        int padPx = Math.Max(8, (int)Math.Round(12.0 * Math.Max(sx, sy)));
        return TryComputeContentEnvelope(_lastHitLocalRects, winRect.Right - winRect.Left, winRect.Bottom - winRect.Top, padPx, out env);
    }

    internal bool TryGetContentScreenRect(out NativeRect screenRect)
    {
        screenRect = default;
        if (!TryGetContentEnvelopeLocal(out var env, out var rc))
            return false;
        screenRect = new NativeRect
        {
            Left = rc.Left + env.Left,
            Top = rc.Top + env.Top,
            Right = rc.Left + env.Right,
            Bottom = rc.Top + env.Bottom,
        };
        return true;
    }

    internal bool IsCursorOverContentEnvelope()
    {
        if (!GetCursorPos(out var cur) || !TryGetContentScreenRect(out var rect))
            return false;
        return cur.X >= rect.Left && cur.X < rect.Right && cur.Y >= rect.Top && cur.Y < rect.Bottom;
    }

    internal bool IsCursorOverWindowRect()
    {
        if (_hwnd == IntPtr.Zero || !GetCursorPos(out var cur) || !GetWindowRect(_hwnd, out var rc))
            return false;
        return cur.X >= rc.Left && cur.X < rc.Right && cur.Y >= rc.Top && cur.Y < rc.Bottom;
    }

    private void SyncDragSurface()
    {
        if (_hwnd == IntPtr.Zero) return;
        int desired = ResolveSurfaceMode(_panelVisible, _isDragging, IsAltPhysicallyDown(), IsCursorOverContentEnvelope(), _outsideHostCanvas);
        if (desired == 2)
        {
            if (_surfaceMode != 2)
            {
                SetWindowRgn(_hwnd, IntPtr.Zero, true);
                _surfaceMode = 2;
                _hasAppliedEnvelope = false;
            }
            return;
        }
        if (desired == 1)
        {
            if (TryGetContentEnvelopeLocal(out var env, out _))
            {
                if (_surfaceMode != 1 || !_hasAppliedEnvelope || !RectEquals(_appliedEnvelope, env))
                {
                    SetWindowRgn(_hwnd, CreateRectRgn(env.Left, env.Top, env.Right, env.Bottom), true);
                    _surfaceMode = 1;
                    _appliedEnvelope = env;
                    _hasAppliedEnvelope = true;
                }
                return;
            }
            desired = 0;
        }
        if (_surfaceMode != 0)
        {
            _surfaceMode = 0;
            _hasAppliedEnvelope = false;
            RestoreHitRegion();
        }
    }

    internal bool IsCursorOverHitRegion()
    {
        if (!GetCursorPos(out var cur)) return false;
        var rects = GetHitRegionsScreenRects();
        for (int i = 0; i < rects.Count; i++)
        {
            var r = rects[i];
            if (cur.X >= r.Left && cur.X < r.Right && cur.Y >= r.Top && cur.Y < r.Bottom)
                return true;
        }
        return false;
    }

    internal void PollNativeAltDrag(bool outsideHostCanvas = false)
    {
        _outsideHostCanvas = outsideHostCanvas;
        SyncDragSurface();
        bool lDown = IsLeftButtonPhysicallyDown();
        bool risingEdge = lDown && !_prevPollLButtonDown;
        _prevPollLButtonDown = lDown;
        if (risingEdge && _panelVisible && !_isDragging && _hwnd != IntPtr.Zero && IsAltPhysicallyDown() && IsCursorOverContentEnvelope())
            StartNativeDrag("alt_native_poll");
    }

    private void StartNativeDrag(string trigger)
    {
        if (_hwnd == IntPtr.Zero)
        {
            DragEventReported?.Invoke("drag_rejected", new { trigger, reason = "no_hwnd" });
            return;
        }
        if (_isDragging)
        {
            if (!string.Equals(trigger, "alt_native_poll", StringComparison.Ordinal))
                DragEventReported?.Invoke("drag_rejected", new { trigger, reason = "already_dragging" });
            return;
        }
        if (!IsLeftButtonPhysicallyDown())
        {
            DragEventReported?.Invoke("drag_rejected", new { trigger, reason = "lbutton_up" });
            return;
        }
        if (!GetCursorPos(out _dragStartMouse) || !GetWindowRect(_hwnd, out _dragStartWin))
        {
            DragEventReported?.Invoke("drag_rejected", new { trigger, reason = "metrics_failed" });
            return;
        }
        ReleaseCapture();
        if (_navCompleted && _webReady && _webView.CoreWebView2 != null)
            _ = _webView.CoreWebView2.ExecuteScriptAsync("window.__slSuppressClickUntil = Date.now() + 600;");
        _isDragging = true;
        _dragTrigger = trigger;
        SyncDragSurface();
        _lastPosX = _dragStartWin.Left;
        _lastPosY = _dragStartWin.Top;
        DragEventReported?.Invoke("drag_start", new
        {
            trigger,
            start_x = _dragStartWin.Left,
            start_y = _dragStartWin.Top,
            mouse_x = _dragStartMouse.X,
            mouse_y = _dragStartMouse.Y,
        });
        _dragTimer ??= new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(15) };
        _dragTimer.Tick -= OnDragTick;
        _dragTimer.Tick += OnDragTick;
        _dragTimer.Start();
    }

    private void StopNativeDrag(bool emitCancelled = false)
    {
        bool wasDragging = _isDragging;
        string prevTrigger = _dragTrigger;
        if (_dragTimer != null)
        {
            _dragTimer.Stop();
            _dragTimer.Tick -= OnDragTick;
        }
        _isDragging = false;
        _dragTrigger = "";
        SyncDragSurface();
        if (wasDragging && emitCancelled)
            DragEventReported?.Invoke("drag_end", new { trigger = prevTrigger, cancelled = true });
    }

    private void OnDragTick(object? sender, EventArgs e)
    {
        if (_hwnd == IntPtr.Zero || !_isDragging)
        {
            StopNativeDrag();
            return;
        }
        if (!IsLeftButtonPhysicallyDown())
        {
            bool gotRect = GetWindowRect(_hwnd, out var finalRc);
            string trigger = _dragTrigger;
            StopNativeDrag();
            if (gotRect)
            {
                int fw = finalRc.Right - finalRc.Left;
                int fh = finalRc.Bottom - finalRc.Top;
                var clamped = ClampFreePosition(finalRc.Left, finalRc.Top, fw, fh, GetAllWorkAreas());
                if (clamped.X != finalRc.Left || clamped.Y != finalRc.Top || clamped.Width != fw || clamped.Height != fh)
                    SetWindowPos(_hwnd, IntPtr.Zero, clamped.X, clamped.Y, clamped.Width, clamped.Height, SWP_NOZORDER | SWP_NOACTIVATE);
                int endX = clamped.X;
                int endY = clamped.Y;
                int endW = clamped.Width;
                int endH = clamped.Height;
                int movedPx = (int)Math.Round(Math.Sqrt(
                    Math.Pow(endX - _dragStartWin.Left, 2) + Math.Pow(endY - _dragStartWin.Top, 2)));
                _lastPosX = endX; _lastPosY = endY; _lastPosW = endW; _lastPosH = endH;
                if (movedPx > 0)
                {
                    _hasCustomPosition = true;
                    _hasPositioned = true;
                    if (_navCompleted && _webReady && _webView.CoreWebView2 != null)
                        _ = _webView.CoreWebView2.ExecuteScriptAsync("window.__slSuppressClickUntil = Date.now() + 250;");
                    BoundsCommitted?.Invoke(endX, endY, endW, _readingBaseHeightPx ?? endH);
                    BackdropRefreshRequested?.Invoke();
                }
                DragEventReported?.Invoke("drag_end", new { trigger, end_x = endX, end_y = endY, moved_px = movedPx });
            }
            return;
        }
        if (GetCursorPos(out var cur))
        {
            int nx = _dragStartWin.Left + (cur.X - _dragStartMouse.X);
            int ny = _dragStartWin.Top + (cur.Y - _dragStartMouse.Y);
            if (nx != _lastPosX || ny != _lastPosY)
            {
                _lastPosX = nx; _lastPosY = ny;
                SetWindowPos(_hwnd, IntPtr.Zero, nx, ny, 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE);
            }
        }
    }

    internal void TrackTargetWindow(IntPtr targetHwnd)
    {
        if (targetHwnd != IntPtr.Zero && targetHwnd != _hwnd)
            _lastTargetHwnd = targetHwnd;
        if (_hwnd == IntPtr.Zero) return;
        if (_hasCustomPosition || _isDragging) return;
        if (_hasPositioned && targetHwnd == _lastPositionedTargetHwnd) return;
        _readingBaseHeightPx = null;
        if (targetHwnd == IntPtr.Zero || !GetWindowRect(targetHwnd, out var rc))
        {
            DockToWorkArea();
            return;
        }
        var (work, sx, sy) = GetMonitorMetrics(targetHwnd);
        var p = ComputeInitialPosition(rc, work, GetAllWorkAreas(), sx, sy);
        _hasPositioned = true;
        _lastPositionedTargetHwnd = targetHwnd;
        ApplyPlacement(p);
    }

    private void DockToWorkArea()
    {
        if (_hwnd == IntPtr.Zero) return;
        _readingBaseHeightPx = null;
        var (work, sx, sy) = GetMonitorMetrics(_hwnd);
        int gapX = Math.Max(4, (int)Math.Round(GapCss * sx));
        int gapY = Math.Max(4, (int)Math.Round(GapCss * sy));
        int panelW = Math.Max(160, (int)Math.Round(DefaultWidthCss * sx));
        int panelH = Math.Min(Math.Max(320, (int)Math.Round(DefaultHeightCss * sy)), Math.Max(160, work.Bottom - work.Top - 2 * gapY));
        int x = Math.Max(work.Left, work.Right - panelW - gapX);
        int y = Math.Clamp(work.Top + (int)Math.Round(TightTopOffsetCss * sy), work.Top + gapY, Math.Max(work.Top + gapY, work.Bottom - panelH - gapY));
        ApplyPlacement(new PlacementResult("free", x, y, Math.Min(panelW, work.Right - work.Left), panelH));
    }

    internal void SetFocusMode(bool active)
    {
        if (_hwnd == IntPtr.Zero) return;
        int ex = GetWindowLong(_hwnd, GWL_EXSTYLE);
        if (active)
        {
            if (_noActivate)
            {
                SetWindowLong(_hwnd, GWL_EXSTYLE, (ex & ~WS_EX_NOACTIVATE) | WS_EX_TOOLWINDOW);
                _noActivate = false;
            }
            NativeBox.SetForegroundWindow(_hwnd);
            Activate();
            _webView.Focus();
        }
        else
        {
            if (!_noActivate)
            {
                SetWindowLong(_hwnd, GWL_EXSTYLE, ex | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW);
                _noActivate = true;
            }
            if (_lastTargetHwnd != IntPtr.Zero && _lastTargetHwnd != _hwnd)
                NativeBox.SetForegroundWindow(_lastTargetHwnd);
        }
    }

    private void RestoreHitRegion()
    {
        if (_hwnd == IntPtr.Zero) return;
        if (_lastHitLocalRects.Count == 0)
        {
            // Keep whole window transparent to clicks until UI reports active hit regions.
            SetWindowRgn(_hwnd, CreateRectRgn(0, 0, 0, 0), true);
            return;
        }
        IntPtr combined = CreateRectRgn(0, 0, 0, 0);
        foreach (var r in _lastHitLocalRects)
        {
            IntPtr part = CreateRectRgn(r.Left, r.Top, r.Right, r.Bottom);
            CombineRgn(combined, combined, part, RGN_OR);
            DeleteObject(part);
        }
        SetWindowRgn(_hwnd, combined, true);
    }

    private void ApplyHitRegions(List<Rect> cssRects)
    {
        if (_hwnd == IntPtr.Zero) return;
        if (cssRects.Count == 0)
        {
            _lastHitLocalRects = new List<NativeRect>();
            if (_surfaceMode == 0)
                RestoreHitRegion();
            else
                SyncDragSurface();
            return;
        }
        var dpi = VisualTreeHelper.GetDpi(this);
        var localRects = new List<NativeRect>(cssRects.Count);
        foreach (var r in cssRects)
        {
            int x1 = (int)Math.Floor(r.Left * dpi.DpiScaleX);
            int y1 = (int)Math.Floor(r.Top * dpi.DpiScaleY);
            int x2 = (int)Math.Ceiling(r.Right * dpi.DpiScaleX);
            int y2 = (int)Math.Ceiling(r.Bottom * dpi.DpiScaleY);
            localRects.Add(new NativeRect { Left = x1, Top = y1, Right = x2, Bottom = y2 });
        }
        _lastHitLocalRects = localRects;
        if (_surfaceMode == 0)
            RestoreHitRegion();
        else
            SyncDragSurface();
    }

    internal void SetPanelVisible(bool visible)
    {
        if (!visible) StopNativeDrag(emitCancelled: true);
        if (_hwnd == IntPtr.Zero || visible == _panelVisible) return;
        _panelVisible = visible;
        _prevPollLButtonDown = IsLeftButtonPhysicallyDown();
        ShowWindow(_hwnd, visible ? SW_SHOWNOACTIVATE : SW_HIDE);
        SyncDragSurface();
        if (_navCompleted && _webReady && _webView.CoreWebView2 != null)
            _ = _webView.CoreWebView2.ExecuteScriptAsync($"window.SecondLook?.setVisible?.({(visible ? "true" : "false")})");
        PanelVisibilityChanged?.Invoke(visible);
        if (visible) BackdropRefreshRequested?.Invoke();
    }

    internal void OpenConsult()
    {
        SetPanelVisible(true);
        SetFocusMode(true);
        if (_webReady && _webView.CoreWebView2 != null)
            _ = _webView.CoreWebView2.ExecuteScriptAsync("window.SecondLook?.openConsult?.()");
    }

    internal void Collapse()
    {
        if (_webReady && _webView.CoreWebView2 != null)
            _ = _webView.CoreWebView2.ExecuteScriptAsync("window.SecondLook?.collapse?.()");
        SetFocusMode(false);
    }
}
