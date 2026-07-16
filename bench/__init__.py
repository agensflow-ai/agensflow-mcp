"""Synthetic Addy-canonical benchmark for AgensFlow policy convergence.

Generates synthetic task streams across the 5 canonical loop regimes
(triage, review, grooming, briefing, hunting) and drives them through
the /route + /record API of a target AgensFlow instance, simulating
sub-agent outcomes from a known ground-truth distribution per (regime,
variant) pair.

The substrate doesn't see the ground truth — only the simulated quality
score per call. The benchmark then measures whether UCB converged on
the true-best variant per regime.

No real prompts, no real user code, no real judge calls. Reproducible
with --seed. Designed to be public-shareable.
"""
