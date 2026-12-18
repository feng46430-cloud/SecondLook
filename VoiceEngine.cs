// Built separately against the inbox .NET Framework Chinese recognizer.
// Only fixed display copy crosses stdout. No audio, hypotheses or exception detail.
using System;
using System.Speech.Recognition;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;

internal sealed class VoiceEngine : IDisposable {
    readonly SpeechRecognitionEngine source;
    readonly Action<string> emit;
    string prefix="",pending="",shown="";
    bool retired;
    internal static SpeechRecognitionEngine Create(){
        var recognizer=new SpeechRecognitionEngine("MS-2052-80-DESK");
        recognizer.LoadGrammar(new DictationGrammar());
        return recognizer;
    }
    internal VoiceEngine(SpeechRecognitionEngine rec,Action<string> output){
        source=rec;emit=output;
        if(source==null)return;
        source.SpeechHypothesized+=Partial;
        source.SpeechRecognized+=Final;
        source.SpeechRecognitionRejected+=Rejected;
    }
    void Partial(object sender,SpeechHypothesizedEventArgs e){Update(e.Result.Text,false);}
    void Final(object sender,SpeechRecognizedEventArgs e){Update(e.Result.Text,true);}
    void Rejected(object sender,SpeechRecognitionRejectedEventArgs e){Update("",false);}
    public void Dispose(){
        prefix=pending=shown="";
        if(source==null)return;
        source.SpeechHypothesized-=Partial;
        source.SpeechRecognized-=Final;
        source.SpeechRecognitionRejected-=Rejected;
    }
    internal void Update(string fragment,bool final){
        if(retired)return;
        string text=prefix+Regex.Replace(fragment,@"[\s，、。！？,.!?]","");
        if(final)prefix=text.Length<=180?text:text.Substring(text.Length-180);
        if(Regex.IsMatch(text,"决定(?:要|了|把|好)|已定|已选定|先不做|不做调整|只是记录|会议记录|只想记录|想记录一下")){
            Retire();return;
        }
        // A rejected proposal and a complaint like "方向不对" differ.
        if(fragment.TrimStart().StartsWith("不对") ||
           Regex.IsMatch(text,"(?<!对|根本|完全|方向|构图|结果|颜色|尺寸|理解|数据|数字|位置|答案|比例|顺序|逻辑|时间)不对|算了|说错了|不是这个|换个方向|先停|取消|(?:不用|不要|别)(?:再)?(?:给我)?(?:建议|提示|提醒|发散)|别改|已经解决|已经搞定|直接执行|照做|只改|只翻译|只抄写|原样|密码|验证码|密钥")){
            Retire();return;
        }
        if(Regex.IsMatch(text,"拍板|敲定|定死|早就定|留个底|已经(?:决定|定了|选好|确定|安排好)|就这么办|不用再讨论|不需要建议|不必建议|不用出主意|照原计划|按原计划|别动|保持现状|不用改|不用想|无需调整|仅记录|只(?:要|需)?(?:记录|记下|执行|照抄|转述)|就按.{0,8}(做|办|执行)")){
            Retire();return;
        }
        var idea=Angle(text);
        if(Quoted(text,idea))idea="";
        if(shown!=""){
            if(idea!=shown)Retire();
            return;
        }
        if(idea!="" && (final || pending==idea)){
            shown=idea;
            emit("+"+idea);
        }
        pending=idea;
    }
    void Retire(){
        retired=true;
        if(shown!="")emit("-");
    }
    // All candidate copy is local. A shared subject ("界面", "玩家") alone
    // is not an echo. Look for the proposed action, including paraphrases.
    static bool Quoted(string text,string line){
        if(line.Length==0)return false;
        string plain=Regex.Replace(line,@"[^\u4e00-\u9fff]","");
        if(plain.Length<8)return false;
        int hits=0;
        for(int i=0;i+1<plain.Length;i++)
            if(text.Contains(plain.Substring(i,2)))hits++;
        return hits>=6 && hits*2>=plain.Length;
    }
    static string Offer(string t,string first,string covered,string next,string alsoCovered){
        if(!Quoted(t,first) && !Regex.IsMatch(t,covered))return first;
        if(Regex.IsMatch(t,alsoCovered) || Quoted(t,next))return "";
        // A progress report does not by itself invite another intervention.
        if(!Regex.IsMatch(t,"怎么|怎样|如何|能不能|有没有|我想让|希望|担心|又怕|难点|问题是|仍然|还是会|想办法|别的办法|除此之外|不够|不同的|还能|接下来|下一步|更好|更快|再试"))return "";
        return next;
    }
    // Read a requested change close to the property it modifies. "Too
    // high" and "a little higher" ask for opposite interventions.
    internal static int Direction(string t,string subject){
        var match=Regex.Match(t,"(?<before>提高|提升|增加|加强|加大|减少|降低|调低|调高|减小|削弱)?(?:一下|一点)?(?:"+subject+")"+
            "(?:程度|频率|强度|次数)?(?:现在|目前|还是|应该|实在|变得|显得|拉得|调得|再|稍微|有点|能不能|要|更|往|想|太过){0,4}"+
            "(?<after>太[低少弱高多强]|不够[高多强低少弱]|[高低强弱多少降升](?:一点|点|一些|些)|增加|提高|加强|降低|调低|调高|减少|减小|往下降|往上升)?");
        if(!match.Success)return 0;
        var change=match.Groups["after"].Success?match.Groups["after"]:match.Groups["before"];
        if(!change.Success)return 0;
        var lead=t.Substring(0,change.Index);
        if(Regex.IsMatch(lead,"(?:不要|别|不再|无需|不用|(?<!能)不能|不想).{0,10}$"))return 0;
        bool up=Regex.IsMatch(change.Value,"高|升|加|强|多");
        if(change.Value.StartsWith("太"))up=!up;
        return up?1:-1;
    }
    // Wait for a goal, not just a topic. In particular, "more reminders"
    // and "fewer reminders" share a long prefix in ordinary dictation.
    // A finished effort, delayed feedback, then a costly mismatch, in that
    // order. The kind of object being made need not be in a topic dictionary.
    static string LateFeedback(string text,bool seeking){
        if(text.IndexOf('才')<0 ||
           Regex.IsMatch(text,"小样|草稿|样片|缩略图|分镜|打样|草图|低清|预览|试做|先试|小批|样品|小部分|先给.{0,8}一段|不能拆|无法拆|不许拆|只能一次|没法提前|不让.{0,4}看"))return "";
        var pivot=Regex.Match(text,"(?<!刚|天)才(?:终于|有人跟我|有人|跟我|肯|又)?(?<feedback>发现|知道|看出|意识到|发觉|看见|听出|说|反馈|表示|觉得|告诉|提出)");
        if(!pivot.Success)return "";
        var before=text.Substring(0,pivot.Index);
        if(!Regex.IsMatch(before,"(?:完(?!全|美|整|善)|结束|最后|交付|交差|收尾|搞定|(?:全部|全都).{1,5}好|(?:画|写|做|剪|拍|设计|渲染)好).{0,16}$") ||
           Regex.IsMatch(before,"(?:未|没|还没|不等).{0,6}(?:完|结束|交付|收尾|做好).{0,12}$|(?:完工|完成|交付|结束|做好)(?:之)?前.{0,10}$"))return "";
        var after=text.Substring(pivot.Index+pivot.Length);
        var mismatch=Regex.Match(after,"^.{0,13}?(?:不对|错了|白做|白忙|跑偏|偏了|返工|重来|不合适|不喜欢|不满意|不符合|不行|不是.{0,6}?(?:想要|要的|需要|希望|预期))");
        if(!mismatch.Success ||
           Regex.IsMatch(mismatch.Value,"不用|不必|不需要|没(?!法|办法)|无需|并非|不算|不再|以前的|原来的|老版本|上一次|对不对|会不会|是不是|要不要"))return "";
        if(!seeking){
            // When the opening request is clipped, accept a fresh complaint
            // only after the mismatch. Trouble before completion doesn't count.
            string cost=after.Substring(mismatch.Length);
            if(Regex.IsMatch(cost,"不算|不太|不怎么|不会|不用|不觉得|不是|不再|不必|不想|并不|没有|没那么|没必要") ||
               !Regex.IsMatch(cost,"(?:太|真|挺|好|很|特别|实在|有点|十分)(?:费劲|费时间|费事|折腾|浪费|麻烦|耽误|吃力|迟了|晚了)|又得.{0,6}(?:重|再)|又要.{0,5}重|还得.{0,6}(?:重|再)|全白费|白忙一场"))return "";
        }
        bool other=Regex.IsMatch(pivot.Groups["feedback"].Value,"说|反馈|表示|告诉|提出") ||
                   Regex.IsMatch(before,"给.{0,6}(?:看|听|用|试)|别人|对方|客户|人家|他们|甲方");
        if(other)return "最拿不准的部分，先做个小样给对方挑错。";
        if(Regex.IsMatch(before,"画完|写完|设计完|剪完|拍完|渲染完"))
            return "先拿粗稿只看方向，哪一处不对就停？";
        return "先试最容易出错的一份，过了再做整批。";
    }
#if SYNTHETIC
    internal static int Signals(string text){
        text=Regex.Replace(text,@"[\s，、。！？,.!?]","");
        return (Seeking(text)?1:0) | (LateFeedback(text,true)!=""?2:0) | (Gap(text)!=""?4:0);
    }
#endif
    // Look for a mismatch between an early signal and the actual outcome.
    // Neither a topic nor a positive comment alone warrants interrupting.
    static string Gap(string t){
        if(Regex.IsMatch(t,"不想听|不用管|不需要改|按说好的|已经解决|只是感慨|后来解决|现在好了|已经好了|不用分析|不必分析|不想分析|只是说说|只是讲讲"))return "";
        bool seeking=Seeking(t);
        var feedback=LateFeedback(t,seeking);
        if(feedback!="")return feedback;
        if(!seeking)return "";
        if(Regex.IsMatch(t,"(?:听懂|明白|理解|讲清|说清|谈好|谈妥|一致|没问题|说好).{0,24}(?:两回事|不一样|不一致|对不上|跑偏|差别|偏差|误会|各说各|不是.{0,5}意思)") &&
           !Regex.IsMatch(t,"各自写|对照样例|边界例|分别写"))
            return "拿同一个难例，双方各写一句怎样才算过。";
        if(Regex.IsMatch(t,"(?:说.{0,8}(?:好|喜欢|不错|需要|满意)|好评|点赞|夸|赞成|很受欢迎).{0,24}(?:没人|没有人|很少|不愿|不用|不来|没用过|不用了|没几个|不买|没买|不选)") &&
           !Regex.IsMatch(t,"已经.{0,6}(?:让他们选|二选一|自己选)|自由选择|主动选过"))
            return "找个没选它的人，问他那次改选了什么。";
        if(Regex.IsMatch(t,"(?:大家|他们|每个人|所有人|都说|都觉得|全都|一致).{0,13}(?:没问题|没毛病|对的|赞成|同意|一致|通过|靠谱|认可)") &&
           Regex.IsMatch(t,"担心|不放心|怀疑|会不会错|怕.{0,5}错|万一") &&
           !Regex.IsMatch(t,"反例|推翻|证伪|反证"))
            return "哪条事实一出现，大家就得改口？先查它。";
        return "";
    }
    static bool Seeking(string t){
        // Embedded questions often report an answer rather than request one.
        var question=Regex.Replace(t,"(?<!不|没|想|要|去|想要)(?:知道|明白|清楚|弄懂|解释|说说|告诉你)(?:了)?(?:为什么|为啥|怎么|如何|哪[里儿])","");
        // A cold capture can turn "我知道为什么" into a bare question.
        // With little context at the left edge, wait for another cue.
        if(!Regex.IsMatch(question,"^(?:.{0,3})(?:不知|不明白|不清楚|没弄懂|想知道|我想|请问|想问)"))
            question=Regex.Replace(question,"^(.{0,3}?)(?:为什么|为啥|怎么|如何|哪[里儿])","$1");
        return Regex.IsMatch(question,"我在想|想知道|怎么|怎样|如何|有没有|为什么|为啥|能不能|可不可以|哪[里儿]|要不要|值不值|请问|担心|不放心|万一|总是|每次都|老是|反复");
    }
    static string Tradeoff(string t,bool asked){
        if(Regex.IsMatch(t,"提醒|通知|消息|弹窗|打扰")){
            int change=Direction(t,"(?:消息)?提醒|通知|弹窗");
            bool misses=change>0 || Regex.IsMatch(t,"不显眼|不醒目|不够醒目|被忽略|没注意到|漏掉|遗漏|怕错过|总错过|不够及时|不要错过|看不到|多提醒|更频繁|提前提醒|重要.{0,12}错过");
            bool noise=change<0 || Regex.IsMatch(t,"太吵|太频繁|太烦|太密|太多|打扰太|烦人|少提醒|打断|不要一直|一直提醒|重复提醒|老是提醒|总是提醒");
            if(misses && noise)return "只让快过补救期限的事打断你，其他合成一张清单。";
            if(misses)return Offer(t,"漏看的消息，在补救期限前变成一个待办按钮。",
                "待办|(?:改成|变成|转成|添加|加入|做成|放进).{0,5}代办|待处理列表|任务清单|提醒清单",
                "把提醒钉在办事入口，打开时再出现。","办事入口|操作入口|打开时|打开.{0,5}再提醒|不许弹|不要弹");
            if(noise)return Offer(t,"只在新证据会改变上次判断时再提醒。",
                "新证据|改变.{0,6}(判断|决定|结论)|判断.{0,4}(变了|有变化)",
                "收工时看一遍被拦下的提醒，哪条值得放回来？","收工|回顾|回放|被拦下|不保留|不记录|不留存");
        }
        if(Regex.IsMatch(t,"自动(?:化|执行|运行|处理|完成|判断|选择|生成|接手|识别|启动|切换|开启|帮|做)(?!的)|不用操作|不需要用户操作|不需要手动|不用手动|不用每次|不要每次")){
            int change=Direction(t,"自动化");
            bool handsOff=change>0 || Regex.IsMatch(t,"不用我|不需要我|不想每|别每|不要每|不要我|省去|省掉|无人|放手|不用确认|免确认|不用手动|不需要手动|无需确认|别问|老是手动|每次手动");
            if(!asked && change==0 && !handsOff && !Regex.IsMatch(t,"要等我|我点头|让我确认|可以自动|能自动"))return "";
            if(Regex.IsMatch(t,"每次.{0,4}(?:等我|问我|都得)|反复确认"))handsOff=true;
            if(change<0 || Regex.IsMatch(t,"担心|怕它|怕出|改错|误操作|不敢|不放心|越权|我来决定|我说了算|只做建议|只给建议|由我|先让我|不想让.{0,8}自动|掌控|没底") ||
               !handsOff && Regex.IsMatch(t,"等我|我点头|手动确认|先确认|我确认|要确认|确认后|审批|保留控制|别自动|不要自动"))
                return Offer(t,"先自动做一份副本，你点头才替换原件。",
                    "副本|备份|拷贝|复制一份|复制了?一遍|另存|备一份|不许复制|不能复制",
                    "先看最难撤回的那一处差异，再决定要不要改。","差异|对比改动|显示改动|最难撤回|不想看|不能比较|无需比较");
            if(handsOff || Regex.IsMatch(t,"自动运行|改成自动|自动接手|自动完成|自己做|重复操作|每次都得"))
                return Offer(t,"让它办完可撤销的步骤，只把例外留给你。",
                    "只.{0,4}(例外|异常)|例外.{0,5}(给我|找我)|异常才|可撤销的步骤",
                    "把你处理过的例外，变成下次自动接手前的考题。","考题|回放|演练|测试用例|不许记录|不要记住");
            return "";
        }
        if(Regex.IsMatch(t,"显示|页面|滚动|字幕|滚屏") && Regex.IsMatch(t,"太快|跟不上|来不及"))
            return "让结果先备好，等你看完再翻到下一步。";
        if(Regex.IsMatch(t,"第一屏|首屏|画面|界面|页面|窗口|进度条|加载|启动") &&
           (Seeking(t) || Regex.IsMatch(t,"可是|但|却|偏偏")) &&
           Regex.IsMatch(t,"点击|点一下|点不动|不能点|点不了|按不动|操作|编辑|输入|填表|打字|卡顿|卡在|响应|没反应|转圈|慢在|不能用|用不了") &&
           Regex.IsMatch(t,"还.{0,5}(?:要等|得等|不能用|不能动|不能点|不能操作|不能输入|点不动|点不了)|卡在哪|慢在哪|等.{0,7}才能|多久才能") &&
           !Regex.IsMatch(t,Timed))return Measure;
        if(!asked)return "";
        if(Regex.IsMatch(t,"响应|延迟|等太久|效率|耗时|太慢|加快|更快|提速|节省时间") ||
           Regex.IsMatch(t,"软件|工具|应用|程序|网页|页面|加载") && Regex.IsMatch(t,"变快|卡顿|越来越卡|越用越卡") ||
           Regex.IsMatch(t,"速度|等待|慢一点") && Regex.IsMatch(t,"加载|运行|用户|系统|程序|模型|生成|启动|软件|工具")){
            if(Regex.IsMatch(t,"宁可|宁愿|准确|可靠|别出错|少出错|不能错|不着急|不急|再慢|多等|质量优先|稳定优先|正确性|慢点也|慢一点也|不怕慢"))
                return "多等的这几秒，能不能让它先找一个反例？";
            if(Regex.IsMatch(t,"太快|放慢|看不清|跟不上|来不及|慢一点|慢下来"))
                return "让结果先备好，等你看完再翻到下一步。";
            if(Regex.IsMatch(t,"太慢|提高|提升|更快|变快|卡顿|越用越卡|越来越卡|加快|提速|缩短|早一点|早点|等太久|加速|节省|减少|降低|优化|快一点|快点"))
                return Offer(t,"先交能操作的第一屏，其他内容边用边加载。",
                    "首屏|第一屏|后台加载|分批加载|边用边|先.{0,7}后加载|(?:提前|优先|先行|先把).{0,6}(?:显示|加载|展示|渲染)",
                    Measure,Timed);
        }
        return "";
    }
    const string Measure="把等画面和等到能动手分开计时，哪段更长？";
    const string Timed="分别计时|分开计时|分段计时|不能记录|不许记录|不计时|已经计时|(?:不|禁止|无法|避免|别).{0,4}(?:保存|存储|缓存|存下|留痕|留存|保留)|隐私|无痕";
    static string Angle(string t){
        if(t.Length<7 || Regex.IsMatch(t,"发给|转发|打印|导出|翻译成|原封不动|抄下来|寄给|照原|复制到|格式不变"))return "";
        // A cold start often drops the opening request. A specific goal can
        // still be clear from the action and its object together.
        bool ask=Regex.IsMatch(t,"我想|想让|觉得|希望|能不能|要不要|可不可以|有没有|如果|怎么|如何|为什么|能否|设计|打算|想要|是不是|让我们|我在想|能让|哪个好|哪个更好|怎么选|到底选");
        ask=ask || Regex.IsMatch(t,"愿意|有理由|就能|能看到|能记住|改成|改为|提高|降低|提升|搞不懂|不知道|让用户|让玩家|能帮我|帮我找|更容易|不需要手动|变得|办法让|想解决|想办法|想一想|应该|更简单|更直观|更方便|更清楚|能避免");
        var gap=Gap(t);
        if(gap!="")return gap;
        var specific=Tradeoff(t,ask);
        if(specific!="")return specific;
        if(!ask && !Regex.IsMatch(t,"玩家.{0,10}(?:重温|重玩|熟悉|挑战|惊喜)"))return "";
        if(Regex.IsMatch(t,"犯.{0,6}错误|同样的错|重复出错|重蹈覆辙|又出错|一错再错"))
            return "把上次踩坑的例子，变成下一次开工先跑的小测试。";
        if(Regex.IsMatch(t,"游戏|玩家|关卡|剧情") && !Regex.IsMatch(t,"比赛|参赛|参加|打开游戏")){
            if(Regex.IsMatch(t,"再玩|重玩|第二次|第二遍|重复玩|二周目|结局")){
                if(Regex.IsMatch(t,"保留|原样走|不变|熟悉|怀旧|重温|回忆|不想改|不要改|不想变|(?<!不)一样的"))
                    return "把上次的脚印留在原路上，让玩家和过去的自己同行。";
                if(Regex.IsMatch(t,"愿意|有理由|再玩一次|不同|意外|惊喜|挑战|新鲜|不一样|不重复|变化|结局|新玩法|没意思"))
                    return Offer(t,"第二遍，让玩家去阻止第一遍的自己。",
                        "(阻止|对抗|打败|拦住|对手).{0,9}(自己|过去)|自己.{0,6}(对手|敌人)",
                        "只许改动一次，让玩家选最值得重来的十秒。","十秒|只能改|只许改|只改一次|禁止回退|不能回到过去");
            }
            if(Regex.IsMatch(t,"新手|开场|开头|第一分钟|教程|第一次.{0,5}(?:玩|进入|进游戏|上手)|玩家.{0,5}第一次"))
                return Offer(t,"先让玩家犯一个能挽回的错，再给他那项能力。",
                    "犯.{0,6}错|试错|挽回|先失败|允许失败",
                    "第二次悄悄撤掉提示，看玩家会不会自己用那招。","撤掉提示|关掉提示|取消提示|去掉提示|必须有提示");
            if(Regex.IsMatch(t,"恐怖|害怕|紧张|吓人"))
                return "让刚才救过玩家的动作，第二次变成危险。";
            if(Regex.IsMatch(t,"推理|破案|线索"))
                return "让同一条证据既能定罪，也能替另一个人翻案。";
        }
        if(Regex.IsMatch(t,"恐怖|吓人|毛骨悚然") && Regex.IsMatch(t,"场景|地方|变得|氛围|环境|气氛"))
            return "让最熟悉的日常动作，第二次得到一个不可能的回应。";
        if(Regex.IsMatch(t,"语音|说话|讲话|输入|提问|录音|麦克风") && Regex.IsMatch(t,"建议|提醒|提示|想法|灵感"))
            return "只在你快把方案说死时，递一个相反的选项。";
        if(Regex.IsMatch(t,"偏好|沉淀|同频|工作习惯|长期记忆|协作习惯|记住.{0,9}(习惯|纠正|做法|选择|上次|要求|方法)|下次.{0,6}(记得|记住)"))
            return "把你上次改口的那一刻，变成下次开工前的一道选择题。";
        if(Regex.IsMatch(t,"评审|复核|审查|盲区|盲点|反思|发散|独立思考") ||
           Regex.IsMatch(t,"人工智能|助手|模型") && Regex.IsMatch(t,"都没想到|共同的|忽略|想不到|没想过|漏掉"))
            return Offer(t,"藏起第一版结论，让第二个人先猜它会在哪儿翻车。",
                "独立评审|盲评|独立.{0,4}(思考|判断)|互不看|不看.{0,6}结论",
                "挑两边都默认的一个前提，反过来试一次。","共同前提|共同假设|默认的前提|反过来试");
        if(Regex.IsMatch(t,"教学|教程|新手|教会|学会|学习方法|学习计划|培训(?:方案|内容|课程|计划)|(?:设计|准备|做).{0,6}培训") && !Regex.IsMatch(t,"已经结束|结束了|学完了|发给"))
            return "先给一个做坏的成品，能修好它才算学会。";
        if(Regex.IsMatch(t,"哪个好|哪个更好|哪个方案|怎么选择|怎么选|到底选") ||
           Regex.IsMatch(t,"比较|对比") && Regex.IsMatch(t,"方案|版本|两种|两套|效果|好坏|优劣"))
            return "先各挑一个对方稳赢的场景，看你更舍不得失去哪一个。";
        if(Regex.IsMatch(t,"界面|按钮|页面|交互|操作流程") && Regex.IsMatch(t,"简单|直观|方便|简化|容易|好用|清楚"))
            return Offer(t,"把说明文字遮住，看第一次点击会落在哪。",
                "遮住|挡住|盖住|藏起|隐藏.{0,6}(说明|文字|文案)|第一次点|首次点击|第一下点|首击",
                "点击前问他以为会发生什么，先改猜错的按钮。","以为.{0,6}发生|猜.{0,6}(功能|作用|结果)|不能问|不能打断|不许问");
        if(Regex.IsMatch(t,"反转|伏笔") && Regex.IsMatch(t,"最后|开头|应该怎么写|剧情|结尾"))
            return Offer(t,"在开头放一句真话，让读者直到结尾才听懂。",
                "埋.{0,5}(线索|伏笔)|开头.{0,10}(伏笔|真话|暗示)|结尾才(明白|听懂|理解)",
                "让一条线索同时支持两个结局，最后才揭晓代价。","两个结局|双结局|不同结局|结局不能改|只有一个结局");
        if(Regex.IsMatch(t,"故事|小说|剧本|角色") && Regex.IsMatch(t,"反转|冲突|人物|动机|结尾|吸引"))
            return "换成对手讲这件事，哪一个细节会从善意变成威胁？";
        return "";
    }

