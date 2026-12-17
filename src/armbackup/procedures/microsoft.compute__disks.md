# Managed Disk 복원·복제 절차 (Runbook)

## 1. 개요 및 리소스 관계
- **리소스 타입:** `microsoft.compute/disks`
- **핵심 규칙:** 연결 VM 역참조(`managedBy`, `managedByExtended`) 및 런타임 상태(`diskState`, `uniqueId`)는 제외하며, 가용성 영역과 `creationData.createOption`은 생성 이후 불변입니다.

## 2. 실행 절차 명세 (Declarative Procedure Spec)

```json armbackup-procedure
{
  "schemaVersion": "1.0",
  "procedureId": "microsoft.compute/disks",
  "resourceType": "microsoft.compute/disks",
  "title": "Managed Disk 복원·복제 절차",
  "revision": 1,
  "updatedBy": "seed",
  "apiPolicy": {
    "preferredApiVersion": "2025-01-02",
    "fallbackStrategy": "latest-non-preview-ga",
    "deprecatedApiVersions": [],
    "apiMigrations": []
  },
  "relations": {
    "exposure": "top-level",
    "containedTypes": [],
    "exclusiveTypes": [],
    "shareableTypes": [],
    "sharedInfraTypes": []
  },
  "projection": {
    "stripPaths": [
      "properties.managedBy",
      "properties.managedByExtended",
      "properties.diskState",
      "properties.diskSizeBytes",
      "properties.diskIOPSReadWrite",
      "properties.diskMBpsReadWrite",
      "properties.uniqueId",
      "properties.shareInfo",
      "properties.LastOwnershipUpdateTime",
      "properties.burstingEnabledTime",
      "properties.timeCreated",
      "properties.provisioningState"
    ],
    "immutablePaths": [
      {
        "path": "zones",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "관리 디스크의 가용성 영역은 생성 이후 변경할 수 없습니다."
      },
      {
        "path": "properties.creationData.createOption",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "디스크 생성 옵션(createOption)은 생성 이후 변경할 수 없습니다."
      }
    ],
    "customOverrides": []
  },
  "options": [],
  "execution": {
    "stabilizationDelaySeconds": 0,
    "pollIntervalSeconds": 5,
    "pollMaxAttempts": 240,
    "reapplyOnPostVerifyDrift": true,
    "rationale": "VM 연결 전 디스크 SKU·크기·암호화 정책을 먼저 생성·갱신합니다.",
    "preconditions": ["디스크 크기 축소 불가 제약 및 연결 상태 확인"],
    "verification": "sku, diskSizeGB 및 provisioningState=Succeeded 확인"
  },
  "knownRemediations": []
}
```

## 3. 진화 이력 (Evolution Changelog)
- `v1` (seed): Managed Disk 기본 복원·복제 절차 정의.
