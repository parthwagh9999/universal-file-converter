"""Fidelity-aware multi-stage conversion graph pathfinder."""

from __future__ import annotations

import heapq
from typing import Iterable

from core.models import (
    ConversionObjective,
    ConversionPlan,
    ConversionRoute,
    EngineStatus,
    FidelityLevel,
)
from core.registry import AdapterRegistry


class ConversionGraph:
    """Finds optimal single-step or multi-step conversion paths between formats.

    Path selection obeys cumulative fidelity degradation rules:
    1. Highest cumulative fidelity wins (`LOSSLESS` > `HIGH_FIDELITY` > `LOSSY` > `PARTIAL`).
    2. Among equal-fidelity paths, fewer hops (direct routes) and lower total cost win.
    3. Multi-step paths obey `FidelityLevel.combine()` and cap steps (`max_steps`).
    """

    def __init__(self, registry: AdapterRegistry) -> None:
        self._registry = registry

    def find_best_plan(
        self,
        source_ext: str,
        target_ext: str,
        engine_statuses: dict[str, EngineStatus] | None = None,
        objective: ConversionObjective = ConversionObjective.PRESERVE_VISUAL,
        prefer_lossless: bool = True,
        preferred_engine: str | None = None,
        allow_multi_step: bool = True,
        max_steps: int = 3,
    ) -> ConversionPlan:
        """Compute the optimal conversion plan from `source_ext` to `target_ext`."""
        src = self._registry.resolve_extension(source_ext)
        dst = self._registry.resolve_extension(target_ext)

        if src == dst:
            return ConversionPlan(
                source_ext=src,
                target_ext=dst,
                steps=(),
                overall_fidelity=FidelityLevel.LOSSLESS,
                total_cost=0.0,
                warnings=[],
                preserves=["all"],
                drops=[],
                is_available=True,
            )

        max_hops = 1 if not allow_multi_step else max(1, max_steps)

        # First search only currently-available routes
        plan = self._dijkstra_search(
            src=src,
            dst=dst,
            engine_statuses=engine_statuses,
            available_only=True,
            objective=objective,
            prefer_lossless=prefer_lossless,
            preferred_engine=preferred_engine,
            max_hops=max_hops,
        )
        if plan is not None:
            return plan

        # Fall back to all implemented routes to explain missing engine cleanly
        theoretical = self._dijkstra_search(
            src=src,
            dst=dst,
            engine_statuses=engine_statuses,
            available_only=False,
            objective=objective,
            prefer_lossless=prefer_lossless,
            preferred_engine=preferred_engine,
            max_hops=max_hops,
        )
        if theoretical is not None:
            missing_engines = sorted(
                {
                    step.required_engine
                    for step in theoretical.steps
                    if step.required_engine
                    and engine_statuses is not None
                    and not (engine_statuses.get(step.required_engine) and engine_statuses[step.required_engine].available)
                }
            )
            reason = (
                f"Required engine(s) not available: {', '.join(missing_engines)}"
                if missing_engines
                else "No currently available engine for this route."
            )
            theoretical.is_available = False
            theoretical.unavailable_reason = reason
            return theoretical

        return ConversionPlan(
            source_ext=src,
            target_ext=dst,
            steps=(),
            overall_fidelity=FidelityLevel.UNSUPPORTED,
            total_cost=float("inf"),
            is_available=False,
            unavailable_reason=f"No conversion route exists from .{src} to .{dst}.",
        )

    def find_candidate_plans(
        self,
        source_ext: str,
        target_ext: str,
        engine_statuses: dict[str, EngineStatus] | None = None,
        objective: ConversionObjective = ConversionObjective.PRESERVE_VISUAL,
        max_steps: int = 2,
        limit: int = 5,
    ) -> list[ConversionPlan]:
        """Return multiple candidate routes (e.g., different engines or 1-step vs 2-step)."""
        src = self._registry.resolve_extension(source_ext)
        dst = self._registry.resolve_extension(target_ext)
        candidates: list[ConversionPlan] = []

        # Direct routes first
        for route in self._registry.get_routes_from(src, engine_statuses, available_only=True):
            if route.target_ext == dst:
                candidates.append(self._build_plan(src, dst, (route,), True))

        # 2-step routes if needed or for alternatives
        if max_steps >= 2:
            for r1 in self._registry.get_routes_from(src, engine_statuses, available_only=True):
                if r1.target_ext in (src, dst):
                    continue
                for r2 in self._registry.get_routes_from(r1.target_ext, engine_statuses, available_only=True):
                    if r2.target_ext == dst:
                        candidates.append(self._build_plan(src, dst, (r1, r2), True))

        def sort_key(p: ConversionPlan) -> tuple[int, int, float]:
            fid_rank = p.overall_fidelity.rank
            # Objective boost if every step supports the objective
            obj_penalty = 0 if all((not s.supports_objectives) or (objective in s.supports_objectives) for s in p.steps) else 1
            return (fid_rank, len(p.steps) + obj_penalty, p.total_cost)

        candidates.sort(key=sort_key)
        deduped: list[ConversionPlan] = []
        seen_sigs: set[tuple[tuple[str, str, str], ...]] = set()
        for c in candidates:
            sig = tuple((s.source_ext, s.target_ext, s.engine_name) for s in c.steps)
            if sig not in seen_sigs:
                seen_sigs.add(sig)
                deduped.append(c)
            if len(deduped) >= limit:
                break
        return deduped

    def _dijkstra_search(
        self,
        src: str,
        dst: str,
        engine_statuses: dict[str, EngineStatus] | None,
        available_only: bool,
        objective: ConversionObjective,
        prefer_lossless: bool,
        preferred_engine: str | None,
        max_hops: int,
    ) -> ConversionPlan | None:
        # State: (fidelity_rank, hop_count, adjusted_cost, counter, current_ext, path_tuple)
        counter = 0
        start_rank = FidelityLevel.LOSSLESS.rank
        pq: list[tuple[int, int, float, int, str, tuple[ConversionRoute, ...]]] = [
            (start_rank, 0, 0.0, counter, src, ())
        ]
        # Track best (fidelity_rank, hop_count, cost) reached per (ext, hops)
        best_seen: dict[tuple[str, int], tuple[int, float]] = {(src, 0): (start_rank, 0.0)}

        while pq:
            fid_rank, hops, cost, _, current, path = heapq.heappop(pq)
            if current == dst and hops > 0:
                return self._build_plan(src, dst, path, available_only)

            if hops >= max_hops:
                continue

            visited_exts = {src} | {step.target_ext for step in path}
            routes = self._registry.get_routes_from(
                current,
                engine_statuses=engine_statuses,
                available_only=available_only,
            )

            for route in routes:
                if route.target_ext in visited_exts:
                    continue

                prev_fid = self._path_fidelity(path)
                new_fid = FidelityLevel.combine(prev_fid, route.fidelity)
                # Penalize multi-hop HIGH_FIDELITY chains slightly toward LOSSY if >=3 hops
                if hops >= 2 and new_fid == FidelityLevel.HIGH_FIDELITY and route.fidelity == FidelityLevel.HIGH_FIDELITY:
                    new_fid = FidelityLevel.LOSSY

                new_rank = new_fid.rank if prefer_lossless else min(new_fid.rank, 2)
                step_cost = self._score_step(route, objective, preferred_engine)
                new_cost = cost + step_cost
                new_hops = hops + 1

                state_key = (route.target_ext, new_hops)
                prev_best = best_seen.get(state_key)
                if prev_best is not None and prev_best <= (new_rank, new_cost):
                    continue
                best_seen[state_key] = (new_rank, new_cost)

                counter += 1
                heapq.heappush(
                    pq,
                    (new_rank, new_hops, new_cost, counter, route.target_ext, (*path, route)),
                )

        return None

    @staticmethod
    def _path_fidelity(path: Iterable[ConversionRoute]) -> FidelityLevel:
        fid = FidelityLevel.LOSSLESS
        for step in path:
            fid = FidelityLevel.combine(fid, step.fidelity)
        return fid

    @staticmethod
    def _score_step(
        route: ConversionRoute,
        objective: ConversionObjective,
        preferred_engine: str | None,
    ) -> float:
        score = max(0.01, float(route.cost))
        # Higher priority -> lower cost
        score += max(0.0, (200 - route.priority) * 0.005)
        if route.supports_objectives and objective in route.supports_objectives:
            score *= 0.75
        if preferred_engine and route.engine_name.lower() == preferred_engine.lower():
            score *= 0.5
        return score

    def _build_plan(
        self,
        src: str,
        dst: str,
        steps: tuple[ConversionRoute, ...],
        is_available: bool,
    ) -> ConversionPlan:
        overall = self._path_fidelity(steps)
        warnings: list[str] = []
        drops: list[str] = []
        preserves_set: set[str] | None = None
        total_cost = 0.0

        for step in steps:
            total_cost += step.cost
            for w in step.warnings:
                if w not in warnings:
                    warnings.append(w)
            for d in step.drops:
                if d not in drops:
                    drops.append(d)
            step_preserves = set(step.preserves)
            if preserves_set is None:
                preserves_set = step_preserves
            elif step_preserves:
                preserves_set &= step_preserves

        if len(steps) > 1:
            chain = " -> ".join([src, *(s.target_ext for s in steps)])
            warnings.insert(0, f"Multi-step conversion path will be used: {chain}")

        return ConversionPlan(
            source_ext=src,
            target_ext=dst,
            steps=steps,
            overall_fidelity=overall,
            total_cost=round(total_cost, 4),
            warnings=warnings,
            preserves=sorted(preserves_set - set(drops)) if preserves_set else [],
            drops=drops,
            is_available=is_available,
        )