    // Fail closed on a missing parent heartbeat, even if recognition is blocked.
    static int lease;
    static bool Current(){return unchecked((uint)(Environment.TickCount-Volatile.Read(ref lease)))<850;}
    static int Main(){return Run(rec=>rec.SetInputToDefaultAudioDevice());}
    internal static int Run(Action<SpeechRecognitionEngine> connect){
        return Guard(delegate{
            using(var rec=Create()){
                if(!Confirm())return 3;
                using(var engine=new VoiceEngine(rec,s=>Console.WriteLine(s))){
                    var done=new ManualResetEvent(false);
                    rec.RecognizeCompleted+=(s,e)=>done.Set();
                    connect(rec);
                    rec.RecognizeAsync(RecognizeMode.Multiple);
                    Console.WriteLine("!");
                    done.WaitOne(90000);
                }
                return 0;
            }
        });
    }
    internal static bool Confirm(){
        int start=Volatile.Read(ref lease);
        Console.WriteLine("?");
        while(start==Volatile.Read(ref lease))Thread.Sleep(10);
        return Current();
    }
    internal static int Guard(Func<int> action){
        try{
            if(!Console.IsInputRedirected || !Console.IsOutputRedirected || Console.ReadLine()!="go")return 2;
            lease=Environment.TickCount;
            new Thread(()=>{
                for(;;){
                    string beat=Console.ReadLine();
                    if(beat!="." || !Current())Environment.Exit(0);
                    Volatile.Write(ref lease,Environment.TickCount);
                }
            }){IsBackground=true}.Start();
            int birth=lease;
            using(var watchdog=new Timer(_=>{if(!Current() || unchecked((uint)(Environment.TickCount-birth))>90000)Environment.Exit(0);},null,70,70)){
                Console.OutputEncoding=new UTF8Encoding(false);
                return action();
            }
        }catch{return 4;}
    }
}
