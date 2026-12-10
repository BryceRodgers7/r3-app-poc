<#
.SYNOPSIS
Log every GPU engine's use, once a second, for the app and for all programs.

.DESCRIPTION
Reads Windows' "GPU Engine" performance counters (the numbers behind Task
Manager's GPU graphs) and writes one CSV row per GPU engine per second:

    time,adapter,engine,all_pct,app_pct

  time     local time, HH:mm:ss
  adapter  the GPU's name, as Windows reports it (e.g. "NVIDIA RTX A1000")
  engine   engine type and number, e.g. 3d_0, videodecode_1, copy_5
  all_pct  that engine's use by all programs, in percent
  app_pct  its use by the app's processes (names starting with -Process)

Rows where all_pct is under 0.5% are left out. Each GPU engine is its own
row, so a GPU with two video-decode engines has two videodecode rows.

By default the script waits for the app to start, then logs until the app
exits or -Seconds have passed. Every 10 s it prints a summary line: each
GPU's drawing (3d) engine for all programs and the app, and the app's
video decoding summed over that GPU's decode engines.

Used for docs/NDI_OPEN_BUGS.md section 10 (feeds falling behind when the
GPU that decodes them is overloaded).

.EXAMPLE
From the MSYS2 UCRT64 terminal, in the repository folder, before starting
the app in another terminal:

    powershell -NoProfile -ExecutionPolicy Bypass -File tools/gpu_engine_log.ps1

.EXAMPLE
Log to a chosen file, for at most 10 minutes, without waiting for the app:

    powershell -NoProfile -ExecutionPolicy Bypass -File tools/gpu_engine_log.ps1 -Out C:\SportsReplay\logs\gpu.csv -Seconds 600 -NoWait
#>
param(
    # Stop after this many seconds of logging.
    [int]$Seconds = 3600,
    # The app's processes: every process whose name starts with this.
    [string]$Process = 'python',
    # The CSV file. Default: gpu_engines_<date-time>.csv in the current folder.
    [string]$Out = '',
    # Start logging at once instead of waiting for the app to start.
    [switch]$NoWait
)

$ErrorActionPreference = 'Stop'
if (-not $Out) { $Out = Join-Path (Get-Location) ("gpu_engines_{0}.csv" -f (Get-Date -Format 'yyyyMMdd-HHmmss')) }

# The counters name each GPU only by its LUID. Windows' D3DKMT calls give the
# LUID-to-name mapping (D3DKMT_ADAPTERREGISTRYINFO.AdapterString).
Add-Type -TypeDefinition @'
using System; using System.Collections.Generic; using System.Runtime.InteropServices;
public static class GpuEngineLogNames {
    [StructLayout(LayoutKind.Sequential)] struct LUID { public uint LowPart; public int HighPart; }
    [StructLayout(LayoutKind.Sequential)] struct ADAPTERINFO { public uint hAdapter; public LUID AdapterLuid; public uint NumOfSources; public int bPrecisePresentRegionsPreferred; }
    [StructLayout(LayoutKind.Sequential)] struct ENUMADAPTERS2 { public uint NumAdapters; public IntPtr pAdapters; }
    [StructLayout(LayoutKind.Sequential)] struct QUERYADAPTERINFO { public uint hAdapter; public int Type; public IntPtr pPrivateDriverData; public uint PrivateDriverDataSize; }
    [StructLayout(LayoutKind.Sequential)] struct CLOSEADAPTER { public uint hAdapter; }
    [DllImport("gdi32.dll")] static extern int D3DKMTEnumAdapters2(ref ENUMADAPTERS2 p);
    [DllImport("gdi32.dll")] static extern int D3DKMTQueryAdapterInfo(ref QUERYADAPTERINFO p);
    [DllImport("gdi32.dll")] static extern int D3DKMTCloseAdapter(ref CLOSEADAPTER p);
    const int KMTQAITYPE_ADAPTERREGISTRYINFO = 8;
    const int REGISTRY_INFO_BYTES = 4 * 260 * 2;  // four WCHAR[MAX_PATH]; AdapterString first

    // Keys are "luid_0x<high>_0x<low>", as in the counters' instance names.
    public static Dictionary<string, string> Get() {
        var names = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        var e = new ENUMADAPTERS2();
        if (D3DKMTEnumAdapters2(ref e) != 0 || e.NumAdapters == 0) return names;
        int size = Marshal.SizeOf(typeof(ADAPTERINFO));
        e.pAdapters = Marshal.AllocHGlobal(size * (int)e.NumAdapters);
        try {
            if (D3DKMTEnumAdapters2(ref e) != 0) return names;
            for (int i = 0; i < e.NumAdapters; i++) {
                var a = (ADAPTERINFO)Marshal.PtrToStructure(new IntPtr(e.pAdapters.ToInt64() + i * size), typeof(ADAPTERINFO));
                string key = String.Format("luid_0x{0:x8}_0x{1:x8}", (uint)a.AdapterLuid.HighPart, a.AdapterLuid.LowPart);
                IntPtr buf = Marshal.AllocHGlobal(REGISTRY_INFO_BYTES);
                try {
                    var q = new QUERYADAPTERINFO { hAdapter = a.hAdapter, Type = KMTQAITYPE_ADAPTERREGISTRYINFO, pPrivateDriverData = buf, PrivateDriverDataSize = (uint)REGISTRY_INFO_BYTES };
                    if (D3DKMTQueryAdapterInfo(ref q) == 0) names[key] = Marshal.PtrToStringUni(buf);
                } finally { Marshal.FreeHGlobal(buf); }
                var c = new CLOSEADAPTER { hAdapter = a.hAdapter };
                D3DKMTCloseAdapter(ref c);
            }
        } finally { Marshal.FreeHGlobal(e.pAdapters); }
        return names;
    }
}
'@

