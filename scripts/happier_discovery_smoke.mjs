import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { readFile, readdir } from 'node:fs/promises';
import { join } from 'node:path';
import vm from 'node:vm';

const [packageDir, configuredDir, baselineDir] = process.argv.slice(2);
assert.ok(packageDir && configuredDir && baselineDir, 'Expected the fixture paths.');

async function moduleText(prefix) {
    const files = (await readdir(packageDir)).filter((name) => name.startsWith(prefix) && name.endsWith('.mjs'));
    assert.equal(files.length, 1, `Unsupported Happier package layout for ${prefix}.`);
    return readFile(join(packageDir, files[0]), 'utf8');
}

function section(source, start, end) {
    const first = source.indexOf(start);
    const last = source.indexOf(end, first + start.length);
    assert.ok(first >= 0 && last > first, `Unsupported Happier resolver entry point: ${start}`);
    return source.slice(first, last);
}

const api = await moduleText('api-');
const catalog = await moduleText('resolveClaudeModelCatalog-');
const source = [
    section(api, 'const DEFAULT_ANTHROPIC_BASE_URL =', 'const VALID_ENV_VAR_KEY ='),
    section(api, 'function normalizeExplicitBaseUrl(env)', 'function profileBringsClaudeEndpoint('),
    section(catalog, 'function normalizeClaudeModelDisplayName', 'async function resolveClaudeModelCatalog(params)'),
    'resolveClaudeModelCatalogResolution',
].join('\n');

const baseUrl = 'http://127.0.0.1:49081';
const credential = 'h'.repeat(48);
let calls = 0;
let responseOk = true;
let conflicting = false;
let response = {
    data: [
        {
            id: 'claudex-opus',
            display_name: 'GPT synthetic',
            max_input_tokens: 272000,
            capabilities: { effort: { supported: true, high: { supported: true } } },
        },
        {
            id: 'claudex-astra-6-3',
            display_name: 'GPT synthetic pinned',
            max_input_tokens: 272000,
            capabilities: { effort: { supported: true, high: { supported: true } } },
        },
    ],
};

const context = {
    URL,
    createHash,
    join,
    spawn,
    readFile,
    AbortController,
    ENDPOINT_KEY_ENV_KEYS: ['ANTHROPIC_AUTH_TOKEN', 'ANTHROPIC_API_KEY'],
    parseBooleanEnv: (_, fallback) => fallback,
    formatClaudeEffortLevelLabel: (tier) => tier,
    resolveClaudeCodeUserAgent: () => 'claudex-smoke',
    buildClaudeUltracodeModelOption: () => ({}),
    toClaude1mModelId: (id) => id,
    AGENT_MODEL_CONFIG: { claude: { staticModels: [{ id: 'fallback', name: 'Fallback' }] } },
    logger: { warnFile: () => {} },
    readProfilesFromAccountSettings: () => ({ customProfiles: [] }),
    resolveProfileForAgent: () => ({}),
    resolveClaudeSettingSources: (settings) => settings.sources ?? ['user', 'project'],
    resolveConfiguredClaudeConfigDir: ({ env }) => env.CLAUDE_CONFIG_DIR,
    readClaudeCodeNativeCatalogSignIn: async () => null,
    killProcessTree: async (child) => child.kill(),
    withCatalogProbeLifecycle: async (params, operation, cleanup) => {
        try {
            return await operation({ signal: params.signal ?? new AbortController().signal });
        } finally {
            await cleanup?.();
        }
    },
    fetch: async (url, options) => {
        calls += 1;
        assert.equal(url, `${baseUrl}/v1/models?limit=1000`);
        assert.equal(options.redirect, 'error');
        if (conflicting) {
            assert.ok(options.headers.Authorization === 'Bearer conflicting-fixture');
            assert.ok(!options.headers['x-api-key']);
        } else {
            assert.ok(options.headers.Authorization === `Bearer ${credential}`);
            assert.ok(options.headers['x-api-key'] === credential);
        }
        return { ok: responseOk && !conflicting, json: async () => response };
    },
};

