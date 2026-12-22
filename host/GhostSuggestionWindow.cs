using System;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Interop;
using System.Windows.Media;
using System.Windows.Media.Animation;
using System.Windows.Threading;

namespace SecondLook;

/// <summary>Click-through transient halo softly illuminating a quote when the host viewport is still.</summary>
internal sealed class QuoteHaloWindow : Window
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

    private readonly Border _band;
    private readonly DispatcherTimer _autoHideTimer;
    private IntPtr _hwnd = IntPtr.Zero;

    internal bool IsShowing { get; private set; }
    internal event Action<bool>? VisibilityStateChanged;

    internal QuoteHaloWindow()
    {
        WindowStyle = WindowStyle.None;
        AllowsTransparency = true;
        Background = Brushes.Transparent;
        Topmost = true;
        ShowInTaskbar = false;
        ShowActivated = false;
        ResizeMode = ResizeMode.NoResize;
        IsHitTestVisible = false;

        _band = new Border
        {
            Background = new SolidColorBrush(Color.FromArgb(44, 140, 120, 238)),
            BorderBrush = new SolidColorBrush(Color.FromArgb(148, 120, 102, 230)),
            BorderThickness = new Thickness(0, 0, 0, 1.5),
            CornerRadius = new CornerRadius(4),
            Opacity = 0,
        };
        Content = _band;

        _autoHideTimer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(1650) };
        _autoHideTimer.Tick += (_, _) => HideImmediately();

        SourceInitialized += (_, _) =>
        {
            _hwnd = new WindowInteropHelper(this).Handle;
            int ex = GetWindowLong(_hwnd, GWL_EXSTYLE);
            SetWindowLong(_hwnd, GWL_EXSTYLE, ex | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW | WS_EX_TRANSPARENT);
        };
    }

    internal void FlashAt(OverlayWindow.NativeRect rect)
    {
        if (_hwnd == IntPtr.Zero) Show();
        int padX = 4, padY = 2;
        int x = rect.Left - padX;
        int y = rect.Top - padY;
        int w = Math.Max(16, (rect.Right - rect.Left) + padX * 2);
        int h = Math.Max(18, (rect.Bottom - rect.Top) + padY * 2);

        SetWindowPos(_hwnd, IntPtr.Zero, x, y, w, h, SWP_NOZORDER | SWP_NOACTIVATE);
        ShowWindow(_hwnd, SW_SHOWNOACTIVATE);
        IsShowing = true;
        VisibilityStateChanged?.Invoke(true);

        _band.BeginAnimation(OpacityProperty, null);
        var fade = new DoubleAnimationUsingKeyFrames { Duration = TimeSpan.FromMilliseconds(1600) };
        fade.KeyFrames.Add(new EasingDoubleKeyFrame(0.0, KeyTime.FromTimeSpan(TimeSpan.Zero)));
        fade.KeyFrames.Add(new EasingDoubleKeyFrame(1.0, KeyTime.FromTimeSpan(TimeSpan.FromMilliseconds(180))));
        fade.KeyFrames.Add(new EasingDoubleKeyFrame(0.85, KeyTime.FromTimeSpan(TimeSpan.FromMilliseconds(950))));
        fade.KeyFrames.Add(new EasingDoubleKeyFrame(0.0, KeyTime.FromTimeSpan(TimeSpan.FromMilliseconds(1600))));
        _band.BeginAnimation(OpacityProperty, fade);

        _autoHideTimer.Stop();
        _autoHideTimer.Start();
    }

    internal void HideImmediately()
    {
        _autoHideTimer.Stop();
        _band.BeginAnimation(OpacityProperty, null);
        _band.Opacity = 0;
        if (IsShowing && _hwnd != IntPtr.Zero)
            ShowWindow(_hwnd, SW_HIDE);
        if (IsShowing)
        {
            IsShowing = false;
            VisibilityStateChanged?.Invoke(false);
        }
    }
}

/// <summary>On-demand low-level mouse wheel / Tab guard installed only while transient halo is visible.</summary>
internal sealed class LowLevelInputGuard : IDisposable
{
    private const int WH_KEYBOARD_LL = 13;
    private const int WH_MOUSE_LL = 14;
    private const int WM_KEYDOWN = 0x0100;
    private const int WM_SYSKEYDOWN = 0x0104;
    private const int WM_LBUTTONDOWN = 0x0201;
    private const int WM_MOUSEWHEEL = 0x020A;
    private const int WM_MOUSEHWHEEL = 0x020E;
    private const int VK_TAB = 0x09;
    private const int VK_SHIFT = 0x10;
    private const int VK_CONTROL = 0x11;
    private const int VK_MENU = 0x12;
    private const int VK_PRIOR = 0x21;
    private const int VK_NEXT = 0x22;
    private const int VK_END = 0x23;
    private const int VK_HOME = 0x24;
    private const int VK_UP = 0x26;
    private const int VK_DOWN = 0x28;
    private const int VK_LWIN = 0x5B;
    private const int VK_RWIN = 0x5C;

    private delegate IntPtr HookProc(int nCode, IntPtr wParam, IntPtr lParam);

    [DllImport("user32.dll", SetLastError = true)] static extern IntPtr SetWindowsHookEx(int idHook, HookProc lpfn, IntPtr hMod, uint dwThreadId);
    [DllImport("user32.dll", SetLastError = true)] static extern bool UnhookWindowsHookEx(IntPtr hhk);
    [DllImport("user32.dll")] static extern IntPtr CallNextHookEx(IntPtr hhk, int nCode, IntPtr wParam, IntPtr lParam);
    [DllImport("user32.dll")] static extern short GetAsyncKeyState(int vKey);
    [DllImport("kernel32.dll", CharSet = CharSet.Auto)] static extern IntPtr GetModuleHandle(string? lpModuleName);

