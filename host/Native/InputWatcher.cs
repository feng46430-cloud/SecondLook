using System;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Threading;

namespace SecondLook;

internal interface IInputWatcher : IDisposable
{
    // (hwnd, pid, isForeground): true on EVENT_SYSTEM_FOREGROUND, false on focus switch.
    event Action<IntPtr, uint, bool>? Changed;
    void Watch(IntPtr hwnd, uint pid);
    void Unwatch();
    bool IsHookActive { get; }
}

// Hybrid STA-safe WinEvent watcher.
// - Global EVENT_SYSTEM_FOREGROUND hook tracks window switches.
// - PID-scoped EVENT_OBJECT_FOCUS hook tracks focus switches without firing on every keystroke.
// - WinEvent callbacks perform zero COM calls, zero locks, and zero blocking.
internal sealed class InputWatcher : IInputWatcher
{
    const uint EVENT_SYSTEM_FOREGROUND = 0x0003;
    const uint EVENT_OBJECT_FOCUS = 0x8005;
    const uint WINEVENT_OUTOFCONTEXT = 0x0000;
    const uint WINEVENT_SKIPOWNPROCESS = 0x0002;
    const uint HookFlags = WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS;

    delegate void WinEventProc(
        IntPtr hWinEventHook, uint eventType, IntPtr hwnd,
        int idObject, int idChild, uint dwEventThread, uint dwmsEventTime);

    [DllImport("user32.dll")]
    static extern IntPtr SetWinEventHook(
        uint eventMin, uint eventMax, IntPtr hmodWinEventProc,
        WinEventProc lpfnWinEventProc, uint idProcess, uint idThread, uint dwFlags);

    [DllImport("user32.dll")]
    static extern bool UnhookWinEvent(IntPtr hWinEventHook);

    readonly Dispatcher _dispatcher;
    // Pinned delegate fields live for the entire lifetime of installed WinEvent hooks.
    readonly WinEventProc _fgProc;
    readonly WinEventProc _objProc;
    readonly Action _drainAction;

    IntPtr _fgHook;
    IntPtr _focusHook;
    IntPtr _watchHwnd;
    uint _watchPid;

    int _wakeQueued;
    int _pendingFg;
    IntPtr _pendingFgHwnd;
    int _pendingFocus;
    int _disposed;

    public event Action<IntPtr, uint, bool>? Changed;

    public bool IsHookActive => Volatile.Read(ref _focusHook) != IntPtr.Zero;

    public InputWatcher(Dispatcher? dispatcher = null)
    {
        _dispatcher = dispatcher ?? Dispatcher.CurrentDispatcher;
        _fgProc = OnForegroundEvent;
        _objProc = OnObjectEvent;
        _drainAction = Drain;

        if (_dispatcher.CheckAccess()) InstallForegroundHook();
        else _dispatcher.BeginInvoke(DispatcherPriority.Input, (Action)InstallForegroundHook);
    }

    void InstallForegroundHook()
    {
        if (Volatile.Read(ref _disposed) != 0 || Volatile.Read(ref _fgHook) != IntPtr.Zero) return;
        var h = SetWinEventHook(EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_FOREGROUND, IntPtr.Zero, _fgProc, 0, 0, HookFlags);
        if (h != IntPtr.Zero) Volatile.Write(ref _fgHook, h);
    }

    public void Watch(IntPtr hwnd, uint pid)
    {
        if (Volatile.Read(ref _disposed) != 0) return;
        if (!_dispatcher.CheckAccess())
        {
            _dispatcher.BeginInvoke(DispatcherPriority.Input, (Action)(() => Watch(hwnd, pid)));
            return;
        }
        InstallForegroundHook();
        if (hwnd == IntPtr.Zero || pid == 0)
        {
            UnwatchOnSta();
            return;
        }
        _watchHwnd = hwnd;
        if (_watchPid == pid && _focusHook != IntPtr.Zero) return;

        UnhookObjectHooks();
        _watchPid = pid;
        var focus = SetWinEventHook(EVENT_OBJECT_FOCUS, EVENT_OBJECT_FOCUS, IntPtr.Zero, _objProc, pid, 0, HookFlags);
        if (focus != IntPtr.Zero) Volatile.Write(ref _focusHook, focus);
    }

    public void Unwatch()
    {
        if (Volatile.Read(ref _disposed) != 0) return;
        if (_dispatcher.CheckAccess()) UnwatchOnSta();
        else _dispatcher.BeginInvoke(DispatcherPriority.Input, (Action)UnwatchOnSta);
    }

    void UnwatchOnSta()
    {
        _watchHwnd = IntPtr.Zero;
        _watchPid = 0;
        Volatile.Write(ref _pendingFocus, 0);
        UnhookObjectHooks();
    }

    void OnForegroundEvent(
        IntPtr hWinEventHook, uint eventType, IntPtr hwnd,
        int idObject, int idChild, uint dwEventThread, uint dwmsEventTime)
    {
        if (Volatile.Read(ref _disposed) != 0) return;
        _pendingFgHwnd = hwnd;
        Volatile.Write(ref _pendingFg, 1);
        ScheduleDrain();
    }

    void OnObjectEvent(
        IntPtr hWinEventHook, uint eventType, IntPtr hwnd,
        int idObject, int idChild, uint dwEventThread, uint dwmsEventTime)
    {
        if (Volatile.Read(ref _disposed) != 0 || eventType != EVENT_OBJECT_FOCUS) return;
        Volatile.Write(ref _pendingFocus, 1);
        ScheduleDrain();
    }

    void ScheduleDrain()
    {
        if (Interlocked.Exchange(ref _wakeQueued, 1) == 0)
            _dispatcher.BeginInvoke(DispatcherPriority.Input, _drainAction);
    }

    void Drain()
    {
        Interlocked.Exchange(ref _wakeQueued, 0);
        if (Volatile.Read(ref _disposed) != 0) return;

        if (Interlocked.Exchange(ref _pendingFg, 0) != 0)
        {
            var fg = _pendingFgHwnd;
            Changed?.Invoke(fg, 0, true);
        }

        if (_watchHwnd == IntPtr.Zero || _watchPid == 0)
        {
            Volatile.Write(ref _pendingFocus, 0);
            return;
        }

        if (Interlocked.Exchange(ref _pendingFocus, 0) != 0)
        {
            Changed?.Invoke(_watchHwnd, _watchPid, false);
        }
    }

    void UnhookObjectHooks()
    {
        UnhookHandle(ref _focusHook);
    }

    static void UnhookHandle(ref IntPtr slot)
    {
        var h = Interlocked.Exchange(ref slot, IntPtr.Zero);
        if (h != IntPtr.Zero) UnhookWinEvent(h);
    }

    void DisposeOnSta()
    {
        _watchHwnd = IntPtr.Zero;
        _watchPid = 0;
        UnhookObjectHooks();
        UnhookHandle(ref _fgHook);
        Changed = null;
    }

    public void Dispose()
    {
        if (Interlocked.Exchange(ref _disposed, 1) != 0) return;
        if (_dispatcher.CheckAccess())
        {
            DisposeOnSta();
            return;
        }
        try
        {
            if (!_dispatcher.HasShutdownFinished)
                _dispatcher.Invoke(DisposeOnSta, DispatcherPriority.Send, CancellationToken.None, TimeSpan.FromSeconds(2));
        }
        catch { /* Dispatcher already shutting down. */ }
    }
}
