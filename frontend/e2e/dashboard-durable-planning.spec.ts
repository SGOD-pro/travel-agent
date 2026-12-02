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

function createSignedJwt(sub: string, expOffsetSeconds: number = 7200): string {
  const header = Buffer.from(JSON.stringify({ alg: "RS256", typ: "JWT" })).toString("base64url");
  const now = Math.floor(Date.now() / 1000);
  const payload = Buffer.from(
    JSON.stringify({
      sub,
      email: "traveler@swena.internal",
      name: "Karnataka Explorer",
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

test.describe("Dashboard Authenticated Durable Planning Acceptance", () => {
  test("authenticated create -> durable start -> traveler question -> answer -> reconnect -> published itinerary with local Valhalla", async ({
    page,
    context,
  }) => {
    const userId = crypto.randomUUID();
    const token = createSignedJwt(userId, 7200);
    await context.addCookies([
      {
        name: "swena_session",
        value: token,
        domain: "localhost",
        path: "/",
        httpOnly: true,
        sameSite: "Lax",
      },
    ]);

    let tripId = "";
    let jobId = "";
    let routeId: string | null = null;

    page.on("response", async (res) => {
      const url = res.url();
      if (res.request().method() === "POST" && url.endsWith("/api/v1/trips") && res.status() === 201) {
        const body = await res.json();
        tripId = body.id;
      } else if (
        res.request().method() === "POST" &&
        url.includes("/api/v1/trips/") &&
        url.endsWith("/plans") &&
        res.status() === 202
      ) {
        const body = await res.json();
        jobId = body.job_id;
      } else if (url.includes("/api/v1/trips/") && url.endsWith("/itinerary") && res.status() === 200) {
        const body = await res.json();
        routeId = body.route_id ?? null;
      }
    });

    await page.goto("/dashboard");
    await expect(page.getByRole("button", { name: "Start Durable Plan" })).toBeEnabled({
      timeout: 10000,
    });

    // Leave dates empty so TripBriefDraft triggers a real WAITING_USER DATE_RANGE question
    await page.getByRole("button", { name: "Start Durable Plan" }).click();

    await expect(page.getByText("Planning Progress")).toBeVisible({ timeout: 15000 });
    await expect(page.getByRole("button", { name: "Submit Answer" })).toBeVisible({
      timeout: 30000,
    });

    await page.getByLabel("Question start date").fill("2026-12-10");
    await page.getByLabel("Question end date").fill("2026-12-12");
    const [answerRes] = await Promise.all([
      page.waitForResponse(
        (r) => r.request().method() === "POST" && r.url().includes("/responses"),
        { timeout: 15000 },
      ),
      page.getByRole("button", { name: "Submit Answer" }).click(),
    ]);
    expect(answerRes.status()).toBe(200);

    // Reload to prove reconnect from last applied cursor without starting a new job
    await page.reload();

    await expect(page.getByText("Published Stop Schedule")).toBeVisible({ timeout: 60000 });
    await page.getByRole("button", { name: "Corridor Map" }).click();
    await expect(page.getByText("Authoritative Route Map")).toBeVisible();

    expect(tripId).toBeTruthy();
    expect(jobId).toBeTruthy();
    console.log(`ROUTED_ACCEPTANCE_IDS trip_id=${tripId} job_id=${jobId} route_id=${routeId}`);
  });

  test("real partial itinerary without route geometry from FastAPI + worker + graph (no interception)", async ({
    page,
    context,
  }) => {
    const userId = crypto.randomUUID();
    const token = createSignedJwt(userId, 7200);
    await context.addCookies([
      {
        name: "swena_session",
        value: token,
        domain: "localhost",
        path: "/",
        httpOnly: true,
        sameSite: "Lax",
      },
    ]);

    let tripId = "";
    let jobId = "";
    let routeId: string | null = "not-checked";

    page.on("response", async (res) => {
      const url = res.url();
      if (res.request().method() === "POST" && url.endsWith("/api/v1/trips") && res.status() === 201) {
        const body = await res.json();
        tripId = body.id;
      } else if (
        res.request().method() === "POST" &&
        url.includes("/api/v1/trips/") &&
        url.endsWith("/plans") &&
        res.status() === 202
      ) {
        const body = await res.json();
        jobId = body.job_id;
      } else if (url.includes("/api/v1/trips/") && url.endsWith("/itinerary") && res.status() === 200) {
        const body = await res.json();
        routeId = body.route_id ?? null;
      }
    });

    await page.goto("/dashboard");
    await expect(page.getByRole("button", { name: "Start Durable Plan" })).toBeEnabled({
      timeout: 10000,
    });

    // Trigger isolated deterministic routing provider failure in real worker
    await page.getByLabel("Origin Hub").fill("OutageOrigin");
    await page.getByLabel("Departure date").fill("2026-12-10");
    await page.getByLabel("Return date").fill("2026-12-12");
    await page.getByRole("button", { name: "Start Durable Plan" }).click();

    await expect(page.getByText(/Partial or Unrouted Result/i)).toBeVisible({ timeout: 60000 });
    await expect(page.getByText("Published Stop Schedule")).toBeVisible();
    await page.getByRole("button", { name: "Itemized Budget" }).click();
    await expect(page.getByText("Itemized Budget").nth(1)).toBeVisible();
    await page.getByRole("button", { name: "Corridor Map" }).click();
    await expect(page.getByText(/No road geometry is available/i)).toBeVisible();

    expect(tripId).toBeTruthy();
    expect(jobId).toBeTruthy();
    expect(routeId).toBeNull();
    console.log(`PARTIAL_ACCEPTANCE_IDS trip_id=${tripId} job_id=${jobId} route_id=${routeId}`);
  });

  test("renders DATE_RANGE, CHOICE, and TEXT questions and refreshes on 409 stale answer", async ({
    page,
    context,
  }) => {
    const userId = crypto.randomUUID();
    const token = createSignedJwt(userId, 7200);
    await context.addCookies([
      {
        name: "swena_session",
        value: token,
        domain: "localhost",
        path: "/",
        httpOnly: true,
        sameSite: "Lax",
      },
    ]);

    const tripId = "33333333-3333-4333-8333-333333333333";
    const jobId = "44444444-4444-4444-8444-444444444444";
    let step = 0;
    const submittedPayloads: Array<Record<string, unknown>> = [];

    await page.route("**/api/v1/trips", async (route) => {
      if (route.request().method() === "POST") {
        await route.fulfill({
          status: 201,
          contentType: "application/json",
          body: JSON.stringify({ id: tripId, owner_id: userId, current_version: 1, state: "draft" }),
        });
      } else {
        await route.continue();
      }
    });
    await page.route(`**/api/v1/trips/${tripId}/plans`, async (route) => {
      await route.fulfill({
        status: 202,
        contentType: "application/json",
        body: JSON.stringify({ job_id: jobId, status: "QUEUED", status_url: `/api/v1/jobs/${jobId}` }),
      });
    });
    await page.route(`**/api/v1/jobs/${jobId}**`, async (route) => {
      const url = route.request().url();
      if (url.includes("/responses") && route.request().method() === "POST") {
        const body = route.request().postDataJSON() as Record<string, unknown>;
        submittedPayloads.push(body);
        if (step === 0) {
          step = 1;
          await route.fulfill({
            status: 409,
            contentType: "application/json",
            body: JSON.stringify({ detail: "Stale context_version" }),
          });
          return;
        }
        step += 1;
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({
            question_id: body.question_id,
            execution_id: jobId,
            status: "ANSWERED",
            new_context_version: step,
          }),
        });
        return;
      }

      const questionsByStep: Record<number, unknown[]> = {
        0: [
          {
            question_id: "q-date-1",
            question_type: "DATE_RANGE",
            prompt: "Confirm travel dates",
            context_version: 1,
            validation_rules: { type: "date_range" },
          },
        ],
        1: [
          {
            question_id: "q-date-1",
            question_type: "DATE_RANGE",
            prompt: "Confirm travel dates (refreshed)",
            context_version: 2,
            validation_rules: { type: "date_range" },
          },
        ],
        2: [
          {
            question_id: "q-choice-1",
            question_type: "CHOICE",
            prompt: "Choose pacing",
            context_version: 2,
            validation_rules: { choices: ["RELAXED", "BALANCED"] },
          },
        ],
        3: [
          {
            question_id: "q-text-1",
            question_type: "TEXT",
            prompt: "Any dietary note?",
            context_version: 3,
            validation_rules: {},
          },
        ],
      };

      const isDone = step >= 4;
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          job_id: jobId,
          status: isDone ? "CANCELLED" : "WAITING_USER",
          context_version: Math.max(1, step),
          pending_questions: isDone ? [] : questionsByStep[step],
          result_available: false,
          retry_after_seconds: 5,
          timeline: [],
          next_cursor: "0",
        }),
      });
    });

    await page.goto("/dashboard");
    await page.getByRole("button", { name: "Start Durable Plan" }).click();

    // 1. Stale DATE_RANGE triggers 409 and refreshes to context_version 2 on same job
    await expect(page.getByText("Confirm travel dates")).toBeVisible();
    await page.getByLabel("Question start date").fill("2026-12-10");
    await page.getByLabel("Question end date").fill("2026-12-12");
    await page.getByRole("button", { name: "Submit Answer" }).click();
    await expect(page.getByText("Confirm travel dates (refreshed)")).toBeVisible();
    await expect(page.getByText("Context version v2")).toBeVisible();

    // 2. Resubmit DATE_RANGE with refreshed context_version 2
    await page.getByRole("button", { name: "Submit Answer" }).click();

    // 3. CHOICE question submits { selected }
    await expect(page.getByText("Choose pacing")).toBeVisible();
    await page.getByRole("button", { name: "BALANCED" }).click();
    await page.getByRole("button", { name: "Submit Answer" }).click();

    // 4. TEXT question submits { text }
    await expect(page.getByText("Any dietary note?")).toBeVisible();
    await page.getByLabel("Question answer").fill("Vegetarian");
    await page.getByRole("button", { name: "Submit Answer" }).click();

    await expect(page.getByText("Job cancelled")).toBeVisible();
    expect(submittedPayloads[0]).toEqual({
      question_id: "q-date-1",
      expected_context_version: 1,
      answer: { start_date: "2026-12-10", end_date: "2026-12-12" },
    });
    expect(submittedPayloads[1]).toEqual({
      question_id: "q-date-1",
      expected_context_version: 2,
      answer: { start_date: "2026-12-10", end_date: "2026-12-12" },
    });
    expect(submittedPayloads[2]).toEqual({
      question_id: "q-choice-1",
      expected_context_version: 2,
      answer: { selected: "BALANCED" },
    });
    expect(submittedPayloads[3]).toEqual({
      question_id: "q-text-1",
      expected_context_version: 3,
      answer: { text: "Vegetarian" },
    });
  });

  test("session expiry while active -> reauthenticate as same owner resumes same job/cursor -> account switch clears state", async ({
    page,
    context,
  }) => {
    const userA = crypto.randomUUID();
    const userB = crypto.randomUUID();
    const tokenA = createSignedJwt(userA, 7200);
    const expiredA = createSignedJwt(userA, -300);
    const tokenB = createSignedJwt(userB, 7200);

    await context.addCookies([
      {
        name: "swena_session",
        value: tokenA,
        domain: "localhost",
        path: "/",
        httpOnly: true,
        sameSite: "Lax",
      },
    ]);

    let tripCreateCount = 0;
    let planStartCount = 0;
    let capturedTripId = "";
    let capturedJobId = "";

    page.on("response", async (res) => {
      const url = res.url();
      if (res.request().method() === "POST" && url.endsWith("/api/v1/trips") && res.status() === 201) {
        tripCreateCount += 1;
        capturedTripId = (await res.json()).id;
      } else if (
        res.request().method() === "POST" &&
        url.includes("/api/v1/trips/") &&
        url.endsWith("/plans") &&
        res.status() === 202
      ) {
        planStartCount += 1;
        capturedJobId = (await res.json()).job_id;
      }
    });

    await page.goto("/dashboard");
    await page.getByRole("button", { name: "Start Durable Plan" }).click();
    await expect(page.getByText(/Stage: WAITING_USER · Applied cursor: #3/)).toBeVisible({
      timeout: 30000,
    });

    // 1. Session expires while job is active
    await context.addCookies([
      {
        name: "swena_session",
        value: expiredA,
        domain: "localhost",
        path: "/",
        httpOnly: true,
        sameSite: "Lax",
      },
    ]);
    await page.reload();
    await expect(page.getByText("Authentication Required")).toBeVisible({ timeout: 10000 });
    await expect(page.getByRole("button", { name: "Sign In", exact: true })).toBeVisible();

    // 2. Reauthenticate as same owner (userA) -> resumes same job and cursor without duplicate events or second plan
    await context.addCookies([
      {
        name: "swena_session",
        value: tokenA,
        domain: "localhost",
        path: "/",
        httpOnly: true,
        sameSite: "Lax",
      },
    ]);
    await page.reload();
    await expect(page.getByText(capturedTripId.slice(0, 8))).toBeVisible({
      timeout: 15000,
    });
    await expect(page.getByText(capturedJobId.slice(0, 8))).toBeVisible();
    await expect(page.getByText(/Stage: WAITING_USER · Applied cursor: #3/)).toBeVisible();
    await expect(page.getByText("#1")).toHaveCount(1);
    expect(tripCreateCount).toBe(1);
    expect(planStartCount).toBe(1);

    // 3. Switch account to userB -> clears userA's visible trip and progress
    await context.addCookies([
      {
        name: "swena_session",
        value: tokenB,
        domain: "localhost",
        path: "/",
        httpOnly: true,
        sameSite: "Lax",
      },
    ]);
    await page.reload();
    await expect(page.getByText("Ready for Durable Planning")).toBeVisible({ timeout: 10000 });
    await expect(page.getByText(capturedTripId.slice(0, 8))).toHaveCount(0);
    await expect(page.getByText(capturedJobId.slice(0, 8))).toHaveCount(0);
  });
});
