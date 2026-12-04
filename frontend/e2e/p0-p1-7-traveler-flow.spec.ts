import { test, expect } from "@playwright/test";
import crypto from "crypto";

const TRUSTED_PRIVATE_KEY_PEM = `-----BEGIN PRIVATE KEY-----
MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQCRP/nc1wJf/Oe5
pG9HOS4tZglmk09/RcQyV++g3mpPOBT7RZWm76fVZc0aYbX0kDZexEUdEfZXAdh/
8IF2/+cG5OyX+zbL1gG/RZ1Zqq19fFEKg556w3nyJu4Qi40t0CF1sQPx9FWSaVPn
qAoIXguNLZdS2UGGT4Z8FgOEYtqh/CpTPuYKR8rWaFhA5VcRxx3MSc+e4l0msi8z
qsS2CCLjNMoVYt/gvBJQx4uh+HkfbOhc+7EoJul8xF5cz97UhgsltgpAm2xbyYlD
gtGZfNqzQ4Gm+Y8Pml5iiqAHgLkNUPUotycVv8wtTAuXHUGhJ3f0hMayBJwQykG+
YVMPb3prAgMBAAECggEAFeGucZ+Ogwllm2jzPqaVl09E4UgV9NV8zhzDQ9fd6htH
xebguapm/VX9xRitQa+sETC+PLflBYyIohWIW3YHxtkb73Vv9ttBniANqWF2C258
Avp7GIF0UI+e061CUoGFWOaW8o9diNYHRuHgyQvp75XLszZ5kZNPbkgetYXy6+4I
Cn2R/VwM2SMX3LvtRZtvyIZEy04q8kWVytu3xdgUNQnQCQw1v2hh75jOAApM3D9U
Ym4ZIrr9b4gZ7AgaxpcG8xaS31IlyfO6kH1dXdgJ06NjCwKSdYVCst2XnRUra14G
3Vus2BLjaHAH/QUcardjuRJH4D4a+kWnR6Uj7J/+wQKBgQDIGNlXyz5Sh5g1LOjl
8oYAZ9umB7O8LPpyRkc3BEVsh/GwrEnVnh47mwWlDPHzpBrgs6dp2MODTGX5mBjw
MrSymiCP+VL0R9MsIrk1e+1rvW9tZ7AGiTfiw+wcV0k4B1c+DVbV4bG1YXt7SfdJ
1dQz9E6gKnzR1d1lMbSfXIKpywKBgQC51Gah2cGQBz/rE0P7DVhCcj/Ri7JKkVAE
5UKA0aGtVH55tzDFTFYv6EZBGvftANNSrl93INDk8ZsbuN08F0G1oOJb6wALsN+B
tWqH4pzLqnjrgIJo93GYD49IDzOTXgu0RUo4Xpypavu5lFj8SNP+Q9XFzK8yYN6P
Zu/EK4zd4QKBgDG5axlUGnKr23krZdzuvboQFRdXRqT2kG4hZMUZPJ9R0Q/UYKzD
FEQ/q9FuPBoNp9g7DNlS0pMoQxcZYukd0KWpg3oDvUeTKbkID/poh4GEm9IWODoH
k2m4wk3wqvNPb7Ct4+xWn7CxPtxObzNb/dXDWl6W8Fm8yb3B8l6/wICtAoGAWDwg
F02b+NVYZjgZmUT22WYCI28fUwS4Z/qrnxrql7B89TIkeCoM6mZxpUw22FQCA0pE
jf4I8gw+R+V5NqUcUC96C4cD2Ik9Nwt679aL+LCTBc9ZHJoRV9Bbii2doaWQDSKx
YR6baF4h9DYaIoA6GIsBIBBWR6dzRcfspMrA8kECgYEAufjsNLrRHfgbrvUMF9TF
Wgig2uwagACf9rSX+R04oXuJBzcOasVE1Hd6h2Ih1Z2LNLJkLavSzoxOfo10aQza
vkbajtq+hixZE/S4Obo8Y7J551bNKF6OtjZScu3J31TXn4uqqYp6vKKFQrdXeZoY
xngKSkdDnuegVgbS0x9xzL8=
-----END PRIVATE KEY-----`;

function createSignedJwt(sub: string, expOffsetSeconds = 7200): string {
  const header = Buffer.from(JSON.stringify({ alg: "RS256", typ: "JWT" })).toString("base64url");
  const now = Math.floor(Date.now() / 1000);
  const payload = Buffer.from(
    JSON.stringify({
      sub,
      email: "traveler@swena.internal",
      name: "P0 P1.7 Verifier",
      iss: "https://oauth21.vercel.app",
      aud: "swena_travel_agent_client",
      exp: now + expOffsetSeconds,
      iat: now,
    }),
  ).toString("base64url");

  const signer = crypto.createSign("RSA-SHA256");
  signer.update(`${header}.${payload}`);
  signer.end();
  const signature = signer.sign(TRUSTED_PRIVATE_KEY_PEM).toString("base64url");
  return `${header}.${payload}.${signature}`;
}

