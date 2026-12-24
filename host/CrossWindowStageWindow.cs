using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Windows;
using System.Windows.Interop;
using System.Windows.Media;

namespace SecondLook;

/// <summary>
/// Click-through, non-activating layered WPF window that draws soft static underline/wash
/// marks behind verified multi-line source quotes (M1).
/// </summary>
internal sealed class QuoteMarkLayerWindow : Window
{
    private const int GWL_EXSTYLE = -20;
    private const int WS_EX_TRANSPARENT = 0x00000020;
    private const int WS_EX_TOOLWINDOW = 0x00000080;
    private const int WS_EX_NOACTIVATE = 0x08000000;
    private const int SW_HIDE = 0;
    private const int SW_SHOWNOACTIVATE = 4;
    private const uint SWP_NOZORDER = 0x0004;
    private const uint SWP_NOACTIVATE = 0x0010;

    [DllImport("user32.dll")] static extern int GetWindowLong(IntPtr hWnd, int nIndex);
    [DllImport("user32.dll")] static extern int SetWindowLong(IntPtr hWnd, int nIndex, int dwNewLong);
    [DllImport("user32.dll")] static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
    [DllImport("user32.dll")] static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter, int X, int Y, int cx, int cy, uint uFlags);

    private readonly VisualCanvas _canvas = new();
    private IntPtr _hwnd = IntPtr.Zero;
    internal bool IsShowing { get; private set; }

    internal QuoteMarkLayerWindow()
    {
        WindowStyle = WindowStyle.None;
        AllowsTransparency = true;
        Background = Brushes.Transparent;
        Topmost = true;
        ShowInTaskbar = false;
        ShowActivated = false;
        ResizeMode = ResizeMode.NoResize;
        IsHitTestVisible = false;
        Content = _canvas;

        SourceInitialized += (_, _) =>
        {
            _hwnd = new WindowInteropHelper(this).Handle;
            int ex = GetWindowLong(_hwnd, GWL_EXSTYLE);
            SetWindowLong(_hwnd, GWL_EXSTYLE, ex | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TRANSPARENT);
        };
    }

    internal void ShowMarks(IReadOnlyList<OverlayWindow.NativeRect> rects, Color accent, double dpiScaleX, double dpiScaleY)
    {
        if (rects == null || rects.Count == 0)
        {
            HideImmediately();
            return;
        }
        int minL = int.MaxValue, minT = int.MaxValue, maxR = int.MinValue, maxB = int.MinValue;
        for (int i = 0; i < rects.Count; i++)
        {
            var r = rects[i];
            if (r.Left < minL) minL = r.Left;
            if (r.Top < minT) minT = r.Top;
            if (r.Right > maxR) maxR = r.Right;
            if (r.Bottom > maxB) maxB = r.Bottom;
        }
        const int padX = 4, padY = 2;
        int winX = minL - padX;
        int winY = minT - padY;
        int winW = Math.Max(12, (maxR - minL) + padX * 2);
        int winH = Math.Max(12, (maxB - minT) + padY * 2);

        double sx = dpiScaleX > 0.1 ? dpiScaleX : 1.0;
        double sy = dpiScaleY > 0.1 ? dpiScaleY : 1.0;

        if (_hwnd == IntPtr.Zero) Show();
        SetWindowPos(_hwnd, IntPtr.Zero, winX, winY, winW, winH, SWP_NOZORDER | SWP_NOACTIVATE);
        ShowWindow(_hwnd, SW_SHOWNOACTIVATE);
        IsShowing = true;

        var localRects = new List<Rect>(rects.Count);
        for (int i = 0; i < rects.Count; i++)
        {
            var r = rects[i];
            localRects.Add(new Rect(
                (r.Left - winX) / sx,
                (r.Top - winY) / sy,
                Math.Max(4.0, (r.Right - r.Left) / sx),
                Math.Max(4.0, (r.Bottom - r.Top) / sy)));
        }
        _canvas.UpdateMarks(localRects, accent);
    }

    internal void HideImmediately()
    {
        if (IsShowing && _hwnd != IntPtr.Zero)
            ShowWindow(_hwnd, SW_HIDE);
        IsShowing = false;
        _canvas.Clear();
    }

    private sealed class VisualCanvas : FrameworkElement
    {
        private List<Rect> _rects = new();
        private Color _accent = Color.FromRgb(0x78, 0x67, 0xeb);

        internal void UpdateMarks(List<Rect> rects, Color accent)
        {
            _rects = rects;
            _accent = accent;
            InvalidateVisual();
        }

        internal void Clear()
        {
            _rects = new List<Rect>();
            InvalidateVisual();
        }

        protected override void OnRender(DrawingContext dc)
        {
            base.OnRender(dc);
            if (_rects.Count == 0) return;

            var washBrush = new LinearGradientBrush(
                new GradientStopCollection
                {
                    new(Color.FromArgb(0x00, 0x7d, 0xb9, 0xff), 0.0),
                    new(Color.FromArgb(0x38, 0x7d, 0xb9, 0xff), 0.14),
                    new(Color.FromArgb(0x46, _accent.R, _accent.G, _accent.B), 0.50),
                    new(Color.FromArgb(0x34, _accent.R, _accent.G, _accent.B), 0.86),
                    new(Color.FromArgb(0x00, _accent.R, _accent.G, _accent.B), 1.0),
                },
                new Point(0, 0.5),
                new Point(1, 0.5));
            washBrush.Freeze();

            var lineBrush = new LinearGradientBrush(
                new GradientStopCollection
                {
                    new(Color.FromArgb(0x00, 0x7d, 0xb9, 0xff), 0.0),
                    new(Color.FromArgb(0x70, 0x7d, 0xb9, 0xff), 0.12),
                    new(Color.FromArgb(0x88, _accent.R, _accent.G, _accent.B), 0.55),
                    new(Color.FromArgb(0x68, _accent.R, _accent.G, _accent.B), 0.88),
                    new(Color.FromArgb(0x00, _accent.R, _accent.G, _accent.B), 1.0),
                },
                new Point(0, 0.5),
                new Point(1, 0.5));
            lineBrush.Freeze();

            foreach (var r in _rects)
            {
                // Soft wash hugging the lower 8 DIP of each quoted line (mirrors loft-tide.html [data-from].marked).
                double washH = Math.Min(8.0, Math.Max(4.0, r.Height * 0.36));
                var washRect = new Rect(r.Left, r.Bottom - washH, r.Width, washH);
                dc.DrawRoundedRectangle(washBrush, null, washRect, 3.0, 3.0);

                double barY = r.Bottom - 2.0;
                dc.DrawRoundedRectangle(lineBrush, null, new Rect(r.Left, barY, r.Width, 2.2), 1.1, 1.1);
            }
        }
    }
}

