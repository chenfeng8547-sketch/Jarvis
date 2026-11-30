param(
    [ValidateSet('open','inspect','click','calculate')] [string]$Action
)
$App = $env:JARVIS_DESKTOP_APP
$Value = $env:JARVIS_DESKTOP_VALUE
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
trap {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
$aliases = @{ '文件管理器'='资源管理器'; '文件资源管理器'='资源管理器' }
if ($aliases.ContainsKey($App)) { $App = $aliases[$App] }
if ($Action -eq 'open' -and $App -eq '资源管理器') {
    Start-Process explorer.exe
    '已请求打开资源管理器。'
    exit
}
if ($Action -in 'open','calculate') {
    $matches = @(Get-StartApps | Where-Object Name -EQ $App)
    if ($matches.Count -ne 1) { throw "请使用开始菜单里唯一的应用名称：$App" }
    if ($Action -eq 'open') {
        Start-Process explorer.exe -ArgumentList ('shell:AppsFolder\' + $matches[0].AppID)
        "已请求打开$App。"
        exit
    }
}
Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes
$root = [Windows.Automation.AutomationElement]::RootElement
$children = [Windows.Automation.TreeScope]::Children
$descendants = [Windows.Automation.TreeScope]::Descendants
function Get-AppWindow {
    @($root.FindAll($children,[Windows.Automation.Condition]::TrueCondition) |
        Where-Object { -not $_.Current.IsOffscreen -and $_.Current.Name -eq $App })
}
function Invoke-Control($control) {
    if (-not $control.Current.IsEnabled -or $control.Current.IsOffscreen) { throw '控件当前不可用。' }
    $control.GetCurrentPattern([Windows.Automation.InvokePattern]::Pattern).Invoke()
}
$windows = @(Get-AppWindow)
if ($Action -eq 'calculate' -and $windows.Count -eq 0) {
    Start-Process explorer.exe -ArgumentList ('shell:AppsFolder\' + $matches[0].AppID)
    for ($attempt=0; $attempt -lt 30 -and $windows.Count -eq 0; $attempt++) {
        Start-Sleep -Milliseconds 200
        $windows = @(Get-AppWindow)
    }
}
if ($windows.Count -ne 1) { throw "需要一个标题为「$App」的可见窗口，当前找到 $($windows.Count) 个。" }
$window = $windows[0]
if ($Action -eq 'calculate') {
    function Find-ById($id) {
        $condition = [Windows.Automation.PropertyCondition]::new(
            [Windows.Automation.AutomationElement]::AutomationIdProperty,$id)
        $element = $window.FindFirst($descendants,$condition)
        if (-not $element) { throw '请将计算器切换到标准模式。' }
        $element
    }
    $operators = @{ '+'='plusButton'; '-'='minusButton'; '*'='multiplyButton'; '/'='divideButton' }
    $ids = foreach ($ch in $Value.ToCharArray()) {
        $key = [string]$ch
        if ($key -match '^[0-9]$') { "num${key}Button" }
        elseif ($operators.ContainsKey($key)) { $operators[$key] }
        else { throw '不支持的运算符。' }
    }
    $buttons = foreach ($id in @('clearButton') + @($ids) + @('equalButton')) { Find-ById $id }
    foreach ($button in $buttons) {
        Invoke-Control $button
        Start-Sleep -Milliseconds 100
    }
    (Find-ById 'CalculatorResults').Current.Name
    exit
}
$buttons = @($window.FindAll($descendants,[Windows.Automation.Condition]::TrueCondition) |
    Where-Object { $_.Current.Name -and -not $_.Current.IsOffscreen -and
        $_.Current.IsEnabled -and $_.GetSupportedPatterns().Id -contains [Windows.Automation.InvokePattern]::Pattern.Id })
if ($Action -eq 'inspect') {
    $names = @($buttons | ForEach-Object { $_.Current.Name } | Select-Object -Unique -First 25)
    if ($names.Count) { $names -join '、' } else { '没有找到可点击的控件。' }
} else {
    $targets = @($buttons | Where-Object { $_.Current.Name -eq $Value })
    if ($targets.Count -ne 1) { throw "需要一个名称为「$Value」的控件，当前找到 $($targets.Count) 个。" }
    Invoke-Control $targets[0]
    "已点击「$Value」。"
}
