using System;
using System.IO;
using System.Windows;

namespace SecondLook;

public partial class Welcome : Window
{
    internal bool Automatic;
    public Welcome()
    {
        InitializeComponent();
        MaxHeight=SystemParameters.WorkArea.Height-12;
        SeaView.State("idle");
        var home=Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
        if(!File.Exists(Community.Python) || !File.Exists(Path.Combine(Community.Engine,"review.py"))){
            Health.Text="程序文件不完整，请重新解压整个 Windows 便携包。";
            Manual.IsEnabled=Live.IsEnabled=false;
        }else if(Community.Codex()==null)
            Health.Text="未检测到 Codex CLI。请先启动最新版 Codex 桌面端，再重新打开另想。";
        else if(!File.Exists(Path.Combine(home,".codex","state_5.sqlite")))
            Health.Text="已找到 Codex。请登录桌面端并打开一个有标题的本地项目对话。";
        else Health.Text="已找到 Codex 和本地索引。登录状态与模型权限在复核时确认。";
    }
    void Choose(object sender,RoutedEventArgs e)
    {
        Automatic=sender==Live;
        DialogResult=true;
    }
}
