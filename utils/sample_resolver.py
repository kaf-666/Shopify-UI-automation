"""Direct-sample plans, candidate pools and bounded health resolution.

Configuration parsing is browser-free so the site validator and runtime runner
share one interpretation of ``pages.product.full_samples``.  Runtime health
probing lives in the runner; this module only orchestrates candidate order and
turns explicit HEALTH failures into fallbacks.  Access/transport/runtime errors
are never caught here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Optional
from urllib.parse import urlsplit

from utils.errors import sanitize_message


@dataclass(frozen=True)
class SampleCandidate:
    url: str
    option_profile_name: str = ""
    option_profile: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SamplePlan:
    slot: int
    option_model: str
    candidates: tuple[SampleCandidate, ...]

    @property
    def primary(self) -> SampleCandidate:
        return self.candidates[0]


class SampleHealthError(Exception):
    """One candidate is unhealthy for a DATA/sample reason; try the next one."""

    def __init__(self, code: str, detail: str = ""):
        self.code = str(code or "SAMPLE_UNHEALTHY")
        self.detail = sanitize_message(detail or "")
        super().__init__(self.code + (f" {self.detail}" if self.detail else ""))


class SampleResolutionError(RuntimeError):
    """All candidates for one slot failed explicit health checks."""

    category = "SAMPLE_UNAVAILABLE"

    def __init__(self, category: str, failures: Iterable[dict[str, Any]]):
        self.category = str(category or "SAMPLE_UNAVAILABLE")
        self.failures = tuple(dict(item) for item in failures)
        codes = ",".join(
            str(item.get("reason") or "UNKNOWN") for item in self.failures
        )
        super().__init__(
            f"{self.category} candidates={len(self.failures)} reasons={codes or 'NONE'}"
        )


@dataclass(frozen=True)
class ResolvedSample:
    slot: int
    option_model: str
    url: str
    option_profile_name: str
    option_profile: Mapping[str, Any]
    candidate_index: int
    candidate_count: int
    fallback_used: bool
    failures: tuple[dict[str, Any], ...] = ()
    probe: Mapping[str, Any] = field(default_factory=dict)

    @property
    def url_path(self) -> str:
        return _safe_url_path(self.url)

    def to_metadata(self) -> dict[str, Any]:
        """Return bounded, query-free runtime metadata for artifacts."""
        return {
            "slot": self.slot,
            "option_model": self.option_model,
            "candidate_index": self.candidate_index + 1,
            "candidate_count": self.candidate_count,
            "fallback_used": self.fallback_used,
            "url_path": self.url_path,
            "option_profile": self.option_profile_name or None,
            "fallbacks": [dict(item) for item in self.failures],
            "probe": dict(self.probe),
        }


def _safe_url_path(url: str) -> str:
    try:
        return urlsplit(str(url or "")).path or "/"
    except ValueError:
        return "/"


def _profiles(product: Mapping[str, Any]) -> Mapping[str, Any]:
    profiles = product.get("option_profiles") or {}
    return profiles if isinstance(profiles, Mapping) else {}


def _candidate_url(item: Any) -> tuple[str, str]:
    if isinstance(item, str):
        return item.strip(), ""
    if not isinstance(item, Mapping):
        raise ValueError("sample candidate must be a mapping or URL string")
    return str(item.get("url") or "").strip(), str(
        item.get("option_profile") or ""
    ).strip()


def _candidate(url: str, profile_name: str, profiles: Mapping[str, Any], *, default_profile: str) -> SampleCandidate:
    resolved_name = profile_name or default_profile
    profile = profiles.get(resolved_name) if resolved_name else None
    if resolved_name and not isinstance(profile, Mapping):
        raise ValueError(f"unknown option_profile: {resolved_name}")
    return SampleCandidate(
        url=url,
        option_profile_name=resolved_name,
        option_profile=dict(profile or {}),
    )


def parse_full_sample_plans(site_config: Mapping[str, Any]) -> list[SamplePlan]:
    """Parse primary + candidate URLs into deterministic per-slot plans.

    Accepted shapes are the validated Full profile (2-3 unique slots, optional
    ``candidates`` lists) and the historical test-fixture fallback derived from
    ``direct_urls`` / ``url`` with ``option_model="legacy"``.
    """
    pages = site_config.get("pages") if isinstance(site_config, Mapping) else None
    product = (pages or {}).get("product") if isinstance(pages, Mapping) else None
    if not isinstance(product, Mapping):
        return []
    profiles = _profiles(product)
    raw = product.get("full_samples")
    if isinstance(raw, (list, tuple)) and raw:
        plans: list[SamplePlan] = []
        slots: list[int] = []
        seen_urls: set[str] = set()
        for index, item in enumerate(raw):
            if not isinstance(item, Mapping):
                raise ValueError(f"full_samples[{index}] must be a mapping")
            slot = int(item.get("slot") or 0)
            url = str(item.get("url") or "").strip()
            if slot not in (1, 2, 3) or not url:
                raise ValueError("full_samples entries require slot 1..3 and url")
            option_model = str(item.get("option_model") or "unknown").strip() or "unknown"
            primary_profile = str(item.get("option_profile") or "").strip()
            candidates_raw = item.get("candidates")
            if candidates_raw is None:
                candidates_raw = []
            if not isinstance(candidates_raw, (list, tuple)):
                raise ValueError(f"full_samples[{index}].candidates must be a list")
            candidates: list[SampleCandidate] = []
            primary = _candidate(url, primary_profile, profiles, default_profile="")
            candidates.append(primary)
            seen_urls.add(url)
            for raw_candidate in candidates_raw:
                candidate_url, candidate_profile = _candidate_url(raw_candidate)
                if not candidate_url:
                    raise ValueError(f"full_samples[{index}].candidates url is required")
                if candidate_url in seen_urls:
                    raise ValueError("full_samples contains duplicate URLs")
                seen_urls.add(candidate_url)
                candidates.append(
                    _candidate(
                        candidate_url,
                        candidate_profile,
                        profiles,
                        default_profile=primary_profile,
                    )
                )
            if slot in slots:
                raise ValueError("full_samples contains duplicate slots")
            slots.append(slot)
            plans.append(
                SamplePlan(
                    slot=slot,
                    option_model=option_model,
                    candidates=tuple(candidates),
                )
            )
        plans.sort(key=lambda plan: plan.slot)
        if len(plans) not in (2, 3):
            raise ValueError("full_samples must contain 2 or 3 unique samples")
        return plans

    # Historical fixture/tool compatibility.  Formal Full profiles are
    # validated to always provide full_samples before reaching this parser.
    direct_raw = product.get("direct_urls")
    if isinstance(direct_raw, (list, tuple)) and direct_raw:
        urls = [str(item).strip() for item in direct_raw if str(item).strip()]
    else:
        single = str(product.get("url") or "").strip()
        urls = [single] if single else []
    if len(urls) == 2:
        slots = (1, 3)
    elif len(urls) == 3:
        slots = (1, 2, 3)
    else:
        return []
    plans = []
    for slot, url in zip(slots, urls):
        candidate = SampleCandidate(url=url, option_profile_name="", option_profile={})
        plans.append(
            SamplePlan(slot=slot, option_model="legacy", candidates=(candidate,))
        )
    return plans


def full_sample_dicts(site_config: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return the legacy primary-sample dicts consumed by existing runner UI."""
    return [
        {
            "slot": plan.slot,
            "url": plan.primary.url,
            "option_model": plan.option_model,
            "option_profile": dict(plan.primary.option_profile),
            "option_profile_name": plan.primary.option_profile_name,
            "candidate_count": len(plan.candidates),
        }
        for plan in parse_full_sample_plans(site_config)
    ]


