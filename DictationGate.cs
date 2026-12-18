using System;
using System.Diagnostics;
using System.Runtime.InteropServices;
using NativeUI;

namespace SecondLook;

// Read session state only. Never open an audio stream to detect dictation.
internal static class DictationGate
{
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr h,out int id);
    [ComImport,Guid("BCDE0395-E52F-467C-8E3D-C4579291692E")] class Devices {}
    [ComImport,Guid("A95664D2-9614-4F35-A746-DE8DB63617E6"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IDevices {
        void Enumerate();
        [PreserveSig] int GetDefaultAudioEndpoint(int flow,int role,out IDevice device);
    }
    [ComImport,Guid("D666063F-1587-4E43-81F1-B948E807363F"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IDevice {
        void Activate(ref Guid iid,int ctx,IntPtr args,[MarshalAs(UnmanagedType.IUnknown)]out object obj);
    }
    [ComImport,Guid("77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface IManager {
        void Control();void Volume();void GetSessionEnumerator(out ISessions list);
    }
    [ComImport,Guid("E2F5BB11-0570-40CA-ACDD-3AA01277DEE8"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface ISessions {
        void GetCount(out int count);
        void GetSession(int i,[MarshalAs(UnmanagedType.IUnknown)]out object item);
    }
    [ComImport,Guid("BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D"),InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    interface ISession {
        void GetState(out int state);
        void Name();void SetName();void Icon();void SetIcon();void Group();void SetGroup();
        void Register();void Unregister();void Id();void InstanceId();void GetProcessId(out int pid);
    }
    static void Release(object? o){if(o!=null)Marshal.ReleaseComObject(o);}
    internal static bool? Capturing(string exe){
        IDevices? devices=null;IDevice? device=null;object? manager=null;ISessions? sessions=null;
        try{
            devices=(IDevices)new Devices();
            int hr=devices.GetDefaultAudioEndpoint(1,0,out device);
            if(hr==unchecked((int)0x80070490))return null;
            Marshal.ThrowExceptionForHR(hr);
            var guid=typeof(IManager).GUID;
            device.Activate(ref guid,23,IntPtr.Zero,out manager);
            ((IManager)manager).GetSessionEnumerator(out sessions);
            sessions.GetCount(out var count);
            for(int i=0;i<count;i++){
                sessions.GetSession(i,out var item);
                try{
                    var session=(ISession)item;
                    session.GetState(out int state);
                    if(state!=1)continue;
                    session.GetProcessId(out int pid);
                    if(pid<=0)continue;
                    using var owner=Process.GetProcessById(pid);
                    if(string.Equals(owner.MainModule?.FileName,exe,StringComparison.OrdinalIgnoreCase))return true;
                }catch(Exception ex) when(ex is ArgumentException or System.ComponentModel.Win32Exception or InvalidOperationException){}
                finally{Release(item);}
            }
            return false;
        }finally{Release(sessions);Release(manager);Release(device);Release(devices);}
    }
    static readonly string[] Names={
        "停止听写","取消听写","转录并发送","结束语音输入并提交","结束语音输入并发送","完成语音输入并发送",
        "Stop dictation","Cancel dictation","Transcribe and send","End dictation and submit",
        "Finish dictation and send","End dictation and send","Stop dictating"
    };
    internal static Anchor? Control(IntPtr hwnd,bool identify=false){
        var a=new CUIAutomationClass();
        var root=a.ElementFromHandle(hwnd);
        var names=a.CreatePropertyCondition(30005,Names[0]);
        for(int i=1;i<Names.Length;i++)names=a.CreateOrCondition(names,a.CreatePropertyCondition(30005,Names[i]));
        var buttons=root.FindAll((TreeScope)4,a.CreateAndCondition(a.CreatePropertyCondition(30003,50000),names));
        Anchor? anchor=null;
        for(int i=0;i<buttons.Length;i++){
            var button=buttons.GetElement(i);
            if(button.CurrentIsOffscreen!=0 || button.CurrentIsEnabled==0)continue;
            var b=button.CurrentBoundingRectangle;
            if(b.right-b.left<8 || b.bottom-b.top<8)continue;
            if(anchor!=null && Math.Abs(b.top-anchor.Y)>72)return null;
            anchor??=new Anchor(hwnd,"Codex",string.Join(".",button.GetRuntimeId()),b.left,b.top,b.right,b.bottom);
        }
        if(identify && anchor!=null){
            try{anchor=anchor with {Page=NativeBox.Page(a,root,"Codex",runtimeOnly:true)};}
            catch{ /* No reliable scope. Never block the first suggestion. */ }
        }
        return anchor;
    }
    internal static (Anchor? anchor,string state) Probe(IntPtr hwnd,bool identify=false){
        try{
            if(hwnd==IntPtr.Zero || NativeBox.GetForegroundWindow()!=hwnd || NativeBox.Platform(hwnd)!="Codex")return (null,"");
            GetWindowThreadProcessId(hwnd,out int pid);
            using var app=Process.GetProcessById(pid);
            if(app.MainModule?.FileName is not string exe)return (null,"");
            var capture=Capturing(exe);
            if(!capture.HasValue)return (null,"missing");
            if(!capture.Value)return (null,"idle");
            var box=Control(hwnd,identify);
            if(NativeBox.GetForegroundWindow()!=hwnd)return (null,"");
            return (box,box==null?"检测到 Codex 用麦，未确认听写按钮":"已确认听写");
        }catch{return (null,"无法核实录音状态");}
    }
}
