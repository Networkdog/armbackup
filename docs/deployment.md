# App Service 콘솔 배포

> 범위: 운영자가 준비할 Azure 리소스·Private Endpoint·기존 Workspace 연결과 배포 절차. 이 문서의 설정은 자동 적용되지 않는다.

**한 줄 요약** — Python App Service와 사설 Blob 연결을 준비하고 GitHub Actions의 OIDC 인증으로 콘솔 ZIP을 배포한다. 예약 작업은 웹 프로세스 내부에서 실행한다.

## 새 구독의 공용 호스팅 재구성

현재 [인프라](../infra/main.bicep)는 삭제된 이전 LAB 대신 배포 대상 구독의 공용 기반을 참조한다.
[파라미터](../infra/main.parameters.json)의 기본 리전은 Korea Central이다. 2026-12-20(UTC) 증분 인프라 배포 `armbackup-hosting-af0c`가 성공했으며 기존 공용 기반과 삭제 방지 잠금을 보존했다.
앱 주소는 **https://app-armbackup-krc-af0c.azurewebsites.net/**이다. 코드 배포와 검증 결과는 [GitHub Actions](https://github.com/Networkdog/armbackup/actions/workflows/appservice.yml)에서 확인한다.

- `rg-copilot-shared-krc`의 기존 `vnet-copilot-shared-krc`, `law-copilot-shared-krc`, `appi-copilot-shared-krc`와 `protect-shared-foundation` 잠금은 보존한다. VNet·Workspace를 전체 재배포하거나 잠금을 해제하지 않는다.
- `rg-copilot-hosting-krc`에 공용 Linux B1 Plan `asp-copilot-hosting-krc`와 Blob Private DNS zone을 만든다. 앱 전용 `rg-armbackup-krc-af0c`에는 `app-armbackup-krc-af0c`, 전용 Storage, Blob Private Endpoint, 로그 수집 DCR, Actions 전용 관리 ID를 둔다.
- 공용 VNet에는 `snet-appservice-hosting=10.240.2.0/24`만 추가하여 App Service에 위임한다. 기존 서브넷과 주소 공간은 바꾸지 않는다. Blob PE는 기존 `snet-private-endpoints`를 사용한다.
- Storage는 `publicNetworkAccess=Disabled`, `allowSharedKeyAccess=false`를 유지한다. 런타임 관리 ID에는 앱 전용 container의 Blob 권한과 DCR·Workspace 권한을 부여한다. 기존 구독 전체 조회·복원 동작을 위해 런타임 ID의 Reader·Contributor 권한은 유지한다.
- Actions는 런타임 ID와 별개인 user-assigned managed identity를 사용한다. 이 ID에는 **해당 Web App의 Website Contributor만** 부여한다. GitHub의 실제 immutable subject `repo:Networkdog@35480494/armbackup@1440352226:ref:refs/heads/main`에만 federation을 연결한다. Entra 앱 등록 권한이나 장기 배포 비밀은 필요하지 않다. [공식 OIDC 관리 ID 안내](https://learn.microsoft.com/azure/developer/github/connect-from-azure-openid-connect).
- SCM·FTP 기본 인증은 계속 비활성화한다. 웹 콘솔은 기존 비밀번호 인증을 사용하며, 사용자명과 salted scrypt hash는 App Service 설정에만 전달한다. 비밀번호와 hash를 저장소·GitHub 변수·공개 배포 출력에 넣지 않는다.
- 공용 기반과 상시 운영 호스팅에는 만료 태그를 붙이지 않으며 자동 삭제하지 않는다. 별도 임시 실험 환경의 보존 정책과 구분한다.

배포 전에 `Microsoft.Web` 등록, Korea Central B1 할당량, 신규 서브넷의 미사용 상태, 기존 Workspace 연결을 검증한다. 이번 배포에서는 등록 후 B1 사용량 `0/10`을 확인했고, ARM what-if에서 삭제와 기존 공용 기반 변경이 없음을 확인했다.
구독 범위 증분 배포에 [파라미터](../infra/main.parameters.json)를 사용하되 `localAuthPasswordHash`는 별도의 안전한 입력으로 전달해야 한다.
인프라 출력의 `deployConfig`를 `ARMBACKUP_DEPLOY_CONFIG` repository variable로 저장하고,
`deploymentClientId`와 실제 앱 이름·RG·구독·테넌트를 각각 `AZURE_CLIENT_ID`, `AZURE_WEBAPP_NAME`, `AZURE_RESOURCE_GROUP`, `AZURE_SUBSCRIPTION_ID`, `AZURE_TENANT_ID`에 설정한다.
이 출력에는 비밀번호나 hash가 포함되지 않는다.

[워크플로](../.github/workflows/appservice.yml)는 기존 [호스팅 패키저](../scripts/package_appservice.py)를 사용한다.
패키지에 `hosted/console.json`, `hosted/capture.json`, 배포 커밋 marker를 포함하며, main에서만 배포한다.
배포 후 해당 커밋의 `/health`, 실제 Azure 연결, 동시 요청, 익명 API 차단, SCM·FTP 기본 인증 비활성화를 확인한다.
`restore_enabled=true`, `inventory_scope=subscription`, 웹 프로세스 내부 예약 작업을 유지한다.

2026-12-20 조회 기준 고정비 추정은 Linux B1 `USD 0.018/시간`과 Standard Private Endpoint `USD 0.01/시간`의 합계로
730시간에 **약 USD 20.44/월**이다. Storage·DNS·로그·PE 데이터 처리·전송·Actions·세금은 별도이며,
크레딧 잔액과 실제 B1 할당량을 보장하지 않는다. [공식 Retail Prices API](https://prices.azure.com/api/retail/prices).

## 이전 테스트 환경의 검증 기록

아래는 삭제된 이전 구독·LAB에서의 기록이다. 이전 리소스 이름, 신원, URL을 현재 배포에 사용하지 않는다.

- Korea Central의 `rg-armbackup-dev-f4bc`: Linux B1 `asp-armbackup-dev-f4bc`, 앱 `app-armbackup-dev-f4bc`. 접속: **https://app-armbackup-dev-f4bc.azurewebsites.net/**.
- `infra/main.bicep`는 신규 호스팅 RG/VNet·Blob Private Endpoint·사설 DNS를 만들고 기존 LAB Storage·Workspace·DCR을 재사용한다. Storage의 public network/shared key 차단을 유지한다. 데이터베이스는 없다.
- `--hosted`는 App Service 실행 환경·정확한 HTTPS Host/Origin·EasyAuth의 지정 tenant/operator를 요구한다. `/health` 외에는 인증을 강제한다. 외부 링크·로그인 리디렉션에서 돌아오는 `/`·`/index.html`의 최상위 문서 탐색(GET/HEAD)은 허용하되 API·스크립트·iframe·POST의 cross-site 요청과 다른 Host/Origin은 계속 거부한다. 이 프록시가 검증한 `X-MS-CLIENT-PRINCIPAL`만 신뢰하므로 일반 인터넷 서버에서 이 헤더를 만들어 실행하면 안 된다.
- 앱 관리 ID: 설정한 구독 전체 **Reader·Contributor**, 기존 Storage의 **Storage Blob Data Contributor**, DCR의 **Monitoring Metrics Publisher**, Workspace의 **Log Analytics Reader**. 사용자 승인으로 콘솔의 기본 `inventory_scope=subscription`은 조회·백업·복원·복제를 구독 전체 RG에 허용한다. LAB 소유 태그는 불필요하고 다른 구독의 원본은 차단한다. 복제를 다른 구독·RG에 만들려면 그 대상에 관리 ID의 Reader·Contributor를 별도로 부여해야 한다([복제 위치](restore.md#복제-위치-다른-구독리소스-그룹)). Contributor는 RBAC 역할 부여/데이터 평면 권한을 대체하지 않는다. 기존 저장소/로그 RG 이름은 인프라 위치로 유지한다.
- GitHub 배포 앱은 런타임 MI와 별도다. 실제 토큰의 `repo:Networkdog@35480494/armbackup@1440352226:ref:refs/heads/main` OIDC만 허용하며 새 호스팅 RG의 **Website Contributor**를 사용한다. 이 저장소는 owner/repository ID가 포함된 immutable subject를 사용하므로 이름만 있는 예전 subject로 만들면 로그인이 실패한다. [공식 전환 안내](https://learn.microsoft.com/entra/workload-id/workload-identities-github-immutable-subjects). 저장된 Azure 배포 비밀은 없다. Entra 웹 로그인 비밀은 App Service의 보안 설정에 별도로 존재하며 만료 전에 교체해야 한다. **고객 구독 배포·환경 변수·로그인 방식(`ARMBACKUP_AUTH_MODE=entra|password`) 선택은 [customer-deployment.md](customer-deployment.md)를 따른다.**
- EasyAuth의 cookie POST 출처 검사에 맞춰 `login.allowedExternalRedirectUrls`에 **현재 앱의 정확한 HTTPS 기본 출처만** 등록한다. wildcard CORS·AllowAnonymous·운영자 허용 목록 해제는 사용하지 않는다. [공식 CSRF 검사 조건](https://learn.microsoft.com/azure/app-service/overview-authentication-authorization#mitigation-of-cross-site-request-forgery)을 참고한다. 빈/HTML 401·403 응답은 JSON 파싱 오류가 아니라 인증/접근 거부로 표시한다.
- [자동 배포](../.github/workflows/appservice.yml): 모든 push에서 Python/JS·lint/type 검사, main만 Oryx ZIP 배포 후 확인한다. 배포 단계는 새 컨테이너가 교체되기 전에 끝나므로 게이트는 `/health`가 방금 배포한 커밋(`build`, 패키저가 `hosted/build.json`에 기록)을 보고할 때까지 기다린 뒤, 동시 12건×5회가 모두 200인지(인증 프록시의 업스트림 연결 문제 감지)와 익명 API 차단을 확인한다. 실제 `defaultHostName`을 조회하므로 지역/해시가 포함된 기본 호스트도 처리한다.

Repository variables: `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, `AZURE_WEBAPP_NAME`, `AZURE_RESOURCE_GROUP`, `ARMBACKUP_DEPLOY_CONFIG`. 마지막 값은 `console`·`capture` JSON이며 현재 `inventory_scope=subscription`, `archive_mode=blob`, `credential=managed_identity`, `require_private_endpoint=true`를 사용한다. 비밀·토큰·로컬 경로를 넣지 않는다. [패키저](../scripts/package_appservice.py)는 애플리케이션 소스/정적 자산/명시한 설정만 포함한다.

Startup: `PYTHONPATH="$PWD/src${PYTHONPATH:+:$PYTHONPATH}" python -m armbackup.webui --hosted --port 8000 --live-config "$PWD/hosted/console.json"`. Oryx가 압축 배포물을 임시 실행 경로에 풀 수 있으므로 `/home/site/wwwroot/src`로 고정하지 않으며 기존 `PYTHONPATH`(`antenv` `site-packages`)를 보존한다. 첫 Oryx 빌드·시작은 수 분 걸릴 수 있다. SCM/FTP 기본 인증은 최종 IaC에서도 차단하며 Actions는 Entra OIDC를 사용한다.

호스팅 콘솔의 HTTP 요청은 Azure를 호출하지 않는다. `GET /api/state`는 Blob 저장본과 수집 상태만 읽고, `fresh=1`도 수집을 시작하지 않으며 `POST /api/state/refresh`는 거부한다. 실제 백업·복원 작업은 서버에서 기존 범위·목적지·현재 형상을 검증한다. 로컬 비호스팅 콘솔은 기존 프로세스 수집 방식을 유지한다.

**수집은 웹 프로세스 안의 독립 수집 스레드(`SnapshotScheduler`)가 한다.** 시작 직후 한 번, 이후 5분마다(백업·복원 작업 종료 시에는 즉시) `collect_once`로 ARM·Activity Log·백업 기록·변경 이력·관계 그래프를 읽어 SHA 검증 후 Blob에 게시한다. 실행 중인 작업이 있으면 15초 간격으로 미룬다. 일일 원본 백업 작업을 대체하거나 새 백업 run을 만들지는 않는다. 같은 코드를 수동 실행하려면 `python -m armbackup.collector --console-config …`.

**화면 수집용 WebJob은 사용하지 않는다.** 이 앱은 Oryx 빌드로 배포하며 매니페스트가 `CompressDestinationDir="true"`라 배포 ZIP 전체가 `/home/site/wwwroot/output.tar.zst`로 압축된다. 컨테이너 시작 때 임시 경로에 풀릴 뿐이라 ZIP 안의 `App_Data/jobs/…`는 Kudu가 스캔하는 `/home/site/wwwroot/App_Data/jobs`에 존재하지 않는다(2026-11-09 SCM에서 확인, WebJob API 409). 그래서 2026-11-04에 넣은 `armbackup-snapshot` WebJob은 한 번도 실행되지 않았다. [패키저](../scripts/package_appservice.py)와 `package_appservice` 테스트는 `App_Data/` 항목이 ZIP에 없음을 검증한다.

**Always On에 의존하지 않는다.** 2026-11-03·2026-11-05에 `alwaysOn`이 `false`로 되돌려졌고 11/5 15:37(UTC)의 PATCH는 다른 테넌트(`975f013f-…`)의 앱 전용 주체(앱 ID `a1a9c5b6-…`)가 ARM `2021-01-15`로 보낸 것이다. 이 앱의 소유 범위 밖의 외부 자동화라 막을 수 없다. App Service 상태 검사(`/health`, 1분 간격)가 프로세스를 유지하며 컨테이너 로그에서 11/5~11/9 같은 인스턴스가 계속 동작한 것을 확인했다. 배포 워크플로는 더 이상 Always On을 게이트로 요구하지 않는다.

**수집 상태 확인:** 공개 `/health`의 `collector`가 `{"state": "Starting|Running|Succeeded|Failed", "finishedAt", "observedAt", "errorCode"}`를 보여 준다(오류 문구는 포함하지 않는다). 상세 오류는 로그인한 화면의 수집 상태와 App Service 로그의 `snapshot_published`/`snapshot_collection_failed` 줄로 확인한다. 첫 저장본이나 현재 구성의 저장본이 없으면 UI는 무한 로딩 대신 미수집/수집 중/실패를 표시하고 1분마다 Blob 결과만 다시 확인한다. 저장본이 있으면 `3분 전 수집`처럼 표시하며 수집 실패·15분 초과는 마지막 정상 화면을 읽기 전용으로 유지한다. 주기가 짧아도 API 제한·긴 실행 때문에 정확히 5분 이내 최신화를 보장하지는 않는다. 프로세스 재시작(배포·플랫폼 이벤트) 중에는 수집도 멈추며 시작 직후 다시 수집한다. [초기 로딩·일관성 계약](comparison-ui.md#db-없는-초기-로딩과-일관성).

브라우저는 Blob 저장본을 먼저 표시하고 내용 hash가 다른 결과만 화면에 반영한다.

기본 비용 추정은 B1 $13.14 + Private Endpoint $7.30 = **약 USD20.44/월**(730시간, 확인 당시 [공식 Retail Prices API](https://prices.azure.com/api/retail/prices)의 Korea Central/Global 단가). Storage·DNS·로그·전송·Actions·세금은 별도다. B1 사전 quota는 확정하지 못했지만 실제 배포는 성공했다. [검증 기록](validation.md)과 구분해 읽는다.

**일일 백업은 웹 프로세스 안의 예약 스레드(`BackupScheduler`)가 실행한다.** WebJob은 위 Oryx 압축 때문에 배포 앱에서 보이지 않으므로 쓰지 않는다. 관리자 메뉴에서 KST 시각을 하루 1회로 지정하며 기본값은 02:00이다(저장 위치: Blob `console/schedule-settings/`). 1분마다 확인해 시각이 지나면 저장된 백업 대상 정책으로 백업하고 manifest의 `kind`를 `scheduled`(화면 표기 “일일 백업”)로 남긴다. 날짜·회차별 claim Blob(`console/schedule-runs/<KST일자>-<회차>.claim.json`, 덮어쓰기 금지)으로 재시작·다중 인스턴스의 중복 실행을 막고, 실패하면 15분 뒤 하루 최대 3회 재시도한다. 앱이 꺼져 있었다면 예정 시각 뒤 3시간 안에 켜질 때만 바로 실행하고 그보다 늦으면 다음 날 실행한다. 아래 WebJob 절의 CLI WebJob과 같이 켜면 하루 두 번 백업되므로 하나만 사용한다.

아래는 별도 **CLI 일일 원본 백업** WebJob/운영 분리 지침이다. 콘솔 화면 수집과 일일 백업은 위의 웹 프로세스 내부 스레드이며 WebJob이 아니다. 현재 단일 운영자 LAB의 백업/복원 실행 신원과 운영 권장 신원 분리를 혼동하지 않는다. 정리는 사용자가 필요할 때 `az group delete --name rg-armbackup-dev-f4bc --yes --no-wait`로 수행하며 기존 LAB의 백업·로그와 구독 Reader 역할, Entra 앱은 별도로 검토한다.

## 1. 인프라·신원 사전 준비

- 대상 리전: 사용자 미지정 시 Korea Central을 검토하되 **실제 구독의 App Service Python 런타임·Plan/SKU 지원과 quota를 확인**한다. 이 저장소는 리전별 배포를 실증하지 않았다.
- Linux x86_64 Python 3.12 코드 기반 App Service와 유료 App Service Plan. 앱은 백업 전용, Always On 활성화.
- 동일 리전 VNet의 App Service integration 전용 delegated subnet, Blob PE가 있는 reachable VNet·피어링·DNS.
- 기존 Storage Account의 Blob container. Public network access 차단, Blob PE 승인·사설 DNS 준비. 이 코드는 container를 만들지 않는다.
- 지정한 **기존** Log Analytics Workspace, custom table, Direct DCR 또는 DCR+사설 DCE.
- App Service의 관리 ID. 별도 Worker VM이나 Automation Account는 필요하지 않다.
- **추가 확정 요구:** 비교/복원 UI도 App Service에 호스팅하며 백업 실행기와 동일 App Service Plan을 사용한다. 승인 LAB의 단일 운영자 호스팅은 위 절을 따른다. **다중 사용자/테넌트 프로덕션 UI 인증·인가를 완성한 것은 아니다.**

기존 Plan을 사용하면 앱과 WebJob의 CPU·메모리·스케일을 공유한다. 이번 결정은 **동일 Plan 사용**이므로 UI를 위해 임의로 별도 Plan을 생성하지 않는다. 컴퓨트 격리가 필요해지면 이 결정의 변경을 별도로 검토한다. 일일 실행만 하더라도 Plan 과금은 발생한다. (근거: [Plan 자원·과금](https://learn.microsoft.com/azure/app-service/overview-hosting-plans))

### UI 앱 구성 — 운영 호스팅 권장안

같은 Plan 안에 백업 Web App과 비교/복원 UI Web App을 분리하고 관리 ID·앱 설정·배포를 나누는 안을 권장한다. **별도 앱 수와 복원 executor까지 확정한 것은 아니다.** 백업 identity에 write 권한을 추가하지 않으며 UI/복원 신원의 권한은 화면/실행 설계에 맞춰 별도로 정한다.

UI 앱도 Blob·ARG·ARM·DCR/DCE 접근에 필요한 VNet Integration·DNS·라우팅·권한을 확인한다. 같은 Plan을 지정하는 것만으로 연결이 준비됐다고 보지 않는다. UI 인바운드의 사설 연결·사용자 인증/인가·SCM 경로도 별도로 준비한다.

아래 WebJob ZIP과 실행 설정은 **백업 앱용**이다. 정적 파일이 있어도 health host가 복원 UI를 제공하지는 않는다. `python -m armbackup.webui`의 프리뷰·일반 `--live-config`는 **loopback 전용**이다. 인증된 App Service에는 위의 별도 콘솔 ZIP과 `--hosted`를 사용한다. 다중 사용자/테넌트 운영 서버는 후속 범위다. [형상 비교·MSP 화면과 호스팅 요구](comparison-ui.md)를 따른다.

### 승인된 단일 RG 실험과 고객 배포를 구분

현재 구독에서 새 소유 태그가 있는 테스트 RG 하나로 실행했다. 공용 Storage 접근을 차단하는 구독 정책을 확인했으며 이를 예외 처리하거나 완화하지 않았다. PC 콘솔은 **명시적인 로컬 디스크 검증 원천**, 실제 Blob 검증은 **같은 RG의 일시 ACI·VNet/Private Endpoint·관리 ID**를 사용했다.

사설 러너에서 Blob 원본/완료 표식과 안전 백업의 무결성, NSG 신규 생성·사후 형상 일치, 지정 DCR 로그 전송을 확인했다. **조회 신원은 수집·복원 신원과 분리**해 실제 Workspace의 해당 계획 이벤트를 읽었다. 임시 ACI·NAT·공용 IP·PE·DNS·러너 신원은 정리했다. 결과와 실패/수정 과정은 [검증 기록](validation.md)에 둔다.

이 검증은 **App Service/WebJob 프로세스에서의 실행·KT VNet/PE 경로·운영 사용자 인가 검증이 아니다.** 운영 구성은 여전히 같은 App Service Plan 요구를 유지한다. 보관용 Storage·Workspace 등은 사용량 과금이 남을 수 있고 `expiresOn` 태그만으로 삭제되지 않는다. 보고서를 보관한 뒤 [소유 RG 정리 도구](../scripts/lab/cleanup_lab.py)를 명시적으로 실행한다.

## 2. 네트워크

| 경로 | 확인 |
| --- | --- |
| WebJob → Blob | 표준 `<account>.blob.core.windows.net`이 PE 사설 IP로 해석, 443 허용 |
| WebJob → ARG·ARM | `management.azure.com` 및 실제 ARM 출구 허용. 설정을 읽는 데 업무 데이터 PE가 필요한 것은 아님 |
| WebJob → 인증 | App Service 관리 ID 접점과 SDK에 필요한 인증 경로. 토큰·클라이언트 비밀을 파일에 넣지 않음 |
| WebJob → 로그 | 설정한 DCR/DCE ingestion endpoint 접근. 모니터링도 사설 강제라면 DCE+AMPLS·사설 DNS 구성 |
| 관리·배포 → SCM | App Service를 private-only로 운영하면 SCM DNS·PE와 사설 배포 에이전트 경로 |

VNet Integration은 아웃바운드이고 App Service PE는 인바운드다. 같은 subnet을 두 용도로 재사용하지 않는다. KT 중앙 DNS Resolver와 UDR/방화벽 통제를 적용하고, 인터넷 아웃바운드 전체 통제가 필요하면 사설 트래픽만 라우팅하는 기본값으로 끝내지 않는다. 설정한 OS·런타임에서 WebJob 프로세스 자체의 연결을 확인한다. (근거: [VNet Integration](https://learn.microsoft.com/azure/app-service/overview-vnet-integration), [App Service PE/SCM](https://learn.microsoft.com/azure/app-service/networking/private-endpoint), [Storage PE](https://learn.microsoft.com/azure/storage/common/storage-private-endpoints))

## 3. 최소권한

| 범위 | 권한 |
| --- | --- |
| Discovery·일반 ARM GET | 대상 구독/관리 범위 Reader를 출발점으로 삼고 collector별 작업 권한 대조 |
| DCR/DCE metadata | 해당 DCR과, 사용 시 DCE의 읽기 |
| Blob container | container 속성 읽기·Blob 원본 쓰기·검증 읽기·lock Blob lease에 필요한 작업 |
| DCR 수신 | **Monitoring Metrics Publisher**를 해당 DCR 범위에 부여 |
| 복원 | 다른 앱/신원에만 필요한 대상 write 부여. 백업 신원에 Contributor를 부여하지 않음 |

`Storage Blob Data Contributor`는 동작 검증에 쓰기 쉬우나 **삭제 권한도 포함**한다. 운영에서는 필요한 DataActions·lease 동작을 검토한 최소권한 역할과 retention/불변 보존을 구성한다. lock Blob은 갱신 가능한 prefix에 두어야 하므로 동일 container 전체의 WORM 설정은 lease·운영 절차와 함께 시험한다. 권한을 이 코드가 자동 부여하지 않는다.

## 4. 지정 Workspace와 DCR

기존 Workspace에 Logs Ingestion API를 받는 `ArmBackup_CL` custom table을 만든다. [logs-sample.json](../examples/logs-sample.json)을 schema 참고용으로 사용할 수 있지만 dynamic 타입은 아래 표와 대조한다.

| 열 | 타입 |
| --- | --- |
| TimeGenerated | datetime |
| RunId, Level, Event, ResourceId, Status, ErrorCode | string |
| Details | dynamic |

다음 계약으로 DCR을 준비한다.

1. Workspace·DCR·DCE는 공식 안내에 맞는 같은 리전으로 구성한다.
2. `streamDeclarations.Custom-ArmBackup.columns`를 위 열과 정확히 일치시킨다.
3. `destinations.logAnalytics`에 지정 Workspace ARM ID와 destination 이름을 넣는다.
4. `dataFlows`의 stream은 `Custom-ArmBackup`, destination은 그 이름, `transformKql`은 `source`, `outputStream`은 `Custom-ArmBackup_CL`로 연결한다.
5. Public ingestion 허용 시 Direct DCR endpoint를 사용할 수 있다. 사설 로그 전송이 필요하면 **DCE를 DCR에 연결**하고 AMPLS·PE·DNS를 구성한 뒤 DCE endpoint를 설정한다.
6. 앱 신원에 DCR metadata 읽기와 Monitoring Metrics Publisher를 부여한다.

Workspace ID만으로 custom 로그를 전송할 수는 없다. Table/DCR/DCE는 기존 고객 자원과 충돌하지 않게 승인 후 준비한다. 이 구현은 다른 stream을 수정하지 않으며 DCR이 잘못 연결돼 있으면 실패한다. (근거: [Logs Ingestion API 설정·권한·사설망](https://learn.microsoft.com/azure/azure-monitor/logs/logs-ingestion-api-overview))

## 5. 패키지·앱 설정·배포

> **참고(레거시 WebJob 패키저 제거):** Oryx 압축 배포(`CompressDestinationDir=true`)에서 `App_Data/jobs`가 실행되지 않아 구 `webjob/` 디렉터리와 `scripts/package_webjob.py`는 저장소에서 제거되었다. 현재 호스팅 배포는 상단 절의 웹 프로세스 내부 스케줄러(`SnapshotScheduler`·`BackupScheduler`)와 [공용 인프라 배포 키트](../infra/appservice/README.md)(`infra/appservice/Build-Package.ps1`) 또는 [고객 배포 스크립트](customer-deployment.md)(`scripts/package_appservice.py`)를 사용한다.

## 6. 인수 시험

실제 WebJob에서 Blob DNS→사설 IP, managed identity 업로드, ARG 모든 페이지, 대표 RP GET, LA 해당 RunId 조회를 확인한다. 이어 권한 부족·Storage 차단·로그 실패·중복 실행·앱 재시작을 시험한다. 성공 run의 manifest와 완료 표식을 대조한다. **이 저장소의 로컬 테스트 통과는 KT 배포 성공을 뜻하지 않는다.**
