// Node.js ESM loader hook mocking Telegram Serverless built-in modules ('sdk', 'sdk/db', 'sdk/fetch').
export async function resolve(specifier, context, nextResolve) {
  if (specifier === "sdk" || specifier === "sdk/db" || specifier === "sdk/fetch") {
    return {
      shortCircuit: true,
      url: new URL(`./sdk_mock.mjs?mod=${encodeURIComponent(specifier)}`, import.meta.url).href,
    };
  }
  return nextResolve(specifier, context);
}
