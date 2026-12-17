# WAF Policy 복원·복제 절차 (Runbook)

## 1. 개요 및 리소스 관계
- **리소스 타입:** `microsoft.network/applicationgatewaywebapplicationfirewallpolicies`
- **역할:** Application Gateway에 연결되는 공유 가능(`shareable`) 웹 방화벽 정책입니다. 동일 구독·리전 복제 시 원본 공유 또는 신규 동반 복제를 선택할 수 있으며, 타 구독·타 리전 복제 시 자동 동반 생성됩니다.

## 2. 실행 절차 명세 (Declarative Procedure Spec)

```json armbackup-procedure
{
  "schemaVersion": "1.0",
  "procedureId": "microsoft.network/applicationgatewaywebapplicationfirewallpolicies",
  "resourceType": "microsoft.network/applicationgatewaywebapplicationfirewallpolicies",
  "title": "Application Gateway WAF Policy 복원·복제 절차",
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
      "properties.applicationGateways",
      "properties.httpListeners",
      "properties.pathBasedRules",
      "properties.provisioningState",
      "properties.resourceState"
    ],
    "immutablePaths": [],
    "customOverrides": []
  },
  "options": [],
  "execution": {
    "stabilizationDelaySeconds": 0,
    "pollIntervalSeconds": 5,
    "pollMaxAttempts": 240,
    "reapplyOnPostVerifyDrift": true,
    "rationale": "주 게이트웨이 적용 전에 관리형·커스텀 WAF 규칙 세트를 먼저 생성·갱신합니다.",
    "preconditions": ["연결 역참조(applicationGateways, httpListeners) 제거 확인"],
    "verification": "WAF 정책 규칙 세트 및 policySettings 일치 확인"
  },
  "knownRemediations": []
}
```

## 3. 진화 이력 (Evolution Changelog)
- `v1` (seed): WAF Policy 기본 복원·복제 절차 정의.