/// <summary>
/// Click-through, non-activating transient native window rendering loft-tide cross-window
/// silk ribbons across a minimal bounding box clamped to the virtual desktop (M3).
/// Never expands the main overlay hit region and hides immediately when finished or cancelled.
/// </summary>
internal sealed class CrossWindowStageWindow : Window
{
    private const int GWL_EXSTYLE = -20;
    private const int WS_EX_TRANSPARENT = 0x00000020;
    private const int WS_EX_TOOLWINDOW = 0x00000080;
    private const int WS_EX_NOACTIVATE = 0x08000000;
    private const int SW_HIDE = 0;
    private const int SW_SHOWNOACTIVATE = 4;
    private const uint SWP_NOZORDER = 0x0004;
    private const uint SWP_NOACTIVATE = 0x0010;
    private const double TAU = Math.PI * 2.0;

    [DllImport("user32.dll")] static extern int GetWindowLong(IntPtr hWnd, int nIndex);
    [DllImport("user32.dll")] static extern int SetWindowLong(IntPtr hWnd, int nIndex, int dwNewLong);
    [DllImport("user32.dll")] static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
    [DllImport("user32.dll")] static extern bool SetWindowPos(IntPtr hWnd, IntPtr hWndInsertAfter, int X, int Y, int cx, int cy, uint uFlags);
    [DllImport("user32.dll")] static extern int GetSystemMetrics(int nIndex);

    private static readonly Color[] DefaultPalette =
    {
        Color.FromRgb(0x82, 0xba, 0xfb),
        Color.FromRgb(0x63, 0x8c, 0xec),
        Color.FromRgb(0x66, 0x9b, 0xff),
        Color.FromRgb(0x78, 0x67, 0xeb),
        Color.FromRgb(0xaa, 0x83, 0xf5),
    };

    private static readonly (double Offset, double Peak, double Power)[] Fibres =
    {
        (-1.00, 0.31, 0.13), (-0.78, 0.46, 0.21), (-0.64, 0.32, 0.19), (-0.57, 0.54, 0.18),
        (-0.32, 0.66, 0.23), (-0.11, 0.53, 0.32), ( 0.04, 0.61, 0.26), ( 0.17, 0.71, 0.18),
        ( 0.37, 0.48, 0.21), ( 0.56, 0.34, 0.18), ( 0.69, 0.57, 0.21), ( 1.00, 0.43, 0.13),
    };

