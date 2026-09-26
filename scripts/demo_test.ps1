param(
    [string]$BaseUrl = "http://127.0.0.1:8765"
)

$ErrorActionPreference = "Stop"
$dataset = Join-Path $PSScriptRoot "..\magicpin-ai-challengev2\dataset"

function Post-Json {
    param([string]$Path, [object]$Body)
    Invoke-RestMethod `
        -Method Post `
        -Uri "$BaseUrl$Path" `
        -ContentType "application/json; charset=utf-8" `
        -Body ($Body | ConvertTo-Json -Depth 100 -Compress)
}

Write-Host "`n1. Health"
Invoke-RestMethod -Uri "$BaseUrl/v1/healthz" | ConvertTo-Json -Depth 10

Write-Host "`n2. Metadata"
Invoke-RestMethod -Uri "$BaseUrl/v1/metadata" | ConvertTo-Json -Depth 10

Write-Host "`n3. Reset demo state"
Post-Json -Path "/v1/teardown" -Body @{} | ConvertTo-Json -Depth 10

$category = Get-Content -LiteralPath (Join-Path $dataset "categories\dentists.json") -Raw | ConvertFrom-Json
$merchants = (Get-Content -LiteralPath (Join-Path $dataset "merchants_seed.json") -Raw | ConvertFrom-Json).merchants
$triggers = (Get-Content -LiteralPath (Join-Path $dataset "triggers_seed.json") -Raw | ConvertFrom-Json).triggers
$merchant = $merchants | Where-Object merchant_id -eq "m_002_bharat_dentist_mumbai"
$trigger = $triggers | Where-Object id -eq "trg_004_perf_dip_bharat"
$deliveredAt = "2026-04-26T09:45:00Z"

Write-Host "`n4. Push category, merchant, and trigger context"
@(
    @{ scope = "category"; context_id = "dentists"; version = 1; payload = $category; delivered_at = $deliveredAt },
    @{ scope = "merchant"; context_id = $merchant.merchant_id; version = 1; payload = $merchant; delivered_at = $deliveredAt },
    @{ scope = "trigger"; context_id = $trigger.id; version = 1; payload = $trigger; delivered_at = $deliveredAt }
) | ForEach-Object {
    Post-Json -Path "/v1/context" -Body $_ | ConvertTo-Json -Depth 10
}

Write-Host "`n5. Ask Vera to evaluate the performance-dip trigger"
$tick = Post-Json -Path "/v1/tick" -Body @{
    now = "2026-04-26T10:35:00Z"
    available_triggers = @($trigger.id)
}
$tick | ConvertTo-Json -Depth 20

if ($tick.actions.Count -gt 0) {
    Write-Host "`n6. Simulate the merchant accepting"
    Post-Json -Path "/v1/reply" -Body @{
        conversation_id = $tick.actions[0].conversation_id
        merchant_id = $merchant.merchant_id
        customer_id = $null
        from_role = "merchant"
        message = "Ok lets do it. Whats next?"
        received_at = "2026-04-26T10:42:00Z"
        turn_number = 2
    } | ConvertTo-Json -Depth 20
}

Write-Host "`nDemo complete. Interactive API docs: $BaseUrl/docs"
