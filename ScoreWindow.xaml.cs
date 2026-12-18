using System;
using System.Linq;
using System.Windows;
using System.Windows.Threading;

namespace SecondLook;
public partial class ScoreWindow:Window {
    readonly ReviewLedger book;
    readonly DispatcherTimer refresh=new(){Interval=TimeSpan.FromSeconds(2)};
    int revision=-1;
    DateTime day;
    bool warning;
    internal ScoreWindow(ReviewLedger ledger){
        book=ledger;
        InitializeComponent();
        MaxHeight=Math.Max(MinHeight,SystemParameters.WorkArea.Height-30);
        MaxWidth=Math.Max(MinWidth,SystemParameters.WorkArea.Width-30);
        Range.SelectionChanged+=(_,_)=>Refresh();
        Issues.Click+=(_,_)=>Refresh();
        refresh.Tick+=(_,_)=>{
            if(revision!=book.Revision || warning!=book.Warning || day!=DateTime.Today)Refresh();
        };
        Closed+=(_,_)=>refresh.Stop();
        Refresh();refresh.Start();
    }
    sealed record Line(Entry Item){
        public string Time=>Item.At.ToLocalTime().ToString("MM/dd HH:mm:ss");
        public string Source=>Item.Platform+" · "+Item.Kind;
        public string Angle=>Item.Topic==Signal.无?"—":Item.Topic.ToString();
        public string Usage=>Item.UseLabel;
        public string Status=>Item.Has(Step.取消) && Item.Cause is {} cause?cause.ToString():
            Item.Shown && !Item.Fault ? (Item.Late?"超预算":"预算内"):Item.Path[^1].Event.ToString();
        public string Delay=>Item.Wait is int ms?$"{ms/1000d:F1} 秒":"—";
        public string Points=>Item.Score?.ToString()??"—";
        public string Flags=>Item.Alerts;
    }
    internal void Refresh(){
        revision=book.Revision;warning=book.Warning;day=DateTime.Today;
        Toggle.Content=book.Enabled?"暂停记录":"恢复记录";
        var since=day.AddDays(Range.SelectedIndex switch{0=>0,1=>-6,_=>-29});
        var all=book.Rows.Where(x=>x.At.LocalDateTime>=since).ToArray();
        var rounds=all.Count(x=>x.Kind is not (Track.运行 or Track.绑定));
        var shown=all.Where(x=>x.Auto && x.Shown).ToArray();
        var scores=shown.Where(x=>x.Score!=null).ToArray();
        var avg=scores.Length==0?"—":scores.Average(x=>x.Score!.Value).ToString("F0");
        string Ratio(int count)=>shown.Length==0?"—":$"{count}/{shown.Length}";
        Summary.Text=$"自动展示 {shown.Length} 次     过程均分 {avg}（{scores.Length} 次可评）    预算内 {Ratio(shown.Count(x=>!x.Late))}     重复 {Ratio(shown.Count(x=>x.Repeat))}";
        int Count(Step e)=>all.Count(x=>x.Has(e));
        Result.Text=$"共 {rounds} 轮   ·   取消 {Count(Step.取消)}   ·   沉默 {Count(Step.沉默)}   ·   仅侧栏 {all.Count(x=>x.Has(Step.侧栏)&&!x.Shown)}   ·   去重 {Count(Step.拦下重复)}   ·   复制 {Count(Step.复制)}";
        var inserted=all.Where(x=>x.InsertObserved).ToArray();
        UseSummary.Text=$"有帮助 {Count(Step.认可)}   ·   不适合我 {Count(Step.否定)}   ·   补入未见撤回 {inserted.Length}（超预算 {inserted.Count(x=>x.Late)}）   ·   补后撤回 {Count(Step.撤回)}   ·   撤回未确认 {Count(Step.撤回未确认)}";
        Watch.Text=$"待查 {all.Count(x=>x.Alerts.Length>0)} 条   ·   疑似漏报 {all.Count(x=>x.MissRisk)}   ·   疑似越界 {all.Count(x=>x.LimitRisk)}   ·   运行异常 {all.Count(x=>x.Fault)}   ·   自动跳过 {Count(Step.未绑定)}   ·   主答有缺口 {Count(Step.有缺口)}   ·   后续改判 {Count(Step.改判)}";
        Notice.Text=warning?"部分记录读写失败，统计可能不全":book.Enabled?"正在本机记录   ·   选中一行可查看过程":"已暂停   ·   恢复后从下一轮开始";
        var selected=(Table.SelectedItem as Line)?.Item.Id;
        var list=all.Where(x=>Issues.IsChecked!=true || x.Alerts.Length!=0).Select(x=>new Line(x)).ToArray();
        Table.ItemsSource=list;
        Table.SelectedItem=list.FirstOrDefault(x=>x.Item.Id==selected)??list.FirstOrDefault();
        if(list.Length==0)Details.Text=all.Length==0?"这段时间还没有记录。正常使用即可，下一轮会自动入表。":"这段时间没有命中待查规则。";
    }
    void SelectRow(object sender,System.Windows.Controls.SelectionChangedEventArgs e){
        if(Table.SelectedItem is not Line line)return;
        var row=line.Item;
        var prior=book.Rows.FirstOrDefault(x=>x.Id==row.Prior);
        var next=book.Rows.FirstOrDefault(x=>x.Prior==row.Id);
        string pair=prior!=null?$"   ·   对应草稿 {prior.At.LocalDateTime:HH:mm:ss}":next!=null?$"   ·   后续答复 {next.At.LocalDateTime:HH:mm:ss}":"";
        string state=row.Shown?$"展示预算 {row.Budget/1000} 秒":"未确认展示";
        string phases=row.Phases;
        if(row.Has(Step.取消))state="已取消";
        Details.Text=(row.Evidence.Length>0?row.Evidence+"\n":"")+(phases.Length>0?phases+"\n":"")+state+pair+"   ·   "+(line.Flags.Length>0?line.Flags:"未命中待查规则")+"\n"+
            string.Join("   →   ",row.Path.Select(x=>$"{x.Event} {(x.Ms/1000d):0.0}s"));
    }
    void Switch(object sender,RoutedEventArgs e){
        try{book.SetEnabled(!book.Enabled);Refresh();}
        catch{Notice.Text="无法保存开关，原设置未变。";}
    }
    async void Erase(object sender,RoutedEventArgs e){
        if(MessageBox.Show(this,"清除本机全部自动评分和过程记录？其他设置会保留。","另想",MessageBoxButton.YesNo,MessageBoxImage.Question,MessageBoxResult.No)!=MessageBoxResult.Yes)return;
        book.Clear();Refresh();await book.Pending;Refresh();
    }
    void Explain(object sender,RoutedEventArgs e)=>MessageBox.Show(this,
        "过程分按适用项等权计算，每通过一项得一份。只对确认展示的建议评分。顶部均分只取自动展示，人工触发另列。\n\n"+
        "① 从触发到首显，草稿与听写 5 秒、直发 6 秒、答后 10 秒、手动 30 秒以内。\n② 同一对话 60 秒内无相同补句重复自动展示。\n③ 补句至少 6 个文字或数字，排除部分套话。\n④ 有理由字段时同样排除套话，且理由与补句不同。\n⑤ 答后建议附有引文。\n⑥ 有对照时先出独立版。\n\n"+
        "使用证据和过程分分开。评价取最后一次，补入未见撤回只表示曾写入草稿。疑似越界、运行失败、否定、撤回或撤回未确认暂不打分。沉默不算正确，复制不算有效。疑似漏报只筛选部分带有隐含限制的问法，疑似越界只检查部分明确禁止的操作。无法据此推断真实漏报率或创意质量。\n\n"+
        "目标为预算内展示至少 80%，重复不超过 5%。不额外调用模型，不保存原文。","另想 · 评分标准 v1");
}
