# Adaption integration contract (both agents follow this)
Env: ADAPTION_API_KEY (or ADOPTION_KEY), ADAPTION_BASE_URL=https://api.prod.adaptionlabs.ai, ADAPTION_MODEL=glm-5.3-flash,
ADAPTION_STACK=stack/sentinel-sre (agentic memory on, no tools), ADAPTION_CRITIC_MODEL=deepseek-v4-flash,
ADAPTION_KB_DATASET_ID=a21e754b-a02a-4285-9f93-39f06da1e41c (runbooks, searchable with file_search once indexed),
ADAPTION_EVAL_DATASET_ID=9f413652-e1d3-4912-bdbe-6efbca811be5 (300 invented SRE incidents; prompt = evidence pack, completion = JSON with recommended_action in restart_container|rollback_deployment|escalate_to_human).
Responses API: POST /api/v1/responses {model, instructions, input, tools:[{type:"file_search", dataset_ids:[...], search_mode:"hybrid"}], max_tool_calls, max_output_tokens, temperature, agentic_memory}. Output: `output` array; text in items of type "message" -> content[] -> {type:"output_text", text, annotations:[{type:"file_citation", ...}]}; also a top-level `output_text` may exist; file_search_call items hold queries/results. Parse defensively.
rca.py exports (owned by agent A):
- diagnose(...) unchanged signature; debate turn meta gains: provider ("adaption-stack"|"adaption-chat"|"ollama"|"rules"), model, latency_s, tokens, kb_citations (list of runbook ids/snippets), memory (bool).
- remember_outcome(summary: str) -> None : best-effort call to the stack with agentic_memory=true so the stack learns the incident outcome; never raises; no-op without key.
- detective_only(evidence_text: str) -> dict : one Detective call on a free-text evidence pack (for offline eval); returns the parsed diagnosis + meta.