const resolve = vm.runInNewContext(source, context);
async function probe(dir, url = baseUrl, options = {}) {
    context.buildProfileEnvOverlay = async () => ({
        envOverlayExpanded: { CLAUDE_CONFIG_DIR: dir, ANTHROPIC_BASE_URL: url },
    });
    return resolve({
        cwd: dir,
        timeoutMs: 5000,
        processEnv: options.processEnv ?? {},
        accountSettings: options.accountSettings ?? {},
        profileId: 'synthetic-profile',
        credentials: {},
        bypassCache: options.bypassCache ?? true,
    });
}

const baseline = await probe(baselineDir);
assert.equal(baseline.source, 'static', 'The previous settings should reproduce the failure.');
assert.equal(baseline.refreshError, true);
assert.equal(calls, 0);

const configured = await probe(configuredDir);
assert.equal(configured.source, 'dynamic', 'The generated helper should allow discovery.');
assert.equal(calls, 1);
assert.equal(configured.models.length, 2);
assert.equal(configured.models[0].id, 'claudex-opus');
assert.equal(configured.models[0].name, 'GPT synthetic');
assert.equal(configured.models[0].contextWindowTokens, 272000);
assert.equal(configured.models[0].modelOptions[0].currentValue, 'high');
assert.equal(configured.models[1].id, 'claudex-astra-6-3');
assert.equal(configured.models[1].name, 'GPT synthetic pinned');
assert.equal(configured.models[1].contextWindowTokens, 272000);
assert.equal(configured.models[1].modelOptions[0].currentValue, 'high');

for (const url of ['http://127.0.0.1:49082', 'https://example.invalid', '']) {
    const result = await probe(configuredDir, url);
    assert.equal(result.source, 'static');
    assert.equal(result.refreshError, true);
    assert.equal(calls, 1);
}

const cached = await probe(configuredDir, baseUrl, { bypassCache: false });
assert.equal(cached.source, 'dynamic');
assert.equal(calls, 1);
response = { data: [{ id: 'claudex-opus', display_name: 'Updated synthetic', max_input_tokens: 500000 }] };
const refreshed = await probe(configuredDir);
assert.equal(calls, 2);
assert.equal(refreshed.models[0].name, 'Updated synthetic');
assert.equal(refreshed.models[0].contextWindowTokens, 500000);

response = { malformed: true };
const failed = await probe(configuredDir);
assert.equal(calls, 3);
assert.equal(failed.refreshError, true);
assert.equal(failed.models[0].name, 'Updated synthetic');

const disabled = await probe(configuredDir, baseUrl, { accountSettings: { claudeDynamicModelProbeEnabled: false } });
assert.equal(disabled.source, 'static');
assert.equal(disabled.refreshError, false);
assert.equal(calls, 3);

const noUser = await probe(configuredDir, baseUrl, { accountSettings: { sources: ['project'] } });
assert.equal(noUser.source, 'static');
assert.equal(noUser.refreshError, true);
assert.equal(calls, 3);

conflicting = true;
const conflict = await probe(configuredDir, baseUrl, {
    processEnv: { ANTHROPIC_AUTH_TOKEN: 'conflicting-fixture' },
});
assert.equal(conflict.source, 'static');
assert.equal(conflict.refreshError, true);
assert.equal(calls, 4);
conflicting = false;

responseOk = false;
const rejected = await probe(configuredDir);
assert.equal(calls, 5);
assert.equal(rejected.refreshError, true);
assert.equal(rejected.models[0].name, 'Updated synthetic');

responseOk = true;
response = { data: [] };
const empty = await probe(configuredDir);
assert.equal(calls, 6);
assert.equal(empty.source, 'dynamic');
assert.equal(empty.models.length, 0);

console.log('Installed Happier discovery passed baseline, authentication, refresh, failure, context and effort checks.');
