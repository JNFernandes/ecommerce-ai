"""Evaluation harness (US-09): authored cases, scoring, the stub platform and the CI gate.

This package sits at the top of the stack: it may import any layer, and no module outside
``ecommerce_ai.evals`` imports it. It is left out of the wheel and the image (dev tooling only).
"""
