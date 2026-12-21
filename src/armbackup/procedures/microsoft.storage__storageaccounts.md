# Storage Account 복원·복제 절차 (Runbook)

## 1. 개요 및 리소스 관계
- **리소스 타입:** `microsoft.storage/storageaccounts` (및 하위 `blobservices`, `fileservices`, `queueservices`, `tableservices`, `managementpolicies`)
- **종속 관계:** 포함 하위 5종(데이터 보호·정적 웹·파일 공유 보호·CORS·수명주기 정책), 기반 인프라(`virtualNetworks/subnets`)
- **주의사항:** 전역 고유 이름(소문자·숫자 3~24자)이 필수이며, `isHnsEnabled`(Data Lake 계층 네임스페이스)는 생성 시 전용 불변 속성입니다.

## 2. 실행 절차 명세 (Declarative Procedure Spec)

```json armbackup-procedure
{
  "schemaVersion": "1.0",
  "procedureId": "microsoft.storage/storageaccounts",
  "resourceType": "microsoft.storage/storageaccounts",
  "title": "Storage Account 및 하위 데이터 보호·수명주기 서비스 복원·복제 절차",
  "revision": 1,
  "updatedBy": "seed",
  "apiPolicy": {
    "preferredApiVersion": "2025-08-01",
    "fallbackStrategy": "latest-non-preview-ga",
    "deprecatedApiVersions": ["2019-06-01", "2021-04-01"],
    "apiMigrations": []
  },
  "relations": {
    "exposure": "top-level",
    "containedTypes": [
      "microsoft.storage/storageaccounts/blobservices",
      "microsoft.storage/storageaccounts/fileservices",
      "microsoft.storage/storageaccounts/queueservices",
      "microsoft.storage/storageaccounts/tableservices",
      "microsoft.storage/storageaccounts/managementpolicies"
    ],
    "exclusiveTypes": [],
    "shareableTypes": [],
    "sharedInfraTypes": ["microsoft.network/virtualnetworks/subnets"]
  },
  "projection": {
    "stripPaths": [
      "properties.primaryEndpoints",
      "properties.secondaryEndpoints",
      "properties.primaryLocation",
      "properties.secondaryLocation",
      "properties.statusOfPrimary",
      "properties.statusOfSecondary",
      "properties.creationTime",
      "properties.keyCreationTime",
      "properties.privateEndpointConnections",
      "properties.accountMigrationInProgress",
      "properties.geoReplicationStats",
      "properties.failoverInProgress",
      "properties.provisioningState"
    ],
    "immutablePaths": [
      {
        "path": "properties.isHnsEnabled",
        "grade": "M2",
        "keepCurrentOnUpdate": true,
        "reason": "계층 구조 네임스페이스(Data Lake Gen2, isHnsEnabled)는 생성 이후 전환할 수 없습니다."
      }
    ],
    "customOverrides": []
  },
  "options": [],
  "cloneScenarios": [
    {"id": "storage-config", "title": "계정·서비스 설정 복제", "description": "계정과 백업된 하위 서비스 설정을 복제합니다. Blob·File·Queue·Table 데이터는 이관하지 않습니다.", "effects": {"includeRelated": false}, "portalTodos": ["필요한 업무 데이터를 별도 이관하고 접근 권한·애플리케이션 연결을 검증하세요."]},
    {"id": "storage-private", "title": "공개 접근을 차단한 계정 생성", "description": "Public Network Access를 Disabled로 생성합니다. Private Endpoint를 자동 생성하지 않으므로 데이터 접근 경로는 후속 설정이 필요합니다.", "effects": {"includeRelated": false, "overrides": [{"path": "properties.publicNetworkAccess", "value": "Disabled"}]}, "portalTodos": ["Private Endpoint·Private DNS와 데이터 접근 권한을 준비한 뒤 업무 데이터를 별도 이관하세요."]}
  ],
  "execution": {
    "stabilizationDelaySeconds": 0,
    "pollIntervalSeconds": 5,
    "pollMaxAttempts": 360,
    "reapplyOnPostVerifyDrift": true,
    "rationale": "스토리지 계정 본체(TLS·네트워크 ACL·암호화) 적용 후 하위 Blob/File/Queue/Table/Lifecycle 정책을 순차 반영합니다.",
    "preconditions": ["복제 시 전역 고유 소문자·숫자 이름(3~24자) 확인"],
    "verification": "본체 속성 및 하위 서비스(데이터 보호·수명주기 정책) 일치 확인"
  },
  "knownRemediations": [
    {
      "id": "storage-drop-unverified-custom-domain",
      "matchErrorCodes": ["CustomDomainNotVerified", "InvalidCustomDomainName"],
      "whenModes": ["clone", "create"],
      "action": "drop-paths",
      "paths": ["properties.customDomain"],
      "description": "복제·신규 생성 시 CNAME 미검증 커스텀 도메인 오류가 발생하면 customDomain을 제외하고 먼저 생성"
    }
  ],
  "subresourceProcedures": {
    "microsoft.storage/storageaccounts/blobservices": {
      "title": "Storage Blob Service (데이터 보호·정적 웹) 하위 절차",
      "apiPolicy": { "preferredApiVersion": "2025-08-01" },
      "relations": { "exposure": "parent-blade" },
      "projection": { "stripPaths": ["sku"] },
      "execution": { "rationale": "부모 스토리지 계정 정착 후 소프트 삭제·버전 관리·피드 구성을 적용합니다." }
    },
    "microsoft.storage/storageaccounts/fileservices": {
      "title": "Storage File Service (파일 공유 보호) 하위 절차",
      "apiPolicy": { "preferredApiVersion": "2025-08-01" },
      "relations": { "exposure": "parent-blade" },
      "projection": { "stripPaths": ["sku"] },
      "execution": { "rationale": "부모 스토리지 계정 정착 후 SMB/NFS 프로토콜 및 공유 소프트 삭제 구성을 적용합니다." }
    },
    "microsoft.storage/storageaccounts/queueservices": {
      "title": "Storage Queue Service 하위 절차",
      "apiPolicy": { "preferredApiVersion": "2025-08-01" },
      "relations": { "exposure": "parent-blade" },
      "projection": { "stripPaths": [] }
    },
    "microsoft.storage/storageaccounts/tableservices": {
      "title": "Storage Table Service 하위 절차",
      "apiPolicy": { "preferredApiVersion": "2025-08-01" },
      "relations": { "exposure": "parent-blade" },
      "projection": { "stripPaths": [] }
    },
    "microsoft.storage/storageaccounts/managementpolicies": {
      "title": "Storage Lifecycle Management Policy 하위 절차",
      "apiPolicy": { "preferredApiVersion": "2025-08-01" },
      "relations": { "exposure": "parent-blade" },
      "projection": { "stripPaths": ["properties.lastModifiedTime"] }
    }
  }
}
```

## 3. 진화 이력 (Evolution Changelog)
- `v1` (seed): Storage Account 본체 및 5종 하위 서비스 기본 복원·복제 절차 정의.
