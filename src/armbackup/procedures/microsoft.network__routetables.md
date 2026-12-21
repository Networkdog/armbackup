# Route Table 복원·복제 절차 (Runbook)

## 1. 개요 및 리소스 관계
- **리소스 타입:** `microsoft.network/routetables`
- **핵심 규칙:** 연결된 서브넷 역참조(`subnets`)는 제외하고 사용자 정의 경로(`routes`) 및 BGP 전파 설정(`disableBgpRoutePropagation`)만 복원·복제합니다.

## 2. 실행 절차 명세 (Declarative Procedure Spec)

```json armbackup-procedure
{
  "schemaVersion": "1.0",
  "procedureId": "microsoft.network/routetables",
  "resourceType": "microsoft.network/routetables",
  "title": "Route Table 복원·복제 절차",
  "revision": 1,
  "updatedBy": "seed",
  "apiPolicy": {
    "preferredApiVersion": "2024-05-01",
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
      "properties.subnets",
      "properties.provisioningState",
      "properties.resourceGuid"
    ],
    "immutablePaths": [],
    "customOverrides": []
  },
  "options": [],
  "cloneScenarios": [
    {"id": "route-template", "title": "미연결 라우팅 템플릿", "description": "Route Table만 생성합니다. 원본 next hop IP를 자동 변환하거나 기존 서브넷에 연결하지 않습니다.", "effects": {"includeRelated": false}, "portalTodos": ["대상 네트워크의 주소와 NVA next hop을 검토하고 서브넷 연결·유효 경로를 검증하세요."]}
  ],
  "execution": {
    "stabilizationDelaySeconds": 0,
    "pollIntervalSeconds": 5,
    "pollMaxAttempts": 180,
    "reapplyOnPostVerifyDrift": true,
    "rationale": "서브넷 연결을 유지한 채 사용자 정의 라우팅 테이블 경로만 안전하게 반영합니다.",
    "preconditions": ["가상 어플라이언스 Next Hop IP 유효성 확인"],
    "verification": "routes 및 disableBgpRoutePropagation 설정 일치 확인"
  },
  "knownRemediations": []
}
```

## 3. 진화 이력 (Evolution Changelog)
- `v1` (seed): Route Table 기본 복원·복제 절차 정의.
