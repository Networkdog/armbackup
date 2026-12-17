# Azure Firewall 복원·복제 절차 (Runbook)

## 1. 개요 및 리소스 관계
- **리소스 타입:** `microsoft.network/azurefirewalls`
- **종속 관계:** 전용 동반(`publicIPAddresses`), 공유 가능(`firewallPolicies`), 기반 인프라(`AzureFirewallSubnet`)

## 2. 실행 절차 명세 (Declarative Procedure Spec)

```json armbackup-procedure
{
  "schemaVersion": "1.0",
  "procedureId": "microsoft.network/azurefirewalls",
  "resourceType": "microsoft.network/azurefirewalls",
  "title": "Azure Firewall 복원·복제 절차",
  "revision": 1,
  "updatedBy": "seed",
  "apiPolicy": {
    "preferredApiVersion": "2024-07-01",
    "fallbackStrategy": "latest-non-preview-ga",
    "deprecatedApiVersions": [],
    "apiMigrations": []
  },
  "relations": {
    "exposure": "top-level",
    "containedTypes": [],
    "exclusiveTypes": ["microsoft.network/publicipaddresses"],
    "shareableTypes": ["microsoft.network/firewallpolicies"],
    "sharedInfraTypes": ["microsoft.network/virtualnetworks/subnets"]
  },
  "projection": {
    "stripPaths": [
      "properties.hubIPAddresses",
      "properties.provisioningState"
    ],
    "immutablePaths": [
      {
        "path": "zones",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "Azure Firewall 가용성 영역은 생성 이후 변경할 수 없습니다."
      },
      {
        "path": "properties.sku.tier",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "Azure Firewall SKU 계층은 제자리에서 변경할 수 없습니다."
      }
    ],
    "customOverrides": []
  },
  "options": [],
  "execution": {
    "stabilizationDelaySeconds": 0,
    "pollIntervalSeconds": 5,
    "pollMaxAttempts": 480,
    "reapplyOnPostVerifyDrift": true,
    "rationale": "선행 공용 IP 및 방화벽 정책 준비 완료 후 AzureFirewallSubnet 바인딩을 적용합니다.",
    "preconditions": ["AzureFirewallSubnet 존재 및 선행 방화벽 정책 Succeeded 확인"],
    "verification": "ipConfigurations 및 firewallPolicy 참조 정합성 확인"
  },
  "knownRemediations": []
}
```

## 3. 진화 이력 (Evolution Changelog)
- `v1` (seed): Azure Firewall 기본 복원·복제 절차 정의.
