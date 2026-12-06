# start-qwen4.ps1 - launch Qwen4-35B-A3B for the Bonsai harness
#
# Two ways to use it:
#   1. run by hand while experimenting
#   2. called by model_manager.py as the "qwen4" entry (same port, same protocol)
#
# Hard requirement: never two models loaded at once. On an 8 GB card Bonsai holds
# ~5.6 GB and Qwen4's main weights are 11 GB, so failing to evict the previous
# model is not a slowdown -- it is an OOM. Eviction therefore works by PORT and by
# process name, not by the MODELS dict: a server started by hand is not in that
# dict, and name-based eviction would leave it holding VRAM.
param(
    [int]$Ctx = 8192,
    [int]$CpuMoe = 0,
    [string]$Model = "D:\scripts\ai\models\qwen4-35b-a3b\Qwen4-35B-A3B-UD-IQ2_XXS-00001-of-00002.gguf",
    [int]$Port = 8090,
    # KV cache quantisation. pq2_0m is PrismML's ~2-bit cache: at 4096 context it
    # costs ~0.06 GB instead of f16's 0.5 GB. Verified present in this build
    # (ggml-cuda.dll exports dequantize_pq2_0m alongside dequantize_ptq1_0) and
    # accepted by llama-cli.
    #
    # The tradeoff is real: a quantised cache means the model reads its own recent
    # turns less precisely. That is survivable here because injected memory is
    # re-sent every turn and does not live in the cache -- but on a long
    # conversation early detail will blur. Drop to q8_0 if answers start
    # contradicting themselves.
    # q8_0, not pq2_0m: pq2_0m exists only in the PrismML fork, and this script
    # launches the mainline b13024 build.
    [string]$CacheType = "q8_0",
    [switch]$Status,
    [switch]$Stop,
    [switch]$NoEvict
)

$ErrorActionPreference = 'Continue'

# b13024 build. The prism binary cannot parse qwen4's vocabulary
# ("unknown pre-tokenizer type: 'qwen4'") even though it implements the
# architecture, so it is not usable here.
$Server = 'D:\scripts\ai\llama-new\bin\llama-server.exe'
$LogDir = 'D:\Tools\bonsai-agent\logs'
$AllPorts = @(8090, 8091, 8092)


function Get-VramUsedMB {
    try {
        $out = & nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits 2>$null
        if ($out) { return [int]($out | Select-Object -First 1) }
    } catch { }
    return -1
}

function Get-PortPid([int]$p) {
    try {
        $c = Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction Stop
        return [int]($c | Select-Object -First 1 -ExpandProperty OwningProcess)
    } catch {
        return 0
    }
}

function Evict-All([int]$Keep = 0) {
    $killed = @()
    $targets = @()

    foreach ($p in $AllPorts) {
        if ($p -eq $Keep) { continue }
        $owner = Get-PortPid $p
        if ($owner -gt 0) { $targets += $owner }
    }

    # catch servers on ports we did not enumerate
    $procs = Get-Process -Name 'llama-server' -ErrorAction SilentlyContinue
    if ($procs) {
        foreach ($pr in $procs) { $targets += $pr.Id }
    }

    $targets = $targets | Sort-Object -Unique
    foreach ($tid in $targets) {
        if ($tid -eq $PID) { continue }
        $pr = Get-Process -Id $tid -ErrorAction SilentlyContinue
        if ($pr) {
            $killed += ("PID {0} ({1})" -f $tid, $pr.ProcessName)
            Stop-Process -Id $tid -Force -ErrorAction SilentlyContinue
        }
    }
    return $killed
}

function Wait-VramRelease([int]$BaselineMB, [int]$TimeoutSec = 20) {
    # Give the driver time to reclaim. Without this the next load allocates while
    # the old blocks are still mapped and fails even though the process is gone.
    $deadline = (Get-Date).AddSeconds($TimeoutSec)
    $stable = 0
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Milliseconds 700
        $now = Get-VramUsedMB
        if ($BaselineMB -lt 0 -or $now -lt 0) {
            $stable++
        } elseif ($now -le ($BaselineMB + 200)) {
            $stable++
        } else {
            $stable = 0
        }
        if ($stable -ge 2) { break }
    }
    return (Get-VramUsedMB)
}


if ($Status) {
    $vram = Get-VramUsedMB
    Write-Host "VRAM used : $vram MiB"
    $loaded = @(Get-Process -Name 'llama-server' -ErrorAction SilentlyContinue)
    Write-Host "llama-server processes : $($loaded.Count)"
    $found = $false
    foreach ($p in $AllPorts) {
        $owner = Get-PortPid $p
        if ($owner -gt 0) {
            Write-Host "listening : port $p -> PID $owner"
            $found = $true
        }
    }
    if (-not $found) { Write-Host "listening : (none)" }
    exit 0
}

if ($Stop) {
    $before = Get-VramUsedMB
    $killed = Evict-All
    foreach ($k in $killed) { Write-Host "  stopped $k" }
    $after = Wait-VramRelease $before 15
    Write-Host "  VRAM $before -> $after MiB"
    exit 0
}


if (-not (Test-Path $Server)) {
    Write-Host "ERROR: llama-server not found at $Server"
    exit 2
}