    private readonly StageCanvas _canvas = new();
    private readonly Stopwatch _clock = new();
    private IntPtr _hwnd = IntPtr.Zero;
    private bool _rendering;
    private ActiveFlight? _flight;
    internal bool IsPlaying => _flight != null;

    private sealed record ActiveFlight(
        string Kind,
        Point StartDip,
        Point EndDip,
        double DurationMs,
        Color[] Palette,
        bool ReducedMotion,
        double LengthDip);

    internal CrossWindowStageWindow()
    {
        WindowStyle = WindowStyle.None;
        AllowsTransparency = true;
        Background = Brushes.Transparent;
        Topmost = true;
        ShowInTaskbar = false;
        ShowActivated = false;
        ResizeMode = ResizeMode.NoResize;
        IsHitTestVisible = false;
        Content = _canvas;

        SourceInitialized += (_, _) =>
        {
            _hwnd = new WindowInteropHelper(this).Handle;
            int ex = GetWindowLong(_hwnd, GWL_EXSTYLE);
            SetWindowLong(_hwnd, GWL_EXSTYLE, ex | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TRANSPARENT);
        };
    }

    internal static OverlayWindow.NativeRect ComputeMinimalBounds(
        Point p0Phys,
        Point p1Phys,
        int padPhys,
        OverlayWindow.NativeRect virtualBounds)
    {
        int pad = Math.Max(0, padPhys);
        int left = (int)Math.Floor(Math.Min(p0Phys.X, p1Phys.X)) - pad;
        int top = (int)Math.Floor(Math.Min(p0Phys.Y, p1Phys.Y)) - pad;
        int right = (int)Math.Ceiling(Math.Max(p0Phys.X, p1Phys.X)) + pad;
        int bottom = (int)Math.Ceiling(Math.Max(p0Phys.Y, p1Phys.Y)) + pad;

        left = Math.Max(virtualBounds.Left, Math.Min(virtualBounds.Right - 8, left));
        top = Math.Max(virtualBounds.Top, Math.Min(virtualBounds.Bottom - 8, top));
        right = Math.Max(left + 8, Math.Min(virtualBounds.Right, right));
        bottom = Math.Max(top + 8, Math.Min(virtualBounds.Bottom, bottom));
        return new OverlayWindow.NativeRect { Left = left, Top = top, Right = right, Bottom = bottom };
    }

    internal static Point ConvertPanelCssToScreenPhys(
        OverlayWindow.NativeRect overlayPhysRect,
        double dpiScaleX,
        double dpiScaleY,
        double cssX,
        double cssY)
    {
        double sx = dpiScaleX > 0.1 ? dpiScaleX : 1.0;
        double sy = dpiScaleY > 0.1 ? dpiScaleY : 1.0;
        return new Point(overlayPhysRect.Left + cssX * sx, overlayPhysRect.Top + cssY * sy);
    }

    internal static (string Precision, bool Cancelled, string Reason) ClassifyAdoptLanding(
        bool cancelled,
        long elapsedMs,
        bool hasLines,
        bool hasComposer)
    {
        if (cancelled) return ("none", true, "cancelled");
        if (elapsedMs > 1200) return ("none", true, "late");
        if (hasLines) return ("lines", false, "ok");
        if (hasComposer) return ("composer", false, "composer_fallback");
        return ("none", false, "no_target_rect");
    }

    private static OverlayWindow.NativeRect GetVirtualScreenBounds()
    {
        int x = GetSystemMetrics(76);
        int y = GetSystemMetrics(77);
        int w = Math.Max(640, GetSystemMetrics(78));
        int h = Math.Max(480, GetSystemMetrics(79));
        return new OverlayWindow.NativeRect { Left = x, Top = y, Right = x + w, Bottom = y + h };
    }

