export default [
  { ignores: [".next/**", "node_modules/**"] },
  {
    files: ["src/**/*.mjs", "test/**/*.mjs"],
    rules: { "no-undef": "error", "no-debugger": "error", "no-unused-vars": "error" },
  },
];
