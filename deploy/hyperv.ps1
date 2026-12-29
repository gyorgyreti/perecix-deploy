# Dedicated, powered-off VM and offline standard checkpoint only.
param([Parameter(Mandatory)][Guid]$Machine, [Parameter(Mandatory)][Guid]$Checkpoint, [Parameter(Mandatory)][ValidateSet('status','boot','reset')][string]$Operation)
$ErrorActionPreference = 'Stop'
$vm = Get-VM -Id $Machine
if ($vm.Name -cne 'PerecixTrial' -or $vm.Notes -cne 'perecix-disposable-v1') { throw 'Wrong VM' }
$point = Get-VMSnapshot -VM $vm | Where-Object { $_.Id -eq $Checkpoint }
if (!$point -or $point.Name -cne 'PerecixClean' -or $point.State -ne 'Off') { throw 'Wrong checkpoint' }
if ($Operation -eq 'status') { Write-Output $vm.State.ToString(); exit 0 }
if ($Operation -eq 'boot' -and $vm.State -ne 'Off') { throw 'VM busy' }
if ($Operation -eq 'reset' -and $vm.State -ne 'Off') {
    Stop-VM -VM $vm -TurnOff -Force -Confirm:$false
}
Restore-VMSnapshot -VMSnapshot $point -Confirm:$false
if ($Operation -eq 'boot') {
    Start-VM -VM $vm | Out-Null
}