    internal void Play(
        string kind,
        Point fromPhys,
        Point toPhys,
        double dpiScaleX,
        double dpiScaleY,
        double? durationMs = null,
        Color[]? palette = null,
        bool reducedMotion = false)
    {
        var bounds = ComputeMinimalBounds(fromPhys, toPhys, 56, GetVirtualScreenBounds());
        int bw = Math.Max(16, bounds.Right - bounds.Left);
        int bh = Math.Max(16, bounds.Bottom - bounds.Top);
        double sx = dpiScaleX > 0.1 ? dpiScaleX : 1.0;
        double sy = dpiScaleY > 0.1 ? dpiScaleY : 1.0;

        var startDip = new Point((fromPhys.X - bounds.Left) / sx, (fromPhys.Y - bounds.Top) / sy);
        var endDip = new Point((toPhys.X - bounds.Left) / sx, (toPhys.Y - bounds.Top) / sy);
        double dist = Math.Sqrt(Math.Pow(endDip.X - startDip.X, 2) + Math.Pow(endDip.Y - startDip.Y, 2));
        double defaultDur = string.Equals(kind, "return", StringComparison.OrdinalIgnoreCase)
            ? Math.Max(520.0, Math.Min(720.0, 395.0 + dist * 0.46))
            : Math.Max(680.0, Math.Min(1150.0, 560.0 + dist * 0.55));
        double dur = reducedMotion ? 260.0 : Math.Max(160.0, Math.Min(2000.0, durationMs ?? defaultDur));

        _flight = new ActiveFlight(
            string.IsNullOrWhiteSpace(kind) ? "outgoing" : kind,
            startDip,
            endDip,
            dur,
            (palette != null && palette.Length > 0) ? palette : DefaultPalette,
            reducedMotion,
            Math.Max(1.0, dist));

        if (_hwnd == IntPtr.Zero) Show();
        SetWindowPos(_hwnd, IntPtr.Zero, bounds.Left, bounds.Top, bw, bh, SWP_NOZORDER | SWP_NOACTIVATE);
        ShowWindow(_hwnd, SW_SHOWNOACTIVATE);

        _clock.Restart();
        _canvas.SetFrame(_flight, 0.0);
        if (!_rendering)
        {
            _rendering = true;
            CompositionTarget.Rendering += OnRenderTick;
        }
    }

    internal void Cancel(string reason = "cancelled")
    {
        if (_rendering)
        {
            CompositionTarget.Rendering -= OnRenderTick;
            _rendering = false;
        }
        _clock.Stop();
        _flight = null;
        _canvas.Clear();
        if (_hwnd != IntPtr.Zero)
            ShowWindow(_hwnd, SW_HIDE);
    }

    private void OnRenderTick(object? sender, EventArgs e)
    {
        var fl = _flight;
        if (fl == null)
        {
            Cancel("empty");
            return;
        }
        double total = _clock.Elapsed.TotalMilliseconds / fl.DurationMs;
        if (total >= 1.0)
        {
            Cancel("completed");
            return;
        }
        _canvas.SetFrame(fl, total);
    }

    private static double Smooth(double x)
    {
        if (x <= 0) return 0;
        if (x >= 1) return 1;
        return x * x * (3.0 - 2.0 * x);
    }

    private static double DriftPhase(double u, double total, double length)
    {
        double span = Math.Min(370.0, 0.69 * length);
        double delay = span / (1.5 * length + span);
        return Smooth((total - delay * (1.0 - u)) / Math.Max(0.01, 1.0 - delay));
    }

    private static (double Spread, double Roll, double Offset) FoldWave(double p, double total, double scale)
    {
        double spread = scale * Smooth(p / 0.27) * (1.0 - Smooth((p - 0.74) / 0.24));
        double roll = TAU * (0.73 * p - 0.31 * total);
        double offset = spread * (8.0 * Math.Sin(roll - 0.6) + 4.0 * Math.Sin(1.7 * roll + 0.4) - 9.0 * Math.Sin(TAU * (p - 0.08)));
        return (spread, roll, offset);
    }

    private static Point CubicBezier(double u, Point a, Point b, Point c, Point d)
    {
        double v = 1.0 - u;
        return new Point(
            v * v * v * a.X + 3 * v * v * u * b.X + 3 * v * u * u * c.X + u * u * u * d.X,
            v * v * v * a.Y + 3 * v * v * u * b.Y + 3 * v * u * u * c.Y + u * u * u * d.Y);
    }

    private sealed class StageCanvas : FrameworkElement
    {
        private ActiveFlight? _flight;
        private double _total;

        internal void SetFrame(ActiveFlight flight, double total)
        {
            _flight = flight;
            _total = total;
            InvalidateVisual();
        }

        internal void Clear()
        {
            _flight = null;
            _total = 0.0;
            InvalidateVisual();
        }

