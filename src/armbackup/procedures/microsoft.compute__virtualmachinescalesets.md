# Virtual Machine Scale Set 복원·복제 절차 (Runbook)

## 1. 개요 및 리소스 관계
- **리소스 타입:** `microsoft.compute/virtualmachinescalesets` (및 포함 하위 `extensions`)
- **핵심 규칙:** 오케스트레이션 모드(`Uniform` ↔ `Flexible`)는 계열 불변이며, `platformFaultDomainCount` 등 생성 전용 속성은 업데이트 시 현재 값을 유지합니다.

## 2. 실행 절차 명세 (Declarative Procedure Spec)

```json armbackup-procedure
{
  "schemaVersion": "1.0",
  "procedureId": "microsoft.compute/virtualmachinescalesets",
  "resourceType": "microsoft.compute/virtualmachinescalesets",
  "title": "Virtual Machine Scale Set 복원·복제 절차",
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
    "containedTypes": ["microsoft.compute/virtualmachinescalesets/extensions"],
    "exclusiveTypes": [],
    "shareableTypes": [
      "microsoft.network/networksecuritygroups",
      "microsoft.managedidentity/userassignedidentities"
    ],
    "sharedInfraTypes": [
      "microsoft.network/virtualnetworks/subnets",
      "microsoft.network/loadbalancers/backendaddresspools"
    ]
  },
  "projection": {
    "stripPaths": [
      "properties.uniqueId",
      "properties.provisioningState"
    ],
    "immutablePaths": [
      {
        "path": "properties.orchestrationMode",
        "grade": "M1",
        "keepCurrentOnUpdate": false,
        "reason": "VMSS 오케스트레이션 모드(Uniform/Flexible)는 상호 변경할 수 없습니다."
      },
      {
        "path": "properties.platformFaultDomainCount",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "VMSS 장애 도메인 수(platformFaultDomainCount)는 생성 이후 변경할 수 없습니다."
      }
    ],
    "customOverrides": []
  },
  "options": [],
  "cloneScenarios": [
    {"id": "vmss-config", "title": "확장 집합 구성 재생성", "description": "VMSS 모델과 지원 하위 구성을 생성합니다. 기존 인스턴스·디스크 데이터는 복제하지 않습니다.", "effects": {"includeRelated": true}, "portalTodos": ["이미지·확장 비밀값·네트워크와 새 인스턴스의 부팅 및 서비스 상태를 검증하세요."]}
  ],
  "execution": {
    "stabilizationDelaySeconds": 0,
    "pollIntervalSeconds": 5,
    "pollMaxAttempts": 480,
    "reapplyOnPostVerifyDrift": true,
    "rationale": "네트워크·자격 증명 참조 검증 후 확장 집합 프로필과 하위 확장을 순차 적용합니다.",
    "preconditions": ["orchestrationMode 호환성 및 서브넷 연결 검증"],
    "verification": "sku, upgradePolicy, virtualMachineProfile 일치 확인"
  },
  "knownRemediations": [
    {
      "id": "vmss-keep-or-drop-immutable",
      "matchErrorCodes": ["PropertyChangeNotAllowed", "InvalidParameter"],
      "action": "keep-live-or-drop-target",
      "description": "생성 전용 VMSS 속성 충돌 시 현재 값을 유지하거나 제외하고 재시도"
    }
  ],
  "subresourceProcedures": {
    "microsoft.compute/virtualmachinescalesets/extensions": {
      "title": "VMSS Extension 하위 절차",
      "apiPolicy": { "preferredApiVersion": "2024-11-01" },
      "relations": { "exposure": "parent-blade" },
      "projection": { "stripPaths": ["properties.provisioningState"] },
      "execution": { "rationale": "부모 VMSS 적용 직후 확장을 반영합니다." }
    }
  }
}
```

## 3. 진화 이력 (Evolution Changelog)
- `v1` (seed): VMSS 및 Extension 기본 복원·복제 절차 정의.
