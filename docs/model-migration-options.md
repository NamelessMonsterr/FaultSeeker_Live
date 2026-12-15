# Model migration options before the Mercury shutdown

Status: **documented, not applied.** Production stays on Mercury 3. Nothing in this file is switched on.

Deadline: Inception's docs say the Mercury API stays available through **28 December 2026**, then the
service and submitted data are gone (https://docs.inceptionlabs.ai/, "The Mercury API is winding down").
Something has to replace it before then.

## What runs today

| Item | Value |
| --- | --- |
| Provider | Inception Mercury, `https://api.inceptionlabs.ai/v1` (`MERCURY_BASE_URL`) |
| Model | `mercury-3` (`MERCURY_MODEL`) |
| Registry id | `mercury` in `config/models.json` |
| Key | `MERCURY_API_KEY`; the same key is the vault entry "Mercury 3 API key (Inception Labs)" |
| Input budget | `FAULTSEEKER_CONTEXT_TOKENS_MERCURY=131072` on the Render service (env override; the registry entry has no `limits` block) |
| Output reserve | built-in fallback 2,048 tokens (no `max_tokens` is sent, so the provider default applies) |

The app is provider-agnostic where it counts: it parses structured JSON out of plain text replies and
sends only `temperature` and token parameters (see `ALLOWED_PARAMS` in `faultseeker/providers.py`), so an
OpenAI-compatible endpoint drops in as a registry entry, with no code change.

## Candidates, with the limits measured on 15 December 2026

### Gemini 3.8 Flash (Google AI Studio) - first choice on quality, fails on free-tier quota

* OpenAI-compatible endpoint: `https://generativelanguage.googleapis.com/v1beta/openai/`
* Input 1,048,576 tokens, output 65,536 tokens (`https://ai.google.dev/gemini-api/docs/models`)
* Free of charge on the free tier for input, output and context caching (`https://ai.google.dev/gemini-api/docs/pricing`)
* **Measured free-tier limits** for the signed-in account `ishaqrayyankhan55@gmail.com`, project
  `gen-lang-client-0467778396`, read from `https://aistudio.google.com/app/rate-limit` on 15 Dec 2026:
  Gemini 3.6 Flash, text-out model, free tier: **5 RPM, 250,000 TPM, 20 RPD**.
* Twenty requests per day cannot carry a run. A 92-candidate analyze-all run needs roughly 300-400 model
  calls, and even the older 44-candidate Euler run needs about 200. The free tier would stop mid-run.
* Paid Tier 1 lifts the ceiling, but the free-of-charge premise goes away. Gemini 3.8 Flash paid pricing
  on 15 Dec 2026: $0.75 per 1M input, $3.75 per 1M output through 31 Dec 2026 (doubling on 1 Jan 2027).
  A full BSC run at roughly 12M input and 1M output tokens works out to about $13.
* Free-tier limits are per project, so a second Google Cloud project carries its own daily allowance.
  That is a quota-splitting trick, not a design, and it is worth knowing only as a stopgap.

### Groq - free tier, but the token-per-minute ceiling is the problem

* OpenAI-compatible, very fast, two keys already in the vault ("FaultSeeker hosted: Groq API key", "... key 2").
* Limits are per model and per organisation: RPM, RPD, TPM, TPD. Free-tier TPM is low, so a 20k-100k
  token prompt is throttled long before the request count matters.
* Not verified: `console.groq.com/settings/limits` was not signed in during this check, so the exact
  numbers for this account are still unread.

### OpenRouter - cheap overflow

* Free model variants (ids ending `:free`): 20 RPM and 50 requests/day while lifetime credits are under
  $10; 1,000 requests/day once $10 has been bought (`https://openrouter.ai/docs/api-reference/limits`).
* Useful as overflow for a model that throttles, not as the only analysis model at 50 requests a day.

### Cloudflare Workers AI - backup only

* 10,000 Neurons per day free, OpenAI-compatible `/v1/chat/completions`
  (`https://developers.cloudflare.com/workers-ai/platform/pricing/`).
* The daily budget covers a handful of calls, not a run.

### Cerebras - excluded

* No permanently free tier: $5 of trial credits that expire 30 days after they are granted, then paid
  (`https://inference-docs.cerebras.ai/support/rate-limits`).

### Already integrated and free

* `deepseek-v4.1-flash-free` through 100milionseek: 198,000 context, 65,536 output, in the registry today.
  It is a third-party reseller rather than the model owner, so treat it as a fallback.

## How the switch would be made

1. Add a registry entry in `config/models.json`: a provider with `type: openai_compatible`, its
   `base_url` (or `base_url_env`), and the key's `api_key_env`; a model with the exact id and a `limits`
   block carrying `context_tokens`, `max_output_tokens`, the documentation `source` URL and the `verified` date.
2. Put the key in the Render environment under that `api_key_env`.
3. Set `FAULTSEEKER_DEFAULT_MODEL` (and the console's default) to the new registry id.
4. Only if the documented limits need an override, set `FAULTSEEKER_CONTEXT_TOKENS_<MODEL>` and
   `FAULTSEEKER_OUTPUT_RESERVE_TOKENS_<MODEL>`.
5. Prove it with a cold run from stage one on a transaction whose answer is already known (BSC
   PancakeBunny), and compare coverage and findings against the Mercury run.

No code change is required for any of the options above.
