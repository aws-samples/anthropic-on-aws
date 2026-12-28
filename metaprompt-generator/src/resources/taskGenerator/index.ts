import Anthropic from '@anthropic-ai/sdk';
import { gql } from '@apollo/client';
import { promptTemplate } from './prompt';
import { typeDefs } from './typeDefs';
import { createAppSyncClient } from '../shared/appSyncClient';

const ANTHROPIC_API_KEY = process.env.ANTHROPIC_API_KEY;
const ANTHROPIC_MODEL = process.env.ANTHROPIC_MODEL;

const anthropic = new Anthropic({
  apiKey: ANTHROPIC_API_KEY,
});

const apolloClient = createAppSyncClient(typeDefs);

enum TaskStatus {
  PENDING = 'PENDING',
  PROCESSING = 'PROCESSING',
  COMPLETED = 'COMPLETED',
  ERROR = 'ERROR',
}

const UPDATE_TASK_MUTATION_WITH_DISTILLED_TASK = gql`
  mutation UpdateTask(
    $id: ID!
    $owner: String!
    $status: TaskStatus!
    $distilledTask: String
  ) {
    updateTask(id: $id, owner: $owner, status: $status, distilledTask: $distilledTask) {
      id
      owner
      originalPrompt
      distilledTask
      status
    }
  }
`;

const UPDATE_TASK_MUTATION = gql`
  mutation UpdateTask(
    $id: ID!
    $owner: String!
    $status: TaskStatus!
  ) {
    updateTask(id: $id, owner: $owner, status: $status) {
      id
      owner
      originalPrompt
      distilledTask
      status
    }
  }
`;

export const lambdaHandler = async (event: any): Promise<void> => {
  console.log(event);
  const { taskId, owner, originalPrompt } = event;

  try {
    console.log(
      `Updating AppSync with taskId: ${taskId} and status: PROCESSING`,
    );
    const processingResponse = await apolloClient.mutate({
      mutation: UPDATE_TASK_MUTATION,
      variables: {
        id: taskId,
        owner,
        status: TaskStatus.PROCESSING,
      },
    });
    console.log(
      `Processing Response: ${JSON.stringify(processingResponse, null, 2)}`,
    );

    const updatedTaskPrompt = promptTemplate.replace(
      '{{ORIGINAL_PROMPT}}',
      originalPrompt,
    );
    console.log(`Updated Task Prompt: ${updatedTaskPrompt}`);

    const response = await anthropic.messages.create({
      max_tokens: 4096,
      temperature: 0,
      messages: [
        { role: 'user', content: updatedTaskPrompt },
        { role: 'assistant', content: 'Here is the distilled task:' },
      ],
      model: ANTHROPIC_MODEL!,
    });

    const distilledTask = extractDistilledTask(response.content);
    console.log(`Distilled Task: \n${JSON.stringify(distilledTask, null, 2)}`);

    console.log(
      `Updating AppSync with taskId: ${taskId} and status: COMPLETED`,
    );
    const completedResponse = await apolloClient.mutate({
      mutation: UPDATE_TASK_MUTATION_WITH_DISTILLED_TASK,
      variables: {
        id: taskId,
        owner,
        status: TaskStatus.COMPLETED,
        distilledTask: distilledTask,
      },
    });
    console.log(
      `Completed Response: ${JSON.stringify(completedResponse, null, 2)}`,
    );
  } catch (error) {
    console.error('Error distilling task:', error);
    // Update the status to "ERROR" if an error occurs during task distillation
    // If the update was rejected because the record does not exist or is not
    // owned by `owner`, this update is rejected too and the execution fails,
    // which is the intended outcome.
    await apolloClient.mutate({
      mutation: UPDATE_TASK_MUTATION,
      variables: {
        id: taskId,
        owner,
        status: TaskStatus.ERROR,
      },
    });
  }
};

function extractDistilledTask(content: Anthropic.ContentBlock[]): string {
  const textBlock = content.find((block) => block.type === 'text');
  if (textBlock && 'text' in textBlock) {
    const fullText = textBlock.text;
    const newPromptMatch = fullText.match(
      /<new_prompt>([\s\S]*?)<\/new_prompt>/,
    );
    if (newPromptMatch && newPromptMatch[1]) {
      return newPromptMatch[1].trim();
    }
    throw new Error('No <new_prompt> tags found in the response');
  }
  throw new Error('No text content found in the response');
}
