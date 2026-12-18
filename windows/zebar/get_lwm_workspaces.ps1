# Subscribes to LeopardWM's complete workspace-state IPC stream and re-emits
# it as compact JSON that the zebar "main" widget's useLwmWorkspaces hook can
# consume directly, one line per settled snapshot:
#
#   { "monitors": [ { "device": "\\.\DISPLAY1", "is_focused": true,
#                      "workspaces": [ { "index": 0, "name": null,
#                                        "is_focused": true, "is_empty": false }, ... ] } ] }
#
# See LeopardWM's agent_docs/ipc-events.md for the wire format this parses:
# a snapshot is a `workspace_snapshot_begin`, zero or more
# `workspace_snapshot_chunk` frames, then `workspace_snapshot_end`. State is
# only published once a snapshot's `end` frame arrives, per that doc's
# guidance to install a replacement model "only after the matching end".
#
# The widget writes a heartbeat line to stdin every few seconds, and this
# script exits (taking lwm with it) once those stop. Zebar discards widget
# pages on resume from hibernate without running their cleanup, and this
# process inherits zebar.exe's listening socket on 127.0.0.1:6124, so an
# orphaned copy blocks every later Zebar from serving its widgets. Stdin EOF
# alone can't be trusted, since sibling processes may inherit the pipe's
# write end. The timeout is generous because Chromium throttles timers on
# hidden pages to roughly once a minute.

param(
    [int]$HeartbeatTimeoutSeconds = 90
)

$script:monitors = @{}
$script:focusedMonitor = $null
$script:pending = $null
$script:pendingFocusedMonitor = $null

function Write-Snapshot {
    $monitorList = @()

    foreach ($device in ($script:monitors.Keys | Sort-Object)) {
        $mon = $script:monitors[$device]
        $workspaceList = @()

        foreach ($idx in ($mon.Workspaces.Keys | Sort-Object)) {
            $ws = $mon.Workspaces[$idx]
            $windowCount = 0

            if ($mon.WindowCounts.ContainsKey($idx)) {
                $windowCount = $mon.WindowCounts[$idx]
            }

            $workspaceList += @{
                index      = $ws.index
                name       = $ws.name
                is_focused = ($ws.index -eq $mon.ActiveIndex)
                is_empty   = ($windowCount -eq 0)
            }
        }

        $monitorList += @{
            device     = $device
            is_focused = ($device -eq $script:focusedMonitor)
            workspaces = $workspaceList
        }
    }

    @{ monitors = $monitorList } | ConvertTo-Json -Compress -Depth 6
}

function Read-Frame([string]$line) {
    if ($line -eq "Subscribed") {
        return
    }

    try {
        $frame = $line | ConvertFrom-Json
    } catch {
        return
    }

    switch ($frame.type) {
        "workspace_snapshot_begin" {
            $script:pending = @{}
            $script:pendingFocusedMonitor = $frame.focused_monitor_device_name
        }

        "workspace_snapshot_chunk" {
            if ($null -eq $script:pending) {
                return
            }

            foreach ($record in $frame.records) {
                $device = $record.monitor_device_name

                if (-not $script:pending.ContainsKey($device)) {
                    $script:pending[$device] = @{
                        Workspaces   = @{}
                        WindowCounts = @{}
                        ActiveIndex  = -1
                    }
                }

                $mon = $script:pending[$device]

                switch ($record.kind) {
                    "monitor" {
                        $mon.ActiveIndex = $record.active_workspace_index
                    }

                    "workspace" {
                        $mon.Workspaces[$record.workspace_index] = @{
                            index = $record.workspace_index
                            name  = $record.name
                        }
                    }

                    "window" {
                        $count = 0

                        if ($mon.WindowCounts.ContainsKey($record.workspace_index)) {
                            $count = $mon.WindowCounts[$record.workspace_index]
                        }

                        $mon.WindowCounts[$record.workspace_index] = $count + 1
                    }
                }
            }
        }

        "workspace_snapshot_end" {
            if ($null -ne $script:pending) {
                $script:monitors = $script:pending
                $script:focusedMonitor = $script:pendingFocusedMonitor
                $script:pending = $null
                Write-Snapshot
            }
        }

        "workspace_snapshot_error" {
            # Malformed snapshot; drop it and wait for the next begin/end pair.
            $script:pending = $null
        }
    }
}

$lwm = New-Object System.Diagnostics.Process
$lwm.StartInfo.FileName = (Get-Command lwm -CommandType Application | Select-Object -First 1).Source
$lwm.StartInfo.Arguments = "subscribe --events workspace_state"
$lwm.StartInfo.UseShellExecute = $false
$lwm.StartInfo.RedirectStandardOutput = $true
$lwm.StartInfo.CreateNoWindow = $true
[void]$lwm.Start()

# Console.In's ReadLineAsync blocks synchronously on .NET Framework, so read
# the raw stdin stream instead.
$stdin = New-Object System.IO.StreamReader([Console]::OpenStandardInput())
$stdinTask = $stdin.ReadLineAsync()
$lwmTask = $lwm.StandardOutput.ReadLineAsync()
$lastHeartbeat = Get-Date

try {
    while ($true) {
        [void][System.Threading.Tasks.Task]::WaitAny([System.Threading.Tasks.Task[]]@($stdinTask, $lwmTask), 1000)

        if ($stdinTask.IsCompleted) {
            if ($stdinTask.IsFaulted -or $null -eq $stdinTask.Result) {
                break
            }

            $lastHeartbeat = Get-Date
            $stdinTask = $stdin.ReadLineAsync()
        }

        if ($lwmTask.IsCompleted) {
            if ($lwmTask.IsFaulted -or $null -eq $lwmTask.Result) {
                break
            }

            Read-Frame $lwmTask.Result
            $lwmTask = $lwm.StandardOutput.ReadLineAsync()
        }

        if (((Get-Date) - $lastHeartbeat).TotalSeconds -gt $HeartbeatTimeoutSeconds) {
            break
        }
    }
} finally {
    if (-not $lwm.HasExited) {
        $lwm.Kill()
    }
}
