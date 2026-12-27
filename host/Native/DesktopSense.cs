using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;

namespace SecondLook;

internal static class DesktopSense
{
    private const int SM_XVIRTUALSCREEN = 76;
    private const int SM_YVIRTUALSCREEN = 77;
    private const int SM_CXVIRTUALSCREEN = 78;
    private const int SM_CYVIRTUALSCREEN = 79;
    private const uint SRCCOPY = 0x00CC0020;
    private const uint DIB_RGB_COLORS = 0;

    [DllImport("user32.dll")] static extern IntPtr GetDC(IntPtr hWnd);
    [DllImport("user32.dll")] static extern int ReleaseDC(IntPtr hWnd, IntPtr hDC);
    [DllImport("user32.dll")] static extern int GetSystemMetrics(int nIndex);
    [DllImport("gdi32.dll")] static extern IntPtr CreateCompatibleDC(IntPtr hdc);
    [DllImport("gdi32.dll")] static extern bool DeleteDC(IntPtr hdc);
    [DllImport("gdi32.dll")] static extern IntPtr CreateCompatibleBitmap(IntPtr hdc, int nWidth, int nHeight);
    [DllImport("gdi32.dll")] static extern IntPtr SelectObject(IntPtr hdc, IntPtr h);
    [DllImport("gdi32.dll")] static extern bool DeleteObject(IntPtr hObject);
    [DllImport("gdi32.dll")] static extern bool BitBlt(IntPtr hdc, int x, int y, int cx, int cy, IntPtr hdcSrc, int x1, int y1, uint rop);
    [DllImport("gdi32.dll")] static extern int GetDIBits(IntPtr hdc, IntPtr hbm, uint start, uint cLines, [Out] byte[] lpvBits, ref BITMAPINFO lpbmi, uint usage);

    [StructLayout(LayoutKind.Sequential)]
    private struct BITMAPINFOHEADER
    {
        public uint biSize;
        public int biWidth;
        public int biHeight;
        public ushort biPlanes;
        public ushort biBitCount;
        public uint biCompression;
        public uint biSizeImage;
        public int biXPelsPerMeter;
        public int biYPelsPerMeter;
        public uint biClrUsed;
        public uint biClrImportant;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct BITMAPINFO
    {
        public BITMAPINFOHEADER bmiHeader;
        public uint bmiColors;
    }

    internal readonly record struct BackdropSnapshot(double BgLuma, string TargetTheme);

    internal readonly record struct PresenceSnapshot(
        double DirX,
        double DirY,
        string TargetSide,
        double PointerXCss,
        double PointerYCss,
        double PointerDistCss,
        bool PointerNear);

    internal static PresenceSnapshot ComputePresence(
        OverlayWindow.NativeRect overlayRect,
        OverlayWindow.NativeRect targetRect,
        OverlayWindow.NativePoint cursorPx,
        double dpiScaleX,
        double dpiScaleY)
    {
        double sx = dpiScaleX > 0.1 ? dpiScaleX : 1.0;
        double sy = dpiScaleY > 0.1 ? dpiScaleY : 1.0;

        double ocx = (overlayRect.Left + overlayRect.Right) * 0.5;
        double ocy = (overlayRect.Top + overlayRect.Bottom) * 0.5;
        double tcx = (targetRect.Left + targetRect.Right) * 0.5;
        double tcy = (targetRect.Top + targetRect.Bottom) * 0.5;
        double dx = tcx - ocx;
        double dy = tcy - ocy;
        double len = Math.Sqrt(dx * dx + dy * dy);
        double dirX = len > 1e-3 ? dx / len : 0.0;
        double dirY = len > 1e-3 ? dy / len : 0.0;

        string side;
        if (targetRect.Right <= overlayRect.Left + 4) side = "left";
        else if (targetRect.Left >= overlayRect.Right - 4) side = "right";
        else if (targetRect.Bottom <= overlayRect.Top + 4) side = "above";
        else if (targetRect.Top >= overlayRect.Bottom - 4) side = "below";
        else side = "overlap";

        double ptrXCss = (cursorPx.X - overlayRect.Left) / sx;
        double ptrYCss = (cursorPx.Y - overlayRect.Top) / sy;

        double gapX = cursorPx.X < overlayRect.Left ? (overlayRect.Left - cursorPx.X)
                    : cursorPx.X > overlayRect.Right ? (cursorPx.X - overlayRect.Right) : 0;
        double gapY = cursorPx.Y < overlayRect.Top ? (overlayRect.Top - cursorPx.Y)
                    : cursorPx.Y > overlayRect.Bottom ? (cursorPx.Y - overlayRect.Bottom) : 0;
        double distCss = Math.Sqrt((gapX / sx) * (gapX / sx) + (gapY / sy) * (gapY / sy));

        return new PresenceSnapshot(
            Math.Round(dirX, 3),
            Math.Round(dirY, 3),
            side,
            Math.Round(ptrXCss, 1),
            Math.Round(ptrYCss, 1),
            Math.Round(distCss, 1),
            distCss <= 220.0);
    }

