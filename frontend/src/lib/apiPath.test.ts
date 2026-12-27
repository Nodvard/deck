import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { useAuthStore } from "../state/auth";
import { api, ApiError } from "./api";

const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => new Response("{}"));

beforeEach(() => {
  fetchMock.mockClear();
  vi.stubGlobal("fetch", fetchMock);
  useAuthStore.setState({ accessToken: "tok", user: null, status: "authenticated", mfaToken: null });
});

afterEach(() => vi.unstubAllGlobals());

describe.each(["get", "post"] as const)("api.%s", (method) => {
  it.each([
    ["..", "/hosts/../x"],
    ["%2e%2E", "/hosts/%2e%2E/x"],
    [".%2e", "/hosts/.%2e/x"],
    [".", "/hosts/./x"],
    ["%2E", "/hosts/%2E/x"],
    [".. am Ende", "/hosts/.."],
    [".. vor der Abfrage", "/hosts/..?a=1"],
    ["Rückwärtsschrägstrich", "/hosts/..\\x"],
    ["Rückwärtsschrägstrich im Abschnitt", "/hosts/h1\\x"],
    ["Tabulator", "/hosts/.\t./x"],
    ["Zeilenumbruch", "/hosts/.\n./x"],
    ["Wagenrücklauf", "/hosts/.\r./x"],
    ["Steuerzeichen am Ende", "/hosts/..\u0001"],
    ["Leerzeichen am Ende", "/hosts/.. "],
    ["Raute", "/hosts/h1#x"],
  ])("lehnt %s ab", async (_name, path) => {
    const error = await api[method](path).then(() => null, (err: unknown) => err);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).status).toBe(400);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it.each([
    "/files/ssh-sftp%3Ah1/list?path=%2Fa",
    "/files/ssh-sftp%3Ah1/list?path=../a/../b",
    "/files/quelle/list?path=a ",
    "/ext/synology/widgets/status/nas.keller",
    "/ext/synology/widgets/status/..nas",
    "/ext/documents/tags/Küche",
    "/ext/documents/tags/a b/x",
  ])("schickt %s unverändert ab", async (path) => {
    await api[method](path);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toBe(`/api/v1${path}`);
  });
});