$adapterNames = @{}
try {
    $found = [GpuEngineLogNames]::Get()
    foreach ($k in $found.Keys) { $adapterNames[$k.ToLower()] = ($found[$k] -replace ',', ' ').Trim() }
} catch {
    Write-Warning "could not read GPU names ($($_.Exception.Message)); using LUIDs"
}

function Get-AppPids { @(Get-Process "$Process*" -ErrorAction SilentlyContinue | ForEach-Object { $_.Id }) }

if (-not $NoWait -and -not (Get-AppPids)) {
    Write-Host "waiting for a '$Process*' process to start (Ctrl+C to stop)..."
    while (-not (Get-AppPids)) { Start-Sleep -Milliseconds 500 }
}

$Out = [System.IO.Path]::GetFullPath($Out)
$utf8 = New-Object System.Text.UTF8Encoding $false  # no byte-order mark
[System.IO.File]::WriteAllText($Out, "time,adapter,engine,all_pct,app_pct`r`n", $utf8)
Write-Host "logging to $Out"
foreach ($l in ($adapterNames.Keys | Sort-Object)) { Write-Host "  GPU $($adapterNames[$l]) ($l)" }

$pattern = 'pid_(\d+)_(luid_0x[0-9a-f]+_0x[0-9a-f]+)_phys_\d+_eng_(\d+)_engtype_(.+)$'
$window = @{}; $windowSamples = 0
$started = Get-Date
while (((Get-Date) - $started).TotalSeconds -lt $Seconds) {
    $pids = Get-AppPids
    if (-not $pids -and -not $NoWait) { Write-Host "the app has exited; stopping"; break }
    $set = Get-Counter '\GPU Engine(*)\Utilization Percentage' -ErrorAction SilentlyContinue
    if (-not $set) { Start-Sleep -Milliseconds 200; continue }
    $time = $set.Timestamp.ToString('HH:mm:ss')
    $all = @{}; $app = @{}
    foreach ($c in $set.CounterSamples) {
        if ($c.InstanceName -notmatch $pattern) { continue }
        $luid = $matches[2].ToLower()
        $name = if ($adapterNames.ContainsKey($luid)) { $adapterNames[$luid] } else { $luid }
        $key = "$name,$($matches[4])_$($matches[3])"
        $all[$key] = [double]$all[$key] + $c.CookedValue
        if ($pids -contains [int]$matches[1]) { $app[$key] = [double]$app[$key] + $c.CookedValue }
    }
    $rows = foreach ($k in ($all.Keys | Sort-Object)) {
        if ($all[$k] -ge 0.5) { '{0},{1},{2:0.0},{3:0.0}' -f $time, $k, $all[$k], [double]$app[$k] }
    }
    if ($rows) { [System.IO.File]::AppendAllLines($Out, [string[]]@($rows), $utf8) }

    # Running sums for the 10 s summary line.
    foreach ($k in $all.Keys) {
        $w = if ($window.ContainsKey($k)) { $window[$k] } else { @(0.0, 0.0) }
        $window[$k] = @(($w[0] + $all[$k]), ($w[1] + [double]$app[$k]))
    }
    $windowSamples++
    if ($windowSamples -ge 10) {
        $parts = foreach ($gpu in ($window.Keys | ForEach-Object { ($_ -split ',', 2)[0] } | Sort-Object -Unique)) {
            # Skip idle adapters (Windows' software and remote-display ones).
            $busy = ($window.Keys | Where-Object { $_ -like "$gpu,*" } | ForEach-Object { $window[$_][0] } | Measure-Object -Sum).Sum / $windowSamples
            if ($busy -lt 0.5) { continue }
            $d3 = $window.Keys | Where-Object { $_ -like "$gpu,3d_*" }
            $vd = $window.Keys | Where-Object { $_ -like "$gpu,videodecode_*" }
            $d3All = ($d3 | ForEach-Object { $window[$_][0] } | Measure-Object -Sum).Sum / $windowSamples
            $d3App = ($d3 | ForEach-Object { $window[$_][1] } | Measure-Object -Sum).Sum / $windowSamples
            $vdApp = ($vd | ForEach-Object { $window[$_][1] } | Measure-Object -Sum).Sum / $windowSamples
            '{0}: 3D {1:0}% (app {2:0}%), app decode {3:0}%' -f $gpu, $d3All, $d3App, $vdApp
        }
        Write-Host ("{0}  {1}" -f $time, ($parts -join ' | '))
        $window = @{}; $windowSamples = 0
    }
}
Write-Host "done: $Out"
