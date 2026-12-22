using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using Interop.UIAutomationClient;

namespace SecondLook;

internal static class DesktopSense
{
    private const int SM_XVIRTUALSCREEN = 76;
    private const int SM_YVIRTUALSCREEN = 77;
    private const int SM_CXVIRTUALSCREEN = 78;
    private const int SM_CYVIRTUALSCREEN = 79;
    private const uint SRCCOPY = 0x00CC0020;
    private const uint DIB_RGB_COLORS = 0;

    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr hWnd, out OverlayWindow.NativeRect lpRect);
    [DllImport("user32.dll")] static extern bool GetClientRect(IntPtr hWnd, out OverlayWindow.NativeRect lpRect);
    [DllImport("user32.dll")] static extern bool ClientToScreen(IntPtr hWnd, ref OverlayWindow.NativePoint lpPoint);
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

    static void ReleaseCom(object? obj)
    {
        if (obj != null && Marshal.IsComObject(obj))
        {
            try { Marshal.ReleaseComObject(obj); } catch { }
        }
    }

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

    internal static bool TryGetClientScreenRect(IntPtr hwnd, out OverlayWindow.NativeRect rect)
    {
        rect = default;
        if (hwnd == IntPtr.Zero || !GetClientRect(hwnd, out var cr)) return false;
        var tl = new OverlayWindow.NativePoint { X = cr.Left, Y = cr.Top };
        var br = new OverlayWindow.NativePoint { X = cr.Right, Y = cr.Bottom };
        if (!ClientToScreen(hwnd, ref tl) || !ClientToScreen(hwnd, ref br)) return false;
        rect = new OverlayWindow.NativeRect { Left = tl.X, Top = tl.Y, Right = br.X, Bottom = br.Y };
        return rect.Right > rect.Left && rect.Bottom > rect.Top;
    }

    internal static bool AreRectsNearSame(OverlayWindow.NativeRect a, OverlayWindow.NativeRect b, int tolerancePx = 4)
        => Math.Abs(a.Left - b.Left) <= tolerancePx
        && Math.Abs(a.Top - b.Top) <= tolerancePx
        && Math.Abs(a.Right - b.Right) <= tolerancePx
        && Math.Abs(a.Bottom - b.Bottom) <= tolerancePx;

    internal static bool TryMergeUniqueQuoteCandidate(
        ref bool hasCandidate,
        ref OverlayWindow.NativeRect uniqueRect,
        OverlayWindow.NativeRect candRect,
        int tolerancePx = 4)
    {
        if (!hasCandidate)
        {
            uniqueRect = candRect;
            hasCandidate = true;
            return true;
        }
        // Ignore duplicate hits at the same physical location reported by nested UIA_DocumentControlTypeId nodes.
        if (AreRectsNearSame(uniqueRect, candRect, tolerancePx))
            return true;
        return false;
    }

    internal static bool EvaluateQuoteMatch(
        string quote,
        string? matchedText,
        int totalMatches,
        OverlayWindow.NativeRect candidateRect,
        OverlayWindow.NativeRect viewRect,
        OverlayWindow.NativeRect? composerRect,
        out OverlayWindow.NativeRect clippedRect)
    {
        clippedRect = default;
        if (string.IsNullOrWhiteSpace(quote)) return false;
        string clean = quote.Trim();
        if (clean.Length < 2) return false;
        if (totalMatches != 1) return false;
        // Require full verbatim match (no prefix-only fallback).
        if (!string.Equals(matchedText?.Trim(), clean, StringComparison.Ordinal)) return false;

        int cw = candidateRect.Right - candidateRect.Left;
        int ch = candidateRect.Bottom - candidateRect.Top;
        if (cw < 8 || ch < 8) return false;

        // Reject off-screen / scrolled-out matches strictly.
        if (candidateRect.Right <= viewRect.Left + 4
            || candidateRect.Left >= viewRect.Right - 4
            || candidateRect.Bottom <= viewRect.Top + 4
            || candidateRect.Top >= viewRect.Bottom - 4)
            return false;

        // Reject matches inside or heavily overlapping the composer input box (same text typed by user).
        if (composerRect is { } comp && comp.Right > comp.Left && comp.Bottom > comp.Top)
        {
            int cx = (candidateRect.Left + candidateRect.Right) / 2;
            int cy = (candidateRect.Top + candidateRect.Bottom) / 2;
            bool centerInComposer = cx >= comp.Left && cx <= comp.Right && cy >= comp.Top && cy <= comp.Bottom;
            if (centerInComposer) return false;

            int il = Math.Max(candidateRect.Left, comp.Left);
            int it = Math.Max(candidateRect.Top, comp.Top);
            int ir = Math.Min(candidateRect.Right, comp.Right);
            int ib = Math.Min(candidateRect.Bottom, comp.Bottom);
            if (ir > il && ib > it)
            {
                long interArea = (long)(ir - il) * (ib - it);
                long candArea = (long)cw * ch;
                if (interArea * 2 >= candArea) return false;
            }
        }

        clippedRect = new OverlayWindow.NativeRect
        {
            Left = Math.Max(viewRect.Left, candidateRect.Left),
            Top = Math.Max(viewRect.Top, candidateRect.Top),
            Right = Math.Min(viewRect.Right, candidateRect.Right),
            Bottom = Math.Min(viewRect.Bottom, candidateRect.Bottom),
        };
        return clippedRect.Right - clippedRect.Left >= 8 && clippedRect.Bottom - clippedRect.Top >= 8;
    }

    internal static bool TryFindQuoteRect(IntPtr targetHwnd, string quote, out OverlayWindow.NativeRect screenRect)
    {
        screenRect = default;
        if (targetHwnd == IntPtr.Zero || string.IsNullOrWhiteSpace(quote)) return false;
        string clean = quote.Trim();
        if (clean.Length < 2) return false;
        if (!TryGetClientScreenRect(targetHwnd, out var viewRect) && !GetWindowRect(targetHwnd, out viewRect))
            return false;

        OverlayWindow.NativeRect? composerRect = null;
        IUIAutomationElement? composerEl = null;
        try
        {
            var anchor = NativeBox.Resolve(targetHwnd, read: false, sidebar: false, focused: false, expected: null, out composerEl);
            if (anchor == null)
            {
                ReleaseCom(composerEl);
                composerEl = null;
                anchor = NativeBox.Resolve(targetHwnd, read: false, sidebar: false, focused: true, expected: null, out composerEl);
            }
            if (anchor != null)
            {
                composerRect = new OverlayWindow.NativeRect
                {
                    Left = anchor.X,
                    Top = anchor.Y,
                    Right = anchor.Right,
                    Bottom = anchor.Bottom,
                };
            }
        }
        catch { }
        finally
        {
            ReleaseCom(composerEl);
        }
        // Fail closed when composer rect cannot be resolved so we never illuminate text inside the composer.
        if (composerRect == null) return false;

        CUIAutomationClass? uia = null;
        IUIAutomationElement? root = null;
        IUIAutomationCondition? cond = null;
        IUIAutomationElementArray? docs = null;
        try
        {
            uia = new CUIAutomationClass();
            root = uia.ElementFromHandle(targetHwnd);
            if (root == null) return false;
            cond = uia.CreatePropertyCondition(30003, 50030); // UIA_DocumentControlTypeId
            docs = root.FindAll((TreeScope)4, cond);
            if (docs == null) return false;

            bool hasUniqueCandidate = false;
            string? uniqueText = null;
            OverlayWindow.NativeRect uniqueRect = default;
            int maxReadLen = Math.Min(clean.Length + 8, 4096);

            for (int i = 0; i < docs.Length; i++)
            {
                IUIAutomationElement? doc = null;
                IUIAutomationTextPattern? tp = null;
                IUIAutomationTextRange? docRange = null;
                IUIAutomationTextRange? first = null;
                IUIAutomationTextRange? last = null;
                try
                {
                    doc = docs.GetElement(i);
                    tp = doc?.GetCurrentPattern(10014) as IUIAutomationTextPattern;
                    docRange = tp?.DocumentRange;
                    if (docRange == null) continue;

                    first = docRange.FindText(clean, 0, 0);
                    if (first == null) continue;

                    last = docRange.FindText(clean, 1, 0);
                    if (last != null)
                    {
                        int cmp = first.CompareEndpoints(
                            TextPatternRangeEndpoint.TextPatternRangeEndpoint_Start,
                            last,
                            TextPatternRangeEndpoint.TextPatternRangeEndpoint_Start);
                        if (cmp != 0)
                            return false;
                    }

                    string? candText = first.GetText(maxReadLen);
                    var rects = first.GetBoundingRectangles();
                    if (rects == null || rects.Length < 4)
                        return false;
                    int l = (int)Math.Floor(rects[0]);
                    int t = (int)Math.Floor(rects[1]);
                    int w = (int)Math.Ceiling(rects[2]);
                    int h = (int)Math.Ceiling(rects[3]);
                    if (w < 4 || h < 4)
                        return false;
                    var candRect = new OverlayWindow.NativeRect { Left = l, Top = t, Right = l + w, Bottom = t + h };

                    if (!TryMergeUniqueQuoteCandidate(ref hasUniqueCandidate, ref uniqueRect, candRect))
                        return false;
                    if (uniqueText == null)
                        uniqueText = candText;
                }
                catch
                {
                    if (first != null || hasUniqueCandidate)
                        return false;
                }
                finally
                {
                    ReleaseCom(last);
                    ReleaseCom(first);
                    ReleaseCom(docRange);
                    ReleaseCom(tp);
                    ReleaseCom(doc);
                }
            }

            if (!hasUniqueCandidate) return false;
            return EvaluateQuoteMatch(clean, uniqueText, 1, uniqueRect, viewRect, composerRect, out screenRect);
        }
        catch { }
        finally
        {
            ReleaseCom(docs);
            ReleaseCom(cond);
            ReleaseCom(root);
            ReleaseCom(uia);
        }
        return false;
    }

    internal static bool TryGetCaretRect(
        IntPtr targetHwnd,
        out OverlayWindow.NativeRect caretRect,
        out OverlayWindow.NativeRect composerRect,
        out string composerText,
        out bool atEnd)
    {
        caretRect = default;
        composerRect = default;
        composerText = "";
        atEnd = false;
        if (targetHwnd == IntPtr.Zero) return false;

        IUIAutomationElement? picked = null;
        IUIAutomationTextPattern? tp = null;
        IUIAutomationTextRangeArray? sel = null;
        IUIAutomationTextRange? selRange = null;
        IUIAutomationTextRange? docRange = null;
        try
        {
            var anchor = NativeBox.Resolve(targetHwnd, read: true, sidebar: false, focused: true, expected: null, out picked);
            if (anchor == null || picked == null) return false;
            composerRect = new OverlayWindow.NativeRect { Left = anchor.X, Top = anchor.Y, Right = anchor.Right, Bottom = anchor.Bottom };
            composerText = anchor.Text ?? "";
            if (string.IsNullOrWhiteSpace(composerText)) return false;

            tp = picked.GetCurrentPattern(10014) as IUIAutomationTextPattern;
            if (tp == null) return false;
            sel = tp.GetSelection();
            if (sel == null || sel.Length == 0) return false;
            selRange = sel.GetElement(0);
            docRange = tp.DocumentRange;
            if (selRange == null || docRange == null) return false;

            var selTxt = selRange.GetText(1) ?? "";
            // Require collapsed caret (no active text selection) at end of document.
            if (selTxt.Length > 0) return false;
            int cmp = selRange.CompareEndpoints(
                TextPatternRangeEndpoint.TextPatternRangeEndpoint_End,
                docRange,
                TextPatternRangeEndpoint.TextPatternRangeEndpoint_End);
            if (cmp >= 0)
            {
                atEnd = true;
            }
            else
            {
                IUIAutomationTextRange? after = null;
                try
                {
                    after = selRange.Clone();
                    after.MoveEndpointByRange(
                        TextPatternRangeEndpoint.TextPatternRangeEndpoint_End,
                        docRange,
                        TextPatternRangeEndpoint.TextPatternRangeEndpoint_End);
                    var tail = after.GetText(16) ?? "";
                    atEnd = string.IsNullOrEmpty(tail.Trim('\r', '\n', '\t', ' ', '\u200b', '\uFEFF'));
                }
                catch { }
                finally { ReleaseCom(after); }
            }

            var rects = selRange.GetBoundingRectangles();
            if (rects == null || rects.Length < 4) return false;
            int l = (int)Math.Round(rects[0]);
            int t = (int)Math.Round(rects[1]);
            int w = Math.Max(1, (int)Math.Round(rects[2]));
            int h = Math.Max(14, (int)Math.Round(rects[3]));
            int composerW = Math.Max(1, composerRect.Right - composerRect.Left);
            // AGY Lexical returns the entire composer width for a collapsed caret; measure the previous character instead.
            if (w > 12)
            {
                IUIAutomationTextRange? prevChar = null;
                try
                {
                    prevChar = selRange.Clone();
                    prevChar.MoveEndpointByUnit(TextPatternRangeEndpoint.TextPatternRangeEndpoint_Start, TextUnit.TextUnit_Character, -1);
                    var pRects = prevChar.GetBoundingRectangles();
                    if (pRects != null && pRects.Length >= 4)
                    {
                        int idx = pRects.Length - 4;
                        double pl = pRects[idx];
                        double pt = pRects[idx + 1];
                        double pw = pRects[idx + 2];
                        double ph = pRects[idx + 3];
                        if (pw > 0 && pw < composerW * 0.5)
                        {
                            l = (int)Math.Round(pl + pw);
                            t = (int)Math.Round(pt);
                            w = 2;
                            h = Math.Max(14, (int)Math.Round(ph));
                        }
                    }
                }
                catch { }
                finally { ReleaseCom(prevChar); }
            }
            caretRect = new OverlayWindow.NativeRect { Left = l, Top = t, Right = l + w, Bottom = t + h };
            return atEnd;
        }
        catch
        {
            return false;
        }
        finally
        {
            ReleaseCom(docRange);
            ReleaseCom(selRange);
            ReleaseCom(sel);
            ReleaseCom(tp);
            ReleaseCom(picked);
        }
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
