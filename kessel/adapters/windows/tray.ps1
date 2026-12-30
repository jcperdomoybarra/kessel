# Kessel tray icon for Windows: toggle the isolated browser and show where the agent clicks.
# The engine sends each action to the hidden window titled "KesselTrayHost" (WM_COPYDATA, same session only).
$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Windows.Forms, System.Drawing

$mutex = New-Object Threading.Mutex($false, "Local\KesselTray")
if (-not $mutex.WaitOne(0)) { exit 0 }

Add-Type -ReferencedAssemblies System.Windows.Forms, System.Drawing -TypeDefinition @'
using System;
using System.Drawing;
using System.Runtime.InteropServices;
using System.Text;
using System.Windows.Forms;

public static class KesselDpi {
    [DllImport("user32.dll")] public static extern bool SetProcessDpiAwarenessContext(IntPtr value);
}

public class KesselHost : NativeWindow {
    [StructLayout(LayoutKind.Sequential)]
    struct CopyData { public IntPtr Id; public int Size; public IntPtr Data; }
    [DllImport("user32.dll")] static extern bool ReplyMessage(IntPtr result);
    public event Action<string> Received;
    public KesselHost() { var p = new CreateParams(); p.Caption = "KesselTrayHost"; CreateHandle(p); }
    protected override void WndProc(ref Message m) {
        if (m.Msg == 0x004A) {
            var cd = (CopyData)Marshal.PtrToStructure(m.LParam, typeof(CopyData));
            if (cd.Size > 0 && cd.Size <= 1024 && Received != null) {
                var bytes = new byte[cd.Size];
                Marshal.Copy(cd.Data, bytes, 0, cd.Size);
                ReplyMessage((IntPtr)1);   // release the engine before any drawing happens
                Received(Encoding.UTF8.GetString(bytes));
                m.Result = (IntPtr)1;
                return;
            }
        }
        base.WndProc(ref m);
    }
}

// Click-through marker: never takes focus or input, and is excluded from screenshots so OCR never sees it.
public class KesselMarker : Form {
    [DllImport("user32.dll")] static extern bool SetWindowDisplayAffinity(IntPtr hwnd, uint affinity);
    [DllImport("user32.dll")] static extern bool SetWindowPos(IntPtr hwnd, IntPtr after, int x, int y, int w, int h, uint flags);
    public string Caption = "";
    public Color Accent = Color.DodgerBlue;
    public KesselMarker() {
        FormBorderStyle = FormBorderStyle.None; ShowInTaskbar = false; StartPosition = FormStartPosition.Manual;
        BackColor = Color.Magenta; TransparencyKey = Color.Magenta; DoubleBuffered = true; Size = new Size(360, 56);
    }
    protected override bool ShowWithoutActivation { get { return true; } }
    protected override CreateParams CreateParams {
        get { var p = base.CreateParams; p.ExStyle |= 0x20 | 0x80000 | 0x8000000 | 0x80 | 0x8; return p; }
    }
    protected override void OnHandleCreated(EventArgs e) { base.OnHandleCreated(e); SetWindowDisplayAffinity(Handle, 0x11); }
    public void ShowAt(int x, int y, string caption) {
        Caption = caption;
        if (!Visible) Show();
        SetWindowPos(Handle, (IntPtr)(-1), x - 28, y - 28, Width, Height, 0x10 | 0x40);
        Invalidate();
    }
    protected override void OnPaint(PaintEventArgs e) {
        var g = e.Graphics;
        using (var ring = new Pen(Accent, 4)) g.DrawEllipse(ring, 8, 8, 40, 40);
        using (var dot = new SolidBrush(Accent)) g.FillEllipse(dot, 20, 20, 16, 16);
        if (Caption.Length == 0) return;
        using (var font = new Font("Segoe UI", 9, FontStyle.Bold))
        using (var back = new SolidBrush(Color.FromArgb(32, 32, 32))) {
            var size = g.MeasureString(Caption, font);
            var box = new RectangleF(56, 28 - size.Height / 2 - 4, Math.Min(size.Width + 12, Width - 58), size.Height + 8);
            g.FillRectangle(back, box);
            g.DrawString(Caption, font, Brushes.White, box.X + 6, box.Y + 4);
        }
    }
}
'@

[void][KesselDpi]::SetProcessDpiAwarenessContext([IntPtr](-4))   # the engine sends physical pixels
[Windows.Forms.Application]::EnableVisualStyles()

$spanish = (Get-UICulture).Name -like "es*"
function T([string]$en, [string]$sp) { if ($script:spanish) { $sp } else { $en } }

