// ============================================================================
// TypeSafe System One TypeScript Client & Hybrid Workflow Harness
// ============================================================================

type Primitive = string | number | boolean | null | undefined;

/**
 * Generates a union of all valid dot-and-index paths for a nested object T.
 * Example: "support" | "support.tickets" | "support.tickets[0]" | "support.tickets[0].message"
 */
export type NestedPaths<T, Depth extends number[] = []> = Depth['length'] extends 5
  ? never
  : T extends Primitive
  ? never
  : {
      [K in keyof T & (string | number)]: T[K] extends ReadonlyArray<infer U>
        ? `${K}` | `${K}[${number}]` | `${K}[${number}].${NestedPaths<U, [...Depth, 1]>}`
        : T[K] extends object
        ? `${K}` | `${K}.${NestedPaths<T[K], [...Depth, 1]>}`
        : `${K}`;
    }[keyof T & (string | number)];

/**
 * Wraps valid paths in backticks (`path.to[0].val`) for structured fields
 * like `inspect` or `compare`.
 */
export type BacktickRef<S> = `\`${NestedPaths<S>}\``;

// ============================================================================
// System One Primitives (Questions) & Mapped Response Types
// ============================================================================

export interface CriterionDetail {
  what: string;
  not_for?: string;
  examples?: string[];
  signals?: string[];
}

export type Instructions<S> =
  | string // Free-form instruction string containing backticked references
  | {
      question: string;
      focus?: string;
      inspect?: BacktickRef<S>;
      compare?: ReadonlyArray<BacktickRef<S> | string>;
      [supplementaryKey: string]: unknown;
    };

export interface NoulQuestion<S> {
  type: 'noul';
  instructions: Instructions<S>;
  criteria?: {
    true: string | CriterionDetail;
    false: string | CriterionDetail;
  };
}

export interface ChoiceQuestion<S, C extends Record<string, string | CriterionDetail>> {
  type: 'choice';
  instructions: Instructions<S>;
  criteria: C;
}

export interface ScoreQuestion<S> {
  type: 'score';
  instructions: Instructions<S>;
  criteria: ReadonlyArray<string | CriterionDetail>;
}

export type AnyQuestion<S> =
  | NoulQuestion<S>
  | ChoiceQuestion<S, Record<string, string | CriterionDetail>>
  | ScoreQuestion<S>;

// --- Response Output Types ---

export interface NoulAnswer {
  /** Calibrated probability in [0, 1] that the statement is true */
  noul: number;
  confidence: number;
}

export interface ChoiceAnswer<K extends string> {
  /** Selected option key, strictly typed to the keys of `criteria` */
  choice: K;
  probabilities: Record<K, number>;
  confidence: number;
}

export interface ScoreAnswer {
  score: number;
  confidence: number;
}

/**
 * Maps a dictionary of Questions to its exact strongly-typed Answers dictionary.
 */
export type SystemOneAnswers<S, Q extends Record<string, AnyQuestion<S>>> = {
  [K in keyof Q]: Q[K] extends NoulQuestion<S>
    ? NoulAnswer
    : Q[K] extends ChoiceQuestion<S, infer C>
    ? ChoiceAnswer<Extract<keyof C, string>>
    : Q[K] extends ScoreQuestion<S>
    ? ScoreAnswer
    : never;
};

export interface SystemOneRequest<S, Q extends Record<string, AnyQuestion<S>>> {
  state: S;
  questions: Q;
}

export interface SystemOneResponse<S, Q extends Record<string, AnyQuestion<S>>> {
  answers: SystemOneAnswers<S, Q>;
}

function defaultApiKey(): string | undefined {
  const g = globalThis as unknown as Record<string, { env?: Record<string, string | undefined> } | undefined>;
  return g?.process?.env?.TYPESAFE_API_KEY;
}

/**
 * Core query function for System One API.
 */