    internal static double ComputeLuma(byte r, byte g, byte b)
        => (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0;

    internal static string ClassifyTheme(double bgLuma, string? previousTheme)
    {
        if (string.Equals(previousTheme, "dark", StringComparison.Ordinal))
            return bgLuma >= 0.56 ? "light" : "dark";
        if (string.Equals(previousTheme, "light", StringComparison.Ordinal))
            return bgLuma <= 0.44 ? "dark" : "light";
        return bgLuma < 0.50 ? "dark" : "light";
    }

    private static bool IsInsideExpanded(int x, int y, OverlayWindow.NativeRect r, int pad)
        => x >= r.Left - pad && x < r.Right + pad && y >= r.Top - pad && y < r.Bottom + pad;

    internal static bool ComputeBackdropFromBgra(
        byte[] bgra,
        int width,
        int height,
        int stride,
        OverlayWindow.NativeRect captureRect,
        OverlayWindow.NativeRect overlayRect,
        IReadOnlyList<OverlayWindow.NativeRect>? excludeScreenRects,
        string? previousTheme,
        out BackdropSnapshot snapshot)
    {
        snapshot = default;
        if (width <= 0 || height <= 0 || stride < width * 4 || bgra.Length < stride * height)
            return false;

        int ovW = overlayRect.Right - overlayRect.Left;
        int ovH = overlayRect.Bottom - overlayRect.Top;
        if (ovW <= 0 || ovH <= 0) return false;

        var lumas = new List<double>(40);

        void TryAddPoint(int sx, int sy, bool checkExcludes)
        {
            if (sx < captureRect.Left || sx >= captureRect.Right || sy < captureRect.Top || sy >= captureRect.Bottom)
                return;
            if (checkExcludes && excludeScreenRects != null)
            {
                for (int i = 0; i < excludeScreenRects.Count; i++)
                {
                    if (IsInsideExpanded(sx, sy, excludeScreenRects[i], 16))
                        return;
                }
            }
            int lx = sx - captureRect.Left;
            int ly = sy - captureRect.Top;
            if (lx < 0 || lx >= width || ly < 0 || ly >= height) return;
            int off = ly * stride + lx * 4;
            if (off + 2 >= bgra.Length) return;
            byte b = bgra[off];
            byte g = bgra[off + 1];
            byte r = bgra[off + 2];
            lumas.Add(ComputeLuma(r, g, b));
        }

        // 4 x 6 uniform interior grid avoiding reported hit regions (+16px margin).
        const int cols = 4;
        const int rows = 6;
        for (int r = 0; r < rows; r++)
        {
            int sy = overlayRect.Top + (int)Math.Round(((r + 0.5) / rows) * ovH);
            for (int c = 0; c < cols; c++)
            {
                int sx = overlayRect.Left + (int)Math.Round(((c + 0.5) / cols) * ovW);
                TryAddPoint(sx, sy, checkExcludes: true);
            }
        }

        // Fallback ring 8px outside overlay edges when too few interior points remain.
        if (lumas.Count < 4)
        {
            const int ringOffset = 8;
            const int perEdge = 4;
            for (int i = 0; i < perEdge; i++)
            {
                double t = (i + 0.5) / perEdge;
                int ex = overlayRect.Left + (int)Math.Round(t * ovW);
                int ey = overlayRect.Top + (int)Math.Round(t * ovH);
                TryAddPoint(ex, overlayRect.Top - ringOffset, checkExcludes: false);
                TryAddPoint(ex, overlayRect.Bottom + ringOffset - 1, checkExcludes: false);
                TryAddPoint(overlayRect.Left - ringOffset, ey, checkExcludes: false);
                TryAddPoint(overlayRect.Right + ringOffset - 1, ey, checkExcludes: false);
            }
        }

        if (lumas.Count == 0) return false;
        lumas.Sort();
        int mid = lumas.Count / 2;
        double median = (lumas.Count & 1) == 1 ? lumas[mid] : (lumas[mid - 1] + lumas[mid]) * 0.5;
        double rounded = Math.Round(median, 3);
        snapshot = new BackdropSnapshot(rounded, ClassifyTheme(rounded, previousTheme));
        return true;
    }

    internal static bool TrySampleBackdrop(
        OverlayWindow.NativeRect overlayRect,
        IReadOnlyList<OverlayWindow.NativeRect>? excludeScreenRects,
        string? previousTheme,
        out BackdropSnapshot snapshot)
    {
        snapshot = default;
        int vx = GetSystemMetrics(SM_XVIRTUALSCREEN);
        int vy = GetSystemMetrics(SM_YVIRTUALSCREEN);
        int vw = GetSystemMetrics(SM_CXVIRTUALSCREEN);
        int vh = GetSystemMetrics(SM_CYVIRTUALSCREEN);
        if (vw <= 0 || vh <= 0) return false;

        int capLeft = Math.Max(vx, overlayRect.Left - 10);
        int capTop = Math.Max(vy, overlayRect.Top - 10);
        int capRight = Math.Min(vx + vw, overlayRect.Right + 10);
        int capBottom = Math.Min(vy + vh, overlayRect.Bottom + 10);
        int width = capRight - capLeft;
        int height = capBottom - capTop;
        if (width <= 0 || height <= 0 || width > 4096 || height > 4096)
            return false;

        var captureRect = new OverlayWindow.NativeRect
        {
            Left = capLeft,
            Top = capTop,
            Right = capRight,
            Bottom = capBottom,
        };

        IntPtr screenDc = IntPtr.Zero;
        IntPtr memDc = IntPtr.Zero;
        IntPtr hBmp = IntPtr.Zero;
        IntPtr oldBmp = IntPtr.Zero;
        try
        {
            screenDc = GetDC(IntPtr.Zero);
            if (screenDc == IntPtr.Zero) return false;
            memDc = CreateCompatibleDC(screenDc);
            if (memDc == IntPtr.Zero) return false;
            hBmp = CreateCompatibleBitmap(screenDc, width, height);
            if (hBmp == IntPtr.Zero) return false;
            oldBmp = SelectObject(memDc, hBmp);
            if (oldBmp == IntPtr.Zero) return false;

            if (!BitBlt(memDc, 0, 0, width, height, screenDc, capLeft, capTop, SRCCOPY))
                return false;

            int stride = width * 4;
            var bgra = new byte[stride * height];
            var bmi = new BITMAPINFO
            {
                bmiHeader = new BITMAPINFOHEADER
                {
                    biSize = (uint)Marshal.SizeOf<BITMAPINFOHEADER>(),
                    biWidth = width,
                    biHeight = -height, // top-down BGRA
                    biPlanes = 1,
                    biBitCount = 32,
                    biCompression = 0, // BI_RGB
                    biSizeImage = (uint)bgra.Length,
                }
            };
            int lines = GetDIBits(memDc, hBmp, 0, (uint)height, bgra, ref bmi, DIB_RGB_COLORS);
            if (lines <= 0) return false;

            return ComputeBackdropFromBgra(bgra, width, height, stride, captureRect, overlayRect, excludeScreenRects, previousTheme, out snapshot);
        }
        catch
        {
            return false;
        }
        finally
        {
            if (memDc != IntPtr.Zero && oldBmp != IntPtr.Zero) SelectObject(memDc, oldBmp);
            if (hBmp != IntPtr.Zero) DeleteObject(hBmp);
            if (memDc != IntPtr.Zero) DeleteDC(memDc);
            if (screenDc != IntPtr.Zero) ReleaseDC(IntPtr.Zero, screenDc);
        }
    }
}
