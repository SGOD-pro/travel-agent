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

test.describe("Your Journeys & Cross-Device Trip Resume", () => {
  test("fresh browser context resumes WAITING_USER job from Your Journeys without creating a new execution, and blocks cross-owner access", async ({
    browser,
  }) => {
    const ownerA = crypto.randomUUID();
    const ownerB = crypto.randomUUID();
    const tokenA = createSignedJwt(ownerA, 7200);
    const tokenB = createSignedJwt(ownerB, 7200);

    let tripId = "";
    let jobId = "";

    // 1. Device 1: Owner A creates a draft without dates and pauses at WAITING_USER
    const ctx1 = await browser.newContext();
    await ctx1.addCookies([
      {
        name: "swena_session",
        value: tokenA,
        domain: "localhost",
        path: "/",
        httpOnly: true,
        sameSite: "Lax",
      },
    ]);
    const page1 = await ctx1.newPage();
    const apiBase = process.env.NEXT_PUBLIC_API_BASE_URL || "http://127.0.0.1:8000";
    await page1.request.post(`${apiBase}/api/v1/test/register-acceptance-scope`, {
      data: { owner_id: ownerA },
    });
    page1.on("response", async (res) => {
      const url = res.url();
      if (res.request().method() === "POST" && url.endsWith("/api/v1/trips") && res.status() === 201) {
        tripId = (await res.json()).id;
        await page1.request.post(`${apiBase}/api/v1/test/register-acceptance-scope`, {
          data: { owner_id: ownerA, trip_id: tripId },
        });
      } else if (
        res.request().method() === "POST" &&
        url.includes("/api/v1/trips/") &&
        url.endsWith("/plans") &&
        res.status() === 202
      ) {
        jobId = (await res.json()).job_id;
      }
    });

    await page1.goto("/dashboard");
    await page1.getByRole("button", { name: "Start Durable Plan" }).click();
    await expect(page1.getByRole("button", { name: "Submit Answer" })).toBeVisible({
      timeout: 30000,
    });
    expect(tripId).toBeTruthy();
    expect(jobId).toBeTruthy();
    await ctx1.close();

    // 2. Device 2 (fresh browser context with empty sessionStorage): Owner A opens /journeys and resumes
    const ctx2 = await browser.newContext();
    await ctx2.addCookies([
      {
        name: "swena_session",
        value: tokenA,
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
    await expect(page2.getByText("WAITING_USER")).toBeVisible();
    await page2.getByRole("link", { name: /Resume Planning/i }).first().click();

    await expect(page2).toHaveURL(new RegExp(`/dashboard\\?trip_id=${tripId}&job_id=${jobId}`));
    await expect(page2.getByRole("button", { name: "Submit Answer" })).toBeVisible({
      timeout: 15000,
    });
    // Opening a trip from Your Journeys must never create another trip or execution
    expect(postTripsCount).toBe(0);
    expect(postPlansCount).toBe(0);

    // Continue the same job to its published result
    await page2.getByLabel("Question start date").fill("2026-12-10");
    await page2.getByLabel("Question end date").fill("2026-12-12");
    await page2.getByRole("button", { name: "Submit Answer" }).click();
    await expect(page2.getByText("Published Stop Schedule")).toBeVisible({ timeout: 60000 });
    await ctx2.close();

    // 3. Different owner (Owner B) cannot list or open Owner A's trip
    const ctx3 = await browser.newContext();
    await ctx3.addCookies([
      {
        name: "swena_session",
        value: tokenB,
        domain: "localhost",
        path: "/",
        httpOnly: true,
        sameSite: "Lax",
      },
    ]);
    const page3 = await ctx3.newPage();
    await page3.goto("/journeys");
    await expect(page3.getByText("No saved journeys yet")).toBeVisible({ timeout: 15000 });
    await expect(page3.getByText(tripId.slice(0, 8))).toHaveCount(0);

    await page3.goto(`/dashboard?trip_id=${tripId}`);
    await expect(page3.getByText(/Access forbidden/i)).toBeVisible({ timeout: 15000 });
    await ctx3.close();

    console.log(`JOURNEYS_CROSS_DEVICE_IDS trip_id=${tripId} job_id=${jobId}`);
  });

  test("rejects mismatched trip/job deep link, shows recovery for superseded job, and labels multi-page Your Journeys filtering", async ({
    browser,
  }) => {
    const owner = crypto.randomUUID();
    const token = createSignedJwt(owner, 7200);
    const ctx = await browser.newContext();
    await ctx.addCookies([
      {
        name: "swena_session",
        value: token,
        domain: "localhost",
        path: "/",
        httpOnly: true,
        sameSite: "Lax",
      },
    ]);
    const page = await ctx.newPage();

    // 1. Create two real trips owned by the same user via API
    const apiBase = process.env.NEXT_PUBLIC_API_BASE_URL || "http://127.0.0.1:8000";
    const brief = {
      origin_name: "Bengaluru",
      origin_lat: 12.9716,
      origin_lng: 77.5946,
      destinations: [{ name: "Mysuru", latitude: 12.2958, longitude: 76.6394, stay_days: 2 }],
      start_date: "2026-12-10",
      end_date: "2026-12-12",
      timezone: "Asia/Kolkata",
      adults: 2,
    };
    const t1Res = await page.request.post(`${apiBase}/api/v1/trips`, {
      headers: { Authorization: `Bearer ${token}` },
      data: { brief },
    });
    expect(t1Res.status()).toBe(201);
    const trip1 = (await t1Res.json()).id as string;

    const t2Res = await page.request.post(`${apiBase}/api/v1/trips`, {
      headers: { Authorization: `Bearer ${token}` },
      data: { brief },
    });
    expect(t2Res.status()).toBe(201);
    const trip2 = (await t2Res.json()).id as string;

    const p2Res = await page.request.post(`${apiBase}/api/v1/trips/${trip2}/plans`, {
      headers: {
        Authorization: `Bearer ${token}`,
        "Idempotency-Key": `mismatch-${crypto.randomUUID()}`,
      },
      data: { workflow: "TRAVEL" },
    });
    expect(p2Res.status()).toBe(202);
    const job2 = (await p2Res.json()).job_id as string;

    // 2. Open ?trip_id=trip1&job_id=job2 -> rejected with zero new executions
    let postPlansCount = 0;
    page.on("request", (req) => {
      if (req.method() === "POST" && req.url().includes("/plans")) postPlansCount += 1;
    });

    await page.goto(`/dashboard?trip_id=${trip1}&job_id=${job2}`);
    await expect(
      page.getByText("This planning job does not belong to the selected trip."),
    ).toBeVisible({ timeout: 15000 });
    expect(postPlansCount).toBe(0);

    // 3. Superseded job deep link shows explicit recovery action without creating an execution
    const supersededJobId = "55555555-5555-4555-8555-555555555555";
    await page.route(`**/api/v1/jobs/${supersededJobId}**`, async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          job_id: supersededJobId,
          trip_id: trip1,
          status: "SUPERSEDED",
          is_expired: false,
          context_version: 1,
          result_available: false,
          retry_after_seconds: 0,
          timeline: [],
          next_cursor: "0",
        }),
      });
    });

    await page.goto(`/dashboard?trip_id=${trip1}&job_id=${supersededJobId}`);
    await expect(page.getByText("Job superseded")).toBeVisible({ timeout: 15000 });
    await expect(page.getByRole("button", { name: "Start New Plan" })).toBeVisible();
    await expect(page.getByRole("link", { name: "Back to Your Journeys" })).toBeVisible();
    expect(postPlansCount).toBe(0);

    // 4. Multi-page Your Journeys filtering (> 1 API page) labels loaded-page scope
    for (let i = 0; i < 9; i += 1) {
      const r = await page.request.post(`${apiBase}/api/v1/trips`, {
        headers: { Authorization: `Bearer ${token}` },
        data: { brief },
      });
      expect(r.status()).toBe(201);
    }

    await page.goto("/journeys");
    await expect(page.getByText(/Showing 1–10 of 11/)).toBeVisible({ timeout: 15000 });
    await page.getByLabel("Search journeys").fill("ZzzNoMatchOnPage");
    await expect(page.getByText(/Filtering loaded page \(10 of 11 journeys\)/)).toBeVisible();
    await expect(page.getByText("No matching journeys on this page")).toBeVisible();
    await expect(page.getByText("No saved journeys yet")).toHaveCount(0);

    await ctx.close();
  });
});
