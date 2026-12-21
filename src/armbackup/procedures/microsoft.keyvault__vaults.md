# Key Vault 복원·복제 절차 (Runbook)

## 1. 개요 및 리소스 관계
- **리소스 타입:** `microsoft.keyvault/vaults`
- **주의사항:** 전역 고유 볼트 이름(3~24자)을 가지며 Soft-Delete 상태 볼트와 이름이 겹치면 생성이 거부됩니다. 데이터 평면 비밀·키·인증서 값 자체는 제어 평면 백업 대상이 아니며 접근 정책·RBAC 모드·네트워크 ACL을 복원·복제합니다.

## 2. 실행 절차 명세 (Declarative Procedure Spec)

```json armbackup-procedure
{
  "schemaVersion": "1.0",
  "procedureId": "microsoft.keyvault/vaults",
  "resourceType": "microsoft.keyvault/vaults",
  "title": "Key Vault 제어 평면 복원·복제 절차",
  "revision": 1,
  "updatedBy": "seed",
  "apiPolicy": {
    "preferredApiVersion": "2024-11-01",
    "fallbackStrategy": "latest-non-preview-ga",
    "deprecatedApiVersions": [],
    "apiMigrations": []
  },
  "relations": {
    "exposure": "top-level",
    "containedTypes": [],
    "exclusiveTypes": [],
    "shareableTypes": [],
    "sharedInfraTypes": ["microsoft.network/virtualnetworks/subnets"]
  },
  "projection": {
    "stripPaths": [
      "properties.vaultUri",
      "properties.hsmPoolResourceId",
      "properties.privateEndpointConnections",
      "properties.provisioningState"
    ],
    "immutablePaths": [
      {
        "path": "properties.tenantId",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "Key Vault의 Entra 테넌트 ID는 변경할 수 없습니다."
      },
      {
        "path": "properties.enablePurgeProtection",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "활성화된 영구 삭제 방지(Purge Protection)는 해제할 수 없습니다."
      }
    ],
    "customOverrides": []
  },
  "options": [],
  "cloneScenarios": [
    {"id": "vault-config", "title": "Vault 구성만 복제", "description": "Vault 설정을 복제합니다. 비밀·키·인증서 값과 RBAC 역할 할당은 복제하지 않습니다.", "effects": {"includeRelated": false}, "portalTodos": ["대상 주체의 권한·네트워크를 설정하고 비밀·키·인증서를 별도 공급·검증하세요."]}
  ],
  "execution": {
    "stabilizationDelaySeconds": 0,
    "pollIntervalSeconds": 5,
    "pollMaxAttempts": 240,
    "reapplyOnPostVerifyDrift": true,
    "rationale": "볼트 SKU·RBAC 권한 모델·방화벽 네트워크 규칙(networkAcls)을 적용합니다.",
    "preconditions": ["복제 시 전역 고유 볼트 이름(3~24자) 및 Soft-Delete 충돌 여부 확인"],
    "verification": "sku, enableRbacAuthorization, networkAcls 일치 확인"
  },
  "knownRemediations": []
}
```

## 3. 진화 이력 (Evolution Changelog)
- `v1` (seed): Key Vault 기본 복원·복제 절차 정의.
