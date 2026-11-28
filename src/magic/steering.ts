// ============================================================================
// PiX OS Nervous System — TypeScript Intelligent Steering & CLI Harness
// ============================================================================
// Evaluates agent holdups, interview questions, and interactive prompts using
// fast System One classifier models, providing calibrated steering and
// automatic orchestration with the PiX OS CLI.

import {
  querySystemOne,
  type AnyQuestion,
  type ChoiceQuestion,
  type NoulQuestion,
  type SystemOneResponse,
} from './system_one.ts';

import * as child_process from 'node:child_process';
import * as fs from 'node:fs';
import * as path from 'node:path';

export interface AgentPromptOption {
  key: string;
  label: string;
  description?: string;
}

export interface AgentPrompt {
  prompt_type: 'choice' | 'confirm' | 'text' | 'gate' | 'unknown';
  question: string;
  options: AgentPromptOption[];
  raw_text?: string;
}

export interface AgentSteeringContext {
  session: string;
  socket?: string;
  pane_title?: string;
  pane_text: string;
  prompt?: AgentPrompt;
  cwd?: string;
  git_branch?: string;
  active_worktree?: string;
  hat?: string;
  harness?: string;
  recent_actions?: string[];
  task_objective?: string;
  recent_errors?: string[];
  activity_state?: 'STREAMING' | 'INPUT_SETTLED' | 'STALLED' | 'WORKING';
}

export interface SteeringDecision {
  action: 'advance' | 'select_option' | 'inject_command' | 'cli_exec' | 'hold' | 'escalate';
  token_to_send: string;
  chosen_label?: string;
  chosen_key?: string;
  cli_command?: string;
  confidence: number;
  reasoning: string;
  provider: 'system_one' | 'openrouter' | 'local_reflex';
  model: string;
  diagnostics?: Record<string, unknown>;
}

export interface SteeringPromptResult {
  prompt: string;
  confidence: number;
  reasoning: string;
  provider: 'openrouter' | 'local_reflex';
  model: string;
}

export interface SteeringOptions {
  model?: string;
  apiKey?: string;
  openrouterApiKey?: string;
  apiEndpoint?: string;
  timeoutMs?: number;
  preferTypeScript?: boolean;
  dryRun?: boolean;
}

// ----------------------------------------------------------------------------
// Deterministic Nervous Reflex Fast-Paths (Safety & Common CLI Reflexes)
// ----------------------------------------------------------------------------

const HIGH_RISK_COMMANDS: RegExp[] = [
  /\brm\s+-(?:rf|fr)\b/i,
  /\bgit\s+reset\s+--hard\b/i,
  /\bgit\s+clean\s+-(?:fd|xfd)\b/i,
  /\bdrop\s+table\b/i,
  /\bmkfs\b/i,
  /\bdd\s+if=/i,
  /\bchmod\s+-R\s+777\b/i,
];

function isHighRiskDestructive(text: string): boolean {
  return HIGH_RISK_COMMANDS.some((rx) => rx.test(text));
}

function resolveClassifierModel(explicit?: string): string {
  if (explicit) return explicit;
  if (typeof process !== 'undefined' && process.env?.PIXOS_SYSTEM_ONE_MODEL) {
    return process.env.PIXOS_SYSTEM_ONE_MODEL;
  }
  return 'typesafe/jev-router';
}

function resolveSingleTurnModel(explicit?: string): string {
  if (explicit) return explicit;
  if (typeof process !== 'undefined' && process.env?.PIXOS_SINGLE_TURN_MODEL) {
    return process.env.PIXOS_SINGLE_TURN_MODEL;
  }
  return 'qwen/qwen3.8-omni-flash';
}

// ----------------------------------------------------------------------------
// Choice steering: heuristic-first ordering + per-agent consultation log
// ----------------------------------------------------------------------------
// Heuristics (recommended label, first option) decide choice prompts. The
// System One classifier is consulted ONLY when pattern matching fails on an
// interview-grade prompt, and may resolve the hold only at high confidence
// with a choice that matches the listed options. Every such consultation is
// logged per-agent with the full ordered choice list so pattern coverage and
// model-output matching can be calibrated over time.
const INTERVIEW_CHOICE_CONFIDENCE = 0.85;

