<#
.SYNOPSIS
  Kessel installer for Windows 11: a themed window by default, plain console with -Yes / -DryRun / -NoGui.

.DESCRIPTION
  Same choices as install.py on Omarchy: Auto or Manual, OCR languages, agent picker, optional tray icon (the
  Windows counterpart of the bar widget), a summary before anything changes, Lite uninstall and Purge.
  Run from a clone it installs that clone; downloaded on its own it fetches the source zip of -Ref.
  Every command is shown before it runs.
#>
param(
    [switch]$Yes, [switch]$Manual, [switch]$DryRun, [switch]$NoGui,
    [string[]]$Harness = @(), [string[]]$OcrLang = @(),
    [switch]$NoDeps, [switch]$Tray, [switch]$NoTray,
    [switch]$Uninstall, [switch]$Purge,
    [string]$Ref = "main", [string]$Lang = "",
    [string]$DataDir = ""
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

$DefaultDataDir = Join-Path $env:LOCALAPPDATA "kessel"
if (-not $DataDir) { $DataDir = $DefaultDataDir }
$VenvDir = Join-Path $DataDir "venv"
$BinDir = Join-Path $DataDir "bin"
$KesselExe = Join-Path $VenvDir "Scripts\kessel.exe"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
if ($Purge) { $Uninstall = $true }
# `powershell -File` hands over "a,b" as one string.
$Harness = @($Harness | ForEach-Object { $_ -split "," } | Where-Object { $_ })
$OcrLang = @($OcrLang | ForEach-Object { $_ -split "," } | Where-Object { $_ })

if (-not $Lang) { $Lang = (Get-UICulture).Name }
$Es = $Lang -like "es*"
function T([string]$en, [string]$sp) { if ($script:Es) { $sp } else { $en } }

# ---------------------------------------------------------------- detection

$HarnessNames = @("claude", "opencode", "codex", "antigravity", "hermes")
$HarnessTitles = @{ claude = "Claude Code"; opencode = "OpenCode"; codex = "Codex"; antigravity = "Antigravity"; hermes = "Hermes" }

# Mirrors setup_cmd.harness_table(): present when its config folder exists or its program is on PATH.
function Get-HarnessRoot([string]$name) {
    $profileDir = $env:USERPROFILE
    switch ($name) {
        "claude" { if ($env:CLAUDE_CONFIG_DIR) { $env:CLAUDE_CONFIG_DIR } else { Join-Path $profileDir ".claude" } }
        "opencode" { if ($env:XDG_CONFIG_HOME) { Join-Path $env:XDG_CONFIG_HOME "opencode" } else { Join-Path $profileDir ".config\opencode" } }
        "codex" { if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $profileDir ".codex" } }
        "antigravity" { Join-Path $profileDir ".gemini" }
        "hermes" { if ($env:HERMES_HOME) { $env:HERMES_HOME } else { Join-Path $profileDir ".hermes" } }
    }
}

function Get-Harnesses {
    @($HarnessNames | Where-Object { (Test-Path (Get-HarnessRoot $_)) -or (Get-Command $_ -ErrorAction SilentlyContinue) })
}

# Kept identical to install.py OCR_LANG_NAMES (a unit test compares them).
$OcrNames = @{}
("english:eng ingles:eng en:eng spanish:spa espanol:spa castellano:spa es:spa german:deu aleman:deu deutsch:deu de:deu " +
 "french:fra frances:fra francais:fra fr:fra portuguese:por portugues:por pt:por italian:ita italiano:ita it:ita " +
 "dutch:nld holandes:nld neerlandes:nld nederlands:nld nl:nld polish:pol polaco:pol polski:pol pl:pol russian:rus ruso:rus ru:rus " +
 "japanese:jpn japones:jpn ja:jpn korean:kor coreano:kor ko:kor chinese:chi_sim chino:chi_sim zh:chi_sim mandarin:chi_sim " +
 "cantonese:chi_tra arabic:ara arabe:ara ar:ara turkish:tur turco:tur tr:tur swedish:swe sueco:swe svenska:swe sv:swe " +
 "norwegian:nor noruego:nor norsk:nor no:nor nb:nor danish:dan danes:dan dansk:dan da:dan finnish:fin finlandes:fin suomi:fin fi:fin " +
 "czech:ces checo:ces cestina:ces cs:ces ukrainian:ukr ucraniano:ukr uk:ukr catalan:cat catala:cat ca:cat " +
 "galician:glg gallego:glg galego:glg gl:glg basque:eus euskera:eus vasco:eus eu:eus greek:ell griego:ell el:ell " +
 "hebrew:heb hebreo:heb he:heb hindi:hin hi:hin vietnamese:vie vietnamita:vie vi:vie thai:tha tailandes:tha th:tha " +
 "indonesian:ind indonesio:ind id:ind romanian:ron rumano:ron ro:ron hungarian:hun hungaro:hun magyar:hun hu:hun").Split(" ") |
    ForEach-Object { $k, $v = $_.Split(":"); $OcrNames[$k] = $v }

function Resolve-OcrLang([string]$raw) {
    $norm = $raw.Trim().ToLowerInvariant().Normalize([Text.NormalizationForm]::FormKD) -replace "\p{Mn}", ""
    if ($OcrNames.ContainsKey($norm)) { return $OcrNames[$norm] }
    if ($norm -cmatch "^[a-z]{3}(_[a-z]{3,4})?$") { return $norm }
    return $null
}

function Get-DetectedOcrLang {
    $code = (Get-Culture).TwoLetterISOLanguageName
    if ($OcrNames.ContainsKey($code)) { $OcrNames[$code] } else { "eng" }
}

function Get-OcrLangList($extra) {
    @(@(Get-DetectedOcrLang) + "eng" + @($extra) | Where-Object { $_ } | Select-Object -Unique)
}

function Find-Python {
    $candidates = @()
    foreach ($v in "313", "312", "311") {
        $candidates += Join-Path $env:LOCALAPPDATA "Programs\Python\Python$v\python.exe"
        $candidates += Join-Path $env:ProgramFiles "Python$v\python.exe"
    }
    $candidates += @(Get-Command python.exe -All -ErrorAction SilentlyContinue | ForEach-Object { $_.Source })
    foreach ($path in $candidates) {
        # WindowsApps\python.exe is the Microsoft Store stub, not Python.
        if (-not $path -or $path -like "*\WindowsApps\*" -or -not (Test-Path $path)) { continue }
        $ok = & $path -c "import sys; print(sys.version_info >= (3, 11))" 2>$null
        if ($ok -eq "True") { return $path }
    }
    return $null
}

function Find-TesseractDir {
    $cmd = Get-Command tesseract.exe -ErrorAction SilentlyContinue
    if ($cmd) { return Split-Path $cmd.Source }
    foreach ($dir in (Join-Path $env:ProgramFiles "Tesseract-OCR"), (Join-Path $env:LOCALAPPDATA "Programs\Tesseract-OCR")) {
        if (Test-Path (Join-Path $dir "tesseract.exe")) { return $dir }
    }
    return $null
}

