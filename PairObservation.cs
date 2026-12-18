using System.Collections.Generic;
using System.Linq;
using System.Windows;
using System.Windows.Controls;

namespace SecondLook;

public partial class MainWindow
{
    // Counts belong to the original pair, even when a third opinion arrives.
    // This data never enters the request, clipboard, learning or settings.
    readonly Stack<(bool first, bool passed)> observations=new();

    void ResetPair(){
        observations.Clear();
        PairPanel.Visibility=Visibility.Collapsed;
        PairPanel.IsExpanded=false;
        PairRule.Clear();
        PairRule.ClearUndo();
        FirstWork.Text=SecondWork.Text="";
        UpdatePair();
    }

    void PairChanged(object sender,TextChangedEventArgs e){
        if(PairUndo!=null)UpdatePair();
    }

    void UpdatePair(){
        bool started=observations.Count>0;
        bool ready=Has(PairRule.Text);
        PairRule.IsReadOnly=PairUndo.IsEnabled=started;
        FirstPass.IsEnabled=FirstFail.IsEnabled=SecondPass.IsEnabled=SecondFail.IsEnabled=ready;
        int a=observations.Count(o=>o.first), b=observations.Count-a;
        int x=observations.Count(o=>o.first && o.passed), y=observations.Count(o=>!o.first && o.passed);
        FirstCount.Text=$"第一层   {x} / {a} 达标";
        SecondCount.Text=$"第二层   {y} / {b} 达标";
        PairHint.Text=!ready?"例如，十秒内说出发生了什么。":!started?"记下第一条后，达标条件会锁定。":
            a==0 || b==0?"还有一版没测。撤销全部记录可修改条件。":
            a!=b?"两版次数不同，先补测较少的一版。":
            x==y?"本轮持平。换个容易失败的场景再试。":
            $"本组{(x>y?"第一层":"第二层")}多达标 {System.Math.Abs(x-y)} 次，换组复验再决定。";
    }

    void RecordPair(object sender,RoutedEventArgs e){
        if(!PairPanel.IsVisible || !PairPanel.IsEnabled || !Has(PairRule.Text))return;
        observations.Push((sender==FirstPass || sender==FirstFail,sender==FirstPass || sender==SecondPass));
        UpdatePair();
    }

    void UndoPair(object sender,RoutedEventArgs e){
        if(PairPanel.IsVisible && PairPanel.IsEnabled && observations.TryPop(out _))UpdatePair();
    }
}