test("fresh browser flow: halal dining required, lodging excluded, HITL, reload, and reopen from Your Journeys", async ({
  browser,
}) => {
  const ownerId = crypto.randomUUID();
  const token = createSignedJwt(ownerId);
  const apiBase = "http://127.0.0.1:8000";

  const ctx = await browser.newContext();
  await ctx.addInitScript((jwtToken) => {
    window.localStorage.setItem("swena_auth_token", jwtToken);
  }, token);
  const page = await ctx.newPage();

  // 1. Create trip with required halal dining and excluded lodging
  const createRes = await page.request.post(`${apiBase}/api/v1/trips`, {
    headers: { Authorization: `Bearer ${token}` },
    data: {
      brief: {
        origin_name: "Kolkata",
        origin_lat: 22.5726,
        origin_lng: 88.3639,
        destinations: [
          { name: "Darjeeling", latitude: 27.041, longitude: 88.2663, stay_days: 2 },
        ],
        start_date: "2026-12-10",
        end_date: "2026-12-12",
        adults: 2,
        traveler_preferences: ["hidden gems"],
        hard_constraints: ["must have halal dining", "no lodging"],
      },
    },
  });
  expect(createRes.ok()).toBeTruthy();
  const createdTrip = await createRes.json();
  const tripId: string = createdTrip.id ?? createdTrip.trip_id;
  expect(tripId).toBeTruthy();

  // 2. Start durable plan via real API (no response interception)
  const planRes = await page.request.post(`${apiBase}/api/v1/trips/${tripId}/plans`, {
    headers: {
      Authorization: `Bearer ${token}`,
      "Idempotency-Key": crypto.randomUUID(),
    },
    data: { workflow: "TRAVEL" },
  });
  expect(planRes.ok()).toBeTruthy();
  const planBody = await planRes.json();
  const jobId: string = planBody.job_id;
  expect(jobId).toBeTruthy();
  console.log(`E2E_IDS trip_id=${tripId} job_id=${jobId}`);

  // 3. Open dashboard on the active job and reload mid-plan
  await page.goto(`/dashboard?trip_id=${tripId}&job_id=${jobId}`);
  await page.waitForTimeout(1000);
  await page.reload();
  expect(page.url()).toContain(`job_id=${jobId}`);

  // Answer HITL if prompted
  const submitAnswerBtn = page.getByRole("button", { name: "Submit Answer" });
  if (await submitAnswerBtn.isVisible({ timeout: 5000 }).catch(() => false)) {
    const input = page.locator("input[type='text'], textarea").first();
    if (await input.isVisible().catch(() => false)) {
      await input.fill("Moderate budget, no extra stops");
    }
    await submitAnswerBtn.click();
  }

  // 4. Poll real job API until terminal (SUCCEEDED/FAILED/PARTIAL/WAITING_USER)
  let finalJobStatus = "";
  for (let i = 0; i < 40; i++) {
    const jRes = await page.request.get(`${apiBase}/api/v1/jobs/${jobId}`, {
      headers: { Authorization: `Bearer ${token}` },
    });
    if (jRes.ok()) {
      const jBody = await jRes.json();
      finalJobStatus = jBody.status;
      if (["SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED"].includes(finalJobStatus)) {
        break;
      }
      if (finalJobStatus === "WAITING_USER") {
        // Answer via API if HITL appeared after reload
        const qId = jBody.pending_questions?.[0]?.question_id;
        if (qId) {
          await page.request.post(`${apiBase}/api/v1/trips/${tripId}/answers`, {
            headers: { Authorization: `Bearer ${token}` },
            data: { question_id: qId, answer: "Confirmed" },
          });
        }
      }
    }
    await page.waitForTimeout(1000);
  }
  console.log(`E2E_FINAL_JOB_STATUS=${finalJobStatus}`);
  expect(["SUCCEEDED", "PARTIAL"]).toContain(finalJobStatus);

  // 5. Reopen published itinerary from Your Journeys
  await page.goto("/journeys");
  await expect(page.getByText(/Darjeeling/i).first()).toBeVisible({ timeout: 15000 });

  // Verify itinerary via real API: lodging excluded & no fabricated halal certification
  const itinRes = await page.request.get(`${apiBase}/api/v1/trips/${tripId}/itinerary`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  expect(itinRes.ok()).toBeTruthy();
  const itin = await itinRes.json();
  expect(itin.accommodation_research?.lodging_candidates ?? []).toHaveLength(0);
  const itinText = JSON.stringify(itin).toLowerCase();
  expect(itinText).not.toContain("certified halal");

  await ctx.close();
});
