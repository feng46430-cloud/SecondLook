using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows;
using Interop.UIAutomationClient;

namespace SecondLook;

internal enum BridgeStep { 原稿校验未过, 写入已请求, 写后未确认 }

internal readonly record struct VerifyDiag(
    bool PasteDispatched,
    bool WriteRequested,
    string NullReason,
    int NullCount,
    string LastValState,
    string LastDocState,
    int LastValLen,
    int LastDocLen,
    int LastValNl,
    int LastDocNl,
    int BeforeLen,
    int BeforeNl,
    int ExpectedLen,
    int ExpectedNl,
    int FirstDiffIdx,
    string ValDiffKind,
    string DocDiffKind)
{
    internal static VerifyDiag Empty => new(false, false, "none", 0, "none", "none", -1, -1, -1, -1, -1, -1, -1, -1, -1, "none", "none");
}

internal class DraftBridge
{
    const ushort VK_CONTROL = 0x11, VK_SHIFT = 0x10, VK_MENU = 0x12, VK_LWIN = 0x5B, VK_RWIN = 0x5C, VK_END = 0x23, VK_RETURN = 0x0D, VK_V = 0x56, VK_Z = 0x5A;
    const uint INPUT_KEYBOARD = 1, KEYEVENTF_EXTENDEDKEY = 0x0001, KEYEVENTF_KEYUP = 0x0002, KEYEVENTF_UNICODE = 0x0004;
    const int CLIPBRD_E_CANT_OPEN = unchecked((int)0x800401D0);
    private static readonly int[] PasteVerifyIntervalsMs = [12, 18, 25, 35, 50, 70, 90];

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
    internal ProofResult LastProofResult { get; private set; }
    internal int LastResolveCount { get; private set; }
    internal VerifyDiag LastVerifyDiag { get; private set; } = VerifyDiag.Empty;

    private string _verifyBeforeRaw = "";
    private string _verifyExpectedRaw = "";
    private string _verifyBeforeDisplay = "";
    private string _verifyExpectedDisplay = "";
    private int _verifyNullCount;
    private string _verifyNullReason = "none";
    private string _verifyLastValState = "none";
    private string _verifyLastDocState = "none";
    private int _verifyLastValLen = -1;
    private int _verifyLastDocLen = -1;
    private int _verifyLastValNl = -1;
    private int _verifyLastDocNl = -1;
    private int _verifyFirstDiffIdx = -1;
    private string _verifyValDiffKind = "none";
    private string _verifyDocDiffKind = "none";

    private static int CountChar(string s, char ch)
    {
        int n = 0;
        for (int i = 0; i < s.Length; i++)
            if (s[i] == ch) n++;
        return n;
    }

    private static string CharKind(string s, int idx)
    {
        if (idx < 0 || idx >= s.Length) return "eof";
        return s[idx] switch
        {
            '\r' => "cr",
            '\n' => "lf",
            ' ' => "space",
            '\t' => "tab",
            '\u00A0' => "nbsp",
            '\u200B' => "zwsp",
            '\uFEFF' => "bom",
            '\uFFFC' => "obj",
            _ => "text",
        };
    }

    private static (int Idx, string ValKind, string DocKind) FindFirstDiff(string cleanVal, string cleanDoc)
    {
        int max = Math.Min(cleanVal.Length, cleanDoc.Length);
        for (int i = 0; i < max; i++)
        {
            if (cleanVal[i] != cleanDoc[i])
                return (i, CharKind(cleanVal, i), CharKind(cleanDoc, i));
        }
        if (cleanVal.Length != cleanDoc.Length)
            return (max, CharKind(cleanVal, max), CharKind(cleanDoc, max));
        return (-1, "none", "none");
    }

    internal static (string State, int Len, int Nl) ClassifyRead(string? raw, string before, string expected)
    {
        if (raw == null) return ("null", -1, -1);
        string clean = NativeBox.CleanComposerText(raw);
        string cleanBefore = NativeBox.CleanComposerText(before);
        string cleanExpected = NativeBox.CleanComposerText(expected);
        int nl = CountChar(clean, '\n');
        string state;
        if (EditProof.NormalizedEquals(clean.AsSpan(), cleanExpected.AsSpan()))
            state = "expected";
        else if (EditProof.NormalizedEquals(clean.AsSpan(), cleanBefore.AsSpan()))
            state = "before";
        else if (string.Equals(clean.Replace("\n", ""), cleanExpected.Replace("\n", ""), StringComparison.Ordinal))
            state = "expected_nl_diff";
        else
            state = "other";
        return (state, clean.Length, nl);
    }

