#nullable enable

using System;
using System.Threading;

namespace SecondLook;

internal enum ProofStatus
{
    Confirmed,
    NotApplied,
    ChangedUnexpectedly,
    TimedOut,
    Cancelled
}

internal readonly record struct ProofResult(
    ProofStatus Status,
    bool SawExpectedOnce,
    int Attempts,
    int UnchangedCount);

internal static class EditProof
{
    private const int MaxAttempts = 8;
    private const int IntervalMs = 40;
    private const int RequiredConsecutiveMatches = 2;

    internal static bool Confirm(
        string before,
        string expected,
        Func<string?> sample,
        CancellationToken token,
        Action<int>? delay = null)
    {
        return ConfirmDetailed(before, expected, sample, token, intervalsMs: null, requiredConsecutiveMatches: RequiredConsecutiveMatches, delay: delay).Status == ProofStatus.Confirmed;
    }

    internal static ProofResult ConfirmDetailed(
        string before,
        string expected,
        Func<string?> sample,
        CancellationToken token,
        int[]? intervalsMs = null,
        int requiredConsecutiveMatches = RequiredConsecutiveMatches,
        Action<int>? delay = null)
    {
        if (before is null || expected is null || sample is null)
            return new ProofResult(ProofStatus.ChangedUnexpectedly, false, 0, 0);

        if (token.IsCancellationRequested)
            return new ProofResult(ProofStatus.Cancelled, false, 0, 0);

        if (NormalizedEquals(before.AsSpan(), expected.AsSpan()))
            return new ProofResult(ProofStatus.NotApplied, false, 0, 0);

        int reqMatches = Math.Max(1, requiredConsecutiveMatches);
        int maxAttempts = intervalsMs != null && intervalsMs.Length > 0 ? intervalsMs.Length + 1 : MaxAttempts;
        int consecutiveExpected = 0;
        int unchangedCount = 0;
        int attempts = 0;
        bool sawExpectedOnce = false;

        try
        {
            for (int attempt = 0; attempt < maxAttempts; attempt++)
            {
                if (token.IsCancellationRequested)
                    return new ProofResult(ProofStatus.Cancelled, sawExpectedOnce, attempts, unchangedCount);

                attempts++;
                string? observed = sample();

                if (token.IsCancellationRequested)
                    return new ProofResult(ProofStatus.Cancelled, sawExpectedOnce, attempts, unchangedCount);

                if (observed is null)
                {
                    consecutiveExpected = 0;
                }
                else if (NormalizedEquals(observed.AsSpan(), expected.AsSpan()))
                {
                    sawExpectedOnce = true;
                    consecutiveExpected++;
                    if (consecutiveExpected >= reqMatches)
                        return new ProofResult(ProofStatus.Confirmed, true, attempts, unchangedCount);
                }
                else if (NormalizedEquals(observed.AsSpan(), before.AsSpan()))
                {
                    unchangedCount++;
                    consecutiveExpected = 0;
                }
                else
                {
                    return new ProofResult(ProofStatus.ChangedUnexpectedly, sawExpectedOnce, attempts, unchangedCount);
                }

                if (attempt + 1 < maxAttempts)
                {
                    int waitMs = intervalsMs != null && attempt < intervalsMs.Length ? Math.Max(0, intervalsMs[attempt]) : IntervalMs;
                    if (!WaitInterval(token, waitMs, delay))
                        return new ProofResult(ProofStatus.Cancelled, sawExpectedOnce, attempts, unchangedCount);
                }
            }
        }
        catch (Exception)
        {
            return new ProofResult(ProofStatus.ChangedUnexpectedly, sawExpectedOnce, attempts, unchangedCount);
        }

        if (unchangedCount == maxAttempts && !sawExpectedOnce)
            return new ProofResult(ProofStatus.NotApplied, false, attempts, unchangedCount);

        return new ProofResult(ProofStatus.TimedOut, sawExpectedOnce, attempts, unchangedCount);
    }

    private static bool WaitInterval(CancellationToken token, int intervalMs, Action<int>? delay)
    {
        if (token.IsCancellationRequested)
            return false;

        if (delay is not null)
        {
            delay(intervalMs);
            return !token.IsCancellationRequested;
        }

        if (intervalMs <= 0)
            return !token.IsCancellationRequested;

        if (!token.CanBeCanceled)
        {
            Thread.Sleep(intervalMs);
            return true;
        }

        return !token.WaitHandle.WaitOne(intervalMs) && !token.IsCancellationRequested;
    }

    internal static bool NormalizedEquals(ReadOnlySpan<char> left, ReadOnlySpan<char> right)
    {
        left = TrimTrailingInvisible(left);
        right = TrimTrailingInvisible(right);
        int i = 0;
        int j = 0;

        while (i < left.Length && j < right.Length)
        {
            char lc = left[i];
            if (lc == '\r' && i + 1 < left.Length && left[i + 1] == '\n')
            {
                lc = '\n';
                i += 2;
            }
            else
            {
                i++;
            }

            char rc = right[j];
            if (rc == '\r' && j + 1 < right.Length && right[j + 1] == '\n')
            {
                rc = '\n';
                j += 2;
            }
            else
            {
                j++;
            }

            if (lc != rc)
                return false;
        }

        return i == left.Length && j == right.Length;
    }

    private static ReadOnlySpan<char> TrimTrailingInvisible(ReadOnlySpan<char> span)
    {
        while (span.Length > 0 && (span[^1] == '\u200b' || span[^1] == '\uFEFF'))
            span = span[..^1];
        return span;
    }
}
