using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;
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

    internal readonly record struct QuoteTextNode(
        string Name,
        OverlayWindow.NativeRect Rect,
        bool IsOffscreen,
        string ParentKey = "",
        string BlockKey = "");

    private static string StripInlineMarkdownWithMap(string text, List<int>? sourceIndices, List<int>? srcNodeMap, List<int>? outNodeMap)
    {
        if (string.IsNullOrEmpty(text)) return "";
        var sb = new StringBuilder(text.Length);
        for (int i = 0; i < text.Length; i++)
        {
            char c = text[i];
            if (c == '`') continue;
            if (c == '*' && i + 1 < text.Length && text[i + 1] == '*') { i++; continue; }
            sb.Append(c);
            if (sourceIndices != null && outNodeMap != null && srcNodeMap != null)
            {
                outNodeMap.Add(srcNodeMap[sourceIndices[i]]);
            }
        }
        return sb.ToString();
    }

    private static bool AreNodesInlineAdjacent(QuoteTextNode a, QuoteTextNode b)
    {
        if (a.IsOffscreen || b.IsOffscreen) return false;
        int ah = a.Rect.Bottom - a.Rect.Top;
        int bh = b.Rect.Bottom - b.Rect.Top;
        if (ah <= 0 || bh <= 0) return false;

        // Strictly SAME visible line only — cross-line splicing stays forbidden so sibling <div> blocks never merge.
        int vOverlap = Math.Min(a.Rect.Bottom, b.Rect.Bottom) - Math.Max(a.Rect.Top, b.Rect.Top);
        int minH = Math.Min(ah, bh);
        if (vOverlap < minH * 0.45) return false;

        int hGap = b.Rect.Left - a.Rect.Right;
        bool hasBothParents = !string.IsNullOrEmpty(a.ParentKey) && !string.IsNullOrEmpty(b.ParentKey);
        bool sameParent = hasBothParents && string.Equals(a.ParentKey, b.ParentKey, StringComparison.Ordinal);
        if (!hasBothParents || sameParent)
            return hGap >= -6 && hGap <= 40;

        // Different immediate parents (e.g. <strong> inside <p>): allow ONLY when sharing the same block container
        // AND tightly abutting on the exact same line (-2..3px horizontal gap).
        bool hasBothBlocks = !string.IsNullOrEmpty(a.BlockKey) && !string.IsNullOrEmpty(b.BlockKey);
        bool sameBlock = hasBothBlocks && string.Equals(a.BlockKey, b.BlockKey, StringComparison.Ordinal);
        return sameBlock && hGap >= -2 && hGap <= 3;
    }

    private static List<OverlayWindow.NativeRect> MergeNodesToLineRects(
        IReadOnlyList<QuoteTextNode> run,
        IReadOnlyList<int> hitNodeIndices,
        OverlayWindow.NativeRect viewRect)
    {
        var raw = new List<OverlayWindow.NativeRect>();
        int prevNode = -1;
        for (int i = 0; i < hitNodeIndices.Count; i++)
        {
            int ni = hitNodeIndices[i];
            if (ni == prevNode) continue;
            prevNode = ni;
            var r = run[ni].Rect;
            var clipped = new OverlayWindow.NativeRect
            {
                Left = Math.Max(viewRect.Left, r.Left),
                Top = Math.Max(viewRect.Top, r.Top),
                Right = Math.Min(viewRect.Right, r.Right),
                Bottom = Math.Min(viewRect.Bottom, r.Bottom),
            };
            if (clipped.Right - clipped.Left < 4 || clipped.Bottom - clipped.Top < 4) continue;
            if (raw.Count > 0)
            {
                var last = raw[^1];
                int lastH = last.Bottom - last.Top;
                int curH = clipped.Bottom - clipped.Top;
                int vOverlap = Math.Min(last.Bottom, clipped.Bottom) - Math.Max(last.Top, clipped.Top);
                int hGap = clipped.Left - last.Right;
                if (vOverlap >= Math.Min(lastH, curH) * 0.45 && hGap >= -8 && hGap <= 44)
                {
                    raw[^1] = new OverlayWindow.NativeRect
                    {
                        Left = Math.Min(last.Left, clipped.Left),
                        Top = Math.Min(last.Top, clipped.Top),
                        Right = Math.Max(last.Right, clipped.Right),
                        Bottom = Math.Max(last.Bottom, clipped.Bottom),
                    };
                    continue;
                }
            }
            raw.Add(clipped);
        }
        return raw;
    }

    private static List<(int Start, int Length)> FindAllNonOverlappingMatches(string haystack, string needle)
    {
        var matches = new List<(int Start, int Length)>();
        if (string.IsNullOrEmpty(haystack) || string.IsNullOrEmpty(needle)) return matches;
        int pos = 0;
        while (pos <= haystack.Length - needle.Length)
        {
            int idx = haystack.IndexOf(needle, pos, StringComparison.Ordinal);
            if (idx < 0) break;
            matches.Add((idx, needle.Length));
            pos = idx + needle.Length;
        }
        return matches;
    }

    private static List<List<QuoteTextNode>> BuildInlineRuns(IReadOnlyList<QuoteTextNode> nodes)
    {
        var runs = new List<List<QuoteTextNode>>();
        if (nodes.Count == 0) return runs;
        var cur = new List<QuoteTextNode> { nodes[0] };
        for (int i = 1; i < nodes.Count; i++)
        {
            if (AreNodesInlineAdjacent(cur[^1], nodes[i]))
            {
                cur.Add(nodes[i]);
            }
            else
            {
                runs.Add(cur);
                cur = new List<QuoteTextNode> { nodes[i] };
            }
        }
        runs.Add(cur);
        return runs;
    }

    private static int CountMatchesInNodeGroup(IReadOnlyList<QuoteTextNode> nodes, string rawClean, string normClean)
    {
        if (nodes.Count == 0) return 0;
        var runs = new List<List<QuoteTextNode>>();
        var cur = new List<QuoteTextNode> { nodes[0] };
        for (int i = 1; i < nodes.Count; i++)
        {
            var prev = cur[^1];
            var next = nodes[i];
            bool sameGroup =
                (!string.IsNullOrEmpty(prev.ParentKey) && prev.ParentKey == next.ParentKey)
                || (!string.IsNullOrEmpty(prev.BlockKey) && prev.BlockKey == next.BlockKey);
            if (sameGroup)
                cur.Add(next);
            else
            {
                runs.Add(cur);
                cur = new List<QuoteTextNode> { next };
            }
        }
        runs.Add(cur);
        int total = 0;
        for (int ri = 0; ri < runs.Count; ri++)
        {
            var sb = new StringBuilder();
            for (int ni = 0; ni < runs[ri].Count; ni++)
                sb.Append(runs[ri][ni].Name);
            string joined = sb.ToString();
            var hits = FindAllNonOverlappingMatches(joined, rawClean);
            if (hits.Count == 0 && normClean.Length >= 4 && !string.Equals(normClean, rawClean, StringComparison.Ordinal))
            {
                hits = FindAllNonOverlappingMatches(StripInlineMarkdownForMatch(joined), normClean);
            }
            if (hits.Count > 0) total += hits.Count;
            else
            {
                // Single-node scan inside group in case geometry was broken
                for (int ni = 0; ni < runs[ri].Count; ni++)
                {
                    string nm = runs[ri][ni].Name;
                    int c = FindAllNonOverlappingMatches(nm, rawClean).Count;
                    if (c == 0 && normClean.Length >= 4 && !string.Equals(normClean, rawClean, StringComparison.Ordinal))
                        c = FindAllNonOverlappingMatches(StripInlineMarkdownForMatch(nm), normClean).Count;
                    total += c;
                }
            }
        }
        return total;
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
        var typed = new List<QuoteTextNode>(nodes.Count);
        for (int i = 0; i < nodes.Count; i++)
            typed.Add(new QuoteTextNode(nodes[i].Name, nodes[i].Rect, nodes[i].IsOffscreen));
        return EvaluateUniqueTextNodeCandidate(quote, typed, viewRect, composerRects, out clippedRects, out reason);
    }

    internal static bool EvaluateUniqueTextNodeCandidate(
        string quote,
        IReadOnlyList<QuoteTextNode> nodes,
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

        var visibleNodes = new List<QuoteTextNode>(Math.Min(nodes.Count, 256));
        var composerNodes = new List<QuoteTextNode>();
        var offscreenNodes = new List<QuoteTextNode>();

        for (int i = 0; i < nodes.Count; i++)
        {
            var n = nodes[i];
            if (string.IsNullOrWhiteSpace(n.Name)) continue;
            var cr = n.Rect;
            int cw = cr.Right - cr.Left;
            int ch = cr.Bottom - cr.Top;

            if (n.IsOffscreen
                || cr.Right <= viewRect.Left + 4
                || cr.Left >= viewRect.Right - 4
                || cr.Bottom <= viewRect.Top + 4
                || cr.Top >= viewRect.Bottom - 4)
            {
                offscreenNodes.Add(n);
                continue;
            }
            if (cw < 4 || ch < 6 || ch > 240) continue;

            if (IsInsideAnyComposer(cr, composerRects))
            {
                composerNodes.Add(n);
                continue;
            }
            visibleNodes.Add(n);
        }

        var runs = BuildInlineRuns(visibleNodes);
        int hits = 0;
        List<OverlayWindow.NativeRect>? hitLineRects = null;
        string matchedSingleNode = "";
        bool matchedIsSingleNode = false;
        bool sawTooBroad = false;

        for (int ri = 0; ri < runs.Count; ri++)
        {
            var run = runs[ri];
            var sb = new StringBuilder();
            var charToNode = new List<int>();
            var rawIdxList = new List<int>();
            var nodeBoundarySet = new HashSet<int>();
            for (int ni = 0; ni < run.Count; ni++)
            {
                if (ni > 0) nodeBoundarySet.Add(sb.Length);
                string nm = run[ni].Name;
                for (int ci = 0; ci < nm.Length; ci++)
                {
                    rawIdxList.Add(sb.Length);
                    charToNode.Add(ni);
                    sb.Append(nm[ci]);
                }
            }
            string joined = sb.ToString();
            var matchSpans = FindAllNonOverlappingMatches(joined, rawClean);
            List<int> activeMap = charToNode;

            if (matchSpans.Count == 0 && normClean.Length >= 4 && !string.Equals(normClean, rawClean, StringComparison.Ordinal))
            {
                var normMap = new List<int>(joined.Length);
                string normJoined = StripInlineMarkdownWithMap(joined, rawIdxList, charToNode, normMap);
                matchSpans = FindAllNonOverlappingMatches(normJoined, normClean);
                activeMap = normMap;
            }

            if (matchSpans.Count == 0 && run.Count > 1 && normClean.Length >= 4)
            {
                // Lossless alignment only for a single whitespace difference right at inline node boundaries.
                var normNoEdgeSb = new StringBuilder(joined.Length);
                var normNoEdgeMap = new List<int>(joined.Length);
                for (int ci = 0; ci < joined.Length; ci++)
                {
                    char c = joined[ci];
                    if (c == '`') continue;
                    if (c == '*' && ci + 1 < joined.Length && joined[ci + 1] == '*') { ci++; continue; }
                    if (c == ' ' && (nodeBoundarySet.Contains(ci) || nodeBoundarySet.Contains(ci + 1))) continue;
                    normNoEdgeSb.Append(c);
                    normNoEdgeMap.Add(charToNode[ci]);
                }
                string quoteNoEdge = normClean.Replace(" ", "");
                // Only accept exact boundary-space collapse when the character sequences match strictly.
                string rawCollapsed = normNoEdgeSb.ToString();
                if (quoteNoEdge.Length >= 4 && rawCollapsed.Contains(quoteNoEdge, StringComparison.Ordinal))
                {
                    var probe = FindAllNonOverlappingMatches(rawCollapsed, quoteNoEdge);
                    if (probe.Count > 0)
                    {
                        matchSpans = probe;
                        activeMap = normNoEdgeMap;
                    }
                }
            }

            if (matchSpans.Count > 1)
            {
                reason = "ambiguous";
                return false;
            }
            if (matchSpans.Count == 0) continue;

            var (start, len) = matchSpans[0];
            var covered = new List<int>();
            for (int k = start; k < start + len && k < activeMap.Count; k++)
            {
                if (covered.Count == 0 || covered[^1] != activeMap[k])
                    covered.Add(activeMap[k]);
            }
            if (covered.Count == 0) continue;

            var lineRects = MergeNodesToLineRects(run, covered, viewRect);
            if (lineRects.Count == 0 || lineRects.Count > 6)
            {
                sawTooBroad = true;
                continue;
            }
            bool heightOk = true;
            for (int li = 0; li < lineRects.Count; li++)
            {
                if (lineRects[li].Bottom - lineRects[li].Top > 240
                    || lineRects[li].Right - lineRects[li].Left < 6
                    || lineRects[li].Bottom - lineRects[li].Top < 6)
                {
                    heightOk = false;
                    break;
                }
            }
            if (!heightOk)
            {
                sawTooBroad = true;
                continue;
            }

            bool isSingle = covered.Count == 1;
            string singleName = isSingle ? run[covered[0]].Name : "";
            if (isSingle && singleName.Length > Math.Max(260, normClean.Length * 8))
            {
                sawTooBroad = true;
                continue;
            }

            if (hits == 0)
            {
                hitLineRects = lineRects;
                matchedIsSingleNode = isSingle;
                matchedSingleNode = singleName;
                hits = 1;
            }
            else if (hitLineRects == null || !AreRectsNearSame(hitLineRects[0], lineRects[0], 4))
            {
                reason = "ambiguous";
                return false;
            }
        }

        // Cross-check if the same quote also exists inside a second non-overlapping composer/offscreen? No:
        // only visible matches drive ambiguous/show; non-visible groups provide accurate miss reasons when hits == 0.
        if (hits == 0)
        {
            if (sawTooBroad) { reason = "node_too_broad"; return false; }
            if (CountMatchesInNodeGroup(composerNodes, rawClean, normClean) > 0) { reason = "in_composer"; return false; }
            if (CountMatchesInNodeGroup(offscreenNodes, rawClean, normClean) > 0) { reason = "offscreen"; return false; }
            reason = "not_found";
            return false;
        }

        if (hitLineRects == null || hitLineRects.Count == 0)
        {
            reason = "degenerate_rect";
            return false;
        }
        if (matchedIsSingleNode && matchedSingleNode.Length > Math.Max(260, normClean.Length * 8))
        {
            reason = "node_too_broad";
            return false;
        }
        clippedRects = hitLineRects;
        reason = "";
        return true;
    }

    private static string GetRuntimeIdKey(IUIAutomationElement? el)
    {
        if (el == null) return "";
        try
        {
            var rid = el.GetRuntimeId();
            if (rid == null || rid.Length == 0) return "";
            return string.Join(".", rid);
        }
        catch { return ""; }
    }

    private static (string ParentKey, string BlockKey) ReadNodeContainerKeys(
        CUIAutomationClass uia,
        IUIAutomationElement el,
        OverlayWindow.NativeRect nodeRect)
    {
        string parentKey = "";
        string blockKey = "";
        IUIAutomationElement? p1 = null;
        IUIAutomationElement? cur = null;
        try
        {
            p1 = uia.RawViewWalker.GetParentElement(el);
            if (p1 == null) return ("", "");
            parentKey = GetRuntimeIdKey(p1);
            blockKey = parentKey;
            cur = p1;
            int nodeH = Math.Max(1, nodeRect.Bottom - nodeRect.Top);
            for (int depth = 0; depth < 2 && cur != null; depth++)
            {
                int ct = 0;
                try
                {
                    ct = cur.CurrentControlType;
                }
                catch { break; }
                // Only skip true inline controls (Hyperlink/Text); never skip Group (50026) so sibling <div> blocks stay separated.
                bool isInlineWrapper = ct is 50005 or 50020;
                if (!isInlineWrapper)
                {
                    blockKey = GetRuntimeIdKey(cur);
                    break;
                }
                var next = uia.RawViewWalker.GetParentElement(cur);
                if (!ReferenceEquals(cur, p1)) ReleaseCom(cur);
                cur = next;
                if (cur != null)
                {
                    string nk = GetRuntimeIdKey(cur);
                    if (!string.IsNullOrEmpty(nk)) blockKey = nk;
                }
            }
        }
        catch { }
        finally
        {
            if (cur != null && !ReferenceEquals(cur, p1)) ReleaseCom(cur);
            ReleaseCom(p1);
        }
        return (parentKey, blockKey);
    }

    private static List<QuoteTextNode> ReadTailTextNodes(
        CUIAutomationClass uia,
        IUIAutomationElement doc,
        IUIAutomationCondition cond,
        OverlayWindow.NativeRect viewRect,
        int tailCap,
        bool fetchContainerKeys)
    {
        IUIAutomationCacheRequest? req = null;
        IUIAutomationElementArray? txts = null;
        var list = new List<QuoteTextNode>();
        try
        {
            req = uia.CreateCacheRequest();
            req.AddProperty(30005); // UIA_NamePropertyId
            req.AddProperty(30001); // UIA_BoundingRectanglePropertyId
            req.AddProperty(30022); // UIA_IsOffscreenPropertyId
            txts = doc.FindAllBuildCache((TreeScope)4, cond, req);
            if (txts == null || txts.Length == 0) return list;
            int total = txts.Length;
            int startIdx = total > tailCap ? total - tailCap : 0;
            list.Capacity = Math.Min(total - startIdx, 512);
            for (int k = startIdx; k < total; k++)
            {
                IUIAutomationElement? el = null;
                try
                {
                    el = txts.GetElement(k);
                    if (el == null) continue;
                    string? nm = null;
                    try { nm = el.CachedName; } catch { nm = el.CurrentName; }
                    if (string.IsNullOrWhiteSpace(nm)) continue;
                    bool off = false;
                    try { off = el.CachedIsOffscreen != 0; } catch { try { off = el.CurrentIsOffscreen != 0; } catch { } }
                    var br = el.CachedBoundingRectangle;
                    var rc = new OverlayWindow.NativeRect { Left = br.left, Top = br.top, Right = br.right, Bottom = br.bottom };
                    bool insideView = !off
                        && rc.Right > viewRect.Left + 4 && rc.Left < viewRect.Right - 4
                        && rc.Bottom > viewRect.Top + 4 && rc.Top < viewRect.Bottom - 4
                        && (rc.Right - rc.Left) >= 4 && (rc.Bottom - rc.Top) >= 6;
                    string pKey = "";
                    string bKey = "";
                    if (fetchContainerKeys && insideView)
                        (pKey, bKey) = ReadNodeContainerKeys(uia, el, rc);
                    list.Add(new QuoteTextNode(nm, rc, off, pKey, bKey));
                }
                catch { }
                finally { ReleaseCom(el); }
            }
        }
        catch { }
        finally
        {
            ReleaseCom(txts);
            ReleaseCom(req);
        }
        return list;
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
        IUIAutomationCondition? onScreenCond = null;
        IUIAutomationCondition? visCond = null;
        try
        {
            const int tailCap = 4096;
            txtCond = uia.CreatePropertyCondition(30003, 50020); // UIA_TextControlTypeId
            onScreenCond = uia.CreatePropertyCondition(30022, false); // UIA_IsOffscreenPropertyId == false
            visCond = uia.CreateAndCondition(txtCond, onScreenCond);

            var visNodes = ReadTailTextNodes(uia, doc, visCond, viewRect, tailCap, fetchContainerKeys: true);
            if (EvaluateUniqueTextNodeCandidate(clean, visNodes, viewRect, composerRects, out clippedRects, out reason))
                return true;
            if (reason is "ambiguous" or "in_composer" or "offscreen" or "node_too_broad")
                return false;

            // Bounded tail fallback without IsOffscreen filter: ONLY used to distinguish genuinely offscreen
            // quotes from not_found. NEVER clear IsOffscreen or paint clipped overflow-container nodes as visible.
            var allTail = ReadTailTextNodes(uia, doc, txtCond, viewRect, tailCap, fetchContainerKeys: false);
            if (allTail.Count == 0)
            {
                reason = "not_found";
                return false;
            }
            string rawClean = clean.Trim();
            string normClean = StripInlineMarkdownForMatch(rawClean);
            if (CountMatchesInNodeGroup(allTail, rawClean, normClean) > 0)
            {
                reason = "offscreen";
                return false;
            }
            reason = "not_found";
            return false;
        }
        catch
        {
            reason = "uia_error";
            return false;
        }
        finally
        {
            ReleaseCom(visCond);
            ReleaseCom(onScreenCond);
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

            string evalReason = "";
            if (hasUniqueCandidate && uniqueAllRects != null)
            {
                if (EvaluateQuoteLineRects(clean, uniqueText, 1, uniqueAllRects, viewRect, composerRects, out lineRects, out evalReason))
                    return true;
                if (evalReason == "ambiguous")
                {
                    failReason = "ambiguous";
                    return false;
                }
            }

            // Fallback (especially for Chromium/Electron FindText offset bug): zero-offset visible Text-node unique match.
            bool fbHasUnique = false;
            OverlayWindow.NativeRect fbFirstRect = default;
            List<OverlayWindow.NativeRect>? fbRects = null;
            string lastFbReason = evalReason is "offscreen" or "in_composer"
                ? evalReason
                : (findTextSawMismatch ? "findtext_offset_fallback_miss" : "not_found");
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
