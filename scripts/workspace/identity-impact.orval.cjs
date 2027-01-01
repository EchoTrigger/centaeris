// From the repository root, run the API export and then the pinned generator.
// export IMPACT_OPENAPI="$(mktemp --suffix=.json)"
// python scripts/workspace/export_identity_impact.py > "$IMPACT_OPENAPI"
// pnpm dlx orval@8.57.0 --config scripts/workspace/identity-impact.orval.cjs
const fs = require("node:fs");
const path = require("node:path");
const target = path.join(__dirname, "../../packages/workspace/web/src/routes/IdentityGroupImpact.generated.ts");

module.exports = {
  impact: {
    input: { target: process.env.IMPACT_OPENAPI },
    hooks: {
      afterAllFilesWrite() {
        fs.writeFileSync(target, fs.readFileSync(target, "utf8").trimEnd() + "\n");
      },
    },
    output: {
      target,
      client: "zod",
      mode: "single",
      override: {
        zod: {
          version: 4,
          strict: { response: true, body: true },
          coerce: { response: false, body: false },
          generateReusableSchemas: true,
        },
      },
    },
  },
};
