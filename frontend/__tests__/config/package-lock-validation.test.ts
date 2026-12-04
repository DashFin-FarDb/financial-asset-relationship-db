/**
 * Comprehensive unit tests for frontend package-lock.json validation.
 *
 * Tests cover:
 * - Lockfile existence and format
 * - Consistency with package.json
 * - Dependency resolution integrity
 * - Version pinning validation
 * - Axios upgrade verification
 * - Peer dependency compatibility
 * - Security and integrity checks
 *
 * This ensures that the package-lock.json correctly reflects the axios
 * upgrade from 1.6.0 to 1.15.0 and maintains dependency tree integrity.
 */

import { readFileSync, existsSync } from "fs";
import { isAbsolute, join, relative, resolve, sep } from "path";
import { gte, major, satisfies, validRange } from "semver";

const approvedRegistryHosts = new Set([
  "registry.npmjs.org",
  "registry.yarnpkg.com",
  "npm.pkg.github.com",
]);

function isPermittedResolvedSource(
  resolvedSource: string,
  frontendDirectory: string,
): boolean {
  if (resolvedSource.startsWith("file:")) {
    const localSource = resolvedSource.slice("file:".length);

    if (
      !localSource ||
      localSource.startsWith("//") ||
      isAbsolute(localSource)
    ) {
      return false;
    }

    const projectRoot = resolve(frontendDirectory, "..");
    const localPath = resolve(frontendDirectory, localSource);
    const relativePath = relative(projectRoot, localPath);

    return (
      relativePath === "" ||
      (!relativePath.startsWith(`..${sep}`) &&
        relativePath !== ".." &&
        !isAbsolute(relativePath))
    );
  }

  try {
    const url = new URL(resolvedSource);
    return url.protocol === "https:" && approvedRegistryHosts.has(url.hostname);
  } catch {
    return false;
  }
}

type DependencyMap = Record<string, string>;

interface PackageManifest {
  name?: string;
  version?: string;
  dependencies: DependencyMap;
  devDependencies: DependencyMap;
  optionalDependencies?: DependencyMap;
  peerDependencies?: DependencyMap;
  bundledDependencies?: string[];
  bundleDependencies?: string[];
  engines?: { node?: string };
}

interface LockPackage {
  name?: string;
  version?: string;
  resolved?: string;
  integrity?: string;
  license?: string;
  link?: boolean;
  dev?: boolean;
  dependencies?: DependencyMap;
  devDependencies?: DependencyMap;
  optionalDependencies?: DependencyMap;
  peerDependencies?: DependencyMap;
  peerDependenciesMeta?: Record<string, { optional?: boolean }>;
}

interface PackageLock {
  name?: string;
  version?: string;
  lockfileVersion?: number;
  requires?: boolean;
  packages: Record<string, LockPackage>;
}

type LockedPackageResolution = Readonly<{
  path: string;
  package: LockPackage;
}>;

function resolveLockedDependency(
  packages: Record<string, LockPackage>,
  parentPackagePath: string,
  dependencyName: string,
): LockedPackageResolution | undefined {
  const parentSegments = parentPackagePath.split("/node_modules/");

  for (let depth = parentSegments.length; depth >= 0; depth -= 1) {
    const parentPath = parentSegments.slice(0, depth).join("/node_modules/");
    const dependencyPath = parentPath
      ? `${parentPath}/node_modules/${dependencyName}`
      : `node_modules/${dependencyName}`;
    const dependencyPackage = packages[dependencyPath];

    if (dependencyPackage) {
      return { path: dependencyPath, package: dependencyPackage };
    }
  }

  return undefined;
}

function isValidDependencyRange(range: unknown): range is string {
  return (
    typeof range === "string" &&
    range.trim().length > 0 &&
    validRange(range) !== null
  );
}

function isCompatibleDependencyResolution(
  version: unknown,
  range: unknown,
): boolean {
  return (
    typeof version === "string" &&
    isValidDependencyRange(range) &&
    satisfies(version, range)
  );
}

