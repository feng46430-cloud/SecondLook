using System;
using System.Collections.Generic;
using System.Linq;
using System.Text.RegularExpressions;

namespace SecondLook;

// Preserves leading/trailing slash commands (e.g. /goal, /boost /swarm) without
// misclassifying URLs, file paths (/v2/export), or ordinary prose.
internal static class SlashCommand {
    static readonly Regex LeadingToken = new(@"^(\s*)(/[a-zA-Z][a-zA-Z0-9_-]*)(?=\s|$)", RegexOptions.CultureInvariant);
    static readonly Regex TrailingToken = new(@"(\s+)(/[a-zA-Z][a-zA-Z0-9_-]*)\s*$", RegexOptions.CultureInvariant);
    static readonly Regex ChipName = new(@"^/?([a-zA-Z][a-zA-Z0-9_-]*)$", RegexOptions.CultureInvariant);

    internal static (string Prefix, string Body, string Suffix) Split(string text) {
        if (string.IsNullOrEmpty(text)) return ("", "", "");
        int leadEnd = 0; var rest = text;
        while (true) {
            var m = LeadingToken.Match(rest);
            if (!m.Success) break;
            leadEnd += m.Length; rest = text[leadEnd..];
        }
        string prefix = text[..leadEnd], middle = text[leadEnd..];
        if (string.IsNullOrWhiteSpace(middle)) return (text.TrimEnd(), "", "");
        int trailStart = middle.Length; var tail = middle;
        while (true) {
            var m = TrailingToken.Match(tail);
            if (!m.Success) break;
            trailStart = m.Index; tail = middle[..trailStart];
        }
        return (prefix.TrimEnd(), middle[..trailStart].Trim(), middle[trailStart..].Trim());
    }

    internal static List<string> ExtractTokens(string segment) {
        var list = new List<string>();
        if (string.IsNullOrWhiteSpace(segment)) return list;
        foreach (var raw in segment.Split((char[]?)null, StringSplitOptions.RemoveEmptyEntries)) {
            var m = LeadingToken.Match(raw);
            if (m.Success && m.Length == raw.Length) list.Add(m.Groups[2].Value);
        }
        return list;
    }

    internal static bool IsPureCommand(string text) {
        var trimmed = text.Trim();
        if (trimmed.Length == 0 || (trimmed[0] != '/' && trimmed[0] != '!')) return false;
        if (trimmed[0] == '!') {
            int sp = trimmed.IndexOfAny(new[] { ' ', '\t', '\r', '\n' });
            var body = sp < 0 ? "" : trimmed[(sp + 1)..].Trim();
            return body.Length < 8;
        }
        var parts = Split(trimmed);
        return parts.Prefix.Length > 0 && parts.Body.Length < 8;
    }

    internal static string Preserve(string original, string draft) {
        if (string.IsNullOrWhiteSpace(original) || string.IsNullOrWhiteSpace(draft) || draft == original) return draft;
        var parts = Split(original);
        if (parts.Prefix.Length == 0 && parts.Suffix.Length == 0) return draft;
        var front = ExtractTokens(parts.Prefix);
        var back = ExtractTokens(parts.Suffix);
        int left = 0, right = draft.Length;
        if (front.Count > 0) {
            while (left < right && char.IsWhiteSpace(draft[left])) left++;
            while (front.Count > 0) {
                int i = front.FindIndex(t => MatchesWordAt(draft, left, t) || MatchesWordAt(draft, left, t[1..]));
                if (i < 0) break;
                left += front[i].Length - (draft[left] == '/' ? 0 : 1);
                front.RemoveAt(i);
                while (left < right && char.IsWhiteSpace(draft[left])) left++;
            }
        }
        if (back.Count > 0) {
            while (right > left && char.IsWhiteSpace(draft[right - 1])) right--;
            while (back.Count > 0) {
                var tail = draft[left..right];
                int i = back.FindIndex(t => MatchesWordEnd(tail, t) || MatchesWordEnd(tail, t[1..]));
                if (i < 0) break;
                right -= back[i].Length - (MatchesWordEnd(tail, back[i]) ? 0 : 1);
                back.RemoveAt(i);
                while (right > left && char.IsWhiteSpace(draft[right - 1])) right--;
            }
        }
        int start = parts.Prefix.Length;
        if (start > 0) while (start < original.Length && char.IsWhiteSpace(original[start])) start++;
        int end = parts.Suffix.Length == 0 ? original.Length : original.LastIndexOf(parts.Suffix, StringComparison.Ordinal);
        if (parts.Suffix.Length > 0) while (end > start && char.IsWhiteSpace(original[end - 1])) end--;
        string gap = start == original.Length && !char.IsWhiteSpace(original[^1]) && left < right ? " " : "";
        return original[..start] + gap + draft[left..right] + original[end..];
    }

