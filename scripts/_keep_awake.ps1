# Hold the machine awake while a long pass is walking. Disposable, like the
# launchers beside it.
#
# The 29th's pass died at 32/72 because the machine slept at 09:11 and the
# containers came back without it. `powercfg /requests` needs an elevated
# prompt and this session has none; `SetThreadExecutionState` needs no
# privilege at all, because the request belongs to the calling process - which
# is why this is a process that does nothing else, and why releasing the
# request is just letting it exit.
#
# **It stops an idle sleep and not a deliberate one.** ES_SYSTEM_REQUIRED tells
# Windows the machine is busy; closing the lid or choosing Sleep still takes
# the pass with it.
param([Parameter(Mandatory=$true)][string]$Marker)

Add-Type -Namespace Win32 -Name Power -MemberDefinition @'
[DllImport("kernel32.dll", SetLastError=true)]
public static extern uint SetThreadExecutionState(uint esFlags);
'@

$ES_CONTINUOUS = [uint32]'0x80000000'
$ES_SYSTEM_REQUIRED = [uint32]'0x00000001'

if ([Win32.Power]::SetThreadExecutionState($ES_CONTINUOUS -bor $ES_SYSTEM_REQUIRED) -eq 0) {
  Write-Error "SetThreadExecutionState refused the request; the machine may still sleep."
  exit 1
}
"holding the machine awake while $Marker exists"

# The marker is the pass's own liveness: its wrapper removes it on the way out,
# whether it finished or failed.
while (Test-Path -LiteralPath $Marker) { Start-Sleep -Seconds 30 }

[void][Win32.Power]::SetThreadExecutionState($ES_CONTINUOUS)
"released"