    private static bool UseDisplayAsRaw(string platform, bool rich) => !rich && platform is "AGY" or "Codex";

    protected void RecordVerifyRead(string? nullReason, string? valRaw, string? docText)
    {
        bool shouldUpdateSnapshot = nullReason != null || _verifyNullCount == 0;
        if (nullReason != null)
        {
            _verifyNullCount++;
            _verifyNullReason = nullReason;
        }
        if (!shouldUpdateSnapshot) return;
        var vc = ClassifyRead(valRaw, _verifyBeforeRaw, _verifyExpectedRaw);
        var dc = ClassifyRead(docText, _verifyBeforeDisplay, _verifyExpectedDisplay);
        _verifyLastValState = vc.State;
        _verifyLastDocState = dc.State;
        _verifyLastValLen = vc.Len;
        _verifyLastDocLen = dc.Len;
        _verifyLastValNl = vc.Nl;
        _verifyLastDocNl = dc.Nl;
        if (nullReason == "val_doc_mismatch" && valRaw != null && docText != null)
        {
            var diff = FindFirstDiff(NativeBox.CleanComposerText(valRaw), NativeBox.CleanComposerText(docText));
            _verifyFirstDiffIdx = diff.Idx;
            _verifyValDiffKind = diff.ValKind;
            _verifyDocDiffKind = diff.DocKind;
        }
    }

    static bool HasConflictingModifier() =>
        (GetAsyncKeyState(VK_SHIFT) & 0x8000) != 0 ||
        (GetAsyncKeyState(VK_MENU) & 0x8000) != 0 ||
        (GetAsyncKeyState(VK_LWIN) & 0x8000) != 0 ||
        (GetAsyncKeyState(VK_RWIN) & 0x8000) != 0;

    static bool SendChordNative(IntPtr targetWindow, ushort vkMod, ushort vkKey, bool extended = false) {
        if (NativeBox.GetForegroundWindow() != targetWindow || HasConflictingModifier() || NativeBox.IsImeComposing(targetWindow)) return false;
        uint ext = extended ? KEYEVENTF_EXTENDEDKEY : 0;
        INPUT Key(ushort vk, uint flags) => new() { type = INPUT_KEYBOARD, u = new() { ki = new() { wVk = vk, dwFlags = flags } } };
        var seq = new[] { Key(vkMod, 0), Key(vkKey, ext), Key(vkKey, ext | KEYEVENTF_KEYUP), Key(vkMod, KEYEVENTF_KEYUP) };
        return SendInput((uint)seq.Length, seq, Marshal.SizeOf<INPUT>()) == (uint)seq.Length;
    }

