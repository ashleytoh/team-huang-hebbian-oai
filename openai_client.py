#!/usr/bin/env python3
"""Zero-dependency OpenAI API client script and helper module.

Reads OPENAI_API_KEY (and optional OPENAI_MODEL / OPENAI_BASE_URL) from `.env`
or environment variables, and supports both CLI usage and Python imports.
"""

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any, Dict, List, Optional
import urllib.error
import urllib.request

DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-6.3-astra"
DEFAULT_REASONING_EFFORT = "max"
DEFAULT_TIMEOUT = 600


def load_env(env_path: Optional[Path] = None) -> None:
    """Load key=value pairs from a .env file into os.environ if unset."""
    target = env_path or (Path(__file__).resolve().parent / ".env")
    if not target.is_file():
        return

    for raw_line in target.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue

        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


def get_api_key(api_key: Optional[str] = None) -> str:
    """Return the OpenAI API key from argument, environment, or local .env."""
    load_env()
    resolved = api_key or os.environ.get("OPENAI_API_KEY", "").strip()
    if not resolved:
        raise RuntimeError(
            "OPENAI_API_KEY is not set. Add it to .env or export it in your shell."
        )
    return resolved


def get_base_url() -> str:
    """Return the OpenAI API base URL without a trailing slash."""
    load_env()
    return os.environ.get("OPENAI_BASE_URL", DEFAULT_BASE_URL).rstrip("/")


def get_timeout(timeout: Optional[int] = None) -> int:
    """Return the HTTP request timeout in seconds."""
    if timeout is not None:
        return timeout
    load_env()
    raw = os.environ.get("OPENAI_TIMEOUT", "").strip()
    return int(raw) if raw else DEFAULT_TIMEOUT


def _request_json(
    path: str,
    *,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    api_key: Optional[str] = None,
    timeout: Optional[int] = None,
) -> Dict[str, Any]:
    """Send an authenticated JSON request to the OpenAI API."""
    key = get_api_key(api_key)
    url = f"{get_base_url()}/{path.lstrip('/')}"
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    request = urllib.request.Request(url, data=data, headers=headers, method=method)

    try:
        with urllib.request.urlopen(request, timeout=get_timeout(timeout)) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        message = body
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
                message = parsed["error"].get("message", body)
        except json.JSONDecodeError:
            pass
        raise RuntimeError(f"OpenAI API error (HTTP {exc.code}): {message}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Network error contacting OpenAI API: {exc.reason}") from exc


def list_models(*, api_key: Optional[str] = None) -> List[str]:
    """Return sorted model IDs accessible to the configured API key."""
    data = _request_json("/models", method="GET", api_key=api_key)
    models = data.get("data", [])
    return sorted(m["id"] for m in models if isinstance(m, dict) and "id" in m)


def extract_output_text(response_data: Dict[str, Any]) -> str:
    """Extract assistant text from either Responses API or Chat Completions JSON."""
    direct = response_data.get("output_text")
    if isinstance(direct, str) and direct:
        return direct

    parts: List[str] = []
    for item in response_data.get("output", []) or []:
        if not isinstance(item, dict):
            continue
        for block in item.get("content", []) or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") in ("output_text", "text") and isinstance(
                block.get("text"), str
            ):
                parts.append(block["text"])
    if parts:
        return "\n".join(parts)

    choices = response_data.get("choices")
    if isinstance(choices, list) and choices:
        message = choices[0].get("message", {})
        content = message.get("content")
        if isinstance(content, str):
            return content

    return ""


def _resolve_reasoning_effort(
    reasoning_effort: Optional[str], endpoint: str
) -> Optional[str]:
    """Resolve reasoning effort from argument, env, or default."""
    explicit = reasoning_effort is not None
    raw = (
        reasoning_effort
        if explicit
        else os.environ.get("OPENAI_REASONING_EFFORT", DEFAULT_REASONING_EFFORT)
    )
    resolved = raw.strip().lower()
    if not resolved or resolved == "default":
        return None
    # Chat Completions caps reasoning_effort at "xhigh"; map implicit "max" when using --endpoint chat.
    if endpoint == "chat" and not explicit and resolved == "max":
        return "xhigh"
    return resolved


