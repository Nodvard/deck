import { expect, it } from "vitest";

import manifest from "../../package.json";
import lockfile from "../../package-lock.json";

it("bindet React Router ab der Sicherheitskorrektur 7.18.5", () => {
  const packages = Object.entries(lockfile.packages)
    .filter(([path]) => /(^|\/)node_modules\/react-router(-dom)?$/.test(path));
  for (const name of ["react-router", "react-router-dom"]) {
    expect(packages.some(([path]) => path.endsWith(`/${name}`)), name).toBe(true);
  }

  const versions = [
    manifest.dependencies["react-router-dom"].replace(/^[~^]/, ""),
    lockfile.packages[""].dependencies["react-router-dom"].replace(/^[~^]/, ""),
    ...packages.map(([, pkg]) => pkg.version),
  ];

  for (const version of versions) {
    expect(version).toMatch(/^\d+\.\d+\.\d+$/);
    const [major, minor, patch] = version.split(".").map(Number);
    expect(major).toBe(7);
    expect(minor > 18 || (minor === 18 && patch >= 5), version).toBe(true);
  }
});
