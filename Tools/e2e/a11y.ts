import { mkdir, writeFile } from 'node:fs/promises';
import { dirname } from 'node:path';

export interface A11yOptions {
  tags?: string[];
  disableRules?: string[];
  include?: string[];
  exclude?: string[];
  route?: string;
  artifactPath?: string;
  requiredSelectors?: string[];
}

export interface AxeNodeLike {
  target: { join(separator?: string): string };
}

export interface AxeViolationLike {
  id: string;
  impact?: string | null;
  help: string;
  helpUrl: string;
  nodes: readonly AxeNodeLike[];
}

export interface AxeRuleResultLike {
  nodes: readonly unknown[];
}

export interface AxeResultsLike<TViolation extends AxeViolationLike = AxeViolationLike> {
  passes: readonly AxeRuleResultLike[];
  incomplete: readonly AxeRuleResultLike[];
  violations: readonly TViolation[];
}

export interface AxeBuilderLike<TResult extends AxeResultsLike<AxeViolationLike>> {
  withTags(tags: string | string[]): this;
  disableRules(rules: string | string[]): this;
  include(selector: string): this;
  exclude(selector: string): this;
  analyze(): Promise<TResult>;
}

export interface PageLike {
  url(): string;
  locator(selector: string): { count(): Promise<number> };
}

export interface A11yMatcherLike {
  toEqual(expected: unknown): void;
  toBeGreaterThan(expected: number): void;
}

export interface A11yExpectLike {
  (actual: unknown, message?: string): A11yMatcherLike;
  soft(actual: unknown, message?: string): A11yMatcherLike;
}

export interface AxeViolationPartition<TViolation extends AxeViolationLike = AxeViolationLike> {
  blocking: TViolation[];
  reportOnly: TViolation[];
  unknown: TViolation[];
}

export const WCAG_AA_TAGS = ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa', 'wcag22aa'] as const;
const BLOCKING_IMPACTS = new Set(['serious', 'critical']);
const REPORT_ONLY_IMPACTS = new Set(['minor', 'moderate']);

export const partitionAxeViolations = <TViolation extends AxeViolationLike>(
  violations: readonly TViolation[],
): AxeViolationPartition<TViolation> => ({
  blocking: violations.filter((violation) => BLOCKING_IMPACTS.has(violation.impact ?? '')),
  reportOnly: violations.filter((violation) => REPORT_ONLY_IMPACTS.has(violation.impact ?? '')),
  unknown: violations.filter((violation) => !BLOCKING_IMPACTS.has(violation.impact ?? '') && !REPORT_ONLY_IMPACTS.has(violation.impact ?? '')),
});

const formatViolations = (violations: readonly AxeViolationLike[]): string => {
  if (violations.length === 0) return 'no a11y violations';
  return violations
    .map((violation) => `${violation.id} [${violation.impact ?? 'unknown'}]: ${violation.help} (${violation.nodes.length} node(s))`)
    .join('\n');
};

const summarizeViolations = (violations: readonly AxeViolationLike[]) =>
  violations.map((violation) => ({
    id: violation.id,
    impact: violation.impact ?? 'unknown',
    help: violation.help,
    helpUrl: violation.helpUrl,
    selectors: violation.nodes.slice(0, 10).map((node) => node.target.join(' ')),
    truncated: violation.nodes.length > 10,
  }));

interface AxeSummary<TViolation extends AxeViolationLike> {
  route: string;
  blocking: readonly TViolation[];
  reportOnly: readonly TViolation[];
  unknown: readonly TViolation[];
}

const writeAxeSummary = async <TViolation extends AxeViolationLike>(
  artifactPath: string,
  summary: AxeSummary<TViolation>,
): Promise<void> => {
  await mkdir(dirname(artifactPath), { recursive: true });
  await writeFile(
    artifactPath,
    `${JSON.stringify({
      route: summary.route,
      blocking: summarizeViolations(summary.blocking),
      reportOnly: summarizeViolations(summary.reportOnly),
      unknown: summarizeViolations(summary.unknown),
    }, null, 2)}\n`,
    'utf8',
  );
};

export interface CreateA11yHelpersConfig<
  TPage extends PageLike,
  TViolation extends AxeViolationLike,
  TResult extends AxeResultsLike<TViolation>,
> {
  createBuilder: (page: TPage) => AxeBuilderLike<TResult>;
  expect: A11yExpectLike;
  defaultTags?: readonly string[];
}

export const createA11yHelpers = <
  TPage extends PageLike,
  TViolation extends AxeViolationLike = AxeViolationLike,
  TResult extends AxeResultsLike<TViolation> = AxeResultsLike<TViolation>,
>(
  config: CreateA11yHelpersConfig<TPage, TViolation, TResult>,
) => {
  const defaultTags = config.defaultTags ?? WCAG_AA_TAGS;

  const analyzeAccessibility = async (page: TPage, options: A11yOptions = {}): Promise<TResult> => {
    let builder = config.createBuilder(page).withTags(options.tags ?? [...defaultTags]);
    if (options.disableRules?.length) builder = builder.disableRules(options.disableRules);
    for (const selector of options.include ?? []) builder = builder.include(selector);
    for (const selector of options.exclude ?? []) builder = builder.exclude(selector);
    return builder.analyze();
  };

  const expectNoAxeViolations = async (page: TPage, options: A11yOptions = {}): Promise<void> => {
    const result = await analyzeAccessibility(page, options);
    config.expect.soft(result.violations, formatViolations(result.violations)).toEqual([]);
  };

  const expectNoBlockingAxeViolations = async (page: TPage, options: A11yOptions = {}): Promise<void> => {
    for (const selector of options.requiredSelectors ?? []) {
      const count = await page.locator(selector).count();
      config.expect(count, `${options.route ?? page.url()} missing required selector ${selector}`).toBeGreaterThan(0);
    }

    const result = await analyzeAccessibility(page, options);
    const scannedNodes = result.passes.reduce((count, pass) => count + pass.nodes.length, 0)
      + result.incomplete.reduce((count, incomplete) => count + incomplete.nodes.length, 0)
      + result.violations.reduce((count, violation) => count + violation.nodes.length, 0);
    config.expect(scannedNodes, `${options.route ?? page.url()} axe scan included zero target nodes`).toBeGreaterThan(0);

    const partitioned = partitionAxeViolations(result.violations);
    if (options.artifactPath) {
      await writeAxeSummary(options.artifactPath, {
        route: options.route ?? page.url(),
        blocking: partitioned.blocking,
        reportOnly: partitioned.reportOnly,
        unknown: partitioned.unknown,
      });
    }

    config.expect(partitioned.blocking, formatViolations(partitioned.blocking)).toEqual([]);
    config.expect(
      partitioned.unknown,
      `Unexpected axe impact values must be triaged explicitly:\n${formatViolations(partitioned.unknown)}`,
    ).toEqual([]);
  };

  return {
    analyzeAccessibility,
    expectNoAxeViolations,
    expectNoBlockingAxeViolations,
    partitionAxeViolations,
  };
};
