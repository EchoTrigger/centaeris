import Anthropic from '@anthropic-ai/sdk';
import type { RunInput } from './protocol.js';
import { OpenAIClient } from './completion.js';

type Route = {
  baseUrl: string;
  apiKey: string;
  headers?: Record<string, string>;
  fetch?: typeof fetch;
  timeout?: number;
};

function options(route: Route) {
  return {
    baseURL: route.baseUrl.replace(/\/$/, ''),
    apiKey: route.apiKey,
    defaultHeaders: route.headers,
    timeout: route.timeout,
    maxRetries: 0,
    fetch: route.fetch,
    fetchOptions: { redirect: 'error' as const },
    logLevel: 'off' as const,
  };
}

export function openaiClient(route: Route) {
  return new OpenAIClient({
    ...options(route),
    organization: null, project: null, adminAPIKey: null,
  });
}

export function anthropicClient(route: Route) {
  const config = options(route);
  // Workspace and customer endpoints use the Messages x-api-key contract.
  // Current SDK defaults to Bearer, so suppress the extra auth header.
  return new Anthropic({
    ...config, baseURL: config.baseURL.replace(/\/v1$/, ''),
    defaultHeaders: {
      ...config.defaultHeaders, authorization: null, 'x-api-key': route.apiKey,
      'anthropic-version': '2023-06-01',
    },
  });
}

export function thinkingOptions(api: RunInput['api'], mode?: string): Record<string, unknown> {
  if (!mode) return {};
  switch (api) {
    case 'openai-completions': return { reasoning_effort: mode };
    case 'openai-responses':
      return { reasoning: { effort: mode, ...(mode !== 'none' && { summary: 'auto' }) } };
    case 'anthropic-messages': return { output_config: { effort: mode } };
    default: throw Error('Unknown API');
  }
}
