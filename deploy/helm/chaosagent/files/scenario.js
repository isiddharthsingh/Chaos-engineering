// chaosagent load-test scenario — the one k6 script the agent ever runs.
//
// It is deliberately generic and fixed: everything about a particular test
// (the requests a simulated user makes, the step profile, the SLO thresholds)
// arrives as typed data in the CHAOSAGENT_SCENARIO environment variable, which
// chaosagent composes from a validated LoadTestSpec. Nothing here is written by
// an LLM, and the agent never needs permission to create or edit ConfigMaps.
//
// Every request is tagged with the index of the step it ran in, so each step
// gets its own latency and error-rate series. That is what lets the agent say
// "the SLO held at 40 users and broke at 50" without a metrics window to tune.
import http from 'k6/http';
import exec from 'k6/execution';
import { check, sleep } from 'k6';

if (!__ENV.CHAOSAGENT_SCENARIO) {
  throw new Error(
    'CHAOSAGENT_SCENARIO is not set: this script is run by chaosagent, which passes the test ' +
      'through the TestRun environment (k6 archive/inspect also need K6_INCLUDE_SYSTEM_ENV_VARS=true)'
  );
}
const cfg = JSON.parse(__ENV.CHAOSAGENT_SCENARIO);

export const options = {
  scenarios: {
    users: {
      executor: 'ramping-vus',
      startVUs: 0,
      stages: cfg.stages,
      gracefulRampDown: '0s',
      gracefulStop: '5s',
    },
  },
  thresholds: cfg.thresholds || {},
  // No `tags` here: the run id arrives as `--tag testid=…` on the command line,
  // and k6 lets command-line tags replace this option wholesale.
  discardResponseBodies: true,
  summaryTrendStats: ['avg', 'p(95)', 'p(99)', 'max'],
};

// Index of the step the test is in right now, on the scenario's own clock.
function currentStep() {
  const elapsed = (Date.now() - exec.scenario.startTime) / 1000;
  for (let i = 0; i < cfg.step_ends.length; i++) {
    if (elapsed < cfg.step_ends[i]) {
      return i;
    }
  }
  return cfg.step_ends.length - 1;
}

export default function () {
  for (const request of cfg.requests) {
    const step = String(currentStep());
    const params = {
      headers: request.headers,
      tags: { step: step, name: request.name },
      timeout: request.timeout,
    };
    if (request.expect.length > 0) {
      params.responseCallback = http.expectedStatuses(...request.expect);
    }
    const response = http.request(request.method, request.url, request.body, params);
    check(
      response,
      {
        'status is expected': (r) =>
          request.expect.length > 0
            ? request.expect.includes(r.status)
            : r.status >= 200 && r.status < 400,
      },
      { step: step }
    );
    if (request.think > 0) {
      sleep(request.think);
    }
  }
  if (cfg.think > 0) {
    sleep(cfg.think);
  }
}
