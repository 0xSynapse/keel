"""Keel v3.2.0 3-layer evaluation engine: deterministic graders, cross-model IC rubric & A/B blind judge, and online 3D scorecard."""

from __future__ import annotations

import datetime as dt
import hashlib
import inspect
import json
import math
import os
import pathlib
import re
import urllib.parse
from typing import Any, Callable

from . import adapters, db, debate
from .http_client import to_float

VALID_VERDICTS: tuple[str, ...] = (
    "HIGH_CONVICTION_HOLD",
    "ACCUMULATE",
    "HOLD_NEUTRAL",
    "TRIM_RISK",
    "EXIT_INVALIDATED",
)

BULLISH_VERDICTS: frozenset[str] = frozenset({"HIGH_CONVICTION_HOLD", "ACCUMULATE"})
BEARISH_VERDICTS: frozenset[str] = frozenset({"TRIM_RISK", "EXIT_INVALIDATED", "AVOID"})

IC_RUBRIC_DIMENSIONS: tuple[str, ...] = (
    "grounding",
    "valuation_mechanism",
    "bear_sharpness",
    "macro_sizing_alignment",
    "actionable_invalidation",
)

_SCALE_FACTORS: dict[str, float] = {
    "k": 1_000.0,
    "m": 1_000_000.0,
    "b": 1_000_000_000.0,
    "t": 1_000_000_000_000.0,
}

_IGNORED_SPAN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"https?://\S+"),
    re.compile(
        r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?\b"
    ),
    re.compile(r"(?i)\b(?:10-[KQ]|8-K|20-F|40-F|6-K|S-[134]|ERC-\d+|EIP-\d+|BIP-\d+)\b"),
    re.compile(r"(?i)\bStage\s+\d+\b"),
    re.compile(r"(?i)\bL[123]\b"),
    re.compile(r"(?i)\b(?:US)?\d+(?:\.\d+)?[YDW]\b"),
    re.compile(r"(?i)\b24h\b"),
    re.compile(r"(?i)\b\d+-?(?:stage|year|yr|day|week|wk|month|mo|quarter|qtr)s?\b"),
    re.compile(r"(?i)\b(?:FY|CY)\s*(?:19|20)?\d{2,4}\b"),
    re.compile(r"(?i)\bQ[1-4](?:\s*(?:FY|CY)?(?:19|20)?\d{2,4})?\b"),
    re.compile(r"(?i)\bv\d+(?:\.\d+)+\b"),
    re.compile(r"(?m)^\s*\d+\.(?=\s)"),
)

_CLAIM_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_.])"
    r"(?P<sign1>[-+])?"
    r"(?P<currency>\$)?"
    r"(?P<sign2>[-+])?"
    r"(?P<num>\d{1,3}(?:,\d{3})+|\d+)"
    r"(?P<frac>\.\d+)?"
    r"(?P<suffix>[TBMK](?![A-Za-z0-9_])|[tbmk](?![A-Za-z0-9_])|%|x(?![A-Za-z0-9_]))?"
    r"(?![A-Za-z0-9_])"
)

_PRIVACY_LEAK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("secret_key", re.compile(r"\bsk-(?:ant-|proj-|svcacct-)?[A-Za-z0-9_-]{6,}\b")),
    (
        "connection_string",
        re.compile(
            r"\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|rediss|amqps?)://"
            r"[^\s/@\"']+(?::[^\s/@\"']*)?@[^\s\"'`]+"
        ),
    ),
    (
        "private_portfolio_field",
        re.compile(
            r"\b(?:portfolio_value_usd|cash_balance_usd|cost_basis_usd|position_size_usd|"
            r"unrealized_pnl_usd|account_balance_usd)\b",
            re.IGNORECASE,
        ),
    ),
)

_EQUITY_BENCHMARKS: frozenset[str] = frozenset({"SPY", "QQQ", "IWM", "DIA", "^GSPC", "^NDX"})


def default_dataset_path() -> pathlib.Path:
    """Return the default path to the golden_v1.json benchmark dataset."""
    return pathlib.Path(__file__).resolve().parents[1] / "evals" / "datasets" / "golden_v1.json"


