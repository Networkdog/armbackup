param location string
param appServiceName string
param appServicePlanId string
param vnetIntegrationSubnetId string
param tenantId string
param operatorObjectId string

// 'entra' is temporarily disabled until an App Registration is available.
@allowed(['password'])
param authMode string = 'password'
param authClientId string = ''

@secure()
param authClientSecret string = ''
param localAuthUsername string = ''

@secure()
param localAuthPasswordHash string = ''

param tags object

var entraSettings = [
  {
    name: 'ARMBACKUP_OPERATOR_ID'
    value: operatorObjectId
  }
  {
    name: 'ARMBACKUP_TENANT_ID'
    value: tenantId
  }
  {
    name: 'MICROSOFT_PROVIDER_AUTHENTICATION_SECRET'
    value: authClientSecret
  }
]
var passwordSettings = [
  {
    name: 'ARMBACKUP_AUTH_USERNAME'
    value: localAuthUsername
  }
  {
    name: 'ARMBACKUP_AUTH_PASSWORD_HASH'
    value: localAuthPasswordHash
  }
]
var baseSettings = [
  {
    name: 'SCM_DO_BUILD_DURING_DEPLOYMENT'
    value: 'true'
  }
  {
    name: 'ENABLE_ORYX_BUILD'
    value: 'true'
  }
  {
    name: 'ORYX_DISABLE_COMPRESSION'
    value: 'true'
  }
  {
    name: 'WEBSITES_CONTAINER_START_TIME_LIMIT'
    value: '1800'
  }
  {
    name: 'ARMBACKUP_AUTH_MODE'
    value: authMode
  }
]

resource appService 'Microsoft.Web/sites@2024-11-01' = {
  name: appServiceName
  location: location
  kind: 'app,linux'
  tags: tags
  identity: {
    type: 'SystemAssigned'
  }
  properties: {
    serverFarmId: appServicePlanId
    publicNetworkAccess: 'Enabled'
    httpsOnly: true
    siteConfig: {
      linuxFxVersion: 'PYTHON|3.12'
      alwaysOn: true
      minTlsVersion: '1.2'
      scmMinTlsVersion: '1.2'
      ftpsState: 'Disabled'
      healthCheckPath: '/health'
      appCommandLine: '''PYTHONPATH="$PWD/src${PYTHONPATH:+:$PYTHONPATH}" python -m armbackup.webui --hosted --port 8000 --live-config "$PWD/hosted/console.json"'''
      appSettings: concat(baseSettings, authMode == 'entra' ? entraSettings : passwordSettings)
    }
  }
}

resource scmAuth 'Microsoft.Web/sites/basicPublishingCredentialsPolicies@2024-11-01' = {
  parent: appService
  name: 'scm'
  properties: {
    allow: false
  }
}

resource ftpAuth 'Microsoft.Web/sites/basicPublishingCredentialsPolicies@2024-11-01' = {
  parent: appService
  name: 'ftp'
  properties: {
    allow: false
  }
}

resource vnetConnection 'Microsoft.Web/sites/networkConfig@2024-11-01' = {
  parent: appService
  name: 'virtualNetwork'
  properties: {
    subnetResourceId: vnetIntegrationSubnetId
    swiftSupported: true
  }
}

// Password mode turns the platform sign-in off; the app then enforces its own login page.
resource authSettings 'Microsoft.Web/sites/config@2022-03-01' = {
  parent: appService
  name: 'authsettingsV2'
  properties: authMode == 'password' ? {
    platform: {
      enabled: false
    }
  } : {
    platform: {
      enabled: true
    }
    globalValidation: {
      requireAuthentication: true
      unauthenticatedClientAction: 'RedirectToLoginPage'
      redirectToProvider: 'azureactivedirectory'
      excludedPaths: [
        '/health'
      ]
    }
    identityProviders: {
      azureActiveDirectory: {
        enabled: true
        registration: {
          clientId: authClientId
          clientSecretSettingName: 'MICROSOFT_PROVIDER_AUTHENTICATION_SECRET'
          openIdIssuer: 'https://login.microsoftonline.com/${tenantId}/v2.0'
        }
        validation: {
          allowedAudiences: [
            'api://${authClientId}'
            authClientId
          ]
          defaultAuthorizationPolicy: {
            allowedPrincipals: {
              identities: [
                operatorObjectId
              ]
            }
          }
        }
      }
    }
    login: {
      allowedExternalRedirectUrls: [
        'https://${appService.properties.defaultHostName}'
      ]
      tokenStore: {
        enabled: true
      }
    }
  }
}

output appServiceId string = appService.id
output principalId string = appService.identity.principalId
