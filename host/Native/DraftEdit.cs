using System;

namespace SecondLook;

// Editing needs the literal value. The shorter text used to review a draft cannot prove an undo.
internal static class DraftEdit {
    internal static string Canonical(string value)=>value.Replace("\r\n","\n");
    internal static bool Same(string a,string b)=>Canonical(a)==Canonical(b);
    internal static bool SameEditor(Anchor source,Anchor? read)=>
        read?.Text!=null && source.Window!=IntPtr.Zero && source.Window==read.Window &&
        source.Platform==read.Platform && source.Key==read.Key && !string.IsNullOrWhiteSpace(source.Page) &&
        source.Page==read.Page;
    internal static bool Unchanged(Anchor source,Anchor? read)=>SameEditor(source,read) &&
        source.Text==read!.Text && (source.ValueTail==null || source.ValueTail==read.ValueTail);
    internal static string Inline(string raw,string extra)=>raw+extra;
    internal static string Add(string raw,string extra) {
        var split=SlashCommand.Split(raw);
        string nl=raw.Contains("\r\n",StringComparison.Ordinal) ? "\r\n" : "\n";
        if(split.Suffix.Length==0)
            return raw+(raw.Length==0 || raw.EndsWith('\n') ? "" : nl)+extra;
        // Split trims both command and body. Splice into the original to preserve all spacing.
        int at=raw.LastIndexOf(split.Suffix,StringComparison.Ordinal);
        if(at<0)throw new InvalidOperationException();
        while(at>0 && char.IsWhiteSpace(raw[at-1]))at--;
        string gap=raw[at..];
        return raw[..at]+(at==0?"":nl)+extra+(gap.StartsWith('\n')||gap.StartsWith('\r')?"":nl)+gap;
    }
}
