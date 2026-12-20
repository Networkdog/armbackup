param location string
param dcrName string
param workspaceResourceId string
param appPrincipalId string
param tags object

var monitoringMetricsPublisherRoleId = '3913510d-42f4-4e42-8a64-420c390055eb'

resource dcr 'Microsoft.Insights/dataCollectionRules@2024-03-11' = {
  name: dcrName
  location: location
  kind: 'Direct'
  tags: tags
  properties: {
    streamDeclarations: {
      'Custom-ArmBackup': {
        columns: [
          { name: 'TimeGenerated', type: 'datetime' }
          { name: 'RunId', type: 'string' }
          { name: 'Level', type: 'string' }
          { name: 'Event', type: 'string' }
          { name: 'ResourceId', type: 'string' }
          { name: 'Status', type: 'string' }
          { name: 'ErrorCode', type: 'string' }
          { name: 'Details', type: 'dynamic' }
        ]
      }
    }
    destinations: {
      logAnalytics: [
        {
          name: 'shared-workspace'
          workspaceResourceId: workspaceResourceId
        }
      ]
    }
    dataFlows: [
      {
        streams: [
          'Custom-ArmBackup'
        ]
        destinations: [
          'shared-workspace'
        ]
        transformKql: 'source'
        outputStream: 'Custom-ArmBackup_CL'
      }
    ]
  }
}

resource publisher 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(dcr.id, appPrincipalId, monitoringMetricsPublisherRoleId)
  scope: dcr
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', monitoringMetricsPublisherRoleId)
    principalId: appPrincipalId
    principalType: 'ServicePrincipal'
  }
}

output dcrResourceId string = dcr.id
output ruleId string = dcr.properties.immutableId
output endpoint string = dcr.properties.endpoints.logsIngestion