class SampleResolver:
    """Try a plan's healthy candidates in order with an explicit outcome hook."""

    def __init__(self, *, max_attempts: Optional[int] = None):
        self.max_attempts = max_attempts

    def resolve(
        self,
        plan: SamplePlan,
        probe: Callable[[SamplePlan, SampleCandidate, int, int], Optional[Mapping[str, Any]]],
    ) -> ResolvedSample:
        candidates = list(plan.candidates)
        if self.max_attempts is not None:
            candidates = candidates[: max(1, int(self.max_attempts))]
        failures: list[dict[str, Any]] = []
        for index, candidate in enumerate(candidates):
            try:
                result = probe(plan, candidate, index, len(candidates))
            except SampleHealthError as exc:
                failures.append(
                    {
                        "candidate_index": index + 1,
                        "url_path": _safe_url_path(candidate.url),
                        "reason": exc.code,
                    }
                )
                continue
            return ResolvedSample(
                slot=plan.slot,
                option_model=plan.option_model,
                url=candidate.url,
                option_profile_name=candidate.option_profile_name,
                option_profile=dict(candidate.option_profile),
                candidate_index=index,
                candidate_count=len(candidates),
                fallback_used=index > 0 or bool(failures),
                failures=tuple(failures),
                probe=dict(result or {}),
            )
        category = "SAMPLE_UNAVAILABLE"
        if failures and all(item.get("reason") == "NO_PURCHASABLE_VARIANT" for item in failures):
            category = "NO_PURCHASABLE_VARIANT"
        raise SampleResolutionError(category, failures)
