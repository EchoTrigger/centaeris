const parts = { body: true, response: true, param: true, query: true };

// JSON Schema counts Unicode code points. Zod's string.max counts UTF-16
// units. Use Orval's refinement hook for that keyword, including nested fields.
function unicodeLengths(spec) {
  return JSON.parse(JSON.stringify(spec), (_, node) => {
    if (node?.type !== "string" || node.maxLength == null) return node;
    const { maxLength, ...schema } = node;
    return { ...schema, "x-max-code-points": maxLength };
  });
}

module.exports = {
  identityRules: {
    input: { target: process.env.IDENTITY_OPENAPI, override: { transformer: unicodeLengths } },
    output: {
      target: process.env.IDENTITY_ZOD,
      client: "zod",
      mode: "single",
      override: {
        zod: {
          version: 4,
          strict: parts,
          generate: parts,
          coerce: { body: false, response: false, param: false, query: false },
          generateEachHttpStatus: true,
          generateReusableSchemas: true,
          generateDiscriminatedUnion: true,
          schemaExtension: [
            {
              type: "string", format: "",
              validatorsGenerator(schema) {
                const limit = schema["x-max-code-points"];
                return limit == null ? null : {
                  callable: (text) => Array.from(text).length <= limit,
                  bindings: { limit },
                };
              },
            },
            {
              type: "object", format: "",
              validatorsGenerator({ maxProperties }) {
                return maxProperties == null ? null : {
                  callable: (record) => Object.keys(record).length <= maxProperties,
                  bindings: { maxProperties },
                };
              },
            },
          ],
        },
      },
    },
  },
};