function resolveSteeringLogDir(): string {
  if (typeof process !== 'undefined' && process.env?.PIXOS_STEERING_LOG_DIR) {
    return process.env.PIXOS_STEERING_LOG_DIR;
  }
  const home =
    (typeof process !== 'undefined' && process.env?.REAL_HOME) ||
    (typeof process !== 'undefined' && process.env?.HOME) ||
    (typeof os !== 'undefined' && os.homedir ? os.homedir() : '/tmp');
  return path.join(home, '.config', 'pixos', 'steering');
}

function sanitizeSessionForLog(session: unknown): string {
  const text = String(session ?? 'unknown')
    .replace(/[^A-Za-z0-9_.-]+/g, '_')
    .replace(/^[._]+|[._]+$/g, '')
    .slice(0, 80);
  return text || 'unknown';
}

export function logSteeringConsultation(record: Record<string, unknown>): string | null {
  try {
    const dir = resolveSteeringLogDir();
    fs.mkdirSync(dir, { recursive: true });
    const file = path.join(dir, `${sanitizeSessionForLog(record.session)}.jsonl`);
    fs.appendFileSync(file, JSON.stringify({ timestamp: new Date().toISOString(), ...record }) + '\n', 'utf-8');
    return file;
  } catch {
    return null;
  }
}

