// 중복 발급 재현: 사용자 10명이 각자 20번씩 동시에 요청한다. 실행 전에 reset 한다.
// 환경변수: BASE_URL (필수), ADMIN_TOKEN, EVENT_ID (기본 1)
import http from "k6/http";
import exec from "k6/execution";

const BASE_URL = __ENV.BASE_URL;
const EVENT_ID = __ENV.EVENT_ID || "1";

export const options = {
  scenarios: {
    dup: { executor: "per-vu-iterations", vus: 200, iterations: 1, maxDuration: "2m" },
  },
};

http.setResponseCallback(http.expectedStatuses({ min: 200, max: 299 }, 409));

export function setup() {
  if (!BASE_URL) exec.test.abort("BASE_URL is required");
  return { runId: Date.now() };
}

export default function (data) {
  http.post(
    `${BASE_URL}/api/events/${EVENT_ID}/issue`,
    JSON.stringify({ user_id: `dup-${data.runId}-${__VU % 10}` }),
    { headers: { "Content-Type": "application/json", "X-Admin-Token": __ENV.ADMIN_TOKEN || "" }, timeout: "60s" }
  );
}

export function teardown() {
  const res = http.get(`${BASE_URL}/api/admin/stats/${EVENT_ID}`, {
    headers: { "X-Admin-Token": __ENV.ADMIN_TOKEN || "" },
    timeout: "60s",
  });
  console.log(`admin stats (${res.status}): ${res.body}`);
}
