# One-time, explicitly elevated provisioning. Never adopt or replace a VM.
[CmdletBinding(SupportsShouldProcess)]
param()
$ErrorActionPreference = 'Stop'
$name = 'PerecixTrial'
$root = Join-Path $env:SystemDrive $name
$disk = Join-Path $root 'PerecixTrial.vhdx'
Import-Module Hyper-V -ErrorAction Stop
Get-VMHost -ErrorAction Stop | Out-Null
if (Test-Path -LiteralPath $root) { throw 'Target already exists. No changes made.' }
if (Get-VM -Name 'PerecixTrial*' | Where-Object Name -eq $name) {
    throw 'VM already exists. No changes made.'
}
if ([IO.DriveInfo]::new($env:SystemDrive).AvailableFreeSpace -lt 80GB) {
    throw 'Insufficient space for a 64 GiB guest and checkpoint headroom.'
}
if (!$PSCmdlet.ShouldProcess($root, 'Create a new, offline Hyper-V test VM')) { return }
New-Item -Path $root -ItemType Directory -ErrorAction Stop | Out-Null
if ((Get-Item -LiteralPath $root).Attributes -band [IO.FileAttributes]::ReparsePoint) {
    throw 'Unexpected target redirection.'
}
$vm = New-VM -Name $name -Path $root -Generation 2 -MemoryStartupBytes 8GB -NewVHDPath $disk -NewVHDSizeBytes 64GB
Set-VM -VM $vm -ProcessorCount 4 -AutomaticStartAction Nothing -AutomaticCheckpointsEnabled $false -CheckpointType Standard -Notes 'perecix-disposable-v1'
Set-VMFirmware -VM $vm -EnableSecureBoot On -SecureBootTemplate MicrosoftWindows
Set-VMKeyProtector -VM $vm -NewLocalKeyProtector
Enable-VMTPM -VM $vm
$created = Get-VM -Id $vm.Id
if ($created.State -ne 'Off' -or $created.Generation -ne 2 -or
    $created.ProcessorCount -ne 4 -or $created.Notes -cne 'perecix-disposable-v1' -or
    (Get-VMNetworkAdapter -VM $created | Where-Object SwitchName) -or
    !(Get-VMSecurity -VM $created).TpmEnabled -or (Get-VMFirmware -VM $created).SecureBoot -ne 'On') {
    throw 'New VM verification failed. Leave it off for inspection.'
}
$created.Id.Guid | Out-File -LiteralPath (Join-Path $root 'created.id') -Encoding Ascii -NoClobber
$created | Select-Object Name, Id, Generation, State, ProcessorCount, MemoryStartup