        protected override void OnRender(DrawingContext dc)
        {
            base.OnRender(dc);
            var fl = _flight;
            if (fl == null) return;

            double depth = Smooth(_total / 0.19) * (1.0 - Smooth((_total - 0.74) / 0.26));
            if (depth <= 0.004) return;

            if (fl.ReducedMotion)
            {
                var dotBrush = new RadialGradientBrush(
                    Color.FromArgb((byte)(120 * depth), 0x82, 0x9b, 0xff),
                    Color.FromArgb(0, 0x82, 0x9b, 0xff));
                dc.DrawEllipse(dotBrush, null, fl.EndDip, 22, 10);
                return;
            }

            Point p0 = fl.StartDip;
            Point p1 = fl.EndDip;
            double dx = p1.X - p0.X;
            double dy = p1.Y - p0.Y;
            Point c1 = new(p0.X + dx * 0.32, p0.Y + dy * 0.10 - Math.Min(42.0, Math.Abs(dx) * 0.14));
            Point c2 = new(p0.X + dx * 0.70, p1.Y - dy * 0.08 - Math.Min(28.0, Math.Abs(dx) * 0.10));

            const int samples = 44;
            var segPts = new Point[samples + 1];
            var segNx = new double[samples + 1];
            var segNy = new double[samples + 1];
            var segSpread = new double[samples + 1];
            var segRoll = new double[samples + 1];
            var segOffset = new double[samples + 1];

            double scale = Math.Min(1.0, fl.LengthDip / 250.0);
            for (int i = 0; i <= samples; i++)
            {
                double u = (double)i / samples;
                double p = DriftPhase(u, _total, fl.LengthDip);
                var pt = CubicBezier(p, p0, c1, c2, p1);
                var lo = CubicBezier(Math.Max(0, p - 0.04), p0, c1, c2, p1);
                var hi = CubicBezier(Math.Min(1, p + 0.04), p0, c1, c2, p1);
                double tan = Math.Atan2(hi.Y - lo.Y, hi.X - lo.X);
                var wave = FoldWave(p, _total, scale);
                segPts[i] = pt;
                segNx[i] = -Math.Sin(tan);
                segNy[i] = Math.Cos(tan);
                segSpread[i] = wave.Spread;
                segRoll[i] = wave.Roll;
                segOffset[i] = wave.Offset;
            }

            // Soft landing glow hugging start and target points
            double lift = Smooth(_total / 0.25);
            if (lift < 1.0)
            {
                var startGlow = new RadialGradientBrush(
                    Color.FromArgb((byte)(76 * (1.0 - lift)), 0x9f, 0x8f, 0xff),
                    Color.FromArgb(0, 0xa0, 0xbc, 0xff));
                dc.DrawEllipse(startGlow, null, p0, 28, 8);
            }

            for (int j = 0; j < Fibres.Length; j++)
            {
                var (b, peak, power) = Fibres[j];
                var col = fl.Palette[j * fl.Palette.Length / Fibres.Length];
                var geo = new StreamGeometry();
                Point first = default, last = default;
                using (var ctx = geo.Open())
                {
                    for (int i = 0; i <= samples; i++)
                    {
                        double turn = segRoll[i] + 0.33 * b;
                        double fan = 14.0 * b * Math.Cos(turn) + 5.0 * Math.Sin(turn * 1.28 + b * 3.6);
                        double shift = segOffset[i] + segSpread[i] * fan + b * 1.8;
                        var rp = new Point(segPts[i].X + shift * segNx[i], segPts[i].Y + shift * segNy[i]);
                        if (i == 0) { first = rp; ctx.BeginFigure(rp, false, false); }
                        else ctx.LineTo(rp, true, true);
                        last = rp;
                    }
                }
                geo.Freeze();

                byte alphaMax = (byte)Math.Clamp(255.0 * depth * power * 0.91, 0, 255);
                byte alphaMid = (byte)(alphaMax * 0.45);
                var grad = new LinearGradientBrush
                {
                    MappingMode = BrushMappingMode.Absolute,
                    StartPoint = first,
                    EndPoint = last,
                    GradientStops =
                    {
                        new(Color.FromArgb(0, col.R, col.G, col.B), 0.0),
                        new(Color.FromArgb(alphaMid, col.R, col.G, col.B), peak * 0.5),
                        new(Color.FromArgb(alphaMax, col.R, col.G, col.B), peak),
                        new(Color.FromArgb(alphaMid, col.R, col.G, col.B), 0.5 + peak * 0.5),
                        new(Color.FromArgb(0, col.R, col.G, col.B), 1.0),
                    },
                };
                grad.Freeze();
                var pen = new Pen(grad, j == 5 ? 1.08 : 0.84)
                {
                    StartLineCap = PenLineCap.Round,
                    EndLineCap = PenLineCap.Round,
                    LineJoin = PenLineJoin.Round,
                };
                pen.Freeze();
                dc.DrawGeometry(null, pen, geo);
            }
        }
    }
}
