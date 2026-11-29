import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { loginNotice } from "./messages";

const refused = (code: string) =>
  new Response(JSON.stringify({ error: { code, message: "No." } }), { status: 401 });

describe("where the browser goes when its session ends", () => {
  const fetchMock = vi.fn();
  const assign = vi.fn();
  // The client remembers that it is already leaving, so each test loads its own copy.
  const load = async () => {
    vi.resetModules();
    return (await import("./client")).api;
  };

  beforeEach(() => {
    fetchMock.mockReset();
    assign.mockReset();
    vi.stubGlobal("fetch", fetchMock);
    vi.stubGlobal("window", { location: { pathname: "/home", search: "", assign } });
  });
  afterEach(() => vi.unstubAllGlobals());

  it("goes to sign-in saying it was signed out", async () => {
    const api = await load();
    fetchMock.mockResolvedValue(refused("session_revoked"));

    await expect(api("auth/me")).rejects.toMatchObject({ code: "session_revoked" });

    expect(assign).toHaveBeenCalledWith("/login?reason=signed_out&next=%2Fhome");
  });

  it("keeps that note when a later request fails only because the cookies are gone", async () => {
    const api = await load();
    fetchMock.mockResolvedValueOnce(refused("session_revoked")).mockResolvedValueOnce(refused("unauthorized"));

    await expect(api("auth/me")).rejects.toThrow();
    await expect(api("auth/me/roles")).rejects.toThrow();

    expect(assign.mock.calls).toEqual([["/login?reason=signed_out&next=%2Fhome"]]);
  });

  it("calls any other 401 an expired session", async () => {
    const api = await load();
    fetchMock.mockResolvedValue(refused("unauthorized"));

    await expect(api("auth/me")).rejects.toThrow();

    expect(assign).toHaveBeenCalledWith("/login?reason=expired&next=%2Fhome");
  });

  it("shows a short note on the sign-in page for each reason", () => {
    expect(loginNotice("signed_out")).toBe("You’ve been signed out. Please log in again.");
    expect(loginNotice("expired")).toBe("Your session expired. Please log in again.");
    expect(loginNotice(null)).toBeNull();
    expect(loginNotice("anything-else")).toBeNull();
  });
});
