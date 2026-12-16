// 지속 부하: CPU 5분 평균 Trigger 확인용.
// 환경변수: BASE_URL (필수), ADMIN_TOKEN (필수: user_id를 지정해서 발급), VUS (기본 200), DURATION (기본 7m)
import http from "k6/http";
import exec from "k6/execution";

const BASE_URL = __ENV.BASE_URL;

export const options = {
  vus: Number(__ENV.VUS || 200),
  duration: __ENV.DURATION || "7m",
  // 응답 본문을 버려 k6 자체의 메모리 사용을 줄인다.
  discardResponseBodies: true,
};

http.setResponseCallback(http.expectedStatuses({ min: 200, max: 299 }, 409));

export function setup() {
  if (!BASE_URL) exec.test.abort("BASE_URL is required");
}

export default function () {
  http.post(
    `${BASE_URL}/api/events/1/issue`,
    JSON.stringify({ user_id: `s-${__VU}-${__ITER}` }),
    { headers: { "Content-Type": "application/json", "X-Admin-Token": __ENV.ADMIN_TOKEN || "" }, timeout: "60s" }
  );
}