def generate(
    prompt: Optional[str] = None,
    *,
    messages: Optional[List[Dict[str, str]]] = None,
    model: Optional[str] = None,
    system: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    max_output_tokens: Optional[int] = None,
    endpoint: str = "responses",
    timeout: Optional[int] = None,
    api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Call OpenAI's Responses API (default) or Chat Completions API and return raw JSON."""
    if prompt is None and not messages:
        raise ValueError("Provide either 'prompt' or 'messages'.")

    load_env()
    resolved_model = model or os.environ.get("OPENAI_MODEL", DEFAULT_MODEL)
    resolved_reasoning = _resolve_reasoning_effort(reasoning_effort, endpoint)

    if endpoint == "responses":
        payload: Dict[str, Any] = {
            "model": resolved_model,
            "input": messages if messages is not None else prompt,
        }
        if system:
            payload["instructions"] = system
        if resolved_reasoning:
            payload["reasoning"] = {"effort": resolved_reasoning}
        if max_output_tokens is not None:
            payload["max_output_tokens"] = max_output_tokens
        return _request_json(
            "/responses",
            method="POST",
            payload=payload,
            api_key=api_key,
            timeout=timeout,
        )

    if endpoint == "chat":
        chat_messages: List[Dict[str, str]] = []
        if system:
            chat_messages.append({"role": "system", "content": system})
        if messages is not None:
            chat_messages.extend(messages)
        elif prompt is not None:
            chat_messages.append({"role": "user", "content": prompt})

        payload = {
            "model": resolved_model,
            "messages": chat_messages,
        }
        if resolved_reasoning:
            payload["reasoning_effort"] = resolved_reasoning
        if max_output_tokens is not None:
            payload["max_completion_tokens"] = max_output_tokens
        return _request_json(
            "/chat/completions",
            method="POST",
            payload=payload,
            api_key=api_key,
            timeout=timeout,
        )

    raise ValueError(f"Unsupported endpoint '{endpoint}'. Choose 'responses' or 'chat'.")


def ask(
    prompt: str,
    *,
    model: Optional[str] = None,
    system: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    max_output_tokens: Optional[int] = None,
    endpoint: str = "responses",
    timeout: Optional[int] = None,
    api_key: Optional[str] = None,
) -> str:
    """Send a single prompt and return the assistant's text reply."""
    response = generate(
        prompt,
        model=model,
        system=system,
        reasoning_effort=reasoning_effort,
        max_output_tokens=max_output_tokens,
        endpoint=endpoint,
        timeout=timeout,
        api_key=api_key,
    )
    return extract_output_text(response)


def run_chat_loop(
    *,
    model: Optional[str] = None,
    system: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    max_output_tokens: Optional[int] = None,
    endpoint: str = "responses",
    timeout: Optional[int] = None,
) -> None:
    """Run an interactive multi-turn chat session in the terminal."""
    load_env()
    active_model = model or os.environ.get("OPENAI_MODEL", DEFAULT_MODEL)
    active_reasoning = _resolve_reasoning_effort(reasoning_effort, endpoint) or "default"
    history: List[Dict[str, str]] = []
    print(
        f"Interactive chat ({active_model}, {endpoint}, reasoning={active_reasoning}). "
        "Type 'exit' or Ctrl-D to quit."
    )

    while True:
        try:
            user_input = input("\nYou: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break

        if not user_input:
            continue
        if user_input.lower() in ("exit", "quit", "/exit", "/quit"):
            break

        history.append({"role": "user", "content": user_input})
        try:
            response = generate(
                messages=history,
                model=active_model,
                system=system,
                reasoning_effort=reasoning_effort,
                max_output_tokens=max_output_tokens,
                endpoint=endpoint,
                timeout=timeout,
            )
            reply = extract_output_text(response)
            print(f"\nAssistant: {reply}")
            history.append({"role": "assistant", "content": reply})
        except RuntimeError as exc:
            history.pop()
            print(f"\nError: {exc}", file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Query OpenAI models using OPENAI_API_KEY from .env or environment."
    )
    parser.add_argument("prompt", nargs="?", help="Prompt text (or pipe via stdin)")
    parser.add_argument(
        "-m", "--model", help=f"Model ID (default: OPENAI_MODEL or {DEFAULT_MODEL})"
    )
    parser.add_argument("-s", "--system", help="Optional system instructions")
    parser.add_argument(
        "--reasoning",
        choices=["none", "low", "medium", "high", "xhigh", "max", "default"],
        help=f"Reasoning effort level (default: OPENAI_REASONING_EFFORT or {DEFAULT_REASONING_EFFORT})",
    )
    parser.add_argument("--max-tokens", type=int, help="Maximum output tokens")
    parser.add_argument(
        "--timeout",
        type=int,
        help=f"HTTP timeout in seconds (default: OPENAI_TIMEOUT or {DEFAULT_TIMEOUT})",
    )
    parser.add_argument(
        "--endpoint",
        choices=["responses", "chat"],
        default="responses",
        help="API endpoint to call (default: responses)",
    )
    parser.add_argument(
        "-c", "--chat", action="store_true", help="Start interactive multi-turn chat"
    )
    parser.add_argument(
        "--list-models",
        action="store_true",
        help="List all model IDs available to this API key",
    )
    parser.add_argument(
        "--raw", action="store_true", help="Print full raw JSON API response"
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.list_models:
            for model_id in list_models():
                print(model_id)
            return 0

        if args.chat:
            run_chat_loop(
                model=args.model,
                system=args.system,
                reasoning_effort=args.reasoning,
                max_output_tokens=args.max_tokens,
                endpoint=args.endpoint,
                timeout=args.timeout,
            )
            return 0

        prompt = args.prompt
        if prompt is None and not sys.stdin.isatty():
            prompt = sys.stdin.read().strip()

        if not prompt:
            parser.print_help()
            return 1

        response = generate(
            prompt,
            model=args.model,
            system=args.system,
            reasoning_effort=args.reasoning,
            max_output_tokens=args.max_tokens,
            endpoint=args.endpoint,
            timeout=args.timeout,
        )
        if args.raw:
            print(json.dumps(response, indent=2))
        else:
            print(extract_output_text(response))
        return 0
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