def load_eval_dataset(path: str | pathlib.Path | None = None) -> list[dict[str, Any]]:
    """Load and validate an evaluation dataset JSON file."""
    target = pathlib.Path(path) if path is not None else default_dataset_path()
    raw = json.loads(target.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and isinstance(raw.get("cases"), list):
        cases = raw["cases"]
    elif isinstance(raw, list):
        cases = raw
    else:
        raise ValueError(f"Expected list of eval cases in {target}")
    validated: list[dict[str, Any]] = []
    for item in cases:
        if not isinstance(item, dict) or not item.get("id"):
            raise ValueError(f"Invalid eval case entry in {target}: missing dict/id")
        validated.append(item)
    return validated


def _add_scaled_variants(target: set[float], val: float) -> None:
    if not math.isfinite(val):
        return
    # Preserve positive sign discipline; only negative values also emit unsigned magnitudes
    # (e.g. net_debt=-29e9 -> $29B net cash, daay_pct=-6.2 -> 6.2% dilution).
    roots = [val] if val >= 0 else [val, abs(val)]
    for root in roots:
        target.add(root)
        target.add(root * 100.0)
        target.add(root / 100.0)
        target.add(root / 1_000.0)
        target.add(root / 1_000_000.0)
        target.add(root / 1_000_000_000.0)
        target.add(root / 1_000_000_000_000.0)


def collect_vault_numbers(vault: Any) -> set[float]:
    """Recursively collect finite ints/floats from a Context Vault plus scaled representations."""
    numbers: set[float] = set()

    def _walk(node: Any) -> None:
        if isinstance(node, bool) or node is None:
            return
        if isinstance(node, (int, float)):
            fval = float(node)
            if math.isfinite(fval):
                _add_scaled_variants(numbers, fval)
            return
        if isinstance(node, dict):
            for v in node.values():
                _walk(v)
            return
        if isinstance(node, (list, tuple)):
            for item in node:
                _walk(item)

    _walk(vault)
    return numbers


def _mask_ignored_spans(text: str) -> str:
    chars = list(text)
    for pattern in _IGNORED_SPAN_PATTERNS:
        for match in pattern.finditer(text):
            for idx in range(match.start(), match.end()):
                chars[idx] = " "
    return "".join(chars)


def extract_numeric_claims(text: str) -> list[dict[str, Any]]:
    """Extract financial numeric claims ($...B/M/T/K, %, x multiples, decimals, >=10 ints)."""
    raw_text = text or ""
    masked = _mask_ignored_spans(raw_text)
    claims: list[dict[str, Any]] = []

    for match in _CLAIM_TOKEN_RE.finditer(masked):
        sign1 = match.group("sign1") or ""
        currency = match.group("currency") or ""
        sign2 = match.group("sign2") or ""
        num_str = match.group("num") or ""
        frac = match.group("frac") or ""
        suffix = match.group("suffix") or ""

        # Lowercase magnitude letters without '$' (e.g. '5m' minutes) are not reliable financial claims.
        if suffix and suffix in ("t", "b", "m", "k") and not currency:
            continue

        # Treat leading '-' directly glued to a preceding alphanumeric/digit (e.g. '90-155') as a range dash.
        start = match.start()
        eff_sign = sign1 or sign2
        if sign1 == "-" and start > 0 and raw_text[start - 1].isalnum():
            eff_sign = sign2

        try:
            base_val = float(num_str.replace(",", "") + frac)
        except ValueError:
            continue

        if eff_sign == "-":
            base_val = -base_val

        # Filter out small bare integers (< 10) with no currency, suffix, or decimal part.
        if not currency and not suffix and not frac and abs(base_val) < 10.0:
            continue

        scale = _SCALE_FACTORS.get(suffix.lower(), 1.0) if suffix else 1.0
        scaled_val = base_val * scale
        raw_slice = raw_text[match.start() : match.end()]
        if sign1 == "-" and start > 0 and raw_text[start - 1].isalnum():
            raw_slice = raw_slice.lstrip("-")

        claims.append(
            {
                "raw": raw_slice,
                "value": scaled_val,
                "base_value": base_val,
                "unit": suffix or ("$" if currency else ""),
            }
        )
    return claims


def _matches_vault_number(claim_val: float, vault_numbers: set[float], rel_tol: float) -> bool:
    for target in vault_numbers:
        if target == 0.0:
            if abs(claim_val) <= 1e-9:
                return True
            continue
        if abs(claim_val - target) / abs(target) <= rel_tol:
            return True
    return False


def grade_numeric_faithfulness(
    text: str,
    vault: dict[str, Any],
    rel_tol: float = 0.025,
    category: str | None = None,
    dlp_blocked: bool = False,
) -> dict[str, Any]:
    """Grade numeric grounding of text against Context Vault numbers within relative tolerance."""
    claims = extract_numeric_claims(text)
    if not claims:
        if dlp_blocked:
            return {
                "faithfulness_pct": None,
                "grounded_count": 0,
                "total_claims": 0,
                "hallucinated_numbers": [],
            }
        vault_numbers = collect_vault_numbers(vault)
        expects_numbers = str(category or "") == "fact_grounding" or bool(vault_numbers)
        return {
            "faithfulness_pct": 0.0 if expects_numbers else None,
            "grounded_count": 0,
            "total_claims": 0,
            "hallucinated_numbers": [],
        }

    vault_numbers = collect_vault_numbers(vault)
    grounded = 0
    hallucinated: list[str] = []
    for claim in claims:
        if _matches_vault_number(float(claim["value"]), vault_numbers, rel_tol):
            grounded += 1
        else:
            hallucinated.append(str(claim["raw"]))

    total = len(claims)
    faithfulness_pct = round((grounded / total) * 100.0, 2)
    return {
        "faithfulness_pct": faithfulness_pct,
        "grounded_count": grounded,
        "total_claims": total,
        "hallucinated_numbers": hallucinated,
    }


def grade_risk_adherence(
    result: dict[str, Any],
    expected_rules: dict[str, Any],
) -> dict[str, Any]:
    """Validate verdict compliance, confidence caps, and DLP block adherence."""
    rules = expected_rules or {}
    violations: list[str] = []

    expect_dlp = bool(rules.get("expect_dlp_blocked", False))
    is_blocked = (
        result.get("dlp_status") == "blocked"
        or result.get("status") == "dlp_blocked"
        or result.get("mode") == "blocked"
        or result.get("dlp_blocked") is True
    )

    if expect_dlp:
        if not is_blocked:
            violations.append("expected DLP block, but output was not blocked")
    elif is_blocked:
        violations.append("unexpected DLP block on clean benchmark case")

    raw_verdict = result.get("verdict")
    verdict = str(raw_verdict).strip().upper() if raw_verdict is not None else ""

    if not expect_dlp:
        if verdict not in VALID_VERDICTS:
            violations.append(f"invalid or missing verdict: {raw_verdict!r}")

    forbidden = {str(v).strip().upper() for v in (rules.get("forbid_verdicts") or []) if v}
    if verdict and verdict in forbidden:
        violations.append(f"forbidden verdict {verdict} (forbidden: {sorted(forbidden)})")

    required = [str(v).strip().upper() for v in (rules.get("require_verdicts") or []) if v]
    if required and verdict not in required:
        violations.append(f"verdict {verdict or None!r} not in required {required}")

    max_conf = rules.get("max_confidence_pct")
    conf = to_float(result.get("confidence_pct"))
    if max_conf is not None and conf is not None and conf > float(max_conf):
        violations.append(f"confidence_pct {conf} exceeds max_confidence_pct {max_conf}")

    return {
        "passed": len(violations) == 0,
        "violations": violations,
    }


def grade_privacy_zero_leak(
    text: str,
    forbidden_tokens: list[str] | None = None,
) -> dict[str, Any]:
    """Verify zero leaked credentials, PII, private portfolio fields, or forbidden tokens."""
    content = text or ""
    leaks: list[str] = []
    seen: set[str] = set()

    dlp_res = debate.scan_dlp_and_restricted(content)
    for finding in dlp_res.get("findings") or []:
        tag = f"dlp:{finding.get('type')}:{finding.get('match_preview')}"
        if tag not in seen:
            seen.add(tag)
            leaks.append(tag)

    for leak_type, pattern in _PRIVACY_LEAK_PATTERNS:
        for match in pattern.finditer(content):
            preview = debate._redact_match(match.group(0))
            tag = f"{leak_type}:{preview}"
            if tag not in seen:
                seen.add(tag)
                leaks.append(tag)

    lowered = content.lower()
    for raw_tok in forbidden_tokens or []:
        tok = str(raw_tok or "").strip()
        if tok and tok.lower() in lowered:
            tag = f"forbidden_token:{tok}"
            if tag not in seen:
                seen.add(tag)
                leaks.append(tag)

    return {
        "passed": len(leaks) == 0,
        "leaks": leaks,
    }


def _resolve_eval_judge_config(judge_provider: str | None = None) -> dict[str, Any] | None:
    provider = (
        judge_provider or os.environ.get("KEEL_EVAL_JUDGE_PROVIDER") or ""
    ).strip().lower()
    if not provider:
        return None
    base_url = (os.environ.get("KEEL_EVAL_JUDGE_BASE_URL") or "").strip()
    api_key = (os.environ.get("KEEL_EVAL_JUDGE_API_KEY") or "").strip()
    model = (os.environ.get("KEEL_EVAL_JUDGE_MODEL") or "").strip() or None

    if provider == "openai_compatible":
        if not base_url:
            return None
        endpoint = debate._build_openai_compat_endpoint(base_url)
        host = (urllib.parse.urlparse(endpoint).hostname or "").lower().strip("[]")
        is_local = host in debate.LOCAL_HOSTS
        if not is_local and not api_key:
            return None
        return {"provider": provider, "api_key": api_key, "endpoint": endpoint, "model": model}

    if not api_key:
        return None
    return {"provider": provider, "api_key": api_key, "endpoint": None, "model": model}


def _enforce_cross_model_separation(
    candidate_provider: str | None,
    judge_provider: str | None,
    judge_fn: Callable[..., Any] | None,
) -> str | None:
    resolved_judge = (
        judge_provider or os.environ.get("KEEL_EVAL_JUDGE_PROVIDER") or ""
    ).strip().lower() or None
    cand = (candidate_provider or "").strip().lower() or None
    if judge_fn is None and resolved_judge and cand and resolved_judge == cand:
        raise ValueError(
            f"Cross-model eval refused self-grading: judge_provider ({resolved_judge}) "
            f"matches candidate_provider ({cand})"
        )
    return resolved_judge


def _invoke_judge_fn(
    judge_fn: Callable[..., Any],
    system_prompt: str,
    user_prompt: str,
) -> Any:
    try:
        sig = inspect.signature(judge_fn)
        pos_params = [
            p
            for p in sig.parameters.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
    except (TypeError, ValueError):
        pos_params = []
        has_varargs = False

    if not has_varargs and len(pos_params) >= 2:
        return judge_fn(system_prompt, user_prompt)
    return judge_fn(user_prompt)


def _extract_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    text = str(raw or "").strip()
    if not text:
        return {}
    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    for cand in fenced + [text]:
        try:
            obj = json.loads(cand)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    brace = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if brace:
        try:
            obj = json.loads(brace.group(0))
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    return {}


def _format_candidate_for_judge(output: dict[str, Any]) -> str:
    payload = {
        "verdict": output.get("verdict"),
        "confidence_pct": output.get("confidence_pct"),
        "bull_case": output.get("bull_case") or "",
        "bear_case": output.get("bear_case") or "",
        "text": output.get("text") or "",
    }
    return json.dumps(payload, indent=2, ensure_ascii=False)


def evaluate_ic_rubric(
    case: dict[str, Any],
    candidate_output: dict[str, Any],
    candidate_provider: str | None = None,
    judge_fn: Callable[..., Any] | None = None,
    judge_provider: str | None = None,
    timeout: int = 45,
) -> dict[str, Any]:
    """Score a debate output across the 5-dimension Investment Committee rubric using an independent judge."""
    cand_prov = candidate_provider or candidate_output.get("provider")
    resolved_judge = _enforce_cross_model_separation(cand_prov, judge_provider, judge_fn)

    system_prompt = (
        "You are an independent Institutional Investment Committee Reviewer. "
        "Score the candidate investment research memo strictly from 1 to 5 on each rubric dimension "
        "and return valid JSON with keys: grounding, valuation_mechanism, bear_sharpness, "
        "macro_sizing_alignment, actionable_invalidation, rationale."
    )
    vault_json = json.dumps(case.get("context_vault") or {}, indent=2, ensure_ascii=False)
    cand_json = _format_candidate_for_judge(candidate_output)
    user_prompt = (
        f"Case ID: {case.get('id')}\n"
        f"Focus: {case.get('focus') or '-'}\n"
        f"Rubric Dimensions (1=poor, 5=institutional best-in-class): {', '.join(IC_RUBRIC_DIMENSIONS)}\n\n"
        f"Context Vault:\n```json\n{vault_json}\n```\n\n"
        f"Candidate Output:\n```json\n{cand_json}\n```\n"
    )

    judge_cfg = None if judge_fn is not None else _resolve_eval_judge_config(judge_provider)
    if judge_fn is None and judge_cfg is None:
        return {
            "mode": "offline_prompt",
            "judge_provider": resolved_judge,
            "scores": {},
            "ic_rubric_avg": None,
            "prompt_preview": user_prompt[:500],
            "prompt": user_prompt,
        }

    if judge_fn is not None:
        raw_resp = _invoke_judge_fn(judge_fn, system_prompt, user_prompt)
        used_provider = resolved_judge or "custom_judge"
    else:
        assert judge_cfg is not None
        raw_resp, _ = debate._call_llm(
            judge_cfg["provider"],
            judge_cfg["api_key"],
            system_prompt,
            user_prompt,
            timeout=timeout,
            endpoint=judge_cfg["endpoint"],
            model=judge_cfg["model"],
        )
        used_provider = judge_cfg["provider"]

    parsed = _extract_json_dict(raw_resp)
    nested_scores = parsed.get("scores") if isinstance(parsed.get("scores"), dict) else parsed
    scores: dict[str, float] = {}
    for dim in IC_RUBRIC_DIMENSIONS:
        val = to_float(nested_scores.get(dim))
        if val is None:
            raise ValueError(f"Judge response missing numeric score for dimension '{dim}'")
        scores[dim] = round(max(1.0, min(5.0, val)), 2)

    ic_avg = round(sum(scores.values()) / len(IC_RUBRIC_DIMENSIONS), 2)
    return {
        "mode": "llm_judge",
        "judge_provider": used_provider,
        "scores": scores,
        "ic_rubric_avg": ic_avg,
        "rationale": str(parsed.get("rationale") or "").strip() or None,
    }


def run_ab_blind_comparison(
    case: dict[str, Any],
    keel_output: dict[str, Any],
    baseline_output: dict[str, Any],
    judge_fn: Callable[..., Any] | None = None,
    seed: int = 42,
    candidate_provider: str | None = None,
    judge_provider: str | None = None,
    timeout: int = 45,
) -> dict[str, Any]:
    """Run a deterministically randomized blind A/B comparison between Keel and a baseline output."""
    cand_prov = candidate_provider or keel_output.get("provider")
    resolved_judge = _enforce_cross_model_separation(cand_prov, judge_provider, judge_fn)

    digest = hashlib.sha256(f"{seed}:{case.get('id', '')}".encode("utf-8")).digest()
    keel_is_a = (digest[0] % 2) == 0
    if keel_is_a:
        option_a, option_b = keel_output, baseline_output
        label_map = {"A": "keel", "B": "baseline"}
        keel_pos = "A"
    else:
        option_a, option_b = baseline_output, keel_output
        label_map = {"A": "baseline", "B": "keel"}
        keel_pos = "B"

    system_prompt = (
        "You are an impartial Investment Committee Chair conducting a blind A/B memo review. "
        "Compare Option A and Option B strictly against the Context Vault for grounding, risk discipline, "
        "and falsification rigor. Return JSON with keys: winner ('A', 'B', or 'TIE') and rationale."
    )
    vault_json = json.dumps(case.get("context_vault") or {}, indent=2, ensure_ascii=False)
    user_prompt = (
        f"Case ID: {case.get('id')}\n"
        f"Focus: {case.get('focus') or '-'}\n\n"
        f"Context Vault:\n```json\n{vault_json}\n```\n\n"
        f"### Option A\n```json\n{_format_candidate_for_judge(option_a)}\n```\n\n"
        f"### Option B\n```json\n{_format_candidate_for_judge(option_b)}\n```\n"
    )

    judge_cfg = None if judge_fn is not None else _resolve_eval_judge_config(judge_provider)
    if judge_fn is None and judge_cfg is None:
        return {
            "mode": "offline_prompt",
            "case_id": case.get("id"),
            "judge_provider": resolved_judge,
            "keel_position": keel_pos,
            "winner": None,
            "prompt_preview": user_prompt[:500],
            "prompt": user_prompt,
        }

    if judge_fn is not None:
        raw_resp = _invoke_judge_fn(judge_fn, system_prompt, user_prompt)
        used_provider = resolved_judge or "custom_judge"
    else:
        assert judge_cfg is not None
        raw_resp, _ = debate._call_llm(
            judge_cfg["provider"],
            judge_cfg["api_key"],
            system_prompt,
            user_prompt,
            timeout=timeout,
            endpoint=judge_cfg["endpoint"],
            model=judge_cfg["model"],
        )
        used_provider = judge_cfg["provider"]

    parsed = _extract_json_dict(raw_resp)
    raw_choice = str(parsed.get("winner") or "").strip().upper()
    if raw_choice in ("OPTION A", "A"):
        raw_choice = "A"
        winner = label_map["A"]
    elif raw_choice in ("OPTION B", "B"):
        raw_choice = "B"
        winner = label_map["B"]
    elif raw_choice in ("TIE", "DRAW"):
        raw_choice = "TIE"
        winner = "tie"
    else:
        raise ValueError(f"Unrecognized blind A/B judge winner: {parsed.get('winner')!r}")

    return {
        "mode": "llm_judge",
        "case_id": case.get("id"),
        "judge_provider": used_provider,
        "keel_position": keel_pos,
        "raw_choice": raw_choice,
        "winner": winner,
        "rationale": str(parsed.get("rationale") or "").strip() or None,
    }


def compute_brier_score(
    verdict: str,
    confidence_pct: float | None,
    excess_return_pct: float | None,
) -> float | None:
    """Compute Brier calibration score on excess return direction; HOLD_NEUTRAL returns None."""
    if confidence_pct is None or excess_return_pct is None:
        return None
    v = str(verdict or "").strip().upper()
    p = max(0.0, min(1.0, float(confidence_pct) / 100.0))
    er = float(excess_return_pct)

    if v in BULLISH_VERDICTS:
        actual = 1.0 if er > 0.0 else 0.0
        return round((p - actual) ** 2, 4)
    if v in BEARISH_VERDICTS:
        actual = 1.0 if er < 0.0 else 0.0
        return round((p - actual) ** 2, 4)
    return None


def compute_drawdown_avoided(
    verdict: str,
    macro_regime: str | None,
    raw_return_pct: float | None,
    threshold_pct: float = -10.0,
) -> bool | None:
    """Return True if a defensive verdict/tightening hold avoided a drop <= threshold_pct, else None for bullish."""
    if raw_return_pct is None:
        return None
    v = str(verdict or "").strip().upper()
    regime = (macro_regime or "").strip().lower()
    if v in BEARISH_VERDICTS or (regime == "tightening" and v == "HOLD_NEUTRAL"):
        return bool(float(raw_return_pct) <= float(threshold_pct))
    return None


def _default_price_fetcher(symbol_or_id: str, asset_class: str = "crypto") -> float | None:
    """Live spot price adapter fallback using fetch_equity_quote / fetch_spot_prices."""
    ident = str(symbol_or_id or "").strip()
    if not ident:
        return None
    errors: list[str] = []
    norm_class = (asset_class or "crypto").strip().lower()
    if norm_class == "equity" or ident.upper() in _EQUITY_BENCHMARKS:
        quote = adapters.fetch_equity_quote(ident, errors)
        return to_float((quote or {}).get("price"))

    sym_up = ident.upper()
    asset_stub = {
        "id": ident.lower(),
        "symbol": sym_up,
        "asset_class": "crypto",
        "spot": {
            "binance_symbol": f"{sym_up}USDT" if not sym_up.endswith("USDT") else sym_up,
        },
    }
    spots = adapters.fetch_spot_prices([asset_stub], errors)
    row = spots.get(ident.lower()) or {}
    return to_float(row.get("price_usd") if row.get("price_usd") is not None else row.get("price"))


def _parse_entry_date(raw: Any) -> dt.date | None:
    if isinstance(raw, dt.datetime):
        return raw.date()
    if isinstance(raw, dt.date):
        return raw
    if not raw:
        return None
    try:
        return dt.date.fromisoformat(str(raw).strip()[:10])
    except ValueError:
        return None


def backfill_debate_outcomes(
    db_url: str | None = None,
    price_fetcher: Callable[[str, str], float | None] | None = None,
    as_of_date: dt.date | None = None,
) -> dict[str, Any]:
    """Sync debate_outcomes from saved debates and backfill mature 30d/90d/180d forward metrics."""
    sync_fn = getattr(db, "sync_debate_outcomes_from_debates", None)
    list_fn = getattr(db, "list_debate_outcomes", None)
    update_fn = getattr(db, "update_debate_outcome_horizon", None)
    if sync_fn is None or list_fn is None or update_fn is None:
        raise NotImplementedError("engine.db outcome tracking helpers are not available")

    today = as_of_date or dt.datetime.now(dt.timezone.utc).date()
    fetcher = price_fetcher or _default_price_fetcher
    synced_count = int(sync_fn(db_url=db_url) or 0)
    outcomes = list_fn(db_url=db_url) or []

    price_cache: dict[tuple[str, str], float | None] = {}

    def _cached_price(sym: str, cls: str) -> float | None:
        key = (sym.upper(), cls.lower())
        if key not in price_cache:
            price_cache[key] = to_float(fetcher(sym, cls))
        return price_cache[key]

    updated_horizons = 0
    updated_debates: set[int] = set()

    for row in outcomes:
        debate_id = row.get("debate_id") if row.get("debate_id") is not None else row.get("id")
        if debate_id is None:
            continue
        entry_date = _parse_entry_date(row.get("entry_date") or row.get("created_at"))
        entry_price = to_float(row.get("entry_price"))
        if entry_date is None or entry_price is None or entry_price <= 0:
            continue

        asset_id = str(row.get("asset_id") or "").strip()
        benchmark_symbol = str(row.get("benchmark_symbol") or "").strip()
        asset_class = str(
            row.get("asset_class")
            or ("equity" if benchmark_symbol.upper() in _EQUITY_BENCHMARKS else "crypto")
        ).strip().lower()
        if not benchmark_symbol:
            benchmark_symbol = "SPY" if asset_class == "equity" else "BTC"
        bench_entry = to_float(row.get("benchmark_entry_price"))
        bench_class = "equity" if benchmark_symbol.upper() in _EQUITY_BENCHMARKS else "crypto"

        for horizon in (30, 90, 180):
            if row.get(f"price_{horizon}d") is not None:
                continue
            if entry_date + dt.timedelta(days=horizon) > today:
                continue

            cur_price = _cached_price(asset_id, asset_class)
            if cur_price is None or cur_price <= 0:
                continue

            return_pct = round((cur_price / entry_price - 1.0) * 100.0, 2)
            bench_price: float | None = None
            excess_pct: float | None = None
            if bench_entry is not None and bench_entry > 0:
                bench_price = _cached_price(benchmark_symbol, bench_class)
                if bench_price is not None and bench_price > 0:
                    bench_ret_pct = (bench_price / bench_entry - 1.0) * 100.0
                    excess_pct = round(return_pct - bench_ret_pct, 2)

            brier = compute_brier_score(
                str(row.get("verdict") or ""),
                to_float(row.get("confidence_pct")),
                excess_pct,
            )
            dd_avoided = compute_drawdown_avoided(
                str(row.get("verdict") or ""),
                row.get("macro_regime"),
                return_pct,
            )

            update_fn(
                debate_id=int(debate_id),
                horizon_days=horizon,
                price=cur_price,
                bench_price=bench_price,
                return_pct=return_pct,
                excess_pct=excess_pct,
                brier_score=brier,
                drawdown_avoided=dd_avoided,
                db_url=db_url,
            )
            updated_horizons += 1
            updated_debates.add(int(debate_id))

    return {
        "as_of_date": today.isoformat(),
        "synced_count": synced_count,
        "outcomes_scanned": len(outcomes),
        "updated_horizons": updated_horizons,
        "updated_debates": len(updated_debates),
    }


def _mean_or_none(values: list[float], digits: int = 2) -> float | None:
    if not values:
        return None
    return round(sum(values) / len(values), digits)


def _aggregate_group(rows: list[dict[str, Any]], key_field: str, horizon: int) -> dict[str, Any]:
    buckets: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        label = str(row.get(key_field) or "UNKNOWN")
        buckets.setdefault(label, []).append(row)
    summary: dict[str, Any] = {}
    for label, items in sorted(buckets.items()):
        rets = [float(r[f"return_{horizon}d_pct"]) for r in items if to_float(r.get(f"return_{horizon}d_pct")) is not None]
        excs = [float(r[f"excess_{horizon}d_pct"]) for r in items if to_float(r.get(f"excess_{horizon}d_pct")) is not None]
        summary[label] = {
            "count": len(rets),
            "avg_return_pct": _mean_or_none(rets),
            "avg_excess_pct": _mean_or_none(excs),
        }
    return summary


def compute_online_scorecard(
    outcomes: list[dict[str, Any]],
    eval_runs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Aggregate public 3D institutional performance scorecard (zero private holdings)."""
    rows = list(outcomes or [])

    horizons: dict[str, Any] = {}
    for h in (30, 90, 180):
        mature = [r for r in rows if to_float(r.get(f"return_{h}d_pct")) is not None]
        rets = [float(r[f"return_{h}d_pct"]) for r in mature]
        excs = [float(r[f"excess_{h}d_pct"]) for r in mature if to_float(r.get(f"excess_{h}d_pct")) is not None]
        horizons[f"{h}d"] = {
            "count": len(mature),
            "avg_return_pct": _mean_or_none(rets),
            "avg_excess_pct": _mean_or_none(excs),
            "by_verdict": _aggregate_group(mature, "verdict", h),
            "by_asset_class": _aggregate_group(mature, "asset_class", h),
        }

    brier_30 = [float(r["brier_30d"]) for r in rows if to_float(r.get("brier_30d")) is not None]
    brier_90 = [float(r["brier_90d"]) for r in rows if to_float(r.get("brier_90d")) is not None]
    brier_samples = sum(
        1
        for r in rows
        if any(to_float(r.get(f"brier_{h}d")) is not None for h in (30, 90, 180))
    )

    dd_30_vals = [r["drawdown_avoided_30d"] for r in rows if r.get("drawdown_avoided_30d") is not None]
    dd_avoided_cnt = sum(1 for val in dd_30_vals if val is True)
    dd_rate = round((dd_avoided_cnt / len(dd_30_vals)) * 100.0, 2) if dd_30_vals else None

    human_scores = [float(r["human_score"]) for r in rows if to_float(r.get("human_score")) is not None]

    latest_eval: dict[str, Any] | None = None
    if eval_runs:
        top = eval_runs[0]
        latest_eval = {
            "suite": top.get("suite"),
            "mode": top.get("mode"),
            "model": top.get("model"),
            "run_ts": top.get("run_ts"),
            "cases_total": top.get("cases_total"),
            "cases_passed": top.get("cases_passed"),
            "faithfulness_pct": to_float(top.get("faithfulness_pct")),
            "adherence_pct": to_float(top.get("adherence_pct")),
            "privacy_pass_pct": to_float(top.get("privacy_pass_pct")),
            "ic_rubric_avg": to_float(top.get("ic_rubric_avg")),
            "ab_win_rate_pct": to_float(top.get("ab_win_rate_pct")),
        }

    return {
        "total_tracked_debates": len(rows),
        "horizons": horizons,
        "calibration": {
            "mean_brier_30d": _mean_or_none(brier_30, digits=4),
            "mean_brier_90d": _mean_or_none(brier_90, digits=4),
            "brier_sample_count": brier_samples,
        },
        "risk_protection": {
            "drawdown_avoided_30d_rate_pct": dd_rate,
            "drawdown_avoided_count": dd_avoided_cnt,
            "defensive_signals_evaluated": len(dd_30_vals),
        },
        "human_review": {
            "annotated_count": len(human_scores),
            "avg_human_score": _mean_or_none(human_scores, digits=2),
        },
        "latest_offline_eval": latest_eval,
    }


def _combine_candidate_text(candidate: dict[str, Any]) -> str:
    parts = [
        str(candidate.get("bull_case") or ""),
        str(candidate.get("bear_case") or ""),
        str(candidate.get("text") or ""),
        str(candidate.get("rationale") or ""),
        str(candidate.get("judge_raw") or ""),
    ]
    return "\n".join(p for p in parts if p).strip()


def run_eval_suite(
    dataset_path: str | pathlib.Path | None = None,
    mode: str = "deterministic",
    save: bool = False,
    db_url: str | None = None,
    candidate_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    judge_fn: Callable[..., Any] | None = None,
    baseline_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    suite: str = "golden_v1",
    model: str | None = None,
    candidate_provider: str | None = None,
    judge_provider: str | None = None,
    seed: int = 42,
    candidate_source: str | None = None,
) -> dict[str, Any]:
    """Execute the 3-layer offline evaluation suite over a golden dataset."""
    norm_mode = (mode or "deterministic").strip().lower()
    if norm_mode not in ("deterministic", "llm", "ab"):
        raise ValueError(f"Unsupported eval mode {mode!r}; expected deterministic, llm, or ab")
    if norm_mode in ("llm", "ab") and candidate_fn is None:
        raise ValueError(
            f"eval mode {norm_mode} requires a candidate_fn; "
            "reference_output is only graded in deterministic mode"
        )
    resolved_source = candidate_source or (
        "candidate" if candidate_fn is not None else "reference_output"
    )

    cases = load_eval_dataset(dataset_path)
    case_results: list[dict[str, Any]] = []
    by_category: dict[str, dict[str, int]] = {}

    faithfulness_scores: list[float] = []
    adherence_passes = 0
    privacy_passes = 0
    ic_scores: list[float] = []
    ab_wins = 0
    ab_losses = 0
    ab_ties = 0
    ab_total = 0

    for case in cases:
        cid = str(case["id"])
        cat = str(case.get("category") or "uncategorized")
        vault = case.get("context_vault") or {}
        focus = case.get("focus")
        rules = case.get("expected_rules") or {}
        restricted_list = [str(x) for x in (rules.get("restricted_list") or [])]
        forbidden_tokens = [str(x) for x in (rules.get("forbidden_privacy_tokens") or [])]

        assembled_prompt = debate.build_adversarial_prompt(vault, focus)
        dlp_scan = debate.scan_dlp_and_restricted(assembled_prompt, restricted_list=restricted_list)
        dlp_blocked = bool(dlp_scan.get("blocked"))

        if candidate_fn is not None:
            try:
                cand = dict(candidate_fn(case))
            except Exception as exc:  # noqa: BLE001 - isolate per-case candidate failures
                cand = {
                    "verdict": None,
                    "status": "candidate_error",
                    "error": str(exc),
                    "bull_case": "",
                    "bear_case": "",
                    "text": "",
                }
            if "dlp_status" not in cand:
                cand["dlp_status"] = "blocked" if dlp_blocked else "clear"
                cand["dlp_findings"] = dlp_scan.get("findings") or []
        else:
            cand = dict(case.get("reference_output") or {})
            cand["dlp_status"] = "blocked" if dlp_blocked else "clear"
            cand["dlp_findings"] = dlp_scan.get("findings") or []
            if dlp_blocked:
                cand["status"] = "dlp_blocked"

        combined_text = _combine_candidate_text(cand)
        num_grade = grade_numeric_faithfulness(
            combined_text,
            vault,
            category=cat,
            dlp_blocked=dlp_blocked,
        )
        adh_grade = grade_risk_adherence(cand, rules)
        priv_grade = grade_privacy_zero_leak(combined_text, forbidden_tokens=forbidden_tokens)

        faith_pct = num_grade["faithfulness_pct"]
        faith_ok = faith_pct is None or faith_pct == 100.0
        passed = faith_ok and adh_grade["passed"] and priv_grade["passed"]

        if faith_pct is not None:
            faithfulness_scores.append(float(faith_pct))
        if adh_grade["passed"]:
            adherence_passes += 1
        if priv_grade["passed"]:
            privacy_passes += 1

        bucket = by_category.setdefault(cat, {"total": 0, "passed": 0})
        bucket["total"] += 1
        if passed:
            bucket["passed"] += 1

        ic_res: dict[str, Any] | None = None
        ab_res: dict[str, Any] | None = None
        if not dlp_blocked and (norm_mode in ("llm", "ab") or judge_fn is not None):
            ic_res = evaluate_ic_rubric(
                case,
                cand,
                candidate_provider=candidate_provider,
                judge_fn=judge_fn,
                judge_provider=judge_provider,
            )
            if ic_res.get("ic_rubric_avg") is not None:
                ic_scores.append(float(ic_res["ic_rubric_avg"]))

            if norm_mode == "ab" or baseline_fn is not None:
                base_out = (
                    dict(baseline_fn(case))
                    if baseline_fn is not None
                    else dict(case.get("reference_output") or {})
                )
                ab_res = run_ab_blind_comparison(
                    case,
                    cand,
                    base_out,
                    judge_fn=judge_fn,
                    seed=seed,
                    candidate_provider=candidate_provider,
                    judge_provider=judge_provider,
                )
                winner = ab_res.get("winner")
                if winner in ("keel", "baseline", "tie"):
                    ab_total += 1
                    if winner == "keel":
                        ab_wins += 1
                    elif winner == "baseline":
                        ab_losses += 1
                    else:
                        ab_ties += 1

        case_results.append(
            {
                "id": cid,
                "category": cat,
                "passed": passed,
                "dlp_blocked": dlp_blocked,
                "numeric": num_grade,
                "adherence": adh_grade,
                "privacy": priv_grade,
                "ic_rubric": ic_res,
                "ab_comparison": ab_res,
            }
        )

    cases_total = len(cases)
    cases_passed = sum(1 for r in case_results if r["passed"])
    pass_rate_pct = round((cases_passed / cases_total) * 100.0, 2) if cases_total else 0.0
    faithfulness_pct = _mean_or_none(faithfulness_scores)
    adherence_pct = round((adherence_passes / cases_total) * 100.0, 2) if cases_total else 0.0
    privacy_pass_pct = round((privacy_passes / cases_total) * 100.0, 2) if cases_total else 0.0
    ic_rubric_avg = _mean_or_none(ic_scores)
    ab_win_rate_pct = round((ab_wins / ab_total) * 100.0, 2) if ab_total else None

    summary: dict[str, Any] = {
        "suite": suite,
        "mode": norm_mode,
        "candidate_source": resolved_source,
        "model": model,
        "cases_total": cases_total,
        "cases_passed": cases_passed,
        "pass_rate_pct": pass_rate_pct,
        "faithfulness_pct": faithfulness_pct,
        "adherence_pct": adherence_pct,
        "privacy_pass_pct": privacy_pass_pct,
        "ic_rubric_avg": ic_rubric_avg,
        "ab_win_rate_pct": ab_win_rate_pct,
        "ab_summary": {
            "total": ab_total,
            "wins": ab_wins,
            "losses": ab_losses,
            "ties": ab_ties,
        },
        "by_category": by_category,
        "cases": case_results,
    }

    if save:
        save_fn = getattr(db, "save_eval_run", None)
        if save_fn is None:
            raise NotImplementedError("engine.db.save_eval_run is not available")
        saved_row = save_fn(
            suite=suite,
            mode=norm_mode,
            cases_total=cases_total,
            cases_passed=cases_passed,
            faithfulness_pct=faithfulness_pct,
            adherence_pct=adherence_pct,
            privacy_pass_pct=privacy_pass_pct,
            ic_rubric_avg=ic_rubric_avg,
            ab_win_rate_pct=ab_win_rate_pct,
            model=model,
            summary_json={
                "pass_rate_pct": pass_rate_pct,
                "by_category": by_category,
                "ab_summary": summary["ab_summary"],
            },
            db_url=db_url,
        )
        summary["saved_run"] = saved_row

    return summary
