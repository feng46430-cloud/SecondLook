using System;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Threading;

namespace SecondLook;

internal interface IInputWatcher : IDisposable
{
    // (hwnd, pid, isForeground): true on EVENT_SYSTEM_FOREGROUND, false on focus/value/selection.
    event Action<IntPtr, uint, bool>? Changed;
    void Watch(IntPtr hwnd, uint pid);
    void Unwatch();
    bool IsHookActive { get; }
}

// Hybrid STA-safe WinEvent watcher.
// - Global EVENT_SYSTEM_FOREGROUND hook tracks window switches.
// - PID-scoped EVENT_OBJECT_FOCUS and EVENT_OBJECT_VALUECHANGE hooks avoid unrelated app storms.
// - WinEvent callbacks perform zero COM calls, zero locks, and zero blocking.
internal sealed class InputWatcher : IInputWatcher
{
    const uint EVENT_SYSTEM_FOREGROUND = 0x0003;
    const uint EVENT_OBJECT_FOCUS = 0x8005;
    const uint EVENT_OBJECT_VALUECHANGE = 0x800E;
    const uint EVENT_OBJECT_TEXTSELECTIONCHANGED = 0x8014;
    const uint WINEVENT_OUTOFCONTEXT = 0x0000;
    const uint WINEVENT_SKIPOWNPROCESS = 0x0002;
    const uint HookFlags = WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS;
    const int ValueThrottleMs = 45;
    const int SelectionThrottleMs = 120;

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
    readonly DispatcherTimer _throttleTimer;

    IntPtr _fgHook;
    IntPtr _focusHook;
    IntPtr _valueHook;
    IntPtr _textSelHook;
    IntPtr _watchHwnd;
    uint _watchPid;

    int _wakeQueued;
    int _pendingFg;
    IntPtr _pendingFgHwnd;
    int _pendingFocus;
    int _pendingValue;
    int _pendingTextSel;
    int _disposed;
    long _lastObjTick;

    public event Action<IntPtr, uint, bool>? Changed;

    public bool IsHookActive =>
        Volatile.Read(ref _focusHook) != IntPtr.Zero &&
        (Volatile.Read(ref _valueHook) != IntPtr.Zero || Volatile.Read(ref _textSelHook) != IntPtr.Zero);

    public InputWatcher(Dispatcher? dispatcher = null)
    {
        _dispatcher = dispatcher ?? Dispatcher.CurrentDispatcher;
        _fgProc = OnForegroundEvent;
        _objProc = OnObjectEvent;
        _drainAction = Drain;
        _throttleTimer = new DispatcherTimer(DispatcherPriority.Input, _dispatcher);
        _throttleTimer.Tick += OnThrottleTick;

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
        if (_watchPid == pid && _focusHook != IntPtr.Zero && _valueHook != IntPtr.Zero && _textSelHook != IntPtr.Zero) return;

        UnhookObjectHooks();
        _watchPid = pid;
        // Install exact single-event PID-scoped hooks to avoid LOCATIONCHANGE/NAMECHANGE storms.
        var focus = SetWinEventHook(EVENT_OBJECT_FOCUS, EVENT_OBJECT_FOCUS, IntPtr.Zero, _objProc, pid, 0, HookFlags);
        var value = SetWinEventHook(EVENT_OBJECT_VALUECHANGE, EVENT_OBJECT_VALUECHANGE, IntPtr.Zero, _objProc, pid, 0, HookFlags);
        var textSel = SetWinEventHook(EVENT_OBJECT_TEXTSELECTIONCHANGED, EVENT_OBJECT_TEXTSELECTIONCHANGED, IntPtr.Zero, _objProc, pid, 0, HookFlags);
        if (focus != IntPtr.Zero) Volatile.Write(ref _focusHook, focus);
        if (value != IntPtr.Zero) Volatile.Write(ref _valueHook, value);
        if (textSel != IntPtr.Zero) Volatile.Write(ref _textSelHook, textSel);
    }

    public void Unwatch()
    {
        if (Volatile.Read(ref _disposed) != 0) return;
        if (_dispatcher.CheckAccess()) UnwatchOnSta();
        else _dispatcher.BeginInvoke(DispatcherPriority.Input, (Action)UnwatchOnSta);
    }

    void UnwatchOnSta()
    {
        _throttleTimer.Stop();
        _watchHwnd = IntPtr.Zero;
        _watchPid = 0;
        Volatile.Write(ref _pendingFocus, 0);
        Volatile.Write(ref _pendingValue, 0);
        Volatile.Write(ref _pendingTextSel, 0);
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
        if (Volatile.Read(ref _disposed) != 0) return;
        if (eventType == EVENT_OBJECT_FOCUS) Volatile.Write(ref _pendingFocus, 1);
        else if (eventType == EVENT_OBJECT_VALUECHANGE) Volatile.Write(ref _pendingValue, 1);
        else if (eventType == EVENT_OBJECT_TEXTSELECTIONCHANGED) Volatile.Write(ref _pendingTextSel, 1);
        else return;
        ScheduleDrain();
    }

    void ScheduleDrain()
    {
        if (Interlocked.Exchange(ref _wakeQueued, 1) == 0)
            _dispatcher.BeginInvoke(DispatcherPriority.Input, _drainAction);
    }

    void OnThrottleTick(object? sender, EventArgs e)
    {
        _throttleTimer.Stop();
        if (Volatile.Read(ref _disposed) != 0) return;
        Drain();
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
            Volatile.Write(ref _pendingValue, 0);
            Volatile.Write(ref _pendingTextSel, 0);
            return;
        }

        if (Interlocked.Exchange(ref _pendingFocus, 0) != 0)
        {
            _lastObjTick = Environment.TickCount64;
            Volatile.Write(ref _pendingValue, 0);
            Volatile.Write(ref _pendingTextSel, 0);
            _throttleTimer.Stop();
            Changed?.Invoke(_watchHwnd, _watchPid, false);
            return;
        }

        bool hasValue = Volatile.Read(ref _pendingValue) != 0;
        bool hasSel = Volatile.Read(ref _pendingTextSel) != 0;
        if (hasValue || hasSel)
        {
            int throttleMs = hasValue ? ValueThrottleMs : SelectionThrottleMs;
            long elapsed = Environment.TickCount64 - _lastObjTick;
            if (elapsed >= throttleMs)
            {
                Volatile.Write(ref _pendingValue, 0);
                Volatile.Write(ref _pendingTextSel, 0);
                _lastObjTick = Environment.TickCount64;
                _throttleTimer.Stop();
                Changed?.Invoke(_watchHwnd, _watchPid, false);
            }
            else if (!_throttleTimer.IsEnabled)
            {
                _throttleTimer.Interval = TimeSpan.FromMilliseconds(Math.Max(1, throttleMs - elapsed));
                _throttleTimer.Start();
            }
        }
    }

    void UnhookObjectHooks()
    {
        UnhookHandle(ref _focusHook);
        UnhookHandle(ref _valueHook);
        UnhookHandle(ref _textSelHook);
    }

    static void UnhookHandle(ref IntPtr slot)
    {
        var h = Interlocked.Exchange(ref slot, IntPtr.Zero);
        if (h != IntPtr.Zero) UnhookWinEvent(h);
    }

    void DisposeOnSta()
    {
        _throttleTimer.Stop();
        _throttleTimer.Tick -= OnThrottleTick;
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
