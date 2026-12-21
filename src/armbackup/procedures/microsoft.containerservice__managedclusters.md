# AKS Managed Cluster 복원·복제 절차 (Runbook)

## 1. 개요 및 리소스 관계
- **리소스 타입:** `microsoft.containerservice/managedclusters`
- **종속 관계:** 공유 가능(`userAssignedIdentities`), 기반 인프라(`virtualNetworks/subnets`)
- **핵심 규칙:** `nodeResourceGroup`, `networkPlugin`, `serviceCidr`는 생성 이후 불변이며, 복제 시 충돌 없는 새 노드 리소스 그룹 이름이 필요합니다.

## 2. 실행 절차 명세 (Declarative Procedure Spec)

```json armbackup-procedure
{
  "schemaVersion": "1.0",
  "procedureId": "microsoft.containerservice/managedclusters",
  "resourceType": "microsoft.containerservice/managedclusters",
  "title": "AKS Managed Cluster 복원·복제 절차",
  "revision": 1,
  "updatedBy": "seed",
  "apiPolicy": {
    "preferredApiVersion": "2025-05-01",
    "fallbackStrategy": "latest-non-preview-ga",
    "deprecatedApiVersions": [],
    "apiMigrations": []
  },
  "relations": {
    "exposure": "top-level",
    "containedTypes": [],
    "exclusiveTypes": [],
    "shareableTypes": ["microsoft.managedidentity/userassignedidentities"],
    "sharedInfraTypes": ["microsoft.network/virtualnetworks/subnets"]
  },
  "projection": {
    "stripPaths": [
      "properties.fqdn",
      "properties.privateFQDN",
      "properties.azurePortalFQDN",
      "properties.currentKubernetesVersion",
      "properties.maxAgentPools",
      "properties.provisioningState",
      "properties.powerState"
    ],
    "immutablePaths": [
      {
        "path": "properties.nodeResourceGroup",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "AKS 노드 리소스 그룹(nodeResourceGroup) 이름은 생성 이후 변경할 수 없습니다."
      },
      {
        "path": "properties.networkProfile.networkPlugin",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "AKS 네트워크 플러그인은 생성 이후 변경할 수 없습니다."
      },
      {
        "path": "properties.networkProfile.serviceCidr",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "AKS 서비스 CIDR은 생성 이후 변경할 수 없습니다."
      }
    ],
    "customOverrides": []
  },
  "options": [],
  "cloneScenarios": [
    {"id": "aks-config", "title": "클러스터 구성 재생성", "description": "클러스터 제어 평면 구성을 재생성합니다. Kubernetes 워크로드·볼륨 데이터는 별도 복구 대상입니다.", "effects": {"includeRelated": true}, "portalTodos": ["지원 Kubernetes 버전·Identity 권한·네트워크·이미지 접근을 확인하고 워크로드·볼륨을 별도 복구하세요."]}
  ],
  "execution": {
    "stabilizationDelaySeconds": 0,
    "pollIntervalSeconds": 5,
    "pollMaxAttempts": 600,
    "reapplyOnPostVerifyDrift": true,
    "rationale": "제어 평면 네트워크·인증·에이전트 풀 프로필을 검증 후 클러스터 구성을 반영합니다.",
    "preconditions": [
      "복제 시 고유 nodeResourceGroup 지정 확인",
      "지원 중인 Kubernetes 버전 여부 확인"
    ],
    "verification": "agentPoolProfiles, networkProfile, apiServerAccessProfile 일치 확인"
  },
  "knownRemediations": []
}
```

## 3. 진화 이력 (Evolution Changelog)
- `v1` (seed): AKS Managed Cluster 기본 복원·복제 절차 정의.
