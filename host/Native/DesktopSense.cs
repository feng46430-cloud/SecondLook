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

    internal static bool HaveLineRectsDrifted(
        IReadOnlyList<OverlayWindow.NativeRect> a,
        IReadOnlyList<OverlayWindow.NativeRect> b,
        int tolerancePx = 4)
    {
        if (a.Count != b.Count) return true;
        for (int i = 0; i < a.Count; i++)
        {
            if (!AreRectsNearSame(a[i], b[i], tolerancePx))
                return true;
        }
        return false;
    }

    internal static bool IsInsideAnyComposer(
        OverlayWindow.NativeRect cr,
        IReadOnlyList<OverlayWindow.NativeRect>? composerRects)
    {
        if (composerRects == null || composerRects.Count == 0) return false;
        int cw = cr.Right - cr.Left;
        int ch = cr.Bottom - cr.Top;
        if (cw <= 0 || ch <= 0) return false;
        int cx = (cr.Left + cr.Right) / 2;
        int cy = (cr.Top + cr.Bottom) / 2;
        long candArea = (long)cw * ch;
        for (int i = 0; i < composerRects.Count; i++)
        {
            var comp = composerRects[i];
            if (comp.Right <= comp.Left || comp.Bottom <= comp.Top) continue;
            if (cx >= comp.Left && cx <= comp.Right && cy >= comp.Top && cy <= comp.Bottom)
                return true;
            int il = Math.Max(cr.Left, comp.Left);
            int it = Math.Max(cr.Top, comp.Top);
            int ir = Math.Min(cr.Right, comp.Right);
            int ib = Math.Min(cr.Bottom, comp.Bottom);
            if (ir > il && ib > it && (long)(ir - il) * (ib - it) * 2 >= candArea)
                return true;
        }
        return false;
    }

    internal static bool EvaluateQuoteLineRects(
        string quote,
        string? matchedText,
        int totalMatches,
        IReadOnlyList<OverlayWindow.NativeRect> candidateRects,
        OverlayWindow.NativeRect viewRect,
        OverlayWindow.NativeRect? composerRect,
        out List<OverlayWindow.NativeRect> clippedRects,
        out string reason)
        => EvaluateQuoteLineRects(
            quote, matchedText, totalMatches, candidateRects, viewRect,
            composerRect is { } single ? new[] { single } : null,
            out clippedRects, out reason);

    internal static bool EvaluateQuoteLineRects(
        string quote,
        string? matchedText,
        int totalMatches,
        IReadOnlyList<OverlayWindow.NativeRect> candidateRects,
        OverlayWindow.NativeRect viewRect,
        IReadOnlyList<OverlayWindow.NativeRect>? composerRects,
        out List<OverlayWindow.NativeRect> clippedRects,
        out string reason)
    {
        clippedRects = new List<OverlayWindow.NativeRect>();
        reason = "";
        if (string.IsNullOrWhiteSpace(quote)) { reason = "empty_quote"; return false; }
        string clean = quote.Trim();
        if (clean.Length < 2) { reason = "quote_too_short"; return false; }
        if (totalMatches != 1) { reason = totalMatches == 0 ? "not_found" : "ambiguous"; return false; }
        if (!string.Equals(matchedText?.Trim(), clean, StringComparison.Ordinal)) { reason = "partial_match"; return false; }
        if (candidateRects.Count == 0) { reason = "no_rects"; return false; }

        bool sawOffscreen = false;
        bool sawComposerOverlap = false;
        for (int i = 0; i < candidateRects.Count; i++)
        {
            var cr = candidateRects[i];
            int cw = cr.Right - cr.Left;
            int ch = cr.Bottom - cr.Top;
            if (cw < 6 || ch < 6) continue;

            if (cr.Right <= viewRect.Left + 4
                || cr.Left >= viewRect.Right - 4
                || cr.Bottom <= viewRect.Top + 4
                || cr.Top >= viewRect.Bottom - 4)
            {
                sawOffscreen = true;
                continue;
            }

            if (IsInsideAnyComposer(cr, composerRects))
            {
                sawComposerOverlap = true;
                continue;
            }

            var clipped = new OverlayWindow.NativeRect
            {
                Left = Math.Max(viewRect.Left, cr.Left),
                Top = Math.Max(viewRect.Top, cr.Top),
                Right = Math.Min(viewRect.Right, cr.Right),
                Bottom = Math.Min(viewRect.Bottom, cr.Bottom),
            };
            if (clipped.Right - clipped.Left >= 6 && clipped.Bottom - clipped.Top >= 6)
                clippedRects.Add(clipped);
        }

        if (clippedRects.Count == 0)
        {
            reason = sawComposerOverlap ? "in_composer" : (sawOffscreen ? "offscreen" : "degenerate_rect");
            return false;
        }
        return true;
    }

    internal static string StripInlineMarkdownForMatch(string text)
    {
        if (string.IsNullOrEmpty(text)) return "";
        return text.Replace("`", "").Replace("**", "").Trim();
    }

    internal static bool EvaluateUniqueTextNodeCandidate(
        string quote,
        IReadOnlyList<(string Name, OverlayWindow.NativeRect Rect, bool IsOffscreen)> nodes,
        OverlayWindow.NativeRect viewRect,
        OverlayWindow.NativeRect? composerRect,
        out List<OverlayWindow.NativeRect> clippedRects,
        out string reason)
        => EvaluateUniqueTextNodeCandidate(
            quote, nodes, viewRect,
            composerRect is { } single ? new[] { single } : null,
            out clippedRects, out reason);

    internal static bool EvaluateUniqueTextNodeCandidate(
        string quote,
        IReadOnlyList<(string Name, OverlayWindow.NativeRect Rect, bool IsOffscreen)> nodes,
        OverlayWindow.NativeRect viewRect,
        IReadOnlyList<OverlayWindow.NativeRect>? composerRects,
        out List<OverlayWindow.NativeRect> clippedRects,
        out string reason)
    {
        clippedRects = new List<OverlayWindow.NativeRect>();
        reason = "not_found";
        if (string.IsNullOrWhiteSpace(quote)) { reason = "empty_quote"; return false; }
        string rawClean = quote.Trim();
        string normClean = StripInlineMarkdownForMatch(rawClean);
        if (rawClean.Length < 2 && normClean.Length < 2) { reason = "quote_too_short"; return false; }

        int hits = 0;
        OverlayWindow.NativeRect hitRect = default;
        string matchedNode = "";
        bool sawComposer = false;
        bool sawOffscreen = false;

        for (int i = 0; i < nodes.Count; i++)
        {
            var (name, cr, offscreen) = nodes[i];
            if (string.IsNullOrWhiteSpace(name)) continue;
            int exactFirst = name.IndexOf(rawClean, StringComparison.Ordinal);
            bool exactHit = exactFirst >= 0;
            bool exactDupInNode = exactHit && name.LastIndexOf(rawClean, StringComparison.Ordinal) != exactFirst;
            bool normHit = false;
            bool normDupInNode = false;
            if (!exactHit && normClean.Length >= 4 && !string.Equals(normClean, rawClean, StringComparison.Ordinal))
            {
                string normNode = StripInlineMarkdownForMatch(name);
                int nf = normNode.IndexOf(normClean, StringComparison.Ordinal);
                if (nf >= 0)
                {
                    normHit = true;
                    normDupInNode = normNode.LastIndexOf(normClean, StringComparison.Ordinal) != nf;
                }
            }
            if (!exactHit && !normHit) continue;
            if (exactDupInNode || normDupInNode)
            {
                reason = "ambiguous";
                return false;
            }

            if (offscreen) { sawOffscreen = true; continue; }
            int cw = cr.Right - cr.Left;
            int ch = cr.Bottom - cr.Top;
            // Reject degenerate or huge container rects so we never paint a giant band across the screen.
            if (cw < 6 || ch < 6 || ch > 160) continue;

            if (cr.Right <= viewRect.Left + 4
                || cr.Left >= viewRect.Right - 4
                || cr.Bottom <= viewRect.Top + 4
                || cr.Top >= viewRect.Bottom - 4)
            {
                sawOffscreen = true;
                continue;
            }

            if (IsInsideAnyComposer(cr, composerRects))
            {
                sawComposer = true;
                continue;
            }

            if (hits == 0)
            {
                hitRect = cr;
                matchedNode = name;
                hits = 1;
            }
            else if (!AreRectsNearSame(hitRect, cr, 4))
            {
                reason = "ambiguous";
                return false;
            }
        }

        if (hits == 0)
        {
            reason = sawComposer ? "in_composer" : (sawOffscreen ? "offscreen" : "not_found");
            return false;
        }
        // Refuse overly tiny match inside a gigantic multi-sentence paragraph whose bounding box would mislead.
        if (matchedNode.Length > Math.Max(220, normClean.Length * 6))
        {
            reason = "node_too_broad";
            return false;
        }
        var clipped = new OverlayWindow.NativeRect
        {
            Left = Math.Max(viewRect.Left, hitRect.Left),
            Top = Math.Max(viewRect.Top, hitRect.Top),
            Right = Math.Min(viewRect.Right, hitRect.Right),
            Bottom = Math.Min(viewRect.Bottom, hitRect.Bottom),
        };
        if (clipped.Right - clipped.Left < 6 || clipped.Bottom - clipped.Top < 6)
        {
            reason = "degenerate_rect";
            return false;
        }
        clippedRects.Add(clipped);
        reason = "";
        return true;
    }

    private static bool TryFindUniqueQuoteViaTextNodes(
        CUIAutomationClass uia,
        IUIAutomationElement doc,
        string clean,
        OverlayWindow.NativeRect viewRect,
        IReadOnlyList<OverlayWindow.NativeRect>? composerRects,
        out List<OverlayWindow.NativeRect> clippedRects,
        out string reason)
    {
        clippedRects = new List<OverlayWindow.NativeRect>();
        reason = "not_found";
        IUIAutomationCondition? txtCond = null;
        IUIAutomationElementArray? txts = null;
        try
        {
            txtCond = uia.CreatePropertyCondition(30003, 50020); // UIA_TextControlTypeId
            txts = doc.FindAll((TreeScope)4, txtCond);
            if (txts == null || txts.Length == 0) return false;
            int cap = Math.Min(txts.Length, 1600);
            var list = new List<(string Name, OverlayWindow.NativeRect Rect, bool IsOffscreen)>(Math.Min(cap, 256));
            for (int k = 0; k < cap; k++)
            {
                IUIAutomationElement? el = null;
                try
                {
                    el = txts.GetElement(k);
                    if (el == null) continue;
                    string? nm = el.CurrentName;
                    if (string.IsNullOrWhiteSpace(nm)) continue;
                    var br = el.CurrentBoundingRectangle;
                    int l = br.left, t = br.top, r = br.right, b = br.bottom;
                    bool off = el.CurrentIsOffscreen != 0;
                    list.Add((nm, new OverlayWindow.NativeRect { Left = l, Top = t, Right = r, Bottom = b }, off));
                }
                catch { }
                finally { ReleaseCom(el); }
            }
            return EvaluateUniqueTextNodeCandidate(clean, list, viewRect, composerRects, out clippedRects, out reason);
        }
        catch
        {
            reason = "uia_error";
            return false;
        }
        finally
        {
            ReleaseCom(txts);
            ReleaseCom(txtCond);
        }
    }

    internal static bool TryFindQuoteLineRects(
        IntPtr targetHwnd,
        string quote,
        out List<OverlayWindow.NativeRect> lineRects,
        out OverlayWindow.NativeRect viewRect,
        out string failReason)
    {
        lineRects = new List<OverlayWindow.NativeRect>();
        viewRect = default;
        failReason = "";
        if (targetHwnd == IntPtr.Zero || string.IsNullOrWhiteSpace(quote)) { failReason = "empty_quote"; return false; }
        string clean = quote.Trim();
        if (clean.Length < 2) { failReason = "quote_too_short"; return false; }
        if (!TryGetClientScreenRect(targetHwnd, out viewRect) && !GetWindowRect(targetHwnd, out viewRect))
        {
            failReason = "no_view_rect";
            return false;
        }

        // Fail closed only when UIA enumeration itself fails; enumerate all visible composers (including split subagent panes)
        // so text typed in any composer is excluded while multi-pane windows stay fully supported.
        if (!NativeBox.TryFindComposerRects(targetHwnd, out var composerRects))
        {
            failReason = "no_composer_rect";
            return false;
        }

        CUIAutomationClass? uia = null;
        IUIAutomationElement? root = null;
        IUIAutomationCondition? cond = null;
        IUIAutomationElementArray? docs = null;
        try
        {
            uia = new CUIAutomationClass();
            root = uia.ElementFromHandle(targetHwnd);
            if (root == null) { failReason = "no_root"; return false; }
            cond = uia.CreatePropertyCondition(30003, 50030); // UIA_DocumentControlTypeId
            docs = root.FindAll((TreeScope)4, cond);
            if (docs == null) { failReason = "no_docs"; return false; }

            bool hasUniqueCandidate = false;
            string? uniqueText = null;
            OverlayWindow.NativeRect uniqueFirstRect = default;
            List<OverlayWindow.NativeRect>? uniqueAllRects = null;
            bool findTextSawMismatch = false;
            var validDocs = new List<IUIAutomationElement>();
            int maxReadLen = Math.Min(clean.Length + 8, 4096);
            try
            {

            for (int i = 0; i < docs.Length; i++)
            {
                IUIAutomationElement? doc = null;
                IUIAutomationTextPattern? tp = null;
                IUIAutomationTextRange? docRange = null;
                IUIAutomationTextRange? first = null;
                IUIAutomationTextRange? last = null;
                bool keepDocForFallback = false;
                try
                {
                    doc = docs.GetElement(i);
                    if (doc == null) continue;
                    validDocs.Add(doc);
                    keepDocForFallback = true;
                    tp = doc.GetCurrentPattern(10014) as IUIAutomationTextPattern;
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
                        {
                            // In Chromium/Electron docs with embedded objects, FindText ranges can shift and spuriously disagree;
                            // fall through to zero-offset Text-node matching rather than aborting prematurely.
                            findTextSawMismatch = true;
                            continue;
                        }
                    }

                    string? candText = first.GetText(maxReadLen);
                    if (!string.Equals(candText?.Trim(), clean, StringComparison.Ordinal))
                    {
                        // Known Chromium/Electron FindText offset bug: delegate to zero-offset Text-node verification.
                        findTextSawMismatch = true;
                        continue;
                    }
                    var rects = first.GetBoundingRectangles();
                    if (rects == null || rects.Length < 4)
                    {
                        findTextSawMismatch = true;
                        continue;
                    }
                    var candList = new List<OverlayWindow.NativeRect>(rects.Length / 4);
                    for (int ri = 0; ri + 3 < rects.Length; ri += 4)
                    {
                        int l = (int)Math.Floor(rects[ri]);
                        int t = (int)Math.Floor(rects[ri + 1]);
                        int w = (int)Math.Ceiling(rects[ri + 2]);
                        int h = (int)Math.Ceiling(rects[ri + 3]);
                        if (w >= 4 && h >= 4)
                            candList.Add(new OverlayWindow.NativeRect { Left = l, Top = t, Right = l + w, Bottom = t + h });
                    }
                    if (candList.Count == 0)
                    {
                        findTextSawMismatch = true;
                        continue;
                    }

                    if (!TryMergeUniqueQuoteCandidate(ref hasUniqueCandidate, ref uniqueFirstRect, candList[0]))
                    {
                        failReason = "ambiguous";
                        return false;
                    }
                    if (uniqueText == null)
                    {
                        uniqueText = candText;
                        uniqueAllRects = candList;
                    }
                }
                catch
                {
                    // Skip broken nested Document nodes (e.g. empty AGY doc[0] throwing Unrecognized error)
                    // unless we already committed a candidate.
                    if (hasUniqueCandidate)
                    {
                        failReason = "uia_error";
                        return false;
                    }
                }
                finally
                {
                    ReleaseCom(last);
                    ReleaseCom(first);
                    ReleaseCom(docRange);
                    ReleaseCom(tp);
                    if (!keepDocForFallback) ReleaseCom(doc);
                }
            }

            if (hasUniqueCandidate && uniqueAllRects != null)
            {
                if (EvaluateQuoteLineRects(clean, uniqueText, 1, uniqueAllRects, viewRect, composerRects, out lineRects, out failReason))
                    return true;
            }

            // Fallback (especially for Chromium/Electron FindText offset bug): zero-offset visible Text-node unique match.
            bool fbHasUnique = false;
            OverlayWindow.NativeRect fbFirstRect = default;
            List<OverlayWindow.NativeRect>? fbRects = null;
            string lastFbReason = findTextSawMismatch ? "findtext_offset_fallback_miss" : "not_found";
            for (int di = 0; di < validDocs.Count; di++)
            {
                if (TryFindUniqueQuoteViaTextNodes(uia, validDocs[di], clean, viewRect, composerRects, out var nodeRects, out var nr))
                {
                    if (!TryMergeUniqueQuoteCandidate(ref fbHasUnique, ref fbFirstRect, nodeRects[0]))
                    {
                        failReason = "ambiguous";
                        return false;
                    }
                    fbRects = nodeRects;
                }
                else if (nr == "ambiguous")
                {
                    failReason = "ambiguous";
                    return false;
                }
                else if (!string.IsNullOrEmpty(nr) && nr != "not_found")
                {
                    lastFbReason = nr;
                }
            }
            if (fbHasUnique && fbRects != null)
            {
                lineRects = fbRects;
                failReason = "";
                return true;
            }
            failReason = lastFbReason;
            return false;
            }
            finally
            {
                for (int di = 0; di < validDocs.Count; di++)
                    ReleaseCom(validDocs[di]);
            }
        }
        catch
        {
            failReason = "uia_error";
        }
        finally
        {
            ReleaseCom(docs);
            ReleaseCom(cond);
            ReleaseCom(root);
            ReleaseCom(uia);
        }
        return false;
    }

    internal static bool TryFindQuoteRect(IntPtr targetHwnd, string quote, out OverlayWindow.NativeRect screenRect)
    {
        screenRect = default;
        if (!TryFindQuoteLineRects(targetHwnd, quote, out var lines, out _, out _) || lines.Count == 0)
            return false;
        screenRect = lines[0];
        return true;
    }

    internal static bool TryFindAppendedLineRects(
        IntPtr targetHwnd,
        OverlayWindow.NativeRect composerRect,
        string addedText,
        out List<OverlayWindow.NativeRect> lineRects,
        Anchor? expectedAnchor = null)
    {
        lineRects = new List<OverlayWindow.NativeRect>();
        if (targetHwnd == IntPtr.Zero || string.IsNullOrWhiteSpace(addedText)) return false;
        string cleanTail = addedText.Replace("\r\n", "\n").Trim();
        if (cleanTail.Length == 0) return false;
        if (cleanTail.Length > 200)
            cleanTail = cleanTail[^200..].TrimStart();
        IUIAutomationElement? composerEl = null;
        IUIAutomationTextPattern? tp = null;
        IUIAutomationTextRange? docRange = null;
        IUIAutomationTextRange? match = null;
        try
        {
            var anchor = NativeBox.Resolve(targetHwnd, read: false, sidebar: expectedAnchor != null, focused: false, expected: expectedAnchor, out composerEl);
            if (anchor == null || composerEl == null)
            {
                ReleaseCom(composerEl);
                composerEl = null;
                anchor = NativeBox.Resolve(targetHwnd, read: false, sidebar: false, focused: false, expected: null, out composerEl);
            }
            if (anchor == null || composerEl == null)
            {
                ReleaseCom(composerEl);
                composerEl = null;
                anchor = NativeBox.Resolve(targetHwnd, read: false, sidebar: false, focused: true, expected: null, out composerEl);
            }
            if (composerEl == null) return false;
            tp = composerEl.GetCurrentPattern(10014) as IUIAutomationTextPattern;
            docRange = tp?.DocumentRange;
            if (docRange == null) return false;
            match = docRange.FindText(cleanTail, 1, 0);
            if (match == null) return false;
            var rects = match.GetBoundingRectangles();
            if (rects == null || rects.Length < 4) return false;
            for (int ri = 0; ri + 3 < rects.Length; ri += 4)
            {
                int l = (int)Math.Floor(rects[ri]);
                int t = (int)Math.Floor(rects[ri + 1]);
                int w = (int)Math.Ceiling(rects[ri + 2]);
                int h = (int)Math.Ceiling(rects[ri + 3]);
                if (w < 6 || h < 6) continue;
                var cr = new OverlayWindow.NativeRect
                {
                    Left = Math.Max(composerRect.Left, l),
                    Top = Math.Max(composerRect.Top, t),
                    Right = Math.Min(composerRect.Right, l + w),
                    Bottom = Math.Min(composerRect.Bottom, t + h),
                };
                if (cr.Right - cr.Left >= 6 && cr.Bottom - cr.Top >= 6)
                    lineRects.Add(cr);
            }
            return lineRects.Count > 0;
        }
        catch
        {
            lineRects.Clear();
            return false;
        }
        finally
        {
            ReleaseCom(match);
            ReleaseCom(docRange);
            ReleaseCom(tp);
            ReleaseCom(composerEl);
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