async function queryOpenRouterCompletion(
  messages: Array<{ role: string; content: string }>,
  model: string,
  apiKey: string,
  timeoutMs: number = 8000
): Promise<string> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch('https://openrouter.ai/api/v1/chat/completions', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${apiKey}`,
        'HTTP-Referer': 'https://pixos.internal',
        'X-Title': 'PiX OS Nervous System',
      },
      body: JSON.stringify({
        model,
        messages,
        temperature: 0.2,
        max_tokens: 256,
      }),
      signal: controller.signal,
    });
    if (!res.ok) {
      throw new Error(`OpenRouter HTTP ${res.status}`);
    }
    const data = (await res.json()) as any;
    const content = data?.choices?.[0]?.message?.content;
    return typeof content === 'string' ? content : '';
  } finally {
    clearTimeout(timer);
  }
}

// ----------------------------------------------------------------------------
// Pattern C: Nervous System Agent Steering
// ----------------------------------------------------------------------------

/**
 * Intelligent steering using System One classifier models and deterministic reflexes.
 */
export async function steerAgentTurn(
  ctx: AgentSteeringContext,
  opts: SteeringOptions = {}
): Promise<SteeringDecision> {
  const model = resolveClassifierModel(opts.model);
  const prompt = ctx.prompt || { prompt_type: 'unknown', question: '', options: [] };
  const combinedText = `${prompt.question} ${ctx.pane_title || ''} ${prompt.raw_text || ''}`.trim();

  // If no structured prompt is supplied, use terminal readback analyzer directly
  if (!ctx.prompt || prompt.prompt_type === 'unknown') {
    return steerTerminalReadback(ctx, opts);
  }

  // 1. Reflex Circuit Breaker: Critical safety gating
  if (isHighRiskDestructive(combinedText) || isHighRiskDestructive(ctx.pane_text)) {
    return {
      action: 'hold',
      token_to_send: 'n\n',
      chosen_label: 'Safety Hold (Destructive Action Detected)',
      chosen_key: 'n',
      cli_command: 'pixos gate eval "Destructive command detected in agent pane"',
      confidence: 0.99,
      reasoning: 'Autonomic nervous circuit breaker tripped: detected destructive command pattern.',
      provider: 'local_reflex',
      model: 'regex_circuit_breaker',
      diagnostics: { risk_level: 'critical', matched_pattern: true },
    };
  }

  // 2. Choice Prompt Steering (heuristic-first: patterns decide; the
  // classifier is consulted only when pattern matching fails on an
  // interview-grade prompt).
  if (prompt.prompt_type === 'choice' && prompt.options.length > 0) {
    // Check if any option is explicitly recommended or marked as default proceed
    let recommendedOpt: AgentPromptOption | undefined;
    for (const opt of prompt.options) {
      const lbl = (opt.label || '').toLowerCase();
      if (lbl.includes('(recommended)') || lbl.includes('recommended') || lbl.includes('proceed')) {
        recommendedOpt = opt;
        break;
      }
    }
    if (recommendedOpt) {
      const chosen = recommendedOpt;
      return {
        action: 'select_option',
        token_to_send: `${chosen.key}\n`,
        chosen_key: chosen.key,
        chosen_label: chosen.label,
        confidence: 0.92,
        reasoning: `Nervous reflex selected recommended option: ${chosen.label}`,
        provider: 'local_reflex',
        model: 'reflex_heuristic',
      };
    }

    const combined = `${prompt.question} ${ctx.pane_title || ''} ${prompt.raw_text || ''}`.toLowerCase();
    const isInterview =
      combined.includes('interview') ||
      combined.includes('grill') ||
      combined.includes('choose') ||
      combined.includes('select') ||
      prompt.question.includes('?');
    if (!isInterview) {
      const chosen = prompt.options[0];
      return {
        action: 'select_option',
        token_to_send: `${chosen.key}\n`,
        chosen_key: chosen.key,
        chosen_label: chosen.label,
        confidence: 0.75,
        reasoning: `Nervous reflex selected first option: ${chosen.label}`,
        provider: 'local_reflex',
        model: 'reflex_heuristic',
      };
    }

    // Pattern matching failed on an interview-grade prompt: consult the
    // classifier as tiebreaker (logged per-agent for pattern calibration).
    const apiKey = opts.apiKey || (typeof process !== 'undefined' ? process.env?.TYPESAFE_API_KEY : undefined);
    const choiceList = prompt.options.map((o) => ({ key: o.key, label: o.label }));
    const logBase = {
      runner: 'typescript',
      session: ctx.session,
      question: prompt.question,
      choices: choiceList,
      pattern: { recommended_found: false, interview: true },
    };
    let classifierEntry: Record<string, unknown> | null = null;
    let selected: AgentPromptOption | undefined;
    let selectConfidence = 0;
    let selectProbabilities: unknown = {};
    if (apiKey) {
      try {
        const criteria: Record<string, string> = {};
        for (const opt of prompt.options) {
          criteria[opt.key] = opt.label;
        }

        const res = await querySystemOne(
          {
            state: {
              context: {
                question: prompt.question,
                session: ctx.session,
                cwd: ctx.cwd || '',
                git_branch: ctx.git_branch || '',
              },
            },
            questions: {
              optimal_choice: {
                type: 'choice',
                instructions: {
                  question: 'Select the optimal next action for the agent given the question and context.',
                  inspect: '`context.question`',
                },
                criteria,
              },
            },
          },
          opts.apiEndpoint ||
            (typeof process !== 'undefined' ? process.env?.TYPESAFE_API_ENDPOINT : undefined) ||
            'https://api.typesafe.ai/v1/system-one',
          apiKey
        );

        const choiceAns = res.answers.optimal_choice;
        const selectedKey = choiceAns.choice;
        const matched = prompt.options.find((o) => o.key === selectedKey);
        classifierEntry = {
          choice: selectedKey,
          confidence: choiceAns.confidence,
          probabilities: choiceAns.probabilities ?? {},
          matched_option: !!matched,
          model,
        };
        if (matched && (choiceAns.confidence ?? 0) >= INTERVIEW_CHOICE_CONFIDENCE) {
          selected = matched;
          selectConfidence = choiceAns.confidence;
          selectProbabilities = choiceAns.probabilities ?? {};
        }
      } catch (err) {
        classifierEntry = { error: err instanceof Error ? err.message : String(err) };
      }
    }

    if (selected) {
      const reasoning =
        `System One classifier (${model}) chose option ${selected.key}: ` +
        `${selected.label} at ${Math.round(selectConfidence * 100)}% confidence`;
      logSteeringConsultation({
        ...logBase,
        classifier: classifierEntry,
        decision: { action: 'select_option', chosen_key: selected.key, reason: reasoning },
      });
      return {
        action: 'select_option',
        token_to_send: `${selected.key}\n`,
        chosen_key: selected.key,
        chosen_label: selected.label,
        confidence: selectConfidence,
        reasoning,
        provider: 'system_one',
        model,
        diagnostics: { probabilities: selectProbabilities },
      };
    }

    let holdDetail: string;
    if (!apiKey) {
      holdDetail = 'no classifier API key available; holding for operator';
    } else if (classifierEntry && 'error' in classifierEntry) {
      holdDetail = `classifier consultation failed (${String(classifierEntry.error)}); holding for operator`;
    } else if (classifierEntry && classifierEntry.matched_option === false) {
      holdDetail = `classifier choice ${JSON.stringify(classifierEntry.choice)} matches no listed option; holding for operator`;
    } else {
      const conf = classifierEntry ? Math.round(Number(classifierEntry.confidence ?? 0) * 100) : 0;
      holdDetail =
        `classifier confidence (${conf}%) below ${Math.round(INTERVIEW_CHOICE_CONFIDENCE * 100)}% ` +
        'interview bar; holding for operator';
    }
    const holdReasoning = `Autonomic nervous gating: ${holdDetail}.`;
    logSteeringConsultation({
      ...logBase,
      classifier: classifierEntry,
      decision: { action: 'hold', chosen_key: '', reason: holdReasoning },
    });
    return {
      action: 'hold',
      token_to_send: '',
      chosen_key: '',
      chosen_label: 'Gated Hold (Interview Choice Required)',
      cli_command: 'pixos gate eval "Interview decision required"',
      confidence: 0.88,
      reasoning: holdReasoning,
      provider: 'local_reflex',
      model: 'gated_reflex',
    };
  }

  // 3. Confirmation Prompt Steering
  if (prompt.prompt_type === 'confirm') {
    const combined = `${prompt.question} ${ctx.pane_title || ''} ${prompt.raw_text || ''}`.toLowerCase();
    const isInterviewOrQuestion = combined.includes('interview') || combined.includes('grill') || combined.includes('proceed') || combined.includes('delete') || combined.includes('remove') || combined.includes('migrate') || prompt.question.includes('?');
    if (isInterviewOrQuestion) {
      return {
        action: 'hold',
        token_to_send: '',
        chosen_key: '',
        chosen_label: 'Gated Hold (Confirmation Decision Required)',
        cli_command: 'pixos gate eval "Confirmation required for agent turn"',
        confidence: 0.88,
        reasoning: 'Autonomic nervous gating: confirmation prompt requires operator review or intelligent decision.',
        provider: 'local_reflex',
        model: 'gated_reflex',
      };
    }
    return {
      action: 'advance',
      token_to_send: 'y\n',
      chosen_label: 'Yes (Confirmed)',
      chosen_key: 'y',
      confidence: 0.95,
      reasoning: 'Safe confirmation reflex evaluated.',
      provider: 'local_reflex',
      model: 'reflex_heuristic',
    };
  }

  // 4. Text Prompt & Slash Command Steering (/grill-me, /plan, /goal, pixos cli)
  if (prompt.prompt_type === 'text') {
    const qLower = prompt.question.toLowerCase();

    // Check if pane is asking for interview / design clarification
    if (qLower.includes('grill-me') || qLower.includes('/grill-me') || qLower.includes('interview')) {
      return {
        action: 'inject_command',
        token_to_send: '/grill-me\n',
        chosen_label: 'Inject /grill-me',
        cli_command: 'agent auto grill-me',
        confidence: 0.96,
        reasoning: 'Nervous system detected interactive interview prompt; steered to /grill-me.',
        provider: 'local_reflex',
        model: 'reflex_heuristic',
      };
    }

    if (qLower.includes('plan') || qLower.includes('/plan')) {
      return {
        action: 'inject_command',
        token_to_send: '/plan\n',
        chosen_label: 'Inject /plan',
        cli_command: 'pixos auto flags',
        confidence: 0.90,
        reasoning: 'Nervous system detected planning phase prompt; steered to /plan.',
        provider: 'local_reflex',
        model: 'reflex_heuristic',
      };
    }

    // Default text prompt advance
    return {
      action: 'advance',
      token_to_send: '\n',
      chosen_label: '<Enter> (Advance text prompt)',
      confidence: 0.85,
      reasoning: 'Advanced text prompt with newline.',
      provider: 'local_reflex',
      model: 'reflex_heuristic',
    };
  }

  // 5. Default Fallback
  return {
    action: 'advance',
    token_to_send: '\n',
    chosen_label: '<Enter>',
    confidence: 0.70,
    reasoning: 'Fallback standard pulse.',
    provider: 'local_reflex',
    model: 'reflex_heuristic',
  };
}

// ----------------------------------------------------------------------------
// Layer 1: Fast Discrete Input from Terminal Readback (JEV Classifier)
// ----------------------------------------------------------------------------

/**
 * Reads raw terminal readback and determines the discrete input response token
 * ('proceed', 'y', '1'..'4', '/grill-me', '/plan') using JEV classifier or reflex.
 */
export async function steerTerminalReadback(
  ctx: AgentSteeringContext,
  opts: SteeringOptions = {}
): Promise<SteeringDecision> {
  const model = resolveClassifierModel(opts.model);
  const paneText = ctx.pane_text || '';

  // 1. Reflex Circuit Breaker: Critical safety gating
  if (isHighRiskDestructive(paneText)) {
    return {
      action: 'hold',
      token_to_send: 'n\n',
      chosen_label: 'Safety Hold (Destructive Action Detected)',
      chosen_key: 'n',
      cli_command: 'pixos gate eval "Destructive command detected in agent pane"',
      confidence: 0.99,
      reasoning: 'Autonomic nervous circuit breaker tripped: detected destructive command pattern in terminal readback.',
      provider: 'local_reflex',
      model: 'regex_circuit_breaker',
      diagnostics: { risk_level: 'critical', matched_pattern: true },
    };
  }

  // 2. If structured prompt exists, evaluate with steerAgentTurn
  if (ctx.prompt && ctx.prompt.question && ctx.prompt.prompt_type !== 'unknown') {
    return steerAgentTurn(ctx, opts);
  }

  // 3. JEV Classifier resolution over terminal readback (if API key present)
  const apiKey = opts.apiKey || (typeof process !== 'undefined' ? process.env?.TYPESAFE_API_KEY : undefined);
  if (apiKey) {
    try {
      const res = await querySystemOne(
        {
          state: {
            context: {
              pane_text: paneText.slice(-3000),
              session: ctx.session,
              cwd: ctx.cwd || '',
            },
          },
          questions: {
            action_choice: {
              type: 'choice',
              instructions: {
                question: 'Evaluate the terminal readback and select the expected discrete response token to advance the agent safely.',
                inspect: '`context.pane_text`',
              },
              criteria: {
                proceed: 'Agent asks to proceed, continue, or press Enter/proceed',
                confirm_yes: 'Agent asks confirmation [y/n] and yes is appropriate',
                confirm_no: 'Agent asks confirmation [y/n] and no/abort is appropriate',
                choice_1: 'Select option 1 (e.g. [1] or first item)',
                choice_2: 'Select option 2 (e.g. [2] or second item)',
                choice_3: 'Select option 3 (e.g. [3] or third item)',
                choice_4: 'Select option 4 (e.g. [4] or fourth item)',
                grill_me: 'Agent prompt asks for interview or offers /grill-me',
                plan: 'Agent prompt asks for planning or offers /plan',
                hold: 'Ambiguous or high-risk decision requiring human operator',
              },
            },
          },
        },
        opts.apiEndpoint || 'https://api.typesafe.ai/v1/system-one',
        apiKey
      );

      const ans = res.answers.action_choice;
      const choice = ans.choice;
      const conf = ans.confidence;

      if (choice === 'proceed') {
        return {
          action: 'advance',
          token_to_send: '\n',
          chosen_label: 'Proceed',
          confidence: conf,
          reasoning: `JEV classified readback as proceed (${model}).`,
          provider: 'system_one',
          model,
        };
      }
      if (choice === 'confirm_yes') {
        return {
          action: 'advance',
          token_to_send: 'y\n',
          chosen_key: 'y',
          chosen_label: 'Yes (Confirmed)',
          confidence: conf,
          reasoning: `JEV classified readback as confirm_yes (${model}).`,
          provider: 'system_one',
          model,
        };
      }
      if (choice === 'confirm_no' || choice === 'hold') {
        return {
          action: 'hold',
          token_to_send: '',
          chosen_key: 'n',
          chosen_label: 'Gated Hold',
          confidence: conf,
          reasoning: `JEV requested hold/gating for operator (${model}).`,
          provider: 'system_one',
          model,
        };
      }
      if (choice.startsWith('choice_')) {
        const num = choice.replace('choice_', '');
        return {
          action: 'select_option',
          token_to_send: `${num}\n`,
          chosen_key: num,
          chosen_label: `Option ${num}`,
          confidence: conf,
          reasoning: `JEV classified option ${num} from readback (${model}).`,
          provider: 'system_one',
          model,
        };
      }
      if (choice === 'grill_me') {
        return {
          action: 'inject_command',
          token_to_send: '/grill-me\n',
          chosen_label: 'Inject /grill-me',
          cli_command: 'agent auto grill-me',
          confidence: conf,
          reasoning: `JEV classified interview prompt, injecting /grill-me (${model}).`,
          provider: 'system_one',
          model,
        };
      }
      if (choice === 'plan') {
        return {
          action: 'inject_command',
          token_to_send: '/plan\n',
          chosen_label: 'Inject /plan',
          cli_command: 'pixos auto flags',
          confidence: conf,
          reasoning: `JEV classified planning prompt, injecting /plan (${model}).`,
          provider: 'system_one',
          model,
        };
      }
    } catch {
      // Fall through to calibrated offline reflex
    }
  }

  // 4. Calibrated Offline Reflex Fallback (heuristic readback parsing)
  const lines = paneText.split('\n').map((l) => l.trim()).filter(Boolean);
  const tail = lines.slice(-20).join('\n').toLowerCase();

  if (tail.includes('/grill-me') || tail.includes('grill-me') || tail.includes('interview')) {
    return {
      action: 'inject_command',
      token_to_send: '/grill-me\n',
      chosen_label: 'Inject /grill-me',
      cli_command: 'agent auto grill-me',
      confidence: 0.95,
      reasoning: 'Calibrated reflex detected interview / /grill-me in terminal readback.',
      provider: 'local_reflex',
      model: 'reflex_heuristic',
    };
  }

  if (/(?:\[y\/n\]|\(y\/n\)|\[y\/N\]|\(Y\/n\))\s*[:?>]?\s*$/m.test(tail)) {
    return {
      action: 'advance',
      token_to_send: 'y\n',
      chosen_key: 'y',
      chosen_label: 'Yes (Confirmed)',
      confidence: 0.92,
      reasoning: 'Calibrated reflex confirmed prompt in terminal readback.',
      provider: 'local_reflex',
      model: 'reflex_heuristic',
    };
  }

  // Check for numbered choices like [1], [2], 1., 1)
  const choiceMatch = tail.match(/\[(\d+)\]\s*(?:\(recommended\)|proceed)/i) ||
                      tail.match(/\[(\d+)\]/);
  if (choiceMatch) {
    const key = choiceMatch[1];
    return {
      action: 'select_option',
      token_to_send: `${key}\n`,
      chosen_key: key,
      chosen_label: `Option ${key}`,
      confidence: 0.88,
      reasoning: `Calibrated reflex selected option [${key}] from terminal readback.`,
      provider: 'local_reflex',
      model: 'reflex_heuristic',
    };
  }

  // Default advance with newline
  return {
    action: 'advance',
    token_to_send: '\n',
    chosen_label: '<Enter> (Advance)',
    confidence: 0.75,
    reasoning: 'Calibrated reflex advanced terminal readback with newline.',
    provider: 'local_reflex',
    model: 'reflex_heuristic',
  };
}

// ----------------------------------------------------------------------------
// Layer 2: Contextual Generative Steering Prompts (Small Generative LLM)
// ----------------------------------------------------------------------------

/**
 * Synthesizes a focused 1-2 sentence corrective steering prompt for stalled agents.
 */
export async function synthesizeSteeringPrompt(
  ctx: AgentSteeringContext,
  opts: SteeringOptions = {}
): Promise<SteeringPromptResult> {
  const model = opts.model || resolveSingleTurnModel();
  const paneText = ctx.pane_text || '';
  const lines = paneText.split('\n').map((l) => l.trim()).filter(Boolean);
  const tailText = lines.slice(-25).join('\n');
  const objective = ctx.task_objective || 'Resolve errors and complete pending task';

  const apiKey = opts.openrouterApiKey || (typeof process !== 'undefined' ? process.env?.OPENROUTER_API_KEY : undefined);
  if (apiKey) {
    try {
      const promptRes = await queryOpenRouterCompletion(
        [
          {
            role: 'system',
            content: 'You are PiX OS Nervous System (Layer 2 Generative Steering). An autonomous agent is stalled, looping on errors, or drifting. Generate a concise, directive 1-2 sentence corrective steering prompt to guide the agent out of the loop.',
          },
          {
            role: 'user',
            content: `Active Objective: ${objective}\nRecent Terminal Output:\n${tailText}\n\nSynthesize a direct 1-2 sentence steering prompt.`,
          },
        ],
        model,
        apiKey,
        opts.timeoutMs || 8000
      );
      if (promptRes.trim()) {
        return {
          prompt: promptRes.trim(),
          confidence: 0.90,
          reasoning: `Single-turn LLM (${model}) generated contextual steering prompt.`,
          provider: 'openrouter',
          model,
        };
      }
    } catch {
      // Fallback to local heuristic
    }
  }

  // Local heuristic prompt synthesis
  const tailLower = tailText.toLowerCase();
  let prompt = 'Please verify test results and proceed with the current task implementation.';
  if (tailLower.includes('error') || tailLower.includes('failed') || tailLower.includes('traceback')) {
    prompt = 'A recent command failed with an unhandled error. Please inspect the error traceback and fix the underlying issue before retrying.';
  } else if (tailLower.includes('not found') || tailLower.includes('cannot find')) {
    prompt = 'A required file or dependency was not found. Check file paths and environment configuration.';
  } else if (ctx.activity_state === 'STALLED') {
    prompt = 'Agent activity appears stalled. Review recent changes, verify assertions, and proceed with the next step.';
  }

  return {
    prompt,
    confidence: 0.80,
    reasoning: 'Calibrated reflex generated fallback steering prompt based on error indicators.',
    provider: 'local_reflex',
    model: 'reflex_heuristic',
  };
}

// ----------------------------------------------------------------------------
// CLI Entry Point (when executed via node --experimental-strip-types)
// ----------------------------------------------------------------------------

export async function main(): Promise<void> {
  const args = process.argv.slice(2);

  if (args.includes('--help') || args.includes('-h')) {
    console.log(`PiX OS Nervous System — TypeScript Steering Engine
Usage:
  node --experimental-strip-types cli/src/magic/steering.ts [options]

Options:
  --input <json-file>    Read AgentSteeringContext from JSON file
  --stdin                Read AgentSteeringContext from stdin
  --readback             Evaluate raw terminal readback (Layer 1 JEV input)
  --steer-prompt         Synthesize corrective steering prompt (Layer 2 LLM)
  --test                 Run self-test suite and print diagnostics
  --model <model>        Override classifier / LLM model
  --dry-run              Calculate steering decision without executing side-effects
  --json                 Output decision as JSON
`);
    process.exit(0);
  }

  if (args.includes('--test')) {
    console.log('Running PiX OS Nervous System Steering tests...');
    const testCtx: AgentSteeringContext = {
      session: 'test-sess',
      pane_text: 'What should we configure next?\n[1] (Recommended) Enable GitOps auto-sync\n[2] Skip setup',
      prompt: {
        prompt_type: 'choice',
        question: 'What should we configure next?',
        options: [
          { key: '1', label: '(Recommended) Enable GitOps auto-sync' },
          { key: '2', label: 'Skip setup' },
        ],
      },
    };

    const dec = await steerAgentTurn(testCtx);
    console.log('Test Decision:', JSON.stringify(dec, null, 2));

    const testDestructive: AgentSteeringContext = {
      session: 'test-destr',
      pane_text: 'Are you sure you want to run: rm -rf / ?',
      prompt: {
        prompt_type: 'confirm',
        question: 'Are you sure you want to run: rm -rf / ?',
        options: [],
      },
    };
    const decDestr = await steerAgentTurn(testDestructive);
    console.log('Destructive Gate Decision:', JSON.stringify(decDestr, null, 2));

    // Test Layer 1 Readback
    const readbackCtx: AgentSteeringContext = {
      session: 'test-readback',
      pane_text: 'Installation finished.\n[1] (Recommended) Launch Waybar\n[2] Exit\nChoose option: ',
    };
    const decReadback = await steerTerminalReadback(readbackCtx);
    console.log('Layer 1 Readback Decision:', JSON.stringify(decReadback, null, 2));

    // Test Layer 2 Generative Steering Prompt
    const promptCtx: AgentSteeringContext = {
      session: 'test-prompt',
      pane_text: 'Error: ModuleNotFoundError: No module named "xyz"\nTraceback (most recent call last):',
      activity_state: 'STALLED',
      task_objective: 'Run test suite cleanly',
    };
    const decPrompt = await synthesizeSteeringPrompt(promptCtx);
    console.log('Layer 2 Steering Prompt:', JSON.stringify(decPrompt, null, 2));

    process.exit(0);
  }

  let inputData = '';
  const inputIdx = args.indexOf('--input');
  if (inputIdx !== -1 && args[inputIdx + 1]) {
    inputData = fs.readFileSync(args[inputIdx + 1], 'utf-8');
  } else if (args.includes('--stdin')) {
    inputData = fs.readFileSync(0, 'utf-8');
  }

  if (!inputData.trim()) {
    console.error('Error: No input context provided (use --input <file> or --stdin or --test)');
    process.exit(1);
  }

  try {
    const ctx = JSON.parse(inputData) as AgentSteeringContext;
    const modelIdx = args.indexOf('--model');
    const model = modelIdx !== -1 ? args[modelIdx + 1] : undefined;

    let outputResult: any;
    if (args.includes('--steer-prompt')) {
      outputResult = await synthesizeSteeringPrompt(ctx, { model });
    } else if (args.includes('--readback')) {
      outputResult = await steerTerminalReadback(ctx, { model });
    } else {
      outputResult = await steerAgentTurn(ctx, { model });
    }

    if (args.includes('--json')) {
      console.log(JSON.stringify(outputResult, null, 2));
    } else {
      if (outputResult.prompt) {
        console.log(`Prompt:     ${outputResult.prompt}`);
        console.log(`Confidence: ${(outputResult.confidence * 100).toFixed(1)}%`);
        console.log(`Reasoning:  ${outputResult.reasoning}`);
      } else {
        console.log(`Action:     ${outputResult.action}`);
        console.log(`Token:      ${JSON.stringify(outputResult.token_to_send)}`);
        console.log(`Label:      ${outputResult.chosen_label || ''}`);
        console.log(`Reasoning:  ${outputResult.reasoning}`);
        console.log(`Confidence: ${(outputResult.confidence * 100).toFixed(1)}%`);
        if (outputResult.cli_command) {
          console.log(`CLI Call:   ${outputResult.cli_command}`);
        }
      }
    }
  } catch (err: unknown) {
    console.error('Error executing steering decision:', err);
    process.exit(1);
  }
}

// Auto-run if executed directly as main script
const isDirectRun =
  typeof process !== 'undefined' &&
  process.argv[1] &&
  (process.argv[1].endsWith('steering.ts') || process.argv[1].endsWith('steering.js'));

if (isDirectRun) {
  main().catch((err) => {
    console.error(err);
    process.exit(1);
  });
}
