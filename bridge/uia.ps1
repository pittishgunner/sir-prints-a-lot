# UI Automation helpers for driving Bambu Studio (dot-source this file).
# Elements are found by their accessible name (Bambu Studio's wx controls
# expose names like "Print plate", "Send"); clicks are posted to the control's
# own window handle, so the mouse pointer is not moved.

Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
if (-not ('PsWin' -as [type])) {
Add-Type @"
using System;
using System.Runtime.InteropServices;
public static class PsWin {
    [DllImport("user32.dll")] public static extern bool PostMessage(IntPtr h, uint msg, IntPtr w, IntPtr l);
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int cmd);
    [DllImport("user32.dll")] public static extern bool IsWindow(IntPtr h);
    [DllImport("user32.dll")] public static extern bool ScreenToClient(IntPtr h, ref POINT p);
    [DllImport("user32.dll")] public static extern bool GetCursorPos(out POINT p);
    [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
    [DllImport("user32.dll")] public static extern void mouse_event(uint f, uint x, uint y, uint d, UIntPtr e);
    [StructLayout(LayoutKind.Sequential)] public struct POINT { public int X; public int Y; }
}
"@
}

$script:AE = [System.Windows.Automation.AutomationElement]
$script:Walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker

function Get-StudioWindows([int]$ProcessId) {
    $cond = New-Object System.Windows.Automation.PropertyCondition($AE::ProcessIdProperty, $ProcessId)
    @($AE::RootElement.FindAll([System.Windows.Automation.TreeScope]::Children, $cond))
}

function Find-ByName($Root, [string]$Name, [int]$MaxDepth = 20) {
    # Breadth-first through the control view; returns the first element whose
    # name matches exactly (or -like when Name contains *).
    $queue = New-Object System.Collections.Queue
    $queue.Enqueue(@($Root, 0))
    while ($queue.Count) {
        $pair = $queue.Dequeue(); $el = $pair[0]; $d = $pair[1]
        $c = $Walker.GetFirstChild($el)
        while ($c -ne $null) {
            $n = $c.Current.Name
            if (($Name.Contains('*') -and $n -like $Name) -or $n -eq $Name) { return $c }
            if ($d -lt $MaxDepth) { $queue.Enqueue(@($c, $d + 1)) }
            $c = $Walker.GetNextSibling($c)
        }
    }
    return $null
}

function Get-Tree($Root, [int]$MaxDepth = 14) {
    $out = New-Object System.Collections.Generic.List[string]
    function Walk($el, $depth) {
        if ($depth -gt $MaxDepth -or $out.Count -gt 800) { return }
        $c = $Walker.GetFirstChild($el)
        while ($c -ne $null) {
            $n = ($c.Current.Name -replace '\s+', ' ').Trim(); $t = $c.Current.ControlType.ProgrammaticName -replace 'ControlType\.', ''
            if ($n) {
                $r = $c.Current.BoundingRectangle
                $out.Add(('  ' * $depth) + "$t '$n' [$([int]$r.X),$([int]$r.Y) $([int]$r.Width)x$([int]$r.Height)] en=$($c.Current.IsEnabled)")
            }
            Walk $c ($depth + 1)
            $c = $Walker.GetNextSibling($c)
        }
    }
    Walk $Root 0
    $out
}

function Invoke-Click($El, [switch]$RealMouse) {
    # Posts a left click to the element's own window at its centre. wx custom
    # buttons react to WM_LBUTTONDOWN/UP. -RealMouse moves the pointer instead
    # (fallback), then puts it back.
    $r = $El.Current.BoundingRectangle
    $cx = [int]($r.X + $r.Width / 2); $cy = [int]($r.Y + $r.Height / 2)
    $h = [IntPtr]$El.Current.NativeWindowHandle
    if (-not $RealMouse -and $h -ne [IntPtr]::Zero) {
        $p = New-Object PsWin+POINT; $p.X = $cx; $p.Y = $cy
        [void][PsWin]::ScreenToClient($h, [ref]$p)
        $l = [IntPtr](($p.Y -shl 16) -bor ($p.X -band 0xFFFF))
        [void][PsWin]::PostMessage($h, 0x0201, [IntPtr]1, $l)   # WM_LBUTTONDOWN
        Start-Sleep -Milliseconds 80
        [void][PsWin]::PostMessage($h, 0x0202, [IntPtr]0, $l)   # WM_LBUTTONUP
        return
    }
    $old = New-Object PsWin+POINT; [void][PsWin]::GetCursorPos([ref]$old)
    [void][PsWin]::SetCursorPos($cx, $cy); Start-Sleep -Milliseconds 60
    [PsWin]::mouse_event(0x0002, 0, 0, 0, [UIntPtr]::Zero); Start-Sleep -Milliseconds 60
    [PsWin]::mouse_event(0x0004, 0, 0, 0, [UIntPtr]::Zero); Start-Sleep -Milliseconds 60
    [void][PsWin]::SetCursorPos($old.X, $old.Y)
}

function Wait-For([scriptblock]$Probe, [int]$Seconds = 60, [int]$StepMs = 500) {
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        $v = & $Probe
        if ($v) { return $v }
        Start-Sleep -Milliseconds $StepMs
    }
    return $null
}
