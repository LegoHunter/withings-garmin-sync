<#
.SYNOPSIS
  Applies withings-scale-sync to the cluster with the image pinned by digest. The PowerShell
  twin of deploy.sh, for a Windows workstation; both do the same thing.

.EXAMPLE
  kubernetes\deploy.ps1 sha256:<digest> -Context lcms-admin -Diff     # show what would change
  kubernetes\deploy.ps1 sha256:<digest> -Context lcms-admin           # apply
  kubernetes\deploy.ps1 sha256:<digest> -Render                       # print, contact no cluster

.NOTES
  The digest is in the GitHub Release of the version to deploy. Without -Context it uses
  kubectl's current context (or $env:KUBECTL_CONTEXT). Applying needs an administrator context.
  Applying again is safe: it keeps the data volume and leaves a suspended CronJob suspended.
#>
param(
    [Parameter(Mandatory, Position = 0)]
    [ValidatePattern('^sha256:[0-9a-f]{64}$', ErrorMessage = 'The digest must be sha256: followed by 64 hex digits.')]
    [string]$Digest,
    [string]$Context = $env:KUBECTL_CONTEXT,
    [switch]$Diff,
    [switch]$Render
)
$ErrorActionPreference = 'Stop'
if ($Diff -and $Render) { throw 'Give -Diff or -Render, not both.' }

$image = 'quay.io/tvattima/withings-garmin-sync'
$work = Join-Path $PSScriptRoot '.deploy'
New-Item -ItemType Directory -Force $work | Out-Null
$kustomization = @(
    'apiVersion: kustomize.config.k8s.io/v1beta1'
    'kind: Kustomization'
    'resources:'
    '  - ../overlays/prod'
    'images:'
    "  - name: $image"
    "    digest: $Digest"
    ''
) -join "`n"
Set-Content -Path (Join-Path $work 'kustomization.yaml') -Value $kustomization -NoNewline

$target = @()
if ($Context) { $target = @('--context', $Context) }
$shown = if ($Context) { $Context } else { kubectl config current-context }

if ($Render) {
    kubectl kustomize $work
    exit $LASTEXITCODE
}
Write-Host "Context: $shown"
if ($Diff) {
    # kubectl diff cannot compare against a namespace that does not exist (first deployment).
    kubectl @target get namespace withings-scale-sync *> $null
    if ($LASTEXITCODE -ne 0) {
        Write-Host 'The namespace withings-scale-sync does not exist yet, so nothing can be compared.'
        Write-Host 'A deploy would create all of this (nothing has been changed):'
        kubectl @target apply --dry-run=client -k $work
        exit $LASTEXITCODE
    }
    kubectl @target diff -k $work
    # kubectl diff exits 1 when there are differences; that is not a failure here.
    if ($LASTEXITCODE -gt 1) { exit $LASTEXITCODE }
    exit 0
}
kubectl @target apply -k $work
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
Write-Host "Applied $image@$Digest to namespace withings-scale-sync."
