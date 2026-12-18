# PowerShell 7. Local, read-only and aggregate-only. No model, network, or user input.
[CmdletBinding()]
param([ValidateRange(1,720)][int]$Hours=24)
$ErrorActionPreference='Stop'
$folder=Join-Path $env:LOCALAPPDATA 'SecondLook.Community\reviews-v1'
if(!(Test-Path -LiteralPath $folder -PathType Container)){ Write-Output '尚无本机自动评分记录'; return }
$source=Get-Content -LiteralPath (Join-Path $PSScriptRoot 'ReviewLedger.cs') -Raw -Encoding UTF8
function Get-ScoreLabels([string]$type) {
    $m=[regex]::Match($source,"internal enum $type \{([^}]+)\}")
    if(!$m.Success){throw '无法核实评分版本'}
    $m.Groups[1].Value.Split(',') | ForEach-Object {$_.Trim()}
}
$kinds=@(Get-ScoreLabels 'Track')
$steps=@(Get-ScoreLabels 'Step')
$causes=@(Get-ScoreLabels 'StopReason')
$entropy=[Text.Encoding]::UTF8.GetBytes('SecondLook.review.v1')
$since=[DateTimeOffset]::Now.AddHours(-$Hours)
$unreadable=0
$records=@(foreach($f in Get-ChildItem -LiteralPath $folder -File -Filter '*.slr'){
    if($f.Name -notmatch '^[a-f0-9]{32}\.slr$' -or $f.LastWriteTimeUtc -lt $since.UtcDateTime){continue}
    try{
        $plain=[Security.Cryptography.ProtectedData]::Unprotect([IO.File]::ReadAllBytes($f.FullName),$entropy,[Security.Cryptography.DataProtectionScope]::CurrentUser)
        $r=[Text.Encoding]::UTF8.GetString($plain) | ConvertFrom-Json
        if([DateTimeOffset]$r.At -lt $since){continue}
        if($r.Kind -lt 0 -or $r.Kind -ge $kinds.Count -or !$r.Path){throw 'version'}
        $events=@(foreach($item in $r.Path){
            if($item.Event -lt 0 -or $item.Event -ge $steps.Count){throw 'version'}
            $steps[[int]$item.Event]
        })
        $clock=@{}
        for($i=0;$i -lt $events.Count;$i++){$clock[$events[$i]]=[long]$r.Path[$i].Ms}
        $reason=if($events -contains '取消'){
            $cause=if($null -ne $r.Cause -and $r.Cause -ge 0 -and $r.Cause -lt $causes.Count){$causes[[int]$r.Cause]}else{'未分类'}
            $phase=if(!$clock.ContainsKey('请求')){'请求前'}elseif($clock.ContainsKey('客户端返回')){'接收后'}elseif($null -eq $r.Cause){'旧记录'}else{'等待中'}
            "$cause · $phase"
        }elseif($events -contains '未绑定'){"自动跳过 · "+$events[2]+$(if($events -contains '绑定恢复'){'（已恢复）'})}
            elseif($r.Fault){'运行异常 · '+$events[-1]}
            elseif($r.LimitRisk){'疑似越界'}
            elseif($r.MissRisk){'疑似漏报'}
            elseif($r.Repeat){'重复展示'}
            elseif($events -contains '前文已变'){'前文变化'}
            elseif($events -contains '敏感拦截'){'敏感拦截'}
            elseif($events -contains '撤回未确认'){'撤回未确认'}
            elseif($events -contains '撤回' -or $events -contains '否定'){'撤回或否定'}
            elseif($r.Shown -and $null -ne $r.Specific -and !$r.Specific){'行动不具体'}
            elseif($r.Shown -and $null -ne $r.Reason -and !$r.Reason){'理由不足'}
            elseif($r.Late){'展示超预算'}
            elseif($events[-1] -eq '请求' -and [DateTimeOffset]$r.At -lt [DateTimeOffset]::Now.AddMinutes(-5)){'请求无终态'}
            else{''}
        $use=if($clock.ContainsKey('撤回')){'补后撤回'}elseif($clock.ContainsKey('撤回未确认')){'撤回未确认'}
            elseif($clock.ContainsKey('补入')){'补入未见撤回'}elseif($clock.ContainsKey('复制')){'仅复制'}
            elseif($clock.ContainsKey('展开')){'仅展开'}else{'无操作证据'}
        $vote=if($clock.ContainsKey('认可')){'有帮助'}elseif($clock.ContainsKey('否定')){'不适合我'}else{'未评价'}
        $speed=if(!$r.Shown){'未展示'}elseif($r.Late){'超预算'}else{'预算内'}
        [pscustomobject]@{行为=$use;评价=$vote;时机=$speed;阶段=$clock;入口=$kinds[[int]$r.Kind];最近事件=$events[-1];线索=$reason;自动展示=($r.Auto -and $r.Shown);分数=$r.Score}
    }catch{$unreadable++}
})
$shown=@($records | Where-Object 自动展示)
$scored=@($shown | Where-Object {$null -ne $_.分数})
$side=@($shown|Where-Object {$_.阶段.ContainsKey('侧栏')})
$direct=@($shown|Where-Object {$_.阶段.ContainsKey('待展示') -and !$_.阶段.ContainsKey('侧栏')})
$mean=if($scored.Count){[math]::Round(($scored|Measure-Object 分数 -Average).Average,1)}else{'—'}
Write-Output "近 $Hours 小时   记录 $($records.Count) 条   自动展示 $($shown.Count) 次   过程均分 $mean（$($scored.Count) 次可评）   不可读 $unreadable 条"
Write-Output "展示来源   常规候选 $($direct.Count) 次   侧栏后打开 $($side.Count) 次   其他 $($shown.Count-$direct.Count-$side.Count) 次"
$records | Where-Object {$_.时机 -ne '未展示' -or $_.行为 -ne '无操作证据' -or $_.评价 -ne '未评价'} |
    Group-Object 时机,行为,评价 | Sort-Object Count -Descending | ForEach-Object {
        $row=$_.Group[0]
        Write-Output "$($row.时机)   $($row.行为)   $($row.评价)   $($_.Count) 次"
    }
foreach($kind in '草稿','答后'){
    $sample=@($records|Where-Object 入口 -eq $kind)
    foreach($pair in @('请求','客户端返回'),@('客户端返回','校验开始'),@('校验开始','校验通过'),@('待展示','展示'),@('侧栏','展示'),@('请求','取消')){
        $a,$b=$pair
        $ms=@(foreach($row in $sample){
            if($row.阶段.ContainsKey($a) -and $row.阶段.ContainsKey($b) -and $row.阶段[$b] -ge $row.阶段[$a]){$row.阶段[$b]-$row.阶段[$a]}
        })
        if(!$ms.Count){continue}
        $sorted=@($ms|Sort-Object)
        $median=($sorted[[math]::Floor(($sorted.Count-1)/2)]+$sorted[[math]::Floor($sorted.Count/2)])/2
        $segment=if($a -eq '侧栏'){'侧栏 → 打开（含人为等待）'}else{"$a → $b"}
        Write-Output "$kind   $segment   $($ms.Count) 次   中位 $median ms   最长 $($sorted[-1]) ms"
    }
}
$records | Group-Object 入口,最近事件,线索 | Sort-Object Count -Descending | ForEach-Object {
    $row=$_.Group[0]
    Write-Output "$($row.入口)   $($row.最近事件)   $($_.Count) 次   $($row.线索)"
}