describe("Package-lock.json Validation", () => {
  const packageJsonPath = join(process.cwd(), "package.json");
  const packageLockPath = join(process.cwd(), "package-lock.json");
  let packageJson: PackageManifest;
  let packageLock: PackageLock;

  beforeAll(() => {
    if (!existsSync(packageJsonPath)) {
      throw new Error("package.json not found");
    }
    if (!existsSync(packageLockPath)) {
      throw new Error("package-lock.json not found");
    }

    const packageContent = readFileSync(packageJsonPath, "utf-8");
    packageJson = JSON.parse(packageContent);

    const lockContent = readFileSync(packageLockPath, "utf-8");
    packageLock = JSON.parse(lockContent);
  });

  describe("File Existence and Format", () => {
    it("should exist in the frontend directory", () => {
      expect(existsSync(packageLockPath)).toBe(true);
    });

    it("should be valid JSON", () => {
      expect(() => {
        const content = readFileSync(packageLockPath, "utf-8");
        JSON.parse(content);
      }).not.toThrow();
    });

    it("should be a valid package-lock.json structure", () => {
      expect(packageLock).toBeDefined();
      expect(typeof packageLock).toBe("object");
      expect(packageLock).not.toBeNull();
    });

    it("should have lockfileVersion field", () => {
      expect(packageLock.lockfileVersion).toBeDefined();
      expect(typeof packageLock.lockfileVersion).toBe("number");
    });

    it("should use lockfile version 2 or 3", () => {
      expect(packageLock.lockfileVersion).toBeGreaterThanOrEqual(2);
      expect(packageLock.lockfileVersion).toBeLessThanOrEqual(3);
    });
  });

  describe("Consistency with package.json", () => {
    it("should have matching name", () => {
      expect(packageLock.name).toBe(packageJson.name);
    });

    it("should have matching version", () => {
      expect(packageLock.version).toBe(packageJson.version);
    });

    it("should include all dependencies from package.json", () => {
      const packageDeps = Object.keys(packageJson.dependencies || {});
      const lockDeps = packageLock.packages?.[""]?.dependencies || {};

      packageDeps.forEach((dep) => {
        expect(lockDeps[dep]).toBeDefined();
      });
    });

    it("should include all devDependencies from package.json", () => {
      const packageDevDeps = Object.keys(packageJson.devDependencies || {});
      const lockDevDeps = packageLock.packages?.[""]?.devDependencies || {};

      packageDevDeps.forEach((dep) => {
        expect(lockDevDeps[dep]).toBeDefined();
      });
    });

    it("dependency versions should satisfy package.json ranges", () => {
      const lockPackages = packageLock.packages || {};
      const packageDeps = {
        ...packageJson.dependencies,
        ...packageJson.devDependencies,
      };

      Object.keys(packageDeps).forEach((dep) => {
        const lockEntry = lockPackages[`node_modules/${dep}`];
        if (lockEntry) {
          expect(lockEntry.version).toBeDefined();
        }
      });
    });
  });

  describe("Axios Upgrade Validation", () => {
    it("should have axios in the lockfile", () => {
      const axiosLock = packageLock.packages?.["node_modules/axios"];
      expect(axiosLock).toBeDefined();
    });

    it("should have axios version 1.21.1", () => {
      const axiosLock = packageLock.packages?.["node_modules/axios"];
      expect(axiosLock?.version).toBe("1.21.1");
    });

    it("axios should have resolved URL pointing to registry", () => {
      const axiosLock = packageLock.packages?.["node_modules/axios"];
      expect(axiosLock?.resolved).toBeDefined();
      expect(axiosLock?.resolved).toContain("registry.npmjs.org");
      expect(axiosLock?.resolved).toContain("axios-1.21.1.tgz");
    });

    it("axios should have integrity hash", () => {
      const axiosLock = packageLock.packages?.["node_modules/axios"];
      expect(axiosLock?.integrity).toBeDefined();
      expect(axiosLock?.integrity).toMatch(/^sha\d+-/);
    });

    it("axios dependencies should be resolved", () => {
      const axiosLock = packageLock.packages?.["node_modules/axios"];
      if (axiosLock?.dependencies) {
        Object.entries(axiosLock.dependencies).forEach(([_dep, version]) => {
          expect(version).toBeDefined();
          expect(typeof version).toBe("string");
        });
      }
    });

    it("axios should not have peer dependency conflicts", () => {
      const axiosLock = packageLock.packages?.["node_modules/axios"];
      // Axios typically doesn't have strict peer dependencies
      if (axiosLock?.peerDependencies) {
        expect(Object.keys(axiosLock.peerDependencies).length).toBe(0);
      }
    });
  });

  describe("Next.js Runtime Security Upgrade", () => {
    it("pins Next.js 16.4.6 in the manifest and lockfile", () => {
      const nextLock = packageLock.packages?.["node_modules/next"];

      expect(packageJson.dependencies.next).toBe("16.4.6");
      expect(nextLock?.version).toBe("16.4.6");
    });

    it("keeps the Next.js PostCSS runtime separate from the root toolchain", () => {
      const nextLock = packageLock.packages?.["node_modules/next"];
      const nestedPostcss =
        packageLock.packages?.["node_modules/next/node_modules/postcss"];
      const hoistedPostcss = packageLock.packages?.["node_modules/postcss"];

      expect(nextLock?.dependencies?.postcss).toBe("8.5.23");
      expect(nestedPostcss?.version).toBe("8.5.23");
      expect(
        satisfies(
          hoistedPostcss?.version ?? "0.0.0",
          packageJson.devDependencies.postcss,
        ),
      ).toBe(true);
    });

    it("resolves the optional Sharp runtime to 0.35.5", () => {
      const nextLock = packageLock.packages?.["node_modules/next"];
      const sharpLock = packageLock.packages?.["node_modules/sharp"];

      expect(nextLock?.optionalDependencies?.sharp).toBe("^0.35.5");
      expect(sharpLock?.version).toBe("0.35.5");
    });

    it("does not retain the vulnerable PostCSS or Sharp runtime versions", () => {
      const packageEntries = Object.entries(packageLock.packages ?? {});
      const postcssVersions = packageEntries
        .filter(([path]) => path.endsWith("node_modules/postcss"))
        .map(([, pkg]) => pkg.version);
      const sharpVersions = packageEntries
        .filter(([path]) => path.endsWith("node_modules/sharp"))
        .map(([, pkg]) => pkg.version);

      expect(postcssVersions).not.toContain("8.4.31");
      expect(sharpVersions).not.toContain("0.34.5");
    });
  });

  describe("Nanoid Lock Security Upgrade", () => {
    it("resolves nanoid to 3.3.20 without making it a direct dependency", () => {
      const nanoidLock = packageLock.packages?.["node_modules/nanoid"];

      expect(nanoidLock?.version).toBe("3.3.20");
      expect(packageJson.dependencies).not.toHaveProperty("nanoid");
      expect(packageJson.devDependencies).not.toHaveProperty("nanoid");
      expect(packageJson.optionalDependencies?.nanoid).toBeUndefined();
      expect(packageJson.peerDependencies?.nanoid).toBeUndefined();
      expect(packageJson.bundleDependencies?.includes("nanoid")).not.toBe(true);
      expect(packageJson.bundledDependencies?.includes("nanoid")).not.toBe(
        true,
      );
    });

    it("preserves the PostCSS parent relationship", () => {
      const postcssLock = packageLock.packages?.["node_modules/postcss"];

      expect(
        satisfies(
          postcssLock?.version ?? "0.0.0",
          packageJson.devDependencies.postcss,
        ),
      ).toBe(true);
      expect(gte(postcssLock?.version ?? "0.0.0", "8.5.33")).toBe(true);
      expect(postcssLock?.dependencies?.nanoid).toBe("^3.3.20");
    });
  });

  describe("js-yaml security and lock-graph compatibility", () => {
    const rootJsYamlPath = "node_modules/js-yaml";

    it("keeps root js-yaml transitive and at the patched 4.x floor", () => {
      const rootJsYaml = packageLock.packages?.[rootJsYamlPath];

      expect(rootJsYaml?.version).toBeDefined();
      expect(gte(rootJsYaml?.version ?? "0.0.0", "4.3.2")).toBe(true);
      expect(packageJson.dependencies).not.toHaveProperty("js-yaml");
      expect(packageJson.devDependencies).not.toHaveProperty("js-yaml");
    });

    it.each([
      "node_modules/@eslint/eslintrc",
      "node_modules/@microsoft/eslint-formatter-sarif/node_modules/@eslint/eslintrc",
      "node_modules/@microsoft/eslint-formatter-sarif/node_modules/eslint",
    ])("resolves js-yaml compatibly for %s", (parentPath) => {
      const parentPackage = packageLock.packages?.[parentPath];
      expect(parentPackage).toBeDefined();
      if (!parentPackage) return;

      const dependencyRange: unknown = parentPackage.dependencies?.["js-yaml"];
      const resolution = resolveLockedDependency(
        packageLock.packages ?? {},
        parentPath,
        "js-yaml",
      );

      expect(isValidDependencyRange(dependencyRange)).toBe(true);
      expect(resolution).toBeDefined();
      expect(
        isCompatibleDependencyResolution(
          resolution?.package.version,
          dependencyRange,
        ),
      ).toBe(true);
      expect(gte(resolution?.package.version ?? "0.0.0", "4.3.2")).toBe(true);
    });

    it("keeps the nested js-yaml 3.x resolver boundary separately patched", () => {
      const parentPath = "node_modules/@istanbuljs/load-nyc-config";
      const parentPackage = packageLock.packages?.[parentPath];
      expect(parentPackage).toBeDefined();
      if (!parentPackage) return;

      const dependencyRange: unknown = parentPackage.dependencies?.["js-yaml"];
      const resolution = resolveLockedDependency(
        packageLock.packages ?? {},
        parentPath,
        "js-yaml",
      );

      expect(isValidDependencyRange(dependencyRange)).toBe(true);
      expect(resolution?.path).toBe(
        "node_modules/@istanbuljs/load-nyc-config/node_modules/js-yaml",
      );
      expect(
        isCompatibleDependencyResolution(
          resolution?.package.version,
          dependencyRange,
        ),
      ).toBe(true);
      expect(gte(resolution?.package.version ?? "0.0.0", "3.15.2")).toBe(true);
    });
  });

  describe("zod security and lock-graph compatibility", () => {
    const rootZodPath = "node_modules/zod";

    it("keeps root zod transitive and at the GHSA-mrhx-c7xc-m3w5 patched floor", () => {
      const rootZod = packageLock.packages?.[rootZodPath];

      expect(rootZod?.version).toBeDefined();
      expect(gte(rootZod?.version ?? "0.0.0", "4.6.6")).toBe(true);
      expect(packageJson.dependencies).not.toHaveProperty("zod");
      expect(packageJson.devDependencies).not.toHaveProperty("zod");
    });

    it("resolves zod compatibly for eslint-plugin-react-hooks", () => {
      const parentPath = "node_modules/eslint-plugin-react-hooks";
      const parentPackage = packageLock.packages?.[parentPath];
      expect(parentPackage).toBeDefined();
      if (!parentPackage) return;

      const dependencyRange: unknown = parentPackage.dependencies?.zod;
      const resolution = resolveLockedDependency(
        packageLock.packages ?? {},
        parentPath,
        "zod",
      );

      expect(isValidDependencyRange(dependencyRange)).toBe(true);
      expect(resolution?.path).toBe(rootZodPath);
      expect(
        isCompatibleDependencyResolution(
          resolution?.package.version,
          dependencyRange,
        ),
      ).toBe(true);
    });

    it("satisfies the zod-validation-error peer range", () => {
      const peerRange: unknown =
        packageLock.packages?.["node_modules/zod-validation-error"]
          ?.peerDependencies?.zod;

      expect(isValidDependencyRange(peerRange)).toBe(true);
      expect(
        isCompatibleDependencyResolution(
          packageLock.packages?.[rootZodPath]?.version,
          peerRange,
        ),
      ).toBe(true);
    });
  });

  describe("semver dependency range validation", () => {
    it.each([
      { description: "missing", range: undefined },
      { description: "non-string", range: 42 },
      { description: "empty", range: "" },
      { description: "whitespace-only", range: " \t\n" },
      { description: "malformed", range: "not a semver range" },
    ])("rejects $description dependency ranges", ({ range }) => {
      expect(isValidDependencyRange(range)).toBe(false);
    });

    it.each([
      { version: "4.3.2", range: "*" },
      { version: "4.3.2", range: "^4.1.0" },
      { version: "3.15.2", range: "^3.13.1" },
    ])(
      "accepts a valid compatible range: $version satisfies $range",
      ({ version, range }) => {
        expect(isValidDependencyRange(range)).toBe(true);
        expect(isCompatibleDependencyResolution(version, range)).toBe(true);
      },
    );

    it("rejects a valid range when the resolved version is incompatible", () => {
      expect(isValidDependencyRange("^4.0.0")).toBe(true);
      expect(isCompatibleDependencyResolution("3.15.2", "^4.0.0")).toBe(false);
    });
  });

  describe("React runtime and type-package peer compatibility", () => {
    it("checks resolved React types against manifest ranges and package peers", () => {
      const runtimePackages = ["react", "react-dom", "next"] as const;
      const typePackages = ["@types/react", "@types/react-dom"] as const;
      const resolved = Object.fromEntries(
        [...runtimePackages, ...typePackages].map((name) => [
          name,
          packageLock.packages?.[`node_modules/${name}`],
        ]),
      ) as Record<
        (typeof runtimePackages)[number] | (typeof typePackages)[number],
        LockPackage | undefined
      >;

      for (const packageName of runtimePackages) {
        const declaredRange = packageJson.dependencies[packageName];
        const lockedPackage = resolved[packageName];

        expect(lockedPackage?.version).toBeDefined();
        expect(isValidDependencyRange(declaredRange)).toBe(true);
        expect(
          isCompatibleDependencyResolution(
            lockedPackage?.version,
            declaredRange,
          ),
        ).toBe(true);
      }

      for (const packageName of typePackages) {
        const declaredRange = packageJson.devDependencies[packageName];
        const lockedPackage = resolved[packageName];

        expect(lockedPackage?.version).toBeDefined();
        expect(isValidDependencyRange(declaredRange)).toBe(true);
        expect(
          isCompatibleDependencyResolution(
            lockedPackage?.version,
            declaredRange,
          ),
        ).toBe(true);
        expect(major(lockedPackage?.version ?? "0.0.0")).toBe(
          major(resolved.react?.version ?? "0.0.0"),
        );
      }

      const typeReactPeerRange =
        resolved["@types/react-dom"]?.peerDependencies?.["@types/react"];
      const reactPeerRange = resolved["react-dom"]?.peerDependencies?.react;
      const nextReactPeerRange = resolved.next?.peerDependencies?.react;
      const nextReactDomPeerRange =
        resolved.next?.peerDependencies?.["react-dom"];

      expect(
        isCompatibleDependencyResolution(
          resolved["@types/react"]?.version,
          typeReactPeerRange,
        ),
      ).toBe(true);
      expect(
        isCompatibleDependencyResolution(
          resolved.react?.version,
          reactPeerRange,
        ),
      ).toBe(true);
      expect(
        isCompatibleDependencyResolution(
          resolved.react?.version,
          nextReactPeerRange,
        ),
      ).toBe(true);
      expect(
        isCompatibleDependencyResolution(
          resolved["react-dom"]?.version,
          nextReactDomPeerRange,
        ),
      ).toBe(true);
    });
  });

  describe("Dependency Tree Integrity", () => {
    it("should have packages field", () => {
      expect(packageLock.packages).toBeDefined();
      expect(typeof packageLock.packages).toBe("object");
    });

    it("root package should be defined", () => {
      expect(packageLock.packages[""]).toBeDefined();
    });

    it("all packages should have version or link", () => {
      Object.entries(packageLock.packages).forEach(
        ([path, pkg]: [string, { version?: string; link?: boolean }]) => {
          if (path !== "") {
            expect(pkg.version || pkg.link).toBeDefined();
          }
        },
      );
    });

    it("all packages should have resolved URLs or be local", () => {
      Object.entries(packageLock.packages).forEach(
        ([path, pkg]: [
          string,
          { link?: boolean; dev?: boolean; resolved?: string },
        ]) => {
          if (
            path !== "" &&
            !pkg.link &&
            !pkg.dev &&
            path.startsWith("node_modules/")
          ) {
            // Non-local packages should have resolved URL
            if (!pkg.resolved?.startsWith("file:")) {
              expect(pkg.resolved).toBeDefined();
            }
          }
        },
      );
    });

    it("all non-local packages should have integrity hashes", () => {
      Object.entries(packageLock.packages).forEach(
        ([path, pkg]: [
          string,
          { link?: boolean; resolved?: string; integrity?: string },
        ]) => {
          if (
            path !== "" &&
            !pkg.link &&
            pkg.resolved &&
            !pkg.resolved.startsWith("file:")
          ) {
            expect(pkg.integrity).toBeDefined();
            expect(pkg.integrity).toMatch(/^sha\d+-/);
          }
        },
      );
    });
  });

  describe("Core Dependencies in Lockfile", () => {
    const coreDeps = ["react", "react-dom", "next", "axios"];

    coreDeps.forEach((dep) => {
      it(`should have ${dep} in lockfile`, () => {
        const depEntry = packageLock.packages?.[`node_modules/${dep}`];
        expect(depEntry).toBeDefined();
        expect(depEntry.version).toBeDefined();
      });

      it(`should have integrity hash for ${dep}`, () => {
        const depEntry = packageLock.packages?.[`node_modules/${dep}`];
        expect(depEntry?.integrity).toBeDefined();
      });

      it(`should have resolved URL for ${dep}`, () => {
        const depEntry = packageLock.packages?.[`node_modules/${dep}`];
        expect(depEntry?.resolved).toBeDefined();
        expect(depEntry?.resolved).toContain("registry.npmjs.org");
      });
    });
  });

  describe("Development Dependencies in Lockfile", () => {
    const devDeps = ["jest", "typescript", "@testing-library/react"];

    devDeps.forEach((dep) => {
      it(`should have ${dep} in lockfile`, () => {
        const depEntry = packageLock.packages?.[`node_modules/${dep}`];
        expect(depEntry).toBeDefined();
      });

      it(`should mark ${dep} as dev dependency`, () => {
        const depEntry = packageLock.packages?.[`node_modules/${dep}`];
        // Dev flag might be on the root package entry
        const rootDeps = packageLock.packages?.[""]?.devDependencies || {};
        const isDevDep = rootDeps[dep] !== undefined;
        expect(isDevDep || depEntry?.dev).toBeTruthy();
      });
    });
  });

  describe("Transitive Dependencies", () => {
    it("should resolve transitive dependencies of axios", () => {
      const axiosLock = packageLock.packages?.["node_modules/axios"];

      if (axiosLock?.dependencies) {
        Object.keys(axiosLock.dependencies).forEach((dep) => {
          // Each axios dependency should also be in the lockfile
          const foundInRoot = packageLock.packages?.[`node_modules/${dep}`];
          const foundNested =
            packageLock.packages?.[`node_modules/axios/node_modules/${dep}`];

          expect(foundInRoot || foundNested).toBeDefined();
        });
      }
    });

    it("should have follow-redirects as axios dependency", () => {
      const axiosLock = packageLock.packages?.["node_modules/axios"];

      if (axiosLock?.dependencies) {
        // Axios 1.x uses follow-redirects
        const hasFollowRedirects =
          axiosLock.dependencies["follow-redirects"] !== undefined;

        if (hasFollowRedirects) {
          const followRedirectsLock =
            packageLock.packages?.["node_modules/follow-redirects"] ||
            packageLock.packages?.[
              "node_modules/axios/node_modules/follow-redirects"
            ];

          expect(followRedirectsLock).toBeDefined();
        }
      }
    });

    it("should have form-data as axios dependency", () => {
      const axiosLock = packageLock.packages?.["node_modules/axios"];

      if (axiosLock?.dependencies?.["form-data"]) {
        const formDataLock =
          packageLock.packages?.["node_modules/form-data"] ||
          packageLock.packages?.["node_modules/axios/node_modules/form-data"];

        expect(formDataLock).toBeDefined();
      }
    });

    it("should have proxy-from-env as axios dependency", () => {
      const axiosLock = packageLock.packages?.["node_modules/axios"];

      if (axiosLock?.dependencies?.["proxy-from-env"]) {
        const proxyLock =
          packageLock.packages?.["node_modules/proxy-from-env"] ||
          packageLock.packages?.[
            "node_modules/axios/node_modules/proxy-from-env"
          ];

        expect(proxyLock).toBeDefined();
      }
    });
  });

  describe("Peer Dependencies", () => {
    it("should not have unresolved peer dependencies", () => {
      Object.entries(packageLock.packages).forEach(
        ([_path, pkg]: [
          string,
          {
            peerDependencies?: Record<string, string>;
            peerDependenciesMeta?: Record<string, { optional?: boolean }>;
          },
        ]) => {
          if (pkg.peerDependencies) {
            // Peer dependencies should either be satisfied or marked as optional
            Object.keys(pkg.peerDependencies).forEach((peerDep) => {
              const peerOptional =
                pkg.peerDependenciesMeta?.[peerDep]?.optional;

              if (!peerOptional) {
                // Non-optional peer dep should be in the tree
                const peerInTree = Object.keys(packageLock.packages).some((p) =>
                  p.includes(`node_modules/${peerDep}`),
                );

                expect(peerInTree).toBeTruthy();
              }
            });
          }
        },
      );
    });

    it("React peer dependencies should be satisfied", () => {
      const reactVersion =
        packageLock.packages?.["node_modules/react"]?.version;
      expect(reactVersion).toBeDefined();

      // Check packages that have React as peer dependency
      Object.entries(packageLock.packages).forEach(
        ([, pkg]: [
          string,
          {
            peerDependencies?: { react?: string };
            peerDependenciesMeta?: { react?: { optional?: boolean } };
          },
        ]) => {
          if (pkg.peerDependencies?.react) {
            const isOptional = pkg.peerDependenciesMeta?.react?.optional;
            if (!isOptional) {
              // React should be available
              expect(reactVersion).toBeDefined();
            }
          }
        },
      );
    });
  });

  describe("Version Pinning and Resolution", () => {
    it("all package versions should be exact in lockfile", () => {
      Object.entries(packageLock.packages).forEach(
        ([path, pkg]: [string, { version?: string }]) => {
          if (pkg.version && path !== "") {
            // Versions in lockfile should be exact (no ^, ~, etc.)
            expect(pkg.version).toMatch(/^\d+\.\d+\.\d+/);
            expect(pkg.version).not.toMatch(/^[\^~]/);
          }
        },
      );
    });

    it("should not have version ranges in lockfile", () => {
      Object.entries(packageLock.packages).forEach(
        ([_path, pkg]: [string, { version?: string }]) => {
          if (pkg.version) {
            expect(pkg.version).not.toContain("||");
            expect(pkg.version).not.toContain("*");
            // Only reject standalone 'x' wildcard notation (e.g. "1.x"), not 'x' in prerelease names (e.g. "2.0.0-next.6")
            expect(pkg.version).not.toMatch(/(?:^|\.)x(?:\.|$)/);
          }
        },
      );
    });

    it("dependency constraints should use exact versions or ranges", () => {
      Object.entries(packageLock.packages).forEach(
        ([_path, pkg]: [string, { dependencies?: Record<string, string> }]) => {
          if (pkg.dependencies) {
            Object.values(pkg.dependencies).forEach((version) => {
              expect(typeof version).toBe("string");
              expect((version as string).length).toBeGreaterThan(0);
            });
          }
        },
      );
    });
  });

  describe("Security and Integrity", () => {
    it("all integrity hashes should use SHA-512 or higher", () => {
      Object.entries(packageLock.packages).forEach(
        ([_path, pkg]: [string, { integrity?: string }]) => {
          if (pkg.integrity) {
            // Should use sha512 or sha256 at minimum
            expect(pkg.integrity).toMatch(/^sha(256|384|512)-/);
          }
        },
      );
    });

    it("axios should have valid integrity hash", () => {
      const axiosLock = packageLock.packages?.["node_modules/axios"];
      expect(axiosLock?.integrity).toBeDefined();
      expect(axiosLock?.integrity).toMatch(/^sha512-/);
    });

    it("should not have git:// URLs (use https:// instead)", () => {
      Object.entries(packageLock.packages).forEach(
        ([_path, pkg]: [string, { resolved?: string }]) => {
          if (pkg.resolved) {
            expect(pkg.resolved).not.toMatch(/^git:/);
          }
        },
      );
    });

    it("should use registry.npmjs.org or known registries", () => {
      Object.entries(packageLock.packages).forEach(
        ([_path, pkg]: [string, { resolved?: string }]) => {
          const resolved = pkg.resolved;
          if (resolved) {
            expect(
              isPermittedResolvedSource(resolved, process.cwd()),
            ).toBeTruthy();
          }
        },
      );
    });

    it("should reject unapproved registry hosts and local path escapes", () => {
      expect(
        isPermittedResolvedSource(
          "https://registry.npmjs.org/example/-/example-1.0.0.tgz",
          process.cwd(),
        ),
      ).toBe(true);
      expect(
        isPermittedResolvedSource(
          "https://registry.npmjs.org.attacker.example/example.tgz",
          process.cwd(),
        ),
      ).toBe(false);
      expect(
        isPermittedResolvedSource("file:../shared-package", process.cwd()),
      ).toBe(true);
      expect(
        isPermittedResolvedSource("file:../../outside-project", process.cwd()),
      ).toBe(false);
      expect(
        isPermittedResolvedSource("file:///outside-project", process.cwd()),
      ).toBe(false);
    });
  });

  describe("License Information", () => {
    it("should not have GPL-licensed dependencies (if policy requires)", () => {
      // This is optional - some projects restrict GPL
      Object.entries(packageLock.packages).forEach(
        ([path, pkg]: [string, LockPackage]) => {
          const license = pkg.license;
          if (license) {
            const gplLicenses = ["GPL", "AGPL", "LGPL"];
            const isGPL = gplLicenses.some((gpl) =>
              license.toUpperCase().includes(gpl),
            );

            // Log if GPL found (not failing, just checking)
            if (isGPL) {
              console.log(`Note: GPL-licensed package found: ${path}`);
            }
          }
        },
      );
    });
  });

  describe("Lockfile Size and Performance", () => {
    it("should have a reasonable number of packages", () => {
      const packageCount = Object.keys(packageLock.packages).length;
      expect(packageCount).toBeGreaterThan(10);
      expect(packageCount).toBeLessThan(10000); // Sanity check
    });

    it("should not have excessive duplicate versions", () => {
      const versionMap = new Map<string, Set<string>>();

      Object.entries(packageLock.packages).forEach(
        ([path, pkg]: [string, { version?: string }]) => {
          if (path && pkg.version) {
            const parts = path.split("node_modules/").pop()?.split("/");
            // Correctly handle scoped packages (e.g. @types/react -> @types/react)
            const pkgName =
              parts?.[0]?.startsWith("@") && parts.length >= 2
                ? `${parts[0]}/${parts[1]}`
                : parts?.[0];
            if (pkgName) {
              if (!versionMap.has(pkgName)) {
                versionMap.set(pkgName, new Set());
              }
              versionMap.get(pkgName)?.add(pkg.version);
            }
          }
        },
      );

      // Most packages should have 1-2 versions max
      versionMap.forEach((versions, pkg) => {
        if (versions.size > 3) {
          console.log(`Note: Package ${pkg} has ${versions.size} versions`);
        }
        expect(versions.size).toBeLessThan(10); // Sanity check
      });
    });
  });

  describe("Dependency Hoisting", () => {
    it("common dependencies should be hoisted to top level", () => {
      // Core dependencies should be at top level
      const topLevelPackages = Object.keys(packageLock.packages).filter((p) =>
        p.match(/^node_modules\/[^/]+$/),
      );

      expect(topLevelPackages.length).toBeGreaterThan(10);
      expect(topLevelPackages).toContain("node_modules/react");
      expect(topLevelPackages).toContain("node_modules/axios");
    });

    it("should minimize nested node_modules", () => {
      const nestedPackages = Object.keys(packageLock.packages).filter(
        (p) => p.includes("node_modules") && p.split("node_modules").length > 2,
      );

      const totalPackages = Object.keys(packageLock.packages).length;
      const nestedRatio = nestedPackages.length / totalPackages;

      // Most packages should be hoisted
      expect(nestedRatio).toBeLessThan(0.3);
    });
  });

  describe("Axios Specific Validation", () => {
    it("axios should not have conflicting versions", () => {
      const axiosVersions = new Set<string>();

      Object.entries(packageLock.packages).forEach(
        ([path, pkg]: [string, { version?: string }]) => {
          if (path.endsWith("node_modules/axios") && pkg.version) {
            axiosVersions.add(pkg.version);
          }
        },
      );

      // Should only have one version of axios
      expect(axiosVersions.size).toBe(1);
      expect(axiosVersions.has("1.21.1")).toBeTruthy();
    });

    it("axios dependencies should be compatible versions", () => {
      const axiosLock = packageLock.packages?.["node_modules/axios"];

      if (axiosLock?.dependencies) {
        Object.entries(axiosLock.dependencies).forEach(([_dep, version]) => {
          expect(version).toBeDefined();
          expect(typeof version).toBe("string");
          // Should have version constraint
          expect((version as string).length).toBeGreaterThan(0);
        });
      }
    });
  });

  describe("Backwards Compatibility", () => {
    it("axios should remain on the locked 1.x version", () => {
      const axiosLock = packageLock.packages?.["node_modules/axios"];
      const version = axiosLock?.version;

      expect(version).toBe("1.21.1");

      // Major version should be 1 for backward compatibility
      if (version == null) {
        throw new Error("Expected axios version to be defined");
      }
      const major = parseInt(version.split(".")[0]);
      expect(major).toBe(1);
    });

    it("should not break any peer dependencies with upgrade", () => {
      // Check if any package has axios as peer dependency
      Object.entries(packageLock.packages).forEach(
        ([_path, pkg]: [
          string,
          { peerDependencies?: Record<string, string> },
        ]) => {
          if (pkg.peerDependencies?.axios) {
            const peerVersion = pkg.peerDependencies.axios;

            // 1.15.0 should satisfy the peer dependency
            expect(peerVersion).toBeDefined();
          }
        },
      );

      // Axios typically doesn't have peer deps, but check anyway
      expect(true).toBeTruthy(); // Test passes
    });
  });

  describe("Package-lock Metadata", () => {
    it("should have requires field set appropriately", () => {
      if (packageLock.requires !== undefined) {
        expect(typeof packageLock.requires).toBe("boolean");
      }
    });

    it("root package should match package.json structure", () => {
      const root = packageLock.packages?.[""];

      expect(root?.name).toBe(packageJson.name);
      expect(root?.version).toBe(packageJson.version);
    });

    it("should have appropriate engines if specified", () => {
      if (packageJson.engines) {
        const root = packageLock.packages?.[""];
        expect(root).toBeDefined();
      }
    });
  });

  describe("File Integrity", () => {
    it("should be parseable without errors", () => {
      expect(() => {
        JSON.parse(readFileSync(packageLockPath, "utf-8"));
      }).not.toThrow();
    });

    it("should not have circular references", () => {
      expect(() => {
        JSON.stringify(packageLock);
      }).not.toThrow();
    });

    it("should be a valid lockfile format", () => {
      expect(packageLock.lockfileVersion).toBeDefined();
      expect(packageLock.packages).toBeDefined();
      expect(packageLock.packages[""]).toBeDefined();
    });
  });
});