$accent = [Drawing.Color]::FromArgb(0, 103, 192)
$raw = (Get-ItemProperty "HKCU:\Software\Microsoft\Windows\DWM" -ErrorAction SilentlyContinue).AccentColor
if ($null -ne $raw) { $b = [BitConverter]::GetBytes([long]$raw); $accent = [Drawing.Color]::FromArgb($b[0], $b[1], $b[2]) }

# tray.ps1 lives in <venv>\Lib\site-packages\kessel\adapters\windows
$venv = Split-Path (Split-Path (Split-Path (Split-Path (Split-Path $PSScriptRoot))))
$kessel = Join-Path $venv "Scripts\kessel.exe"

function New-KIcon([Drawing.Color]$color) {
    $bmp = New-Object Drawing.Bitmap 32, 32
    $g = [Drawing.Graphics]::FromImage($bmp)
    $g.Clear($color)
    $font = New-Object Drawing.Font "Segoe UI", 20, ([Drawing.FontStyle]::Bold), ([Drawing.GraphicsUnit]::Pixel)
    $g.DrawString("K", $font, [Drawing.Brushes]::White, 6, 2)
    $g.Dispose()
    [Drawing.Icon]::FromHandle($bmp.GetHicon())
}
$iconOn = New-KIcon $accent
$iconOff = New-KIcon ([Drawing.Color]::Gray)

$marker = New-Object KesselMarker
$marker.Accent = $accent
$hide = New-Object Windows.Forms.Timer
$hide.Interval = 1500
$hide.Add_Tick({ $hide.Stop(); $marker.Hide() })

$menu = New-Object Windows.Forms.ContextMenuStrip
$browser = $menu.Items.Add((T "Isolated browser" "Navegador aislado"))
$open = $menu.Items.Add((T "Open the isolated browser" "Abrir el navegador aislado"))
$highlight = $menu.Items.Add((T "Highlight clicks" "Resaltar clics"))
$highlight.Checked = $true
$highlight.CheckOnClick = $true
[void]$menu.Items.Add("-")
$quit = $menu.Items.Add((T "Quit" "Salir"))

$tray = New-Object Windows.Forms.NotifyIcon
$tray.ContextMenuStrip = $menu
$tray.Visible = $true

function Get-CdpConfig {
    try { Get-Content (Join-Path $env:APPDATA "kessel\cdp.json") -Raw -ErrorAction Stop | ConvertFrom-Json } catch { $null }
}

function Update-State {
    if (-not (Test-Path $kessel)) { $tray.Visible = $false; [Windows.Forms.Application]::Exit(); return }   # uninstalled
    $on = [bool](Get-CdpConfig).enabled
    $browser.Checked = $on
    $tray.Icon = $(if ($on) { $iconOn } else { $iconOff })
    $tray.Text = $(if ($on) { T "Kessel: isolated browser on" "Kessel: navegador aislado activo" } else { T "Kessel: isolated browser off" "Kessel: navegador aislado apagado" })
}

function Invoke-Kessel([string]$arguments) {
    if (Test-Path $kessel) { Start-Process $kessel -ArgumentList $arguments -WindowStyle Hidden }
}

$browser.Add_Click({ Invoke-Kessel "cdp toggle --launch" })
$open.Add_Click({ Invoke-Kessel "cdp launch" })
$quit.Add_Click({ $tray.Visible = $false; [Windows.Forms.Application]::Exit() })
$tray.Add_MouseClick({ param($s, $e) if ($e.Button -eq "Left") { Invoke-Kessel "cdp toggle --launch" } })

$poll = New-Object Windows.Forms.Timer
$poll.Interval = 2000
$poll.Add_Tick({ Update-State })
$poll.Start()
Update-State

$server = New-Object KesselHost
$server.add_Received({
    param($line)
    if (-not $highlight.Checked) { return }
    try {
        $ev = $line | ConvertFrom-Json
        $x = [double]$ev.x; $y = [double]$ev.y
        if ([double]$ev.w -gt 1) { $x += [double]$ev.w / 2 }
        if ([double]$ev.h -gt 1) { $y += [double]$ev.h / 2 }
        $verb = switch -Regex ([string]$ev.action) { "click|press" { "click" } "fill|type" { "type" } default { [string]$ev.action } }
        $caption = if ($ev.label) { "$verb - $($ev.label)" } else { $verb }
        if ($caption.Length -gt 48) { $caption = $caption.Substring(0, 48) }
        $marker.ShowAt([int]$x, [int]$y, $caption)
        $hide.Stop(); $hide.Start()
    } catch { }
})

[Windows.Forms.Application]::Run()
$tray.Dispose()
