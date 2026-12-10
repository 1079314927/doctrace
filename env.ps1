# DocTrace Spike 环境变量
# 用法：在项目根目录执行  . .\env.ps1  （注意前面是一个点加一个空格）
$env:HF_HOME = "D:\models\hf"
$env:MODELSCOPE_CACHE = "D:\models\modelscope"
$env:HF_ENDPOINT = "https://hf-mirror.com"
Write-Host "HF_HOME =" $env:HF_HOME
Write-Host "MODELSCOPE_CACHE =" $env:MODELSCOPE_CACHE
