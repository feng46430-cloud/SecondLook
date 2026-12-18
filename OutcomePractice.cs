using System;
using System.IO;
using System.Security.Cryptography;
using System.Text;
using System.Windows;

namespace SecondLook;

// Store only an opt-in for a built-in, inspectable rule. No examples or conversation text.
internal static class OutcomePractice
{
    internal static string Rule => File.ReadAllText(Path.Combine(
        Community.Engine, "outcome.txt")).Trim();
    static string FileFor(string scope)
    {
        if(scope.Length!=64 || Convert.FromHexString(scope).Length!=32)throw new InvalidDataException();
        return Path.Combine(Community.Data,"outcome-"+scope+".bin");
    }
    static byte[] Version => SHA256.HashData(Encoding.UTF8.GetBytes(Rule));
    internal static bool Enabled(string? scope)
    {
        if(scope==null)return false;
        try{
            var path=FileFor(scope);
            return File.Exists(path) && ProtectedData.Unprotect(File.ReadAllBytes(path),
                Convert.FromHexString(scope),DataProtectionScope.CurrentUser).AsSpan().SequenceEqual(Version);
        }catch{return false;}
    }
    internal static void Set(string scope,bool enabled)
    {
        var file=FileFor(scope);
        if(!enabled){File.Delete(file);return;}
        Directory.CreateDirectory(Path.GetDirectoryName(file)!);
        var tmp=file+"."+Guid.NewGuid().ToString("N")+".tmp";
        try{
            File.WriteAllBytes(tmp,ProtectedData.Protect(Version,Convert.FromHexString(scope),DataProtectionScope.CurrentUser));
            File.Move(tmp,file,true);
        }finally{File.Delete(tmp);}
    }
}

public partial class MainWindow
{
    string? practiceScope;
    internal void BindPractice(string? scope)
    {
        practiceScope=scope;
        MethodPanel.IsExpanded=false;
        MethodPanel.Visibility=Visibility.Collapsed;
        if(scope==null)return;
        try{
            PracticeRule.Text=OutcomePractice.Rule;
            RememberPractice.IsChecked=OutcomePractice.Enabled(scope);
            MethodPanel.Visibility=Visibility.Visible;
            PracticeStatus.Text="本机只保存开关。启用后，同平台同目录的实时和手动复核会参考这段方法。";
        }catch{practiceScope=null;}
    }
    void SetPractice(object sender,RoutedEventArgs e)
    {
        if(practiceScope==null)return;
        try{
            bool enable=RememberPractice.IsChecked==true;
            OutcomePractice.Set(practiceScope,enable);
            PracticeStatus.Text=enable?"已记住。从下一次复核开始参考，随时可以取消。":"已停用并清除本目录的开关。";
        }catch{
            RememberPractice.IsChecked=OutcomePractice.Enabled(practiceScope);
            PracticeStatus.Text="未能保存，请检查本机文件权限。";
        }
    }
    void CopyPractice(object sender,RoutedEventArgs e)
    {
        try{
            Clipboard.SetText(PracticeRule.Text);
            PracticeStatus.Text="已复制通用方法，不含对话。可粘贴给主 AI，未发送。";
        }catch{PracticeStatus.Text="剪贴板正忙，请重试。";}
    }
}
