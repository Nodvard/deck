import { describe, expect, it } from "vitest";

import { formatDockerBytes } from "./format";

describe("Docker-Plattengrößen", () => {
  it.each([
    [47_190_000, "47.19 MB"],
    [999_949, "999.9 KB"],
    [999_950, "1 MB"],
    [999_999, "1 MB"],
    [999_999_999, "1 GB"],
    [0, "0 B"],
    [null, "?"],
    [undefined, "?"],
  ])("formatiert %s Byte als %s", (bytes, expected) => {
    expect(formatDockerBytes(bytes)).toBe(expected);
  });
});
