import Anthropic from '@anthropic-ai/sdk';
import type { ModelSettings } from '@openai/agents';
import { z } from 'zod';
import { ObservedOpenAIClient } from './completion.js';

export const modelFields = {
  api: z.enum(['openai-completions', 'openai-responses', 'anthropic-messages']),
  model: z.string().min(1),
  maxOutputTokens: z.int().positive(),
};
type Api = z.infer<typeof modelFields.api>;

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
  return new ObservedOpenAIClient({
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

const reasoningEffort = z.enum(['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max']);

function reasoning<T extends string>(api: Api, effort: T) {
  return { effort, ...(api === 'openai-responses' && effort !== 'none' && { summary: 'auto' as const }) };
}

export function modelSettings(api: Api, mode: string): ModelSettings {
  if (api === 'anthropic-messages') return {};
  const effort = reasoningEffort.safeParse(mode);
  const providerData = api === 'openai-responses' ? { include: ['reasoning.encrypted_content'] } : {};
  if (effort.success) return { reasoning: reasoning(api, effort.data), providerData };
  return { providerData: { ...providerData, ...thinkingOptions(api, mode) } };
}

export function thinkingOptions(api: Api, mode?: string): Record<string, unknown> {
  if (!mode) return {};
  switch (api) {
    case 'openai-completions': return { reasoning_effort: mode };
    case 'openai-responses':
      return { reasoning: reasoning(api, mode) };
    case 'anthropic-messages': return { output_config: { effort: mode } };
    default: throw Error('Unknown API');
  }
}
