import { expect, it } from "vitest";

import manifest from "../../package.json";
import lockfile from "../../package-lock.json";

it("bindet React Router ab der Sicherheitskorrektur 7.18.5", () => {
  const versions = [
    manifest.dependencies["react-router-dom"].replace(/^[~^]/, ""),
    lockfile.packages[""].dependencies["react-router-dom"].replace(/^[~^]/, ""),
    ...Object.entries(lockfile.packages)
      .filter(([path]) => /(^|\/)node_modules\/react-router(-dom)?$/.test(path))
      .map(([, pkg]) => pkg.version),
  ];

  for (const version of versions) {
    expect(version).toMatch(/^\d+\.\d+\.\d+$/);
    const [major, minor, patch] = version.split(".").map(Number);
    expect(major).toBe(7);
    expect(minor > 18 || (minor === 18 && patch >= 5), version).toBe(true);
  }
});