    static T RetryClipboard<T>(Func<T> action) {
        for (int i = 0; ; i++) {
            try { return RunSta(action); }
            catch (COMException ex) when (ex.ErrorCode == CLIPBRD_E_CANT_OPEN && i < 3) { Thread.Sleep(15); }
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
    internal virtual bool IsImeComposing(IntPtr hwnd) => NativeBox.IsImeComposing(hwnd);
    internal virtual bool SetForeground(IntPtr hwnd) => NativeBox.SetForegroundWindow(hwnd);
    internal virtual bool TryFocusElement(IUIAutomationElement el) {
        try { el.SetFocus(); return true; } catch { return false; }
    }
    internal virtual bool HasKeyboardFocus(IUIAutomationElement el) {
        try { return el.CurrentHasKeyboardFocus != 0; } catch { return false; }
    }
    internal virtual bool CheckMultiComposer(IntPtr hwnd) =>
        NativeBox.TryFindComposerRects(hwnd, out var allRects) && allRects.Count > 1;
    internal virtual bool SendChord(IntPtr targetWindow, ushort vkMod, ushort vkKey, bool extended = false) =>
        SendChordNative(targetWindow, vkMod, vkKey, extended);
    internal virtual bool SendUnicodePayload(IntPtr targetWindow, string text, CancellationToken token) =>
        SendUnicodeText(targetWindow, text, token);
    internal virtual void SetValueDirect(Snapshot snap, string value) => snap.Value.SetValue(value);

    internal virtual uint ClipboardSeq() => GetClipboardSequenceNumber();

    // Per CONTRACT.md option A: atomic Ctrl+V directly overwrites clipboard with adopted plain text;
    // never read, back up, or restore previous clipboard contents.
    internal virtual bool WriteClipboardText(string text, CancellationToken token, out uint seq) {
        seq = 0;
        try {
            uint localSeq = 0;
            bool ok = RetryClipboard(() => WriteClipboardForPaste(
                () => { Clipboard.SetText(text); return true; },
                OnInternalClipboardWrite,
                ClipboardSeq,
                token,
                out localSeq));
            seq = localSeq;
            return ok;
        } catch {
            seq = 0;
            return false;
        }
    }

    internal virtual Anchor? Resolve(Anchor source, bool focused, out IUIAutomationElement? el) {
        LastResolveCount++;
        return NativeBox.Resolve(source.Window, true, true, focused, source, out el);
    }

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

    internal virtual Snapshot? Read(Anchor source, IntPtr panel, bool focused = false) {
        if (source.Text == null || string.IsNullOrWhiteSpace(source.Page) || !Here(source, panel, focused)) return null;
        var box = Resolve(source, focused, out var el);
        if (!DraftEdit.SameEditor(source, box) || el == null ||
            el.GetCurrentPattern(10002) is not IUIAutomationValuePattern value || value.CurrentIsReadOnly != 0) return null;
        bool rich = HasRichChip(el, box!.Text!);
        if (!NativeBox.TryReadElementDirect(el, source.Platform, out var valRaw, out _, out var displayText, out var valTail, requireReady: false)
            || valRaw == null || displayText == null) return null;
        if (!Here(source, panel, focused) || (focused && !HasKeyboardFocus(el)) ||
            valTail != box.ValueTail && box.ValueTail != null) return null;
        if (UseDisplayAsRaw(source.Platform, rich)) {
            if (!string.Equals(displayText, box.Text, StringComparison.Ordinal)) return null;
            return new(box, el, value, displayText, rich);
        }
        if (!rich && NativeBox.CleanComposerText(valRaw) != box.Text) return null;
        return new(box, el, value, valRaw, rich);
    }

    internal virtual Snapshot? ReadFast(Snapshot basis, IntPtr panel, bool focused = false, bool forVerify = false) {
        if (basis.Box.Text == null || string.IsNullOrWhiteSpace(basis.Box.Page) || !Here(basis.Box, panel, focused)) {
            if (forVerify) RecordVerifyRead("not_here", null, null);
            return null;
        }
        if (focused && !HasKeyboardFocus(basis.Element)) {
            if (forVerify) RecordVerifyRead("lost_focus", null, null);
            return null;
        }
        if (!NativeBox.TryReadElementDirect(basis.Element, basis.Box.Platform, out var valRaw, out var docText, out var displayText, out var valTail)
            || valRaw == null || displayText == null) {
            if (forVerify) RecordVerifyRead("direct_fail", valRaw, docText);
            return Read(basis.Box, panel, focused);
        }
        if (!Here(basis.Box, panel, focused) || (focused && !HasKeyboardFocus(basis.Element))) {
            if (forVerify) RecordVerifyRead("not_here", valRaw, docText);
            return null;
        }
        bool useDisplayAsRaw = UseDisplayAsRaw(basis.Box.Platform, basis.Rich);
        if (!useDisplayAsRaw) {
            if (!forVerify) {
                if (!basis.Rich && NativeBox.CleanComposerText(valRaw) != displayText)
                    return null;
            } else if (!basis.Rich && docText != null) {
                string cleanVal = NativeBox.CleanComposerText(valRaw);
                string cleanDoc = NativeBox.CleanComposerText(docText);
                if (!string.Equals(cleanVal, cleanDoc, StringComparison.Ordinal)) {
                    // Tolerate single-frame async desync between ValuePattern and TextPattern right after Ctrl+V:
                    // return null so EditProof retries after a short adaptive interval instead of falsely failing.
                    RecordVerifyRead("val_doc_mismatch", valRaw, docText);
                    return null;
                }
            }
        }
        if (forVerify) RecordVerifyRead(null, valRaw, docText);
        var nextBox = basis.Box with { Text = displayText, ValueTail = valTail };
        return new Snapshot(nextBox, basis.Element, basis.Value, useDisplayAsRaw ? displayText : valRaw, basis.Rich);
    }

    Snapshot? Original(Anchor source, IntPtr panel, Snapshot? before = null, bool focused = false) {
        var snap = Read(source, panel, focused);
        if (snap == null || !DraftEdit.Unchanged(source, snap.Box) ||
            before != null && (snap.Rich != before.Rich || !DraftEdit.Same(snap.Raw, before.Raw))) return null;
        return snap;
    }

    Snapshot? OriginalFast(Snapshot basis, IntPtr panel, bool focused = false) {
        var snap = ReadFast(basis, panel, focused, forVerify: false);
        if (snap == null || !DraftEdit.Unchanged(basis.Box, snap.Box) ||
            snap.Rich != basis.Rich || !DraftEdit.Same(snap.Raw, basis.Raw)) return null;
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

    internal static bool MatchesStrictExpectedResult(string observedRaw, string expectedRaw, string? observedDisplay, string expectedDisplay)
    {
        if (!EditProof.NormalizedEquals(observedRaw.AsSpan(), expectedRaw.AsSpan()))
            return false;
        if (observedDisplay != null && !EditProof.NormalizedEquals(observedDisplay.AsSpan(), expectedDisplay.AsSpan()))
            return false;
        return true;
    }

    internal static bool MatchesStrictRichInsertion(string beforeRaw, string observedRaw, string extra)
    {
        if (string.IsNullOrEmpty(extra)) return false;
        string canonBefore = DraftEdit.Canonical(beforeRaw).TrimEnd('\u200b', '\uFEFF');
        string canonObs = DraftEdit.Canonical(observedRaw).TrimEnd('\u200b', '\uFEFF');
        string canonExtra = DraftEdit.Canonical(extra);
        if (canonObs.Length <= canonBefore.Length) return false;
        // Original draft prefix MUST remain intact — never confirm if editor replaced/dropped original text.
        if (!canonObs.StartsWith(canonBefore, StringComparison.Ordinal)) return false;
        string tail = canonObs[canonBefore.Length..];
        int first = tail.IndexOf(canonExtra, StringComparison.Ordinal);
        if (first < 0) return false;
        // Reject duplicated insertions or unexpected leftover noise around the inserted suggestion.
        if (tail.IndexOf(canonExtra, first + canonExtra.Length, StringComparison.Ordinal) >= 0) return false;
        string prefixGap = tail[..first];
        string suffixGap = tail[(first + canonExtra.Length)..];
        return string.IsNullOrWhiteSpace(prefixGap) && string.IsNullOrWhiteSpace(suffixGap);
    }

    Change? Verify(Snapshot before, IntPtr panel, string expected, string display, bool paste,
                   CancellationToken token, out bool ignored, string? addedText = null,
                   int[]? intervalsMs = null, bool isUndo = false) {
        Snapshot? last = null;
        string cleanBefore = NativeBox.CleanComposerText(before.Raw);
        string cleanExpected = NativeBox.CleanComposerText(expected);
        _verifyBeforeRaw = before.Raw;
        _verifyExpectedRaw = expected;
        _verifyBeforeDisplay = before.Box.Text ?? "";
        _verifyExpectedDisplay = display;
        _verifyNullCount = 0;
        _verifyNullReason = "none";
        _verifyLastValState = "none";
        _verifyLastDocState = "none";
        _verifyLastValLen = -1;
        _verifyLastDocLen = -1;
        _verifyLastValNl = -1;
        _verifyLastDocNl = -1;
        _verifyFirstDiffIdx = -1;
        _verifyValDiffKind = "none";
        _verifyDocDiffKind = "none";
        try {
            var proof = EditProof.ConfirmDetailed(before.Raw, expected, () => {
                var snap = ReadFast(before, panel, focused: false, forVerify: true);
                if (snap == null) return null;
                if (snap.Rich != before.Rich) throw new InvalidOperationException();
                if (DraftEdit.Same(snap.Raw, before.Raw) && DraftEdit.Unchanged(before.Box, snap.Box))
                    return before.Raw;
                if (MatchesStrictExpectedResult(snap.Raw, expected, snap.Box.Text, display)) {
                    last = snap;
                    return expected;
                }
                if (!isUndo && before.Rich && !string.IsNullOrEmpty(addedText)
                    && MatchesStrictRichInsertion(before.Raw, snap.Raw, addedText)) {
                    last = snap;
                    return expected;
                }
                if (EditProof.NormalizedEquals(snap.Raw.AsSpan(), expected.AsSpan())) {
                    return null;
                }
                // Reject any result where original text disappeared, suggestion was duplicated,
                // or suggestion landed in the wrong position — never fall back to Contains(addedCanon).
                return snap.Raw;
            }, token, intervalsMs: intervalsMs, requiredConsecutiveMatches: 2);
            LastProofResult = proof;
            ignored = proof.Status == ProofStatus.NotApplied;
            return proof.Status == ProofStatus.Confirmed && last != null && !token.IsCancellationRequested
                ? new Change(last.Box, before.Raw, last.Raw, paste, before.Rich, before.Box.Text!) : null;
        } finally {
            LastVerifyDiag = new VerifyDiag(
                paste, false, _verifyNullReason, _verifyNullCount,
                _verifyLastValState, _verifyLastDocState,
                _verifyLastValLen, _verifyLastDocLen,
                _verifyLastValNl, _verifyLastDocNl,
                cleanBefore.Length, CountChar(cleanBefore, '\n'),
                cleanExpected.Length, CountChar(cleanExpected, '\n'),
                _verifyFirstDiffIdx, _verifyValDiffKind, _verifyDocDiffKind);
            _verifyBeforeRaw = "";
            _verifyExpectedRaw = "";
            _verifyBeforeDisplay = "";
            _verifyExpectedDisplay = "";
        }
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
        if (IsImeComposing(before.Box.Window)) {
            onReason?.Invoke("正在输入拼音/选字，请确认上屏后重试");
            return false;
        }
        if (!FocusForPaste(before, panel, token)) {
            onReason?.Invoke("无法把焦点切回原输入框");
            return false;
        }
        if (!string.IsNullOrEmpty(before.Raw)) {
            SendChord(before.Box.Window, VK_CONTROL, VK_END, true);
            if (token.WaitHandle.WaitOne(12)) {
                onReason?.Invoke("已取消写入");
                return false;
            }
        }
        if (OriginalFast(before, panel, false) == null) {
            onReason?.Invoke("写入前原稿已变化");
            return false;
        }
        requested();
        bool sent = SendUnicodePayload(before.Box.Window, text, token);
        if (!sent) {
            onReason?.Invoke("系统按键注入未完成，已放弃继续写入");
            return false;
        }
        verify();
        return true;
    }

    internal virtual bool FocusForPaste(Snapshot before, IntPtr panel, CancellationToken token) {
        if (!Here(before.Box, panel) || IsImeComposing(before.Box.Window)) return false;
        // Zero-wait fast path when target window & composer already hold keyboard focus.
        if (Foreground() == before.Box.Window && HasKeyboardFocus(before.Element) && !IsImeComposing(before.Box.Window)) {
            return OriginalFast(before, IntPtr.Zero, focused: true) != null;
        }
        SetForeground(before.Box.Window);
        TryFocusElement(before.Element);
        for (int i = 0; i < 12; i++) {
            if (token.IsCancellationRequested) return false;
            if (IsImeComposing(before.Box.Window)) return false;
            if (Foreground() == before.Box.Window && HasKeyboardFocus(before.Element))
                return OriginalFast(before, IntPtr.Zero, focused: true) != null;
            if (token.WaitHandle.WaitOne(10)) return false;
        }
        // In multi-composer windows (e.g. main chat + split subagent), never fall back to sending Ctrl+V
        // without confirmed keyboard focus on the target composer, preventing accidental paste into the wrong pane.
        if (CheckMultiComposer(before.Box.Window)) return false;
        return Foreground() == before.Box.Window && !IsImeComposing(before.Box.Window) && OriginalFast(before, IntPtr.Zero, focused: false) != null;
    }

    internal virtual bool ApplyViaPaste(Snapshot before, IntPtr panel, string text, CancellationToken token, Action requested, Action verify, Action<string>? onReason = null) {
        if (IsImeComposing(before.Box.Window)) {
            onReason?.Invoke("正在输入拼音/选字，请确认上屏后重试");
            return false;
        }
        if (!FocusForPaste(before, panel, token)) {
            onReason?.Invoke("无法把焦点切回原输入框");
            return false;
        }
        if (!string.IsNullOrEmpty(before.Raw)) {
            SendChord(before.Box.Window, VK_CONTROL, VK_END, true);
            if (token.WaitHandle.WaitOne(12)) {
                onReason?.Invoke("已取消写入");
                return false;
            }
        }
        if (OriginalFast(before, panel, false) == null) {
            onReason?.Invoke("写入前原稿已变化");
            return false;
        }
        uint seq = 0;
        // Option A (CONTRACT.md): directly overwrite clipboard with adopted plain text; do not read or restore.
        if (!WriteClipboardText(text, token, out seq)) {
            onReason?.Invoke("剪贴板正被占用或已变化，暂未写入");
            return false;
        }
        if (token.IsCancellationRequested || OriginalFast(before, panel, false) == null ||
            ClipboardSeq() != seq) {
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
        LastProofResult = default;
        LastResolveCount = 0;
        LastVerifyDiag = VerifyDiag.Empty;
        bool requested = false;
        bool pasteDispatched = false;
        bool isReplace = undo == null && string.Equals(mode, "replace", StringComparison.OrdinalIgnoreCase);
        bool isInline = undo == null && string.Equals(mode, "inline", StringComparison.OrdinalIgnoreCase);
        void Request() { if (!requested) onStep?.Invoke(BridgeStep.写入已请求); requested = true; }
        Change? Fail(string reason = "原稿状态已变化或未确认写入") {
            LastVerifyDiag = LastVerifyDiag with { PasteDispatched = pasteDispatched, WriteRequested = requested };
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
                if (IsImeComposing(snap.Box.Window)) return Fail("正在输入拼音/选字，请确认上屏后重试撤回");
                if (!UndoViaPaste(snap, panel, token, Request)) return Fail("未能执行撤回");
                return Verify(snap, panel, expected, display, true, token, out _, intervalsMs: PasteVerifyIntervalsMs, isUndo: true) ?? Fail("撤回后未确认一致");
            }
            bool ignored = false;
            bool skipSetValue = snap.Rich || source.Platform is "AGY" or "Codex";
            if (!skipSetValue) {
                Request();
                SetValueDirect(snap, expected);
                var result = Verify(snap, panel, expected, display, false, token, out ignored, addedText: extra, intervalsMs: PasteVerifyIntervalsMs);
                if (result != null) return result;
            }
            if (isReplace || undo != null || !(skipSetValue || ignored) || !expected.StartsWith(raw, StringComparison.Ordinal) ||
                token.IsCancellationRequested) return Fail();
            string paste = expected[raw.Length..];
            if (snap.Rich) display = NativeBox.CleanComposerText(source.Text + NativeBox.ValueTailOf(raw) + paste);
            Change? verified = null;
            string pasteReason = "";
            // Reuse initial snapshot directly without an extra full-tree Resolve.
            pasteDispatched = ApplyViaPaste(snap, panel, paste, token, Request,
                () => verified = Verify(snap, panel, expected, display, true, token, out _, addedText: extra, intervalsMs: PasteVerifyIntervalsMs),
                r => pasteReason = r);
            if (verified != null) {
                LastVerifyDiag = LastVerifyDiag with { PasteDispatched = true, WriteRequested = requested };
                return verified;
            }
            if (token.IsCancellationRequested) return Fail("已取消写入");
            // Safety invariant: once Ctrl+V was dispatched, NEVER blindly resend via Unicode input.
            if (pasteDispatched || requested)
                return Fail(string.IsNullOrEmpty(pasteReason) ? "写后校验未确认一致" : pasteReason);
            if (OriginalFast(snap, panel, false) == null)
                return Fail(string.IsNullOrEmpty(pasteReason) ? "原稿状态已变化或未确认写入" : pasteReason);
            string inputReason = "";
            if (!ApplyViaUnicodeInput(snap, panel, paste, token, Request,
                () => verified = Verify(snap, panel, expected, display, true, token, out _, addedText: extra, intervalsMs: PasteVerifyIntervalsMs),
                r => inputReason = r))
                return Fail(string.IsNullOrEmpty(inputReason) ? (string.IsNullOrEmpty(pasteReason) ? "原稿状态已变化或未确认写入" : pasteReason) : inputReason);
            return verified ?? Fail("写后校验未确认一致");
        } catch { return Fail(); }
    }
}
