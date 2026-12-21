# NAT Gateway 복원·복제 절차 (Runbook)

## 1. 개요 및 리소스 관계
- **리소스 타입:** `microsoft.network/natgateways`
- **종속 관계:** 전용 동반(`publicIPAddresses`), 읽기 전용 역참조(`subnets` 제외)

## 2. 실행 절차 명세 (Declarative Procedure Spec)

```json armbackup-procedure
{
  "schemaVersion": "1.0",
  "procedureId": "microsoft.network/natgateways",
  "resourceType": "microsoft.network/natgateways",
  "title": "NAT Gateway 복원·복제 절차",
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
    "shareableTypes": [],
    "sharedInfraTypes": []
  },
  "projection": {
    "stripPaths": [
      "properties.subnets",
      "properties.provisioningState",
      "properties.resourceGuid"
    ],
    "immutablePaths": [
      {
        "path": "zones",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "NAT Gateway 가용성 영역은 생성 이후 변경할 수 없습니다."
      }
    ],
    "customOverrides": []
  },
  "options": [],
  "cloneScenarios": [
    {"id": "nat-new", "title": "새 아웃바운드 NAT 구성", "description": "새 NAT Gateway와 필수 전용 자원을 생성합니다. 기존 서브넷 연결은 변경하지 않습니다.", "effects": {"includeRelated": true}, "portalTodos": ["대상 서브넷을 연결하고 새 아웃바운드 IP의 외부 허용 목록을 갱신·검증하세요."]}
  ],
  "execution": {
    "stabilizationDelaySeconds": 0,
    "pollIntervalSeconds": 5,
    "pollMaxAttempts": 240,
    "reapplyOnPostVerifyDrift": true,
    "rationale": "전용 공용 IP 생성 후 유휴 시간 및 아웃바운드 IP 연결을 구성합니다.",
    "preconditions": ["Standard SKU 공용 IP 준비 완료 확인"],
    "verification": "publicIpAddresses 및 idleTimeoutInMinutes 일치 확인"
  },
  "knownRemediations": []
}
```

## 3. 진화 이력 (Evolution Changelog)
- `v1` (seed): NAT Gateway 기본 복원·복제 절차 정의.