$engram = $Model -replace '-00001-of-00002\.gguf$', '-00002-of-00002.gguf'
if (-not (Test-Path $Model)) {
    Write-Host "ERROR: model missing: $Model"
    exit 2
}
if (-not (Test-Path $engram)) {
    Write-Host "WARN: engram file not found next to the model:"
    Write-Host "      $engram"
    Write-Host "      Qwen4 needs it; the load will probably fail."
}


if (-not $NoEvict) {
    Write-Host "=== evicting any resident model ==="
    $baseline = Get-VramUsedMB
    Write-Host "  VRAM before: $baseline MiB"
    $killed = Evict-All
    if ($killed.Count -gt 0) {
        foreach ($k in $killed) { Write-Host "  stopped $k" }
    } else {
        Write-Host "  nothing listening"
    }
    $after = Wait-VramRelease $baseline 20
    Write-Host "  VRAM after : $after MiB"
    if ($after -gt 1500) {
        Write-Host "  WARNING: VRAM still high; something else holds the GPU."
        Write-Host "           The load may OOM. Close other GPU apps and retry."
    }
}


New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$log = Join-Path $LogDir "server-qwen4.log"

# Sampling values from Unsloth: low-bit Qwen4 quants loop without min-p and
# presence penalty. per_layer_token_embd=CPU keeps the 10.7 GB n-gram table in
# host memory and reads it lazily from disk -- that is what makes 8 GB viable.
$serverArgs = @(
    '-m', $Model,
    # Keep the MoE experts on the CPU side. Measured on this machine, same model
    # and prompts: without it 6,122 MB RAM / 7,681 MiB VRAM / 3.9-4.8 tok/s and
    # 0.4 GB free; with it 2,693 MB / 2,830 MiB / 9.3-21 tok/s and 8.4 GB free.
    # Every number improved. The experts become page-cache candidates, so the OS
    # evicts them to SSD under pressure while VRAM keeps what decode waits on.
    '-cmoe',
    # read engram rows from disk on demand instead of keeping them resident.
    # Requirement: mmap. -lzm auto only covers tensors above 4 GiB, and the
    # per-layer table is under that, so this has to be explicit.
    '-lzm', 'on',
    '-ot', 'per_layer_token_embd=CPU',
    '--load-mode', 'mmap',
    '-ngl', '99',
    '-fa', 'on',
    '-c', "$Ctx",
    '-ctk', $CacheType,
    '-ctv', $CacheType,
    '--host', '127.0.0.1',
    '--port', "$Port",
    '--alias', 'qwen4',
    '--jinja',
    '--no-warmup',
    '--temp', '1.0',
    '--top-p', '0.95',
    '--top-k', '20',
    '--min-p', '0.01',
    '--presence-penalty', '1.5'
)

# Deliberately no --mlock: locking weights in RAM turns a slow start into an
# outright OOM on a 16 GB machine and defeats the point of mmap.

if ($CpuMoe -gt 0) {
    $serverArgs += @('--n-cpu-moe', "$CpuMoe")
    Write-Host "  --n-cpu-moe $CpuMoe (MoE experts on CPU)"
}

Write-Host "=== starting Qwen4 ==="
Write-Host "  model : $([System.IO.Path]::GetFileName($Model))"
Write-Host "  ctx   : $Ctx  (KV cache: $CacheType)"
Write-Host "  port  : $Port"
Write-Host "  log   : $log"

$proc = Start-Process -FilePath $Server -ArgumentList $serverArgs `
    -RedirectStandardOutput $log -RedirectStandardError "$log.err" `
    -WindowStyle Hidden -PassThru
Write-Host "  PID   : $($proc.Id)"


# llama-server answers /health with 200 once the model is loaded, 503 before.
# Poll it rather than sleeping a fixed amount.
$deadline = (Get-Date).AddMinutes(10)
$ready = $false
while ((Get-Date) -lt $deadline) {
    Start-Sleep -Seconds 3
    if ($proc.HasExited) { break }
    try {
        $r = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/health" -TimeoutSec 3 -UseBasicParsing
        if ($r.StatusCode -eq 200) { $ready = $true; break }
    } catch {
    }
    $v = Get-VramUsedMB
    Write-Host "  loading... VRAM $v MiB"
}

if ($ready) {
    $v = Get-VramUsedMB
    Write-Host "  READY on http://127.0.0.1:$Port  (VRAM $v MiB)"
    exit 0
}

if ($proc.HasExited) {
    Write-Host "  FAILED: process exited"
    if ($CacheType -ne "f16") {
        Write-Host ""
        Write-Host "  If the log above mentions cache type or quant, retry with a"
        Write-Host "  conservative cache and the same other settings:"
        Write-Host "    start-qwen4.ps1 -Ctx $Ctx -CacheType q8_0"
        Write-Host "    start-qwen4.ps1 -Ctx $Ctx -CacheType f16"
    }
} else {
    Write-Host "  TIMEOUT: not ready within 10 minutes (it may still be loading)"
}
Write-Host "  --- last lines of $log.err ---"
if (Test-Path "$log.err") {
    Get-Content "$log.err" -Tail 15 | ForEach-Object { Write-Host "  $_" }
}
exit 3
