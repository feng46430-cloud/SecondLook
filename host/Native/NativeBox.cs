using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.IO;
using Interop.UIAutomationClient;

namespace SecondLook;
public record Anchor(IntPtr Window,string Platform,string Key,int X,int Y,int Right,int Bottom,string? Page=null,string? Text=null) {
    internal string? PageIssue { get; init; }
    internal string? ValueTail { get; init; }
    internal string? SessionId { get; init; }
}
internal readonly record struct ComposerBounds(int Left, int Top, int Right, int Bottom);
internal sealed record WindowSnapshot(
    IntPtr Window,
    string Platform,
    string? Page,
    string? SessionId,
    string? PageIssue,
    Anchor? Composer);

internal static class NativeBox
{
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr h,out int id);
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
    [DllImport("user32.dll")] public static extern uint GetDpiForWindow(IntPtr h);
    [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr h,IntPtr after,int x,int y,int cx,int cy,uint flags);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetWindowText(IntPtr hWnd, StringBuilder lpString, int nMaxCount);
    internal static string ReadWindowTitleFallback(IntPtr hwnd)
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
    static void ReleaseCom(object? obj)
    {
        if (obj != null && Marshal.IsComObject(obj))
            try { Marshal.ReleaseComObject(obj); } catch { }
    }
    sealed record PlatformEntry(IntPtr Hwnd,int Pid,string? Platform,long Until);
    static PlatformEntry? platformCache;
    public static string? Platform(IntPtr h)
    {
        if(h==IntPtr.Zero)return null;
        try{
            GetWindowThreadProcessId(h,out int id);
            if(id==0)return null;
            long now=Environment.TickCount64;
            var cached=System.Threading.Volatile.Read(ref platformCache);
            if(cached!=null && cached.Hwnd==h && cached.Pid==id && now<cached.Until)
                return cached.Platform;
            string? result=null;
            using(var proc=Process.GetProcessById(id)){
                var n=proc.ProcessName;
                if(n is "ChatGPT" or "Codex" or "Antigravity"){
                    var path=proc.MainModule?.FileName??"";
                    if(n=="Antigravity" && path.Equals(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                        @"Programs\antigravity\Antigravity.exe"),StringComparison.OrdinalIgnoreCase))result="AGY";
                    else if((n=="ChatGPT"||n=="Codex") && path.StartsWith(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles),
                        @"WindowsApps\OpenAI.Codex_"),StringComparison.OrdinalIgnoreCase))result="Codex";
                }
            }
            System.Threading.Volatile.Write(ref platformCache,new PlatformEntry(h,id,result,now+1000));
            return result;
        }catch{return null;}
    }
    static bool Composer(IUIAutomationElement el,string platform)
    {
        if(el.CurrentIsPassword!=0 || el.CurrentIsEnabled==0 || el.CurrentIsOffscreen!=0)return false;
        var cls=el.CurrentClassName.Split(' ');
        return platform=="Codex"?el.CurrentAriaRole=="textbox" && cls.Contains("ProseMirror"):
            el.CurrentAriaRole=="combobox" && cls.Contains("cursor-text") && cls.Contains("overflow-y-auto") &&
            el.CurrentAriaProperties.Contains("multiline=true");
    }
    static readonly Regex AgyLocalConversationUrlRe = new(
        @"^https?://(?:127\.0\.0\.1|localhost)(?::\d+)?/c/([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})(?:[/?#]|$)",
        RegexOptions.Compiled | RegexOptions.CultureInvariant);

    static readonly Regex AgySideQuestionUrlRe = new(
        @"(?:[?&])tab=side_question__([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})(?:[&#]|$)",
        RegexOptions.Compiled | RegexOptions.CultureInvariant);

    internal static string? ParseAgyConversationIdFromUrl(string? url)
    {
        if (string.IsNullOrWhiteSpace(url)) return null;
        var m = AgyLocalConversationUrlRe.Match(url.Trim());
        return m.Success ? m.Groups[1].Value.ToLowerInvariant() : null;
    }

    internal static string? ParseAgySideQuestionIdFromUrl(string? url)
    {
        if (string.IsNullOrWhiteSpace(url)) return null;
        var m = AgySideQuestionUrlRe.Match(url.Trim());
        return m.Success ? m.Groups[1].Value.ToLowerInvariant() : null;
    }

    internal static bool IsAgyRemoteConversationUrl(string? url)
        => !string.IsNullOrWhiteSpace(url)
        && url.Contains("/c/rc~", StringComparison.OrdinalIgnoreCase);

    internal static string? CleanAgyDocumentTitle(string? rawName, string? docUrl)
    {
        if (string.IsNullOrWhiteSpace(rawName)) return null;
        string title = rawName.Trim();
        const string agySuffix = " - Antigravity";
        if (title.EndsWith(agySuffix, StringComparison.OrdinalIgnoreCase))
            title = title[..^agySuffix.Length].Trim();
        if (IsAgyRemoteConversationUrl(docUrl))
        {
            const string standaloneSuffix = " - Standalone";
            if (title.EndsWith(standaloneSuffix, StringComparison.OrdinalIgnoreCase))
                title = title[..^standaloneSuffix.Length].Trim();
        }
        return string.IsNullOrWhiteSpace(title) ? null : title;
    }

    internal static int SelectPrimaryComposerIndex(IReadOnlyList<ComposerBounds> boxes)
        => SelectComposerIndex(boxes, preferRightmost: false);

    internal static int SelectComposerIndex(IReadOnlyList<ComposerBounds> boxes, bool preferRightmost)
    {
        if (boxes == null || boxes.Count == 0) return -1;
        if (boxes.Count == 1) return 0;

        int anchorIdx = 0;
        for (int i = 1; i < boxes.Count; i++)
        {
            var cur = boxes[i];
            var best = boxes[anchorIdx];
            bool betterAnchor = preferRightmost
                ? (cur.Left > best.Left || (cur.Left == best.Left && cur.Bottom > best.Bottom))
                : (cur.Left < best.Left || (cur.Left == best.Left && cur.Bottom > best.Bottom));
            if (betterAnchor)
                anchorIdx = i;
        }

        var anchor = boxes[anchorIdx];
        int anchorWidth = Math.Max(1, anchor.Right - anchor.Left);
        int chosen = anchorIdx;
        for (int i = 0; i < boxes.Count; i++)
        {
            var cur = boxes[i];
            int curWidth = Math.Max(1, cur.Right - cur.Left);
            int overlap = Math.Min(cur.Right, anchor.Right) - Math.Max(cur.Left, anchor.Left);
            // Treat composers with >=30% horizontal overlap as the same conversation column,
            // excluding side-by-side split panes (such as subagent or sidetalk panels on the right).
            if (overlap <= 0 || overlap * 10 < Math.Min(anchorWidth, curWidth) * 3) continue;
            var best = boxes[chosen];
            bool better = cur.Bottom > best.Bottom
                || (cur.Bottom == best.Bottom && (preferRightmost ? cur.Left > best.Left : cur.Left < best.Left))
                || (cur.Bottom == best.Bottom && cur.Left == best.Left && curWidth > (best.Right - best.Left));
            if (better)
                chosen = i;
        }
        return chosen;
    }

    static bool IsInLeftColumn(ComposerBounds target, List<ComposerPick> all)
    {
        for (int i = 0; i < all.Count; i++)
        {
            var b = all[i].Bounds;
            int overlap = Math.Min(target.Right, b.Right) - Math.Max(target.Left, b.Left);
            int minW = Math.Max(1, Math.Min(target.Right - target.Left, b.Right - b.Left));
            if (b.Left > target.Left && (overlap <= 0 || overlap * 10 < minW * 3))
                return true;
        }
        return false;
    }

    static List<ComposerPick> CollectComposers(CUIAutomationClass a, IUIAutomationElement root, string platform)
    {
        var list = new List<ComposerPick>();
        IUIAutomationCondition? cond = null;
        IUIAutomationElementArray? found = null;
        try
        {
            cond = a.CreatePropertyCondition(30101, platform == "Codex" ? "textbox" : "combobox");
            found = root.FindAll((TreeScope)4, cond);
            if (found == null) return list;
            for (int i = 0; i < found.Length; i++)
            {
                IUIAutomationElement? n = null;
                bool keep = false;
                try
                {
                    n = found.GetElement(i);
                    if (n == null || !Composer(n, platform)) continue;
                    var rect = n.CurrentBoundingRectangle;
                    if (!IsUsableComposerBounds(rect)) continue;
                    list.Add(new ComposerPick(n, string.Join(".", n.GetRuntimeId()), new ComposerBounds(rect.left, rect.top, rect.right, rect.bottom)));
                    keep = true;
                }
                catch { }
                finally { if (!keep && !ReferenceEquals(n, root)) ReleaseCom(n); }
            }
        }
        catch { }
        finally { ReleaseCom(found); ReleaseCom(cond); }
        return list;
    }

    static void ReleaseComposers(List<ComposerPick> list, IUIAutomationElement root, ComposerPick? skip = null)
    {
        for (int i = 0; i < list.Count; i++)
            if (!ReferenceEquals(list[i], skip) && !ReferenceEquals(list[i].Element, root))
                ReleaseCom(list[i].Element);
    }

    static string? ResolveSideSessionId(PageEntry sel, ComposerBounds bounds, List<ComposerPick> all)
        => !string.IsNullOrWhiteSpace(sel.SideSessionId) && all.Count >= 2 && !IsInLeftColumn(bounds, all)
            ? sel.SideSessionId
            : sel.SessionId;

    static PageEntry ReadAgyDocumentPage(CUIAutomationClass a, IUIAutomationElement root)
    {
        IUIAutomationCondition? cond = null;
        IUIAutomationElementArray? docs = null;
        try
        {
            cond = a.CreatePropertyCondition(30003, 50030); // UIA_DocumentControlTypeId
            docs = root.FindAll((TreeScope)4, cond);
            if (docs == null || docs.Length == 0) return default;
            string? bestTitle = null;
            string? bestSessionId = null;
            for (int i = 0; i < docs.Length; i++)
            {
                IUIAutomationElement? doc = null;
                try
                {
                    doc = docs.GetElement(i);
                    if (doc == null) continue;
                    string? url = TryReadCachedValue(doc);
                    if (string.IsNullOrWhiteSpace(url) || url.StartsWith("data:", StringComparison.OrdinalIgnoreCase))
                        continue;
                    string? sid = ParseAgyConversationIdFromUrl(url);
                    string? sideSid = ParseAgySideQuestionIdFromUrl(url);
                    string? name = null;
                    try { name = doc.CurrentName; } catch { }
                    string? title = CleanAgyDocumentTitle(name, url);
                    if (sid != null || sideSid != null)
                        return new PageEntry(title, null, sid, sideSid);
                    if (bestTitle == null && title != null)
                    {
                        bestTitle = title;
                        bestSessionId = sid;
                    }
                }
                catch { }
                finally { if (!ReferenceEquals(doc, root)) ReleaseCom(doc); }
            }
            if (bestTitle != null)
                return new PageEntry(bestTitle, null, bestSessionId);
        }
        catch { }
        finally { ReleaseCom(docs); ReleaseCom(cond); }
        return default;
    }

    static string? TryReadCachedValue(IUIAutomationElement el)
    {
        try
        {
            if (el.GetCachedPropertyValue(30045) is string cached && !string.IsNullOrWhiteSpace(cached))
                return cached;
        }
        catch { }
        IUIAutomationValuePattern? pattern = null;
        try
        {
            pattern = el.GetCurrentPattern(10002) as IUIAutomationValuePattern;
            var val = pattern?.CurrentValue;
            return string.IsNullOrWhiteSpace(val) ? null : val;
        }
        catch { return null; }
        finally { ReleaseCom(pattern); }
    }

    // A HWND survives a chat switch. Never reuse its last title as evidence.
    internal readonly record struct PageEntry(string? Title, string? Issue=null, string? SessionId=null, string? SideSessionId=null);
    internal static string? Page(CUIAutomationClass a,IUIAutomationElement root,string platform,bool runtimeOnly=false,IntPtr hwnd=default)
        => ReadPage(a,root,platform,runtimeOnly,hwnd).Title;

    internal static PageEntry ConfirmSelection(Func<PageEntry> read,Action pause) {
        var first=read();
        if(first.Title!=null || first.Issue=="sidebar_ambiguous")return first;
        pause();
        var second=read();
        return second.Title!=null ? new PageEntry(second.Title,"sidebar_recovered",second.SessionId) : second;
    }

    static PageEntry ReadPage(CUIAutomationClass a,IUIAutomationElement root,string platform,bool runtimeOnly=false,IntPtr hwnd=default)
    {
        // Read only sidebar state. Never select by last modified time.
        var codex=platform=="Codex";
        string? resolved=null;
        string? resolvedSessionId=null;
        if(!codex){
            // O(1) lookup: query active agy-sidebar-row directly, falling back to link+parent walk if structure varies.
            IUIAutomationCacheRequest? rowReq=null;
            IUIAutomationCondition? rowCond=null;
            IUIAutomationElementArray? rows=null;
            try{
                rowReq=a.CreateCacheRequest();
                rowReq.AddProperty(30012);
                rowCond=a.CreatePropertyConditionEx(30012,"agy-sidebar-row",PropertyConditionFlags.PropertyConditionFlags_MatchSubstring);
                rows=root.FindAllBuildCache((TreeScope)4,rowCond,rowReq);
                string? fastTitle=null;string? fastSessionId=null;bool ambiguous=false;
                for(int i=0;i<rows.Length;i++){
                    var row=rows.GetElement(i);
                    try{
                        var rcls=(row.CachedClassName??"").Split(' ');
                        if(!rcls.Contains("agy-sidebar-row") || !rcls.Contains("bg-background") || !rcls.Contains("ring-inset"))continue;
                        IUIAutomationCacheRequest? lr=null;
                        IUIAutomationCondition? lcond=null;
                        IUIAutomationElementArray? links=null;
                        try{
                            lr=a.CreateCacheRequest();lr.AddProperty(30012);lr.AddProperty(30005);lr.AddProperty(30045);
                            lcond=a.CreatePropertyCondition(30101,"link");
                            links=row.FindAllBuildCache((TreeScope)4,lcond,lr);
                            for(int j=0;j<links.Length;j++){
                                var ln=links.GetElement(j);
                                try{
                                    var lcls=(ln.CachedClassName??"").Split(' ');
                                    if(!lcls.Contains("agy-button") || !lcls.Contains("no-underline"))continue;
                                    if(fastTitle!=null){ambiguous=true;break;}
                                    fastTitle=ln.CachedName??"";
                                    fastSessionId=ParseAgyConversationIdFromUrl(TryReadCachedValue(ln));
                                }finally{ReleaseCom(ln);}
                            }
                        }finally{ReleaseCom(links);ReleaseCom(lcond);ReleaseCom(lr);}
                        if(ambiguous)break;
                    }finally{if(!ReferenceEquals(row,root))ReleaseCom(row);}
                }
                if(ambiguous)return new(null,"sidebar_ambiguous");
                if(fastTitle!=null){resolved=fastTitle;resolvedSessionId=fastSessionId;goto done;}
            }catch{ /* Fall through to link+parent walk. */ }
            finally{ReleaseCom(rows);ReleaseCom(rowCond);ReleaseCom(rowReq);}
        }
        // Codex switched its current sidebar row from group to button.
        // Query both in one snapshot. Never infer selection from a button alone.
        IUIAutomationCondition? condition=null;
        IUIAutomationCacheRequest? request=null;
        IUIAutomationElementArray? nodes=null;
        try{
            // Only cache accessibility properties for selected rows, not every button in a transcript.
            condition=codex ? a.CreatePropertyConditionEx(30102,"current=page",PropertyConditionFlags.PropertyConditionFlags_MatchSubstring)
                            : a.CreatePropertyCondition(30101,"link");
            request=a.CreateCacheRequest();
            request.AddProperty(30102);request.AddProperty(30012);request.AddProperty(30101);
            if(!runtimeOnly)request.AddProperty(30005);
            if(!codex && !runtimeOnly)request.AddProperty(30045);
            nodes=root.FindAllBuildCache((TreeScope)4,condition,request);
            string? title=null;
            string? nodeSessionId=null;
            for(int i=0;i<nodes.Length;i++)
            {
                var n=nodes.GetElement(i);
                try{
                    var css=(n.CachedClassName??"").Split(' ');
                    if(codex)
                    {
                        if(n.CachedAriaRole is not ("group" or "button") || !css.Contains("sidebar-item") ||
                           !(n.CachedAriaProperties??"").Split(';').Any(x=>x.Trim()=="current=page"))continue;
                        // Dictation only needs the identity of a single selected row.
                        // Never read its title or the text box for this comparison.
                        if(runtimeOnly){
                            if(title!=null)return new(null,"sidebar_ambiguous");
                            var id=n.GetRuntimeId();
                            if(id==null || id.Length==0)return new(null,"sidebar_missing");
                            title=string.Join(".",id);
                            continue;
                        }
                    }
                    else
                    {
                        // In AGY the conversation link is transparent. Selection belongs to its row.
                        if(!css.Contains("agy-button") || !css.Contains("no-underline"))continue;
                        var parent=a.RawViewWalker.GetParentElement(n);
                        try{
                            var row=(parent?.CurrentClassName??"").Split(' ');
                            if(!row.Contains("agy-sidebar-row") || !row.Contains("bg-background") || !row.Contains("ring-inset"))continue;
                        }finally{if(!ReferenceEquals(parent,n) && !ReferenceEquals(parent,root))ReleaseCom(parent);}
                    }
                    var name=n.CachedName??"";
                    // During a re-render the selected group may have no accessible name.
                    // Only a unique, selected direct child of this very group can supply it.
                    if(codex && n.CachedAriaRole=="group" && string.IsNullOrWhiteSpace(name)){
                        IUIAutomationElementArray? children=null;
                        IUIAutomationElement? button=null;
                        try{
                            children=n.FindAllBuildCache((TreeScope)2,condition,request);
                            if(children.Length==1){
                                button=children.GetElement(0);
                                if(button.CachedAriaRole=="button" &&
                                   (button.CachedAriaProperties??"").Split(';').Any(x=>x.Trim()=="current=page") &&
                                   (n.CurrentAriaProperties??"").Split(';').Any(x=>x.Trim()=="current=page"))
                                    name=button.CachedName??"";
                            }
                        }finally{ReleaseCom(button);ReleaseCom(children);}
                    }
                    if(title!=null)return new(null,"sidebar_ambiguous");
                    title=name;
                    if(!codex && !runtimeOnly)nodeSessionId=ParseAgyConversationIdFromUrl(TryReadCachedValue(n));
                }finally{if(!ReferenceEquals(n,root))ReleaseCom(n);}
            }
            resolved=title;
            resolvedSessionId=nodeSessionId;
        }finally{ReleaseCom(nodes);ReleaseCom(request);ReleaseCom(condition);}
    done:
        string? resolvedSideSessionId = null;
        if (!codex && !runtimeOnly)
        {
            var docPage = ReadAgyDocumentPage(a, root);
            if (string.IsNullOrWhiteSpace(resolved) && !string.IsNullOrWhiteSpace(docPage.Title))
                resolved = docPage.Title;
            if (string.IsNullOrWhiteSpace(resolvedSessionId) && !string.IsNullOrWhiteSpace(docPage.SessionId))
                resolvedSessionId = docPage.SessionId;
            if (!string.IsNullOrWhiteSpace(docPage.SideSessionId))
                resolvedSideSessionId = docPage.SideSessionId;
        }
        if (!codex && !runtimeOnly && string.IsNullOrWhiteSpace(resolved) && hwnd != IntPtr.Zero)
        {
            var fallback = ReadWindowTitleFallback(hwnd);
            if (!string.IsNullOrWhiteSpace(fallback)) resolved = fallback;
        }
        if (string.IsNullOrWhiteSpace(resolved) && (!string.IsNullOrWhiteSpace(resolvedSessionId) || !string.IsNullOrWhiteSpace(resolvedSideSessionId)))
            return new(null, null, resolvedSessionId, resolvedSideSessionId);
        return string.IsNullOrWhiteSpace(resolved) ? new(null,resolved==null?"sidebar_missing":"sidebar_blank") : new(resolved,null,resolvedSessionId,resolvedSideSessionId);
    }
    [ThreadStatic] static CUIAutomationClass? instance;
    internal static CUIAutomationClass Automation=>instance??=new CUIAutomationClass();
    // While reading a reply, focus may be on the transcript. An unfocused
    // composer must still belong to the same visible conversation.
    public static Anchor? WhileReading(IntPtr h,Anchor? expected)
    {
        if(h==IntPtr.Zero || GetForegroundWindow()!=h || Platform(h) is not ("Codex" or "AGY"))return null;
        var box=Inspect(h,true,true,false,expected);
        return box?.Text!=null && GetForegroundWindow()==h?box:null;
    }
    // A slow title lookup can swallow the first edit. Do not read a draft before
    // binding: compare UIA text endpoints only, and ignore unavailable patterns.
    [DllImport("imm32.dll")] static extern IntPtr ImmGetContext(IntPtr hWnd);
    [DllImport("imm32.dll")] static extern bool ImmReleaseContext(IntPtr hWnd, IntPtr hIMC);
    [DllImport("imm32.dll", CharSet = CharSet.Unicode)] static extern int ImmGetCompositionStringW(IntPtr hIMC, int dwIndex, IntPtr lpBuf, int dwBufLen);
    [DllImport("user32.dll")] static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr hWnd);
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr hWnd, out NativeWinRect lpRect);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern int GetClassName(IntPtr hWnd, StringBuilder lpClassName, int nMaxCount);
    [DllImport("dwmapi.dll")] static extern int DwmGetWindowAttribute(IntPtr hwnd, int dwAttribute, out int pvAttribute, int cbAttribute);
    [DllImport("user32.dll")] static extern bool GetGUIThreadInfo(uint idThread, ref GUITHREADINFO lpgui);
    delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);
    [StructLayout(LayoutKind.Sequential)] struct NativeWinRect { public int Left, Top, Right, Bottom; }
    [StructLayout(LayoutKind.Sequential)] struct GUITHREADINFO
    {
        public int cbSize, flags;
        public IntPtr hwndActive, hwndFocus, hwndCapture, hwndMenuOwner, hwndMoveSize, hwndCaret;
        public NativeWinRect rcCaret;
    }
    const int DWMWA_CLOAKED = 14;
    const int GCS_COMPSTR = 0x0008;
    static readonly System.Collections.Concurrent.ConcurrentDictionary<int, (string Name, long Until)> imeProcNameCache = new();
    static readonly string[] ImeExcludeTokens = ["TF_FloatingLangBar", "Status", "Indicator", "Tooltip", "Clipboard", "Emoji", "剪贴板", "表情"];
    static readonly string[] ImeNonCompositionTextTokens = ["Clipboard", "Emoji", "剪贴板", "表情"];

    static string GetProcessNameCached(int pid)
    {
        if (pid <= 0) return "";
        long now = Environment.TickCount64;
        if (imeProcNameCache.TryGetValue(pid, out var cached) && now < cached.Until)
            return cached.Name;
        string name = "";
        long ttl = 1000;
        try
        {
            using var proc = Process.GetProcessById(pid);
            name = proc.ProcessName ?? "";
            ttl = 5000;
        }
        catch { }
        imeProcNameCache[pid] = (name, now + ttl);
        if (imeProcNameCache.Count > 256)
        {
            foreach (var kv in imeProcNameCache)
                if (now >= kv.Value.Until) imeProcNameCache.TryRemove(kv.Key, out _);
        }
        return name;
    }

    static bool ContainsAnyToken(string? text, string[] tokens)
    {
        if (string.IsNullOrEmpty(text)) return false;
        for (int i = 0; i < tokens.Length; i++)
            if (text.Contains(tokens[i], StringComparison.OrdinalIgnoreCase)) return true;
        return false;
    }

    internal static bool IsImeCandidateWindow(
        string? processName,
        string? className,
        string? title,
        bool visible,
        int cloaked,
        int width,
        int height)
    {
        if (!visible || cloaked != 0 || width <= 0 || height <= 0) return false;
        string proc = processName ?? "";
        string cls = className ?? "";
        string ttl = title ?? "";
        if (ContainsAnyToken(cls, ImeExcludeTokens) || ContainsAnyToken(ttl, ImeExcludeTokens))
            return false;
        if (string.Equals(proc, "TextInputHost", StringComparison.OrdinalIgnoreCase)
            && string.Equals(cls, "Windows.UI.Core.CoreWindow", StringComparison.OrdinalIgnoreCase))
            return true;
        if (proc.Contains("Sogou", StringComparison.OrdinalIgnoreCase)
            || proc.Contains("SGSmart", StringComparison.OrdinalIgnoreCase)
            || proc.Contains("SGTool", StringComparison.OrdinalIgnoreCase))
            return cls.Contains("SoPY", StringComparison.OrdinalIgnoreCase)
                || cls.Contains("Sogou", StringComparison.OrdinalIgnoreCase)
                || cls.Contains("Candidate", StringComparison.OrdinalIgnoreCase)
                || cls.Contains("Comp", StringComparison.OrdinalIgnoreCase)
                || cls.Contains("SG_", StringComparison.OrdinalIgnoreCase);
        if (proc.Contains("WeType", StringComparison.OrdinalIgnoreCase))
            return cls.Contains("Candidate", StringComparison.OrdinalIgnoreCase)
                || cls.Contains("Comp", StringComparison.OrdinalIgnoreCase)
                || cls.Contains("WeType", StringComparison.OrdinalIgnoreCase);
        if (proc.Contains("Weasel", StringComparison.OrdinalIgnoreCase))
            return cls.Contains("Weasel", StringComparison.OrdinalIgnoreCase)
                || cls.Contains("Candidate", StringComparison.OrdinalIgnoreCase);
        if (string.Equals(cls, "MSCTFIME UI", StringComparison.OrdinalIgnoreCase)
            || string.Equals(cls, "IME", StringComparison.OrdinalIgnoreCase))
            return false;
        return cls.Contains("CandidateWindow", StringComparison.OrdinalIgnoreCase)
            || cls.Contains("IMEComposition", StringComparison.OrdinalIgnoreCase)
            || cls.Contains("SoPY_Comp", StringComparison.OrdinalIgnoreCase)
            || cls.Contains("WeaselCandidate", StringComparison.OrdinalIgnoreCase);
    }

    static bool IsTextInputHostNonCompositionPanel(IntPtr hwnd)
    {
        IUIAutomationElement? root = null;
        IUIAutomationElement? first = null;
        try
        {
            var a = Automation;
            root = a.ElementFromHandle(hwnd);
            if (root == null) return false;
            if (ContainsAnyToken(root.CurrentName, ImeNonCompositionTextTokens)
                || ContainsAnyToken(root.CurrentClassName, ImeNonCompositionTextTokens))
                return true;
            first = a.RawViewWalker.GetFirstChildElement(root);
            if (first != null && (ContainsAnyToken(first.CurrentName, ImeNonCompositionTextTokens)
                || ContainsAnyToken(first.CurrentClassName, ImeNonCompositionTextTokens)))
                return true;
        }
        catch { }
        finally
        {
            ReleaseCom(first);
            ReleaseCom(root);
        }
        return false;
    }

    static bool CheckImmComposition(IntPtr hwnd)
    {
        if (hwnd == IntPtr.Zero) return false;
        IntPtr himc = IntPtr.Zero;
        try
        {
            himc = ImmGetContext(hwnd);
            if (himc == IntPtr.Zero) return false;
            return ImmGetCompositionStringW(himc, GCS_COMPSTR, IntPtr.Zero, 0) > 0;
        }
        catch { return false; }
        finally { if (himc != IntPtr.Zero) ImmReleaseContext(hwnd, himc); }
    }

    // Cross-process best-effort check for active IME composition (IMM32 fast path + TSF/third-party candidate windows).
    internal static bool IsImeComposing(IntPtr hwnd)
    {
        if (hwnd == IntPtr.Zero || GetForegroundWindow() != hwnd) return false;
        try
        {
            if (CheckImmComposition(hwnd)) return true;
            uint tid = GetWindowThreadProcessId(hwnd, out _);
            if (tid != 0)
            {
                var gti = new GUITHREADINFO { cbSize = Marshal.SizeOf<GUITHREADINFO>() };
                if (GetGUIThreadInfo(tid, ref gti) && gti.hwndFocus != IntPtr.Zero && gti.hwndFocus != hwnd)
                {
                    if (CheckImmComposition(gti.hwndFocus)) return true;
                }
            }
            bool found = false;
            var clsBuf = new StringBuilder(128);
            var ttlBuf = new StringBuilder(128);
            EnumWindows((h, _) =>
            {
                if (h == hwnd || !IsWindowVisible(h)) return true;
                int cloaked = 0;
                DwmGetWindowAttribute(h, DWMWA_CLOAKED, out cloaked, sizeof(int));
                if (cloaked != 0) return true;
                if (!GetWindowRect(h, out var rc)) return true;
                int w = rc.Right - rc.Left;
                int ht = rc.Bottom - rc.Top;
                if (w <= 0 || ht <= 0) return true;
                GetWindowThreadProcessId(h, out int pid);
                string proc = GetProcessNameCached(pid);
                clsBuf.Clear();
                GetClassName(h, clsBuf, clsBuf.Capacity);
                string cls = clsBuf.ToString();
                ttlBuf.Clear();
                GetWindowText(h, ttlBuf, ttlBuf.Capacity);
                string ttl = ttlBuf.ToString();
                if (!IsImeCandidateWindow(proc, cls, ttl, visible: true, cloaked: cloaked, width: w, height: ht))
                    return true;
                if (string.Equals(proc, "TextInputHost", StringComparison.OrdinalIgnoreCase)
                    && IsTextInputHostNonCompositionPanel(h))
                    return true;
                found = true;
                return false;
            }, IntPtr.Zero);
            return found;
        }
        catch { return false; }
    }
    internal static string CleanComposerText(string s) => s.ReplaceLineEndings("\n").TrimEnd('\r', '\n', '\u200b', '\uFEFF');
    internal static string SelectComposerText(string? docText, string? valueText, string? elementName = null)
    {
        string? doc = docText != null ? CleanComposerText(docText) : null;
        string? val = valueText != null ? CleanComposerText(valueText) : null;
        if (doc != null)
        {
            if (val != null && val.Length == 0 && !doc.Contains('\uFFFC')
                && !string.IsNullOrWhiteSpace(elementName)
                && string.Equals(doc.Trim(), elementName.Trim(), StringComparison.OrdinalIgnoreCase))
                return "";
            if (doc.Contains('\uFFFC') && val != null && val.Length > 0 && !val.Contains('\uFFFC') &&
                val.Length >= doc.Replace("\uFFFC", "").Length)
                return val;
            return doc;
        }
        return val ?? "";
    }
    internal static bool TryReadElementDirect(
        IUIAutomationElement el,
        string platform,
        out string? valueRaw,
        out string? docText,
        out string? displayText,
        out string? valueTail,
        bool requireReady = true)
    {
        valueRaw = null;
        docText = null;
        displayText = null;
        valueTail = null;
        IUIAutomationValuePattern? pattern = null;
        IUIAutomationTextPattern? tp = null;
        IUIAutomationTextRange? range = null;
        try
        {
            if (requireReady && (el.CurrentIsEnabled == 0 || el.CurrentIsOffscreen != 0))
                return false;
            pattern = el.GetCurrentPattern(10002) as IUIAutomationValuePattern;
            if (pattern == null || pattern.CurrentIsReadOnly != 0)
                return false;
            valueRaw = pattern.CurrentValue;
            valueTail = ValueTailOf(valueRaw);
            try
            {
                tp = el.GetCurrentPattern(10014) as IUIAutomationTextPattern;
                range = tp?.DocumentRange;
                docText = range?.GetText(-1);
            }
            catch { /* TextPattern is optional on non-rich editors. */ }
            if (valueRaw == null && docText == null)
                return false;
            string? elName = null;
            try { elName = el.CurrentName; } catch { }
            displayText = SelectComposerText(docText, valueRaw, elName);
            return true;
        }
        catch { return false; }
        finally
        {
            ReleaseCom(range);
            ReleaseCom(tp);
            ReleaseCom(pattern);
        }
    }

    internal static string? ValueTailOf(string? value) =>
        value==null ? null : value[value.TrimEnd('\r','\n','\u200b','\uFEFF').Length..].Replace("\r\n","\n");
    static string? ReadSnapshot(IUIAutomationElement el, string platform, out string? tail)
        => TryReadElementDirect(el, platform, out _, out _, out var displayText, out tail, requireReady: false)
            ? displayText
            : null;
    static string? ReadComposerSnapshot(IUIAutomationElement el, string platform,out string? tail)
    {
        var text = ReadSnapshot(el, platform,out tail);
        if (text == null) return null;
        if (text.Length > 0 && platform is "AGY" or "Codex" && NeedsChipProbe(text))
        {
            var chips = CollectChipLabels(Automation, el);
            if (chips.Count > 0) text = SlashCommand.ReconstructChipPrefix(text, chips);
        }
        return text;
    }
    static bool NeedsChipProbe(string text)
    {
        foreach(var raw in text.Split('\n')){
            var s=raw.TrimStart();
            if(s.Length==0)continue;
            return s.Length>=2 && (char.IsAsciiLetter(s[0]) || s[0]=='/' || s[0]=='\uFFFC');
        }
        return false;
    }
    static System.Collections.Generic.List<string> CollectChipLabels(CUIAutomationClass a,IUIAutomationElement root)
    {
        var labels=new System.Collections.Generic.List<string>();
        IUIAutomationCacheRequest? req=null;
        IUIAutomationCondition? cond=null;
        IUIAutomationElementArray? nodes=null;
        try{
            req=a.CreateCacheRequest();
            req.AddProperty(30003); // ControlType
            req.AddProperty(30005); // Name
            req.AddProperty(30012); // ClassName
            req.AddProperty(30101); // AriaRole
            cond=a.CreateTrueCondition();
            nodes=root.FindAllBuildCache((TreeScope)4,cond,req);
            int count=Math.Min(nodes.Length,32);
            for(int i=0;i<count;i++){
                var n=nodes.GetElement(i);
                try{
                    int ct=n.CachedControlType;
                    if(ct is 50026 or 50030 or 50025 or 50033)continue;
                    var role=(n.CachedAriaRole??"").ToLowerInvariant();
                    var cls=(n.CachedClassName??"").ToLowerInvariant();
                    bool hasCue=cls.Contains("chip") || cls.Contains("pill") || cls.Contains("command") ||
                        cls.Contains("badge") || cls.Contains("mention") || cls.Contains("token") || cls.Contains("slash");
                    bool inlineEl=ct is 50000 or 50005 or 50007 or 50029 || role is "button" or "link" or "status" or "option";
                    var name=(n.CachedName??"").Trim();
                    if(name.Length is not (>=2 and <=26))continue;
                    if(hasCue || (inlineEl && (name.StartsWith('/') || !name.Contains(' '))))
                        labels.Add(name);
                }finally{ReleaseCom(n);}
            }
        }catch{ /* Inline chip probing is strictly best-effort. */ }
        finally{ReleaseCom(nodes);ReleaseCom(cond);ReleaseCom(req);}
        return labels;
    }
    sealed record ComposerPick(IUIAutomationElement Element, string Key, ComposerBounds Bounds);

    static bool IsUsableComposerBounds(tagRECT rect)
        => rect.right - rect.left >= 110 && rect.bottom - rect.top >= 10;

    static ComposerPick? PickComposerElement(
        CUIAutomationClass a,
        IUIAutomationElement root,
        IntPtr h,
        string platform,
        bool focused,
        Anchor? expected,
        bool preferRightmost = false)
    {
        if (focused)
        {
            IUIAutomationElement? el = null;
            try
            {
                el = a.GetFocusedElement();
                if (el == null || !Composer(el, platform) || el.CurrentHasKeyboardFocus == 0) return null;
                IUIAutomationElement? parent = el;
                bool matched = false;
                try
                {
                    for (int i = 0; i < 60 && parent != null; i++)
                    {
                        if (parent.CurrentNativeWindowHandle == h) { matched = true; break; }
                        var next = a.RawViewWalker.GetParentElement(parent);
                        if (!ReferenceEquals(parent, el) && !ReferenceEquals(parent, root)) ReleaseCom(parent);
                        parent = next;
                    }
                }
                finally
                {
                    if (parent != null && !ReferenceEquals(parent, el) && !ReferenceEquals(parent, root)) ReleaseCom(parent);
                }
                if (!matched) return null;
                var rect = el.CurrentBoundingRectangle;
                if (!IsUsableComposerBounds(rect)) return null;
                var key = string.Join(".", el.GetRuntimeId());
                if (expected != null && !string.Equals(expected.Key, key, StringComparison.Ordinal)) return null;
                var picked = el;
                el = null;
                return new ComposerPick(picked, key, new ComposerBounds(rect.left, rect.top, rect.right, rect.bottom));
            }
            finally
            {
                if (!ReferenceEquals(el, root)) ReleaseCom(el);
            }
        }

        var candidates = CollectComposers(a, root, platform);
        ComposerPick? chosen = null;
        try
        {
            if (candidates.Count == 0) return null;
            if (expected != null)
            {
                chosen = candidates.FirstOrDefault(c => string.Equals(expected.Key, c.Key, StringComparison.Ordinal));
                return chosen;
            }
            int chosenIdx = SelectComposerIndex(candidates.Select(c => c.Bounds).ToList(), preferRightmost);
            chosen = chosenIdx >= 0 && chosenIdx < candidates.Count ? candidates[chosenIdx] : null;
            return chosen;
        }
        finally { ReleaseComposers(candidates, root, chosen); }
    }

    internal static bool TryFindComposerRects(IntPtr h, out List<OverlayWindow.NativeRect> rects)
    {
        rects = new List<OverlayWindow.NativeRect>();
        var platform = Platform(h);
        if (platform == null) return false;
        IUIAutomationElement? root = null;
        try
        {
            var a = Automation;
            root = a.ElementFromHandle(h);
            if (root == null) return false;
            var all = CollectComposers(a, root, platform);
            try
            {
                foreach (var c in all)
                    rects.Add(new OverlayWindow.NativeRect { Left = c.Bounds.Left, Top = c.Bounds.Top, Right = c.Bounds.Right, Bottom = c.Bounds.Bottom });
                return true;
            }
            finally { ReleaseComposers(all, root); }
        }
        catch
        {
            rects.Clear();
            return false;
        }
        finally { ReleaseCom(root); }
    }

    internal static WindowSnapshot? InspectWindow(IntPtr h)
    {
        IUIAutomationElement? root = null;
        IUIAutomationElement? el = null;
        try
        {
            var platform = Platform(h);
            if (platform == null) return null;
            var a = Automation;
            root = a.ElementFromHandle(h);
            if (root == null) return null;
            var selection = ConfirmSelection(() => ReadPage(a, root, platform, hwnd: h), () => System.Threading.Thread.Sleep(65));
            if (string.IsNullOrWhiteSpace(selection.Title) && string.IsNullOrWhiteSpace(selection.SessionId) && string.IsNullOrWhiteSpace(selection.SideSessionId))
                return null;
            var all = CollectComposers(a, root, platform);
            ComposerPick? pick = null;
            string? effectiveSessionId = selection.SessionId;
            try
            {
                if (all.Count > 0)
                {
                    var boundsList = all.Select(c => c.Bounds).ToList();
                    bool preferRight = false;
                    if (!string.IsNullOrWhiteSpace(selection.SideSessionId) && all.Count >= 2)
                    {
                        var focused = all.FirstOrDefault(c => { try { return c.Element.CurrentHasKeyboardFocus != 0; } catch { return false; } });
                        preferRight = focused == null || !IsInLeftColumn(focused.Bounds, all);
                    }
                    int idx = SelectComposerIndex(boundsList, preferRight);
                    if (idx >= 0)
                    {
                        pick = all[idx];
                        effectiveSessionId = ResolveSideSessionId(selection, pick.Bounds, all);
                    }
                }
                else if (!string.IsNullOrWhiteSpace(selection.SideSessionId))
                    effectiveSessionId = selection.SideSessionId;
                Anchor? composer = null;
                if (pick != null)
                {
                    el = pick.Element;
                    var text = ReadComposerSnapshot(el, platform, out var valueTail);
                    if (text != null)
                        composer = new Anchor(h, platform, pick.Key, pick.Bounds.Left, pick.Bounds.Top, pick.Bounds.Right, pick.Bounds.Bottom, selection.Title, text)
                        { PageIssue = selection.Issue, ValueTail = valueTail, SessionId = effectiveSessionId };
                }
                return new WindowSnapshot(h, platform, selection.Title, effectiveSessionId, selection.Issue, composer);
            }
            finally { ReleaseComposers(all, root, pick); }
        }
        catch { return null; }
        finally { if (!ReferenceEquals(el, root)) ReleaseCom(el); ReleaseCom(root); }
    }

    public static Anchor? Inspect(IntPtr h,bool read,bool sidebar,bool focused=true,Anchor? expected=null)
    {
        var box=Resolve(h,read,sidebar,focused,expected,out var picked);
        ReleaseCom(picked);
        return box;
    }
    internal static Anchor? Resolve(IntPtr h,bool read,bool sidebar,bool focused,Anchor? expected,out IUIAutomationElement? picked)
    {
        picked=null;
        IUIAutomationElement? root=null;
        IUIAutomationElement? el=null;
        try
        {
            var platform=Platform(h);
            if(platform==null || (focused && GetForegroundWindow()!=h))return null;
            if(expected!=null && (expected.Window!=h || expected.Platform!=platform))return null;
            var a=Automation;
            root=a.ElementFromHandle(h);
            if(root==null)return null;
            var pick=PickComposerElement(a,root,h,platform,focused,expected);
            if(pick==null)return null;
            el=pick.Element;
            var key=pick.Key;
            var selection=sidebar?ConfirmSelection(()=>ReadPage(a,root,platform,hwnd:h),()=>System.Threading.Thread.Sleep(65)):default;
            var page=selection.Title;
            string? effectiveSessionId = selection.SessionId;
            if (!string.IsNullOrWhiteSpace(selection.SideSessionId))
            {
                var all = CollectComposers(a, root, platform);
                try { effectiveSessionId = ResolveSideSessionId(selection, pick.Bounds, all); }
                finally { ReleaseComposers(all, root); }
            }
            string? text=null, valueTail=null;
            if(expected!=null && (expected.Window!=h || expected.Key!=key || expected.Platform!=platform ||
               expected.Page==null || expected.Page!=page ||
               (expected.SessionId!=null && effectiveSessionId!=null && !string.Equals(expected.SessionId,effectiveSessionId,StringComparison.OrdinalIgnoreCase))))return null;
            if(read)
            {
                text=ReadComposerSnapshot(el,platform,out valueTail);
                if(text==null)return null;
            }
            if(focused && (GetForegroundWindow()!=h || el.CurrentHasKeyboardFocus==0))return null;
            picked=el;
            el=null;
            return new Anchor(h,platform,key,pick.Bounds.Left,pick.Bounds.Top,pick.Bounds.Right,pick.Bounds.Bottom,page,text){PageIssue=selection.Issue,ValueTail=valueTail,SessionId=effectiveSessionId};
        }
        catch{return null;}
        finally{if(!ReferenceEquals(el,root))ReleaseCom(el);if(!ReferenceEquals(root,picked))ReleaseCom(root);}
    }
}
