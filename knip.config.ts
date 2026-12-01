import { knipConfig } from "@burdenoff/toolchain/knip/base";

export default knipConfig({
  // The fake helper is started as a child process by the unit tests.
  entry: ["src/index.ts", "src/__tests__/fixtures/fake-helper.ts"],
  project: ["src/**/*.ts"],
  // The plugin contract exports the factory both as `createPlugin` and as the
  // default export (the agent loads either), so duplicate exports are intended.
  rules: { duplicates: "off" },
});
