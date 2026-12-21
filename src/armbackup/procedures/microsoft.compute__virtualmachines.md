# Virtual Machine 복원·복제 절차 (Runbook)

## 1. 개요 및 리소스 관계
- **리소스 타입:** `microsoft.compute/virtualmachines` (및 포함 하위 `extensions`)
- **종속 관계:** 포함 하위(`extensions`), 전용 동반(`networkInterfaces`, `disks`), 공유 가능(`networkSecurityGroups`, `userAssignedIdentities`), 기반 인프라(`subnets`)
- **상태 주의:** 생성 전용 속성(`zones`, `availabilitySet`, `computerName`, `adminUsername`)은 업데이트 시 현재 값을 유지하며, 비밀값(`adminPassword`, `protectedSettings`)은 제외합니다.

## 2. 실행 절차 명세 (Declarative Procedure Spec)

```json armbackup-procedure
{
  "schemaVersion": "1.0",
  "procedureId": "microsoft.compute/virtualmachines",
  "resourceType": "microsoft.compute/virtualmachines",
  "title": "Virtual Machine 및 Extension 복원·복제 절차",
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
    "containedTypes": ["microsoft.compute/virtualmachines/extensions"],
    "exclusiveTypes": [
      "microsoft.network/networkinterfaces",
      "microsoft.compute/disks"
    ],
    "shareableTypes": [
      "microsoft.network/networksecuritygroups",
      "microsoft.managedidentity/userassignedidentities"
    ],
    "sharedInfraTypes": ["microsoft.network/virtualnetworks/subnets"]
  },
  "projection": {
    "stripPaths": [
      "properties.vmId",
      "properties.instanceView",
      "properties.provisioningState"
    ],
    "immutablePaths": [
      {
        "path": "zones",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "Virtual Machine 가용성 영역은 일반 업데이트로 변경할 수 없습니다."
      },
      {
        "path": "properties.availabilitySet.id",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "Availability Set은 VM 생성 시에만 지정할 수 있습니다."
      },
      {
        "path": "properties.osProfile.computerName",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "OS 호스트 이름(computerName)은 생성 이후 제어 평면에서 변경할 수 없습니다."
      },
      {
        "path": "properties.osProfile.adminUsername",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "관리자 계정 이름(adminUsername)은 생성 이후 변경할 수 없습니다."
      }
    ],
    "customOverrides": []
  },
  "options": [],
  "cloneScenarios": [
    {"id": "vm-related", "title": "VM·NIC·디스크 구성 동반 복제", "description": "지원되는 연관 자원의 제어 평면 구성을 함께 생성합니다. 디스크 데이터 복구는 보장하지 않으며 유효한 이미지·디스크 공급원이 필요합니다.", "effects": {"includeRelated": true}, "portalTodos": ["OS·데이터 디스크 공급원·새 로그인 정보·확장 비밀값 및 실제 부팅을 검증하세요."]}
  ],
  "execution": {
    "stabilizationDelaySeconds": 0,
    "pollIntervalSeconds": 5,
    "pollMaxAttempts": 480,
    "reapplyOnPostVerifyDrift": true,
    "rationale": "선행 관리 디스크 및 NIC 준비 완료 후 VM 본체를 적용하고 이어서 확장(Extension)을 구성합니다.",
    "preconditions": [
      "선행 Managed Disk 및 NIC provisioningState=Succeeded 확인",
      "할당 해제(Deallocated) 필요 SKU 변경 여부 점검"
    ],
    "verification": "hardwareProfile, storageProfile, networkProfile 및 하위 확장 상태 확인"
  },
  "knownRemediations": [
    {
      "id": "vm-keep-or-drop-rejected-osprofile",
      "matchErrorCodes": ["PropertyChangeNotAllowed", "InvalidParameter"],
      "action": "keep-live-or-drop-target",
      "description": "생성 전용 OS/스토리지 속성 변경 거부 시 업데이트면 현재 값을 유지하고 생성/복제면 제외 후 재시도"
    }
  ],
  "subresourceProcedures": {
    "microsoft.compute/virtualmachines/extensions": {
      "title": "Virtual Machine Extension 하위 절차",
      "apiPolicy": { "preferredApiVersion": "2024-11-01" },
      "relations": { "exposure": "parent-blade" },
      "projection": { "stripPaths": ["properties.instanceView", "properties.provisioningState"] },
      "execution": { "rationale": "부모 VM 프로비저닝 완료 직후 확장을 적용합니다." }
    }
  }
}
```

## 3. 진화 이력 (Evolution Changelog)
- `v1` (seed): Virtual Machine 및 Extension 기본 복원·복제 절차 정의.
