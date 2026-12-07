"""Prometheus metrics for the blockchain integration."""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

RPC_REQUESTS = Counter(
    "fluxion_blockchain_rpc_requests_total",
    "JSON-RPC and contract calls made by the backend",
    ["method", "outcome"],
)

RPC_LATENCY = Histogram(
    "fluxion_blockchain_rpc_seconds",
    "Latency of JSON-RPC and contract calls",
    ["method"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)

TRANSACTIONS = Counter(
    "fluxion_blockchain_transactions_total",
    "Transactions sent by the backend signer",
    ["contract", "function", "outcome"],
)

LATEST_BLOCK = Gauge(
    "fluxion_blockchain_latest_block",
    "Most recent block number observed by the backend",
)