function Test-VCRedist {
    $key = "HKLM:\SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\x64"
    (Get-ItemProperty $key -ErrorAction SilentlyContinue).Installed -eq 1
}

function Test-Admin {
    ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole("Administrators")
}

function Get-NormalizedPath([string]$path) {
    if (-not $path) { return "" }
    $full = [IO.Path]::GetFullPath($path)
    $root = [IO.Path]::GetPathRoot($full)
    if ($root -and $full.Length -gt $root.Length) { $full = $full.TrimEnd([char[]]@('\', '/')) }
    return $full
}

function Test-SamePath([string]$a, [string]$b) {
    return [string]::Equals((Get-NormalizedPath $a), (Get-NormalizedPath $b), [StringComparison]::OrdinalIgnoreCase)
}

function Test-ProtectedPath([string]$path) {
    $p = Get-NormalizedPath $path
    if (-not $p) { return $true }
    $root = [IO.Path]::GetPathRoot($p)
    if ($root -and (Test-SamePath $p $root)) { return $true }
    $sep = [IO.Path]::DirectorySeparatorChar
    foreach ($raw in @($env:USERPROFILE, $env:LOCALAPPDATA, $env:APPDATA)) {
        if (-not $raw) { continue }
        $v = Get-NormalizedPath $raw
        if (Test-SamePath $p $v) { return $true }
        $prefix = $p.TrimEnd([char[]]@('\', '/')) + $sep
        if ($v.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)) { return $true }
    }
    return $false
}

function Test-KesselDataDir([string]$dir) {
    if (Test-SamePath $dir $DefaultDataDir) { return $true }
    if (-not (Test-Path -LiteralPath $dir -PathType Container)) { return $false }
    if (Test-Path -LiteralPath (Join-Path $dir ".kessel-install") -PathType Leaf) { return $true }
    if (Test-Path -LiteralPath (Join-Path $dir "engram.db") -PathType Leaf) { return $true }
    if ((Test-Path -LiteralPath (Join-Path $dir "venv\pyvenv.cfg") -PathType Leaf) -and
        (Test-Path -LiteralPath (Join-Path $dir "venv\Scripts\kessel.exe") -PathType Leaf)) { return $true }
    return $false
}

function Test-EmptyDir([string]$dir) {
    if (-not (Test-Path -LiteralPath $dir -PathType Container)) { return $false }
    return ($null -eq (Get-ChildItem -LiteralPath $dir -Force -ErrorAction SilentlyContinue | Select-Object -First 1))
}

function Initialize-KesselDataDir {
    if (-not (Test-SamePath $DataDir $DefaultDataDir)) {
        if (Test-ProtectedPath $DataDir) { throw "refusing to use protected path as -DataDir: $DataDir" }
        if (Test-Path -LiteralPath $DataDir) {
            if (-not (Test-Path -LiteralPath $DataDir -PathType Container)) { throw "refusing to use ${DataDir}: not a folder" }
            if (-not (Test-EmptyDir $DataDir) -and -not (Test-KesselDataDir $DataDir)) {
                throw "refusing to use ${DataDir}: it is not empty and is not a Kessel folder"
            }
        }
    }
    New-Item -ItemType Directory -Force -Path $DataDir | Out-Null
    Set-Content -LiteralPath (Join-Path $DataDir ".kessel-install") -Value "kessel" -Encoding ASCII
}

# ---------------------------------------------------------------- running things

$script:Pump = { Start-Sleep -Milliseconds 40 }   # the window replaces this so it keeps painting
$script:Log = { param($text) Write-Host $text }

function Format-Arg([string]$a) {
    if ($a -notmatch '[\s"]') { return $a }
    '"' + (($a -replace '(\\*)"', '$1$1\"') -replace '(\\+)$', '$1$1') + '"'
}

function Invoke-Tool([string]$exe, [string[]]$arguments) {
    $info = New-Object Diagnostics.ProcessStartInfo
    $info.FileName = $exe
    $info.Arguments = ($arguments | ForEach-Object { Format-Arg $_ }) -join " "
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardInput = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $info.StandardOutputEncoding = [Text.Encoding]::UTF8
    $info.StandardErrorEncoding = [Text.Encoding]::UTF8
    $info.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8"
    $p = [Diagnostics.Process]::Start($info)
    $p.StandardInput.Close()
    $out = $p.StandardOutput.ReadToEndAsync()
    $err = $p.StandardError.ReadToEndAsync()
    while (-not $p.HasExited) { & $script:Pump }
    $text = ($out.Result + $err.Result).Trim()
    if ($text) { & $script:Log $text }
    # winget: "already installed, no newer version" is not a failure.
    if ($p.ExitCode -ne 0 -and $p.ExitCode -ne -1978335189) { throw "$(Split-Path $exe -Leaf) failed (exit $($p.ExitCode))" }
    return $text
}

function Save-Url([string]$url, [string]$target) {
    $client = New-Object Net.WebClient
    $task = $client.DownloadFileTaskAsync($url, $target)
    while (-not $task.IsCompleted) { & $script:Pump }
    if ($task.IsFaulted) { throw "download failed: $url ($($task.Exception.InnerException.Message))" }
}

function New-Step([string]$label, [string]$shown, [scriptblock]$action) {
    [pscustomobject]@{ Label = $label; Shown = $shown; Action = $action }
}

function Winget-Step([string]$label, [string]$id) {
    $wingetArgs = @("install", "--id", $id, "--exact", "--silent", "--accept-package-agreements",
        "--accept-source-agreements", "--disable-interactivity")
    $action = {
        $winget = Get-Command winget.exe -ErrorAction SilentlyContinue
        if (-not $winget) { throw "winget is missing: install 'App Installer' from the Microsoft Store and retry" }
        Invoke-Tool $winget.Source $wingetArgs | Out-Null
    }.GetNewClosure()
    New-Step $label "winget $($wingetArgs -join ' ')" $action
}

# ---------------------------------------------------------------- PATH, tray

function Get-UserPathState {
    $key = [Microsoft.Win32.Registry]::CurrentUser.OpenSubKey("Environment", $false)
    if (-not $key) { return @{ Value = ""; Kind = [Microsoft.Win32.RegistryValueKind]::ExpandString } }
    try {
        $raw = $key.GetValue("Path", "", [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames)
        $kind = $key.GetValueKind("Path")
        if ($kind -ne [Microsoft.Win32.RegistryValueKind]::String -and $kind -ne [Microsoft.Win32.RegistryValueKind]::ExpandString) {
            $kind = [Microsoft.Win32.RegistryValueKind]::ExpandString
        }
        return @{ Value = [string]$raw; Kind = $kind }
    }
    catch {
        return @{ Value = ""; Kind = [Microsoft.Win32.RegistryValueKind]::ExpandString }
    }
    finally {
        $key.Close()
    }
}

function Set-UserPathState([string]$value, $kind) {
    if ($null -eq $kind -or ($kind -ne [Microsoft.Win32.RegistryValueKind]::String -and $kind -ne [Microsoft.Win32.RegistryValueKind]::ExpandString)) {
        $kind = [Microsoft.Win32.RegistryValueKind]::ExpandString
    }
    $key = [Microsoft.Win32.Registry]::CurrentUser.CreateSubKey("Environment")
    try { $key.SetValue("Path", $value, $kind) }
    finally { $key.Close() }
}

function Get-UserPathParts {
    $state = Get-UserPathState
    @(([string]$state.Value -split ";") | Where-Object { $_ })
}

function Add-UserPath([string]$dir) {
    $state = Get-UserPathState
    $parts = @(([string]$state.Value -split ";") | Where-Object { $_ })
    if ($parts -notcontains $dir) {
        Set-UserPathState -value (($parts + $dir) -join ";") -kind $state.Kind
    }
}

function Remove-UserPath([string]$dir) {
    $state = Get-UserPathState
    $parts = @(([string]$state.Value -split ";") | Where-Object { $_ })
    if ($parts -contains $dir) {
        $kept = @($parts | Where-Object { $_ -ne $dir })
        Set-UserPathState -value ($kept -join ";") -kind $state.Kind
    }
}

$RunKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"

function Get-TrayScript { Join-Path $VenvDir "Lib\site-packages\kessel\adapters\windows\tray.ps1" }

function Get-TrayArguments {
    "--headless powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$(Get-TrayScript)`""
}

function Stop-VenvProcesses {
    # The tray, and any `kessel serve-mcp` an agent still has open, would keep files locked.
    Get-CimInstance Win32_Process | Where-Object {
        $_.ProcessId -ne $PID -and (
            ($_.ExecutablePath -and $_.ExecutablePath.StartsWith("$VenvDir\", "OrdinalIgnoreCase")) -or
            ($_.CommandLine -and $_.CommandLine -like "*-File*$VenvDir*tray.ps1*"))
    } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}

# ---------------------------------------------------------------- plans

function Get-SourceDir {
    if ($PSScriptRoot -and (Test-Path (Join-Path $PSScriptRoot "pyproject.toml"))) { return $PSScriptRoot }
    return $null
}

function Get-ZipUrl {
    if ($env:KESSEL_ZIP_URL) {
        $candidate = $env:KESSEL_ZIP_URL
        if ($candidate -match '(?i)^https://' -or
            $candidate -match '(?i)^http://localhost(:[0-9]+)?(/|$)' -or
            $candidate -match '(?i)^http://127\.0\.0\.1(:[0-9]+)?(/|$)') {
            return $candidate
        }
        throw "KESSEL_ZIP_URL must start with https://, http://localhost or http://127.0.0.1 (got '$candidate')"
    }
    "https://github.com/jcperdomoybarra/kessel/archive/$Ref.zip"
}

function Get-InstallSteps($choice) {
    $steps = @()
    $steps += New-Step (T "Prepare the folder" "Preparar la carpeta") "New-Item -ItemType Directory $DataDir + .kessel-install" { Initialize-KesselDataDir }
    $python = Find-Python
    if (-not $NoDeps) {
        if (-not $python) { $steps += Winget-Step (T "Install Python" "Instalar Python") "Python.Python.3.13" }
        if (-not (Find-TesseractDir)) { $steps += Winget-Step (T "Install Tesseract OCR" "Instalar Tesseract OCR") "UB-Mannheim.TesseractOCR" }
        if (-not (Test-VCRedist)) { $steps += Winget-Step (T "Install Visual C++ runtime" "Instalar Visual C++") "Microsoft.VCRedist.2015+.x64" }
        $tess = Find-TesseractDir
        if (-not $tess) { $tess = Join-Path $env:ProgramFiles "Tesseract-OCR" }
        foreach ($code in (Get-OcrLangList $choice.OcrLangs)) {
            $data = Join-Path $tess "tessdata\$code.traineddata"
            if (Test-Path $data) { continue }
            $url = "https://github.com/tesseract-ocr/tessdata_fast/raw/main/$code.traineddata"
            $action = {
                if (Test-Admin) {
                    $dir = Split-Path -Parent $data
                    if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Force -Path $dir | Out-Null }
                    Save-Url $url $data
                }
                else {
                    $worker = @'
$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
$dir = Split-Path -Parent '__DATA__'
if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Force -Path $dir | Out-Null }
$client = New-Object Net.WebClient
$client.DownloadFile('__URL__', '__DATA__')
'@
                    $worker = $worker.Replace('__URL__', ($url -replace "'", "''")).Replace('__DATA__', ($data -replace "'", "''"))
                    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($worker))
                    $proc = Start-Process powershell.exe -Verb RunAs -Wait -PassThru -WindowStyle Hidden -ArgumentList "-NoProfile", "-EncodedCommand", $encoded
                    if ($proc.ExitCode -ne 0) { throw "could not download $url as administrator (exit $($proc.ExitCode))" }
                }
                if (-not (Test-Path $data)) { throw "could not write $data (administrator permission is required)" }
            }.GetNewClosure()
            $steps += New-Step (T "OCR language: $code" "Idioma OCR: $code") "download $url -> $data" $action
        }
    }

    $source = Get-SourceDir
    if (-not $source) {
        $zipUrl = Get-ZipUrl
        $unpack = Join-Path $DataDir "src"
        $steps += New-Step (T "Download Kessel" "Descargar Kessel") "download $zipUrl -> $unpack" ({
            Initialize-KesselDataDir
            $zip = Join-Path $env:TEMP "kessel-src.zip"
            Save-Url $zipUrl $zip
            if (Test-Path -LiteralPath $unpack) {
                if ((Test-ProtectedPath $unpack) -or -not (Test-KesselDataDir $DataDir)) {
                    throw "refusing to remove ${unpack}: ${DataDir} is not a Kessel folder"
                }
                Remove-Item -LiteralPath $unpack -Recurse -Force
            }
            Expand-Archive $zip $unpack -Force
            Remove-Item $zip
        }.GetNewClosure())
    }

    if (-not (Test-Path (Join-Path $VenvDir "pyvenv.cfg"))) {
        $steps += New-Step (T "Create the private environment" "Crear el entorno privado") "python -m venv $VenvDir" {
            $py = Find-Python
            if (-not $py) { throw "Python 3.11+ not found" }
            Invoke-Tool $py @("-m", "venv", $VenvDir) | Out-Null
        }
    }

    $steps += New-Step (T "Install Kessel" "Instalar Kessel") "$VenvPython -m pip install `"<source>[windows]`"" {
        Stop-VenvProcesses
        $dir = Get-SourceDir
        if (-not $dir) {
            $dir = (Get-ChildItem (Join-Path $DataDir "src") -Directory | Select-Object -First 1).FullName
        }
        Invoke-Tool $VenvPython @("-m", "pip", "install", "--disable-pip-version-check", "$dir[windows]") | Out-Null
    }

    $steps += New-Step (T "Add the kessel command" "Añadir el comando kessel") "$BinDir\kessel.cmd + user PATH" {
        New-Item -ItemType Directory -Force $BinDir | Out-Null
        Set-Content (Join-Path $BinDir "kessel.cmd") '@"%~dp0..\venv\Scripts\kessel.exe" %* & if not exist "%~f0" ((goto) 2>nul & ver >nul) else call exit /b %%errorlevel%%' -Encoding ASCII
        Add-UserPath $BinDir
    }

    $names = @($choice.Harnesses)
    if ($names.Count) {
        $setupArgs = @("setup", "--no-deps")
        foreach ($n in $names) { $setupArgs += "--harness", $n }
        $setupAction = { Invoke-Tool $KesselExe $setupArgs | Out-Null }.GetNewClosure()
        if ($choice.Manual) {
            foreach ($n in $names) {
                $one = @("setup", "--no-deps", "--harness", $n)
                $steps += New-Step (T "Connect $($HarnessTitles[$n])" "Conectar $($HarnessTitles[$n])") "kessel $($one -join ' ')" ({ Invoke-Tool $KesselExe $one | Out-Null }.GetNewClosure())
            }
        }
        else { $steps += New-Step (T "Connect your agents" "Conectar tus agentes") "kessel $($setupArgs -join ' ')" $setupAction }
    }

    if ($choice.Tray) {
        $steps += New-Step (T "Add the tray icon" "Añadir el icono junto al reloj") "$RunKey\KesselTray + start now" {
            Set-ItemProperty $RunKey KesselTray "conhost.exe $(Get-TrayArguments)"
            Start-Process conhost.exe -ArgumentList (Get-TrayArguments) -WindowStyle Hidden
        }
    }

    $steps += New-Step (T "Check the install" "Comprobar la instalación") "kessel doctor" {
        $script:Doctor = Invoke-Tool $KesselExe @("doctor")
    }
    return $steps
}

function Get-UninstallProblem {
    if (Test-SamePath $DataDir $DefaultDataDir) { return $null }
    if (Test-ProtectedPath $DataDir) { return "refusing to use protected path as -DataDir: $DataDir" }
    if (Test-Path -LiteralPath $DataDir -PathType Leaf) { return "refusing to use ${DataDir}: not a folder" }
    if ((Test-Path -LiteralPath $DataDir -PathType Container) -and -not (Test-EmptyDir $DataDir) -and -not (Test-KesselDataDir $DataDir)) {
        return "refusing to remove files from ${DataDir}: it is not a Kessel folder"
    }
    return $null
}

function Get-UninstallSteps([bool]$purgeAll) {
    $reason = Get-UninstallProblem
    if ($reason) {
        return @(New-Step (T "Refuse to remove files" "No se puede quitar") $reason ({ throw $reason }.GetNewClosure()))
    }
    $cli = @("uninstall", "--yes", "--data-dir", $DataDir)
    if ($purgeAll) { $cli += "--purge" }
    $steps = @()
    $steps += New-Step (T "Close Kessel and its tray icon" "Cerrar Kessel y su icono") "Stop-Process (processes running from $VenvDir)" { Stop-VenvProcesses }
    if (Test-Path $KesselExe) {
        # Run through the base interpreter's view of the venv; files it holds open are removed by the next step.
        $steps += New-Step (T "Uninstall Kessel" "Desinstalar Kessel") "kessel $($cli -join ' ')" ({ Invoke-Tool $VenvPython (@("-m", "kessel.cli.main") + $cli) | Out-Null }.GetNewClosure())
    }
    $leftover = if ($purgeAll) { $DataDir } else { $VenvDir }
    $steps += New-Step (T "Remove remaining files" "Quitar los archivos restantes") "Remove-Item -Recurse $leftover" ({
        Remove-ItemProperty $RunKey KesselTray -ErrorAction SilentlyContinue
        Remove-UserPath $BinDir
        Remove-Item (Join-Path $BinDir "kessel.cmd") -Force -ErrorAction SilentlyContinue
        if (Test-Path -LiteralPath $leftover) {
            if (Test-ProtectedPath $leftover) { throw "refusing to remove protected path: $leftover" }
            $owned = Test-KesselDataDir $DataDir
            if (-not $owned -and (Test-EmptyDir $leftover)) { $owned = $true }
            if (-not $owned) { throw "refusing to remove ${leftover}: ${DataDir} is not a Kessel folder" }
            for ($i = 0; $i -lt 50 -and (Test-Path $leftover); $i++) {
                Remove-Item -LiteralPath $leftover -Recurse -Force -ErrorAction SilentlyContinue
                if (Test-Path $leftover) { Start-Sleep -Milliseconds 200 }
            }
        }
        if (Test-Path $leftover) { throw "some files are still in use in $leftover; close your agents and retry" }
    }.GetNewClosure())
    return $steps
}

function Get-Summary($choice) {
    $deps = @()
    if (-not $NoDeps) {
        if (-not (Find-Python)) { $deps += "Python" }
        if (-not (Find-TesseractDir)) { $deps += "Tesseract OCR" }
        if (-not (Test-VCRedist)) { $deps += "Visual C++" }
    }
    $agents = @($choice.Harnesses | ForEach-Object { $HarnessTitles[$_] }) -join ", "
    [ordered]@{
        (T "Mode" "Modo")            = $(if ($choice.Manual) { T "Manual (you confirm each step)" "Manual (confirmas cada paso)" } else { T "Automatic" "Automático" })
        (T "Folder" "Carpeta")       = $DataDir
        (T "Will install" "Se instalará") = $(if ($deps) { ($deps -join ", ") + (T " (Windows may ask for permission)" " (Windows puede pedirte permiso)") } else { T "Kessel only; the rest is already there" "Solo Kessel; lo demás ya está" })
        (T "Languages" "Idiomas")    = $(if ($NoDeps) { T "skipped" "omitidos" } else { (Get-OcrLangList $choice.OcrLangs) -join ", " })
        (T "Agents" "Agentes")       = $(if ($agents) { "$agents " + (T "(configs are backed up)" "(se guarda copia de su configuración)") } else { T "none" "ninguno" })
        (T "Tray icon" "Icono")      = $(if ($choice.Tray) { T "yes" "sí" } else { "no" })
    }
}

# ---------------------------------------------------------------- console

function Invoke-Console {
    if ($Uninstall) {
        $problem = Get-UninstallProblem
        if ($problem) { Write-Host "error: $problem" -ForegroundColor Red; exit 1 }
        $steps = @(Get-UninstallSteps ([bool]$Purge))
    }
    else {
        $codes = @()
        foreach ($raw in $OcrLang) {
            $code = Resolve-OcrLang $raw
            if (-not $code) { Write-Host "unknown -OcrLang '$raw' (try french, german, deu)"; exit 2 }
            $codes += $code
        }
        foreach ($n in $Harness) { if ($HarnessNames -notcontains $n) { Write-Host "unknown -Harness '$n' ($($HarnessNames -join ', '))"; exit 2 } }
        $agents = if ($Harness.Count) { $Harness } else { @(Get-Harnesses) }
        $choice = @{ Manual = [bool]$Manual; OcrLangs = $codes; Harnesses = $agents; Tray = [bool]($Tray -and -not $NoTray) }
        $summary = Get-Summary $choice
        foreach ($k in $summary.Keys) { Write-Host ("  {0,-14} {1}" -f $k, $summary[$k]) }
        $steps = @(Get-InstallSteps $choice)
    }
    if (-not $Yes -and -not $DryRun -and -not $Manual) {
        if ((Read-Host (T "Proceed? [y/N]" "¿Continuar? [y/N]")) -notmatch "^(y|s)") { Write-Host "Aborted."; exit 1 }
    }
    for ($i = 0; $i -lt $steps.Count; $i++) {
        Write-Host "`n[$($i + 1)/$($steps.Count)] $($steps[$i].Label)`n  > $($steps[$i].Shown)"
        if ($DryRun) { continue }
        if ($Manual -and (Read-Host (T "  Run this step? [Y/n]" "  ¿Ejecutar este paso? [Y/n]")) -match "^n") { Write-Host "  skipped"; continue }
        try { & $steps[$i].Action }
        catch { Write-Host "error: $($_.Exception.Message)" -ForegroundColor Red; exit 1 }
    }
    if ($DryRun) { Write-Host "`nDry run: nothing was changed." } else { Write-Host "`nDone." }
}

# ---------------------------------------------------------------- window

function Get-Theme {
    $light = (Get-ItemProperty "HKCU:\Software\Microsoft\Windows\CurrentVersion\Themes\Personalize" -ErrorAction SilentlyContinue).AppsUseLightTheme
    $dark = $light -eq 0
    $accent = "#0067C0"
    $raw = (Get-ItemProperty "HKCU:\Software\Microsoft\Windows\DWM" -ErrorAction SilentlyContinue).AccentColor
    if ($null -ne $raw) {
        $b = [BitConverter]::GetBytes([long]$raw)   # stored as ABGR
        $accent = "#{0:X2}{1:X2}{2:X2}" -f $b[0], $b[1], $b[2]
    }
    $r = [Convert]::ToInt32($accent.Substring(1, 2), 16); $g = [Convert]::ToInt32($accent.Substring(3, 2), 16); $bl = [Convert]::ToInt32($accent.Substring(5, 2), 16)
    $onAccent = if ((0.299 * $r + 0.587 * $g + 0.114 * $bl) -gt 150) { "#000000" } else { "#FFFFFF" }
    if ($dark) { @{ Dark = $true; Bg = "#202020"; Card = "#2B2B2B"; Line = "#3D3D3D"; Text = "#FFFFFF"; Dim = "#C5C5C5"; Button = "#333333"; Accent = $accent; OnAccent = $onAccent } }
    else { @{ Dark = $false; Bg = "#F3F3F3"; Card = "#FFFFFF"; Line = "#E0E0E0"; Text = "#1B1B1B"; Dim = "#5F5F5F"; Button = "#FBFBFB"; Accent = $accent; OnAccent = $onAccent } }
}

$WindowXaml = @'
<Window xmlns="http://schemas.microsoft.com/winfx/2006/xaml/presentation" xmlns:x="http://schemas.microsoft.com/winfx/2006/xaml"
        Width="800" Height="600" MinWidth="680" MinHeight="520" WindowStartupLocation="CenterScreen"
        FontFamily="Segoe UI Variable Text, Segoe UI" FontSize="14" Background="{Bg}" Foreground="{Text}" UseLayoutRounding="True">
  <Window.Resources>
    <Style TargetType="Button">
      <Setter Property="Foreground" Value="{Text}"/><Setter Property="Background" Value="{Button}"/><Setter Property="BorderBrush" Value="{Line}"/>
      <Setter Property="MinWidth" Value="100"/><Setter Property="Padding" Value="16,6"/><Setter Property="Margin" Value="8,0,0,0"/>
      <Setter Property="Template"><Setter.Value><ControlTemplate TargetType="Button">
        <Border x:Name="b" Background="{TemplateBinding Background}" BorderBrush="{TemplateBinding BorderBrush}" BorderThickness="1" CornerRadius="4" Padding="{TemplateBinding Padding}">
          <ContentPresenter HorizontalAlignment="Center" VerticalAlignment="Center"/></Border>
        <ControlTemplate.Triggers>
          <Trigger Property="IsMouseOver" Value="True"><Setter TargetName="b" Property="Opacity" Value="0.85"/></Trigger>
          <Trigger Property="IsKeyboardFocused" Value="True"><Setter TargetName="b" Property="BorderBrush" Value="{Text}"/></Trigger>
          <Trigger Property="IsEnabled" Value="False"><Setter TargetName="b" Property="Opacity" Value="0.4"/></Trigger>
        </ControlTemplate.Triggers></ControlTemplate></Setter.Value></Setter>
    </Style>
    <Style TargetType="CheckBox">
      <Setter Property="Foreground" Value="{Text}"/><Setter Property="Margin" Value="0,0,0,6"/>
      <Setter Property="Template"><Setter.Value><ControlTemplate TargetType="CheckBox">
        <Border x:Name="card" Background="{Card}" BorderBrush="{Line}" BorderThickness="1" CornerRadius="6" Padding="14,10">
          <DockPanel><Border x:Name="box" Width="20" Height="20" CornerRadius="4" BorderThickness="1" BorderBrush="{Dim}" Margin="0,0,14,0" VerticalAlignment="Center">
              <TextBlock x:Name="tick" Text="&#x2713;" Foreground="{OnAccent}" FontWeight="Bold" HorizontalAlignment="Center" VerticalAlignment="Center" Visibility="Hidden"/></Border>
            <ContentPresenter VerticalAlignment="Center"/></DockPanel></Border>
        <ControlTemplate.Triggers>
          <Trigger Property="IsChecked" Value="True"><Setter TargetName="box" Property="Background" Value="{Accent}"/><Setter TargetName="box" Property="BorderBrush" Value="{Accent}"/><Setter TargetName="tick" Property="Visibility" Value="Visible"/></Trigger>
          <Trigger Property="IsKeyboardFocused" Value="True"><Setter TargetName="card" Property="BorderBrush" Value="{Accent}"/></Trigger>
          <Trigger Property="IsEnabled" Value="False"><Setter TargetName="card" Property="Opacity" Value="0.55"/></Trigger>
        </ControlTemplate.Triggers></ControlTemplate></Setter.Value></Setter>
    </Style>
    <Style TargetType="RadioButton">
      <Setter Property="Foreground" Value="{Text}"/><Setter Property="Margin" Value="0,0,0,6"/>
      <Setter Property="Template"><Setter.Value><ControlTemplate TargetType="RadioButton">
        <Border x:Name="card" Background="{Card}" BorderBrush="{Line}" BorderThickness="1" CornerRadius="6" Padding="14,10">
          <DockPanel><Border x:Name="ring" Width="20" Height="20" CornerRadius="10" BorderThickness="1" BorderBrush="{Dim}" Margin="0,0,14,0" VerticalAlignment="Center"/>
            <ContentPresenter VerticalAlignment="Center"/></DockPanel></Border>
        <ControlTemplate.Triggers>
          <Trigger Property="IsChecked" Value="True"><Setter TargetName="ring" Property="BorderBrush" Value="{Accent}"/><Setter TargetName="ring" Property="BorderThickness" Value="6"/></Trigger>
          <Trigger Property="IsKeyboardFocused" Value="True"><Setter TargetName="card" Property="BorderBrush" Value="{Accent}"/></Trigger>
        </ControlTemplate.Triggers></ControlTemplate></Setter.Value></Setter>
    </Style>
  </Window.Resources>
  <DockPanel>
    <Border DockPanel.Dock="Bottom" Background="{Card}" BorderBrush="{Line}" BorderThickness="0,1,0,0" Padding="24,14">
      <StackPanel x:Name="Foot" Orientation="Horizontal" HorizontalAlignment="Right"/></Border>
    <StackPanel x:Name="Nav" DockPanel.Dock="Left" Width="170" Margin="10,14,0,0"/>
    <ScrollViewer VerticalScrollBarVisibility="Auto" Padding="24,12,24,16"><StackPanel x:Name="Page"/></ScrollViewer>
  </DockPanel>
</Window>
'@

function Invoke-Window {
    Add-Type -AssemblyName PresentationFramework, PresentationCore, WindowsBase
    Add-Type -Namespace KesselNative -Name Dwm -MemberDefinition '[DllImport("dwmapi.dll")] public static extern int DwmSetWindowAttribute(IntPtr hwnd, int attr, ref int value, int size);'
    $script:Theme = Get-Theme
    $xaml = $WindowXaml
    foreach ($key in "Bg", "Card", "Line", "Text", "Dim", "Button", "Accent", "OnAccent") { $xaml = $xaml.Replace("{$key}", $Theme[$key]) }
    $script:Win = [Windows.Markup.XamlReader]::Parse($xaml)
    $Win.Title = T "Kessel Setup" "Instalador de Kessel"
    $script:Nav = $Win.FindName("Nav"); $script:Page = $Win.FindName("Page"); $script:Foot = $Win.FindName("Foot")
    $Win.Add_SourceInitialized({
        $hwnd = (New-Object Windows.Interop.WindowInteropHelper $script:Win).Handle
        $on = [int]$script:Theme.Dark
        [void][KesselNative.Dwm]::DwmSetWindowAttribute($hwnd, 20, [ref]$on, 4)   # dark title bar
    })
    $script:Closed = $false
    $script:Busy = $false
    $Win.Add_Closing({ param($s, $e) $script:Closed = $true; $script:Answer = "cancel" })
    $script:Pump = {
        $frame = New-Object Windows.Threading.DispatcherFrame
        [void][Windows.Threading.Dispatcher]::CurrentDispatcher.BeginInvoke(
            [Windows.Threading.DispatcherPriority]::Background, [Action]{ $frame.Continue = $false }.GetNewClosure())
        [Windows.Threading.Dispatcher]::PushFrame($frame)
        Start-Sleep -Milliseconds 30
    }

    $script:State = @{ Manual = [bool]$Manual; DryRun = $false; Harnesses = $null; OcrLangs = @(); Extra = ""; Tray = [bool]($Tray -and -not $NoTray) }
    $found = @(Get-Harnesses)
    $State.Harnesses = if ($Harness.Count) { @($Harness) } else { $found }
    $State.OcrLangs = @($OcrLang | ForEach-Object { Resolve-OcrLang $_ } | Where-Object { $_ })
    $script:Found = $found

    if ($Uninstall) { Show-Uninstall } else { Show-Page 0 }
    [void]$Win.ShowDialog()
}

function Add-Text([string]$text, [double]$size = 14, [string]$color = "", [string]$weight = "Normal", [string]$margin = "0,0,0,10") {
    $t = New-Object Windows.Controls.TextBlock
    $t.Text = $text; $t.FontSize = $size; $t.TextWrapping = "Wrap"; $t.FontWeight = $weight; $t.Margin = $margin
    $t.Foreground = $(if ($color) { $color } else { $script:Theme.Text })
    [void]$script:Page.Children.Add($t)
    return $t
}

function Add-Heading([string]$title, [string]$sub) {
    $script:Page.Children.Clear()
    [void](Add-Text $title 24 "" "SemiBold" "0,0,0,2")
    if ($sub) { [void](Add-Text $sub 14 $script:Theme.Dim "Normal" "0,0,0,14") }
}

function New-Label([string]$title, [string]$detail) {
    $panel = New-Object Windows.Controls.StackPanel
    $a = New-Object Windows.Controls.TextBlock; $a.Text = $title; $a.TextWrapping = "Wrap"
    [void]$panel.Children.Add($a)
    if ($detail) {
        $b = New-Object Windows.Controls.TextBlock; $b.Text = $detail; $b.FontSize = 12; $b.TextWrapping = "Wrap"; $b.Foreground = $script:Theme.Dim
        [void]$panel.Children.Add($b)
    }
    return $panel
}

function Add-Choice([string]$kind, [string]$title, [string]$detail, [bool]$checked, [bool]$enabled = $true) {
    $c = New-Object "Windows.Controls.$kind"
    $c.Content = New-Label $title $detail; $c.IsChecked = $checked; $c.IsEnabled = $enabled
    [Windows.Automation.AutomationProperties]::SetName($c, $title)
    [void]$script:Page.Children.Add($c)
    return $c
}

function Add-Button([string]$text, [scriptblock]$click, [bool]$primary = $false) {
    $b = New-Object Windows.Controls.Button
    $b.Content = $text
    [Windows.Automation.AutomationProperties]::SetName($b, $text)
    if ($primary) { $b.Background = $script:Theme.Accent; $b.BorderBrush = $script:Theme.Accent; $b.Foreground = $script:Theme.OnAccent; $b.IsDefault = $true }
    $b.Add_Click($click)
    [void]$script:Foot.Children.Add($b)
}

function Set-Nav([int]$current) {
    $script:Nav.Children.Clear()
    $names = (T "Mode|Languages|Agents|Extras|Summary|Install|Done" "Modo|Idiomas|Agentes|Extras|Resumen|Instalación|Listo").Split("|")
    for ($i = 0; $i -lt $names.Count; $i++) {
        $row = New-Object Windows.Controls.Border
        $row.BorderThickness = "3,0,0,0"; $row.Padding = "10,6"; $row.Margin = "0,0,0,2"
        $row.BorderBrush = $(if ($i -eq $current) { $script:Theme.Accent } else { "Transparent" })
        $t = New-Object Windows.Controls.TextBlock; $t.Text = $names[$i]
        $t.Foreground = $(if ($i -eq $current) { $script:Theme.Text } else { $script:Theme.Dim })
        if ($i -eq $current) { $t.FontWeight = "SemiBold" }
        $row.Child = $t
        [void]$script:Nav.Children.Add($row)
    }
}

function Show-Page([int]$n) {
    $script:Current = $n
    Set-Nav $n
    $script:Foot.Children.Clear()
    switch ($n) {
        0 {
            Add-Heading (T "Install Kessel" "Instalar Kessel") (T "Give your agents real hands on Windows." "Da a tus agentes manos reales en Windows.")
            $script:Auto = Add-Choice RadioButton (T "Automatic (recommended)" "Automático (recomendado)") (T "Installs what is missing and checks that it works" "Instala lo que falte y comprueba que funciona") (-not $script:State.Manual)
            $script:ManualBox = Add-Choice RadioButton "Manual" (T "See every command and confirm it before it runs" "Ves cada comando y lo confirmas antes de ejecutarlo") $script:State.Manual
            $script:Dry = Add-Choice CheckBox (T "Only simulate" "Solo simular") (T "Shows what it would do; changes nothing" "Muestra lo que haría, sin cambiar nada") $script:State.DryRun
            if (Test-Path $script:VenvDir) {
                $link = Add-Text (T "Already installed? Uninstall..." "¿Ya está instalado? Desinstalar...") 14 $script:Theme.Accent "Normal" "0,12,0,0"
                $link.Cursor = "Hand"; $link.Add_MouseLeftButtonUp({ Show-Uninstall })
            }
            Add-Button (T "Cancel" "Cancelar") { $script:Win.Close() }
            Add-Button (T "Next" "Siguiente") { $script:State.Manual = [bool]$script:ManualBox.IsChecked; $script:State.DryRun = [bool]$script:Dry.IsChecked; Show-Page 1 } $true
        }
        1 {
            Add-Heading (T "Reading languages" "Idiomas de lectura") (T "Used to read text on screen (OCR). Detected from Windows." "Para leer el texto de la pantalla (OCR). Detectado de Windows.")
            $detected = Get-DetectedOcrLang
            $titles = @{ eng = (T "English" "Inglés"); spa = (T "Spanish" "Español"); fra = (T "French" "Francés"); deu = (T "German" "Alemán"); por = (T "Portuguese" "Portugués"); ita = (T "Italian" "Italiano") }
            if ($detected -ne "eng") { [void](Add-Choice CheckBox $(if ($titles[$detected]) { $titles[$detected] } else { $detected }) (T "Detected" "Detectado") $true $false) }
            [void](Add-Choice CheckBox $titles.eng (T "Always included" "Siempre incluido") $true $false)
            $script:LangBoxes = @{}
            foreach ($code in "spa", "fra", "deu", "por", "ita") {
                if ($code -ne $detected) { $script:LangBoxes[$code] = Add-Choice CheckBox $titles[$code] "" ($script:State.OcrLangs -contains $code) }
            }
            [void](Add-Text (T "Others (names, separated by commas): japanese, catalan..." "Otros (nombres separados por comas): japonés, catalán...") 12 $script:Theme.Dim "Normal" "0,8,0,4")
            $script:ExtraBox = New-Object Windows.Controls.TextBox
            $script:ExtraBox.Text = $script:State.Extra; $script:ExtraBox.Padding = "8,6"
            $script:ExtraBox.Background = $script:Theme.Card; $script:ExtraBox.Foreground = $script:Theme.Text; $script:ExtraBox.CaretBrush = $script:Theme.Text; $script:ExtraBox.BorderBrush = $script:Theme.Line
            [Windows.Automation.AutomationProperties]::SetName($script:ExtraBox, "OtherLanguages")
            [void]$script:Page.Children.Add($script:ExtraBox)
            $script:LangError = Add-Text "" 12 "#D13438" "Normal" "0,6,0,0"
            Add-Button (T "Back" "Atrás") { Show-Page 0 }
            Add-Button (T "Next" "Siguiente") {
                $codes = @($script:LangBoxes.Keys | Where-Object { $script:LangBoxes[$_].IsChecked })
                $bad = @()
                foreach ($raw in ($script:ExtraBox.Text -split "," | Where-Object { $_.Trim() })) {
                    $code = Resolve-OcrLang $raw
                    if ($code) { $codes += $code } else { $bad += $raw.Trim() }
                }
                if ($bad) { $script:LangError.Text = (T "Unknown language: " "Idioma desconocido: ") + ($bad -join ", "); return }
                $script:State.OcrLangs = @($codes | Select-Object -Unique); $script:State.Extra = $script:ExtraBox.Text
                Show-Page 2
            } $true
        }
        2 {
            Add-Heading (T "Your agents" "Tus agentes") (T "Each configuration is backed up before it changes." "Se guarda copia de cada configuración antes de cambiarla.")
            $script:AgentBoxes = [ordered]@{}
            foreach ($name in $script:HarnessNames) {
                $here = $script:Found -contains $name
                $detail = if ($here) { T "Detected" "Detectado" } else { T "Not found" "No encontrado" }
                $script:AgentBoxes[$name] = Add-Choice CheckBox $script:HarnessTitles[$name] $detail ($script:State.Harnesses -contains $name) $here
            }
            Add-Button (T "Back" "Atrás") { Show-Page 1 }
            Add-Button (T "Next" "Siguiente") {
                $script:State.Harnesses = @($script:AgentBoxes.Keys | Where-Object { $script:AgentBoxes[$_].IsChecked })
                Show-Page 3
            } $true
        }
        3 {
            Add-Heading "Extras" (T "Optional. The Windows counterpart of the Omarchy bar widget." "Opcional. Equivale al widget de la barra de Omarchy.")
            $script:TrayBox = Add-Choice CheckBox (T "Kessel icon next to the clock" "Icono de Kessel junto al reloj") (T "Turns the isolated browser on or off and highlights where the agent clicks" "Activa o apaga el navegador aislado y resalta dónde hace clic el agente") $script:State.Tray
            Add-Button (T "Back" "Atrás") { Show-Page 2 }
            Add-Button (T "Next" "Siguiente") { $script:State.Tray = [bool]$script:TrayBox.IsChecked; Show-Page 4 } $true
        }
        4 {
            Add-Heading (T "Summary" "Resumen") (T "Nothing has been changed yet." "Todavía no se ha cambiado nada.")
            $summary = Get-Summary $script:State
            foreach ($k in $summary.Keys) {
                [void](Add-Text $k 12 $script:Theme.Dim "Normal" "0,4,0,0")
                [void](Add-Text $summary[$k] 14 "" "Normal" "0,0,0,4")
            }
            Add-Button (T "Back" "Atrás") { Show-Page 3 }
            Add-Button $(if ($script:State.DryRun) { T "Simulate" "Simular" } else { T "Install" "Instalar" }) { Start-Run @(Get-InstallSteps $script:State) $false } $true
        }
    }
}

function Show-Uninstall {
    Set-Nav -1
    $script:Foot.Children.Clear()
    Add-Heading (T "Uninstall Kessel" "Desinstalar Kessel") (T "Windows programs (Python, Tesseract) are not removed." "Los programas de Windows (Python, Tesseract) no se quitan.")
    $script:Keep = Add-Choice RadioButton (T "Uninstall and keep my data" "Desinstalar y conservar mis datos") (T "Removes Kessel and disconnects it from your agents" "Quita Kessel y lo desconecta de tus agentes") (-not $script:Purge)
    $script:PurgeBox = Add-Choice RadioButton (T "Delete everything" "Borrarlo todo") (T "Includes memory, settings, browser profile and backups. This cannot be undone" "Incluye memoria, ajustes, perfil del navegador y copias. No se puede deshacer") ([bool]$script:Purge)
    [void](Add-Text (T "Close your agents first: Kessel processes they have open will be stopped." "Cierra antes tus agentes: se pararán los procesos de Kessel que tengan abiertos.") 12 $script:Theme.Dim "Normal" "0,8,0,0")
    Add-Button (T "Cancel" "Cancelar") { $script:Win.Close() }
    Add-Button (T "Uninstall" "Desinstalar") {
        $script:State.DryRun = [bool]$script:DryRun; $script:State.Manual = [bool]$script:Manual
        Start-Run @(Get-UninstallSteps ([bool]$script:PurgeBox.IsChecked)) $true
    } $true
}

function Start-Run($steps, [bool]$removing) {
    if ($script:Busy) { return }
    $script:Busy = $true
    Set-Nav 5
    $script:Foot.Children.Clear()
    Add-Heading $(if ($removing) { T "Uninstalling..." "Desinstalando..." } elseif ($script:State.DryRun) { T "Simulation" "Simulación" } else { T "Installing..." "Instalando..." }) ""
    $status = Add-Text "" 14 $script:Theme.Dim
    $bar = New-Object Windows.Controls.ProgressBar
    $bar.Height = 4; $bar.Maximum = [Math]::Max(1, $steps.Count); $bar.Foreground = $script:Theme.Accent; $bar.Background = $script:Theme.Line; $bar.BorderThickness = 0; $bar.Margin = "0,0,0,12"
    [void]$script:Page.Children.Add($bar)
    $rows = @(foreach ($s in $steps) { Add-Text ([string][char]0x25CB + "  " + $s.Label) 14 "" "Normal" "0,0,0,6" })
    $script:LogBox = New-Object Windows.Controls.TextBox
    $script:LogBox.IsReadOnly = $true; $script:LogBox.TextWrapping = "Wrap"; $script:LogBox.FontFamily = "Cascadia Mono, Consolas"; $script:LogBox.FontSize = 11
    $script:LogBox.Height = 160; $script:LogBox.VerticalScrollBarVisibility = "Auto"; $script:LogBox.Margin = "0,10,0,0"; $script:LogBox.Padding = 8
    $script:LogBox.Background = $script:Theme.Card; $script:LogBox.Foreground = $script:Theme.Text; $script:LogBox.BorderBrush = $script:Theme.Line
    [void]$script:Page.Children.Add($script:LogBox)
    $script:Log = { param($text) $script:LogBox.AppendText("$text`r`n"); $script:LogBox.ScrollToEnd() }
    $script:Doctor = ""
    $skipped = 0
    $failed = $null
    for ($i = 0; $i -lt $steps.Count; $i++) {
        if ($script:Closed) { return }
        $step = $steps[$i]
        $status.Text = (T "Step {0} of {1}: {2}" "Paso {0} de {1}: {2}") -f ($i + 1), $steps.Count, $step.Label
        & $script:Log "> $($step.Shown)"
        if ($script:State.DryRun) { $rows[$i].Text = [string][char]0x2013 + "  " + $step.Label; $bar.Value = $i + 1; continue }
        if ($script:State.Manual) {
            $script:Answer = ""
            $status.Text = (T "Run this step? " "¿Ejecutar este paso? ") + $step.Shown
            Add-Button (T "Cancel" "Cancelar") { $script:Answer = "cancel" }
            Add-Button (T "Skip step" "Omitir paso") { $script:Answer = "skip" }
            Add-Button (T "Run step" "Ejecutar paso") { $script:Answer = "run" } $true
            while (-not $script:Answer) { & $script:Pump }
            $script:Foot.Children.Clear()
            if ($script:Answer -eq "cancel") { $failed = T "Cancelled. Steps already done were kept." "Cancelado. Lo ya hecho se conserva."; break }
            if ($script:Answer -eq "skip") { $rows[$i].Text = [string][char]0x2013 + "  " + $step.Label; $skipped++; $bar.Value = $i + 1; continue }
            $status.Text = $step.Label
        }
        $rows[$i].Text = [string][char]0x2026 + "  " + $step.Label
        & $script:Pump
        try { & $step.Action; $rows[$i].Text = [string][char]0x2713 + "  " + $step.Label }
        catch {
            $rows[$i].Text = [string][char]0x2717 + "  " + $step.Label
            $rows[$i].Foreground = "#D13438"
            $failed = "$($step.Label): $($_.Exception.Message)"
            & $script:Log $failed
            break
        }
        $bar.Value = $i + 1
    }
    $script:Busy = $false
    if ($script:Closed) { return }
    $script:Foot.Children.Clear()
    if ($failed) { $status.Text = $failed; $status.Foreground = "#D13438"; Add-Button (T "Close" "Cerrar") { $script:Win.Close() } $true; return }
    Set-Nav 6
    $title = $script:Page.Children[0]
    if ($script:State.DryRun) { $title.Text = T "Simulation finished" "Simulación terminada"; $status.Text = T "Nothing was changed." "No se ha cambiado nada." }
    elseif ($removing) { $title.Text = T "Kessel was removed" "Kessel se ha desinstalado"; $status.Text = "" }
    else {
        $title.Text = T "Kessel is ready" "Kessel está listo"
        $status.Text = T "Restart your agent and ask it, for example, to open the calculator." "Reinicia tu agente y pídele, por ejemplo, que abra la calculadora."
        if ($skipped) { $status.Text += " " + ((T "({0} steps skipped)" "({0} pasos omitidos)") -f $skipped) }
        if (Test-Path $script:KesselExe) {
            Add-Button (T "Turn on fast web browsing" "Activar navegación web rápida") {
                param($button)
                try { Invoke-Tool $script:KesselExe @("cdp", "on") | Out-Null; $button.Content = T "Turned on" "Activada"; $button.IsEnabled = $false }
                catch { & $script:Log $_.Exception.Message }
            }
        }
    }
    Add-Button (T "Close" "Cerrar") { $script:Win.Close() } $true
}

if ($Yes -or $DryRun -or $NoGui) { Invoke-Console } else { Invoke-Window }
