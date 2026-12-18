using System;
using System.Diagnostics;
using System.Linq;
using System.Runtime.InteropServices;
using System.IO;
using NativeUI;

namespace SecondLook;
public record Anchor(IntPtr Window,string Platform,string Key,int X,int Y,int Right,int Bottom,string? Page=null,string? Text=null);

internal static class NativeBox
{
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr h,out int id);
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
    [DllImport("user32.dll")] public static extern uint GetDpiForWindow(IntPtr h);
    [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr h,IntPtr after,int x,int y,int cx,int cy,uint flags);
    public static string? Platform(IntPtr h)
    {
        GetWindowThreadProcessId(h,out int id);
        using var proc=Process.GetProcessById(id);
        var n=proc.ProcessName;
        if(n!="ChatGPT" && n!="Codex" && n!="Antigravity")return null;
        var path=proc.MainModule?.FileName??"";
        if(Community.Agy && n=="Antigravity" && path.Equals(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
            @"Programs\antigravity\Antigravity.exe"),StringComparison.OrdinalIgnoreCase))return "AGY";
        if((n=="ChatGPT"||n=="Codex") && path.StartsWith(Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles),
            @"WindowsApps\OpenAI.Codex_"),StringComparison.OrdinalIgnoreCase))return "Codex";
        return null;
    }
    static bool Composer(IUIAutomationElement el,string platform)
    {
        if(el.CurrentIsPassword!=0 || el.CurrentIsEnabled==0 || el.CurrentIsOffscreen!=0)return false;
        var cls=el.CurrentClassName.Split(' ');
        return platform=="Codex"?el.CurrentAriaRole=="textbox" && cls.Contains("ProseMirror"):
            el.CurrentAriaRole=="combobox" && cls.Contains("cursor-text") && cls.Contains("overflow-y-auto") &&
            el.CurrentAriaProperties.Contains("multiline=true");
    }
    internal static string? Page(CUIAutomationClass a,IUIAutomationElement root,string platform,bool runtimeOnly=false)
    {
        // Read only sidebar state. Never select by last modified time.
        var codex=platform=="Codex";
        var condition=a.CreatePropertyCondition(30101,codex?"group":"link");
        var request=a.CreateCacheRequest();
        request.AddProperty(30102);request.AddProperty(30012);
        var nodes=root.FindAllBuildCache((TreeScope)4,condition,request);
        string? title=null;
        for(int i=0;i<nodes.Length;i++)
        {
            var n=nodes.GetElement(i);
            var css=(n.CachedClassName??"").Split(' ');
            if(codex)
            {
                if(!css.Contains("sidebar-item") || !(n.CachedAriaProperties??"").Contains("current=page"))continue;
                // Dictation only needs the identity of a single selected row.
                // Never read its title or the text box for this comparison.
                if(runtimeOnly){
                    if(title!=null)return null;
                    var id=n.GetRuntimeId();
                    if(id==null || id.Length==0)return null;
                    title=string.Join(".",id);
                    continue;
                }
            }
            else
            {
                // In AGY the conversation link is transparent. Selection belongs to its row.
                if(!css.Contains("agy-button") || !css.Contains("no-underline"))continue;
                var parent=a.RawViewWalker.GetParentElement(n);
                var row=(parent?.CurrentClassName??"").Split(' ');
                if(!row.Contains("agy-sidebar-row") || !row.Contains("bg-background") || !row.Contains("ring-inset"))continue;
            }
            if(title!=null && (title!=n.CurrentName || !codex))return null;
            title=n.CurrentName;
        }
        return title;
    }
    [ThreadStatic] static CUIAutomationClass? instance;
    // While reading a reply, focus may be on the transcript. An unfocused
    // composer is eligible only when it is unique, visible and empty.
    public static Anchor? Empty(IntPtr h,Anchor? expected)
    {
        if(GetForegroundWindow()!=h || Platform(h) is not ("Codex" or "AGY"))return null;
        var box=Inspect(h,true,true,false,expected);
        return box?.Text=="" && GetForegroundWindow()==h?box:null;
    }
    public static Anchor? Inspect(IntPtr h,bool read,bool sidebar,bool focused=true,Anchor? expected=null)
        =>Resolve(h,read,sidebar,focused,expected,out _);
    internal static Anchor? Resolve(IntPtr h,bool read,bool sidebar,bool focused,Anchor? expected,out IUIAutomationElement? picked)
    {
        picked=null;
        try
        {
            var platform=Platform(h);
            if(platform==null || (focused && GetForegroundWindow()!=h))return null;
            var a=instance??=new CUIAutomationClass();
            var root=a.ElementFromHandle(h);
            IUIAutomationElement? el=null;
            if(focused)
            {
                el=a.GetFocusedElement();
                if(el==null || !Composer(el,platform) || el.CurrentHasKeyboardFocus==0)return null;
                var parent=el;
                for(int i=0;i<60 && parent!=null && parent.CurrentNativeWindowHandle!=h;i++)
                    parent=a.RawViewWalker.GetParentElement(parent);
                if(parent==null || parent.CurrentNativeWindowHandle!=h)return null;
            }
            else
            {
                var found=root.FindAll((TreeScope)4,a.CreatePropertyCondition(30101,platform=="Codex"?"textbox":"combobox"));
                for(int i=0;i<found.Length;i++)
                {
                    var n=found.GetElement(i);
                    if(!Composer(n,platform))continue;
                    if(el!=null)return null;
                    el=n;
                }
            }
            if(el==null)return null;
            var rect=el.CurrentBoundingRectangle;
            if(rect.right-rect.left<110 || rect.bottom-rect.top<10)return null;
            var key=string.Join(".",el.GetRuntimeId());
            var page=sidebar?Page(a,root,platform):null;
            string? text=null;
            if(expected!=null && (expected.Window!=h || expected.Key!=key || expected.Platform!=platform ||
               expected.Page==null || expected.Page!=page))return null;
            if(read)
            {
                var pattern=(IUIAutomationValuePattern)el.GetCurrentPattern(10002);
                if(pattern.CurrentIsReadOnly!=0)return null;
                text=pattern.CurrentValue?.TrimEnd('\r','\n','\u200b','\uFEFF');
            }
            if(focused && (GetForegroundWindow()!=h || el.CurrentHasKeyboardFocus==0))return null;
            picked=el;
            return new Anchor(h,platform,key,rect.left,rect.top,rect.right,rect.bottom,page,text);
        }
        catch{return null;}
    }
}
