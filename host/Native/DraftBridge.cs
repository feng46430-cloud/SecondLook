using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows;
using Interop.UIAutomationClient;

namespace SecondLook;

internal enum BridgeStep { 原稿校验未过, 写入已请求, 写后未确认 }

internal class DraftBridge
{
    const ushort VK_CONTROL = 0x11, VK_SHIFT = 0x10, VK_MENU = 0x12, VK_LWIN = 0x5B, VK_RWIN = 0x5C, VK_END = 0x23, VK_RETURN = 0x0D, VK_V = 0x56, VK_Z = 0x5A;
    const uint INPUT_KEYBOARD = 1, KEYEVENTF_EXTENDEDKEY = 0x0001, KEYEVENTF_KEYUP = 0x0002, KEYEVENTF_UNICODE = 0x0004;
    const int CLIPBRD_E_CANT_OPEN = unchecked((int)0x800401D0);
    [DllImport("user32.dll", SetLastError = true)] static extern uint SendInput(uint nInputs, INPUT[] pInputs, int cbSize);
    [DllImport("user32.dll")] static extern short GetAsyncKeyState(int vKey);
    [DllImport("user32.dll")] static extern uint GetClipboardSequenceNumber();
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint lpdwProcessId);
    [DllImport("user32.dll")] static extern IntPtr GetAncestor(IntPtr hwnd, uint gaFlags);
    [StructLayout(LayoutKind.Sequential)] struct INPUT { public uint type; public INPUTUNION u; }
    [StructLayout(LayoutKind.Explicit)] struct INPUTUNION { [FieldOffset(0)] public MOUSEINPUT mi; [FieldOffset(0)] public KEYBDINPUT ki; [FieldOffset(0)] public HARDWAREINPUT hi; }
    [StructLayout(LayoutKind.Sequential)] struct MOUSEINPUT { public int dx, dy; public uint mouseData, dwFlags, time; public IntPtr dwExtraInfo; }
    [StructLayout(LayoutKind.Sequential)] struct KEYBDINPUT { public ushort wVk, wScan; public uint dwFlags, time; public IntPtr dwExtraInfo; }
    [StructLayout(LayoutKind.Sequential)] struct HARDWAREINPUT { public uint uMsg; public ushort wParamL, wParamH; }

    internal Action? OnInternalClipboardWrite { get; set; }

    static bool HasConflictingModifier() =>
        (GetAsyncKeyState(VK_SHIFT) & 0x8000) != 0 ||
        (GetAsyncKeyState(VK_MENU) & 0x8000) != 0 ||
        (GetAsyncKeyState(VK_LWIN) & 0x8000) != 0 ||
        (GetAsyncKeyState(VK_RWIN) & 0x8000) != 0;

    static bool SendChord(IntPtr targetWindow, ushort vkMod, ushort vkKey, bool extended = false) {
        if (NativeBox.GetForegroundWindow() != targetWindow || HasConflictingModifier() || NativeBox.IsImeComposing(targetWindow)) return false;
        uint ext = extended ? KEYEVENTF_EXTENDEDKEY : 0;
        INPUT Key(ushort vk, uint flags) => new() { type = INPUT_KEYBOARD, u = new() { ki = new() { wVk = vk, dwFlags = flags } } };
        var seq = new[] { Key(vkMod, 0), Key(vkKey, ext), Key(vkKey, ext | KEYEVENTF_KEYUP), Key(vkMod, KEYEVENTF_KEYUP) };
        return SendInput((uint)seq.Length, seq, Marshal.SizeOf<INPUT>()) == (uint)seq.Length;
    }

    static T RetryClipboard<T>(Func<T> action) {
        for (int i = 0; ; i++) {
            try { return RunSta(action); }
            catch (COMException ex) when (ex.ErrorCode == CLIPBRD_E_CANT_OPEN && i < 3) { Thread.Sleep(20); }
        }
    }

    static T RunSta<T>(Func<T> action) {
        var d = Application.Current?.Dispatcher;
        if (d != null && !d.HasShutdownStarted && !d.HasShutdownFinished) return d.CheckAccess() ? action() : d.Invoke(action);
        T result = default!; Exception? err = null;
        var t = new Thread(() => { try { result = action(); } catch (Exception ex) { err = ex; } });
        t.SetApartmentState(ApartmentState.STA); t.Start(); t.Join(2000);
        if (err != null) throw err;
        return result;
    }

    internal virtual bool HasRichChip(IUIAutomationElement el, string raw) {
        if (raw.Contains('\uFFFC')) return true;
        try {
            var walker = NativeBox.Automation.RawViewWalker;
            var stack = new Stack<IUIAutomationElement>();
            var first = walker.GetFirstChildElement(el);
            if (first != null) stack.Push(first);
            int visited = 0;
            while (stack.Count > 0 && visited++ < 32) {
                var child = stack.Pop();
                if (child.CurrentControlType is not (50020 or 50026 or 50025 or 50033)) return true;
                var cls = (child.CurrentClassName ?? "").ToLowerInvariant();
                if (cls.Contains("chip") || cls.Contains("mention") || cls.Contains("command") || cls.Contains("pill") || cls.Contains("badge")) return true;
                var next = walker.GetNextSiblingElement(child); if (next != null) stack.Push(next);
                var sub = walker.GetFirstChildElement(child); if (sub != null) stack.Push(sub);
            }
            if (stack.Count > 0) return true;
        } catch { return true; }
        return false;
    }

    internal virtual IntPtr Foreground() => NativeBox.GetForegroundWindow();
    internal virtual Anchor? Resolve(Anchor source, bool focused, out IUIAutomationElement? el) =>
        NativeBox.Resolve(source.Window, true, true, focused, source, out el);

    bool Here(Anchor source, IntPtr panel, bool focused = false) {
        var window = Foreground();
        if (window == source.Window) return true;
        if (!focused && panel != IntPtr.Zero) {
            if (window == panel) return true;
            GetWindowThreadProcessId(window, out uint pid);
            if (pid != 0 && pid == (uint)Environment.ProcessId) return true;
            if (GetAncestor(window, 3) == panel) return true;
        }
        return false;
    }

    internal sealed record Snapshot(Anchor Box, IUIAutomationElement Element, IUIAutomationValuePattern Value, string Raw, bool Rich);

    Snapshot? Read(Anchor source, IntPtr panel, bool focused = false) {
        if (source.Text == null || string.IsNullOrWhiteSpace(source.Page) || !Here(source, panel, focused)) return null;
        var box = Resolve(source, focused, out var el);
        if (!DraftEdit.SameEditor(source, box) || el == null ||
            el.GetCurrentPattern(10002) is not IUIAutomationValuePattern value || value.CurrentIsReadOnly != 0) return null;
        bool rich = HasRichChip(el, box!.Text!);
        string? raw = value.CurrentValue;
        if (raw == null || !Here(source, panel, focused) || (focused && el.CurrentHasKeyboardFocus == 0) ||
            NativeBox.ValueTailOf(raw) != box.ValueTail && box.ValueTail != null) return null;
        if (!rich && NativeBox.CleanComposerText(raw) != box.Text) return null;
        return new(box, el, value, raw, rich);
    }

    Snapshot? Original(Anchor source, IntPtr panel, Snapshot? before = null, bool focused = false) {
        var snap = Read(source, panel, focused);
        if (snap == null || !DraftEdit.Unchanged(source, snap.Box) ||
            before != null && (snap.Rich != before.Rich || !DraftEdit.Same(snap.Raw, before.Raw))) return null;
        return snap;
    }

    internal sealed record Change(Anchor Next, string Before, string After, bool ViaPaste, bool Rich, string OriginalText);

    internal static bool WriteClipboardForPaste(
        Func<bool> writeAction,
        Action? onInternalWrite,
        Func<uint> getSequence,
        CancellationToken token,
        out uint seq)
    {
        seq = 0;
        if (token.IsCancellationRequested || !writeAction()) return false;
        onInternalWrite?.Invoke();
        seq = getSequence();
        return true;
    }

    Change? Verify(Snapshot before, IntPtr panel, string expected, string display, bool paste,
                   CancellationToken token, out bool ignored, string? addedText = null) {
        int unchanged = 0;
        Snapshot? last = null;
        string? addedCanon = string.IsNullOrEmpty(addedText) ? null : DraftEdit.Canonical(addedText);
        bool proved = EditProof.Confirm(before.Raw, expected, () => {
            var snap = Read(before.Box, panel);
            if (snap == null) return null;
            if (snap.Rich != before.Rich) throw new InvalidOperationException();
            if (DraftEdit.Same(snap.Raw, before.Raw) && DraftEdit.Unchanged(before.Box, snap.Box)) {
                unchanged++; return before.Raw;
            }
            if (DraftEdit.Same(snap.Raw, expected) && snap.Box.Text == display) {
                last = snap;
                return snap.Raw;
            }
            if (addedCanon != null && !DraftEdit.Same(snap.Raw, before.Raw) &&
                DraftEdit.Canonical(snap.Raw).Contains(addedCanon, StringComparison.Ordinal)) {
                last = snap;
                return expected;
            }
            throw new InvalidOperationException();
        }, token);
        ignored = !proved && unchanged == 8 && !token.IsCancellationRequested;
        return proved && last != null && !token.IsCancellationRequested
            ? new Change(last.Box, before.Raw, last.Raw, paste, before.Rich, before.Box.Text!) : null;
    }

    internal static bool AtEnd(IUIAutomationElement element) {
        try {
            if (element.GetCurrentPattern(10014) is not IUIAutomationTextPattern pattern) return false;
            var selection = pattern.GetSelection();
            if (selection == null || selection.Length != 1) return false;
            var caret = selection.GetElement(0);
            const TextPatternRangeEndpoint start = TextPatternRangeEndpoint.TextPatternRangeEndpoint_Start;
            const TextPatternRangeEndpoint end = TextPatternRangeEndpoint.TextPatternRangeEndpoint_End;
            if (caret.CompareEndpoints(start, caret, end) != 0) return false;
            if (caret.CompareEndpoints(end, pattern.DocumentRange, end) >= 0) return true;
            var after = caret.Clone();
            after.MoveEndpointByRange(end, pattern.DocumentRange, end);
            var tail = after.GetText(16) ?? "";
            return string.IsNullOrEmpty(tail.Trim('\r', '\n', '\t', ' ', '\u200b', '\uFEFF'));
        } catch { return false; }
    }

    static bool SendUnicodeText(IntPtr targetWindow, string text, CancellationToken token) {
        if (NativeBox.IsImeComposing(targetWindow)) return false;
        string norm = text.Replace("\r\n", "\n").Replace('\r', '\n');
        var batch = new List<INPUT>(128);
        INPUT Key(ushort vk, ushort scan, uint flags) =>
            new() { type = INPUT_KEYBOARD, u = new() { ki = new() { wVk = vk, wScan = scan, dwFlags = flags } } };

        bool Flush() {
            if (batch.Count == 0) return true;
            if (token.IsCancellationRequested || NativeBox.GetForegroundWindow() != targetWindow || HasConflictingModifier() || NativeBox.IsImeComposing(targetWindow))
                return false;
            var arr = batch.ToArray();
            batch.Clear();
            return SendInput((uint)arr.Length, arr, Marshal.SizeOf<INPUT>()) == (uint)arr.Length;
        }

        int charsInBatch = 0;
        for (int i = 0; i < norm.Length; i++) {
            char ch = norm[i];
            if (ch == '\n') {
                // Use Shift+Enter for newline — never emit bare Enter.
                batch.Add(Key(VK_SHIFT, 0, 0));
                batch.Add(Key(VK_RETURN, 0, 0));
                batch.Add(Key(VK_RETURN, 0, KEYEVENTF_KEYUP));
                batch.Add(Key(VK_SHIFT, 0, KEYEVENTF_KEYUP));
            } else {
                batch.Add(Key(0, ch, KEYEVENTF_UNICODE));
                batch.Add(Key(0, ch, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP));
            }
            if (++charsInBatch >= 64) {
                if (!Flush()) return false;
                charsInBatch = 0;
                if (token.WaitHandle.WaitOne(12)) return false;
            }
        }
        return Flush();
    }

    internal virtual bool ApplyViaUnicodeInput(Snapshot before, IntPtr panel, string text, CancellationToken token, Action requested, Action verify, Action<string>? onReason = null) {
        if (NativeBox.IsImeComposing(before.Box.Window)) {
            onReason?.Invoke("正在输入拼音/选字，请确认上屏后重试");
            return false;
        }
        if (!FocusForPaste(before, panel, token)) {
            onReason?.Invoke("无法把焦点切回原输入框");
            return false;
        }
        if (!string.IsNullOrEmpty(before.Raw)) {
            SendChord(before.Box.Window, VK_CONTROL, VK_END, true);
            if (token.WaitHandle.WaitOne(25)) {
                onReason?.Invoke("已取消写入");
                return false;
            }
        }
        if (Original(before.Box, panel, before, false) == null) {
            onReason?.Invoke("写入前原稿已变化");
            return false;
        }
        requested();
        bool sent = SendUnicodeText(before.Box.Window, text, token);
        if (!sent) {
            onReason?.Invoke("系统按键注入未完成，已放弃继续写入");
            return false;
        }
        verify();
        return true;
    }

    internal virtual bool FocusForPaste(Snapshot before, IntPtr panel, CancellationToken token) {
        if (!Here(before.Box, panel) || NativeBox.IsImeComposing(before.Box.Window)) return false;
        NativeBox.SetForegroundWindow(before.Box.Window);
        try { before.Element.SetFocus(); } catch { }
        for (int i = 0; i < 4; i++) {
            if (token.WaitHandle.WaitOne(35)) return false;
            if (NativeBox.IsImeComposing(before.Box.Window)) return false;
            if (Original(before.Box, IntPtr.Zero, before, true) != null) return true;
        }
        // In multi-composer windows (e.g. main chat + split subagent), never fall back to sending Ctrl+V
        // without confirmed keyboard focus on the target composer, preventing accidental paste into the wrong pane.
        bool multiComposer = NativeBox.TryFindComposerRects(before.Box.Window, out var allRects) && allRects.Count > 1;
        if (multiComposer) return false;
        return Foreground() == before.Box.Window && !NativeBox.IsImeComposing(before.Box.Window) && Original(before.Box, IntPtr.Zero, before, false) != null;
    }

    internal virtual bool ApplyViaPaste(Snapshot before, IntPtr panel, string text, CancellationToken token, Action requested, Action verify, Action<string>? onReason = null) {
        if (NativeBox.IsImeComposing(before.Box.Window)) {
            onReason?.Invoke("正在输入拼音/选字，请确认上屏后重试");
            return false;
        }
        uint seq = 0;
        if (!FocusForPaste(before, panel, token)) {
            onReason?.Invoke("无法把焦点切回原输入框");
            return false;
        }
        if (!string.IsNullOrEmpty(before.Raw)) {
            SendChord(before.Box.Window, VK_CONTROL, VK_END, true);
            if (token.WaitHandle.WaitOne(25)) {
                onReason?.Invoke("已取消写入");
                return false;
            }
        }
        if (Original(before.Box, panel, before, false) == null) {
            onReason?.Invoke("写入前原稿已变化");
            return false;
        }
        bool safe = RetryClipboard(() => WriteClipboardForPaste(
            () => { Clipboard.SetText(text); return true; },
            OnInternalClipboardWrite,
            GetClipboardSequenceNumber,
            token,
            out seq));
        if (!safe) {
            onReason?.Invoke("剪贴板正被占用或已变化，暂未写入");
            return false;
        }
        if (token.IsCancellationRequested || Original(before.Box, panel, before, false) == null ||
            GetClipboardSequenceNumber() != seq) {
            onReason?.Invoke("原稿状态已变化，已放弃写入");
            return false;
        }
        requested();
        bool dispatched = SendChord(before.Box.Window, VK_CONTROL, VK_V);
        if (dispatched) verify();
        return dispatched;
    }

    internal virtual bool UndoViaPaste(Snapshot before, IntPtr panel, CancellationToken token, Action requested) {
        if (!FocusForPaste(before, panel, token) || token.IsCancellationRequested) return false;
        requested();
        return !token.IsCancellationRequested && SendChord(before.Box.Window, VK_CONTROL, VK_Z);
    }

    internal Change? Apply(Anchor source, IntPtr panel, string extra, Change? undo, CancellationToken token,
                           string mode = "append", Action<BridgeStep>? onStep = null, Action<string>? onReason = null) {
        bool requested = false;
        bool isReplace = undo == null && string.Equals(mode, "replace", StringComparison.OrdinalIgnoreCase);
        bool isInline = undo == null && string.Equals(mode, "inline", StringComparison.OrdinalIgnoreCase);
        void Request() { if (!requested) onStep?.Invoke(BridgeStep.写入已请求); requested = true; }
        Change? Fail(string reason = "原稿状态已变化或未确认写入") {
            onReason?.Invoke(reason);
            onStep?.Invoke(requested ? BridgeStep.写后未确认 : BridgeStep.原稿校验未过);
            return null;
        }
        try {
            var first = Original(source, panel);
            if (first == null || token.IsCancellationRequested) return Fail("目标编辑器或原稿已变化");
            string raw = first.Raw;
            if (undo == null) {
                if (string.IsNullOrWhiteSpace(extra) || extra.Contains('\0')) return Fail("建议内容为空");
                if (!isReplace && (DraftEdit.Canonical(raw).Contains(DraftEdit.Canonical(extra), StringComparison.Ordinal) ||
                                   DraftEdit.Canonical(source.Text!).Contains(DraftEdit.Canonical(extra), StringComparison.Ordinal)))
                    return Fail("原稿已包含该内容");
            } else if (!DraftEdit.Unchanged(undo.Next, source) || undo.Rich != first.Rich ||
                       !DraftEdit.Same(raw, undo.After) || !undo.ViaPaste && first.Rich) {
                return Fail("原稿已被继续编辑，保留当前内容");
            }
            if (isReplace && first.Rich)
                return Fail("当前富文本编辑器仅支持末尾追加以保留命令标签");
            var snap = first;
            if (token.IsCancellationRequested) return Fail("已取消写入");
            string expected = undo?.Before ?? (isReplace ? SlashCommand.Preserve(raw, extra) : isInline ? DraftEdit.Inline(raw, extra) : DraftEdit.Add(raw, extra));
            string display = undo?.OriginalText ?? NativeBox.CleanComposerText(expected);
            if (undo?.ViaPaste == true) {
                if (NativeBox.IsImeComposing(snap.Box.Window)) return Fail("正在输入拼音/选字，请确认上屏后重试撤回");
                if (!UndoViaPaste(snap, panel, token, Request)) return Fail("未能执行撤回");
                return Verify(snap, panel, expected, display, true, token, out _) ?? Fail("撤回后未确认一致");
            }
            bool ignored = false;
            bool skipSetValue = snap.Rich || source.Platform is "AGY" or "Codex";
            if (!skipSetValue) {
                Request();
                snap.Value.SetValue(expected);
                var result = Verify(snap, panel, expected, display, false, token, out ignored, addedText: extra);
                if (result != null) return result;
            }
            if (isReplace || undo != null || !(skipSetValue || ignored) || !expected.StartsWith(raw, StringComparison.Ordinal) ||
                token.IsCancellationRequested) return Fail();
            string paste = expected[raw.Length..];
            if (snap.Rich) display = NativeBox.CleanComposerText(source.Text + NativeBox.ValueTailOf(raw) + paste);
            var fresh = Original(source, panel, snap);
            if (fresh == null) return Fail("写入前原稿已变化");
            Change? verified = null;
            string pasteReason = "";
            // Prefer atomic Ctrl+V clipboard paste (overwrites clipboard directly without restoring) for fast, reliable single-step undo.
            bool pasteDispatched = ApplyViaPaste(fresh, panel, paste, token, Request,
                () => verified = Verify(fresh, panel, expected, display, true, token, out _, addedText: extra),
                r => pasteReason = r);
            if (verified != null) return verified;
            if (token.IsCancellationRequested) return Fail("已取消写入");
            if (pasteDispatched) return Fail(string.IsNullOrEmpty(pasteReason) ? "写后校验未确认一致" : pasteReason);
            var retrySnap = Original(source, panel, fresh);
            if (retrySnap == null) return Fail(string.IsNullOrEmpty(pasteReason) ? "原稿状态已变化或未确认写入" : pasteReason);
            string inputReason = "";
            if (!ApplyViaUnicodeInput(retrySnap, panel, paste, token, Request,
                () => verified = Verify(retrySnap, panel, expected, display, true, token, out _, addedText: extra),
                r => inputReason = r))
                return Fail(string.IsNullOrEmpty(inputReason) ? (string.IsNullOrEmpty(pasteReason) ? "原稿状态已变化或未确认写入" : pasteReason) : inputReason);
            return verified ?? Fail("写后校验未确认一致");
        } catch { return Fail(); }
    }
}
