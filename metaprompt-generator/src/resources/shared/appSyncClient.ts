import { ApolloClient, InMemoryCache, createHttpLink } from '@apollo/client';
import { Sha256 } from '@aws-crypto/sha256-js';
import { defaultProvider } from '@aws-sdk/credential-provider-node';
import { SignatureV4 } from '@smithy/signature-v4';
import { DocumentNode } from 'graphql';

const APPSYNC_ENDPOINT = process.env.APPSYNC_ENDPOINT!;

const signer = new SignatureV4({
  credentials: defaultProvider(),
  region: process.env.AWS_REGION!,
  service: 'appsync',
  sha256: Sha256,
});

// Sign every AppSync request with the Lambda role's credentials (IAM auth)
// instead of sending a long-lived API key.
const signedFetch: typeof fetch = async (uri, options = {}) => {
  const url = new URL(uri instanceof Request ? uri.url : uri);
  const signed = await signer.sign({
    method: options.method || 'POST',
    protocol: url.protocol,
    hostname: url.hostname,
    path: url.pathname,
    headers: {
      ...(options.headers as Record<string, string>),
      host: url.hostname,
    },
    body: options.body,
  });
  // fetch sets Host itself (to the same value that was signed).
  const { host: _host, ...headers } = signed.headers;
  return fetch(url, { ...options, headers });
};

export const createAppSyncClient = (typeDefs: DocumentNode) =>
  new ApolloClient({
    link: createHttpLink({ uri: APPSYNC_ENDPOINT, fetch: signedFetch }),
    cache: new InMemoryCache(),
    typeDefs,
  });
