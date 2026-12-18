using System;
using System.Windows;

namespace SecondLook;

public partial class MainWindow
{
    // The source card is immutable. One branch per card, with an explicit action
    // for each level. Cancelled and unsuccessful dispatches also use the budget.
    ReviewLayer? nestSecond,nestThird;
    int nestAttempts;

    void ResetNest(){
        nestSecond=nestThird=null;
        nestAttempts=0;
        NestCopy.Tag=null;
        ResetPair();
        NestFirst.IsExpanded=NestPrevious.IsExpanded=false;
        NestFirstText.Text=NestPreviousText.Text=NestAction.Text=NestFinding.Text=
            NestTest.Text=NestFlip.Text=NestQuote.Text=NestOrigin.Text="";
        NestScroll.Visibility=Visibility.Collapsed;
    }

    bool CanStartLayer(string step)=>nestAttempts<2 && nestThird==null &&
        (step=="judge"?nestSecond is {stop:""}:nestSecond==null && step is "audit" or "branch");

    void NestControls(){
        bool idle=NestTab.IsChecked==true && !ThinkingNow;
        NestCopy.IsEnabled=idle;
        PairPanel.IsEnabled=idle;
        NestAudit.Visibility=When(idle && CanStartLayer("audit"));
        NestBranch.Visibility=When(idle && CanStartLayer("branch"));
        NestJudge.Visibility=When(idle && CanStartLayer("judge"));
        if(idle && nestAttempts>=2 && nestThird==null && (nestSecond==null || nestSecond.stop==""))
            ToolStatus.Text="两次请求已用完。已保留取得的内容，不再自动重试。";
    }

    void NewLayer(object sender,RoutedEventArgs e){
        string step=sender==NestAudit?"audit":sender==NestBranch?"branch":"judge";
        if(!ThinkingNow && NestTab.IsChecked==true && CanStartLayer(step))
            ContinueReading(null,step);
    }

    void ReceiveLayer(Perspective card,ReviewLayer layer){
        if(layer.step=="judge")nestThird=layer;
        else nestSecond=layer;
        NestFirst.IsExpanded=NestPrevious.IsExpanded=false;
        RenderNest(card);
    }

    void RenderNest(Perspective card){
        var current=nestThird??nestSecond;
        bool split=nestSecond?.step=="branch";
        NestJudge.Content=split?"找两版分界":"复审第二层";
        NestFirstText.Text=card.finding+"\n"+card.alternative;
        NestPrevious.Visibility=When(nestThird!=null);
        if(nestThird!=null && nestSecond!=null){
            NestPrevious.Header=nestSecond.step=="branch"?"第二层 · 独立换路":"第二层 · 评审原判";
            NestPreviousText.Text=nestSecond.finding+"\n"+nestSecond.action+
                "\n\n怎么验证\n"+nestSecond.test+"\n"+nestSecond.flip;
        }
        NestIntro.Visibility=When(current==null);
        NestResult.Visibility=When(current!=null);
        NestScroll.ScrollToHome();
        NestLevel.Text=current==null?"第 1 层 / 3":nestThird==null?"第 2 层 / 3":"第 3 层 / 3";
        if(current==null){
            NestTitle.Text="让另想评审另想";
            ToolStatus.Text=nestAttempts==0?"每次点击用一次平台额度":"还可请求一次";
            return;
        }
        NestTitle.Text=split && nestThird!=null?"两版各在何时更好":current.stop=="repeat"?"两版成品相同":current.verdict switch {
            "keep"=>"保留第一层","test"=>"先拿结果再判断","branch"=>"另一条路",
            _=>nestThird==null?"原判还有个盲点":"复审后的建议"
        };
        NestFinding.Text=current.finding;
        NestQuoteBand.Visibility=When(Has(current.quote));
        NestQuote.Text=(nestThird==null?"第一层":"第二层")+"原话  「"+current.quote+"」";
        NestActionTitle.Text=current.stop=="repeat"?"相近的提议":current.verdict=="keep"?"保留的做法":"可以这样做";
        NestAction.Text=current.verdict=="keep"?card.alternative:current.action;
        NestCopy.Tag=NestAction.Text;
        NestTest.Text=current.test;
        NestFlip.Text=current.flip;
        NestOrigin.Text="你的原话  「"+current.origin+"」";
        if(nestSecond is {stop:"",verdict:"branch" or "revise"} second && card.alternative!=second.action){
            PairPanel.Visibility=Visibility.Visible;
            FirstWork.Text=card.alternative;
            SecondWork.Text=second.action;
            UpdatePair();
        }
        ToolStatus.Text=current.stop switch {
            "limit"=>"已到第三层。以上是建议，仍需实际验证。",
            "repeat"=>"两版文字相同，停止追加。",
            "keep"=>"未发现值得改动的地方，本轮到此为止。",
            "test"=>"需要新证据，先做一次验证。",
            _=>split?"比较两版 · 用一次平台额度":"复审改动 · 用一次平台额度"
        };
    }
}
