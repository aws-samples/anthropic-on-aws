import {
  AuthorizationType,
  GraphqlApi,
  SchemaFile,
  MappingTemplate,
  FieldLogLevel,
} from 'aws-cdk-lib/aws-appsync';
import { IUserPool } from 'aws-cdk-lib/aws-cognito';
import { TableV2 } from 'aws-cdk-lib/aws-dynamodb';
import { Function } from 'aws-cdk-lib/aws-lambda';
import { RetentionDays } from 'aws-cdk-lib/aws-logs';
import { Construct } from 'constructs';

interface AppSyncResourcesProps {
  messageProcessorLambda: Function;
  conversationTable: TableV2;
  userPool: IUserPool;
}

export class AppSyncResources extends Construct {
  public graphqlApi: GraphqlApi;

  constructor(scope: Construct, id: string, props: AppSyncResourcesProps) {
    super(scope, id);

    this.graphqlApi = new GraphqlApi(this, 'graphqlApi', {
      name: 'ClaudeTools',
      definition: {
        schema: SchemaFile.fromAsset('./src/resources/graphql/schema.graphql'),
      },
      logConfig: {
        retention: RetentionDays.ONE_WEEK,
        fieldLogLevel: FieldLogLevel.ALL,
      },
      authorizationConfig: {
        defaultAuthorization: {
          authorizationType: AuthorizationType.USER_POOL,
          userPoolConfig: {
            userPool: props.userPool,
          },
        },
        // The resolver Lambda calls the API with its IAM role (SigV4) rather
        // than a long-lived API key. End users only use Cognito User Pools.
        additionalAuthorizationModes: [
          {
            authorizationType: AuthorizationType.IAM,
          },
        ],
      },
      xrayEnabled: true,
    });

    const messageProcessorDataSource = this.graphqlApi.addLambdaDataSource(
      'MessageProcessorDataSource',
      props.messageProcessorLambda,
    );

    const conversationDataSource = this.graphqlApi.addDynamoDbDataSource(
      'ConversationDataSource',
      props.conversationTable,
    );

    messageProcessorDataSource.createResolver('ProcessMessage', {
      typeName: 'Mutation',
      fieldName: 'processMessage',
      requestMappingTemplate: MappingTemplate.fromFile(
        './src/resources/graphql/Mutation.ProcessMessage.req.vtl',
      ),
      responseMappingTemplate: MappingTemplate.fromFile(
        './src/resources/graphql/Mutation.ProcessMessage.res.vtl',
      ),
    });

    conversationDataSource.createResolver('UpdateConversation', {
      typeName: 'Mutation',
      fieldName: 'updateConversation',
      requestMappingTemplate: MappingTemplate.fromFile(
        './src/resources/graphql/Mutation.UpdateConversation.req.vtl',
      ),
      responseMappingTemplate: MappingTemplate.fromFile(
        './src/resources/graphql/Mutation.UpdateConversation.res.vtl',
      ),
    });

    conversationDataSource.createResolver('GetConversation', {
      typeName: 'Query',
      fieldName: 'getConversation',
      requestMappingTemplate: MappingTemplate.fromFile(
        './src/resources/graphql/Query.GetConversation.req.vtl',
      ),
      responseMappingTemplate: MappingTemplate.fromFile(
        './src/resources/graphql/Query.GetConversation.res.vtl',
      ),
    });

    // Enforce that users can only subscribe to their own conversations.
    this.graphqlApi.addNoneDataSource('SubscriptionAuthDataSource').createResolver(
      'ConversationUpdated',
      {
        typeName: 'Subscription',
        fieldName: 'conversationUpdated',
        requestMappingTemplate: MappingTemplate.fromFile(
          './src/resources/graphql/Subscription.ConversationUpdated.req.vtl',
        ),
        responseMappingTemplate: MappingTemplate.fromFile(
          './src/resources/graphql/Subscription.ConversationUpdated.res.vtl',
        ),
      },
    );

    props.messageProcessorLambda.addEnvironment(
      'APPSYNC_API_ENDPOINT',
      this.graphqlApi.graphqlUrl,
    );
    // Scope the Lambda to exactly the operations it needs.
    this.graphqlApi.grantQuery(props.messageProcessorLambda, 'getConversation');
    this.graphqlApi.grantMutation(
      props.messageProcessorLambda,
      'updateConversation',
    );
  }
}
