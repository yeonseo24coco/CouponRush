// 서로 다른 user_id 1000명이 동시에 발급을 요청한다.
// 환경변수: BASE_URL (필수), ADMIN_TOKEN (stats 조회용), EVENT_ID (기본 1)
import http from "k6/http";
import exec from "k6/execution";
import { Counter } from "k6/metrics";

const BASE_URL = __ENV.BASE_URL;
const EVENT_ID = __ENV.EVENT_ID || "1";
const TOTAL = 1000;

const issued = new Counter("coupon_issued");
const rejected = new Counter("coupon_rejected_409");
const errors = new Counter("coupon_errors");

export const options = {
  scenarios: {
    rush: {
      executor: "per-vu-iterations",
      vus: TOTAL,
      iterations: 1,
      maxDuration: "2m",
    },
  },
};

// 409(매진/중복)는 정상 응답이므로 실패로 세지 않는다.
http.setResponseCallback(http.expectedStatuses({ min: 200, max: 299 }, 409));

export function setup() {
  if (!BASE_URL) exec.test.abort("BASE_URL 환경변수가 필요합니다.");
  // 실행마다 다른 접두사를 써서 reset 없이 다시 돌려도 user_id가 겹치지 않게 한다.
  return { runId: Date.now() };
}

export default function (data) {
  const res = http.post(
    `${BASE_URL}/api/events/${EVENT_ID}/issue`,
    JSON.stringify({ user_id: `k6-${data.runId}-${__VU}` }),
    { headers: { "Content-Type": "application/json", "X-Admin-Token": __ENV.ADMIN_TOKEN || "" }, timeout: "60s" }
  );
  if (res.status === 201) issued.add(1);
  else if (res.status === 409) rejected.add(1);
  else errors.add(1);
}

export function teardown() {
  const res = http.get(`${BASE_URL}/api/admin/stats/${EVENT_ID}`, {
    headers: { "X-Admin-Token": __ENV.ADMIN_TOKEN || "" },
    timeout: "60s",
  });
  console.log(`admin stats (${res.status}): ${res.body}`);
}
