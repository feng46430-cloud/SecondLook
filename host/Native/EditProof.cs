#nullable enable

using System;
using System.Threading;

namespace SecondLook;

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
        if (before is null || expected is null || sample is null)
        {
            return false;
        }

        if (token.IsCancellationRequested)
        {
            return false;
        }

        if (NormalizedEquals(before.AsSpan(), expected.AsSpan()))
        {
            return false;
        }

        int consecutiveExpected = 0;

        try
        {
            for (int attempt = 0; attempt < MaxAttempts; attempt++)
            {
                if (token.IsCancellationRequested)
                {
                    return false;
                }

                string? observed = sample();

                if (token.IsCancellationRequested)
                {
                    return false;
                }

                if (observed is null)
                {
                    consecutiveExpected = 0;
                }
                else if (NormalizedEquals(observed.AsSpan(), expected.AsSpan()))
                {
                    consecutiveExpected++;
                    if (consecutiveExpected >= RequiredConsecutiveMatches)
                    {
                        return true;
                    }
                }
                else if (NormalizedEquals(observed.AsSpan(), before.AsSpan()))
                {
                    consecutiveExpected = 0;
                }
                else
                {
                    return false;
                }

                if (attempt + 1 < MaxAttempts && !WaitInterval(token, delay))
                {
                    return false;
                }
            }
        }
        catch (Exception)
        {
            return false;
        }

        return false;
    }

    private static bool WaitInterval(CancellationToken token, Action<int>? delay)
    {
        if (token.IsCancellationRequested)
        {
            return false;
        }

        if (delay is not null)
        {
            delay(IntervalMs);
            return !token.IsCancellationRequested;
        }

        if (!token.CanBeCanceled)
        {
            Thread.Sleep(IntervalMs);
            return true;
        }

        return !token.WaitHandle.WaitOne(IntervalMs) && !token.IsCancellationRequested;
    }

    private static bool NormalizedEquals(ReadOnlySpan<char> left, ReadOnlySpan<char> right)
    {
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
            {
                return false;
            }
        }

        return i == left.Length && j == right.Length;
    }
}
