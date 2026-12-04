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

test("full TRAVEL browser journey: cookie auth, HITL WAITING_USER, P1.7 halal/no-lodging, reload, and Your Journeys reopen", async ({
  browser,
}) => {
  test.setTimeout(120000);
  const ownerId = crypto.randomUUID();
  const token = createSignedJwt(ownerId);
  const apiBase = process.env.NEXT_PUBLIC_API_BASE_URL || "http://127.0.0.1:8000";

  const ctx1 = await browser.newContext();
  await ctx1.addCookies([
    {
      name: "swena_session",
      value: token,
      domain: "localhost",
      path: "/",
      httpOnly: true,
      sameSite: "Lax",
    },
  ]);
  const page1 = await ctx1.newPage();

  // Scope LocalAcceptanceWorker to this test owner
  const scopeRes = await page1.request.post(`${apiBase}/api/v1/test/register-acceptance-scope`, {
    data: { owner_id: ownerId },
  });
  expect(scopeRes.ok()).toBeTruthy();

  let tripId = "";
  let jobId = "";
  let hitlResponsePosted = false;
  let hitlVersionAfter = 0;

  page1.on("response", async (res) => {
    const url = res.url();
    if (res.request().method() === "POST" && url.endsWith("/api/v1/trips") && res.status() === 201) {
      const body = await res.json();
      tripId = body.id;
      await page1.request.post(`${apiBase}/api/v1/test/register-acceptance-scope`, {
        data: { owner_id: ownerId, trip_id: tripId },
      });
    } else if (
      res.request().method() === "POST" &&
      url.includes("/api/v1/trips/") &&
      url.endsWith("/plans") &&
      res.status() === 202
    ) {
      jobId = (await res.json()).job_id;
    } else if (
      res.request().method() === "POST" &&
      url.includes("/api/v1/jobs/") &&
      url.endsWith("/responses") &&
      res.status() === 200
    ) {
      hitlResponsePosted = true;
      const body = await res.json();
      hitlVersionAfter = Number(body.current_version ?? body.trip_version ?? 0);
    }
  });

  // 1. Create and start trip through /dashboard UI omitting dates to force WAITING_USER
  await page1.goto("/dashboard");
  await page1.getByLabel("Hard Constraints").fill("must have halal dining, no lodging");
  await page1.getByRole("button", { name: "Start Durable Plan" }).click();

  await expect(page1.getByRole("button", { name: "Submit Answer" })).toBeVisible({
    timeout: 30000,
  });
  expect(tripId).toBeTruthy();
  expect(jobId).toBeTruthy();
  console.log(`E2E_IDS trip_id=${tripId} job_id=${jobId}`);

  // 2. Answer HITL through the UI and reload mid-plan
  await page1.getByLabel("Question start date").fill("2026-12-10");
  await page1.getByLabel("Question end date").fill("2026-12-12");
  await page1.getByRole("button", { name: "Submit Answer" }).click();

  await expect.poll(() => hitlResponsePosted, { timeout: 15000 }).toBe(true);
  const tripAfterHitlRes = await page1.request.get(`${apiBase}/api/v1/trips/${tripId}`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  expect(tripAfterHitlRes.ok()).toBeTruthy();
  const tripAfterHitl = await tripAfterHitlRes.json();
  expect(Number(tripAfterHitl.current_version ?? tripAfterHitl.version ?? 0)).toBeGreaterThanOrEqual(2);

  await page1.reload();
  await expect(
    page1
      .getByRole("button", { name: /Start Durable Plan|Retry Plan Start/i })
      .or(page1.getByText(/Job Progress|Live Timeline|Published Stop Schedule/i))
      .first(),
  ).toBeVisible({ timeout: 15000 });
  await ctx1.close();

  // 3. Reopen the same job from Your Journeys in a fresh authenticated context
  const ctx2 = await browser.newContext();
  await ctx2.addCookies([
    {
      name: "swena_session",
      value: token,
      domain: "localhost",
      path: "/",
      httpOnly: true,
      sameSite: "Lax",
    },
  ]);
  const page2 = await ctx2.newPage();

  let postTripsCount = 0;
  let postPlansCount = 0;
  page2.on("request", (req) => {
    if (req.method() === "POST" && req.url().endsWith("/api/v1/trips")) postTripsCount += 1;
    if (req.method() === "POST" && req.url().includes("/api/v1/trips/") && req.url().endsWith("/plans")) {
      postPlansCount += 1;
    }
  });

  await page2.goto("/journeys");
  await expect(page2.getByText("Bengaluru → Mysuru")).toBeVisible({ timeout: 15000 });
  const resumeOrViewLink = page2
    .getByRole("link", { name: /Resume Planning|View Itinerary|Open/i })
    .first();
  await resumeOrViewLink.click();
  await expect(page2).toHaveURL(new RegExp(`trip_id=${tripId}`));
  expect(postTripsCount).toBe(0);
  expect(postPlansCount).toBe(0);

  // Wait for published itinerary to be visible in the browser
  await expect(page2.getByText(/Published Stop Schedule/i)).toBeVisible({ timeout: 60000 });

  // Wait for terminal job status (never CREATED)
  let finalJobStatus = "";
  for (let i = 0; i < 30; i++) {
    const jRes = await page2.request.get(`${apiBase}/api/v1/jobs/${jobId}`, {
      headers: { Authorization: `Bearer ${token}` },
    });
    if (jRes.ok()) {
      const jBody = await jRes.json();
      finalJobStatus = jBody.status;
      if (["SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED"].includes(finalJobStatus)) {
        break;
      }
    }
    await page2.waitForTimeout(500);
  }
  console.log(`E2E_FINAL_JOB_STATUS=${finalJobStatus}`);
  expect(["SUCCEEDED", "PARTIAL"]).toContain(finalJobStatus);

  // Verify nonempty timeline with expected lifecycle events and no duplicate IDs
  const eventsRes = await page2.request.get(`${apiBase}/api/v1/jobs/${jobId}/events`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  expect(eventsRes.ok()).toBeTruthy();
  const eventsBody = await eventsRes.json();
  const eventsList = eventsBody.events ?? [];
  expect(eventsList.length).toBeGreaterThan(0);
  const eventIds = eventsList.map((e: { id?: string; event_id?: string }) => e.id ?? e.event_id);
  expect(new Set(eventIds).size).toBe(eventIds.length);
  const eventTypes = eventsList.map((e: { event_type?: string }) => e.event_type);
  expect(eventTypes).toContain("TASKS_DISPATCHED");
  expect(eventTypes).toContain("PROPOSAL_PUBLISHED");
  expect(eventTypes).toContain("EXECUTION_SUCCEEDED");

  // Verify published itinerary & P1.7 constraints (food_research present, lodging excluded, no fabricated halal claims)
  const itinRes = await page2.request.get(`${apiBase}/api/v1/trips/${tripId}/itinerary`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  expect(itinRes.ok()).toBeTruthy();
  const itin = await itinRes.json();
  expect(itin.trip_id).toBe(tripId);
  expect(itin.food_research).toBeTruthy();
  expect(itin.accommodation_research === null || (itin.accommodation_research?.lodging_candidates ?? []).length === 0).toBe(true);
  const itinText = JSON.stringify(itin).toLowerCase();
  expect(itinText).not.toContain("certified halal");

  await ctx2.close();
});