    internal static string ReconstructChipPrefix(string text, IReadOnlyList<string> chipLabels) {
        if (string.IsNullOrEmpty(text) || chipLabels.Count == 0) return text;
        var explicitSlash = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        var bareNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
        foreach (var raw in chipLabels) {
            var t = raw.Trim();
            var m = ChipName.Match(t);
            if (!m.Success) continue;
            var name = m.Groups[1].Value;
            if (t.StartsWith('/')) explicitSlash.Add(name);
            else bareNames.Add(name);
        }
        var names = explicitSlash.Concat(bareNames).Distinct(StringComparer.OrdinalIgnoreCase).ToArray();
        if (names.Length == 0) return text;
        int pos = 0;
        while (pos < text.Length && char.IsWhiteSpace(text[pos])) pos++;
        var matchedTokens = new List<(int Start, bool HasExplicitSlash, bool AlreadySlashed)>();
        while (pos < text.Length) {
            bool hit = false;
            foreach (var name in names) {
                if (MatchesWordAt(text, pos, "/" + name)) {
                    matchedTokens.Add((pos, explicitSlash.Contains(name), true));
                    pos += name.Length + 1; hit = true;
                } else if (MatchesWordAt(text, pos, name)) {
                    matchedTokens.Add((pos, explicitSlash.Contains(name), false));
                    pos += name.Length; hit = true;
                }
                if (hit) break;
            }
            if (!hit) break;
            while (pos < text.Length && (text[pos] == ' ' || text[pos] == '\t')) pos++;
        }
        if (matchedTokens.Count == 0) return text;
        bool hasExplicitInRun = matchedTokens.Any(m => m.HasExplicitSlash || m.AlreadySlashed);
        bool hasNonProseTail = pos >= text.Length || text[pos] is '\r' or '\n' || text[pos] > 0x7F;
        if (!hasExplicitInRun && !hasNonProseTail) return text;
        var sb = new System.Text.StringBuilder(text.Length + matchedTokens.Count);
        int cursor = 0;
        foreach (var tok in matchedTokens) {
            sb.Append(text, cursor, tok.Start - cursor);
            if (!tok.AlreadySlashed) sb.Append('/');
            cursor = tok.Start;
        }
        sb.Append(text, cursor, text.Length - cursor);
        return sb.ToString();
    }

    static bool IsBoundary(char ch) =>
        char.IsWhiteSpace(ch) || "，。？！；：、,.!?;:()[]（）「」".IndexOf(ch) >= 0;

    static bool MatchesWordAt(string s, int pos, string token) =>
        pos + token.Length <= s.Length &&
        string.Compare(s, pos, token, 0, token.Length, StringComparison.OrdinalIgnoreCase) == 0 &&
        (pos + token.Length == s.Length || IsBoundary(s[pos + token.Length]));

    static bool MatchesWordEnd(string s, string token) =>
        s.Length >= token.Length &&
        string.Compare(s, s.Length - token.Length, token, 0, token.Length, StringComparison.OrdinalIgnoreCase) == 0 &&
        (s.Length == token.Length || IsBoundary(s[s.Length - token.Length - 1]));
}