    [StructLayout(LayoutKind.Sequential)]
    private struct KBDLLHOOKSTRUCT
    {
        public uint vkCode;
        public uint scanCode;
        public uint flags;
        public uint time;
        public IntPtr dwExtraInfo;
    }

    private readonly HookProc _kbProc;
    private readonly HookProc _mouseProc;
    private readonly Func<bool> _shouldConsumeTab;
    private readonly Action _onTabAccepted;
    private readonly Action _onKeyDismiss;
    private readonly Action _onWheelDismiss;
    private readonly Action? _onHaloDismiss;
    private volatile bool _ghostKbMode;
    private volatile bool _haloDismissMode;
    private IntPtr _kbHook = IntPtr.Zero;
    private IntPtr _mouseHook = IntPtr.Zero;
    private bool _disposed;

    internal LowLevelInputGuard(
        Func<bool> shouldConsumeTab,
        Action onTabAccepted,
        Action onKeyDismiss,
        Action onWheelDismiss,
        Action? onHaloDismiss = null)
    {
        _shouldConsumeTab = shouldConsumeTab;
        _onTabAccepted = onTabAccepted;
        _onKeyDismiss = onKeyDismiss;
        _onWheelDismiss = onWheelDismiss;
        _onHaloDismiss = onHaloDismiss;
        _kbProc = OnKeyboard;
        _mouseProc = OnMouse;
    }

    internal static bool IsHaloDismissKey(uint vkCode)
        => vkCode is VK_PRIOR or VK_NEXT or VK_END or VK_HOME or VK_UP or VK_DOWN;

    internal void SetActive(bool needKeyboard, bool needMouse, bool needHaloDismiss = false)
    {
        if (_disposed) return;
        _ghostKbMode = needKeyboard;
        _haloDismissMode = needHaloDismiss;
        bool installKb = needKeyboard || needHaloDismiss;
        bool installMouse = needMouse || needKeyboard || needHaloDismiss;

        IntPtr mod = IntPtr.Zero;
        try
        {
            using var cur = Process.GetCurrentProcess();
            mod = GetModuleHandle(cur.MainModule?.ModuleName);
        }
        catch { }

        if (installKb && _kbHook == IntPtr.Zero)
            _kbHook = SetWindowsHookEx(WH_KEYBOARD_LL, _kbProc, mod, 0);
        else if (!installKb && _kbHook != IntPtr.Zero)
        {
            UnhookWindowsHookEx(_kbHook);
            _kbHook = IntPtr.Zero;
        }

        if (installMouse && _mouseHook == IntPtr.Zero)
            _mouseHook = SetWindowsHookEx(WH_MOUSE_LL, _mouseProc, mod, 0);
        else if (!installMouse && _mouseHook != IntPtr.Zero)
        {
            UnhookWindowsHookEx(_mouseHook);
            _mouseHook = IntPtr.Zero;
        }
    }

    private IntPtr OnKeyboard(int nCode, IntPtr wParam, IntPtr lParam)
    {
        if (nCode >= 0 && (wParam == (IntPtr)WM_KEYDOWN || wParam == (IntPtr)WM_SYSKEYDOWN))
        {
            var kb = Marshal.PtrToStructure<KBDLLHOOKSTRUCT>(lParam);
            if (_haloDismissMode && IsHaloDismissKey(kb.vkCode))
                _onHaloDismiss?.Invoke();

            if (_ghostKbMode)
            {
                bool modDown = (GetAsyncKeyState(VK_CONTROL) & 0x8000) != 0
                            || (GetAsyncKeyState(VK_MENU) & 0x8000) != 0
                            || (GetAsyncKeyState(VK_SHIFT) & 0x8000) != 0
                            || (GetAsyncKeyState(VK_LWIN) & 0x8000) != 0
                            || (GetAsyncKeyState(VK_RWIN) & 0x8000) != 0;

                if (kb.vkCode == VK_TAB && !modDown && _shouldConsumeTab())
                {
                    _onTabAccepted();
                    return (IntPtr)1;
                }
                // Ignore pure modifier presses so Alt+Tab / Shift preparation doesn't flicker away prematurely unless non-modifier pressed.
                if (kb.vkCode is not (VK_SHIFT or VK_CONTROL or VK_MENU or VK_LWIN or VK_RWIN or 0xA0 or 0xA1 or 0xA2 or 0xA3 or 0xA4 or 0xA5))
                    _onKeyDismiss();
            }
        }
        return CallNextHookEx(_kbHook, nCode, wParam, lParam);
    }

    private IntPtr OnMouse(int nCode, IntPtr wParam, IntPtr lParam)
    {
        if (nCode >= 0)
        {
            if (wParam == (IntPtr)WM_MOUSEWHEEL || wParam == (IntPtr)WM_MOUSEHWHEEL)
                _onWheelDismiss();
            else if (_haloDismissMode && wParam == (IntPtr)WM_LBUTTONDOWN)
                _onHaloDismiss?.Invoke();
        }
        return CallNextHookEx(_mouseHook, nCode, wParam, lParam);
    }

    public void Dispose()
    {
        _disposed = true;
        if (_kbHook != IntPtr.Zero)
        {
            UnhookWindowsHookEx(_kbHook);
            _kbHook = IntPtr.Zero;
        }
        if (_mouseHook != IntPtr.Zero)
        {
            UnhookWindowsHookEx(_mouseHook);
            _mouseHook = IntPtr.Zero;
        }
    }
}