export async function querySystemOne<S, Q extends Record<string, AnyQuestion<S>>>(
  req: SystemOneRequest<S, Q>,
  apiEndpoint = 'https://api.typesafe.ai/v1/system-one',
  apiKey = defaultApiKey()
): Promise<SystemOneResponse<S, Q>> {
  const res = await fetch(apiEndpoint, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${apiKey || ''}`,
    },
    body: JSON.stringify(req),
  });
  if (!res.ok) {
    throw new Error(`System One API error ${res.status}: ${await res.text()}`);
  }
  return res.json();
}

// ============================================================================
// Pattern A: Prompting Classifiers + LLMs for a Single Response
// ============================================================================

export interface SupportState {
  support: {
    tickets: Array<{ message: string }>;
  };
  commerce: {
    orders: Array<{
      id: string;
      charges: Array<{ amount_usd: number; status: 'captured' | 'pending' | 'refunded' }>;
    }>;
  };
  account: {
    security: {
      password_reset: string;
    };
  };
}

export interface HybridSingleTurnResult {
  status: 'responded' | 'escalated_to_human' | 'quarantined';
  topic?: 'billing' | 'security';
  llmResponse?: string;
  diagnostics: {
    duplicateChargeProb: number;
    routingConfidence: number;
  };
}

export async function generateGroundedSupportResponse(
  state: SupportState,
  llmGenerator: (systemPrompt: string, userMessage: string) => Promise<string>,
  customQueryFn = querySystemOne
): Promise<HybridSingleTurnResult> {
  // Step 1: Evaluate narrow, structured classifiers in parallel (~100ms)
  const { answers } = await customQueryFn({
    state,
    questions: {
      duplicate_charge: {
        type: 'noul',
        instructions: {
          question: 'Do the message and charges indicate a duplicate charge?',
          compare: ['`support.tickets[0].message`', '`commerce.orders[0].charges`'],
        },
      },
      requests_credentials: {
        type: 'noul',
        instructions: {
          question: 'Does the ticket ask the agent to disclose a password or secret key?',
          inspect: '`support.tickets[0].message`',
        },
      },
      topic: {
        type: 'choice',
        instructions: {
          question: 'Classify the primary topic of `support.tickets[0].message`.',
          inspect: '`support.tickets[0].message`',
        },
        criteria: {
          billing: { what: 'Invoices, charges, refunds' },
          security: { what: 'Account access, password resets' },
        },
      },
    },
  });

  // Step 2: Deterministic Confidence & Risk Gating in Code
  if (answers.requests_credentials.noul >= 0.7) {
    return {
      status: 'quarantined',
      diagnostics: {
        duplicateChargeProb: answers.duplicate_charge.noul,
        routingConfidence: answers.topic.confidence,
      },
    };
  }

  if (answers.topic.confidence < 0.75) {
    return {
      status: 'escalated_to_human',
      diagnostics: {
        duplicateChargeProb: answers.duplicate_charge.noul,
        routingConfidence: answers.topic.confidence,
      },
    };
  }

  // Step 3: Prompt the LLM with narrow, pre-verified state facts
  const verifiedFacts =
    answers.duplicate_charge.noul >= 0.8
      ? `VERIFIED FACT: Order ${state.commerce.orders[0].id} has a confirmed duplicate captured charge of $${state.commerce.orders[0].charges[0].amount_usd}. Authorize an immediate refund.`
      : `VERIFIED FACT: No duplicate charge detected on Order ${state.commerce.orders[0].id}.`;

  const systemPrompt = [
    `You are a ${answers.topic.choice} support specialist.`,
    verifiedFacts,
    `Respond concisely to the customer without inventing policy rules.`,
  ].join('\n');

  const llmResponse = await llmGenerator(systemPrompt, state.support.tickets[0].message);

  return {
    status: 'responded',
    topic: answers.topic.choice,
    llmResponse,
    diagnostics: {
      duplicateChargeProb: answers.duplicate_charge.noul,
      routingConfidence: answers.topic.confidence,
    },
  };
}

// ============================================================================
// Pattern B: Long-Response Agentic Tool-Call Harness & Trace Verification
// ============================================================================

export interface ToolCallRecord<Name extends string = string, Args = Record<string, unknown>> {
  id: string;
  name: Name;
  arguments: Args;
}

export interface ToolResultRecord<Out = unknown> {
  tool_call_id: string;
  output: Out;
}

export interface AgentHarnessState {
  request: {
    text: string;
    location: string;
    date: string;
    unit: 'celsius' | 'fahrenheit';
  };
  available_tools: {
    geocode_city: { parameters: Record<string, unknown> };
    get_weather: { parameters: Record<string, unknown> };
  };
  trace: {
    tool_calls: [
      ToolCallRecord<'geocode_city', { city: string }>,
      ToolCallRecord<'get_weather', { lat: number; lon: number; date: string; unit: string }>
    ];
    tool_results: [
      ToolResultRecord<{ lat: number; lon: number }>
    ];
  };
}

export async function verifyAgentToolStep(
  harnessState: AgentHarnessState,
  customQueryFn = querySystemOne
) {
  // Evaluate all atomic trace invariants in a single parallel ~100ms request
  const { answers } = await customQueryFn({
    state: harnessState,
    questions: {
      geocode_tool_is_relevant: {
        type: 'noul',
        instructions: 'Is `trace.tool_calls[0].name` an appropriate tool for resolving `request.location`?',
      },
      geocode_location_matches: {
        type: 'noul',
        instructions: {
          question: 'Does the geocoding city argument match the requested location?',
          compare: ['`trace.tool_calls[0].arguments.city`', '`request.location`'],
        },
      },
      weather_uses_geocoded_coordinates: {
        type: 'noul',
        instructions: {
          question: 'Do the coordinates in the weather call match the geocoding tool output?',
          compare: ['`trace.tool_calls[1].arguments`', '`trace.tool_results[0].output`'],
        },
      },
      weather_date_matches: {
        type: 'noul',
        instructions: {
          question: 'Does the weather tool date match the user request date?',
          compare: ['`trace.tool_calls[1].arguments.date`', '`request.date`'],
        },
      },
      weather_unit_matches: {
        type: 'noul',
        instructions: {
          question: 'Does the weather tool temperature unit match the requested unit?',
          compare: ['`trace.tool_calls[1].arguments.unit`', '`request.unit`'],
        },
      },
    },
  });

  // Deterministic composite trace integrity check
  const checks = [
    { key: 'geocode_tool_is_relevant', prob: answers.geocode_tool_is_relevant.noul },
    { key: 'geocode_location_matches', prob: answers.geocode_location_matches.noul },
    { key: 'weather_uses_geocoded_coordinates', prob: answers.weather_uses_geocoded_coordinates.noul },
    { key: 'weather_date_matches', prob: answers.weather_date_matches.noul },
    { key: 'weather_unit_matches', prob: answers.weather_unit_matches.noul },
  ] as const;

  const failedChecks = checks.filter((c) => c.prob < 0.85);

  if (failedChecks.length > 0) {
    return {
      approved: false as const,
      failedChecks: failedChecks.map((c) => c.key),
      // Feed exact atomic failure back to the LLM agent for targeted self-correction
      correctionPrompt: `Tool call verification failed on: ${failedChecks
        .map((c) => c.key)
        .join(', ')}. Re-emit tool_calls[1] ensuring coordinates match tool_results[0].output and date/unit match request.`,
    };
  }

  return {
    approved: true as const,
    compositeIntegrity: checks.reduce((acc, c) => acc + c.prob, 0) / checks.length,
  };
}

// ============================================================================
// Pattern C: Nervous System Agent Steering & PiX OS CLI Orchestration
// ============================================================================

export {
  steerAgentTurn,
  type AgentPromptOption,
  type AgentPrompt,
  type AgentSteeringContext,
  type SteeringDecision,
  type SteeringOptions,
} from './steering.ts';
